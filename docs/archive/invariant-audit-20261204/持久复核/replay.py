"""冻结现场的持久业务复跑。所有 SQLite/JSON 夹具留在本文件所在目录。"""
import json
import logging
import sqlite3
import sys
from contextlib import closing, contextmanager
from datetime import timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from tempfile import mkdtemp
from threading import Event, Thread
from types import SimpleNamespace

OUT = Path(__file__).resolve().parent
spec = spec_from_file_location("first_replay", OUT.parent / "学习" / "replay.py")
first = module_from_spec(spec)
spec.loader.exec_module(first)

from plugins.knowledge import Plugin as ProfilePlugin
from wxbot_framework.app.bootstrap import _load_knowledge_data
from wxbot_framework.app.ingress import MessageIngress
from wxbot_framework.app.runtime import BotApplication
from wxbot_framework.conversation.controls import prepare_reset
from wxbot_framework.conversation.correction_capture import capture_corrections
from wxbot_framework.conversation.correction_lookup import CorrectionMatches
from wxbot_framework.authorization import LOCAL_EDITOR
from wxbot_framework.conversation.evidence_tools import ConversationEvidence
from wxbot_framework.conversation.members import MemberError, SnapshotExpired
from wxbot_framework.conversation.tool_loop import run_tools
from wxbot_framework.memory.worker import MemoryWorker
from wxbot_framework.storage.migrations import BASE_SCHEMA, MEMORY_SCHEMA

ROOM, ACCOUNT, A, B = first.群, first.本号, first.甲, first.乙
RESULTS = []
RUN = Path(mkdtemp(prefix="复跑数据-", dir=OUT))


def scenario(case, *, unopened=False, daily=False):
    session = first.场景(Path(mkdtemp(prefix=case + "-", dir=RUN)), open_now=not unopened, daily=daily)
    return session


@contextmanager
def use(session):
    try:
        yield session
    finally:
        session.close()


def add(id, status, rule, evidence):
    RESULTS.append((id, status, rule, evidence))
    print("\t".join(RESULTS[-1]), flush=True)


def evidence_reset():
    for retained in (False, True):
        with use(scenario("历史重置")) as s:
            s.say("甲旧一")
            s.say("甲旧二")
            anchor, _ = s.say("本轮提问", B)
            m = s.members
            snapshot = m.conversation_snapshot(anchor)
            guard = lambda: m.delivery_guard(snapshot)
            e = ConversationEvidence(m, s.knowledge, snapshot, anchor, guard=guard,
                                     history_request="topic" if retained else "")
            page = e.search_messages(speaker="member", order="earliest", limit=1)
            assert page["匹配总数"] == 2
            assert m.lock is m.transcript._lock is s.knowledge.lock
            m.reset_context(ROOM)
            s.say("锚后新原话")
            with first.捕获(SnapshotExpired), guard():
                raise AssertionError("失效快照进入发送")
            second = e.search_messages(cursor=page["下一页"])
            assert second["匹配总数"] == (2 if retained else 0)
            assert second["返回条数"] == int(retained)
            class ShouldNotRun:
                def complete_json(self, *args, **kwargs):
                    raise AssertionError("旧版本进入工具轮")
            with first.捕获(SnapshotExpired):
                run_tools(ShouldNotRun(), "", {}, e.tools, guard=guard, logger=logging.getLogger())
            fresh, _ = s.say("重新查询", B)
            new = ConversationEvidence(m, s.knowledge, m.conversation_snapshot(fresh), fresh,
                                       history_request="topic" if retained else "")
            assert new.search_messages(speaker="member", limit=10)["匹配总数"] == (4 if retained else 1)
    add("复核一", "分层证实", "重置后旧页不得进入下一次正常受守卫工具调用；保留查询仍可查存档",
        "每种口径三条初始消息；直接旧页总数普通2→0、保留2→2；正常工具轮因代次失效；新轮普通1、保留4")


