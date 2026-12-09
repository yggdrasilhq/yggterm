import unittest
from .auth_pool import PrelaunchDecision, decide_prelaunch

NOW = 1_700_000_000


def _cand(bid, harness="codex", provider="openai", account="acct-a", host="example-east", pool="pool-a"):
    return {
        "binding_id": bid,
        "harness": harness,
        "provider": provider,
        "account_id": account,
        "host_id": host,
        "pool_id": pool,
    }


def _obs(
    cand,
    auth="valid",
    capacity="available",
    observed_at=NOW - 10,
    valid_until=NOW + 60,
    reset_at=None,
):
    return {**cand, "auth": auth, "capacity": capacity, "observed_at": observed_at, "valid_until": valid_until, "reset_at": reset_at}


class AuthPoolTests(unittest.TestCase):
    def test_clock_must_be_a_positive_epoch(self):
        with self.assertRaisesRegex(ValueError, "now_epoch must be positive"):
            decide_prelaunch("b1", [], [], now_epoch=0)

    def test_expired_newer_reading_does_not_revive_current_binding(self):
        c = _cand("b1")
        reports = [
            _obs(c, observed_at=NOW - 20, valid_until=NOW + 60),
            _obs(c, capacity="exhausted", observed_at=NOW - 10,
                 valid_until=NOW, reset_at=NOW + 30),
        ]
        choice = decide_prelaunch("b1", [c], reports, now_epoch=NOW)
        self.assertEqual(choice, PrelaunchDecision("hold", None, "stale_or_expired_current"))
        reports.append(_obs(c, observed_at=NOW))
        self.assertEqual(decide_prelaunch("b1", [c], reports, now_epoch=NOW).action, "keep")

    def test_expired_newer_reading_does_not_revive_an_alternate(self):
        current = _cand("b1")
        alternate = _cand("b2", account="acct-b", pool="pool-b")
        reports = [
            _obs(current, auth="unavailable", capacity="unknown"),
            _obs(alternate, observed_at=NOW - 20),
            _obs(alternate, capacity="exhausted", observed_at=NOW - 10,
                 valid_until=NOW, reset_at=NOW + 30),
        ]
        choice = decide_prelaunch("b1", [current, alternate], reports, now_epoch=NOW)
        self.assertEqual(choice.action, "hold")

    def test_expired_newer_pool_witness_requires_new_measurement(self):
        c = _cand("b1")
        witness = _cand("w1", host="example-remote")
        reports = [
            _obs(c, observed_at=NOW - 20),
            _obs(witness, capacity="exhausted", observed_at=NOW - 10,
                 valid_until=NOW, reset_at=NOW + 30),
        ]
        choice = decide_prelaunch("b1", [c], reports, pool_witnesses=[witness], now_epoch=NOW)
        self.assertEqual(choice, PrelaunchDecision("hold", None, "pool_needs_refresh"))

    def test_keep_usable_current_even_if_alternate_available(self):
        c1 = _cand("b1", account="a1", pool="p1")
        c2 = _cand("b2", account="a2", pool="p2")
        res = decide_prelaunch("b1", [c1, c2], [_obs(c1), _obs(c2)], now_epoch=NOW)
        self.assertEqual(res, PrelaunchDecision("keep", "b1", "current_usable", None))

    def test_preserve_configured_candidate_order_on_switch(self):
        c1 = _cand("b1", account="a1", pool="p1")
        c2 = _cand("b2", account="a2", pool="p2")
        c3 = _cand("b3", account="a3", pool="p3")
        obs = [_obs(c1, auth="unavailable"), _obs(c3), _obs(c2)]
        res = decide_prelaunch("b1", [c1, c2, c3], obs, now_epoch=NOW)
        self.assertEqual(res, PrelaunchDecision("reserve_alternate", "b2", "alternate_available", None))

    def test_same_shared_funding_across_two_accounts_not_selected(self):
        c1 = _cand("b1", account="a1", pool="shared-pool")
        c2 = _cand("b2", account="a2", pool="shared-pool")
        obs = [
            _obs(c1, capacity="exhausted", reset_at=NOW + 120),
            _obs(c2, capacity="exhausted", reset_at=NOW + 120),
        ]
        res = decide_prelaunch("b1", [c1, c2], obs, now_epoch=NOW)
        self.assertEqual(res, PrelaunchDecision("hold", None, "no_healthy_alternate", NOW + 120))

    def test_contradictory_replicas_same_pool_hold(self):
        c1 = _cand("b1", account="a1", host="example-east", pool="shared-pool")
        c2 = _cand("b2", account="a2", host="example-west", pool="shared-pool")
        c3 = _cand("b3", account="a3", host="example-north", pool="other-pool")
        obs = [
            _obs(c1, capacity="exhausted", reset_at=NOW + 100),
            _obs(c2, capacity="available"),
            _obs(c3),
        ]
        res = decide_prelaunch("b1", [c1, c2, c3], obs, now_epoch=NOW)
        self.assertEqual(res.action, "hold")
        self.assertEqual(res.reason, "contradictory_evidence")

    def test_contradictory_reset_values_same_pool_hold(self):
        c1 = _cand("b1", account="a1", host="example-east", pool="shared-pool")
        c2 = _cand("b2", account="a2", host="example-west", pool="shared-pool")
        obs = [
            _obs(c1, capacity="exhausted", reset_at=NOW + 100),
            _obs(c2, capacity="exhausted", reset_at=NOW + 200),
        ]
        res = decide_prelaunch("b1", [c1, c2], obs, now_epoch=NOW)
        self.assertEqual(res.action, "hold")

    def test_expired_window_and_stale_current_hold_without_switching(self):
        c1 = _cand("b1", account="a1", pool="p1")
        c2 = _cand("b2", account="a2", pool="p2")
        stale = decide_prelaunch("b1", [c1, c2], [_obs(c1, observed_at=NOW - 301), _obs(c2)], now_epoch=NOW)
        self.assertEqual(stale, PrelaunchDecision("hold", None, "stale_or_expired_current", None))
        expired = decide_prelaunch("b1", [c1, c2], [_obs(c1, valid_until=NOW), _obs(c2)], now_epoch=NOW)
        self.assertEqual(expired, PrelaunchDecision("hold", None, "stale_or_expired_current", None))
        future = decide_prelaunch("b1", [c1, c2], [_obs(c1, observed_at=NOW + 1), _obs(c2)], now_epoch=NOW)
        self.assertEqual(future, PrelaunchDecision("hold", None, "stale_or_expired_current", None))

    def test_exhausted_reset_validation_holds_stale_or_expired_current(self):
        c1 = _cand("b1", account="a1", pool="p1")
        c2 = _cand("b2", account="a2", pool="p2")
        passed_reset = decide_prelaunch(
            "b1",
            [c1, c2],
            [_obs(c1, capacity="exhausted", observed_at=NOW - 10, valid_until=NOW + 60, reset_at=NOW - 1), _obs(c2)],
            now_epoch=NOW,
        )
        self.assertEqual(passed_reset, PrelaunchDecision("hold", None, "stale_or_expired_current", None))

        reset_not_after_obs = decide_prelaunch(
            "b1",
            [c1, c2],
            [_obs(c1, capacity="exhausted", observed_at=NOW - 10, valid_until=NOW + 60, reset_at=NOW - 10), _obs(c2)],
            now_epoch=NOW,
        )
        self.assertEqual(reset_not_after_obs, PrelaunchDecision("hold", None, "stale_or_expired_current", None))

        valid_past_reset = decide_prelaunch(
            "b1",
            [c1, c2],
            [_obs(c1, capacity="exhausted", observed_at=NOW - 10, valid_until=NOW + 120, reset_at=NOW + 60), _obs(c2)],
            now_epoch=NOW,
        )
        self.assertEqual(valid_past_reset, PrelaunchDecision("hold", None, "stale_or_expired_current", None))

    def test_unknown_current_and_unknown_binding_stay_hold(self):
        c1 = _cand("b1", account="a1", pool="p1")
        c2 = _cand("b2", account="a2", pool="p2")
        res = decide_prelaunch("b1", [c1, c2], [_obs(c1, auth="unknown"), _obs(c2)], now_epoch=NOW)
        self.assertEqual(res, PrelaunchDecision("hold", None, "current_unknown", None))
        missing = decide_prelaunch("missing", [c1, c2], [_obs(c1), _obs(c2)], now_epoch=NOW)
        self.assertEqual(missing, PrelaunchDecision("hold", None, "unknown_current_binding", None))

    def test_auth_gating_for_keep_fallback_and_selection(self):
        c1 = _cand("b1", account="a1", pool="p1")
        c2 = _cand("b2", account="a2", pool="p2")
        c3 = _cand("b3", account="a3", pool="p3")

        unknown_auth_exhausted = decide_prelaunch(
            "b1",
            [c1, c2],
            [_obs(c1, auth="unknown", capacity="exhausted", reset_at=NOW + 120), _obs(c2)],
            now_epoch=NOW,
        )
        self.assertEqual(unknown_auth_exhausted, PrelaunchDecision("hold", None, "current_unknown", None))

        unavailable_unknown_cap = decide_prelaunch(
            "b1",
            [c1, c2, c3],
            [_obs(c1, auth="unavailable", capacity="unknown"), _obs(c2, auth="unknown", capacity="available"), _obs(c3)],
            now_epoch=NOW,
        )
        self.assertEqual(unavailable_unknown_cap, PrelaunchDecision("reserve_alternate", "b3", "alternate_available", None))

    def test_unknown_replica_does_not_contradict_healthy_current(self):
        c1 = _cand("b1", account="a1", host="example-east", pool="shared-pool")
        c2 = _cand("b2", account="a2", host="example-west", pool="shared-pool")
        obs = [_obs(c1, auth="valid", capacity="available"), _obs(c2, auth="unknown", capacity="unknown")]
        res = decide_prelaunch("b1", [c1, c2], obs, now_epoch=NOW)
        self.assertEqual(res, PrelaunchDecision("keep", "b1", "current_usable", None))

    def test_provider_required_for_alternate_and_pool_conflict_scope(self):
        c1 = _cand("b1", harness="codex", provider="openai", account="a1", pool="default")
        c2 = _cand("b2", harness="codex", provider="anthropic", account="a2", pool="default")
        diff_provider = decide_prelaunch(
            "b1",
            [c1, c2],
            [_obs(c1, auth="unavailable"), _obs(c2)],
            now_epoch=NOW,
        )
        self.assertEqual(diff_provider, PrelaunchDecision("hold", None, "no_healthy_alternate", None))

        c3 = _cand("b3", harness="codex", provider="anthropic", account="a3", pool="default")
        c4 = _cand("b4", harness="codex", provider="openai", account="a4", pool="other")
        scoped_conflict = decide_prelaunch(
            "b1",
            [c1, c2, c3, c4],
            [
                _obs(c1, auth="unavailable"),
                _obs(c2, capacity="available"),
                _obs(c3, capacity="exhausted", reset_at=NOW + 120),
                _obs(c4, capacity="available"),
            ],
            now_epoch=NOW,
        )
        self.assertEqual(scoped_conflict, PrelaunchDecision("reserve_alternate", "b4", "alternate_available", None))

    def test_distinct_bindings_harness_and_earliest_retry_at(self):
        c1 = _cand("b1", harness="codex", account="a1", pool="p1")
        c2 = _cand("b2", harness="claude", account="a2", pool="p2")
        c3 = _cand("b3", harness="codex", account="a3", pool="p3")
        obs = [
            _obs(c1, capacity="exhausted", reset_at=NOW + 500),
            _obs(c2),
            _obs(c3, capacity="exhausted", reset_at=NOW + 120),
        ]
        res = decide_prelaunch("b1", [c1, c2, c3], obs, now_epoch=NOW)
        self.assertEqual(res, PrelaunchDecision("hold", None, "no_healthy_alternate", NOW + 120))

    def test_duplicate_aliases_and_input_validation(self):
        c1 = _cand("b1", account="a1", pool="p1")
        with self.assertRaises(ValueError):
            decide_prelaunch("b1", [c1, c1], [], now_epoch=NOW)
        with self.assertRaises(ValueError):
            decide_prelaunch("", [c1], [], now_epoch=NOW)
        with self.assertRaises(ValueError):
            decide_prelaunch("b1", [c1], [], now_epoch=True)
        with self.assertRaises(ValueError):
            decide_prelaunch("b1", [c1], [_obs(c1, observed_at=False)], now_epoch=NOW)
        with self.assertRaises(ValueError):
            decide_prelaunch("b1", [c1], [_obs(c1, capacity="exhausted", reset_at=None)], now_epoch=NOW)

    def test_malformed_enums_raise_value_error_without_echoing_input(self):
        c1 = _cand("b1", account="a1", pool="p1")
        for bad_auth in (["valid"], {"state": "valid"}, "secret_bad_auth"):
            with self.assertRaises(ValueError) as ctx:
                decide_prelaunch("b1", [c1], [_obs(c1, auth=bad_auth)], now_epoch=NOW)
            self.assertNotIn("secret_bad_auth", str(ctx.exception))
        self.assertEqual(str(ctx.exception), "observation[0].auth invalid")

        for bad_cap in (["available"], {"state": "available"}, "secret_bad_cap"):
            with self.assertRaises(ValueError) as ctx:
                decide_prelaunch("b1", [c1], [_obs(c1, capacity=bad_cap)], now_epoch=NOW)
            self.assertNotIn("secret_bad_cap", str(ctx.exception))
            self.assertNotIn("available", str(ctx.exception))

    def test_observation_host_mismatch_rejected(self):
        c1 = _cand("b1", account="a1", host="example-east", pool="p1")
        c2 = _cand("b2", account="a2", host="example-west", pool="p2")
        bad_obs = {**_obs(c2), "host_id": "wrong-host"}
        res = decide_prelaunch("b1", [c1, c2], [_obs(c1, auth="unavailable"), bad_obs], now_epoch=NOW)
        self.assertEqual(res, PrelaunchDecision("hold", None, "no_healthy_alternate", None))

    def test_synthetic_adapter_weekly_expired_current_with_usable_alternate(self):
        c1 = _cand("b1", harness="codex", provider="openai", account="acct-weekly", host="example-east", pool="pool-1")
        c2 = _cand("b2", harness="codex", provider="openai", account="acct-fresh", host="example-east", pool="pool-2")
        obs = [
            _obs(
                c1,
                auth="valid",
                capacity="exhausted",
                observed_at=NOW - 30,
                valid_until=NOW + 300,
                reset_at=NOW + 7 * 86_400,
            ),
            _obs(
                c2,
                auth="valid",
                capacity="available",
                observed_at=NOW - 15,
                valid_until=NOW + 300,
                reset_at=None,
            ),
        ]
        res = decide_prelaunch("b1", [c1, c2], obs, now_epoch=NOW)
        self.assertEqual(res, PrelaunchDecision("reserve_alternate", "b2", "alternate_available", None))

    def test_eligible_alternate_held_when_witness_contradicts_current_pool(self):
        c1 = _cand("b1", account="a1", host="example-east", pool="shared-pool")
        c2 = _cand("b2", account="a2", host="example-east", pool="other-pool")
        w1 = _cand("w1", account="a3", host="example-west", pool="shared-pool")
        obs = [
            _obs(c1, capacity="exhausted", reset_at=NOW + 120),
            _obs(c2, capacity="available"),
            _obs(w1, capacity="available"),
        ]
        res = decide_prelaunch("b1", [c1, c2], obs, pool_witnesses=[w1], now_epoch=NOW)
        self.assertEqual(res, PrelaunchDecision("hold", None, "contradictory_evidence", None))

    def test_unrelated_available_witness_outside_role_list_not_chosen(self):
        c1 = _cand("b1", account="a1", host="example-east", pool="p1")
        w1 = _cand("w1", account="a2", host="example-west", pool="p2")
        obs = [
            _obs(c1, auth="unavailable"),
            _obs(w1, auth="valid", capacity="available"),
        ]
        res = decide_prelaunch("b1", [c1], obs, pool_witnesses=[w1], now_epoch=NOW)
        self.assertEqual(res, PrelaunchDecision("hold", None, "no_healthy_alternate", None))

    def test_witness_duplicate_and_cross_group_coexistence_rules(self):
        c1 = _cand("b1", account="a1", pool="p1")
        w_same = _cand("b1", account="a1", pool="p1")
        res = decide_prelaunch("b1", [c1], [_obs(c1)], pool_witnesses=[w_same], now_epoch=NOW)
        self.assertEqual(res, PrelaunchDecision("keep", "b1", "current_usable", None))

        w_conflict = _cand("b1", account="a1", pool="p2")
        with self.assertRaises(ValueError):
            decide_prelaunch("b1", [c1], [_obs(c1)], pool_witnesses=[w_conflict], now_epoch=NOW)

        w_dup = _cand("w1", account="a2", pool="p2")
        with self.assertRaises(ValueError):
            decide_prelaunch("b1", [c1], [_obs(c1)], pool_witnesses=[w_dup, w_dup], now_epoch=NOW)

    def test_unregistered_observation_and_provider_pool_scope(self):
        c1 = _cand("b1", provider="openai", account="a1", pool="default")
        unreg = _cand("unreg", provider="openai", account="a2", pool="default")
        w_diff_provider = _cand("w1", provider="anthropic", account="a3", pool="default")
        obs = [
            _obs(c1, capacity="available"),
            _obs(unreg, capacity="exhausted", reset_at=NOW + 120),
            _obs(w_diff_provider, capacity="exhausted", reset_at=NOW + 120),
        ]
        res = decide_prelaunch("b1", [c1], obs, pool_witnesses=[w_diff_provider], now_epoch=NOW)
        self.assertEqual(res, PrelaunchDecision("keep", "b1", "current_usable", None))

    def test_identity_strings_with_leading_or_trailing_whitespace_rejected(self):
        c1 = _cand("b1", account="a1", pool="p1")
        with self.assertRaises(ValueError):
            decide_prelaunch(" b1", [c1], [_obs(c1)], now_epoch=NOW)
        with self.assertRaises(ValueError):
            decide_prelaunch("b1", [_cand("b1 ")], [], now_epoch=NOW)
        with self.assertRaises(ValueError):
            decide_prelaunch("b1", [c1], [_obs(c1)], pool_witnesses=[_cand(" w1")], now_epoch=NOW)
        with self.assertRaises(ValueError):
            decide_prelaunch("b1", [c1], [_obs(_cand("b1", pool="p1 "))], now_epoch=NOW)
