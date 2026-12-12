"""成员身份、别名与群目录，按账号、群及成员 ID 隔离。

聊天原文与快照由 ``conversation.history`` 负责；本模块保留公开门面，
把历史相关调用转发给历史实现，插件与旧代码无需改写。
"""
from __future__ import annotations

import json
import re
import unicodedata
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path

from ..account import validate_account
from ..config import validate_name
from ..messaging.text import validate_mentions
from ..storage.database import Database
from ..storage.migrations import initialize_base_schema
from ..timeutil import iso_utc, parse_utc


class MemberError(ValueError):
    pass


class SnapshotExpired(RuntimeError):
    """清空或跨天后，取消仍在生成/等待发送的总结。"""


class PersonaSuperseded(RuntimeError):
    """归纳期间人格被切换（生效、回退或回基准），这次归纳结果作废。"""


BEIJING = timezone(timedelta(hours=8))
INVISIBLE_CHARS = "\u200b\u200c\u200d\u2060\ufeff\u3164\u115f\u1160\uffa0\u2800\u00a0\u2005"
HOMOGLYPHS = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "i", "ј": "j", "ѕ": "s",
    "α": "a", "β": "b", "ε": "e", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p", "τ": "t", "υ": "u", "χ": "x",
})


@dataclass(frozen=True)
class ChatSnapshot:
    member: Member
    day: str
    generation: int
    messages: tuple
    scope: str = "today"
    anchor_id: int = 0

    @property
    def room(self):
        return self.member.room


@dataclass(frozen=True)
class GroupChatSnapshot:
    room: str
    day: str
    generation: int
    messages: tuple
    scope: str = "today"
    anchor_id: int = 0


@dataclass(frozen=True)
class ConversationSnapshot:
    room: str
    day: str
    generation: int
    speaker_name: str
    messages: tuple
    current: str
    group_messages: tuple = ()
    anchor_id: int = 0
    history: tuple = ()
    speaker_tag: str = ""
    participants: tuple = ()
    anchor_time: str = ""
    history_start: int = 0


@dataclass(frozen=True)
class Member:
    room: str
    name: str
    display_name: str
    wxid: str | None
    aliases: tuple[str, ...]
    self_named: bool = False


def name_key(value):
    if not isinstance(value, str) or len(value) > 64 or any(c in value for c in "\0\n\r"):
        raise MemberError("成员称呼应为 1–64 字符的单行文本")
    cleaned = "".join(ch for ch in unicodedata.normalize("NFKC", value).strip() if ch not in INVISIBLE_CHARS).strip()
    if not cleaned:
        raise MemberError("成员称呼应为 1–64 字符的单行文本")
    return cleaned.casefold().translate(HOMOGLYPHS)


def parse_json_list(raw):
    """容错解析数据库中的 JSON 字符串列表（兼容空串、NULL 或手动输入的逗号/顿号分隔文本）。"""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(item).strip() for item in raw if str(item).strip()]
    text = str(raw).strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except Exception:
        parsed = [part.strip() for part in re.split(r"[,，、;\n]+", text) if part.strip()]
    if isinstance(parsed, list):
        return [str(item).strip() for item in parsed if isinstance(item, (str, int, float)) and str(item).strip()]
    if isinstance(parsed, str) and parsed.strip():
        return [parsed.strip()]
    return []


def parse_aliases(raw):
    """容错解析并归一化人物别名列表，过滤非法值并去重。"""
    result = []
    seen = set()
    for item in parse_json_list(raw):
        try:
            key = name_key(item)
        except MemberError:
            continue
        if key not in seen:
            seen.add(key)
            result.append(key)
    return result


def _persona_data(raw):
    """解析人格补充版本的 JSON；损坏时视为空，不让坏数据进入提示词。"""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _persona_text(raw):
    text = _persona_data(raw).get("text")
    return text.strip() if isinstance(text, str) else ""


