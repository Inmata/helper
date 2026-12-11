"""Authority, egress and outcome for the public part of one conversational turn."""
from contextlib import nullcontext
import time

from ..integrations.reply_budget import CURRENT, SEARCH_WALL_SECONDS
from dataclasses import dataclass
import re
import unicodedata

from ..messaging.mentions import strip_at_labels

# These patterns recognize speech acts and source boundaries, not topic names.
_QUOTED_SPEECH = re.compile(r'「[^」]*」|『[^』]*』|“[^”]*”|"[^"]*"')
_TRANSFORM = re.compile(r"^\s*(?:(?:请|帮我|给我)\s*)?(?:翻译|复述|改写|转述|润色|"
                        r"(?:把|将)(?:这|那|下面|以下|引号里).{0,12}(?:改|翻|复述|润色|简写|总结))")
_WEB_WORD = r"(?:联网|上网|(?:查|搜)(?:一下)?公网|公网(?:查|搜)|网上(?:查|搜))"
_WEB_STOP = re.compile(r"(?:^|[，,。；;！!？?\s])(?:(?:请|先|这次|暂时|暂且)\s*)*(?:别|不要|不用|不必|禁止|不许|无需)\s*" + _WEB_WORD)
_LOCAL_ONLY = re.compile(r"(?:^|[，,。；;！!？?\s])(?:只|仅)(?:要|许)?(?:在|用|看|查|搜|按).{0,8}(?:咱群|本群|群内|群里|聊天记录)")
_REFINE = re.compile(r"^(?:那(?:就)?|还是|现在)?(?:只|仅)(?:需要|要|看|查|搜|考虑|核对).{1,28}$")
_LOOKUP_ONLY = re.compile(r"^(?:(?:那(?:就|你)?|请|帮我|麻烦(?:你)?|你|再|重新)\s*)?"
                          r"(?:(?:联网|上网|网上)(?:搜索|查询|搜|查|核对)?|(?:搜索|查询|查|搜|核对))"
                          r"(?:一下|下|一查|一搜|看看)?(?:重新(?:讲讲|说说)|再(?:讲讲|说说))?(?:吧|啊|呢|好吗)?[。？！?!]*$")
_DROP_TOPIC = re.compile(r"(?:不说|不聊|不查|别查|不用查)(?:这个|这件事|刚才)|(?:换|另起)(?:个|一个)?话题"
                         r"|(?:这事|这个|刚才那个).{0,6}(?:算了|不查|别查|不用查)")
_LOCAL_CLAUSE = re.compile(r"(?:咱群|本群|群内|群里|群聊|群友|聊天记录|旧消息|私人|内部|身份号|口令|密码|"
                            r"收件地址|手机号|电话号码|微信号|昵称|备注[:：]|个人地址|我的号|家住)")
_LOCAL_LOOKUP = re.compile(r"(?:查|搜|找|翻|对比|比较|核对).{0,26}(?:咱群|本群|群内|群里|群聊|聊天记录|旧消息|历史记录)")
_PUBLIC_SOURCE = r"联网|上网|网上|官网|官方|公开|公网"
_PUBLIC_LOOKUP = re.compile(_PUBLIC_SOURCE + r"|发布|版本|核实|核对")
_FRESH_AUTH = re.compile(r"[，,；;。]\s*(?:但|另外(?:一个问题)?|另一个问题|另一件事|不过)[，,:：\s]*(?:请|还是)?\s*"
                         r"(?:联网|上网|在(?:官网|网上)|去(?:官网|网上)|查(?:官网|官方|公网))")
_PRIVACY_CLAUSE = re.compile(
    r"(?:别|不许|不要|不能|禁止).{0,18}(?:外发|发网|发出|泄露|上传|传给|传到外|发到外|带出去)"
    r"|(?:只|仅)留(?:在)?(?:本地|咱们这|这里|这儿)")
_PERSONAL_ASSERTION = re.compile(
    r"^(?:我|咱们|我们)(?:自己|刚|用|的|现在|只|写|起|取|说)"
    r"|(?:是|指|叫|当|由|属于|给|留|归)(?:的)?(?:我(?:们)?|咱们)(?:刚|的|自己|用|这边|写|取|起)")

PUBLIC_LINK = re.compile(r'https?://[^\s\])}>，。；」』”"\x27]+')
_READ_VETO = re.compile(
    r"(?:别|不要|不许|不用|不必|无需|禁止)(?:再)?\s*(?:点(?:开|击)|打开|访问|读取|查看|抓取|点)"
    r"(?=[^\r\n。；;]{0,18}(?:链接|网址|网页|https?://))|"
    r"(?:链接|网址|网页)[^\r\n。；;]{0,8}(?:别|不要|不许|不用|不必|无需|禁止)(?:再)?\s*(?:点|打开|访问|读取|查看|抓取)")