def evidence_clear():
    # 在真实 SQL 语句之间放入清空线程，保留原连接、查询和工具循环。
    from wxbot_framework.conversation.history_query import HistoryQuery
    from unittest.mock import patch
    with use(scenario("历史清空")) as s:
        _, old = s.say("清空前一")
        anchor, _ = s.say("查本群旧话", B)
        m = s.members
        snapshot = m.conversation_snapshot(anchor)
        guard = lambda: m.delivery_guard(snapshot)
        e = ConversationEvidence(m, s.knowledge, snapshot, anchor, guard=guard, history_request="topic")
        original, seen = HistoryQuery.page, []
        class Model:
            def complete_json(self, *args, **kwargs):
                return {"工具调用": [{"名称": "search_messages",
                                  "参数": {"speaker": "member", "order": "earliest", "limit": 1}}],
                        "取完直接作答": True}
        def clear():
            assert m.clear(ROOM) == 2
            _, new = s.say("清空后新文", B)
            seen.append(new)
        def interleave(query, *args, **kwargs):
            thread = Thread(target=clear)
            thread.start()
            thread.join(5)
            assert not thread.is_alive() and seen == [old]
            return original(query, *args, **kwargs)
        with patch.object(HistoryQuery, "page", interleave):
            with first.捕获(SnapshotExpired):
                result = run_tools(Model(), "", {}, e.tools, guard=guard, logger=logging.getLogger(),
                                   allow_plan=True)
                assert result == {"完成": True}
                with guard():
                    raise AssertionError("旧快照可发送")
        assert any(row.get("消息编号") == old and "清空后新文" in json.dumps(row, ensure_ascii=False)
                   for row in e.records.values()), e.records
    add("复核二", "实现反例", "正常调用的守卫与工具内部多次读取之间存在清空窗口",
        "一次计数后清空两条并写一条；新文复用旧编号进入旧轮资料；发送守卫拒绝")


def reset_between_queries():
    from wxbot_framework.conversation.history_query import HistoryQuery
    from unittest.mock import patch
    for retained in (False, True):
        with use(scenario("命令重置窗口")) as s:
            s.say("原话")
            anchor, _ = s.say("提问", B)
            m = s.members
            m.owner_wxid = A
            snap = m.conversation_snapshot(anchor)
            e = ConversationEvidence(m, s.knowledge, snap, anchor,
                                     history_request="topic" if retained else "")
            original = HistoryQuery.page

            def reset_then_query(query, *args, **kwargs):
                command, _ = s.say("/清空")
                assert prepare_reset(command, m).data["context_reset"]
                return original(query, *args, **kwargs)

            with m.delivery_guard(snap):
                pass
            with patch.object(HistoryQuery, "page", reset_then_query):
                result = e.search_messages(speaker="member", order="earliest", limit=1)
            assert result["匹配总数"] == 1 and result["返回条数"] == int(retained), result
            with first.捕获(SnapshotExpired), m.delivery_guard(snap):
                raise AssertionError("重置后进入旧轮发送")
    add("复核十五", "实现反例", "正常清空命令可在普通取材单次内部造成计数和正文分裂",
        "两种口径各一原话一锚点一管理员命令；普通计数1正文0、保留1正文1；旧轮发送均拒绝")


def prewrite():
    with use(scenario("主体预写")) as s:
        first.学习预写(s)
        m, k = s.stores[-1], first.KnowledgeStore(s.stores[-1])
        worker = MemoryWorker(k, first.合成模型("兴趣"))
        worker.tick()
        assert first.计数(k, "knowledge_entities", "knowledge_items") == (1, 1)
        assert k.cursor(ROOM) == 1
    add("复核三", "边界缺口", "失败前允许内部主体预置的范围需要明确",
        "无效输出零主体；合法输出首次写条目失败留下1个内部主体；重开工作轮重试得1主体1条目")


def styles():
    with use(scenario("表达水位")) as s:
        first.表达习惯(s)
    with use(scenario("表达正常")) as s:
        k = s.knowledge
        class Model:
            count = 0
            def complete_json(self, system, text, **kwargs):
                self.count += 1
                return {"style": "常用短句"}
        model = Model()
        worker = MemoryWorker(k, model)
        for index in range(60):
            s.say(f"合成样本 {index}")
            if index in (28, 29, 58, 59):
                worker.process_styles(ROOM)
                want = {28: None, 29: 30, 58: 30, 59: 60}[index]
                row = k.connection().execute("SELECT last_message_id FROM member_styles").fetchone()
                assert (row[0] if row else None) == want
        assert model.count == 2
    add("复核四", "降级为内部反例", "标准单工作线程按至少30条新增表达样本推进",
        "60条样本、四次检查得到空/30/30/60；底层同代逆序调用仍得2→1；单次写入故障回滚")


