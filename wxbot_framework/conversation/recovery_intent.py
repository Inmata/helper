"""Separate a request for an earlier delivery from a genuinely new task.

The classifier can only WITHHOLD / request an evidence check; it cannot authorize resending.
"""
import re
from datetime import timedelta
from ..timeutil import iso_utc

_REDELIVER = re.compile(r"(?:重(?:新)?|再|补|重复|又).{0,8}(?:发|贴|传|播|念|读)")
_DELIVER = re.compile(_REDELIVER.pattern + r"|(?:发|贴|传|念|播).{0,7}(?:一次|一遍|一下|回来)")
_PREVIOUS = re.compile(r"刚才|刚刚|方才|(?:上|前|那|原)(?:面|一|个|条|段|份|句|次|张|首|侧|个答|回)|之前|先前|先头|上文|原样|原封不动")
_MISSING = re.compile(r"没(?:有|能)?(?:看|见|收|听|刷|找到)|漏(?:了|掉|看|收)|不见|消失")
_OBJECT = re.compile(r"答(?:案|复)|回(?:复|答)|正文|内容|原文|图片|语音|消息|文字|结论|那条|那段|那句|那个|那份")
_PREVIOUS_OUTPUT = re.compile(r"(?:刚才|刚刚|之前|上次)(?:你发的|的)?(?:答复|回复|回答|原文|那条|那段|那张)|(?:你发的|上一条|上一段)(?:消息|回复|回答|原文)?")
_TRANSFORM = re.compile(r"翻译|润色|改写|措辞|改成|修改|解释|区别|怎么用|压缩|总结|引用格式|换成|重新写|新(?:图|版|的|做)|不一样|那样|类似|别的|另外|另画|再画|转发给|举例|这句.{0,3}(?:意思|英文)")
# Look for an independent question or new deliverable before treating old delivery as the task.
_CONTENT_QUESTION = re.compile(r"几点|几时|几[个天种次]|何时|为何|如何|为什么|怎么办|怎[么样]|咋|多少|是否|哪[个里种些天]|谁|什么|叫什么|是吧|对吗")
_NEW_DELIVERABLE = re.compile(r"另(?:外|一|几个|种)|其[他余它]|不同|别的|新(?:的|一|图|版)|替代|换.{0,3}(?:个|种|款)|推荐|比较|对比")
_REQUEST = re.compile(r"^(?:那就|再|先|也|还|请|麻烦|帮我|给我|你)*(?:写|算|查|找|列|画|生成|设计|做|告诉我|讲讲|说说|分析)")
_CLAUSE = re.compile(r"[，,。；;！？!?]+|然后|顺便|同时")
_NEGATED = re.compile(r"(?:别|不用|不要|禁止|不必|先不).{0,7}(?:补|重|再|发|传|贴)")
_QUOTED = re.compile(r"['\"‘“「《].*?['\"’”」》]")
_CHECKS = (
    {"instructions":"当前发言是否在索取之前已经请求过的同一份答复或未收到的部分，而不是要新内容、翻译、解释措辞或修改？以本人的当前意思为准。",
     "true":"想重新收到之前那份或没收到的那部分。","false":"新任务、询问事实、否定重发、仅举例或不确定。"},
    {"instructions":"当前话是否清楚给出了独立新任务，或对旧任务提出了实质改动，而不是索取原件？",
     "true":"新问题、独立任务、改写、解释或翻译。","false":"找回之前的答复、等旧结果或不确定。"},
)


def recent_unknown(members, message):
    if not callable(getattr(members, "transaction", None)) or not getattr(members,"history_enabled",False):
        return None
    with members.transaction() as db:
        # Prefer the latest relevant request, not a stranger's send or some older missed reply.
        row = db.execute("""SELECT a.source_id,a.state,m.text FROM outbound_attempts a
            JOIN messages m ON m.id=a.source_id AND m.account=a.account AND m.room=a.room
            JOIN chat_buffers b ON b.account=a.account AND b.room=a.room AND b.generation=a.generation
            LEFT JOIN reply_piece_attempts p ON p.attempt_id=a.id
            WHERE a.account=? AND a.room=? AND m.sender_id=? AND a.source_id>b.context_floor
            AND (p.purpose='answer' OR p.purpose IS NULL) AND a.created_at>=?
            ORDER BY a.source_id DESC,a.id DESC LIMIT 1""",
            (members.account,message.chat_id,message.sender_id,iso_utc(members.now()-timedelta(minutes=5)))).fetchone()
    return row if row and row[1] in ("unknown","not_submitted","conflict") else None


def names_old_output(clause):
    # “只回复名字”约束答题格式，其中的“回复”是动词。保留其后的“原文”等宾语。
    without_format_verb = re.sub(r"(?:只|仅)(?:需|要)?(?:回复|回答|答复)", "", clause)
    return bool(_OBJECT.search(without_format_verb))


def clause_role(clause):
    """For an apparent *repeat delivery*, distinguish its object from another requested task."""
    old_object = names_old_output(clause)
    sending = bool(re.search(r"发(?:到|的|给|出)|[贴传]到",clause))
    unavailable = bool(_MISSING.search(clause) or re.search(r"去[哪]|哪[里儿].{0,2}(?:了|去)|没了|找不到",clause))
    original_words = bool(old_object and re.search(r"原文|原话|是(?:什么|啥)|说了什么",clause))
    delivery_question = bool((old_object or sending) and (unavailable or original_words or
                                sending and re.search(r"[哪何][里处儿]",clause)))
    # An explicit request for changed content outranks a noun naming the material.
    if _TRANSFORM.search(clause) or _NEW_DELIVERABLE.search(clause):
        return "new_task"
    if _NEGATED.search(clause) and _DELIVER.search(clause):
        return "cancel"
    if delivery_question:
        return "old_question"
    if _CONTENT_QUESTION.search(clause) and not _DELIVER.search(clause):
        return "new_task"
    if _DELIVER.search(clause):
        return "send"
    if _MISSING.search(clause):
        return "missing"
    if _REQUEST.match(clause.strip()):
        return "new_task"
    return "background"