_SOURCE_ATTACHMENT = re.compile(
    r"[\s，,:：。；;？?！!]*(?:(?:官方|公开|原始)?(?:链接|出处|来源|依据|资料|公告|原文)"
    r"[\s：:=]*(?:是|在|见)?[\s：:=]*)?")
_PRIVATE_FORM = re.compile(r"(?:wxid_[a-z0-9_]+|\w+@chatroom|[\w.+-]+@[\w.-]+\.[a-z]{2,}|"
                           r"(?<![A-Za-z0-9])(?:\+?\d{2,3}[- ]?)?1\d{2}[- ]?\d{4}[- ]?\d{4}(?![A-Za-z0-9])"
                           r"|\b\d{11,}\b)", re.I)
_ALNUM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*|[\u3400-\u9fff]+")
_CLAUSES = re.compile(r"[，,；;。！!\r\n]+|(?<=[？?])")
_ENTITY_SUFFIX = re.compile(r"(?:产品|公司|展览|场馆|功能|方案|服务|型号|版本|项目)$")
_QUESTION_SHAPE = re.compile(
    r"[?？]|什么|哪个|哪家|多少|几时|几点|怎么|如何|是否|(?:吗|了没(?:有)?)[。！!]*$|"
    r"(?P<action>[\u3400-\u9fff]{1,2})[不没](?P=action)")
_PUBLIC_REQUEST = re.compile(
    r"^(?:(?:那就|那你就|另外(?:一个问题)?|另一个问题|另一件事|然后|接着|接下来|最后|先|再|并|同时|还|也|顺便|请|能否|能不能|你|帮我|给我|麻烦|"
    r"只|仅|按项|逐项|分别|去|到|在)[：:\\s]*)*"
    r"(?:(?:联网|上网|网上|官网|公网)(?:去|上|直接)?(?:查|搜|核对|核实|确认)?|"
    r"查(?:看|查)?|搜(?:搜|索)?|查询|核实|核对|确认)")
_SOURCE_DIRECTIVE = re.compile(
    r"^(?:(?:请|按项|逐项|分别|再)[：:\\s]*)*(?:查|搜|查证|核实|核对|确认)"
    r"(?:一下|下)?(?:公开|官方|官网)(?:的)?(?:资料|信息|公告|数据|来源)?$")
_QUERY_SCOPE = re.compile(
    r"^(?:(?:只|仅)(?:查|搜|看|认|按|算|考虑|接受)|(?:时间|日期|来源|地区|范围|型号|版本)[：:]).{1,25}$")
_CORRECTION_LEAD = re.compile(
    r"^(?:(?:你|我|刚才|刚刚|之前|前面|上次|上条|这句|那个)\s*)*"
    r"(?:(?:搞|说|记|弄|写|答)错(?:了)?|(?:更|纠)正(?:一下|下)?)(?:[：:\s]*)")




def can_anchor_public(text):
    return bool(public_words(text) and not web_blocked(text) and _QUESTION_SHAPE.search(_surface(text)))


_NEUTRAL = frozenset(("官方", "官网", "公告", "新闻", "可靠", "公开", "资料", "信息", "查证", "核对", "时效", "出处",
                      "日期", "结果", "排名", "价格", "版本", "开放", "最新", "发布", "验证", "一手", "近日", "现状"))


def _surface(text):
    text = strip_at_labels(str(text or "")).strip()
    if _TRANSFORM.match(text):
        return ""
    # Preserve offsets so the authorized clause can be sliced from the original, including actual titles.
    return _QUOTED_SPEECH.sub(lambda match: " " * len(match[0]), text)


def _asks_public(part):
    return bool(_PUBLIC_REQUEST.match(part.strip()) or
                (_QUESTION_SHAPE.search(part) and _PUBLIC_LOOKUP.search(part)))


def _outside_lookup(text):
    return any(_asks_public(part) for part in _CLAUSES.split(text))


def _requests_public_source(text):
    return any(_PUBLIC_REQUEST.match(part.strip()) and re.search(_PUBLIC_SOURCE, part)
               for part in _CLAUSES.split(_surface(text)))


def _split_spoken_clauses(text, quoted):
    clauses = [""]
    left = 0
    for match in _QUOTED_SPEECH.finditer(text):
        outside = _CLAUSES.split(text[left:match.start()])
        clauses[-1] += outside[0]
        clauses.extend(outside[1:])
        clauses[-1] += quoted(match)
        left = match.end()
    outside = _CLAUSES.split(text[left:])
    clauses[-1] += outside[0]
    clauses.extend(outside[1:])
    return clauses


