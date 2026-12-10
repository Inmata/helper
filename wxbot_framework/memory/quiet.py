"""Read-only source gates for the V4 offline experiment. Local receipts are scoped; no provider."""
from __future__ import annotations
from dataclasses import replace
import hashlib,json,re,unicodedata
from difflib import SequenceMatcher

def norm(v):
    return ''.join(re.findall(r'[a-z0-9\u3400-\u9fff]+',unicodedata.normalize('NFKC',str(v or '')).casefold()))
_BAD=re.compile(r'听说|据说|传[闻言]|只是转述|道听途说|没.{0,3}确认|不.{0,4}(?:确认|做证|作数|当真|算成|代表|做通知)|不能.{0,4}(?:确认|算|证明)|别.{0,8}(?:当真|当通知|算成|算证据|当证据)|我以为|也许|不确定|如果|假设|引用|转发|台词|模板|模版|剧本|剧场里的|玩笑|段子|瞎说|瞎编|开玩|没这回事|已经过时|废弃示例|前年|去年.{0,12}结束|哪[儿里]?|是否|[?？]')
_REFUSE=re.compile(r'不(?:是(?:要|让|叫你)|让|要|准|希望|能|许).{0,8}(?:记|恢复|写|存)|别.{0,8}(?:记|恢复|写入)|已经(?:删除|忘记)|不是.{0,8}授权|do not remember',re.I)
_GRANT=re.compile(r'(?:请|允许|可以|同意|单独|另外|麻烦|帮我|帮忙|给我|值得).{0,4}(?:记下|记住|记入|记录|写入|存下|收录|记(?=[：:，,。；;\s]|$))|(?:^|[。；;，,：:\s])(?:另.{0,2})?记(?:下|住|一下|好)(?:来|我|这|[：:\s])|(?:请记|please remember)',re.I)
_CONFIRM=re.compile(r'确认|核对|照旧|照办|不变|没变|还是|就是|那个|那只|那边|那儿|旧的|老样子|同一个|前面说的|说得对|说的没错|我也|没错|已经.{0,5}(?:照办|看过|核实)|[亲当]自.{0,4}(?:见|确认|查|看)|刚.{0,12}(?:看过|确认)|一直|按原|放回|还回|归还|领用|都放|都在')
_GENERIC={'活动','安排','主题','规则','地点','时间','爱好','习惯','那个','东西','集合','今天','明天','以后','小组','本群','群组','个人','日程','计划','问题','场地','材料','备注','设置','确认','俱乐部','团队','社团','训练','会议','课程','课程安排','固定','规定','事项','规定地点','下午','早上','上午','晚上','people','group','club','activity','meeting','place','time'}
def useful(t):
    t=norm(t);return 2<=len(t)<=48 and t not in _GENERIC and not t.isdigit()
def tokenfit(term,txt):
    a,b=norm(term),norm(txt)
    if a.isdigit():return bool(len(a)<=5 and re.search(r'(?<![0-9])'+re.escape(a)+r'(?![0-9])',b))
    if not useful(a):return False
    a=re.sub(r'^(?:(?:共同使用|共同|公用|共用|大家的|小组的|本群的|用过的|坏掉的|坏的|旧的|新的))+','',a) or a
    a=re.sub(r'的|下面|里头|里面','',a);b=re.sub(r'的|下面|里头|里面','',b)
    if a in b:return True
    # A shortened compound can remain a real noun: use distinctive prefix + suffix, never 1-character match alone.
    if len(a)>=4:
        for n in (2,3):
            if len(a)>n+1 and a[:n] in b and a[-1] in b[b.find(a[:n])+n:b.find(a[:n])+n+5]:
                return True
        # Familiar compound abbreviations preserve two informative characters, including the head;
        # insufficient on their own for an uncued vote. Don't match an unrelated named container.
        if len(a)>=4 and re.search(re.escape(a[1])+r'.{0,2}'+re.escape(a[-1]),b):
            if any(c in b for c in a[:-1] if c!=a[1]) or a[1]+a[-1] in b:return True
    return False
def goodval(v):
    n=norm(v);return useful(n) or n.isdigit() and len(n)<=5
