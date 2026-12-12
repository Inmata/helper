"""Offline native group replay fixture for the production RC2.1 voice gate.

On Windows these scenarios exercise the same native packet mapper, send/receipt path,
SQLite, dispatch watermarks and mention/image plugin as Helper. No production profile,
chat history, live WeChat process, or paid endpoint.
"""
import base64
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch
from xml.sax.saxutils import escape

import wxbot_framework
from plugins.mention_chat import Plugin
from plugins.mention_chat.reply_actions import ReplyActions
from wxbot_framework.app.ingress import MessageIngress
from wxbot_framework.conversation.members import MemberStore
from wxbot_framework.conversation.status_replies import StatusReplies
from wxbot_framework.integrations.jev import JevError
from wxbot_framework.integrations.magpie_tools import MagpieTools
from wxbot_framework.memory.knowledge import KnowledgeStore
from wxbot_framework.messaging.ordering import MessageWatermarks
from wxbot_framework.recent_images import RECENT_IMAGES
from wxbot_framework.sdk import Message, PluginContext, ServiceFacade

if os.name == "nt":
    native_dir = str(Path(wxbot_framework.__file__).resolve().parents[1] / "native")
    sys.path.insert(0, native_dir)
    try:
        from text_service import NativeTextService
    finally:
        sys.path.remove(native_dir)

ROOM, ROOM2 = "12345678@chatroom", "12345679@chatroom"
BOT, OWNER, OTHER = "wxid_sc_robot", "wxid_sc_owner", "wxid_sc_other"
ASK, QID = "想让我给你画点啥？", "86000000000012"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l9sAAAAASUVORK5CYII=")


def quote(title, native_id, author=BOT, content=ASK, kind=1):
    return ("<appmsg><type>57</type><title>" + escape(title) + "</title><refermsg><type>" +
            str(kind) + "</type><svrid>" + escape(native_id) + "</svrid><chatusr>" + escape(author) +
            "</chatusr><content>" + escape(content) + "</content></refermsg></appmsg>")


class Models:
    """Deterministic external responses: no decisions about message identity in this fixture."""
    def __init__(self):
        self.tasks = []
        self.needs_input = {"测试", "旧任务", "新任务"}
        self.route_to_legacy = False
        self.frame_answers = {}

    def complete_json(self, system, user, **kwargs):
        facts = json.loads(user)
        task = facts.get("任务", facts)
        self.tasks.append(task)
        text = task.get("本次请求", "")
        adds = task.get("已收到的补充", [])
        if text in self.needs_input and not adds:
            return {"澄清问题": ASK}
        return {"绘图指令": "；".join(map(str, [text, *adds])) or "水彩橘猫"}

    def complete_text(self, system, user, **kwargs):
        try:
            facts, _ = json.JSONDecoder().raw_decode(user)
        except (ValueError, TypeError):
            return "这是普通的离线文字答复。"
        if "这条回复需完成" in facts:
            # Word only recorded facts; don't simulate identity, a tool call or command rebuilding.
            return "。".join(str(value) for value in facts["程序已确认的事实"].values()) + "。"
        return "，".join(str(v) for v in facts.get("实际状态", {}).values()) or "这是文字答复。"

    def noul(self, state, questions, **kwargs):
        if "待确认的事实" in state or "拟发送回复" in state:
            return [0.99] * len(questions)
        if "新的发言" in state and len(questions) == 1:
            return [0.99 if "补齐" in questions[0].get("true", "") else 0.01]
        return [0.01] * len(questions)

    def choices(self, state, questions, **kwargs):
        # No model identifier, guess or injected Scene/Plan is counted as proof.
        if "群友完整指令" in state:
            raise JevError("synthetic model: no external image materials")
        prefs = ("silent", "none", "no", "absent", "other")
        scores = {}
        for key, (_, options) in questions.items():
            chosen = self.frame_answers.get(key) or next((v for v in prefs if v in options), next(iter(options)))
            if key == "next" and self.route_to_legacy and "legacy" in options:
                chosen = "legacy"
            scores[key] = {v: (0.99 if v == chosen else 0.01) for v in options}
        return scores

    def choice(self, *args, **kwargs):
        raise JevError("synthetic model: no unsupported affirmative decision")


