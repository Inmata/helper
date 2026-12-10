"""以隔离收件端重放历史输入。采样仅代表本地替身路径。"""

import argparse
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from datetime import datetime
from functools import wraps
from hashlib import sha256
import json
import os
import logging
import math
import sqlite3
from pathlib import Path
import socket
import subprocess
import sys
from threading import Lock
from time import monotonic_ns, sleep
from types import ModuleType
from unittest.mock import patch

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.acceptance.gateway import add_route_options, route_from_args


BOT = "wxid_acceptance_bot"
CASE = ContextVar("acceptance_case", default=None)
HISTORICAL_CLOCK = ContextVar("acceptance_history_clock", default=None)
PLUGINS = {"chat_records", "echo", "id_responder", "knowledge", "member_identity",
           "mention_chat", "personality", "chat_summary", "idiom_chain", "stickers"}


def timestamp(value):
    at = datetime.fromisoformat(value)
    if at.utcoffset() is None:
        raise ValueError("消息时间需要时区")
    return at


def read_cases(path, limit):
    manifest = json.loads(path.read_text(encoding="utf-8-sig"))
    if manifest["schema"] != 1:
        raise ValueError("仅支持 schema=1")
    selected = manifest["cases"][:limit]
    if not selected:
        raise ValueError("没有选到案例")
    if len({case["case_id"] for case in selected}) != len(selected):
        raise ValueError("案例编号重复")
    return sorted(selected, key=lambda case: timestamp(case["arrived_at"]))


def arrival_offsets(cases, scale, max_gap=None):
    offsets = []
    elapsed = 0.0
    previous = timestamp(cases[0]["arrived_at"])
    for case in cases:
        arrived = timestamp(case["arrived_at"])
        gap = (arrived - previous).total_seconds()
        if max_gap is not None:
            gap = min(gap, max_gap)
        elapsed += gap * scale
        offsets.append(elapsed)
        previous = arrived
    return offsets


def original_parts(case):
    return [
        item for item in case.get("receipts", ())
        if item["status"] == "submitted" and item.get("purpose", "answer") == "answer"
        and item["output"] != "我去翻翻群里的旧记录。"
    ]


def song_receipt(case):
    return next((output for part in original_parts(case) if part["kind"] == "voice"
                 and (output := part["output"]) and output.startswith("唱了")
                 and output.endswith(("（清唱）", "（带伴奏）"))), None)


def expectation(case):
    if "expectation" in case:
        return case["expectation"]
    parts = original_parts(case)
    if not parts:
        return None
    media = [part["kind"] for part in parts]
    if any(kind not in ("image", "text", "voice") for kind in media):
        return None
    if all(kind == "text" for kind in media):
        return "answer"
    return media[0] if len(media) == 1 else media


def fixture_text(case):
    parts = original_parts(case)
    if not parts or any(item["kind"] not in ("text", "voice") or not item["output"] for item in parts):
        return None
    return " ".join(item["output"] for item in parts)


def text_fixture_verdict(case, answers):
    parts = original_parts(case)
    if "expectation" in case or not parts or any(part["kind"] != "text" for part in parts):
        return {}
    expected = fixture_text(case)
    actual = [payload for medium, payload in answers if medium == "text"]
    normalized = lambda fragments: "".join("".join(fragment.split()) for fragment in fragments)
    same = None if expected is None else (
        bool(actual) and len(actual) == len(answers) and normalized(actual) == normalized([expected])
    )
    return dict(text_matches_fixture=same, historical_text_parts=len(parts), actual_text_parts=len(actual),
                text_validation="recorded_fixture_only",
                historical_answer_roles_known=all(part.get("purpose") == "answer" for part in parts))


@contextmanager
def bound(var, value):
    token = var.set(value)
    try:
        yield
    finally:
        var.reset(token)


