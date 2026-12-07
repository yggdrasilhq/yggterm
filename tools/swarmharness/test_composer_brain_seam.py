"""Seam tests: composer_review._dispatch consumes the brain route (R3).

Every case runs the REAL dispatch path in a sandbox HOME: an activated
schema-3 fixture (accept()), the real brain_observations producer, the real
brain_route resolver, and a fake native transport. The runner replaces only
the host claim and the quota feed (production has none, see the runner).

Run:  python3 -I -c "import sys,runpy; sys.path.insert(0,'<tools/swarmharness>'); \
      runpy.run_path('<tools/swarmharness>/test_composer_brain_seam.py', run_name='__main__')"

No model calls, no network, no real credentials. All names are invented.
"""
import json
import shutil
import sys
import unittest
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import brain_route as br  # noqa: E402
import composer_review as cr  # noqa: E402
import swarmconfig as sc  # noqa: E402
import brain_route_fixture as fx  # noqa: E402
from test_composer_review import Sandbox, mkproposal  # noqa: E402

OPUS = "opus-high-reviewer"
SOL = "sol-high"
A = mkproposal("seam-one")


class Seam(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox()
        self.fake = self.sb.install_fake()
        self.sb.outbox_write([A])

    def tearDown(self):
        self.sb.cleanup()

    def run_review(self, **over):
        env = {"COMPOSER_REVIEW_BIN": self.fake, "COMPOSER_FAKE_MODE": "valid",
               "COMPOSER_REVIEW_MODEL": "", "COMPOSER_REVIEW_EFFORT": ""}
        env.update(over)
        return self.sb.run_review(**env)

    def transport_argv(self):
        p = self.sb.home / "argv.json"
        return json.loads(p.read_text()) if p.exists() else None

    def last_line(self, r):
        return json.loads(r.stdout.strip().splitlines()[-1])

    def marker(self):
        return self.sb.marker()

    def attempts(self):
        p = self.sb.state / "review-attempts.json"
        return json.loads(p.read_text()) if p.exists() else None

    def assertHeld(self, r, status):
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        out = self.last_line(r)
        self.assertEqual(out["review"], "hold", out)
        self.assertEqual(out["status"], status, out)
        self.assertEqual(out["debt"], "retained", out)
        self.assertIsNone(self.transport_argv(), "a HOLD must never reach the transport")
        self.assertIsNone(self.marker(), "a HOLD must never write a marker")


class ProductionDefault(Seam):
    def test_no_env_pins_dispatches_native_claude_opus_at_high(self):
        r = self.run_review()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.last_line(r)["review"], "advisory-ok")
        argv = self.transport_argv()
        self.assertIsNotNone(argv)
        self.assertNotIn("-m", argv)  # no codex argv on this route
        self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")
        self.assertEqual(argv[argv.index("--tools") + 1], "Read")
        m = self.marker()
        self.assertEqual(m["status"], "advisory-ok")
        self.assertEqual(m["route"]["profile_ref"], OPUS)
        self.assertEqual(m["route"]["native"],
                         {"source": "claude_output_config", "model": "claude-opus-5-5",
                          "effort": "high"})
        self.assertIn(f"{SOL}:attestation_unproven", m["route"]["skipped"])
        ledger = json.loads((self.sb.state / "brain-route-ledger.json").read_text())
        self.assertEqual(ledger, {"counts": {OPUS: 1}})

    def test_env_pins_that_match_the_selection_are_accepted(self):
        r = self.run_review(COMPOSER_REVIEW_MODEL="claude-opus-5-5",
                            COMPOSER_REVIEW_EFFORT="high")
        self.assertEqual(self.last_line(r)["review"], "advisory-ok", r.stdout)


