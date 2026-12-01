"""识别本轮明确给出的发言人线索。查名、消歧和读原话都交给同一个搜索工具。"""
import re
import unicodedata
from dataclasses import dataclass

from ..messaging.mentions import strip_at_labels
from ..timeutil import parse_utc
from .context_tools import ContextToolError


NICKNAME = re.compile(r"(?:微信(?:昵称|名字?|名)|群昵称|群名片|(?:在)?群里(?:的)?(?:名字|昵称)|昵称)\s*(?:叫(?:做)?|是|为|[：:])\s*")
HISTORY = re.compile(r"聊天记录|发言记录|(?:以前|之前|平时|最近|今天|昨天|上周|上个月|历史|本人|自己)(?:在群里)?(?:的)?(?:原话|发言|聊天|说|讲|聊|发过)"
                     r"|说过(?:什么|啥|的话|没有)|聊过(?:什么|啥)|本人原话|的(?:原话|发言)|提过|提到过")
TRAIT = re.compile(r"性格(?:画像)?|人格画像|群(?:内|里)(?:的)?表现|说话(?:风格|习惯)|MBTI", re.I)
ACTION = re.compile(r"(?:分析|评价|了解|说说|比较|对比)(?:一下|一下子|下)?\s*(.+?)(?:这个人|这人|[？?。！!]|$)", re.I)
ROLE_END = re.compile(r"^(?:自己|本人|的?(?:性格|人格|聊天记录|原话|发言|群内表现|说话风格|MBTI)|"
                      r"(?:以前|之前|最近|今天|昨天|上周|上个月|平时|在群里|上次|有没有|是否|有|都)*(?:的发言|的聊天|说[过了]|聊[过了]|提过|提到过|发过))", re.I)
ROLE_START = re.compile(r"(?:查查|查一下|翻翻|看看|分析|评价|比较|对比|介绍|说的是|指的是|昵称叫|昵称是|搜一下)(?:一下|下)?\s*[「“\"]?$")
SELF = re.compile(r"(?:根据|看看|查查|翻翻|分析|评价|对比)?我(?:本人|自己|的(?:聊天|发言|性格|记录)|(?:以前|之前|在群里|平时|最近)*(?:说过|提过|聊过))")
THIRD = re.compile(r"[他她](?:本人|自己|的|在群里|以前|之前|平时|说过|聊过|有没有)")
MANY = re.compile(r"分别|比较|对比|两[个位人]|[和跟与、]")
TOPIC = re.compile(r"(?:说过|提到过|提过|聊过|谈过|说没说过)\s*(.+)$")
CLUE_END = re.compile(r"(?:[，。！？；,!?;\n]|\s+(?:根据|按|查|看|帮|分析|请)|根据(?:他|她|这位|聊天|发言)|(?:帮我|请|你)(?:查|翻|搜|分析))")
PROFILE = re.compile(r"档案(?!照|图)|人物资料|个人资料|长期记忆|人物小传")
SUMMARY = re.compile(r"总结|概括|归纳|梳理|主要(?:说|聊)了|都聊了些?[啥什么]")
ANALYSIS = re.compile(r"分析|评价|了解|画像|印象|性格|为人|爱好|什么样的人|啥样|怎么样|什么路数|说话风格|介绍|聊聊|说说|MBTI", re.I)
QUOTED_WORK = re.compile(r"(?:总结|概括|分析|解释|翻译|润色|改写|介绍)(?:一下|下)?[这那他她的一段篇份张个条句\s]*(?:文字|文章|论文|代码|文档|方案|照片|材料|引用|问题|图片|这段话|段话|句话)")
COUNT_TOKEN = r"([0-9零一二两三四五六七八九十百千]+)"
SOURCE_COUNT = re.compile(r"(?:最近|最后|过去|前|近)\s*" + COUNT_TOKEN + r"\s*[条句]|" + COUNT_TOKEN + r"\s*条(?:发言|消息|记录|原话)")


