"""在当前发言者的对话里选择本轮应交付的形式；只用 Jev 判断，拿不准的出图请求交 Jev 生图复核。"""
import threading
import time
from collections import OrderedDict
from datetime import timedelta
from dataclasses import replace

from .song_request import follow_song

from wxbot_framework.conversation.dialogue import resolve_reply_quote
from wxbot_framework.commands import command_text
from wxbot_framework.conversation.mention_tools import _within
from wxbot_framework.conversation.tool_router import ActionDecision, JevToolRouter
from wxbot_framework.integrations.jev import JevError
from wxbot_framework.timeutil import parse_utc

from .image_plan import recent_image_commands
from .image_reply import EDIT_HINT
from wxbot_framework.conversation.turns import turn_key
from wxbot_framework.integrations.reply_budget import CURRENT, ReplyBudget


FORMAT_SECONDS = 6  # Jev 动作判断最多 3 秒，生图复核最多 2 秒

IMAGE_REVIEW_INSTRUCTIONS = "判断当前发言有没有委托机器人现在绘制或修改一张图片。明确引用只用于解释指代，引用里的旧要求不算本轮委托。"
IMAGE_REVIEW_CRITERIA = {
    "image": "当前发言明确要求出图或修改画面。例如做个四格漫画、照引用图再画一张后续图。已确认刚发成品时，背景换蓝等简短改画面指令也是委托。",
    "clarify": "当前发言确实委托机器人制作内容，但仍分不清成品要图片还是文字，例如只说生成并给出内容。",
    "text": "评论画面或战况、指出一个人物或题材、接梗、呼叫机器人、索要教程或提示词、问进度，或缺少本轮委托依据。",
}


def _review_image_intent(judge, text, quote, *, just_delivered, stopped):
    if judge is None:
        return "text", {}, "not-configured"
    state = {"当前发言": text, "明确引用": quote}
    if just_delivered:
        state["已确认刚发成品"] = True
    try:
        scores = _within(lambda: judge.choice(state, IMAGE_REVIEW_INSTRUCTIONS, IMAGE_REVIEW_CRITERIA, timeout=2),
                         2, stopped)
    except (JevError, TimeoutError, ValueError) as exc:
        return "text", {}, type(exc).__name__
    if scores["image"] >= 0.7:
        return "image", scores, ""
    return ("clarify" if scores["clarify"] >= 0.8 else "text"), scores, ""


def choose_format(ctx, message, snapshot, text, previous_prompt, stopped, *, just_delivered=False):
    quote = message.data.get("quote") or {}
    cutoff = ctx.members.now() - timedelta(minutes=30)
    own_ids = {r["id"] for r in snapshot.messages if parse_utc(r["received_at"]) >= cutoff}
    recent = [{"作者": "机器人" if r["bot_generated"] else "请求人", "内容": r["text"][:240]}
              for r in snapshot.history if r["id"] in own_ids or r.get("reply_to") in own_ids]
    context = {"可用操作": "可从正式曲库点歌，用微信语音唱，也可查看歌单。可用文字或本群现有的档案照创作新图，可按人物选择或全员合影；仅询问名单与能力时回复文字。",
               "引用": {"作者": quote.get("name"), "正文": (quote.get("text") or "")[:1000],
                      "是图片": quote.get("ref_type") == "3"}, "与请求人的近期往来": recent[-4:]}
    if quote.get("ref_type") == "34":
        resolved, _ = resolve_reply_quote(quote, lambda mid: ctx.members.context_text(message.chat_id, mid))
        context["引用"]["正文"] = resolved["text"] if resolved else ""
    previous = ctx.members.turns.continuation(message)
    last_song = previous.text if previous and previous.voice_action == "点歌" and not previous.other_recipient else ""
    if last_song.startswith("唱了"):
        context["最近给请求人唱的歌"] = last_song
    follow = follow_song(text, context["引用"]["正文"] if quote else last_song)
    if follow:
        return follow, "切换点歌版本", ""
    if just_delivered:
        context["最近绘图回执"] = "已向本群这位请求人发出成品。对这张图换背景、改颜色等属于 edit。"
    if not previous_prompt:
        commands = recent_image_commands(ctx.members, message, snapshot)
        if commands:
            parts = command_text(commands[-1]["text"]).split(maxsplit=1)
            previous_prompt = parts[1][:2000] if len(parts) == 2 else ""
    try:
        judge = ctx.jev
    except ValueError:
        judge = None
    try:
        decision = _within(lambda: JevToolRouter(judge).reply_action(
            text, context=context, previous_prompt=previous_prompt), 3, stopped)
    except TimeoutError:
        decision = ActionDecision("text", error="TimeoutError")
    ctx.logger.info("回复动作判断：消息=%s Jev=%s 异常=%s", snapshot.anchor_id,
                    decision.probability, decision.error or "-")
    origin, error = "Jev", decision.error
    if decision.review:
        mode, scores, error = _review_image_intent(judge, text, context["引用"],
                                                   just_delivered=just_delivered, stopped=stopped)
        if mode != "image":
            decision = ActionDecision(mode, probability=decision.probability)
        origin = "Jev＋生图复核"
        ctx.logger.info("生图委托复核：消息=%s 出图=%s 确认形式=%s 动作=%s 异常=%s", snapshot.anchor_id,
                        scores.get("image"), scores.get("clarify"), decision.mode, error or "-")
    if decision.mode in ("song", "song_any"):
        evidence = [text, context["引用"]["正文"], *(r["内容"] for r in recent[-4:])]
        if last_song.startswith("唱了"):
            evidence.append(last_song)
        decision = replace(decision, song_evidence=tuple(evidence))
    return decision, origin, error


class ReplyActions:
    def __init__(self):
        self._intent_lock = threading.Lock()
        self._intents = OrderedDict()

    @staticmethod
    def _identity(message):
        return ((message.dispatch_epoch, message.dispatch_sequence) if message.dispatch_sequence
                else (*turn_key(message), message.sequence, message.received_at))

    def intent(self, message, ctx, text, images, *, snapshot=None):
        if not text or len(text) > 2000:
            return None
        identity = self._identity(message)
        with self._intent_lock:
            if identity in self._intents:
                return self._intents[identity]
        snapshot = snapshot or ctx.members.conversation_snapshot(message)
        previous, just_delivered = images.routing_history(message)
        # 预判补话时可能身处上一轮预算；路由单独限时，正文仍有完整调用额度。
        outer = CURRENT.get()
        seconds = outer.remaining(FORMAT_SECONDS) if outer else FORMAT_SECONDS
        token = CURRENT.set(ReplyBudget(time.monotonic(), seconds))
        try:
            decision, origin, error = choose_format(ctx, message, snapshot, text, previous, images.stopped,
                                                    just_delivered=just_delivered)
            if (decision.mode == "create" and just_delivered and not message.data.get("quote")
                    and EDIT_HINT.match(text)):
                decision = replace(decision, mode="edit")
                origin += "＋刚发成品上的修改要求"
            intent = decision if decision.mode != "text" else None
            ctx.logger.info("群聊动作分流：消息=%s 来源=%s 动作=%s 异常=%s",
                            snapshot.anchor_id, origin, decision.mode, error or "-")
        finally:
            CURRENT.reset(token)
        if outer:
            outer.remaining(1)
        with self._intent_lock:
            self._intents[identity] = intent
            if len(self._intents) > 128:
                self._intents.popitem(last=False)
        return intent
