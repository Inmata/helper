"""九项终核，使用冻结源码、原离线夹具和必要的真实写点探针。"""
import csv
import importlib.util
import logging
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from time import time
from uuid import uuid4

sys.dont_write_bytecode = True
OUT = Path(__file__).resolve().parent
ROOT = OUT.parent / "现场"


def load_package(name):
    spec = importlib.util.spec_from_file_location(name, OUT.parent / name / "replay.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


handoff = load_package("交接复核")
delivery = load_package("交付")
index = load_package("索引补查")

from tests.test_image_receiver import PNG, XML_WITH_ORIGINAL
from wxbot_framework.app.bootstrap import release
from wxbot_framework.app.checks import check_plugins
from wxbot_framework.app.maintenance import ADMIN_ROOTS, MaintenanceRouter
from wxbot_framework.config import ConfigStore
from wxbot_framework.conversation import cold_state
from wxbot_framework.conversation.room_state import RoomStateStore
from wxbot_framework.image_metadata import ImageStore
from wxbot_framework.image_receiver import ImageReceiver
from wxbot_framework.messaging.message import Message
from wxbot_framework.plugin_engine.manager import PluginManager

ROOM, BOT, PLAYER = handoff.ROOM, handoff.BOT, handoff.PLAYER


def echo(directory):
    handoff.receipt_case(directory, 2, mismatched=True)


def ingress(directory):
    with handoff.members_at(directory) as members:
        entry, dispatched, learned = handoff.ingress(members)
        db = members.connection()
        with db:
            db.execute("""CREATE TRIGGER fail_history BEFORE INSERT ON messages
                          BEGIN SELECT RAISE(ABORT, '离线写入失败'); END""")
        for i, enabled in enumerate((False, True), 1):
            entry.submit(Message("正文", ROOM, sender_id=PLAYER, is_group=True, session_id="入口",
                                 sequence=i, data={"dispatch_to_plugins": enabled}))
        assert [(m.sequence, m.dispatch_sequence) for m in dispatched] == [(2, 2)]
        assert not learned and handoff.query(members, "SELECT COUNT(*) FROM messages") == [(0,)]
        with db:
            db.execute("DROP TRIGGER fail_history")
        entry.submit(Message("正文", ROOM, sender_id=PLAYER, is_group=True, session_id="入口",
                             sequence=2))
        assert dispatched[-1].dispatch_sequence == 3 and learned == [True]
        assert handoff.query(members, "SELECT sequence FROM messages") == [(2,)]


def commands(directory):
    with handoff.members_at(directory) as members:
        router = MaintenanceRouter(SimpleNamespace(members=members), None)
        entry, dispatched, _ = handoff.ingress(members, router=router)
        for sequence, root in enumerate(sorted(ADMIN_ROOTS), 1):
            entry.submit(Message(f"@机器人\u2005 {root} 参数", ROOM, sender_id=PLAYER, is_group=True,
                                 session_id="指令", sequence=sequence,
                                 data={"quote": {"svrid": "42"}, "at_members": (BOT,)}))
        assert router.queue.qsize() == len(ADMIN_ROOTS) and not dispatched
        # 同一维护命令在冷处理入口提前发给冷处理插件，维护队列不增。
        entry.app.room_state = RoomStateStore(members)
        entry.app.room_state.put(ROOM, cold_state.FEATURE, {PLAYER: {"until": time() + 60}})
        entry.submit(Message("/成员", ROOM, sender_id=PLAYER, is_group=True,
                             session_id="指令", sequence=100))
        assert router.queue.qsize() == len(ADMIN_ROOTS)
        assert len(dispatched) == 1 and dispatched[0].data["cold_at_ingress"]
        router.close()


def images(directory):
    directory.mkdir()
    current = True
    delivered, committed = [], []
    store = ImageStore(directory, BOT)
    commit = store.commit_file

    def commit_then_invalidate(*args, **kwargs):
        nonlocal current
        path = commit(*args, **kwargs)
        committed.append(path)
        current = False
        return path

    def download(_metadata, path):
        path.write_bytes(PNG)
        return True

    with patch.object(store, "commit_file", side_effect=commit_then_invalidate):
        receiver = ImageReceiver(store, download, delivered.append, lambda: current)
        try:
            assert receiver.submit({"raw_content": XML_WITH_ORIGINAL, "wx_type": 3, "sequence": 101})
            with receiver._queue.all_tasks_done:
                assert receiver._queue.all_tasks_done.wait_for(lambda: receiver._queue.unfinished_tasks == 0, 4)
            assert len(committed) == 1 and committed[0].read_bytes() == PNG
            assert not delivered
        finally:
            receiver.close()
        assert not receiver.is_alive
    with handoff.members_at(directory / "历史") as members:
        for status in ("ready", "failed", "skipped"):
            assert not members.record(Message("", ROOM, type=3, sender_id=PLAYER, is_group=True,
                                              session_id="图片", data={"image_status": status}))
        assert handoff.query(members, "SELECT COUNT(*) FROM messages") == [(0,)]


def lifecycle(directory):
    with handoff.members_at(directory) as members:
        db = members.database
        members.connection()
        cfg = ConfigStore(handoff.json_file(directory, "bot.json", {}))
        manager = PluginManager(ROOT / "plugins", cfg, handoff.ServiceFacade(), handoff.CAPS, member_store=members)
        manager.load_one("echo")
        old = manager.records["echo"]
        started, proceed = threading.Event(), threading.Event()
        observed, errors = [], []

        def unload(_context):
            started.set()
            if not proceed.wait(8):
                errors.append("卸载门闩超时")
                return
            try:
                db.connection().execute("SELECT 1")
            except RuntimeError as error:
                observed.append(str(error))

        def reload():
            try:
                manager.load_one("echo")
            except Exception as error:
                errors.append(error)

        app = SimpleNamespace(stop_event=threading.Event(), service=manager.service,
                              _disconnect=lambda: True, maintenance_router=None, hourly_scheduler=None,
                              memory_worker=None, plugins=manager, members=members, last_cleanup=True)
        with patch.object(old.instance, "on_unload", side_effect=unload, create=True):
            thread = threading.Thread(target=reload)
            thread.start()
            try:
                assert started.wait(4) and manager.records["echo"] is not old
                thread.join(5)
                assert not thread.is_alive() and old.thread.is_alive() and not errors
                release(app)
                assert db.closed and old.thread.is_alive() and not manager.records
            finally:
                proceed.set()
                thread.join(5)
                assert old.join()
                manager.shutdown()
        assert observed == ["数据库已关闭"] and not errors


def capability(directory):
    index.ROWS["补查-六"][2](directory)
    store = ConfigStore(directory / "config.json")
    manager = PluginManager(directory / "plugins", store, object(), set())
    specs = {"required": manager.discover()["required"]}
    cfg = store.load()
    # 同一份清单，预检的 LLM 文件门禁与管理器的后端门禁独立。
    cfg["plugins"]["required"]["enabled"] = False
    check_plugins(None, store, cfg, specs)
    cfg["plugins"]["required"]["enabled"] = True
    index.expect(FileNotFoundError, lambda: check_plugins(None, store, cfg, specs))


def config(directory):
    index.ROWS["补查-七"][2](directory)
    store = ConfigStore(directory / "config.json")
    # 业务启停入口只传布尔值。直接调用公共配置方法则遵循 bool 转换。
    store.set_enabled("old", "false")
    assert ConfigStore(store.path).load()["plugins"]["old"] == {"mode": "正常", "enabled": True}
    store.update_section("plugins", {"old": {"enabled": False}})
    assert ConfigStore(store.path).load()["plugins"]["old"] == {"enabled": False}


CASES = (
    ("终核05", "实现反例", "归因要求结构艾特完全匹配的候选命题被反驳，真实发送人归属未决", echo),
    ("终核09", "已证明", "正常入口先编号再尝试写库，写库异常不改变后续分流资格", ingress),
    ("终核11", "已证明", "正常清醒群入口的维护根在插件前消费，原全组合未决", commands),
    ("终核13", "已证明", "普通图片按候选推进且与群文本历史分离，提交与投递有独立检查", images),
    ("终核15", "已证明", "未过期活动局的失败回复保留进度，合法成功存盘可续局", lambda _: delivery.idioms()),
    ("终核21", "实现反例", "全部用库方停妥才关库，热重载移出的旧卸载线程可反驳", lifecycle),
    ("终核25", "实现反例", "启停异常后运行与持久标志仍一致，停用保存失败可反驳", handoff.plugins),
    ("终核74", "已证明", "显式预检的必需 LLM 与插件准备的后端能力分别门禁", capability),
    ("终核75", "已证明", "受校验的单实例串行写入及同节浅更新保留未指定键", config),
)


def main():
    log = OUT / "复跑.log"
    logging.basicConfig(filename=log, encoding="utf-8", level=logging.WARNING)
    work = OUT / "复跑数据" / uuid4().hex
    work.mkdir(parents=True)
    for identifier, status, _rule, run in CASES:
        run(work / identifier)
        print(identifier, status, flush=True)
    with (OUT / "results.tsv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(("id", "status", "rule", "evidence"))
        for identifier, status, rule, run in CASES:
            name = "delivery.idioms" if identifier == "终核15" else run.__name__
            writer.writerow((identifier, status, rule, f"report.md#{identifier}；replay.py::{name}"))


if __name__ == "__main__":
    main()