def is_grant(txt):
    return bool(_GRANT.search(txt) and not _REFUSE.search(txt) and not re.search(r'引用|转发|听说|剧本|编的|开玩|“.*(?:允许|记住|记录).*”|「.*(?:记住|记录).*」',txt))
def statements(txt):return [x.strip() for x in re.split(r'[。；;！!\n]',txt) if x.strip()]
def vote(text,a,v,*,soft=False):
    # A claim with "put X here, not there" is usable; a quote/rumour/explicit denial is not.
    if re.search(r'玩笑|剧本|台词|引用|转发|假设|练习句|练习里的|瞎编|不是事实|别当真|不(?:要|能).{0,6}(?:算作|算成|当作).{0,6}(?:确认|证据)|别.{0,10}算.{0,9}确认',text):return False
    for sentence in statements(text):
        if _BAD.search(sentence):continue
        clauses=re.split(r'[，,：:]',sentence)
        value_clause=next((x for x in clauses if tokenfit(v,x) and not re.search(r'(?:不(?:是|用|去|放|在)|不要|别放|废弃|不是去).{0,4}'+re.escape(str(v)),x)),None)
        if value_clause is None:continue
        if tokenfit(a,sentence):return True
        if soft and _CONFIRM.search(sentence):return True
    return False
def schema(db):
    db.execute('CREATE TABLE IF NOT EXISTS q4_basis (item_id INTEGER PRIMARY KEY,scope TEXT NOT NULL,answer TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS q4_decisions (account TEXT, room TEXT, entity_id INTEGER, refs TEXT, digest TEXT, operation TEXT, verdict TEXT, target INTEGER, PRIMARY KEY(account,room,entity_id,refs,digest,operation,verdict))')
def journal(k,room,e,refs,p,slot,content,outcome):
    db=k.connection();schema(db);h=hashlib.sha256((str(slot)+'\0'+str(content)).encode()).hexdigest()
    db.execute('INSERT OR IGNORE INTO q4_decisions VALUES(?,?,?,?,?,?,?,?)',(k.account,room,e,','.join(str(r['id']) for r in refs),h,p.operation,outcome,p.target))
def revoked(k,room):
    db=k.connection()
    return {r['wxid'] for r in db.execute("""SELECT DISTINCT e.wxid FROM knowledge_entities e JOIN knowledge_items i ON i.entity_id=e.id AND i.epoch=e.epoch WHERE e.account=? AND e.room=? AND e.wxid IS NOT NULL AND i.status='forgotten'""",(k.account,room))}
def private(k,room,rows,*,at_model=True):
    from . import claimcheck as cc
    return cc.private(k,room,rows,at_model=at_model)
def original_rows(k,room,iid):
    return [dict(x) for x in k.connection().execute("""SELECT m.* FROM knowledge_sources s JOIN messages m ON m.id=s.message_id WHERE s.item_id=? AND m.account=? AND m.room=? ORDER BY m.id DESC LIMIT 12""",(iid,k.account,room))]
def basis(db,id):
    schema(db);r=db.execute('SELECT scope,answer FROM q4_basis WHERE item_id=?',(id,)).fetchone()
    return (r[0],r[1]) if r else ('','')
def save_basis(db,id,p):
    if id and (p.about or p.answer_word):
        schema(db);db.execute("INSERT OR IGNORE INTO q4_basis VALUES(?,?,?)",(id,p.about,p.answer_word))
def nearby(k,room,r):
    return [dict(x) for x in k.connection().execute("""SELECT * FROM messages WHERE account=? AND room=? AND id<? AND bot_generated=0 AND is_self=0 AND context_kind<>'forwarded' ORDER BY id DESC LIMIT 3""",(k.account,room,r['id']))]