def _public_clause(question):
    raw = strip_at_labels(str(question or "")).strip()
    actual = _surface(raw)
    if not actual:
        return ""
    if any(_outside_lookup(match[0][1:-1]) for match in _QUOTED_SPEECH.finditer(raw)) and not _outside_lookup(actual):
        return ""  # A command inside quoted material never authorizes that action.
    if _WEB_STOP.search(actual) or _LOCAL_ONLY.search(actual):
        permission = _FRESH_AUTH.search(actual)
        if not permission or _WEB_STOP.search(actual[permission.start()+1:]):
            return ""
        # An explicit new direction can authorize its own clause, not the earlier refusal.
        raw = raw[permission.start()+1:]
    return raw


def web_blocked(question):
    return not _public_clause(question)


def is_open_lookup(question):
    return bool(_LOOKUP_ONLY.fullmatch(question.strip()))


def is_refinement(question):
    return bool(_REFINE.fullmatch(question.strip().strip("。！!？?")))


def is_topic_change(question):
    return bool(_DROP_TOPIC.search(question))


def public_words(question, *, correction=False):
    """Only the requester's public clauses. No quote, recent group text or OCR is an egress source."""
    source = _public_clause(question)
    decision_text = _surface(source)
    authorizes_object = bool(_PUBLIC_LOOKUP.search(decision_text) or _outside_lookup(decision_text))

    def object_name(match):
        label = match[0][1:-1].strip()
        if (not authorizes_object or _WEB_STOP.search(label)
                or _QUOTED_SPEECH.search(label) or _LOCAL_CLAUSE.search(label)
                or _PRIVATE_FORM.search(label) or len(label) > 55
                or _outside_lookup(label)):
            return " "
        return label

    clauses = _split_spoken_clauses(source, object_name)
    parts, positions = [], []
    for position, piece in enumerate(clauses):
        part = piece.strip()
        if not part or _PRIVACY_CLAUSE.search(part):
            continue
        local = _LOCAL_CLAUSE.search(part)
        if local:
            part = part[:local.start()].strip()
            # "阿青在群里说了什么" is not a public subject.
            if not re.search(r"联网|公开|官网|网上|上网", part):
                continue
        part = _PRIVATE_FORM.sub(" ", part).strip()
        if part and not is_open_lookup(part):
            parts.append(part[:220])
            positions.append(position)

    # A public task grants scope for its own question, not every adjacent statement.
    # Positive query clauses select the scope. Direction-only instructions such as
    # "请核实公开资料" can constrain a question but are not a subject themselves.
    requests = [index for index, part in enumerate(parts)
                if not _SOURCE_DIRECTIVE.fullmatch(part) and _asks_public(part)]
    if not requests and correction:
        for index, part in enumerate(parts):
            lead = _CORRECTION_LEAD.match(part)
            if lead:
                replacement = part[lead.end():].strip()
                target = index
                if not replacement and index + 1 < len(parts) and positions[index + 1] == positions[index] + 1:
                    target = index + 1
                    replacement = parts[target]
                next_clause = clauses[positions[target]+1:positions[target]+2]
                if (not replacement or _PERSONAL_ASSERTION.search(replacement)
                        or any(_PRIVACY_CLAUSE.search(clause) for clause in next_clause)):
                    return ""
                parts[target] = replacement
                requests = [target]
                break
    if not requests:
        questions = [index for index, part in enumerate(parts) if not _SOURCE_DIRECTIVE.fullmatch(part)
                     and _QUESTION_SHAPE.search(part)]
        requests = questions if len(questions) == 1 else [0] if len(parts) == 1 else []
    if not requests:
        return ""
    first = requests[0]
    selected = (part for index, part in enumerate(parts)
                if index in requests or index > first and
                (_QUERY_SCOPE.fullmatch(part) or _SOURCE_DIRECTIVE.fullmatch(part)))
    return "；".join(selected)[:360]


def mixed_request(question):
    actual = _surface(question)
    return bool(not web_blocked(question) and _LOCAL_LOOKUP.search(actual)
                and re.search(r"公开|官方|官网|公网|联网|网上|上网", public_words(question)))


@dataclass(frozen=True)
class PublicAttempt:
    subject: str
    outcome: str


