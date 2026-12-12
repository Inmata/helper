"""艾特回复的看图 / 联网：图片索引、引用图片解析、工具编排、模型输入与端到端发送（不连网）。"""
import io
import hashlib
import json
import logging
import sys
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from plugins.mention_chat import Plugin
from wxbot_framework.conversation.tool_router import ActionDecision
from tests.support.recyclable_tempdir import RecyclableTemporaryDirectory
from tests.test_mention_chat import ROOM, FakeCtx, FakeMembers, mention
from wxbot_framework.conversation.dialogue import SYSTEM, Dialogue
from wxbot_framework.conversation.members import ConversationSnapshot
from wxbot_framework.conversation import mention_tools as mention_tools_module
from wxbot_framework.conversation.mention_tools import (ASK_FOR_IMAGE, ASK_WHICH_IMAGE, ASK_WHICH_OTHER_IMAGE,
                                                        NO_IMAGE_SUPPORT, QUOTED_IMAGE_MISSING, MentionTools, previous_question,
                                                        read_tool_options, strip_links)
from wxbot_framework.conversation.tool_router import MAX_QUESTION_CHARS, JevToolRouter
from wxbot_framework.integrations.jev import JevClient
from wxbot_framework.integrations.magpie_tools import (MagpieResult, MagpieTools, MagpieToolsUnavailableError,
                                                       _McpEndpoint)
from wxbot_framework.image_metadata import ImageStore
from wxbot_framework.image_receiver import ImageReceiver
from wxbot_framework.messaging.mentions import parse_quote
from wxbot_framework.plugin_engine.manager import PluginRecord
from wxbot_framework.recent_images import RECENT_IMAGES, RecentImages

NATIVE = Path(__file__).resolve().parent.parent / "native"
SENDER = "wxid_player"
OTHER = "wxid_other"
ROBOT = "wxid_robot"
MD5 = "fedcba9876543210fedcba9876543210"
AESKEY = "0123456789abcdef0123456789abcdef"
SEARCH_TEXT = ("Python 3.14 已发布（[python.org](https://www.python.org/downloads/?utm_source=openai)）。\n"
               "来源：[Release](https://docs.python.org/3/whatsnew/3.14.html?utm_source=openai&x=1)")
LOGGER = logging.getLogger("MentionToolsTests")


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def image(index, *, room=ROOM, sender=SENDER, status="ready", message_id=None, md5="", path=None, error="", wx_type=3):
    data = {"chat_id": room, "sender_id": sender, "image_status": status, "sequence": message_id or 1,
            "native_message_id": str(message_id or ""), "image_metadata": {"md5": md5} if md5 else {},
            "image_path": path or f"C:/images/{message_id or 1}.png", "image_error": error, "wx_type": wx_type}
    return index.note(data)


class FakeJev:
    """按问题类型给概率：instructions 里含“图片”算看图判断，否则算搜索判断。"""

    def __init__(self, vision=0.0, search=0.0, error=None):
        self.vision, self.search, self.error = vision, search, error
        self.calls, self.timeouts = [], []

    def noul(self, state, questions, *, timeout=None):
        if "当前发言" in state:
            return [0.01] * len(questions)
        if "拟发送的回答" in state:
            return [0.05, 0.05, 0.05] if len(questions) == 3 else [0.95]
        kind = "vision" if "图片" in questions[0]["instructions"] else "search"
        self.calls.append((kind, state))
        self.timeouts.append(timeout)
        if self.error:
            raise self.error
        return [self.vision if kind == "vision" else self.search]


class FakeMagpie:
    max_result_chars = 4000

    def __init__(self, vision="图里是一只橘猫，牌子上写着 199 元", search=SEARCH_TEXT, error=None):
        self.vision_text, self.search_text, self.error = vision, search, error
        self.images, self.queries, self.timeouts = [], [], []

    def analyze_image(self, path, prompt="", *, max_chars=None, timeout=None):
        self.images.append((path, prompt))
        self.timeouts.append(timeout)
        if self.error:
            raise self.error
        return MagpieResult(self.vision_text)

    def search(self, query, *, max_chars=None, timeout=None):
        self.queries.append(query)
        self.timeouts.append(timeout)
        if self.error:
            raise self.error
        return MagpieResult(self.search_text)


def tools(index, jev=None, magpie=None, *, supported=True, clock=None, budget=60):
    magpie = magpie if magpie is not None else FakeMagpie()
    return MentionTools(router=JevToolRouter(jev), magpie=lambda: magpie, images=index,
                        image_supported=supported, logger=LOGGER, clock=clock or Clock(), budget=budget), magpie


class RecentImagesTests(unittest.TestCase):
    def test_pending_update_keeps_first_seen_time_and_fills_path(self):
        clock = Clock(10)
        index = RecentImages(clock=clock)
        image(index, status="pending", message_id=5, path="")
        clock.now = 13
        record = image(index, status="ready", message_id=5, md5=MD5.upper(), path="C:/images/5.png")
        self.assertEqual((record.status, record.seen_at, record.path, record.md5), ("ready", 10, "C:/images/5.png", MD5))
        self.assertEqual(len(index.recent(ROOM, SENDER, before=20, within=120)), 1)

    def test_failed_record_keeps_reason_but_no_path(self):
        record = image(RecentImages(), status="failed", message_id=6, error="图片下载或保存失败")
        self.assertEqual((record.path, record.error), ("", "图片下载或保存失败"))

    def test_quote_matches_message_id_first_then_md5(self):
        index = RecentImages(clock=Clock())
        image(index, message_id=1, md5=MD5)
        image(index, message_id=2, md5="0" * 32)
        self.assertEqual(index.quoted(ROOM, svrid="2", md5=MD5).native_message_id, "2")
        self.assertIsNone(index.quoted(ROOM, svrid="999", md5=MD5))
        self.assertEqual(index.quoted(ROOM, md5=MD5).native_message_id, "1")
        self.assertIsNone(index.quoted(ROOM, svrid="999", md5="1" * 32))
        self.assertIsNone(index.quoted("other@chatroom", svrid="1"))

    def test_recent_is_limited_to_sender_and_window(self):
        clock = Clock(100)
        index = RecentImages(clock=clock)
        image(index, message_id=1)
        image(index, message_id=2, sender=OTHER)
        clock.now = 300
        image(index, message_id=3)
        self.assertEqual([r.native_message_id for r in index.recent(ROOM, SENDER, before=310, within=120)], ["3"])
        # 提问之后才到的图片不算这次提问附带的图。
        self.assertEqual(index.recent(ROOM, SENDER, before=50, within=120), ())
        self.assertEqual([r.native_message_id for r in index.recent(ROOM, SENDER, before=110, within=120,
                                                                    from_others=True)], ["2"])

    def test_invalid_events_and_bounds(self):
        index = RecentImages(per_room=2, rooms=2)
        for data in (None, {}, {"chat_id": ROOM, "image_status": "ready"},
                     {"chat_id": ROOM, "sequence": 1, "image_status": "done"}):
            self.assertIsNone(index.note(data))
        for number in range(1, 4):
            image(index, message_id=number)
        self.assertEqual([r.native_message_id for r in index.recent(ROOM, SENDER, before=1e9, within=1e9)], ["2", "3"])
        image(index, room="a@chatroom", message_id=1)
        image(index, room="b@chatroom", message_id=1)
        self.assertIsNone(index.quoted(ROOM, svrid="3"))

    def test_wait_returns_when_download_finishes(self):
        index = RecentImages()
        pending = image(index, status="pending", message_id=8, path="")
        timer = threading.Timer(0.05, lambda: image(index, status="ready", message_id=8))
        timer.start()
        self.addCleanup(timer.cancel)
        self.assertEqual(index.wait(pending, 3).status, "ready")
        self.assertEqual(index.wait(image(index, status="pending", message_id=9), 0.01).status, "pending")


