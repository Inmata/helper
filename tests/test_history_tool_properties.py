"""外部工具入口的离线历史属性。"""
from contextlib import contextmanager
from dataclasses import replace
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.request import Request

from wxbot_framework.integrations.llm import LLMClient


@contextmanager
def local_server(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()
            thread.join()


class ToolProperties(unittest.TestCase):
    def test_loopback_http_returns_its_model_output_and_remote_http_is_rejected(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path, body["messages"][-1]["content"]))
                content = json.dumps({"reply": body["messages"][-1]["content"]})
                payload = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                options = {"api_key": "fixture-key", "model": "fixture-model"}
                for host in ("example.invalid", "192.0.2.8"):
                    with self.subTest(host=host), self.assertRaises(ValueError):
                        LLMClient({**options, "base_url": f"http://{host}:{port}/v1"})
                for host in ("127.0.0.1", "localhost"):
                    with self.subTest(host=host):
                        try:
                            client = LLMClient({**options, "base_url": f"http://{host}:{port}/v1"})
                        except ValueError as error:
                            self.fail(f"{host} 的本机地址被配置校验拒绝：{error}")
                        self.assertEqual(client.complete_json("复述输入", host), {"reply": host})
                self.assertEqual(received, [("/v1/chat/completions", host) for host in ("127.0.0.1", "localhost")])
            finally:
                server.shutdown()
                thread.join()

    def test_jev_total_deadline_stops_dripping_headers_without_affecting_a_fast_reply(self):
        from wxbot_framework.integrations.jev import JevClient, JevError

        entered = []
        answered = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                incoming = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                slow = incoming["state"]["slow"]
                entered.append(slow)
                body = b'{"answers":{"q0":{"noul":0.8}}}'
                try:
                    self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                    if slow:
                        for _ in range(20):
                            time.sleep(0.10)
                            self.wfile.write(b"X-Drip: line\r\n")
                    self.wfile.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
                    answered.append(slow)
                except OSError:
                    pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                client = JevClient({"base_url": f"http://127.0.0.1:{server.server_address[1]}",
                                    "api_key": "fixture-key", "timeout_seconds": 1})
                questions = [{"instructions": "判断", "true": "是", "false": "否"}]
                self.assertEqual(client.noul({"slow": False}, questions), [0.8])
                started = time.monotonic()
                try:
                    result = client.noul({"slow": True}, questions)
                except JevError:
                    result = None
                self.assertEqual(entered, [False, True])
                self.assertEqual(result, None, answered)
                self.assertLess(time.monotonic() - started, 1.7)
                self.assertEqual(client.noul({"slow": False}, questions), [0.8])
            finally:
                server.shutdown()
                thread.join()

    def test_cold_magpie_start_completes_inside_default_and_respects_shorter_call_window(self):
        import test_magpie_tools as fixtures
        from wxbot_framework.integrations import magpie_tools as integration

        for latency, window, succeeds in ((31, None, True), (37, None, True), (37, 25, False)):
            with self.subTest(latency=latency, window=window):
                now = 1000
                outbound = []

                def open_request(request, *, timeout):
                    nonlocal now
                    outgoing = json.loads(request.data)
                    method = outgoing["method"]
                    outbound.append(method)
                    if method == "initialize":
                        if timeout < latency:
                            now += timeout
                            raise TimeoutError("冷启动未在调用窗口内完成")
                        now += latency
                        return fixtures.init_body(request_id=outgoing["id"])
                    if method == "notifications/initialized":
                        return fixtures.Response(status=202)
                    return fixtures.call_body("冷启动后的查询原文", request_id=outgoing["id"])

                with (patch.object(integration, "time", SimpleNamespace(monotonic=lambda: now)),
                      patch.object(integration, "urlopen", side_effect=open_request)):
                    client = integration.MagpieTools()
                    try:
                        result = client.search("冷启动查询", timeout=window).text
                    except integration.MagpieToolsUnavailableError:
                        result = None
                expected = ["initialize", "notifications/initialized", "tools/call"] if succeeds else ["initialize"]
                self.assertEqual(result, "冷启动后的查询原文" if succeeds else None, outbound)
                self.assertEqual(outbound, expected)

    def test_pending_search_does_not_reorder_same_sender_or_block_other_sender(self):
        import test_mention_tools as fixtures

        for same_sender in (True, False):
            with self.subTest(same_sender=same_sender):
                started, release, accepted, delivered = (threading.Event() for _ in range(4))
                activity = []

                class SearchBoundary(fixtures.FakeMagpie):
                    def search(self, query, **options):
                        if "第一条" in query:
                            started.set()
                            release.wait(4)
                        return super().search(query, **options)

                scene = fixtures.MentionChatToolTests()
                scene.setUp()
                self.addCleanup(scene.doCleanups)
                plugin, ctx = scene.build("这一条已经答完。", magpie=SearchBoundary())
                ctx.config, ctx.llm = {}, ctx.client
                reply = ctx.reply_at

                def record(message, text, **options):
                    result = reply(message, text, **options)
                    activity.append(message.text.split("\u2005")[-1])
                    if "第二条" in message.text:
                        delivered.set()
                    return result

                ctx.reply_at = record
                plugin.on_load(ctx)

                def dispatch():
                    plugin.on_message(fixtures.mention("搜一下第一条"), ctx)
                    followup = fixtures.mention("请答第二条")
                    if not same_sender:
                        followup = replace(followup, sender_id=fixtures.OTHER)
                    plugin.on_message(followup, ctx)
                    accepted.set()

                thread = threading.Thread(target=dispatch)
                thread.start()
                try:
                    self.assertTrue(started.wait(2))
                    accepted_during_search = accepted.wait(1)
                    early = delivered.wait(0.5) if accepted_during_search else delivered.is_set()
                    release.set()
                    self.assertTrue(delivered.wait(3))
                    thread.join(3)
                    self.assertTrue(accepted_during_search, activity)
                    self.assertEqual(early, not same_sender, activity)
                    if same_sender:
                        self.assertEqual(activity, ["搜一下第一条", "请答第二条"])
                finally:
                    release.set()
                    thread.join(4)
                    plugin.on_unload(ctx)

    def test_proxy_connect_with_slow_headers_ends_within_the_call_window(self):
        from wxbot_framework.integrations.deadline_http import build_deadline_opener

        requests = []
        finished = threading.Event()

        class Proxy(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_CONNECT(self):
                requests.append(self.path)
                try:
                    self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n")
                    for _ in range(18):
                        time.sleep(0.08)
                        self.wfile.write(b"X-Proxy: line\r\n")
                    self.wfile.write(b"\r\n")
                    finished.set()
                except OSError:
                    pass

        with local_server(Proxy) as url, patch("urllib.request.proxy_bypass", return_value=False):
            opener = build_deadline_opener({"https": url})
            request = Request("https://fixture.invalid/api", data=b"{}", method="POST")
            start = time.monotonic()
            with self.assertRaises(OSError):
                opener.open(request, timeout=0.35)
            self.assertEqual(requests, ["fixture.invalid:443"])
            self.assertFalse(finished.is_set())
            self.assertLess(time.monotonic() - start, 1.0)

    def test_magpie_reuses_the_endpoint_after_timed_out_initialization(self):
        from wxbot_framework.integrations.magpie_tools import MagpieToolsUnavailableError, _McpEndpoint

        methods = []

        class Mcp(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                method = payload["method"]
                methods.append(method)
                if len(methods) == 1:
                    try:
                        self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                        for _ in range(18):
                            time.sleep(0.08)
                            self.wfile.write(b"X-Mcp: line\r\n")
                    except OSError:
                        pass
                    return
                if method == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                result = ({"protocolVersion": "2025-03-26", "capabilities": {}, "serverInfo": {"name": "local"}}
                          if method == "initialize" else {"content": [{"type": "text", "text": "第二次请求成功"}]})
                response = json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": result}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

        with local_server(Mcp) as url:
            endpoint = _McpEndpoint(url, timeout=1.5)
            start = time.monotonic()
            with self.assertRaises(MagpieToolsUnavailableError):
                endpoint.call("analyze_image", {"image": "fixture"}, timeout=0.35)
            self.assertLess(time.monotonic() - start, 1.0)
            self.assertEqual(endpoint.call("analyze_image", {"image": "fixture"}), "第二次请求成功")
        self.assertEqual(methods, ["initialize", "initialize", "notifications/initialized", "tools/call"])
