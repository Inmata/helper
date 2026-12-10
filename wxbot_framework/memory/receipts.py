"""Bounded source receipts; only local room, no future text, no personal revocation disclosure."""
import re,datetime as dt
from . import claimcheck as cc
from . import quiet as q
from ..commands import effective_text

_NOOP=re.compile(r'^(?:哈+|呵+|嗯+|哦+|好[的哒]?|ok|收到|路过|[.。…!?！？]+|[0-9]{1,4})[\s.!！。]*$',re.I)
def eligible(k,room,rows):
    return [r for r in cc.private(k,room,rows) if not _NOOP.fullmatch(r['text'].strip())]
def prior(k,room,rows):
    # Keep a modest recent transcript visible when source votes arrive apart. Never allow an older message to create a new entry without a new, supporting citation.
    db=k.connection()
    old=db.execute("SELECT * FROM messages WHERE account=? AND room=? AND id<? AND id>COALESCE((SELECT context_floor FROM chat_buffers WHERE account=messages.account AND room=messages.room),0) AND bot_generated=0 AND is_self=0 AND context_kind<>'forwarded' ORDER BY id DESC LIMIT 40",(k.account,room,min(r['id'] for r in rows))).fetchall()
    used=sum(len(x['text'].encode()) for x in rows);out=[]
    for r in reversed(eligible(k,room,[dict(z) for z in old if effective_text(z['text'])])):
        if len(out)>=18 or used>10000:break
        used+=len(r['text'].encode());out.append(r)
    return list(reversed(out))
def topics(k,room,topics,speakers):
    res=[];seen=set()
    for person in topics:
        ts=[{key:t[key] for key in ('id','key','content','status','event_date') if key in t} for t in person['topics'] if not t.get('manual') and t['status'] in ('active','candidate')]
        if ts:res.append({'name':person['name'],'speaker':person['speaker'],'topics':ts});seen.update(t['id'] for t in ts)
    # Hidden early group candidates must still be findable by the learner, never by the foreground user.
    db=k.connection();cs=db.execute("""SELECT i.id,i.slot AS key,i.content,i.status FROM knowledge_items i JOIN knowledge_entities e ON e.id=i.entity_id AND e.epoch=i.epoch WHERE i.account=? AND i.room=? AND e.status='active' AND e.entity_key LIKE 'group:%' AND i.status IN ('candidate','active') AND i.manual=0 ORDER BY i.id DESC LIMIT 12""",(k.account,room)).fetchall()
    fresh=[dict(r) for r in cs if r['id'] not in seen]
    if fresh:res.append({'name':'本群','speaker':None,'topics':fresh})
    return res

_RELATIVE=re.compile(r'我(?:的)?(?:师傅|师父|同事|朋友|室友|同学|爸妈|爸爸|妈妈|哥哥|姐姐|弟弟|妹妹|搭档|徒弟|老板|邻居)')
_COND=re.compile(r'要是|假如|倘若|如果|才会|说不准|拿不准|听人说|传言|听说|据说|仅供举例')
_NUM=re.compile(r'(?<![A-Za-z])[A-Z]*\d+(?:\.\d+)?[A-Za-z%％]*')
_TIME=re.compile(r'(?:周|星期|礼拜)[一二三四五六日天]|[一二三四五六七八九十两半]+[点时分]|凌晨|早上|上午|中午|下午|晚上|傍晚')
def timeatoms(s):
    s=re.sub(r"晨(?:测|跑|练|读|会|课)|早(?:场|班|课|晨)",lambda m:m.group()+"早上",s)
    return {k.replace('星期','周').replace('礼拜','周').replace('周天','周日') for k in _TIME.findall(s)}
