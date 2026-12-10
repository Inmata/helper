"""Conservative local arbitration for actionable knowledge, independent of generated titles."""
from __future__ import annotations
import re
from difflib import SequenceMatcher
from . import quiet as q

_QUOTES=re.compile(r'“[^”]*”|「[^」]*」|『[^』]*』|"[^"]*"|‘[^’]*’')
_META=re.compile(r'引[用述]|转[发述]|据说|听说|传闻|小道消息|台词|玩笑|假设|打比方|示例|样例|演示句|剧本|段子|草案|草稿|虚构|撤回|撤销|作废|不作数|没定|未定|没确认|不.{0,3}算数|不代表|别.{0,4}当真|已取消|取消了|瞎[编说]|被否决|不是事实|别.{0,5}算.{0,8}(?:证据|确认)')
_DUBIOUS=re.compile(r'要是|倘若|假如|前提是|才会|说不准|没有.{0,3}(?:送过|交过|用过|试过)|没.{0,1}(?:送过|交过|用过|试过)|会不会|有没有|是不是|能不能|要不要|怎么|多少|[哪啥]|是否|也许|如果|[?？]|我以为|我猜|可能|好像')
_RESOLVE=re.compile(r'最终|正式|实际|事实上|事实是|确实|定下来|已经定|真正|作准|为准|但(?:是)?|不过|而是|实际上|我确认|我核实')
_RETRACT=re.compile(r'不算|没定|未定|不作数|撤[回销]|作废|否决|取消|写错|写反|别采用|不采[用纳]|草稿|草案')
_AGREE=re.compile(r'确认|核[实对]|同意|没错|对[的头]|我也|我[看查试]过|照旧|没变|是的|就是|还是|仍然|不变|照办|没有错|一样|照做|没问题|亲[眼自]|也[按用送投放]|也一直|依旧')
_GRANTONLY=re.compile(r'(?:记|记住|记一下|记下|记录|存下|收录|写入|remember)[好来下]?(?:这一条|这件事|这个)?[：:\s]*$',re.I)

def grant_parts(text):
    # Permission belongs to a clause, not every other thought in the same source id.
    out=[]
    clauses=[z.strip() for z in re.split(r'[。.!！?？；;\n]',text) if z.strip()]
    for num,sentence in enumerate(clauses):
        # Explicit back-reference to ONE immediately preceding new personal fact: grant only that clause.
        # Never recover an older compound, forwarded quotation, or an ambiguous 'remember all that'.
        if num and re.fullmatch(r'(?:这(?:个|条|件)?(?:是)?(?:个|我的|一件)?(?:新)?(?:习惯|偏好|安排|事实|事))[,，]?(?:请你|请|麻烦你)?(?:帮我)?(?:记住|记下|记录)(?:它|来|这一点|这条)?',sentence):
            prev=clauses[num-1]
            if '我' in prev and not (_META.search(prev) or _DUBIOUS.search(prev) or _QUOTES.search(prev) or re.search(r'旧事|上件|前一件|前一条|另一个|同时还有|顺带|顺便|还有一件|不要记|别记|不许记|禁止记|也别忘|但我也|以及|和我',prev)) and len(prev)<=140:
                out.append(prev)
                continue

        # Strict grant syntax with an explicit boundary; use only the predicate after its colon.
        grant=re.fullmatch(r'(?:(?:现在|从现在起|今天|这次|我(?:现在)?)[，,\s]*)?(?:只(?:许|准|允许|许可)|仅(?:允许|准许)?|可以|允许)(?:你|机器人)?(?:记住|记下|记|记录|收录)(?:这|下|后)?(?:一)?(?:条|件|句)(?:事|话)?[：:]\s*(.+)',sentence)
        if grant and not (_META.search(sentence) or _QUOTES.search(sentence)):
            payload=grant[1]
            if len(payload)<=180 and not re.search(r'顺便|还有|以及|另一件|但我|别记|不要记|不许记',payload):
                out.append(payload)
                continue
        bits=re.split(r'[,，]',sentence)
        for pos,part in enumerate(bits):
            if not q.is_grant(part) or _META.search(part) or _QUOTES.search(part):continue
            if '但是' in part or '另外' in part[8:] or '顺便' in part[8:]:part=re.split(r'但是|顺便|(?<=.{8})另外',part)[0]
            if _GRANTONLY.search(part.strip()) and pos+1<len(bits) and not re.search(r'但|另|顺便|别|不要|不许',bits[pos+1]):
                part+= '：'+bits[pos+1]
            if part:out.append(part.strip())
    return out

