"""群生图的独立任务：请求归属、参考图、后台生成与图片交付。"""
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
import queue
import re
import threading
import time
from uuid import uuid4

from wxbot_framework.commands import is_control
from wxbot_framework.conversation.members import SnapshotExpired
from wxbot_framework.conversation.outbound import native_key
from wxbot_framework.conversation.mention_tools import _within
from wxbot_framework.conversation.turns import FOLLOW_SECONDS, PHOTO_TOPIC, judge_turn, turn_key
from wxbot_framework.integrations.jev import JevError
from wxbot_framework.integrations.llm import LLMConnectionError, LLMContentBlocked, LLMFormatError
from wxbot_framework.integrations.magpie_images import (MagpieImageInterruptedError, MagpieImageRejectedError,
                                                       MagpieImages, REQUEST_SECONDS)
from wxbot_framework.integrations.magpie_tools import MagpieToolsError, MagpieToolsUnavailableError
from wxbot_framework.integrations.reply_budget import CURRENT, ReplyBudget
from wxbot_framework.messaging.mentions import addressed_elsewhere, strip_at_labels
from wxbot_framework.messaging.message import IdentifiedSubmission
from wxbot_framework.messaging.text_receipts import PendingText
from wxbot_framework.recent_images import ImageRecord, QuotedImage, RECENT_IMAGES, READY
from . import image_choice
from .image_choice import ImageChoice
from .portraits import MAX_REFERENCES, MissingPortrait
from .image_plan import (CHAT_PHOTO_SOURCE, ImageProfiles, SubjectQuestion, fallback_image, image_sources, prepare_image,
                         select_image_sources, uses_previous_picture)

TASK_SECONDS = 300
RECEIPT_SECONDS = 25
QUOTE_CONFIRMATION_WAIT = 1.5
PLAN_SECONDS = 75
SOURCE_SECONDS = 15
OUTPUT_DIR = Path(__file__).resolve().parents[2] / ".runtime" / "generated_images"
PAIR_HINT = re.compile(r"(?:这|那|上面|前面|刚(?:刚|才)?发)(?:的)?[两二2]\s*[张幅]|"
                       r"(?:参考|用|结合|合并|融合|把|将)\s*[两二2]\s*[张幅](?:(?:参考)?[图照]|都)")
FIRST_IMAGE = re.compile(r"第\s*[一1]\s*[张幅]|图\s*[一1](?!\d)")
SECOND_IMAGE = re.compile(r"第\s*[二2]\s*[张幅]|图\s*[二2](?!\d)")
RECENT_REFERENCE = re.compile(r"(?:我|刚(?:刚|才)?|我刚(?:刚|才)?)发(?:过)?[的那这一]")
ADDITIONAL_REFERENCE = re.compile(
    r"(?:和|跟|与|加上|配上|结合|合并|同时用).{0,14}(?:我|刚(?:刚|才)?)发"
    r"|(?:我|刚(?:刚|才)?|我刚(?:刚|才)?)发(?:过)?的?(?:另|那)(?:一)?[张幅]")

EDIT_HINT = re.compile(r"这[张幅个].{0,8}(?:图|照)?.{0,8}(?:改|换|调整|重绘|去掉|保留)|"
                       r"(?:改|换|调整|重绘|纠正|修复).{0,12}(?:这[张幅]|原图)|"
                       r"^(?:请|帮我|给我)?(?:把|给|只)?(?:改图|(?:改|换|调整)(?:一下|个)?(?:背景|画风)|"
                       r"(?:背景|画风).{0,4}(?:改|换|调整))")


PROGRESS_WORDS = ("图呢", "图好了吗", "画好了吗", "好了没", "画不出来", "重试", "再试一次")


@dataclass
class ImageQuestion:
    wording: str
    receipt: object
    epoch: int = 0
    sent_at: float = field(default_factory=time.monotonic)
    choice: ImageChoice | None = None
    supplements: dict = field(default_factory=dict)
    asked_again: bool = False
    reask: "ImageQuestion | None" = None
    native_number: str = field(default="", init=False)
    _number_ready: threading.Event = field(default_factory=threading.Event, init=False, repr=False)

    def __post_init__(self):
        if isinstance(self.receipt, PendingText):
            self.receipt.on_server_confirmation(self._bind_number)
        elif isinstance(self.receipt, IdentifiedSubmission) and self.receipt.kind == "text":
            self._bind_number(self.receipt.native_message_id)

    def _bind_number(self, number):
        self.native_number = native_key(number)
        self._number_ready.set()

    def confirms_quote(self, number, *, until=None):
        if number and not self.native_number and isinstance(self.receipt, PendingText):
            # Quote display text may be re-rendered by WeChat; it proves nothing about identity.
            wait = QUOTE_CONFIRMATION_WAIT if until is None else max(0, until - time.monotonic())
            self._number_ready.wait(wait)
        return bool(number and number == self.native_number)

    @property
    def confirmed_text(self):
        if self.choice:
            # PendingText.confirmed is the local send result; the choice only binds after WeChat assigns a number.
            return self.wording if self.native_number else ""
        submitted = self.receipt.confirmed if isinstance(self.receipt, PendingText) else bool(self.receipt)
        return self.wording if submitted else ""


@dataclass
class ImageJob:
    message: object
    ctx: object
    prompt: str
    references: tuple[ImageRecord, ...]
    snapshot: object
    guard: object
    key: tuple
    filename: str
    deadline: float
    personality: object
    task_id: str = ""
    stage: str = "queued"
    failure: str = ""
    question: ImageQuestion | None = None
    revisions: tuple = ()
    previous_prompt: str = ""
    source_id: int = 0
    clarification_until: float = 0
    missing_reference: bool = False
    quoted_image: bool = False
    previous_image: bool = False
    recent_pictures: tuple[ImageRecord, ...] = ()
    material_question: str = ""
    portrait_question: MissingPortrait | None = None
    portrait_answers: dict = field(default_factory=dict)
    replacement_role: str = ""
    material_sources: dict = field(default_factory=dict)
    base_reference: str = ""
    required_references: int = 0
    edit: bool = False
    delivered_at: float = 0
    delivered_path: str = ""
    submitted_number: str = ""
    read_recovered: bool = False
    observation_check: int = 0
    bind_delivered: bool = False
    raw_create: bool = False
    subject_question: bool = False
    plan: object = None
    cancelled: object = field(default_factory=threading.Event)
    feedback_sent: bool = False
    feedback_sending: bool = False
    feedback_receipt: PendingText | None = None
    repeat_notice_requested: bool = False

    @property
    def question_text(self):
        return self.question.confirmed_text if self.question else ""


