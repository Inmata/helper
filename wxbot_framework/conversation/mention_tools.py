"""艾特回复里的看图 / 联网：找图、Jev 判断、调用 Magpie，整理成给模型的结果。

只在真正艾特机器人的提问里使用；普通聊天、主动发言不走这里。

* 找图：引用了图片就按引用找（原消息编号优先，其次 md5）；没有引用时只认同一群、提问前 2 分钟内发的、
  还没被看过的唯一一张（看成功过的图不再算，引用仍可再看）：先找提问人自己发的，他一张都没发时
  再找别人发的（“他发张图是啥意思”）。多张时请对方引用；明确要求都看时按顺序处理这一批。
* 判断：提问里明确说看图 / 搜索，或引用了图片，就直接执行；没有引用任何消息时，只有艾特或很短、
  没有实质内容（如“现在呢”）、候选图又是提问人自己刚发的，也直接看图（隐式看图）；其余交给 Jev（``ToolTurn``），
  先判断看图，识图结果再参与搜索判断。Jev 不可用时含糊提问不调用工具。
* 重试：明确要求重试搜索时沿用同一发言者上次搜索词；没有可沿用的目标时请对方补充。
* 预算：普通看图最多一次，明确要求都看时最多三张；初次流程最多搜索一次；答案证据不足时可独立补查一次。
  Jev 判断和搜索受准备时限约束；决定看图后识图用调用方给的看图时限。单次识图最多等 15 秒，超时或服务连不上时
  剩余时间够就重试一次。同群图片有微信 MD5 时，追问可沿用识图结果。缺少 MD5 时按文件内容和问题复用。
  客户端的超时只约束单次 socket 操作，所以每次判断 / 调用都在单独线程里执行、最多等到
  剩余时间，迟到的结果丢弃。艾特没有正文时，提问人 90 秒内的上一条发言当作问题来判断。搜索失败和澄清状态交给聊天模型生成回复。回复里不带网址（见 ``strip_links``）。
"""
from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from ..messaging.mentions import strip_at_labels
from ..recent_images import FAILED, PENDING, READY, SKIPPED
from ..timeutil import parse_utc
from .members import SnapshotExpired
from .slow_replies import PUBLIC_WAIT
from .tool_router import MAX_QUESTION_CHARS, ToolTurn, read_options
from .turns import TurnFocus

VISION = "vision"
SEARCH = "search"
# 明确要求看图 / 联网的说法；只收不会出现在普通闲聊里的写法，“查一下”这类泛称交给 Jev。
VISION_HINTS = ("看图", "看看图", "看下图", "看一下图", "看看这张图", "识图", "识别图", "识别一下图", "图里", "图上",
                "图中", "这张图", "截图里", "照片里")
STICKER_HINTS = ("这个表情", "这张表情", "那个表情", "那张表情", "看看表情", "识别表情", "表情包什么意思",
                 "表情包啥意思")
SEARCH_HINTS = ("联网", "上网查", "网上查", "上网搜", "网上搜", "搜一下", "搜搜", "搜下", "帮我搜", "去搜",
                "百度一下", "谷歌一下")
IMAGE_WINDOW_SECONDS = 120
SEARCH_RETRY_SECONDS = 300
MAX_BATCH_IMAGES = 3
ALL_IMAGES = re.compile(r"(?:那就|那)?把?(?:这?(?:两|俩|三|几|\d+)张(?:图)?)?"
                         r"(?:都看|一起看|全看|全部看)(?:一下|一遍|看)?(?:吧|啊|吗|行吗|不行吗?)?[。！？!?~～]*")
_SEARCH_RETRY = re.compile(r"(?:^|[\s，,。；;！!])(?:那就|那|请|帮我)?"
                            r"(重试(?:搜索|联网|一下)?|联网重试|再搜(?:一次|一遍|一下)?|"
                            r"重新搜(?:索|一下|一次)?|再查一次|重新查(?:一下|一次))"
                            r"(?:吧|啊|呢|吗)?[。！？!?~～]*$")
_VAGUE_WEB_REQUEST = re.compile(r"(?:那(?:你|就)?|你|请|帮我)?\s*(?:联网(?:查询|搜索|查|搜)?|上网(?:查|搜))"
                                r"(?:一下)?\s*(?:(?:重新|再)?(?:讲讲|说说|讲一下|说一下)(?:背景|时间线)?)?[。！？!?]*")
