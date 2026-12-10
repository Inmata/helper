"""短时接话：已入库的消息、还没发出的回复、刚成功发出的上一轮。"""
from collections import deque
from dataclasses import dataclass, field, replace
import re
from threading import Condition
from time import monotonic

from ..commands import is_control
from ..integrations.jev import JevError
from ..messaging.mentions import strip_at_labels
from ..timeutil import parse_utc

COLLECT_SECONDS = 5
FOLLOW_SECONDS = 30
FOLLOW_LIMIT = 2
CLARIFICATION_SECONDS = 90
OBSERVED_MESSAGES = 128
_QUESTION = re.compile(r"[?？]|你(?:问|指|说)的是|哪个|哪(?:一)?[场款天年]")
_REFERS_BACK = re.compile(r"不是|刚才|你(?:说|讲)|我说的是|到底|不对吧|(?:^|[，。])那|这(?:个|事|说法)|他们")
_REFERENCE_FILLER = re.compile(
    r"接着|刚才|刚刚|之前|还是|前面|可以|那个|这个|告诉我|请问|我想问|我想知道|"
    r"你说的|你给我|回复|重复|一次|一下|最后|问题|什么|怎么|为什么|解释"
)
_SELF_REFERENCE = re.compile(r"你|刚才|刚刚|之前|上次|前面|前几天|以前|不对|说错|搞错|念|朗读|语音|重说|记错|谁(?:说|讲)的|我(?:哪|啥|什么)时候")
PHOTO_TOPIC = re.compile(r"照|相册|相片|档案|图库|图片库|素材|合影|入镜|出镜|人像|头像")

CORRECTION_INTENT = {
    "instructions": "当前发言是否在核对或纠正群聊里某句话是谁说的，或质疑机器人先前的说法或实际动作？考虑引用和最近一轮。",
    "true": "说机器人以前讲过某句话、指出它答错或改口，追问它为何那样回答，"
            "或者质疑它刚发的语音其实是念的。‘你之前说结婚就选小林’即使没有问号，仍然在核对旧话。"
            "引用机器人称某分数是高手，反问‘前十万也叫高手？’也算。质疑‘我啥时候说过这个’也算。",
    "false": "普通新问题、群友纠正自己的错字、单纯补充新条件、评价其他人、普通的新请求。",
}
PHOTO_INVENTORY = {
    "instructions": "这句话需要机器人说明自己在本群实际有哪些人物照片，或能用这些素材做什么吗？结合引用和上一轮判断。",
    "true": "问照片库有没有某人、有几位、谁可以入镜、能否用现有照片画合照，或质疑机器人为什么声称没照片。",
    "false": "普通人物档案查询、讨论别人拍的照片、评价图片，或直接要求现在画一张图。",
}


def turn_intents(jev, question, *, quote=None, previous=None):
    if jev is None or not question:
        return set()
    checks = {}
    if quote or previous or _SELF_REFERENCE.search(question):
        checks["correction"] = CORRECTION_INTENT
    if PHOTO_TOPIC.search(question + (previous.text if previous else "") + ((quote or {}).get("text") or "")):
        checks["photo_inventory"] = PHOTO_INVENTORY
    if not checks:
        return set()
    state = {"当前发言": question, "引用": quote, "机器人上一轮答复": previous.text if previous else ""}
    try:
        scores = jev.noul(state, list(checks.values()), timeout=2)
        return {key for key, score in zip(checks, scores, strict=True) if score >= 0.7}
    except (JevError, OSError, ValueError):
        return set()


def turn_key(message):
    return message.session_id, message.chat_id, message.sender_id


def likely_incomplete(question):
    # 短闲聊和问清楚了的内容直接答；只有像在铺素材的长句才问模型要不要等。
    return len(question) >= 20 and not any(word in question for word in (
        "?", "？", "吗", "咋", "怎么", "如何", "为什么", "哪个", "多少", "是不是",
        "帮我", "请", "说一下", "说一句", "说一遍", "用语音", "语音说", "念", "回复", "搜一下", "查一下"))