class EnvOnlyNarrows(Seam):
    def test_env_mismatch_is_a_typed_hold_and_never_overrides(self):
        r = self.run_review(COMPOSER_REVIEW_EFFORT="medium")
        self.assertHeld(r, "hold:env_pin_mismatch")
        self.assertFalse((self.sb.state / "brain-route-ledger.json").exists())

    def test_a_pin_for_the_unattestable_codex_brain_holds_as_unproven(self):
        r = self.run_review(COMPOSER_REVIEW_MODEL="gpt-6.2-sol",
                            COMPOSER_REVIEW_EFFORT="high")
        self.assertHeld(r, "hold:attestation-unproven")

    def test_superseded_brain_pair_cannot_newly_dispatch(self):
        # 2026-11-18 selection: gpt-6.1-sol/xhigh retired — the pin names no
        # route member any more, so the dispatch holds as a mismatch instead
        r = self.run_review(COMPOSER_REVIEW_MODEL="gpt-6.1-sol",
                            COMPOSER_REVIEW_EFFORT="xhigh")
        self.assertHeld(r, "hold:env_pin_mismatch")

    def test_a_hold_is_not_a_failure_and_starts_no_cooldown(self):
        for _ in range(3):
            r = self.run_review(COMPOSER_REVIEW_EFFORT="medium",
                                COMPOSER_REVIEW_MAX_FAILURES="1",
                                COMPOSER_REVIEW_COOLDOWN_S="99999")
            self.assertHeld(r, "hold:env_pin_mismatch")
        self.assertIsNone(self.attempts(), "policy holds must not touch the retry ledger")
        r = self.run_review(COMPOSER_REVIEW_MAX_FAILURES="1",
                            COMPOSER_REVIEW_COOLDOWN_S="99999")
        self.assertEqual(self.last_line(r)["review"], "advisory-ok", r.stdout)


class RouteHolds(Seam):
    def test_forbidden_host_holds_before_any_transport(self):
        self.assertHeld(self.run_review(COMPOSER_FAKE_HOST="host-z"), "hold:forbidden_host")

    def test_stale_observation_holds(self):
        self.assertHeld(self.run_review(COMPOSER_FAKE_OBS_AGE="5000"), "hold:observation_stale")

    def test_no_quota_feed_holds_as_observation_missing(self):
        # production state: no quota source exists yet, so every route holds
        self.assertHeld(self.run_review(COMPOSER_FAKE_QUOTA="none"), "hold:observation_missing")

    def test_codex_unproven_with_only_codex_capacity_holds_attestation_unproven(self):
        r = self.run_review(COMPOSER_FAKE_AUTH_BY_PROFILE=json.dumps({SOL: "valid"}),
                            COMPOSER_FAKE_QUOTA_BY_PROFILE=json.dumps({OPUS: 0}))
        self.assertHeld(r, "hold:attestation-unproven")

    def test_seeded_codex_rollout_does_not_ungate_the_transport(self):
        # native-evidence delta 2026-11-19: the codex rollout reader binds
        # evidence in this sandbox, yet production still holds the codex
        # dispatch attestation-unproven — the reader alone ungates nothing.
        sid, tid = str(uuid.uuid4()), "pilot-turn-seam"
        ws = str(self.sb.root / "workspace")
        sessions = self.sb.home / ".codex" / "sessions"
        fx.seed_codex_rollout(sessions, sid, tid, workspace=ws)
        att = br.codex_attestation_for_turn(sid, tid, sessions, workspace=ws)
        self.assertEqual((att.source, att.model, att.effort),
                         ("codex_turn_context", "gpt-6.2-sol", "high"))
        self.assertHeld(self.run_review(COMPOSER_REVIEW_MODEL="gpt-6.2-sol",
                                        COMPOSER_REVIEW_EFFORT="high"),
                        "hold:attestation-unproven")

    def test_unactivated_config_holds_config_not_active(self):
        shutil.rmtree(self.sb.home / ".yggterm" / "swarm")
        self.assertHeld(self.run_review(), "hold:config_not_active")


