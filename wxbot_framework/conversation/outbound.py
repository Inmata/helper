"""发送请求与群内实际观察到的消息是两件独立的事。"""
from __future__ import annotations

from uuid import UUID, uuid4
from ..messaging.message import IdentifiedSubmission, Message, VoiceSubmission
from ..messaging.text_receipts import PendingText, TextNotSubmitted
from ..timeutil import iso_utc


def native_key(value):
    if type(value) not in (str, int):
        return ""
    if type(value) is int:
        return str(value) if 0 < value < 2 ** 64 else ""
    s = value
    if not (s.isascii() and s.isdecimal() and 0 < len(s) <= 20):
        return ""
    n = int(s)
    return str(n) if 0 < n < 2 ** 64 else ""


def voice_token(value):
    try:
        token = str(UUID(value))
        return token if token == value.lower() else ""
    except (ValueError, TypeError, AttributeError):
        return ""


class OutboundLedger:
    def __init__(self, members):
        self.m = members

    def enabled(self, room):
        return self.m.history_enabled and room in self.m.groups

    def generation(self, db, room):
        self.m.transcript.rollover()
        return db.execute("SELECT generation FROM chat_buffers WHERE account=? AND room=?",
                          (self.m.account, room)).fetchone()[0]

    def scrub(self, db, room, old_generations_only=False):
        scope = "account=? AND room=?"
        args = [self.m.account,room]
        db.execute("DELETE FROM received_images WHERE account=? AND room=?",args)
        db.execute("DELETE FROM sent_images WHERE account=? AND room=?",args)
        if old_generations_only:
            scope += " AND generation<>(SELECT generation FROM chat_buffers WHERE account=? AND room=?)"
            args += [self.m.account,room]
        db.execute("UPDATE outbound_attempts SET body='' WHERE " + scope + " AND body<>''",args)
        db.execute("UPDATE observed_events SET path='',md5='' WHERE " + scope + " AND (path<>'' OR md5<>'')", args)

    def prepare(self, room, kind, body, source_id=0):
        from ..messaging.reply_piece import CURRENT_PIECE, PreviousPiecePending
        from ..integrations.reply_budget import CURRENT
        from ..integrations.reply_measure import DELIVERY_PURPOSE
        piece = CURRENT_PIECE.get()
        if not self.enabled(room):
            if piece and piece.recovery:
                raise RuntimeError("没有可核对的原发送记录")
            return 0
        if self.m.database.in_transaction:
            raise RuntimeError("发送记录还在其他事务里，不能先发后记")
        self.m.transcript.rollover()  # 单独提交初始化；后续写尝试失败，不能回滚聊天状态却留下内存缓存。
        with self.m.transaction() as db:
            gen = self.generation(db, room)
            if piece:
                rows = db.execute("""SELECT a.account,a.room,a.generation,a.kind,a.source_id,a.body,a.state,
                    p.revision,p.purpose FROM reply_piece_attempts p JOIN outbound_attempts a ON a.id=p.attempt_id
                    WHERE operation=? AND ordinal=?""", (piece.operation,piece.ordinal)).fetchall()
                budget = CURRENT.get()
                revision = budget.revision if budget else 0
                purpose = DELIVERY_PURPOSE.get()
                scope = (self.m.account,room,gen,kind,source_id,str(body))
                if piece.recovery:
                    if not source_id:
                        raise RuntimeError("原问题编号无法核对")
                    if not piece.retry:
                        prior = db.execute("""SELECT a.account,a.room,a.generation,a.kind,a.source_id,a.state,
                            p.revision,p.purpose FROM reply_piece_attempts p JOIN outbound_attempts a ON a.id=p.attempt_id
                            WHERE operation=? AND ordinal=?""", (piece.operation,piece.ordinal-1)).fetchall()
                        good = [r for r in prior if r[5] != "not_submitted"]
                        if len(good)==1 and tuple(good[0][:5])==scope[:5] and good[0][5]=='unknown':
                            raise PreviousPiecePending("上段的本次回执还未记账")
                        if (len(good) != 1 or tuple(good[0][:5]) != scope[:5] or
                            good[0][5] not in ("submitted","observed") or tuple(good[0][6:]) != (revision,purpose)):
                            raise RuntimeError("原回复的上一段缺少本次提交凭证")
                if (piece.retry and not rows or
                    any(tuple(r[:6]) != scope or r[6] != "not_submitted" or tuple(r[7:]) != (revision,purpose) for r in rows)):
                    raise RuntimeError("不能确认该段之前未提交")
            attempt = db.execute("""INSERT INTO outbound_attempts(account,room,generation,kind,source_id,body,state,created_at)
                VALUES(?,?,?,?,?,?,'unknown',?)""", (self.m.account, room, gen, kind, source_id, str(body),
                                                     iso_utc(self.m.now()))).lastrowid
            if piece:
                db.execute("INSERT INTO reply_piece_attempts VALUES(?,?,?,?,?)", (attempt,piece.operation,piece.ordinal,revision,purpose))
            return attempt

    def finish(self, attempt, result, *, session_id=""):
        if not attempt:
            return
        token = voice_token(result.client_message_id) if isinstance(result, VoiceSubmission) else ""
        state = "submitted" if result else ("not_submitted" if isinstance(result, TextNotSubmitted) else "unknown")
        with self.m.transaction() as db:
            row = db.execute("SELECT * FROM outbound_attempts WHERE account=? AND id=?", (self.m.account,attempt)).fetchone()
            if not row:
                return
            db.execute("UPDATE outbound_attempts SET state=?,client_id=? WHERE id=? AND state<>'observed'",
                       (state, token, attempt))
            if isinstance(result, IdentifiedSubmission) and result.kind == row["kind"]:
                number = native_key(result.native_message_id)
                if number:
                    db.execute("UPDATE outbound_attempts SET provider_id=? WHERE id=?",(number,attempt))
                    self.link_observation(db, row["room"], number)
            if token:
                self._link_voice(db, row["room"], row["generation"], token)
        if isinstance(result, PendingText):
            if not result:
                result.on_confirmation(lambda: self.finish(attempt, True))
            if session_id and result.server_ack_path:
                result.on_server_confirmation(
                    lambda number: self.record_server_confirmed_text(attempt, number, result.content, session_id))

    def record_server_confirmed_text(self, attempt, number, text, session_id):
        """微信写入服务器号后，把本次已确认的群文字送入原有聊天记录入口。"""
        self.m.transcript.rollover()
        with self.m.transaction() as db:
            row = db.execute("""SELECT room,body,generation,provider_id FROM outbound_attempts
                WHERE id=? AND account=? AND kind='text'""", (attempt, self.m.account)).fetchone()
            if not row or not self.enabled(row["room"]) or not row["body"]:
                return
            room = row["room"]
            if row["generation"] != self.generation(db, room) or row["provider_id"] not in ("", number):
                return
            db.execute("UPDATE outbound_attempts SET provider_id=? WHERE id=?", (number, attempt))
            self.m.record(Message(text, room, sender_id=self.m.account, is_group=True, is_self=True,
                                  session_id=session_id, data={"native_message_id": number}))
            self.link_observation(db, room, number)

    def observe(self, db, room, kind, sender, number, event="", path="", md5=""):
        """返回 (标准真号, 首次出现, 属于当前上下文)。"""
        number = native_key(number)
        key = "id:" + number if number else event
        if not key:
            # 这只是无号观察的本地行键，永不作为微信编号；没有重放凭证时不猜是否同一条。
            key = "unkeyed:" + uuid4().hex
        gen = self.generation(db, room)
        prior = db.execute("SELECT * FROM observed_events WHERE account=? AND room=? AND event_key=?",
                           (self.m.account,room,key)).fetchone()
        if prior:
            current = prior["generation"] == gen and prior["kind"] == kind and prior["sender"] == sender
            if current and path:
                db.execute("UPDATE observed_events SET path=?,md5=? WHERE id=?", (str(path), md5, prior["id"]))
            return number, False, current
        same_event = db.execute("""SELECT * FROM observed_events WHERE account=? AND room=? AND event_key=?""",
                                (self.m.account,room,event)).fetchone() if number and event else None
        if same_event:
            # 只有来源自己提供的同一事件键，才能把无号行补成有号。清空前的行不能回到新上下文。
            db.execute("UPDATE observed_events SET event_key=?,native_id=? WHERE id=?", (key,number,same_event["id"]))
            if same_event["generation"] != gen:
                return number, False, False
            if path:
                db.execute("UPDATE observed_events SET path=?,md5=? WHERE id=?", (str(path),md5,same_event["id"]))
        else:
            if not number and event:
                identified = db.execute("""SELECT generation,kind,sender FROM observed_events WHERE account=? AND room=?
                    AND local_event=? AND native_id<>'' LIMIT 1""", (self.m.account, room, event)).fetchone()
                if identified:
                    return "", False, tuple(identified) == (gen, kind, sender)
            db.execute("""INSERT INTO observed_events(account,room,generation,event_key,local_event,native_id,kind,sender,path,md5,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (self.m.account, room, gen, key, event, number, kind, sender, str(path),
                                                 md5, iso_utc(self.m.now())))
        if kind == "image" and path:
            # 保留消息编号；可重开的文件与原本图片索引一样只留最近的有限份。
            from ..recent_images import GROUP_IMAGES_PER_ROOM, SENT_IMAGES_PER_ROOM
            own = sender == self.m.account
            limit = SENT_IMAGES_PER_ROOM if own else GROUP_IMAGES_PER_ROOM
            db.execute("""UPDATE observed_events SET path='',md5='' WHERE account=? AND room=? AND kind='image'
                AND path<>'' AND (sender=?)=? AND id NOT IN (SELECT id FROM observed_events WHERE
                account=? AND room=? AND kind='image' AND path<>'' AND (sender=?)=? ORDER BY id DESC LIMIT ?)""",
                (self.m.account,room,self.m.account,own,self.m.account,room,self.m.account,own,limit))
        if number:
            self.link_observation(db,room,number)
        return number, True, True

    def link_observation(self, db, room, number):
        if not number:
            return
        key = self.m.account,room
        obs = db.execute("SELECT * FROM observed_events WHERE account=? AND room=? AND event_key=?",
                         (*key,"id:"+number)).fetchone()
        if not obs or obs["sender"] != self.m.account or obs["generation"] != self.generation(db,room):
            return
        claims = db.execute("""SELECT * FROM outbound_attempts WHERE account=? AND room=? AND generation=?
            AND provider_id=?""", (*key,obs["generation"],number)).fetchall()
        if not claims:
            return
        unique = len(claims) == 1 and obs["kind"] == claims[0]["kind"]
        for claim in claims:
            db.execute("UPDATE outbound_attempts SET native_id=?,state=? WHERE id=?",
                       (number if unique else "", "observed" if unique else "conflict", claim["id"]))
        db.execute("""UPDATE messages SET bot_generated=?,reply_to=? WHERE account=? AND room=?
            AND context_message_id=? AND is_self=1 AND sender_id=?""",
            (int(unique),claims[0]["source_id"] if unique else 0,*key,number,self.m.account))

    def image_seen(self, room, sender, number, path, md5):
        if self.enabled(room) and sender == self.m.account and native_key(number):
            with self.m.transaction() as db:
                self.observe(db, room, "image", sender, number, path=path, md5=md5)

    def confirmed_image(self, room, number, source):
        return source is not None and self._confirmed_image(room, number, source)

    def authored_image(self, room, number):
        """A confirmed bot send; a locally readable picture or the account ID alone is not authorship."""
        return self._confirmed_image(room, number, None)

    def _confirmed_image(self, room, number, source):
        number = native_key(number)
        if not self.enabled(room) or not number:
            return False
        with self.m.transaction() as db:
            gen = self.generation(db,room)
            return bool(db.execute("""SELECT 1 FROM outbound_attempts WHERE account=? AND room=? AND kind='image'
                AND generation=? AND provider_id=? AND native_id=? AND state='observed' AND (? IS NULL OR source_id=?)""",
                (self.m.account,room,gen,number,number,source,source)).fetchone())

    def observed_image(self, room, number, *, require_path=True):
        with self.m.transaction() as db:
            gen = self.generation(db, room)
            return db.execute("""SELECT *,event_key AS key FROM observed_events WHERE account=? AND room=?
                AND generation=? AND event_key=? AND kind='image' AND (?=0 OR path<>'')""",
                (self.m.account, room, gen, "id:" + native_key(number), int(require_path))).fetchone()

    def voice_reference(self, db, room, quote):
        number, token = native_key(quote.get("svrid")), voice_token(quote.get("voice_client_id"))
        if (not number or not token or str(quote.get("ref_type")) != "34" or
                quote.get("chatusr") != self.m.account or quote.get("fromusr") not in (None,"",room,self.m.account)):
            return
        gen = self.generation(db, room)
        old = db.execute("SELECT * FROM observed_events WHERE account=? AND room=? AND event_key=?",
                         (self.m.account,room,"id:"+number)).fetchone()
        if old and (old["generation"] != gen or old["kind"] != "voice" or old["sender"] != self.m.account):
            return
        self.observe(db, room, "voice", self.m.account, number)
        db.execute("INSERT OR IGNORE INTO observed_voice_refs VALUES(?,?,?,?,?)",
                   (self.m.account,room,gen,token,number))
        # 一个号码被另一张请求凭证认领时，也要撤销早到的错误归属。
        for claim, in db.execute("""SELECT client_id FROM observed_voice_refs WHERE account=? AND room=?
                AND generation=? AND native_id=?""", (self.m.account,room,gen,number)).fetchall():
            self._link_voice(db, room, gen, claim)

    def _link_voice(self, db, room, gen, token):
        if gen != self.generation(db, room):
            return
        key = self.m.account, room, gen
        attempts = db.execute("""SELECT * FROM outbound_attempts WHERE account=? AND room=? AND generation=?
            AND kind='voice' AND client_id=?""", (*key,token)).fetchall()
        refs = db.execute("""SELECT native_id FROM observed_voice_refs WHERE account=? AND room=? AND generation=?
            AND client_id=?""", (*key,token)).fetchall()
        if not attempts or not refs:
            return
        number = refs[0][0]
        others = db.execute("""SELECT count(*) FROM observed_voice_refs WHERE account=? AND room=? AND generation=?
            AND native_id=?""", (*key,number)).fetchone()[0]
        if len(attempts) != 1 or len(refs) != 1 or others != 1:
            for row in attempts:
                if row["native_id"]:
                    record = db.execute("""SELECT id FROM messages WHERE account=? AND room=? AND
                        context_message_id=? AND session_id='observed-voice'""", (*key[:2],row["native_id"])).fetchone()
                    if record:
                        db.execute("UPDATE messages SET reply_to=0 WHERE account=? AND room=? AND reply_to=?",
                                   (*key[:2],record["id"]))
                        db.execute("""UPDATE messages SET text='',bot_generated=0,reply_to=0 WHERE id=?""",(record["id"],))
                db.execute("UPDATE outbound_attempts SET native_id='',state='conflict' WHERE id=?", (row["id"],))
            return
        row = attempts[0]
        db.execute("UPDATE outbound_attempts SET native_id=?,state='observed' WHERE id=?", (number,row["id"]))
        if row["body"]:
            db.execute("""INSERT OR IGNORE INTO messages(account,room,sender_id,text,received_at,session_id,sequence,
                is_self,bot_generated,context_message_id,context_kind,reply_to) VALUES(?,?,?,?,?,'observed-voice',0,1,1,?,'voice',?)""",
                (self.m.account,room,self.m.account,row["body"],iso_utc(self.m.now()),number,row["source_id"]))
