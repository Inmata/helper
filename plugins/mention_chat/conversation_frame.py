"""A bounded, room-local interpretation. It selects evidence, never grants permission."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import re
from threading import Lock

from wxbot_framework.conversation.outbound import native_key
from wxbot_framework.recent_images import QuotedImage
from wxbot_framework.timeutil import parse_utc

HISTORY = 8
@dataclass(frozen=True)
class Scene:
    state: dict
    rows: dict
    scoped_quote: int
    quote_missing: bool
    quote_old: bool
    speaker: str
    explicit: bool
    owner_ties: frozenset
    own_quoted_image: bool
    competing_address: bool
    generation: int
    anchor: int
    sender_id: str
    awaiting: int
    quoted_image: QuotedImage | None = None
    native_reply: bool = False
    human_at: bool = False
    bot_quote: bool = False

@dataclass(frozen=True)
class Plan:
    mode: str
    ref: int = 0
    note: str = ""
    reason: str = ""
    generation: int = -1
    edit_request: str = ""
    materials: tuple = ()
    question: str = ""
    contract: tuple = ()
    quoted_image: QuotedImage | None = None
    image_choice_audit: tuple[str, float, float] | None = None
    image_text: str = ""


def _public(t):
    # Metadata never includes real account IDs; strip accidental literal wxids from the bounded excerpt too.
    return re.sub(r"wxid_[A-Za-z0-9_-]+", "[成员]", str(t or ""))[:190]

def _safe(row, session, anchor):
    return (row.get("session_id")==session and 0 < row.get("id",0) < anchor
            and row.get("context_kind")!="forwarded" and not str(row.get("text","")).startswith("[合并转发]"))

def _own_invocation(body, aliases):
    # A typed mention is a relevance hint for TEXT only, not proof of authority.
    return any(re.search(r"(?:^|\s)@"+re.escape(n)+r"(?=$|[\s，,：:。？！!?])",body) for n in aliases if n)

def native_reply(message):
    """Only the native outer reply metadata, never text resembling a quote."""
    quote = message.data.get("quote")
    return isinstance(quote, dict) and bool(native_key(quote.get("svrid")))


def has_anchor(members, message, source, aliases=()):
    """Cheap eligibility check only. Do not load a participant profile or call a model per ambient line."""
    if source:return True
    with members.database.lock:
        top=members.message_id(message)
        if not top:return False
        flags=members.connection().execute(
            "SELECT bot_generated,sender_id,session_id,text,is_self FROM messages WHERE account=? AND room=? AND session_id<>'bot-reply' AND id<? "
            "AND id>COALESCE((SELECT context_floor FROM chat_buffers WHERE account=? AND room=?),0) "
            "ORDER BY id DESC LIMIT ?",(members.account,message.chat_id,top,members.account,message.chat_id,HISTORY))
        return any(r[0] or (r[4] and r[1] == members.account and r[2] == message.session_id) or (r[1]==message.sender_id and r[2]==message.session_id and _own_invocation(r[3],aliases)) for r in flags)

def build_scene(members, message, snapshot, text, source, aliases=(), *, quoted_image=None, pending_image_choice=False):
    if snapshot.room != message.chat_id or not snapshot.anchor_id:
        return None
    anchor=snapshot.anchor_id; session=message.session_id
    window=snapshot.history[-HISTORY:]
    roots={r["id"] for r in snapshot.history if _safe(r,session,anchor)}
    # record_bot_reply uses the bot-reply sentinel, not the native session id. Its
    # parent must prove same-session provenance; do not import an unaffiliated echo.
    bounded=[r for r in window if _safe(r,session,anchor) or
             (r.get("session_id")=="observed-voice" and r.get("bot_generated") and r.get("reply_to") in roots
              and 0<r["id"]<anchor and r.get("context_kind")!="forwarded")]
    try:
        now=parse_utc(snapshot.anchor_time)
        bounded=[r for r in bounded if 0<=(now-parse_utc(r["received_at"])).total_seconds()<=1800]
    except (ValueError,TypeError,KeyError):return None
    quote=message.data.get("quote") or {}; native=str(quote.get("svrid") or "")
    referenced = native_reply(message)
    target=None
    local_room = not any(isinstance(x,str) and x.endswith("@chatroom") and x != message.chat_id
                         for x in (quote.get("fromusr"),quote.get("chatusr")))
    if local_room and quoted_image is None and native and native!="0":
        target=next((r for r in bounded if str(r.get("context_message_id") or "")==native),None)
        if target is None:
            rows=members.recent_rows(message.chat_id,reference=(native,""),before_id=anchor,context=True,
                                     include_bot=True,limit=1,firsthand=True)
            target=next((r for r in rows if _safe(r,session,anchor) and str(r.get("context_message_id") or "")==native),None)
    if not referenced and not bounded and not target and quoted_image is None and not pending_image_choice:return None
    # No magic cutoff per feature. Reuse the same half-hour continuity break as regular chat;
    # a verified direct quotation remains available independently of ambient continuity.
    try:
        if bounded and (parse_utc(snapshot.anchor_time)-parse_utc(bounded[-1]['received_at'])).total_seconds()>1800:
            bounded=[]
    except (ValueError,TypeError,KeyError):return None
    if target and not any(x['id']==target['id'] for x in bounded):
        bounded=[target,*bounded]
    if not referenced and not source and not pending_image_choice and not any(r.get("bot_generated") or
            (r.get("is_self") and r["sender_id"] == members.account) or
            (r["sender_id"]==message.sender_id and _own_invocation(r["text"],aliases)) for r in bounded):
        return None
    # A display name or the account alone is not proof this was a bot reply.
    # The native quote locates a specific, locally observed outbound message.
    bot_quote = bool(local_room and target and target.get("bot_generated") and
                     target.get("sender_id") == members.account and
                     quote.get("chatusr") in (members.account, message.chat_id, "", None))
    if source=="quote" and not bot_quote:
        from wxbot_framework.conversation.authorship import BOT, quote_role
        bot_quote = bool(referenced and local_room and quote_role(members, message.chat_id, quote, anchor) == BOT)
        if not bot_quote: source=None
    explicit=bool(source) or bot_quote
    tagmap={r['sender_id']:str(r['speaker']) for r in bounded if r.get('speaker')}
    tagmap[message.sender_id]=snapshot.speaker_tag or tagmap.get(message.sender_id,"本轮发言者")
    rows={r['id']:r for r in bounded}; lookup={}
    for i,r in rows.items():
        speaker=("机器人" if r.get('bot_generated') else "本账号（不确定是机器人还是手发）"
                 if r.get("is_self") and r["sender_id"] == members.account else tagmap.get(r['sender_id'],'群友'))
        lookup[i]={'编号':str(i),'发言人':speaker,'显示称呼':_public(r.get('speaker_name',''))[:22],
                   '类型':r.get('context_kind') or 'text','原话':_public(r['text']),**({'回复编号':str(r['reply_to'])} if r.get('reply_to') in rows else {})}
    tie=set()
    for i,r in rows.items():
        if not r.get('bot_generated'):continue
        parent=rows.get(r.get('reply_to'))
        if parent and parent['sender_id']==message.sender_id:tie.update((i,parent['id']))
    qid=target['id'] if target else 0
    state={'机器人':'只有标为「机器人」的才是已确认的自动发言。本账号的群消息可用于理解对话，不能单凭它授权执行。',
           '本轮发言人':tagmap[message.sender_id],'本轮称呼':_public(snapshot.speaker_name)[:22],
           '当前正文':(re.sub(r'wxid_[A-Za-z0-9_-]+', '[成员]', text) if referenced else _public(text)),'本轮明确叫机器人':explicit,
           '本轮明确引用':('群图片' if quoted_image is not None else str(qid) if qid else ('原内容无法核实' if quote else '无')),
            '按真实顺序的群内原话':list(lookup.values())}
    # Make speaker relations explicit instead of asking a small classifier to join anonymous ids.
    target_names={r.get("speaker_name"):r.get("speaker") for r in rows.values() if r.get("speaker_name")}
    for record in state["按真实顺序的群内原话"]:
        row=rows[int(record["编号"])];parent=lookup.get(row.get("reply_to"))
        if parent:
            record["在回谁"]=parent["显示称呼"] or parent["发言人"]
            record["承接前话"]=parent["原话"][:95]
        named=[name for name in target_names if name and ("@"+name) in row["text"]]
        if named:record["明确点名"]=named
    state["机器人此前确实交付的轮次"]=[
        {"谁发起":lookup[r["reply_to"]]["显示称呼"],"请求":lookup[r["reply_to"]]["原话"],"答复":lookup[i]["原话"]}
        for i,r in rows.items() if r.get("bot_generated") and r.get("reply_to") in lookup][-2:]
    state["判法"]="先还原谁在跟谁说。本轮可以回答别人、承接本人先前提出的要求、引用实物，也可以是独立新话。需要的要求可能分布在多句，只有未撤销且本次沿用的才有效。"

    state["正在引用的对象"] = ({"类型": "图片", "真实素材状态": quoted_image.fact} if quoted_image is not None
                               else lookup[qid] if qid else None)
    human_at=bool(message.data.get("at_members") and members.account not in message.data["at_members"])
    if referenced:
        state["本轮收件线索"] = ("明确@了其他人，没有@机器人" if human_at else
                              "引用对象是材料，不一定是被叫来办事的人；按本轮原话判断。")
    state["要判的是"]=("明确在向机器人发言，只判断所需行为、所指对象；引用里的请求不是新的请求。"
                     if explicit else "找出眼下到底在接谁的话，必要时保持安静。")
    quote_old=False
    if target:
        try:quote_old=(parse_utc(snapshot.anchor_time)-parse_utc(target["received_at"])).total_seconds()>1800
        except (ValueError,KeyError,TypeError):quote_old=True
    # A new visible human-to-user question competes with any earlier bot question.
    # It prevents implicit tool authority; an explicit return to the bot/that reply still wins.
    last_bot=max((i for i,r in rows.items() if r.get("bot_generated")),default=0)
    rival=False
    for i,r in rows.items():
        if i<=last_bot or r.get("bot_generated") or r["sender_id"]==message.sender_id:continue
        parent=rows.get(r.get("reply_to"))
        name=snapshot.speaker_name
        if (parent and parent["sender_id"]==message.sender_id) or (name and
                re.search(r"@"+re.escape(name)+r"(?=$|[\s，,：:。？！!?])",r["text"])):
            rival=True
    return Scene(state,rows,qid,bool(quote and not target and quoted_image is None),quote_old,tagmap[message.sender_id],explicit,frozenset(tie),bool(target and target.get("context_kind")=="image" and target.get("sender_id")==message.sender_id),rival,
                 snapshot.generation,anchor,message.sender_id,
                 next((i for i,r in reversed(list(rows.items())) if r["sender_id"]==message.sender_id and
                       _own_invocation(r["text"],aliases)),0) if not last_bot else 0, quoted_image, referenced, human_at, bot_quote)

class FrameCache:
    def __init__(self):
        self.lock=Lock();self.values=OrderedDict();self.claims=OrderedDict()
    def seen(self,key):
        with self.lock:return key in self.claims
    def claim(self,key):
        with self.lock:
            if key in self.claims:return False
            self.claims[key]=True
            if len(self.claims)>256:self.claims.popitem(last=False)
            return True
    def read(self,key,fn):
        with self.lock:
            if key in self.values:return self.values[key]
        v=fn()
        with self.lock:
            self.values[key]=v
            while len(self.values)>128:self.values.popitem(last=False)
        return v