_PUBLIC_FACT_CHALLENGE = re.compile(r"不是(?:同一个|一个)(?:游戏|作品|产品|版本|软件)|真(?:的)?有(?:这|啊|吗|吧)|"
                                    r"确定.{0,12}(?:没有|不存在|没出)|不是.{0,8}(?:发售|发布|推出).{0,5}(?:吗|吧|[?？])")
_PUBLIC_TOPIC_WORDS = ("游戏", "作品", "版本", "发售", "发布", "时间线", "官网", "Steam")
_PUBLIC_TITLE = re.compile(r"《([^《》\r\n]{2,48})》")
PREVIOUS_QUESTION_SECONDS = 90
IMPLICIT_QUESTION_CHARS = 4  # 艾特正文的字母和数字合计不超过这么多（标点、表情符号不计）当作没有实质问题
MENTION_MARK = chr(0x2005)  # 微信 @ 后面的分隔符：带它的上一条发言本身是一次艾特，已经回答过
PENDING_WAIT_SECONDS = 6
BUDGET_SECONDS = 60
MIN_CALL_SECONDS = 8  # 剩余时间不够一次工具调用时不再发起
JEV_MAX_SECONDS = 10  # 单次 Jev 判断的上限（实测 p50 约 0.3 秒）
MIN_JEV_SECONDS = 1
VISION_ATTEMPT_SECONDS = 15  # 单次识图最多等这么久（实测成功 p90 约 9.4 秒），留出重试一次的时间
VISION_CACHE_SIZE = 64
VISION_RESULT_CHARS = 800
SEARCH_RESULT_CHARS = 3000
SEARCH_VISION_CONTEXT_CHARS = 300

ASK_WHICH_IMAGE = "图片状态：当前发言者近期发了多张图片，尚未指定目标。请自然地询问要看哪张，可以让对方引用。"
ASK_WHICH_OTHER_IMAGE = "图片状态：其他群友近期发了多张图片，尚未指定目标。请自然地询问要看哪张，可以让对方引用。"
ASK_FOR_IMAGE = "图片状态：本轮没有匹配到图片。结合当前提问，请对方提供或引用目标图片，不猜图片内容。"
QUOTED_IMAGE_MISSING = "图片状态：引用的图片没有收录，原因未知。请对方重新发送目标图片，不猜原图内容或缺失原因。"
ASK_FOR_STICKER = "表情状态：没有匹配到这张表情。请对方引用或重新发送目标表情，不猜测内容。"
ASK_WHICH_STICKER = "表情状态：近期有多张表情，尚未指定目标。请自然地询问要看哪张，可以让对方引用。"
NO_IMAGE_SUPPORT = "图片状态：当前连接不支持收取图片。根据对方的问题自然说明这一限制，可请对方描述关键内容。"
TOO_MANY_IMAGES = "图片状态：本轮超过三张图片的处理容量。请对方分批提供或先选最重要的图片。"
ASK_SEARCH_TARGET = "搜索状态：没有保存这位发言者上次的搜索目标。请结合当前对话自然地问清这次要查什么。"
ASK_PUBLIC_SEARCH_TARGET = "搜索状态：当前请求没有明确的查询对象，近期对话也未定位到公开主题。请简短问清目标。"

_STATUS_NOTE = {FAILED: "图片没下载成功", SKIPPED: "图片没有下载", PENDING: "图片还在下载，没等到"}
_ERROR_NOTE = {"MagpieToolsUnavailableError": "工具服务连不上或超时", "MagpieToolsAuthError": "工具服务鉴权失败",
               "MagpieToolsNoText": "工具没有返回内容",
               "MagpieToolsFormatError": "工具返回的格式不对", "MagpieToolsToolError": "工具执行出错",
               "TimeoutError": "工具服务连不上或超时"}
