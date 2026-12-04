"""离线复跑。夹具使用独立 SQLite；仅成功时写入同目录结果。"""
import csv
import importlib.util
import json
import logging
import sqlite3
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

sys.dont_write_bytecode = True
OUT = Path(__file__).resolve().parent
sys.path.insert(0, str(OUT.parent / "现场"))

from wxbot_framework.app.announcements import AnnouncementQueue, StartupGreeting
from wxbot_framework.app.runtime import BotApplication
from wxbot_framework.conversation.answer_material import gather_answer_material, gather_local_material
from wxbot_framework.conversation.evidence_tools import ConversationEvidence
from wxbot_framework.authorization import LOCAL_EDITOR
from wxbot_framework.memory.worker import MemoryWorker
from wxbot_framework.integrations.llm import LLMError

spec = importlib.util.spec_from_file_location("first_delivery", OUT.parent / "交付" / "replay.py")
delivery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(delivery)
ROOM = "123@chatroom"
OTHER = "456@chatroom"
BOT, A, B, C = "wxid_robot", "wxid_alpha", "wxid_beta", "wxid_gamma"
LOG = logging.getLogger("证明补全")


class Fixture:
    """以首批构造方式打开真实成员与知识存储。"""

    def __init__(self, folder):
        folder.mkdir(exist_ok=True)
        spec = importlib.util.spec_from_file_location("first_learning", OUT.parent / "学习" / "replay.py")
        first = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(first)
        self.scene = first.场景(folder)

    def __enter__(self):
        return self.scene

    def __exit__(self, *_):
        self.scene.close()


def answer(scene, question, **data):
    msg, _ = scene.say(question, C, data=data)
    evidence = ConversationEvidence(scene.members, scene.knowledge,
                                    scene.members.conversation_snapshot(msg), msg)
    material = gather_answer_material(None, scene.members, scene.knowledge, msg, evidence.snapshot,
                                      question, None, current=False, search=None, guard=nullcontext,
                                      logger=LOG, evidence=evidence)
    assert material is not None
    return evidence, material


def identity():
    with Fixture(ROOT / "身份") as scene:
        scene.say("甲在本群的样本", A, data={"sender_wechat_name": "同名", "native_message_id": "101"})
        scene.say("乙在本群的样本", B, data={"sender_wechat_name": "同名"})
        scene.say("甲在另一群的样本", A, OTHER, data={"sender_wechat_name": "别群称呼"})
        query = "查查同名的原话"
        for at in ([], [BOT], [A, B, BOT], [C, BOT]):
            evidence, material = answer(scene, query, at_members=at)
            assert material.person_queries[0]["状态"] in ("需要消歧", "未找到人物"), material
            assert not material.sources and not evidence.records and not evidence.reading.sources
            direct = evidence.requested_history(query)
            assert direct and not direct[0]["消息"]
        for data in ({"at_members": [A, BOT]}, {"quote": {"chatusr": A, "svrid": "101"}}):
            question = query if "at_members" in data else "查查引用作者的原话"
            evidence, material = answer(scene, question, **data)
            assert material.sources, material
            assert {row["内容"] for row in material.sources} >= {"甲在本群的样本"}
            assert all("乙在本群的样本" != row["内容"] and "另一群" not in row["内容"] for row in material.sources)
        evidence, material = answer(scene, "查查同名的原话", quote={"chatusr": A})
        assert not material.sources and not evidence.records
        evidence, material = answer(scene, "查查引用作者的原话",
                                    quote={"chatusr": A, "ref_app_type": "19"})
        assert not material.sources and not evidence.records
        evidence, material = answer(scene, "查查引用作者的原话",
                                    quote={"chatusr": B, "svrid": "101"})
        assert not material.sources and not evidence.records


