"""聊天内容属于本账号，不足以证明是机器人自动发送。"""
BOT, ACCOUNT, MEMBER = "机器人", "本账号（无法区分手发或机器人）", "群友"

def author_role(row):
    if row.get("bot_generated"):
        return BOT
    return ACCOUNT if row.get("is_self") else MEMBER

def local_quote(room, raw):
    return not any(isinstance(x, str) and x.endswith("@chatroom") and x != room
                   for x in (raw.get("fromusr"), raw.get("chatusr")))


def bot_quotation(members, room, raw, anchor):
    """Return a verified bot message, never the text embedded by the sender."""
    from .outbound import native_key
    number = native_key(raw.get("svrid"))
    if (not number or not anchor or not local_quote(room, raw)
            or raw.get("chatusr") not in (members.account, room, None, "")):
        return None
    kind = str(raw.get("ref_type"))
    if kind == "3":
        if members.outbound.authored_image(room, number):
            return {"context_kind": "image", "context_message_id": number}
        return None
    # An incoming quote can be the first observation of a voice send. The
    # ledger inserts its transcript after the anchor in the same transaction.
    rows = members.recent_rows(room, reference=(number, ""), before_id=None if kind == "34" else anchor,
                               context=True, include_bot=True, include_commands=True, firsthand=True, limit=1)
    if not rows:
        return None
    row = rows[0]
    if (str(row.get("context_message_id") or "") != number or row.get("sender_id") != members.account
            or not row.get("bot_generated") or kind != "34" and not 0 < row.get("id", 0) < anchor):
        return None
    if kind == "34" and (row.get("session_id") != "observed-voice" or row.get("context_kind") != "voice"):
        return None
    return row


def quote_role(members, room, raw, anchor):
    if bot_quotation(members, room, raw, anchor):
        return BOT
    return ACCOUNT if members.account in (raw.get("chatusr"), raw.get("fromusr")) else MEMBER
