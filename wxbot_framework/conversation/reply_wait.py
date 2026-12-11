"""已受理回复的进度和一次收口；资源归艾特插件。"""
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
import logging
import re
from concurrent.futures import ThreadPoolExecutor
import threading
import time

from ..integrations.reply_budget import CURRENT, ReplyBudget, ReplyCallLimit, ReplyExpired
from ..integrations.reply_measure import emit
from ..messaging.text_receipts import PendingText, TEXT_RECEIPT_SECONDS, TextNotSubmitted
from ..messaging.reply_piece import CURRENT_PIECE, Piece, PreviousPiecePending, piece_scope
from .members import SnapshotExpired
from .slow_replies import PUBLIC_WAIT
from .turns import CLARIFICATION_SECONDS, FOLLOW_SECONDS, judge_turn, turn_key
from .utterance import Interjected


def timeout_reason(stage):
    return f"本轮等待时间或调用额度用完；最后阶段为{stage}"


_RESEND = re.compile(r"(?:我?(?:刚才|刚刚)?(?:那条|上一条|你的回复)?(?:没收到|没看到|没看见))?"
                     r"(?:麻烦你?|请你?)?(?:(?:再|重新|重)(?:给我)?发(?:送)?"
                     r"(?:一下|一次|一遍|一遍给我|给我|上一条|刚才那条)?|补发(?:一下|一次|上一条)?)"
                     r"(?:刚才的回复|刚才那条|上一条|吧|好吗|可以吗)?|重试|再试一次")


@dataclass
class SavedText:
    message: object
    budget: ReplyBudget
    revision: int
    guard: object
    parts: tuple
    submission: object
    expires: float
    ctx: object
    piece: Piece
    eligible: float
    used: bool = False
    checking: bool = False
    interjected: bool = False



