import random

from .._shared.stickers import sticker_catalog
from wxbot_framework.commands import command_text
from wxbot_framework.conversation.reply_voice import reply_in_voice


class Plugin:
    def on_message(self, message, ctx):
        if not message.is_group:
            return
        parts = command_text(message.text).split(maxsplit=1)
        if not parts or parts[0] != "/表情":
            return
        stickers = sticker_catalog()
        if not stickers:
            return
        name = parts[1] if len(parts) == 2 else random.choice(tuple(stickers))
        path = stickers.get(name)
        if path is None:
            reply_in_voice(ctx, message, intent="没有找到这款表情，告诉群友可以从给出的真实清单中选。",
                           facts={"未找到的名称": name, "可选数量": len(stickers)},
                           verbatim=("、".join(stickers),))
        elif ctx.reply_image(message, path):
            ctx.logger.info("群表情包已发送：%s", name)
        else:
            reply_in_voice(ctx, message, intent="告诉群友表情发送未成功，不编原因或声称已送达。",
                           facts={"表情名称": name, "发送状态": "未成功"})