class PublicTurn:
    def __init__(self, question, *, prior="", notify=None):
        self.bind(question, prior=prior)
        self.notify = notify
        self.attempts = []
        self._search_window = None
        self._memo = {}
        self.last_query = ""
        self._multi = bool(re.search(r"分别|各自|逐项|每(?:个|项|款)|对应|各.{0,3}(?:多少|时间|状态)|、", question))

    def bind(self, question, *, prior="", correction=False):
        authorized = self._authorized = _public_clause(question)
        self.allowed = bool(authorized)
        self.explicit = self.allowed and _requests_public_source(authorized)
        self.prior = public_words(prior)
        self.subject = "；".join(dict.fromkeys(filter(None, (self.prior, public_words(question, correction=correction)))))[:420]

    def correction_sources(self, *, public_correction):
        # The correctioner's raw message (and quoted copy) never grants permission to fetch.
        visible = _surface(self._authorized)
        may_read = bool(visible and not _READ_VETO.search(visible))
        if not may_read or not (public_correction or self.explicit):
            return (), may_read
        claims = public_words(visible, correction=public_correction).split("；")
        links = []
        for match in PUBLIC_LINK.finditer(visible):
            url = match[0]
            lead = visible[:match.start()]
            # A direct instruction can authorize the whole URL, including document numbers
            # that were intentionally removed from the public-search word projection.
            if _requests_public_source(_CLAUSES.split(lead)[-1]):
                links.append(url)
                continue
            for claim in filter(None, claims):
                found = lead.rfind(claim)
                if url in claim or (found != -1 and _SOURCE_ATTACHMENT.fullmatch(lead[found+len(claim):])):
                    links.append(url)
                    break
        return tuple(dict.fromkeys(links))[:2], may_read

    def batch(self, calls):
        budget = CURRENT.get()
        if budget and self._multi:
            planned = {self.project(entry["参数"].get("query")) for entry in calls if entry["名称"] == "search_public"}
            planned.discard("")
            if len(planned) > budget.search_limit:
                with budget.lock:
                    budget.search_limit = min(4, len(planned))
        return [nullcontext() for _ in calls]

    def cached(self, query):
        return self._memo.get(query)

    def remember(self, query, result):
        # Only a successful query is reused. A chosen retry after a failure can still run.
        self.last_query = query
        if result.ok:
            self._memo[query] = result

    def time_left(self):
        if self._search_window is None:
            self._search_window = time.monotonic() + SEARCH_WALL_SECONDS
        return max(0, self._search_window - time.monotonic())

    def project(self, candidate):
        if not self.allowed or len(self.subject) < 2:
            return ""
        # Add only words independently authorized by the request, or neutral lookup vocabulary.
        # Free-form planner output, prior bot replies and OCR are not a disclosure grant.
        normalized = unicodedata.normalize("NFKC", self.subject).casefold()
        first = str(candidate).splitlines()[0].strip() if candidate else ""
        if first and not self.prior and unicodedata.normalize("NFKC", first).casefold() in normalized:
            return first
        shortlist = []
        substantive = []
        for atom in _ALNUM.findall(str(candidate).splitlines()[0] if candidate else ""):
            value = unicodedata.normalize("NFKC", atom).casefold()
            stem = _ENTITY_SUFFIX.sub("", value)
            verified = value in normalized or stem != value and stem and stem in normalized
            if not verified and atom not in _NEUTRAL:
                continue
            shortlist.append(atom)
            if verified and (re.search(r"[a-z0-9]", value) or stem != value):
                substantive.append(atom)
        # For a list of independent questions, allow a verified narrower subject per tool
        # call. A broad lookup or a scope amendment still carries the original mandate.
        if substantive and self._multi and not self.prior and shortlist:
            return " ".join(dict.fromkeys(shortlist))[:420]
        return " ".join((self.subject, *[atom for atom in shortlist if atom in _NEUTRAL]))[:450]

    def running(self):
        return self.notify() if self.notify else nullcontext()

    def observe(self, candidate, result):
        # Name the failed part with the same egress projection, never a private query draft.
        if result.ok:
            state = "收到可供核对的公开资料"
        elif result.note == "工具没有返回内容":
            state = "搜索结果为空，没有返回内容"
        elif "超时" in result.note:
            state = "搜索失败或超时"
        elif result.note.startswith("查询没有启动"):
            state = "这次没有启动公开搜索" + (result.note.partition("：")[2] and "：" + result.note.partition("：")[2])
        else:
            state = "公开搜索失败"
        # A planned public alias can name a subquestion, but only if it occurs in the permitted request.
        merged = self.subject.casefold()
        atoms = [w for w in _ALNUM.findall(str(candidate).splitlines()[0] if candidate else "")
                 if w.casefold() in merged or (_ENTITY_SUFFIX.sub("", w.casefold()) in merged
                                              and bool(_ENTITY_SUFFIX.sub("", w.casefold())))]
        key = " ".join(atoms[:8]) or self.subject[:140]
        self.attempts.append(PublicAttempt(key, state))

    def gaps(self):
        return tuple(dict.fromkeys(f"{item.subject}：{item.outcome}" for item in self.attempts
                                   if item.outcome != "收到可供核对的公开资料"))
