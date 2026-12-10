"""知识查询与维护；权限始终由实际消息作者判断。"""
from contextlib import contextmanager
import re

from wxbot_framework.commands import command_text, help_text, unknown_command_reply
from wxbot_framework.conversation.members import MemberError, SnapshotExpired, parse_aliases
from wxbot_framework.conversation.profiles import profile_messages, suggest_people, write_profile
from wxbot_framework.conversation.reply_voice import reply_in_voice, write_reply
from wxbot_framework.conversation.slow_replies import SlowReplies
from wxbot_framework.conversation.summary import split_text
from wxbot_framework.integrations.llm import LLMError
from wxbot_framework.timeutil import format_local


class Plugin:
    def on_load(self, ctx):
        self.members, self.knowledge = ctx.members, ctx.knowledge
        ctx.llm
        self._slow = SlowReplies(ctx.logger, name="Knowledge")

    def has_pending_callbacks(self):
        return self._slow.busy()

    def on_unload(self, ctx):
        self._slow.close()
        self.members.profile_queries.clear()

    def on_message(self, message, ctx):
        if (not message.is_group or message.type != 1 or message.chat_id not in self.members.groups or
                message.data.get("bot_generated")):
            return
        parts = command_text(message.text).split(maxsplit=1)
        if message.data.get("profile_confirmation") or (parts and parts[0] == "/档案"):
            argument = parts[1].strip() if len(parts) == 2 else ""
            resume = lambda: self._profile_turn(message, ctx, argument)
            key = (message.session_id, message.chat_id, message.sender_id)
            if not self._slow.queue_if_active(key, resume):
                turn = resume()
                if not self._slow.handoff(key, turn):
                    turn.close()
            return
        if not parts:
            return
        command, argument = parts[0], parts[1].strip() if len(parts) == 2 else ""
        if command == "/记忆":
            if not argument:
                reply_in_voice(ctx, message, intent="告诉群友怎样按关键词查长期记忆。",
                               facts={"查询状态": "缺关键词"}, verbatim=("/记忆 关键词",))
                return
            items = self.knowledge.search(message.chat_id, argument)
            if not items:
                reply_in_voice(ctx, message, intent="如实告诉群友没有查到相关长期记忆。",
                               facts={"检索的关键词": argument, "结果": "没有找到相关长期记忆"})
                return
            # Parser-friendly records and factual data are not persona copy.
            for part in split_text(self.format_items(items, self.knowledge.display_timezone)):
                ctx.reply(message, part)
            return
        if command not in ("/纠正", "/忘记", "/关联人物", "/help"):
            if command.startswith("/") and not message.is_self:
                hint = unknown_command_reply(command, is_admin=self.members.is_admin(message.sender_id))
                if hint:
                    suggestion = re.search(r"/[\w-]+", hint).group()
                    facts = {"未识别的命令": command, "可尝试的准确命令": suggestion,
                             "需保留原描述和原引用": suggestion != "/help"}
                    reply_in_voice(ctx, message, intent="给出具体的命令纠正建议；没有可靠候选时就指向帮助。",
                                   facts=facts, verbatim=(suggestion,))
            return
        try:
            text = self.handle(command, argument, message)
        except (MemberError, ValueError) as error:
            text = str(error)
        for part in split_text(text):
            ctx.reply(message, part)

    def _profile_turn(self, message, ctx, argument):
        anchor = self.members.message_id(message) or self.members.latest_id(message.chat_id) + 1
        snapshot = self.members.recent_snapshot(message.chat_id, limit=50, before_id=anchor, context=True)
        personality = ctx.personality(message)

        @contextmanager
        def guard():
            with ctx.response_guard(snapshot, personality):
                if self._slow.stopped.is_set():
                    raise SnapshotExpired("档案插件已停止")
                yield

        try:
            with guard():
                pass
            blocks = None
            confirmation = message.data.get("profile_confirmation")
            if confirmation:
                if confirmation["entity_id"] is None:
                    reply_in_voice(ctx, message, intent="回应群友否认候选：未查询，可按这两种方式重新明确对象。",
                                   facts={"档案": "用户否认候选，这次未查询"}, personality=personality,
                                   verbatim=("/档案 名字", "/档案 @群友"), delivery_guard=guard)
                    return
                entity_id = confirmation["entity_id"]
            else:
                targets = [wxid for wxid in message.data.get("at_members", ()) if wxid != self.members.account]
                if len(targets) > 1:
                    raise MemberError("一次查一位群友，请发 /档案 @群友。")
                if targets or not argument:
                    entity = self.knowledge.member_entity(message.chat_id, targets[0] if targets else message.sender_id)
                else:
                    try:
                        entity = self.knowledge.find_entity(message.chat_id, argument)
                    except MemberError:
                        recent = [{"speaker": row["speaker_name"], "text": row["text"]} for row in snapshot.messages]
                        choices = suggest_people(ctx.llm, argument,
                                                 self.knowledge.profile_candidates(message.chat_id), recent)
                        facts = {"称呼": argument, "本群候选人数": len(choices)}
                        if not choices:
                            reply_in_voice(ctx, message, intent="没认出称呼。请对方补名字，或按给定命令直接艾特要查的人。",
                                           facts=facts, verbatim=("/档案 @群友",), personality=personality,
                                           delivery_guard=guard)
                            return
                        if len(choices) == 1:
                            name = choices[0]["name"]
                            sent = reply_in_voice(ctx, message, intent="请对方确认是不是唯一那位候选，答案只能是对或不是。",
                                                  facts={**facts, "候选姓名": name},
                                                  required=(name,), verbatim=("对 = 查询；不是 = 不查询",), personality=personality,
                                                  delivery_guard=guard)
                        else:
                            sent = reply_in_voice(ctx, message, intent="请从列表选一位，回复序号或名字。",
                                                  facts=facts, required=("序号", "名字"), personality=personality,
                                                  verbatim=tuple(f"{n}. {choice['name']}" for n, choice in enumerate(choices, 1)),
                                                  delivery_guard=guard)
                        if sent:
                            self.members.profile_queries.offer(message, choices, snapshot, personality)
                        return
                if entity["entity_key"].startswith("group:"):
                    items = self.knowledge.search(message.chat_id, "", entity_id=entity["id"])
                    name = entity["name"]
                    voice = write_reply(ctx, message,
                                        intent="介绍查询到的本群公共档案；没有长期资料就明确说明。不要编写档案内容。",
                                        facts={"公共档案名称": name, "条目数": len(items), "表达样本": "未达到最低30条或已停用"},
                                        personality=personality, delivery_guard=guard)
                    blocks = ([voice] if voice else [])
                    if items:
                        blocks.append(self.format_group_profile(name, entity, items, self.members.is_admin(message.sender_id)))
                    if not blocks:
                        return
                else:
                    entity_id = entity["id"]
            if blocks is None:
                material = self.knowledge.profile_material(message.chat_id, entity_id)
                if not material["memories"]:
                    reply_in_voice(ctx, message, intent="保留准确姓名，说明该群友还没有足够的档案资料，不要编写概览。",
                                   facts={"姓名": material["name"], "记忆数": 0}, required=(material["name"],),
                                   personality=personality, delivery_guard=guard)
                    return
                blocks = write_profile(ctx.llm_for(message, personality=personality, for_reply=True), material)
            for part in profile_messages(blocks):
                if not ctx.reply(message, part, delivery_guard=guard):
                    raise RuntimeError("档案文本发送未成功")
                yield
            ctx.logger.info("档案查询完成：room=%s sections=%d", message.chat_id, len(blocks) - 1)
        except SnapshotExpired:
            ctx.logger.info("档案查询已取消：上下文、人格或连接失效")
        except (MemberError, LLMError) as error:
            ctx.logger.warning("档案查询失败：%s", type(error).__name__)
            try:
                if isinstance(error, MemberError):
                    problem = str(error)
                    command = "/档案 @群友" if "/档案 @群友" in problem else ""
                else:
                    problem, command = "本次档案未能整理，不要展示未核实结果", "/档案"
                reply_in_voice(ctx, message, intent="如实说明档案没查成的原因，说明可行的下一步。",
                               facts={"结果": problem}, verbatim=(command,) if command else (),
                               personality=personality, delivery_guard=guard)
            except SnapshotExpired:
                pass

    def handle(self, command, argument, message):
        room, sender = message.chat_id, message.sender_id
        if command == "/help":
            return help_text(self.members.is_admin(sender))
        if command == "/关联人物":
            if not self.members.is_admin(sender):
                raise MemberError("只有管理员可以关联人物")
            targets = [wxid for wxid in message.data.get("at_members", ()) if wxid != self.members.account]
            from wxbot_framework.messaging.mentions import strip_at_labels
            if targets:
                name = strip_at_labels(argument).strip()
                if len(targets) != 1 or not name:
                    raise MemberError("用法：/绑定 @群友 人物名")
                target_wxid = targets[0]
            else:
                tokens = argument.split(maxsplit=1)
                if len(tokens) != 2:
                    raise MemberError("用法：/绑定 <@群友|M序号|微信昵称|wxid> <人物名>")
                target_wxid = self.members.resolve_member_target(room, tokens[0])
                name = tokens[1].strip()
            entity = self.knowledge.link(room, target_wxid, name, sender, create_if_missing=True)
            return f"已关联：{self.members.wechat_name(target_wxid) or self.members.display_name(target_wxid, room) or '该成员'} → {entity['name']}。"
        if command in ("/纠正", "/忘记"):
            values = argument.split(maxsplit=1)
            if (not values or not values[0].isdigit() or len(values) != (1 if command == "/忘记" else 2)):
                raise MemberError("用法：/忘记 编号" if command == "/忘记" else "用法：/纠正 编号 新内容")
            self.knowledge.edit(room, int(values[0]), sender, forget=command == "/忘记",
                                content=values[1] if len(values) == 2 else None)
            return "已停用该记忆，聊天原文仍保留。" if command == "/忘记" else "已纠正并保存修订记录。"

    @staticmethod
    def format_group_profile(name, entity, items, is_admin=False):
        aliases = parse_aliases(entity["aliases"])
        lines = [f"{name}（本群公共记忆）"]
        if aliases:
            lines.append("别名：" + "、".join(aliases))
        for item in items:
            prefix = f"#{item['id']} " if is_admin else ""
            lines.append(f"· {prefix}{item['content']}（{item['kind']}）")
        return "\n".join(lines)

    @staticmethod
    def format_items(items, display_timezone=None):
        lines = []
        for item in items:
            sources = item["sources"]
            date = format_local(
                sources[0]["source_time"] if sources else item["updated_at"],
                display_timezone, pattern="%Y-%m-%d")
            if any(source["origin"].startswith("seed:") for source in sources):
                origin = "space整理"
            elif any((source["origin"] or "").startswith("manual:") for source in sources):
                origin = "人工维护"
            else:
                origin = "聊天记录"
            lines.append(f"· {item['name']}｜{item['kind']}：{item['content']}（{origin}，{date}）")
        return "\n\n".join(lines)
