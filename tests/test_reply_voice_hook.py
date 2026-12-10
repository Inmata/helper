"""Exercise a real Git pre-commit hook in a disposable repository."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
TOOL_FILES = (
    ".gitattributes", ".githooks/pre-commit", "tools/install_reply_voice_hook.py",
    "tools/reply_voice_gate.py", "tools/reply_voice_lint.py", "tests/test_reply_voice_lint.py",
)

MINI_REPLAY = '''
import unittest
from plugins.future_plugin import handle

class MiniReplay(unittest.TestCase):
    def test_the_model_speaks_and_command_survives(self):
        for voice in ("把下面这句另发我。", "请单独发下边这条。"):
            received = []
            ctx = type("Context", (), {"reply": lambda self, message, text: received.append(text)})()
            handle(ctx, "msg", lambda: voice, "测试")
            self.assertEqual(received, [voice + "\\n/生图 测试"])
'''

BAD = '''
def handle(ctx, message, model, data):
    note = "这个说明一直是写死的。"
    ctx.reply(message, note + "\\n" + f"/生图 {data}")
'''

GOOD = '''
def handle(ctx, message, model, data):
    note = model()
    ctx.reply(message, note + "\\n" + f"/生图 {data}")
'''


@unittest.skipUnless(shutil.which("git"), "Git required for pre-commit proof")
class ReplyVoiceGitHookTests(unittest.TestCase):
    def test_actual_git_commit_checks_index_and_blocks_while_working_copy_is_green(self):
        with TemporaryDirectory(prefix="voice-hook-proof-") as path:
            root = Path(path)

            def run(*args, ok=True):
                env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
                env.update(HELPER_REPLY_VOICE_PYTHON=sys.executable, PYTHONUTF8="1",
                           PYTHONDONTWRITEBYTECODE="1", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
                proc = subprocess.run(args, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                      encoding="utf8", errors="replace", timeout=30)
                if ok:
                    self.assertEqual(proc.returncode, 0, proc.stdout)
                return proc

            run("git", "init")
            run("git", "config", "--local", "user.name", "Reply Voice Fixture")
            run("git", "config", "--local", "user.email", "reply-voice@fixture.invalid")
            run("git", "config", "--local", "commit.gpgsign", "false")
            run("git", "config", "--local", "extensions.worktreeConfig", "true")
            for relative in TOOL_FILES:
                dest = root / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / relative, dest)
            (root / "tests" / "test_reply_voice_contract.py").write_text(MINI_REPLAY, encoding="utf8")
            for module in ("test_reply_voice_writer", "test_voice_image_and_chat",
                           "test_voice_misc_features", "test_voice_song_and_voice"):
                # This disposable repository has one miniature replay, not the application.
                (root / "tests" / f"{module}.py").write_text("# fixture module\n", encoding="utf8")

            run("git", "add", "--all")
            run("git", "commit", "-m", "bootstrap isolated gate fixture")
            baseline = run("git", "rev-parse", "HEAD").stdout.strip()

            conflict = root / ".git" / "hooks" / "commit-msg"
            conflict.parent.mkdir(exist_ok=True)
            conflict.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
            refused = run(sys.executable, "-X", "utf8", "-B", "tools/install_reply_voice_hook.py", ok=False)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("commit-msg", refused.stdout)
            self.assertEqual(conflict.read_text(encoding="ascii"), "#!/bin/sh\nexit 0\n")
            conflict.rename(root / "saved-hook-in-fixture-only")
            run(sys.executable, "-X", "utf8", "-B", "tools/install_reply_voice_hook.py")

            plugin = root / "plugins" / "future_plugin.py"
            plugin.parent.mkdir()
            plugin.write_text(BAD, encoding="utf8")
            run("git", "add", "--", "plugins/future_plugin.py")
            plugin.write_text(GOOD, encoding="utf8")  # Leave the bad version in the index.
            blocked = run("git", "commit", "-m", "must not let a working-tree edit bypass the gate", ok=False)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("VOICE plugins/future_plugin.py:", blocked.stdout)
            self.assertIn("VOICE gate: BLOCKED", blocked.stdout)
            self.assertEqual(run("git", "rev-parse", "HEAD").stdout.strip(), baseline)

            run("git", "add", "--", "plugins/future_plugin.py")
            successful = run("git", "commit", "-m", "model writes the note; exact command unchanged")
            self.assertIn("VOICE lint: 0", successful.stdout)
            self.assertIn("VOICE gate: PASS", successful.stdout)
            self.assertNotEqual(run("git", "rev-parse", "HEAD").stdout.strip(), baseline)