def summary_limit(question):
    match = SOURCE_COUNT.search(question)
    if not match:
        return None
    token = match[1] or match[2]
    if token.isascii():
        return int(token) if len(token) <= 5 else 5001
    total = digit = 0
    for character in token.replace("两", "二"):
        if character in "十百千":
            total += (digit or 1) * {"十": 10, "百": 100, "千": 1000}[character]
            digit = 0
        elif character in "零一二三四五六七八九":
            digit = "零一二三四五六七八九".index(character)
        else:
            return 5001
    return total + digit


def person_tools(question):
    """明确指定的资料限制工具范围；开放的人物分析可在三种资料间补查。"""
    if QUOTED_WORK.search(question):
        return ()
    profile, summary = PROFILE.search(question), SUMMARY.search(question)
    if profile or summary:
        names = []
        if profile:
            names.append("read_profile")
        if summary:
            names.append("summarize_person")
        if re.search(r"(?:附|列|给|结合|引用|对照).{0,7}(?:原话|原文)|(?:原话|原文|发言|聊天记录).{0,4}(?:和|与|还有|及)|档案.{0,5}(?:和|与|及).{0,8}(?:聊天记录|发言|原话|说过|发过)", question):
            names.append("search_messages")
        return tuple(names)
    if ANALYSIS.search(question) and not re.search(r"(?:根据|按|从|仅看|只看|只用).{0,14}(?:聊天记录|发言|原话)|(?:仅|只).{0,4}(?:聊天记录|发言|原话)", question):
        return ("search_messages", "read_profile", "summarize_person")
    return ()


def source_limit(question):
    """只把用户明说的来源限制变成上限；一般描述里的资料名称不限制工具选择。"""
    sources = {"search_messages": re.compile(r"原话|原文|聊天记录|发言|自己说"),
               "read_profile": PROFILE, "summarize_person": SUMMARY,
               "read_corrections": re.compile(r"已核实的?更正|纠错记录")}
    allowed = set(sources)
    for clause in re.split(r"[，。；！？,;!?\n]", question):
        for restriction in re.finditer(r"(只(?:根据|按|看|用|查)|仅(?:根据|按|看|用|查)|不要(?:看|查|用)|别(?:看|查|用))"
                                      r"(.+?)(?=不要|别看|别查|别用|$)", clause):
            matches = {name for name, pattern in sources.items() if pattern.search(restriction[2])}
            if matches:
                if restriction[1].startswith(("只", "仅")):
                    allowed.intersection_update(matches)
                else:
                    allowed.difference_update(matches)
    return allowed


@dataclass(frozen=True)
class PersonRequest:
    targets: tuple = ()
    question: str = ""
    issue: dict | None = None
    from_context: bool = False


def _clue(text):
    text = text.strip()
    quoted = re.match(r'[「“"](.+?)[」”"]', text)
    return quoted[1] if quoted else CLUE_END.split(text, maxsplit=1)[0].strip(" ：:「」“”\"")


def _names(evidence, text, *, before_nickname=False):
    """只在对象位置认称呼。「确实挺好」里的副词不参与查人。"""
    folded = unicodedata.normalize("NFKC", text).casefold()
    matches = []
    for person in evidence.people.values():
        for label in (person["name"], *person["aliases"], *person["nicknames"], *person["collisions"]):
            if not label:
                continue
            for match in re.finditer(re.escape(unicodedata.normalize("NFKC", label).casefold()), folded):
                start, end = match.span()
                left, right = folded[:start].rstrip(), folded[end:].lstrip()
                if label[0].isascii() and label[0].isalnum() and left[-1:].isascii() and left[-1:].isalnum():
                    continue
                if label[-1].isascii() and label[-1].isalnum() and right[:1].isascii() and right[:1].isalnum():
                    continue
                if before_nickname:
                    fits = right in ("", "的", "在", "他的", "她的")
                else:
                    fits = (ROLE_END.match(right.lstrip("」”\"")) or
                            re.match(r"^(?:的|这个人|这人|平时|是个|今天|昨天|上周|上个月|最近)*(?:档案(?!照)|资料|为人|怎么样|啥样|什么样|什么路数|主要|都聊|[聊说]的|这人)", right) or
                            re.match(r"^(?:最近|近|最后)\s*[\d零一二两三四五六七八九十百千]+\s*[条句]", right) or
                            (not left or ROLE_START.search(left)) and re.match(r"^(?:这个人|这人|最近怎么|平时怎么)", right) or
                            (not right or right[:1] in "。？?，") and re.search(r"(?:总结|概括|梳理|介绍|聊聊|对|档案|资料)(?:一下|下)?\s*$", left) or
                            (not right or right[:1] in "，。！？、和跟与的「」") and ROLE_START.search(left) or
                            right.startswith(("和", "跟", "与", "、")) and MANY.search(text))
                if fits:
                    matches.append((start, end, label))
    chosen, stop = [], -1
    for start, end, label in sorted(matches, key=lambda item: (item[0], -item[1])):
        if start >= stop:
            chosen.append(label)
            stop = end
    return list(dict.fromkeys(chosen))


