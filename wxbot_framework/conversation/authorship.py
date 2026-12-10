"""聊天内容属于本账号，不足以证明是机器人自动发送。"""
BOT, ACCOUNT, MEMBER = "机器人", "本账号（无法区分手发或机器人）", "群友"

def author_role(row):
    if row.get("bot_generated"):
        return BOT
    return ACCOUNT if row.get("is_self") else MEMBER

def quote_role(members, room, raw, anchor):
    if members.account not in (raw.get("chatusr"),raw.get("fromusr")):
        return MEMBER
    from .outbound import native_key
    number = native_key(raw.get("svrid"))
    if number:
        rows = members.recent_rows(room,reference=(number,""),before_id=anchor,context=True,
                                   include_bot=True,include_commands=True,limit=1)
        if (rows and str(rows[0].get("context_message_id") or "") == number and
                rows[0].get("sender_id") == members.account and rows[0].get("bot_generated")):
            return BOT
    return ACCOUNT
