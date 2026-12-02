"""群消息入口和回复插件共用的冷处理有效期。"""
from time import time


FEATURE = "mention_cold_reply"


def member_active(entries, sender, *, now=None):
    entry = (entries or {}).get(sender)
    return bool(entry and entry["until"] > (time() if now is None else now))


def active(room_state, message, *, now=None):
    return (room_state is not None and message.is_group and not message.is_self
            and member_active(room_state.get(message.chat_id, FEATURE), message.sender_id, now=now))
