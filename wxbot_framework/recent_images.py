"""最近收到的图片索引：供艾特回复按引用或“同一人刚发的图”找到本地图片。

原生文本服务在图片进入下载队列时记一条 ``pending``，下载结束（ready/failed/skipped）后更新同一条；
只保存会话、发送者、状态、本地路径、md5 和原始消息编号，不保存 XML、CDN 地址或密钥。
进程内单例、按群有界，在插件分发队列之外写入，所以不会被正在回复的艾特阻塞；
插件热重载不影响已记录的图片。
"""
from __future__ import annotations

import threading
import time
import hashlib
from pathlib import Path
from collections import OrderedDict, deque
from dataclasses import dataclass, replace

PENDING, READY, FAILED, SKIPPED = "pending", "ready", "failed", "skipped"
STATUSES = (PENDING, READY, FAILED, SKIPPED)
GROUP_IMAGES_PER_ROOM = 48
SENT_IMAGES_PER_ROOM = 16
STICKERS_PER_ROOM = 64
MAX_ROOMS = 256
GENERATED_IMAGES = Path(__file__).resolve().parents[1] / ".runtime" / "generated_images"
# 文本与图片分属不同轮询批次，允许图片比提问晚一点被看到。
ARRIVAL_SLACK_SECONDS = 1.0


@dataclass(frozen=True)
class ImageRecord:
    room: str
    sender: str
    key: str
    status: str
    seen_at: float  # 首次看到这条图片消息的 time.monotonic()，与 Message.received_at 同一时钟
    native_message_id: str = ""
    md5: str = ""
    path: str = ""
    error: str = ""
    used: bool = False  # 已被一次看图成功用过：不再算“刚发的图”，仍可被引用
    wx_type: int = 3
    outgoing: bool = False
    generation: int = -1
    account: str = ""
    registered: bool = False  # 机器人发送并登记的产物，清空上下文后按数据库记录失效


@dataclass(frozen=True)
class QuotedImage:
    native_id: str
    status: str
    generation: int = -1
    record: ImageRecord | None = None

    @property
    def bindable(self):
        return self.record is not None and self.status in (READY, PENDING)

    @property
    def fact(self):
        return {
            READY: "已核对本次引用的群图片，底图已经收到",
            PENDING: "已核对本次引用的图片，原图还在下载",
            FAILED: "本次引用的原图没能下载成功",
            "old": "当前引用的是较早的旧图，现有自然聊天范围内不能拿它作底图，请发一下原图",
            "wrong_room": "这次引用不是本群可核实的原图，请在本群发一下要改的图",
            "unavailable": "找到了引用的图片，但本地已没有可用的原图文件，请重新发一下原图",
        }.get(self.status, "这次引用没能对上本群里要改的那张原图，请发一下原图")


def _key(data):
    from .conversation.outbound import native_key
    native = native_key(data.get("native_message_id"))
    if native and native != "0":
        return "id:" + native
    if data.get("sent_md5"):
        return "sent:" + data["sent_md5"]
    sequence = data.get("sequence")
    return f"seq:{sequence}" if type(sequence) is int else ""


def _md5(data):
    metadata = data.get("image_metadata")
    value = metadata.get("md5") if isinstance(metadata, dict) else ""
    return value.lower() if isinstance(value, str) and len(value) == 32 else ""


