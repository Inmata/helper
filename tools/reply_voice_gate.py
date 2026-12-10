"""Run reply-voice lint and offline voice scenarios on HEAD checkout or staged files."""

import argparse
import io
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile


RUN_TESTS = """
from pathlib import Path
import sys
import unittest

root = Path.cwd()
sys.path[:0] = [str(root / "tests"), str(root)]
import test_reply_voice_contract as scenarios
import test_reply_voice_lint as static
import test_reply_voice_writer as writer
import test_voice_image_and_chat as images
import test_voice_misc_features as features
import test_voice_song_and_voice as song
suite = unittest.TestSuite((unittest.defaultTestLoader.loadTestsFromModule(scenarios),
                            unittest.defaultTestLoader.loadTestsFromModule(static),
                            unittest.defaultTestLoader.loadTestsFromModule(writer),
                            unittest.defaultTestLoader.loadTestsFromModule(images),
                            unittest.defaultTestLoader.loadTestsFromModule(features),
                            unittest.defaultTestLoader.loadTestsFromModule(song)))

result = unittest.TextTestRunner(verbosity=2).run(suite)
if not result.testsRun or result.skipped:
    print("VOICE: no results or skipped scenarios; gate cannot verify this snapshot.", file=sys.stderr)
sys.exit(not result.wasSuccessful() or not result.testsRun or bool(result.skipped))
"""


def git(root, *args):
    return subprocess.run(("git", "-C", str(root), *args), check=True, stdout=subprocess.PIPE).stdout


def run_checks(root):
    sys.path.insert(0, str(root))
    from tools.reply_voice_lint import scan_tree

    findings = scan_tree(root)
    for hit in findings:
        print(f"VOICE {hit.path}:{hit.line}: {hit.sink}: {hit.text}", flush=True)
    print(f"VOICE lint: {len(findings)} likely hard-coded reply site(s).", flush=True)
    env = {key: value for key, value in os.environ.items() if key not in ("PYTHONPATH", "PYTHONSTARTUP")}
    env.update(PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run((sys.executable, "-P", "-X", "utf8", "-B", "-c", RUN_TESTS), cwd=root, env=env)
    passed = not findings and result.returncode == 0
    print("VOICE gate: " + ("PASS" if passed else "BLOCKED"), flush=True)
    return int(not passed)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true", help="Freeze and verify the index, not the working tree")
    mode.add_argument("--checkout", action="store_true", help="Verify the checked-out source in CI")
    args = parser.parse_args(argv)
    root = Path(os.fsdecode(git(Path.cwd(), "rev-parse", "--show-toplevel")).strip())
    if not args.staged:
        return run_checks(root)
    tree = git(root, "write-tree").decode("ascii").strip()
    print(f"VOICE staged tree: {tree}", flush=True)
    with tempfile.TemporaryDirectory(prefix="helper-reply-voice-") as temp:
        # A commit tree is immutable. A second make-correct edit in the working copy
        # cannot race the gate. The candidate tree is materialized without .git.
        archive = git(root, "archive", "--format=tar", tree)
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
            tar.extractall(temp, filter="data")
        snapshot = Path(temp)
        # Verify the archive included every tracked Python input rather than trusting export-ignore.
        tracked = git(root, "ls-tree", "-rz", "--name-only", tree).split(b"\0")
        missing = [os.fsdecode(name) for name in tracked if name.endswith(b".py")
                   and not (snapshot / os.fsdecode(name)).is_file()]
        if missing:
            print(f"VOICE gate: staged snapshot omitted Python sources: {missing!r}", file=sys.stderr)
            return 1
        # Child interpreter resolves the module from the snapshot, not any already-loaded
        # working-tree imports. The launcher itself was also read from the index.
        env = {key: value for key, value in os.environ.items() if key not in ("PYTHONPATH", "PYTHONSTARTUP")}
        result = subprocess.run((sys.executable, "-P", "-X", "utf8", "-B", "-c",
                                 "import os,sys; sys.path.insert(0, os.getcwd()); from tools.reply_voice_gate import run_checks; from pathlib import Path; "
                                 "raise SystemExit(run_checks(Path.cwd()))"),
                                cwd=snapshot, env=env)
        return result.returncode


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf8")
    raise SystemExit(main())
