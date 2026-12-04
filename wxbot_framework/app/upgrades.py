"""本机私有资料修订与启动公告；公开代码不包含实际群、人物及维护者资料。"""
from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path

from ..storage.database import backup_database
from ..memory.knowledge import KINDS, sanitized
from ..conversation.correction_lookup import NICKNAME_DENIAL
from ..conversation.members import MemberError, name_key, parse_aliases

logger = logging.getLogger("Upgrade")


def read_upgrade(knowledge, path):
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or data.get("account") != knowledge.account:
        raise MemberError("资料修订文件的机器人账号不匹配")
    upgrade_id, room = data.get("id"), data.get("room")
    sanitized(upgrade_id, 80)
    knowledge._room(room)
    profiles, moves, removed = data.get("profiles", []), data.get("moves", []), data.get("remove_aliases", {})
    if not isinstance(profiles, list) or not isinstance(moves, list) or not isinstance(removed, dict):
        raise MemberError("资料修订文件结构不正确")
    names = set()
    for profile in profiles:
        name = name_key(profile["name"])
        if name in names:
            raise MemberError("资料修订人物重复")
        names.add(name)
        for alias in profile.get("aliases", []):
            name_key(alias)
        for memory in profile.get("memories", []):
            memory["key"] = sanitized(memory["key"], 80)
            memory["content"] = sanitized(memory["content"])
            if memory.get("kind", "人工确认") not in KINDS:
                raise MemberError("资料修订类别不正确")
            tags = memory.get("tags", [])
            if not isinstance(tags, list) or len(tags) > 10:
                raise MemberError("资料修订标签应为不超过十项的列表")
            memory["tags"] = [sanitized(tag, 40) for tag in tags]
    for person, aliases in removed.items():
        name_key(person)
        if not isinstance(aliases, list):
            raise MemberError("移除别名必须为列表")
        for alias in aliases:
            name_key(alias)
    for move in moves:
        name_key(move["from"])
        name_key(move["to"])
        if not isinstance(move.get("slots"), list):
            raise MemberError("迁移主题必须为列表")
        for slot in move["slots"]:
            sanitized(slot, 80)
    denials = data.get("nickname_denials", [])
    if not isinstance(denials, list):
        raise MemberError("称呼纠错应为列表")
    for row in denials:
        if (not isinstance(row, dict) or not isinstance(row.get("wxid"), str)
                or not row["wxid"].startswith("wxid_") or not isinstance(row.get("person_key"), str)
                or not row["person_key"].startswith("person:") or type(row.get("message_id")) is not int
                or row["message_id"] <= 0 or not isinstance(row.get("aliases"), list) or not row["aliases"]):
            raise MemberError("称呼纠错缺少已确认的人物、群消息编号或称呼")
        for alias in row["aliases"]:
            name_key(alias)
        try:
            row["effective_on"] = date.fromisoformat(row["effective_on"]).isoformat()
        except (KeyError, TypeError, ValueError) as error:
            raise MemberError("称呼纠错需要有效日期") from error
    return data


def _legacy_removals(db, account, room, marker, removed):
    # 旧审计未记录修订 ID，用同一数据库内该次启动的记账区间找实际执行记录。
    previous_at = db.execute("SELECT MAX(applied_at) FROM applied_upgrades WHERE account=? AND rowid<?",
                             (account, marker["rowid"])).fetchone()[0] or ""
    edits = db.execute("""SELECT previous,replacement FROM knowledge_entity_edits
        WHERE account=? AND room=? AND editor='local-upgrade' AND action='remove-aliases'
        AND edited_at>? AND edited_at<=?""", (account, room, previous_at, marker["applied_at"]))
    resolved = set()
    for edit in edits:
        before = json.loads(edit["previous"])
        names = {name_key(before["name"]), *parse_aliases(before["aliases"])}
        retained = set(json.loads(edit["replacement"]))
        resolved.update(person for person, aliases in removed.items()
                        if name_key(person) in names and not retained.intersection(aliases))
    return resolved


def _resolve_removals(knowledge, room, pending):
    if not pending:
        return {}
    people = [row for row in knowledge._entities(room) if row["entity_key"].startswith("person:")]
    aliases_by_id = {row["id"]: set(parse_aliases(row["aliases"])) for row in people}
    targets = {}
    for person, aliases in pending.items():
        entity = knowledge.resolve_person(room, person)
        if entity is None or name_key(entity["name"]) in aliases:
            continue
        missing = aliases - aliases_by_id[entity["id"]]
        # 旧档可能仍挂着这个别名，种子新建的同名档案不能替它完成修订。
        if any(other_id != entity["id"] and missing & other_aliases
               for other_id, other_aliases in aliases_by_id.items()):
            continue
        targets[person] = entity, aliases
    return targets


