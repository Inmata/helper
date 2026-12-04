"""从冻结现场重放九条终核证据，所有写点都落在本工作包。"""
import csv
from contextlib import contextmanager
from importlib.util import module_from_spec, spec_from_file_location
import json
import logging
from pathlib import Path
import sqlite3
import sys
from tempfile import mkdtemp
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

sys.dont_write_bytecode = True
OUT = Path(__file__).resolve().parent
SITE = OUT.parent / "现场"
sys.path.insert(0, str(SITE))
spec = spec_from_file_location("首批夹具", OUT.parent / "学习" / "replay.py")
first = module_from_spec(spec)
spec.loader.exec_module(first)

from plugins.knowledge import Plugin
from plugins.mention_chat import cold_reply
from wxbot_framework.app.bootstrap import _load_knowledge_data
from wxbot_framework.app.ingress import MessageIngress
from wxbot_framework.app.maintenance import MaintenanceService
from wxbot_framework.app.upgrades import apply_upgrade
from wxbot_framework.authorization import LOCAL_EDITOR
from wxbot_framework.conversation.evidence_tools import ConversationEvidence
from wxbot_framework.conversation.members import MemberError
from wxbot_framework.conversation.slow_replies import SlowReplies
from wxbot_framework.memory.worker import MemoryWorker
from wxbot_framework.messaging.delivery import ServiceFacade
from wxbot_framework.messaging.message import Message
from wxbot_framework.messaging.text_receipts import TextNotSubmitted
from wxbot_framework.storage.migrations import initialize_database

ROOM, A, B = first.群, first.甲, first.乙
ACCOUNT = first.本号
LOG = logging.getLogger("资料收尾")


def setup_failure(connection, trigger, table):
    connection.execute(f"""CREATE TEMP TRIGGER {trigger} BEFORE INSERT ON {table}
                          BEGIN SELECT RAISE(ABORT,'离线写入失败'); END""")


def batch_writes(s):
    msg, number = s.say("这个群常聊花")
    k = s.knowledge

    def model(*args, **kwargs):
        return {"entities": [], "memories": [{
            "subject_type": "group", "subject": "本群", "key": "话题", "kind": "他人提及",
            "content": msg.text, "tags": [], "message_ids": [number]}]}

    setup_failure(k.connection(), "reject_item", "knowledge_items")
    worker = MemoryWorker(k, SimpleNamespace(complete_json=model))
    with first.捕获(sqlite3.IntegrityError):
        worker.process(ROOM, k.batch(ROOM))
    s.members.close()
    _, k = s.open()
    entity = k.connection().execute("SELECT id,entity_key FROM knowledge_entities").fetchone()
    assert entity["entity_key"] == "group:本群"
    assert first.计数(k, "knowledge_items", "knowledge_sources", "knowledge_mentions") == (0, 0, 0)
    assert k.cursor(ROOM) == 0
    MemoryWorker(k, SimpleNamespace(complete_json=model)).process(ROOM, k.batch(ROOM))
    assert k.group_entity(ROOM)["id"] == entity["id"]
    assert first.计数(k, "knowledge_entities", "knowledge_items", "knowledge_sources") == (1, 1, 1)
    assert k.cursor(ROOM) == number
    return "公共主体已持久化，首次条目故障回滚三表及游标，重开同编号补写；成员证据学02"


def styles(s):
    evidence = first.表达习惯(s)
    assert evidence
    return "复用学04的真实底层逆序和失败回滚；正常工作者用升序尾编号与新增门槛归纳"