class RecentImages:
    def __init__(self, *, per_room=GROUP_IMAGES_PER_ROOM, rooms=MAX_ROOMS, clock=time.monotonic):
        self._observer = None
        self._assets = {}
        self.rooms = rooms
        self.clock = clock
        self._limits = {(3, False): per_room, (3, True): SENT_IMAGES_PER_ROOM, (47, False): STICKERS_PER_ROOM}
        self._rooms = {channel: OrderedDict() for channel in self._limits}
        self._changed = threading.Condition()

    def bind_observer(self, members):
        import weakref
        previous = self._observer() if self._observer is not None else None
        if previous is not None and previous is not members:
            self.clear()
        self._observer = weakref.ref(members)

    def unbind_observer(self, members):
        if self._observer is not None and self._observer() is members:
            self._observer = None
            self.clear()

    def note(self, data, *, restored=False):
        """记下一条图片事件；同一条消息再次到达时更新状态，保留首次看到的时刻。无效事件返回 None。"""
        if not isinstance(data, dict):
            return None
        room, key, status = data.get("chat_id") or "", _key(data), data.get("image_status")
        if not isinstance(room, str) or not room or not key or status not in STATUSES:
            return None
        wx_type = data.get("wx_type", 3)
        outgoing = wx_type == 3 and bool(data.get("is_self"))
        channel = (wx_type, outgoing)
        rooms = self._rooms.get(channel)
        if rooms is None:
            return None
        path = data.get("image_path") if status == READY else ""
        error = data.get("image_error") if status in (FAILED, SKIPPED) else ""
        native_id = key[3:] if key.startswith("id:") else ""
        md5 = _md5(data)
        registered = bool(data.get("sent_md5"))
        members = self._observer() if self._observer is not None else None
        if members is not None and (members.database.closed or not members.outbound.enabled(room)):
            members = None
        generation = -1
        if members is not None:
            with members.transaction() as db:
                generation = members.outbound.generation(db, room)
                if data.get("self_wxid",members.account) != members.account:
                    return None
                if native_id:
                    prior = db.execute("SELECT generation FROM observed_events WHERE account=? AND room=? AND event_key=?",
                                       (members.account,room,"id:"+native_id)).fetchone()
                    if prior and prior[0] != generation:
                        return None
        if outgoing and not restored and native_id and members is not None and not members.database.closed:
            members.outbound.image_seen(room, data.get("sender_id"), native_id, path, md5)
        with self._changed:
            records = rooms.get(room)
            if records is None:
                records = rooms[room] = deque(maxlen=self._limits[channel])
                while len(rooms) > self.rooms:
                    rooms.popitem(last=False)
            else:
                rooms.move_to_end(room)
            for index, old in enumerate(records):
                if old.key == key:
                    record = replace(old, key=key if native_id else old.key,
                                     native_message_id=native_id or old.native_message_id,
                                     status=status, md5=md5 or old.md5, path=str(path or ""),
                                     registered=old.registered or registered, generation=generation,
                                     account=members.account if members is not None else "",
                                     error=str(error or ""))
                    records[index] = record
                    break
            else:
                record = ImageRecord(room=room, sender=str(data.get("sender_id") or ""), key=key, status=status,
                                     seen_at=0 if restored else self.clock(), native_message_id=native_id, used=outgoing,
                                     md5=md5, path=str(path or ""), error=str(error or ""), wx_type=wx_type,
                                     outgoing=outgoing, registered=registered, generation=generation,
                                     account=members.account if members is not None else "")
                records.append(record)
            self._changed.notify_all()
        return record

    def _records(self, room, wx_type=3, *, include_sent=False):
        with self._changed:
            records = tuple(self._rooms[wx_type, False].get(room, ()))
            if include_sent and wx_type == 3:
                records = tuple(self._rooms[3, True].get(room, ())) + records
        members = self._observer() if self._observer is not None else None
        if members is not None and not members.database.closed and members.outbound.enabled(room):
            with members.transaction() as db:
                gen = members.outbound.generation(db,room)
            return tuple(r for r in records if (r.account,r.generation)==(members.account,gen) or
                         (not r.account and r.status == PENDING and gen==0))
        return records

    def sent(self, room, sender, path, *, md5="", svrid="", restored=False):
        path = Path(path).resolve()
        md5 = md5 or hashlib.md5(path.read_bytes()).hexdigest()
        return self.note({"chat_id": room, "sender_id": sender, "is_self": True, "sent_md5": md5,
                          "native_message_id": svrid, "image_status": READY, "image_path": str(path),
                          "image_metadata": {"md5": md5}}, restored=restored)

    def restore_sent(self, members, room, *, quote=None, source_id=0):
        """只恢复有限的本地文件索引：不能当群消息或用来猜微信编号。"""
        if quote and quote.get("svrid"):
            return
        self.bind_observer(members)
        restored = {}
        with members.transaction() as db:
            gen = members.outbound.generation(db,room)
        for row in members.sent_images(room)[:SENT_IMAGES_PER_ROOM]:
            path = Path(row["path"])
            if path.is_file():
                digest = row["md5"] or hashlib.md5(path.read_bytes()).hexdigest()
                restored[digest] = ImageRecord(room,members.account,"asset:"+digest,READY,0,
                                               path=str(path),md5=digest,used=True,generation=gen,account=members.account)
        with self._changed:
            self._assets[room] = restored

    def quoted(self, room, *, svrid="", md5="", wx_type=3, members=None):
        """按引用里的原消息编号找图，只有未指定编号才按 md5 找文件。"""
        from .conversation.outbound import native_key
        if svrid and not native_key(svrid):
            return None
        svrid = native_key(svrid)
        records = self._records(room, wx_type, include_sent=True)
        found = None
        if members is not None and svrid and wx_type == 3 and members.outbound.enabled(room):
            row = members.outbound.observed_image(room, svrid)
            if row is not None and Path(row["path"]).is_file():
                return ImageRecord(room, row["sender"], row["key"], READY, 0, native_message_id=row["native_id"],
                                   md5=row["md5"], path=row["path"], outgoing=row["sender"] == members.account)
            # 查询当前账号的持久记录，绝不借用其他账号或清空前的进程缓存。
            if self._observer is not None:
                if self._observer() is not members:
                    return None
                with members.transaction() as db:
                    gen = members.outbound.generation(db, room)
                # 某些图片尚在下载，保留同一账号、本轮上下文、同一真号的等待对象。
                cached = next((r for r in reversed(records) if r.native_message_id == svrid
                               and ((r.account,r.generation) == (members.account,gen) or
                                    (not r.account and r.status == PENDING and gen == 0))), None)
                if cached is not None:
                    return cached
                if gen != 0:
                    return None
                # 升级前的入群图片已有真实编号；没有清空隔断时仍能精确读回。
                records = ()
        if svrid:
            for record in reversed(records):
                if record.native_message_id == svrid:
                    found = record
                    break
        if not svrid and md5 and found is None:
            md5 = md5.lower()
            for record in reversed(records):
                if record.md5 == md5:
                    found = record
                    break
        if found and found.status == READY and (not svrid or found.native_message_id == svrid):
            return found
        if members is not None and wx_type == 3 and (svrid or md5):
            row = members.received_image(room, svrid, md5.lower())
            if row:
                # 恢复的旧图只供这次明确引用使用，不占用实时索引或成为“刚发的图”。
                return ImageRecord(room, row["sender"], "stored:" + row["event_key"], READY, 0,
                                   native_message_id=row["native_id"], md5=row["md5"], path=row["path"])
        if not svrid and md5 and found is None:
            with self._changed:
                asset = self._assets.get(room,{}).get(md5.lower())
            m = self._observer() if self._observer is not None else None
            if asset is not None and m is not None and not m.database.closed and (members is None or m is members):
                with m.transaction() as db:
                    if asset.account == m.account and asset.generation == m.outbound.generation(db,room):
                        return asset
        return found

    def resolve_quote(self, members, room, quote, anchor_time, received_at):
        """Prove the native attachment independently of a transcript and of the requested action."""
        from .conversation.outbound import native_key
        from .timeutil import parse_utc

        number = native_key(quote.get("svrid"))
        if str(quote.get("ref_type")) != "3" or not number:
            return QuotedImage(number, "unknown")
        reported_room = (quote.get("fromusr"), quote.get("chatusr"))
        if any(isinstance(value, str) and value.endswith("@chatroom") and value != room for value in reported_room):
            return QuotedImage(number, "wrong_room")
        if not members.outbound.enabled(room):
            return QuotedImage(number, "unknown")
        author = quote.get("chatusr")
        row = members.outbound.observed_image(room, number, require_path=False)
        live = None
        if self._observer is not None and self._observer() is members:
            # ImageReceiver records its exact pending event before download/dispatch.
            # It is already account & generation scoped; only use events first seen
            # before this request, never a later picture with the same fingerprint.
            live = next((item for item in self._records(room, include_sent=True)
                         if item.native_message_id == number and item.account == members.account
                         and 0 < item.seen_at <= received_at <= item.seen_at + 1800
                         and author in ("", None, room, item.sender)), None)
        if row is None:
            if live is not None and live.status == PENDING:
                return QuotedImage(number, PENDING, live.generation, live)
            return QuotedImage(number, "unknown")
        if author and author not in (room, row["sender"]):
            return QuotedImage(number, "unknown")
        generation = row["generation"]
        try:
            elapsed = (parse_utc(anchor_time) - parse_utc(row["created_at"])).total_seconds()
        except (KeyError, TypeError, ValueError):
            return QuotedImage(number, "unknown", generation)
        if elapsed < 0 and not (live and live.sender == row["sender"] and live.generation == generation):
            return QuotedImage(number, "unknown", generation)
        if elapsed > 1800:
            return QuotedImage(number, "old", generation)
        record = self.quoted(room, svrid=number, members=members)
        if record is not None and record.native_message_id == number and record.sender == row["sender"]:
            if record.status == PENDING:
                return QuotedImage(number, PENDING, generation, record)
            if record.status == READY and record.path and Path(record.path).is_file():
                return QuotedImage(number, READY, generation, record)
            if record.status in (FAILED, SKIPPED):
                return QuotedImage(number, FAILED, generation)
        return QuotedImage(number, "unavailable", generation)

    def recent(self, room, sender, *, before, within, from_others=False, wx_type=3):
        """提问前 ``within`` 秒内、还没被看过的图（按到达顺序）：默认是这个人自己发的，``from_others`` 时是别人发的。"""
        return tuple(record for record in self._records(room, wx_type)
                     if (record.sender != sender) == from_others and not record.used and
                     before - within <= record.seen_at <= before + ARRIVAL_SLACK_SECONDS)

    def preceding(self, room, *, before, within):
        """按消息到达时刻冻结群内候选；看过的图仍可按明确的位置再次使用。"""
        return tuple(sorted((r for r in self._records(room, include_sent=True)
                             if r.seen_at and before - within <= r.seen_at <= before),
                            key=lambda r: r.seen_at))

    def mark_used(self, record):
        """这张图已被看过：之后不再按“刚发的图”选中，引用它仍然找得到。"""
        with self._changed:
            records = self._rooms[record.wx_type, record.outgoing].get(record.room, ())
            for index, old in enumerate(records):
                if old.key == record.key:
                    records[index] = replace(old, used=True)
                    return records[index]
        return None

    def wait(self, record, timeout, *, stopped=None):
        """等 pending 的图片下载结束，最多 ``timeout`` 秒；返回最新状态（仍可能是 pending）。"""
        deadline = self.clock() + timeout
        members = self._observer() if self._observer is not None else None
        while True:
            if members is not None and not members.database.closed and members.outbound.enabled(record.room):
                with members.transaction() as db:
                    gen = members.outbound.generation(db,record.room)
                if record.account and (record.account,record.generation) != (members.account,gen):
                    return replace(record,status=FAILED,path="",error="引用的图片不在当前上下文")
            with self._changed:
                current = next((item for item in self._rooms[record.wx_type, record.outgoing].get(record.room, ())
                                if item.key == record.key), record)
                remaining = deadline - self.clock()
                if current.status != PENDING or remaining <= 0 or (stopped is not None and stopped.is_set()):
                    return current
                self._changed.wait(min(remaining, 0.05))

    def clear(self):
        with self._changed:
            self._assets.clear()
            for rooms in self._rooms.values():
                rooms.clear()
            self._changed.notify_all()


RECENT_IMAGES = RecentImages()
