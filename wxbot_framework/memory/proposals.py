"""实验：同一模型调用附带合并/改口建议；写库前再次核对主体、时间与原文。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date

_OPERATIONS = frozenset(("new", "same", "correct", "defer"))
_DATE = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)")
_DATE_SUFFIX = re.compile(r" \[(\d{4}-\d{2}-\d{2})\]$")
_CORRECTION = re.compile(r"更正|纠正|改[成到为]|说错|记错|写错|弄错|不是|不再|撤回|以.{1,60}为准")
_QUOTE_ONLY = re.compile(r"^\s*(?:引用|转述|转发|据说|听说|听人说|转自|搬运)\s*[:：]?")


@dataclass(frozen=True)
class Proposal:
    operation: str = "new"
    target: int | None = None
    date: str | None = None
    correction_evidence: str = ""


def _iso_day(stamp):
    if not isinstance(stamp, str) or not _DATE.fullmatch(stamp):
        return None
    try:
        return date.fromisoformat(stamp).isoformat()
    except ValueError:
        return None


def event_date(slot, content):
    suffix = _DATE_SUFFIX.search(slot)
    if suffix:
        return _iso_day(suffix[1])
    # 旧存量没有结构化日期；从内容中只能采用唯一的明确 ISO 日期。
    stamps = {_iso_day(stamp) for stamp in _DATE.findall(content)} - {None}
    return next(iter(stamps)) if len(stamps) == 1 else None


def make_proposal(item, candidates):
    operation = item.get("operation", "new")
    target = item.get("target")
    stamp = item.get("event_date")
    evidence = item.get("correction_evidence", "")
    if (not isinstance(operation, str) or operation not in _OPERATIONS or
            (operation in ("same", "correct") and (type(target) is not int or target not in candidates)) or
            (stamp not in ("", None) and not _iso_day(stamp)) or
            (operation == "correct" and (not isinstance(evidence, str) or not 3 <= len(evidence.strip()) <= 120))):
        return Proposal("defer")
    return Proposal(operation, target, _iso_day(stamp), evidence if isinstance(evidence, str) else "")


def _canonical(value):
    return re.sub(r"[\W_]+", "", value.casefold())


def _as_dated_slot(slot, stamp):
    return _DATE_SUFFIX.sub("", slot)[:67].rstrip() + " [" + stamp + "]"


def _protected(db, entity, slot, content, sources):
    """历史来源不能把同一人的人工/遗忘资料借改名写回来；不把原文给模型。"""
    protected = db.execute("""SELECT i.slot,i.content,s.message_id FROM knowledge_items i
        LEFT JOIN knowledge_sources s ON s.item_id=i.id WHERE i.entity_id=? AND i.epoch=?
        AND (i.manual=1 OR i.status='forgotten' OR (i.status='archived' AND instr(i.slot,'#prior-')>0))""", (entity["id"], entity["epoch"]))
    ids = {source["id"] for source in sources}
    skey, ckey = _canonical(slot), _canonical(content)
    return any(row["message_id"] in ids or _canonical(row["slot"]) == skey
               or (ckey and _canonical(row["content"]) == ckey) for row in protected)


def _correction_allowed(db, target, entity, kind, content, sources, proposal):
    if target["status"] != "active" or content == target["content"]:
        return False
    old_id = db.execute("SELECT MAX(message_id) FROM knowledge_sources WHERE item_id=?", (target["id"],)).fetchone()[0]
    if old_id is None or any(source["id"] <= old_id for source in sources):
        return False
    cue = proposal.correction_evidence.strip()
    if not _CORRECTION.search(cue) or not any(cue in source["text"] for source in sources):
        return False
    if entity["entity_key"].startswith("group:"):
        return (kind not in ("群内玩笑", "存在争议") and target["kind"] not in ("群内玩笑", "存在争议")
                and proposal.date is not None)
    return bool(entity["wxid"] and kind == target["kind"] == "本人陈述"
                and all(source["sender_id"] == entity["wxid"] for source in sources))


def apply_proposal(knowledge, room, entity, slot, kind, content, tags, sources, expected_epoch, proposal):
    """调用方持外层事务；旧记录、来源、审计与学习游标一起进退。"""
    if proposal.operation == "defer" or not sources:
        return None
    db = knowledge.connection()
    entity = db.execute("SELECT * FROM knowledge_entities WHERE id=? AND account=? AND room=?",
                        (entity["id"], knowledge.account, room)).fetchone()
    if (not entity or entity["status"] != "active" or entity["epoch"] != expected_epoch
            or any(source["id"] <= entity["learning_floor"] for source in sources)
            or knowledge.blocked_nickname_in(entity["id"], content)):
        return None
    if kind != "群内玩笑" and all(_QUOTE_ONLY.search(source["text"]) for source in sources):
        return None
    if proposal.date and proposal.date not in content:
        # 日期也落进答案可见的内容，不单靠主题后缀。
        content = "(" + proposal.date + ") " + content
        if len(content) > 600:
            return None
    if _protected(db, entity, slot, content, sources):
        return None
    original_slot = slot
    if proposal.date:
        slot = _as_dated_slot(slot, proposal.date)
    if _protected(db, entity, slot, content, sources):
        return None
    target = None
    if proposal.operation in ("same", "correct"):
        target = db.execute("""SELECT * FROM knowledge_items WHERE id=? AND entity_id=? AND epoch=?
            AND account=? AND room=?""", (proposal.target, entity["id"], expected_epoch,
                                          knowledge.account, room)).fetchone()
        if (not target or target["manual"] or target["status"] not in ("active", "candidate")
                or event_date(target["slot"], target["content"]) != (proposal.date or event_date(slot, content))):
            return None
        from . import receipts as rc
        if proposal.operation=="same" and entity["entity_key"].startswith("group:") and not rc.reference_support(knowledge,room,target,sources):return None
        if proposal.operation=="correct" and not rc.explicit_correction(knowledge,room,target,sources):return None
        if proposal.operation == "correct" and target["kind"]=="本人陈述":
            from .receipts import _COND
            if any(_COND.search(row["text"]) for row in sources):return None
        if proposal.operation == "same":
            if target["kind"] != kind or kind == "存在争议":
                return None
            # 证据新，措辞、日期、标签不变。
            last = db.execute("SELECT MAX(message_id) FROM knowledge_sources WHERE item_id=?",
                              (target["id"],)).fetchone()[0]
            sources = [source for source in sources if last is None or source["id"] > last]
            if not sources:
                return None
            return knowledge.put(room, entity["id"], target["slot"], target["kind"], target["content"],
                                 tags=json.loads(target["tags"]), sources=sources, expected_epoch=expected_epoch)
        # 同人同日可能做两件事；明确改口也不能改到另一主题。
        # 只对会撤下旧记录的 correct 加严；same 仍允许同义标题。
        incoming_key = _canonical(_DATE_SUFFIX.sub("", original_slot))
        target_key = _canonical(_DATE_SUFFIX.sub("", target["slot"]))
        if not incoming_key or incoming_key != target_key:
            return None
        if not _correction_allowed(db, target, entity, kind, content, sources, proposal):
            return None
        # 局部撤销用 savepoint：群级新内容必须已经攒到有效证据才能撤下旧有效记忆。
        db.execute("SAVEPOINT refine_correction")
        try:
            old_slot = target["slot"]
            archived_slot = old_slot[:60] + "#prior-" + str(target["id"])
            db.execute("UPDATE knowledge_items SET slot=?,status='archived',revision=revision+1 WHERE id=?",
                       (archived_slot, target["id"]))
            item_id = knowledge.put(room, entity["id"], old_slot, kind, content,
                                    tags=tags, sources=sources, expected_epoch=expected_epoch)
            new_state = db.execute("SELECT status FROM knowledge_items WHERE id=?", (item_id,)).fetchone()
            if not new_state or new_state["status"] != "active":
                db.execute("ROLLBACK TO refine_correction")
                return None
            db.execute("""INSERT INTO knowledge_edits(item_id,editor,action,previous,replacement,edited_at)
                VALUES(?,?,?,?,?,?)""", (item_id, "automatic-evidence", "correct-with-source",
                                         target["content"], content, knowledge.now()))
            return item_id
        finally:
            db.execute("RELEASE refine_correction")
    # 无把握的同槽异义不能变成“争议”自动挂到已经有的事实下面。
    old = db.execute("""SELECT * FROM knowledge_items WHERE entity_id=? AND epoch=? AND slot=?""",
                     (entity["id"], expected_epoch, slot)).fetchone()
    if old is None and slot != original_slot:
        legacy = db.execute("SELECT * FROM knowledge_items WHERE entity_id=? AND epoch=? AND slot=?",
                            (entity["id"], expected_epoch, original_slot)).fetchone()
        if legacy and event_date(legacy["slot"], legacy["content"]) == proposal.date:
            old, slot = legacy, legacy["slot"]
    if old and (old["content"] != content or old["kind"] != kind or old["manual"] or old["status"] == "forgotten"):
        return None
    # 如果 model 明知有冲突而不具备改写权限，不把猜法转成新事实。
    if kind == "存在争议" and old is None:
        return None
    return knowledge.put(room, entity["id"], slot, kind, content, tags=tags, sources=sources,
                         expected_epoch=expected_epoch)