class QuoteParsingTests(unittest.TestCase):
    def quote_xml(self, ref_type="3", svrid="1234567890123"):
        inner = (f'&lt;msg&gt;&lt;img aeskey="{AESKEY}" cdnthumbmd5="{"a" * 32}" md5="{MD5.upper()}" '
                 'cdnmidimgurl="https://cdn/mid" /&gt;&lt;/msg&gt;')
        return (f"<msg><appmsg><title>这是啥</title><type>57</type><refermsg><type>{ref_type}</type>"
                f"<svrid>{svrid}</svrid><fromusr>{ROOM}</fromusr><chatusr>{OTHER}</chatusr>"
                f"<displayname>小红</displayname><content>{OTHER}:\n{inner}</content></refermsg></appmsg></msg>")

    def test_image_quote_carries_svrid_and_md5_without_secrets(self):
        quote = parse_quote(self.quote_xml())
        self.assertEqual((quote["ref_type"], quote["svrid"], quote["image_md5"], quote["text"]),
                         ("3", "1234567890123", MD5, ""))
        self.assertNotIn(AESKEY, repr(quote))
        self.assertNotIn("cdn/mid", repr(quote))

    def test_non_image_quote_has_no_md5_and_bad_svrid_is_dropped(self):
        self.assertEqual(parse_quote(self.quote_xml(ref_type="1"))["image_md5"], "")
        self.assertEqual(parse_quote(self.quote_xml(svrid="12ab"))["svrid"], "")

    def test_native_quote_mapping_and_log_do_not_leak_image_keys(self):
        if str(NATIVE) not in sys.path:
            sys.path.insert(0, str(NATIVE))
        from filehelper_service import ReceivedTextMessage
        from text_service import NativeTextService
        service = NativeTextService(pid=123)
        service.router.set_account(ROBOT)
        message = ReceivedTextMessage(type=49, sender=ROOM.encode(), receiver=ROBOT.encode(),
                                      text=(SENDER + ":\n" + self.quote_xml()).encode())
        with self.assertLogs("NativeText", "INFO") as logs:
            data = service._map_message(message)
        self.assertEqual({key: data["quote"][key] for key in ("ref_type", "svrid", "image_md5")},
                         {"ref_type": "3", "svrid": "1234567890123", "image_md5": MD5})
        self.assertFalse(any(AESKEY in line or "cdn/mid" in line for line in logs.output))

    def test_broken_quote_is_traceable_without_logging_the_card(self):
        with patch.object(sys, "path", [str(NATIVE), *sys.path]):
            from filehelper_service import ReceivedTextMessage
            from text_service import NativeTextService
        service = NativeTextService(pid=123)
        service.router.set_account(ROBOT)
        body = SENDER + ":\n" + self.quote_xml().removesuffix("</msg>")
        message = ReceivedTextMessage(type=49, sequence=42, sender=ROOM.encode(), receiver=ROBOT.encode(),
                                      text=body.encode())
        with self.assertLogs("NativeText", "WARNING") as logs:
            self.assertIsNone(service._map_message(message))
        self.assertIn("序号=42", logs.output[0])
        self.assertIn(f"字符数={len(body)}", logs.output[0])
        self.assertFalse(any(value in repr(logs.output) for value in (AESKEY, "cdn/mid", SENDER, "这是啥")))


class NativeIndexTests(unittest.TestCase):
    def setUp(self):
        if str(NATIVE) not in sys.path:
            sys.path.insert(0, str(NATIVE))
        from filehelper_service import ReceivedMediaMessageV4
        from text_service import NativeTextService
        self.message_type = ReceivedMediaMessageV4
        self.service = NativeTextService(pid=123, image_allowlist=())
        self.service.router.set_account(ROBOT)
        RECENT_IMAGES.clear()
        self.addCleanup(RECENT_IMAGES.clear)

    def test_submitted_image_is_pending_then_updated_on_delivery(self):
        download = threading.Event()

        def image_response(_metadata, destination):
            if not download.wait(3):
                return False
            destination.write_bytes(b"\x89PNG\r\n\x1a\nreceiver-test")
            return True

        self.receiver(image_response)
        self.addCleanup(download.set)
        xml = f'<msg><img aeskey="{AESKEY}" cdnmidimgurl="https://cdn/mid" md5="{MD5}" /></msg>'
        message = self.message_type(type=3, sender=ROOM.encode(), receiver=ROBOT.encode(),
                                    image_xml=(SENDER + ":\n" + xml).encode(), sequence=7, native_message_id=4242)
        self.assertIsNone(self.service._map_message(message))
        record = RECENT_IMAGES.quoted(ROOM, svrid="4242")
        self.assertEqual((record.status, record.sender), ("pending", SENDER))
        self.assertIsNone(RECENT_IMAGES.quoted(ROOM, svrid="1", md5=MD5))
        self.assertIs(RECENT_IMAGES.quoted(ROOM, md5=MD5), record)
        with self.assertLogs("NativeText", "INFO") as logs:
            download.set()
            ready = RECENT_IMAGES.wait(record, 3)
        self.assertEqual(ready.status, "ready")
        self.assertTrue(Path(ready.path).is_file())
        self.assertFalse(any(ready.path in line for line in logs.output))

    def receiver(self, image_response):
        temporary = RecyclableTemporaryDirectory(prefix="wxbot-sticker-receive-")
        self.addCleanup(temporary.cleanup)
        receiver = ImageReceiver(ImageStore(Path(temporary.name) / "images", ROBOT), image_response,
                                 self.service._deliver_image, lambda: True, note_pending=RECENT_IMAGES.note)
        self.addCleanup(receiver.close)
        self.service._image_receiver = receiver

    def test_sticker_quote_reuses_local_image_vision(self):
        gif = bytes.fromhex("47494638396101000100800000000000ffffff21f90401000000002c000000000100010000020144003b")
        md5 = hashlib.md5(gif).hexdigest()
        cdn = "https://emoji.qpic.cn/sample?token=test-only"
        xml = f'<msg><emoji md5="{md5}" len="{len(gif)}" cdnurl="{cdn}" /></msg>'
        self.receiver(lambda *_: self.fail("表情没有使用普通图片原生下载接口"))
        message = self.message_type(type=47, sender=ROOM.encode(), receiver=ROBOT.encode(),
                                    image_xml=(SENDER + ":\n" + xml).encode(), sequence=7, native_message_id=4243)
        with patch("wxbot_framework.sticker_download.build_opener", return_value=SimpleNamespace(
                open=lambda request, timeout: io.BytesIO(gif))):
            self.assertIsNone(self.service._map_message(message))
            record = RECENT_IMAGES.quoted(ROOM, svrid="4243", wx_type=47)
            record = RECENT_IMAGES.wait(record, 3)
        self.assertEqual((record.status, record.md5), ("ready", md5))
        self.assertEqual(Path(record.path).read_bytes(), gif)
        self.assertIsNone(RECENT_IMAGES.quoted(ROOM, svrid="4243"))
        encoded = xml.replace("<", "&lt;").replace(">", "&gt;")
        quote = parse_quote(f"<msg><appmsg><title>什么意思</title><refermsg><type>47</type>"
                            f"<svrid>4243</svrid><content>{encoded}</content></refermsg></appmsg></msg>")
        self.assertEqual((quote["ref_type"], quote["image_md5"]), ("47", md5))
        self.assertNotIn(cdn, repr(quote))
        runner, magpie = tools(RECENT_IMAGES)
        result = runner.run(question="什么意思", room=ROOM, sender=SENDER, received_at=time.monotonic(), quote=quote)
        self.assertTrue(result.used)
        self.assertEqual([path for path, _prompt in magpie.images], [record.path])


