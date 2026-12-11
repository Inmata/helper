"""有界回复队列：不同发言者并行，同一发言者按到达顺序处理。"""
from collections import deque
from contextvars import Context
import queue
import threading


PUBLIC_WAIT = object()


class SlowReplies:
    def __init__(self, logger, capacity=128, *, name="MentionChat"):
        self.logger = logger
        self.capacity = capacity
        self.stopped = threading.Event()
        self._lock = threading.Lock()
        self._ready = queue.Queue()
        self._public = queue.Queue()
        self._public_threads = []
        self._name = name
        self._following = {}
        self._count = 0
        self._threads = [threading.Thread(target=self._run, args=(self._ready,),
                                          name=f"{name}.slow.{index + 1}", daemon=True) for index in range(4)]
        for thread in self._threads:
            thread.start()

    def busy(self):
        with self._lock:
            return bool(self._following)

    def queue_if_active(self, key, resume, *, on_full=None):
        """同一人已有慢回复时保留后续任务；其他人仍走插件原来的线程。"""
        with self._lock:
            if self.stopped.is_set():
                return True
            if key not in self._following:
                return False
            if self._reserve():
                self._following[key].append(resume)
                return True
        if on_full is not None:
            on_full()
        return True

    def handoff(self, key, turn):
        """接手该发言者的新一轮回复。"""
        with self._lock:
            if not self.stopped.is_set() and self._reserve():
                self._following[key] = deque()
                self._ready.put((key, lambda: turn, Context()))
                return True
        return False

    def _reserve(self):
        if self._count >= self.capacity:
            self.logger.warning("慢回复队列已满，跳过本轮")
            return False
        self._count += 1
        return True

    def _handoff_public(self, key, turn, context):
        with self._lock:
            if self.stopped.is_set():
                return False
            if not self._public_threads:
                self._public_threads = [threading.Thread(target=self._run, args=(self._public,),
                    name=f"{self._name}.public.{i + 1}", daemon=True) for i in range(3)]
                for thread in self._public_threads:
                    thread.start()
            self._public.put((key, lambda: turn, context))
            return True

    def _run(self, ready):
        while (job := ready.get()) is not None:
            key, resume, context = job
            moved = False
            try:
                turn = context.run(resume)
                while not self.stopped.is_set():
                    try:
                        step = context.run(next, turn)
                    except StopIteration:
                        break
                    if step is PUBLIC_WAIT and ready is self._ready:
                        moved = self._handoff_public(key, turn, context)
                        if moved:
                            break
                if not moved and self.stopped.is_set():
                    context.run(turn.close)
            except Exception as error:
                self.logger.warning("慢回复处理失败：%s", type(error).__name__)
            finally:
                if not moved:
                    with self._lock:
                        self._count -= 1
                        following = self._following[key]
                        if following and not self.stopped.is_set():
                            self._ready.put((key, following.popleft(), Context()))
                        else:
                            self._count -= len(following)
                            del self._following[key]

    def close(self):
        with self._lock:
            if not self.stopped.is_set():
                self.stopped.set()
                for _ in self._threads:
                    self._ready.put(None)
                for _ in self._public_threads:
                    self._public.put(None)
        for thread in (*self._threads, *self._public_threads):
            thread.join()
