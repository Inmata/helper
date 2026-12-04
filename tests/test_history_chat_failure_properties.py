import os
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import test_history_chat_properties as http_fixtures
from wxbot_framework.integrations.llm import LLMClient, LLMError


class ClosingHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.connection.shutdown(socket.SHUT_RDWR)


class ChatFailureProperties(unittest.TestCase):
    def test_disconnected_model_request_and_expired_model_request_are_distinct(self):
        self.enterContext(patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}))
        for timeout in (False, True):
            with self.subTest(timeout=timeout):
                if timeout:
                    server = http_fixtures.ModelDeliveryProperties.server(self, interval=0.045)
                else:
                    server = ThreadingHTTPServer(("127.0.0.1", 0), ClosingHandler)
                    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02},
                                     daemon=True).start()
                    self.addCleanup(server.server_close)
                    self.addCleanup(server.shutdown)
                client = LLMClient({"api_key": "offline-test",
                                    "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                                    "chat_timeout_seconds": 1})
                with self.assertRaises(LLMError) as caught:
                    client.complete_text("系统", "原问题")
                expected_type = "LLMTimeoutError" if timeout else "LLMConnectionError"
                self.assertEqual(type(caught.exception).__name__, expected_type)
                expected_reason = "超时" if timeout else "连接失败"
                self.assertIn(expected_reason, str(caught.exception))