@dataclass(frozen=True)
class ImageInput:
    owner: tuple
    question: ImageQuestion
    prompt: str
    kind: str
    relation: str
    job: ImageJob | None = None
    format_entry: tuple | None = None
    quoted_image: QuotedImage | None = None
    quoted_question: ImageQuestion | None = None

    def facts(self):
        prior = self.job
        choice = self.question.choice
        revisions = (*prior.revisions, *self.question.supplements.values()) if prior else ()
        return {
            "当前请求": self.prompt[:500],
            "此前补充": [text[:230] for text in revisions[-4:]],
            "机器人追问": (self.quoted_question or self.question).wording[:240],
            "待解决": prior.failure[:240] if prior else "选择图或文字",
            **({"可选操作": choice.offered} if choice else {}),
            "约束": self.kind,
            "与当前发言的关联": {"quoted": "同一发起人明确引用此追问",
                               "picture": "同一发起人引用一张已核实的图片；需判断是否用来补原任务"
                               }.get(self.relation, "同一发起人，但未引用；必须结合最新原话判断"),
        }


class ImageReply:
    def __init__(self):
        self.stopped = threading.Event()
        self._lock = threading.RLock()
        self._format_questions = OrderedDict()
        self._pending = OrderedDict()
        self._seen_requests = OrderedDict()
        self._members = set()
        self._queue = queue.Queue()
        self._thread = None
        self._client = None
        self._jobs = OrderedDict()
        self._status = None

    def _notify(self, job, message, ctx, facts, *, stages, question=None, receipt_deadline=None, once=False,
                choice_question=None):
        @contextmanager
        def guard():
            with job.guard():
                with self._lock:
                    if self._jobs.get(job.key[:3]) is not job or job.stage not in stages:
                        raise SnapshotExpired("生图状态已变化")
                    if choice_question and (job.question is not choice_question
                                            or time.monotonic() >= job.clarification_until):
                        raise SnapshotExpired("生图追问已变化")
                yield

        def send_status(message, text, *, delivery_guard):
            reserved = False
            @contextmanager
            def reserve():
                nonlocal reserved
                with delivery_guard():
                    if once and job.feedback_receipt is not None:
                        job.feedback_receipt.check_report()
                        job.feedback_sent |= job.feedback_receipt.confirmed
                    if once and (job.feedback_sent or (job.feedback_sending and not reserved)):
                        raise SnapshotExpired("生图任务已向群友应声")
                    job.feedback_sending = reserved = True
                    yield

            result = False
            try:
                result = ctx.reply_at(message, text, delivery_guard=reserve)
                return result
            finally:
                with self._lock:
                    if reserved:
                        job.feedback_sending = False
                    if choice_question:
                        if job.question is choice_question and (result or isinstance(result, PendingText)):
                            choice_question.reask = ImageQuestion(text, result, choice_question.epoch)
                    elif result:
                        job.feedback_sent = True
                    elif isinstance(result, PendingText):
                        job.feedback_receipt = result

        self._status.submit(message, ctx, facts, personality=job.personality, guard=guard,
                            question=question, receipt_deadline=receipt_deadline, send_status=send_status)

    def _sync_observed(self,job):
        # Send guards take the member/DB lock before the image lock. Never call SQLite
        # under the image lock: a delayed progress send can otherwise deadlock both workers.
        with self._lock:
            if not job or not job.submitted_number or job.stage not in ("submitted","complete"):
                return
            number = job.submitted_number
            job.observation_check += 1
            check = job.observation_check
        ok = job.ctx.members.outbound.confirmed_image(job.message.chat_id,number,job.source_id)
        with self._lock:
            if (self._jobs.get(job.key[:3]) is job and check==job.observation_check and
                    job.submitted_number==number and job.stage in ("submitted","complete")):
                job.stage = "complete" if ok else "submitted"

    def recent_task(self, message):
        with self._lock:
            job = self._jobs.get(turn_key(message))
        if not job:
            return None
        self._sync_observed(job)
        with self._lock:
            if self._jobs.get(turn_key(message)) is not job:
                return None
            if job.stage == "complete":
                elapsed = message.received_at - job.delivered_at
                if not 0 <= elapsed <= FOLLOW_SECONDS:
                    return None
            elif not 0 <= message.received_at - job.message.received_at <= TASK_SECONDS:
                return None
        try:
            with job.guard():
                return job
        except SnapshotExpired:
            return None

    def status(self, message, ctx, text, *, known_job=None):
        member = message.session_id, message.chat_id, message.sender_id
        with self._lock:
            job = self._jobs.get(member)
        if job is None:
            return False
        question = {"instructions": "判断当前发言是否在查询或恢复查询自己已有的生图任务。",
                    "true": "询问已有图片在哪、是否完成、任务进度，或简短要求重试原任务。",
                    "false": "要求重新画一张、再出一版、换参考图重画、修改图片或进行其他聊天。"}
        try:
            with job.guard():
                pass
            related = job is known_job if known_job is not None else _within(
                lambda: ctx.jev.noul({"当前话语": text, "原生图要求": job.prompt}, [question], timeout=2)[0],
                2, self.stopped) >= 0.8
        except SnapshotExpired:
            return False
        except (JevError, ValueError, TimeoutError):
            related = text.strip(" ？?！!。") in PROGRESS_WORDS
        if not related:
            return False
        self._sync_observed(job)
        with self._lock:
            if self._jobs.get(member) is not job:
                return True
            can_resume = job.stage in ("failed", "expired") and job.task_id
            retry = known_job is None and (text.strip(" ？?！!。") in ("重试", "再试一次") or "重试" in text)
            resuming = retry and can_resume and member not in self._members and len(self._members) < 3
            if resuming:
                job.deadline = time.monotonic() + TASK_SECONDS
                job.stage = "queued"
                job.failure = ""
                self._members.add(member)
                self._queue.put(job)
            stage, failure = job.stage, job.failure
        stages = {"queued": "排队", "reference": "读取参考图", "planning": "整理绘图要求和相关资料",
                  "needs_input": "已发出追问，等待补充信息" if job.question_text else "缺少素材，补充提示尚未确认发出",
                  "submitting": "提交生成请求",
                  "waiting": "等待生成服务返回图片", "sending": "提交图片到群聊",
                  "submitted": "图片已交给发送接口，群里是否出现还未确认", "complete": "已发图到本群",
                  "failed": "生图失败", "expired": "等待超时", "cancelled": "任务取消",
                  "delivery_unknown": "图片发送结果不明，已停止补发"}
        if resuming:
            self._notify(job, message, ctx, {"本次操作": "已恢复查询原任务，没有再次提交生图"},
                         stages=("queued", "reference", "submitting", "waiting", "sending"), question=text)
        else:
            facts = {"当前任务阶段": stages[stage]}
            if failure:
                facts["原因与可用操作"] = failure
            if can_resume and retry:
                facts["排队情况"] = "当前无法加入队列，本次没有重试"
            self._notify(job, message, ctx, facts, stages=(stage,), question=text)
        return True

    def start(self, ctx, status):
        self._status = status
        if "group.image.send" not in getattr(ctx, "capabilities", ()):
            return
        self._client = MagpieImages(ctx.magpie, OUTPUT_DIR)
        self._thread = threading.Thread(target=self._run, name="MentionChat.images", daemon=True)
        self._thread.start()

    def busy(self):
        with self._lock:
            return bool(self._members)

    def close(self):
        self.stopped.set()
        with self._lock:
            for job in self._jobs.values():
                job.cancelled.set()
        if self._thread is not None:
            self._queue.put(None)
            self._thread.join()

    def routing_history(self, message):
        member = turn_key(message)
        with self._lock:
            last_job = self._jobs.get(member)
        previous = ""
        just_delivered = False
        self._sync_observed(last_job)
        if last_job and 0 < message.received_at - last_job.message.received_at <= 1800:
            try:
                with last_job.guard():
                    just_delivered = (last_job.stage == "complete" and
                                      0 <= message.received_at - last_job.delivered_at <= FOLLOW_SECONDS)
                    previous = "\n".join(filter(None, (last_job.previous_prompt, last_job.prompt, *last_job.revisions)))[-2000:]
            except SnapshotExpired:
                pass
        return previous, just_delivered

    def waiting_input(self, message, ctx, *, directed, image_quote=None):
        owner = turn_key(message)
        if self.stopped.is_set():
            return None
        with self._lock:
            job = self._jobs.get(owner)
            fmt = self._format_questions.get(owner)
            candidates = []
            if job and job.stage == "needs_input" and job.question:
                candidates.append((job.question, job.clarification_until, job, None))
            if fmt:
                candidates.append((fmt[-1], fmt[-1].sent_at + TASK_SECONDS, None, fmt))
        now = time.monotonic()
        candidates = [item for item in candidates if item[0].sent_at <= message.received_at <= item[1] and now < item[1]]
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0].sent_at, reverse=True)
        question, _, job, fmt = candidates[0]
        quote = message.data.get("quote") or {}
        quoted_question = None
        if image_quote is not None:
            if not (directed and image_quote.bindable):
                return None
            for question, _, job, fmt in candidates:
                if not job or not (question.native_number or question.confirmed_text):
                    continue
                missing_base = job.missing_reference or job.required_references > len(job.references)
                if missing_base or job.portrait_question or job.material_question:
                    kind = "缺必需参考图" if missing_base or job.material_question else "等可选人物资料"
                    return ImageInput(owner, question, job.prompt, kind, "picture", job, quoted_image=image_quote)
            return None
        if quote:
            if str(quote.get("ref_type")) != "1" or ctx.members.account not in (quote.get("chatusr"), quote.get("fromusr")):
                return None
            number = native_key(quote.get("svrid"))
            deadline = time.monotonic() + QUOTE_CONFIRMATION_WAIT
            identities = [(item, asked) for item in candidates for asked in (item[0], item[0].reask)
                          if asked and asked.sent_at <= message.received_at]
            matched = next(((item, asked) for item, asked in identities if number and asked.native_number == number), None)
            if not matched:
                matched = next(((item, asked) for item, asked in identities
                                if asked.confirms_quote(number, until=deadline)), None)
            if matched:
                (question, _, job, fmt), quoted_question = matched
            relation = "quoted" if matched else "unbound"
        elif not directed and addressed_elsewhere(message):
            return None
        else:
            relation = ("unquoted" if len(candidates) == 1 and (question.native_number or question.confirmed_text)
                        else "unbound")
        if job:
            kind = ("缺必需参考图" if job.missing_reference or job.required_references > len(job.references)
                    else "等可选人物资料" if job.portrait_question else "等选画面主体" if job.subject_question
                    else "等创作要求")
        else:
            kind = "等选图或文字"
        return ImageInput(owner, question, job.prompt if job else fmt[1], kind, relation, job, None if job else fmt,
                          quoted_question=quoted_question)

    def has_waiting_choice(self, message):
        """有已送达的待答选项即可进入判断，不依赖群里最近几条的聊天窗口。"""
        with self._lock:
            job = self._jobs.get(turn_key(message))
            return bool(job and job.stage == "needs_input" and job.question and job.question.choice
                        and not job.cancelled.is_set()
                        and job.question.sent_at <= message.received_at <= job.clarification_until
                        and time.monotonic() < job.clarification_until
                        and job.question.native_number)

    def waiting_is_current(self, item, message, ctx):
        if not item or turn_key(message) != item.owner:
            return False
        job = item.job
        question = item.question
        if not ctx.members.turns.recovery_current(
                message.chat_id, question.epoch, {(item.quoted_question or question).native_number,
                                                  native_key(message.data.get("native_message_id"))},
                strict=False):
            return False
        with self._lock:
            current = (self._jobs.get(item.owner) is job and job.stage == "needs_input" and job.question is question
                       and not job.cancelled.is_set() and time.monotonic() < job.clarification_until) if job else (
                           self._format_questions.get(item.owner) is item.format_entry
                           and time.monotonic() < question.sent_at + TASK_SECONDS)
        if not current or self.stopped.is_set():
            return False
        try:
            with (job.guard if job else item.format_entry[2])():
                return True
        except SnapshotExpired:
            return False

    def use_waiting_input(self, item, message, ctx, text, action, *, cold=None):
        if not item or item.relation == "unbound" or not self.waiting_is_current(item, message, ctx):
            return "no_longer_waiting", None
        job = item.job
        choice = item.question.choice
        if choice and action in ("await_photo", "revise", "clarify_choice"):
            if action == "await_photo" and not choice.accepts_picture:
                return "incompatible", None
            with self._lock:
                if text:
                    event = message.data.get("native_message_id") or ctx.members.message_id(message)
                    item.question.supplements[event] = text
                if action != "clarify_choice" or item.question.asked_again:
                    return "waiting", None
                item.question.asked_again = True
            self._notify(job, message, ctx, choice.facts(), stages=("needs_input",), choice_question=item.question)
            return "waiting", None
        if item.quoted_image is not None and action in ("provide", "revise_sources"):
            asset = item.quoted_image
            if job.portrait_question:
                if asset.status != READY or item.kind != "等可选人物资料":
                    return "missing_required_input", None
                portrait = (job.portrait_question.name, asset.record)
                queued = self.request(message, ctx, job.prompt, cold=cold, prior=job, supplement=text, portrait_answer=portrait,
                                      image_quote=asset, waiting_question=item.question)
            else:
                queued = self.request(message, ctx, job.prompt, cold=cold, prior=job, supplement=text, image_quote=asset)
            return ("queued" if queued else "not_queued"), None
        if action == "status" and job:
            return ("status" if self.status(message, ctx, text, known_job=job) else "no_longer_waiting"), None
        if action in ("cancel", "replace", "replace_blocked"):
            with self._lock:
                if job and self._jobs.get(item.owner) is job and job.stage == "needs_input":
                    job.cancelled.set()
                    job.stage = "cancelled"
                    job.failure = ""
                elif not job and self._format_questions.get(item.owner) is item.format_entry:
                    self._format_questions.pop(item.owner)
                else:
                    return "no_longer_waiting", None
            if action == "replace":
                independent = replace(message, data={**message.data, "quote": {}})
                queued = self.request(independent, ctx, text, mode="replace", cold=cold,
                                      recovery_epoch=item.question.epoch)
                return ("queued" if queued else "not_queued"), None
            if action == "cancel":
                if not job:
                    return "cancel_format", None
                self._notify(job, message, ctx, {"本次操作": "已取消等待补充的原生图任务"}, stages=("cancelled",))
            return action, None
        if action in ("picture", "words") and not job:
            result = self.format_answer(message, ctx, text, "format", selected="图" if action == "picture" else "文字",
                                        exact_entry=item.format_entry)
            return ("format" if result else "no_longer_waiting"), result
        if not job:
            return "incompatible", None
        if action == "portrait_fiction":
            if not (choice and job.portrait_question and choice.person == job.portrait_question.name):
                return "incompatible", None
            if item.kind != "等可选人物资料":
                return "missing_required_input", None
            queued = self.request(message, ctx, job.prompt, cold=cold, prior=job, supplement=text,
                                  portrait_answer=(choice.person, None), waiting_question=item.question)
            return ("queued" if queued else "not_queued"), None
        if action not in ("provide", "delegate", "revise_sources"):
            return "incompatible", None
        if action == "delegate" and (job.missing_reference or job.required_references > len(job.references)
                                      or job.portrait_question or job.subject_question):
            # Delegating design cannot fill a required image or consent to changing the subject.
            return "missing_required_input", None
        if job.portrait_question:
            return "missing_required_input", None
        # When the answer provides or explicitly changes source material, the regular image
        # planner revalidates actual available files and preserves mandatory references.
        queued = self.request(message, ctx, job.prompt, cold=cold, prior=job, supplement=text)
        return ("queued" if queued else "not_queued"), None

    def format_answer(self, message, ctx, text, source, *, selected=None, exact_entry=None):
        key = turn_key(message)
        with self._lock:
            pending = self._format_questions.get(key)
        if pending is None or message.is_self or (exact_entry is not None and pending is not exact_entry):
            return None
        original, prompt, guard, question = pending
        asked_text = question.confirmed_text
        quote = message.data.get("quote") or {}
        if quote and (ctx.members.account not in (quote.get("fromusr"), quote.get("chatusr"))
                      or not question.confirms_quote(native_key(quote.get("svrid")))):
            return None
        if not source and (message.data.get("at_members") or message.text.lstrip().startswith("@")):
            return None
        choice = re.fullmatch(r"(?:我想要|我要|要|请|就)?(?:画成|做成|生成|写成)?(图片|图|文字)(?:版|就行|就好|吧)?",
                              text.strip(" ！!。"))
        if not selected and not choice:
            if source:
                with self._lock:
                    self._format_questions.pop(key, None)
            return None
        if not asked_text:
            return None
        with self._lock:
            if self._format_questions.get(key) is not pending:
                return None
            self._format_questions.pop(key, None)
        if not 0 <= message.received_at - question.sent_at <= TASK_SECONDS:
            return None
        try:
            with guard():
                pass
        except SnapshotExpired:
            return None
        data = {**message.data, "quote": original.data.get("quote")}
        mode = "text" if (selected or choice[1]) == "文字" else "create"
        ctx.logger.info("生图形式确认：消息=%s 原消息=%s 动作=%s", ctx.members.message_id(message),
                        ctx.members.message_id(original), mode)
        return replace(message, data=data), prompt, mode

    def archive_followup(self, message, ctx, text, *, cold=None):
        if not re.fullmatch(r"(?:(?:用|就用|都用)?(?:库里|档案库里|照片库里)(?:的|面的)?(?:照片|档案照)?"
                            r"|都用上|用.{1,32}的档案照)[啊呀吧。！!]*", text.strip()):
            return False
        key = turn_key(message)
        with self._lock:
            job = self._jobs.get(key)
            if not job or not (PHOTO_TOPIC.search(job.prompt) or re.search("众人|群友|全员", job.prompt) or "档案照" in job.failure):
                return False
            if job.stage in ("submitting", "waiting", "sending") and job.plan and "人物外貌参考：" in job.plan.instruction and "都用上" not in text:
                return True
            if job.stage not in ("queued", "reference", "planning", "needs_input"):
                return False
            if job.stage == "needs_input" and (not job.question_text or time.monotonic() >= job.clarification_until):
                return False
        try:
            with job.guard():
                pass
        except SnapshotExpired:
            return False
        self.request(message, ctx, job.prompt, cold=cold, prior=job, supplement=text)
        return True

    def followup(self, message, ctx, text, *, addressed=False, can_revise=False, cold=None):
        if message.is_self or not text or len(text) > 2000:
            return False
        key = message.session_id, message.chat_id, message.sender_id
        with self._lock:
            job = self._jobs.get(key)
            active = key in self._members
        if job is None:
            return False
        quote = message.data.get("quote") or {}
        try:
            with job.guard():
                pass
        except SnapshotExpired:
            return False
        quote_added = (quote.get("ref_type") == "3" and text == job.prompt and not job.quoted_image and not job.portrait_question
                       and job.stage in ("queued", "reference", "planning", "needs_input"))
        if quote_added:
            if job.stage == "needs_input" and (not job.question_text or time.monotonic() >= job.clarification_until):
                return False
            self.request(message, ctx, job.prompt, cold=cold, prior=job)
            return True
        if job.stage == "needs_input":
            if not job.question_text or time.monotonic() >= job.clarification_until:
                return False
            picture = quote.get("ref_type") == "3"
            item = None
            if job.portrait_question and not picture:
                item = self.waiting_input(message, ctx, directed=addressed)
                if not item or item.relation == "unbound" or not item.question.choice:
                    return False
                quoted_question = item.relation == "quoted"
            else:
                author_is_bot = ctx.members.account in (quote.get("fromusr"), quote.get("chatusr"))
                quoted_question = author_is_bot and job.question.confirms_quote(native_key(quote.get("svrid")))
            if is_control(message.text) and (job.subject_question or not quoted_question):
                return False  # An unquoted /生图 command starts a separate request, not a guessed answer.
            if item:
                offered = item.question.choice.offered
                questions = image_choice.questions_for(offered)
                lines = image_choice.drawing_lines(text, questions)
                try:
                    scores = ctx.jev.choices({**item.facts(), "当前正文": text}, questions, timeout=2.5)
                    action, _ = image_choice.outcome(scores, offered, directed=addressed or item.relation == "quoted")
                    text = image_choice.drawing_text(text, lines, scores)
                except (JevError, TimeoutError, ValueError, KeyError, TypeError):
                    return False
                if action in ("new", "replace") or not text:
                    return False
                result, _ = self.use_waiting_input(item, message, ctx, text, action, cold=cold)
                return result in ("queued", "waiting", "cancel", "status")
            if picture:
                missing_picture = (job.portrait_question or job.material_question
                                   or len(job.references) < max(1, job.required_references))
                if not missing_picture or (not addressed and addressed_elsewhere(
                        replace(message, data={**message.data, "quote": {}}))):
                    return False
            elif not quoted_question and (quote or (not addressed and addressed_elsewhere(message))):
                return False
            supplies_picture = picture and re.fullmatch(r"(?:就用|补上|补发|用)?这张(?:图|照片)?[。！!]*", text.strip())
            if not supplies_picture:
                try:
                    if not judge_turn(ctx.jev, "clarify", job.prompt, previous=job.question_text, new=text):
                        return False
                except ValueError:
                    return False
            if job.portrait_question:
                RECENT_IMAGES.restore_sent(ctx.members, message.chat_id, quote=quote,
                                           source_id=ctx.members.message_id(message))
                record = RECENT_IMAGES.quoted(message.chat_id, svrid=quote.get("svrid") or "",
                                              md5=quote.get("image_md5") or "", members=ctx.members)
                if record is not None:
                    self.request(message, ctx, job.prompt, cold=cold, prior=job, supplement=text,
                                 portrait_answer=(job.portrait_question.name, record))
                return True
        elif can_revise and active and job.stage in ("queued", "reference", "planning", "submitting", "waiting"):
            if text in (job.prompt, *job.revisions):
                return False
            question = {"instructions": "判断当前发言是否明确要求把一项变更用到正在做的这张图上。",
                        "true": "要求在原图上改变、追加或删除画面条件，例如「刚才那张猫图，背景换成蓝色」。",
                        "false": "另做一张独立的图、只提到相同人物或题材、问现实里的事情、询问进度或指代不清。"}
            try:
                changed = _within(lambda: ctx.jev.noul({"正在做的图": job.prompt, "已收到补充": job.revisions,
                                                         "当前发言": text}, [question], timeout=2)[0], 2, self.stopped)
            except (JevError, ValueError, TimeoutError, SnapshotExpired):
                return False
            if changed < 0.8:
                return False
        else:
            return False
        self.request(message, ctx, job.prompt, cold=cold, prior=job, supplement=text)
        return True

    def portrait_upload(self, message, ctx, *, cold=None):
        if message.is_self or message.image_status != READY:
            return
        with self._lock:
            job = self._jobs.get(turn_key(message))
        if not (job and job.stage == "needs_input" and job.portrait_question and job.question_text
                and job.question.sent_at <= message.received_at <= job.clarification_until):
            return
        record = RECENT_IMAGES.quoted(message.chat_id, svrid=message.data.get("native_message_id") or "")
        if not (record and record.sender == message.sender_id and record.seen_at >= job.question.sent_at
                and record.status == READY and record.path == message.image_path
                and record not in job.portrait_answers.values()):
            return
        try:
            with job.guard():
                pass
        except SnapshotExpired:
            return
        self.request(replace(job.message, received_at=message.received_at), ctx, job.prompt, cold=cold, prior=job,
                     supplement="已补发照片", portrait_answer=(job.portrait_question.name, record))

    def request(self, message, ctx, prompt, *, mode="command", cold=None, prior=None, supplement="", previous_prompt="",
                edit_job=None, portrait_answer=None, raw_create=False, recovery_epoch=None, recovery_refs=(),
                image_quote=None, waiting_question=None):
        if message.is_self or self.stopped.is_set() or (cold is not None and cold.active(message)):
            return
        try:
            snapshot = ctx.members.conversation_snapshot(message)
        except SnapshotExpired:
            return
        personality = ctx.personality(message)

        job = None
        turns = getattr(ctx.members,"turns",None)
        epoch = getattr(turns,"recovery_epoch",None)
        accepted_epoch = (recovery_epoch if recovery_epoch is not None else
                          prior.question.epoch if prior and prior.question else epoch(message.chat_id)) if callable(epoch) else None
        current = getattr(turns,"recovery_current",None)
        refs = set(filter(None,(native_key(message.data.get("native_message_id")),
                                native_key((message.data.get("quote") or {}).get("svrid")),
                                prior.question.native_number if prior and prior.question else "", *recovery_refs)))

        @contextmanager
        def guard():
            with ctx.response_guard(snapshot, personality):
                if (self.stopped.is_set() or (cold is not None and cold.active(message)) or
                    (callable(current) and not current(message.chat_id,accepted_epoch,refs,
                                                        strict=bool(job and job.read_recovered),
                                                        incomplete=bool(job and job.references)))):
                    raise SnapshotExpired("生图回复已取消")
                with self._lock:
                    if job is not None and self._jobs.get(job.key[:3]) is not job:
                        raise SnapshotExpired("新要求已替代旧生图任务")
                    yield

        def inform(facts):
            self._status.submit(message, ctx, facts, personality=personality, guard=guard, at=False)

        member = turn_key(message)
        with self._lock:
            if waiting_question is None:
                self._format_questions.pop(member, None)
        if mode == "clarify":
            @contextmanager
            def ask_guard():
                with guard():
                    budget = CURRENT.get()
                    if budget is None:
                        yield
                    else:
                        with budget.delivery():
                            yield
            text = self._status.compose(message, ctx, {"待确认": "用一句问句请对方从图片、文字两种形式里选一种，带上两个选项"},
                                        personality=personality, guard=guard, choices=("图", "文字"))
            result = ctx.reply_at(message, text, delivery_guard=ask_guard) if text else None
            if result or isinstance(result, PendingText):
                with self._lock:
                    self._format_questions[member] = (message, prompt, guard, ImageQuestion(text, result, accepted_epoch or 0))
                    if len(self._format_questions) > 64:
                        self._format_questions.popitem(last=False)
            return
        if not 1 <= len(prompt.strip()) <= 2000:
            inform({"用法": "/生图 描述，描述须为 1–2000 字；引用一张图可以改图"})
            return
        if "group.image.send" not in ctx.capabilities:
            inform({"原因": "当前微信连接不支持发图，本次未受理"})
            return
        current_image = None
        if image_quote is not None:
            source_quote = message.data.get("quote") or {}
            current_image = RECENT_IMAGES.resolve_quote(ctx.members, message.chat_id, source_quote, snapshot.anchor_time,
                                                        message.received_at)
            if not (current_image.native_id == image_quote.native_id and
                    (image_quote.generation < 0 or current_image.generation == image_quote.generation)):
                inform({"引用素材": current_image.fact if not current_image.bindable else "本次引用图已发生变化，未开始编辑"})
                return
            if portrait_answer is not None:
                if current_image.status != READY:
                    inform({"引用素材": current_image.fact})
                    return
                portrait_answer = (portrait_answer[0], current_image.record)
        quote = (prior.message if portrait_answer is not None else message).data.get("quote") or {}
        if prior and prior.required_references == 2 and prior.stage == "needs_input" and quote.get("ref_type") != "3":
            original_quote = prior.message.data.get("quote") or {}
            if original_quote.get("ref_type") == "3":
                quote = original_quote
        quoted = quote.get("ref_type") == "3"
        # 换单已确认新图仅需文字。取消旧单的原话交给画图模型，不再据此取旧图。
        reference_text = "" if mode == "replace" else prompt
        text = supplement or reference_text
        edit = mode == "edit" or bool((prior is None or quoted) and EDIT_HINT.search(text))
        mentioned_another = quoted and RECENT_REFERENCE.search(text)
        if current_image is not None and current_image.record and current_image.record.sender == message.sender_id:
            mentioned_another = mentioned_another and ADDITIONAL_REFERENCE.search(text)
        paired = bool(PAIR_HINT.search(text) or (FIRST_IMAGE.search(text) and SECOND_IMAGE.search(text))
                      or mentioned_another)
        previous_image = not paired and uses_previous_picture(reference_text)
        required_references = max(2 if paired else int(quoted or edit or previous_image),
                                  prior.required_references if prior else 0)
        references = prior.references if prior else ()
        recent_pictures = prior.recent_pictures if prior else ()
        receive_images = mode != "replace" and "group.image.receive" in ctx.capabilities
        if receive_images and (not prior or supplement):
            recent_pictures = RECENT_IMAGES.preceding(message.chat_id, before=message.received_at, within=120)
        missing_reference = prior.missing_reference if prior else False
        if quoted and "group.image.receive" not in ctx.capabilities:
            inform({"原因": "当前连接收不到引用的群图", "可用操作": "可使用本群档案照或文字描述"})
            return
        if (portrait_answer is None and receive_images
                and (prior is None or quoted or (required_references == 2 and prior.stage == "needs_input"))):
            candidates = RECENT_IMAGES.recent(message.chat_id, message.sender_id, before=message.received_at,
                                               within=120) if required_references == 2 or not quoted else ()
            if quoted:
                if current_image is not None:
                    primary = current_image.record if current_image.bindable else None
                else:
                    RECENT_IMAGES.restore_sent(ctx.members, message.chat_id, quote=quote, source_id=ctx.members.message_id(message))
                    primary = RECENT_IMAGES.quoted(message.chat_id, svrid=quote.get("svrid") or "",
                                                   md5=quote.get("image_md5") or "", members=ctx.members)
                missing_reference = primary is None
                references = (primary,) if primary else ()
                supplementing = (image_quote is not None and prior and prior.references and not prior.missing_reference
                                and prior.required_references > len(prior.references))
                if primary and supplementing:
                    # A second supplied image fills the open slot; the already-confirmed base stays first.
                    references = (*prior.references, *(item for item in references
                                   if item.native_message_id != prior.references[0].native_message_id))
                elif primary and required_references == 2:
                    references += tuple(record for record in candidates if record.key != primary.key)[-1:]
            elif previous_image:
                references = recent_pictures[-1:]
            else:
                references = candidates[-2:]
        bind_delivered = (edit_job is not None and edit_job.stage == "complete" and not quoted and not paired)
        if bind_delivered:
            # 当前图和它之后出现的群图均可能被指代。只有一个目标时才固定底图。
            later = RECENT_IMAGES.preceding(message.chat_id, before=message.received_at,
                                            within=message.received_at - edit_job.delivered_at)
            unique = (Path(edit_job.delivered_path).is_file()
                      and all(record.path == edit_job.delivered_path for record in later))
            references = (ImageRecord(message.chat_id, ctx.members.account, edit_job.filename, READY,
                                      edit_job.delivered_at, path=edit_job.delivered_path, outgoing=True),) if unique else ()
            recent_pictures = references
            previous_image, missing_reference = True, not unique
        updates = tuple(prior.question.supplements.values()) if portrait_answer is not None else ()
        if supplement:
            updates = (*updates, supplement)
        revisions = (*prior.revisions, *updates) if prior else updates
        key = (*member, prompt.strip(), quoted, tuple(record.key for record in references), revisions)

        with self._lock:
            if waiting_question is not None and not (
                    self._jobs.get(member) is prior and prior.question is waiting_question
                    and prior.stage == "needs_input" and not prior.cancelled.is_set()
                    and time.monotonic() < prior.clarification_until):
                return
            # 同一微信事件可能再次派发。成员自己再发一遍会有新的消息编号。
            event = (*member, message.data.get("native_message_id") or message.sequence
                     or message.dispatch_sequence or message.received_at)
            if prior is None:
                if event in self._seen_requests:
                    return
                self._seen_requests[event] = None
                if len(self._seen_requests) > 128:
                    self._seen_requests.popitem(last=False)
            previous = self._pending.get(key)
            if key in self._pending and (previous is None or message.received_at <= previous):
                active = self._jobs.get(member)
                if (previous is None and active and active.key == key and not active.feedback_sent
                        and not active.repeat_notice_requested and prior is None):
                    active.repeat_notice_requested = True
                    stages = {"queued": "正在排队", "reference": "正在取参考图", "planning": "正在整理绘图要求",
                              "submitting": "正在提交绘图请求", "waiting": "正在等生成服务返回图片",
                              "sending": "正在向群里发图"}
                    self._notify(active, message, ctx, lambda: {"原图任务": stages[active.stage]},
                                 stages=tuple(stages), question=prompt, once=True)
                return
            if prior is not None and self._jobs.get(member) is not prior:
                return
            if prior is not None and not supplement and prior.stage not in ("queued", "reference", "planning", "needs_input"):
                return
            if member in self._members and prior is None:
                busy = "同一人已有图片任务在处理，新任务未受理"
            elif member not in self._members and len(self._members) >= 3:
                busy = "生图队列满，新任务未受理"
            else:
                busy = ""
                queued = bool(self._members - {member})
                self._members.add(member)
                self._pending[key] = None
                self._pending.move_to_end(key)
                replacement_role = prior.material_question if prior and prior.stage == "needs_input" and quoted else ""
                material_sources = prior.material_sources.copy() if replacement_role else {}
                base_reference = prior.base_reference if prior and (not quoted or replacement_role or portrait_answer) else ""
                portrait_answers = prior.portrait_answers.copy() if portrait_answer is not None else {}
                portrait_question = None
                if portrait_answer is not None:
                    name, record = portrait_answer
                    portrait_answers[name] = record
                    portrait_question = prior.portrait_question.with_revisions(updates)
                job = ImageJob(message, ctx, prompt.strip(), references, snapshot, guard, key, uuid4().hex,
                               time.monotonic() + TASK_SECONDS, personality,
                               revisions=revisions, source_id=prior.source_id if prior else snapshot.anchor_id,
                               previous_prompt=prior.previous_prompt if prior else previous_prompt,
                               missing_reference=missing_reference,
                               quoted_image=quoted or bool(prior and prior.quoted_image),
                               previous_image=previous_image, bind_delivered=bind_delivered,
                               recent_pictures=recent_pictures,
                               replacement_role=replacement_role,
                               portrait_question=portrait_question,
                               portrait_answers=portrait_answers,
                               material_sources=material_sources,
                               base_reference=base_reference,
                               required_references=required_references,
                               raw_create=bool(mode == "replace" or (raw_create and mode == "create" and prior is None)
                                               or (prior and prior.subject_question and supplement and not quoted)),
                               edit=edit or bool(prior and (prior.edit or (prior.plan and prior.plan.edit))))
                if prior is not None:
                    prior.cancelled.set()
                self._jobs[member] = job
                self._jobs.move_to_end(member)
                if len(self._jobs) > 64:
                    self._jobs.popitem(last=False)
        if busy:
            ctx.logger.info("生图未入队：消息=%s 原因=%s", snapshot.anchor_id, busy)
            inform({"未受理原因": busy})
            return
        ctx.logger.info("生图入队：消息=%s 原消息=%s task=%s mode=%s", snapshot.anchor_id, job.source_id, job.filename, mode)
        self._queue.put(job)
        if prior is None and not (current_image is not None and missing_reference):
            receipt_deadline = message.received_at + RECEIPT_SECONDS
            if queued:
                self._notify(job, message, ctx, {"生图受理": "已接单，前面还有生图任务"}, stages=("queued",),
                             receipt_deadline=receipt_deadline, once=True)
            else:
                def receipt():
                    return {"生图受理": "生图服务已接单，正在生成" if job.stage == "waiting" else "已收到本次绘图要求"}

                self._notify(job, message, ctx, receipt, stages=("queued", "reference", "planning", "submitting", "waiting"),
                             receipt_deadline=receipt_deadline, once=True)
        return True

    def _finish(self, job):
        with self._lock:
            if self._jobs.get(job.key[:3]) is job:
                self._members.discard(job.key[:3])
            self._pending[job.key] = time.monotonic()
            # 活跃任务最多三个；只淘汰已经结束的旧记录。
            for key in list(self._pending):
                if len(self._pending) <= 128:
                    break
                if self._pending[key] is not None:
                    del self._pending[key]

    def _run(self):
        while (job := self._queue.get()) is not None:
            try:
                self._generate(job)
            except SnapshotExpired:
                job.ctx.logger.info("生图任务已取消：task=%s stage=%s", job.filename, job.stage)
                job.stage = "cancelled"
            except (MagpieToolsError, OSError, ValueError, TimeoutError, RuntimeError) as error:
                job.ctx.logger.warning("生图失败：task=%s stage=%s remote=%s error=%s",
                                       job.filename, job.stage, job.task_id, type(error).__name__)
                if job.stage == "sending":
                    job.failure = "图片已生成；提交结果未确认，已停止补发"
                elif isinstance(error, MagpieImageRejectedError):
                    job.failure = "生图服务的安全审核拒绝该请求，未生成图片；如再发需调整图片内容"
                elif isinstance(error, MagpieImageInterruptedError):
                    job.failure = "生图服务的响应中断，未拿到图片，可以重新发起生图"
                elif isinstance(error, LLMContentBlocked):
                    job.failure = "生图前的需求整理被模型安全审核拦截，未提交图片生成"
                elif job.stage == "planning":
                    job.failure = "这次未能整理好绘图要求，未提交图片生成；可以重新发起生图"
                elif isinstance(error, TimeoutError):
                    job.failure = "等待生图超时，已停止等待；远端结果未知" if job.task_id else "等待超时，未取到图片"
                elif job.stage == "reference":
                    job.failure = "参考图下载未完成；可重发原图后引用"
                else:
                    job.failure = "生图服务出错，未取到图片"
                job.stage = ("delivery_unknown" if job.stage == "sending" else
                             "expired" if isinstance(error, TimeoutError) else "failed")
                unavailable = (TimeoutError, LLMConnectionError, MagpieToolsUnavailableError)
                if not isinstance(error, unavailable) and not isinstance(error.__cause__, unavailable):
                    self._notify(job, job.message, job.ctx, {"结果": job.failure}, stages=(job.stage,))
            finally:
                self._finish(job)

    def _generate(self, job):
        with job.guard():
            pass
        if job.plan is None:
            ready_references = []
            if job.references:
                job.stage = "reference"
                download_deadline = time.monotonic() + 6
                for index, image in enumerate(job.references):
                    wait = max(0, download_deadline - time.monotonic()) if job.required_references else 0
                    record = RECENT_IMAGES.wait(image, wait, stopped=job.cancelled)
                    if record.status == READY and record.path and Path(record.path).is_file():
                        ready_references.append(record)
                    elif index == 0 and (job.message.data.get("quote") or {}).get("ref_type") == "3":
                        job.missing_reference = True
                job.references = tuple(ready_references)
            references = tuple(record.path for record in ready_references)
            job.stage = "planning"
            quote = job.message.data.get("quote") or {}
            profiles = ImageProfiles(job.ctx, job.snapshot, "\n".join((job.prompt, *job.revisions)),
                                     quote=(quote.get("text") or "")[:1000])
            options = {"missing_reference": job.missing_reference, "required_references": job.required_references,
                       "edit": job.edit}
            sources = image_sources(job, profiles, references)
            request = "\n".join(filter(None, (job.previous_prompt, job.prompt, *job.revisions)))
            photo_topic = PHOTO_TOPIC.search(request)
            recover_sources = bool(profiles.portraits.people or photo_topic) and (not job.missing_reference or bool(job.revisions))
            now = time.monotonic()
            budget = ReplyBudget(now, min(PLAN_SECONDS, job.deadline - now))
            budget.llm_limit += int(recover_sources)
            token = CURRENT.set(budget)
            try:
                prepare_until = budget.deadline - (SOURCE_SECONDS if recover_sources else 0)
                with budget.work("整理绘图要求", prepare_until):
                    job.plan, question = _within(lambda: prepare_image(
                        job.ctx, job.message, job.snapshot, sources, references, job.guard, profiles, job=job, **options),
                        budget.remaining(PLAN_SECONDS, until=prepare_until), job.cancelled)
            except (LLMConnectionError, LLMFormatError, TimeoutError) as error:
                if job.material_sources or job.raw_create:
                    raise
                job.ctx.logger.info("生图整理回退：task=%s error=%s", job.filename, type(error).__name__)
                selection = {}
                if recover_sources:
                    try:
                        selection = _within(lambda: select_image_sources(job.ctx.llm, sources),
                                            budget.remaining(SOURCE_SECONDS), job.cancelled)
                    except (LLMConnectionError, LLMFormatError, TimeoutError) as source_error:
                        job.ctx.logger.info("生图选材未完成：task=%s error=%s", job.filename, type(source_error).__name__)
                        if job.previous_image and profiles.mentioned:
                            raise RuntimeError("指定群图的人物用途尚未核实") from source_error
                        names, clarification = profiles.portraits.fallback_names(request)
                        if not job.quoted_image and job.required_references < 2:
                            if names:
                                count = max(job.required_references, int(bool(CHAT_PHOTO_SOURCE.search(request))))
                                selection = {"档案照片": names, "群聊参考图数": count}
                            elif clarification:
                                selection = {"澄清问题": clarification}
                            elif photo_topic and (profiles.portraits.people or re.search(r"档案|库|相册", request)):
                                raise RuntimeError("无法确认本次素材来源") from source_error
                job.plan, question = fallback_image(sources, references, profiles, selection, **options)
            finally:
                CURRENT.reset(token)
            with job.guard():
                pass
            base = job.base_reference or (references[0] if job.bind_delivered and references else "")
            if base and job.plan:
                paths = (base, *(path for path in job.plan.references if path != base))
                if len(paths) > MAX_REFERENCES:
                    question = f"底图和参考图超过 {MAX_REFERENCES} 张，请减少素材。"
                else:
                    job.plan = replace(job.plan, references=paths, edit=True)
            if question:
                if isinstance(question, MissingPortrait) and (
                        job.missing_reference or job.required_references > len(question.plan.references)):
                    question = "画图仍缺指定的参考图；需要先补齐原图，不可承诺只选人物长相就会开画"
                job.stage = "needs_input"
                job.subject_question = isinstance(question, SubjectQuestion)
                if job.subject_question:
                    question = question.fact
                job.portrait_question = question if isinstance(question, MissingPortrait) else None
                job.clarification_until = time.monotonic() + TASK_SECONDS
                choice = None
                if job.portrait_question:
                    choice = ImageChoice(question.name, "group.image.receive" in job.ctx.capabilities)
                    facts = choice.facts()
                    job.failure = facts["待确认"]
                else:
                    job.failure = question
                    facts = {"待确认": question}
                    if job.subject_question:
                        facts["确认类型"] = "画面主体"
                text = self._status.compose(job.message, job.ctx, facts,
                                            personality=job.personality, guard=job.guard)
                epoch = job.ctx.members.turns.recovery_epoch(job.message.chat_id)
                result = job.ctx.reply_at(job.message, text, delivery_guard=job.guard) if text else None
                if result or isinstance(result, PendingText):
                    job.question = ImageQuestion(text, result, epoch, choice=choice)
                    if choice:
                        job.ctx.logger.info("生图追问选项：task=%s 已提交=%s 可选=%s", job.filename,
                                            bool(result), ",".join(choice.offered))
                if not result:
                    reason = ("未取得合格问句" if not text else
                              "等待发送回执" if isinstance(result, PendingText) else "发送未确认")
                    job.ctx.logger.info("生图追问未确认发出：消息=%s 原因=%s", job.source_id, reason)
                return
            job.ctx.logger.info("生图要求已整理：task=%s references=%d", job.filename, len(job.plan.references))
        job.stage = "submitting"
        read_retries = 1
        while True:
            with job.guard():
                pass
            started = time.monotonic()
            remaining = job.deadline - started
            if remaining <= 0:
                raise TimeoutError("生图任务等待超时")
            timeout = min(REQUEST_SECONDS, remaining)
            # A lost submit result does NOT authorize creating/costing a second image.
            # Only a read of a confirmed existing job can be tried again.
            remote = job.task_id
            try:
                result = _within(lambda: self._client.result(remote, filename=job.filename, timeout=timeout)
                                 if remote else self._client.submit(job.plan.instruction, filename=job.filename,
                                                                    references=job.plan.references, timeout=timeout),
                                 timeout, job.cancelled)
            except (TimeoutError, MagpieToolsUnavailableError):
                if not remote or not read_retries:
                    raise
                read_retries -= 1
                job.read_recovered = True
                job.cancelled.wait(min(0.3, max(0, job.deadline - time.monotonic())))
                with job.guard():
                    pass
                continue
            if remote and getattr(result,"task_id","") and result.task_id != remote:
                raise ValueError("原生图任务的查询编号发生变化")
            if result.path is not None:
                break
            job.task_id = result.task_id
            job.stage = "waiting"
            job.ctx.logger.info("生图等待：task=%s remote=%s", job.filename, job.task_id)
            self.stopped.wait(max(0, 1 - (time.monotonic() - started)))
        with job.guard():
            pass
        job.stage = "sending"
        from wxbot_framework.messaging.message import IdentifiedSubmission
        submission = job.ctx.reply_image(job.message, str(result.path), delivery_guard=job.guard,
                                         source_id=job.source_id, revision=len(job.revisions))
        if not submission:
            raise RuntimeError("图片未提交")
        with self._lock:
            job.delivered_path = str(Path(result.path).resolve())
            job.delivered_at = time.monotonic()
            job.stage = "submitted"
            if isinstance(submission, IdentifiedSubmission) and submission.kind == "image":
                job.submitted_number = submission.native_message_id
        self._sync_observed(job)
        job.ctx.logger.info("生图已提交发送，群内出现尚未确认：消息=%s task=%s remote=%s", job.source_id, job.filename, job.task_id)