def private(k,room,rows,*,at_model=True):
    stop=q.revoked(k,room);out=[]
    floors = {r['wxid']: r['learning_floor'] for r in k.connection().execute(
        'SELECT wxid,learning_floor FROM knowledge_entities WHERE account=? AND room=? AND wxid IS NOT NULL AND learning_floor>0',
        (k.account,room))}
    for row in rows:
        r=dict(row)
        if r['id'] <= floors.get(r['sender_id'], 0):
            continue
        if r['sender_id'] in stop:
            chunks=grant_parts(r['text'])
            if not chunks:continue
            r['text']='。'.join(dict.fromkeys(chunks));r['_scoped_grant']=True
        out.append(r)
    return out

def assertions(text):
    # Discourse scope matters: reject withdrawn/quoted drafts while admitting the subsequent definitive decision.
    raw=re.split(r'[。；;！!\n]|(?<=[?？])',text);out=[]
    for sentence in raw:
        if not sentence.strip():continue
        sentence=_QUOTES.sub(' ',sentence)
        if not sentence.strip():continue
        # Hard contrast marks a new assertion; an adjacent question/retraction cannot veto a later clear resolution.
        segments=re.split(r'(?:[，,]?\s*)(?=但(?:是)?|不过|而是|最终|正式确定|实际上|真正作数)',sentence)
        for s in segments:
            if not s.strip():continue
            clauses=re.split(r'[,，]',s); valid=[]
            for i,cl in enumerate(clauses):
                if not cl.strip():continue
                if _RETRACT.search(cl) and i>0 and not _RESOLVE.search(cl):
                    valid.clear()
                if _META.search(cl) or _DUBIOUS.search(cl):
                    continue
                if i>0 and _META.search(clauses[i-1]) and not _RESOLVE.search(cl) and not any(_RESOLVE.search(x) for x in clauses[i-1:i]):
                    continue
                if re.search(r'(?:不是|不在|别去|不要用|不用|别放|别算|不要放|别拿|不该|不应)',cl):
                    # Retain only the affirmed arm of explicit mixed polarity.
                    cl=re.split(r'(?:而是|而应|应该|改成|改到|实际[上是]?)',cl)[-1]
                    if re.search(r'(?:不是|不在|别去|不要用|不用|别放|别算|不要放|别拿|不该|不应)',cl):continue
                valid.append(cl.strip())
            if valid:out.append('，'.join(valid))
    return out

_REL={
 'placement':r'(?:交|送|还|归)(?:还|回|到|给|至|往)|(?:要|统一|仍|应当|必须|要把|用完)交|交过|搁|入[柜箱筐袋桶库]|收[进纳回放在好]|收进|放|存[放在入]|装[进在]|[归还投扔交送塞搁摆进][回入进到给在]|归[到类位]|[装进塞]进|扔|投|回收|归还|用来收|收走|收[^，。]{1,6}用|(?:就|都|仍|还|照旧|还是|直接|固定)进|轮到.{0,4}收',
 'where':r'在|位于|地点|场地|地址|定[在为]|改[在到为]|挪[到至]|搬到|迁[到往]|改为|定在|到.{1,8}(?:集合|上课|训练|签到)|集合|改去',
 'require':r'要求|应当|必须|不得|不能|需要|请先|只[能准许]|务必|记得|规定|一律|只能|记得|禁止',
 'choose':r'选|偏好|喜欢|只用|惯用|优先|统一用|专用|使用|采用|习惯|默认',
 'time':r'\d{1,2}[:：时点]|周[一二三四五六日天]|每天|每周|之前|之后|截至|时限',
 'change':r'改|换成|不再|从今|以后|挪|修正|更正',
}
_NOISE=re.compile(r'多少钱|什么价|分别卖|报价|问价|价钱|贵不贵|猜谜|押韵|名字.{0,6}好听|拍照片|合[影照]|编故事|下落不明|丢了|不见了|找不到了|已经遗失|遗失了')
def rels(text):return {k for k,p in _REL.items() if re.search(p,text)}
def grams(s,n=2):return {s[i:i+n] for i in range(len(s)-n+1)}
def supported_relation(cl,claim,a,v):
    if _NOISE.search(cl):return False
    cq=rels(claim);cx=rels(cl)
    if 'placement' in cq:
        # Keeping / returning the item is not the same relationship as borrowing, photographing or pricing it.
        if 'placement' in cx:return True
        if re.search(r'装|接收|固定在|就在|专门.{0,4}(?:收|放)|[来用]收|收[^好进走回]{1,8}(?:用|一直)|归[^属]{0,1}[柜筐袋桶箱架格篓]|^[^，。]{1,10}进[^，。]{2,12}$',cl):return True
        return bool(_AGREE.search(cl) and not re.search(r'借出|拿出|买|卖|价格',cl) and 'where' in cx)
    if (cq&cx)-{'change','time'}:return True
    ca=q.norm(claim);cc=q.norm(cl)
    for t in (q.norm(a),q.norm(v)):
        ca=ca.replace(t,' ');cc=cc.replace(t,' ')
    return bool(grams(ca,2)&grams(cc,2)) or bool(not cq and ca.strip()==cc.strip())