def parts(words, mask):
    """One span map for intent and rendering. Quoted punctuation/conjunctions are inert."""
    out, start, prefix = [], 0, ""
    for split in _CLAUSE.finditer(mask):
        if split.start()>start:
            out.append((prefix,words[start:split.start()],mask[start:split.start()]))
            prefix=""
        prefix += words[split.start():split.end()]
        start=split.end()
    if start<len(words):
        out.append((prefix,words[start:],mask[start:]))
        prefix=""
    return out,prefix


def asks_delivery_status(words):
    """Question about the prior delivery, not about its subject or a request to repeat it."""
    outer = _QUOTED.sub(" ",words)
    if _NEGATED.search(outer) or _DELIVER.search(outer) or _TRANSFORM.search(outer) or _NEW_DELIVERABLE.search(outer):
        return False
    return bool(_PREVIOUS.search(outer) and re.search(
        r"发(?:出去了?|成功|到了?|了)(?:没(?:有)?|[吗么嘛])|(?:是否|到底有没有|有没有)(?:发出|送到|发到)|(?:发出|发送|投递|送达).{0,3}(?:成功|状态|结果)",outer)
        and not any(clause_role(c)=="new_task" for c in _CLAUSE.split(outer)))

def plan_delivery(message,ctx,words,*,has_live=False,directed=False,separate_uncertain=False):
    w=words.strip()
    if not w or w.startswith("/") or len(w)>500:return "new",""
    mask=_QUOTED.sub(lambda m:" "*(m.end()-m.start()),w)
    spans,tail=parts(w,mask)
    tagged=[(prefix,raw,visible,clause_role(visible)) for prefix,raw,visible in spans]
    roles={role for _,_,_,role in tagged}
    route=_route(message,ctx,w,mask,roles,has_live=has_live,directed=directed)
    if route=="uncertain" and not separate_uncertain:route="stop"
    if route!="new" or "new_task" not in roles:return route,""
    old=[role in ("send","cancel") and
         bool(_PREVIOUS.search(visible) or _MISSING.search(visible) or "old_question" in roles
              or _REDELIVER.search(visible) and (names_old_output(visible) or role == "cancel"))
         for _,_,visible,role in tagged]
    if not any(old):return "new",""
    kept=[]
    for drop,(prefix,raw,_,role) in zip(old,tagged):
        if drop:continue  # remove only the positively identified repeat command; retain context verbatim
        kept.append((prefix if kept else "")+raw)
    return "new",("".join(kept)+tail).strip()


def delivery_intent(message,ctx,words,*,has_live=False,directed=False):
    return plan_delivery(message,ctx,words,has_live=has_live,directed=directed)[0]


def _route(message,ctx,w,bare,roles,*,has_live,directed):
    action, prior, missing = (bool(r.search(bare)) for r in (_DELIVER,_PREVIOUS,_MISSING))
    obj = names_old_output(bare)
    # A reference to an original text / missing message or a negated 'send' is NOT
    # itself a request to resend. In particular don't intercept explanations, ordinary
    # questions about messaging, or instructions omitting links.
    if not action:
        if _CONTENT_QUESTION.search(bare) or _TRANSFORM.search(bare) or _NEW_DELIVERABLE.search(bare):
            return "new"
        if not prior or not (directed or has_live):
            return "new"
    if "new_task" in roles:
        return "new"
    if "cancel" in roles:
        return "stop"
    if bare != w and not (action and (prior or missing)):
        return "new"
    if "send" in roles:
        repeat = _REDELIVER.search(bare)
        if missing or "old_question" in roles or _PREVIOUS_OUTPUT.search(bare) or repeat and (prior or obj):
            return "recover"
        # “发一下活动内容”“用语音念一遍”同样有发送动作；首次索取内容走普通答题。
        if not repeat:
            return "new"
    if action and "old_question" in roles:
        return "recover"
    if not (action or prior):
        return "new"
    try:
        row = recent_unknown(ctx.members,message)
        if not has_live and not row:
            return "uncertain" if obj and (missing or prior and re.search(r"再|重来|补",bare)) else "new"
        prompt = {"当前发言":w,"上一问":row[2][:300] if row else "本轮有待核实分段",
                  "注意":"是否发到群里未知；文本、引用以及群友自述不是投递凭证。"}
        from .mention_tools import _within
        a,b = _within(lambda: ctx.jev.noul(prompt,list(_CHECKS),timeout=2),2)
        if b>=0.8 and a<=0.2:return "new"
        if a>=0.8 and b<=0.2:return "recover"
        # A concrete new question with no reference/delivery language is not a request to repeat.
        if a<=0.2 and not (action or missing or prior or re.search(r"再|重来|继续|补",bare)) and re.search(
                r"什么|多少|哪[个里]|为什么|怎么|是否|是吧|对吗|是不是|叫.+吗",bare):
            return "new"
    except Exception:
        pass
    # An outage is not a reason to silence an independent next turn. With no indication
    # of looking for a prior delivery, accept it as new; never replay an old body here.
    return "uncertain" if (action or missing or prior and obj) else "new"