def journal(s):
    k = s.knowledge
    entity = k.entity(ROOM, "正式姓名", aliases=["旧称"], pinned=True)
    setup_failure(k.connection(), "reject_block", "knowledge_alias_blocks")
    with first.捕获(sqlite3.IntegrityError):
        k.confirm_nickname_denial(ROOM, entity, first.修订字段(), 1, persist=True)
    rows = k.corrections.nickname_revisions()
    assert len(rows) == 1 and rows[0]["person_key"] == entity["entity_key"]
    assert not k.corrections.list(ROOM)
    # 在干净库模拟只携带先行日志，验证缺主体时的独立恢复边界。
    folder = s.path.parent / "仅日志"
    folder.mkdir()
    other = first.场景(folder)
    try:
        target = other.knowledge
        target.corrections.nickname_journal.write_bytes(k.corrections.nickname_journal.read_bytes())
        assert target.replay_nickname_revisions(rows) == 1
        assert target.corrections.denies_nickname(ROOM, "member:" + A, "旧称")
        assert first.计数(target, "knowledge_alias_blocks") == (0,)
        seed = folder / "种子.json"
        first.写入(seed, {"source": "离线种子", "groups": {ROOM: [{"name": "正式姓名", "aliases": ["旧称"]}]}})
        other.members.close()
        _, target = other.open()
        for _ in range(2):
            _load_knowledge_data(target, folder, None, seed.name)
            person = target.find_person(ROOM, "正式姓名")
            assert target.blocked_aliases(person["id"]) == {"旧称"}
            assert len(target.corrections.list(ROOM)) == 1
    finally:
        other.close()
    return "封禁表写失败留下完整日志；独立库无主体时仅恢复纠错，种子补主体后补齐封禁且重复启动加载稳定"


def versions(s):
    store = s.knowledge.corrections
    old = first.修订字段(message_id=1)
    ident = store.record(ROOM, old, 1)
    other = store.record(ROOM, first.修订字段("另一旧称", 2), 2)
    untouched = next(row for row in store.list(ROOM) if row.id == other)
    assert {row.id for row in store.list(ROOM, before_id=3)} == {ident, other}
    new = dict(first.修订字段(message_id=3), statement="同日新观察")
    assert store.record(ROOM, new, 3) == ident
    assert {row.id for row in store.list(ROOM, before_id=3)} == {other}
    assert store.revoke(ROOM, ident)
    assert not store.revoke(ROOM, ident)
    assert store.record(ROOM, old, 1) is None
    assert store.list(ROOM) == [untouched]
    s.members.reset_context(ROOM)
    s.members.clear(ROOM)
    s.members.close()
    _, k = s.open()
    assert k.corrections.list(ROOM) == [untouched]
    return "同日替换令旧锚原版本消失；撤销、旧记录重试、清空及重开均保持另一关系值整行不变"


def upgrade(s):
    k = s.knowledge
    path = s.path.parent / "升级.json"
    first.写入(path, {"id": "分段升级", "account": ACCOUNT, "room": ROOM,
                    "remove_aliases": {"待补档案": ["待移旧称"]},
                    "profiles": [{"name": "已应用人物", "memories": [
                        {"key": "资料", "content": "维护确认资料", "tags": []}]}]})
    setup_failure(k.connection(), "reject_progress", "upgrade_alias_progress")
    with first.捕获(sqlite3.IntegrityError):
        apply_upgrade(k, path)
    assert first.计数(k, "knowledge_entities", "knowledge_items", "upgrade_alias_progress") == (0, 0, 0)
    s.members.close()
    _, k = s.open()
    assert apply_upgrade(k, path)
    db = k.connection()
    sql = "SELECT id,revision,content FROM knowledge_items"
    saved = tuple(db.execute(sql).fetchone())
    assert first.计数(k, "applied_upgrades", "upgrade_alias_progress") == (0, 1)
    assert not apply_upgrade(k, path)
    person = k.entity(ROOM, "待补档案", aliases=["待移旧称"], pinned=True)
    assert apply_upgrade(k, path)
    assert k.blocked_aliases(person["id"]) == {"待移旧称"}
    s.members.close()
    _, k = s.open()
    assert not apply_upgrade(k, path)
    assert tuple(k.connection().execute(sql).fetchone()) == saved
    assert first.计数(k, "applied_upgrades", "upgrade_alias_progress") == (1, 1)
    return "首次进度表写失败回滚负载；重试记账、待绑定、补档及重开均未重复改负载条目"