def intersection():
    with Fixture(ROOT / "交集") as scene:
        scene.say("甲第一条", A, data={"sender_wechat_name": "紫竹"})
        scene.say("甲第二条", A, data={"sender_wechat_name": "青松"})
        scene.say("乙第一条", B, data={"sender_wechat_name": "紫竹"})
        scene.say("另一位同名的第一条", "wxid_delta", data={"sender_wechat_name": "青松"})
        evidence, material = answer(scene, "紫竹的微信昵称是青松，请查他的原话")
        left, right = (evidence.find_people(name) for name in ("紫竹", "青松"))
        assert left["状态"] == right["状态"] == "需要消歧", (left, right)
        common = {row["人物编号"] for row in left["候选"]} & {row["人物编号"] for row in right["候选"]}
        assert len(common) == 1 and evidence.people[next(iter(common))]["wxid"] == A
        assert material.person_queries[0]["状态"] == "需要消歧", material
        assert not material.sources and not evidence.records


def model_for(subject, content, *, invalid=False):
    def complete(_system, payload, **_):
        refs = json.loads(payload)["messages"]
        return {"entities": [], "memories": [
            dict(subject_type=subject, subject="本群" if subject == "group" else refs[0]["speaker"],
                 key="主题", kind="他人提及", content=content, tags=[],
                 message_ids=[-1] if invalid else [row["id"] for row in refs])]}
    return SimpleNamespace(complete_json=complete)


def public_candidate():
    with Fixture(ROOT / "公共") as scene:
        store = scene.knowledge
        worker = MemoryWorker(store, model_for("group", "群内公共主题"))
        db = store.connection()
        state = lambda: db.execute("SELECT status FROM knowledge_items").fetchone()[0]
        scene.say("今天一起去公园", A)
        worker.process(ROOM, store.batch(ROOM))
        assert state() == "candidate"
        scene.say("今天一起去公园", B)
        worker.process(ROOM, store.batch(ROOM))
        assert state() == "candidate"
        scene.say("今天一起去公园", A)
        worker.process(ROOM, store.batch(ROOM))
        assert state() == "active"
        items = store.search(ROOM, "群内公共主题")
        assert "群内公共主题" in json.dumps(items, ensure_ascii=False), items
        texts, speakers = db.execute("SELECT count(DISTINCT m.text),count(DISTINCT s.speaker_id) "
                                     "FROM knowledge_sources s JOIN messages m ON m.id=s.message_id").fetchone()
        assert (texts, speakers) == (1, 2)
        scene.members.close()
        _, reopened = scene.open()
        assert "群内公共主题" in json.dumps(reopened.search(ROOM, "群内公共主题"), ensure_ascii=False)


def protected_variant():
    for forget in (False, True):
        with Fixture(ROOT / ("遗忘变体" if forget else "人工变体")) as scene:
            store = scene.knowledge
            db = store.connection()
            worker = MemoryWorker(store, model_for("speaker", "初版说法"))
            scene.say("第一条证据", A)
            worker.process(ROOM, store.batch(ROOM))
            scene.say("第二条证据", A)
            worker.model = model_for("speaker", "另一个说法")
            worker.process(ROOM, store.batch(ROOM))
            item = db.execute("SELECT id FROM knowledge_items WHERE slot LIKE '主题#%'").fetchone()[0]
            store.edit(ROOM, item, LOCAL_EDITOR, content="人工已确认", forget=forget)
            def projection():
                row = tuple(db.execute("SELECT status,manual,content,revision FROM knowledge_items WHERE id=?",
                                       (item,)).fetchone())
                refs = {r[0] for r in db.execute("SELECT message_id FROM knowledge_sources WHERE item_id=?", (item,))}
                return row, refs
            before, original_refs = projection()
            _, third = scene.say("第三条证据", A)
            worker.process(ROOM, store.batch(ROOM))
            after, refs = projection()
            assert before == after and before[:2] == ("forgotten" if forget else "active", 1)
            assert len(original_refs) == 1 and refs == original_refs | {third}
            entity = store.member_entity(ROOM, A)
            material = json.dumps(store.profile_material(ROOM, entity["id"]), ensure_ascii=False)
            assert ("人工已确认" in material) == (not forget), material



