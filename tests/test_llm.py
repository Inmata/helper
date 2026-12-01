"""大模型协议和错误处理验证；使用假响应，不消耗实际 API。"""
import io
import json
import socket
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from support.recyclable_tempdir import RecyclableTemporaryDirectory

from wxbot_framework.integrations.llm import LLMClient, LLMContentBlocked, LLMError, LLMConnectionError, LLMTimeoutError
from plugins.idiom_chain.judge import IdiomJudge


class JSONClient:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def complete_json(self, system, user):
        self.calls.append((system, user))
        return self.result


class TricklingServer:
    """本机替身：读到请求后每 30ms 发一行响应头，持续数秒，永不结束响应头。"""

    def __init__(self):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.stop = threading.Event()
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        self.listener.settimeout(0.1)
        while not self.stop.is_set():
            try:
                conn, _ = self.listener.accept()
            except OSError:
                continue
            threading.Thread(target=self.trickle, args=(conn,), daemon=True).start()

    def trickle(self, conn):
        with conn:
            try:
                conn.settimeout(1)
                conn.recv(65536)
                conn.sendall(b"HTTP/1.1 200 OK\r\n")
                for index in range(150):
                    if self.stop.is_set():
                        return
                    conn.sendall(f"X-Slow-{index}: 1\r\n".encode())
                    time.sleep(0.03)
            except OSError:
                return

    def close(self):
        self.stop.set()
        self.listener.close()


