"""Focused tests for the static half of the voice release gate."""
from pathlib import Path
import json
from tempfile import TemporaryDirectory
import textwrap
import unittest

from tools.reply_voice_lint import Scanner, scan_tree


class ReplyVoiceLintTests(unittest.TestCase):
    def hits(self, fragment):
        return Scanner("plugins/newly_added/handler.py").scan(textwrap.dedent(fragment))

    def test_catches_literals_variables_formatting_alias_and_same_line_per_helper(self):
        for snippet in (
            'ctx.reply(msg, "请重新发。")',
            'ctx.reply_at(msg, text="This is a fixed reply.")',
            'notice = "请重发"\nctx.reply(msg, notice)',
            'notice = f"换一个编号 {number}"\nctx.reply(msg, notice)',
            'notice = "请补上 {}。".format(field)\nctx.reply(msg, notice)',
            'notice = "请补上 %s。" % field\nctx.reply(msg, notice)',
            'notice = "想继续请再发：" + user_line\nctx.reply(msg, notice)',
            'notice = "\\n".join(["请重发", user_line])\nctx.reply(msg, notice)',
            'send = ctx.reply\nsend(msg, "请重发消息。")',
            'def body(text):\n    return "请补发：" + text\nctx.reply(msg, body(value))',
            'def wrapper(text):\n    ctx.reply(msg, text)\nwrapper("请说清楚。")',
            'def wrapper(context, message, text):\n    context.reply(message, text)\nwrapper(ctx, msg, "请再发。")',
            'if ready:\n    text = "请重新发。"\nelse:\n    text = llm.complete_text(prompt)\nctx.reply(msg, text)',
        ):
            with self.subTest(snippet=snippet):
                self.assertTrue(self.hits(snippet), snippet)

    def test_preserves_model_role_prompts_logs_user_text_and_wire_payload(self):
        self.assertEqual(self.hits('''
            model = ctx.llm_for(message, for_reply=True)
            prose = model.complete_text("请按口吻写一句解释", details)
            command = f"/生图 {message.text}"
            logger.info("编号不存在：%s", number)
            ctx.reply(message, prose + "\\n" + command)
            ctx.reply(message, message.text)
            ctx.reply_at(message, "@" + name + "\\u2005\\n" + prose)
            ctx.service.send_image(message.chat_id, "固定相对文件.png")
            ctx.reply_voice(message, "audio.wav", transcript="内部语音转写")
        '''), [])

    def test_existing_and_new_plugins_and_adapters_are_discovered_automatically(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            paths = (
                "plugins/unknown_new/group/feature.py",
                "wxbot_framework/new_adapter.py",
                "native/new_transport.py",
            )
            for relative in (*paths, "tools/just_a_test.py"):
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('ctx.reply(msg, "这里是固定解释。")', encoding="utf8")
            self.assertEqual([hit.path for hit in scan_tree(root)], list(paths))


    def test_approved_existing_reply_does_not_exempt_same_module_or_changed_branch(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            path = "plugins/kept_rules/handler.py"
            module, tools = root / path, root / "tools"
            module.parent.mkdir(parents=True)
            tools.mkdir()
            original = """
def kept(ctx, msg, state):
    body = "管理查询暂未可用。" if state else get_model_reply()
    ctx.reply(msg, body)
"""
            module.write_text(original, encoding="utf8")
            hit, = scan_tree(root)
            (tools / "reply_voice_exceptions.json").write_text(
                json.dumps([{"fingerprint": hit.fingerprint, "count": 1, "reason": "approved management path"}]),
                encoding="utf8")
            self.assertEqual(scan_tree(root), [])
            same_code_second_site = original + "    ctx.reply(msg, body)\n"
            module.write_text(same_code_second_site, encoding="utf8")
            self.assertEqual(len(scan_tree(root)), 1, "an extra copy must not inherit the one-site exemption")
            new_prose = original.replace("else get_model_reply()", 'else "正在用未批准的固定话术。"')
            module.write_text(new_prose, encoding="utf8")
            self.assertEqual([h.text for h in scan_tree(root)], ["正在用未批准的固定话术。"])
            new_handler = original + '\ndef new(ctx, msg):\n    ctx.reply(msg,"管理查询暂未可用。")\n'
            module.write_text(new_handler, encoding="utf8")
            self.assertEqual([h.scope for h in scan_tree(root)], ["new"])
