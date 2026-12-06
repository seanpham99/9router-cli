"""Unit tests for free_sync Tier B (quota-tracked) logic. No network."""

import io
import json
import unittest
from unittest import mock

import free_sync


class QuotaUsableTest(unittest.TestCase):
    def test_finite_remaining_qualifies(self):
        quotas = {"Monthly": {"used": 0, "total": 100, "remaining": None, "unlimited": False}}
        self.assertTrue(free_sync.quota_is_usable(quotas))

    def test_remaining_positive_qualifies(self):
        quotas = {"weekly": {"used": 31, "total": 100, "remaining": 69, "unlimited": False}}
        self.assertTrue(free_sync.quota_is_usable(quotas))

    def test_session_exhausted_but_weekly_left_qualifies(self):
        quotas = {
            "session": {"used": 100, "total": 100, "remaining": 0, "unlimited": False},
            "weekly": {"used": 31, "total": 100, "remaining": 69, "unlimited": False},
        }
        self.assertTrue(free_sync.quota_is_usable(quotas))

    def test_all_exhausted_does_not_qualify(self):
        quotas = {
            "session": {"used": 100, "total": 100, "remaining": 0, "unlimited": False},
            "weekly": {"used": 100, "total": 100, "remaining": None, "unlimited": False},
        }
        self.assertFalse(free_sync.quota_is_usable(quotas))

    def test_unlimited_total_zero_never_qualifies(self):
        # commandcode shape: {"Credits": used=0 total=0 remaining=0 unlimited=True}
        quotas = {"Credits": {"used": 0, "total": 0, "remaining": 0, "unlimited": True}}
        self.assertFalse(free_sync.quota_is_usable(quotas))

    def test_zero_total_does_not_qualify(self):
        # ollama "$0 allowance" shape
        quotas = {"Allowance ($)": {"used": 0, "total": 0, "remaining": None, "unlimited": False}}
        self.assertFalse(free_sync.quota_is_usable(quotas))

    def test_hidden_quota_only_does_not_qualify(self):
        quotas = {"Balance (USD)": {"used": 0, "total": 10, "remaining": 10, "unlimited": False}}
        self.assertFalse(free_sync.quota_is_usable(quotas, {"Balance (USD)"}))

    def test_empty_and_malformed_do_not_qualify(self):
        self.assertFalse(free_sync.quota_is_usable({}))
        self.assertFalse(free_sync.quota_is_usable(None))
        self.assertFalse(free_sync.quota_is_usable({"x": "nope"}))
        self.assertFalse(free_sync.quota_is_usable({"x": {"total": "abc"}}))


class HiddenNamesTest(unittest.TestCase):
    def test_nested_hidden_list(self):
        settings = {"quotaVisibility": {"deepseek": {"hidden": ["Balance (USD)"]}}}
        self.assertEqual(
            free_sync.quota_hidden_names(settings, "deepseek"), {"Balance (USD)"}
        )

    def test_missing_shapes(self):
        self.assertEqual(free_sync.quota_hidden_names(None, "deepseek"), set())
        self.assertEqual(free_sync.quota_hidden_names({}, "deepseek"), set())
        self.assertEqual(
            free_sync.quota_hidden_names({"quotaVisibility": {}}, "deepseek"), set()
        )


class _FakeResp(io.BytesIO):
    pass


def _models_payload(entries):
    return _FakeResp(json.dumps({"data": entries}).encode("utf-8"))


class CandidatesTest(unittest.TestCase):
    def test_tier_b_included_regardless_of_name(self):
        entries = [
            {"id": "cbai/glm-5.2", "owned_by": "cbai", "capabilities": {"tools": True}},
            {"id": "cx/gpt-6-luna", "owned_by": "cx", "capabilities": {"tools": True}},
            {"id": "cmc/claude-sonnet-5", "owned_by": "cmc", "capabilities": {"tools": True}},
            {"id": "gemini/gemini-3-flash-preview", "owned_by": "gemini", "capabilities": {"tools": True}},
            {"id": "cbai/some-image-model", "owned_by": "cbai", "capabilities": {"tools": True}},
        ]
        with mock.patch.object(
            free_sync.urllib.request, "urlopen", return_value=_models_payload(entries)
        ):
            got = free_sync.fetch_9router_candidates(
                "key", frozenset({"cbai", "cx"})
            )
        by_id = {mid: tier_b for _, mid, tier_b in got}
        self.assertEqual(
            by_id,
            {
                "cbai/glm-5.2": True,
                "cx/gpt-6-luna": True,
                "gemini/gemini-3-flash-preview": False,
            },
        )

    def test_no_quota_aliases_keeps_old_behavior(self):
        entries = [
            {"id": "cbai/glm-5.2", "owned_by": "cbai", "capabilities": {"tools": True}},
            {"id": "oc/mimo-v2.5-free", "owned_by": "oc", "capabilities": {"tools": True}},
        ]
        with mock.patch.object(
            free_sync.urllib.request, "urlopen", return_value=_models_payload(entries)
        ):
            got = free_sync.fetch_9router_candidates("key")
        self.assertEqual([mid for _, mid, _ in got], ["oc/mimo-v2.5-free"])

    def test_deepseek_web_never_harvested(self):
        entries = [
            {"id": "deepseek-web/deepseek-v4-pro", "owned_by": "deepseek-web", "capabilities": {"tools": True}},
            {"id": "deepseek-web/deepseek-v4-pro-think", "owned_by": "deepseek-web", "capabilities": {"tools": True}},
            {"id": "deepseek-web/deepseek-v4-flash-think-search", "owned_by": "deepseek-web", "capabilities": {"tools": True}},
            {"id": "deepseek/deepseek-chat", "owned_by": "deepseek", "capabilities": {"tools": True}},
        ]
        with mock.patch.object(
            free_sync.urllib.request, "urlopen", return_value=_models_payload(entries)
        ):
            got = free_sync.fetch_9router_candidates("key")
        # Automated traffic revokes deepseek-web sessions (observed 3x);
        # sync must never candidate or probe any deepseek-web model.
        # Paid deepseek also excluded.
        self.assertEqual(got, [])