def judge_turn(jev, intent, question, *, previous="", new=""):
    criteria = {
        "collect": ("这条艾特只是贴素材、列对象、或话没说完，等同一人补问题才知道要答什么。",
                    "这已经是可直接回应的问句、请求或自然闲聊，包括能直接接的一句观点。"),
        "merge": ("新消息在补完刚刚的请求、添加或改正会影响答复的条件；应把两条合成一次答复。",
                  "只是感叹、催促、重复同一句、在和其他人说话，或提出独立的新问题。"),
        "resume": ("发言者在对其他群友说话后，明确回到给机器人的原问题，并在补充或纠正它。",
                   "仍在接对另一位群友说的话、列同类名字、另起话题，或看不出在回到原问题。"),
        "follow": ("同一人明确在对机器人追问上一轮，指向机器人的答复或同一件事里的未解问题。",
                   "纯感叹或评价、和其他人说话、另起话题，或不清楚是不是在问机器人。"),
        "status": ("发言正在询问机器人上一轮为什么没有正常回答、是否被拦截或处理结果如何。"
                   "紧接着问‘为什么会这样’也算。",
                   "纠正或质疑机器人已经发出的某句话、另起话题、询问原问题的具体内容、询问生图任务、要求重试、调侃或与别人说话。"
                   "催一句又接着问名称、事实或做法时，回答新的具体问题。"),
        "clarify": ("新话正好补齐机器人刚问的条件，例如地区、年份、型号、哪场比赛。允许另一位群友补充。",
                    "是道谢、单独的新问题、在和别人说话，或没有补充这轮缺的条件。"),
        "refer": ("新话确实在追问或纠正机器人刚才对原问题的答复。",
                  "只是用了相似的字眼，但在谈另一件事、跟别人说话，或只是道谢和感叹。"),
        "hook": ("这些原话在同一个尚未结束的话题里构成重复的梗，新话再次指向这个梗，有合适的接法。",
                 "只是词语巧合、例行重复、换了话题、严肃沟通，或接梗会打断别人。"),
    }
    yes, no = criteria[intent]
    try:
        context_key = {"hook": "最近群聊", "resume": "同一人刚对其他群友说"}.get(intent, "机器人刚才的答复")
        p, = jev.noul({"前一句或锚点": question, context_key: previous, "新的发言": new},
                      [{"instructions": "依据消息含义和说话对象判断，拿不准判否。", "true": yes, "false": no}],
                      timeout=2)
    except (JevError, OSError, ValueError):
        return False
    return p >= 0.70


@dataclass(frozen=True)
class TurnFocus:
    question: str
    anchor: str = ""
    reference: str = ""
    clarifying: bool = False

    def context(self, previous_search=""):
        return "\n".join(text for text in (
            f"所接的原问题：{self.anchor}" if self.anchor else "",
            f"引用或前一轮答复（待核对）：{self.reference}" if self.reference else "",
            f"此前的搜索对象（仅在相关时参考）：{previous_search[:220]}" if previous_search else "",
        ) if text)


def recent_exchange(history, now, *, verified_only=False):
    """找最近一次回复和它前面的原话，允许其后夹着几句其他群聊。"""
    rows = history[-8:]
    bot = lambda row: row.get("bot_generated") or (not verified_only and row.get("is_self"))
    for i in range(len(rows) - 1, 0, -1):
        if not bot(rows[i]):
            continue
        if not 0 <= (now - parse_utc(rows[i]["received_at"])).total_seconds() <= CLARIFICATION_SECONDS:
            break
        end = i + 1
        while i > 0 and bot(rows[i - 1]):
            i -= 1
        if i == 0:
            break
        reply = " ".join(strip_at_labels(row["text"]).strip() for row in rows[i:end])[:220]
        return strip_at_labels(rows[i - 1]["text"]).strip()[:180], reply
    return "", ""


