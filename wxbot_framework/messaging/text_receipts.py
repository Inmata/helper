"""文本回执迟到时，只凭本次请求的报告或唯一匹配的微信回显确认。"""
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
    _callback: object = field(default=None, repr=False)
    _lock: object = field(default_factory=Lock, repr=False)

    def __bool__(self):
        # 调用方收到的是当时的提交结果；迟到的确认通过单独的回调登记。
        return False

    def on_confirmation(self, callback):
        with self._lock:
            if not self.confirmed:
                self._callback = callback
                return
        callback()

    def confirm(self):
        with self._lock:
            if self.confirmed:
                return
            self.confirmed = True
            callback, self._callback = self._callback, None
        if callback is not None:
            callback()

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
        exact = [item for item in matches if item.mentions == tuple(mentions)]
        if len(exact) == 1:
            exact[0].confirm()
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
