# test_auth_pool_codex.py
import unittest

from .auth_pool_codex import codex_observation, percent_window_observation

BINDING = {
    "binding_id": "b-1",
    "harness": "codex",
    "provider": "openai",
    "account_id": "acct-1",
    "host_id": "host-a",
    "pool_id": "pool-main",
}
T0 = 1_700_000_000


def _win(used, reset_delta):
    return {"used_percent": used, "reset_at": T0 + reset_delta}


def _read(snapshot, *, observed_at=T0, identity=None):
    return {
        "identity": dict(BINDING) if identity is None else identity,
        "observed_at": observed_at,
        "snapshot": snapshot,
    }


class TestCodexObservation(unittest.TestCase):
    def test_strong_and_weak_evidence_and_fractional(self):
        strong = {"ok": True, "allowed": True, "limit_reached": False, "primary": _win(99.9, 120), "secondary": _win(15.5, 3600)}
        res = codex_observation(BINDING, _read(strong), ttl_s=300)
        self.assertEqual((res["auth"], res["capacity"], res["valid_until"], res["reset_at"]), ("valid", "available", T0 + 120, None))

        weak = {"ok": True, "allowed": None, "limit_reached": None, "primary": _win(20, 600), "secondary": _win(10, 3600)}
        res_w = codex_observation(BINDING, _read(weak), ttl_s=300)
        self.assertEqual((res_w["auth"], res_w["capacity"], res_w["valid_until"]), ("valid", "available", T0 + 300))

    def test_one_full_vs_both_full(self):
        p_full = {"ok": True, "allowed": False, "limit_reached": True, "primary": _win(100, 60), "secondary": _win(40, 3600)}
        r1 = codex_observation(BINDING, _read(p_full), ttl_s=300)
        self.assertEqual((r1["capacity"], r1["reset_at"], r1["valid_until"]), ("exhausted", T0 + 60, T0 + 60))

        s_full = {"ok": True, "allowed": None, "limit_reached": None, "primary": _win(40, 60), "secondary": _win(100, 3600)}
        r2 = codex_observation(BINDING, _read(s_full), ttl_s=300)
        self.assertEqual((r2["capacity"], r2["reset_at"], r2["valid_until"]), ("exhausted", T0 + 3600, T0 + 60))

        both = {"ok": True, "allowed": False, "limit_reached": True, "primary": _win(100, 60), "secondary": _win(100, 3600)}
        r3 = codex_observation(BINDING, _read(both), ttl_s=300)
        self.assertEqual((r3["capacity"], r3["reset_at"], r3["valid_until"]), ("exhausted", T0 + 3600, T0 + 60))

    def test_explicit_optional_secondary(self):
        snap = {"ok": True, "allowed": True, "limit_reached": False, "primary": _win(10, 200), "secondary": None}
        self.assertEqual(codex_observation(BINDING, _read(snap))["capacity"], "unknown")
        ok = codex_observation(BINDING, _read(snap), required_windows=("primary",))
        self.assertEqual((ok["capacity"], ok["valid_until"]), ("available", T0 + 200))

    def test_optional_secondary_constrains_eligibility_and_freshness(self):
        exhausted_opt = {
            "ok": True,
            "allowed": None,
            "limit_reached": None,
            "primary": _win(10, 200),
            "secondary": _win(100, 3600),
        }
        r1 = codex_observation(BINDING, _read(exhausted_opt), ttl_s=300, required_windows=("primary",))
        self.assertEqual((r1["auth"], r1["capacity"], r1["valid_until"], r1["reset_at"]), ("valid", "exhausted", T0 + 200, T0 + 3600))

        sooner_opt = {
            "ok": True,
            "allowed": True,
            "limit_reached": False,
            "primary": _win(10, 200),
            "secondary": _win(20, 50),
        }
        r2 = codex_observation(BINDING, _read(sooner_opt), ttl_s=300, required_windows=("primary",))
        self.assertEqual((r2["auth"], r2["capacity"], r2["valid_until"], r2["reset_at"]), ("valid", "available", T0 + 50, None))

    def test_flags_conflict(self):
        for snap in (
            {"ok": True, "allowed": True, "limit_reached": False, "primary": _win(100, 60), "secondary": _win(0, 600)},
            {"ok": True, "allowed": False, "limit_reached": True, "primary": _win(50, 60), "secondary": _win(20, 600)},
            {"ok": True, "allowed": True, "limit_reached": True, "primary": _win(10, 60), "secondary": _win(10, 600)},
        ):
            res = codex_observation(BINDING, _read(snap), ttl_s=300)
            self.assertEqual((res["auth"], res["capacity"], res["valid_until"]), ("valid", "unknown", T0 + 300))

    def test_just_reset_nan_bool_and_huge_int(self):
        for snap in (
            {"ok": True, "allowed": True, "limit_reached": False, "primary": _win(10, 0), "secondary": _win(10, 600)},
            {"ok": True, "allowed": True, "limit_reached": False, "primary": _win(float("nan"), 60), "secondary": _win(10, 600)},
            {"ok": True, "allowed": True, "limit_reached": False, "primary": _win(10**400, 60), "secondary": _win(10, 600)},
            {"ok": True, "allowed": True, "limit_reached": False, "primary": _win(-(10**400), 60), "secondary": _win(10, 600)},
            {"ok": True, "allowed": True, "limit_reached": False, "primary": {"used_percent": True, "reset_at": T0 + 60}, "secondary": _win(10, 600)},
            {"ok": True, "allowed": True, "limit_reached": False, "primary": {"used_percent": 10, "reset_at": True}, "secondary": _win(10, 600)},
        ):
            res = codex_observation(BINDING, _read(snap), ttl_s=300)
            self.assertEqual((res["capacity"], res["valid_until"], res["reset_at"]), ("unknown", T0 + 300, None))

    def test_reset_boundary(self):
        at_past = {"ok": True, "allowed": True, "limit_reached": False, "primary": _win(10, -1), "secondary": _win(10, 600)}
        r_past = codex_observation(BINDING, _read(at_past), ttl_s=300)
        self.assertEqual((r_past["auth"], r_past["capacity"], r_past["valid_until"], r_past["reset_at"]), ("valid", "unknown", T0 + 300, None))

        at_exact = {"ok": True, "allowed": True, "limit_reached": False, "primary": _win(10, 0), "secondary": _win(10, 600)}
        r_exact = codex_observation(BINDING, _read(at_exact), ttl_s=300)
        self.assertEqual((r_exact["auth"], r_exact["capacity"], r_exact["valid_until"], r_exact["reset_at"]), ("valid", "unknown", T0 + 300, None))

        at_next = {"ok": True, "allowed": True, "limit_reached": False, "primary": _win(10, 1), "secondary": _win(10, 600)}
        r_next = codex_observation(BINDING, _read(at_next), ttl_s=300)
        self.assertEqual((r_next["auth"], r_next["capacity"], r_next["valid_until"], r_next["reset_at"]), ("valid", "available", T0 + 1, None))

    def test_401_403_vs_429_5xx(self):
        for code in (401, 403):
            res = codex_observation(BINDING, _read({"ok": False, "http_status": code}), ttl_s=300)
            self.assertEqual((res["auth"], res["capacity"], res["valid_until"]), ("unavailable", "unknown", T0 + 300))
        for code in (429, 500, 503):
            res = codex_observation(BINDING, _read({"ok": False, "http_status": code}), ttl_s=300)
            self.assertEqual((res["auth"], res["capacity"], res["valid_until"]), ("unknown", "unknown", T0 + 300))

    def test_contradictory_status_on_ok_true(self):
        base = {"ok": True, "allowed": True, "limit_reached": False, "primary": _win(10, 60), "secondary": _win(10, 600)}
        for bad_status in (None, 401, 403, 429, 500, "200", True, 200.0):
            res = codex_observation(BINDING, _read({**base, "http_status": bad_status}), ttl_s=300)
            self.assertEqual((res["auth"], res["capacity"], res["valid_until"], res["reset_at"]), ("unknown", "unknown", T0 + 300, None))

        ok_res = codex_observation(BINDING, _read({**base, "http_status": 200}), ttl_s=300)
        self.assertEqual((ok_res["auth"], ok_res["capacity"], ok_res["valid_until"]), ("valid", "available", T0 + 60))

    def test_wrong_account_and_host_and_malformed_envelope(self):
        snap = {"ok": True, "allowed": True, "limit_reached": False, "primary": _win(0, 60), "secondary": _win(0, 600)}
        with self.assertRaises(ValueError) as ctx_acct:
            codex_observation(BINDING, _read(snap, identity={**BINDING, "account_id": "acct-other"}), ttl_s=300)
        self.assertNotIn("acct-other", str(ctx_acct.exception))

        with self.assertRaises(ValueError) as ctx_host:
            codex_observation(BINDING, _read(snap, identity={**BINDING, "host_id": "host-other"}), ttl_s=300)
        self.assertNotIn("host-other", str(ctx_host.exception))

        for bad_read in (
            {"identity": dict(BINDING), "snapshot": snap},
            {"identity": dict(BINDING), "observed_at": T0, "snapshot": snap, "extra": "secret-extra"},
            {"identity": {k: v for k, v in BINDING.items() if k != "pool_id"}, "observed_at": T0, "snapshot": snap},
            "not-a-mapping",
        ):
            with self.assertRaises(ValueError) as ctx_env:
                codex_observation(BINDING, bad_read)
            self.assertNotIn("secret-extra", str(ctx_env.exception))

    def test_missing_or_invalid_timestamp(self):
        snap = {"ok": True, "allowed": True, "limit_reached": False, "primary": _win(0, 60), "secondary": _win(0, 600)}
        with self.assertRaises(ValueError):
            codex_observation(BINDING, {"identity": dict(BINDING), "snapshot": snap})
        for bad_ts in (None, True, 0, -1, "1700000000", 1_700_000_000.5):
            with self.assertRaises(ValueError):
                codex_observation(BINDING, _read(snap, observed_at=bad_ts))

    def test_invalid_api_arguments(self):
        snap = {"ok": True, "allowed": True, "limit_reached": False, "primary": _win(0, 60), "secondary": _win(0, 600)}
        with self.assertRaises(ValueError):
            bad = {**BINDING, "harness": "other"}
            codex_observation(bad, _read(snap, identity=bad))
        with self.assertRaises(ValueError):
            bad = {**BINDING, "binding_id": "   "}
            codex_observation(bad, _read(snap, identity=bad))
        with self.assertRaises(ValueError):
            bad = {**BINDING, "binding_id": " b-1"}
            codex_observation(bad, _read(snap, identity=bad))
        with self.assertRaises(ValueError):
            bad = {**BINDING, "account_id": "acct-1 "}
            codex_observation(bad, _read(snap, identity=bad))
        with self.assertRaises(ValueError):
            bad = {**BINDING, "account_id": "\t\n"}
            codex_observation(bad, _read(snap, identity=bad))
        with self.assertRaises(ValueError):
            codex_observation(BINDING, _read(snap), ttl_s=0)
        with self.assertRaises(ValueError):
            codex_observation(BINDING, _read(snap), required_windows="primary")
        with self.assertRaises(ValueError):
            codex_observation(BINDING, _read(snap), required_windows=[[]])
        with self.assertRaises(ValueError):
            codex_observation(BINDING, _read(snap), required_windows=[{"a": 1}])


