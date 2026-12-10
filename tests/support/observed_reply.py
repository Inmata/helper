"""A test that means 'really said' supplies both the receipt's ID and the observed group message."""
from itertools import count
from wxbot_framework.messaging.message import IdentifiedSubmission, Message

_numbers = count(1000000000000)

def observed_reply(members, room, text, *, source_id=0, voice_id=""):
    number = str(voice_id or next(_numbers))
    kind = "voice" if voice_id else "text"
    attempt = members.outbound.prepare(room,kind,text,source_id)
    members.outbound.finish(attempt,IdentifiedSubmission(kind,number))
    previous = members.connection().execute("""SELECT session_id FROM messages WHERE account=? AND room=?
        AND (?=0 OR id=?) ORDER BY id DESC LIMIT 1""", (members.account,room,source_id,source_id)).fetchone()
    return members.record(Message(text,room,sender_id=members.account,is_group=True,is_self=True,
                                  session_id=previous[0] if previous else "observed-fixture",sequence=next(_numbers),
                                  data={"native_message_id":number,"context_kind":kind if voice_id else ""}))
