"""已受理回复的进度和一次收口；资源归艾特插件。"""
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
import logging
import re
import threading
import time

from ..integrations.reply_budget import CURRENT, ReplyBudget, ReplyCallLimit, ReplyExpired
from ..integrations.reply_measure import emit
from ..messaging.text_receipts import PendingText, TEXT_RECEIPT_SECONDS, TextNotSubmitted
from .members import SnapshotExpired
from .turns import CLARIFICATION_SECONDS, FOLLOW_SECONDS, judge_turn, turn_key


def timeout_reason(stage):
    return f"本轮等待时间或调用额度用完；最后阶段为{stage}"


_RESEND = re.compile(r"(?:我?(?:刚才|刚刚)?(?:那条|上一条|你的回复)?(?:没收到|没看到|没看见))?"
                     r"(?:麻烦你?|请你?)?(?:(?:再|重新|重)(?:给我)?发(?:送)?"
                     r"(?:一下|一次|一遍|一遍给我|给我|上一条|刚才那条)?|补发(?:一下|一次|上一条)?)"
                     r"(?:刚才的回复|刚才那条|上一条|吧|好吗|可以吗)?")


@dataclass
class SavedText:
    message: object
    budget: ReplyBudget
    revision: int
    guard: object
    parts: tuple
    submission: object
    expires: float
    used: bool = False


class _AlreadyConfirmed(Exception):
    pass