class OwnerDenyGates(Seam):
    """BR-1: owner deny latches must stop the route before any selection —
    a route HOLD, transport never invoked, never counted as a failure."""

    def test_owner_deny_latch_holds_the_route(self):
        state = self.sb.home / ".yggterm" / "swarm"
        sc.deny_set("opus-reviewer", "owner stop (seam test)", state_dir=state)
        self.assertHeld(self.run_review(), "hold:owner_deny_or_unknown")
        self.assertIsNone(self.attempts(), "a route hold is not a failure")

    def test_corrupt_deny_store_holds_the_route(self):
        # the deny-everything containment sentinel: an unreadable owner stop
        # must contain, never reopen, stopped work (sc.deny_list contract)
        p = self.sb.home / ".yggterm" / "swarm" / "control" / "deny.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{not json")
        self.assertHeld(self.run_review(), "hold:owner_deny_or_unknown")
        self.assertIsNone(self.attempts(), "a route hold is not a failure")

    def test_fault_present_config_holds_the_route(self):
        # A loader fault means the activated state is unusable: the dispatch
        # must hold before any selection and never fund a paid call. The
        # journal commit (the fleet protocol's commit point, as in
        # release_matrix.seed_journal) lets sc.load recover a last_good chain
        # with faults after the pointer corrupts — an admitted-config failure,
        # not a missing one.
        import hashlib
        import swarm_ledger as sl
        state = self.sb.home / ".yggterm" / "swarm"
        head = sc.active_head(state)
        rel = sc._paths(state)["releases"] / head["content_hash"]
        cfg = json.loads((rel / "release.json").read_text(encoding="utf-8"))
        cb = sc.canonical_json(cfg)  # canonical bytes (canonical_json -> bytes)
        env = {"parent": {"canonical_hash": sc.GENESIS_HASH},
               "candidate_bytes_hash": hashlib.sha256(cb).hexdigest(),
               "authority_ref": {"scheme": "hmac-sha256"}}
        rec = sl._journal_record(state, "config", {
            "change_id": head["change_id"], "revision": head}, env, "owner",
            release_bytes_hash=hashlib.sha256(cb).hexdigest())
        sl._journal_append(state, "config", rec)
        (state / "config" / "active.json").write_text("{corrupt")
        r = self.run_review()
        self.assertHeld(r, "hold:config_not_admitted")
        self.assertIsNone(self.attempts(), "a route hold is not a failure")
        out = self.last_line(r)
        self.assertEqual("composer_review:detail_redacted", out.get("detail"), out)


class HostLocality(Seam):
    def test_selection_on_another_host_holds_route_host_not_local(self):
        # host-b is in the fixture fleet AND permitted on the same account,
        # so the resolver accepts the observation; the dispatch on this host
        # must still refuse to fund a paid call observed elsewhere (BR-5).
        r = self.run_review(COMPOSER_FAKE_HOST="host-b")
        self.assertHeld(r, "hold:route_host_not_local")
        self.assertIsNone(self.attempts(), "a route hold is not a failure")


class NativeAttestationAtDispatch(Seam):
    def test_effort_mismatch_is_not_admitted_and_counts_as_a_failure(self):
        r = self.run_review(COMPOSER_FAKE_NATIVE_EFFORT="medium")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(self.last_line(r)["status"], "hold:native_effort_mismatch")
        self.assertIsNone(self.marker(), "an unattested verdict must not be admitted")
        self.assertEqual(list((self.sb.state / "reviews").glob("*/verdict.json")), [],
                         "an unattested verdict must not be written as a verdict")
        a = self.attempts()
        self.assertEqual(a["consecutive_failures"], 1)
        self.assertTrue(a["last_failure_reason"].startswith("attestation:"))

    def test_model_mismatch_is_not_admitted(self):
        r = self.run_review(COMPOSER_FAKE_NATIVE_MODEL="claude-haiku-5-5")
        self.assertEqual(self.last_line(r)["status"], "hold:native_model_mismatch")
        self.assertIsNone(self.marker())

    def test_missing_session_transcript_is_not_admitted(self):
        r = self.run_review(COMPOSER_FAKE_NO_TRANSCRIPT="1")
        self.assertEqual(self.last_line(r)["status"], "hold:native_attestation_missing")
        self.assertIsNone(self.marker())


class SharedAccount(Seam):
    def test_two_brains_on_one_account_hold_by_name(self):
        cfg = fx.fixture_config()
        cfg["catalog"]["bindings"]["opus-reviewer"]["account"] = "openai-account-a"
        head = sc.active_head(self.sb.home / ".yggterm" / "swarm")
        cfg["identity"]["parent_hash"] = head["content_hash"]
        cfg["identity"]["revision"] = int(head.get("revision") or 1) + 1
        receipt = sc.accept(cfg, proposed_by="owner",
                            state_dir=self.sb.home / ".yggterm" / "swarm")
        if receipt["decision"] != "accepted":
            self.skipTest(f"admission refuses the same-account fixture: {receipt['faults'][:2]}")
        r = self.run_review(COMPOSER_FAKE_AUTH_BY_PROFILE=json.dumps({SOL: "valid"}))
        self.assertHeld(r, "hold:shared_account_conflict")