def _several_people(question, labels):
    if re.search(r"分别|比较|对比|两[个位人]", question):
        return True
    if len(set(labels)) < 2:
        return False
    names = "|".join(re.escape(label) for label in sorted(set(labels), key=len, reverse=True))
    return bool(re.search(rf"(?:{names})\s*[和跟与、]\s*@?(?:{names})", question, re.I))


def _request(evidence, question):
    named = NICKNAME.search(question)
    if named:
        label = _clue(question[named.end():])
        if re.fullmatch(r"(?:什么|啥|什么来着|啥来着)(?:呢|呀|啊)?", label):
            return None
        prefix = question[:named.start()]
        names = _names(evidence, prefix, before_nickname=True)
        if re.search(r"我(?:自己|本人)?的?$", prefix):
            names.append("请求人")
        return [*names, label], True
    history, trait, action = HISTORY.search(question), TRAIT.search(question), ACTION.search(question)
    rich = person_tools(question)
    if not (history or trait or action or rich):
        return None
    labels = _names(evidence, question)
    if labels:
        return labels, len(labels) > 1 and not _several_people(question, labels)
    if "转发者" in question or "发卡片的人" in question:
        return ["转发者"], False
    if "引用作者" in question or "引用的" in question:
        return ["引用作者"], False
    if SELF.search(question) or rich and re.search(r"我的|我自己|(?:分析|评价|总结|介绍)(?:一下|下)?我(?:[吗呀呢？?。]|$)|我(?:这人|这个人|平时怎么样)", question):
        return ["请求人"], False
    if (THIRD.search(question) or re.search(r"^(?:那|聊聊|说说|看看)?[他她]呢", question)) and (history or trait or rich):
        return [], False
    if rich:
        slot = re.search(r"(?:总结|概括|梳理)(?:一下|下)?\s*(.{1,40}?)(?:今天|昨天|上周|上个月|最近|的发言|的聊天)", question)
        if slot is None:
            slot = re.search(r"(?:看看|看下|查查|查一下|翻翻|调出|打开)?\s*([\w·]{1,32})的(?:人物)?档案(?!照)", question)
        if slot:
            target = slot[1].strip()
            if target and not re.search(r"大家|全群|群里|本群|群聊|这段|这篇|下面|我们", target):
                return [target], False
    if action or trait:
        raw = action[1].strip() if action else ""
        target = re.split(r"的?(?:性格|人格|群内表现|聊天记录|MBTI)", raw, maxsplit=1, flags=re.I)[0].strip()
        # 没有群内线索的普通「分析这个问题」继续走原问答；短英文代称常需要群友补名。
        if target and trait and (re.fullmatch(r"[A-Za-z0-9_]{1,12}", target) or "群" in question):
            return [target], False
    if history and not any(x in question for x in ("谁", "群友", "大家", "全群")):
        match = re.search(r"(?:看看|查查|查一下|翻翻|搜一下|搜索|查询)\s*(.{1,64}?)(?:本人|自己|的)(?:聊天记录|发言|原话)", question)
        if match:
            return [match[1].strip()], False
    return None