class Events:
    def __init__(self, cases, stream, *, series=False, offline_gateway=False):
        self.cases = {case["case_id"]: case for case in cases}
        self.stream = stream
        self.capture_http = series
        self.gateway_name = "本机 HTTP 替身" if offline_gateway else "Magpie"
        self.gateway_usage = "fixture" if offline_gateway else "live"
        self.write_models = {key: [] for key in self.cases}
        self.model_attempts = {}
        self.model_sessions = set()
        self.writing_started = set()
        self.lock = Lock()
        self.answers = {key: [] for key in self.cases}
        self.blocked = {key: set() for key in self.cases}
        self.progress_bodies = {key: set() for key in self.cases}
        self.sequence = 0

    def emit(self, key, kind, **fields):
        with self.lock:
            self._emit(key, kind, **fields)

    def _emit(self, key, kind, **fields):
        if kind == "model":
            purpose = fields.get("purpose")
            session = fields.pop("_request_session", None)
            prior = (key, purpose, fields.get("model"))
            attempt, previous_failed, previous_reused = self.model_attempts.get(prior, (0, False, False))
            reused = session is not None and session in self.model_sessions
            if session is not None:
                self.model_sessions.add(session)
            if purpose == "写回复":
                self.writing_started.add(key)
            phase = "writing" if purpose == "写回复" else (
                "review" if key in self.writing_started else "preparation")
            attempt_kind = phase
            if previous_failed:
                attempt_kind = "fallback" if previous_reused and not reused else "retry"
            fields.update(attempt=attempt + 1, phase=phase, attempt_kind=attempt_kind,
                          helper_session_reused=reused if session is not None else None)
            self.model_attempts[prior] = (attempt + 1, fields.get("status") == "failed", reused)
            if self.capture_http and purpose == "写回复":
                fields["write_attempt"] = len(self.write_models[key]) + 1
                self.write_models[key].append(fields)
        self.stream.write(json.dumps({
            "case_id": key, "cohort": self.cases[key]["cohort"], "source": "offline",
            "kind": kind, "at_ns": monotonic_ns(), **fields,
        }, ensure_ascii=False) + "\n")
        self.stream.flush()

    def block(self, key, reason):
        with self.lock:
            self.blocked[key].add(reason)

    def delivery(self, key, room, payload, medium, **details):
        if key is None or self.cases[key]["room"] != room:
            raise RuntimeError("隔离收件端拒绝未绑定请求或不匹配的会话")
        with self.lock:
            measure = sys.modules.get("wxbot_framework.integrations.reply_measure")
            purpose = measure.DELIVERY_PURPOSE.get() if measure is not None else "answer"
            if payload in self.progress_bodies[key]:
                purpose = "progress"
            self.sequence += 1
            fields = dict(purpose=purpose, medium=medium, fixture="隔离收件端", delivery_id=self.sequence, **details)
            if self.capture_http and medium == "text":
                fields["body"] = payload
            if purpose == "progress":
                self._emit(key, "progress", **fields)
            elif purpose == "answer":
                self.answers[key].append((medium, payload))
            self._emit(key, "submitted", **fields)
            self._emit(key, "received", **fields, verified=True)
            return str(self.sequence)


class VoiceStages(logging.Handler):
    def __init__(self, events):
        super().__init__(logging.INFO)
        self.events = events
        self.requests = {}
        self.starts = {}
        self.phases = []

    def emit(self, record):
        if record.msg != "语音计时 %s":
            return
        data = json.loads(record.args[0])
        request = data["request"]
        key = CASE.get()
        if key is not None:
            self.requests.setdefault(request, key)
        if "stage" not in data:
            return
        phase = request, data["pid"], data["stage"]
        if data["event"] == "开始":
            self.starts.setdefault(phase, []).append(data["monotonic_ns"])
        elif data["event"] == "结束" and self.starts.get(phase):
            self.phases.append((request, self.starts[phase].pop(), data))

    def flush_events(self):
        self.acquire()
        try:
            for request, started, data in self.phases:
                key = self.requests.get(request)
                if key is not None:
                    self.events.emit(key, "stage", stage=data["stage"], start_ns=started,
                                     at_ns=data["monotonic_ns"], worker_pid=data["pid"],
                                     status="failed" if data["error"] else "ok",
                                     elapsed_ms=data["elapsed_ms"], cpu_ms=data["cpu_ms"],
                                     thread_cpu_ms=data["thread_cpu_ms"])
            self.phases.clear()
        finally:
            self.release()


class Receiver:
    session_id = "acceptance-offline"
    scope = "隔离回放"
    pid = 0
    last_error = None

    def __init__(self, events):
        self.events = events
        self.before_confirm = None

    def start(self, emit):
        self.ingress = emit

    def stop(self):
        return True

    def send_text(self, room, text):
        if self.before_confirm is not None:
            self.before_confirm(room, text)
        self.events.delivery(CASE.get(), room, text, "text")
        return True

    def send_at_text(self, room, text, members):
        from wxbot_framework.messaging.mentions import strip_at_labels
        return self.send_text(room, strip_at_labels(text).strip())

    def send_image(self, room, path):
        if not Path(path).is_file():
            raise RuntimeError("隔离图片缺失")
        self.events.delivery(CASE.get(), room, "", "image")
        return True

    def send_voice(self, room, path):
        from wxbot_framework.messaging.message import VoiceSubmission
        from wxbot_framework.integrations.voice_encode import prepare_voice
        key = CASE.get()
        started = monotonic_ns()
        silk, duration_ms = prepare_voice(path)
        self.events.emit(key, "stage", stage="编码 SILK", start_ns=started, fixture="本地真实编码")
        delivery = self.events.delivery(key, room, "", "voice", audio_ms=duration_ms,
                                        audio_bytes=len(silk), audio_sha256=sha256(silk).hexdigest())
        return VoiceSubmission("offline-" + delivery)


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def setup(source, cases, home, gateway_config=None):
    rooms = sorted({case["room"] for case in cases})
    config = json.loads((source / "bot_config.example.json").read_text(encoding="utf-8"))
    for path in (source / "plugins").glob("*/plugin.json"):
        name = path.parent.name
        if not name.startswith("_"):
            config["plugins"].setdefault(name, {})["enabled"] = name in PLUGINS
    config["plugins"]["mention_chat"]["tools"] = {"enabled": False}
    config.update(backend="native_text", chat_allowlist=rooms, wechat_account=BOT,
                  console=False, log_level="CRITICAL")
    config["text_send_delay"].update(min_seconds=0.2, max_seconds=0.2)
    if gateway_config is not None:
        config["llm_config_file"] = str(gateway_config)
    write_json(home / "bot_config.json", config)
    write_json(home / "members_config.json", dict(database_file="snapshot.db", history_enabled=True,
               daily_clear=False, owner_wxid="wxid_acceptance_owner", groups={room: [] for room in rooms}))
    return home / "bot_config.json"