@unittest.skipUnless(os.name == "nt", "native Windows packet/receipt adapter")
class VoiceRuntime(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(socket.socket, "connect", side_effect=AssertionError("network disabled")))
        self.enterContext(patch("plugins.mention_chat.image_reply.OUTPUT_DIR", self.tmp / "out"))
        self.enterContext(patch("plugins.mention_chat.portraits.PORTRAIT_ROOT", self.tmp / "portraits"))
        self.config = self.tmp / "synthetic.json"
        self.config.write_text(json.dumps(dict(database_file="test.sqlite", history_enabled=True, daily_clear=False,
                                               owner_wxid=OWNER, groups={ROOM: [], ROOM2: []})), encoding="utf8")
        self.next_sequence = 100
        self.texts, self.images, self.draws, self.dispatches = [], [], [], []
        self.runtime()
        self.addCleanup(self.shutdown)
        RECENT_IMAGES.clear()
        self.addCleanup(RECENT_IMAGES.clear)

    def runtime(self, account=BOT, session="fixture-connection"):
        self.account = account
        self.store = MemberStore(self.config, account)
        self.store.initialize()
        knowledge = KnowledgeStore(self.store)
        knowledge.initialize()
        # No native start, injection, PID, DLL polling, account checks or contact lookup.
        self.native = NativeTextService(media_directory=self.tmp)
        self.native.router.set_account(account)
        self.native.session_id = session
        self.native._owns_bridge = True
        self.native._check_account = lambda **kwargs: None
        self.native._run = self.bridge
        self.native.stop = lambda: {"dll_unloaded": True}
        self.service = ServiceFacade(text_delay={"enabled": False})
        self.service.bind(self.native)
        self.ctx = PluginContext("mention_chat", {}, self.service,
                                 {"group.image.send", "group.image.receive", "group.text.mention"},
                                 member_store=self.store, knowledge_store=knowledge)
        self.models = Models()
        self.ctx._llm = self.ctx._jev = self.models
        self.ctx._magpie = MagpieTools({"base_url": "http://127.0.0.1:1"})
        self.plugin = Plugin()
        self.plugin.members, self.plugin.room_state = self.store, None
        self.plugin.actions = ReplyActions()
        self.plugin.contextual_routing = True
        self.plugin.contextual_rooms = frozenset((ROOM, ROOM2))
        self.plugin._status = StatusReplies(self.ctx.logger)
        self.plugin.image_reply.start(self.ctx, self.plugin._status)
        self.plugin.image_reply._client.endpoint.call_raw = self.tool
        self.capture = MessageWatermarks()
        self.mux = NS(capture=self.capture.capture, dispatch=self.dispatch, is_active=lambda name: False)
        self.ingress = MessageIngress(NS(config={}, members=self.store, plugins=self.mux))

    def shutdown(self):
        self.plugin.image_reply.close()
        self.plugin._status.close()
        self.service.close()
        self.store.close()

    def bridge(self, mode, **args):
        self.assertEqual(mode, "--dispatch")
        if "image_path" in args:
            self.images.append((args["target"], Path(args["image_path"]).read_bytes()))
        else:
            self.texts.append((args["target"], args["text"], tuple(args.get("mentions") or ())))
        return {"success": True}  # Deliberately NO server message number.

    def tool(self, name, args, **kwargs):
        self.assertEqual(name, "generate_image")
        self.draws.append(dict(args))
        return {"content": [{"type": "image", "mimeType": "image/png", "data": base64.b64encode(PNG).decode()}]}

    def dispatch(self, msg):
        self.dispatches.append(msg)
        self.plugin.on_message(msg, self.ctx)

    def native_packet(self, body, *, sender=OWNER, room=ROOM, nid=None, kind=1, mentions=(), seq=None):
        self.next_sequence += 1
        seq = self.next_sequence if seq is None else seq
        if kind == 10002:
            raw_s, raw_r, data = room, self.account, body
        elif sender == self.account:
            raw_s, raw_r, data = sender, room, body
        else:
            raw_s, raw_r, data = room, self.account, sender + ":\n" + body
        wire = NS(type=kind, sender=raw_s.encode(), receiver=raw_r.encode(), text=data.encode(),
                  native_message_id=int(91000000000000 + seq if nid is None else nid), sequence=seq, thread_id=0,
                  mention_source=("<atuserlist>" + ",".join(mentions) + "</atuserlist>").encode())
        mapped = self.native._map_message(wire)
        self.assertIsNotNone(mapped, "fixture must be a real mapped group message")
        return Message.from_native(11046, mapped, self.native.session_id)

    def send(self, text, **opts):
        m = self.native_packet(text, **opts)
        self.ingress.submit(m)
        self.drain()
        return m

    def echo_bot(self, body, nid=QID):
        self.assertTrue(self.native.send_text(ROOM, body))
        # This fixture means *the bot actually said this*. Model a sender with explicit ID,
        # independent of the content-based dispatch suppression below.
        from wxbot_framework.messaging.message import IdentifiedSubmission
        ledger = self.ctx.members.outbound
        ticket = ledger.prepare(ROOM,"text",body)
        ledger.finish(ticket,IdentifiedSubmission("text",str(nid)))
        message = self.send(body, sender=BOT, nid=nid)
        self.assertTrue(message.data.get("bot_generated"))
        return message

    def drain(self):
        deadline = time.monotonic() + 5
        while self.plugin.has_pending_callbacks() and time.monotonic() < deadline:
            time.sleep(.008)
        self.assertFalse(self.plugin.has_pending_callbacks(), "offline fixture did not settle")

    def ask(self, prompt="测试"):
        self.models.needs_input.add(prompt)
        self.send("/生图 " + prompt)
        self.assertTrue(any(ASK in body for _, body, _ in self.texts), ("no clarification", self.texts, self.models.tasks))
        self.assertEqual(self.draws, [])
        return next(row for row in reversed(self.texts) if ASK in row[1])

    def replay(self, msg):
        self.ingress.submit(msg)
        self.drain()
