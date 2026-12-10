"""Remember only source numbers for delivery guards, not a second copy of frozen evidence."""
from .outbound import native_key


def bind_sources(budget, members, snapshot, evidence, selected=()):
    if budget is None:
        return
    numbers, ids = set(), set()
    missing = False
    for row in (*snapshot.messages,*snapshot.group_messages,*snapshot.history):
        if not isinstance(row,dict):continue
        number = native_key(row.get("context_message_id"))
        if number:numbers.add(number)
        elif type(row.get("id")) is int:ids.add(row["id"])
        elif row.get("text"):missing = True
    records = getattr(evidence,"records",None)
    material = list(records.values()) if isinstance(records,dict) else []
    material.extend(r for r in selected if isinstance(r,dict))
    for row in material:
        origins = list(row.get("原始消息") or ())
        if row.get("消息编号"):origins.append(row["消息编号"])
        for value in origins:
            if type(value) is int and value>0:ids.add(value)
            else:missing=True
        if row.get("类别") in ("群聊原话","本人原话","群友原话","转发材料") and not origins:missing=True
    if ids:
        if not callable(getattr(members,"transaction",None)):
            missing = True
        else:
            with members.transaction() as db:
                ordered = sorted(ids)
                for i in range(0,len(ordered),150):
                    batch = ordered[i:i+150]
                    marks = ",".join("?" for _ in batch)
                    found = db.execute("SELECT context_message_id FROM messages WHERE account=? AND room=? AND id IN ("+
                                       marks+")",(members.account,snapshot.room,*batch)).fetchall()
                    bound = [native_key(r[0]) for r in found]
                    numbers.update(filter(None,bound))
                    if len(bound)!=len(batch) or not all(bound):missing=True
    with budget.lock:
        budget.recovery_sources.update(numbers)
        budget.unmapped_evidence |= missing