def suppressed_cache():
    with Fixture(ROOT / "拒绝缓存") as scene:
        scene.say("本群甲样本", A, data={"sender_wechat_name": "同名"})
        scene.say("本群乙样本", B, data={"sender_wechat_name": "同名"})
        anchor, _ = scene.say("查查本群的聊天记录", C)
        evidence = ConversationEvidence(scene.members, scene.knowledge,
                                        scene.members.conversation_snapshot(anchor), anchor,
                                        history_request="topic")
        calls = iter([{"工具调用": [
            {"名称": "search_messages", "参数": {"limit": 1}},
            {"名称": "search_messages", "参数": {"person": "同名", "limit": 1}},
        ]}, {}])
        model = SimpleNamespace(complete_json=lambda *_a, **_k: next(calls))
        plan = ((), ("search_messages",), {}, "查本群原话", "常规")
        result = gather_local_material(model, evidence, anchor.text, None, None, guard=nullcontext,
                                       logger=LOG, route="群内取材", plan=plan)
        assert evidence.records and evidence.reading.sources
        assert result.person_queries[0]["状态"] == "需要消歧"
        assert not result.local and not result.public and not result.sources


def learning_guard():
    with Fixture(ROOT / "学习守卫") as scene:
        k = scene.knowledge
        for name, sender in (("甲档案", A), ("乙档案", B)):
            scene.members.register(name, ROOM, sender)
            k.entity(ROOM, name, pinned=True)
            k.link(ROOM, sender, name, LOCAL_EDITOR)
        a, b = (k.member_entity(ROOM, sender) for sender in (A, B))
        scene.say("甲证据", A)
        scene.say("乙证据", B)
        rows = k.batch(ROOM)
        db = k.connection()
        def projection():
            return tuple(db.execute("SELECT count(*) FROM " + table).fetchone()[0]
                         for table in ("knowledge_items", "knowledge_sources")), k.cursor(ROOM)
        worker = MemoryWorker(k, model_for("speaker", "候选", invalid=True))
        try:
            worker.process(ROOM, rows)
        except LLMError:
            assert projection() == ((0, 0), 0)
        else:
            raise AssertionError("无效来源被接纳")
        worker.model = model_for("speaker", "候选")
        worker.stop_event.set()
        worker.process(ROOM, rows)
        assert projection() == ((0, 0), 0)
        worker.stop_event.clear()
        _entity, _count, token = k.prepare_clear(ROOM, a["id"], LOCAL_EDITOR)
        base = worker.model
        def clear_then_return(*args, **kwargs):
            k.confirm_clear(ROOM, token, LOCAL_EDITOR)
            return base.complete_json(*args, **kwargs)
        worker.model = SimpleNamespace(complete_json=clear_then_return)
        worker.process(ROOM, rows)
        assert projection() == ((0, 0), 0)
        a = k.member_entity(ROOM, A)
        k.quarantine_person(ROOM, a["id"], LOCAL_EDITOR)
        snap = k.learning.snapshot(ROOM)
        def item(entity, source, epoch):
            return entity, "主题", "本人陈述", "候选", [], [source], epoch
        assert k.learning.commit(snap, items=[item(a, rows[0], a["epoch"]),
                                             item(b, rows[1], b["epoch"] + 1)])
        assert projection() == ((0, 0), 0)
        def authorize(action, name, *_):
            if action == sqlite3.SQLITE_INSERT and name == "memory_cursors":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        entries = [item(a, rows[0], a["epoch"]), item(b, rows[1], b["epoch"])]
        db.set_authorizer(authorize)
        try:
            try:
                k.learning.commit(snap, items=entries, cursor=rows[-1]["id"])
            except sqlite3.DatabaseError:
                pass
            else:
                raise AssertionError("游标故障未触发")
        finally:
            db.set_authorizer(None)
        assert projection() == ((0, 0), 0)
        assert k.learning.commit(snap, items=entries, cursor=rows[-1]["id"])
        assert projection() == ((1, 1), rows[-1]["id"])
        assert db.execute("SELECT entity_id FROM knowledge_items").fetchone()[0] == b["id"]
        scene.members.close()
        _, reopened = scene.open()
        assert reopened.cursor(ROOM) == rows[-1]["id"] and not reopened.batch(ROOM)

