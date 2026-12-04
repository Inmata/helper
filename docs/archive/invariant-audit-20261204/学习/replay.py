"""在冻结副本旁用合成数据核对学习、历史与迁移。"""
import json
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import mkdtemp
from threading import Event, Thread

OUT = Path(__file__).resolve().parent
sys.path.insert(0, str(OUT.parent / "现场"))
from wxbot_framework.app.bootstrap import _load_knowledge_data
from wxbot_framework.app.upgrades import apply_upgrade
from wxbot_framework.conversation.correction_lookup import NICKNAME_DENIAL
from wxbot_framework.conversation.context_tools import ContextToolError
from wxbot_framework.conversation.evidence_tools import ConversationEvidence
from wxbot_framework.conversation.history_query import HistoryQuery
from wxbot_framework.conversation.members import MemberError, MemberStore
from wxbot_framework.conversation.room_state import RoomStateStore
from wxbot_framework.integrations.llm import LLMError
from wxbot_framework.memory.knowledge import KnowledgeStore
from wxbot_framework.memory.worker import MemoryWorker
from wxbot_framework.messaging.message import Message
from wxbot_framework.storage.migrations import BASE_SCHEMA, MEMORY_SCHEMA

群, 他群 = "123@chatroom", "456@chatroom"
本号, 他号, 甲, 乙 = "wxid_robot", "wxid_another", "wxid_alpha", "wxid_beta"
时刻 = datetime(2026, 10, 10, 15, 59, 59, tzinfo=timezone.utc)
结果 = []


