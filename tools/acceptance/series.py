"""在隔离收件端逐轮验收三条虚构的普通艾特。"""

import argparse
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
from secrets import token_hex
from threading import Thread

from tools.acceptance import replay
from tools.acceptance.report import read_events


QUESTIONS = (
    "给我的虚构小植物起个名字，随便选一个你喜欢的，只回复名字。",
    "接着刚才的话，你给我的虚构小植物起的那个名字是什么？只回复名字。",
    "还是刚才那株虚构小植物，最后再重复一次你给它起的名字，只回复名字。",
)


def cases(*, playful=False):
    turns = [dict(case_id=f"T{index}", cohort="synthetic", source_id=900_000 + index,
                 arrived_at=f"2026-01-01T10:00:{index:02d}+08:00",
                 room="acceptance_series@chatroom", sender="wxid_acceptance_gardener",
                 mode="mention", body=question, expectation="text")
            for index, question in enumerate(QUESTIONS, 1)]
    if playful:
        turns.insert(0, dict(turns[0], case_id="P0", source_id=900_000, arrived_at="2026-01-01T10:00:00+08:00",
                             sender="wxid_acceptance_owner", mode="command", body="/人格 俏皮"))
    return turns


@contextmanager
def fixture(home, *, fail_turn=None, require_previous=True):
    name = "花苗" + token_hex(6)

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            fields = {"id": "fixture-" + token_hex(8), "model": payload["model"]}
            if self.path.endswith("/systemone"):
                fields["answers"] = {
                    key: {"noul": 0.0} if item["type"] == "noul" else {
                        "choice": {label: 0.0 for label in item["criteria"]}
                    }
                    for key, item in payload["questions"].items()
                }
            elif self.path.endswith("/chat/completions"):
                content = "\n".join(message["content"] for message in payload["messages"])
                turn = next((index for index, question in reversed(list(enumerate(QUESTIONS, 1)))
                             if question in content), None)
                if (require_previous and (turn is None or (turn > 1 and name not in content))) or (
                        fail_turn is not None and turn == fail_turn):
                    self.send_error(422)
                    return
                fields["fixture_session"] = self.headers.get("X-Magpie-Session")
                fields["choices"] = [{"finish_reason": "stop", "message": {"content": " " + name + "\n", "role": "assistant"}}]
            else:
                self.send_error(404)
                return
            body = json.dumps(fields, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Gateway) as server:
        config = home / "offline-http.json"
        replay.write_json(config, dict(base_url=f"http://127.0.0.1:{server.server_port}/v1",
                                       model="fixture/answer", api_key="fixture"))
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield config, name
        finally:
            server.shutdown()
            worker.join()


def summarize(by_case, expected_name=None):
    checks = []
    previous_received = None
    previous_request = None
    previous_raw = None
    previous_scope = None
    for case in cases():
        key = case["case_id"]
        rows = by_case.get(key, ())
        ingress = next((row for row in rows if row["kind"] == "ingress"), None)
        models = {row["write_attempt"]: row for row in rows if row.get("write_attempt")}
        speech = [row for row in rows if row["kind"] == "speech" and row["stage"] == "准备发送文字"]
        received = [row for row in rows if row["kind"] == "received" and row["purpose"] == "answer"]
        sends = [row for row in rows if row["kind"] == "send_result" and row["purpose"] == "answer"]
        candidates = [row for row in rows if row["kind"] == "candidate"]
        end = next((row for row in rows if row["kind"] == "end"), {})
        delivered = [row.get("body") for row in received]
        serial = bool(ingress and (not checks or previous_received is not None and previous_received < ingress["at_ns"]))
        previous_received = received[-1]["at_ns"] if received else None
        complete = bool(len(speech) == 1 and delivered and speech[0]["planned"] == speech[0]["sent"] == delivered
                        and [row["body"].strip() for row in sends if row["status"] == "submitted"] == delivered
                        and all(row["status"] == "submitted" for row in sends)
                        and not (speech[0]["error"] or speech[0]["failed"] or speech[0]["missing"]))
        matching = [row for row in candidates if speech and row["body"] == speech[0]["body"]]
        attempt_ids = matching[0]["write_attempts"] if len(matching) == 1 else []
        attempt_id = attempt_ids[-1] if attempt_ids else None
        model = models.get(attempt_id, {})
        raw = model.get("http_response") or {}
        choice = next(iter(raw.get("choices", ())), {})
        raw_answer = choice.get("message", {}).get("content")
        messages = (model.get("http_request") or {}).get("messages") or []
        scope = model.get("http_session_headers", {}).get("x-magpie-session")
        reused = bool(previous_request and previous_scope and scope == previous_scope)
        prefix = (messages[:-2] == previous_request
                  and messages[-2] == {"role": "assistant", "content": previous_raw}
                  and messages[-1]["role"] == "user") if reused and len(messages) >= 3 else False
        system_sha = sha256(messages[0]["content"].encode()).hexdigest() if messages else None
        status = complete and serial and end.get("status") == "ok" and bool(raw_answer)
        if expected_name is not None:
            status = status and raw_answer.strip() == expected_name and delivered == [expected_name]
        checks.append(dict(case_id=key, source_id=case["source_id"], ok=bool(status), serial=serial,
                           final_write_attempt=attempt_id, response_id=model.get("response_id"),
                           session_scope=scope, same_scope_as_previous=reused, exact_append=prefix,
                           system_sha256=system_sha,
                           received_parts=[row["delivery_id"] for row in received],
                           complete=complete, end_status=end.get("status"), reasons=end.get("reasons", []),
                           elapsed_ms=(received[0]["at_ns"] - ingress["at_ns"]) / 1e6 if ingress and received else None))
        previous_request, previous_raw, previous_scope = messages, raw_answer, scope
    return checks