def direct_or_linked(k,room,r,a,v):
    if vote(r['text'],a,v):return True
    if _BAD.search(r['text']) or not _CONFIRM.search(r['text']):return False
    prev=nearby(k,room,r)
    if r.get('reply_to'):
        prev=[dict(x) for x in k.connection().execute('SELECT * FROM messages WHERE id=? AND room=? AND account=? AND id<?',(r['reply_to'],room,k.account,r['id']))]
        return bool(prev and vote(prev[0]['text'],a,v) and (tokenfit(a,r['text']) or tokenfit(v,r['text']) or re.search(r'^(?:我也)?(?:确认|同意|核对无误)[。！!]?$',r['text'])))
    if (tokenfit(v,r['text']) and re.search(r'(?:坏的|用过的|用完的|旧的|新的|那些|这些|它们|剩下的)(?:就|要|都|仍|还|照旧|还是|直接)?(?:进|收|还|归|装|放|存|送|拿|交|在)',r['text'])):
        # For nonadjacent short references, require two genuine local receipts, independently worded, from two senders.
        history=k.connection().execute("SELECT text,sender_id FROM messages WHERE account=? AND room=? AND id<? AND bot_generated=0 AND is_self=0 AND context_kind<>'forwarded' ORDER BY id DESC LIMIT 48",(k.account,room,r['id'])).fetchall()
        distinct=[x for x in history if vote(x['text'],a,v)]
        if len({x['sender_id'] for x in distinct})>=2 and len({norm(x['text']) for x in distinct})>=2:return True
    if not prev:return False
    # A non-native confirmation needs an actual object OR destination anchor and a clear recent referent.
    if not (tokenfit(a,r['text']) or tokenfit(v,r['text'])):return False
    if not vote(prev[0]['text'],a,v):return False
    if not any(x in r['text'] for x in ('确认','那个','那只','那里','那边','也是','没变','核对','对的','没错','不变','按原','照旧','同一','还是','也投','还进')):return False
    return True
def old_theme_ok(k,room,target,proposal,refs):
    from . import claimcheck as cc
    return cc.event_ok(k,room,target,proposal,refs)
def group_sources(k,room,e,refs,about,answer,ceiling,*,repair,claim=""):
    if not useful(about) or not goodval(answer) or norm(about)==norm(answer):return []
    ids={r['id']:r for r in refs}
    if repair:
        # Original transcript is a source of possible votes, not a source of independent extra model counts.
        # Scan bounded backlog only; cannot read future, blocked user, commands/bot/forwarded or revoked epochs.
        for r in k.connection().execute("""SELECT * FROM messages WHERE account=? AND room=? AND id<=? AND id>? AND bot_generated=0 AND is_self=0 AND context_kind<>'forwarded' ORDER BY id DESC LIMIT 80""",(k.account,room,ceiling,e['learning_floor'])):
            ids.setdefault(r['id'],dict(r))
    from . import claimcheck as cc
    return [r for r in private(k,room,list(ids.values())) if not r['text'].lstrip().startswith('/') and r['id']>e['learning_floor'] and (cc.linked(k,room,r,about,answer,claim) if r['id'] in {x['id'] for x in refs} or r.get('reply_to') else cc.vote(r['text'],about,answer,claim))]
def sweep(k,room,ceiling):
    db=k.connection();schema(db)
    for qq in db.execute("""SELECT i.*,b.scope,b.answer FROM q4_basis b JOIN knowledge_items i ON i.id=b.item_id JOIN knowledge_entities e ON e.id=i.entity_id AND e.epoch=i.epoch WHERE i.account=? AND i.room=? AND i.status='candidate' AND i.manual=0 AND e.entity_key LIKE 'group:%' ORDER BY i.id DESC LIMIT 12""",(k.account,room)).fetchall():
        entity=db.execute('SELECT * FROM knowledge_entities WHERE id=?',(qq['entity_id'],)).fetchone()
        extra=group_sources(k,room,entity,[],qq['scope'],qq['answer'],ceiling,repair=True,claim=qq['content'])
        if extra:k.put(room,entity['id'],qq['slot'],qq['kind'],qq['content'],tags=json.loads(qq['tags']),sources=extra,expected_epoch=entity['epoch'])


def reachable_on(day,today,query):
    if not day or day>=today:return True
    y,m,d=map(int,day.split('-'));q=re.sub(r'\s+','',query)
    return day in q or f'{y}年{m}月{d}日' in q or (today[:4]==day[:4] and (f'{m}月{d}日' in q or f'{m}月{d}号' in q))