class ProbeTierBTest(unittest.TestCase):
    def test_incumbent_sentinel_probed_and_early_stop(self):
        probed = []

        def fake_probe(mid, key, timeout=free_sync.PROBE_TIMEOUT_S):
            probed.append(mid)
            return True, 0.1, "ok"

        candidates = [
            ("cbai", "cbai/incumbent", True),
            ("cbai", "cbai/new-1", True),
            ("cbai", "cbai/new-2", True),
            ("cbai", "cbai/new-3", True),
        ]
        with mock.patch.object(free_sync, "probe_gateway", side_effect=fake_probe):
            passing, dropped, probes = free_sync.probe_by_provider(
                candidates, "key", frozenset({"cbai/incumbent"})
            )
        # First incumbent is the sentinel (probed); probing stops at 2 passes.
        self.assertEqual(probed, ["cbai/incumbent", "cbai/new-1"])
        self.assertEqual(sorted(passing), ["cbai/incumbent", "cbai/new-1"])
        self.assertEqual(probes, 2)
        self.assertEqual(dropped, [])

    def test_all_incumbents_fail_marks_owner_dead(self):
        probed = []

        def fake_probe(mid, key, timeout=free_sync.PROBE_TIMEOUT_S):
            probed.append(mid)
            if "inc-" in mid:
                return False, 0.1, "http_503"
            return True, 0.1, "ok"

        candidates = [
            ("deepseek-web", "deepseek-web/new-1", True),
            ("deepseek-web", "deepseek-web/inc-a", True),
            ("deepseek-web", "deepseek-web/inc-b", True),
            ("deepseek-web", "deepseek-web/new-2", True),
        ]
        with mock.patch.object(free_sync, "probe_gateway", side_effect=fake_probe):
            passing, dropped, probes = free_sync.probe_by_provider(
                candidates,
                "key",
                frozenset({"deepseek-web/inc-a", "deepseek-web/inc-b"}),
            )
        # Incumbents health-checked first; all failed -> newcomers never probed.
        self.assertEqual(probed, ["deepseek-web/inc-a", "deepseek-web/inc-b"])
        self.assertEqual(passing, {})
        self.assertEqual(
            dropped,
            [
                ("deepseek-web/inc-a", "http_503"),
                ("deepseek-web/inc-b", "http_503"),
            ],
        )
        self.assertEqual(probes, 2)

    def test_first_incumbent_fail_second_pass_keeps_owner_alive(self):
        probed = []

        def fake_probe(mid, key, timeout=free_sync.PROBE_TIMEOUT_S):
            probed.append(mid)
            if mid.endswith("inc-a"):
                return False, 0.1, "http_503"
            return True, 0.1, "ok"

        candidates = [
            ("deepseek-web", "deepseek-web/new-1", True),
            ("deepseek-web", "deepseek-web/inc-a", True),
            ("deepseek-web", "deepseek-web/inc-b", True),
            ("deepseek-web", "deepseek-web/new-2", True),
        ]
        with mock.patch.object(free_sync, "probe_gateway", side_effect=fake_probe):
            passing, dropped, probes = free_sync.probe_by_provider(
                candidates,
                "key",
                frozenset({"deepseek-web/inc-a", "deepseek-web/inc-b"}),
            )
        # inc-a fails individually, inc-b passes (owner alive), then one
        # newcomer probe reaches the cap of 2 passes; new-2 never probed.
        self.assertEqual(
            probed,
            ["deepseek-web/inc-a", "deepseek-web/inc-b", "deepseek-web/new-1"],
        )
        self.assertEqual(
            sorted(passing), ["deepseek-web/inc-b", "deepseek-web/new-1"]
        )
        self.assertEqual(dropped, [("deepseek-web/inc-a", "http_503")])
        self.assertEqual(probes, 3)

    def test_tier_b_new_model_failure_is_dropped(self):
        def fake_probe(mid, key, timeout=free_sync.PROBE_TIMEOUT_S):
            return False, 0.1, "http_429"

        candidates = [("cx", "cx/gpt-6-luna", True)]
        with mock.patch.object(free_sync, "probe_gateway", side_effect=fake_probe):
            passing, dropped, probes = free_sync.probe_by_provider(candidates, "key")
        self.assertEqual(passing, {})
        self.assertEqual(dropped, [("cx/gpt-6-luna", "http_429")])
        self.assertEqual(probes, 1)

    def test_tier_b_probe_budget_bounds_failures(self):
        def fake_probe(mid, key, timeout=free_sync.PROBE_TIMEOUT_S):
            return False, 0.1, "http_429"

        candidates = [("cx", f"cx/m{i}", True) for i in range(30)]
        with mock.patch.object(free_sync, "probe_gateway", side_effect=fake_probe), \
            mock.patch.object(free_sync, "PROVIDER_PROBE_DELAY_S", 0):
            passing, dropped, probes = free_sync.probe_by_provider(candidates, "key")
        self.assertEqual(passing, {})
        self.assertEqual(probes, 25)
        self.assertEqual(len(dropped), 25)


if __name__ == "__main__":
    unittest.main()