def 写入(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


class 场景:
    def __init__(self, folder, *, daily=False, open_now=True):
        self.path = folder / "成员.json"
        self.dbpath = folder / "合成.sqlite3"
        写入(self.path, dict(database_file=self.dbpath.name, history_enabled=True, daily_clear=daily,
                            groups={群: [], 他群: []}))
        self.now = 时刻
        self.sequence = 0
        self.stores = []
        if open_now:
            self.members, self.knowledge = self.open()

    def open(self, account=本号):
        members = MemberStore(self.path, account, now=lambda: self.now)
        self.stores.append(members)
        members.initialize()
        knowledge = KnowledgeStore(members)
        knowledge.initialize()
        return members, knowledge

    def say(self, text, sender=甲, room=群, *, members=None, **kw):
        members = members or self.members
        self.sequence += 1
        message = Message(text, room, sender_id=sender, is_group=True, session_id="合成连接",
                          sequence=self.sequence, **kw)
        assert members.record(message)
        return message, members.message_id(message)

    def close(self):
        for store in reversed(self.stores):
            store.close()


class 合成模型:
    def __init__(self, *slots, source=None):
        self.slots, self.source = slots, source

    def complete_json(self, system, user, **options):
        message = json.loads(user)["messages"][0]
        return {"entities": [], "memories": [
            dict(subject_type="speaker", subject=message["speaker"], key=slot, kind="本人陈述",
                 content="我喜欢种花", tags=[], message_ids=[self.source or message["id"]])
            for slot in self.slots]}


@contextmanager
def 捕获(error):
    try:
        yield
    except error:
        return
    raise AssertionError(f"预期抛出 {error.__name__}")


def 计数(kb, *tables):
    return tuple(kb.connection().execute("SELECT count(*) FROM " + table).fetchone()[0] for table in tables)


def 核心事务(s):
    _, mid = s.say("我喜欢种花")
    k = s.knowledge
    db = k.connection()
    entity = k.member_entity(群, 甲)
    snap = k.learning.snapshot(群)
    row, = k.batch(群)
    item = (entity, "爱好", "本人陈述", "我喜欢种花", [], [row], entity["epoch"])
    tables = ("knowledge_items", "knowledge_sources", "knowledge_mentions", "memory_cursors")
    db.execute("""CREATE TEMP TRIGGER 拒绝游标 BEFORE INSERT ON memory_cursors
                  BEGIN SELECT RAISE(ABORT,'合成游标故障'); END""")
    with 捕获(sqlite3.IntegrityError):
        k.learning.commit(snap, items=[item], mentions=[(entity["id"], mid, 甲)], cursor=mid)
    assert 计数(k, *tables) == (0, 0, 0, 0)
    db.execute("DROP TRIGGER 拒绝游标")
    with 捕获(RuntimeError), k.database.transaction():
        assert k.learning.commit(snap, items=[item], mentions=[(entity["id"], mid, 甲)], cursor=mid)
        raise RuntimeError("合成外层故障")
    assert 计数(k, *tables) == (0, 0, 0, 0)
    assert not k.learning.commit(snap, cursor=mid, valid=lambda: False)
    assert k.learning.commit(snap, items=[item], mentions=[(entity["id"], mid, 甲)], cursor=mid)
    assert k.learning.commit(snap, cursor=0)
    assert k.cursor(群) == mid and 计数(k, *tables) == (1, 1, 1, 1)
    s.members.close()
    members, reopened = s.open()
    assert reopened.cursor(群) == mid and 计数(reopened, *tables) == (1, 1, 1, 1)
    members.reset_context(群)
    assert not reopened.learning.commit(snap, cursor=mid + 20) and reopened.cursor(群) == mid
    return "游标触发器与外层异常均回滚四表；取消零写入，重试与重开均保留游标"


def 学习预写(s):
    s.say("我喜欢种花")
    k = s.knowledge
    assert 计数(k, "knowledge_entities") == (0,)
    worker = MemoryWorker(k, 合成模型("兴趣", source=9999))
    with 捕获(LLMError):
        worker.process(群, k.batch(群))
    assert 计数(k, "knowledge_entities") == (0,)
    db = k.connection()
    db.execute("""CREATE TEMP TRIGGER 拒绝资料 BEFORE INSERT ON knowledge_items
                  BEGIN SELECT RAISE(ABORT,'合成资料故障'); END""")
    worker = MemoryWorker(k, 合成模型("兴趣"))
    with 捕获(sqlite3.IntegrityError):
        worker.process(群, k.batch(群))
    assert 计数(k, "knowledge_entities", "knowledge_items") == (1, 0) and k.cursor(群) == 0
    s.members.close()
    _, k = s.open()
    assert 计数(k, "knowledge_entities", "knowledge_items") == (1, 0)
    return "无效来源零写入；合法资料写失败后重开仍有主体，条目与游标为空"


def 清空游标(s):
    _, first = s.say("第一条合成发言")
    k = s.knowledge
    MemoryWorker(k, 合成模型()).process(群, k.batch(群))
    assert k.cursor(群) == first
    assert s.members.clear(群) == 1
    _, after = s.say("清空后第一条合成发言")
    assert after == first and k.batch(群) == []
    s.members.close()
    _, k = s.open()
    assert k.cursor(群) == first and k.batch(群) == []
    return f"首次学习游标={first}，清空后原话编号={after}，重开后仍取不到新原话"


def 表达习惯(s):
    _, first = s.say("第一条合成发言")
    _, second = s.say("第二条合成发言")
    k = s.knowledge
    entity = k.member_entity(群, 甲)
    old, new = k.batch(群)
    generation = k.learning.generation(群)
    db = k.connection()
    db.execute("""CREATE TEMP TRIGGER 拒绝习惯 BEFORE INSERT ON member_styles
                  BEGIN SELECT RAISE(ABORT,'合成水位故障'); END""")
    with 捕获(sqlite3.IntegrityError):
        k.learning.save_style(群, entity, [new], generation=generation, description="短句")
    assert 计数(k, "knowledge_items", "knowledge_sources", "member_styles") == (0, 0, 0)
    db.execute("DROP TRIGGER 拒绝习惯")
    assert k.learning.save_style(群, entity, [new], generation=generation, description="短句")
    assert db.execute("SELECT last_message_id FROM member_styles").fetchone()[0] == second
    assert k.learning.save_style(群, entity, [old], generation=generation, description="长句")
    assert db.execute("SELECT last_message_id FROM member_styles").fetchone()[0] == first
    return f"水位写失败回滚，随后同代新旧样本先后提交，样本水位从 {second} 降至 {first}"


def 历史隔离(s):
    other, other_k = s.open(他号)
    s.members.register("同名甲", 群, 甲)
    s.members.register("同名甲", 他群, 乙)
    other.register("同名甲", 群, 乙)
    _, old = s.say("甲的旧原话")
    s.say("乙的原话", 乙)
    s.say("其他群原话", 乙, 他群)
    s.say("其他账号原话", 乙, members=other)
    assert s.members.resolve("同名甲", 群).wxid == 甲
    assert s.members.resolve("同名甲", 他群).wxid == other.resolve("同名甲", 群).wxid == 乙
    assert s.knowledge.member_entity(群, 甲)["id"] != other_k.member_entity(群, 乙)["id"]
    s.members.reset_context(群)
    s.now += timedelta(seconds=2)
    _, new = s.say("甲的新原话")
    anchor, anchor_id = s.say("合成问题", 乙)
    s.say("锚后原话")
    snapshot = s.members.conversation_snapshot(anchor)
    normal = HistoryQuery(s.members, snapshot, sender=甲)
    retained = HistoryQuery(s.members, snapshot, sender=甲, retained=True)
    assert normal.rows("SELECT count(*) n FROM matched")[0]["n"] == 1
    assert [r["id"] for r in normal.page("latest", 100, 0)] == [new]
    assert sum(retained.distribution().values()) == 2
    for order in ("latest", "earliest", "spread", "volume"):
        for limit in (1, 2, 7):
            rows = retained.page(order, limit, 0)
            assert all(r["account"] == 本号 and r["room"] == 群 and r["sender_id"] == 甲
                       and r["id"] < anchor_id and r["id"] in (old, new) for r in rows)
    assert [r["id"] for r in HistoryQuery(s.members, snapshot, sender=甲, retained=True,
                                         since=时刻, until=s.now).page("earliest", 2, 0)] == [old]
    assert [r["id"] for r in HistoryQuery(s.members, snapshot, sender=甲, retained=True,
                                         since=s.now).page("earliest", 2, 0)] == [new]
    evidence = ConversationEvidence(s.members, s.knowledge, snapshot, anchor, history_request="person")
    stats = evidence.history_stats(person="同名甲")
    first = evidence.search_messages(person="同名甲", order="earliest", limit=1)
    assert stats["总条数"] == first["匹配总数"] == 2
    assert first["消息"][0]["消息编号"] == old
    next_page = evidence.search_messages(cursor=first["下一页"], limit=7)
    assert [item["消息编号"] for item in next_page["消息"]] == [new]
    source = first["消息"][0]["来源编号"]
    original = evidence.read_context(source, neighbors=1)
    assert original["焦点"]["消息编号"] == old
    assert [item["消息编号"] for item in original["前后文"]] == [new]
    assert s.members.clear(群) == 5
    with 捕获(ContextToolError):
        evidence.read_context(source, neighbors=0)
    assert retained.page("latest", 10, 0) == []
    return "两账号两群两成员；四排序×三限额；上下界、上下文重置及物理清空均经真库验证"


def 翻页并发(s):
    _, mid = s.say("甲的第一句")
    _, last = s.say("甲的第二句")
    anchor, _ = s.say("合成问题", 乙)
    query = HistoryQuery(s.members, s.members.conversation_snapshot(anchor), sender=甲)
    go, ended = Event(), Event()

    def writer():
        if go.wait(5):
            s.members.reset_context(群)
            s.say("重置后新消息")
            ended.set()

    thread = Thread(target=writer)
    thread.start()
    try:
        count = query.rows("SELECT count(*) n FROM matched")[0]["n"]
        first = query.page("earliest", 1, 0)
        go.set()
        assert ended.wait(5)
        second = query.page("earliest", 1, 1)
    finally:
        go.set()
        thread.join(5)
    assert count == 2 and first[0]["id"] == mid < last and second == []
    return "读计数=2、读第一页=1、另一线程重置并新增、读第二页=0；锚后新增未泄漏"


def 同名消歧(s):
    s.members.register("登记姓名", 群, 甲)
    s.say("甲的原话", 甲)
    s.say("乙的原话", 乙, data={"sender_wechat_name": "登记姓名"})
    anchor, _ = s.say("请查登记姓名的原话", 甲)
    evidence = ConversationEvidence(s.members, s.knowledge, s.members.conversation_snapshot(anchor), anchor)
    match = evidence.find_people("登记姓名")
    assert match["状态"] == "需要消歧" and len(match["候选"]) == 2, match
    assert evidence.search_messages(person="登记姓名", order="latest", limit=1)["消息"] == []
    return "一名登记者和一名同名观察账号，实际取材入口返回待消歧与零原话"


def 修订字段(alias="旧称", message_id=1):
    return dict(scope="本群", subject_key="member:" + 甲, subject="正式姓名", relation=NICKNAME_DENIAL,
                object_key=alias, kind="状态", statement="本人停用旧称", names=("正式姓名",), phrases=(),
                effective_on="2026-10-10", observed_on="2026-10-10", source={"消息编号": message_id})


def 修订日志(s):
    k = s.knowledge
    entity = k.entity(群, "正式姓名", aliases=["旧称"], pinned=True)
    with 捕获(RuntimeError), k.database.transaction():
        assert k.confirm_nickname_denial(群, entity, 修订字段(), 1, persist=True)
        raise RuntimeError("合成外层失败")
    assert not k.corrections.list(群) and not k.blocked_aliases(entity["id"])
    assert len(k.corrections.nickname_revisions()) == 1
    s.members.close()
    _, k = s.open()
    _load_knowledge_data(k, s.path.parent, None, None)
    assert k.corrections.denies_nickname(群, "member:" + 甲, "旧称")
    assert "旧称" in k.blocked_aliases(entity["id"])
    return "SQLite 外层回滚后修订日志仍有一条，正常启动资料加载恢复旧称封禁"


def 修订版本(s):
    k = s.knowledge
    store = k.corrections
    first = store.record(群, 修订字段(), 1)
    next_fields = dict(修订字段(message_id=2), effective_on="2026-10-11", observed_on="2026-10-11")
    later = store.record(群, next_fields, 2)
    own = store.record(群, 修订字段("另一旧称"), 3)
    assert {f.id for f in store.list(群) if f.status == "active"} == {later, own}
    assert {f.id for f in store.list(群, before_id=2)} == {first}
    assert store.list(他群) == []
    assert store.revoke(群, later, persist=False)
    assert store.record(群, next_fields, 2) is None
    assert store.denies_nickname(群, "member:" + 甲, "另一旧称")
    assert not store.denies_nickname(群, "member:" + 甲, "旧称")
    return "两旧称、三个版本、一次按锚截断、一次撤销及重试；撤销未隐式恢复旧版本"


def 升级(s):
    k = s.knowledge
    folder = s.path.parent
    upgrade = folder / "修订.json"
    写入(upgrade, dict(id="合成升级", account=本号, room=群,
                      remove_aliases={"合成人物": ["旧称"]}))
    assert not apply_upgrade(k, upgrade)
    k.entity(群, "合成人物", aliases=["旧称"], pinned=True)
    assert apply_upgrade(k, upgrade)
    assert k.resolve_person(群, "旧称") is None
    entity = k.resolve_person(群, "合成人物")
    assert k.blocked_aliases(entity["id"]) == {"旧称"}
    s.members.close()
    _, k = s.open()
    assert not apply_upgrade(k, upgrade)
    assert k.resolve_person(群, "旧称") is None
    写入(upgrade, dict(id="合成升级", account=他号, room=群))
    with 捕获(MemberError):
        apply_upgrade(k, upgrade)
    return "缺主体暂缓，补主体后成功，重开后同标记重试无业务变化，拒绝其他账号文件"


def 迁移旧库(s):
    with sqlite3.connect(s.dbpath) as db:
        db.executescript(BASE_SCHEMA.replace("revision INTEGER NOT NULL DEFAULT 0, PRIMARY", "PRIMARY"))
        db.executescript(MEMORY_SCHEMA.replace("epoch INTEGER NOT NULL DEFAULT 0,", "")
                         .replace("learning_floor INTEGER NOT NULL DEFAULT 0,", "")
                         .replace("aliases_manual INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active',", "")
                         .replace("entity_id,epoch,slot", "entity_id,slot")
                         .replace("object_key TEXT NOT NULL DEFAULT '',", "").replace("relation,object_key,effective_on", "relation,effective_on"))
        db.execute("ALTER TABLE messages ADD COLUMN voice_message_id TEXT")
        db.execute("CREATE UNIQUE INDEX messages_by_voice ON messages(account,room,voice_message_id)")
        db.execute("INSERT INTO messages VALUES(11,?,?,?,?,?,?,?,?,?)",
                   (本号, 群, 甲, "旧语音转写", "2026-10-10T15:00:00Z", "合成旧连接", 1, 0, "voice-11"))
        db.execute("INSERT INTO wechat_names VALUES(?,?,?,?)", (本号, 甲, "旧姓名", "旧姓名"))
        db.execute("INSERT INTO knowledge_entities VALUES(21,?,?,?,?,?,?,?)",
                   (本号, 群, "person:本群", "本群", "[]", None, 0))
        db.execute("INSERT INTO knowledge_items VALUES(31,?,?,?,?,?,?,?,?,?,?,?)",
                   (本号, 群, 21, "主题", "人工确认", "旧资料", "[]", "active", 1, 0, "旧时间"))
        db.execute("INSERT INTO knowledge_sources VALUES(31,'旧来源',11,?,'旧时间')", (甲,))
        db.execute("INSERT INTO verified_corrections VALUES(41,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (本号, 群, "本群", 甲, "旧人物", "状态", "状态", "旧修订", "[]", "[]", "", "", "{}", 11, "active"))
        db.execute("INSERT OR IGNORE INTO room_personalities VALUES(?,?,?,?)", (本号, 群, "稳重", 0))
    db.close()

    def projection(k):
        return {table: [tuple(row) for row in k.connection().execute("SELECT * FROM " + table + " ORDER BY rowid")]
                for table in ("messages", "chat_buffers", "people", "room_members", "room_wechat_names",
                              "room_personalities", "knowledge_entities", "knowledge_items", "knowledge_sources",
                              "verified_corrections", "binding_reminders")}

    members, k = s.open()
    db = k.connection()
    assert tuple(db.execute("SELECT id,context_message_id,context_kind,reply_to,bot_generated FROM messages").fetchone()) == (11, "voice-11", "voice", 0, 0)
    assert tuple(db.execute("SELECT id,entity_key,epoch,status FROM knowledge_entities").fetchone()) == (21, "group:本群", 0, "active")
    assert tuple(db.execute("SELECT id,epoch FROM knowledge_items").fetchone()) == (31, 0)
    assert tuple(db.execute("SELECT item_id,message_id FROM knowledge_sources").fetchone()) == (31, 11)
    assert tuple(db.execute("SELECT id,object_key FROM verified_corrections").fetchone()) == (41, "")
    first = projection(k)
    members.close()
    _, k = s.open()
    assert projection(k) == first
    return "一份旧语音、人物本群、来源、纠错旧键和群人格联合夹具；启动两次，十一表顺序投影一致"


def 风格同批(s):
    for index in range(30):
        s.say(f"种花练习第 {index + 1} 句")
    k = s.knowledge
    db = k.connection()
    db.execute("""CREATE TEMP TRIGGER 拒绝风格 BEFORE INSERT ON member_styles
                  BEGIN SELECT RAISE(ABORT,'合成水位故障'); END""")

    class 模型(合成模型):
        def complete_json(self, system, user, **options):
            if "samples" in json.loads(user):
                return {"style": "句子短而直接"}
            return super().complete_json(system, user, **options)

    worker = MemoryWorker(k, 模型("兴趣"), clock=lambda: 100)
    worker.tick()
    assert worker.failure_counts[群] == 1
    assert k.cursor(群) == 30
    assert 计数(k, "knowledge_items", "knowledge_sources", "member_styles") == (1, 1, 0)
    s.members.close()
    _, k = s.open()
    assert k.cursor(群) == 30 and 计数(k, "knowledge_items", "member_styles") == (1, 0)
    return "30 条合成消息，正常工作轮的风格水位写失败；重开后知识与游标已提交，风格为空"


def 提交阶段失败(s):
    _, mid = s.say("合成原话")
    k = s.knowledge
    db = k.connection()
    db.executescript("""CREATE TEMP TABLE 合成主键(id INTEGER PRIMARY KEY);
        CREATE TEMP TABLE 合成延期约束(parent INTEGER REFERENCES 合成主键(id)
            DEFERRABLE INITIALLY DEFERRED);""")
    with 捕获(sqlite3.IntegrityError), k.database.transaction():
        assert k.learning.commit(k.learning.snapshot(群), cursor=mid)
        db.execute("INSERT INTO 合成延期约束 VALUES(9)")
    assert db.in_transaction
    with k.database.transaction():
        db.execute("INSERT INTO 合成主键 VALUES(9)")
    s.members.close()
    _, k = s.open()
    assert k.cursor(群) == mid
    return "真实延迟约束使最外层 COMMIT 失败；后续成功事务意外提交前次游标"


def 迁移重复来源(s):
    with sqlite3.connect(s.dbpath) as db:
        db.executescript(BASE_SCHEMA)
        db.executescript(MEMORY_SCHEMA)
        db.executemany("""INSERT INTO knowledge_entities(id,account,room,entity_key,name)
                          VALUES(?,?,?,?,'本群')""",
                       [(1, 本号, 群, "group:本群"), (2, 本号, 群, "person:本群")])
        db.executemany("""INSERT INTO knowledge_items(id,account,room,entity_id,slot,kind,content,updated_at)
                          VALUES(?,?,?,?,'主题','人工确认','相同资料','旧时间')""",
                       [(11, 本号, 群, 1), (12, 本号, 群, 2)])
        db.executemany("INSERT INTO knowledge_sources VALUES(?,?,?,?,?)",
                       [(11, "来源甲", 101, 甲, "旧时间"), (12, "来源乙", 102, 乙, "旧时间")])
        db.execute("INSERT INTO knowledge_edits VALUES(21,12,'维护者','修订','初版','相同资料','旧时间')")
    db.close()
    members, k = s.open()
    db = k.connection()
    assert 计数(k, "knowledge_entities", "knowledge_items", "knowledge_sources", "knowledge_edits") == (1, 1, 1, 0)
    assert db.execute("SELECT message_id FROM knowledge_sources").fetchone()[0] == 101
    members.close()
    _, k = s.open()
    assert 计数(k, "knowledge_sources", "knowledge_edits") == (1, 0)
    return "旧与新群主体同槽同内容各有来源，启动合并后来源乙和一条修订记录消失"


def 群状态(s):
    states = RoomStateStore(s.members)
    other, _ = s.open(他号)
    other_states = RoomStateStore(other)
    assert states.snapshot(群) == {}
    states.put(群, "synthetic", {"阶段": "甲群"})
    states.put(他群, "synthetic", {"阶段": "乙群"})
    other_states.put(群, "synthetic", {"阶段": "他号"})
    with 捕获(MemberError):
        states.put(群, "synthetic", [])
    assert states.get(群, "synthetic") == {"阶段": "甲群"}
    states.clear(群, "synthetic")
    states.clear(群, "synthetic")
    s.members.close()
    members, _ = s.open()
    reopened = RoomStateStore(members)
    assert reopened.get(群, "synthetic") is None
    assert reopened.get(他群, "synthetic") == {"阶段": "乙群"}
    assert other_states.get(群, "synthetic") == {"阶段": "他号"}
    return "两账号、两群、单功能；三写、一次非法写、两次清空、一次重开"


def 群状态事务(s):
    states = RoomStateStore(s.members)
    states.initialize()
    k = s.knowledge
    with 捕获(RuntimeError), k.database.transaction() as db:
        db.execute("INSERT INTO memory_cursors(account,room,cursor_id) VALUES(?,?,1)", (本号, 群))
        states.put(群, "synthetic", {"阶段": "已写"})
        raise RuntimeError("合成外层故障")
    assert k.cursor(群) == 1 and states.get(群, "synthetic") == {"阶段": "已写"}
    return "共享 Database 的外层失败，群状态写入内部提前提交，使此前游标也已持久化"


def 跨天(s):
    _, first = s.say("午夜前消息")
    old = s.knowledge.learning.snapshot(群)
    assert s.knowledge.learning.commit(old, cursor=first)
    s.now += timedelta(seconds=2)
    s.members.close()
    s.members, s.knowledge = s.open()
    assert s.knowledge.learning.generation(群) == old["generation"] + 1
    assert not s.knowledge.learning.commit(old, cursor=500)
    _, mid = s.say("午夜后消息")
    assert mid == first and s.knowledge.batch(群) == []
    return "开启每日清空，关库跨北京午夜再开，代次递增；首条新消息复用旧游标编号"


def 运行():
    cases = [
        ("学01", "已证明", "事务内四表同进退及游标单调", 核心事务, {}),
        ("学02", "实现反例", "失败批次不应留下主体写入", 学习预写, {}),
        ("学03", "实现反例", "物理清空后新消息应可再次学习", 清空游标, {}),
        ("学04", "实现反例", "同代表达样本水位应单调", 表达习惯, {}),
        ("学05", "已证明", "固定查询的身份和锚点限定", 历史隔离, {}),
        ("学06", "实现反例", "跨清空分页不应悄悄改变计数口径", 翻页并发, {}),
        ("学07", "仅有界通过", "同名未消歧时不调取原话", 同名消歧, {}),
        ("学08", "实现反例", "回滚后的修订不应在启动时复活", 修订日志, {}),
        ("学09", "仅有界通过", "修订按关系值版本独立及撤销重试", 修订版本, {}),
        ("学10", "仅有界通过", "启动升级待绑定重试及应用幂等", 升级, {}),
        ("学11", "仅有界通过", "旧库迁移及重开保持业务投影", 迁移旧库, {"open_now": False}),
        ("学12", "实现反例", "每日物理清空后新消息应可再次学习", 跨天, {"daily": True}),
        ("学20", "实现反例", "最外层提交失败后不得携带脏事务", 提交阶段失败, {}),
        ("学21", "实现反例", "公共主体合并应保留可追溯的不同来源与修订", 迁移重复来源, {"open_now": False}),
        ("学18", "已证明", "插件状态按账号群及功能隔离", 群状态, {}),
        ("学19", "实现反例", "群状态写入不得提前提交共用事务", 群状态事务, {}),
        ("学17", "实现反例", "同一工作轮的风格失败应回滚学习结果", 风格同批, {}),
    ]
    for ident, status, rule, case, kwargs in cases:
        folder = Path(mkdtemp(prefix="合成复跑-", dir=OUT))
        s = 场景(folder, **kwargs)
        try:
            evidence = case(s)
        finally:
            s.close()
        结果.append((ident, status, rule, evidence))
        print(ident, status, evidence)
    结果.extend([
        ("学13", "未决", "迁移中断后跨版本恢复", "已定位迁移各写入点；未注入所有失败阶段"),
        ("学14", "未决", "档案确认、人格切换与资料工具边界", "已定位所属规则与入口；组合转换未完成验收"),
        ("学15", "未决", "称呼保护贯穿入口到升级与恢复", "已定位捕获、查找、种子及维护入口；语义和多阶段重试未完成"),
        ("学16", "未决", "学习候选晋升及逐人物保护", "已定位知识条目和来源；多来源状态转换未完成"),
    ])
    结果.sort(key=lambda row: row[0])
    with (OUT / "results.tsv").open("w", encoding="utf-8", newline="") as f:
        f.write("id\tstatus\trule\tevidence\n")
        for row in 结果:
            f.write("\t".join(row) + "\n")


if __name__ == "__main__":
    运行()
