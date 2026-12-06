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

    def test_deepseek_web_blanket_included_but_paid_deepseek_not(self):
        entries = [
            {"id": "deepseek-web/deepseek-v4-pro", "owned_by": "deepseek-web", "capabilities": {"tools": True}},
            {"id": "deepseek/deepseek-chat", "owned_by": "deepseek", "capabilities": {"tools": True}},
        ]
        with mock.patch.object(
            free_sync.urllib.request, "urlopen", return_value=_models_payload(entries)
        ):
            got = free_sync.fetch_9router_candidates("key")
        self.assertEqual(
            [(mid, tier_b) for _, mid, tier_b in got],
            [("deepseek-web/deepseek-v4-pro", False)],
        )


class ProbeTierBTest(unittest.TestCase):
    def test_incumbent_retained_without_probe_and_early_stop(self):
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
        # Incumbent kept without a probe; probing stops after 2 passes.
        self.assertNotIn("cbai/incumbent", probed)
        self.assertEqual(sorted(passing), ["cbai/incumbent", "cbai/new-1"])
        self.assertEqual(probes, 1)
        self.assertEqual(dropped, [])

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

        candidates = [("cx", f"cx/m{i}", True) for i in range(8)]
        with mock.patch.object(free_sync, "probe_gateway", side_effect=fake_probe):
            passing, dropped, probes = free_sync.probe_by_provider(candidates, "key")
        self.assertEqual(passing, {})
        self.assertEqual(probes, 6)
        self.assertEqual(len(dropped), 6)


if __name__ == "__main__":
    unittest.main()
