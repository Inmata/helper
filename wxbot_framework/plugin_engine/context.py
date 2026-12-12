"""插件上下文：只暴露已装配的服务和稳定的回复接口。"""
from __future__ import annotations

import copy
import logging
from contextlib import contextmanager, nullcontext
from time import monotonic_ns
from types import MappingProxyType

from ..messaging.message import CapabilityError
from ..messaging.reply_piece import CURRENT_PIECE, scoped_entry
from ..messaging.text_receipts import PendingText, TextNotSubmitted
from ..integrations.reply_budget import CURRENT
from ..integrations.reply_measure import DELIVERY_PURPOSE, emit


class PluginContext:
    def __init__(self, name, options, service, capabilities, *, llm_config_path=None, member_store=None,
                 knowledge_store=None, room_state_store=None, display_timezone=None, message_watermarks=None):
        self.name = name
        self.config = MappingProxyType(copy.deepcopy(options))
        self.logger = logging.getLogger(f"Plugin.{name}")
        self.capabilities = frozenset(capabilities)
        self._service = service
        self._llm_config_path = llm_config_path
        self._llm = None
        self._jev = None
        self._magpie = None
        self._members = member_store
        from ..messaging.delivery import ServiceFacade
        from ..conversation.members import MemberStore
        if type(service) is ServiceFacade and isinstance(member_store, MemberStore):
            service.outbound = member_store.outbound
            from ..recent_images import RECENT_IMAGES
            RECENT_IMAGES.bind_observer(member_store)
        self._knowledge = knowledge_store
        self._room_state = room_state_store
        self.display_timezone = display_timezone
        self._message_watermarks = message_watermarks

    def message_watermark(self, room):
        """当前群已进入框架的最大接收序号，包含仍在落库或排队的消息。"""
        return self._message_watermarks.latest(room) if self._message_watermarks is not None else 0

    @property
    def message_epoch(self):
        return self._message_watermarks.epoch if self._message_watermarks is not None else ""

    @property
    def members(self):
        if self._members is None:
            raise CapabilityError("尚未配置框架成员目录")
        return self._members

    @property
    def room_state(self):
        """按群共享的插件状态；未配置成员目录时为 None，插件需自行降级。"""
        return self._room_state

    @property
    def knowledge(self):
        if self._knowledge is None:
            raise CapabilityError("尚未配置知识库；知识库由应用启动时装配")
        return self._knowledge

    @property
    def llm(self):
        if self._llm is None:
            if self._llm_config_path is None:
                raise ValueError("尚未配置大模型文件")
            from ..integrations.llm import LLMClient
            self._llm = LLMClient.from_file(self._llm_config_path)
        return self._llm

    @property
    def jev(self):
        """Jev 判断客户端：读同一份大模型配置的 "jev" 段，缺省项取主模型配置。"""
        if self._jev is None:
            if self._llm_config_path is None:
                raise ValueError("尚未配置大模型文件")
            from ..integrations.jev import JevClient
            self._jev = JevClient.from_file(self._llm_config_path)
        return self._jev

    @property
    def magpie(self):
        """本机 Magpie 识图 / 联网工具：读同一份大模型配置的可选 "magpie_tools" 段，缺省用本机默认地址。"""
        if self._magpie is None:
            if self._llm_config_path is None:
                raise ValueError("尚未配置大模型文件")
            from ..integrations.magpie_tools import MagpieTools
            self._magpie = MagpieTools.from_file(self._llm_config_path)
        return self._magpie

    def send_text(self, chat_id, text):
        return self._service.send_text(chat_id, text)

    def personality(self, message):
        from ..conversation.personality import PersonalityState
        return self._members.personality(message.chat_id) if self._members is not None else PersonalityState(message.chat_id)

    def llm_for(self, message, *, personality=None, for_reply=False, speaker=None):
        from ..conversation.personality import PersonalityLLM
        state = personality if personality is not None else self.personality(message)
        return PersonalityLLM(self.llm, state, for_reply=for_reply, speaker=speaker, current=lambda: self._members is None or
                              self._members.personality_is_current(state))

    def personality_guard(self, state):
        return self._members.personality_delivery_guard(state) if self._members is not None else nullcontext()

    @contextmanager
    def response_guard(self, snapshot, personality):
        with self.members.delivery_guard(snapshot), self.personality_guard(personality):
            yield

    @scoped_entry
    def reply(self, message, text, *, delivery_guard=None):
        return self._service.send_text(message.chat_id, text, expected_session=message.session_id,
                                       delivery_guard=delivery_guard, receipt=self._receipt(message, "text", text=text))

    @scoped_entry
    def reply_image(self, message, path, *, delivery_guard=None, source_id=0, revision=0):
        if "group.image.send" not in self.capabilities:
            raise CapabilityError("当前后端尚未开放群图片发送")
        return self._service.send_image(message.chat_id, path, expected_session=message.session_id,
                                        delivery_guard=delivery_guard, receipt=self._receipt(
                                            message, "image", path=path, source_id=source_id, revision=revision))

    @scoped_entry
    def reply_voice(self, message, path, *, transcript="", delivery_guard=None):
        if "voice.send" not in self.capabilities:
            raise CapabilityError("当前后端尚未开放语音条发送")
        sent = self._service.send_voice(message.chat_id, path, expected_session=message.session_id,
                                        delivery_guard=delivery_guard, receipt=self._receipt(message, "voice", text=transcript))
        return bool(sent)

    @scoped_entry
    def reply_at(self, message, text, *, display_name=None, delivery_guard=None):
        if not message.is_group:
            raise ValueError("reply_at 仅用于群消息")
        if self._members is not None:
            member = self._members.find_by_wxid(message.sender_id, message.chat_id)
            if member is not None and (display_name is None or member.self_named):
                display_name = member.display_name
            elif display_name is None:
                display_name = self._members.wechat_name(message.sender_id)
        return self._service.send_at_text(message.chat_id, text, [message.sender_id],
                                          expected_session=message.session_id,
                                          display_names=[display_name] if display_name is not None else None,
                                          delivery_guard=delivery_guard, receipt=self._receipt(message, "text", text=text))

    def reply_send_seconds(self, text, display):
        from ..conversation.utterance import QA, plan_utterance
        prefix = "@" + display + "\u2005\n"
        plan = plan_utterance(text, QA, byte_budget=1023-len(prefix.encode("utf-8")))
        return sum(self._service.text_delay.maximum_for(prefix + part) + 0.3 for part in plan.parts)

    def _receipt(self, message, kind, *, text="", path=None, source_id=0, revision=0):
        purpose = DELIVERY_PURPOSE.get()
        piece = CURRENT_PIECE.get()

        def record(result):
            boundary = monotonic_ns()
            budget = CURRENT.get()
            if result and budget is not None and purpose == "answer":
                budget.submitted()
            members = self._members
            if members is None or message.chat_id not in members.groups:
                return
            room = message.chat_id
            try:
                with members.transaction() as db:
                    target = members.message_id(message) or 0
                    source = source_id or (budget.source_id if budget is not None else 0) or target
                    state = db.execute(
                        "SELECT generation,context_floor FROM chat_buffers WHERE account=? AND room=?",
                        (members.account, room)).fetchone()
                    generation, floor = state if state is not None else (0, 0)
                    output = text if result else ""
                    if result and (not source or source > floor):
                        if kind == "image":
                            # 只描述提交给发送接口的文件；还不能说群里出现了这张图。
                            from pathlib import Path
                            import hashlib
                            output = hashlib.md5(Path(path).read_bytes()).hexdigest()
                    status = "submitted" if result else ("not_submitted" if isinstance(result, TextNotSubmitted) else "unconfirmed")
                    row = db.execute("""INSERT INTO reply_receipts(account,room,source_id,generation,revision,kind,status,output,created_at)
                        VALUES(?,?,?,?,?,?,?,?,?)""", (members.account, room, source, generation,
                        budget.revision if budget is not None else revision, kind, status,
                        output, members.now().isoformat())).lastrowid
                    if piece:
                        db.execute("INSERT INTO reply_receipt_context VALUES(?,?,?,?)",
                                   (row,purpose,piece.operation,piece.ordinal))
                delivery = dict(source_id=source, receipt_id=row, generation=generation, medium=kind, purpose=purpose,
                                revision=budget.revision if budget is not None else revision)
                native_id = getattr(result, "client_message_id", None)
                emit("backend_receipt", **delivery, status=status, boundary_ns=boundary,
                     client_message_id=native_id if isinstance(native_id, str) else None)
                if isinstance(result, PendingText) and not result:
                    result.bind_piece(piece)
                    def confirmed():
                        confirmation = monotonic_ns()
                        try:
                            with members.transaction() as db:
                                updated = db.execute("""UPDATE reply_receipts SET status='submitted',output=?
                                    WHERE id=? AND status='unconfirmed' AND NOT EXISTS
                                    (SELECT 1 FROM chat_buffers WHERE account=? AND room=? AND
                                    (generation<>? OR (?<>0 AND context_floor>=?)))""",
                                    (text, row, members.account, room, generation, source, source))
                            if updated.rowcount:
                                emit("backend_receipt", **delivery, status="submitted", late=True,
                                     boundary_ns=confirmation)
                        except Exception:
                            self.logger.exception("迟到的微信文字回执未能登记")
                    result.on_confirmation(confirmed)
            except Exception:
                self.logger.exception("发送结果未能登记：会话=%s 类型=%s 接口确认=%s", room, kind, bool(result))
        def metadata():
            budget = CURRENT.get()
            source = source_id or (budget.source_id if budget is not None else 0)
            if not source and self._members is not None:
                source = self._members.message_id(message) or 0
            return source, str(path) if kind == "image" else text
        record._outbound_metadata = metadata
        return record
