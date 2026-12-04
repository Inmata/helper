"""从 Git 还原取证时的源码，在临时目录复跑全仓不变量证据。"""

import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile


ROOT = Path(__file__).resolve().parent
REPOSITORY = ROOT.parents[2]
BASELINE = "f6582b7d8875027cc52703ded0c30434854ebb51"
AUDIT = "0bdbef0ef3c3a11f3406e829ae59b4f50368aab6"
FROZEN_CHANGES = (
    "tests/test_architecture.py",
    "tests/test_song_request.py",
    "wxbot_framework/app/upgrades.py",
    "wxbot_framework/conversation/correction_capture.py",
    "wxbot_framework/conversation/correction_lookup.py",
    "wxbot_framework/memory/corrections.py",
    "wxbot_framework/memory/knowledge.py",
)
PACKAGES = (
    "交付", "学习", "额度", "交接复核", "持久复核", "队列复核",
    "索引补查", "快审返工", "证明补全", "入口收尾", "资料收尾", "回复收尾",
)


def export_source(destination, revision, paths=()):
    command = ["git", "-C", str(REPOSITORY), "archive", "--format=zip", revision]
    if paths:
        command.extend(("--", *paths))
    archive = subprocess.check_output(command)
    with zipfile.ZipFile(io.BytesIO(archive)) as files:
        files.extractall(destination)


def main():
    requested = sys.argv[1:] or PACKAGES
    for package in requested:
        if package not in PACKAGES:
            raise SystemExit(f"未知工作包 {package}")

    run = Path(tempfile.mkdtemp(prefix="helper-invariants-"))
    print(f"复跑目录 {run}", flush=True)
    source = run / "现场"
    export_source(source, BASELINE)
    export_source(source, AUDIT, FROZEN_CHANGES)

    # 部分工作包共用脚本，并读取或重写各自的结果表。
    for package in PACKAGES:
        shutil.copytree(ROOT / package, run / package)

    for package in requested:
        print(f"正在复跑 {package}", flush=True)
        subprocess.run(
            [sys.executable, "-B", str(run / package / "replay.py")],
            cwd=source,
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
            check=True,
        )


if __name__ == "__main__":
    main()