def exchange_intent(question, reply):
    if 0 < len(question) <= 24 and _QUESTION.search(reply):
        return "clarify"
    if _REFERS_BACK.search(question):
        return "refer"
    return ""


def same_topic_reference(question, previous_question, reply):
    """明确回指仍须带上一题的题面锚点，避免把“刚才”本身当成同题。"""
    if exchange_intent(question, reply) != "refer":
        return False
    previous_subject = _REFERENCE_FILLER.sub(" ", previous_question)
    subject = _REFERENCE_FILLER.sub(" ", question)
    return any(chunk[i:i + 5] in previous_subject for chunk in re.findall(r"[\w]+", subject)
               for i in range(len(chunk) - 4))


@dataclass
class Turn:
    message: object
    question: str
    depth: int
    cursor: int
    sent: list = field(default_factory=list)
    replanned: bool = False
    other_recipient: str = ""
    anchor_native_id: str = ""
    research_scope: dict | None = None
    pending_additions: deque = field(default_factory=lambda: deque(maxlen=OBSERVED_MESSAGES), repr=False)
    previous_dialogue: object = field(default=None, repr=False)
    dialogue_invalidated: bool = False


@dataclass(frozen=True)
class LastReply:
    question: str
    text: str
    sent_at: float
    depth: int
    voice_action: str = ""
    request_at: float = 0
    other_recipient: str = ""

    research_scope: dict | None = None
    quote: dict | None = None
    quote_generation: int | None = None
    dialogue: object = field(default=None, repr=False)