class ReplyWait:
    def __init__(self, status):
        self.status = status
        self.stopped = threading.Event()
        self.lock = threading.RLock()
        self.recovery = ThreadPoolExecutor(2, thread_name_prefix="MentionChat.remainder")
        self.slots = threading.BoundedSemaphore(2)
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
        budget.origin = (ctx,snapshot,personality)
        turns = getattr(ctx.members, "turns", None)
        epoch = getattr(turns, "recovery_epoch", None)
        from .outbound import native_key
        initial = epoch(message.chat_id) if callable(epoch) else None
        current = getattr(turns, "recovery_current", None)
        budget.recovery_sources.update(filter(None,(native_key(message.data.get("native_message_id")),
            native_key((message.data.get("quote") or {}).get("svrid")))))
        budget.authorization_current = lambda strict=True: (not callable(current) or
            current(message.chat_id,initial,budget.recovery_sources,strict=strict,
                    incomplete=budget.unmapped_evidence))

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
            if (not parts or self.stopped.is_set() or budget.revision != revision or
                    not budget.recovery_valid or not hasattr(budget, "origin")):
                return
            piece = CURRENT_PIECE.get() or (submission.piece if isinstance(submission, PendingText) else None) or Piece.first()
            now = time.monotonic()
            self.saved_texts[key] = SavedText(message, budget, revision, guard, parts, submission,
                                              now + TEXT_RECEIPT_SECONDS, budget.origin[0], piece, now + 0.75)
            self.saved_texts.move_to_end(key)
            if len(self.saved_texts) > 64:
                self.saved_texts.popitem(last=False)

    @staticmethod
    def is_recovery_request(question):
        return bool(_RESEND.fullmatch(re.sub(r"[\s，,。！!？?、]", "", question)))

    def note_incoming(self,message,clean_query):
        if not self.is_recovery_request(clean_query):
            self.new_question(message)

    def new_question(self, message):
        key = turn_key(message)
        with self.lock:
            for b, m, *_ in self.jobs.values():
                if turn_key(m) == key and message.received_at > m.received_at:
                    b.recovery_valid = False
            saved = self.saved_texts.get(key)
            if saved and message.received_at > saved.message.received_at:
                saved.budget.recovery_valid = False
                self.saved_texts.pop(key)

    def _valid(self, key, saved):
        return (self.saved_texts.get(key) is saved and not self.stopped.is_set() and
                saved.budget.recovery_valid and saved.revision == saved.budget.revision and
                saved.budget.authorization_current() and time.monotonic() < saved.expires)

    def _resume(self, key, saved):
        # The same arbiter handles automatic and user-initiated checks.
        proof = saved.submission
        if isinstance(proof, PendingText):
            proof.check_report()
        with self.lock:
            if not self._valid(key,saved) or saved.submission is not proof:
                return "unavailable"
            if saved.used:
                return "no_new_copy"
            if isinstance(proof, PendingText) and hasattr(proof,"_piece") and proof.piece != saved.piece:
                return "unavailable"  # malformed/reused receipt handle cannot release this operation's tail
            if isinstance(proof, PendingText) and proof.confirmed:
                start = 1  # already submitted; never send this piece, only untouched tail
            elif isinstance(proof, TextNotSubmitted) and not saved.piece.retry:
                start = 0
            else:
                return "pending"  # a timeout, False, missing report, or user saying “not seen” proves nothing
            saved.used = True
            saved.interjected = False
            controls = len(saved.budget.recovery_controls)
        for i, (part, at) in enumerate(saved.parts[start:], start):
            @contextmanager
            def guard():
                with saved.guard():
                    with self.lock:
                        if not self._valid(key,saved):
                            raise SnapshotExpired("旧回复已失效")
                        yield
            piece = Piece(saved.piece.operation, saved.piece.ordinal+i, retry=(i == 0), recovery=True)
            try:
                send = saved.ctx.reply_at if at else saved.ctx.reply
                token = CURRENT.set(saved.budget)
                try:
                    with piece_scope(piece):
                        result = send(saved.message, part, delivery_guard=guard)
                finally:
                    CURRENT.reset(token)
            except PreviousPiecePending:
                # Our ledger rejected BEFORE any backend call. The caller's confirmation
                # callback may still be committing; recheck only this untouched first tail.
                with self.lock:
                    if i == start and self._valid(key,saved):
                        saved.used = False
                return "pending"
            except Interjected:
                with self.lock:
                    if i == start and self._valid(key,saved):
                        saved.used = False
                        saved.interjected = len(saved.budget.recovery_controls) == controls
                return "pending"
            except (SnapshotExpired,RuntimeError,OSError):
                return "pending"  # thrown after crossing the gate may be unknown: no re-entry
            if not result:
                with self.lock:
                    if self._valid(key,saved):
                        saved.parts = saved.parts[i:]
                        saved.piece, saved.submission = piece, result
                        saved.used = piece.retry and isinstance(result, TextNotSubmitted)
                        saved.eligible = time.monotonic() + 0.75
                return "pending"
            saved.budget.submitted()
        # A late positive receipt can finish the original last piece without a new send.
        return "resumed" if saved.parts[start:] else "no_new_copy"

    def _schedule(self, saved):
        key = turn_key(saved.message)
        with self.lock:
            if (saved.used or saved.checking or saved.interjected or not self._valid(key,saved) or
                    time.monotonic() < saved.eligible or not isinstance(saved.submission, (PendingText,TextNotSubmitted))
                    or not self.slots.acquire(blocking=False)):
                return
            saved.checking = True
            saved.eligible = time.monotonic()+1
        def run():
            try:
                self._resume(key,saved)
            except Exception:
                logging.getLogger(__name__).exception("检查分段回复失败；不盲目重投")
            finally:
                with self.lock:
                    saved.checking = False
                self.slots.release()
        self.recovery.submit(run)

    def has_saved(self,message):
        with self.lock:
            saved = self.saved_texts.get(turn_key(message))
            return bool(saved and not saved.used and time.monotonic()<saved.expires)

    def pending_state(self,message):
        """Pure status: never consume an outstanding retry capability just to answer a question."""
        with self.lock:
            saved=self.saved_texts.get(turn_key(message))
            if not saved or time.monotonic()>=saved.expires:
                return None
            quote=message.data.get("quote") or {}
            if quote and str(quote.get("svrid") or "")!=str(saved.message.data.get("native_message_id") or "unmatched"):
                return "wrong_target"
            if saved.used:
                return "no_new_copy"
            return "pending"

    def resend(self, message, ctx, question, *, recognized=False):
        if not recognized and not _RESEND.fullmatch(re.sub(r"[\s，,。！!？?、]", "", question)):
            return False
        return self.resend_result(message,ctx) != "unavailable"

    def resend_result(self,message,ctx):
        """Tell a *new* explicit caller what happened, separately from claiming an old control message."""
        key = turn_key(message)
        with self.lock:
            saved = self.saved_texts.get(key)
            if not saved or time.monotonic() >= saved.expires or message.received_at <= saved.message.received_at:
                return "unavailable"
            quote = message.data.get("quote") or {}
            if quote and str(quote.get("svrid") or "") != str(saved.message.data.get("native_message_id") or "unmatched"):
                return "wrong_target"
        identifier = ctx.members.message_id(message)
        if identifier:
            with self.lock:
                saved.budget.recovery_controls.add(identifier)
        return self._resume(key,saved)

    def wrap(self, turn, budget):
        emit("begin", source_id=budget.source_id, stage="插件开始执行")
        logging.getLogger(__name__).info("艾特开始执行：消息=%s 收到后=%.1f秒", budget.source_id, budget.clock() - budget.arrived)
        try:
            while True:
                token = CURRENT.set(budget)
                try:
                    with budget.lock:
                        budget.remaining(1)
                        budget.public_queued = False
                    step = next(turn)
                    if step is PUBLIC_WAIT:
                        with budget.lock:
                            budget.public_queued = True
                except StopIteration:
                    return
                finally:
                    CURRENT.reset(token)
                yield step
        except ReplyCallLimit:
            if budget.research_started is not None:
                self.finish(budget, "这次给我的模型调用预算不够用，历史资料还没查完，不是不想查", quiet=False)
            else:
                self.finish(budget, timeout_reason(budget.stage), quiet=True)
        except ReplyExpired:
            if budget.research_started is not None:
                self.finish(budget, "这次查历史资料的时间预算到了，还没查完，不是不想查", quiet=False)
            else:
                self.finish(budget, timeout_reason(budget.stage), quiet=True, expired=True)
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

    def finish(self, budget, reason, *, blocked=False, quiet=False, expired=False):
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
                public_queue_expired = expired and budget.public_queued and budget.public_addressed
                if public_queue_expired:
                    reason = "等待公开搜索的时间已超时，本轮没轮到启动这次搜索，没有查证结果"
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
        elif public_queue_expired and not budget.attempted:
            @contextmanager
            def current_request():
                with self._guard(job)():
                    if not budget.recovery_valid or not budget.authorization_current():
                        raise SnapshotExpired("排队中的问题已被替换或撤回")
                    yield
            self.status.submit(message, ctx, facts, personality=personality, guard=current_request, final=True)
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
                if not budget.recovery_valid or not budget.authorization_current() or not budget.draft_is_current(draft):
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
                saved = tuple(self.saved_texts.values())
            for item in saved:
                self._schedule(item)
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
                    self.finish(budget, timeout_reason(stage), quiet=True, expired=expired)

    def close(self):
        self.stopped.set()
        with self.lock:
            for job in self.jobs.values():
                job[0].closed = True
            self.jobs.clear()
            self.outcomes.clear()
            self.saved_texts.clear()
        self.thread.join()
        self.recovery.shutdown(wait=True, cancel_futures=True)