class TestHarnessScope(unittest.TestCase):
    SNAP = {"ok": True, "allowed": True, "limit_reached": False, "primary": _win(10, 600), "secondary": _win(10, 3600)}

    def test_codex_observation_stays_codex_openai_only(self):
        claude = {**BINDING, "harness": "claude", "provider": "anthropic"}
        with self.assertRaises(ValueError):
            codex_observation(claude, _read(self.SNAP, identity=claude))
        mixed = {**BINDING, "provider": "anthropic"}
        with self.assertRaises(ValueError):
            codex_observation(mixed, _read(self.SNAP, identity=mixed))

    def test_percent_window_accepts_only_the_two_known_harness_provider_pairs(self):
        claude = {**BINDING, "harness": "claude", "provider": "anthropic"}
        self.assertEqual(percent_window_observation(claude, _read(self.SNAP, identity=claude))["capacity"], "available")
        self.assertEqual(percent_window_observation(BINDING, _read(self.SNAP))["capacity"], "available")
        for bad in (
            {**BINDING, "harness": "antigravity", "provider": "google"},
            {**BINDING, "harness": "claude", "provider": "openai"},
            {**BINDING, "harness": "codex", "provider": "anthropic"},
        ):
            with self.assertRaises(ValueError):
                percent_window_observation(bad, _read(self.SNAP, identity=bad))


if __name__ == "__main__":
    unittest.main()