def run(source, out, *, gateway_config=None, fixed_model=None, reasoning_effort=None, timeout=45, fail_turn=None,
        playful=False, echo_first=False):
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    manifest = out / "synthetic.json"
    manifest_cases = cases(playful=playful)
    replay.write_json(manifest, {"schema": 1, "cases": manifest_cases})
    arguments = ["--source", str(source), "--manifest", str(manifest), "--out", str(out / "replay"),
                 "--limit", str(len(manifest_cases)), "--timeout", str(timeout)]
    if gateway_config is None:
        with fixture(out, fail_turn=fail_turn) as (config, name):
            replay.main(arguments + ["--gateway-config", str(config)], series=True, offline_gateway=True,
                        echo_first=echo_first)
    else:
        name = None
        replay.main(arguments + ["--gateway-config", str(gateway_config), "--fixed-model", fixed_model,
                                 "--reasoning-effort", reasoning_effort], series=True)
    checks = summarize(read_events(out / "replay" / "events.jsonl"), name)
    replay.write_json(out / "result.json", dict(offline_http_fixture=gateway_config is None, playful=playful, rounds=checks))
    return checks


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path.cwd())
    parser.add_argument("--out", type=Path, required=True, help="新建证据目录")
    parser.add_argument("--gateway-config", type=Path, help="真实实验用的本机网关配置")
    parser.add_argument("--fixed-model", choices=["agy-tui/gemini-4-hydrogen"])
    parser.add_argument("--reasoning-effort", choices=["low"])
    parser.add_argument("--timeout", type=float, default=45)
    parser.add_argument("--playful", action="store_true", help="先从真实群人格命令入口切换为俏皮损友")
    parser.add_argument("--echo-first", action="store_true", help="离线模拟首轮微信回显先于正式回执入库")
    args = parser.parse_args(argv)
    if any((args.gateway_config, args.fixed_model, args.reasoning_effort)) and not all(
        (args.gateway_config, args.fixed_model, args.reasoning_effort)
    ):
        parser.error("真实实验须同时指定本机网关、固定模型和 low 推理")
    if args.echo_first and args.gateway_config:
        parser.error("回显先入库用例仅用于离线 HTTP 替身")
    checks = run(args.source, args.out, gateway_config=args.gateway_config, fixed_model=args.fixed_model,
                 reasoning_effort=args.reasoning_effort, timeout=args.timeout, playful=args.playful,
                 echo_first=args.echo_first)
    print("首答收件与写回复证据通过：", sum(check["ok"] for check in checks), "/", len(checks))
    return 0 if all(check["ok"] for check in checks) else 2


if __name__ == "__main__":
    raise SystemExit(main())