def revision_failure():
    with use(scenario("修订日志")) as s:
        first.修订日志(s)
    with use(scenario("修订部分")) as s:
        k = s.knowledge
        entity = k.entity(ROOM, "正式姓名", aliases=["旧称"], pinned=True)
        db = k.connection()
        db.execute("""CREATE TEMP TRIGGER 拒绝封禁 BEFORE INSERT ON knowledge_alias_blocks
                      BEGIN SELECT RAISE(ABORT,'合成封禁故障'); END""")
        with first.捕获(sqlite3.IntegrityError):
            k.confirm_nickname_denial(ROOM, entity, first.修订字段(), 1, persist=True)
        assert not k.corrections.list(ROOM) and len(k.corrections.nickname_revisions()) == 1
        s.members.close()
        _, k = s.open()
        _load_knowledge_data(k, s.path.parent, None, None)
        assert "旧称" in k.blocked_aliases(entity["id"])
        _load_knowledge_data(k, s.path.parent, None, None)
        assert len(k.corrections.list(ROOM)) == 1
    add("复核五", "确认跨介质恢复", "本人修订追加日志后若 SQLite 写失败，启动重放会补齐",
        "一次外层回滚与一次真实封禁表故障；均先见数据库无纠错而日志有一条；重开重放两次收敛")


def clear_learning():
    with use(scenario("清空引用")) as s:
        s.members.register("甲资料", ROOM, A)
        _, old = s.say("先前甲的兴趣材料")
        k = s.knowledge
        MemoryWorker(k, first.合成模型("兴趣")).tick()
        entity = k.member_entity(ROOM, A)
        assert s.members.clear(ROOM) == 1
        _, reused = s.say("新一代乙的无关原话", B)
        assert reused == old
        assert k.batch(ROOM) == []
        anchor, later = s.say("现在查档案", B)
        assert [r["id"] for r in k.batch(ROOM)] == [later]
        snapshot = s.members.conversation_snapshot(anchor)
        entry, = k.conversation_profile(ROOM, entity["id"], snapshot)
        assert entry["root_ids"] == [reused]
        original = k.connection().execute("SELECT speaker_id FROM knowledge_sources").fetchone()[0]
        assert original == A and k.batch(ROOM)[0]["sender_id"] == B
        e = ConversationEvidence(s.members, k, snapshot, anchor, profiles=True)
        assert s.members.snapshot_is_current(snapshot)
        public = e.read_profile("甲资料")
        assert public["资料"][0]["原始消息"] == [reused], public
        fetched = e.search_messages(limit=5, speaker="member")
        assert fetched["消息"][0]["消息编号"] == reused
        assert "新一代乙的无关原话" in json.dumps(fetched["消息"][0], ensure_ascii=False)
        s.members.close()
        _, reopened = s.open()
        assert reopened.cursor(ROOM) == old and [r["id"] for r in reopened.batch(ROOM)] == [later]
    with use(scenario("每日清空", daily=True)) as s:
        first.跨天(s)
        app = SimpleNamespace(stop_event=Event(), memory_options={"enabled": True},
                              hourly_options={"enabled": False}, members=s.stores[-1])
        with first.捕获(ValueError):
            BotApplication._start_background(app)
    add("复核六", "实现反例", "物理清空复用消息编号可漏学，也可把档案来源指向新原话",
        "旧1学习→清空→乙新1被跳过→2可学；旧档案来源仍为1，档案连接到乙新1；重开仍漏；每日模式只证组件")