_RETRYABLE = ("MagpieToolsUnavailableError", "TimeoutError")
# 同群成功的识图结果。微信 MD5 与本地文件摘要使用不同长度的键，分别保留各自的复用范围。
_VISION_CACHE = OrderedDict()
_VISION_CACHE_LOCK = threading.Lock()
_MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\(\s*(?:https?://|www\.)[^)]*\)")
_DOMAIN_TEXT = re.compile(r"[\w-]+(?:\.[\w-]+)+")  # 链接文字本身就是域名时一并去掉
_BARE_URL = re.compile(r"(?:https?://|www\.)[^\s)\]>\"'，。、；）】]*")


@dataclass(frozen=True)
class ToolResult:
    tool: str
    ok: bool
    text: str = ""  # 工具返回的文本（成功时）
    note: str = ""  # 没成功的原因（给模型如实转述，不含路径和原始错误）
    image_number: int = 0
    search_target: str = ""

    def payload(self):
        data = {"tool": self.tool, "ok": self.ok, "text": self.text, "note": self.note}
        if self.image_number:
            data["image_number"] = self.image_number
        if self.search_target:
            data["search_target"] = self.search_target
        return data


@dataclass
class ToolOutcome:
    results: list = field(default_factory=list)
    ask: str | None = None  # 给聊天模型的状态与澄清要求，不直接发送
    image_choices: tuple = ()
    search_query: str = ""
    search_subject: str = ""
    context: str = ""

    @property
    def used(self):
        return bool(self.results)

    def payload(self):
        return [result.payload() for result in self.results]


def read_tool_options(config):
    """``mention_chat.tools``：``{enabled, vision_threshold, search_threshold}``；关闭时返回 None。"""
    section = config.get("tools", {})
    if not isinstance(section, dict):
        raise ValueError("mention_chat.tools 应为 JSON 对象")
    enabled = section.get("enabled", True)
    if type(enabled) is not bool:
        raise ValueError("mention_chat.tools.enabled 应为布尔值")
    thresholds = read_options({key: section[key] for key in ("vision_threshold", "search_threshold")
                               if key in section})
    return thresholds if enabled else None


def wants(text, hints):
    return any(hint in text for hint in hints)


def vague_question(text):
    """艾特正文的字母和数字合计不超过 4 个（标点、表情符号不计；空、“现在呢”“咋样”）：没有实质问题。"""
    return sum(char.isalnum() for char in text or "") <= IMPLICIT_QUESTION_CHARS


def strip_links(reply):
    """去掉回复里的网址：Markdown 链接留文字（文字是域名时也去掉），裸网址整段删掉。

    带链接的消息容易触发微信风控，所以不管模型是否照抄了搜索结果里的网址，发出去的回复都不含链接。
    """
    text = _MARKDOWN_LINK.sub(lambda match: "" if _DOMAIN_TEXT.fullmatch(match.group(1).strip()) else match.group(1),
                             reply or "")
    text = _BARE_URL.sub("", text)
    text = re.sub(r"[（(]\s*[）)]", "", text)
    return re.sub(r"[ \t]+\n", "\n", text).strip()


def previous_question(rows, *, now=None, within=PREVIOUS_QUESTION_SECONDS, is_mention=None):
    """艾特没有正文时，提问人上一条发言（``within`` 秒内、本身不是艾特）当作这次的问题；没有就返回空串。

    ``now`` 应是这条艾特到达的时刻（不是处理它的时刻，插件串行处理时中间可能排过队）；
    ``is_mention(text)`` 识别手打的 @机器人（没有分隔符），它和带分隔符的艾特一样已经回答过。
    """
    if not rows:
        return ""
    row = rows[-1]
    text = str(row.get("text") or "").strip()
    if not text or MENTION_MARK in text or (is_mention is not None and is_mention(text)):
        return ""
    try:
        age = ((now or datetime.now(timezone.utc)) - parse_utc(row.get("received_at"))).total_seconds()
    except (TypeError, ValueError):
        return ""
    return text[:MAX_QUESTION_CHARS] if 0 <= age <= within else ""


def _vision_prompt(question):
    ask = f"群友的提问是：{question}\n" if question else ""
    # 结果会被同一张图的后续追问复用，所以先交代整体内容，再展开与本次提问相关的部分。
    return (ask + "请客观描述这张图：先概括人物、动作、场景，图中有文字时照录关键文字，再重点说明和提问相关的内容；"
            "看不清的地方直接说看不清，不要猜测或编造，控制在 250 字以内。")


def public_search_topic(question, *, previous, history, now):
    """为事实纠正或只有联网指令的追问补全对象；群聊只取公开作品标题。"""
    vague = bool(_VAGUE_WEB_REQUEST.fullmatch(question))
    if not vague and not _PUBLIC_FACT_CHALLENGE.search(question):
        return None
    title = _PUBLIC_TITLE.search(question)
    if title:
        return title[1]
    for rows, own in ((previous, True), (history, False)):
        if vague and own:
            continue
        for row in reversed(rows):
            if row.get("bot_generated"):
                continue
            if not 0 <= (now - parse_utc(row["received_at"])).total_seconds() <= PREVIOUS_QUESTION_SECONDS:
                continue
            text = strip_at_labels(row["text"]).strip()
            title = _PUBLIC_TITLE.search(text)
            if title:
                return title[1]
            if own and not _PUBLIC_FACT_CHALLENGE.search(text) and wants(text, _PUBLIC_TOPIC_WORDS):
                return text[:160]
    return "" if vague else None


def _search_query(question, vision_text):
    if not vision_text:
        return question
    return f"{question}\n（提问附带的图片内容：{vision_text[:SEARCH_VISION_CONTEXT_CHARS]}）"


def _error_note(error, tool):
    if isinstance(error, ValueError):
        return "图片格式或大小不受支持" if tool == VISION else "搜索词无效"
    for base in type(error).__mro__:
        if base.__name__ in _ERROR_NOTE:
            return _ERROR_NOTE[base.__name__]
    return "工具调用失败"


def _within(work, timeout, stopped=None, *, search_wall=None):
    """在单独线程执行工具，等待指定时限或插件停止。"""
    from contextvars import copy_context
    from ..integrations.deadline_http import HTTP_CANCEL
    from ..integrations.reply_budget import SEARCH_WALL_SECONDS, remaining
    context = copy_context()
    cancel = None
    if timeout is None:
        cancel = threading.Event()
        context.run(HTTP_CANCEL.set, cancel)
    else:
        timeout = remaining(timeout)
    box = {}

    def target():
        try:
            box["value"] = context.run(work)
        except BaseException as error:  # 交回调用线程按原类型处理
            box["error"] = error

    if stopped is not None and stopped.is_set():
        raise SnapshotExpired("艾特插件已停止")
    thread = threading.Thread(target=target, name="mention-tool", daemon=True)
    thread.start()
    wall = (SEARCH_WALL_SECONDS if search_wall is None else min(SEARCH_WALL_SECONDS, search_wall)) if timeout is None else timeout
    try:
        if stopped is None:
            thread.join(wall)
        else:
            deadline = time.monotonic() + wall
            while thread.is_alive():
                if stopped.is_set():
                    raise SnapshotExpired("艾特插件已停止")
                interval = min(0.05, deadline - time.monotonic())
                if interval <= 0:
                    raise TimeoutError("超过本轮截止时间")
                thread.join(interval)
        if thread.is_alive():
            raise TimeoutError("超过本轮截止时间")
    finally:
        if cancel is not None:
            cancel.set()
    if "error" in box:
        raise box["error"]
    return box["value"]


class MentionTools:
    """一次艾特提问的工具调用；``magpie`` 是延迟取得 MagpieTools 的可调用对象（取不到时抛异常）。"""

    def __init__(self, *, router, magpie, images, image_supported, logger, clock=time.monotonic,
                 budget=BUDGET_SECONDS, stopped=None, members=None):
        self.router = router
        self.magpie = magpie
        self.images = images
        self.members = members
        self.image_supported = image_supported
        self.logger = logger
        self.clock = clock
        self.budget = budget
        self.stopped = stopped
        self.public = None

    def run(self, **options):
        """在调用线程内完成一轮，供离线调用者使用。"""
        steps = self.steps(**options)
        while True:
            try:
                next(steps)
            except StopIteration as result:
                return result.value

    def search(self, query):
        """等待搜索结果，等待期间暂停本轮回复计时。"""
        from contextlib import nullcontext
        from ..integrations.reply_budget import CURRENT

        budget = CURRENT.get()
        public = self.public
        external = public.project(query) if public is not None else query
        if not external:
            return ToolResult(SEARCH, False, note="查询没有启动")
        wall = None
        if public is not None:
            cached = public.cached(external)
            if cached is not None:
                return cached
            wall = public.time_left()
            if wall <= 0 or budget and budget.calls.get("search", 0) >= budget.search_limit:
                result = ToolResult(SEARCH, False, note="查询没有启动：本轮公开检索时间或次数已用完")
                public.observe(query, result)
                return result

        def invoke(client, timeout):
            from ..integrations.magpie_tools import MagpieTools
            max_chars = min(SEARCH_RESULT_CHARS, client.max_result_chars)
            if public is not None and isinstance(client, MagpieTools):
                return client.search(external, max_chars=max_chars, timeout=timeout, on_request=public.running)
            with public.running() if public is not None else nullcontext():
                return client.search(external, max_chars=max_chars, timeout=timeout)

        with budget.searching() if budget is not None else nullcontext():
            result = self._call(SEARCH, None, invoke, search_wall=wall)
        if public is not None:
            public.observe(query, result)
            public.remember(external, result)
        return result

    def steps(self, *, question, room, sender, received_at, quote=None, quoted_asset=None, context_question="", image_choices=(),
              previous_search="", followup_topic=None, previous_subject="", focus=None, search_date="",
              group_context=None, stop_at=None, vision_until=None):
        """``context_question``：艾特没有正文时提问人上一条发言（见 ``previous_question``），只用来判断和调用工具。

        ``stop_at`` 约束 Jev 判断和搜索；决定看图后识图可用到 ``vision_until``（不早于 ``stop_at``），
        前面的判断占用了准备时间也不会挤掉识图。
        """
        started = self.clock()
        deadline = started + self.budget
        if stop_at is not None:
            deadline = min(deadline, stop_at)
        vision_deadline = deadline if vision_until is None else max(deadline, min(started + self.budget, vision_until))
        quote = quote or {}
        has_quote = any(quote.get(key) for key in ("name", "text", "ref_type"))  # 引用了任意一条消息
        asked = question  # 艾特自己的正文；回填上一句话后仍用它判断这次艾特有没有实质问题
        focus = focus or TurnFocus(question or context_question)
        question = focus.question
        context = focus.context(previous_subject if focus.reference else "")
        outcome = ToolOutcome(context=context)
        may_search = self.public is None or self.public.allowed
        retry = _SEARCH_RETRY.search(question.strip()) if may_search else None
        if retry and (previous_search or retry[1] not in ("重试", "重试一下")):
            if not previous_search:
                outcome.ask = ASK_SEARCH_TARGET
                return outcome
            if self.public is not None:
                self.public.bind(previous_search)
            outcome.search_query = previous_search
            outcome.search_subject = previous_subject
            yield PUBLIC_WAIT
            result = self.search(previous_search)
            outcome.results.append(replace(result, search_target=previous_search))
            return self._finish(outcome, started)
        if may_search and followup_topic is not None:
            if not followup_topic:
                outcome.ask = ASK_PUBLIC_SEARCH_TARGET
                return outcome
            outcome.search_query = f"核对对象：{followup_topic}\n问题：{question[:400]}\n请优先核对官方来源，只返回相关结果。"
            yield PUBLIC_WAIT
            result = self.search(outcome.search_query)
            outcome.results.append(result)
            return self._finish(outcome, started)
        all_images = not has_quote and bool(ALL_IMAGES.fullmatch(question.strip()))
        ref_type = quote.get("ref_type")
        sticker = ref_type == "47" or (ref_type != "3" and wants(question, STICKER_HINTS))
        wx_type = 47 if sticker else 3
        explicit_vision = all_images or sticker or wants(question, VISION_HINTS)
        explicit_search = wants(question, SEARCH_HINTS) or bool(self.public and self.public.explicit)
        quoted_image = ref_type in ("3", "47")
        image, candidates, ask_which = None, (), ASK_WHICH_IMAGE
        own_candidates = False
        if quoted_asset is not None:
            # Trust only the exact asset resolved for this reply, including an explicit miss.
            # Do not fall back to a newer upload, matching digest, or a conflicting sender.
            quoted_image = True
            if (quoted_asset.bindable and quoted_asset.record.room == room and
                    quoted_asset.native_id == str(quote.get("svrid") or "")):
                image = quoted_asset.record
        elif quoted_image:
            image = self.images.quoted(room, svrid=quote.get("svrid") or "", md5=quote.get("image_md5") or "",
                                       wx_type=wx_type, members=self.members)
        else:
            candidates = (image_choices if all_images else ()) or self.images.recent(
                room, sender, before=received_at, within=IMAGE_WINDOW_SECONDS, wx_type=wx_type)
            own_candidates = bool(candidates)
            if not candidates:
                candidates = self.images.recent(room, sender, before=received_at, within=IMAGE_WINDOW_SECONDS,
                                                from_others=True, wx_type=wx_type)
                ask_which = ASK_WHICH_OTHER_IMAGE
            if len(candidates) == 1:
                image = candidates[0]
        has_image = quoted_image or bool(candidates)
        turn = ToolTurn(self.router, question=(question or "（只艾特了机器人，没有正文）")[:MAX_QUESTION_CHARS],
                        has_image=has_image)

        vision_reason = "explicit" if (quoted_image or explicit_vision) else None
        if vision_reason is None and has_image:
            if not has_quote and not context and own_candidates and vague_question(asked) and not any(
                    c.isascii() and c.isalnum() for c in asked):
                # 没有引用、提问人自己刚发了一张没看过的图，这次艾特又没问出实质内容（只有艾特、“现在呢”）：
                # 默认就是要看那张图，不必再让 Jev 判断（实测这类提问概率偏低，容易被拒）。
                # 引用了别的消息（如引用一句文本回“谢谢”）时不算，仍按原有 Jev 判断。
                self.logger.info("艾特工具：隐式看图，跳过看图判断")
                vision_reason = "implicit"
            else:
                decision = self._judge(lambda *, timeout: turn.consider_vision(context=context, timeout=timeout),
                                       deadline, "看图")
                vision_reason = "jev" if decision is not None and decision.use else None
        vision_text = None
        if vision_reason:
            if len(candidates) > 1 and not all_images:
                outcome.ask = ASK_WHICH_STICKER if sticker else ask_which
                outcome.image_choices = candidates
                return outcome
            if all_images and len(candidates) > MAX_BATCH_IMAGES:
                outcome.ask = TOO_MANY_IMAGES
                return outcome
            selection = candidates if all_images else (image,) if image is not None else ()
            if not selection:
                # 引用的图对不上记录（多半是上线前发的）把缺失状态交给模型，澄清时不猜原图。
                outcome.ask = (NO_IMAGE_SUPPORT if not self.image_supported else
                               ASK_FOR_STICKER if sticker else QUOTED_IMAGE_MISSING if quoted_image else ASK_FOR_IMAGE)
                return outcome
            yield
            for index, candidate in enumerate(selection):
                now = self.clock()
                image_deadline = now + (vision_deadline - now) / (len(selection) - index)
                result = self._vision(candidate, question, image_deadline)
                if len(selection) > 1:
                    result = replace(result, image_number=index + 1)
                outcome.results.append(result)
                if result.ok:
                    self.images.mark_used(candidate)
                    vision_text = result.text

        if question and may_search and not all_images and not retry:
            if vision_text is not None:
                turn.record_vision(vision_text)
            search_reason = "explicit" if explicit_search else None
            if search_reason is None:
                decision = self._judge(lambda *, timeout: turn.consider_search(context=context,
                                                                                group_context=group_context,
                                                                                timeout=timeout),
                                       deadline, "搜索")
                search_reason = "jev" if decision is not None and decision.use else None
            if search_reason:
                query = _search_query(question, vision_text)
                subject = focus.anchor or (previous_subject if focus.reference else "")
                if context:
                    query = f"本轮问题：{query[:500]}\n可能承接的公开搜索主题：{subject[:180]}\n"
                    if focus.reference and not focus.clarifying:
                        query += f"待核对的前文：{focus.reference[:220]}\n"
                    query += "以本轮为准，前文只用于定位对象和待核对说法。"
                if search_date and (context or search_reason == "jev"):
                    outcome.search_subject = subject or question
                    query = (f"{query[:750]}\n核对日期：{search_date}。优先用相应日期的一手来源，标明资料适用的时间、"
                             "版本或场次。只查本轮问题；资料只支持一部分时说明哪些细节没核实。")
                outcome.search_query = query[:1000]
                yield PUBLIC_WAIT
                result = self.search(outcome.search_query)
                outcome.results.append(result)
                if result.ok:
                    turn.record_search(result.text)
        return self._finish(outcome, started)

    def _finish(self, outcome, started):
        self.logger.info("艾特工具：%s 耗时 %.1fs", "、".join(
            f"{item.tool}={'ok' if item.ok else 'failed'}" for item in outcome.results) or "未使用",
            self.clock() - started)
        return outcome

    def _judge(self, consider, deadline, label):
        """让 Jev 判断一次；剩余时间不够判断加一次调用时不判断，按不需要处理。"""
        remaining = deadline - self.clock()
        if remaining < MIN_CALL_SECONDS + MIN_JEV_SECONDS:
            self.logger.info("艾特工具：%s判断跳过，本轮时间不够", label)
            return None
        timeout = min(JEV_MAX_SECONDS, remaining - MIN_CALL_SECONDS)
        try:
            decision = _within(lambda: consider(timeout=timeout), timeout, self.stopped)
        except TimeoutError:
            self.logger.info("艾特工具：%s判断超时，按不需要处理", label)
            return None
        self.logger.info("艾特工具：%s判断 status=%s p=%s", label, decision.status, decision.probability)
        return decision

    def _client(self):
        try:
            return self.magpie()
        except Exception as error:  # 配置读不出来也只当工具不可用
            self.logger.warning("Magpie 工具不可用：%s", type(error).__name__)
            return None

    def _vision(self, image, question, deadline):
        if image.status == PENDING:
            image = self.images.wait(image, min(PENDING_WAIT_SECONDS, max(0, deadline - self.clock())),
                                     stopped=self.stopped)
        if image.status != READY:
            note = _STATUS_NOTE.get(image.status, "图片不可用")
            return ToolResult(VISION, False, note=f"{note}：{image.error}" if image.error else note)
        key = (image.room, image.md5.lower()) if image.md5 else None
        if not key and image.path:
            client = self._client()
            if client is None:
                return ToolResult(VISION, False, note="工具服务不可用")
            digest = getattr(client, "image_content_digest", None)
            if digest is not None:
                try:
                    key = (image.room, digest(image.path), question)
                except (ValueError, OSError) as error:
                    return ToolResult(VISION, False, note=_error_note(error, VISION))
        with _VISION_CACHE_LOCK:
            cached = _VISION_CACHE.get(key) if key else None
            if cached is not None:
                _VISION_CACHE.move_to_end(key)
        if cached is not None:
            self.logger.info("艾特工具：同一张图沿用上次看图结果")
            return ToolResult(VISION, True, text=cached)
        result = self._call(VISION, deadline, lambda client, timeout: client.analyze_image(
            image.path, _vision_prompt(question), max_chars=min(VISION_RESULT_CHARS, client.max_result_chars),
            timeout=timeout), attempt_seconds=VISION_ATTEMPT_SECONDS, retries=1)
        if result.ok and key:
            with _VISION_CACHE_LOCK:
                _VISION_CACHE[key] = result.text
                _VISION_CACHE.move_to_end(key)
                while len(_VISION_CACHE) > VISION_CACHE_SIZE:
                    _VISION_CACHE.popitem(last=False)
        return result

    def _call(self, tool, deadline, invoke, *, attempt_seconds=None, retries=0, search_wall=None):
        """调用一次工具；``retries`` 次内遇到超时或服务连不上，且剩余时间够一次调用时再试。"""
        failed = ToolResult(tool, False, note="这轮时间不够，没来得及调用")
        for attempt in range(retries + 1):
            if deadline is not None and deadline - self.clock() < MIN_CALL_SECONDS:
                return failed
            client = self._client()
            if client is None:
                return ToolResult(tool, False, note="工具服务不可用")
            try:
                timeout = None if deadline is None else max(0.1, deadline - self.clock())
                if timeout is not None and attempt_seconds is not None and attempt < retries:
                    timeout = min(timeout, attempt_seconds)
                work = lambda: invoke(client, timeout)
                value = (_within(work, timeout, self.stopped, search_wall=search_wall)
                         if search_wall is not None else _within(work, timeout, self.stopped))
                text = value.text.strip()
            except SnapshotExpired:
                raise
            except Exception as error:  # 原始错误可能带路径或服务端细节，只转述类别
                self.logger.warning("艾特工具 %s 失败：%s（第 %d 次）", tool, type(error).__name__, attempt + 1)
                failed = ToolResult(tool, False, note=_error_note(error, tool))
                if not any(base.__name__ in _RETRYABLE for base in type(error).__mro__):
                    return failed
                continue
            if not text:
                return ToolResult(tool, False, note="工具没有返回内容")
            return ToolResult(tool, True, text=text)
        return failed
