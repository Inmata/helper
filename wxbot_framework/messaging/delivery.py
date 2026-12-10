"""文本发送：序列化发送、连接切换、发送节奏与取消。"""
from __future__ import annotations

import logging
import threading
from contextlib import nullcontext

from .message import CapabilityError
from .pacing import TextSendDelay
from .text import validate_mentions, validate_target
from .text_receipts import TextNotSubmitted

logger = logging.getLogger("TextSend")


def _complete(send, receipt, ledger=None, attempt=0):
    try:
        result = send()
    except (OSError, RuntimeError):
        if receipt is not None:
            receipt(False)
        raise
    if ledger is not None:
        ledger.finish(attempt, result)
    if receipt is not None:
        receipt(result)
    return result


class ServiceFacade:
    """序列化发送与连接切换，避免卸载正在使用的原生桥接。"""

    def __init__(self, *, text_delay=None):
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self.outbound = None
        self._backend = None
        self._available = False
        self._cancel = threading.Event()
        self.text_delay = TextSendDelay.from_config(text_delay)

    def _prepare(self, target, kind, body, receipt):
        if self.outbound is None:
            from .reply_piece import CURRENT_PIECE
            piece = CURRENT_PIECE.get()
            if piece and piece.recovery:
                raise RuntimeError("缺少可核对的发送记录")
            return 0
        metadata = getattr(receipt, "_outbound_metadata", None)
        source, body = metadata() if callable(metadata) else (0, body)
        return self.outbound.prepare(target, kind, body, source)

    def bind(self, backend):
        with self._lock:
            if self._backend is not None:
                raise RuntimeError("已有连接，需先关闭")
            self._backend = backend
            self._available = True
            self._cancel = threading.Event()

    @property
    def connected(self):
        with self._lock:
            return self._backend is not None and self._available

    @property
    def session_id(self):
        with self._lock:
            return self._backend.session_id if self._backend is not None and self._available else None

    def send_text(self, to_wxid, content, *, expected_session=None, _mentions=(), delivery_guard=None, receipt=None):
        validate_target(to_wxid)
        if not isinstance(content, str):
            raise ValueError("文本正文必须是字符串")
        encoded = content.encode("utf-8")
        if not encoded or len(encoded) > 1023 or b"\0" in encoded:
            raise ValueError("文本应为 1–1023 个 UTF-8 字节，且不能包含 NUL")
        with self._lock:
            if self._backend is None or not self._available:
                raise RuntimeError("微信尚未连接")
            if expected_session and expected_session != self._backend.session_id:
                raise RuntimeError("消息所属的微信连接已结束，跳过旧会话回复")
            if _mentions and not callable(getattr(self._backend, "send_at_text", None)):
                raise CapabilityError("当前后端尚未开放真实群艾特")
            backend, cancel = self._backend, self._cancel
        # 等待不占用连接锁，状态查询、断线清理和退出可以及时进行。
        # 发送锁覆盖等待及原生发送，多个插件不会同时等待后集中发送。
        with self._send_lock:
            with self._lock:
                self._check_pending(backend, cancel)
            seconds = self.text_delay.seconds_for(content)
            logger.debug("文本发送等待 %.3f 秒（%d 个字符）", seconds, len(content))
            from .reply_piece import CURRENT_PIECE
            piece = CURRENT_PIECE.get()
            attempts = 1 if piece and piece.recovery else 2
            for attempt in range(attempts):
                if cancel.wait(seconds if attempt == 0 else 0.3):
                    raise RuntimeError("微信连接已结束，取消待发送文本")
                with self._lock:
                    self._check_pending(backend, cancel)
                    with delivery_guard() if delivery_guard is not None else nullcontext():
                        ticket = self._prepare(to_wxid, "text", content, receipt)
                        try:
                            result = (backend.send_at_text(to_wxid, content, _mentions) if _mentions
                                      else backend.send_text(to_wxid, content))
                        except TextNotSubmitted as error:
                            if self.outbound is not None:
                                self.outbound.finish(ticket, error)
                            if attempt + 1 < attempts:
                                continue
                            result = error
                        except (OSError, RuntimeError):
                            if receipt is not None:
                                receipt(False)
                            raise
                        if self.outbound is not None:
                            self.outbound.finish(ticket, result, session_id=backend.session_id)
                        if receipt is not None:
                            receipt(result)
                        return result

    def send_at_text(self, room_wxid, content, at_list, *, expected_session=None, display_names=None, delivery_guard=None,
                     receipt=None):
        members = validate_mentions(room_wxid, at_list)
        if not isinstance(content, str) or not content:
            raise ValueError("文本正文必须是非空字符串")
        names = members if display_names is None else display_names
        if not isinstance(names, (list, tuple)) or len(names) != len(members) or any(
                not isinstance(name, str) or not name.strip() or len(name) > 64 or
                any(ch in name for ch in ("\n", "\r", "\0")) for name in names):
            raise ValueError("艾特显示昵称必须与成员列表一一对应，且每个昵称最多 64 字符")
        # 标签用于显示；真实通知始终使用 members 中的微信 ID。
        labels = " ".join("@" + name + " " for name in names)
        return self.send_text(room_wxid, labels + "\n" + content,
                              expected_session=expected_session, _mentions=members, delivery_guard=delivery_guard, receipt=receipt)

    def send_image(self, room_wxid, path, *, expected_session, delivery_guard=None, receipt=None):
        with self._send_lock, self._lock:
            if not self._available or self._backend.session_id != expected_session:
                raise RuntimeError("消息所属的微信连接已结束，跳过旧会话回复")
            with delivery_guard() if delivery_guard is not None else nullcontext():
                return _complete(lambda: self._backend.send_image(room_wxid, path), receipt, self.outbound,
                                 self._prepare(room_wxid, "image", str(path), receipt))

    def send_voice(self, chat_id, path, *, expected_session=None, delivery_guard=None, receipt=None):
        validate_target(chat_id)
        with self._send_lock, self._lock:
            if not self._available:
                raise RuntimeError("微信尚未连接")
            if expected_session is not None and self._backend.session_id != expected_session:
                raise RuntimeError("消息所属的微信连接已结束，跳过旧会话回复")
            send = getattr(self._backend, "send_voice", None)
            if not callable(send):
                raise CapabilityError("当前后端尚未开放语音条发送")
            with delivery_guard() if delivery_guard is not None else nullcontext():
                return _complete(lambda: send(chat_id, path), receipt, self.outbound,
                                 self._prepare(chat_id, "voice", "", receipt))

    def _check_pending(self, backend, cancel):
        if cancel.is_set() or not self._available or self._backend is not backend or self._cancel is not cancel:
            raise RuntimeError("微信连接已结束，取消待发送文本")

    def cancel_pending(self):
        with self._lock:
            self._available = False
            self._cancel.set()

    def send_payload(self, payload, *, expected_session=None):
        if payload.get("type") != 11237:
            raise CapabilityError("当前后端只支持文本发送 11237")
        data = payload["data"]
        return self.send_text(data["to_wxid"], data["content"], expected_session=expected_session)

    def close(self):
        with self._lock:
            self.cancel_pending()
            if self._backend is None:
                return None
            # 清理失败时仍持有此实例，下次可以继续清理，不能重新注入。
            result = self._backend.stop()
            self._backend = None
            return result


class LegacyService:
    def __init__(self, service, session_id):
        self._service, self._session_id = service, session_id

    def send_text(self, to_wxid, content):
        return self._service.send_text(to_wxid, content, expected_session=self._session_id)

    def send_payload(self, payload):
        return self._service.send_payload(payload, expected_session=self._session_id)
