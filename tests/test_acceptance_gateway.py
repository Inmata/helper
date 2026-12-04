import json
import unittest
from urllib.request import Request

from tools.acceptance.gateway import CODEX_FAST, reconcile_billing


class GatewayBillingTest(unittest.TestCase):
    def test_fixed_fast_request_overrides_group_and_logs_must_confirm_the_route(self):
        request = Request("http://127.0.0.1:3425/v1/chat/completions")
        payload = dict(model="group/bot", messages=[{"role": "user", "content": "测试"}], reasoning_effort="none")
        CODEX_FAST.pin(request, payload)
        self.assertEqual(json.loads(request.data), dict(model="codex/gpt-6.2-sol", messages=payload["messages"],
                                                       reasoning_effort="low", service_tier="priority"))
        evidence = dict(pinned_route=True, model=payload["model"], provider="codex", served_model="gpt-6.2-sol",
                        reasoning_effort="low", tier_sent="priority", gateway_tries="")
        self.assertTrue(CODEX_FAST.verified(evidence))
        self.assertFalse(CODEX_FAST.verified(dict(evidence, tier_sent="")))
        self.assertFalse(CODEX_FAST.verified(dict(evidence, provider="agy-cli")))
        self.assertFalse(CODEX_FAST.verified(dict(evidence, gateway_tries="2")))

    def test_matches_only_an_unambiguous_response_id_and_request_route(self):
        def model(case, response):
            return dict(case_id=case, kind="model", model="group/bot", response_id=response)

        events = [model("R01", "ok"), model("R02", "duplicate"), model("R03", "duplicate"),
                  model("R04", "wrong-route"), model("R05", None)]
        charges = [dict(response_id="ok", status="200", requested_model="group/bot", cost_usd="0.02",
                        provider="test-provider", served_model="test-model"),
                   dict(response_id="duplicate", status="200", requested_model="group/bot", cost_usd="0.06"),
                   dict(response_id="wrong-route", status="200", requested_model="another-model", cost_usd="0.08")]
        replayed = list(reconcile_billing(events, charges))
        self.assertEqual(replayed[0]["cost_usd"], 0.02)
        self.assertEqual(replayed[0]["provider"], "test-provider")
        self.assertTrue(all("cost_usd" not in row for row in replayed[1:]))