def abbr(t,text):
    if q.tokenfit(t,text):return True
    a,b=q.norm(t),q.norm(text)
    return len(a)>=3 and a[0]+a[-1] in b and a[0]!=a[-1]
def vote(text,a,v,claim='',*,soft=False):
    for cl in assertions(text):
        if not (q.tokenfit(a,cl) and q.tokenfit(v,cl)):continue
        if not claim or supported_relation(cl,claim,a,v):return True
    return False
def linked(k,room,r,a,v,claim):
    if vote(r['text'],a,v,claim):return True
    cleaned='。'.join(assertions(r['text']))
    if not cleaned or _NOISE.search(cleaned):return False
    if not (bool(_AGREE.search(cleaned)) or q._CONFIRM.search(cleaned)):return False
    if native_bad := re.search(r'没.{0,2}(?:交|送|放|还|试|核).{0,2}过|说不准|拿不准|不确定',r['text']):return False
    native=r.get('reply_to')
    old=([dict(x) for x in k.connection().execute('SELECT * FROM messages WHERE id=? AND room=? AND account=? AND id<?',(native,room,k.account,r['id']))] if native else q.nearby(k,room,r)[:1])
    old=private(k,room,old)
    if old and vote(old[0]['text'],a,v,claim):
        # Native pointer binds a destination/object-shortened acknowledgement to one prior statement.
        if native:
            if re.fullmatch(r'(?:嗯|是的|对的|没错|我也)?[，,\s]*(?:确认|核对无误|同意|没错|确实如此|是的|就是这样|和我核对的一样)[。！!]*',cleaned):return True
            if abbr(a,cleaned) and abbr(v,cleaned):return True
            tail=q.norm(v)[-2:]
            if len(q.norm(v))>=3 and len(tail)==2 and tail in q.norm(cleaned) and re.search(r'(?:那个|那只|那个旧|原来的)'+re.escape(tail),cleaned) and re.search(r'下次照办|我也照办|我也这样放|一直这样放',cleaned) and 'placement' in rels(cleaned):
                return True

            # Unqualified pronoun + distinctive destination; do not count another named object using that destination.
            targetonly=re.sub(r'^(?:我(?:也|刚|之前)?(?:确认过?|核对过?|看过|查过|对过)?|没错|是的|对|确认|就是|嗯|是我|刚才|照旧|还是|照做|也)[，,：:\s]*','',cleaned)
            if abbr(v,cleaned) and re.search(r'^(?:那个|那只|这些|这个|那件|它[们]?|用完的|旧的|坏的|仍然|还是|还[放进投]|也[放进投]|照旧|就[放进投]|不变|去掉)?(?:还|也|就|都|直接|仍然|还是)?(?:[放扔送还投收存归装进到在回]+)?',targetonly):
                # All non-value residue must be an ordinary assent / pointer / locative, not a second object.
                residual=targetonly
                for t in (q.norm(v),q.norm(v)[:1]+q.norm(v)[-1:]):residual=residual.replace(t,'')
                residual=re.sub(r'确认过?|核对过?|看过|照旧|没错|还是|也一样|一样|不变|就是|那个|那只|这些|这个|那件|它们?|用完的|旧的|坏的|的|的那[个只]|我也|也|照旧|[都还仍就直接放扔送还投收存归装进到在回里边那了]','',q.norm(residual))
                if not residual:return True
            if abbr(a,cleaned) and re.search(r'照旧|同一个|原(?:来的|处|样)|不变|没变',cleaned) and not re.search(r'改|换|别的|另一|不在',cleaned):return True
        # Else require explicit anchored acknowledgement and avoid ambiguous extra nouns (same destination problem).
        if abbr(a,cleaned) and abbr(v,cleaned):return True
        if abbr(a,cleaned) and re.search(r'照旧|原来的|不变|没变',cleaned):return True
    # Rephrased objects omitted in a later corroboration must have two independent native explicit antecedents.
    if (abbr(v,cleaned) and re.search(r'(?:坏的|用过的|用完的|旧的|新的|那些|这些|它们|剩下的)(?:就|要|都|仍|还|照旧|还是|直接)?(?:进|收|还|归|装|放|存|送|拿|交|在)',cleaned)):
        history=[dict(x) for x in k.connection().execute("SELECT * FROM messages WHERE account=? AND room=? AND id<? AND bot_generated=0 AND is_self=0 AND context_kind<>'forwarded' ORDER BY id DESC LIMIT 48",(k.account,room,r['id']))]
        receipts=[x for x in private(k,room,history) if vote(x['text'],a,v,claim)]
        return len({x['sender_id'] for x in receipts})>=2 and len({q.norm(x['text']) for x in receipts})>=2
    return False
