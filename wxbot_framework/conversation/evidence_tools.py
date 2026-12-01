"""把本群的原话和记忆封装为当前请求可以使用的只读资料。"""
from datetime import timedelta
from difflib import SequenceMatcher

from .context_tools import ContextTool, ContextToolError, ContextTools
from .members import MemberError, name_key
from .person_search import requested_history
from ..timeutil import BEIJING, parse_utc


def tool(name, description, properties, action, *, required=()):
    return ContextTool(name, description, {"type": "object", "properties": properties,
                                           "required": list(required), "additionalProperties": False}, action)


class ConversationEvidence:
    def __init__(self, members, knowledge, snapshot, message):
        self.members = members
        self.knowledge = knowledge
        self.room = snapshot.room
        self.snapshot = snapshot
        self.message = message
        self.records = {}
        self._message_ids = {}
        self._people = None
        self._identified = set()
        self.person_queries = []
        self.tools = ContextTools([
            tool("search_messages", "查本群原话。要查某人自己说过的话，直接给 person 和可选关键词，一次定位并按账号查。"
                 "同名会返回澄清。全群话题和机器人旧话使用 speaker。",
                 {"keywords": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
                  "person": {"type": "string", "description": "原问题中的名字、微信昵称、请求人、本次艾特、引用作者或已确认的人物编号"},
                  "speaker": {"type": "string", "description": "any、member（所有群友）、bot 或本轮已唯一确认的人物编号"},
                  "days": {"type": "integer", "minimum": 1, "description": "明确的最近天数；全群最多14天"},
                  "period": {"type": "string", "enum": ["今天", "昨天", "上周", "上个月"], "description": "按人查询的自然日、周或月"},
                  "all_history": {"type": "boolean", "description": "按人检索本群清空后全部保留时段，返回节选"}}, self.search_messages),
            tool("read_context", "读某个已找到的消息和它在本群的邻近消息，用于辨别指代、话题和后来更正。",
                 {"source": {"type": "string", "description": "当前资料中的消息来源编号"}},
                 self.read_context, required=("source",)),
            tool("find_people", "按名字、外号、艾特或请求人定位已知群友。近似匹配供澄清，不能直接当作已确认身份。",
                 {"name": {"type": "string", "description": "名字、别名、请求人或本次艾特"}},
                 self.find_people, required=("name",)),
            tool("read_memory", "读取选定群友的档案，或按关键词找本群公共记忆。返回类别、版本、来源和内容。",
                 {"person": {"type": "string", "description": "find_people 返回的已明确人物编号，省略时查群记忆"},
                  "topic": {"type": "string"}}, self.read_memory),
        ])

    @property
    def now(self):
        stamp = getattr(self.snapshot, "anchor_time", "")
        return parse_utc(stamp) if stamp else self.members.now()

    def record(self, kind, text, **details):
        key = f"E{len(self.records) + 1}"
        entry = {"来源编号": key, "类别": kind, "内容": text, **details}
        self.records[key] = entry
        return entry

    def messages(self, rows):
        result = []
        for row in rows:
            mid = row["id"]
            if mid not in self._message_ids:
                kind = "机器人已发原话" if row.get("bot_generated") else "机器人账号发言" if row.get("is_self") else "群友原话"
                if row.get("context_kind") == "forwarded" or row["text"].startswith("[合并转发]"):
                    kind = "转发材料"
                entry = self.record(kind,
                                    row["text"][:800], 发言人=row.get("speaker_name", "群友"),
                                    时间=row["received_at"], 消息编号=mid)
                if row.get("context_kind") == "voice":
                    entry["形式"] = "语音转写"
                if row.get("reply_to"):
                    entry["回复目标消息编号"] = row["reply_to"]
                self._message_ids[mid] = entry
            result.append(self._message_ids[mid])
        return result

    @property
    def people(self):
        if self._people is None:
            self._people = {f"P{n}": p for n, p in enumerate(self.knowledge.conversation_people(self.room, for_search=True), 1)}
        return self._people

    def find_people(self, name):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
            raise ContextToolError()
        name = name.strip().lstrip("@").strip()
        try:
            name = name_key(name)
        except MemberError as error:
            raise ContextToolError() from error
        accounts = None
        if name == "请求人":
            accounts = {self.message.sender_id}
        elif name == "本次艾特":
            accounts = set(self.message.data.get("at_members", ())) - {self.members.account}
        elif name in ("引用作者", "转发者"):
            quote = self.message.data.get("quote") or {}
            author = quote.get("chatusr") or quote.get("fromusr")
            accounts = {author} if author else set()
            card = quote.get("ref_app_type") == "19"
            if quote.get("svrid"):
                rows = self.members.recent_rows(self.room, before_id=self.snapshot.anchor_id, context=True,
                    reference=(quote["svrid"], ""), include_bot=True, include_commands=True, limit=2)
                if len(rows) == 1:
                    local = {rows[0]["sender_id"]}
                    accounts = accounts & local if accounts and author != self.room else local
                    card = card or rows[0].get("context_kind") == "forwarded"
            if card and name != "转发者":
                accounts.clear()
        matches, similar = [], []
        collision = False
        for key, person in self.people.items():
            labels = {name_key(s) for s in (person["name"], *person["aliases"], *person["nicknames"]) if s}
            candidate = {"人物编号": key, "名字": person["name"] or "群友", "别名": person["aliases"],
                         "有档案": type(person["id"]) is int}
            if accounts is not None:
                if person["wxid"] in accounts:
                    matches.append(candidate)
            elif name in {name_key(s) for s in person["collisions"]}:
                collision = True
                matches.append(candidate)
            elif name in labels:
                matches.append(candidate)
            elif any(SequenceMatcher(None, name, label).ratio() >= 0.65 for label in labels):
                similar.append(candidate)
        candidates = (matches or similar)[:8]
        unique = len(matches) == 1 and not collision
        if unique:
            self._identified.add(matches[0]["人物编号"])
        return {"状态": "唯一" if unique else "需要消歧" if candidates else "未找到", "精确": bool(matches),
                "候选": candidates}

    def requested_history(self, question, previous=None):
        return requested_history(self, question, previous)

    def search_messages(self, keywords=None, speaker="any", days=None, person=None, all_history=False, period=None):
        if keywords is None:
            keywords = []
        if (not isinstance(speaker, str) or not isinstance(keywords, list) or len(keywords) > 8
                or any(not isinstance(word, str) or not 1 <= len(word.strip()) <= 80 for word in keywords)
                or type(all_history) is not bool or sum((all_history, days is not None, period is not None)) > 1
                or period not in (None, "今天", "昨天", "上周", "上个月")
                or person is not None and (not isinstance(person, str) or not person.strip() or speaker not in ("any", "member"))
                or speaker not in ("any", "bot", "member") and speaker not in self._identified):
            raise ContextToolError()
        by_person = person is not None or speaker in self._identified
        if days is not None and (type(days) is not int or not 1 <= days <= (36500 if by_person else 14)):
            raise ContextToolError()
        words = tuple(word.strip().casefold() for word in keywords)
        if by_person:
            target = person if person is not None else speaker
            return self._person_messages(target, words, days, all_history, period)
        if all_history or period:
            raise ContextToolError()
        since = self.now - timedelta(days=days or 14)
        if speaker == "bot":
            rows = [{"bot_generated": True, "speaker_name": "机器人", **row}
                    for row in self.members.own_replies(self.snapshot) if parse_utc(row["received_at"]) >= since]
        else:
            rows = self.members.recent_rows(self.room, before_id=self.snapshot.anchor_id, since=since,
                                            members_only=speaker == "member", include_bot=speaker == "any",
                                            context=True, limit=90, keywords=words)
        ranked = []
        for row in rows:
            matches = sum(word in row["text"].casefold() for word in words)
            if matches or not words:
                ranked.append((matches, row["id"], row))
        ranked.sort(reverse=True)
        rows = [row for _, _, row in sorted(ranked[:12], key=lambda item: item[1])]
        found = self.messages(rows if speaker == "bot" else self.members.label_speakers(rows, self.room))
        return {"状态": "找到" if found else "未找到", "消息": found}

    def _person_messages(self, target, words, days, all_history, period):
        if target in self.people:
            if target not in self._identified:
                raise ContextToolError()
            key = target
        else:
            match = self.find_people(target)
            if match["状态"] != "唯一":
                result = {"状态": "需要消歧" if match["候选"] else "未找到人物",
                          "对象": target, "候选": match["候选"], "消息": []}
                self.person_queries.append(result)
                return result
            key = match["候选"][0]["人物编号"]
        person = self.people[key]
        options = dict(sender_id=person["wxid"], before_id=self.snapshot.anchor_id, context=True,
                       firsthand=True, members_only=True, include_commands=True, limit=90)
        since = None if all_history else self.now - timedelta(days=days or 14)
        if period:
            midnight = self.now.astimezone(BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
            if period == "上个月":
                until = midnight.replace(day=1)
                since = (until - timedelta(days=1)).replace(day=1)
            elif period == "上周":
                until = midnight - timedelta(days=midnight.weekday())
                since = until - timedelta(days=7)
            else:
                since = midnight - timedelta(days=int(period == "昨天"))
                until = since + timedelta(days=1)
            options["until"] = until
        rows = self.members.recent_rows(self.room, since=since, keywords=words, **options)
        if not rows and days is None and not all_history and not period:
            since = None
            rows = self.members.recent_rows(self.room, keywords=words, **options)
        status = "找到" if rows else "没有本人原话"
        if not rows and words and self.members.recent_rows(self.room, since=since, **{**options, "limit": 1}):
            status = "关键词未命中"
        if words:
            rows.sort(key=lambda row: (sum(w in row["text"].casefold() for w in words), row["id"]), reverse=True)
        else:
            rows.reverse()
        distinct = {}
        for row in rows:
            distinct.setdefault(row["text"], row)
        selected = sorted(list(distinct.values())[:12], key=lambda row: row["id"])
        label = person["name"] or "这位群友"
        found = self.messages([{**row, "speaker_name": label} for row in selected])
        result = {"状态": status, "对象": label, "人物编号": key,
                  "范围": period or (f"提问前{days or 14}天" if since else "提问前本群保留记录"),
                  "关键词": list(words), "返回条数": len(found), "还有更多": len(rows) > len(found), "消息": found}
        self.person_queries.append(result)
        return result

    def read_context(self, source):
        if not isinstance(source, str) or "消息编号" not in self.records.get(source, {}):
            raise ContextToolError()
        mid = self.records[source]["消息编号"]
        since = self.now - timedelta(days=14)
        if parse_utc(self.records[source]["时间"]) < since:
            since = None
        before = self.members.recent_rows(self.room, before_id=mid, since=since, context=True, include_bot=True, limit=8)
        after = self.members.recent_rows(self.room, before_id=self.snapshot.anchor_id, after_id=mid, since=since,
                                         context=True, include_bot=True, earliest=True, limit=12)
        entry = self.records[source]
        reply_to = entry.get("回复目标消息编号")
        result = {"状态": "找到", "焦点": entry,
                  "前后文": self.messages(self.members.label_speakers([*before, *after], self.room))}
        if reply_to:
            target = self.members.recent_rows(self.room, before_id=min(reply_to + 1, self.snapshot.anchor_id), after_id=reply_to - 1,
                                             since=since, context=True, include_bot=True, include_commands=True, limit=1)
            if target:
                result["实际回复对象"] = self.messages(self.members.label_speakers(target, self.room))[0]
        return result

    def read_memory(self, person="", topic=""):
        if (not isinstance(person, str) or not isinstance(topic, str) or len(topic) > 180
                or person and person not in self._identified or not (person or topic.strip())):
            raise ContextToolError()
        if person:
            target = self.people[person]
            if type(target["id"]) is not int:
                return {"状态": "未找到档案", "资料": []}
            try:
                entries = self.knowledge.profile_material(self.room, target["id"])["memories"]
            except MemberError:
                entries = []
            if topic.strip():
                words = topic.casefold().split()
                entries.sort(key=lambda row: sum(word in (row["slot"] + row["content"]).casefold() for word in words),
                             reverse=True)
        else:
            entries = [row for row in self.knowledge.search(self.room, topic, limit=16) if row["scope"] == "group"]
        records = [self.record(row["kind"], row["content"][:500], 条目=row["slot"], 更新时间=row["updated_at"],
                               人物=self.people[person]["name"] if person else "本群",
                               条目编号=row["id"], 修订=row["revision"],
                               原始出处=row.get("sources") or row.get("last_source_at"))
                   for row in entries[:16]]
        return {"状态": "找到" if records else "未找到", "资料": records}
