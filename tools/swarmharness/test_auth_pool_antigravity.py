# test_auth_pool_antigravity.py
from __future__ import annotations

from datetime import datetime, timezone
import unittest

from .auth_pool import decide_prelaunch
from .auth_pool_antigravity import antigravity_observation

_OBS_AT = 1_795_952_000


def _iso(ts: int, suffix: str = "Z") -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + suffix


def _binding(**overrides: str) -> dict[str, str]:
    base = {
        "binding_id": "bind-1",
        "harness": "antigravity",
        "provider": "google",
        "account_id": "acct-secret-1",
        "host_id": "host-1",
        "pool_id": "pool-1",
    }
    base.update(overrides)
    return base


def _envelope(quota: dict, *, auth: str = "valid", observed_at: int = _OBS_AT, identity: dict | None = None) -> dict:
    return {
        "identity": identity if identity is not None else _binding(),
        "observed_at": observed_at,
        "auth": auth,
        "quota": quota,
    }


class TestAntigravityObservation(unittest.TestCase):
    def test_huge_fraction_is_unknown_without_raising(self) -> None:
        reading = _envelope({
            "subscription": {"remaining_fraction": 10 ** 400, "reset_time": _iso(_OBS_AT + 60)},
        })
        result = antigravity_observation(_binding(), reading, required_buckets=("subscription",))
        self.assertEqual(result["capacity"], "unknown")

    def test_fractional_reset_keeps_check_from_running_early(self) -> None:
        reading = _envelope({
            "subscription": {"remaining_fraction": 0, "reset_time": _iso(_OBS_AT + 60, ".50Z")},
        })
        result = antigravity_observation(_binding(), reading, required_buckets=("subscription",))
        self.assertEqual(result["valid_until"], _OBS_AT + 60)
        self.assertEqual(result["reset_at"], _OBS_AT + 61)

    def test_shared_chooser_at_meter_boundary(self) -> None:
        current = _binding()
        other = _binding(binding_id="bind-2", account_id="example-second", pool_id="pool-2")
        buckets = ("group-short", "group-weekly")
        first = _envelope({
            "group-short": {"remaining_fraction": 0.8, "reset_time": _iso(_OBS_AT + 20)},
            "group-weekly": {"remaining_fraction": 0, "reset_time": _iso(_OBS_AT + 120)},
        })
        second = _envelope({
            "group-short": {"remaining_fraction": 0.8, "reset_time": _iso(_OBS_AT + 90)},
            "group-weekly": {"remaining_fraction": 0.4, "reset_time": _iso(_OBS_AT + 180)},
        }, identity=other)
        reports = [
            antigravity_observation(current, first, required_buckets=buckets),
            antigravity_observation(other, second, required_buckets=buckets),
        ]
        before = decide_prelaunch("bind-1", [current, other], reports, now_epoch=_OBS_AT + 19)
        self.assertEqual((before.action, before.binding_id), ("reserve_alternate", "bind-2"))
        at_reset = decide_prelaunch("bind-1", [current, other], reports, now_epoch=_OBS_AT + 20)
        self.assertEqual((at_reset.action, at_reset.reason), ("hold", "stale_or_expired_current"))

    def test_short_and_long_windows_available(self) -> None:
        short_obs = antigravity_observation(
            _binding(),
            _envelope({
                "gemini-pro": {"remaining_fraction": 0.5, "reset_time": _iso(_OBS_AT + 120)},
                "gemini-flash": {"remaining_fraction": 1, "reset_time": _iso(_OBS_AT + 900, ".123+00:00")},
            }),
            required_buckets=("gemini-pro", "gemini-flash"),
            ttl_s=300,
        )
        self.assertEqual(short_obs["capacity"], "available")
        self.assertEqual(short_obs["valid_until"], _OBS_AT + 120)
        self.assertIsNone(short_obs["reset_at"])

        long_obs = antigravity_observation(
            _binding(),
            _envelope({
                "gemini-pro": {"remaining_fraction": 0.8, "reset_time": _iso(_OBS_AT + 600)},
            }),
            required_buckets=["gemini-pro"],
            ttl_s=300,
        )
        self.assertEqual(long_obs["capacity"], "available")
        self.assertEqual(long_obs["valid_until"], _OBS_AT + 300)
        self.assertIsNone(long_obs["reset_at"])

    def test_exhausted_uses_max_exhausted_reset(self) -> None:
        obs = antigravity_observation(
            _binding(),
            _envelope({
                "g1": {"remaining_fraction": 0, "reset_time": _iso(_OBS_AT + 200)},
                "g2": {"remaining_fraction": 0.0, "reset_time": _iso(_OBS_AT + 500)},
                "g3": {"remaining_fraction": 0.4, "reset_time": _iso(_OBS_AT + 900)},
            }),
            required_buckets=("g1", "g2", "g3"),
            ttl_s=300,
        )
        self.assertEqual(obs["capacity"], "exhausted")
        self.assertEqual(obs["valid_until"], _OBS_AT + 200)
        self.assertEqual(obs["reset_at"], _OBS_AT + 500)

    def test_auth_unknown_and_unavailable(self) -> None:
        for state in ("unknown", "unavailable"):
            obs = antigravity_observation(
                _binding(),
                _envelope({"g1": {"remaining_fraction": 0.9, "reset_time": _iso(_OBS_AT + 60)}}, auth=state),
                required_buckets=("g1",),
                ttl_s=300,
            )
            self.assertEqual(obs["auth"], state)
            self.assertEqual(obs["capacity"], "unknown")
            self.assertEqual(obs["valid_until"], _OBS_AT + 300)
            self.assertIsNone(obs["reset_at"])

    def test_foreign_binding_raises_privacy_safe_value_error(self) -> None:
        foreign = _binding(account_id="foreign-secret-99")
        with self.assertRaises(ValueError) as ctx:
            antigravity_observation(
                _binding(),
                _envelope({"g1": {"remaining_fraction": 1.0, "reset_time": _iso(_OBS_AT + 60)}}, identity=foreign),
                required_buckets=("g1",),
            )
        self.assertNotIn("foreign-secret-99", str(ctx.exception))
        self.assertNotIn("acct-secret-1", str(ctx.exception))

    def test_amount_and_both_remaining_keys_make_capacity_unknown(self) -> None:
        for rec in (
            {"remaining_amount": 100, "reset_time": _iso(_OBS_AT + 100)},
            {"remaining_fraction": 0.5, "remaining_amount": 100, "reset_time": _iso(_OBS_AT + 100)},
        ):
            obs = antigravity_observation(
                _binding(),
                _envelope({"g1": rec}),
                required_buckets=("g1",),
            )
            self.assertEqual(obs["capacity"], "unknown")
            self.assertEqual(obs["valid_until"], _OBS_AT + 300)
            self.assertIsNone(obs["reset_at"])

    def test_disabled_window_makes_capacity_unknown(self) -> None:
        obs = antigravity_observation(
            _binding(),
            _envelope({"g1": {"remaining_fraction": 0.9, "reset_time": _iso(_OBS_AT + 100), "disabled": True}}),
            required_buckets=("g1",),
        )
        self.assertEqual(obs["capacity"], "unknown")
        self.assertEqual(obs["valid_until"], _OBS_AT + 300)
        self.assertIsNone(obs["reset_at"])

    def test_nan_and_booleans(self) -> None:
        for bad_rf in (float("nan"), float("inf"), True, False, -0.1, 1.1):
            obs = antigravity_observation(
                _binding(),
                _envelope({"g1": {"remaining_fraction": bad_rf, "reset_time": _iso(_OBS_AT + 100)}}),
                required_buckets=("g1",),
            )
            self.assertEqual(obs["capacity"], "unknown")
            self.assertIsNone(obs["reset_at"])

        with self.assertRaises(ValueError):
            antigravity_observation(
                _binding(),
                _envelope({}, observed_at=True),  # type: ignore[arg-type]
                required_buckets=("g1",),
            )
        with self.assertRaises(ValueError):
            antigravity_observation(
                _binding(),
                _envelope({}),
                required_buckets=("g1",),
                ttl_s=True,  # type: ignore[arg-type]
            )

    def test_just_reset_makes_capacity_unknown(self) -> None:
        for ts in (_OBS_AT, _OBS_AT - 1):
            obs = antigravity_observation(
                _binding(),
                _envelope({"g1": {"remaining_fraction": 0.0, "reset_time": _iso(ts)}}),
                required_buckets=("g1",),
            )
            self.assertEqual(obs["capacity"], "unknown")
            self.assertEqual(obs["valid_until"], _OBS_AT + 300)
            self.assertIsNone(obs["reset_at"])

    def test_credit_bucket_excluded(self) -> None:
        obs = antigravity_observation(
            _binding(),
            _envelope({
                "g1": {"remaining_fraction": 0.75, "reset_time": _iso(_OBS_AT + 400), "reset_in_seconds": 400},
                "paid_credits": {"remaining_amount": 5000, "reset_time": "invalid"},
            }),
            required_buckets=("g1",),
            ttl_s=300,
        )
        self.assertEqual(obs["capacity"], "available")
        self.assertEqual(obs["valid_until"], _OBS_AT + 300)
        self.assertIsNone(obs["reset_at"])

    def test_incorrect_timezone_makes_capacity_unknown(self) -> None:
        for bad_ts in (
            "2026-11-29T17:05:00+05:30",
            "2026-11-29T12:00:00-00:00",
            "2026-11-29T12:00:00",
        ):
            obs = antigravity_observation(
                _binding(),
                _envelope({"g1": {"remaining_fraction": 0.5, "reset_time": bad_ts}}),
                required_buckets=("g1",),
            )
            self.assertEqual(obs["capacity"], "unknown")
            self.assertIsNone(obs["reset_at"])

    def test_malformed_config_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            antigravity_observation(_binding(harness="codex"), _envelope({}), required_buckets=("g1",))
        with self.assertRaises(ValueError):
            antigravity_observation(_binding(provider="openai"), _envelope({}), required_buckets=("g1",))
        with self.assertRaises(ValueError):
            antigravity_observation({**_binding(), "email": "a@b.c"}, _envelope({}), required_buckets=("g1",))
        with self.assertRaises(ValueError):
            antigravity_observation(_binding(), {**_envelope({}), "transcript": "hi"}, required_buckets=("g1",))
        with self.assertRaises(ValueError):
            antigravity_observation(_binding(), _envelope({}), required_buckets=())
        with self.assertRaises(ValueError):
            antigravity_observation(_binding(), _envelope({}), required_buckets=("g1", "g1"))
        with self.assertRaises(ValueError):
            antigravity_observation(_binding(), _envelope({}), required_buckets=(" g1 ",))

    def test_relative_only_reset_makes_capacity_unknown(self) -> None:
        obs = antigravity_observation(
            _binding(),
            _envelope({"g1": {"remaining_fraction": 0.5, "reset_in_seconds": 120}}),
            required_buckets=("g1",),
        )
        self.assertEqual(obs["capacity"], "unknown")
        self.assertEqual(obs["valid_until"], _OBS_AT + 300)
        self.assertIsNone(obs["reset_at"])


if __name__ == "__main__":
    unittest.main()