class LLMTests(unittest.TestCase):
    def test_upstream_filter_control_text_is_not_released_as_a_reply(self):
        response = self.response("⚠ Your previous response was blocked by content safety filters\nRetries remaining: 3\n混入的正文")
        with patch("wxbot_framework.integrations.llm.urlopen", return_value=response):
            with self.assertRaisesRegex(LLMContentBlocked, "过滤控制信息"):
                self.client.complete_text("测试", "测试")

    def setUp(self):
        self.options = {"api_key": "dummy-test-key", "model": "deepseek-flash"}
        self.client = LLMClient(self.options)

    def response(self, content, **extra):
        return io.BytesIO(json.dumps({"choices": [{"message": {"content": content}, **extra}]}).encode())

    def test_official_json_request_and_utf8(self):
        with patch("wxbot_framework.integrations.llm.urlopen", return_value=self.response('{"idiom":"一心一意"}')) as call:
            self.assertEqual(self.client.complete_json("只返回 JSON", "中文"), {"idiom": "一心一意"})
        request = call.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.deepseek.com/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer dummy-test-key")
        payload = json.loads(request.data)
        self.assertEqual(payload["model"], "deepseek-flash")
        self.assertEqual(payload["messages"][1]["content"], "中文")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertEqual(call.call_args.kwargs["timeout"], 20)

    def test_config_from_utf8_bom_file(self):
        with RecyclableTemporaryDirectory() as directory:
            path = Path(directory) / "llm.json"
            path.write_text(json.dumps(self.options), encoding="utf-8-sig")
            self.assertEqual(LLMClient.from_file(path).model, "deepseek-flash")

    def test_loopback_http_allowed(self):
        for base_url in ("http://127.0.0.1:3425/v1", "http://localhost:3425/v1"):
            with self.subTest(base_url=base_url):
                self.assertEqual(LLMClient({**self.options, "base_url": base_url}).base_url, base_url)

    def test_remote_http_still_rejected(self):
        for base_url in ("http://example.com", "http://192.168.1.10:8000/v1"):
            with self.subTest(base_url=base_url), self.assertRaises(ValueError):
                LLMClient({**self.options, "base_url": base_url})

    def test_invalid_configuration(self):
        for change in ({"api_key": ""}, {"model": 1}, {"base_url": None},
                       {"base_url": "http://example.com"}, {"base_url": "https://user:pass@example.com"},
                       {"timeout_seconds": True}, {"timeout_seconds": float("nan")},
                       {"max_tokens": 1}, {"max_tokens": True}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                LLMClient({**self.options, **change})

    def test_server_and_connection_errors_hide_sensitive_details(self):
        for error in (HTTPError("https://example.com", 401, "dummy-test-key", {}, None),
                      URLError("dummy-test-key"), TimeoutError("dummy-test-key")):
            with self.subTest(error=type(error).__name__), patch("wxbot_framework.integrations.llm.urlopen", side_effect=error):
                with self.assertRaises(LLMError) as caught:
                    self.client.complete_json("JSON", "测试")
                self.assertNotIn("dummy-test-key", str(caught.exception))

    def test_socket_timeout_and_immediate_connection_failure_have_distinct_outcomes(self):
        for reason, expected in ((TimeoutError(), LLMTimeoutError), (ConnectionRefusedError(), LLMConnectionError)):
            with self.subTest(reason=reason), patch("wxbot_framework.integrations.llm.urlopen", side_effect=URLError(reason)):
                with self.assertRaises(LLMConnectionError) as error:
                    self.client.complete_text("系统", "测试")
                self.assertIs(type(error.exception), expected)

    def test_malformed_or_truncated_model_results(self):
        for content in ("", "[]", None):
            with (self.subTest(content=content),
                  patch("wxbot_framework.integrations.llm.urlopen", side_effect=lambda *a, _c=content, **k: self.response(_c))):
                with self.assertRaises(LLMError):
                    self.client.complete_json("JSON", "测试")
        with patch("wxbot_framework.integrations.llm.urlopen", side_effect=lambda *a, _c="not json", **k: self.response(_c)) as call:
            with self.assertRaisesRegex(LLMError, "补救"):
                self.client.complete_json("JSON", "测试")
        self.assertEqual(call.call_count, 2)
        with patch("wxbot_framework.integrations.llm.urlopen", return_value=self.response("{}", finish_reason="length")):
            with self.assertRaisesRegex(LLMError, "截断"):
                self.client.complete_json("JSON", "测试")
        with patch("wxbot_framework.integrations.llm.urlopen", return_value=io.BytesIO(b'{"choices":[null]}')):
            with self.assertRaises(LLMError):
                self.client.complete_json("JSON", "测试")

    def test_broken_json_is_repaired_once_within_the_same_budget(self):
        responses = [self.response("这不是 JSON"), self.response('{"reply":"好了"}')]
        with patch("wxbot_framework.integrations.llm.urlopen", side_effect=responses) as call:
            self.assertEqual(self.client.complete_json("JSON", "测试"), {"reply": "好了"})
        self.assertEqual(call.call_count, 2)
        repair = json.loads(call.call_args.args[0].data)["messages"]
        self.assertEqual([row["role"] for row in repair[-2:]], ["assistant", "user"])

    def test_broken_json_fails_after_a_single_repair(self):
        with patch("wxbot_framework.integrations.llm.urlopen",
                   side_effect=lambda *a, **k: self.response("还不是 JSON")) as call:
            with self.assertRaisesRegex(LLMError, "补救"):
                self.client.complete_json("JSON", "测试")
        self.assertEqual(call.call_count, 2)

    def test_auth_errors_are_not_retried(self):
        error = HTTPError("https://example.com", 401, "dummy-test-key", {}, None)
        with patch("wxbot_framework.integrations.llm.urlopen", side_effect=error) as call:
            with self.assertRaisesRegex(LLMError, "密钥"):
                self.client.complete_json("JSON", "测试")
        self.assertEqual(call.call_count, 1)

    def test_content_filter_with_partial_text_is_an_error_without_retry(self):
        partial = "第5项 配置与数据库变更\n通过条件：生产配置与测试配置彻底解耦；SQL"
        for method in (self.client.complete_text, self.client.complete_json):
            with (self.subTest(method=method.__name__),
                  patch("wxbot_framework.integrations.llm.urlopen",
                        return_value=self.response(partial, finish_reason="content_filter")) as call):
                with self.assertRaises(LLMContentBlocked) as caught:
                    method("系统", "测试")
                self.assertIn("内容过滤", str(caught.exception))
                self.assertNotIn(partial, str(caught.exception))
                self.assertEqual(call.call_count, 1)

    def test_other_finish_reasons_keep_returning_content(self):
        for reason in ("stop", "unknown_reason", None):
            extra = {} if reason is None else {"finish_reason": reason}
            with (self.subTest(reason=reason),
                  patch("wxbot_framework.integrations.llm.urlopen",
                        return_value=self.response("正常正文", **extra)) as call):
                self.assertEqual(self.client.complete_text("系统", "测试"), "正常正文")
                self.assertEqual(call.call_count, 1)

    def test_chat_fields_fall_back_to_global_values(self):
        self.assertEqual((self.client.chat_timeout, self.client.chat_max_tokens, self.client.detail_max_tokens),
                         (20, 512, 512))
        with patch("wxbot_framework.integrations.llm.urlopen", return_value=self.response("正文")) as call:
            self.client.complete_text("系统", "测试")
        self.assertEqual(json.loads(call.call_args.args[0].data)["max_tokens"], 512)
        self.assertEqual(call.call_args.kwargs["timeout"], 20)

    def test_chat_task_uses_its_own_timeout_and_budgets(self):
        client = LLMClient({**self.options, "chat_timeout_seconds": 60, "chat_max_tokens": 512,
                            "detail_max_tokens": 2048})
        self.assertEqual((client.chat_timeout, client.chat_max_tokens, client.detail_max_tokens), (60, 512, 2048))
        for detail, expected in ((False, 512), (True, 2048)):
            with (self.subTest(detail=detail),
                  patch("wxbot_framework.integrations.llm.urlopen", return_value=self.response("正文")) as call):
                self.assertEqual(client.complete_text("系统", "测试", detail=detail), "正文")
            self.assertEqual(json.loads(call.call_args.args[0].data)["max_tokens"], expected)
            self.assertEqual(call.call_args.kwargs["timeout"], 60)

    def test_slow_response_ends_at_the_hard_deadline(self):
        server = TricklingServer()
        self.addCleanup(server.close)
        client = LLMClient({**self.options, "base_url": f"http://127.0.0.1:{server.port}/v1",
                            "chat_timeout_seconds": 1})
        started = time.monotonic()
        with self.assertRaises(LLMTimeoutError):
            client.complete_text("系统", "测试")
        # 服务端每 30ms 吐一行响应头，共 4.5 秒；裸 urlopen 会读完才返回。
        self.assertLess(time.monotonic() - started, 2.5)

    def test_detailed_research_writing_gets_longer_request_within_the_reply_deadline(self):
        from wxbot_framework.integrations.reply_budget import CURRENT, ReplyBudget
        now = [41]
        budget = ReplyBudget(0, 90, clock=lambda: now[0])
        budget.local_research()
        token = CURRENT.set(budget)
        try:
            with budget.work("写回复", budget.answer_until), patch(
                    "wxbot_framework.integrations.llm.urlopen", side_effect=[self.response("正文"), self.response("正文")]) as call:
                self.client.complete_text("系统", "分析", detail=True)
                self.assertEqual(call.call_args.kwargs["timeout"], 120)
                now[0] = 200
                self.client.complete_text("系统", "分析", detail=True)
                self.assertEqual(call.call_args.kwargs["timeout"], 25)
        finally:
            CURRENT.reset(token)

    def test_detail_budget_falls_back_to_chat_budget(self):
        client = LLMClient({**self.options, "chat_max_tokens": 640})
        self.assertEqual(client.detail_max_tokens, 640)
        with patch("wxbot_framework.integrations.llm.urlopen", return_value=self.response("正文")) as call:
            client.complete_text("系统", "测试", detail=True)
        self.assertEqual(json.loads(call.call_args.args[0].data)["max_tokens"], 640)

    def test_explicit_max_tokens_wins_over_detail(self):
        client = LLMClient({**self.options, "detail_max_tokens": 2048})
        with patch("wxbot_framework.integrations.llm.urlopen", return_value=self.response("正文")) as call:
            client.complete_text("系统", "测试", max_tokens=300, detail=True)
        self.assertEqual(json.loads(call.call_args.args[0].data)["max_tokens"], 300)

    def test_complete_json_keeps_global_timeout_and_budget(self):
        client = LLMClient({**self.options, "chat_timeout_seconds": 60, "chat_max_tokens": 900,
                            "detail_max_tokens": 2048, "max_tokens": 512})
        with patch("wxbot_framework.integrations.llm.urlopen", return_value=self.response("{}")) as call:
            self.assertEqual(client.complete_json("JSON", "测试"), {})
        self.assertEqual(json.loads(call.call_args.args[0].data)["max_tokens"], 512)
        self.assertEqual(call.call_args.kwargs["timeout"], 20)

    def test_chat_field_validation(self):
        for change in ({"chat_timeout_seconds": 0}, {"chat_timeout_seconds": 181},
                       {"chat_timeout_seconds": True}, {"chat_timeout_seconds": float("nan")},
                       {"chat_max_tokens": 127}, {"chat_max_tokens": 4097}, {"chat_max_tokens": True},
                       {"detail_max_tokens": 1}, {"detail_max_tokens": 4097}, {"detail_max_tokens": "2048"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                LLMClient({**self.options, **change})

    def test_text_completion_needs_no_json_and_carries_real_roles(self):
        with patch("wxbot_framework.integrations.llm.urlopen", return_value=self.response("直接说话的正文")) as call:
            result = self.client.complete_text("系统", "当前", history=[{"role": "user", "content": "上一问"},
                                                                    {"role": "assistant", "content": "上一答"}])
        self.assertEqual(result, "直接说话的正文")
        payload = json.loads(call.call_args.args[0].data)
        self.assertNotIn("response_format", payload)
        self.assertEqual([row["role"] for row in payload["messages"]],
                         ["system", "user", "assistant", "user"])

    def test_unconfigured_reasoning_effort_sends_no_field(self):
        self.assertIsNone(self.client.reasoning_effort)
        self.assertIsNone(self.client.chat_reasoning_effort)
        for method, content in ((self.client.complete_json, "{}"), (self.client.complete_text, "正文")):
            with (self.subTest(method=method.__name__),
                  patch("wxbot_framework.integrations.llm.urlopen", return_value=self.response(content)) as call):
                method("系统", "测试")
            payload = json.loads(call.call_args.args[0].data)
            self.assertNotIn("reasoning_effort", payload)
            self.assertEqual(payload["thinking"], {"type": "disabled"})

    def test_global_reasoning_effort_applies_to_json_and_repair(self):
        client = LLMClient({**self.options, "reasoning_effort": "low"})
        self.assertEqual(client.reasoning_effort, "low")
        self.assertEqual(client.chat_reasoning_effort, "low")
        with patch("wxbot_framework.integrations.llm.urlopen", return_value=self.response("{}")) as call:
            self.assertEqual(client.complete_json("JSON", "测试"), {})
        payload = json.loads(call.call_args.args[0].data)
        self.assertEqual(payload["reasoning_effort"], "low")
        self.assertEqual(payload["thinking"], {"type": "disabled"})

        responses = [self.response("这不是 JSON"), self.response('{"reply":"好了"}')]
        with patch("wxbot_framework.integrations.llm.urlopen", side_effect=responses) as call:
            self.assertEqual(client.complete_json("JSON", "测试"), {"reply": "好了"})
        self.assertEqual([json.loads(item.args[0].data)["reasoning_effort"] for item in call.call_args_list],
                         ["low", "low"])

    def test_text_request_falls_back_to_global_reasoning_effort(self):
        client = LLMClient({**self.options, "reasoning_effort": "low"})
        self.assertEqual(client.chat_reasoning_effort, "low")
        with patch("wxbot_framework.integrations.llm.urlopen", return_value=self.response("正文")) as call:
            self.assertEqual(client.complete_text("系统", "测试"), "正文")
        payload = json.loads(call.call_args.args[0].data)
        self.assertEqual(payload["reasoning_effort"], "low")
        self.assertEqual(payload["thinking"], {"type": "disabled"})

    def test_chat_reasoning_effort_overrides_for_text_only(self):
        client = LLMClient({**self.options, "reasoning_effort": "low", "chat_reasoning_effort": "minimal"})
        self.assertEqual((client.reasoning_effort, client.chat_reasoning_effort), ("low", "minimal"))
        with patch("wxbot_framework.integrations.llm.urlopen", return_value=self.response("{}")) as call:
            client.complete_json("JSON", "测试")
        self.assertEqual(json.loads(call.call_args.args[0].data)["reasoning_effort"], "low")
        with patch("wxbot_framework.integrations.llm.urlopen", return_value=self.response("正文")) as call:
            client.complete_text("系统", "测试")
        self.assertEqual(json.loads(call.call_args.args[0].data)["reasoning_effort"], "minimal")

    def test_reasoning_effort_validation(self):
        for key in ("reasoning_effort", "chat_reasoning_effort"):
            for bad in ("", "fast", "LOW", 1, True, None, []):
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                    LLMClient({**self.options, key: bad})
        for good in ("none", "minimal", "low", "medium", "high", "xhigh", "max"):
            with self.subTest(good=good):
                client = LLMClient({**self.options, "chat_reasoning_effort": good})
                self.assertEqual(client.chat_reasoning_effort, good)
                self.assertIsNone(client.reasoning_effort)


class JudgeTests(unittest.TestCase):
    def setUp(self):
        self.client = JSONClient({"is_idiom": True, "reason": "常见成语", "next_idiom": "发扬光大"})
        self.judge = IdiomJudge(self.client)

    def test_local_rejections_do_not_call_model(self):
        for previous, word, used in (("一心一意", "不是四字成语", ()),
                                     ("一心一意", "异想天开", ()),
                                     ("一心一意", "意气风发", ("意气风发",))):
            self.assertFalse(self.judge.evaluate(previous, word, used).accepted)
        self.assertEqual(self.client.calls, [])

    def test_common_answer_does_not_call_model(self):
        result = self.judge.evaluate("一心一意", "意气风发", ("一心一意",))
        self.assertTrue(result.accepted)
        self.assertEqual(result.next_idiom[0], "发")
        self.assertEqual(self.client.calls, [])
        self.assertGreaterEqual(len(self.judge.lexicon.continuations(result.next_idiom,
                                ("一心一意", "意气风发", result.next_idiom))), 3)

    def test_model_can_reject_fake_four_character_word(self):
        self.client.result = {"is_idiom": False, "reason": "不是成语", "next_idiom": ""}
        result = self.judge.evaluate("一心一意", "意意意意", ("一心一意",))
        self.assertFalse(result.accepted)

    def test_model_cannot_choose_a_dead_end_or_skip_turn(self):
        for word in ("假的", "一心一意", "发扬光大", "", "意气风发"):
            self.client.result["next_idiom"] = word
            self.client.calls.clear()
            with self.subTest(word=word):
                result = self.judge.evaluate("一心一意", "意气风发", ("一心一意",))
                self.assertTrue(result.accepted)
                self.assertTrue(result.next_idiom)
                self.assertEqual(len(self.client.calls), 0)

    def test_unknown_answer_sends_only_candidate_to_model(self):
        from plugins.idiom_chain.lexicon import Lexicon
        self.judge.lexicon = Lexicon(("声东击西", "西装革履", "西风残照"))
        used = ("万事如意", "意有所指", "指日可待", "待人接物", "物是人非", "非同小可", "可歌可泣")
        result = self.judge.evaluate("可歌可泣", "泣不成声", used)
        self.assertTrue(result.accepted)
        self.assertTrue(result.next_idiom.startswith("声"))
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(json.loads(self.client.calls[0][1]), {"candidate": "泣不成声"})

    def test_common_answer_works_during_model_outage(self):
        self.client.complete_json = Mock(side_effect=LLMError("测试超时"))
        result = self.judge.evaluate("一心一意", "意气风发", ("一心一意",))
        self.assertTrue(result.accepted)
        self.assertTrue(result.next_idiom)
        self.client.complete_json.assert_not_called()

    def test_unknown_answer_model_errors_are_not_a_game_loss(self):
        from plugins.idiom_chain.lexicon import Lexicon
        self.judge.lexicon = Lexicon(("声东击西", "西装革履", "西风残照"))
        self.client.complete_json = Mock(side_effect=LLMError("测试超时"))
        with self.assertRaises(LLMError):
            self.judge.evaluate("可歌可泣", "泣不成声", ())
        for malformed in (None, [], {}, {"is_idiom": True, "reason": None}):
            self.client.complete_json = Mock(return_value=malformed)
            with self.subTest(malformed=malformed), self.assertRaises(LLMError):
                self.judge.evaluate("可歌可泣", "泣不成声", ())

    def test_model_boolean_is_strict(self):
        from plugins.idiom_chain.lexicon import Lexicon
        self.judge.lexicon = Lexicon(("声东击西", "西装革履", "西风残照"))
        self.client.result["is_idiom"] = "true"
        with self.assertRaises(LLMError):
            self.judge.evaluate("可歌可泣", "泣不成声", ())

    def test_opening_shape(self):
        opening = self.judge.opening()
        self.assertIn(opening, self.judge.lexicon.words)
        self.assertGreaterEqual(len(self.judge.lexicon.continuations(opening, (opening,))), 3)
        self.assertEqual(self.client.calls, [])