def unverifiable_values(claim,text,proposed_date,calendar_context=""):
    # Do not treat source publication date as an event date unless a calendar day was stated.
    source=text
    if proposed_date:
        try:y,m,d=map(int,proposed_date.split('-'))
        except:return True
        if not(re.search(rf'(?<!\d)0?{m}\s*(?:月|[-/])\s*0?{d}(?!\d)',source) or proposed_date in source or (re.search(rf"(?<!\d)0?{d}[号日]",source) and re.search(rf"(?<!\d)0?{m}月0?{d}[日号]",calendar_context))):return True
        source+=' '+proposed_date
    amounts=re.compile(r'(?<![A-Za-z])(\d+(?:[.．]\d+)?)\s*(毫升|升|千克|公斤|毫克|微克|克|千米|公里|毫米|厘米|米|磅|盎司|秒钟|分钟|小时|伏特|毫伏|电压|安培|毫安|千瓦|瓦特|兆帕|千帕|帕斯卡|kg|mg|ml|cm|mm)\b',re.I|re.ASCII)
    # For Chinese compounds adjoining other words a word boundary is not appropriate.
    quantities=lambda x:{(a,(b.lower() if b.isascii() else b)) for a,b in re.findall(r'(?<![A-Za-z])(\d+(?:[.．]\d+)?)\s*(千克|公斤|毫克|微克|克|毫升|升|千米|公里|毫米|厘米|米|磅|盎司|秒钟|分钟|小时|伏特|毫伏|安培|毫安|千瓦|瓦特|兆帕|千帕|帕斯卡|kg|mg|ml|cm|mm)',x,re.I)}
    if quantities(claim)-quantities(text):return True
    return bool(set(_NUM.findall(claim))-set(_NUM.findall(source))) or bool(timeatoms(claim)-timeatoms(source))