def _earlier_question(evidence, previous):
    history = evidence.snapshot.history
    for row in reversed(history):
        age = (evidence.now - parse_utc(row["received_at"])).total_seconds()
        if age > 300 or not row.get("bot_generated") and row.get("session_id") != evidence.message.session_id:
            break
        if row.get("sender_id") == evidence.message.sender_id and row.get("context_kind") != "forwarded":
            return strip_at_labels(row["text"])
        if age <= 90 and row.get("bot_generated") and row.get("reply_to") and any(
                clue in row["text"] for clue in ("能补一下微信昵称", "对应不同的身份线索")):
            source = next((r for r in history if r["id"] == row["reply_to"] and
                           r.get("sender_id") == evidence.message.sender_id and
                           r.get("session_id") == evidence.message.session_id), None)
            if source:
                return strip_at_labels(source["text"])
    return previous.question if previous and not history else ""


def resolve_request(evidence, question, previous=None):
    if QUOTED_WORK.search(question):
        return None
    request = _request(evidence, question)
    mentioned = set(evidence.message.data.get("at_members", ())) - {evidence.members.account}
    quote = evidence.message.data.get("quote") or {}
    quoted = bool(quote and evidence.members.account not in (quote.get("chatusr"), quote.get("fromusr")))
    short_choice = bool(re.fullmatch(r"\s*(?:就是|对[,，]?|是|我指的是)?(?:这(?:一)?[个人位条句]*|[他她])?[。！!？?\s]*", question))
    cue = NICKNAME.search(question)
    earlier = ""
    if cue or request and not request[0] or short_choice and (mentioned or quoted):
        earlier = _earlier_question(evidence, previous)
    if request is None and (mentioned or quoted) and (HISTORY.search(question) or TRAIT.search(question) or person_tools(question) or
            short_choice and earlier and _request(evidence, earlier)):
        request = ([], False)
    if request is None:
        return None
    labels, same_person = request
    if mentioned:
        multiple = _several_people(question, labels) or len(mentioned) > 1 and MANY.search(question)
        labels = [*labels, "本次艾特"]
        same_person = not multiple
    elif quoted and ("引用作者" in labels or not labels or cue):
        labels = [*(s for s in labels if s != "引用作者"), "引用作者"]
        same_person = True
    prior_request = _request(evidence, earlier) if earlier else None
    if not labels and not prior_request and earlier and person_tools(question):
        context_names = _names(evidence, earlier)
        if context_names:
            prior_request = context_names, len(context_names) > 1
    from_context = bool(not labels and prior_request)
    if from_context:
        labels, same_person = prior_request
        if len(labels) > 1 and not same_person and not re.search(r"[他她]们|分别|两位|两人", question):
            return PersonRequest(issue={"状态": "需要消歧", "对象": "、".join(labels), "消息": []})
    if not labels or not all(labels):
        return PersonRequest(issue={"状态": "未找到人物", "对象": "", "消息": []})
    sets = []
    for label in dict.fromkeys(labels):
        try:
            match = evidence.find_people(label)
        except ContextToolError:
            return PersonRequest(issue={"状态": "未找到人物", "对象": label[:64], "消息": []})
        ids = {p["人物编号"] for p in match["候选"]}
        if label == "本次艾特" and not same_person and len(ids) == len(mentioned):
            evidence._identified.update(ids)
        elif match["状态"] != "唯一" and not (same_person and len(labels) > 1 and match["精确"]):
            return PersonRequest(issue={"状态": "需要消歧" if ids else "未找到人物", "对象": label, "候选": match["候选"], "消息": []})
        sets.append(ids)
    targets = set.intersection(*sets) if same_person else set.union(*sets)
    if not targets or (same_person and len(targets) != 1) or not targets.issubset(evidence._identified):
        return PersonRequest(issue={"状态": "需要消歧", "对象": "、".join(labels), "消息": []})

    lookup_question = question
    if prior_request and (short_choice or cue and not (HISTORY.search(question) or TRAIT.search(question))):
        lookup_question = earlier
    return PersonRequest(tuple(key for key in evidence.people if key in targets), lookup_question, from_context=from_context)