class ReplyWait:
    def __init__(self, status):
        self.status = status
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.jobs = {}
        self.outcomes = OrderedDict()
        self.saved_texts = OrderedDict()
        self.thread = threading.Thread(target=self._run, name="MentionChat.wait", daemon=True)
        self.thread.start()

    def accept(self, message, ctx, seconds):
        budget = ReplyBudget(message.received_at, seconds)
        started = budget.clock()
        personality = ctx.personality(message)
        snapshot = ctx.members.conversation_snapshot(message)
        budget.source_id = snapshot.anchor_id
        emit("ingress", source_id=budget.source_id, start_ns=int(message.received_at * 1_000_000_000),
             dispatch_sequence=message.dispatch_sequence)
        logging.getLogger(__name__).info("艾特受理：消息=%s 到受理入口=%.1f秒 受理耗时=%.1f秒",
                                        budget.source_id, started - message.received_at, budget.clock() - started)
        with self.lock:
            self.jobs[id(budget)] = (budget, message, ctx, snapshot, personality)
        return budget

    def keep_text(self, message, budget, revision, guard, parts, submission):
        key = turn_key(message)
        with self.lock:
            if self.stopped.is_set() or budget.revision != revision:
                return
            self.saved_texts[key] = SavedText(message, budget, revision, guard, parts, submission,
                                             time.monotonic() + TEXT_RECEIPT_SECONDS)
            self.saved_texts.move_to_end(key)
            if len(self.saved_texts) > 64:
                self.saved_texts.popitem(last=False)

    def new_question(self, message):
        key = turn_key(message)
        with self.lock:
            saved = self.saved_texts.get(key)
            if saved and message.received_at > saved.message.received_at:
                self.saved_texts.pop(key)

    def resend(self, message, ctx, question):
        if not _RESEND.fullmatch(re.sub(r"[\s，,。！!？?、]", "", question)):
            return False
        key = turn_key(message)
        with self.lock:
            saved = self.saved_texts.get(key)
            if (not saved or time.monotonic() >= saved.expires
                    or message.received_at <= saved.message.received_at):
                return False
            if saved.used:
                return True
            saved.used = True
        proof = saved.submission if isinstance(saved.submission, PendingText) else None
        for index, (part, at) in enumerate(saved.parts):
            @contextmanager
            def guard():
                with saved.guard():
                    with self.lock:
                        if (self.saved_texts.get(key) is not saved or self.stopped.is_set()
                                or saved.revision != saved.budget.revision or time.monotonic() >= saved.expires):
                            raise SnapshotExpired("旧回复已失效")
                    if index == 0 and proof is not None:
                        proof.check_report()
                        if proof.confirmed:
                            raise _AlreadyConfirmed
                    yield
            try:
                send = ctx.reply_at if at else ctx.reply
                if not send(message, part, delivery_guard=guard):
                    break
            except _AlreadyConfirmed:
                continue
            except (SnapshotExpired, RuntimeError, OSError):
                break
        return True

    def wrap(self, turn, budget):
        emit("begin", source_id=budget.source_id, stage="插件开始执行")
        logging.getLogger(__name__).info("艾特开始执行：消息=%s 收到后=%.1f秒", budget.source_id, budget.clock() - budget.arrived)
        try:
            while True:
                token = CURRENT.set(budget)
                try:
                    budget.remaining(1)
                    next(turn)
                except StopIteration:
                    return
                finally:
                    CURRENT.reset(token)
                yield
        except ReplyCallLimit:
            if budget.research_started is not None:
                self.finish(budget, "这次给我的模型调用预算不够用，历史资料还没查完，不是不想查", quiet=False)
            else:
                self.finish(budget, timeout_reason(budget.stage), quiet=True)
        except ReplyExpired:
            if budget.research_started is not None:
                self.finish(budget, "这次查历史资料的时间预算到了，还没查完，不是不想查", quiet=False)
            else:
                self.finish(budget, timeout_reason(budget.stage), quiet=True)
        except SnapshotExpired:
            return
        except Exception as error:
            with self.lock:
                job = self.jobs.get(id(budget))
            if job is not None:
                job[2].logger.exception("回复任务失败：%s", type(error).__name__)
            self.finish(budget, "处理这条消息时出错，未取得正文", quiet=True)
            raise
        finally:
            turn.close()
            with self.lock:
                job = self.jobs.pop(id(budget), None)
                with budget.lock:
                    budget.closed = True
                    if job is not None and budget.sent:
                        self.outcomes.pop(turn_key(job[1]), None)
            if job is not None:
                emit("turn_closed", source_id=budget.source_id, submitted=budget.sent, stage=budget.stage)

    def finish(self, budget, reason, *, blocked=False, quiet=False):
        with self.lock:
            job = self.jobs.pop(id(budget), None)
            if job is None:
                return
            emit("turn_closed", source_id=budget.source_id, submitted=budget.sent, stage=budget.stage,
                 interrupted=True, blocked=blocked)
            _, message, ctx, _, personality = job
            key = turn_key(message)
            with budget.lock:
                budget.closed = True
                draft = budget.ready
                if blocked or (draft is not None and not budget.draft_is_current(draft)):
                    draft = None
                if budget.sent or budget.sending or draft is not None:
                    self.outcomes.pop(key, None)
                if budget.sent or budget.sending:
                    return
                if budget.attempted:
                    draft = None
                    saved = self.saved_texts.get(key)
                    reason = ("微信文字入口仍忙，这次没有接收文字"
                              if saved and isinstance(saved.submission, TextNotSubmitted)
                              else "回复发送结果未确认，已停止自动补发")
            if draft is None:
                facts = {"结果": reason}
                self.outcomes[key] = (job, facts, time.monotonic(), blocked)
                self.outcomes.move_to_end(key)
                if len(self.outcomes) > 64:
                    self.outcomes.popitem(last=False)
        if draft is not None:
            self._send(job, draft)
        elif blocked or (not quiet and not budget.attempted):
            self.status.submit(message, ctx, facts, personality=personality, guard=self._guard(job), question="")

    def followup(self, message, ctx, question, *, addressed):
        key = turn_key(message)
        with self.lock:
            outcome = self.outcomes.get(key)
            saved = self.saved_texts.get(key)
        if outcome is None:
            return False
        job, facts, ended, blocked = outcome
        if (saved and saved.budget is job[0] and isinstance(saved.submission, PendingText)
                and saved.submission.confirmed):
            facts = {"结果": "微信随后确认接收了之前回执未知的那段文字"}
        elapsed = message.received_at - job[1].received_at
        if elapsed <= 0:
            return False
        retry = addressed and question in ("重试", "再试一次")
        blocked_retry = retry and blocked and elapsed <= 300
        if retry and not blocked_retry:
            return False
        window = CLARIFICATION_SECONDS if addressed else FOLLOW_SECONDS
        if not blocked_retry and (message.received_at - ended > window or not question):
            return False

        @contextmanager
        def guard():
            with self._guard(job)():
                with self.lock:
                    if self.outcomes.get(key) is not outcome:
                        raise SnapshotExpired("上一轮处理结果已变化")
                yield

        try:
            with guard():
                pass
            anchor = "上一轮请求处理结果" if blocked else job[1].text
            if not blocked_retry and not judge_turn(ctx.jev, "status", anchor,
                                                    previous=facts["结果"], new=question):
                return False
        except (SnapshotExpired, ValueError):
            return False
        if blocked_retry:
            facts = {**facts, "本次操作": "没有重新提交已拦截的请求"}
        self.status.submit(message, ctx, facts, personality=job[4], guard=guard, question=question, at=addressed)
        return True

    def _guard(self, job):
        _, _, ctx, snapshot, personality = job
        @contextmanager
        def guard():
            with ctx.response_guard(snapshot, personality):
                if self.stopped.is_set():
                    raise SnapshotExpired("插件已停止")
                yield
        return guard

    def _send(self, job, draft):
        budget, message, ctx, _, _ = job

        @contextmanager
        def guard():
            with self._guard(job)():
                if not budget.draft_is_current(draft):
                    raise SnapshotExpired("已有新条件，原草稿已失效")
                yield

        try:
            from .utterance import QA, speak
            display = ctx.members.at_display_name(message.sender_id, message.chat_id) or "群友"
            def send_at(part):
                token = CURRENT.set(budget)
                try:
                    submitted = ctx.reply_at(message, part, display_name=display, delivery_guard=guard)
                finally:
                    CURRENT.reset(token)
                if submitted:
                    budget.submitted()
                    ctx.logger.info("到期草稿已提交：锚点=%s 是否逾期=%s", budget.source_id, budget.clock() > budget.deadline)
                    if draft.on_sent is not None:
                        with self._guard(job)():
                            draft.on_sent(part)
                return submitted
            speak(draft.text, tier=QA, byte_budget=1023 - len(("@" + display + "\u2005\n").encode("utf-8")),
                  send_at=send_at, on_unconfirmed=lambda submission, parts: self.keep_text(
                      message, budget, draft.revision, self._guard(job), parts, submission))
        except (SnapshotExpired, RuntimeError):
            ctx.logger.info("回复状态未提交")

    def _run(self):
        while not self.stopped.wait(0.25):
            with self.lock:
                jobs = tuple(self.jobs.values())
                while self.saved_texts and next(iter(self.saved_texts.values())).expires <= time.monotonic():
                    self.saved_texts.popitem(last=False)
            for job in jobs:
                budget = job[0]
                with budget.lock:
                    now = budget.clock()
                    expired = now >= budget.deadline
                    stage = budget.stage
                    draft = budget.ready
                    due = (draft is not None and draft.send_seconds > 0 and not budget.attempted and
                           now + draft.send_seconds + 0.5 >= budget.deadline)
                if expired or due:
                    self.finish(budget, timeout_reason(stage), quiet=True)

    def close(self):
        self.stopped.set()
        with self.lock:
            for job in self.jobs.values():
                job[0].closed = True
            self.jobs.clear()
            self.outcomes.clear()
            self.saved_texts.clear()
        self.thread.join()