_TIME=re.compile(r'(?:\d{2,4}[-/年])?\d{1,2}[-/月]\d{1,2}(?:日|号)?|\d{1,2}[:：点时]\d{0,2}(?:分)?|(?:下|本|这|上)?(?:周|星期)[一二三四五六日天]|今[天晚]|明[天晚]|后天|上午|下午|晚上|早上|中午')
_ACTION=r'地点|场地|安排|定在|改[至到成往为]|改去|挪[到至]|移[到至]|换[到成为]|搬到|迁[到往]|在|是'
_LEAD=re.compile(r'更正|纠正|补充|通知|对了|现在|刚才|原来|上次|之前|这次|最后|最终|正式|临时|照旧|前面|那个|这场|这次|那次|本次|本人|我说|我|现将|确认|说错了|更新|集合地点|场地|地点|时间|活动安排|[日号]|的')
def event_stem(text,about,old_value,new_value):
    t=_TIME.sub('',text)
    for v in (old_value,new_value):
        if v and v in t:t=t.replace(v,' ')
    # Explicit venue clauses precede/follow an event; do not compare the places as if they were an activity.
    candidates=[]
    for s in re.split(r'[，,:：。;；]',t):
        if not s.strip():continue
        x=_LEAD.sub('',s)
        for a in (about,):
            x=x.replace(a,'')
        x=re.split(_ACTION,x)[0]
        x=re.sub(r'^(?:关于|原订|原定|还是|本来|原本|原计划|每次|同一|同一个|同场|同批|定于|我要|这边|我们|咱们|将要|拟定|一事)|(?:将|应|要|统一|固定|一直|注意|仍|改|另|只|活动|那场|这场|这次|的事|本场)$','',x)
        x=q.norm(x)
        if len(x)>=2:candidates.append(x)
    return candidates

