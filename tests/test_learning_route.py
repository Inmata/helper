import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import patch
from wxbot_framework.app.runtime import BotApplication
from wxbot_framework.integrations.llm import LLMClient

class TestLearningRoute(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/"llm_config.json"
        self.options = dict(base_url="http://127.0.0.1:3425/v1", api_key="synthetic", model="group/demo",
                            reasoning_effort="minimal", chat_reasoning_effort="medium",
                            learning=dict(model="openai/gpt-6.2-sol", reasoning_effort="low"))
        self.save()

    def save(self):
        self.path.write_text(json.dumps(self.options), encoding="utf8")

    def test_entrypoint_and_request(self):
        members = NS(groups=set(), history_enabled=True, daily_clear=False)
        jev = object()
        app = NS(store=NS(path=self.path.parent/"bot_config.json"), config={}, stop_event=threading.Event(),
                 members=members, knowledge=NS(members=members), memory_worker=None, hourly_scheduler=None,
                 memory_options=dict(enabled=True, batch_size=50, flush_seconds=7200, persona_days=7, persona_refresh_hours=24),
                 hourly_options=dict(enabled=True), display_timezone="Asia/Shanghai", _jev_client=lambda:jev, service=object())
        with patch("wxbot_framework.memory.worker.MemoryWorker.start"), patch("wxbot_framework.memory.hourly.HourlyScheduler.start"), patch("wxbot_framework.memory.hourly.HourlyScheduler._start_run"):
            BotApplication._start_background(app)
        worker = app.memory_worker
        client = worker.extractor
        self.assertIs(worker.model.client, client)
        self.assertIs(worker.persona.client, client)
        self.assertIs(worker.persona.jev, jev)
        self.assertIs(app.hourly_scheduler.jev, jev)
        base = app.hourly_scheduler.model.client
        self.assertEqual(base.model, LLMClient.from_file(self.path).model)
        self.assertEqual(base.chat_reasoning_effort, "medium")
        with patch.object(LLMClient, "_request", autospec=True, return_value='{"test":1}') as post:
            for sender in (client, base):
                self.assertEqual(sender.complete_json("synthetic", "test"), {"test":1})
        learn, old = (c.args[1] for c in post.call_args_list)
        self.assertEqual((learn["model"],learn["reasoning_effort"]), ("openai/gpt-6.2-sol","low"))
        self.assertNotIn("thinking", learn)
        self.assertEqual((old["model"],old["reasoning_effort"],old["thinking"]), ("group/demo","minimal",{"type":"disabled"}))

    def test_no_override_and_reject_incomplete_or_destination(self):
        for route in ({}, None):
            if route is None: self.options.pop("learning")
            else: self.options["learning"] = route
            self.save()
            client=LLMClient.learning_from_file(self.path)
            self.assertEqual((client.model,client.reasoning_effort), ("group/demo","minimal"))
            self.assertTrue(client._legacy_thinking)
        for route in (None, {"model":"foo"}, {"model":"foo","reasoning_effort":"wrong"},
                      {"model":"foo","reasoning_effort":"low","base_url":"https://wrong.invalid"}):
            self.options["learning"] = route
            self.save()
            with self.assertRaises(ValueError): LLMClient.learning_from_file(self.path)