def migration(s):
    first.迁移旧库(s)
    db = s.stores[-1].connection()
    statements = []
    before = db.total_changes
    db.set_trace_callback(statements.append)
    try:
        initialize_database(db, s.dbpath)
    finally:
        db.set_trace_callback(None)
    assert any("person:本群" in sql and "SELECT" in sql for sql in statements)
    writes = {"INSERT", "UPDATE", "DELETE", "ALTER", "DROP", "REPLACE"}
    changed = [sql for sql in statements if sql.lstrip().split(None, 1)[0].upper() in writes]
    assert len(changed) == 2 and all("INTO room_" in sql for sql in changed), changed
    assert db.total_changes == before
    return "复用学11联合迁移夹具，完成后追踪真实建库 SQL，两条目录回填语句实际改动零行，旧表无改删"


def profile(s):
    m, k = s.members, s.knowledge
    entity = k.entity(ROOM, "合成人物", pinned=True)
    item = k.add_memory(ROOM, entity["id"], "资料", "人工确认", "已确认的合成资料", LOCAL_EDITOR)
    request, _ = s.say("/档案 合成人")
    old = m.personality(ROOM)
    m.profile_queries.offer(request, k.profile_candidates(ROOM), m.conversation_snapshot(request), old)
    release, sent = Event(), Event()
    outputs = []
    plugin = Plugin()

    @contextmanager
    def guard(snapshot, personality):
        with m.delivery_guard(snapshot), m.personality_delivery_guard(personality):
            yield

    def reply(message, text, *, delivery_guard):
        with delivery_guard():
            outputs.append(text)
            sent.set()
        return True

    def complete(*args, **kwargs):
        return {"overview": "合成确认后的档案", "sections": [
            {"title": "合成资料", "body": "已确认的合成资料", "source_ids": [item]}]}

    ctx = SimpleNamespace(personality=lambda msg: m.personality(msg.chat_id), response_guard=guard,
                          llm_for=lambda *a, **kw: SimpleNamespace(complete_json=complete), reply=reply, logger=LOG)
    plugin.members, plugin.knowledge = m, k
    plugin._slow = SlowReplies(LOG, name="离线档案")

    def predecessor():
        assert release.wait(5)
        yield

    dispatch = []
    def forward(message):
        dispatch.append(message)
        plugin.on_message(message, ctx)

    ingress = MessageIngress(SimpleNamespace(config={}, members=m, plugins=SimpleNamespace(
        capture=lambda msg: msg, is_active=lambda name: False, dispatch=forward)))
    try:
        key = request.session_id, ROOM, A
        assert plugin._slow.handoff(key, predecessor())
        answer = Message("对", ROOM, sender_id=A, is_group=True, session_id=request.session_id, sequence=100)
        ingress.submit(answer)
        assert dispatch[-1].data["profile_confirmation"] == {"entity_id": entity["id"]}
        m.set_personality(ROOM, "俏皮")
        assert not m.personality_is_current(old) and not outputs
        release.set()
        assert sent.wait(5)
        assert any("合成确认后的档案" in text for text in outputs)
    finally:
        release.set()
        plugin.on_unload(ctx)
    return "真实入站及慢回复队列标注后切换人格，放行队列后旧选择仍生成档案"