class MentionToolsTests(unittest.TestCase):
    def test_missing_md5_reuses_only_same_room_file_content_and_question(self):
        with RecyclableTemporaryDirectory(prefix="wxbot-cache-") as directory:
            trusted = Path(directory) / "allowed"
            trusted.mkdir()
            gateway = MagpieTools({"image_roots": [str(trusted)]})
            index = RecentImages(clock=Clock(990))
            runner, _ = tools(index, magpie=gateway)

            def ask(room, file, question):
                image(index, room=room, message_id=1, path=str(file))
                outcome = runner.run(question="看图，只说" + question, room=room, sender=SENDER,
                                     received_at=1000, quote={"ref_type":"3", "svrid":"1"})
                return outcome.results[0]

            original, copy = trusted / "a.png", trusted / "b.png"
            original.write_bytes(b"red")
            copy.write_bytes(b"red")
            outside = Path(directory) / "outside.png"
            outside.write_bytes(b"red")
            with patch.object(gateway, "analyze_image", side_effect=[
                    MagpieResult("红"), MagpieResult("蓝"), MagpieResult("方"), MagpieResult("其他群")]) as remote:
                self.assertEqual(ask(ROOM, original, "颜色").text, "红")
                self.assertEqual(ask(ROOM, copy, "颜色").text, "红")
                self.assertFalse(ask(ROOM, outside, "颜色").ok)
                original.write_bytes(b"blue")
                self.assertEqual(ask(ROOM, original, "颜色").text, "蓝")
                self.assertEqual(ask(ROOM, original, "形状").text, "方")
                self.assertEqual(ask("998877@chatroom", original, "颜色").text, "其他群")
                self.assertEqual(remote.call_count, 4)

    def setUp(self):
        mention_tools_module._VISION_CACHE.clear()
        self.addCleanup(mention_tools_module._VISION_CACHE.clear)

    def run_tools(self, question, *, index=None, jev=None, magpie=None, quote=None, supported=True,
                  stop_at=None, vision_until=None, **options):
        index = index if index is not None else RecentImages(clock=Clock())
        runner, magpie = tools(index, jev, magpie, supported=supported, **options)
        return runner.run(question=question, room=ROOM, sender=SENDER, received_at=1000, quote=quote,
                          stop_at=stop_at, vision_until=vision_until), magpie

    def test_plain_question_uses_no_tool(self):
        jev = FakeJev(search=0.2)
        outcome, magpie = self.run_tools("晚上吃啥", jev=jev)
        self.assertFalse(outcome.used)
        self.assertIsNone(outcome.ask)
        self.assertEqual([kind for kind, _ in jev.calls], ["search"])  # 没有图片就不问看图
        self.assertEqual((magpie.images, magpie.queries), ([], []))

    def test_recent_sticker_only_used_for_sticker_questions(self):
        index = RecentImages(clock=Clock())
        image(index, message_id=8, wx_type=47, path="C:/images/8.gif")
        image(index, message_id=9)
        outcome, magpie = self.run_tools("这个表情什么意思", index=index)
        self.assertTrue(outcome.used)
        self.assertEqual([path for path, _prompt in magpie.images], ["C:/images/8.gif"])
        outcome, magpie = self.run_tools("看看这张图", index=index)
        self.assertTrue(outcome.used)
        self.assertEqual([path for path, _prompt in magpie.images], ["C:/images/9.png"])

    def test_explicit_search_runs_without_jev(self):
        outcome, magpie = self.run_tools("帮我搜一下 Python 最新版本", jev=None)
        self.assertEqual(magpie.queries, ["帮我搜一下 Python 最新版本"])
        self.assertTrue(outcome.results[0].ok)

    def test_jev_search_respects_threshold(self):
        self.assertTrue(self.run_tools("Python 最新版本是多少", jev=FakeJev(search=0.8))[0].used)
        self.assertFalse(self.run_tools("Python 最新版本是多少", jev=FakeJev(search=0.65))[0].used)

    def test_jev_failure_does_not_call_tools_for_vague_questions(self):
        index = RecentImages(clock=Clock())
        image(index, message_id=1)
        outcome, magpie = self.run_tools("这个现在多少钱", index=index, jev=FakeJev(error=TimeoutError()))
        self.assertFalse(outcome.used)
        self.assertEqual((magpie.images, magpie.queries), ([], []))

    def test_single_recent_image_is_seen_then_feeds_search(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1, path="C:/images/cat.png")
        jev = FakeJev(vision=0.9, search=0.9)
        outcome, magpie = self.run_tools("这个现在多少钱", index=index, jev=jev)
        self.assertEqual(magpie.images[0][0], "C:/images/cat.png")
        self.assertIn("这个现在多少钱", magpie.images[0][1])
        self.assertEqual(jev.calls[1][1]["看图结果"], "图里是一只橘猫，牌子上写着 199 元")
        self.assertIn("199 元", magpie.queries[0])
        self.assertEqual([item.tool for item in outcome.results], ["vision", "search"])

    def test_image_not_needed_when_jev_says_no(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1)
        outcome, magpie = self.run_tools("大家晚安啦", index=index, jev=FakeJev(vision=0.3))
        self.assertEqual(magpie.images, [])
        self.assertFalse(outcome.used)

    def test_empty_mention_with_own_recent_image_is_seen_without_jev(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1, path="C:/images/own.png")
        jev = FakeJev(vision=0.04, search=0.0)
        outcome, magpie = self.run_tools("", index=index, jev=jev)
        self.assertEqual(magpie.images[0][0], "C:/images/own.png")
        self.assertEqual(jev.calls, [])  # 没有正文，也不用判断搜索
        self.assertTrue(outcome.results[0].ok)

    def test_short_vague_mention_with_own_image_is_seen_without_jev(self):
        for text in ("现在呢", "现在呢？", "这个", "看看", "呢", "咋样"):
            with self.subTest(text=text):
                index = RecentImages(clock=Clock(990))
                image(index, message_id=1, path="C:/images/own.png")
                jev = FakeJev(vision=0.39, search=0.0)
                outcome, magpie = self.run_tools(text, index=index, jev=jev)
                self.assertEqual(magpie.images[0][0], "C:/images/own.png")
                self.assertNotIn("vision", [kind for kind, _ in jev.calls])
                self.assertTrue(outcome.used)

    def test_longer_vague_question_still_asks_jev_about_the_image(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1)
        jev = FakeJev(vision=0.3, search=0.0)
        outcome, magpie = self.run_tools("这个人你认识吗", index=index, jev=jev)
        self.assertEqual([kind for kind, _ in jev.calls][0], "vision")
        self.assertEqual(magpie.images, [])
        self.assertFalse(outcome.used)

    def test_other_senders_image_with_empty_mention_still_asks_jev(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1, sender=OTHER, path="C:/images/other.png")
        jev = FakeJev(vision=0.3, search=0.0)
        outcome, magpie = self.run_tools("", index=index, jev=jev)
        self.assertEqual([kind for kind, _ in jev.calls], ["vision"])
        self.assertEqual((magpie.images, outcome.used), ([], False))
        # Jev 认为要看时才看别人的图。
        outcome, magpie = self.run_tools("", index=index, jev=FakeJev(vision=0.9))
        self.assertEqual(magpie.images[0][0], "C:/images/other.png")

    def test_several_own_images_with_empty_mention_ask_which_one(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1)
        image(index, message_id=2)
        jev = FakeJev(vision=0.0)
        outcome, magpie = self.run_tools("", index=index, jev=jev)
        self.assertEqual(outcome.ask, ASK_WHICH_IMAGE)
        self.assertEqual((jev.calls, magpie.images), ([], []))

    def test_seen_own_image_is_not_implicitly_viewed_again(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1, path="C:/images/own.png")
        self.assertTrue(self.run_tools("看看图里是啥", index=index)[0].results[0].ok)
        outcome, magpie = self.run_tools("", index=index, jev=FakeJev(vision=0.3))
        self.assertEqual((outcome.used, outcome.ask, magpie.images), (False, None, []))

    def test_text_quote_blocks_implicit_vision(self):
        # 引用了一条文本再说“谢谢”：即使自己有一张没看过的图，也回到原有 Jev 判断，不直接识图。
        quotes = ({"name": "小红", "text": "这周末去爬山", "ref_type": "1"}, {"name": "小红"}, {"ref_type": "1"})
        for question in ("谢谢", ""):
            for quote in quotes:
                with self.subTest(question=question, quote=quote):
                    index = RecentImages(clock=Clock(990))
                    image(index, message_id=1, path="C:/images/own.png")
                    jev = FakeJev(vision=0.0, search=0.0)
                    outcome, magpie = self.run_tools(question, index=index, jev=jev, quote=quote)
                    self.assertEqual([kind for kind, _ in jev.calls][:1], ["vision"])
                    self.assertEqual((magpie.images, outcome.used), ([], False))

    def test_quote_without_any_reference_is_treated_as_no_quote(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1, path="C:/images/own.png")
        jev = FakeJev(vision=0.0, search=0.0)
        outcome, magpie = self.run_tools("", index=index, jev=jev, quote={"title": "这条回复的正文"})
        self.assertEqual((magpie.images[0][0], jev.calls), ("C:/images/own.png", []))

    def test_implicit_vision_boundary_is_four_letters_or_digits(self):
        # 标点和表情符号不计入；恰好 4 个字母/数字才隐式看图，第 5 个就交回 Jev。
        for text, implicit in (("现在咋样", True), ("现在咋样？？", True), ("现在咋样😀", True),
                               ("现在咋样啊", False)):
            with self.subTest(text=text):
                index = RecentImages(clock=Clock(990))
                image(index, message_id=1, path="C:/images/own.png")
                jev = FakeJev(vision=0.0, search=0.0)
                outcome, magpie = self.run_tools(text, index=index, jev=jev)
                self.assertEqual(bool(magpie.images), implicit)
                self.assertEqual("vision" in [kind for kind, _ in jev.calls], not implicit)

    def test_implicit_vision_with_context_question_still_searches_the_backfilled_question(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1, path="C:/images/own.png")
        jev = FakeJev(vision=0.0, search=0.9)
        runner, magpie = tools(index, jev)
        outcome = runner.run(question="", room=ROOM, sender=SENDER, received_at=1000,
                             context_question="Python 最新版本是多少")
        self.assertEqual(magpie.images[0][0], "C:/images/own.png")
        self.assertNotIn("vision", [kind for kind, _ in jev.calls])  # 隐式看图不问 Jev
        search_states = [state for kind, state in jev.calls if kind == "search"]
        self.assertEqual([state["提问"] for state in search_states], ["Python 最新版本是多少"])
        self.assertIn("Python 最新版本是多少", magpie.queries[0])
        self.assertEqual([item.tool for item in outcome.results], ["vision", "search"])

    def test_several_recent_images_ask_which_one(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1)
        image(index, message_id=2)
        outcome, magpie = self.run_tools("看看图", index=index)
        self.assertEqual(outcome.ask, ASK_WHICH_IMAGE)
        self.assertEqual(magpie.images, [])
        # 不需要看图的提问不因为有多张图而追问。
        self.assertIsNone(self.run_tools("大家晚安啦", index=index, jev=FakeJev(vision=0.1))[0].ask)

    def test_seen_image_is_not_a_candidate_again_but_can_be_quoted(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1, md5=MD5, path="C:/images/1.png")
        self.assertTrue(self.run_tools("看看图里是啥", index=index)[0].results[0].ok)
        image(index, message_id=2, path="C:/images/2.png")
        outcome, magpie = self.run_tools("看看图里是啥", index=index)
        self.assertIsNone(outcome.ask)  # 第一张已看过，只剩第二张，不用追问
        self.assertEqual(magpie.images[0][0], "C:/images/2.png")
        # 都看过后不再有候选，引用旧图仍能再看。
        self.assertEqual(self.run_tools("看看图里是啥", index=index)[0].ask, ASK_FOR_IMAGE)
        # 引用已看过的图：同一张图（md5 相同）直接沿用上次结果，不再调用识图。
        quote = {"ref_type": "3", "svrid": "1", "image_md5": MD5}
        outcome, magpie = self.run_tools("这是啥", index=index, quote=quote)
        self.assertEqual((outcome.results[0].ok, outcome.results[0].text), (True, "图里是一只橘猫，牌子上写着 199 元"))
        self.assertEqual(magpie.images, [])

    def test_quoted_vision_has_its_own_window_after_preparation_runs_out(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1, md5=MD5, path="C:/images/1.png")
        quote = {"ref_type": "3", "svrid": "1", "image_md5": MD5}
        outcome, magpie = self.run_tools("这张图怎么样", index=index, quote=quote, stop_at=1001)
        self.assertEqual(outcome.results[0].note, "这轮时间不够，没来得及调用")
        self.assertEqual(magpie.images, [])
        outcome, magpie = self.run_tools("这张图怎么样", index=index, quote=quote, stop_at=1001, vision_until=1040)
        self.assertTrue(outcome.results[0].ok)
        self.assertEqual(len(magpie.images), 1)
        self.assertLessEqual(magpie.timeouts[0], 15)

    def test_vision_timeout_retries_once_then_reports_failure(self):
        class Flaky(FakeMagpie):
            def __init__(self, errors):
                super().__init__()
                self.errors = list(errors)

            def analyze_image(self, path, prompt="", *, max_chars=None, timeout=None):
                if self.errors:
                    self.images.append((path, prompt))
                    self.timeouts.append(timeout)
                    raise self.errors.pop(0)
                return super().analyze_image(path, prompt, max_chars=max_chars, timeout=timeout)

        index = RecentImages(clock=Clock(990))
        image(index, message_id=1, md5=MD5, path="C:/images/1.png")
        quote = {"ref_type": "3", "svrid": "1", "image_md5": MD5}
        outcome, magpie = self.run_tools("这是啥", index=index, quote=quote, magpie=Flaky([TimeoutError()]))
        self.assertTrue(outcome.results[0].ok)
        self.assertEqual(len(magpie.images), 2)
        self.assertEqual(magpie.timeouts[0], 15)
        mention_tools_module._VISION_CACHE.clear()
        outcome, magpie = self.run_tools("这是啥", index=index, quote=quote,
                                         magpie=Flaky([TimeoutError(), MagpieToolsUnavailableError("down")]))
        self.assertEqual((outcome.results[0].ok, outcome.results[0].note), (False, "工具服务连不上或超时"))
        self.assertEqual(len(magpie.images), 2)
        # 失败结果不进缓存，下一次追问会重新看图；格式类错误不重试。
        outcome, magpie = self.run_tools("这是啥", index=index, quote=quote, magpie=Flaky([ValueError("bad")]))
        self.assertEqual((outcome.results[0].note, len(magpie.images)), ("图片格式或大小不受支持", 1))

    def test_failed_vision_keeps_image_available_for_retry(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1)
        runner, magpie = tools(index, None, FakeMagpie(error=RuntimeError()))
        outcome = runner.run(question="看看图里是啥", room=ROOM, sender=SENDER, received_at=1000)
        self.assertFalse(outcome.results[0].ok)
        self.assertEqual(len(index.recent(ROOM, SENDER, before=1000, within=120)), 1)

    def test_explicit_vision_without_image(self):
        self.assertEqual(self.run_tools("看看图里是啥")[0].ask, ASK_FOR_IMAGE)
        self.assertEqual(self.run_tools("看看图里是啥", supported=False)[0].ask, NO_IMAGE_SUPPORT)

    def test_other_senders_image_is_used_when_the_asker_sent_none(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1, sender=OTHER, path="C:/images/other.png")
        outcome, magpie = self.run_tools("他发张图是啥意思", index=index, jev=FakeJev(vision=0.9))
        self.assertIsNone(outcome.ask)
        self.assertEqual(magpie.images[0][0], "C:/images/other.png")
        # 看过后不再算候选；Jev 认为用不着看图时也不看别人的图。
        self.assertEqual(self.run_tools("看看图里是啥", index=index)[0].ask, ASK_FOR_IMAGE)
        image(index, message_id=2, sender=OTHER)
        image(index, message_id=3, sender="wxid_third")
        outcome, magpie = self.run_tools("晚安", index=index, jev=FakeJev(vision=0.1))
        self.assertEqual((outcome.ask, magpie.images), (None, []))  # 多张别人的图，用不着看时也不追问

    def test_askers_own_image_wins_over_other_senders(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1, sender=OTHER, path="C:/images/other.png")
        image(index, message_id=2, path="C:/images/own.png")
        outcome, magpie = self.run_tools("看看图里是啥", index=index)
        self.assertIsNone(outcome.ask)
        self.assertEqual(magpie.images[0][0], "C:/images/own.png")

    def test_several_other_senders_images_ask_which_one(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1, sender=OTHER)
        image(index, message_id=2, sender="wxid_third")
        outcome, magpie = self.run_tools("看看图里是啥", index=index)
        self.assertEqual(outcome.ask, ASK_WHICH_OTHER_IMAGE)
        self.assertEqual(magpie.images, [])

    def test_other_senders_stale_image_is_not_used(self):
        index = RecentImages(clock=Clock(100))
        image(index, message_id=1, sender=OTHER)
        self.assertEqual(self.run_tools("看看图里是啥", index=index)[0].ask, ASK_FOR_IMAGE)

    def test_context_question_stands_in_for_an_empty_mention(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1, sender=OTHER, path="C:/images/other.png")
        runner, magpie = tools(index, None)
        outcome = runner.run(question="", room=ROOM, sender=SENDER, received_at=1000,
                             context_question="这张图是啥意思？")
        self.assertEqual(magpie.images[0][0], "C:/images/other.png")  # “这张图”是明确的看图说法，不用问 Jev
        self.assertTrue(outcome.results[0].ok)
        # 真问题优先；两者都没有时仍按只艾特处理。
        runner, magpie = tools(RecentImages(clock=Clock()), None)
        runner.run(question="帮我搜一下天气", room=ROOM, sender=SENDER, received_at=1000, context_question="别的")
        self.assertEqual(magpie.queries, ["帮我搜一下天气"])
        runner, magpie = tools(RecentImages(clock=Clock()), None)
        self.assertFalse(runner.run(question="", room=ROOM, sender=SENDER, received_at=1000).used)

    def test_quoted_image_is_seen_without_asking_jev(self):
        index = RecentImages(clock=Clock(10))
        image(index, message_id=77, sender=OTHER, md5=MD5, path="C:/images/q.png")
        jev = FakeJev(vision=0.0, search=0.0)
        outcome, magpie = self.run_tools("哈哈", index=index, jev=jev, quote={"ref_type": "3", "svrid": "77", "image_md5": MD5})
        self.assertEqual(magpie.images[0][0], "C:/images/q.png")
        self.assertNotIn("vision", [kind for kind, _ in jev.calls])
        self.assertTrue(outcome.results[0].ok)

    def test_missing_or_failed_quoted_image_is_reported_truthfully(self):
        quote = {"ref_type": "3", "svrid": "1", "image_md5": MD5}
        outcome, magpie = self.run_tools("这是啥", quote=quote)
        self.assertEqual((outcome.ask, outcome.results), (QUOTED_IMAGE_MISSING, []))
        self.assertEqual(self.run_tools("这是啥", quote=quote, supported=False)[0].ask, NO_IMAGE_SUPPORT)
        index = RecentImages(clock=Clock())
        image(index, message_id=1, status="failed", md5=MD5, error="图片下载或保存失败")
        outcome, magpie = self.run_tools("这是啥", index=index, quote={"ref_type": "3", "image_md5": MD5})
        self.assertEqual(outcome.results[0].note, "图片没下载成功：图片下载或保存失败")
        self.assertEqual(magpie.images, [])

    def test_pending_image_is_awaited(self):
        index = RecentImages()
        record = image(index, status="pending", message_id=3, path="")
        index.recent = lambda *args, **kwargs: (record,)
        timer = threading.Timer(0.05, lambda: image(index, status="ready", message_id=3, path="C:/images/3.png"))
        timer.start()
        self.addCleanup(timer.cancel)
        outcome, magpie = self.run_tools("识图", index=index)
        self.assertEqual(magpie.images[0][0], "C:/images/3.png")

    def test_tool_errors_become_short_notes(self):
        error = MagpieToolsUnavailableError("C:/secret/path 连接被拒绝")
        outcome, _ = self.run_tools("帮我搜一下天气", magpie=FakeMagpie(error=error))
        self.assertEqual(outcome.results[0].note, "工具服务连不上或超时")

    def test_vision_and_jev_are_bounded_by_the_remaining_budget(self):
        index = RecentImages(clock=Clock(990))
        image(index, message_id=1)
        jev, clock = FakeJev(vision=0.9, search=0.9), Clock()
        outcome, magpie = self.run_tools("这个现在多少钱", index=index, jev=jev, clock=clock, budget=30)
        vision_timeout, search_timeout = magpie.timeouts
        self.assertGreater(vision_timeout, 0)
        self.assertLessEqual(vision_timeout, 30)
        self.assertIsNone(search_timeout)
        self.assertTrue(all(value <= 10 for value in jev.timeouts))
        # 剩余时间不够判断加一次调用时，含糊提问不再问 Jev，也不调用工具。
        jev = FakeJev(search=0.9)
        outcome, magpie = self.run_tools("Python 最新版本是多少", jev=jev, budget=8.5)
        self.assertEqual((jev.calls, outcome.used), ([], False))

    def test_hung_jev_is_abandoned_at_the_deadline(self):
        class Hung:
            max_result_chars = 4000

            def __init__(self):
                self.release = threading.Event()

            def noul(self, state, questions, *, timeout=None):
                self.release.wait(5)  # 客户端自己的超时失效时（如慢发响应头）也不能拖住这一轮
                return [0.9]

        hung = Hung()
        self.addCleanup(hung.release.set)
        module = "wxbot_framework.conversation.mention_tools."
        with patch(module + "MIN_CALL_SECONDS", 0.05), patch(module + "MIN_JEV_SECONDS", 0.01):
            started = time.monotonic()
            runner, _ = tools(RecentImages(), hung, hung, clock=time.monotonic, budget=0.3)
            outcome = runner.run(question="Python 最新版本是多少", room=ROOM, sender=SENDER, received_at=0)
            self.assertFalse(outcome.used)
        self.assertLess(time.monotonic() - started, 1.5)

    def test_unavailable_client_and_exhausted_budget(self):
        index = RecentImages(clock=Clock())
        runner = MentionTools(router=JevToolRouter(None), magpie=lambda: (_ for _ in ()).throw(ValueError("坏配置")),
                              images=index, image_supported=True, logger=LOGGER, clock=Clock())
        outcome = runner.run(question="搜一下天气", room=ROOM, sender=SENDER, received_at=1000)
        self.assertEqual(outcome.results[0].note, "工具服务不可用")
        outcome, magpie = self.run_tools("搜一下天气", budget=5)
        self.assertTrue(outcome.results[0].ok)
        self.assertEqual(len(magpie.queries), 1)


