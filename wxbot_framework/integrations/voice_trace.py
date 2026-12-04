"""用同一个编号关联语音发送、父进程等待和子进程合成。"""

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import json
import os
import sys
from threading import Event, Thread, get_ident
from time import monotonic_ns, process_time_ns, thread_time_ns, time_ns
from uuid import uuid4


ACTIVE_VOICE = ContextVar("active_voice_trace", default=None)
WORKER_LOG = "VOICE_TRACE\t"


class VoiceTrace:
    def __init__(self, request_id, output):
        self.request_id = request_id
        self._output = output
        self.stage = None

    def event(self, event, **details):
        self._output(dict(event=event, request=self.request_id, pid=os.getpid(), utc_ns=time_ns(),
                          monotonic_ns=monotonic_ns(), **details))

    @contextmanager
    def phase(self, stage, **details):
        start = monotonic_ns(), process_time_ns(), thread_time_ns()
        previous = self.stage
        self.stage = stage
        self.event("开始", stage=stage, **details)
        error = None
        try:
            yield
        except BaseException as exc:
            error = type(exc).__name__
            raise
        finally:
            now = monotonic_ns(), process_time_ns(), thread_time_ns()
            self.event("结束", stage=stage, error=error, **details, elapsed_ms=(now[0] - start[0]) // 1_000_000,
                       cpu_ms=(now[1] - start[1]) // 1_000_000, thread_cpu_ms=(now[2] - start[2]) // 1_000_000)
            self.stage = previous


def log_voice_record(logger, record):
    logger.info("语音计时 %s", json.dumps(record, ensure_ascii=False, separators=(",", ":")))


def parent_trace(logger):
    return VoiceTrace(uuid4().hex, lambda record: log_voice_record(logger, record))


@contextmanager
def trace_context(trace):
    token = ACTIVE_VOICE.set(trace)
    try:
        yield trace
    finally:
        ACTIVE_VOICE.reset(token)


def voice_event(event, **details):
    trace = ACTIVE_VOICE.get()
    if trace is not None:
        trace.event(event, **details)


def voice_phase(stage, **details):
    trace = ACTIVE_VOICE.get()
    return trace.phase(stage, **details) if trace is not None else nullcontext()


@contextmanager
def worker_trace(request_id):
    def write(record):
        print(WORKER_LOG + json.dumps(record, ensure_ascii=False, separators=(",", ":")), file=sys.stderr, flush=True)

    trace = VoiceTrace(request_id, write)
    stop = Event()
    target = get_ident()
    started, cpu = monotonic_ns(), process_time_ns()

    def watch():
        while not stop.wait(5):
            frame = sys._current_frames().get(target)
            stack = []
            while frame is not None and len(stack) < 16:
                code = frame.f_code
                stack.append(f"{code.co_filename}:{frame.f_lineno} {code.co_name}")
                frame = frame.f_back
            trace.event("进程仍在工作", stage=trace.stage, stack=stack,
                        elapsed_ms=(monotonic_ns() - started) // 1_000_000,
                        cpu_ms=(process_time_ns() - cpu) // 1_000_000)

    # 避免在 Windows 的标准错误管道上触发原生栈转储时的访问冲突。
    monitor = Thread(target=watch, name="VoiceTrace", daemon=True)
    monitor.start()
    try:
        with trace_context(trace):
            yield trace
    finally:
        stop.set()
        monitor.join()