def nickname(s):
    k, m = s.knowledge, s.members
    m.register("正式姓名", ROOM, A)
    k.entity(ROOM, "正式姓名", aliases=["旧称"], pinned=True)
    k.link(ROOM, A, "正式姓名", LOCAL_EDITOR)
    entity = k.member_entity(ROOM, A)
    _, number = s.say("我不是旧称")
    fields = first.修订字段(message_id=number)
    assert k.confirm_nickname_denial(ROOM, entity, fields, number, persist=True)
    assert k.resolve_person(ROOM, "旧称") is None
    service = MaintenanceService(k)
    with first.捕获(MemberError):
        service.execute("别名 添加 正式姓名 旧称", LOCAL_EDITOR, current_room=ROOM)
    service.execute("改名 正式姓名 旧称", LOCAL_EDITOR, current_room=ROOM)
    assert k.corrections.denies_nickname(ROOM, "member:" + A, "旧称")
    assert k.resolve_person(ROOM, "旧称")["id"] == entity["id"]
    m.close()
    m, k = s.open()
    _load_knowledge_data(k, s.path.parent, None, None)
    assert k.resolve_person(ROOM, "旧称")["id"] == entity["id"]
    query, _ = s.say("请查旧称原话", B, members=m)
    tool = ConversationEvidence(m, k, m.conversation_snapshot(query), query)
    assert tool.find_people("旧称")["状态"] == "唯一"
    return "有效停用且加别名被拒后，维护改主名成功；启动重放后，历史取材仍唯一解析该旧称"


def cold(s):
    m = s.members
    m.owner_wxid = B
    worker = cold_reply.ColdReply(m, m.room_state)
    incoming, _ = s.say("合成输入")
    admin = Message("", ROOM, sender_id=B, is_group=True)
    ctx = SimpleNamespace(logger=LOG, reply=lambda *_: True,
                          llm_for=lambda *a, **kw: SimpleNamespace(complete_text=lambda *a, **kw: "离线文本"))
    calls, guards = [], []
    facade = ServiceFacade(text_delay={"enabled": False})

    def command(minutes):
        worker.command(admin, ctx, cold_reply.COMMAND, f"{A} {minutes}m")

    def backend(*args):
        calls.append(args)
        command(0)
        raise TextNotSubmitted("离线后端明确忙碌")

    facade.bind(SimpleNamespace(session_id=incoming.session_id, send_text=backend))
    ctx.reply_at = lambda msg, text, delivery_guard: facade.send_text(
        msg.chat_id, text, expected_session=msg.session_id, delivery_guard=delivery_guard)
    with patch.object(cold_reply, "time", return_value=1000):
        command(30)
        assert worker.active(incoming)
        assert not worker.active(Message("", first.他群, sender_id=A, is_group=True))
        worker.reply(incoming, ctx, incoming.text, lambda: guards.append("复查"))
        assert len(calls) == 1 and guards == ["复查", "复查"]
        assert not worker.active(incoming)
    return "真实发送门面遇未提交后重试，首轮离线后端撤销，第二次守卫执行并拦下再次提交"


CASES = (
    ("27", batch_writes), ("29", styles), ("33", journal), ("34", versions), ("35", upgrade),
    ("36", migration), ("38", profile), ("39", nickname), ("70", cold),
)


def main():
    choices = set(sys.argv[1:])
    assert choices <= {number for number, _ in CASES}
    with (OUT / "results.tsv").open(encoding="utf-8", newline="") as table:
        reader = csv.DictReader(table, delimiter="\t")
        assert reader.fieldnames == ["id", "status", "rule", "evidence"]
        rows = list(reader)
        assert [row["id"] for row in rows] == ["终核" + number for number, _ in CASES]
        assert all(row["status"] in {"已证明", "实现反例", "仅有界通过", "未决"}
                   and row["rule"] and row["evidence"] for row in rows)
    run = Path(mkdtemp(prefix="复跑数据-", dir=OUT))
    for number, replay in CASES:
        if choices and number not in choices:
            continue
        folder = run / number
        folder.mkdir()
        session = first.场景(folder, open_now=number != "36")
        try:
            print(f"终核{number} 通过：{replay(session)}", flush=True)
        finally:
            session.close()


if __name__ == "__main__":
    main()