def event_ok(k,room,target,p,refs):
    a,v=q.basis(k.connection(),target['id']);old=private(k,room,q.original_rows(k,room,target['id']))
    if not old or not refs or not q.useful(a):return False
    answer=p.answer_word
    if p.about and not(q.norm(a)==q.norm(p.about) or q.tokenfit(a,p.about) or q.tokenfit(p.about,a)):return False
    oldpos=[(r,c) for r in old for c in assertions(r['text']) if abbr(a,c)]
    if not oldpos:return False
    ok=False
    for r in refs:
        # Only the affirmative source clause may carry the new value. A retracted quoted draft is not a correction.
        positive=[c for c in assertions(r['text']) if answer and abbr(answer,c) and (abbr(a,c) or r.get('reply_to'))]
        if not positive and answer and q.goodval(v) and a in r['text'] and re.search(r'(?:不在|不再去|不是)'+re.escape(v),r['text']) and not (_META.search(r['text']) or _DUBIOUS.search(r['text'])):
            for c in assertions(r['text']):
                if answer not in c or not re.search(r'改[成为至到去]|换[至到成]|挪[到至]',c):continue
                before=re.split(r'改[成为至到去]|换[至到成]|挪[到至]',c)[0]
                if len(before)>=2 and any(before[-2:] in original for _,original in oldpos):return True
        if not positive:continue
        if not any(re.search(r'更正|纠正|改[成至到为去]|换[成为到]|挪[到至]|说错|记错|写错|不再|以.{1,60}为准|实际|真正|现[改在]|最终',c) for c in positive):continue
        if r.get('reply_to') in {o['id'] for o,_ in oldpos}:ok=True;continue
        for c in positive:
            # An explicit reference to old AND new answer in the same real correction is a valid link.
            if q.goodval(v) and abbr(v,c) and abbr(a,c):ok=True;break
            if not abbr(a,c):continue
            # Same date, person, equipment and generated title can all match while the activity differs.
            newst=event_stem(c,a,v,answer)
            for _,prev in oldpos:
                oldst=event_stem(prev,a,v,answer)
                if any(n==o or (min(len(n),len(o))>=3 and (n in o or o in n) and abs(len(n)-len(o))<=2) for n in newst for o in oldst):
                    ok=True;break
                # The complete, distinctive activity can itself be the scope; no other activity appeared.
                if not oldst and not newst and len(q.norm(a))>=2 and not re.search(r'社$|会$|组$|队$|办公室$|公司|团队|俱乐部|中心|基地|场馆',a):
                    ok=True;break
    return ok

def evidence_content(content,src,a,v,*,restricted=False):
    """Never credit model-added words to the speaker. Extract a supporting affirmative source utterance when needed."""
    def strip_time(s):return q.norm(_TIME.sub('',s))
    clean=strip_time(content);pool=[]
    # Binding the author of a message is not binding the subject of every clause they utter.
    third=re.compile(r'(?:^|[，,：:；;])(?:我(?:的)?(?:师[傅父]|搭档|同事|队友|朋友|室友|同学|爸[爸]?|妈[妈]?|哥哥|姐姐|邻居|同桌|老板|徒弟)|他(?:们)?|她(?:们)?|人家|对方)(?!们?的)')
    clock=re.compile(r'(?:周|星期|礼拜)[一二三四五六日天]|(?:凌晨|早上|上午|中午|下午|晚上|傍晚)|(?:[0-9一二三四五六七八九十两]+)[:：点时](?:[0-9一二三四五六七八九十两半]+(?:分)?)?')
    def times(x):
        return {c.replace('礼拜','周').replace('星期','周').replace('周天','周日') for c in clock.findall(x)}

    for r in src:
        for sentence in assertions(r['text']):
            if r.get('_scoped_grant'):
                # A redacted, granted source includes only the next authorized assertion.
                sentence=re.sub(r'^.*?(?:记住|记录|记下|收录|(?:可以|允许|同意)记)[这条件事]*[：:,，\s]*','',sentence)
            # Refuse another actor's assertion rather than treating a role-bearing substring as speaker testimony.
            if third.search(sentence):continue
            if times(content) - times(sentence):
                # Never manufacture a moved appointment by matching only the activity and stripping the date.
                continue
            evidence=strip_time(sentence)
            if not clean or not evidence:continue
            left=SequenceMatcher(None,clean,evidence,autojunk=False)
            blocks=[s.size for s in left.get_matching_blocks() if s.size]
            match=sum(blocks);longest=max(blocks,default=0)
            valok=bool(v and (q.tokenfit(v,sentence) or q.norm(v) in evidence))
            objok=bool(a and abbr(a,sentence))
            if clean in evidence and len(clean)>=2:
                return content, [r]
            # Strong corroboration can salvage paraphrases. Never award a wholly invented answer.
            if (longest>=3 and match/len(clean)>=.5) or (longest>=3 and match>=max(4,min(8,len(clean)*.33))) or (longest>=2 and match>=4 and match/len(clean)>=.52) or (valok and objok):
                pool.append(((valok+objok,match/max(len(clean),1),longest),sentence,r))
    if not pool:return None,[]
    _,top,row=max(pool,key=lambda x:x[0])
    # Keep source wording for both the answering model and human reader, not an unverified paraphrase.
    # Each new source gets its own trace; a long speech is not a substitute for a reliably scoped assertion.
    if len(top)>300:return None,[]
    return top.strip(' ，。；;'),[row]
