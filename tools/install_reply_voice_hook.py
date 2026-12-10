"""Install the versioned reply-voice hook for this worktree only."""

from pathlib import Path
import os
import subprocess


def git(*args, allowed_failure=False):
    result = subprocess.run(("git", *args), capture_output=True, check=not allowed_failure)
    return result.stdout.rstrip(b"\r\n")


def main():
    if git("config", "--bool", "--get", "extensions.worktreeConfig", allowed_failure=True) != b"true":
        raise SystemExit("未启用 Git worktree 独立配置；不修改共享设置。")
    local_dir = Path(os.fsdecode(git("rev-parse", "--absolute-git-dir")))
    installed_dir = local_dir / "reply-voice-hooks"
    existing = os.fsdecode(git("config", "--get", "core.hooksPath", allowed_failure=True))
    if existing and Path(existing) != installed_dir:
        raise SystemExit(f"已配置其他 Git 钩子目录：{existing}；不会覆盖。")
    if not existing:
        default = Path(os.fsdecode(git("rev-parse", "--path-format=absolute", "--git-path", "hooks")))
        active_defaults = (sorted(item.name for item in default.iterdir() if not item.name.endswith(".sample"))
                           if default.exists() else [])
        if active_defaults:
            raise SystemExit(f"默认钩子目录已有内容：{active_defaults}；不会停用这些钩子。")
    source = git("show", "HEAD:.githooks/pre-commit") + b"\n"
    target = installed_dir / "pre-commit"
    if target.exists() and target.read_bytes() != source:
        raise SystemExit(f"已存在不同的本地钩子：{target}；请人工检查，不自动替换。")
    installed_dir.mkdir(exist_ok=True)
    target.write_bytes(source)
    target.chmod(0o755)
    git("config", "--worktree", "core.hooksPath", installed_dir.as_posix())
    print(f"已安装到此 worktree：{installed_dir}")


if __name__ == "__main__":
    main()