def announcements():
    store = delivery.Memory()
    attempts = []
    outcomes = iter((True, False, True))
    def send(_room, text, *, expected_session):
        attempts.append((text.strip(), expected_session))
        return next(outcomes)
    service = SimpleNamespace(session_id=None, send_text=send)
    opts = [{"id": "公告", "room": delivery.ROOM, "text": "公告正文"}]
    queue = AnnouncementQueue(store, service, opts, run_id="首次")
    assert queue.status()["status"] == "waiting" and not queue.send()
    service.session_id = "一"
    app = object.__new__(BotApplication)
    app._startup_messages_attempted = False
    app.startup_notice = queue
    app.startup_greeting = StartupGreeting(store, service, {"room": delivery.ROOM, "text": "问候"})
    app._send_startup_messages()
    assert queue.status()["status"] == "sent" and len(attempts) == 1
    service.session_id = "二"
    app._send_startup_messages()
    assert len(attempts) == 1
    assert not queue.resend() and queue.status()["status"] == "unknown" and queue.pending()
    assert not queue.send() and len(attempts) == 2
    again = AnnouncementQueue(store, service, opts, run_id="之后")
    assert again.status()["status"] == "pending" and again.status()["last_attempt"]["status"] == "unknown"
    assert again.send() and again.status()["status"] == "sent"
    final = AnnouncementQueue(store, service, opts, run_id="末次")
    assert not final.pending() and not final.send() and len(attempts) == 3
    assert final.status()["status"] == "pending" and final.status()["last_attempt"]["status"] == "sent"
    states = list(store.connection().execute("SELECT status,run_id FROM startup_notice_attempts ORDER BY id"))
    assert [tuple(row) for row in states] == [("sent", "首次"), ("unknown", "首次"), ("sent", "之后")]
    store.connection().close()


CASES = [
    ("补证一", "分支归纳", "未消歧的规范人物请求不产出原话；固定人物查询守住群和账号", identity,
     "evidence_tools.py:158–248,360–452；person_search.py:211–267；history_query.py:26–80；9个请求，外加4次直接入口拒绝"),
    ("补证二", "实现反例", "两个精确线索的唯一交集仍被拒绝", intersection,
     "person_search.py:248–267；3候选账号4条原话加1次取材；已唯一交集、返回待消歧"),
    ("补证三", "实现反例", "公共候选以不同消息编号计数，重复正文也会晋升", public_candidate,
     "worker.py:195–307；knowledge.py:535–589；2人3条同文，公共记忆搜索命中条目，重开仍可读"),
    ("补证四", "实现反例", "受保护的争议变体会新增来源", protected_variant,
     "learning.py:60–87；knowledge.py:535–569,795–816；人工/遗忘各3批1次编辑"),
    ("补证五", "分支归纳", "学习受代次和逐条保护，提交事务原子", learning_guard,
     "learning.py:60–87；knowledge.py:511–569；2人2条原话，6次提交路径；校验、停止、清档、隔离、代次、回滚和重开"),
    ("补证六", "分支归纳", "公告按单次尝试单调，手动重发可改写最近状态", announcements,
     "runtime.py:136–141；announcements.py:112–224；3运行3次真实队列发送调用"),
    ("补证七", "分支归纳", "取材后发现歧义时，既有缓存不会进入取材交付", suppressed_cache,
     "answer_material.py:309–365,402–405；2条原话2次工具调用，缓存有值，材料三集合为空"),
]


if __name__ == "__main__":
    from tempfile import mkdtemp
    ROOT = Path(mkdtemp(prefix="离线-", dir=OUT))
    selected = [row for row in CASES if len(sys.argv) == 1 or row[0] in sys.argv[1:]]
    if not selected or set(sys.argv[1:]) - {row[0] for row in selected}:
        raise SystemExit("编号不存在")
    for key, status, rule, run, evidence in selected:
        if run is not None:
            run()
        print(key, status, rule)
    if len(sys.argv) == 1:
        with (OUT / "results.tsv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
            writer.writerow(("id", "status", "rule", "evidence"))
            writer.writerows((key, status, rule, evidence) for key, status, rule, _, evidence in selected)
