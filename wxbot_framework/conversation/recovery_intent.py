"""Separate a request for an earlier delivery from a genuinely new task.

The classifier can only WITHHOLD / request an evidence check; it cannot authorize resending.
"""
import re
from datetime import timedelta
from ..timeutil import iso_utc

_DELIVER = re.compile(r"(?:重(?:新)?|再|补|重新|重复|又).{0,8}(?:发|贴|传|播|念|读)|(?:发|贴|传|念|播).{0,7}(?:一次|一遍|一下|回来)")
_PREVIOUS = re.compile(r"刚才|刚刚|方才|(?:上|前|那|原)(?:面|一|个|条|段|份|句|次|张|首|侧|个答|回)|之前|先前|先头|上文|原样|原封不动")
_MISSING = re.compile(r"没(?:有|能)?(?:看|见|收|听|刷|找到)|漏(?:了|掉|看|收)|不见|消失")
_OBJECT = re.compile(r"答(?:案|复)|回(?:复|答)|正文|内容|原文|图片|语音|消息|文字|结论|那条|那段|那句")
_TRANSFORM = re.compile(r"翻译|润色|改写|措辞|改成|修改|解释|区别|怎么用|压缩|总结|引用格式|换成|重新写|新(?:图|版|的|做)|不一样|那样|类似|别的|另外|另画|再画|转发给|举例|这句.{0,3}(?:意思|英文)")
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


def delivery_intent(message,ctx,words,*,has_live=False,directed=False):
    """Return 'recover', 'stop' (ambiguous/cancel), or 'new'. A match alone never permits a send."""
    w = words.strip()
    if not w or w.startswith("/") or len(w)>500:
        return "new"
    bare = _QUOTED.sub("",w)
    action, prior, missing, obj = (bool(r.search(bare)) for r in (_DELIVER,_PREVIOUS,_MISSING,_OBJECT))
    if _NEGATED.search(bare):
        return "new" if _TRANSFORM.search(bare) else "stop"
    if _TRANSFORM.search(bare) or bare != w and not (action and (prior or missing)):
        return "new"
    if action and (prior or missing):
        return "recover"
    # Broader deictic forms ("上个答案呢", "我漏看了你给我的结论") require either a live capability
    # or an unresolved scoped send. Even a confident model result only enters the proof gate.
    if not (directed or has_live or action or missing or prior and obj):
        return "new"
    try:
        row = recent_unknown(ctx.members,message)
        if not has_live and not row:
            return "stop" if missing and obj else "new"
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
        pass  # inability to classify an ambiguous follow-up is not permission for a new job
    return "stop"

