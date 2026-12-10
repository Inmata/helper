"""文本回执迟到时，只能凭本次请求自己的报告确认提交。"""
from collections import deque
from dataclasses import dataclass, field
import json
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
    _callbacks: list = field(default_factory=list, repr=False)
    _lock: object = field(default_factory=Lock, repr=False)

    def __bool__(self):
        # 调用方收到的是当时的提交结果；迟到的确认通过单独的回调登记。
        return False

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
                import logging
                logging.getLogger(__name__).exception("迟到的提交结果未能登记")

    def check_report(self):
        if self.confirmed or not self.report_path:
            return
        try:
            report = json.loads(Path(self.report_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if (isinstance(report, dict) and report.get("completion_success") is True
                and report.get("target") == self.target and report.get("text") == self.content
                and (report.get("at_members") or "") == ",".join(self.mentions)):
            self.confirm()


class RecentTextSubmissions:
    """每次微信连接独占一份。成功的同文发送也参与回显消歧。"""

    def __init__(self):
        # 消歧依赖完整的两分钟窗口，不能按提交笔数淘汰仍有效的回执。
        self._items = deque()
        self._lock = Lock()
        self._next_check = 0

    def add(self, target, content, mentions, started, result):
        item = PendingText(target, content, tuple(mentions or ()), started,
                           result.get("report_path", ""), result.get("success", False))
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

    def check_reports(self):
        now = monotonic()
        if now < self._next_check:
            return
        self._next_check = now + 1
        with self._lock:
            while self._items and now - self._items[0].started > TEXT_RECEIPT_SECONDS:
                self._items.popleft()
            items = tuple(self._items)
        for item in items:
            item.check_report()
