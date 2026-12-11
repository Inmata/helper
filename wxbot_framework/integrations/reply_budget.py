"""一轮回复的截止时间与调用额度；限时线程显式传递同一上下文。"""
from contextvars import ContextVar
from contextlib import contextmanager
from collections.abc import Callable
from dataclasses import dataclass
import threading
import time
import logging

SEARCH_WALL_SECONDS = 180  # extra wall time per public search; never pause an answer forever
CURRENT = ContextVar("reply_budget", default=None)
_WORK = ContextVar("reply_work_deadline", default=None)


class ReplyExpired(TimeoutError):
    pass


class ReplyCallLimit(ReplyExpired):
    pass


def allocate_limits(requests, available):
    """先满足小额需求，余量由仍有需求的项平分。"""
    result = [0] * len(requests)
    for remaining, i in zip(range(len(requests), 0, -1), sorted(range(len(requests)), key=requests.__getitem__)):
        result[i] = min(requests[i], (available + remaining - 1) // remaining)
        available -= result[i]
    return result


class ReadingBudget:
    """整次艾特共用的资料额度。相同原话或档案修订再次出现时复用原额度。"""
    items = 100
    text_bytes = 16000

    def __init__(self):
        self.sources = {}
        self.used_bytes = 0
        self.call_limit = self.items
        self.call_bytes = self.text_bytes

    @property
    def left(self):
        return max(0, self.items - len(self.sources))

    @property
    def available(self):
        return min(self.left, max(0, self.call_limit - len(self.sources)))

    @property
    def available_bytes(self):
        return self.call_bytes - self.used_bytes

    @contextmanager
    def allot(self, additional, *, byte_share=None):
        previous_limit, previous_bytes = self.call_limit, self.call_bytes
        self.call_limit = min(previous_limit, len(self.sources) + additional)
        if byte_share:
            weight, remaining_weight = byte_share
            self.call_bytes = self.used_bytes + self.available_bytes * weight // remaining_weight
        try:
            yield
        finally:
            self.call_limit, self.call_bytes = previous_limit, previous_bytes

    @property
    def exhausted(self):
        return not self.left or self.used_bytes >= self.text_bytes

    def excerpt(self, source, text, offset=0, *, additional_bytes=None):
        fragments = self.sources.get(source)
        if fragments is None and not self.available:
            return ""
        prior = (fragments or {}).get(offset, 0)
        available = self.available_bytes
        if additional_bytes is not None:
            available = min(available, additional_bytes)
        raw = text.encode("utf-8")[:prior + available]
        excerpt = raw.decode("utf-8", errors="ignore")
        if excerpt:
            size = len(excerpt.encode("utf-8"))
            self.sources.setdefault(source, {})[offset] = max(prior, size)
            self.used_bytes += max(0, size - prior)
        return excerpt


@dataclass(frozen=True)
class ReplyDraft:
    revision: int
    text: str
    needs_review: Callable[[], bool] | None
    on_sent: Callable[[str], None] | None = None
    send_seconds: float = 0.0


class ReplyBudget:
    def __init__(self, arrived, seconds=90, *, clock=time.monotonic):
        self._clock = clock
        self._search_started = None
        self._search_elapsed = 0.0
        self.arrived = arrived
        self.research_started = None
        self.public_addressed = False
        self.public_queued = False
        self.deadline = arrived + seconds
        self.prepare_until = self.deadline - 70
        self.answer_until = self.deadline - 10
        self.calls = {}
        self.llm_limit = 3
        self.jev_limit = 8
        self.search_limit = 2
        self.reading = ReadingBudget()
        self.source_id = 0
        self.stage = "排队"
        self.closed = False
        self.sending = False
        self.recovery_valid = True
        self.recomputed = False
        self.authorization_current = lambda strict=True: True
        self.recovery_sources = set()
        self.recovery_controls = set()
        self.unmapped_evidence = False
        self.attempted = False
        self.sent = False
        self.revision = 0
        self.reviewing_additions = False
        self.ready = None
        self.lock = threading.RLock()

    def clock(self):
        with self.lock:
            now = self._clock()
            if self._search_started is not None:
                now -= min(SEARCH_WALL_SECONDS, max(0, now - self._search_started))
            return now - self._search_elapsed

    def local_research(self):
        """本轮已认领本群取材，给多次观察留时间，并保留正文、复核和发送的时间。"""
        with self.lock:
            if self.research_started is None:
                self.remaining(1)
                self.research_started = self.clock()
                self.deadline = max(self.deadline, min(self.arrived + 250, self.research_started + 220))
                self.answer_until = self.deadline - 25
                logging.getLogger(__name__).info("本群取材计时：消息=%s 进入前=%.1f秒 取材可用=%.1f秒",
                    self.source_id, self.research_started - self.arrived, self.deadline - 105 - self.research_started)
            self.llm_limit = max(7, self.llm_limit)
            self.jev_limit = max(20, self.jev_limit)
            self.prepare_until = max(self.prepare_until, self.deadline - 105)
            return self.prepare_until

    @contextmanager
    def searching(self):
        with self.lock:
            self.remaining(1)
            self._search_started = self._clock()
            self.stage = "检索资料"
        try:
            yield
        finally:
            with self.lock:
                self._search_elapsed += min(SEARCH_WALL_SECONDS, max(0, self._clock() - self._search_started))
                self._search_started = None

    def revise(self):
        with self.lock:
            if self.closed:
                raise ReplyExpired("本轮回复已结束")
            self.revision += 1
            # The author supplied a revised instruction; old remainder tokens are fenced by revision.
            self.recomputed = False
            self.recovery_valid = True
            self.ready = None
            self.stage = "理解新条件"

    def draft_is_current(self, draft):
        with self.lock:
            return (draft.revision == self.revision and not self.reviewing_additions
                    and not (draft.needs_review is not None and draft.needs_review()))

    @contextmanager
    def work(self, stage, until, *, reserve_llm=0):
        from .reply_measure import emit

        started = time.monotonic_ns()
        with self.lock:
            self.stage = stage
        token = _WORK.set((self, until, reserve_llm))
        try:
            yield
        finally:
            _WORK.reset(token)
            emit("stage", source_id=self.source_id, stage=stage, start_ns=started)

    def remaining(self, cap, *, kind=None, until=None, reserve_llm=0):
        with self.lock:
            if kind == "search" and self._search_started is not None:
                until = None
            deadline = self.deadline if until is None else min(self.deadline, until)
            remaining = deadline - self.clock()
            if self.closed or remaining <= 0:
                raise ReplyExpired("本轮回复已到截止时间")
            if kind:
                limit = {"llm": self.llm_limit - reserve_llm, "jev": self.jev_limit, "search": self.search_limit}[kind]
                if self.calls.get(kind, 0) >= limit:
                    raise ReplyCallLimit("本轮调用额度已用完")
                self.calls[kind] = self.calls.get(kind, 0) + 1
                if until is None:
                    self.stage = {"llm": "组织回答", "jev": "核对上下文", "search": "检索资料"}[kind]
            return min(cap, remaining)

    @contextmanager
    def delivery(self, revision=None):
        with self.lock:
            if (self.closed or self.clock() >= self.deadline or not self.authorization_current(strict=self.recomputed) or
                    (self.recomputed and not self.recovery_valid) or
                    (revision is not None and revision != self.revision)):
                raise ReplyExpired("本轮回复已结束")
            self.sending = True
            self.attempted = True
        try:
            yield
        finally:
            with self.lock:
                self.sending = False

    def submitted(self):
        with self.lock:
            self.sent = True


def remaining(cap, *, kind=None):
    budget = CURRENT.get()
    if budget is None:
        return cap
    work = _WORK.get()
    if work and work[0] is budget:
        return budget.remaining(cap, kind=kind, until=work[1], reserve_llm=work[2])
    return budget.remaining(cap, kind=kind)