def history_options(lookup_question):
    days = None
    window = re.search(r"(?:最近|近|过去|前)\s*(\d{1,4})\s*天", lookup_question)
    period = next((s for s in ("今天", "昨天", "上周", "上个月") if s in lookup_question), None)
    if window and int(window[1]) > 0:
        days, period = int(window[1]), None
    elif period:
        days = None
    elif re.search(r"(?:近|过去)(?:一个?|1个)月", lookup_question):
        days = 30
    elif re.search(r"(?:近|过去)[一1](?:周|星期)", lookup_question):
        days = 7
    elif re.search(r"最近|近期|这几天|近两周", lookup_question) and not SOURCE_COUNT.search(lookup_question):
        days = 14
    all_history = days is None and not period and any(s in lookup_question for s in ("所有", "全部", "一直以来", "退群前", "整个历史"))
    topic = TOPIC.search(lookup_question)
    word = topic[1].strip().rstrip("？?。！!").removeprefix("的") if topic else ""
    if re.fullmatch(r"(?:些?什么|啥|哪些|哪几句)?(?:话|内容)?[吗呢呀]?|没有", word):
        word = ""
    else:
        word = word.rstrip("吗么呢嘛").strip(" 「」“”\"")
    keywords = [word] if 0 < len(word) <= 80 else []
    return dict(keywords=keywords, days=days, period=period, all_history=all_history)


def requested_history(evidence, question, previous=None, *, request=None):
    request = request or resolve_request(evidence, question, previous)
    if request is None:
        return None
    if request.issue:
        return [request.issue]
    options = history_options(request.question)
    results = [evidence.tools.call("search_messages", person=key, **options) for key in request.targets]
    if request.question != question:
        for item in results:
            item["承接的问题"] = request.question[:400]
    return results


def search_reply(results):
    """消歧、无命中及写作不可用时，直接采用程序核实的查询结果。"""
    lines = []
    for result in results:
        name, state = result["对象"], result["状态"]
        if state == "需要消歧":
            lines.append(f"「{name}」还对应不同的身份线索。请 @ 我并引用他自己发过的一条消息，也可以同时 @ 我和他。")
        elif state == "未找到人物":
            subject = f"「{name}」" if name else "你说的那个人"
            lines.append(f"我还没从本群记录里确认{subject}是哪个账号。能补一下微信昵称，或 @ 我并引用他自己发过的一条消息吗？")
        elif state == "没有本人原话":
            lines.append(f"找到了{name}的账号，{result['范围']}里没有查到他的发言。")
        elif state == "关键词未命中":
            lines.append(f"{result['范围']}里有{name}的发言，没搜到含「{'、'.join(result['关键词'])}」的原话。")
        elif result.get("工具") in ("read_profile", "read_memory") and result.get("资料"):
            for row in result["资料"][:2]:
                lines.append(f"{name}的档案里有一条「{row['类别']}」：{row['内容'][:140]}")
        elif result.get("工具") == "summarize_person" and result.get("资料"):
            lines.append(f"{name}的聊天总结（{result['范围']}，实际{result['覆盖条数']}条）：{result['资料'][0]['内容']}")
        elif state == "总结暂不可用" and result["消息"]:
            lines.append(f"{name}在{result['范围']}的所选记录有{result['覆盖条数']}条。这次没生成完整总结，原话中有一句「{result['消息'][-1]['内容'][:130]}」。")
        elif result["消息"]:
            sample = next((r for r in reversed(result["消息"]) if len(r["内容"]) >= 5), result["消息"][-1])
            lines.append(f"{result['范围']}里查到了{name}自己的发言。比如这句：\n「{sample['内容'][:130]}」")
        else:
            lines.append(f"{name}：{state}。" if not result.get("范围") else f"{name}（{result['范围']}）：{state}。")
    return "\n".join(dict.fromkeys(lines))