def wrap_send(original, events):
    @wraps(original)
    def send(ctx, message, *args, **kwargs):
        key = message.data.get("acceptance_id")
        started = monotonic_ns()
        try:
            with bound(CASE, key):
                result = original(ctx, message, *args, **kwargs)
                if events.capture_http and key is not None and original.__name__ in {"reply", "reply_at"}:
                    from wxbot_framework.integrations.reply_measure import DELIVERY_PURPOSE
                    purpose = "progress" if args[0] in events.progress_bodies[key] else DELIVERY_PURPOSE.get()
                    events.emit(key, "send_result", purpose=purpose, body=args[0],
                                status="submitted" if result else "unconfirmed")
                return result
        finally:
            if key is not None:
                events.emit(key, "stage", stage="交付与回执登记", start_ns=started)
    return send


def observe_speech(stack, events, anchors, module):
    from wxbot_framework.conversation.utterance import SpeakResult, plan_utterance
    from wxbot_framework.integrations.reply_budget import CURRENT

    original = module.speak

    @wraps(original)
    def speak(text, **options):
        budget = CURRENT.get()
        key = CASE.get() or anchors.get(budget.source_id if budget else None)
        if key is None:
            return original(text, **options)
        result = options.get("result")
        if result is None:
            options["result"] = result = SpeakResult()
        plan = plan_utterance(text, options["tier"], byte_budget=options["byte_budget"])
        start = len(result.sent)
        error = None
        try:
            return original(text, **options)
        except Exception as exc:
            error = type(exc).__name__
            raise
        finally:
            sent = result.sent[start:]
            events.emit(key, "speech", body=text, planned=list(plan.parts), sent=sent,
                        missing=len(plan.parts) - len(sent), dropped=result.dropped,
                        failed=result.failed, error=error, stage=budget.stage if budget else None)

    stack.enter_context(patch.object(module, "speak", speak))


def contains_medium(expected, medium):
    return expected == medium or isinstance(expected, list) and medium in expected


WORKER_BOOTSTRAP = """
import runpy, socket, subprocess, sys
from pathlib import Path

def blocked(*args, **kwargs):
    raise OSError("Offline worker: network and subprocesses disabled")

for name in ("connect", "connect_ex", "sendto"):
    setattr(socket.socket, name, blocked)
for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
    setattr(socket, name, blocked)
class BlockedPopen(subprocess.Popen):
    def __init__(self, *args, **kwargs):
        blocked()

subprocess.Popen = BlockedPopen
mode, entry, *arguments = sys.argv[1:]
sys.argv = [entry, *arguments]
if mode == "module":
    sys.path.insert(0, str(Path.cwd()))
    runpy.run_module(entry, run_name="__main__")
else:
    sys.path.insert(0, str(Path(entry).parent))
    runpy.run_path(entry, run_name="__main__")
"""