def _remove_aliases(knowledge, room, targets):
    for entity, aliases in targets.values():
        knowledge.block_person_aliases(room, entity["id"], aliases)


def _apply_nickname_denials(knowledge, data):
    room = data["room"]
    pending = 0
    with knowledge.lock:
        db = knowledge.connection()
        ready = []
        for row in data.get("nickname_denials", []):
            people = db.execute("""SELECT * FROM knowledge_entities WHERE account=? AND room=?
                AND (wxid=? OR (entity_key=? AND wxid IS NULL))""",
                                (knowledge.account, room, row["wxid"], row["person_key"])).fetchall()
            if len(people) != 1 or name_key(people[0]["name"]) in {name_key(alias) for alias in row["aliases"]}:
                pending += 1
                continue
            ready.append((row, people[0]))
        if any({name_key(alias) for alias in row["aliases"]} - knowledge.blocked_aliases(entity["id"])
               for row, entity in ready):
            backup_database(db, knowledge.members.path, "before-nickname-fix")
        with knowledge.members.transaction():
            for row, entity in ready:
                message = db.execute("""SELECT text FROM messages WHERE account=? AND room=? AND id=?
                    AND sender_id=? AND bot_generated=0 AND context_kind<>'forwarded'""",
                                     (knowledge.account, room, row["message_id"], row["wxid"])).fetchone()
                exact = max((name_key(alias) for alias in row["aliases"]
                             if message and name_key(alias) in message["text"].casefold()), key=len, default="")
                for alias in row["aliases"]:
                    object_key = name_key(alias)
                    from_speaker = object_key == exact
                    source = {"消息编号": row["message_id"], "类型": "本人" if from_speaker else "维护者确认",
                              "正文": message["text"] if from_speaker else "由维护者确认停用这个称呼。"}
                    statement = (f"{entity['name']}本人不接受‘{alias}’这个称呼。" if from_speaker
                                 else f"本群已确认停用‘{alias}’作为{entity['name']}的称呼。")
                    fields = dict(scope="本群", subject_key="member:" + row["wxid"], subject=entity["name"],
                                  relation=NICKNAME_DENIAL, object_key=object_key, kind="状态", statement=statement,
                                  names=(entity["name"],), phrases=(f"{alias}是谁",), effective_on=row["effective_on"],
                                  observed_on=row["effective_on"], source=source)
                    knowledge.confirm_nickname_denial(room, entity, fields, row["message_id"])
    return pending


def apply_upgrade(knowledge, path, *, seed_path=None):
    data = read_upgrade(knowledge, path)
    changed, pending = _apply_upgrade(knowledge, data)
    denied_pending = _apply_nickname_denials(knowledge, data) if data.get("nickname_denials") else 0
    if seed_path is not None:
        knowledge.import_seed(seed_path)
        if pending:
            repaired, pending = _apply_upgrade(knowledge, data)
            changed = changed or repaired
        if denied_pending:
            denied_pending = _apply_nickname_denials(knowledge, data)
    if pending or denied_pending:
        logger.warning("资料修订 %s 仍有称呼归属待确认（别名 %d，否认 %d）", data["id"], pending, denied_pending)
    return changed


def _apply_upgrade(knowledge, data):
    upgrade_id, room = data["id"], data["room"]
    profiles, moves = data.get("profiles", []), data.get("moves", [])
    removed = {person: {name_key(alias) for alias in aliases}
               for person, aliases in data.get("remove_aliases", {}).items() if aliases}
    key = knowledge.account, upgrade_id
    with knowledge.lock:
        db = knowledge.connection()
        marker = db.execute("SELECT rowid,applied_at FROM applied_upgrades WHERE account=? AND upgrade_id=?",
                            key).fetchone()
        progress = db.execute("SELECT resolved FROM upgrade_alias_progress WHERE account=? AND upgrade_id=?",
                              key).fetchone()
        if marker and (progress or not removed):
            return False, 0
        if progress:
            resolved = set(json.loads(progress["resolved"]))
        elif marker:
            resolved = _legacy_removals(db, knowledge.account, room, marker, removed)
        else:
            resolved = set()
        pending = {person: aliases for person, aliases in removed.items() if person not in resolved}
        targets = _resolve_removals(knowledge, room, pending)
        apply_payload = marker is None and progress is None
        if not targets and (progress or (apply_payload and pending and not (profiles or moves))):
            return False, len(pending)
        if targets or apply_payload:
            backup_database(db, knowledge.members.path, "before-profile-fix")
        with db:
            _remove_aliases(knowledge, room, targets)
            affected = {entity["id"] for entity, _ in targets.values()}
            resolved.update(targets)
            if apply_payload:
                _apply_profiles(knowledge, db, room, profiles)
                if profiles and pending.keys() - resolved:
                    new_targets = _resolve_removals(knowledge, room,
                                                    {person: aliases for person, aliases in pending.items()
                                                     if person not in resolved})
                    _remove_aliases(knowledge, room, new_targets)
                    affected.update(entity["id"] for entity, _ in new_targets.values())
                    resolved.update(new_targets)
                _apply_memories(knowledge, db, room, upgrade_id, profiles, moves)
            for entity_id in affected:
                knowledge.suppress_nickname_memories(entity_id, "local-upgrade")
            pending_count = len(removed.keys() - resolved)
            if removed:
                db.execute("""INSERT INTO upgrade_alias_progress VALUES(?,?,?)
                    ON CONFLICT(account,upgrade_id) DO UPDATE SET resolved=excluded.resolved""",
                           (*key, json.dumps(sorted(resolved), ensure_ascii=False)))
            if pending_count:
                db.execute("DELETE FROM applied_upgrades WHERE account=? AND upgrade_id=?", key)
            elif marker is None:
                db.execute("INSERT INTO applied_upgrades VALUES(?,?,?)", (*key, knowledge.now()))
        return apply_payload or bool(targets), pending_count