class ProductionPolicy20261118(unittest.TestCase):
    """The 2026-11-18 selection: gpt-6.2-sol at high qualifies for the route
    policy, no public default routes the new brain to xhigh, and the Claude
    brain stays eligible. Dispatch of the codex lane stays attestation-gated
    (CodexNeverReachesTheTransport)."""

    def test_sol_lane_qualifies_as_gpt_6_2_sol_at_high(self):
        route = br._admitted_brain_profile(fx.fixture_config()["catalog"], SOL)
        self.assertEqual(route["model"], "gpt-6.2-sol")
        self.assertEqual(route["reasoning"], "high")
        self.assertEqual(route["adapter_ref"], "consult-codex-v1")
        self.assertEqual(route["native_source"], "codex_turn_context")

    def test_no_default_routes_the_new_brain_to_xhigh(self):
        cfg = fx.fixture_config()
        self.assertNotIn("sol-xhigh-reviewer", cfg["catalog"]["execution_profiles"])
        for role in ("reviewer", "composer"):
            routing = cfg["roles"][role]["routing"]
            self.assertEqual(routing["preferred_profile_ref"], SOL)
            self.assertEqual([(l["profile_ref"], l["weight"])
                              for l in routing["parallel"]["lanes"]],
                             [(SOL, 2), (OPUS, 1)])

    def test_claude_brain_remains_eligible_at_high(self):
        route = br._admitted_brain_profile(fx.fixture_config()["catalog"], OPUS)
        self.assertEqual(route["model"], "claude-opus-5-5")
        self.assertEqual(route["reasoning"], "high")
        self.assertEqual(route["native_source"], "claude_output_config")


class HistoricalReceipts(unittest.TestCase):
    """Prior valid receipts retain their exact historical scope: they parse
    and keep their accepted, zero-fault owner decision. Their content hashes
    name retired releases; nothing here re-admits them."""

    RECEIPTS = HERE / "config" / "receipts"

    def test_tracked_receipts_parse_and_stay_accepted(self):
        files = sorted(self.RECEIPTS.glob("*.json"))
        self.assertEqual(len(files), 2, sorted(p.name for p in files))
        for p in files:
            rec = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(rec["decision"], "accepted", p.name)
            self.assertEqual(rec["faults"], [], p.name)
            self.assertEqual(rec["authority_class"], "owner", p.name)


class CodexNeverReachesTheTransport(unittest.TestCase):
    def test_transport_argv_refuses_codex_by_name(self):
        sel = {"adapter_ref": "consult-codex-v1", "model": "gpt-6.2-sol",
               "native_effort": "high", "harness": "codex"}
        with self.assertRaises(br.BrainHold) as ctx:
            cr.transport_argv(sel, "/bin/true", "p", "s")
        self.assertEqual(ctx.exception.code, "attestation-unproven")

    def test_transport_argv_refuses_non_brain_adapters(self):
        sel = {"adapter_ref": "queue-serve-v2", "model": "m", "native_effort": "high",
               "harness": "zcode-tui"}
        with self.assertRaises(br.BrainHold) as ctx:
            cr.transport_argv(sel, "/bin/true", "p", "s")
        self.assertEqual(ctx.exception.code, "harness-route-unsupported")

    def test_no_model_or_effort_constant_or_env_clock_remains(self):
        src = (HERE / "composer_review.py").read_text(encoding="utf-8")
        self.assertNotIn("COMPOSER_BRAIN_POLICY_NOW_EPOCH", src)
        self.assertNotIn("gpt-6.1-sol", src)
        self.assertFalse(hasattr(cr, "MODEL"))
        self.assertFalse(hasattr(cr, "EFFORT"))



def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()

if __name__ == "__main__":
    cases = [v for v in list(globals().values())
             if isinstance(v, type) and issubclass(v, unittest.TestCase)]
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(c)
                               for c in cases)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
