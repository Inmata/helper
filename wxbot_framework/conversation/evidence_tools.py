"""把本群的原话和记忆封装为当前请求可以使用的只读资料。"""
import json
from contextlib import nullcontext
from datetime import timedelta
from difflib import SequenceMatcher

from .context_tools import ContextTool, ContextToolError, ContextTools
from .history_query import HistoryQuery, calendar_bound, number
from .members import ChatSnapshot, Member, MemberError, name_key
from .person_search import requested_history
from .summary import ChatSummarizer, summary_attribution
from ..integrations.llm import LLMContentBlocked, LLMError
from ..integrations.reply_budget import CURRENT, ReadingBudget, allocate_limits
from ..timeutil import BEIJING, iso_utc, parse_utc


def tool(name, description, properties, action, *, required=()):
    return ContextTool(name, description, {"type": "object", "properties": properties,
                                           "required": list(required), "additionalProperties": False}, action)


class ConversationEvidence:
    def __init__(self, members, knowledge, snapshot, message, *, profiles=False, model=None, guard=nullcontext,
                 display_timezone=None, history_request=""):
        self.members = members
        self.knowledge = knowledge
        self.room = snapshot.room
        self.snapshot = snapshot
        self.message = message
        self.records = {}
        self._message_ids = {}
        self._people = None
        self._identified = set()
        self._message_scopes = {}
        self._pages = {}
        self.bounds = {}
        self.history_request = history_request
        self.first_history_call = None
        self.finish_on_first_total = False
        self.targets = ()
        self.person_queries = []
        self.include_profiles = profiles
        self.summary_model = model
        budget = CURRENT.get()
        self.reading = budget.reading if budget is not None else ReadingBudget()
        self.summarize_in_reply = False
        self.guard = guard
        self.display_timezone = display_timezone
        self.tools = ContextTools([
            tool("search_messages", "查本群原话。要查某人自己说过的话，直接给 person 和可选关键词，一次定位并按账号查。"
                 "同名会返回澄清。全群话题和机器人旧话使用 speaker。",
                 {"keywords": {"type": "array", "items": {"type": "string"}, "maxItems": 8,
                               "description": "原话含任一词即可命中，可并列不同说法；留空按日期选样"},
                  "person": {"type": "string", "description": "原问题中的名字、微信昵称、请求人、本次艾特、引用作者或已确认的人物编号"},
                  "speaker": {"type": "string", "description": "any、member（所有群友）、bot 或本轮已唯一确认的人物编号"},
                  "days": {"type": "integer", "minimum": 1, "description": "在本轮允许范围内再筛选的最近天数"},
                  "period": {"type": "string", "enum": ["今天", "昨天", "上周", "上个月"], "description": "按人查询的自然日、周或月"},
                  "all_history": {"type": "boolean", "description": "按人检索本轮允许的全部时段，返回节选"}}, self.search_messages),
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
        if profiles:
            person = {"type": "string", "description": "当前群的称呼、请求人、本次艾特、引用作者，或已确认的人物编号"}
            self.tools.register(tool("read_profile", "读取 /档案 的有效人物资料，逐条保留类别和出处。适合长期情况、兴趣和群内说法。",
                                     {"person": person}, self.read_profile, required=("person",)))
            self.tools.register(tool("summarize_person", "归纳指定范围的聊天，底稿按发言日抽样，共用本轮阅读额度。混合取材由正文一次综合。",
                {"person": person, "period": {"type": "string", "enum": ["今天", "昨天", "上周", "上个月"]},
                 "days": {"type": "integer", "minimum": 1}, "limit": {"type": "integer", "minimum": 1, "maximum": 5000},
                 "sample_size": {"type":"integer", "minimum":1, "maximum":100, "description":"本次分配给归纳底稿的条数"},
                 "all_history": {"type": "boolean", "description": "候选日期为本轮允许的全部时段，实际阅读量受本轮额度限制"}},
                self.summarize_person, required=("person",)))
        dates = {k: {"type": "string", "description": "北京时间 YYYY-MM-DD，包含当天"} for k in ("date_from", "date_to")}
        self.tools.get("search_messages").parameters["properties"].update(dates,
            order={"enum": ["latest", "earliest", "spread", "volume"],
                   "description": "latest 最近、earliest 最早、spread 均衡覆盖发言日、volume 按消息量取样（发言多的日期占更多份额）"},
            limit={"type": "integer", "minimum": 1, "maximum": 100},
            cursor={"type": "string", "description": "上一页返回的下一页编号，单独传或保留原条件"})
        self.tools.get("read_context").parameters["properties"].update(
            offset={"type": "integer", "description": "原文字符位置，从0开始"}, length={"type": "integer", "maximum": 2000},
            neighbors={"type":"integer","minimum":0,"maximum":5,"description":"前后各读几条；只核原文可设为0"},
            match={"type": "string", "description": "直接跳到命中文字附近"})
        if profiles:
            self.tools.get("read_profile").parameters["properties"].update(
                limit={"type": "integer", "maximum": 100}, cursor={"type": "string"}, topic={"type": "string"})
            self.tools.get("read_memory").parameters["properties"].update(
                limit={"type":"integer","maximum":100},cursor={"type":"string"})
            self.tools.get("summarize_person").parameters["properties"].update(dates)
            self.tools.register(tool("read_corrections", "读群内已核实的有效更正，保留适用范围、生效日期和出处。",
                {"person": person, "topic": {"type": "string"}, "limit":{"type":"integer","minimum":1,"maximum":100}},
                self.read_corrections))
        fields = self.tools.get("search_messages").parameters["properties"]
        self.tools.register(tool("history_stats", "在允许的全部原话上精确计数、按发言日统计或按人排名。排名保留并列，可继续查排名中的人。",
            {**{k: fields[k] for k in ("person", "keywords", "period", "days", "date_from", "date_to", "speaker")},
             "group_by": {"enum": ["total", "day", "speaker"]}, "ranks": {"type": "integer", "maximum": 100}},
            self.history_stats))

    @property
    def now(self):
        stamp = getattr(self.snapshot, "anchor_time", "")
        return parse_utc(stamp) if stamp else self.members.now()

    def record(self, kind, text, **details):
        key = f"E{len(self.records) + 1}"
        entry = {"来源编号": key, "类别": kind, "内容": text, **details}
        self.records[key] = entry
        return entry

    def messages(self, rows, *, words=(), scope=None, spread=False):
        result = []
        limits = [None] * len(rows)
        if spread and not words:
            limits = allocate_limits([len(row["text"][:800].encode("utf-8")) for row in rows],
                                     self.reading.available_bytes)
        for row, limit in zip(rows, limits):
            mid = row["id"]
            body = row["text"]
            hit = next((body.casefold().find(w.casefold()) for w in words if w.casefold() in body.casefold()), 0)
            start = max(0, hit - 160) if hit >= 800 else 0
            key = (mid, start)
            if key not in self._message_ids:
                excerpt = self.reading.excerpt(("消息", mid), body[start:start+800], start, additional_bytes=limit)
                if not excerpt:
                    continue
                kind = "机器人已发原话" if row.get("bot_generated") else "机器人账号发言" if row.get("is_self") else "群友原话"
                if row.get("context_kind") == "forwarded" or row["text"].startswith("[合并转发]"):
                    kind = "转发材料"
                entry = self.record(kind,
                                    excerpt, 发言人=row.get("speaker_name", "群友"),
                                    时间=row["received_at"], 消息编号=mid, 原始消息=[mid], 起点=start, 全文字数=len(body))
                if row.get("context_kind") == "voice":
                    entry["形式"] = "语音转写"
                if row.get("reply_to"):
                    entry["回复目标消息编号"] = row["reply_to"]
                self._message_ids[key] = entry
            entry = self._message_ids[key]
            if scope is not None:
                self._message_scopes[entry["来源编号"]] = scope
            result.append(entry)
        return result

    @property
    def people(self):
        if self._people is None:
            self._people = {f"P{n}": p for n, p in enumerate(self.knowledge.conversation_people(
                self.room, for_search=True, anchor=self.snapshot.anchor_id), 1)}
            if self.include_profiles:
                known = {p["id"] for p in self._people.values()}
                for profile in self.knowledge.profile_candidates(self.room):
                    if profile["id"] not in known:
                        self._people[f"F{profile['id']}"] = {**profile, "wxid": None, "nicknames": [], "collisions": []}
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
        if name in ("请求人", "我", "本人", "我自己"):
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

    def _query(self, person=None, speaker=None, keywords=None, days=None, period=None, date_from=None, date_to=None,
                *, firsthand=True, limit_matches=False, compare_room=False):
        if days is not None:
            number(days, 36500)
        if period not in (None, "今天", "昨天", "上周", "上个月") or days and period:
            raise ContextToolError("时间范围无效")
        sender = None
        if person is not None:
            person, issue = self._target(person)
            if issue:
                return None, issue
            sender = self.people[person]["wxid"]
            if not sender:
                return None, self._person_result(person, "search_messages", "没有已确认的发言账号")
            speaker = "member"
        elif self.targets and not (compare_room and self.bounds.get("compare_room")):
            raise ContextToolError("请选择已确认的本轮人物")
        base = self.bounds
        fixed_speaker = base.get("speaker")
        speaker = speaker or fixed_speaker or "member"
        if fixed_speaker in ("bot", "member"):
            if speaker not in ("any", fixed_speaker) or person and fixed_speaker == "bot":
                raise ContextToolError("发言范围不符")
            speaker = fixed_speaker
        after, before = self._window(base.get("days"), base.get("period"))
        since, until = self._window(days, period)
        def bound(a, b, choose):
            return choose(a, b) if a and b else a or b
        group_window = not self.targets and base.get("recent") and sender is not None
        return HistoryQuery(self.members, self.snapshot, sender=None if group_window else sender, speaker=speaker,
            retained=bool(self.history_request),
            within_sender=sender if group_window else None, match_limit=base.get("output_limit") if limit_matches else None,
            message_kind=base.get("message_kind", "all" if person and firsthand else "chat"),
            since=bound(after, calendar_bound(base.get("date_from")), max),
            until=bound(before, calendar_bound(base.get("date_to"), end=True), min),
            narrow_since=bound(since, calendar_bound(date_from), max),
            narrow_until=bound(until, calendar_bound(date_to, end=True), min), recent=base.get("recent"),
            keywords=keywords or (), firsthand=firsthand and (person is not None or speaker == "member")), None

    def _page_token(self, tool_name, arguments):
        token = f"页{len(self._pages)+1}"
        self._pages[token] = tool_name, arguments
        return token

    def _resume(self, cursor, tool_name, person):
        if not isinstance(cursor, str) or cursor not in self._pages:
            raise ContextToolError("无效的页码")
        name, args = self._pages[cursor]
        if name != tool_name or person and person != args.get("person"):
            raise ContextToolError("页码属于另一项查询")
        return args

    def overview(self, sources, person=None):
        info = {}
        if "search_messages" in sources:
            q, issue = self._query(person, speaker=self.bounds.get("speaker", "member"))
            days = q.distribution() if q else {}
            label = "本人原话" if person else "本群成员原话" if self.bounds.get("speaker","member")=="member" else "本群收发记录"
            info[label] = {"总数": sum(days.values()), "发言日分布": days,
                "口径": {"chat":"普通聊天","commands":"仅命令","all":"含命令"}.get(q.message_kind) if q else None,
                "状态": issue["状态"] if issue else "有记录" if days else "无记录"}
        if "summarize_person" in sources:
            q, issue = self._query(person, speaker=self.bounds.get("speaker", "member"), firsthand=False)
            days = q.distribution() if q else {}
            info["可供归纳的聊天（含转发）"] = {"总数": sum(days.values()), "发言日分布": days}
        if "read_profile" in sources:
            counts = self._profile(person, counts=True)
            info["档案"] = {"有效条目": sum(counts.values()), "类别": counts}
        if "read_corrections" in sources:
            info["已核实更正"] = len(self._corrections(person))
        return info

    def _corrections(self, person):
        store = self.knowledge.corrections
        facts = [f for f in store.list(self.room, before_id=self.snapshot.anchor_id) if f.status == "active"]
        if person:
            p = self.people[person]
            labels = {s.casefold() for s in (p["name"], *p["aliases"], *p["nicknames"]) if s}
            facts = [f for f in facts if (f.subject_key == p["wxid"] or f.subject.casefold() in labels)]
        else:
            facts = [f for f in facts if f.scope == "本群"]
        since, until = self._window(self.bounds.get("days"), self.bounds.get("period"))
        starts = [v for v in (since,calendar_bound(self.bounds.get("date_from"))) if v]
        ends = [v for v in (until,calendar_bound(self.bounds.get("date_to"),end=True)) if v]
        if starts:
            facts = [f for f in facts if f.observed_on >= max(starts).astimezone(BEIJING).date().isoformat()]
        if ends:
            facts = [f for f in facts if f.observed_on and f.observed_on < min(ends).astimezone(BEIJING).date().isoformat()]
        return facts[:self.bounds.get("recent")]

    def read_corrections(self, person=None, topic="", limit=100):
        number(limit, 100)
        if not isinstance(topic, str) or len(topic) > 180:
            raise ContextToolError("更正主题无效")
        if person:
            person, issue = self._target(person)
            if issue:
                return issue
        facts = [f for f in self._corrections(person) if topic.casefold() in (f.subject+f.statement+f.relation).casefold()]
        records = []
        for fact in facts[:min(limit,self.bounds.get("output_limit",limit))]:
            excerpt = self.reading.excerpt(("更正", fact.id), fact.statement)
            if excerpt:
                details = fact.material()
                details["事实"] = excerpt
                records.append(self.record("已核实更正", excerpt, 更正编号=fact.id, 人物=fact.subject, 详情=details))
        status = "已查全" if len(records)==len(facts) else "已取样" if records else "本轮阅读额度已用完"
        if person:
            return self._person_result(person, "read_corrections", status, records, 匹配总数=len(facts), 返回条数=len(records))
        return {"状态": status, "资料": records, "消息": [], "匹配总数":len(facts), "返回条数":len(records)}

    def history_stats(self, group_by="total", ranks=1, **filters):
        if group_by not in ("total", "day", "speaker"):
            raise ContextToolError("分组方式无效")
        q, issue = self._query(**filters)
        if issue:
            return issue
        days = q.distribution()
        person = filters.get("person")
        named = self.people[person]["name"] if person and person in self.people else person
        data = {"总条数": sum(days.values()), "发言日数": len(days), "范围": {**self.bounds, **filters},
                "计数对象": named or "本轮允许范围内的发言者"}
        if group_by == "day":
            data["日期分布"] = days
        if group_by == "speaker":
            sender = None
            if person:
                key, _ = self._target(person)
                if not self.bounds.get("compare_room"):
                    data["比较范围"] = "只统计了这个账号，未比较其他发言者，不能据此判断排名。"
                    entry = self.record("群聊统计", json.dumps(data,ensure_ascii=False), **data)
                    return {"状态":"已查全", "资料":[entry], "消息":[], **data}
                sender = self.people[key]["wxid"]
                population = {k:v for k,v in filters.items() if k!="person"}
                q, _ = self._query(**population, compare_room=True)
            accounts = {p["wxid"]: (k, p["name"]) for k, p in self.people.items() if p["wxid"]}
            ranking = []
            for row in q.ranking(ranks, sender=sender):
                who = accounts.get(row["sender_id"])
                if who:
                    self._identified.add(who[0])
                ranking.append({"名次": row["place"], "人物编号": who[0] if who else None,
                                "名字": who[1] if who else "未知群友", "条数": row["n"]})
                data["比较人数"] = row["population"]
            data["比较范围"] = "本群在指定时段及筛选条件下的发言者"
            data["排名"] = ranking
        entry = self.record("群聊统计", json.dumps(data, ensure_ascii=False), **data)
        return {"状态": "已查全", "消息": [], "资料": [entry], **data}

    def search_messages(self, keywords=None, speaker="any", days=None, person=None, all_history=False, period=None,
                        order=None, limit=None, cursor=None, date_from=None, date_to=None):
        if cursor is not None:
            return self._history_page(**self._resume(cursor, "search_messages", person), take=limit)
        if order or limit is not None or date_from or date_to or self.bounds:
            if speaker in self._identified:
                person, speaker = speaker, "member"
            return self._history_page(person=person, keywords=keywords, speaker=speaker, days=days, period=period,
                order=order or "latest", limit=12 if limit is None else limit, offset=0, date_from=date_from, date_to=date_to)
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

    def _history_page(self, *, person, keywords, speaker, days, period, order, limit, offset, date_from, date_to, take=None):
        if person is not None:
            person, issue = self._target(person)
            if issue:
                return issue
        filters = dict(person=person, speaker=speaker, days=days, period=period, date_from=date_from, date_to=date_to)
        q, issue = self._query(keywords=keywords, limit_matches=True, **filters)
        if issue:
            return issue
        total = q.rows("SELECT count(*) n FROM matched")[0]["n"]
        take = number(take, 100) if take is not None else limit
        rows = q.page(order, limit, offset, take=min(take, self.reading.available or take))
        scope, _ = self._query(**filters)
        if person:
            rows = [{**r, "speaker_name": self.people[person]["name"]} for r in rows]
        else:
            rows = self.members.label_speakers(rows, self.room)
        found = self.messages(rows, words=keywords or (), scope=scope, spread=order in ("spread", "volume"))
        more = total > offset + len(rows) and not self.reading.exhausted and bool(found)
        result = {"状态": "找到" if found else "关键词未命中" if keywords else "没有本人原话" if person else "未找到",
                  "范围": self.bounds.get("period") or period or "本轮允许范围", "关键词": keywords or [],
                  "匹配总数": total, "返回条数": len(found), "还有更多": more, "消息": found}
        if rows and len(found) < len(rows):
            result["状态"] = "本轮阅读额度已用完" if not found else "已取样"
        if more:
            result["下一页"] = self._page_token("search_messages", dict(**filters, keywords=keywords,
                order=order, limit=limit, offset=offset+len(rows)))
        if person:
            result.update(对象=self.people[person]["name"], 人物编号=person, 工具="search_messages")
            self.person_queries.append(result)
        return result

    def _target(self, target):
        if not isinstance(target, str) or not target.strip():
            raise ContextToolError()
        if target in self.people:
            if target not in self._identified or self.targets and target not in self.targets:
                raise ContextToolError()
            return target, None
        match = self.find_people(target)
        if match["状态"] == "唯一":
            key = match["候选"][0]["人物编号"]
            if self.targets and key not in self.targets:
                raise ContextToolError("不在本轮人物范围")
            return key, None
        result = {"状态": "需要消歧" if match["候选"] else "未找到人物", "对象": target, "候选": match["候选"], "消息": []}
        self.person_queries.append(result)
        return None, result

    def _window(self, days, period):
        since, until = self.now - timedelta(days=days) if days else None, None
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
        return since, until

    def _person_messages(self, target, words, days, all_history, period):
        key, issue = self._target(target)
        if issue:
            return issue
        person = self.people[key]
        if not person["wxid"]:
            return self._person_result(key, "search_messages", "没有已确认的发言账号")
        since, until = self._window(None if all_history else days or 14, period)
        options = dict(sender_id=person["wxid"], before_id=self.snapshot.anchor_id, context=True, until=until,
                       firsthand=True, members_only=True, include_commands=True, limit=90)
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

    def _person_result(self, key, name, status, records=(), **details):
        result = {"工具": name, "状态": status, "对象": self.people[key]["name"], "人物编号": key,
                  "消息": [], "资料": list(records), **details}
        self.person_queries.append(result)
        return result

    def _profile(self, person, *, counts=False, **options):
        eid = self.people[person]["id"] if person else None
        if person and type(eid) is not int:
            return {} if counts else []
        since, until = self._window(self.bounds.get("days"), self.bounds.get("period"))
        starts = [v for v in (since, calendar_bound(self.bounds.get("date_from"))) if v]
        ends = [v for v in (until, calendar_bound(self.bounds.get("date_to"), end=True)) if v]
        return self.knowledge.conversation_profile(self.room, eid, self.snapshot, counts=counts,
            since=iso_utc(max(starts)) if starts else None, until=iso_utc(min(ends)) if ends else None,
            recent=self.bounds.get("recent"),output_limit=self.bounds.get("output_limit"),**options)

    def read_profile(self, person, *, full=False, limit=None, cursor=None, topic=""):
        key, issue = self._target(person)
        if issue:
            return issue
        if not isinstance(topic, str) or len(topic) > 180:
            raise ContextToolError("档案主题无效")
        offset = 0
        if cursor is not None:
            args = self._resume(cursor, "read_profile", key)
            offset, topic = args["offset"], args["topic"]
            if limit is None:
                limit = args["limit"]
        limit = number(limit if limit is not None else 100 if full else 16, 100)
        count = sum(self._profile(key, counts=True, topic=topic).values())
        entries = self._profile(key, topic=topic, offset=offset, limit=min(limit, self.reading.available or limit))
        records = self._memory_records(entries, key)
        more = count > offset+len(entries) and not self.reading.exhausted and bool(records)
        details = {"下一页": self._page_token("read_profile", dict(person=key, offset=offset+len(entries), topic=topic, limit=limit))} if more else {}
        status = "找到" if records else "本轮阅读额度已用完" if entries else "没有可用档案资料"
        return self._person_result(key, "read_profile", status, records,
                                   有效条目=count, 返回条数=len(records), 还有更多=more, **details)

    def summarize_person(self, person, period=None, days=None, limit=None, all_history=False, date_from=None, date_to=None,
                         sample_size=100):
        number(sample_size, 100)
        if (period not in (None, "今天", "昨天", "上周", "上个月") or days is not None and
                (type(days) is not int or not 1 <= days <= 36500 or period) or
                limit is not None and (type(limit) is not int or not 1 <= limit <= 5000) or
                type(all_history) is not bool or all_history and (period or days)):
            raise ContextToolError()
        key, issue = self._target(person)
        if issue:
            return issue
        target = self.people[key]
        if not target["wxid"]:
            return self._person_result(key, "summarize_person", "没有已确认的发言账号")
        q, _ = self._query(key, days=days, period=period, date_from=date_from, date_to=date_to, firsthand=False)
        limited = limit or (None if period or days or all_history or date_from or date_to or self.bounds.get("period")
                            or self.bounds.get("days") or self.bounds.get("date_from") or self.bounds.get("date_to") else 200)
        total = q.rows("SELECT count(*) n FROM matched")[0]["n"]
        candidates = min(total, limited) if limited is not None else total
        scope = period or self.bounds.get("period") or (f"提问前{days}天" if days else f"允许范围内最近{limited}条" if limited else "允许范围全部发言")
        if not candidates:
            return self._person_result(key, "summarize_person", "该范围没有可总结的聊天", 范围=scope, 覆盖条数=0)
        size = min(candidates, sample_size, self.reading.available or sample_size)
        rows = q.page("spread", size, 0, latest=limited)
        if self.summarize_in_reply:
            material = self.messages([{**row, "speaker_name": target["name"]} for row in rows], scope=q, spread=True)
            return self._person_result(key, "summarize_person", "已取样供正文归纳" if material else "本轮阅读额度已用完",
                                       消息=material, 范围=scope, 候选条数=candidates, 覆盖条数=len(material))
        sample = []
        sizes = allocate_limits([len(row["text"].encode("utf-8")) for row in rows], self.reading.available_bytes)
        for row, size in zip(rows, sizes):
            excerpt = self.reading.excerpt(("消息", row["id"]), row["text"], additional_bytes=size)
            if excerpt:
                sample.append({**row, "text": excerpt})
        rows = sorted(sample, key=lambda r: r["id"])
        details = {"范围": scope, "候选条数": candidates, "覆盖条数": len(rows)}
        if not rows:
            return self._person_result(key, "summarize_person", "本轮阅读额度已用完", **details)
        member = Member(self.room, target["name"], target["name"], target["wxid"], tuple(target["aliases"]))
        snapshot = ChatSnapshot(member, self.snapshot.day, self.snapshot.generation, tuple(rows), "recent", self.snapshot.anchor_id)

        def current():
            with self.guard():
                return self.members.snapshot_is_current(snapshot)

        try:
            if self.summary_model is None:
                raise LLMError("总结模型暂不可用")
            summary = ChatSummarizer(self.summary_model, display_timezone=self.display_timezone).summarize(snapshot, rows, current=current)
        except LLMContentBlocked:
            raise
        except (LLMError, TimeoutError):
            ordinary, _, _, _ = summary_attribution(rows)
            samples = self.messages([{**row, "speaker_name": target["name"]} for _, row in ordinary[-2:]])
            return self._person_result(key, "summarize_person", "总结暂不可用", 消息=samples, **details)
        record = self.record("聊天总结", summary, 人物=target["name"], 人物编号=key, 首条消息=rows[0]["id"],
                             末条消息=rows[-1]["id"], 原始消息=[r["id"] for r in rows], **details)
        return self._person_result(key, "summarize_person", "找到", [record], **details)

    def read_context(self, source, offset=None, length=800, match=None, neighbors=None):
        radius = number(neighbors,5,minimum=0) if neighbors is not None else 5
        if not isinstance(source, str) or "消息编号" not in self.records.get(source, {}):
            raise ContextToolError()
        mid = self.records[source]["消息编号"]
        if source in self._message_scopes or offset is not None or match is not None or neighbors is not None or self.bounds:
            q = self._message_scopes.get(source)
            if q is None:
                if self.targets:
                    raise ContextToolError("消息不在已确认范围")
                q, _ = self._query(speaker="any", firsthand=False)
            rows = q.rows("SELECT * FROM matched WHERE id=?", mid)
            if not rows:
                raise ContextToolError("消息不在本轮范围")
            row, entry = rows[0], self.records[source]
            text = row["text"]
            start = number(offset or 0, len(text), minimum=0)
            if match is not None:
                if not isinstance(match, str) or not 1 <= len(match) <= 80:
                    raise ContextToolError("定位词无效")
                pos = text.casefold().find(match.casefold(), start)
                if pos < 0:
                    return {"状态": "原文无此词"}
                start = max(start, pos-120)
            end = min(len(text), start+number(length, 2000))
            excerpt = self.reading.excerpt(("消息", mid), text[start:end], start)
            if not excerpt:
                return {"状态": "本轮阅读额度已用完"}
            end = start + len(excerpt)
            focus = self.record(entry["类别"], excerpt, 消息编号=mid, 发言人=entry["发言人"], 时间=entry["时间"],
                                原始消息=[mid], 起点=start, 全文字数=len(text))
            if row["reply_to"]:
                focus["回复目标消息编号"] = row["reply_to"]
            self._message_scopes[focus["来源编号"]] = q
            before = q.rows("SELECT * FROM matched WHERE id<? ORDER BY id DESC LIMIT ?", mid, radius)
            after = q.rows("SELECT * FROM matched WHERE id>? ORDER BY id LIMIT ?", mid, radius)
            adjacent = self.messages(self.members.label_speakers([*reversed(before), *after], self.room), scope=q)
            result = {"状态": "找到", "焦点": focus, "前后文": adjacent, "下个原文位置": end if end < len(text) else None}
            if radius and row["reply_to"]:
                linked = q.rows("SELECT * FROM matched WHERE id=?", row["reply_to"])
                reference = self.messages(self.members.label_speakers(linked, self.room), scope=q)
                if reference:
                    result["实际回复对象"] = reference[0]
            return result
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
            reference = self.messages(self.members.label_speakers(target, self.room))
            if reference:
                result["实际回复对象"] = reference[0]
        return result

    def read_memory(self, person="", topic="", limit=16, cursor=None):
        if (not isinstance(person, str) or not isinstance(topic, str) or len(topic) > 180
                or person and person not in self._identified or not (person or topic.strip() or self.bounds)):
            raise ContextToolError()
        if person:
            return self.read_profile(person, topic=topic.strip(),limit=limit,cursor=cursor)
        elif self.bounds:
            offset=0
            if cursor is not None:
                args=self._resume(cursor,"read_memory",None)
                topic,limit,offset=args["topic"],args["limit"],args["offset"]
            limit=number(limit,100)
            count=sum(self._profile(None,counts=True,topic=topic).values())
            entries = self._profile(None,topic=topic,limit=min(limit,self.reading.available or limit),offset=offset)
            records = self._memory_records(entries,person)
            more=offset+len(entries)<count and not self.reading.exhausted and bool(records)
            result={"状态":"找到" if records else "本轮阅读额度已用完" if entries else "未找到","有效条目":count,"返回条数":len(records),
                    "还有更多":more,"资料":records,"消息":[]}
            if more:
                result["下一页"]=self._page_token("read_memory",dict(topic=topic,limit=limit,offset=offset+len(entries)))
            return result
        else:
            entries = [row for row in self.knowledge.search(self.room, topic, limit=16) if row["scope"] == "group"]
        records = self._memory_records(entries[:16], person)
        if person:
            return self._person_result(person, "read_memory", "找到" if records else "未找到档案条目", records)
        return {"状态": "找到" if records else "未找到", "资料": records}

    def _memory_records(self, entries, person):
        records = []
        sizes = allocate_limits([len(row["content"].encode("utf-8")) for row in entries], self.reading.available_bytes)
        for row, size in zip(entries, sizes):
            excerpt = self.reading.excerpt(("档案", row["id"], row["revision"]), row["content"], additional_bytes=size)
            if excerpt:
                records.append(self.record(row["kind"], excerpt, 条目=row["slot"], 更新时间=row["updated_at"],
                               人物=self.people[person]["name"] if person else "本群", 人物编号=person,
                               条目编号=row["id"], 修订=row["revision"], 全文字数=len(row["content"]),
                               原始出处=row.get("sources") or row.get("last_source_at"), 当前依据="人工修订" if row.get("manual") else row["kind"],
                               原始消息=row.get("root_ids", [])))
        return records