class ClientTimeoutTests(unittest.TestCase):
    """调用方给的剩余时间只能缩短客户端配置的超时。"""

    def test_jev_timeout_narrows_but_never_extends(self):
        client = JevClient({"base_url": "http://127.0.0.1:3425/v1", "api_key": "k", "timeout_seconds": 20})
        question = [{"instructions": "问", "true": "是", "false": "否"}]
        for timeout, expected in ((3, 3), (90, 20), (None, 20)):
            body = io.BytesIO(json.dumps({"answers": {"q0": {"noul": 0.4}}}).encode("utf-8"))
            with self.subTest(timeout=timeout), \
                    patch("wxbot_framework.integrations.jev.urlopen", return_value=body) as call:
                self.assertEqual(client.noul({}, question, timeout=timeout), [0.4])
                self.assertEqual(call.call_args.kwargs["timeout"], expected)
        with self.assertRaises(ValueError):
            client.noul({}, question, timeout=0)

    def test_jev_slow_body_is_cut_at_the_deadline(self):
        class Slow:
            def __init__(self):
                self.reads = 0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read1(self, size):
                self.reads += 1
                time.sleep(0.02)
                return b" "

        client = JevClient({"base_url": "http://127.0.0.1:3425/v1", "api_key": "k"})
        started = time.monotonic()
        with patch("wxbot_framework.integrations.jev.urlopen", return_value=Slow()):
            with self.assertRaisesRegex(Exception, "超时"):
                client.noul({}, [{"instructions": "问", "true": "是", "false": "否"}], timeout=0.15)
        self.assertLess(time.monotonic() - started, 0.5)

    def test_magpie_timeout_narrows_the_total_deadline(self):
        endpoint = _McpEndpoint("http://127.0.0.1:3425/vision/mcp", timeout=30)
        with patch("wxbot_framework.integrations.magpie_tools.urlopen", side_effect=TimeoutError("slow")) as call:
            with self.assertRaises(MagpieToolsUnavailableError):
                endpoint.call("analyze_image", {"image": "x"}, timeout=2)
        self.assertLessEqual(call.call_args.kwargs["timeout"], 2)
        with self.assertRaises(ValueError):
            MagpieTools().search("天气", timeout=0)


