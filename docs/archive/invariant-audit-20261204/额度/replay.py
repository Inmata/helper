"""冻结源码的离线业务不变量重放。"""
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from itertools import product
import logging
from pathlib import Path
import sqlite3
import sys
import unittest
from threading import Event, RLock, Thread
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

产物 = Path(__file__).resolve().parent
现场 = 产物.parent / "现场"
sys.path.insert(0, str(现场))

from plugins.mention_chat.image_reply import ImageReply
from plugins.mention_chat.song_request import command_song
from wxbot_framework.conversation.members import SnapshotExpired
from wxbot_framework.conversation.planner import SpeakBudget
from wxbot_framework.conversation.slow_replies import SlowReplies
from wxbot_framework.conversation.turns import ConversationTurns, turn_key
from wxbot_framework.integrations.reply_budget import ReadingBudget, ReplyBudget, ReplyCallLimit, ReplyExpired, allocate_limits
from wxbot_framework.memory.proactive import ProactiveCandidates
from wxbot_framework.messaging.message import Message
from wxbot_framework.messaging.delivery import ServiceFacade
from wxbot_framework.storage.migrations import initialize_database

日志 = logging.getLogger("离线重放")
日志.addHandler(logging.NullHandler())
日志.propagate = False
行 = []


def 记录(编号, 分类, 规则, 证据):
    行.append((编号, 分类, 规则, 证据))


def 消息(时间=None, *, 群="合成群", 人="合成人", 连接="合成连接", 序号=1):
    参数 = {} if 时间 is None else {"received_at": 时间}
    return Message("合成请求", 群, sender_id=人, session_id=连接, sequence=序号, is_group=True, **参数)


