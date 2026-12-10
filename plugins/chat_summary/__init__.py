"""按指定条数或今天的范围总结，默认跨天最近200条。"""
from dataclasses import replace
from wxbot_framework.commands import command_text, effective_text
from wxbot_framework.integrations.llm import LLMError
from wxbot_framework.conversation.members import MemberError, SnapshotExpired
from wxbot_framework.conversation.reply_voice import reply_in_voice
from wxbot_framework.conversation.summary import ChatSummarizer, split_text
from wxbot_framework.timeutil import format_local

USAGE = "用法：/总结群聊 [1—5000条或今天]；/总结 昵称 [1—5000条或今天]"


def parse(text):
    parts = command_text(text).split(maxsplit=1)
    if not parts or parts[0] not in ("/总结", "/总结群聊"):
        return None
    group = parts[0] == "/总结群聊"
    argument = parts[1].strip() if len(parts) > 1 else ""
    scope, count, name = "recent", 200, None
    if group:
        token = argument
    else:
        if not argument:
            raise MemberError(USAGE)
        tail = argument.rsplit(maxsplit=1)
        if len(tail) == 2 and (tail[1].isdigit() or tail[1] == "今天"):
            name, token = tail
        else:
            name, token = argument, ""
    if token == "今天":
        scope = "today"
    elif token:
        if not token.isdigit() or not 1 <= int(token) <= 5000:
            raise MemberError(USAGE)
        count = int(token)
    return group, name, scope, count


class Plugin:
    def on_load(self, ctx):
        self.members = ctx.members
        if not self.members.history_enabled:
            raise ValueError("聊天总结需要 history_enabled=true")
        self.chunk_chars = ctx.config.get("chunk_chars", 16000)

    def on_message(self, message, ctx):
        if (message.type != 1 or not message.is_group or message.chat_id not in self.members.groups or
                message.data.get("bot_generated")):
            return
        try:
            parsed = parse(message.text)
            if parsed is None:
                return
            group, name, scope, count = parsed
            anchor = self.members.message_id(message) or self.members.latest_id(message.chat_id) + 1
            if scope == "today":
                snapshot = (self.members.today_group_snapshot(message.chat_id) if group else
                            self.members.today_snapshot(name, message.chat_id))
                snapshot = replace(snapshot, anchor_id=anchor, messages=tuple(row for row in snapshot.messages
                    if row["id"] < anchor and effective_text(row["text"])))
            else:
                snapshot = self.members.recent_snapshot(message.chat_id, name=name, limit=count, before_id=anchor)
        except MemberError as error:
            if str(error) == USAGE:
                reply_in_voice(ctx, message, intent="说明该总结指令用法不对，准确保留两个可用命令和范围。",
                               facts={"状态": "命令参数无效或缺失"}, verbatim=(USAGE,))
            else:
                reply_in_voice(ctx, message, intent="如实说明无法选择总结对象，人物绑定须由管理员维护。",
                               facts={"选择结果": str(error), "谁能维护人物绑定": "管理员"}, required=("管理员",))
            return
        rows = snapshot.messages
        personality = ctx.personality(message)
        guard = lambda: ctx.response_guard(snapshot, personality)
        try:
            if not rows:
                reply_in_voice(ctx, message, intent="告诉群友所选范围没有可总结的原话，不编内容。",
                               facts={"范围": "今天" if scope == "today" else "最近",
                                      "要求条数": count if scope == "recent" else None, "可总结条数": 0},
                               personality=personality, delivery_guard=guard)
                return
            summarizer = ChatSummarizer(ctx.llm_for(message, personality=personality, for_reply=True),
                                       chunk_chars=self.chunk_chars,
                                       display_timezone=ctx.display_timezone)
            summary = summarizer.summarize(snapshot, rows,
                current=lambda: self.members.snapshot_is_current(snapshot))
            start, end = [format_local(row["received_at"], ctx.display_timezone)
                          for row in (rows[0], rows[-1])]
            label = "今日" if scope == "today" else "最近"
            target = "群聊总结" if group else snapshot.member.name + " 聊天总结"
            participants = f"，{len({row['sender_id'] for row in rows})}人" if group else ""
            title = f"{label}{target}（实际{len(rows)}条{participants}）\n{start} — {end}\n"
            for part in split_text(title + summary):
                if not ctx.reply(message, part, delivery_guard=guard):
                    raise RuntimeError("原生文本发送未成功")
            ctx.logger.info("聊天总结完成：room=%s records=%d", message.chat_id, len(rows))
        except SnapshotExpired:
            ctx.logger.info("聊天总结已取消：上下文已重置或原始记录失效")
        except LLMError as error:
            ctx.logger.warning("聊天总结失败：%s", error)
            try:
                reply_in_voice(ctx, message, intent="说明这次总结没有生成，可以稍后发起新的总结，不承诺结果。",
                               facts={"总结状态": "失败，尚无已核实结果"}, personality=personality,
                               delivery_guard=guard)
            except SnapshotExpired:
                pass