def old_fixture(s, kind):
    with closing(sqlite3.connect(s.dbpath)) as db, db:
        base = BASE_SCHEMA
        mem = MEMORY_SCHEMA
        if kind == "基础":
            for field in ("self_named INTEGER NOT NULL DEFAULT 0,", "context_floor INTEGER NOT NULL DEFAULT 0,",
                          "revision INTEGER NOT NULL DEFAULT 0,", "seen_after_id INTEGER NOT NULL DEFAULT 0,",
                          "first_seen TEXT,", "last_seen TEXT,", "bot_generated INTEGER NOT NULL DEFAULT 0,",
                          "context_message_id TEXT,", "context_kind TEXT NOT NULL DEFAULT '',"):
                base = base.replace(field, "")
            # 旧语音表有旧编号列，reply_to 由本代新增。
            base = base.replace("reply_to INTEGER NOT NULL DEFAULT 0,", "")
        if kind == "条目":
            mem = (mem.replace("epoch INTEGER NOT NULL DEFAULT 0,", "")
                   .replace("learning_floor INTEGER NOT NULL DEFAULT 0,", "")
                   .replace("aliases_manual INTEGER NOT NULL DEFAULT 0,", "")
                   .replace("entity_id,epoch,slot", "entity_id,slot"))
        if kind == "纠错":
            mem = mem.replace("object_key TEXT NOT NULL DEFAULT '',", "").replace(
                "relation,object_key,effective_on", "relation,effective_on")
        if kind == "状态":
            mem = mem.replace("aliases_manual INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'active',",
                              "aliases_manual INTEGER NOT NULL DEFAULT 0,")
        db.executescript(base)
        db.executescript(mem)
        if kind == "基础":
            db.execute("ALTER TABLE messages ADD COLUMN voice_message_id TEXT")
            db.execute("CREATE UNIQUE INDEX messages_by_voice ON messages(account,room,voice_message_id)")
            db.execute("""INSERT INTO messages(id,account,room,sender_id,text,received_at,session_id,sequence,voice_message_id,is_self)
                          VALUES(11,?,?,?,?,?,?,?,?,0)""",
                       (ACCOUNT, ROOM, A, "旧语音", "2026-10-10T15:00:00Z", "旧连接", 1, "语音11"))
        if kind in ("条目", "状态", "群合并"):
            db.execute("""INSERT INTO knowledge_entities(id,account,room,entity_key,name,aliases,pinned)
                          VALUES(21,?,?,?,?, '[]',1)""",
                       (ACCOUNT, ROOM, "person:本群" if kind == "群合并" else "person:旧人物", "旧人物"))
            db.execute("""INSERT INTO knowledge_items(id,account,room,entity_id,slot,kind,content,updated_at)
                          VALUES(31,?,?,21,'事项','本人陈述','旧内容','旧时间')""", (ACCOUNT, ROOM))
            db.execute("INSERT INTO knowledge_sources VALUES(31,'旧出处',11,?,'旧时间')", (A,))
        if kind == "纠错":
            db.execute("INSERT INTO verified_corrections VALUES(41,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (ACCOUNT, ROOM, "本群", A, "旧人物", "状态", "状态", "旧修订", "[]", "[]", "", "", "{}", 11, "active"))
        if kind == "群合并":
            db.execute("""INSERT INTO knowledge_entities(id,account,room,entity_key,name,aliases,pinned)
                          VALUES(22,?,?, 'group:本群','本群','[]',1)""", (ACCOUNT, ROOM))
            db.execute("""INSERT INTO knowledge_items(id,account,room,entity_id,slot,kind,content,updated_at)
                          VALUES(32,?,?,22,'事项','本人陈述','另一个内容','旧时间')""", (ACCOUNT, ROOM))


def migration_projection(k):
    db = k.connection()
    tables = ("messages", "knowledge_entities", "knowledge_items", "knowledge_sources", "verified_corrections")
    return tuple([tuple(row) for row in db.execute("SELECT * FROM " + table + " ORDER BY rowid")] for table in tables)


def migrate():
    with use(scenario("旧库联合", unopened=True)) as s:
        first.迁移旧库(s)
    with use(scenario("群合并去重", unopened=True)) as s:
        first.迁移重复来源(s)
    branches = {
        "基础": (("UPDATE messages SET context_kind", "旧语音标签丢失"),),
        "条目": (("INSERT INTO knowledge_items_v2", "中间表阻塞"), ("DROP TABLE knowledge_items", "中间表阻塞")),
        "纠错": (("INSERT INTO verified_corrections", "恢复"), ("DROP TABLE verified_corrections_old", "恢复")),
        "状态": (("ALTER TABLE knowledge_entities ADD COLUMN status", "恢复"),),
        "群合并": (("UPDATE knowledge_items SET entity_id", "恢复"),
                 ("DELETE FROM knowledge_entities WHERE id", "恢复")),
    }
    from unittest.mock import patch
    from wxbot_framework.storage import database
    real_connect = sqlite3.connect
    for kind, injections in branches.items():
        with use(scenario("迁移成功", unopened=True)) as clean:
            old_fixture(clean, kind)
            m, k = clean.open()
            want = migration_projection(k)
            if kind == "基础":
                assert k.connection().execute("SELECT context_message_id,context_kind FROM messages").fetchone()[:] == ("语音11", "voice")
            elif kind == "条目":
                assert k.connection().execute("SELECT id,epoch FROM knowledge_items").fetchone()[:] == (31, 0)
                assert k.connection().execute("SELECT item_id,message_id FROM knowledge_sources").fetchone()[:] == (31, 11)
            elif kind == "纠错":
                assert k.connection().execute("SELECT id,object_key FROM verified_corrections").fetchone()[:] == (41, "")
            elif kind == "状态":
                assert k.connection().execute("SELECT status FROM knowledge_entities").fetchone()[0] == "active"
            else:
                assert [tuple(row) for row in k.connection().execute(
                    "SELECT id,entity_id,slot FROM knowledge_items ORDER BY id")] == [(31, 22, "事项#31"), (32, 22, "事项")]
            m.close()
            _, k = clean.open()
            assert migration_projection(k) == want
        for needle, outcome in injections:
            with use(scenario("迁移重开", unopened=True)) as s:
                old_fixture(s, kind)
                class Interrupted(sqlite3.Connection):
                    touched = False
                    def execute(self, sql, *args, **kwargs):
                        if sql.strip().startswith(needle):
                            type(self).touched = True
                            raise sqlite3.OperationalError("合成中断")
                        return super().execute(sql, *args, **kwargs)
                def connect(*args, **kwargs):
                    return real_connect(*args, factory=Interrupted, **kwargs)
                with patch.object(database.sqlite3, "connect", connect), first.捕获(sqlite3.OperationalError):
                    s.open()
                assert Interrupted.touched
                s.stores[-1].close()
                if outcome == "中间表阻塞":
                    with first.捕获(sqlite3.OperationalError):
                        s.open()
                    continue
                _, k = s.open()
                actual = migration_projection(k)
                if outcome == "旧语音标签丢失":
                    assert actual != want
                    assert k.connection().execute("SELECT context_kind FROM messages").fetchone()[0] == ""
                else:
                    assert actual == want, kind
    add("复核七", "分支证实", "旧语音、条目代次、纠错键、主体状态及群合并成功后业务投影幂等",
        "五种单分支各启动两次；另跑联合旧库十一表和群合并同内容去重")
    add("复核八", "实现反例", "部分旧库迁移中断重开不能收敛",
        "八个单点中断；三类结果：旧语音标签丢失1、条目中间表阻塞2、正常恢复5")
    add("复核九", "保留反例", "群主体合并保留不同内容，但同槽同内容的独立来源及修订会消失",
        "不同内容两个条目保留且重开幂等；首批双来源同内容夹具重跑仍丢来源与修订")


def profile():
    with use(scenario("档案确认")) as s:
        m, k = s.members, s.knowledge
        e = k.entity(ROOM, "合成人物", aliases=["人物甲"], pinned=True)
        choices = k.profile_candidates(ROOM)
        marker, _ = s.say("/档案 合成人")
        q = m.profile_queries
        plan = lambda: q.offer(marker, choices, m.conversation_snapshot(marker), m.personality(ROOM))
        def accept(sender=A, room=ROOM):
            message, _ = s.say("对", sender, room)
            return q.prepare(message).data.get("profile_confirmation")
        plan()
        assert accept(B) is None and accept(A, first.他群) is None
        sent, dispatched, calls = [], [], []
        plugins = SimpleNamespace(capture=lambda msg: msg, is_active=lambda name: False,
                                  dispatch=dispatched.append)
        ingress = MessageIngress(SimpleNamespace(config={}, members=m, plugins=plugins))
        answer, _ = s.say("对")
        ingress.submit(answer)
        assert dispatched[-1].data["profile_confirmation"] == {"entity_id": e["id"]} and accept() is None
        item = k.add_memory(ROOM, e["id"], "资料", "人工确认", "已核实的档案资料", LOCAL_EDITOR)

        def reply(message, text, *, delivery_guard):
            with delivery_guard():
                sent.append(text)
            return True

        @contextmanager
        def response_guard(snapshot, personality):
            with m.delivery_guard(snapshot), m.personality_delivery_guard(personality):
                yield

        def complete(system, payload, **kwargs):
            data = json.loads(payload)
            calls.append(data)
            return {"overview": "复核后的概览" if "draft" in data else "第一版概览",
                    "sections": [{"title": "资料", "body": "已核实的档案资料", "source_ids": [item]}]}

        model = SimpleNamespace(complete_json=complete)
        ctx = SimpleNamespace(personality=lambda msg: m.personality(msg.chat_id), response_guard=response_guard,
                              llm_for=lambda *args, **kwargs: model, reply=reply, logger=logging.getLogger())
        plugin = ProfilePlugin()
        plugin.members, plugin.knowledge = m, k
        plugin._slow = SimpleNamespace(stopped=Event())
        list(plugin._profile_turn(dispatched[-1], ctx, ""))
        assert len(calls) == 2 and calls[0]["memories"] == calls[1]["memories"]
        assert "复核后的概览" in "".join(sent) and "第一版概览" not in "".join(sent)
        def bad_review(system, payload, **kwargs):
            value = complete(system, payload, **kwargs)
            if "draft" in json.loads(payload):
                value["sections"][0]["source_ids"] = [item + 999]
            return value
        model.complete_json = bad_review
        sent.clear()
        list(plugin._profile_turn(dispatched[-1], ctx, ""))
        assert len(sent) == 1 and "请稍后再发" in sent[0]
        model.complete_json = complete
        sent.clear()
        list(plugin._profile_turn(dispatched[-1], ctx, ""))
        assert "复核后的概览" in "".join(sent)
        def stale_review(system, payload, **kwargs):
            value = complete(system, payload, **kwargs)
            if "draft" in json.loads(payload):
                m.set_personality(ROOM, "俏皮")
                m.set_personality(ROOM, "损友")
            return value
        model.complete_json = stale_review
        sent.clear()
        list(plugin._profile_turn(dispatched[-1], ctx, ""))
        assert sent == []
        plan()
        denial, _ = s.say("取消")
        assert q.prepare(denial).data["profile_confirmation"] == {"entity_id": None}
        assert accept() is None
        plan()
        before = m.personality(ROOM)
        m.set_personality(ROOM, "俏皮")
        m.set_personality(ROOM, "损友")
        after = m.personality(ROOM)
        assert before.name == after.name and after.revision == before.revision + 2
        assert accept() is None
        plan()
        m.reset_context(ROOM)
        assert accept() is None
        marker, _ = s.say("/档案 合成人")
        plan()
        m.close()
        m, k = s.open()
        answer, _ = s.say("对", members=m)
        assert "profile_confirmation" not in m.profile_queries.prepare(answer).data
        assert m.personality(ROOM) == after and k.profile_candidates(ROOM) == choices
    add("复核十", "有界通过", "档案短期确认按版本失效，查询对象选择不改档案身份",
        "五次待确认；入口标注、复核发送、非法来源与重试、生成中人格往返取消；异人异群、重置和重开")


def candidate():
    with use(scenario("候选晋升")) as s:
        k = s.knowledge
        class Model:
            def complete_json(self, system, payload, **kwargs):
                refs = [r["id"] for r in json.loads(payload)["messages"]]
                return {"entities": [], "memories": [dict(subject_type="group", subject="本群",
                        key="公共事项", kind="他人提及", content="公共资料", tags=[], message_ids=refs)]}
        model = Model()
        worker = MemoryWorker(k, model)
        db = k.connection()
        status = lambda: db.execute("SELECT status FROM knowledge_items").fetchone()[0]
        s.say("甲证据一")
        batch = k.batch(ROOM)
        worker.process(ROOM, batch)
        worker.process(ROOM, batch)
        assert status() == "candidate" and first.计数(k, "knowledge_sources") == (1,)
        s.now += timedelta(days=365)
        assert k.archive_stale_candidates(ROOM) == 1 and status() == "archived"
        s.say("甲证据二")
        worker.process(ROOM, k.batch(ROOM))
        assert status() == "candidate"
        s.say("乙证据三", B)
        worker.process(ROOM, k.batch(ROOM))
        assert status() == "active" and first.计数(k, "knowledge_sources") == (3,)
        s.members.close()
        _, k = s.open()
        assert k.cursor(ROOM) == 3 and first.计数(k, "knowledge_sources") == (3,)
    add("复核十一", "有界通过", "公共候选按去重消息与发言人数晋升，归档后可复活",
        "一条重试不重复、365天后归档、甲第二条复活、乙第三条晋升；重开游标3和三条来源保留")


def protections():
    with use(scenario("人物保护")) as s:
        k = s.knowledge
        s.say("甲的初始原话")
        s.say("乙的初始原话", B)
        for name, sender in (("甲档案", A), ("乙档案", B)):
            s.members.register(name, ROOM, sender)
            k.entity(ROOM, name, pinned=True)
            k.link(ROOM, sender, name, LOCAL_EDITOR)
        a, b = (k.member_entity(ROOM, sender) for sender in (A, B))
        manual = k.add_memory(ROOM, b["id"], "人工", "人工确认", "人工确认内容", LOCAL_EDITOR)
        forgotten = k.add_memory(ROOM, b["id"], "遗忘", "人工确认", "将撤销内容", LOCAL_EDITOR)
        k.edit(ROOM, forgotten, LOCAL_EDITOR, forget=True)
        _, _, token = k.prepare_clear(ROOM, a["id"], LOCAL_EDITOR)
        class Model:
            def complete_json(self, system, payload, **kwargs):
                records = json.loads(payload)["messages"]
                if k.member_entity(ROOM, A)["epoch"] == a["epoch"]:
                    k.confirm_clear(ROOM, token, LOCAL_EDITOR)
                    with first.捕获(MemberError):
                        k.confirm_clear(ROOM, token, LOCAL_EDITOR)
                return {"entities": [], "memories": [dict(subject_type="speaker", subject=records[i]["speaker"],
                         key=slot, kind="本人陈述", content="自动新结果", tags=[], message_ids=[records[i]["id"]])
                         for i, slot in ((0, "旧代"), (1, "人工"), (1, "遗忘"), (1, "新条目"))]}
        worker = MemoryWorker(k, Model())
        worker.process(ROOM, k.batch(ROOM))
        assert k.cursor(ROOM) == 0
        assert first.计数(k, "knowledge_items") == (2,)
        worker.process(ROOM, k.batch(ROOM))
        assert k.cursor(ROOM) == 2 and k.member_entity(ROOM, A)["epoch"] == a["epoch"] + 1
        db = k.connection()
        assert dict(db.execute("SELECT slot,status FROM knowledge_items")) == {
            "人工": "active", "遗忘": "forgotten", "新条目": "active"}
        assert db.execute("SELECT content FROM knowledge_items WHERE id=?", (manual,)).fetchone()[0] == "人工确认内容"
        assert db.execute("SELECT count(*) FROM knowledge_sources WHERE item_id IN (?,?) AND message_id IS NOT NULL",
                          (manual, forgotten)).fetchone()[0] == 0
        s.members.close()
        _, k = s.open()
        assert k.cursor(ROOM) == 2 and k.batch(ROOM) == []
    add("复核十二", "有界通过", "人物换代、人工锁定与撤销逐条挡住自动写入",
        "两人物四候选；正常清档提升群代次，先整批丢弃；重试按人物水位与人工状态过滤，乙其余一条入库")


def cancel_and_epoch():
    with use(scenario("版本取消")) as s:
        k = s.knowledge
        s.say("甲样本")
        s.say("乙样本", B)
        base = first.合成模型("兴趣")
        worker = MemoryWorker(k, base)
        rows = k.batch(ROOM)
        def stop_model(*args, **kwargs):
            worker.stop_event.set()
            return base.complete_json(*args, **kwargs)
        worker.model = SimpleNamespace(complete_json=stop_model)
        worker.process(ROOM, rows)
        assert k.cursor(ROOM) == 0 and first.计数(k, "knowledge_entities", "knowledge_items") == (0, 0)
        # 人物隔离的标准入口会同时提升群代次，先在新快照下测逐人物保护。
        s.members.register("甲的档案", ROOM, A)
        k.entity(ROOM, "甲的档案", pinned=True)
        k.link(ROOM, A, "甲的档案", LOCAL_EDITOR)
        a = k.member_entity(ROOM, A)
        b = k.member_entity(ROOM, B)
        k.quarantine_person(ROOM, a["id"], LOCAL_EDITOR)
        snap = k.learning.snapshot(ROOM)
        def item(entity, source, epoch):
            return entity, "兴趣", "本人陈述", "合成内容", [], [source], epoch
        assert k.learning.commit(snap, items=[item(a, rows[0], a["epoch"]),
                                             item(b, rows[1], b["epoch"] + 1)], cursor=None)
        assert first.计数(k, "knowledge_items", "knowledge_sources") == (0, 0)
        assert k.learning.commit(snap, items=[item(a, rows[0], a["epoch"]),
                                             item(b, rows[1], b["epoch"])], cursor=2)
        assert first.计数(k, "knowledge_items", "knowledge_sources") == (1, 1)
        s.members.close()
        _, k = s.open()
        assert k.cursor(ROOM) == 2 and first.计数(k, "knowledge_items") == (1,)
    add("复核十四", "有界通过", "停止取消整批；当前快照下隔离或代次不符只挡本人条目",
        "正常模型返回前停止为零写；隔离+错误epoch的组合为零条；正确epoch重试给乙入库，重开游标2")


def nickname():
    with use(scenario("启动称呼")) as s:
        k = s.knowledge
        s.members.register("正式姓名", ROOM, A)
        k.entity(ROOM, "正式姓名", aliases=["旧称"], pinned=True)
        k.link(ROOM, A, "正式姓名", LOCAL_EDITOR)
        e = k.member_entity(ROOM, A)
        s.say("我是旧称吗")
        s.say("乙的自有原话", B, data={"sender_wechat_name": "正式姓名"})
        before, _ = s.say("请查正式姓名", B)
        tool = ConversationEvidence(s.members, k, s.members.conversation_snapshot(before), before)
        assert tool.find_people("正式姓名")["状态"] == "需要消歧"
        assert not tool.search_messages(person="正式姓名", limit=3)["消息"]
        ctx = SimpleNamespace(members=s.members, knowledge=k, logger=logging.getLogger())
        for raw, approved in (("我不是旧称吧？", False), ("我他妈不是旧称", True)):
            correction, _ = s.say(raw)
            snap = s.members.conversation_snapshot(correction)
            proposal = {"范围": "本群", "对象": "正式姓名", "关系": "不接受的称呼",
                        "类别": "状态", "关系值": "旧称", "事实": "本人停用旧称",
                        "依据类型": "本人", "消息编号": snap.anchor_id}
            model = SimpleNamespace(complete_json=lambda *args, **kwargs: {"纠错": [proposal]})
            judge = SimpleNamespace(noul=lambda *args, **kwargs: [0.96])
            numbers = capture_corrections(model, judge, ctx, correction, snap, raw, None, (),
                                          CorrectionMatches(), guard=lambda: s.members.delivery_guard(snap),
                                          store=k.corrections)
            assert bool(numbers) == approved, raw
        number, = numbers
        assert "旧称" in k.blocked_aliases(e["id"])
        seed = s.path.parent / "种子.json"
        first.写入(seed, {"source": "合成", "groups": {ROOM: [{"name": "正式姓名", "aliases": ["旧称"],
                    "memories": [{"key": "旧称词槽", "kind": "本人陈述", "content": "正式姓名就是旧称", "tags": []}]}]}})
        with first.捕获(MemberError):
            k.add_memory(ROOM, e["id"], "维护旧称", "人工确认", "正式姓名就是旧称", LOCAL_EDITOR)
        class Model:
            def complete_json(self, system, payload, **kwargs):
                row = json.loads(payload)["messages"][0]
                return {"entities": [], "memories": [dict(subject_type="speaker", subject=row["speaker"],
                        key="自动旧称", kind="本人陈述", content="正式姓名就是旧称", tags=[], message_ids=[row["id"]])]}
        MemoryWorker(k, Model()).process(ROOM, k.batch(ROOM))
        s.members.close()
        m, k = s.open()
        _load_knowledge_data(k, s.path.parent, None, seed.name)
        assert first.计数(k, "knowledge_items") == (0,)
        assert "旧称" in k.blocked_aliases(e["id"])
        query, _ = s.say("请查原话", A, members=m)
        tool = ConversationEvidence(m, k, m.conversation_snapshot(query), query, history_request="person")
        assert tool.find_people("正式姓名")["状态"] == "需要消歧"
        assert tool.find_people("旧称")["状态"] != "唯一"
        result = tool.search_messages(person="请求人", limit=5)
        assert result["返回条数"] == 3
        assert any("我是旧称吗" in json.dumps(row, ensure_ascii=False) for row in result["消息"])
        assert k.corrections.revoke(ROOM, number)
        assert not k.corrections.revoke(ROOM, number)
        _load_knowledge_data(k, s.path.parent, None, seed.name)
        assert not k.corrections.denies_nickname(ROOM, "member:" + A, "旧称")
        assert "旧称" in k.blocked_aliases(e["id"])
    with use(scenario("称呼升级")) as s:
        first.升级(s)
    add("复核十三", "有界通过", "停用称呼约束修订重放、种子、自动学习与维护，仍保留按账号查原话",
        "两位同名账号、一次修订和撤销重试；旧称阻止三入口写入；正式姓名仍歧义，请求人查到旧原话；升级缺档重试")


def main():
    cases = (evidence_reset, evidence_clear, prewrite, styles, revision_failure, clear_learning,
             migrate, profile, candidate, protections, nickname, cancel_and_epoch, reset_between_queries)
    selected = set(sys.argv[1:])
    if selected - {case.__name__ for case in cases}:
        raise SystemExit("找不到指定复跑项目")
    for case in cases:
        if not selected or case.__name__ in selected:
            case()
    if not selected:
        assert len(RESULTS) == len({row[0] for row in RESULTS}) == 15
        (OUT / "results.tsv").write_text(
            "id\tstatus\trule\tevidence\n" + "".join("\t".join(row) + "\n" for row in RESULTS), encoding="utf-8")


if __name__ == "__main__":
    main()