def 额度():
    大数 = 10**900
    样本数 = 0
    for 长度 in range(5):
        for 需求 in product((0, 1, 2, 大数), repeat=长度):
            for 总额 in (0, 1, 2, 3, 4, 大数 // 2, 大数, 大数 * 5):
                分配 = allocate_limits(需求, 总额)
                assert len(分配) == len(需求)
                assert sum(分配) == min(sum(需求), 总额)
                assert all(type(x) is int and 0 <= x <= y for x, y in zip(分配, 需求))
                样本数 += 1
    记录("额01", "已证明", "任意非负整数需求的分配守恒", f"整数归纳见报告；{样本数} 组真实函数，含 901 位整数")
    预算 = ReadingBudget()
    assert not 预算.excerpt("甲", "甲乙🙂", additional_bytes=2)
    assert 预算.used_bytes == 0 and not 预算.sources
    assert 预算.excerpt("甲", "甲乙🙂", additional_bytes=3) == "甲"
    try:
        with 预算.allot(1, byte_share=(7, 15997)):
            assert 预算.available_bytes == 7
            with 预算.allot(0, byte_share=(1, 2)):
                assert 预算.available_bytes == 3
                assert not 预算.excerpt("乙", "新来源")
                assert 预算.excerpt("甲", "甲乙🙂", additional_bytes=0) == "甲"
                assert 预算.excerpt("甲", "甲乙🙂") == "甲乙"
                assert 预算.used_bytes == 6
                raise ValueError("合成退出")
    except ValueError:
        pass
    assert 预算.available_bytes == 15994 and 预算.available == 99
    assert 预算.excerpt("甲", "甲乙🙂", additional_bytes=4) == "甲乙🙂"
    assert 预算.excerpt("甲", "乙🙂", 1) == "乙🙂"
    assert 预算.used_bytes == 17 and 预算.sources == {"甲": {0: 10, 1: 7}}
    记录("额02", "已证明", "来源与偏移的 UTF-8 前缀账本", "2 层窗口，空读、重读、扩读、异偏移与异常退出")
    assert 预算.excerpt("甲", "丙丁😃", additional_bytes=0) == "丙丁😃"
    assert 预算.used_bytes == 17
    from wxbot_framework.conversation.evidence_tools import ConversationEvidence
    from wxbot_framework.memory.corrections import VerifiedCorrections

    连接 = 候选库()
    try:
        成员 = SimpleNamespace(config_file=产物 / "合成成员.json", account="合成账号",
                             database=SimpleNamespace(lock=RLock()), connection=lambda: 连接,
                             transaction=lambda: 连接)
        更正 = VerifiedCorrections(成员)
        快照 = SimpleNamespace(room="合成群", anchor_id=10)
        证据 = ConversationEvidence(成员, SimpleNamespace(corrections=更正), 快照, 消息())
        字段 = dict(scope="本群", subject_key="合成人", subject="合成人", relation="试验",
                  kind="说明", statement="甲", names=(), phrases=(), effective_on="2026-12-03",
                  observed_on="2026-12-03", source={"消息编号": 1})
        原编号 = 更正.record("合成群", 字段, 1)
        旧读 = 证据.read_corrections()
        assert 旧读["资料"][0]["详情"]["事实"] == "甲" and 证据.reading.used_bytes == 3
        新编号 = 更正.record("合成群", dict(字段, statement="乙", source={"消息编号": 2}), 2)
        assert 原编号 == 新编号
        新读 = 证据.read_corrections()
        assert 新读["资料"][0]["详情"]["事实"] == "乙" and 证据.reading.used_bytes == 3
    finally:
        连接.close()
    记录("额03", "实现反例", "已核实更正在同一标识下改文后复用旧字节额度",
       "真实 SQLite 更新保留编号；同一取材实例两次读入不同正文，已用一直为 3 字节")


def 计时():
    时 = [100]
    预算 = ReplyBudget(100, clock=lambda: 时[0])
    时[0] = 104
    try:
        with 预算.searching():
            时[0] = 124
            assert 预算.clock() == 104
            assert 预算.remaining(200, kind="search", until=105) == 86
            raise ValueError("合成检索失败")
    except ValueError:
        pass
    assert 预算.clock() == 104
    时[0] = 127
    assert 预算.clock() == 107
    with 预算.searching():
        时[0] = 130
        assert 预算.clock() == 107
        预算.remaining(200, kind="search")
        try:
            预算.remaining(200, kind="search")
        except ReplyCallLimit:
            pass
        else:
            raise AssertionError("第三次搜索调用应拒绝")
    预算.closed = True
    try:
        预算.remaining(2)
    except ReplyExpired:
        pass
    else:
        raise AssertionError("关闭后应拒绝")
    assert ReplyBudget(130, clock=lambda: 时[0]).calls == {}
    记录("额04", "已证明", "串行检索冻结逻辑计时且失败后恢复", "两个搜索区间，首区间异常退出，搜索额度用尽与关闭各一次")
    try:
        重入 = ReplyBudget(130, clock=lambda: 时[0])
        with 重入.searching():
            with 重入.searching():
                pass
    except TypeError:
        pass
    else:
        raise AssertionError("重入应复现外层退出减去空值")
    记录("额05", "实现反例", "公开计时器容许嵌套搜索并恢复", "外层进入、内层进入、内层退出、外层退出触发 TypeError；正常入口未发现嵌套")


def 队列():
    队 = SlowReplies(日志, capacity=3)
    启动, 放行, 完毕, 别人开始, 别人完成, 别人放行 = (Event() for _ in range(6))
    顺序 = []
    满 = []
    def 首项():
        顺序.append("开始")
        启动.set()
        放行.wait(5)
        顺序.append("失败")
        raise ValueError("合成失败")
        yield

    def 跟进():
        顺序.append("跟进")
        完毕.set()
        yield

    def 外键():
        别人开始.set()
        别人放行.wait(5)
        别人完成.set()
        yield

    try:
        assert not 队.queue_if_active("同键", 跟进)
        assert 队.handoff("同键", 首项())
        assert 启动.wait(2)
        assert 队.queue_if_active("同键", 跟进)
        assert 队.handoff("外键", 外键())
        assert 别人开始.wait(2)
        assert 顺序 == ["开始"]
        assert 队.queue_if_active("同键", 跟进, on_full=lambda: 满.append(True))
        assert 满 == [True]
        别人放行.set()
        assert 别人完成.wait(2)
        放行.set()
        assert 完毕.wait(2)
    finally:
        放行.set()
        别人放行.set()
        队.close()
    assert 顺序[:3] == ["开始", "失败", "跟进"]
    assert not 队.busy()
    assert 队.queue_if_active("同键", 跟进)
    assert not 队.handoff("同键", 跟进())
    重开 = SlowReplies(日志)
    try:
        assert not 重开.busy()
    finally:
        重开.close()
    记录("额06", "已证明", "单生产者同键队列串行且失败可推进", "首项阻塞时异键完成，首项失败后同键推进，满队拒绝，关停及新队列")

    队 = SlowReplies(日志)
    开始 = [Event(), Event()]
    放行 = Event()
    def 回调(下标):
        开始[下标].set()
        放行.wait(5)
        yield

    try:
        assert not 队.queue_if_active("同键", lambda: 回调(0))
        assert not 队.queue_if_active("同键", lambda: 回调(1))
        assert 队.handoff("同键", 回调(0)) and 开始[0].wait(2)
        assert 队.handoff("同键", 回调(1)) and 开始[1].wait(2)
    finally:
        # 两个工作线程会争删同键。捕获线程异常，保留实际并发证据。
        异常 = []
        with patch("threading.excepthook", lambda e: 异常.append(e.exc_type)):
            放行.set()
            队.close()
    assert 异常 == [KeyError]
    记录("额07", "实现反例", "组件若允许多生产者分步交接仍保持同键串行", "两次探测、两次交接，两个回调同时阻塞；收尾出现 KeyError")


def 轮次():
    def 重放(同刻=False, 清空=False):
        轮 = ConversationTurns()
        旧 = 轮.open(消息(1), "旧问", 0)
        轮.close(旧)
        新 = 轮.open(消息(1 if 同刻 else 2), "新问", 0)
        轮.sent(新, "新答")
        轮.close(新)
        if 清空:
            轮.clear(旧.message.chat_id)
        轮.sent(旧, "旧答", allow_closed=True)
        查 = 轮.continuation(消息(monotonic()+0.1))
        assert 查 is not None
        return 查.text

    assert 重放() == "新答"
    assert 重放(同刻=True) == "旧答"
    assert 重放(清空=True) == "旧答"
    仅一轮 = ConversationTurns()
    旧 = 仅一轮.open(消息(1), "旧问", 0)
    仅一轮.clear(旧.message.chat_id)
    仅一轮.sent(旧, "旧答", allow_closed=True)
    assert 仅一轮.continuation(消息(monotonic()+0.1)).text == "旧答"
    assert ConversationTurns().continuation(消息()) is None
    记录("额08", "已证明", "更新请求仍已登记时，旧确认不能覆盖", "严格大于时保留新答，新对象初始无答")
    记录("额09", "实现反例", "同刻的旧确认不能覆盖更新请求", "同键同刻打开两轮，各已关闭，旧确认覆盖新答；消息时间取单调钟，无唯一约束")
    记录("额10", "实现反例", "轮次组件清空后拒绝迟到的旧确认", "开旧轮、清空、直接走 allow_closed 即可重建旧答；正常到期回调另有快照守卫")


def 候选库(数据库快照=None):
    连接 = sqlite3.connect(":memory:")
    连接.row_factory = sqlite3.Row
    if 数据库快照 is None:
        initialize_database(连接, 产物 / "合成记忆.sqlite")
    else:
        连接.deserialize(数据库快照)
    return 连接


def 主动():
    连接 = 候选库()
    旧日 = datetime(2026, 12, 3, 15, 59, tzinfo=timezone.utc)
    新日 = 旧日 + timedelta(minutes=1)
    时 = [新日 + timedelta(minutes=1)]
    知识 = SimpleNamespace(account="合成账号甲", lock=RLock(), connection=lambda: 连接,
                           database=SimpleNamespace(transaction=lambda: 连接))
    # sqlite3 的上下文管理器返回真实连接，提交与查询均落在 SQLite。
    候选 = ProactiveCandidates(知识, clock=lambda: 时[0])
    前 = 候选.schedule("合成群", "旧进程", 旧日, 1, 0)
    后 = 候选.schedule("合成群", "旧进程", 新日, 2, 0)
    漏 = 候选.schedule("合成群", "旧进程", 新日, 3, 0)
    中 = 候选.schedule("合成群", "旧进程", 新日, 4, 0)
    候选.update(前, "unknown")
    候选.update(后, "sent")
    候选.update(中, "model_called")
    候选.update(候选.schedule("别群", "旧进程", 新日, 0, 0), "sent")
    知识.account = "合成账号乙"
    候选.update(候选.schedule("合成群", "旧进程", 新日, 0, 0), "sent")
    知识.account = "合成账号甲"
    assert 候选.usage("合成群", 旧日, cooldown_minutes=1) == (1, False)
    assert 候选.usage("合成群", 新日, cooldown_minutes=1) == (1, False)
    assert 候选.usage("合成群", 新日 + timedelta(minutes=1), cooldown_minutes=1) == (1, True)
    assert 连接.execute("SELECT due_at <> sent_at FROM proactive_candidates WHERE id=?", (前,)).fetchone()[0]
    快照 = 连接.serialize()
    连接.close()
    连接 = 候选库(快照)
    try:
        新候选 = ProactiveCandidates(知识, clock=lambda: 时[0])
        for _ in range(2):
            新候选.miss_stale("新进程")
        assert [新候选.status_of(i) for i in (前, 后, 漏, 中)] == ["unknown", "sent", "missed", "model_called"]
        assert 新候选.usage("合成群", 新日, cooldown_minutes=0) == (1, True)
    finally:
        连接.close()
    记录("额11", "已证明", "北京时间按计划日期统计已发与未知，冷却按最近计划时间", "两账号、两群、两天，回执时间跨日；冷却含等号")
    记录("额12", "已证明", "定时持久账本重启只把旧进程 scheduled 标成 missed", "SQLite 序列化后重开，两次恢复；model_called 保留且不占额")
    预算 = SpeakBudget(clock=lambda: 100)
    assert not 预算.reserve("合成群")
    assert 预算.reserve("合成群") == "busy"
    预算.mark_sent("合成群")
    预算.release("合成群", sent=True)
    assert 预算.count("合成群") == 1
    assert SpeakBudget(clock=lambda: 101).count("合成群") == 0
    记录("额13", "仅有界通过", "主动事件与定时共用内存占位，重启归零", "单群一次同键竞争、确认、释放、新实例")


def 媒体():
    for 动作 in ("失效", "关闭", "切连接", "发送失败", "正常", "截止后提交"):
        开始, 放行, 返回, 收尾 = (Event() for _ in range(4))
        等门面 = Event()
        时 = [1000]
        有效 = [True]
        提交 = []
        尝试 = []

        @contextmanager
        def 守卫(*_):
            if not 有效[0]:
                raise SnapshotExpired("合成快照失效")
            yield

        def 原生提交(_群, _路径):
            尝试.append(动作)
            return 动作 != "发送失败"

        门面 = ServiceFacade()
        门面.bind(SimpleNamespace(session_id="合成连接", send_image=原生提交))

        def 发图(请求, 路径, *, delivery_guard, **_):
            等门面.set()
            return 门面.send_image(请求.chat_id, 路径, expected_session=请求.session_id, delivery_guard=delivery_guard)

        def 远端(*_, **__):
            提交.append(动作)
            开始.set()
            assert 放行.wait(5)
            返回.set()
            return SimpleNamespace(path=产物 / "合成远端结果.png")

        图 = ImageReply()
        上下文 = SimpleNamespace(
            capabilities={"group.image.send"}, members=SimpleNamespace(
                conversation_snapshot=lambda _: SimpleNamespace(anchor_id=1)),
            magpie=None, personality=lambda _: None, response_guard=守卫, logger=日志, reply_image=发图)
        状态 = SimpleNamespace(submit=lambda *_, **__: None)
        图._status = 状态
        原收尾 = 图._finish

        def 通知收尾(任务):
            原收尾(任务)
            收尾.set()

        with patch.object(图, "_finish", 通知收尾), patch(
                "plugins.mention_chat.image_reply.MagpieImages",
                lambda *_: SimpleNamespace(submit=远端)), patch(
                "plugins.mention_chat.image_reply.time", SimpleNamespace(monotonic=lambda: 时[0])):
            请求 = 消息()
            图.request(请求, 上下文, "画水彩橘猫")
            任务 = 图._jobs[turn_key(请求)]
            # 从已整理要求处注入公开生成服务的合成输入，后半程仍走实际工作线程。
            任务.plan = SimpleNamespace(instruction="合成画图", references=())
            图.start(上下文, 状态)
            try:
                assert 开始.wait(2)
                if 动作 == "失效":
                    有效[0] = False
                if 动作 == "切连接":
                    门面.cancel_pending()
                if 动作 == "关闭":
                    关闭者 = Thread(target=图.close)
                    关闭者.start()
                    assert 图.stopped.wait(2) and 收尾.wait(2)
                    关闭者.join(2)
                    assert not 关闭者.is_alive()
                if 动作 == "截止后提交":
                    with 门面._send_lock:
                        放行.set()
                        assert 返回.wait(2) and 等门面.wait(2)
                        assert not 尝试
                        时[0] = 任务.deadline + 1
                else:
                    放行.set()
                assert 返回.wait(2) and 收尾.wait(2)
            finally:
                放行.set()
                if not 图.stopped.is_set():
                    图.close()
            assert 提交 == [动作]
            assert 尝试 == ([动作] if 动作 in ("正常", "发送失败", "截止后提交") else [])
            assert 任务.stage == {"失效": "cancelled", "关闭": "cancelled",
                                 "正常": "complete", "发送失败": "delivery_unknown", "切连接": "delivery_unknown",
                                 "截止后提交": "complete"}[动作]
            assert not 图.busy()
    assert not ImageReply().busy()
    记录("额14", "仅有界通过", "生图快照失效或关停后不提交迟到成品", "五条单任务轨迹：失效、关闭后迟到、断开连接、提交失败、正常；调用实际发送门面和合成后端")
    记录("额20", "实现反例", "生图等待发送锁跨越任务截止后仍提交",
       "成品就绪后持住真实发送锁，人工单调钟跨过任务截止再放行，合成后端收到一笔")
    记录("额15", "未决", "媒体原生提交以后到真实群送达的取消和恢复", "外部边界只定义本地提交和返回；另见报告接收回调的交界")
def 点歌():
    from plugins.mention_chat.song_request import Song, Songbook

    assert command_song("").mode == "song_any" and command_song("").a_cappella
    曲库 = Songbook()
    清唱 = 产物 / "合成清唱.wav"
    伴奏 = 产物 / "合成伴奏.wav"
    曲目 = Song("合成曲", "合成歌手", "", (), 伴奏, 清唱)
    for 命令, 期望文件, 成功 in (("合成曲", 清唱, True), ("伴奏 合成曲", 伴奏, True), ("合成曲", 清唱, False)):
        结果 = []
        def 发语音(_请求, 片段, *, transcript, delivery_guard):
            with delivery_guard():
                结果.append((片段, transcript))
                return 成功
        上下文 = SimpleNamespace(capabilities={"voice.send"}, reply_voice=发语音, logger=日志)
        with patch.object(曲库, "catalog", return_value=[曲目]) as 读取, patch(
                "plugins.mention_chat.song_request.song_voice_clip", return_value="合成音频".encode()) as 解码:
            回答 = 曲库.respond(消息(), 上下文, command_song(命令), nullcontext, nullcontext, Event())
        读取.assert_called_once_with()
        解码.assert_called_once_with(期望文件)
        assert len(结果) == 1 and 结果[0][0] == "合成音频".encode()
        assert bool(回答) == 成功 and ("清唱" if 期望文件 == 清唱 else "带伴奏") in 结果[0][1]
    记录("额16", "仅有界通过", "手动点歌默认清唱且未确认提交不盲补",
       "一条无参数解析、三条一次曲库读取和一次提交轨迹，覆盖两种唱法及未确认")


def 语音():
    from tests.test_voice_reply import VoiceTests

    样本 = (
        "test_automatic_timeout_keeps_worker_and_discards_only_the_late_audio",
        "test_next_request_recreates_worker_after_failure",
        "test_shutdown_cancels_warmup_without_restarting_worker",
    )
    结果 = unittest.TestResult()
    unittest.TestSuite(VoiceTests(名称) for 名称 in 样本).run(结果)
    assert 结果.testsRun == len(样本) and 结果.wasSuccessful(), (结果.errors, 结果.failures)
    记录("额17", "仅有界通过", "合成语音迟到时先排空旧音频，故障后重新起进程，关闭后不补发",
       "三条离线用例，合成管道子进程与合成发送后端；故障重试含两类异常")


def 接收():
    from plugins._shared.stickers import sticker_catalog
    from tests.test_image_receiver import EVENT, XML_WITH_ORIGINAL
    from wxbot_framework.image_metadata import ImageStore
    from wxbot_framework.image_receiver import ImageReceiver

    for 模式 in ("重试", "断开", "关闭"):
        开始, 放行, 事件到达 = (Event() for _ in range(3))
        当前 = [True]
        结果 = []
        次数 = []
        def 下载(元数据, _):
            次数.append(bool(元数据.cdnbigimgurl))
            if 模式 == "重试":
                return len(次数) == 2
            开始.set()
            assert 放行.wait(5)
            return True

        def 通知(资料):
            结果.append(资料)
            事件到达.set()

        仓库 = ImageStore(产物, "wxid_synthetic")
        with patch.object(仓库, "commit_file", return_value=产物 / "合成图片.png") as 落盘, patch.object(
                ImageReceiver, "_new_download_path", return_value=产物 / "合成图片.part"):
            接收器 = ImageReceiver(仓库, 下载, 通知, lambda: 当前[0])
            try:
                assert 接收器.submit(dict(EVENT, raw_content=XML_WITH_ORIGINAL))
                if 模式 == "重试":
                    assert 事件到达.wait(2)
                else:
                    assert 开始.wait(2)
                    if 模式 == "关闭":
                        接收器.close(timeout=0)
                        assert 接收器.is_alive
                    当前[0] = False
            finally:
                放行.set()
                接收器.close(timeout=2)
            assert not 接收器.is_alive
            if 模式 == "重试":
                assert 次数 == [True, False] and 落盘.call_count == 1
                assert len(结果) == 1 and 结果[0]["image_status"] == "ready"
                assert "raw_content" not in 结果[0] and "aeskey" not in 结果[0]["image_metadata"]
            else:
                assert 次数 == [True] and not 结果 and 落盘.call_count == 0
    记录("额18", "仅有界通过", "接收图片按候选退回下载且失效后丢弃迟到结果",
       "三条单事件轨迹，每条最多两次下载；真实解析与队列，替换下载、落盘边界")
    目录 = sticker_catalog()
    assert {"吃瓜", "给您鼓掌", "这对吗"} <= 目录.keys()
    assert all(名称 == 路径.stem and 路径.is_file() for 名称, 路径 in 目录.items())
    记录("额19", "仅有界通过", "内置表情目录按文件名提供当前实际存在的素材",
       f"冻结目录一次实际读取，共 {len(目录)} 张")


if __name__ == "__main__":
    for 重放 in (额度, 计时, 队列, 轮次, 主动, 媒体, 点歌, 语音, 接收):
        重放()
    表 = ["id\tstatus\trule\tevidence", *("\t".join(列) for 列 in 行)]
    断言分类 = {"已证明", "实现反例", "仅有界通过", "未决"}
    assert len({列[0] for 列 in 行}) == len(行)
    assert {列[1] for 列 in 行} == 断言分类
    (产物 / "results.tsv").write_text("\n".join(表) + "\n", encoding="utf-8")
    for 分类 in ("已证明", "实现反例", "仅有界通过", "未决"):
        print(分类, sum(列[1] == 分类 for 列 in 行))
