import json
import os
import shutil
import socketserver
import ssl
import subprocess
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.request import Request

from support.recyclable_tempdir import RecyclableTemporaryDirectory
from wxbot_framework.integrations.llm import LLMClient, LLMError


class ModelHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.server.requests.append(self.path)
        if self.server.status == 401:
            self.send_error(401)
            return
        body = json.dumps({"choices": [{"finish_reason": self.server.reason,
                                       "message": {"content": self.server.content}}]}).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            interval = self.server.interval
            if interval is None:
                self.server.stopped.wait(0.08)
                self.wfile.write(body)
                return
            for byte in body:
                if self.server.stopped.is_set():
                    return
                self.wfile.write(bytes([byte]))
                self.server.stopped.wait(interval)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def log_message(self, *args):
        pass


class ModelDeliveryProperties(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}))

    def server(self, *, reason="stop", content="模型完整正文", interval=None, status=200):
        server = ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler)
        server.requests = []
        server.reason = reason
        server.content = content
        server.interval = interval
        server.status = status
        server.stopped = threading.Event()
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02},
                         daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.stopped.set)
        return server

    def client(self, server):
        return LLMClient({"api_key": "offline-test", "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                          "chat_timeout_seconds": 1})

    def test_filtered_partial_text_never_returns_and_is_not_retried(self):
        for content in ("尚未完整的片段", '{"貌似齐全": true}'):
            for method_name in ("complete_text", "complete_json"):
                with self.subTest(content=content, method=method_name):
                    server = self.server(reason="content_filter", content=content)
                    complete = getattr(self.client(server), method_name)
                    with self.assertRaises(LLMError) as caught:
                        complete("系统", "原问题")
                    self.assertIn("内容过滤", str(caught.exception))
                    self.assertNotIn(content, str(caught.exception))
                    self.assertEqual(server.requests, ["/v1/chat/completions"])
        server = self.server(content="完整可发送正文")
        self.assertEqual(self.client(server).complete_text("系统", "原问题"), "完整可发送正文")

    def test_trickling_model_body_respects_total_budget(self):
        for interval in (0.025, 0.045):
            with self.subTest(interval=interval):
                server = self.server(content="正文" * 4, interval=interval)
                started = time.monotonic()
                with self.assertRaises(LLMError):
                    self.client(server).complete_text("系统", "原问题")
                self.assertLess(time.monotonic() - started, 2.25)
                self.assertEqual(server.requests, ["/v1/chat/completions"])
        server = self.server()
        self.assertEqual(self.client(server).complete_text("系统", "另一条问题"), "模型完整正文")

    def test_model_auth_error_is_not_retried(self):
        for method_name in ("complete_text", "complete_json"):
            with self.subTest(method=method_name):
                server = self.server(status=401)
                with self.assertRaises(LLMError):
                    getattr(self.client(server), method_name)("系统", "原问题")
                self.assertEqual(server.requests, ["/v1/chat/completions"])


class SilentResponseHandler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.recv(65536)
        try:
            if self.server.stall_at == "body":
                length = 64 if self.server.trickle else 6
                self.request.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {length}\r\n\r\na".encode())
            elif self.server.trickle:
                self.request.sendall(b"HTTP/1.1 200 OK\r\n")
            self.server.waiting.set()
            if self.server.trickle:
                chunk = b"x" if self.server.stall_at == "body" else b"X-Next: 1\r\n"
                for _ in range(24):
                    if self.server.release.wait(0.08):
                        return
                    self.request.sendall(chunk)
                self.server.release.wait(3)
                return
            if not self.server.release.wait(3):
                return
            if self.server.stall_at == "body":
                self.request.sendall(b"bcdef")
            else:
                self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\nabcdef")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


class SearchReadProperties(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        openssl = shutil.which("openssl")
        if openssl is None and os.name == "nt":
            git_exec = subprocess.check_output(["git", "--exec-path"], text=True).strip()
            openssl = str(Path(git_exec).parents[2] / "usr" / "bin" / "openssl.exe")
        if openssl is None or not Path(openssl).is_file():
            raise RuntimeError("环回 TLS 测试需要系统 OpenSSL 或 Git for Windows 附带的 OpenSSL")

        scratch = Path(__file__).resolve().parent.parent / ".runtime/tests"
        scratch.mkdir(parents=True, exist_ok=True)
        temporary = RecyclableTemporaryDirectory(dir=scratch)
        cls.addClassCleanup(temporary.cleanup)
        cert, key = (Path(temporary.name) / file for file in ("loopback-cert.pem", "loopback-key.pem"))
        subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-out", str(cert), "-keyout", str(key)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        cls.server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.server_tls.load_cert_chain(cert, key)
        cls.client_tls = ssl.create_default_context(cafile=str(cert))

    def test_http_search_releases_on_cancellation(self):
        self.check_response("http", "cancel")

    def test_https_search_releases_on_cancellation(self):
        self.check_response("https", "cancel")

    def test_http_search_releases_at_deadline(self):
        self.check_response("http", "deadline")

    def test_https_search_releases_at_deadline(self):
        self.check_response("https", "deadline")

    def test_http_and_https_search_can_finish_before_deadline(self):
        for protocol in ("http", "https"):
            self.check_response(protocol, "response")

    def check_response(self, protocol, trigger):
        from wxbot_framework.integrations.deadline_http import HTTP_CANCEL, build_deadline_opener

        for stage in ("headers", "body"):
            with self.subTest(protocol=protocol, stage=stage, trigger=trigger):
                with socketserver.TCPServer(("127.0.0.1", 0), SilentResponseHandler) as server:
                    server.stall_at = stage
                    server.trickle = trigger == "deadline"
                    server.waiting = threading.Event()
                    server.release = threading.Event()
                    cancel = threading.Event()
                    done = threading.Event()
                    outcomes = []
                    opener = build_deadline_opener({})
                    if protocol == "https":
                        server.socket = self.server_tls.wrap_socket(server.socket, server_side=True)
                        with patch("ssl._create_default_https_context", return_value=self.client_tls):
                            opener = build_deadline_opener({})
                    url = f"{protocol}://127.0.0.1:{server.server_address[1]}"

                    def read():
                        HTTP_CANCEL.set(cancel)
                        timeout = None if trigger == "cancel" else 0.5
                        try:
                            with opener.open(Request(url), timeout=timeout) as response:
                                outcomes.append(response.read())
                        except (OSError, IncompleteRead):
                            outcomes.append("连接关闭")
                        finally:
                            done.set()

                    remote = threading.Thread(target=server.handle_request, daemon=True)
                    client = threading.Thread(target=read, daemon=True)
                    remote.start()
                    client.start()
                    try:
                        self.assertTrue(server.waiting.wait(1))
                        if trigger == "cancel":
                            cancel.set()
                        elif trigger == "response":
                            server.release.set()
                        self.assertTrue(done.wait(1.25), "读取仍在等待静默服务端")
                        client.join(0.5)
                        self.assertFalse(client.is_alive())
                        expected = b"abcdef" if trigger == "response" else "连接关闭"
                        self.assertEqual(outcomes, [expected])
                    finally:
                        cancel.set()
                        server.release.set()
                        client.join(1)
                        remote.join(1)


class ChatDeliveryProperties(unittest.TestCase):
    def test_long_multibyte_replies_are_delivered_intact(self):
        import test_personality as fixtures

        for nickname, body in (
            ("短名", "中" * 1200 + "末段"),
            ("很长的昵称" * 10, "中文😀🌸\n" * 165 + "末段"),
        ):
            with self.subTest(nickname=nickname, characters=len(body)):
                fixture = fixtures.FixedPersonalityTests()
                fixture.setUp()
                try:
                    fixture.store.register(nickname, fixtures.ROOM, fixtures.CAT)
                    plugin = fixture.setup_chat(Mock(return_value=body))
                    plugin.on_message(fixture.chat(), fixture.ctx)
                    parts = []
                    for room, text, recipients in fixture.backend.sent:
                        self.assertEqual((room, recipients), (fixtures.ROOM, (fixtures.CAT,)))
                        self.assertLessEqual(len(text.encode("utf-8")), 1023)
                        at, part = text.split("\n", 1)
                        self.assertEqual(at, "@" + nickname + "\u2005")
                        parts.append(part)
                    self.assertGreater(len(parts), 2)
                    self.assertEqual("".join(parts), body)
                finally:
                    fixture.doCleanups()
                    fixture.tearDown()

    def test_failed_long_reply_segment_stops_later_send_attempts(self):
        import test_personality as fixtures

        for failed_position in (2, 3):
            with self.subTest(failed_position=failed_position):
                fixture = fixtures.FixedPersonalityTests()
                fixture.setUp()
                try:
                    body = "".join(chr(0x4E00 + index) for index in range(1500))
                    plugin = fixture.setup_chat(Mock(return_value=body))
                    submitted = []
                    delivered = []

                    def submit(room, text, recipients):
                        self.assertEqual((room, recipients), (fixtures.ROOM, (fixtures.CAT,)))
                        part = text.split("\n", 1)[1]
                        submitted.append(part)
                        if len(submitted) == failed_position:
                            return False
                        delivered.append(part)
                        return True

                    fixture.backend.send_at_text = submit
                    with self.assertRaises(RuntimeError):
                        plugin.on_message(fixture.chat(), fixture.ctx)
                    self.assertEqual(len(submitted), failed_position)
                    self.assertEqual(delivered, submitted[:-1])
                    self.assertTrue(body.startswith("".join(submitted)))
                finally:
                    fixture.doCleanups()
                    fixture.tearDown()

    def test_comma_joined_banter_is_delivered_in_multiple_messages(self):
        from wxbot_framework.conversation.utterance import CHAT, speak

        for comma in ("，", ","):
            with self.subTest(comma=comma):
                calls = []
                with patch("time.sleep"):
                    speak("行吧" + comma + "我再看看", tier=CHAT, byte_budget=100,
                          send_at=lambda part: calls.append(("at", part)) or True,
                          send_plain=lambda part: calls.append(("plain", part)) or True)
                self.assertEqual(calls, [("at", "行吧"), ("plain", "我再看看")])

    def test_interjection_drops_only_sentences_that_stand_alone(self):
        from wxbot_framework.conversation.utterance import CHAT, speak

        for punctuation, expected in (
            ("，", [("at", "行吧"), ("plain", "我再看看")]),
            ("。", [("at", "行吧")]),
        ):
            with self.subTest(punctuation=punctuation):
                calls = []
                with patch("time.sleep"):
                    speak("行吧" + punctuation + "我再看看。", tier=CHAT, byte_budget=100,
                          send_at=lambda part: calls.append(("at", part)) or True,
                          send_plain=lambda part: calls.append(("plain", part)) or True,
                          interjected=lambda: True)
                self.assertEqual(calls, expected)

    def test_complete_chat_segments_are_sent_without_extra_wait(self):
        from wxbot_framework.conversation.utterance import CHAT, speak

        for parts in (("行吧", "我再看看"), ("今晚行", "去哪玩", "等我收拾一下")):
            with self.subTest(parts=parts):
                calls = []
                with patch("time.sleep") as sleep:
                    speak("。".join(parts) + "。", tier=CHAT, byte_budget=100,
                          send_at=lambda part: calls.append(("at", part)) or True,
                          send_plain=lambda part: calls.append(("plain", part)) or True,
                          interjected=lambda: False)
                self.assertEqual(calls, [("at", parts[0]), *(("plain", part) for part in parts[1:])])
                sleep.assert_not_called()
