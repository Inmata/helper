"""一次艾特可见的消息集合。概况、统计、选样与回读共用相同的 SQL 范围。"""
from datetime import date, datetime, time, timedelta

from ..commands import effective_text
from ..timeutil import BEIJING, iso_utc
from .context_tools import ContextToolError


def calendar_bound(value, *, end=False):
    if value is None:
        return None
    try:
        day = date.fromisoformat(value)
        return datetime.combine(day + timedelta(days=int(end)), time.min, BEIJING)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ContextToolError("日期应为 YYYY-MM-DD") from exc


def number(value, maximum, *, minimum=1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ContextToolError("数量超出允许范围")
    return value


class HistoryQuery:
    def __init__(self, members, snapshot, *, sender=None, speaker="member", since=None, until=None,
                 recent=None, firsthand=False, keywords=(), narrow_since=None, narrow_until=None, within_sender=None,
                 match_limit=None, message_kind="chat"):
        self.members = members
        sql = """SELECT * FROM messages WHERE account=? AND room=? AND id<?
            AND id>(SELECT context_floor FROM chat_buffers WHERE account=? AND room=?)"""
        values = [members.account, snapshot.room, snapshot.anchor_id, members.account, snapshot.room]
        if speaker == "member":
            sql += " AND is_self=0 AND bot_generated=0 AND sender_id<>?"
            values.append(members.account)
        elif speaker == "bot":
            sql += " AND bot_generated=1 AND sender_id=?"
            values.append(members.account)
        elif speaker != "any":
            raise ContextToolError("发言类型无效")
        if sender is not None:
            sql += " AND sender_id=?"
            values.append(sender)
        if firsthand:
            sql += " AND context_kind<>'forwarded' AND text NOT LIKE '[合并转发]%'"
        if since is not None:
            sql += " AND replace(received_at,'+00:00','Z')>=?"
            values.append(iso_utc(since))
        if until is not None:
            sql += " AND replace(received_at,'+00:00','Z')<?"
            values.append(iso_utc(until))
        conditions = {"chat": "is_conversation_text(text)=1", "commands": "is_conversation_text(text)=2",
                      "all": "is_conversation_text(text)>0"}
        if message_kind not in conditions:
            raise ContextToolError("发言类型无效")
        sql += " AND " + conditions[message_kind]
        if recent is not None:
            sql += " ORDER BY id DESC LIMIT ?"
            values.append(number(recent, 5000))
        self.cte = "WITH allowed AS (" + sql + "), matched AS (SELECT * FROM allowed WHERE 1"
        if within_sender is not None:
            self.cte += " AND sender_id=?"
            values.append(within_sender)
        for boundary, op in ((narrow_since, ">="), (narrow_until, "<")):
            if boundary is not None:
                self.cte += " AND replace(received_at,'+00:00','Z')" + op + "?"
                values.append(iso_utc(boundary))
        if keywords:
            if (not isinstance(keywords, (list, tuple)) or len(keywords) > 8 or
                    any(not isinstance(w, str) or not 1 <= len(w.strip()) <= 80 for w in keywords)):
                raise ContextToolError("关键词无效")
            self.cte += " AND (" + " OR ".join("instr(lower(text),lower(?))>0" for _ in keywords) + ")"
            values.extend(w.strip() for w in keywords)
        if match_limit is not None:
            self.cte += " ORDER BY id DESC LIMIT ?"
            values.append(number(match_limit, 5000))
        self.cte += ") "
        self.values = values
        self.message_kind = message_kind

    def rows(self, query, *values):
        with self.members.database.lock:
            db = self.members.connection()
            db.create_function("is_conversation_text", 1, _effective, deterministic=True)
            return [dict(row) for row in db.execute(self.cte + query, (*self.values, *values))]

    def distribution(self):
        return {r["day"]: r["n"] for r in self.rows("""SELECT date(received_at,'+8 hours') day,
            count(*) n FROM matched GROUP BY day ORDER BY day""")}

    def ranking(self, ranks):
        return self.rows("""SELECT * FROM (SELECT sender_id,count(*) n,
            dense_rank() OVER (ORDER BY count(*) DESC) place FROM matched GROUP BY sender_id)
            WHERE place<=? ORDER BY place,sender_id""", number(ranks, 100))

    def page(self, order, limit, offset):
        number(limit, 100)
        number(offset, 2**31-1, minimum=0)
        if order == "spread":
            # 各日期先各取一句；再从各日期取第二句。日期多于页面容量时均匀覆盖两端。
            query = """, day_slots AS (SELECT *,date(received_at,'+8 hours') day,ntile(?) OVER (
                PARTITION BY date(received_at,'+8 hours') ORDER BY id) section FROM matched),
                positions AS (SELECT *,row_number() OVER (PARTITION BY day,section ORDER BY id) pos FROM day_slots),
                ordered AS (SELECT *,row_number() OVER (PARTITION BY day ORDER BY pos,section) within_day FROM positions),
                slots AS (SELECT *,ntile(?) OVER (PARTITION BY within_day ORDER BY day,id) bucket FROM ordered),
                ranked AS (SELECT *,row_number() OVER (PARTITION BY within_day,bucket
                    ORDER BY CASE WHEN bucket=? THEN -id ELSE id END) depth FROM slots)
                SELECT * FROM ranked ORDER BY within_day,depth,bucket,id LIMIT ? OFFSET ?"""
            return self.rows(query, limit, limit, limit, limit, offset)
        if order not in ("latest", "earliest"):
            raise ContextToolError("排序无效")
        return self.rows("SELECT * FROM matched ORDER BY id " + ("DESC" if order == "latest" else "ASC") +
                         " LIMIT ? OFFSET ?", limit, offset)


def _effective(text):
    if effective_text(text):
        return 1
    return 2 if text.strip() and "WXBOT_" not in text else 0
