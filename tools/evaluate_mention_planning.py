"""用虚构群消息驱动生产艾特入口，记录实际本地收件及提示指纹。默认不请求模型。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import partial
import hashlib
import json
import logging
from pathlib import Path
import subprocess
import sys
import time
from types import ModuleType


ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "tests" / "fixtures" / "mention_planning_quality_cases.json"
SOURCES = ("plugins/mention_chat/__init__.py", "wxbot_framework/conversation/dialogue.py",
           "wxbot_framework/conversation/personality.py")
ROOM = "18000001@chatroom"
SPEAKER = "wxid_eval_member"
BOT = "wxid_eval_bot"


class TextInbox:
    session_id = "evaluation"

    def __init__(self):
        self.parts = []

    def send_text(self, room, text):
        self.parts.append({"room": room, "text": text, "mentions": []})
        return True

    def send_at_text(self, room, text, members):
        self.parts.append({"room": room, "text": text, "mentions": list(members)})
        return True

    def stop(self):
        return True


class OfflineTools:
    def __getattr__(self, name):
        raise ValueError("本评测只允许文字生成与 Jev 判断")


def run_case(case, repeat, source, config):
    sys.path[:0] = [str(source), str(source / "tests")]
    lore = ModuleType("wxbot_framework.lore")
    lore.GROUP_LORE = "本群是虚构的评测群，群友偶尔交流项目和生活安排。"
    sys.modules[lore.__name__] = lore
    from support.recyclable_tempdir import RecyclableTemporaryDirectory
    from plugins import mention_chat
    from plugins.mention_chat import Plugin, image_reply, portraits
    from wxbot_framework.conversation.members import MemberStore
    from wxbot_framework.memory.knowledge import KnowledgeStore
    from wxbot_framework.messaging.mentions import strip_at_labels
    from wxbot_framework.sdk import Message, PluginContext, ServiceFacade
    from wxbot_framework.timeutil import describe_local

    result = {**case, "repeat": repeat, "writing": []}
    with RecyclableTemporaryDirectory() as temp:
        home = Path(temp)
        image_reply.OUTPUT_DIR = home / "image-output"
        portraits.PORTRAIT_ROOT = home / "portrait"
        member_config = home / "members.json"
        member_config.write_text(json.dumps({"history_enabled": True, "daily_clear": False,
                                             "database_file": "eval.db", "groups": {ROOM: []}}), "utf-8")
        calendar = datetime.fromisoformat(case["now"])
        mention_chat.Dialogue = partial(mention_chat.Dialogue, clock=lambda: calendar,
                                        display_timezone="Asia/Shanghai")
        expected_clock = describe_local(calendar, "Asia/Shanghai")
        members = MemberStore(member_config, BOT, now=lambda: calendar)
        service = ServiceFacade(text_delay={"enabled": False})
        backend = TextInbox()
        service.bind(backend)
        plugin = Plugin()
        ctx = None
        try:
            members.initialize()
            members.register("小舟", ROOM, SPEAKER)
            knowledge = KnowledgeStore(members)
            knowledge.initialize()
            ctx = PluginContext("mention_chat", {}, service, {"group.text.mention"},
                                llm_config_path=config, member_store=members, knowledge_store=knowledge,
                                room_state_store=members.room_state, display_timezone="Asia/Shanghai")
            ctx._magpie = OfflineTools()
            llm = ctx.llm
            result["model"] = llm.model
            complete = llm.complete_text

            def observe(system, user, **options):
                current = next((line.removeprefix("【当前时间】") for line in str(user).splitlines()
                                if line.startswith("【当前时间】")), None)
                result["writing"].append({"system_sha256": hashlib.sha256(system.encode()).hexdigest(),
                                          "question_in_input": case["question"] in str(user),
                                          "current_time": current, "clock_matches_case": current == expected_clock,
                                          "detail": options.get("detail", False)})
                return complete(system, user, **options)

            llm.complete_text = observe
            plugin.on_load(ctx)
            message = Message("@评测机器人\u2005" + case["question"], ROOM, sender_id=SPEAKER, is_group=True,
                              sequence=1, dispatch_sequence=1, dispatch_epoch=backend.session_id,
                              session_id=backend.session_id, data={"is_at_self": True, "at_members": [BOT]})
            members.record(message)
            members.turns.observe(message)
            plugin.on_message(message, ctx)
            cutoff = time.monotonic() + 260
            while plugin.has_pending_callbacks() and time.monotonic() < cutoff:
                time.sleep(0.05)
            if plugin.has_pending_callbacks():
                result["state"] = "pending"
            else:
                result["state"] = "delivered" if backend.parts else "no-delivery"
            if result["state"] == "delivered" and not any(
                    item["question_in_input"] and item["clock_matches_case"] for item in result["writing"]):
                result["state"] = "missing-writing-trace"
            result["receipts"] = [
                {"kind": row[0], "status": row[1], "output": row[2]}
                for row in members.connection().execute(
                    "SELECT kind,status,output FROM reply_receipts WHERE source_id=? ORDER BY id",
                    (members.message_id(message),))
            ]
            result["reply"] = "\n".join(strip_at_labels(part["text"]).strip() for part in backend.parts)
        finally:
            try:
                if ctx is not None:
                    plugin.on_unload(ctx)
            finally:
                service.close()
                members.close()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="请求现有配置的真实模型")
    parser.add_argument("--source", type=Path, default=ROOT, help="生产源码根目录，可用 Git 隔离归档")
    parser.add_argument("--llm-config", type=Path, default=ROOT / "llm_config.json")
    parser.add_argument("--case", action="append", help="按 ID 选择，可重复")
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--out", type=Path, help="输出 JSONL 文件，须为新文件")
    parser.add_argument("--worker", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    cases = {case["id"]: case for case in json.loads(CASES.read_text(encoding="utf-8"))}
    selection = args.case or list(cases)
    if set(selection) - cases.keys() or args.repeat < 1 or not 1 <= args.jobs <= 3:
        parser.error("检查样本编号、重复次数与并发数（1 至 3）")
    if not args.run:
        for name in selection:
            print(json.dumps(cases[name], ensure_ascii=False))
        return
    source, config = args.source.resolve(), args.llm_config.resolve()
    if args.worker is not None:
        logging.disable(logging.CRITICAL)
        try:
            result = run_case(cases[selection[0]], args.worker, source, config)
        except Exception as error:
            result = {**cases[selection[0]], "repeat": args.worker, "state": "runner-error",
                      "error_kind": type(error).__name__}
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return
    if args.out is None:
        parser.error("--run 必须指定 --out")
    fingerprints = {path: hashlib.sha256((source / path).read_bytes()).hexdigest() for path in SOURCES}

    def launch(pair):
        name, repeat = pair
        command = [sys.executable, "-X", "utf8", "-B", str(Path(__file__).resolve()),
                   "--run", "--worker", str(repeat), "--case", name, "--source", str(source),
                   "--llm-config", str(config)]
        try:
            trial = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", timeout=275)
            result = json.loads(trial.stdout.splitlines()[-1]) if trial.returncode == 0 else None
        except (subprocess.TimeoutExpired, ValueError, IndexError):
            result = None
        if result is None:
            result = {**cases[name], "repeat": repeat, "state": "runner-error"}
        return {**result, "sources": fingerprints}

    tasks = [(name, repeat) for name in selection for repeat in range(1, args.repeat + 1)]
    incomplete = False
    with args.out.open("x", encoding="utf-8") as stream, ThreadPoolExecutor(max_workers=args.jobs) as pool:
        for row in pool.map(launch, tasks):
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            stream.flush()
            print(row["id"], row["repeat"], row["state"], flush=True)
            incomplete |= row["state"] != "delivered"
    return int(incomplete)


if __name__ == "__main__":
    sys.exit(main())