def trustworthy(subject,kind,it,refs,allowed,receipts):
    op=it.get('operation','new')
    # Bind exact receipt to its full original utterance. A clipped quote cannot erase the surrounding person/condition.
    originals=[allowed[i]['text'] for i in refs];claim=it.get('content','')
    if not isinstance(claim,str):return False
    # Resolve a bare day only against a prior full month/day anchored to the same sender and activity, not the entire room.
    same_speakers={allowed[i]['sender_id'] for i in refs}
    context=[]
    for r in allowed.values():
        if r['sender_id'] not in same_speakers or r['id']>max(refs):continue
        p=re.findall(r'[\u3400-\u9fff]+',r['text']); current=''.join(originals)
        generic={'那天','同一','时间','地点','当天','一个','就是','不是','在这','我在','改到','集合','通知'}
        anchors={k for ss in p for k in _grams(ss) if k in current and k in claim}-generic
        if anchors:context.append(r['text'])
    if op!='same' and unverifiable_values(claim,'。'.join(originals),it.get('event_date'),'。'.join(context)):return False
    # An appointment is not proof of a person's role. Keep an actual concise clause rather than adding an inferred role; if no usable clause exists, leave it pending.
    roles=('参加','出席','旁听','主持','主讲','带队','领队','负责','值守','代班','代讲')
    if subject=='speaker' and any(v in claim and not any(v in s for s in originals) for v in roles):
        parts=[seg for s in originals for seg in re.split(r'[。！？；\n]',s) if seg and not _COND.search(seg)]
        if not parts:return False
        best=max(parts,key=lambda v:len(_grams(q.norm(v))&_grams(q.norm(claim))))
        if len(_grams(q.norm(best))&_grams(q.norm(claim)))<2:return False
        it['content']=best[:300]

    # With multiple quantities in a single witness, membership in a bag of numbers cannot bind a quantity to its action.
    # Use the speaker's full exact statement, never the model's reordering. Do not resolve competing witnesses or privacy by quoting indiscriminately.
    units=r'\d+(?:\.\d+)?\s*(?:小时|分钟|秒钟|秒|千克|公斤|毫克|微克|克|毫升|升|公里|千米|毫米|厘米|米|磅|盎司|张|件|人|组|份|个|台|包|kg|mg|ml|cm|mm)'
    if len(set(re.findall(units,claim,re.I)))>=2:
        if len(set(originals))!=1 or subject!='speaker' or kind!='本人陈述':return False
        raw=originals[0]
        if len(raw)>180 or _COND.search(raw) or cc._META.search(raw) or cc._QUOTES.search(raw):return False
        if any(re.search(units,str(x),re.I) for x in [it.get('key',''),*it.get('tags',[])]):return False
        it['content']=raw.rstrip('。')
    if subject=='speaker' and kind=='本人陈述':
        if any((_RELATIVE.search(s) and not re.search(r'(?:而我|但我|我自己|我本人)',s)) or re.search(r'(?:他|她)(?:修|做|用|选|定|只用).{0,25}(?:我|；)|我(?:在旁边|旁观).{0,20}(?:他|她)',s) for s in originals):return False
    # Explicit grants scope one clause. If the only purported proof is redacted, only its exact wording or a tightly supported subclaim can pass.
    for i in refs:
        if allowed[i].get('_scoped_grant'):
            word=re.sub(r'[^a-z0-9\u3400-\u9fff]+','',allowed[i]['text'].lower())
            val=re.sub(r'[^a-z0-9\u3400-\u9fff]+','',claim.lower())
            if not val or (val not in word and len({val[j:j+2] for j in range(len(val)-1)} & {word[j:j+2] for j in range(len(word)-1)})<max(2,len(val)//3)):return False
    if op=='correct':
        if any(_COND.search(s) or ('废稿' in s or '草稿' in s) and '“' in s for s in originals):return False
    return True

_IRREL=re.compile(r'听说|据说|我猜|不确定|说不准|不敢确定|不一定|没.{0,2}(?:送|交|放|收|还|试|核|确认).{0,2}过|没有.{0,3}确认|不代表|只是猜|不作数|别.{0,8}当真|要是|如果|假如|倘若')
_ANAPH=re.compile(r'^(?:那个|那样|那件事|这个|这件事|它|对[，,]|是的[，,]|我也|确认)')
def _grams(x,n=2):return {x[j:j+n] for j in range(len(x)-n+1)}
_STOP=set('我们 大家 还是 照旧 一直 时候 这个 那个 里面 用完 统一 以后 这次 我也 可以 已经 确认 上次 继续 一样 之前 今天 昨天 明天 东西 刚才 本人'.split())
def reference_support(k,room,target,rows):
    # A new witness needs a concrete overlap or a native reply to one of this item's receipts. Generic unnamed agreement against an unrelated predecessor is not a vote.
    prev=q.original_rows(k,room,target['id'])
    blob=q.norm(target['content'])
    originals=[q.norm(r['text']) for r in prev]+[blob]
    same=set(r['id'] for r in prev)
    for r in rows:
        if r['id'] in same:continue
        s=r['text'];n=q.norm(s)
        if _IRREL.search(s):return False
        support=set().union(*(_grams(x)&_grams(n) for x in originals))-_STOP
        native=r.get('reply_to') in same
        if native:continue
        if _ANAPH.search(s) and not support:return False
        if not support:return False
    return True
def explicit_correction(k,room,target,rows):
    old=target['content']; originals=q.original_rows(k,room,target['id'])
    # If both an activity and a specific value were stated, demanding merely the same broad object+day is insufficient.
    core=re.sub(r'\(\d{4}-\d\d-\d\d\)|\d{1,4}[年/月日号时点分-]|早上|上午|下午|晚上','',old)
    m=re.search(r'([^，,：:；;。]{2,28}?)(?:在|改到|换到|地点是)([\u3400-\u9fff]{2,15})',core)
    if not m:return True
    noun=q.norm(m.group(1));place=m.group(2)
    for r in rows:
        t=r['text'];rn=q.norm(t)
        if r.get('reply_to') in {z['id'] for z in originals} or place in t:return True
        if noun and (noun in rn or len(noun)>=4 and noun[-3:] in rn):return True
    return False