class MemberStore:
    def __init__(self, config_file, account, *, now=None):
        self.account = validate_account(account)
        self.config_file = Path(config_file).resolve()
        options = json.loads(self.config_file.read_text(encoding="utf-8-sig"))
        if not isinstance(options, dict) or not isinstance(options.get("groups"), dict):
            raise MemberError("成员配置应包含 groups 对象")
        database = options.get("database_file", ".runtime/member_data.sqlite3")
        if not isinstance(database, str) or not database.strip() or "\0" in database:
            raise MemberError("database_file 应为数据库路径")
        self.path = (self.config_file.parent / database).resolve()
        self.history_enabled = options.get("history_enabled", False)
        if type(self.history_enabled) is not bool:
            raise MemberError("history_enabled 必须是布尔值")
        self.daily_clear = options.get("daily_clear", False)
        if type(self.daily_clear) is not bool:
            raise MemberError("daily_clear 必须是布尔值")
        self._clock = now or (lambda: datetime.now(timezone.utc))
        self.owner_wxid = options.get("owner_wxid")
        if self.owner_wxid is not None:
            validate_account(self.owner_wxid)
            if self.owner_wxid == self.account:
                raise MemberError("维护者必须是独立于机器人本号的微信账号")
        self.groups = set(options["groups"])
        self.profiles = []
        for room, profiles in options["groups"].items():
            validate_mentions(room, [self.account])
            if not isinstance(profiles, list):
                raise MemberError("每个群的成员配置应为列表")
            keys, names, ids = set(), set(), set()
            for profile in profiles:
                if not isinstance(profile, dict):
                    raise MemberError("成员资料应为 JSON 对象")
                key = validate_name(profile.get("key"))
                name = profile.get("name")
                display = profile.get("display_name", name)
                aliases = profile.get("aliases", [])
                if not isinstance(aliases, list):
                    raise MemberError("aliases 应为称呼列表")
                normalized = {name_key(value) for value in [name, display, *aliases]}
                wxid = profile.get("wxid")
                if wxid is not None:
                    validate_mentions(room, [wxid])
                if key in keys or normalized & names or (wxid and wxid in ids):
                    raise MemberError("同一群的成员标识、称呼和微信 ID 不能重复")
                keys.add(key)
                names.update(normalized)
                if wxid:
                    ids.add(wxid)
                self.profiles.append((room, key, name.strip(), display.strip(), wxid, normalized))
        self.database = Database(self.path)
        self._prepared = False
        # 聊天原文拆到独立模块；成员库仍持有同一连接与锁。
        from .history import ConversationHistory
        from .room_state import RoomStateStore
        from .turns import ConversationTurns
        from .profile_queries import ProfileQueries
        from .outbound import OutboundLedger
        self.outbound = OutboundLedger(self)
        self.transcript = ConversationHistory(self)
        self.room_state = RoomStateStore(self)
        self.turns = ConversationTurns()
        self.profile_queries = ProfileQueries(self)

    @classmethod
    def from_config(cls, config, directory):
        filename = config.get("members_config_file")
        if filename is None:
            return None
        if not isinstance(filename, str) or not filename.strip() or "\0" in filename:
            raise MemberError("members_config_file 应为成员配置文件路径或 null")
        if not config.get("wechat_account"):
            raise MemberError("启用成员目录需要固定 wechat_account，以隔离各机器人账号的数据")
        return cls(Path(directory) / filename, config["wechat_account"])

    def connection(self):
        """返回唯一连接；首次使用时建表并导入配置档案。"""
        if not self._prepared:
            self.prepare()
        return self.database.connection()

    @contextmanager
    def transaction(self):
        """共享事务；进入前确保建表完成，写路径不依赖外部先调用 initialize。"""
        self.connection()
        with self.database.transaction() as db:
            yield db

    @property
    def lock(self):
        return self.database.lock

    def now(self):
        """当前时间；测试可注入时钟，生产使用 UTC。"""
        return self._clock()

    def prepare(self):
        """显式初始化：建表并导入配置中的成员档案，可重复调用。"""
        with self.database.lock:
            if self._prepared:
                return
            try:
                db = self.database.connection()
                initialize_base_schema(db)
                self._seed_profiles(db)
            except BaseException:
                self.database.discard()
                raise
            self._prepared = True

    def _seed_profiles(self, db):
        with self.database.transaction():
            for room, key, name, display, wxid, aliases in self.profiles:
                existing = db.execute("SELECT wxid FROM people WHERE account=? AND room=? AND person_key=?",
                                      (self.account, room, key)).fetchone()
                if existing and existing["wxid"] and wxid and existing["wxid"] != wxid:
                    raise MemberError(f"{name} 的配置 ID 与已保存绑定不同，请先核对")
                db.execute("""INSERT INTO people(account,room,person_key,name,display_name,wxid) VALUES(?,?,?,?,?,?)
                    ON CONFLICT(account,room,person_key) DO UPDATE SET
                        name=CASE WHEN people.self_named=0 THEN excluded.name ELSE people.name END,
                        display_name=CASE WHEN people.self_named=0 THEN excluded.display_name ELSE people.display_name END,
                        wxid=COALESCE(people.wxid,excluded.wxid)""", (self.account, room, key, name, display, wxid))
                for alias in aliases:
                    if self.nickname_blocked(room, alias, wxid=wxid, person_key=key, db=db):
                        continue
                    old = db.execute("SELECT person_key FROM aliases WHERE account=? AND room=? AND alias=?",
                                     (self.account, room, alias)).fetchone()
                    if old and old["person_key"] != key:
                        raise MemberError(f"称呼 {alias} 已属于另一位成员")
                    db.execute("INSERT OR IGNORE INTO aliases VALUES(?,?,?,?)", (self.account, room, alias, key))

    def initialize(self):
        self.prepare()
        self.rollover()

    def validate_member_id(self, room, wxid):
        """校验群 ID 与微信 ID 格式，供历史写入复用成员库的既有校验。"""
        validate_mentions(room, [wxid])

    # —— 聊天原文与快照：公开门面，实现在 conversation/history.py ——

    def rollover(self):
        return self.transcript.rollover()

    def clear(self, room):
        return self.transcript.clear(room)

    def today_snapshot(self, name, room):
        return self.transcript.today_snapshot(name, room)

    def today_group_snapshot(self, room):
        return self.transcript.today_group_snapshot(room)

    def snapshot_is_current(self, snapshot):
        return self.transcript.snapshot_is_current(snapshot)

    def conversation_snapshot(self, message, *, group_limit=25, group_only=False):
        return self.transcript.conversation_snapshot(message, group_limit=group_limit, group_only=group_only)

    def delivery_guard(self, snapshot):
        return self.transcript.delivery_guard(snapshot)

    def own_replies(self, snapshot):
        return self.transcript.own_replies(snapshot)

    def reference_chain(self, snapshot, native_id, text):
        return self.transcript.reference_chain(snapshot, native_id, text)

    def record(self, message):
        if message.type != 1:
            if (not message.is_group or not self.outbound.enabled(message.chat_id) or
                    message.data.get("self_wxid", self.account) != self.account):
                return False
            media_kind = {3: "image", 34: "voice", 47: "sticker"}.get(message.type, str(message.type))
            event = f"event:{message.sender_id}:{media_kind}:{message.session_id}:{message.sequence}" if message.session_id and message.sequence else ""
            with self.transaction() as db:
                _, _, current = self.outbound.observe(
                    db, message.chat_id, media_kind, message.sender_id, message.data.get("native_message_id"),
                    event, message.image_path, (message.data.get("image_metadata") or {}).get("md5", ""))
                if current and message.is_image and not message.is_self and message.image_status == "ready" and message.image_path:
                    self.record_received_image(message)
            return False
        # 落库与计入预算在同一把聊天记录锁内完成：发送守卫持有这把锁，
        # 守卫内发出的消息与随后到达的群友消息，在预算里的先后顺序与落库一致。
        with self.database.lock:
            inserted = self.transcript.record(message)
            if inserted and not message.data.get("bot_generated") and not message.is_self:
                # 群友新消息统一在这里计入主动发言预算，事件驱动插件关闭时定时路径的连续计数也能清零。
                self.speak_budget.human_message(message.chat_id)
                self.turns.observe(message)
        return inserted

    def record_bot_reply(self, room, text, *, voice_id="", source_id=0):
        return self.transcript.record_bot_reply(room, text, voice_id=voice_id, source_id=source_id)

    def message_id(self, message):
        return self.transcript.message_id(message)

    def context_text(self, room, message_id):
        return self.transcript.context_text(room, message_id)

    def latest_id(self, room):
        return self.transcript.latest_id(room)

    @property
    def speak_budget(self):
        """本账号各群共用的主动发言预算：事件驱动与定时主动发言都经它检查和记账。"""
        budget = self.__dict__.get("_speak_budget")
        if budget is None:
            from .planner import SpeakBudget
            budget = self.__dict__.setdefault("_speak_budget", SpeakBudget())
        return budget

    def recent_rows(self, room, **options):
        return self.transcript.recent_rows(room, **options)

    def record_sent_image(self, room, path, md5, source_id=0):
        # 兼容旧调用：只保留文件属于哪次本地请求；同一文件可被两个请求分别提交。
        attempt = self.outbound.prepare(room, "image", str(path), source_id)
        self.outbound.finish(attempt, True)

    def record_received_image(self, message):
        from ..recent_images import GROUP_IMAGES_PER_ROOM
        from .outbound import native_key
        native_id = native_key(message.data.get("native_message_id"))
        md5 = ((message.data.get("image_metadata") or {}).get("md5") or "").lower()
        if not (native_id or md5):
            return
        with self.transaction() as db:
            db.execute("""INSERT INTO received_images(account,room,sender,event_key,native_id,md5,path)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(account,room,event_key) DO UPDATE SET
                md5=excluded.md5,path=excluded.path""", (self.account, message.chat_id, message.sender_id,
                native_id or message.image_path, native_id, md5, message.image_path))
            db.execute("""DELETE FROM received_images WHERE account=? AND room=? AND id<=(
                SELECT id FROM received_images WHERE account=? AND room=? ORDER BY id DESC LIMIT 1 OFFSET ?)""",
                (self.account, message.chat_id, self.account, message.chat_id, GROUP_IMAGES_PER_ROOM))

    def received_image(self, room, native_id, md5):
        with self.database.lock:
            rows = self.connection().execute("""SELECT * FROM received_images WHERE account=? AND room=? AND
                ((native_id<>'' AND native_id=?) OR (?='' AND md5<>'' AND md5=?))
                ORDER BY (native_id<>'' AND native_id=?) DESC,id DESC""",
                (self.account, room, native_id, native_id, md5, native_id))
            return next((dict(row) for row in rows if Path(row["path"]).is_file()), None)

    def sent_images(self, room):
        """本地生成且尝试提交的文件，不证明消息送达。保留旧版的文件记录供查素材。"""
        if not self.outbound.enabled(room):
            return []
        with self.transaction() as db:
            gen = self.outbound.generation(db, room)
            return [dict(row) for row in db.execute("""SELECT body AS path,'' AS md5,created_at,source_id
                FROM outbound_attempts WHERE account=? AND room=? AND generation=? AND kind='image' AND body<>''
                AND source_id>0 UNION ALL SELECT path,md5,created_at,source_id FROM sent_images
                WHERE account=? AND room=? AND source_id>COALESCE((SELECT context_floor FROM chat_buffers
                WHERE account=? AND room=?),0) ORDER BY created_at DESC LIMIT 64""",
                (self.account,room,gen,self.account,room,self.account,room))]

    def label_speakers(self, rows, room):
        return self.transcript.label_speakers(rows, room)

    def recent_snapshot(self, room, **options):
        return self.transcript.recent_snapshot(room, **options)

    def reset_context(self, room):
        with self.database.lock:
            result = self.transcript.reset_context(room)
            self.turns.clear(room)
            return result

    def close(self):
        """关闭共用连接；由装配方在停止流程末尾调用。"""
        from ..recent_images import RECENT_IMAGES
        RECENT_IMAGES.unbind_observer(self)
        self.database.close()

    def history(self, name, room=None, *, limit=100, since=None):
        return self.transcript.history(name, room, limit=limit, since=since)

    def personality(self, room):
        """群习惯与创造关系取自同一份群快照。"""
        from .personality import PersonalityState, room_voice
        with self.database.lock:
            db = self.connection()
            voice = room_voice(self.room_state, room)
            row = db.execute("""SELECT generation, revision, supplement FROM room_personalities AS active
                LEFT JOIN persona_versions AS saved ON saved.account=active.account
                AND saved.room=active.room AND saved.version=active.generation
                WHERE active.account=? AND active.room=?""",
                (self.account, room)).fetchone()
            text = _persona_text(row[2]) if row and row[2] else ""
            text = text.removeprefix("年龄二十多岁，职业不明。").removesuffix("以上可偶尔自然带出，不必每句都用，不冒充任何群友。").strip()
            return PersonalityState(room, generation=row[0] if text else 0, supplement=text,
                                    revision=row[1] if row else 0, voice=voice, creator=self._creator(room))

    def _creator(self, room):
        from .personality import Creator
        setting = self.room_state.get(room, "creator")
        if not setting:
            return None
        row = self.connection().execute("""SELECT id, name, wxid FROM knowledge_entities
            WHERE account=? AND room=? AND id=? AND wxid=? AND wxid<>'' AND status='active' AND entity_key LIKE 'person:%'""",
            (self.account, room, setting.get("entity_id"), setting.get("wxid"))).fetchone()
        return Creator(row["id"], row["name"], row["wxid"], setting.get("joke", "")) if row else None

    def persona_revision(self, room):
        """本群人格切换计数；归纳开始时取一次，存版时比对，期间有切换就作废结果。"""
        return self.personality(room).revision

    def persona_versions(self, room):
        """按版本号升序列出本群人格补充；active 标记当前生效版。"""
        with self.database.lock:
            active = self.personality(room).generation
            rows = self.connection().execute(
                "SELECT version, supplement, created_at, source FROM persona_versions "
                "WHERE account=? AND room=? ORDER BY version", (self.account, room)).fetchall()
        return [{"version": row[0], "text": _persona_text(row[1]), "data": _persona_data(row[1]),
                 "created_at": row[2], "source": row[3], "active": row[0] == active} for row in rows]

    def save_persona(self, room, data, *, source="derived", expected_revision=None):
        """新存一版人格补充并设为生效；与当前生效版内容相同时不新存，返回 None。

        data 必须含非空 text；版本号与生效指针在同一事务内写入，失败时不留半批状态。
        expected_revision 给定时，若本群切换计数已变（归纳期间有人回退或回基准），抛 PersonaSuperseded 且不写库。
        """
        if room not in self.groups:
            raise MemberError("该群不在配置中")
        if not isinstance(data, dict) or not isinstance(data.get("text"), str) or not data["text"].strip():
            raise MemberError("人格补充为空")
        payload = json.dumps(data, ensure_ascii=False, sort_keys=True)
        with self.transaction() as db:
            current = self.personality(room)
            if expected_revision is not None and current.revision != expected_revision:
                raise PersonaSuperseded("归纳期间人格已切换")
            if current.generation:
                stored = db.execute("SELECT supplement FROM persona_versions WHERE account=? AND room=? AND version=?",
                                    (self.account, room, current.generation)).fetchone()
                if stored and _persona_data(stored[0]) == _persona_data(payload):
                    return None
            version = db.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM persona_versions "
                                 "WHERE account=? AND room=?", (self.account, room)).fetchone()[0]
            db.execute("INSERT INTO persona_versions(account,room,version,supplement,created_at,source) "
                       "VALUES(?,?,?,?,?,?)", (self.account, room, version, payload, iso_utc(self.now()), source))
            self._activate_persona(db, room, version)
        return version

    def activate_persona(self, room, version):
        """切换生效版本（0 为基准）；不删除任何版本。"""
        if room not in self.groups:
            raise MemberError("该群不在配置中")
        with self.transaction() as db:
            if version and not db.execute("SELECT 1 FROM persona_versions WHERE account=? AND room=? AND version=?",
                                          (self.account, room, version)).fetchone():
                raise MemberError("没有这个人格补充版本")
            self._activate_persona(db, room, version)
        return version

    def rollback_persona(self, room):
        """回到当前生效版之前最近的一版；没有更早版本时回到基准。"""
        with self.transaction() as db:
            current = self.personality(room).generation
            if not current:
                raise MemberError("当前已是基准人格")
            row = db.execute("SELECT MAX(version) FROM persona_versions WHERE account=? AND room=? AND version<?",
                             (self.account, room, current)).fetchone()
            return self.activate_persona(room, row[0] or 0)

    def _activate_persona(self, db, room, version):
        from .personality import SELF_NAME
        # revision 与生效指针同一条语句写入：每次切换（含切回同一版）都加一。
        db.execute("INSERT INTO room_personalities(account,room,name,generation,revision) VALUES(?,?,?,?,1) "
                   "ON CONFLICT(account,room) DO UPDATE SET name=excluded.name, generation=excluded.generation, "
                   "revision=room_personalities.revision + 1",
                   (self.account, room, SELF_NAME, version))

    def record_persona_run(self, room, status):
        """记录最近一次归纳尝试（成功、内容未变或失败都记），供调度间隔判断。"""
        with self.transaction() as db:
            db.execute("INSERT INTO persona_runs(account,room,attempted_at,status) VALUES(?,?,?,?) "
                       "ON CONFLICT(account,room) DO UPDATE SET attempted_at=excluded.attempted_at, "
                       "status=excluded.status", (self.account, room, iso_utc(self.now()), status))

    def last_persona_run(self, room):
        with self.database.lock:
            row = self.connection().execute("SELECT attempted_at, status FROM persona_runs WHERE account=? AND room=?",
                                            (self.account, room)).fetchone()
        return (parse_utc(row[0]), row[1]) if row else None

    def set_creator(self, room, entity, joke=""):
        with self.transaction() as db:
            if entity is None:
                self.room_state.clear(room, "creator")
            else:
                self.room_state.put(room, "creator", {"entity_id": entity["id"], "wxid": entity["wxid"], "joke": joke})
                if not self._creator(room):
                    raise MemberError("请选择本群已绑定微信的有效人物")
            self._activate_persona(db, room, self.personality(room).generation)

    def personality_is_current(self, state):
        return self.personality(state.room) == state

    @contextmanager
    def personality_delivery_guard(self, state):
        from .personality import PersonalityExpired
        with self.database.lock:
            if not self.personality_is_current(state):
                raise PersonalityExpired("群内关系、音色或表达习惯已变化")
            yield

    def _member(self, row):
        if row["person_key"] is None:
            return Member(row["room"], row["name"], row["name"], row["wxid"], (), False)
        aliases = self.connection().execute(
            "SELECT alias FROM aliases WHERE account=? AND room=? AND person_key=? ORDER BY alias",
            (self.account, row["room"], row["person_key"])).fetchall()
        return Member(row["room"], row["name"], row["display_name"], row["wxid"], tuple(r[0] for r in aliases),
                      bool(row["self_named"]))

    def remember_wechat_name(self, wxid, name, *, room=None):
        """微信原始名字按账号 ID 缓存，不产生任何群内绑定或别名。"""
        validate_account(wxid)
        normalized = name_key(name)
        if any(ord(ch) < 32 for ch in name):
            raise MemberError("微信名不能包含控制字符")
        cleaned = "".join(ch for ch in name.strip() if ch not in INVISIBLE_CHARS).strip()
        with self.transaction() as db:
            db.execute("""INSERT INTO wechat_names VALUES(?,?,?,?) ON CONFLICT(account,wxid)
                DO UPDATE SET name=excluded.name,name_key=excluded.name_key""",
                (self.account, wxid, cleaned, normalized))
            if room is not None:
                db.execute("""INSERT OR IGNORE INTO room_wechat_names(account,room,wxid,name_key,name,seen_after_id)
                    VALUES(?,?,?,?,?,(SELECT coalesce(max(id),0) FROM messages))""",
                           (self.account, room, wxid, normalized, cleaned))

    def wechat_name(self, wxid):
        with self.database.lock:
            row = self.connection().execute("SELECT name FROM wechat_names WHERE account=? AND wxid=?",
                                             (self.account, wxid)).fetchone()
            return row[0] if row else None

    def is_impersonating_name(self, wxid, room, candidate_name, *, active_profiles_only=False):
        """防冒充校验：未绑定该身份的成员，若微信昵称与管理员、已登记成员或知识库人物主名/别名撞名（含同形字），视为撞名。"""
        try:
            key = name_key(candidate_name)
        except MemberError:
            return True
        with self.database.lock:
            db = self.connection()
            if self.owner_wxid and wxid != self.owner_wxid:
                owner_name = db.execute("SELECT name_key FROM wechat_names WHERE account=? AND wxid=?",
                                        (self.account, self.owner_wxid)).fetchone()
                if owner_name and owner_name[0] == key:
                    return True
            if room is not None:
                clash_member = db.execute("""SELECT p.wxid FROM people p JOIN aliases a USING(account,room,person_key)
                    WHERE a.account=? AND a.room=? AND a.alias=?""", (self.account, room, key)).fetchone()
                if clash_member and clash_member["wxid"] != wxid:
                    return True
                has_kb = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_entities'").fetchone()
                if has_kb:
                    sql = """SELECT name, aliases, wxid FROM knowledge_entities
                             WHERE account=? AND room=? AND entity_key LIKE 'person:%'"""
                    if active_profiles_only:
                        sql += " AND status='active'"
                    for row in db.execute(sql, (self.account, room)):
                        if row["wxid"] == wxid:
                            continue
                        aliases = {name_key(row["name"]), *parse_aliases(row["aliases"])}
                        if key in aliases:
                            return True
            return False

    def safe_wechat_name(self, wxid, room=None):
        """返回通过防冒充校验的微信昵称；若撞名则返回 None（仅记录在 wechat_names，不作为显示身份）。"""
        raw = self.wechat_name(wxid)
        if not raw:
            return None
        if room is not None and (self.nickname_blocked(room, name_key(raw), wxid=wxid)
                                 or self.is_impersonating_name(wxid, room, raw)):
            return None
        return raw

    def display_name(self, wxid, room):
        """群内绑定优先；未绑定时使用通过防冒充校验的微信昵称。"""
        member = self.find_by_wxid(wxid, room)
        return member.display_name if member else self.safe_wechat_name(wxid, room)

    def at_display_name(self, wxid, room):
        """与实际发送的艾特前缀一致，成员亲自设定的显示名优先。"""
        member = self.find_by_wxid(wxid, room)
        if member and member.self_named:
            return member.display_name
        return self.wechat_name(wxid) or (member.display_name if member else None)

    def sync_room_directory(self, room, member_wxids=(), wechat_names=None):
        if room not in self.groups:
            return
        now = self.now().astimezone(timezone.utc).isoformat()
        with self.transaction() as db:
            for wxid in member_wxids:
                validate_mentions(room, [wxid])
                db.execute("""INSERT INTO room_members(account,room,wxid,first_seen,last_seen) VALUES(?,?,?,?,?)
                    ON CONFLICT(account,room,wxid) DO UPDATE SET first_seen=COALESCE(room_members.first_seen,excluded.first_seen)""",
                    (self.account, room, wxid, now, now))
            for wxid, name in (wechat_names or {}).items():
                validate_mentions(room, [wxid])
                db.execute("""INSERT INTO room_members(account,room,wxid,first_seen,last_seen) VALUES(?,?,?,?,?)
                    ON CONFLICT(account,room,wxid) DO UPDATE SET first_seen=COALESCE(room_members.first_seen,excluded.first_seen)""",
                    (self.account, room, wxid, now, now))
                if name:
                    try:
                        self.remember_wechat_name(wxid, name, room=room)
                    except MemberError:
                        pass

    def room_member_directory(self, room):
        if room not in self.groups:
            raise MemberError("这个群尚未启用成员目录")
        with self.database.lock:
            db = self.connection()
            rows = db.execute("SELECT wxid FROM room_members WHERE account=? AND room=? ORDER BY wxid",
                              (self.account, room)).fetchall()
            directory = []
            for index, row in enumerate(rows, 1):
                wxid = row["wxid"]
                raw_name = self.wechat_name(wxid)
                member = self.find_by_wxid(wxid, room)
                impersonating = bool(raw_name and not member and self.is_impersonating_name(wxid, room, raw_name))
                directory.append({
                    "index": index,
                    "code": f"M{index}",
                    "wxid": wxid,
                    "wechat_name": raw_name,
                    "member": member,
                    "impersonating": impersonating,
                })
            return directory

    def resolve_member_target(self, room, token="", *, at_members=()):
        if room not in self.groups:
            raise MemberError("这个群尚未启用成员目录")
        with self.database.lock:
            targets = [wxid for wxid in at_members if wxid != self.account]
            if len(targets) > 1:
                raise MemberError("一次只能指定一位群成员")
            if len(targets) == 1:
                validate_mentions(room, [targets[0]])
                return targets[0]
            clean = (token or "").strip()
            if clean.startswith("@"):
                clean = clean[1:].strip()
            if not clean:
                raise MemberError("请指定群成员（可 @群友、填 M序号、当前微信昵称或 wxid）")
            directory = self.room_member_directory(room)
            if len(clean) >= 2 and clean[0] in ("M", "m") and clean[1:].isdigit():
                code = clean.upper()
                for entry in directory:
                    if entry["code"] == code:
                        return entry["wxid"]
                raise MemberError(f"未找到成员编号 {code}，请先发送 /成员 查看列表")
            for entry in directory:
                if entry["wxid"] == clean:
                    return entry["wxid"]
            if clean.startswith("wxid_"):
                validate_mentions(room, [clean])
                return clean
            key = name_key(clean)
            by_wechat = [entry for entry in directory if entry["wechat_name"] and name_key(entry["wechat_name"]) == key
                         and not self.nickname_blocked(room, key, wxid=entry["wxid"])]
            if len(by_wechat) == 1:
                return by_wechat[0]["wxid"]
            if len(by_wechat) > 1:
                choices = "、".join(f"{e['code']}({e['wxid']})" for e in by_wechat)
                raise MemberError(f"微信昵称“{clean}”对应多位群成员：{choices}，请改用 M序号 指定")
            member = self.resolve(clean, room)
            if member and member.wxid:
                return member.wxid
            raise MemberError(f"未找到群成员“{clean}”，可使用 @群友、/成员 中的 M序号、微信昵称或 wxid")

    def _row(self, name, room=None):
        sql = """SELECT p.* FROM people p JOIN aliases a USING(account,room,person_key)
                 WHERE a.account=? AND a.alias=?"""
        values = [self.account, name_key(name)]
        if room is not None:
            sql += " AND a.room=?"
            values.append(room)
        rows = self.connection().execute(sql, values).fetchall()
        if not rows:
            # 未绑定也可按已核对的微信名查询，但必须确实在这个群说过话。
            query = """SELECT DISTINCT m.room,n.name,n.wxid FROM wechat_names n JOIN room_members m
                ON m.account=n.account AND m.wxid=n.wxid WHERE n.account=? AND n.name_key=?"""
            parameters = [self.account, name_key(name)]
            if room is not None:
                query += " AND m.room=?"
                parameters.append(room)
            names = [row for row in self.connection().execute(query, parameters)
                     if not self.nickname_blocked(row["room"], parameters[1], wxid=row["wxid"])]
            if len(names) > 1:
                raise MemberError(f"微信名 {name} 对应多个成员或群，请用本群绑定称呼查询")
            if not names:
                raise MemberError(f"未登记称呼：{name}")
            bound = self.connection().execute("SELECT * FROM people WHERE account=? AND room=? AND wxid=?",
                (self.account, names[0]["room"], names[0]["wxid"])).fetchone()
            if bound:
                return bound
            if self.is_impersonating_name(names[0]["wxid"], names[0]["room"], names[0]["name"]):
                raise MemberError(f"称呼 {name} 与群内人物或管理员重名且尚未绑定，请先由管理员绑定")
            return {"room": names[0]["room"], "name": names[0]["name"], "wxid": names[0]["wxid"],
                    "person_key": None, "display_name": names[0]["name"], "self_named": 0}
        if len(rows) != 1:
            raise MemberError(f"多个群都有 {name}，请指定群 ID")
        return rows[0]

    def resolve(self, name, room=None):
        with self.database.lock:
            return self._member(self._row(name, room))

    def nickname_blocked(self, room, alias, *, wxid=None, person_key=None, db=None):
        if not wxid and not person_key:
            return False
        db = db if db is not None else self.connection()
        scope = self.account, room, alias
        if not db.execute("SELECT 1 FROM knowledge_alias_blocks WHERE account=? AND room=? AND alias=?",
                          scope).fetchone():
            return False
        # 仅查这个群里的目标人物，别名可以另有经确认的归属。
        return db.execute("""SELECT 1 FROM knowledge_alias_blocks b
            JOIN knowledge_entities e ON e.id=b.entity_id
            WHERE b.account=? AND b.room=? AND b.alias=? AND (e.wxid=? OR e.entity_key=?)""",
            (*scope, wxid, person_key)).fetchone() is not None

    def list_members(self, room=None):
        with self.database.lock:
            sql, values = "SELECT * FROM people WHERE account=?", [self.account]
            if room is not None:
                sql += " AND room=?"
                values.append(room)
            return [self._member(row) for row in self.connection().execute(sql + " ORDER BY room,person_key", values).fetchall()]

    def find_by_wxid(self, wxid, room):
        with self.database.lock:
            row = self.connection().execute("SELECT * FROM people WHERE account=? AND room=? AND wxid=?",
                                             (self.account, room, wxid)).fetchone()
            return self._member(row) if row else None

    def bind(self, name, room, wxid):
        validate_mentions(room, [wxid])
        with self.database.lock:
            row = self._row(name, room)
            if row["person_key"] is None:
                raise MemberError("未找到这个成员称呼，请联系管理员检查人物绑定")
            if row["wxid"] and row["wxid"] != wxid:
                raise MemberError(f"{row['name']} 已绑定其他账号，未修改原绑定")
            other = self.connection().execute("SELECT name FROM people WHERE account=? AND room=? AND wxid=?",
                                                (self.account, room, wxid)).fetchone()
            if other and other["name"] != row["name"]:
                raise MemberError(f"这个微信账号已绑定为 {other['name']}，未修改原绑定")
            with self.transaction() as db:
                db.execute("UPDATE people SET wxid=? WHERE account=? AND room=? AND person_key=?",
                           (wxid, self.account, room, row["person_key"]))
            return self._member(self._row(name, room))

    def register(self, name, room, wxid):
        """本人注册新称呼或改称呼；身份、旧称呼和记录仍由同一个 ID 关联。"""
        alias = name_key(name)
        name = name.strip()
        validate_mentions(room, [wxid])
        if room not in self.groups:
            raise MemberError("这个群尚未启用成员目录")
        with self.database.lock:
            if self.nickname_blocked(room, alias, wxid=wxid):
                raise MemberError("这个称呼已有纠错记录，请先找维护者核对")
            db = self.connection()
            by_name = db.execute("""SELECT p.* FROM people p JOIN aliases a USING(account,room,person_key)
                WHERE a.account=? AND a.room=? AND a.alias=?""", (self.account, room, alias)).fetchone()
            by_id = db.execute("SELECT * FROM people WHERE account=? AND room=? AND wxid=?",
                               (self.account, room, wxid)).fetchone()
            if by_name and by_name["wxid"] and by_name["wxid"] != wxid:
                raise MemberError(f"称呼 {name} 已被其他成员绑定，请换一个昵称")
            if by_name and by_id and by_name["person_key"] != by_id["person_key"]:
                raise MemberError(f"称呼 {name} 已属于另一份成员资料，请换一个昵称")
            row = by_id or by_name
            key = row["person_key"] if row else "member_" + uuid.uuid4().hex
            display = name  # 本人 /绑定 的名字同时用于本群查询和艾特显示。
            with db:
                if row:
                    db.execute("UPDATE people SET name=?,display_name=?,wxid=?,self_named=1 WHERE account=? AND room=? AND person_key=?",
                               (name, display, wxid, self.account, room, key))
                else:
                    db.execute("""INSERT INTO people(account,room,person_key,name,display_name,wxid,self_named)
                        VALUES(?,?,?,?,?,?,1)""", (self.account, room, key, name, name, wxid))
                db.execute("INSERT OR IGNORE INTO aliases VALUES(?,?,?,?)", (self.account, room, alias, key))
            return self._member(self._row(name, room))

    def binding_reminder_due(self, room, wxid):
        """未绑定成员七天只提醒一次；已绑定成员不再提醒。"""
        if self.find_by_wxid(wxid, room) is not None:
            return False
        with self.transaction() as db:
            now = parse_utc(self.now())
            row = db.execute("SELECT reminded_at FROM binding_reminders WHERE account=? AND room=? AND wxid=?",
                             (self.account, room, wxid)).fetchone()
            if row and now - parse_utc(row[0]) < timedelta(days=7):
                return False
            db.execute("INSERT OR REPLACE INTO binding_reminders VALUES(?,?,?,?)",
                       (self.account, room, wxid, iso_utc(now)))
            return True

    def is_admin(self, wxid):
        from ..authorization import LOCAL_EDITOR
        return wxid is LOCAL_EDITOR or bool(self.owner_wxid and wxid == self.owner_wxid)