class HelperTests(unittest.TestCase):
    def test_strip_links(self):
        self.assertEqual(strip_links("最新是 3.15.2（[python.org](https://www.python.org/downloads/?x=1)）。"),
                         "最新是 3.15.2。")
        self.assertEqual(strip_links("见[Python 官网](https://www.python.org/)说明"), "见Python 官网说明")
        self.assertEqual(strip_links("详见 https://a.com/x。再看 www.b.com/y 吧"), "详见 。再看  吧")
        self.assertEqual(strip_links("没有网址，原样返回"), "没有网址，原样返回")
        self.assertEqual(strip_links(""), "")

    def test_previous_question(self):
        now = datetime(2026, 10, 30, 1, 55, 0, tzinfo=timezone.utc)

        def row(text, seconds_ago, **extra):
            stamp = (now - timedelta(seconds=seconds_ago)).isoformat().replace("+00:00", "Z")
            return {"text": text, "received_at": stamp, **extra}

        self.assertEqual(previous_question([row("早", 300), row(" 这张图是啥意思？ ", 8)], now=now), "这张图是啥意思？")
        self.assertEqual(previous_question([row("这张图是啥意思？", 200)], now=now), "")  # 太久以前
        self.assertEqual(previous_question([row("@有个ai" + chr(0x2005) + "查一下", 8)], now=now), "")  # 上一条也是艾特
        self.assertEqual(previous_question([row("@有个ai 查一下", 8)], now=now, is_mention=lambda t: "@有个ai" in t), "")
        self.assertEqual(previous_question([row("  ", 8)], now=now), "")
        self.assertEqual(previous_question([{"text": "好", "received_at": "坏时间"}], now=now), "")
        self.assertEqual(previous_question([{"text": "好"}], now=now), "")
        self.assertEqual(previous_question([], now=now), "")
        self.assertEqual(len(previous_question([row("长" * 9999, 1)], now=now)), MAX_QUESTION_CHARS)

    def test_read_tool_options(self):
        self.assertEqual(read_tool_options({}), {"vision_threshold": 0.6, "search_threshold": 0.7})
        self.assertIsNone(read_tool_options({"tools": {"enabled": False}}))
        self.assertEqual(read_tool_options({"tools": {"search_threshold": 0.8}})["search_threshold"], 0.8)
        for config in ({"tools": []}, {"tools": {"enabled": "yes"}}, {"tools": {"vision_threshold": 2}}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                read_tool_options(config)


class DialogueToolSectionTests(unittest.TestCase):
    class Client:
        def complete_text(self, system, user, **options):
            self.system, self.user = system, user
            return "好"

    def test_sections_are_rendered_only_when_given(self):
        client = self.Client()
        snapshot = ConversationSnapshot(ROOM, "2026-10-29", 0, "小明", (), "这是啥", ())
        Dialogue(client).reply(snapshot, tool_results=[
            {"tool": "vision", "ok": True, "text": "一只猫", "note": ""},
            {"tool": "search", "ok": False, "text": "", "note": "工具服务连不上或超时"}])
        self.assertIn("【看图结果】一只猫", client.user)
        self.assertIn("【联网搜索结果】\n（没成功）工具服务连不上或超时", client.user)
        Dialogue(client).reply(snapshot)
        self.assertNotIn("【看图结果】", client.user)
        self.assertNotIn("【联网搜索结果】", client.user)

    def test_system_forbids_claiming_unseen_images_or_searches(self):
        self.assertIn("只有出现【看图结果】时才能说看了图", SYSTEM)
        self.assertIn("不要写网址、链接或域名", SYSTEM)


class MentionChatToolTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("plugins.mention_chat.reply_actions.choose_format",
                                return_value=(ActionDecision("text"), "普通回复", "")))
        RECENT_IMAGES.clear()
        mention_tools_module._VISION_CACHE.clear()
        self.addCleanup(mention_tools_module._VISION_CACHE.clear)
        self.addCleanup(RECENT_IMAGES.clear)

    def build(self, reply, *, jev=None, magpie=None):
        members = FakeMembers()
        ctx = FakeCtx(members, reply)
        ctx.jev, ctx.magpie = jev, magpie or FakeMagpie()
        ctx.capabilities = frozenset({"group.image.receive"})
        plugin = Plugin()
        plugin.members, plugin.room_state = members, None
        plugin.tools = read_tool_options({})
        return plugin, ctx

    def test_search_reply_is_one_message_without_links(self):
        plugin, ctx = self.build("3.14 已经发了。没错。", jev=FakeJev(search=0.9))
        plugin.on_message(mention("Python 最新版本是多少"), ctx)
        self.assertIn("【联网搜索结果】", ctx.last_user)
        self.assertEqual(ctx.sent, [("reply_at", "3.14 已经发了。没错。")])

    def test_group_identity_reaches_search_judge_without_bypassing_it(self):
        for probability, expected_searches in ((0.03, 0), (0.95, 1)):
            with self.subTest(probability=probability):
                jev = FakeJev(search=probability)
                plugin, ctx = self.build("小红就是红老板。", jev=jev)
                people = [{"name": "小红", "aliases": ["红老板"], "bound": True}]
                ctx.knowledge.lookup_people.return_value = people
                base_snapshot = plugin.members.conversation_snapshot
                history = ({"speaker_name": "小明", "text": "红老板刚才说要买鸡蛋"},)
                plugin.members.conversation_snapshot = lambda msg: replace(base_snapshot(msg), history=history)
                plugin.on_message(mention("红老板是谁"), ctx)
                scope = jev.calls[0][1]["群内语境"]
                self.assertEqual(scope["本轮名字匹配的群内人物"], people)
                self.assertEqual(scope["近期群友原话"][0]["内容"], history[0]["text"])
                self.assertEqual(len(ctx.magpie.queries), expected_searches)
                self.assertTrue(ctx.sent)
                if expected_searches:
                    self.assertNotIn("买鸡蛋", ctx.magpie.queries[0])

    def test_quoted_price_update_searches_with_prior_product_but_thanks_does_not(self):
        class FollowupJev(FakeJev):
            def noul(self, state, questions, *, timeout=None):
                if "当前发言" in state:
                    return super().noul(state, questions, timeout=timeout)
                if "拟发送的回答" in state:
                    return [0.05, 0.05, 0.05] if len(questions) == 3 else [0.95]
                self.calls.append(state)
                context = state.get("补充语境", "")
                return [0.96 if state["提问"] == "双11" and "9800X3D" in context else 0.02]

        jev = FollowupJev()
        plugin, ctx = self.build("要看活动当天的具体报价。", jev=jev)
        plugin.on_message(mention("搜一下9800X3D 2200是不是好价"), ctx)
        data = {"quote": {"fromusr": ROBOT, "ref_type": "1", "text": "散片算正常公道价"}}
        quoted = replace(mention(""), text="双11", data=data)
        plugin.on_message(quoted, ctx)
        plugin.on_message(replace(quoted, text="谢了"), ctx)
        self.assertEqual(len(ctx.magpie.queries), 2)
        self.assertIn("9800X3D", ctx.magpie.queries[-1])
        self.assertIn("双11", ctx.magpie.queries[-1])
        self.assertIn("散片算正常公道价", jev.calls[0]["补充语境"])

    def test_short_esports_clarification_searches_original_question_instead_of_own_image(self):
        jev = FakeJev(vision=0.04, search=0.96)
        plugin, ctx = self.build("IG 对手是 Gen.G。", jev=jev)
        now = datetime.now(timezone.utc)
        base = {"received_at": now - timedelta(seconds=20), "speaker_name": "群友"}
        history = ({**base, "text": "ig打谁", "sender_id": SENDER, "bot_generated": 0},
                   {**base, "text": "你问的是哪个比赛啊", "sender_id": ROBOT, "bot_generated": 1},
                   {**base, "text": "老头杯还是德杯？", "sender_id": ROBOT, "bot_generated": 1},
                   {**base, "text": "[笑哭]", "sender_id": OTHER, "bot_generated": 0})
        snapshot = plugin.members.conversation_snapshot
        plugin.members.conversation_snapshot = lambda msg: replace(snapshot(msg), history=history)
        image(RECENT_IMAGES, message_id=1)
        plugin.on_message(mention("S16", received_at=time.monotonic()), ctx)
        self.assertEqual(ctx.magpie.images, [])
        self.assertEqual(len(ctx.magpie.queries), 1)
        self.assertIn("ig打谁", ctx.magpie.queries[0])
        self.assertIn("S16", ctx.magpie.queries[0])
        self.assertNotIn("老头杯", ctx.magpie.queries[0])
        self.assertIn("【本轮接话】", ctx.last_user)
        self.assertIn("【联网搜索结果】", ctx.last_user)

    def test_rewrites_search_reply_with_an_unsupported_extra_claim(self):
        class EvidenceJev(FakeJev):
            def noul(self, state, questions, *, timeout=None):
                if "拟发送的回答" in state:
                    return [0.01, 0.97 if "FLY" in state["拟发送的回答"] else 0.02, 0.01]
                return [0.95] * len(questions)

        magpie = FakeMagpie(search="当届官方赛果：BLG 3比1 战胜 T1。")
        plugin, ctx = self.build(["T1输了，GEN也被FLY淘汰了。", "T1半决赛1比3输给BLG了。"],
                                 jev=EvidenceJev(), magpie=magpie)
        plugin.on_message(mention("T1不是输了？"), ctx)
        self.assertEqual(len(magpie.queries), 1)
        self.assertEqual(ctx.sent, [("reply_at", "T1半决赛1比3输给BLG了。")])

    def test_two_slow_turns_do_not_hold_a_fast_reply_and_same_sender_keeps_order(self):
        started, release, dispatched, followed = (threading.Event() for _ in range(4))
        fast = threading.Event()

        class BlockingSearch(FakeMagpie):
            def search(self, query, **options):
                if "第一条" in query:
                    started.set()
                    release.wait(4)
                return super().search(query, **options)

        plugin, ctx = self.build("不用这条固定回复", magpie=BlockingSearch())
        ctx.config, ctx.llm = {}, ctx.client
        sent = []
        send = ctx.reply_at

        def record_send(message, text, **options):
            sent.append(message.text)
            if "接着问" in message.text:
                followed.set()
            if "普通问候" in message.text:
                fast.set()
            return send(message, text, **options)

        ctx.reply_at = record_send
        plugin.on_load(ctx)

        def dispatch():
            plugin.on_message(mention("帮我搜一下第一条"), ctx)
            plugin.on_message(replace(mention("帮我搜一下另一条"), sender_id=OTHER), ctx)
            plugin.on_message(mention("接着问"), ctx)
            plugin.on_message(replace(mention("普通问候"), sender_id="wxid_fast"), ctx)
            dispatched.set()

        worker = threading.Thread(target=dispatch)
        worker.start()
        try:
            self.assertTrue(started.wait(2), "慢搜索没有开始")
            self.assertTrue(dispatched.wait(1), "普通艾特仍在等慢搜索")
            self.assertTrue(fast.wait(1), "普通艾特仍未回复")
            self.assertNotIn("帮我搜一下第一条", [text.split("\u2005")[-1] for text in sent])
            release.set()
            self.assertTrue(followed.wait(3), "同一人的后续问题没有恢复")
            texts = [text.split("\u2005")[-1] for text in sent]
            self.assertLess(texts.index("帮我搜一下第一条"), texts.index("接着问"))
        finally:
            release.set()
            worker.join(5)
            unload = getattr(plugin, "on_unload", None)
            if unload:
                unload(ctx)

    def test_running_slow_reply_blocks_hot_reload_but_is_canceled_on_shutdown(self):
        started, release = threading.Event(), threading.Event()

        class BlockingSearch(FakeMagpie):
            def search(self, query, **options):
                started.set()
                release.wait(5)
                return super().search(query, **options)

        plugin, ctx = self.build("这条不能发", magpie=BlockingSearch())
        ctx.config, ctx.llm = {}, ctx.client
        plugin.on_load(ctx)
        record = PluginRecord(SimpleNamespace(api="v1", name="mention_chat"), plugin, ctx,
                              "_mention_async_test", 8)
        record.thread.start()
        try:
            record.enqueue(mention("帮我搜一下天气"))
            self.assertTrue(started.wait(2))
            with self.assertRaisesRegex(RuntimeError, "正在处理消息"):
                record.deactivate()
            self.assertTrue(record.active)

            record.deactivate(force=True)
            self.assertTrue(record.join())
            self.assertEqual(ctx.sent, [])
            self.assertEqual(ctx.completions, 0)
        finally:
            release.set()
            if record.active:
                record.deactivate(force=True)
                record.join()

    def test_voice_synthesis_does_not_block_another_members_text(self):
        from wxbot_framework.integrations.reply_budget import CURRENT

        started, release, fast, followed = (threading.Event() for _ in range(4))
        spoken = "这是语音测试，蓝色纸飞机在二楼窗台，绿色书包放在门边，橙色雨伞就在楼梯旁边，最后一件是白色水杯。"
        plugin, ctx = self.build([f"[语音] {spoken}", "普通文字。"])
        ctx.config, ctx.llm = {}, ctx.client
        plugin.on_load(ctx)
        ctx.capabilities |= {"voice.send"}
        sent = []
        stages = []

        def synthesize(text):
            self.assertEqual(text, spoken)
            stages.append(CURRENT.get().stage)
            started.set()
            release.wait(5)
            return b"voice"

        def send_voice(message, *_args, **_options):
            sent.append("语音")
            return True

        def send_text(message, *_args, **_options):
            if message.sender_id == OTHER:
                sent.append("群友的文字")
                fast.set()
            else:
                sent.append("同一人的追问")
                followed.set()
            return True

        ctx.reply_voice, ctx.reply_at = send_voice, send_text
        record = PluginRecord(SimpleNamespace(api="v1", name="mention_chat"), plugin, ctx,
                              "_mention_voice_async_test", 8)
        with patch("plugins.mention_chat.voice_reply.synthesize_voice", side_effect=synthesize):
            record.thread.start()
            try:
                record.enqueue(mention("念给我听：" + spoken))
                self.assertTrue(started.wait(2), "语音合成没有开始")
                self.assertEqual(stages, ["合成语音"])
                record.enqueue(mention("详细说说前一句"))
                record.enqueue(replace(mention("详细说说另一件事"), sender_id=OTHER))
                self.assertTrue(fast.wait(1), "另一位群友仍在等语音合成")
                self.assertEqual(sent, ["群友的文字"])
                release.set()
                self.assertTrue(followed.wait(2), "同一人的追问没有恢复")
                self.assertEqual(sent, ["群友的文字", "语音", "同一人的追问"])
            finally:
                release.set()
                record.deactivate(force=True)
                record.join()

    def test_links_the_model_copies_are_removed_from_the_sent_reply(self):
        plugin, ctx = self.build("3.14 发了（[官网](https://www.python.org/downloads/)）。见 https://docs.python.org/3/",
                                 jev=FakeJev(search=0.9))
        plugin.on_message(mention("Python 最新版本是多少"), ctx)
        self.assertEqual(ctx.sent, [("reply_at", "3.14 发了（官网）。见")])
        self.assertNotIn("http", ctx.sent[0][1])

    def test_another_members_search_finishes_while_first_search_is_waiting(self):
        started, release, second_sent = (threading.Event() for _ in range(3))

        class BlockingSearch(FakeMagpie):
            def search(self, query, **options):
                if "第一位" in query:
                    started.set()
                    release.wait(4)
                return super().search(query, **options)

        plugin, ctx = self.build("查到了这条资料。", magpie=BlockingSearch())
        ctx.config, ctx.llm = {}, ctx.client
        original = ctx.reply_at
        def reply(message, text, **options):
            result = original(message, text, **options)
            if message.sender_id == OTHER:
                second_sent.set()
            return result
        ctx.reply_at = reply
        plugin.on_load(ctx)
        try:
            plugin.on_message(mention("搜一下第一位的问题"), ctx)
            self.assertTrue(started.wait(1))
            plugin.on_message(replace(mention("搜一下另一位的问题"), sender_id=OTHER), ctx)
            self.assertTrue(second_sent.wait(1), "另一位群友的联网回复还在等前一个人的搜索")
        finally:
            release.set()
            plugin.on_unload(ctx)

    def test_rejected_evidence_uses_one_revision_and_asks_for_missing_scope(self):
        class RejectingJev(FakeJev):
            def noul(self, state, questions, *, timeout=None):
                if "拟发送的回答" in state:
                    return [0.01, 0.98 if "肯定" in state["拟发送的回答"] else 0.01, 0.01]
                return super().noul(state, questions, timeout=timeout)
        plugin, ctx = self.build([
            "东京湾的地价肯定更高。", "东京湾范围太大了，你想比住宅还是商业用地？",
        ], jev=RejectingJev(), magpie=FakeMagpie(search="只有个别地块报价，缺少统一口径的均价。"))
        plugin.on_message(mention("搜一下东京湾地价比上海还贵吗"), ctx)
        self.assertEqual(len(ctx.magpie.queries), 1)
        self.assertEqual(ctx.completions, 2)
        self.assertEqual(ctx.sent, [("reply_at", "东京湾范围太大了，你想比住宅还是商业用地？")])

    def test_slow_model_generation_does_not_hold_another_member(self):
        started, release, second_sent = (threading.Event() for _ in range(3))
        plugin, ctx = self.build("收到。")
        complete = ctx.client.complete_text
        def generate(system, user, **options):
            if "第一位的问题" in user:
                started.set()
                release.wait(4)
            return complete(system, user, **options)
        ctx.client.complete_text = generate
        ctx.config, ctx.llm = {"tools": {"enabled": False}}, ctx.client
        send = ctx.reply_at
        def reply(message, text, **options):
            result = send(message, text, **options)
            if message.sender_id == OTHER:
                second_sent.set()
            return result
        ctx.reply_at = reply
        plugin.on_load(ctx)
        record = PluginRecord(SimpleNamespace(api="v1", name="mention_chat"), plugin, ctx, "_model_parallel", 8)
        record.thread.start()
        try:
            record.enqueue(mention("第一位的问题"))
            self.assertTrue(started.wait(1))
            record.enqueue(replace(mention("另一位的问题"), sender_id=OTHER))
            self.assertTrue(second_sent.wait(1), "其他人的回复在等待前一个模型请求")
        finally:
            release.set()
            record.deactivate(force=True)
            record.join()

    def test_search_wait_does_not_hold_another_members_voice(self):
        started, release, voice_sent = (threading.Event() for _ in range(3))
        class BlockingSearch(FakeMagpie):
            def search(self, query, **options):
                started.set()
                release.wait(4)
                return super().search(query, **options)
        plugin, ctx = self.build(["【语音】晚安。", "搜索完成。"], magpie=BlockingSearch())
        ctx.config, ctx.llm = {}, ctx.client
        plugin.on_load(ctx)
        ctx.capabilities |= {"voice.send"}
        def speak(*args, **options):
            voice_sent.set()
            return True
        ctx.reply_voice = speak
        try:
            plugin.on_message(mention("搜一下天气"), ctx)
            self.assertTrue(started.wait(1))
            with patch("plugins.mention_chat.voice_reply.synthesize_voice", return_value=b"audio"):
                plugin.on_message(replace(mention("用语音说晚安"), sender_id=OTHER), ctx)
                self.assertTrue(voice_sent.wait(1), "语音在等待别人的搜索")
        finally:
            release.set()
            plugin.on_unload(ctx)

    def test_failed_search_reply_is_generated_from_failure_context(self):
        plugin, ctx = self.build("这次新闻页面没打开，你想找的是哪件事？", magpie=FakeMagpie(error=MagpieToolsUnavailableError("x")))
        plugin.on_message(mention("帮我搜一下今天的新闻"), ctx)
        self.assertEqual(ctx.sent, [("reply_at", "这次新闻页面没打开，你想找的是哪件事？")])
        self.assertEqual(ctx.completions, 1)
        self.assertIn("工具服务连不上或超时", ctx.last_user)

    def test_search_retry_reuses_the_original_target_after_a_failure(self):
        magpie = FakeMagpie(error=MagpieToolsUnavailableError("x"))
        plugin, ctx = self.build("查过了。", jev=FakeJev(search=0.9), magpie=magpie)
        original = "帮我搜一下桌游比赛的公开成绩榜"
        now = time.monotonic()
        plugin.on_message(mention(original, received_at=now), ctx)
        magpie.error = None

        plugin.on_message(mention("别犟嘴了 重试搜索", received_at=now + 1), ctx)
        self.assertIn("重试目标：" + original, ctx.last_user)
        plugin.on_message(mention("重试", received_at=now + 2), ctx)

        # An explicit retry-search repeats the query. Bare retry now gets an independent
        # status answer, never the old prompt and never a third search.
        self.assertEqual(magpie.queries, [original, original])
        self.assertIn("可核实的处理结果", ctx.last_user)
        self.assertNotIn(original, ctx.last_user)

    def test_retry_cannot_borrow_another_members_query_or_replace_a_new_topic(self):
        plugin, ctx = self.build("查过了。", jev=FakeJev(search=0.9))
        now = time.monotonic()
        first = "搜一下桌游比赛成绩"
        second = "重新搜一下下周的展会"
        plugin.on_message(mention(first, received_at=now), ctx)
        plugin.on_message(replace(mention("重试搜索", received_at=now + 1), sender_id=OTHER), ctx)
        self.assertEqual(ctx.magpie.queries, [first])
        self.assertIn("没有保存这位发言者上次的搜索目标", ctx.last_user)
        plugin.on_message(mention(second, received_at=now + 2), ctx)
        self.assertEqual(ctx.magpie.queries, [first, second])

    def test_factual_correction_verifies_the_previous_subject_even_when_jev_rejects(self):
        plugin, ctx = self.build("查到了，确实是两个不同的游戏。", jev=FakeJev(search=0.0))
        stamp = datetime.now(timezone.utc).isoformat()
        prior = {"text": "讲讲星海旅人0到2的时间线", "received_at": stamp}
        ctx.members.conversation_snapshot = lambda message: ConversationSnapshot(
            ROOM, "2026-11-10", 0, "小明", (prior,), message.text)

        plugin.on_message(mention("大陆前传和0不是一个游戏吧", received_at=time.monotonic()), ctx)

        self.assertEqual(len(ctx.magpie.queries), 1)
        self.assertIn("星海旅人0", ctx.magpie.queries[0])
        self.assertIn("不是一个游戏", ctx.magpie.queries[0])

    def test_vague_recheck_uses_public_title_and_does_not_accuse_the_member(self):
        plugin, ctx = self.build(["他现编个假百科，压根没这游戏。", "这次只搜到不相关的新闻，你说的是哪个发行商？"],
                                 magpie=FakeMagpie(search="搜索引擎接口新闻"))
        stamp = datetime.now(timezone.utc).isoformat()
        own_question = {"text": "《星海旅人0》这游戏是哪家出的？", "received_at": stamp, "sender_id": SENDER}
        history = (own_question, {"text": "我之前查过，根本没有。", "received_at": stamp, "bot_generated": True})
        ctx.members.conversation_snapshot = lambda message: ConversationSnapshot(
            ROOM, "2026-11-10", 0, "小明", (own_question,), message.text, history=history)

        plugin.on_message(mention("那你联网查询重新讲讲", received_at=time.monotonic()), ctx)

        self.assertEqual(len(ctx.magpie.queries), 1)
        self.assertIn("星海旅人0", ctx.magpie.queries[0])
        self.assertNotIn("根本没有", ctx.magpie.queries[0])
        self.assertIn("哪个发行商", ctx.sent[-1][1])
        self.assertNotIn("现编", ctx.sent[-1][1])

    def test_failed_fact_check_gives_model_the_actual_failure(self):
        magpie = FakeMagpie(error=MagpieToolsUnavailableError("x"))
        plugin, ctx = self.build("搜索页面没打开，你在哪看到这游戏的？", magpie=magpie)
        plugin.on_message(mention("《星海旅人0》真的有吗？", received_at=time.monotonic()), ctx)

        self.assertEqual(len(magpie.queries), 1)
        self.assertIn("星海旅人0", magpie.queries[0])
        self.assertIn("搜索页面没打开", ctx.sent[-1][1])
        self.assertIn("工具服务连不上或超时", ctx.last_user)
        self.assertEqual(ctx.completions, 1)

    def test_ambiguous_images_get_a_model_written_clarification(self):
        plugin, ctx = self.build("两张都要看，还是只看后一张？")
        for number in (1, 2):
            RECENT_IMAGES.note({"chat_id": ROOM, "sender_id": SENDER, "image_status": "ready", "sequence": number,
                                "native_message_id": str(number), "image_path": f"C:/images/{number}.png"})
        plugin.on_message(mention("看看图", received_at=time.monotonic()), ctx)
        self.assertEqual(ctx.sent, [("reply_at", "两张都要看，还是只看后一张？")])
        self.assertIn(ASK_WHICH_IMAGE, ctx.last_user)
        self.assertEqual(ctx.completions, 1)

    def test_look_at_all_followup_uses_the_images_from_the_clarification(self):
        plugin, ctx = self.build(["你想看哪张？", "第一张和第二张都看了。"])
        first = image(RECENT_IMAGES, message_id=1)
        second = image(RECENT_IMAGES, message_id=2)
        plugin.on_message(mention("", received_at=time.monotonic()), ctx)
        self.assertEqual(ctx.sent, [("reply_at", "你想看哪张？")])

        image(RECENT_IMAGES, message_id=3)
        plugin.on_message(mention("都看不行", received_at=time.monotonic()), ctx)

        self.assertEqual([path for path, _ in ctx.magpie.images], [first.path, second.path])
        self.assertIn("【看图结果】第1张：", ctx.last_user)
        self.assertIn("【看图结果】第2张：", ctx.last_user)
        self.assertEqual(ctx.sent[-1], ("reply_at", "第一张和第二张都看了。"))
        self.assertEqual(ctx.completions, 2)

    def test_batch_vision_keeps_the_number_of_an_unavailable_image(self):
        plugin, ctx = self.build("第一张看到了，第二张没下载下来。")
        first = image(RECENT_IMAGES, message_id=1)
        image(RECENT_IMAGES, message_id=2, status="failed")
        plugin.on_message(mention("两张都看", received_at=time.monotonic()), ctx)

        self.assertEqual([path for path, _ in ctx.magpie.images], [first.path])
        self.assertIn("【看图结果】第1张：", ctx.last_user)
        self.assertIn("【看图结果】第2张：（没成功）图片没下载成功", ctx.last_user)

    def test_disabled_tools_leave_the_reply_path_unchanged(self):
        plugin, ctx = self.build("好的")
        plugin.tools = None
        plugin.on_message(mention("帮我搜一下天气"), ctx)
        self.assertNotIn("【联网搜索结果】", ctx.last_user)
        self.assertEqual(ctx.magpie.queries, [])

    def test_empty_mention_uses_the_askers_previous_message_as_the_question(self):
        plugin, ctx = self.build("红圈里那个像水母")
        stamp = datetime.now(timezone.utc) - timedelta(seconds=5)
        row = {"text": "这张图是啥意思？", "received_at": stamp.isoformat().replace("+00:00", "Z")}
        ctx.members.conversation_snapshot = lambda message: ConversationSnapshot(
            ROOM, "2026-10-30", 0, "小明", (row,), message.text, ())
        RECENT_IMAGES.note({"chat_id": ROOM, "sender_id": OTHER, "image_status": "ready", "sequence": 1,
                            "native_message_id": "1", "image_path": "C:/images/1.png"})
        plugin.on_message(mention("", received_at=time.monotonic()), ctx)
        self.assertEqual(ctx.magpie.images[0][0], "C:/images/1.png")
        self.assertIn("这张图是啥意思", ctx.magpie.images[0][1])
        self.assertIn("【看图结果】", ctx.last_user)

    def test_previous_typed_mention_is_not_reused_as_the_question(self):
        stamp = datetime.now(timezone.utc) - timedelta(seconds=5)
        row = {"text": "@机器人 帮我搜一下天气", "received_at": stamp.isoformat().replace("+00:00", "Z")}
        plugin, ctx = self.build("晴")
        plugin.aliases = ("机器人",)
        ctx.members.conversation_snapshot = lambda message: ConversationSnapshot(
            ROOM, "2026-10-30", 0, "小明", (row,), message.text, ())
        plugin.on_message(mention("", received_at=time.monotonic()), ctx)
        self.assertEqual(ctx.magpie.queries, [])

    def test_previous_message_window_is_measured_at_arrival_not_at_processing(self):
        stamp = datetime.now(timezone.utc) - timedelta(seconds=205)
        row = {"text": "帮我搜一下天气", "received_at": stamp.isoformat().replace("+00:00", "Z")}
        for queued, expected in ((200, 1), (0, 0)):  # 排队 200 秒：艾特到达时离上一句才 5 秒；没排队则已过去 205 秒
            with self.subTest(queued=queued):
                plugin, ctx = self.build("晴")
                ctx.members.conversation_snapshot = lambda message: ConversationSnapshot(
                    ROOM, "2026-10-30", 0, "小明", (row,), message.text, ())
                plugin.on_message(mention("", received_at=time.monotonic() - queued), ctx)
                self.assertEqual(len(ctx.magpie.queries), expected)

    def test_image_events_are_not_answered(self):
        plugin, ctx = self.build("不该调用")
        from wxbot_framework.sdk import Message
        event = Message("", ROOM, sender_id=SENDER, type=3, is_group=True,
                        data={"wx_type": 3, "image_status": "ready", "is_at_self": True, "at_members": (ROBOT,)})
        plugin.on_message(event, ctx)
        self.assertEqual(ctx.sent, [])


if __name__ == "__main__":
    unittest.main()
