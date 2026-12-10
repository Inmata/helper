"""有来源、按群隔离的知识库。模型不能决定微信身份或获得编辑权限。"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import timedelta, timezone
from pathlib import Path
from string import whitespace

from ..authorization import editor_label
from ..commands import effective_text
from ..conversation.members import MemberError, name_key, parse_aliases, parse_json_list
from ..storage.migrations import initialize_database
from ..timeutil import iso_utc
from .admin import KnowledgeAdminMixin
from ..conversation.correction_lookup import NICKNAME_DENIAL
from .corrections import VerifiedCorrections
from .learning import LearningBatch
from .proposals import event_date

KINDS = frozenset({"人工确认", "本人陈述", "他人提及", "群内玩笑", "存在争议", "语言习惯"})
GROUP_KEY = "group:本群"
GROUP_NAME = "本群"
# 群级公共记忆的自动沉淀门槛：至少 3 条去重原始消息，且来自 2 位不同成员。
GROUP_EVIDENCE_MESSAGES = 3
GROUP_EVIDENCE_SPEAKERS = 2
# 候选公共记忆 30 天没有新增有效证据后归档，内容与来源保留，管理员可恢复。
CANDIDATE_IDLE_DAYS = 30


def sanitized(value, limit=600):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise MemberError("记忆内容为空或过长")
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", value).strip()
    value = re.sub(r"(?<!\d)1[3-9]\d{9}(?!\d)", "[联系方式已省略]", value)
    value = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[邮箱已省略]", value)
    value = re.sub(r"(?<!\w)wxid_[A-Za-z0-9_]+", "[成员标识]", value)
    return value


def read_seed(path):
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("groups"), dict):
        raise MemberError("知识种子文件需要 groups 对象")
    for room, profiles in data["groups"].items():
        if not isinstance(profiles, list):
            raise MemberError("知识种子的每个群应为人物列表")
        claimed = set()
        for profile in profiles:
            if not isinstance(profile, dict):
                raise MemberError("知识种子人物应为对象")
            name_key(profile.get("name"))
            aliases, memories = profile.get("aliases", []), profile.get("memories", [])
            if not isinstance(aliases, list) or not isinstance(memories, list):
                raise MemberError("知识种子的 aliases 和 memories 应为列表")
            for alias in aliases:
                name_key(alias)
            names = {name_key(profile["name"]), *(name_key(alias) for alias in aliases)}
            if claimed & names:
                raise MemberError("知识种子中的人物主名或别名存在归属冲突")
            claimed.update(names)
            for entry in memories:
                if not isinstance(entry, dict) or entry.get("kind", "群内玩笑") not in KINDS:
                    raise MemberError("知识种子条目类别不正确")
                sanitized(entry.get("key"), 80)
                sanitized(entry.get("content"))
                tags = entry.get("tags", [])
                if not isinstance(tags, list) or len(tags) > 10:
                    raise MemberError("知识种子标签应为不超过十项的列表")
                for tag in tags:
                    sanitized(tag, 40)
    return data


class KnowledgeStore(KnowledgeAdminMixin):
    def __init__(self, members, *, display_timezone=None):
        self.members = members
        self.account = members.account
        self.learning = LearningBatch(self)
        self.corrections = VerifiedCorrections(members)
        self.display_timezone = display_timezone or "Asia/Shanghai"

    @property
    def database(self):
        """与成员库共用的数据库资源；连接、锁与事务边界都由它统一管理。"""
        return self.members.database

    @property
    def lock(self):
        """与成员库共用的可重入锁：知识写入与聊天原文不会互相撕裂。"""
        return self.members.database.lock

    def connection(self):
        """与成员库共用的唯一连接。"""
        return self.members.connection()

    def initialize(self, seed_file=None):
        """建表与自愈；迁移文件、种子和启动公告由装配方按次序调用。"""
        with self.lock:
            initialize_database(self.members.connection(), self.members.path)
            self._heal_json_columns()
            with self.members.transaction() as db:
                for entity in db.execute("""SELECT e.* FROM knowledge_entities e WHERE e.account=? AND EXISTS
                    (SELECT 1 FROM knowledge_alias_blocks b WHERE b.entity_id=e.id)""", (self.account,)).fetchall():
                    self.block_person_aliases(entity["room"], entity["id"], self.blocked_aliases(entity["id"]))
                    self.suppress_nickname_memories(entity["id"], "local-upgrade")
        if seed_file and Path(seed_file).is_file():
            self.import_seed(seed_file)

    def _heal_json_columns(self):
        """自愈手动改库导致的空串、大小写未归一或非规范 JSON 列表，并自动标记人工修订。"""
        with self.connection() as db:
            for row in db.execute("SELECT id, room, name, entity_key, aliases, wxid FROM knowledge_entities WHERE account=?",
                                  (self.account,)).fetchall():
                cleaned = [alias for alias in sorted(parse_aliases(row["aliases"])) if alias != name_key(row["name"])]
                canonical = json.dumps(cleaned, ensure_ascii=False)
                if row["aliases"] != canonical:
                    db.execute("UPDATE knowledge_entities SET aliases=?,aliases_manual=1 WHERE id=?",
                               (canonical, row["id"]))
                    if row["wxid"] and row["entity_key"].startswith("person:"):
                        self.sync_person_member(row["room"], row["id"])
            for row in db.execute("SELECT id, tags FROM knowledge_items WHERE account=?", (self.account,)).fetchall():
                cleaned_tags = parse_json_list(row["tags"])[:10]
                canonical_tags = json.dumps(cleaned_tags, ensure_ascii=False)
                if row["tags"] != canonical_tags:
                    db.execute("UPDATE knowledge_items SET tags=? WHERE id=?", (canonical_tags, row["id"]))

    def now(self):
        return iso_utc(self.members.now())

    def _room(self, room):
        if room not in self.members.groups:
            raise MemberError("这个群尚未启用知识库")

    def entity(self, room, name, *, aliases=(), pinned=False, reactivate=True):
        """人物档案只在管理员确认后建档；自动提炼、随口提及都不再自动创建。"""
        self._room(room)
        if name_key(name) == name_key(GROUP_NAME):
            # 「本群」永远落在群公共记忆主体，不再生成 person:本群。
            return self.group_entity(room)
        key = "person:" + name_key(name)
        clean = sorted({name_key(alias) for alias in aliases if len(alias.strip()) >= 2})
        with self.lock, self.connection() as db:
            existing = db.execute("SELECT * FROM knowledge_entities WHERE account=? AND room=? AND entity_key=?",
                                  (self.account, room, key)).fetchone()
            if existing is None:
                matches = [e for e in self._entities(room) if e["entity_key"].startswith("person:") and
                           name_key(name) in {name_key(e["name"]), *parse_aliases(e["aliases"])}]
                if len(matches) == 1:
                    existing = matches[0]
                    key = existing["entity_key"]
            if existing is None and not pinned:
                raise MemberError("人物档案只能由管理员确认绑定后创建；随手提到的名字不会自动建档")
            if existing and existing["status"] == "quarantined" and not reactivate:
                # 隔离人物不接受种子或自动流程的改写；只能由管理员显式恢复。
                return dict(existing)
            if existing and existing["aliases_manual"]:
                clean = parse_aliases(existing["aliases"])
            if existing:
                clean = [alias for alias in clean if alias not in self.blocked_aliases(existing["id"])]
            self.assert_person_names(room, name, clean, existing["id"] if existing else None)
            db.execute("""INSERT OR IGNORE INTO knowledge_entities
                (account,room,entity_key,name,aliases,pinned,status) VALUES(?,?,?,?,?,?,'active')""",
                (self.account, room, key, name.strip(), json.dumps(clean, ensure_ascii=False), int(pinned)))
            row = db.execute("SELECT * FROM knowledge_entities WHERE account=? AND room=? AND entity_key=?",
                             (self.account, room, key)).fetchone()
            merged = sorted(set(parse_aliases(row["aliases"])) | set(clean))
            db.execute("""UPDATE knowledge_entities SET aliases=?,pinned=MAX(pinned,?),
                status=CASE WHEN ? OR status<>'quarantined' THEN 'active' ELSE status END WHERE id=?""",
                (json.dumps(merged, ensure_ascii=False), int(pinned), int(reactivate), row["id"]))
            return dict(db.execute("SELECT * FROM knowledge_entities WHERE id=?", (row["id"],)).fetchone())

    def group_entity(self, room):
        """本群公共记忆主体；与人物档案分离，避免混入人物列表。"""
        self._room(room)
        with self.lock, self.connection() as db:
            row = db.execute("SELECT * FROM knowledge_entities WHERE account=? AND room=? AND entity_key=?",
                             (self.account, room, GROUP_KEY)).fetchone()
            if row is None:
                db.execute("""INSERT OR IGNORE INTO knowledge_entities
                    (account,room,entity_key,name,aliases,pinned,status) VALUES(?,?,?,?,'[]',1,'active')""",
                    (self.account, room, GROUP_KEY, GROUP_NAME))
                row = db.execute("SELECT * FROM knowledge_entities WHERE account=? AND room=? AND entity_key=?",
                                 (self.account, room, GROUP_KEY)).fetchone()
            return dict(row)

    def resolve_person(self, room, name):
        """只在已建档案里查；找不到或同名歧义都返回 None，绝不新建。"""
        key = name_key(name)
        with self.lock:
            self._room(room)
            matches = [e for e in self._entities(room) if e["entity_key"].startswith("person:") and
                       e["status"] == "active" and key in {name_key(e["name"]), *parse_aliases(e["aliases"])}]
            return matches[0] if len(matches) == 1 else None

    def person_profile(self, room, entity):
        """给其他成员的姓名查询使用：返回可核对的身份信息。"""
        wxid = entity["wxid"]
        return {"name": entity["name"], "aliases": parse_aliases(entity["aliases"]), "bound": bool(wxid),
                "wechat_name": self.members.safe_wechat_name(wxid, room) if wxid else None}

    def lookup_people(self, room, text, *, limit=3):
        """从当前提问里找出被提到的已建档人物，供其他成员按姓名查询身份。"""
        self._room(room)
        query = (text or "").casefold()
        if not query:
            return []
        with self.lock:
            found = []
            for entity in self._entities(room):
                if entity["status"] != "active" or not entity["entity_key"].startswith("person:"):
                    continue
                names = [entity["name"], *parse_aliases(entity["aliases"])]
                if any(len(name) >= 2 and name.casefold() in query for name in names):
                    found.append(entity)
            found.sort(key=lambda item: (not bool(item["wxid"]), len(item["name"])))
            return [self.person_profile(room, entity) for entity in found[:limit]]

    def member_entity(self, room, wxid):
        self._room(room)
        with self.lock, self.connection() as db:
            row = db.execute("SELECT * FROM knowledge_entities WHERE account=? AND room=? AND wxid=?",
                             (self.account, room, wxid)).fetchone()
            if row:
                display = self.members.display_name(wxid, room)
                if display and row["entity_key"].startswith("member:") and display != row["name"]:
                    db.execute("UPDATE knowledge_entities SET name=? WHERE id=?", (display, row["id"]))
                    row = dict(row)
                    row["name"] = display
                return dict(row)
            seen = db.execute("SELECT 1 FROM room_members WHERE account=? AND room=? AND wxid=?",
                              (self.account, room, wxid)).fetchone()
            if not seen:
                raise MemberError("这个成员还没有在本群留下记录")
            name = self.members.display_name(wxid, room) or "未绑定成员"
            db.execute("""INSERT INTO knowledge_entities(account,room,entity_key,name,wxid,status)
                VALUES(?,?,?,?,?,'active')""", (self.account, room, "member:" + wxid, name, wxid))
            return dict(db.execute("SELECT * FROM knowledge_entities WHERE account=? AND room=? AND wxid=?",
                                   (self.account, room, wxid)).fetchone())

    def _entities(self, room):
        return [dict(row) for row in self.connection().execute(
            "SELECT * FROM knowledge_entities WHERE account=? AND room=?", (self.account, room))]

    def find_entity(self, room, name):
        key = name_key(name)
        with self.lock:
            self._room(room)
            if key == name_key(GROUP_NAME):
                return self.group_entity(room)
            matches = [e for e in self._entities(room) if e["status"] == "active" and
                       key in {name_key(e["name"]), *parse_aliases(e["aliases"])}]
            # 明确绑定的称呼优先作为成员查询；不据此关联同名空间人物。
            try:
                member = self.members.resolve(name, room)
            except MemberError:
                member = None
            if member and member.wxid:
                return self.member_entity(room, member.wxid)
            if len(matches) != 1:
                raise MemberError("没有找到唯一人物，请使用更完整的名字或先绑定称呼")
            return matches[0]

    def find_person(self, room, name):
        """提到的名字只能查人物，不能按微信显示名推断身份。"""
        key = name_key(name)
        with self.lock:
            self._room(room)
            matches = [e for e in self._entities(room) if e["entity_key"].startswith("person:") and
                       e["status"] == "active" and key in {name_key(e["name"]), *parse_aliases(e["aliases"])}]
            if len(matches) != 1:
                raise MemberError("未找到唯一人物")
            return matches[0]

    def group_aliases(self, room):
        with self.lock:
            self._room(room)
            row = self.connection().execute("SELECT aliases FROM knowledge_entities WHERE account=? AND room=? AND entity_key=?",
                                            (self.account, room, GROUP_KEY)).fetchone()
            return parse_aliases(row[0]) if row else []

    def profile_candidates(self, room):
        """仅提供本群现有活动人物，供只读昵称消歧。"""
        with self.lock:
            self._room(room)
            members = {member.wxid: member for member in self.members.list_members(room) if member.wxid}
            candidates = []
            for entity in self._entities(room):
                if entity["status"] != "active" or entity["entity_key"].startswith("group:"):
                    continue
                aliases = set(parse_aliases(entity["aliases"]))
                member = members.get(entity["wxid"])
                if member:
                    aliases.update(member.aliases)
                aliases.discard(name_key(entity["name"]))
                candidates.append({"id": entity["id"], "name": entity["name"], "aliases": sorted(aliases),
                                   "is_bot": entity["wxid"] == self.account})
            return candidates

    def conversation_people(self, room, *, for_search=False, anchor=None):
        """按本群留存的发送账号整理称呼；微信名只用作查找线索。"""
        with self.lock:
            self._room(room)
            entities = {e["wxid"]: e for e in self._entities(room) if e["status"] == "active" and e["wxid"]}
            seen_sql = "SELECT wxid FROM room_members WHERE account=:account AND room=:room"
            if anchor is not None:
                seen_sql += " AND seen_after_id<:anchor"
            if for_search:
                seen_sql += " UNION SELECT wxid FROM people WHERE account=:account AND room=:room AND wxid IS NOT NULL AND wxid<>''"
            seen = self.connection().execute(seen_sql + " ORDER BY wxid", {"account": self.account, "room": room, "anchor": anchor}).fetchall()
            observed = {}
            if for_search:
                for row in self.connection().execute("""SELECT wxid,name FROM room_wechat_names WHERE account=? AND room=?
                        AND (? IS NULL OR seen_after_id<?) ORDER BY seen_after_id,rowid""", (self.account, room, anchor, anchor)):
                    observed.setdefault(row["wxid"], []).append(row["name"])
            result = []
            for row in seen:
                wxid = row["wxid"]
                if wxid == self.account:
                    continue
                entity = entities.get(wxid)
                member = self.members.find_by_wxid(wxid, room)
                name = member.display_name if member else self.members.safe_wechat_name(wxid, room)
                name = name or (entity["name"] if entity else "")
                if not name and not for_search:
                    continue
                aliases = set(parse_aliases(entity["aliases"])) if entity else set()
                if entity:
                    aliases.add(entity["name"])
                if member:
                    aliases.update((member.name, *member.aliases))
                aliases = sorted(a for a in aliases if a != name and
                                 not self.members.nickname_blocked(room, name_key(a), wxid=wxid))
                nicknames, collisions = [], []
                if for_search:
                    for nickname in observed.get(wxid) or ([self.members.wechat_name(wxid)] if anchor is None else []):
                        if nickname and not self.members.nickname_blocked(room, name_key(nickname), wxid=wxid):
                            # 已隔离的同名旧档案没有可检索的身份，不能据此否定微信记录中的唯一发言账号。
                            clash = self.members.is_impersonating_name(wxid, room, nickname, active_profiles_only=True)
                            labels = collisions if clash else nicknames
                            labels.append(nickname)
                    if anchor is not None and not member and not entity and name not in nicknames:
                        name = ""
                    if not name and nicknames:
                        name = nicknames[-1]
                result.append({"id": entity["id"] if entity else "member:" + wxid,
                               "name": name or "", "aliases": aliases, "wxid": wxid,
                               "registered": bool(member or entity), "nicknames": nicknames, "collisions": collisions})
            return result

    def profile_material(self, room, entity_id):
        """档案使用较完整资料；保留类别和原始来源时间，模型在锁外整理主题。"""
        with self.lock:
            entity = self.admin_entity(room, entity_id)
            if entity["status"] != "active":
                raise MemberError("这份人物资料当前不可查询")
            name = (self.members.display_name(entity["wxid"], room) if entity["wxid"] else None) or entity["name"]
            material = {"name": name, "aliases": parse_aliases(entity["aliases"]),
                        "as_of": self.now(), "memories": []}
            if not self.visible(entity):
                return material
            rows = self.connection().execute("""SELECT i.id,i.slot,i.kind,i.content,i.updated_at,i.revision,
                       MIN(s.source_time) AS first_source_at,MAX(s.source_time) AS last_source_at
                FROM knowledge_items i LEFT JOIN knowledge_sources s ON s.item_id=i.id
                WHERE i.account=? AND i.room=? AND i.entity_id=? AND i.epoch=? AND i.status='active'
                GROUP BY i.id ORDER BY i.manual DESC,i.updated_at DESC,i.id DESC LIMIT 200""",
                (self.account, room, entity_id, entity["epoch"])).fetchall()
            size = 0
            for row in rows:
                size += len(row["content"])
                if size > 32000:
                    break
                material["memories"].append(dict(row))
            return material

    def conversation_profile(self, room, entity_id, snapshot, *, counts=False, since=None, until=None,
                             topic="", limit=16, offset=0, recent=None, output_limit=None):
        """按同一范围统计档案类别或读取一页当前修订。人工改订另有出处。"""
        with self.lock:
            db = self.connection()
            if entity_id is None:
                row = db.execute("SELECT id FROM knowledge_entities WHERE account=? AND room=? AND entity_key=?",
                                 (self.account, room, GROUP_KEY)).fetchone()
                if not row:
                    return {} if counts else []
                entity_id = row["id"]
            entity = self.admin_entity(room, entity_id)
            if entity["status"] != "active" or not self.visible(entity):
                return {} if counts else []
            where = " FROM knowledge_items WHERE account=? AND room=? AND entity_id=? AND epoch=? AND status='active'"
            args = [self.account, room, entity_id, entity["epoch"]]
            for stamp, op in ((snapshot.anchor_time, "<="), (since, ">="), (until, "<")):
                if stamp:
                    where += " AND julianday(updated_at)" + op + "julianday(?)"
                    args.append(stamp)
            eligible = "SELECT *" + where
            if recent is not None:
                eligible += " ORDER BY updated_at DESC,id DESC LIMIT ?"
                args.append(recent)
            scope = "WITH eligible AS (" + eligible + "), matched AS (SELECT * FROM eligible"
            if topic:
                scope += " WHERE instr(lower(slot || content),lower(?))>0"
                args.append(topic)
            if output_limit is not None:
                scope += " ORDER BY updated_at DESC,id DESC LIMIT ?"
                args.append(output_limit)
            scope += ")"
            if counts:
                return {row["kind"]: row["n"] for row in db.execute(
                    scope + " SELECT kind,count(*) n FROM matched GROUP BY kind", args)}
            page = "SELECT * FROM matched ORDER BY manual DESC,updated_at DESC,id DESC LIMIT ? OFFSET ?"
            rows = db.execute(scope + ", page AS (" + page + """) SELECT i.id,i.slot,i.kind,i.content,i.updated_at,i.revision,i.manual,
                    group_concat(DISTINCT m.id) roots,max(s.source_time) last_source_at
                FROM page i LEFT JOIN knowledge_sources s ON s.item_id=i.id
                LEFT JOIN messages m ON m.id=s.message_id AND m.account=i.account AND m.room=i.room AND m.id<?
                    AND m.id>(SELECT context_floor FROM chat_buffers WHERE account=i.account AND room=i.room)
                GROUP BY i.id ORDER BY i.manual DESC,i.updated_at DESC,i.id DESC""", (*args, limit, offset, snapshot.anchor_id))
            result = []
            for row in rows:
                entry = dict(row)
                roots = entry.pop("roots")
                entry["root_ids"] = sorted(int(mid) for mid in roots.split(",")) if roots and not entry["manual"] else []
                if entry["manual"]:
                    entry["last_source_at"] = entry["updated_at"]
                result.append(entry)
            return result

    def link(self, room, wxid, name, editor, *, create_if_missing=False, replace=False):
        if not self.members.is_admin(editor):
            raise MemberError("只有管理员可以关联人物")
        from ..messaging.text import validate_mentions
        validate_mentions(room, [wxid])
        with self.lock:
            self._room(room)
            now = self.now()
            with self.connection() as db:
                db.execute("""INSERT INTO room_members(account,room,wxid,first_seen,last_seen) VALUES(?,?,?,?,?)
                    ON CONFLICT(account,room,wxid) DO UPDATE SET first_seen=COALESCE(room_members.first_seen,excluded.first_seen)""",
                    (self.account, room, wxid, now, now))
            # 关联目标只取人物档案，不按刚绑定的同名微信昵称替换。
            token = str(name).strip()
            if token.startswith("#") and token[1:].isdigit():
                matches = [e for e in self._entities(room) if e["entity_key"].startswith("person:") and e["id"] == int(token[1:])]
            else:
                key = name_key(token)
                matches = [e for e in self._entities(room) if e["entity_key"].startswith("person:") and
                           key in {name_key(e["name"]), *parse_aliases(e["aliases"])}]
            if not matches and create_if_missing:
                matches = [self.entity(room, token, pinned=True)]
            if len(matches) != 1:
                raise MemberError("请指定唯一的已有空间人物或高频人物")
            target = matches[0]
            if target["wxid"] and target["wxid"] != wxid:
                if not replace:
                    raise MemberError("该人物已关联其他 ID，未修改原关联")
            old = self.member_entity(room, wxid)
            if old["id"] == target["id"]:
                with self.connection():
                    self.sync_person_member(room, target["id"])
                return self.member_entity(room, wxid)
            if old["entity_key"].startswith("person:"):
                if not replace:
                    raise MemberError("该成员已关联另一人物，请先核对，不能自动合并")
            with self.connection() as db:
                previous_target_wxid = target["wxid"]
                if old["entity_key"].startswith("person:"):
                    db.execute("UPDATE knowledge_entities SET wxid=NULL WHERE id=?", (old["id"],))
                    self.sync_person_member(room, old["id"], previous_wxid=wxid)
                else:
                    for item in db.execute("SELECT * FROM knowledge_items WHERE entity_id=?", (old["id"],)).fetchall():
                        conflict = db.execute("SELECT 1 FROM knowledge_items WHERE entity_id=? AND slot=?",
                                              (target["id"], item["slot"])).fetchone()
                        slot = item["slot"] + f"（成员记录{item['id']}）" if conflict else item["slot"]
                        active_epoch = item["epoch"] == old["epoch"]
                        db.execute("UPDATE knowledge_items SET entity_id=?,slot=?,epoch=?,status=? WHERE id=?",
                                   (target["id"], slot, target["epoch"] if active_epoch else -item["id"],
                                    item["status"] if active_epoch else "archived", item["id"]))
                    db.execute("UPDATE OR IGNORE knowledge_mentions SET entity_id=? WHERE entity_id=?", (target["id"], old["id"]))
                    db.execute("DELETE FROM knowledge_mentions WHERE entity_id=?", (old["id"],))
                    db.execute("UPDATE OR REPLACE member_styles SET entity_id=? WHERE entity_id=?", (target["id"], old["id"]))
                    self.transfer_alias_blocks(old["id"], target["id"])
                    db.execute("DELETE FROM knowledge_entities WHERE id=?", (old["id"],))
                db.execute("UPDATE knowledge_entities SET wxid=?,pinned=1 WHERE id=?", (wxid, target["id"]))
                denied = {fact.object_key for fact in self.corrections.list(room) if fact.relation == NICKNAME_DENIAL
                          and fact.subject_key == "member:" + wxid and fact.object_key and fact.status == "active"}
                self.block_person_aliases(room, target["id"], denied | self.blocked_aliases(target["id"]))
                self.sync_person_member(room, target["id"], previous_wxid=previous_target_wxid)
                self.suppress_nickname_memories(target["id"], editor_label(editor))
                self.entity_audit(room, target["id"], editor, "link", target, {"wxid": wxid, "member_entity": old["id"]})
            return self.member_entity(room, wxid)

    def speaker_profile(self, room, wxid):
        self._room(room)
        with self.lock:
            entity = self.member_entity(room, wxid)
            wechat = self.members.safe_wechat_name(wxid, room)
            if entity["entity_key"].startswith("person:"):
                return {
                    "bound": True,
                    "name": entity["name"],
                    "aliases": parse_aliases(entity["aliases"]),
                    "wechat_name": wechat,
                }
            safe_name = self.members.safe_wechat_name(wxid, room)
            return {
                "bound": False,
                "name": safe_name or "群友",
                "aliases": [],
                "wechat_name": safe_name,
            }

    def put(self, room, entity_id, slot, kind, content, *, tags=(), sources=(), origin=None, expected_epoch=None):
        """自动写入只更新非人工、非遗忘条目；调用方负责事务边界。"""
        self._room(room)
        slot, content = sanitized(slot, 80), sanitized(content)
        if kind not in KINDS:
            raise MemberError("未知知识类别")
        if not isinstance(tags, (list, tuple)) or len(tags) > 10:
            raise MemberError("知识标签应为不超过十项的列表")
        tags = [sanitized(tag, 40) for tag in tags]
        db = self.connection()
        entity = db.execute("SELECT * FROM knowledge_entities WHERE id=? AND account=? AND room=?",
                            (entity_id, self.account, room)).fetchone()
        if not entity:
            raise MemberError("知识人物不属于当前群")
        if entity["status"] == "quarantined":
            return None
        if expected_epoch is not None and entity["epoch"] != expected_epoch:
            return None
        if origin and origin.startswith("seed:") and entity["epoch"]:
            return None
        if sources and any(source["id"] <= entity["learning_floor"] for source in sources):
            return None
        if self.blocked_nickname_in(entity_id, content):
            return None
        old = db.execute("SELECT * FROM knowledge_items WHERE account=? AND room=? AND entity_id=? AND epoch=? AND slot=?",
                         (self.account, room, entity_id, entity["epoch"], slot)).fetchone()
        if old and (old["manual"] or old["status"] == "forgotten"):
            return old["id"]
        if old:
            # 不把相反说法悄悄覆盖；保留版本为另一条可见的争议记录。
            if old["content"] != content and old["kind"] != "语言习惯":
                slot = slot[:60] + "#" + hashlib.sha256(content.encode()).hexdigest()[:10]
                kind = "存在争议" if kind != "群内玩笑" else kind
        # 群级自动记忆先落候选，攒够跨成员证据才对外生效；已生效的旧条目不会被重新降级。
        status = "candidate" if entity["entity_key"].startswith("group:") else "active"
        now = self.now()
        db.execute("""INSERT INTO knowledge_items(account,room,entity_id,slot,kind,content,tags,updated_at,epoch,status)
            VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(account,room,entity_id,epoch,slot) DO UPDATE SET
            content=excluded.content,tags=excluded.tags,updated_at=excluded.updated_at,
            revision=knowledge_items.revision+1 WHERE knowledge_items.manual=0 AND knowledge_items.status='active'
            AND (knowledge_items.content<>excluded.content OR knowledge_items.tags<>excluded.tags)""",
            (self.account, room, entity_id, slot, kind, content, json.dumps(tags, ensure_ascii=False), now,
             entity["epoch"], status))
        item_id = db.execute("SELECT id FROM knowledge_items WHERE account=? AND room=? AND entity_id=? AND epoch=? AND slot=?",
                             (self.account, room, entity_id, entity["epoch"], slot)).fetchone()[0]
        added_messages = set()
        for source in sources:
            inserted = db.execute("INSERT OR IGNORE INTO knowledge_sources VALUES(?,?,?,?,?)",
                                  (item_id, "message:" + str(source["id"]), source["id"], source["sender_id"],
                                   source["received_at"]))
            if inserted.rowcount:
                added_messages.add(source["id"])
        if origin:
            db.execute("INSERT OR IGNORE INTO knowledge_sources VALUES(?,?,NULL,NULL,?)", (item_id, origin, now))
        if added_messages and entity["entity_key"].startswith("group:"):
            self._refresh_group_item(db, item_id, added_messages, now)
        return item_id

    def _refresh_group_item(self, db, item_id, added_messages, now):
        """群级自动记忆只有攒够跨成员证据才对外可见，否则留在候选中。"""
        row = db.execute("SELECT status FROM knowledge_items WHERE id=?", (item_id,)).fetchone()
        if row is None or row["status"] not in ("candidate", "archived"):
            return
        evidence = self.group_evidence(db, item_id)
        if added_messages.intersection(evidence):
            db.execute("""UPDATE knowledge_items SET updated_at=?,revision=revision+1,status='candidate'
                WHERE id=?""", (now, item_id))
        elif row["status"] == "archived":
            return
        if len(evidence) >= GROUP_EVIDENCE_MESSAGES and len(set(evidence.values())) >= GROUP_EVIDENCE_SPEAKERS:
            db.execute("UPDATE knowledge_items SET status='active' WHERE id=?", (item_id,))

    @staticmethod
    def group_evidence(db, item_id):
        """根据群聊原文排除复读，即使模型漏引首发消息。"""
        rows = db.execute("""SELECT m.id,m.text,m.sender_id FROM knowledge_sources s
            JOIN knowledge_items i ON i.id=s.item_id
            JOIN messages m ON m.id=s.message_id AND m.account=i.account AND m.room=i.room
            WHERE s.item_id=:item AND m.bot_generated=0 AND m.is_self=0 AND m.context_kind<>'forwarded'
            AND NOT EXISTS (
                SELECT 1 FROM messages earlier
                WHERE earlier.account=m.account AND earlier.room=m.room AND earlier.id<m.id
                AND earlier.bot_generated=0 AND earlier.is_self=0 AND earlier.context_kind<>'forwarded'
                AND trim(earlier.text,:padding)=trim(m.text,:padding)
            )""", {"item": item_id, "padding": whitespace + "\u3000"})
        return {row["id"]: row["sender_id"] for row in rows if effective_text(row["text"])}

    def archive_stale_candidates(self, room, *, days=CANDIDATE_IDLE_DAYS):
        """候选公共记忆长期没有新增有效证据后归档，内容和来源保留。"""
        self._room(room)
        cutoff = iso_utc(self.members.now() - timedelta(days=days))
        with self.lock, self.connection() as db:
            rows = db.execute("""SELECT id FROM knowledge_items WHERE account=? AND room=?
                AND status='candidate' AND replace(updated_at,'+00:00','Z')<?""",
                (self.account, room, cutoff)).fetchall()
            for row in rows:
                db.execute("UPDATE knowledge_items SET status='archived',revision=revision+1 WHERE id=?", (row["id"],))
            return len(rows)

    def import_seed(self, path):
        data = read_seed(path)
        digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]
        for room, profiles in data["groups"].items():
            if room not in self.members.groups:
                continue
            for profile in profiles:
                profile_key = name_key(profile["name"])
                claimed_elsewhere = set()
                for row in self._entities(room):
                    if not row["entity_key"].startswith("person:"):
                        continue
                    row_names = {name_key(row["name"]), *parse_aliases(row["aliases"])}
                    if profile_key in row_names:
                        continue
                    claimed_elsewhere.update(row_names)
                seed_aliases = [alias for alias in profile.get("aliases", []) if name_key(alias) not in claimed_elsewhere]
                entity = self.entity(room, profile["name"], aliases=seed_aliases, pinned=True, reactivate=False)
                if entity.get("status") == "quarantined":
                    continue
                with self.lock, self.connection():
                    for entry in profile.get("memories", []):
                        kind = entry.get("kind", "群内玩笑")
                        item_id = self.put(room, entity["id"], entry["key"], kind, entry["content"],
                                           tags=entry.get("tags", []), origin="seed:" + digest + ":" + entry["key"])
                        if not item_id:
                            continue
                        # 种子是管理员维护的内容，但不得覆盖 /忘记 或已归档的人工结果。
                        row = self.connection().execute("SELECT manual,status FROM knowledge_items WHERE id=?",
                                                 (item_id,)).fetchone()
                        if row and not row["manual"] and row["status"] not in ("forgotten", "archived"):
                            self.connection().execute("UPDATE knowledge_items SET manual=1,status='active' WHERE id=?",
                                               (item_id,))

    def cursor(self, room):
        self._room(room)
        return self.learning.cursor(room)

    def confirm_nickname_denial(self, room, entity, fields, correction_id, *, persist=False):
        alias = fields["object_key"]
        if alias == name_key(entity["name"]):
            raise MemberError("请先确认人物的正式称呼，再停用此前的主名")
        with self.members.transaction():
            number = self.corrections.record(room, fields, correction_id)
            if number is not None and self.corrections.denies_nickname(room, fields["subject_key"], alias):
                if persist:
                    self.corrections.append_nickname_revision(room, fields, correction_id, person_key=entity["entity_key"])
                self.block_person_aliases(room, entity["id"], {alias}, editor="nickname-correction", invalidate=False)
                self.suppress_nickname_memories(entity["id"], "nickname-correction")
            return number

    def replay_nickname_revisions(self, revisions):
        pending = 0
        with self.members.transaction() as db:
            subjects = {}
            for row in revisions:
                room, fields = row["room"], row["fields"]
                if row["account"] != self.account or room not in self.members.groups:
                    continue
                number = self.corrections.record(room, fields, row["correction_id"])
                if row["revoke"] and number is not None:
                    self.corrections.revoke(room, number, persist=False)
                if row["person_key"]:
                    subjects[(room, fields["subject_key"], fields["object_key"])] = row["person_key"]
            for (room, subject, alias), person_key in subjects.items():
                if not self.corrections.denies_nickname(room, subject, alias):
                    continue
                people = db.execute("""SELECT * FROM knowledge_entities WHERE account=? AND room=?
                    AND (wxid=? OR (entity_key=? AND wxid IS NULL))""",
                                    (self.account, room, subject.removeprefix("member:"), person_key)).fetchall()
                if len(people) != 1 or alias == name_key(people[0]["name"]):
                    pending += 1
                    continue
                self.block_person_aliases(room, people[0]["id"], {alias})
                self.suppress_nickname_memories(people[0]["id"], "nickname-correction")
        return pending

    def batch(self, room, limit=50):
        """按游标取下一批原文；实现在 ``memory.learning``。"""
        return self.learning.batch(room, limit)

    def advance(self, room, cursor):
        """兼容入口；学习批次内部由 ``learning.commit`` 与写入同一事务推进。"""
        return self.learning.commit({"room": room, "generation": self.learning.generation(room)},
                                     cursor=cursor)

    def error(self, room, text):
        self.learning.record_error(room, text)

    def item_id_by_slot(self, room, entity_id, epoch, slot):
        """按槽位取现行条目编号；没有时返回 None。"""
        with self.lock:
            row = self.connection().execute(
                "SELECT id FROM knowledge_items WHERE entity_id=? AND epoch=? AND slot=?",
                (entity_id, epoch, slot)).fetchone()
            return row["id"] if row else None

    def entity_edits(self, room, entity_id, *, page=1, per_page=5):
        """人物操作记录，按时间倒序分页。"""
        with self.lock:
            return self.connection().execute(
                """SELECT action,previous,replacement,edited_at FROM knowledge_entity_edits
                   WHERE account=? AND room=? AND entity_id=? ORDER BY id DESC LIMIT ? OFFSET ?""",
                (self.account, room, entity_id, per_page, (page - 1) * per_page)).fetchall()

    def candidate_items(self, room, *, page=1, per_page=10):
        """待沉淀的候选公共记忆，按更新时间倒序分页。"""
        with self.lock:
            return self.connection().execute(
                """SELECT i.id,i.slot,i.kind,i.content,i.updated_at,e.name
                   FROM knowledge_items i JOIN knowledge_entities e ON e.id=i.entity_id
                   WHERE i.account=? AND i.room=? AND i.status='candidate'
                   ORDER BY i.updated_at DESC LIMIT ? OFFSET ?""",
                (self.account, room, per_page, (page - 1) * per_page)).fetchall()

    def item_sources(self, item_id, *, page=1, per_page=10):
        """条目来源，按来源时间倒序分页。"""
        with self.lock:
            return self.connection().execute(
                """SELECT origin,message_id,source_time FROM knowledge_sources
                   WHERE item_id=? ORDER BY source_time DESC LIMIT ? OFFSET ?""",
                (item_id, per_page, (page - 1) * per_page)).fetchall()

    def item_edits(self, item_id, *, page=1, per_page=10):
        """条目修订记录，按时间倒序分页。"""
        with self.lock:
            return self.connection().execute(
                """SELECT action,previous,replacement,edited_at FROM knowledge_edits
                   WHERE item_id=? ORDER BY id DESC LIMIT ? OFFSET ?""",
                (item_id, per_page, (page - 1) * per_page)).fetchall()

    def visible(self, entity):
        with self.lock:
            if entity.get("status") == "quarantined":
                return False
            if entity["pinned"] or entity["wxid"]:
                return True
            row = self.connection().execute("SELECT COUNT(*),COUNT(DISTINCT speaker_id) FROM knowledge_mentions WHERE entity_id=? AND message_id>?",
                                     (entity["id"], entity["learning_floor"])).fetchone()
            return row[0] >= 3 and row[1] >= 2

    def clear_error(self, room):
        self.learning.clear_error(room)

    def search(self, room, query, *, limit=8, char_limit=4000, entity_id=None):
        self._room(room)
        with self.lock:
            entities = {e["id"]: e for e in self._entities(room)}
            query = query.casefold().strip()
            tokens = set(re.findall(r"[a-z0-9]{2,}", query))
            for phrase in re.findall(r"[\u4e00-\u9fff]{2,}", query):
                tokens.update(phrase[index:index+2] for index in range(len(phrase)-1))
            ranked = []
            for row in self.connection().execute("SELECT * FROM knowledge_items WHERE account=? AND room=? AND status='active'",
                                         (self.account, room)):
                entity = entities.get(row["entity_id"])
                if entity is None or entity["status"] != "active" or row["epoch"] != entity["epoch"]:
                    continue
                if (entity_id is not None and entity["id"] != entity_id) or not self.visible(entity):
                    continue
                aliases = [name_key(entity["name"]), *parse_aliases(entity["aliases"])]
                score = 100 if entity_id == entity["id"] else 0
                score += 30 * sum(len(alias) >= 2 and alias in query for alias in aliases)
                score += 8 * sum(tag.casefold() in query for tag in parse_json_list(row["tags"]))
                score += sum(token in row["content"].casefold() for token in tokens)
                if query and query in row["content"].casefold():
                    score += 20
                if not query:
                    score += 1
                if score:
                    ranked.append((score, row))
            ranked.sort(key=lambda pair: (pair[0], pair[1]["manual"], pair[1]["updated_at"], pair[1]["id"]), reverse=True)
            result, size = [], 0
            for _, row in ranked:
                entity = entities[row["entity_id"]]
                name = entity["name"]
                if entity["wxid"] and not entity["entity_key"].startswith(("person:", "group:")):
                    name = self.members.display_name(entity["wxid"], room) or name
                length = len(row["content"]) + len(name) + 80
                if size + length <= char_limit:
                    item = dict(row)
                    item["name"] = name
                    item["scope"] = "group" if entity["entity_key"].startswith("group:") else "person"
                    item["sources"] = [dict(source) for source in self.connection().execute(
                        "SELECT origin,message_id,source_time FROM knowledge_sources WHERE item_id=? ORDER BY source_time DESC LIMIT 3",
                        (row["id"],))]
                    result.append(item)
                    size += length
                if len(result) >= limit:
                    break
            return result

    def edit(self, room, item_id, editor, *, content=None, forget=False):
        with self.lock, self.connection() as db:
            row = db.execute("""SELECT i.*,e.wxid FROM knowledge_items i JOIN knowledge_entities e ON e.id=i.entity_id
                WHERE i.id=? AND i.account=? AND i.room=?""", (item_id, self.account, room)).fetchone()
            if row is None:
                raise MemberError("本群没有这条记忆")
            self.require_editor(editor)
            current = db.execute("SELECT epoch FROM knowledge_entities WHERE id=?", (row["entity_id"],)).fetchone()[0]
            if row["epoch"] != current:
                raise MemberError("这是清空前的历史条目，请先使用记忆恢复命令")
            replacement = row["content"] if forget else sanitized(content)
            if not forget and self.blocked_nickname_in(row["entity_id"], replacement):
                raise MemberError("这条记忆包含已纠正的称呼，请先核对称呼归属")
            db.execute("""UPDATE knowledge_items SET content=?,status=?,manual=1,revision=revision+1,
                kind=CASE WHEN ? OR kind IN ('群内玩笑','语言习惯') THEN kind ELSE '人工确认' END,updated_at=? WHERE id=?""",
                (replacement, "forgotten" if forget else "active", int(forget), self.now(), item_id))
            # 同主题自动生成的争议变体一起停用，避免遗忘后又从变体中取回。
            db.execute("UPDATE knowledge_items SET status='forgotten',manual=1 WHERE entity_id=? AND epoch=? AND substr(slot,1,?)=? AND id<>?",
                       (row["entity_id"], current, len(row["slot"]) + 1, row["slot"] + "#", item_id))
            db.execute("INSERT INTO knowledge_edits(item_id,editor,action,previous,replacement,edited_at) VALUES(?,?,?,?,?,?)",
                       (item_id, editor_label(editor), "forget" if forget else "correct", row["content"], replacement, self.now()))
            db.execute("UPDATE chat_buffers SET generation=generation+1 WHERE account=? AND room=?", (self.account, room))

    def style(self, room, wxid):
        with self.lock:
            entity = self.member_entity(room, wxid)
            row = self.connection().execute("SELECT * FROM member_styles WHERE entity_id=?", (entity["id"],)).fetchone()
            item = self.connection().execute("SELECT content FROM knowledge_items WHERE entity_id=? AND epoch=? AND slot='表达习惯' AND status='active'",
                                      (entity["id"], entity["epoch"])).fetchone()
            return {"description": item[0], "sample_count": row["sample_count"]} if row and item else None

    def learning_context(self, room, speakers, *, semantic=False):
        """给提炼器现有主题名，帮助复用稳定key；不提供微信ID。"""
        with self.lock:
            context = []
            for entity in self._entities(room):
                if entity["status"] == "quarantined":
                    continue
                if entity["wxid"] and entity["wxid"] not in speakers:
                    if not entity["pinned"]:
                        continue
                if not entity["wxid"] and not entity["pinned"] and not self.visible(entity):
                    continue
                db = self.connection()
                fields = "id,slot AS key,status,manual,kind,content" if semantic else "slot AS key,status,manual"
                topics = [dict(row) for row in db.execute(
                    "SELECT " + fields + " FROM knowledge_items WHERE entity_id=? AND epoch=? "
                    "ORDER BY manual DESC,id DESC LIMIT 8", (entity["id"], entity["epoch"]))]
                if semantic:
                    for topic in topics:
                        if topic["manual"] or topic["status"] in ("forgotten", "archived"):
                            # 禁止把删掉的内容和来源再送给学习模型。
                            topic.pop("content", None)
                        elif (stamp := event_date(topic["key"], topic["content"])):
                            topic["event_date"] = stamp
                context.append({"name": entity["name"], "aliases": parse_aliases(entity["aliases"]),
                                "speaker": speakers.get(entity["wxid"]), "topics": topics,
                                "learning_after_message_id": entity["learning_floor"]})
            return context[:40]

    def status(self):
        with self.lock:
            return {"active_memories": self.connection().execute("SELECT COUNT(*) FROM knowledge_items WHERE account=? AND status='active'",
                                                         (self.account,)).fetchone()[0],
                    "candidate_memories": self.connection().execute("SELECT COUNT(*) FROM knowledge_items WHERE account=? AND status='candidate'",
                                                            (self.account,)).fetchone()[0],
                    "quarantined_people": self.connection().execute("""SELECT COUNT(*) FROM knowledge_entities
                        WHERE account=? AND status='quarantined'""", (self.account,)).fetchone()[0],
                    "learning": [dict(row) for row in self.connection().execute(
                        "SELECT room,cursor_id,updated_at,last_error FROM memory_cursors WHERE account=?", (self.account,))]}