def _apply_profiles(knowledge, db, room, profiles):
    for profile in profiles:
        key = "person:" + name_key(profile["name"])
        aliases = {name_key(a) for a in profile.get("aliases", [])}
        existing = db.execute("SELECT id FROM knowledge_entities WHERE account=? AND room=? AND entity_key=?",
                              (knowledge.account, room, key)).fetchone()
        if existing:
            aliases.difference_update(knowledge.blocked_aliases(existing["id"]))
        knowledge.assert_person_names(room, profile["name"], aliases, existing["id"] if existing else None)
        db.execute("""INSERT INTO knowledge_entities(account,room,entity_key,name,aliases,pinned,aliases_manual)
            VALUES(?,?,?,?,?,1,1) ON CONFLICT(account,room,entity_key) DO UPDATE SET
            aliases=excluded.aliases,pinned=1,aliases_manual=1""",
                   (knowledge.account, room, key, profile["name"], json.dumps(sorted(aliases), ensure_ascii=False)))


def _apply_memories(knowledge, db, room, upgrade_id, profiles, moves):
    for move in moves:
        source, target = knowledge.find_person(room, move["from"]), knowledge.find_person(room, move["to"])
        for slot in move["slots"]:
            item = db.execute("SELECT * FROM knowledge_items WHERE entity_id=? AND epoch=? AND slot=?",
                              (source["id"], source["epoch"], slot)).fetchone()
            if not item:
                continue
            content = item["content"].replace(source["name"], target["name"])
            if knowledge.blocked_nickname_in(target["id"], content):
                raise MemberError("迁移目标仍有这项称呼纠错，请先核对资料归属")
            db.execute("UPDATE knowledge_items SET entity_id=?,epoch=?,content=?,manual=1,revision=revision+1,updated_at=? WHERE id=?",
                       (target["id"], target["epoch"], content, knowledge.now(), item["id"]))
            knowledge.entity_audit(room, target["id"], "local-upgrade", "move-memory", dict(item),
                                   {"item_id": item["id"], "content": content})
    for profile in profiles:
        entity = knowledge.find_person(room, profile["name"])
        for memory in profile.get("memories", []):
            if knowledge.blocked_nickname_in(entity["id"], memory["content"]):
                continue
            old = db.execute("SELECT * FROM knowledge_items WHERE entity_id=? AND epoch=? AND slot=?",
                             (entity["id"], entity["epoch"], memory["key"])).fetchone()
            db.execute("""INSERT INTO knowledge_items(account,room,entity_id,slot,kind,content,tags,manual,updated_at,epoch)
                VALUES(?,?,?,?,?,?,?,1,?,?) ON CONFLICT(account,room,entity_id,epoch,slot) DO UPDATE SET
                kind=excluded.kind,content=excluded.content,tags=excluded.tags,manual=1,
                revision=knowledge_items.revision+1,updated_at=excluded.updated_at""",
                       (knowledge.account, room, entity["id"], memory["key"], memory.get("kind", "人工确认"),
                        memory["content"], json.dumps(memory["tags"], ensure_ascii=False), knowledge.now(), entity["epoch"]))
            item_id = db.execute("SELECT id FROM knowledge_items WHERE entity_id=? AND epoch=? AND slot=?",
                                 (entity["id"], entity["epoch"], memory["key"])).fetchone()[0]
            db.execute("INSERT OR IGNORE INTO knowledge_sources VALUES(?,?,NULL,NULL,?)",
                       (item_id, "owner-upgrade:" + upgrade_id, knowledge.now()))
            knowledge.entity_audit(room, entity["id"], "local-upgrade", "owner-confirmed",
                                   dict(old) if old else {}, memory)