class ConversationTurns:
    def __init__(self):
        self._condition = Condition()
        self._seen = deque(maxlen=OBSERVED_MESSAGES)
        self._claimed = deque(maxlen=128)
        self._merged = deque(maxlen=128)
        self._active = {}
        self._replied = {}
        self._recovery_epochs = {}

    def observe(self, message):
        if (not message.dispatch_sequence or not message.data.get("dispatch_to_plugins", True)
                or is_control(message.text)):
            return
        with self._condition:
            self._seen.append(message)
            turn = self._active.get(turn_key(message))
            if turn is not None and message.dispatch_sequence > turn.cursor:
                turn.pending_additions.append(message)
            self._condition.notify_all()

    def claim(self, message):
        with self._condition:
            self._claimed.append((message.dispatch_epoch, message.dispatch_sequence))

    def claimed(self, message):
        with self._condition:
            return (message.dispatch_epoch, message.dispatch_sequence) in self._claimed

    def merge(self, message):
        with self._condition:
            key = (message.dispatch_epoch, message.dispatch_sequence)
            self._merged.append(key)
            self._claimed.append(key)

    def merged(self, message):
        with self._condition:
            return (message.dispatch_epoch, message.dispatch_sequence) in self._merged

    def open(self, message, question, depth, *, previous=None):
        turn = Turn(message, question, depth, message.dispatch_sequence,
                    anchor_native_id=message.data.get("native_message_id", ""))
        with self._condition:
            # 活跃轮次单独保留补话，群内其他成员的消息不会挤掉它。
            turn.pending_additions.extend(self._after(turn))
            key = turn_key(message)
            reply = self._replied.get(key)
            if reply is not None and reply.dialogue is not None:
                if key not in self._active and reply is previous:
                    turn.previous_dialogue = reply.dialogue
                self._replied[key] = replace(reply, dialogue=None)
            self._active[key] = turn
        return turn

    def active(self, message):
        with self._condition:
            turn = self._active.get(turn_key(message))
            return turn if turn is not None and not turn.sent else None

    def _after(self, turn):
        return (m for m in self._seen if m.dispatch_sequence > turn.cursor and turn_key(m) == turn_key(turn.message))

    def has_addition(self, turn):
        with self._condition:
            if turn.sent:
                return False
            if self._active.get(turn_key(turn.message)) is turn:
                return bool(turn.pending_additions)
            # 到期草稿可能在轮次关闭后仍等待发送守卫。
            return bool(turn.pending_additions) or next(self._after(turn), None) is not None

    def additions(self, turn, *, deadline=None):
        """只返回同一发言者这轮尚未看的消息；等待期间收到第一条就唤醒。"""
        with self._condition:
            while self._active.get(turn_key(turn.message)) is turn:
                if turn.pending_additions:
                    pending = list(turn.pending_additions)
                    turn.pending_additions.clear()
                    turn.cursor = pending[-1].dispatch_sequence
                    return pending
                left = deadline - monotonic() if deadline is not None else 0
                if left <= 0:
                    return ()
                self._condition.wait(left)
            return ()

    def sent(self, turn, text, *, voice_action="", allow_closed=False):
        with self._condition:
            key = turn_key(turn.message)
            active = self._active.get(key)
            if active is not turn and not (allow_closed and active is None):
                return
            previous = self._replied.get(key)
            if allow_closed and previous is not None and previous.request_at > turn.message.received_at:
                return
            if text:
                turn.sent.append(text)
            now = monotonic()
            self._replied = {k: value for k, value in self._replied.items()
                             if now - value.sent_at <= FOLLOW_SECONDS}
            self._replied[key] = LastReply(turn.question, "\n".join(turn.sent), now, turn.depth, voice_action,
                                           turn.message.received_at, turn.other_recipient, turn.research_scope)

    def complete_quote(self, turn, quote, generation):
        """只有这一轮正文全部提交后，引用原文才可用于下一轮。"""
        with self._condition:
            key = turn_key(turn.message)
            reply = self._replied.get(key)
            if self._active.get(key) is turn and reply and reply.request_at == turn.message.received_at:
                self._replied[key] = replace(reply, quote=dict(quote), quote_generation=generation)

    def complete_dialogue(self, turn, dialogue):
        with self._condition:
            key = turn_key(turn.message)
            reply = self._replied.get(key)
            if (not turn.dialogue_invalidated and self._active.get(key) is turn and reply
                    and reply.request_at == turn.message.received_at):
                self._replied[key] = replace(reply, dialogue=dialogue)

    def dialogue_for(self, turn):
        with self._condition:
            if self._active.get(turn_key(turn.message)) is turn:
                return turn.previous_dialogue

    def recovery_epoch(self, room):
        with self._condition:
            events = self._recovery_epochs.get(room)
            return events[-1][0] if events else 0

    def recovery_current(self, room, since, numbers, *, strict, incomplete=False):
        with self._condition:
            events = self._recovery_epochs.get(room, ())
            if events and since < events[0][0]-1 and strict:
                return False
            return not any(seq > since and
                           (number in numbers or strict and (incomplete or not number or not numbers))
                           for seq, number in events)

    def invalidate_dialogues(self, room, *, revoked_number=""):
        from .outbound import native_key
        with self._condition:
            events = self._recovery_epochs.setdefault(room, deque(maxlen=64))
            events.append((events[-1][0]+1 if events else 1, native_key(revoked_number)))
            for key, turn in self._active.items():
                if key[1] == room:
                    turn.previous_dialogue = None
                    turn.dialogue_invalidated = True
            for key, reply in self._replied.items():
                if key[1] == room and reply.dialogue is not None:
                    self._replied[key] = replace(reply, dialogue=None)

    def continuation(self, message):
        with self._condition:
            previous = self._replied.get(turn_key(message))
            if (previous is not None and previous.depth < FOLLOW_LIMIT
                    and 0 <= message.received_at - previous.sent_at <= FOLLOW_SECONDS):
                return previous

    def close(self, turn):
        with self._condition:
            key = turn_key(turn.message)
            if self._active.get(key) is turn:
                self._active.pop(key)

    def clear(self, room):
        with self._condition:
            self._active = {k: v for k, v in self._active.items() if k[1] != room}
            self._replied = {k: v for k, v in self._replied.items() if k[1] != room}
            self._condition.notify_all()
