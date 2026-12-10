"""文本回执迟到时，只能凭本次请求自己的报告确认提交。"""
from collections import deque
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
from threading import Lock
from time import monotonic


TEXT_RECEIPT_SECONDS = 120


class TextNotSubmitted(RuntimeError):
    """微信入口明确忙碌，本次请求尚未进入发送队列。"""

    def __bool__(self):
        return False


@dataclass(eq=False)
class PendingText:
    target: str
    content: str
    mentions: tuple
    started: float
    report_path: str = ""
    confirmed: bool = False
    submitted_on_return: bool = False
    server_ack_path: str = ""
    local_id: int = 0
    preserve_server_ack: bool = False
    _callbacks: list = field(default_factory=list, repr=False)
    _server_callbacks: list = field(default_factory=list, repr=False)
    _server_id: str = field(default="", init=False, repr=False)
    _lock: object = field(default_factory=Lock, repr=False)

    def __bool__(self):
        # 调用方收到的是当时的提交结果；迟到的确认通过单独的回调登记。
        return self.submitted_on_return

    def bind_piece(self, piece):
        with self._lock:
            prior = getattr(self, "_piece", piece)
            self._piece = piece if prior == piece else None

    @property
    def piece(self):
        with self._lock:
            return getattr(self, "_piece", None)

    def on_confirmation(self, callback):
        with self._lock:
            if not self.confirmed:
                self._callbacks.append(callback)
                return
        callback()

    def confirm(self):
        with self._lock:
            if self.confirmed:
                return
            self.confirmed = True
            callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            try:
                callback()
            except Exception:
                logging.getLogger(__name__).exception("迟到的提交结果未能登记")

    def on_server_confirmation(self, callback):
        with self._lock:
            if not self._server_id:
                self._server_callbacks.append(callback)
                return
            server_id = self._server_id
        callback(server_id)

    @staticmethod
    def _read_report(path):
        try:
            value = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def check_report(self):
        if not self.confirmed and self.report_path:
            report = self._read_report(self.report_path)
            if (report.get("completion_success") is True and report.get("target") == self.target
                    and report.get("text") == self.content
                    and (report.get("at_members") or "") == ",".join(self.mentions)):
                self.local_id = report.get("local_id") or 0
                self.confirm()
        if not self.server_ack_path or not self.confirmed or not self.local_id or self._server_id:
            return
        from ..conversation.outbound import native_key
        report = self._read_report(self.server_ack_path)
        server_id = native_key(report.get("server_id"))
        if not server_id or report.get("local_id") != self.local_id:
            return
        with self._lock:
            self._server_id = server_id
            callbacks, self._server_callbacks = self._server_callbacks, []
        stored = True
        for callback in callbacks:
            try:
                callback(server_id)
            except Exception:
                stored = False
                logging.getLogger(__name__).exception("微信文字服务器编号未能登记")
        if stored and not self.preserve_server_ack:
            path = Path(self.server_ack_path)
            try:
                archive = path.parent / "done"
                archive.mkdir(exist_ok=True)
                path.replace(archive / path.name)
            except OSError:
                logging.getLogger(__name__).debug("微信文字服务器编号回执未能归档", exc_info=True)


class RecentTextSubmissions:
    """每次微信连接独占一份。成功的同文发送也参与回显消歧。"""

    def __init__(self):
        # 消歧依赖完整的两分钟窗口，不能按提交笔数淘汰仍有效的回执。
        self._items = deque()
        self._lock = Lock()
        self._next_check = 0

    def add(self, target, content, mentions, started, result, *, watch_server=False, preserve_report=False):
        report_path = result.get("report_path", "")
        submitted = result.get("success", False)
        item = PendingText(target, content, tuple(mentions or ()), started,
                           report_path, submitted, submitted_on_return=submitted and watch_server,
                           server_ack_path=report_path + ".server.json" if watch_server and report_path else "",
                           local_id=result.get("report", {}).get("local_id") or 0,
                           preserve_server_ack=preserve_report)
        with self._lock:
            self._items.append(item)
        return item

    def echo(self, target, content, mentions):
        now = monotonic()
        with self._lock:
            matches = [item for item in self._items if item.target == target and item.content == content
                       and now - item.started <= TEXT_RECEIPT_SECONDS]
        # 同一账号还能在手机上手发相同文字。相似性只供既有分发抑制，不得推进发送状态。
        return bool(matches)

    def check_reports(self, *, force=False):
        now = monotonic()
        if not force and now < self._next_check:
            return
        self._next_check = now + 1
        with self._lock:
            while self._items and now - self._items[0].started > TEXT_RECEIPT_SECONDS:
                self._items.popleft()
            items = tuple(self._items)
        for item in items:
            item.check_report()
