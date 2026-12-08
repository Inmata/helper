"""短时文字接话使用实际提交的写回复请求和原始模型答复。"""

import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import uuid4


MAX_SEGMENT_BYTES = 150_000
MAX_TAIL_BYTES = 40_000
CURRENT_WRITE = ContextVar("reply_segment_write", default=None)


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _size(value):
    return len(_json(value).encode("utf-8"))


@dataclass(frozen=True)
class ReplySegment:
    scope: str
    messages: list
    answer: str
    route: tuple


class SegmentWrite:
    def __init__(self, previous=None):
        self.previous = previous
        self.calls = 0
        self.segment = None

    @contextmanager
    def capture(self):
        token = CURRENT_WRITE.set(self)
        try:
            yield
        finally:
            CURRENT_WRITE.reset(token)

    def prepare(self, messages, route):
        self.calls += 1
        self.segment = None
        get_previous, self.previous = self.previous, None
        previous = get_previous() if get_previous is not None else None
        scope = uuid4().hex
        if previous is None or previous.route != route or previous.messages[0] != messages[0]:
            return scope, messages
        tail = messages[-1]
        if messages[1:-1]:
            # 原历史已在原请求中，本轮可见记录随当前资料发出，保持新增尾部只有一个 user。
            tail = {"role": "user", "content": "【本轮可见聊天记录】\n" + _json(messages[1:-1]) +
                    "\n\n" + tail["content"]}
        combined = [*previous.messages, {"role": "assistant", "content": previous.answer}, tail]
        if _size(tail) <= MAX_TAIL_BYTES and _size(combined) <= MAX_SEGMENT_BYTES:
            return previous.scope, combined
        return scope, messages

    def record(self, scope, messages, answer, route):
        packet = [*messages, {"role": "assistant", "content": answer}]
        if self.calls == 1 and _size(packet) <= MAX_SEGMENT_BYTES:
            self.segment = ReplySegment(scope, messages, answer, route)