def install_adapters(stack, events, anchors, recorded, local_voice, song_assets, gateway_config=None, *, route=None):
    from wxbot_framework.conversation.dialogue import Dialogue
    from wxbot_framework.conversation.reply_wait import ReplyWait
    from wxbot_framework.conversation.status_replies import StatusReplies
    from wxbot_framework.integrations.llm import LLMError
    from wxbot_framework.integrations.reply_budget import ReplyBudget
    from wxbot_framework.integrations import voice_local
    from wxbot_framework.plugin_engine.context import PluginContext

    def network_blocked(*args, **kwargs):
        raise OSError("隔离回放禁用网络")

    if gateway_config is not None:
        from tools.acceptance.gateway import configured_ports, monitor_gateway

        ports = configured_ports(gateway_config)
        orig_resolve = socket.getaddrinfo
        orig_connect = socket.socket.connect
        hosts = {"::1", "127.0.0.1", "localhost"}

        def resolve(host, port, *args, **kwargs):
            if host in hosts and port in ports:
                return orig_resolve(host, port, *args, **kwargs)
            return network_blocked()

        def connect(sock, address):
            if isinstance(address, tuple) and address[0] in hosts and address[1] in ports:
                return orig_connect(sock, address)
            return network_blocked()

        stack.enter_context(patch.object(socket, "getaddrinfo", resolve))
        stack.enter_context(patch.object(socket.socket, "connect", connect))
        monitor_gateway(stack, events, CASE, anchors, route=route)
    else:
        stack.enter_context(patch.object(socket, "getaddrinfo", network_blocked))
        stack.enter_context(patch.object(socket.socket, "connect", network_blocked))
    for name in ("connect_ex", "sendto"):
        stack.enter_context(patch.object(socket.socket, name, network_blocked))
    for name in ("gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
        stack.enter_context(patch.object(socket, name, network_blocked))
    actual_popen = subprocess.Popen
    worker_path = Path(voice_local.__file__).resolve()
    python = Path(voice_local._PYTHON)
    runtime = Path(voice_local._RUNTIME)
    voice_available = local_voice and "星瞳" in voice_local.LocalVoice.available_voices()

    def audio_subprocess(command, *args, **kwargs):
        request = list(command)
        cwd = Path(kwargs.get("cwd", ".")).resolve()
        song_module = "wxbot_framework.integrations.voice_encode"
        song_prefix = [sys.executable, "-X", "utf8", "-B", "-m", song_module]
        if (request[:-1] == song_prefix and cwd == worker_path.parents[2]
                and Path(request[-1]).resolve() in song_assets):
            executable, mode, entry, params = sys.executable, "module", song_module, [request[-1]]
        elif (voice_available and request == [str(python), "-u", "-X", "utf8", str(worker_path), "星瞳"]
              and cwd == runtime.resolve()):
            executable, mode, entry, params = str(python), "script", str(worker_path), ["星瞳"]
        else:
            return network_blocked()
        env = dict(os.environ, TRANSFORMERS_OFFLINE="1", HF_HUB_OFFLINE="1", PYTHONDONTWRITEBYTECODE="1")
        return actual_popen([executable, "-I", "-B", "-u", "-X", "utf8", "-c",
                             WORKER_BOOTSTRAP, mode, entry, *params], *args, env=env, **kwargs)

    stack.enter_context(patch.object(subprocess, "Popen", audio_subprocess))
    stack.enter_context(patch.object(voice_local.LocalVoice, "available_voices",
                                   staticmethod(lambda: ("星瞳",) if voice_available else ())))

    class NoExternal:
        base_url = "http://offline.invalid"
        token = ""

        def __getattr__(self, name):
            def unavailable(*args, **kwargs):
                key = CASE.get()
                if key is not None:
                    events.block(key, "外部调用缺少替身")
                raise LLMError("隔离回放缺少外部响应")
            return unavailable

    def unavailable_jev(ctx):
        raise ValueError("隔离回放未配置 Jev")

    if gateway_config is None:
        stack.enter_context(patch.object(PluginContext, "llm", property(lambda ctx: NoExternal())))
        stack.enter_context(patch.object(PluginContext, "jev", property(unavailable_jev)))
    stack.enter_context(patch.object(PluginContext, "magpie", property(lambda ctx: NoExternal())))
    for name in ("reply", "reply_at", "reply_image", "reply_voice"):
        stack.enter_context(patch.object(PluginContext, name, wrap_send(getattr(PluginContext, name), events)))

    budget_work = ReplyBudget.work

    @wraps(budget_work)
    @contextmanager
    def measured_work(budget, stage, *args, **kwargs):
        key = CASE.get() or anchors.get(budget.source_id)
        started = monotonic_ns()
        status = "ok"
        try:
            with budget_work(budget, stage, *args, **kwargs):
                yield
        except BaseException:
            status = "interrupted"
            raise
        finally:
            if key is not None:
                events.emit(key, "stage", stage=stage, start_ns=started, status=status)

    stack.enter_context(patch.object(ReplyBudget, "work", measured_work))
    original_wait = ReplyWait.wrap

    @wraps(original_wait)
    def measured_wait(wait, turn, budget):
        key = anchors.get(budget.source_id)
        if key is not None:
            events.emit(key, "stage", stage="排队至开始执行", start_ns=int(budget.arrived * 1e9))
        yield from original_wait(wait, turn, budget)

    stack.enter_context(patch.object(ReplyWait, "wrap", measured_wait))
    original_reply = Dialogue.reply

    @wraps(original_reply)
    def dialogue_reply(dialogue, snapshot, *args, **kwargs):
        key = anchors.get(snapshot.anchor_id)
        if key is None:
            raise LLMError("隔离模型请求缺少消息锚点")
        original = dialogue.client
        body = fixture_text(events.cases[key]) if recorded else None

        class RecordedReply:
            def complete_text(self, *args, **kwargs):
                start = monotonic_ns()
                if not body:
                    events.block(key, "没有启用已登记正文或历史实质答复缺失")
                    events.emit(key, "model", stage="回复模型", start_ns=start, status="blocked")
                    raise LLMError("隔离回放缺少已登记正文")
                events.emit(key, "model", stage="回复模型", start_ns=start,
                            fixture=True, usage_source="fixture", replacement="历史已提交正文", status="fixture")
                return body

        with bound(CASE, key):
            try:
                dialogue.client = RecordedReply()
                return original_reply(dialogue, snapshot, *args, **kwargs)
            finally:
                dialogue.client = original

    if gateway_config is None:
        stack.enter_context(patch.object(Dialogue, "reply", dialogue_reply))
    if events.capture_http:
        @wraps(original_reply)
        def observe_candidate(dialogue, snapshot, *args, **kwargs):
            key = anchors[snapshot.anchor_id]
            prior = len(events.write_models[key])
            with bound(CASE, key):
                candidate = original_reply(dialogue, snapshot, *args, **kwargs)
            attempts = events.write_models[key][prior:]
            events.emit(key, "candidate", body=candidate,
                        write_attempts=[attempt["write_attempt"] for attempt in attempts])
            return candidate

        stack.enter_context(patch.object(Dialogue, "reply", observe_candidate))
    compose = StatusReplies.compose

    @wraps(compose)
    def status_text(self, message, ctx, facts, *args, **kwargs):
        key = message.data.get("acceptance_id")
        with bound(CASE, key):
            result = compose(self, message, ctx, facts, *args, **kwargs)
        if result and key is not None and (
            kwargs.get("receipt_deadline") is not None
            or isinstance(facts, dict) and "本群取材受理" in facts
        ):
            with events.lock:
                events.progress_bodies[key].add(result)
        return result

    stack.enter_context(patch.object(StatusReplies, "compose", status_text))
    return voice_available


def native_message(case, seq, session):
    from wxbot_framework.messaging.mentions import strip_at_labels
    from wxbot_framework.messaging.message import Message

    mention = case["mode"] == "mention"
    text = case["body"]
    if mention:
        text = "@隔离机器人\u2005" + strip_at_labels(text).lstrip()
    data = dict(room_wxid=case["room"], sender_id=case["sender"], sequence=seq,
                msg=text, is_at_self=mention, at_members=[BOT] if mention else [],
                native_message_id=str(case.get("context_message_id") or case["source_id"]), acceptance_id=case["case_id"])
    if isinstance(case.get("reply_to"), dict) and case["reply_to"].get("text"):
        data["quote"] = dict(case["reply_to"], ref_type="1")
    elif case.get("reply_to"):
        context = next((row for row in case.get("snapshot", ())
                        if str(row["source_id"]) == str(case["reply_to"])), None)
        if context is not None:
            data["quote"] = dict(text=context["text"], name=context["sender"], ref_type="1",
                                 svrid=str(context["source_id"]))
    return Message.from_native(11046, data, session)


def wait_idle(app, timeout):
    deadline = monotonic_ns() + int(timeout * 1e9)
    while monotonic_ns() < deadline:
        queues = [record.queue for record in app.plugins.records.values()]
        if app.maintenance_router is not None:
            queues.append(app.maintenance_router.queue)
        if not any(queue.unfinished_tasks for queue in queues) and not any(
            getattr(record.instance, "has_pending_callbacks", lambda: False)()
            for record in app.plugins.records.values()
        ):
            return True
        sleep(0.005)
    return False


def replay(args, source, cases, events, home, *, echo_first=False):
    sys.path.insert(0, str(source))
    lore = ModuleType("wxbot_framework.lore")
    lore.GROUP_LORE = "隔离回放。"
    from wxbot_framework.app.bootstrap import startup_services
    from wxbot_framework.app.runtime import BotApplication
    from wxbot_framework.app.maintenance import MaintenanceRouter
    from wxbot_framework.config import ConfigStore
    from wxbot_framework.conversation.tool_router import ActionDecision
    from wxbot_framework.messaging.message import Message
    from plugins.mention_chat.song_request import label

    receiver = Receiver(events)
    song_receipts = {case["case_id"]: output for case in cases if (output := song_receipt(case))}
    song_assets = set()
    song_targets = {}
    song_delivered = {}
    anchors = {}
    by_room = set()
    next_history = 100_000
    with ExitStack() as stack:
        stack.enter_context(patch.dict(sys.modules, {lore.__name__: lore}))
        voice_available = install_adapters(stack, events, anchors, args.recorded_response, args.local_voice, song_assets,
                                           args.gateway_config, route=args.route)
        process_command = MaintenanceRouter.process

        def maintenance_process(router, message):
            with bound(CASE, message.data.get("acceptance_id")):
                return process_command(router, message)

        stack.enter_context(patch.object(MaintenanceRouter, "process", maintenance_process))
        sqlite_connect = sqlite3.connect
        database = (home / "snapshot.db").resolve()

        def memory_connect(path, *args, **kwargs):
            if Path(path).resolve() != database:
                raise RuntimeError("隔离回放拒绝打开外部数据库")
            return sqlite_connect(":memory:", *args, **kwargs)

        stack.enter_context(patch.object(sqlite3, "connect", memory_connect))
        voice_stages = None
        if voice_available:
            voice_stages = VoiceStages(events)
            root_logger = logging.getLogger()
            previous_level = root_logger.level
            root_logger.setLevel(logging.INFO)
            root_logger.addHandler(voice_stages)
            stack.callback(root_logger.setLevel, previous_level)
            stack.callback(root_logger.removeHandler, voice_stages)
        app = BotApplication(source, ConfigStore(setup(source, cases, home, args.gateway_config)),
                             backend_factory=lambda: receiver)
        try:
            startup_services(app)
            if echo_first:
                def receive_echo(room, text):
                    key = CASE.get()
                    if key != "T1":
                        return
                    echo = Message(text, room, sender_id=BOT, is_group=True, is_self=True,
                                   session_id=receiver.session_id, sequence=900_001,
                                   data={"bot_generated": True, "dispatch_to_plugins": False})
                    receiver.ingress(echo)
                    rows = app.members.recent_rows(room, include_bot=True, limit=1)
                    if (rows and rows[0]["is_self"] and rows[0]["sender_id"] == BOT and rows[0]["session_id"] == echo.session_id
                            and rows[0]["sequence"] == echo.sequence and rows[0]["text"] == text):
                        events.emit(key, "echo_before_confirm", reply_to=rows[0]["reply_to"])

                receiver.before_confirm = receive_echo
            original_clock = app.members._clock
            app.members._clock = lambda: HISTORICAL_CLOCK.get() or original_clock()
            record = app.members.record

            def attach_anchor(message):
                result = record(message)
                key = message.data.get("acceptance_id")
                if key is not None:
                    anchor = app.members.message_id(message)
                    if anchor:
                        anchors[anchor] = key
                return result

            app.members.record = attach_anchor
            app.plugins.reload()
            if set(app.plugins.records) != PLUGINS:
                missing = ", ".join(sorted(PLUGINS - set(app.plugins.records)))
                raise RuntimeError("隔离插件未加载：" + missing)
            app.maintenance_router.start()
            mention = app.plugins.records["mention_chat"].instance
            if events.capture_http:
                observe_speech(stack, events, anchors, sys.modules[type(mention).__module__])
            mention.songs.directory = args.song_catalog or home
            if args.song_catalog and song_receipts:
                targets = set(song_receipts.values())
                recorded_songs = {}
                for song in mention.songs.catalog():
                    title = "唱了" + label(song.title, song.artist, song.version)
                    for style, solo, audio in (("（清唱）", True, song.vocal_audio), ("（带伴奏）", False, song.audio)):
                        output = title + style
                        if output in targets and audio and audio.is_file():
                            song_assets.add(audio.resolve())
                            recorded_songs[output] = ActionDecision("song", title=song.title, artist=song.artist,
                                                                    version=song.version, a_cappella=solo)
                song_targets = {key: recorded_songs[output] for key, output in song_receipts.items()
                                if output in recorded_songs}
                original_intent = mention.actions.intent
                original_song = mention.songs.respond

                def select_song(message, *values, **options):
                    key = message.data.get("acceptance_id")
                    if key in song_targets:
                        events.emit(key, "stage", stage="点歌分流", fixture="按历史回执固定曲目和版本")
                        return song_targets[key]
                    return original_intent(message, *values, **options)

                def deliver_song(message, ctx, action, *values):
                    key = message.data.get("acceptance_id")
                    if key not in song_targets:
                        return original_song(message, ctx, action, *values)
                    start = monotonic_ns()
                    with bound(CASE, key):
                        result = original_song(message, ctx, song_targets[key], *values)
                    song_delivered[key] = result
                    events.emit(key, "stage", stage="曲库选歌与发送", start_ns=start,
                                status="ok" if result == song_receipts[key] else "failed")
                    return result

                mention.actions.intent = select_song
                mention.songs.respond = deliver_song
            if mention.image_reply._client is not None:
                mention.image_reply._client.output_dir = home / "images"
            app._connect()
            if not app._connection_ready:
                raise RuntimeError("隔离接收端未就绪")

            if voice_available:
                original_voice_send = mention.voice_reply.send

                def voice_send(message, ctx, reply, **options):
                    key = message.data.get("acceptance_id")
                    begin = monotonic_ns()
                    result = "ok"
                    try:
                        with bound(CASE, key):
                            return original_voice_send(message, ctx, reply, **options)
                    except BaseException:
                        result = "failed"
                        raise
                    finally:
                        if key is not None:
                            events.emit(key, "stage", stage="本机星瞳交付", start_ns=begin, status=result)

                original_reserve = mention.voice_reply.reserve

                def select_voice(message, reply, preference, *, automatic):
                    key = message.data.get("acceptance_id")
                    if key is not None and key not in song_receipts and contains_medium(expectation(events.cases[key]), "voice"):
                        events.emit(key, "stage", stage="语音分流", fixture="按历史语音交付方式指定星瞳")
                        return True
                    if key is not None:
                        return False
                    return original_reserve(message, reply, preference, automatic=automatic)

                mention.voice_reply.send = voice_send
                if args.gateway_config is None:
                    mention.voice_reply.reserve = select_voice
                if mention.voice_reply._local is not None:
                    warmup_started = monotonic_ns()
                    try:
                        mention.voice_reply._local.wait_ready()
                    except OSError:
                        voice_available = False
                    write_json(home / "voice-warmup.json", dict(
                        available=voice_available, wait_ms=(monotonic_ns() - warmup_started) // 1_000_000))
                else:
                    voice_available = False

            for plugin in app.plugins.records.values():
                callback = plugin.instance.on_message

                def observe(*values, callback=callback, plugin_name=plugin.spec.name):
                    first = values[0]
                    data = first.data if hasattr(first, "data") else values[1]
                    key = data.get("acceptance_id")
                    if key is None:
                        return callback(*values)
                    begin = monotonic_ns()
                    result = "ok"
                    try:
                        with bound(CASE, key):
                            return callback(*values)
                    except BaseException:
                        result = "failed"
                        events.block(key, "插件回调异常")
                        raise
                    finally:
                        events.emit(key, "stage", stage="插件入口." + plugin_name, start_ns=begin, status=result)

                plugin.instance.on_message = observe

            pending = []
            halted = False
            batch = 0
            base = monotonic_ns()
            offsets = arrival_offsets(cases, args.time_scale or 0, args.max_gap)
            for sequence, case in enumerate(cases, start=1):
                key = case["case_id"]
                expected = expectation(case)
                if expected is None and args.gateway_config is not None:
                    expected = "answer"
                at = timestamp(case["arrived_at"])
                if halted:
                    events.emit(key, "end", status="blocked", expectation=expected,
                                reasons=["先前请求仍未退出隔离队列"])
                    continue
                if args.time_scale is not None:
                    target = offsets[sequence - 1]
                    remain = target - (monotonic_ns() - base) / 1e9
                    if remain > 0:
                        sleep(remain)
                if not case.get("source_id") or case["mode"] not in {"mention", "command"}:
                    events.emit(key, "end", status="blocked", reasons=["缺少来源锚点或支持的入口"])
                    continue
                if contains_medium(expected, "image"):
                    events.emit(key, "end", status="blocked", expectation=expected,
                                reasons=["未提供经核对的图片生成或接收替身"])
                    continue
                if case.get("context_kind") not in (None, "", "text"):
                    events.emit(key, "end", status="blocked", expectation=expected,
                                reasons=["未保存可重放的引用媒体"])
                    continue
                if key in song_receipts and key not in song_targets:
                    events.emit(key, "end", status="blocked", expectation=expected,
                                reasons=["曲库缺少历史回执对应的歌曲音频"])
                    continue
                if key not in song_receipts and contains_medium(expected, "voice") and not voice_available:
                    events.emit(key, "end", status="blocked", expectation=expected,
                                reasons=["未启用或未能启动本机隔离星瞳"])
                    continue
                for item in case.get("snapshot", ()):
                    snapshot_key = case["room"], str(item["source_id"])
                    if snapshot_key in by_room or str(item["source_id"]) == str(case["source_id"]):
                        continue
                    by_room.add(snapshot_key)
                    next_history += 1
                    with bound(HISTORICAL_CLOCK, timestamp(item["received_at"])):
                        app.members.record(Message(item["text"], case["room"], sender_id=BOT if item.get("is_self") else item["sender"],
                                                   is_group=True, is_self=bool(item.get("is_self")), session_id=receiver.session_id, sequence=next_history,
                                                   data={"native_message_id": str(item["source_id"]), "bot_generated": bool(item.get("bot_generated"))}))
                message = native_message(case, sequence, receiver.session_id)
                if case.get("reply_to") and not message.data.get("quote"):
                    events.emit(key, "end", status="blocked", expectation=expected, reasons=["引用正文缺失"])
                    continue
                by_room.add((case["room"], str(case["source_id"])))
                schedule = ("serial" if args.batch_size == 1 else "batch") if args.time_scale is None else "scaled"
                events.emit(key, "ingress", schedule=schedule, batch_size=args.batch_size,
                            time_scale=args.time_scale, max_gap=args.max_gap, source_id=case["source_id"],
                            fixture="虚构消息与隔离接收端" if events.capture_http else "历史消息与隔离接收端")
                ingress_started = monotonic_ns()
                with bound(CASE, key), bound(HISTORICAL_CLOCK, at):
                    receiver.ingress(message)
                events.emit(key, "stage", stage="入口解析后的落库与分发", start_ns=ingress_started, status="ok")
                if expected is None:
                    events.block(key, "缺少可核对的历史实质答复")
                pending.append((key, expected))
                batch += 1
                if args.time_scale is None and batch == args.batch_size:
                    if not wait_idle(app, args.timeout):
                        events.block(key, "隔离回放等待超时")
                        halted = True
                    if events.capture_http and not events.answers[key]:
                        events.block(key, "隔离收件端未收到本轮答复")
                        halted = True
                    batch = 0
            if not halted and not wait_idle(app, args.timeout):
                for key, _ in pending:
                    events.block(key, "隔离回放等待超时")

            if voice_stages is not None:
                voice_stages.flush_events()
            for key, expected in pending:
                reasons = sorted(events.blocked[key])
                answers = events.answers[key]
                actual = [medium for medium, _ in answers]
                text_details = text_fixture_verdict(events.cases[key], answers) if args.recorded_response else {}
                expected_media = [expected] if isinstance(expected, str) else expected
                matched = (not actual if expected == "silence" else
                           bool(actual) if expected == "answer" else
                           len(actual) == expected if isinstance(expected, int) else actual == expected_media)
                if key in song_receipts:
                    matched = matched and song_delivered.get(key) == song_receipts[key]
                if text_details:
                    if text_details["text_matches_fixture"] is None:
                        reasons.append("缺少可比对的历史正文")
                    else:
                        matched = text_details["text_matches_fixture"]
                if reasons:
                    status = "blocked"
                else:
                    status = "ok" if matched else "failed"
                events.emit(key, "end", status=status, expectation=expected, reasons=reasons,
                            answer_parts=len(actual), **text_details)
        finally:
            app.stop()


def main(argv=None, *, series=False, offline_gateway=False, echo_first=False):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="新建输出目录")
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument("--batch-size", type=int, default=1, help="每批同时入站的案例数")
    parser.add_argument("--timeout", type=float, default=45)
    parser.add_argument("--time-scale", type=float, help="原到达间隔的倍数。0 为无间隔并发入站")
    parser.add_argument("--max-gap", type=float, help="先把单个原始间隔截断到此秒数，再乘时间比例")
    parser.add_argument("--local-voice", action="store_true", help="仅启动本机离线星瞳工作进程")
    parser.add_argument("--song-catalog", type=Path, help="只读使用本机曲库，按历史回执固定歌曲版本")
    model = parser.add_mutually_exclusive_group()
    model.add_argument("--recorded-response", action="store_true", help="用已登记的原答复替代回复模型")
    model.add_argument("--gateway-config", type=lambda p: Path(p).resolve(), help="使用现有本机模型网关的真实回复和用量")
    add_route_options(parser)
    args = parser.parse_args(argv)
    if args.limit < 1 or args.timeout <= 0 or args.batch_size < 1 or (
        args.time_scale is not None and (not math.isfinite(args.time_scale) or args.time_scale < 0)
    ):
        parser.error("样本数和等待上限须为正数，时间比例须为有限非负数")
    if args.batch_size != 1 and args.time_scale is not None:
        parser.error("批量入站和原到达间隔不能同时使用")
    args.route = route_from_args(parser, args)
    if args.max_gap is not None and (args.time_scale is None or not math.isfinite(args.max_gap) or args.max_gap <= 0):
        parser.error("--max-gap 须为正数并与 --time-scale 一起使用")
    source = args.source.resolve()
    cases = read_cases(args.manifest, args.limit)
    if args.time_scale is not None and arrival_offsets(cases, args.time_scale, args.max_gap)[-1] > 3600:
        parser.error("缩放后的回放窗口超过一小时，请缩小 --time-scale")
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
    patch_digest = sha256(subprocess.check_output(["git", "diff", "--binary", "HEAD"], cwd=source)).hexdigest()
    untracked = subprocess.check_output(["git", "ls-files", "--others", "--exclude-standard", "-z", "--",
                                        "native", "plugins", "wxbot_framework"], cwd=source).decode("utf-8").split("\0")
    untracked_source = {name: sha256((source / name).read_bytes()).hexdigest() for name in untracked if name}
    args.out.mkdir(parents=True, exist_ok=False)
    home = args.out / "isolated"
    home.mkdir()
    write_json(args.out / "run.json", dict(commit=commit, tracked_patch_sha256=patch_digest, source="offline", cases=len(cases),
               untracked_source_sha256=untracked_source,
               batch_size=args.batch_size,
               manifest_sha256=sha256(args.manifest.read_bytes()).hexdigest(), time_scale=args.time_scale, max_gap=args.max_gap,
               recorded_response=args.recorded_response, local_voice=args.local_voice,
               synthetic_series=series, offline_http_fixture=offline_gateway,
               song_catalog=args.song_catalog is not None, live_gateway=args.gateway_config is not None,
               fixed_route=asdict(args.route) if args.route else None,
               external_network=False,
               original_config=False, clock="monotonic_ns", isolated_database="memory",
               snapshot="历史快照按案例依次追加，单次回放共享隔离群状态"))
    with (args.out / "events.jsonl").open("x", encoding="utf-8") as stream:
        replay(args, source, cases, Events(cases, stream, series=series, offline_gateway=offline_gateway),
               home, echo_first=echo_first)


if __name__ == "__main__":
    main()
