"""Tests for brain_route (reviewer/composer brain selection + native attestation).

Run:  python3 -I -c "import sys,runpy; sys.path.insert(0,'<repo>'); \
      runpy.run_module('tools.swarmharness.test_brain_route', run_name='__main__')"

No model calls, no network, no real credentials. Host, account and plan names
in the candidate fixture are invented placeholders. RB1-RB3 run with NO env
pins: they exercise the production default route, not a pinned sandbox.

Production default (R3, model refreshed 2026-11-18): codex gpt-6.2-sol is NOT
attestable, so the default
brain is the native claude route, and sol is named in `skipped` with
attestation_unproven. Weighting between two brains is exercised only with
PROVEN_NATIVE_SOURCES widened inside the test (widen_proven below).
"""
import contextlib
import copy
import json
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

try:
    from . import brain_route as br
    from . import brain_route_fixture as fx
    from . import swarmconfig as sc
except ImportError:  # flat import
    import brain_route as br
    import brain_route_fixture as fx
    import swarmconfig as sc

CANDIDATE = Path(__file__).resolve().parent / "config" / "design" / "pressure-v3-adoption-candidate.yaml"
NOW = 1_800_000_000


def load_candidate():
    cfg, fault = sc.parse_yaml_bytes(CANDIDATE.read_bytes())
    assert fault is None, fault
    return cfg


def obs(profile, host, account, *, quota=100, auth="valid", rate=False, age=0):
    return dict(profile_ref=profile, host_id=host, account_id=account, auth_state=auth,
                quota_remaining=quota, quota_reset_epoch_s=NOW + 3600, rate_limited=rate,
                observed_at_epoch_s=NOW - age)


# host names come from the fixture, never hard-coded: this file ships in a public repo
OK_HOST = load_candidate()["catalog"]["accounts"]["openai-account-a"]["permitted_hosts"][0]
BAD_HOST = next(h for h in load_candidate()["fleet"]["hosts"]
                if h not in load_candidate()["catalog"]["accounts"]["openai-account-a"]["permitted_hosts"])
SOL, OPUS = "sol-high", "opus-high-reviewer"
SOL_ACCT, OPUS_ACCT = "openai-account-a", "anthropic-account-a"


def fresh_pair(host=OK_HOST, sol_quota=100, opus_quota=100):
    return [obs(SOL, host, SOL_ACCT, quota=sol_quota), obs(OPUS, host, OPUS_ACCT, quota=opus_quota)]


@contextlib.contextmanager
def widen_proven(*sources):
    """Test-only: treat extra native sources as attestable, to exercise
    weighting between two brains. Production never widens this set."""
    old = br.PROVEN_NATIVE_SOURCES
    br.PROVEN_NATIVE_SOURCES = frozenset(old | set(sources))
    try:
        yield
    finally:
        br.PROVEN_NATIVE_SOURCES = old


class CandidateAdmission(unittest.TestCase):
    def test_rb0_candidate_schema3_validates_clean(self):
        self.assertEqual(sc.validate(load_candidate()), [])


class ProductionRoute(unittest.TestCase):
    def test_rb1_reviewer_default_route_no_env_pins_selects_native_claude_opus(self):
        sel, nxt = br.resolve_brain_route(load_candidate(), "reviewer", fresh_pair(),
                                          now_epoch=NOW, ledger=None, pins=None)
        self.assertEqual(sel["profile_ref"], OPUS)
        self.assertEqual((sel["model"], sel["reasoning"]), ("claude-opus-5-5", "high"))
        self.assertEqual((sel["harness"], sel["adapter_ref"]), ("claude", "consult-claude-v1"))
        self.assertEqual(sel["native_source"], "claude_output_config")
        self.assertEqual(sel["host_id"], OK_HOST)
        self.assertEqual(nxt, {"counts": {OPUS: 1}})

    def test_rb1b_codex_is_named_as_skipped_not_silently_dropped(self):
        sel, _ = br.resolve_brain_route(load_candidate(), "reviewer", fresh_pair(),
                                        now_epoch=NOW)
        self.assertIn(f"{SOL}:attestation_unproven", sel["skipped"])

    def test_rb2_composer_default_route_no_env_pins_selects_native_claude_opus(self):
        sel, _ = br.resolve_brain_route(load_candidate(), "composer", fresh_pair(),
                                        now_epoch=NOW, ledger=None, pins=None)
        self.assertEqual((sel["profile_ref"], sel["native_effort"]), (OPUS, "high"))

    def test_rb3_weighted_fair_is_deterministic_and_follows_weights(self):
        cfg = load_candidate()

        def run():
            ledger, seq = None, []
            for _ in range(9):
                sel, ledger = br.resolve_brain_route(cfg, "reviewer", fresh_pair(),
                                                     now_epoch=NOW, ledger=ledger)
                seq.append(sel["profile_ref"])
            return seq, ledger
        with widen_proven("codex_turn_context"):
            seq_a, ledger_a = run()
            seq_b, ledger_b = run()
        self.assertEqual(seq_a, seq_b)
        self.assertEqual(ledger_a, ledger_b)
        # weights sol:opus = 2:1 -> 9 dispatches split 6:3
        self.assertEqual(ledger_a, {"counts": {SOL: 6, OPUS: 3}})

    def test_rb3b_unproven_codex_never_takes_a_dispatch(self):
        cfg = load_candidate()
        ledger = None
        for _ in range(6):
            sel, ledger = br.resolve_brain_route(cfg, "reviewer", fresh_pair(),
                                                 now_epoch=NOW, ledger=ledger)
            self.assertEqual(sel["profile_ref"], OPUS)
        self.assertEqual(ledger, {"counts": {OPUS: 6}})

    def test_exhausted_primary_falls_back_to_other_brain_visibly(self):
        sel, _ = br.resolve_brain_route(load_candidate(), "reviewer",
                                        fresh_pair(sol_quota=0), now_epoch=NOW)
        self.assertEqual(sel["profile_ref"], OPUS)
        self.assertEqual((sel["model"], sel["native_effort"]), ("claude-opus-5-5", "high"))
        self.assertIn(f"{SOL}@{OK_HOST}:quota_exhausted", sel["skipped"])


class EnforcementHolds(unittest.TestCase):
    def assertHold(self, code, fn):
        with self.assertRaises(br.BrainHold) as ctx:
            fn()
        self.assertEqual(ctx.exception.code, code)
        return ctx.exception

    def test_rb4_env_pin_only_narrows_and_never_overrides(self):
        cfg = load_candidate()
        # no attestable brain matches the effort pin: HOLD, the YAML does not bend
        self.assertHold("env_pin_mismatch", lambda: br.resolve_brain_route(
            cfg, "reviewer", fresh_pair(), now_epoch=NOW, pins={"effort": "medium"}))
        self.assertHold("env_pin_mismatch", lambda: br.resolve_brain_route(
            cfg, "reviewer", fresh_pair(), now_epoch=NOW,
            pins={"model": "claude-opus-5-5", "effort": "xhigh"}))
        # a pin that matches the YAML selection narrows to it and is accepted
        sel, _ = br.resolve_brain_route(cfg, "reviewer", fresh_pair(), now_epoch=NOW,
                                        pins={"model": "claude-opus-5-5", "effort": "high"})
        self.assertEqual(sel["profile_ref"], OPUS)

    def test_rb4b_pin_for_unproven_codex_holds_as_unproven(self):
        self.assertHold("attestation-unproven", lambda: br.resolve_brain_route(
            load_candidate(), "reviewer", fresh_pair(), now_epoch=NOW,
            pins={"model": "gpt-6.2-sol", "effort": "high"}))

    def test_rb4b2_superseded_brain_pair_cannot_newly_dispatch(self):
        # the 2026-11-18 selection retired gpt-6.1-sol/xhigh: the pin no
        # longer names any route member, so it is a mismatch, never a dispatch
        self.assertHold("env_pin_mismatch", lambda: br.resolve_brain_route(
            load_candidate(), "reviewer", fresh_pair(), now_epoch=NOW,
            pins={"model": "gpt-6.1-sol", "effort": "xhigh"}))

    def test_rb4c_unknown_pin_key_is_refused(self):
        self.assertHold("env_pin_unknown", lambda: br.resolve_brain_route(
            load_candidate(), "reviewer", fresh_pair(), now_epoch=NOW, pins={"harness": "codex"}))

    def test_forbidden_host_holds_whole_route(self):
        # BAD_HOST is a fleet host that neither account permits
        cfg = load_candidate()
        self.assertHold("forbidden_host", lambda: br.resolve_brain_route(
            cfg, "reviewer", [obs(SOL, BAD_HOST, SOL_ACCT), obs(OPUS, OK_HOST, OPUS_ACCT)], now_epoch=NOW))
        # an unlisted host is refused the same way
        self.assertHold("forbidden_host", lambda: br.resolve_brain_route(
            cfg, "reviewer", [obs(SOL, OK_HOST, SOL_ACCT), obs(OPUS, "rogue", OPUS_ACCT)], now_epoch=NOW))

    def test_shared_account_conflict_holds_by_name(self):
        cfg = load_candidate()
        cfg["catalog"]["bindings"]["opus-reviewer"]["account"] = SOL_ACCT
        exc = self.assertHold("shared_account_conflict", lambda: br.resolve_brain_route(
            cfg, "reviewer", [obs(SOL, OK_HOST, SOL_ACCT), obs(OPUS, OK_HOST, SOL_ACCT)], now_epoch=NOW))
        self.assertEqual("brain_route:detail_redacted", exc.detail)
        self.assertNotIn(SOL, repr(exc.args))
        self.assertNotIn(OPUS, repr(exc.args))

    def test_no_capacity_holds_with_typed_reasons_and_reset(self):
        cfg = load_candidate()
        exc = self.assertHold("no_eligible_capacity", lambda: br.resolve_brain_route(
            cfg, "reviewer",
            [obs(SOL, OK_HOST, SOL_ACCT, quota=0, rate=True), obs(OPUS, OK_HOST, OPUS_ACCT, auth="expired")],
            now_epoch=NOW))
        self.assertTrue(any("rate_limited" in r for r in exc.reasons))
        self.assertTrue(any("auth_expired" in r for r in exc.reasons))
        self.assertEqual(exc.next_reset_epoch_s, NOW + 3600)

    def test_only_unproven_brain_eligible_holds_attestation_unproven(self):
        # sol has capacity but cannot be attested; opus is rate-limited
        exc = self.assertHold("attestation-unproven", lambda: br.resolve_brain_route(
            load_candidate(), "reviewer",
            [obs(SOL, OK_HOST, SOL_ACCT), obs(OPUS, OK_HOST, OPUS_ACCT, rate=True)], now_epoch=NOW))
        self.assertTrue(any(r.endswith("attestation_unproven") for r in exc.reasons))
        self.assertTrue(any("rate_limited" in r for r in exc.reasons))

    def test_stale_observation_holds(self):
        cfg = load_candidate()
        self.assertHold("observation_stale", lambda: br.resolve_brain_route(
            cfg, "reviewer", [obs(SOL, OK_HOST, SOL_ACCT), obs(OPUS, OK_HOST, OPUS_ACCT, age=2000)],
            now_epoch=NOW))

    def test_recent_quota_observation_holds_at_window_boundary(self):
        cfg = load_candidate()
        pair = [obs(SOL, OK_HOST, SOL_ACCT), obs(OPUS, OK_HOST, OPUS_ACCT, age=1)]
        pair[1]["quota_reset_epoch_s"] = NOW
        exc = self.assertHold("observation_stale", lambda: br.resolve_brain_route(
            cfg, "reviewer", pair, now_epoch=NOW))
        self.assertTrue(any(reason.endswith("observation_quota_window_ended")
                            for reason in exc.reasons))
        pair[1]["quota_reset_epoch_s"] = NOW + 1
        choice, _ = br.resolve_brain_route(cfg, "reviewer", pair, now_epoch=NOW)
        self.assertEqual(choice["profile_ref"], OPUS)
        pair[1]["observed_at_epoch_s"] = NOW + 1
        self.assertHold("observation_stale", lambda: br.resolve_brain_route(
            cfg, "reviewer", pair, now_epoch=NOW))

    def test_expired_observation_does_not_mask_fresh_exhaustion(self):
        cfg = load_candidate()
        ended = obs(SOL, OK_HOST, SOL_ACCT, age=1)
        ended["quota_reset_epoch_s"] = NOW
        current = obs(SOL, OK_HOST, SOL_ACCT, quota=0)
        choice, _ = br.resolve_brain_route(
            cfg, "reviewer", [ended, current, obs(OPUS, OK_HOST, OPUS_ACCT)], now_epoch=NOW)
        self.assertEqual(choice["profile_ref"], OPUS)
        self.assertTrue(any(reason.endswith("quota_exhausted") for reason in choice["skipped"]))

    def test_missing_observation_holds_not_silently_dropped(self):
        cfg = load_candidate()
        self.assertHold("observation_missing", lambda: br.resolve_brain_route(
            cfg, "reviewer", [obs(SOL, OK_HOST, SOL_ACCT)], now_epoch=NOW))

    def test_observation_account_mismatch_holds(self):
        cfg = load_candidate()
        self.assertHold("account_mismatch", lambda: br.resolve_brain_route(
            cfg, "reviewer", [obs(SOL, OK_HOST, "some-other-account"), obs(OPUS, OK_HOST, OPUS_ACCT)],
            now_epoch=NOW))

    def test_non_brain_harness_is_never_a_fallback(self):
        cfg = load_candidate()
        cfg["roles"]["reviewer"]["routing"]["fallback_profile_refs"] = ["glm-max"]
        cfg["roles"]["reviewer"]["routing"]["parallel"] = {"strategy": "single"}
        cfg["roles"]["reviewer"]["routing"]["preferred_profile_ref"] = SOL
        self.assertHold("brain_route_unadmitted", lambda: br.resolve_brain_route(
            cfg, "reviewer", fresh_pair(sol_quota=0), now_epoch=NOW))

    def test_unsupported_reasoning_level_holds(self):
        cfg = load_candidate()
        cfg["catalog"]["execution_profiles"][OPUS]["reasoning_override"] = "ultra"
        self.assertHold("harness-route-unsupported", lambda: br.resolve_brain_route(
            cfg, "reviewer", fresh_pair(sol_quota=0), now_epoch=NOW))

    def test_refusals_for_role_schema_and_clock(self):
        cfg = load_candidate()
        self.assertHold("brain_role_required", lambda: br.resolve_brain_route(
            cfg, "author", fresh_pair(), now_epoch=NOW))
        v2 = copy.deepcopy(cfg)
        v2["schema_version"] = 2
        self.assertHold("config_not_schema_v3", lambda: br.resolve_brain_route(
            v2, "reviewer", fresh_pair(), now_epoch=NOW))
        self.assertHold("clock_unobserved", lambda: br.resolve_brain_route(
            cfg, "reviewer", fresh_pair(), now_epoch=None))

    def test_malformed_observation_is_refused(self):
        cfg = load_candidate()
        bad = fresh_pair()
        bad[0]["quota_remaining"] = True  # bool is not an integer quota
        self.assertHold("malformed_observation", lambda: br.resolve_brain_route(
            cfg, "reviewer", bad, now_epoch=NOW))


class Ledger(unittest.TestCase):
    def test_round_trip_and_unreadable_ledger_holds(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "weighted.json"
            self.assertEqual(br.load_ledger(p), {"counts": {}})
            br.save_ledger(p, {"counts": {SOL: 2}})
            self.assertEqual(br.load_ledger(p), {"counts": {SOL: 2}})
            p.write_text("{not json", encoding="utf-8")
            with self.assertRaises(br.BrainHold) as ctx:
                br.load_ledger(p)
            self.assertEqual(ctx.exception.code, "ledger_unreadable")


class NativeAttestation(unittest.TestCase):
    def selection(self, profile):
        """A selection for `profile`. The codex profile needs widened proof,
        because production never selects it."""
        with widen_proven("codex_turn_context"):
            sel, _ = br.resolve_brain_route(load_candidate(), "reviewer",
                                            fresh_pair(sol_quota=0 if profile == OPUS else 100),
                                            now_epoch=NOW)
        return sel

    def test_rb5_codex_attestation_mismatch_is_not_admitted(self):
        sel = self.selection(SOL)
        good = br.parse_native_attestation({"source": "codex_turn_context",
                                            "model": "gpt-6.2-sol", "effort": "high"})
        self.assertIs(br.verify_native_binding(good, sel), sel)
        for bad, code in (
                ({"source": "codex_turn_context", "model": "gpt-6.2-sol", "effort": "xhigh"},
                 "native_effort_mismatch"),
                ({"source": "codex_turn_context", "model": "gpt-6.2-sol-x", "effort": "high"},
                 "native_model_mismatch"),
                ({"source": "claude_output_config", "model": "gpt-6.2-sol", "effort": "high"},
                 "native_source_mismatch")):
            att = br.parse_native_attestation(bad)
            with self.assertRaises(br.BrainHold) as ctx:
                br.verify_native_binding(att, sel)
            self.assertEqual(ctx.exception.code, code)

    def test_rb6_claude_attestation_read_from_api_request_structured_fields(self):
        sel = self.selection(OPUS)
        line = json.dumps({"type": "api-request", "params": {
            "model": "claude-opus-5-5", "output_config": {"effort": "high"}}})
        rec = br.claude_attestation_from_jsonl(line + "\n" + json.dumps({"type": "user"}))
        self.assertEqual(rec, {"source": "claude_output_config", "model": "claude-opus-5-5",
                               "effort": "high"})
        self.assertIs(br.verify_native_binding(br.parse_native_attestation(rec), sel), sel)
        # the same words in prose are NOT structured evidence
        with self.assertRaises(br.BrainHold) as ctx:
            br.claude_attestation_from_jsonl('{"type":"assistant","text":"claude-opus-5-5 high"}')
        self.assertEqual(ctx.exception.code, "native_attestation_missing")
        # params on a record that is not an api-request do not attest
        with self.assertRaises(br.BrainHold) as ctx:
            br.claude_attestation_from_jsonl(json.dumps({"type": "assistant", "params": {
                "model": "claude-opus-5-5", "output_config": {"effort": "high"}}}))
        self.assertEqual(ctx.exception.code, "native_attestation_missing")
        # a wrong effort in the structured field is a mismatch
        wrong = br.claude_attestation_from_jsonl(json.dumps({"type": "api-request", "params": {
            "model": "claude-opus-5-5", "output_config": {"effort": "medium"}}}))
        with self.assertRaises(br.BrainHold) as ctx:
            br.verify_native_binding(br.parse_native_attestation(wrong), sel)
        self.assertEqual(ctx.exception.code, "native_effort_mismatch")

    def test_unreadable_or_conflicting_claude_session_holds(self):
        with self.assertRaises(br.BrainHold) as ctx:
            br.claude_attestation_from_jsonl("{truncated")
        self.assertEqual(ctx.exception.code, "untrusted_native_attestation")
        two = "\n".join(json.dumps({"type": "api-request", "params": {
            "model": "claude-opus-5-5", "output_config": {"effort": e}}})
            for e in ("high", "medium"))
        with self.assertRaises(br.BrainHold) as ctx:
            br.claude_attestation_from_jsonl(two)
        self.assertEqual(ctx.exception.code, "native_attestation_conflict")

    def test_session_transcript_is_exact_name_and_unique(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            sid = str(uuid.uuid4())
            with self.assertRaises(br.BrainHold) as ctx:
                br.claude_session_transcript(sid, root)
            self.assertEqual(ctx.exception.code, "native_attestation_missing")
            proj = root / "project-a"
            proj.mkdir()
            (proj / f"{sid}.jsonl").write_text(json.dumps({"type": "api-request", "params": {
                "model": "claude-opus-5-5", "output_config": {"effort": "high"}}}) + "\n")
            self.assertIn("api-request", br.claude_session_transcript(sid, root))
            other = root / "project-b"
            other.mkdir()
            (other / f"{sid}.jsonl").write_text("{}\n")
            with self.assertRaises(br.BrainHold) as ctx:
                br.claude_session_transcript(sid, root)
            self.assertEqual(ctx.exception.code, "native_attestation_missing")
            # no glob: a non-UUID name is refused before any filesystem read
            with self.assertRaises(br.BrainHold) as ctx:
                br.claude_session_transcript("*", root)
            self.assertEqual(ctx.exception.code, "untrusted_native_attestation")

    def test_closed_schema_rejects_extra_fields_and_unknown_sources(self):
        for bad in ({"source": "codex_turn_context", "model": "m", "effort": "e", "flag": 1},
                    {"source": "self_report", "model": "m", "effort": "e"},
                    {"source": "codex_turn_context", "model": "", "effort": "e"}):
            with self.assertRaises(br.BrainHold) as ctx:
                br.parse_native_attestation(bad)
            self.assertEqual(ctx.exception.code, "untrusted_native_attestation")


class CodexRolloutReader(unittest.TestCase):
    """The codex rollout turn_context reader (native-evidence delta,
    2026-11-19): synthetic rollouts over the local surface the parent
    observed (type turn_context, payload model/effort/turn_id). Every case
    binds the evidence to an exact caller-supplied session, turn and
    workspace; production still treats codex as unproven."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sessions = Path(self.tmp.name) / "sessions"

    def tearDown(self):
        self.tmp.cleanup()

    def sol_selection(self):
        with widen_proven("codex_turn_context"):
            sel, _ = br.resolve_brain_route(load_candidate(), "reviewer",
                                            fresh_pair(sol_quota=100, opus_quota=0),
                                            now_epoch=NOW)
        return sel

    def test_exact_session_turn_workspace_metadata_attests(self):
        sid, tid = str(uuid.uuid4()), "pilot-turn-1"
        f = fx.seed_codex_rollout(self.sessions, sid, tid)
        att = br.codex_attestation_for_turn(sid, tid, self.sessions,
                                            workspace="/seed/workspace")
        self.assertEqual((att.source, att.model, att.effort),
                         ("codex_turn_context", "gpt-6.2-sol", "high"))
        # the full pilot join: the attestation admits the widened sol selection
        sel = self.sol_selection()
        self.assertIs(br.verify_native_binding(att, sel), sel)
        # path mode: the coordinator-recorded launch path binds the same way
        att2 = br.codex_attestation_for_turn(sid, tid, self.sessions,
                                             workspace="/seed/workspace",
                                             rollout_path=f)
        self.assertEqual((att2.source, att2.model, att2.effort),
                         ("codex_turn_context", "gpt-6.2-sol", "high"))

    def test_minimum_metadata_only_and_bodies_never_attest(self):
        sid, tid = str(uuid.uuid4()), "pilot-turn-2"
        extra = (json.dumps({"type": "response_item", "payload": {
                    "text": "run on gpt-6.2-sol at high, account foo"}}),
                 json.dumps({"type": "turn_context", "payload": {
                     "model": "gpt-6.2-sol", "effort": "high", "turn_id": tid,
                     "tokens_used": 9999, "cwd": "/seed/workspace"}}))
        fx.seed_codex_rollout(self.sessions, sid, tid, extra_lines=extra)
        att = br.codex_attestation_for_turn(sid, tid, self.sessions,
                                            workspace="/seed/workspace")
        self.assertEqual((att.source, att.model, att.effort),
                         ("codex_turn_context", "gpt-6.2-sol", "high"))
        # a body record carrying the same words is not a turn_context: an
        # unbound turn id finds no metadata and HOLDs
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_attestation_for_turn(sid, "other-turn", self.sessions,
                                          workspace="/seed/workspace")
        self.assertEqual(ctx.exception.code, "native_attestation_missing")

    def test_session_binding_is_proven_from_session_meta_not_filename(self):
        sid, tid = str(uuid.uuid4()), "pilot-turn-3"
        other = str(uuid.uuid4())
        f = fx.seed_codex_rollout(self.sessions, sid, tid)
        text = f.read_text(encoding="utf-8").replace(f'"id": "{sid}"', f'"id": "{other}"')
        f.write_text(text, encoding="utf-8")
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_attestation_for_turn(sid, tid, self.sessions,
                                          workspace="/seed/workspace")
        self.assertEqual(ctx.exception.code, "native_session_mismatch")

    def test_workspace_binding_is_exact(self):
        sid, tid = str(uuid.uuid4()), "pilot-turn-4"
        fx.seed_codex_rollout(self.sessions, sid, tid)
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_attestation_for_turn(sid, tid, self.sessions,
                                          workspace="/elsewhere/repo")
        self.assertEqual(ctx.exception.code, "native_workspace_mismatch")
        br.codex_attestation_for_turn(sid, tid, self.sessions,
                                      workspace="/seed/workspace")

    def test_turn_binding_is_exact(self):
        sid = str(uuid.uuid4())
        good, wrong = "pilot-turn-5", "pilot-turn-6"
        extra = (json.dumps({"type": "turn_context", "payload": {
                    "model": "gpt-6.2-sol", "effort": "medium",
                    "turn_id": wrong}}),)
        fx.seed_codex_rollout(self.sessions, sid, good, extra_lines=extra)
        sel = self.sol_selection()
        att = br.parse_native_attestation(br.codex_turn_context_from_rollout(
            br.codex_rollout_for_session(sid, self.sessions,
                                         workspace="/seed/workspace"), good))
        self.assertIs(br.verify_native_binding(att, sel), sel)
        # an exact turn id from the SAME rollout with a different effort is a
        # mismatch, never silently accepted
        att_bad = br.parse_native_attestation(br.codex_turn_context_from_rollout(
            br.codex_rollout_for_session(sid, self.sessions,
                                         workspace="/seed/workspace"), wrong))
        with self.assertRaises(br.BrainHold) as ctx:
            br.verify_native_binding(att_bad, sel)
        self.assertEqual(ctx.exception.code, "native_effort_mismatch")
        # a turn that never happened attests nothing
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_turn_context_from_rollout(
                br.codex_rollout_for_session(sid, self.sessions,
                                             workspace="/seed/workspace"),
                "pilot-turn-9")
        self.assertEqual(ctx.exception.code, "native_attestation_missing")

    def test_repeated_identical_records_attest_once_conflicting_hold(self):
        sid, tid = str(uuid.uuid4()), "pilot-turn-7"
        again = (json.dumps({"type": "turn_context", "payload": {
                     "model": "gpt-6.2-sol", "effort": "high",
                     "turn_id": tid}}),)
        fx.seed_codex_rollout(self.sessions, sid, tid, extra_lines=again)
        att = br.codex_attestation_for_turn(sid, tid, self.sessions,
                                            workspace="/seed/workspace")
        self.assertEqual(att.effort, "high")
        clash = (json.dumps({"type": "turn_context", "payload": {
                     "model": "gpt-6.2-sol", "effort": "xhigh",
                     "turn_id": tid}}),)
        f = fx.seed_codex_rollout(self.sessions, str(uuid.uuid4()), tid,
                                  extra_lines=clash)
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_turn_context_from_rollout(f.read_text(encoding="utf-8"), tid)
        self.assertEqual(ctx.exception.code, "native_attestation_conflict")

    def test_partial_or_corrupt_surface_holds(self):
        tid = "pilot-turn-8"
        # a turn_context without text model/effort/turn_id is a different
        # surface generation: HOLD the whole read, never guess
        bad = json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}})
        f_bad = fx.seed_codex_rollout(self.sessions, str(uuid.uuid4()), tid,
                                      extra_lines=(bad,))
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_turn_context_from_rollout(f_bad.read_text(encoding="utf-8"), tid)
        self.assertEqual(ctx.exception.code, "untrusted_native_attestation")
        # an unparseable line anywhere on the rollout HOLDs the turn read
        f2 = fx.seed_codex_rollout(self.sessions, str(uuid.uuid4()), tid)
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_turn_context_from_rollout(
                f2.read_text(encoding="utf-8") + "{truncated\n", tid)
        self.assertEqual(ctx.exception.code, "untrusted_native_attestation")
        # an unparseable session_meta line HOLDs the session lookup
        sid3 = str(uuid.uuid4())
        f3 = fx.seed_codex_rollout(self.sessions, sid3, tid)
        f3.write_text("{corrupt\n" + f3.read_text(encoding="utf-8"), encoding="utf-8")
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_rollout_for_session(sid3, self.sessions,
                                         workspace="/seed/workspace")
        self.assertEqual(ctx.exception.code, "untrusted_native_attestation")
        # an empty rollout attests nothing
        sid4 = str(uuid.uuid4())
        empty = self.sessions / "empty" / f"rollout-x-{sid4}.jsonl"
        empty.parent.mkdir(parents=True)
        empty.write_text("\n\n", encoding="utf-8")
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_rollout_for_session(sid4, self.sessions,
                                         workspace="/seed/workspace")
        self.assertEqual(ctx.exception.code, "native_attestation_missing")
        # a first record that is not session_meta is an untrusted surface
        sid5 = str(uuid.uuid4())
        notmeta = self.sessions / "nometa" / f"rollout-y-{sid5}.jsonl"
        notmeta.parent.mkdir(parents=True)
        notmeta.write_text(json.dumps({"type": "response_item"}) + "\n", encoding="utf-8")
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_rollout_for_session(sid5, self.sessions,
                                         workspace="/seed/workspace")
        self.assertEqual(ctx.exception.code, "untrusted_native_attestation")

    def test_lookup_is_unique_and_uuid_gated(self):
        sid, tid = str(uuid.uuid4()), "pilot-turn-10"
        self.assertEqual(br.PROVEN_NATIVE_SOURCES &
                         frozenset({"codex_turn_context"}), frozenset(),
                         "the reader must not widen the proven set")
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_rollout_for_session(sid, self.sessions,
                                         workspace="/seed/workspace")
        self.assertEqual(ctx.exception.code, "native_attestation_missing")
        # non-UUID session ids are refused before any filesystem read
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_rollout_for_session("*", self.sessions,
                                         workspace="/seed/workspace")
        self.assertEqual(ctx.exception.code, "untrusted_native_attestation")
        fx.seed_codex_rollout(self.sessions, sid, tid)
        br.codex_rollout_for_session(sid, self.sessions,
                                     workspace="/seed/workspace")
        fx.seed_codex_rollout(self.sessions / "dup", sid, tid)
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_rollout_for_session(sid, self.sessions,
                                         workspace="/seed/workspace")
        self.assertEqual(ctx.exception.code, "native_attestation_missing")
        # explicit-path mode bypasses the name walk but still binds on content
        only = next(self.sessions.rglob(f"*{sid}.jsonl"))
        br.codex_rollout_for_session(sid, self.sessions,
                                     workspace="/seed/workspace",
                                     rollout_path=only)


class WorkspaceBindingRequired(unittest.TestCase):
    """R3-1: workspace is a REQUIRED keyword — an attestation binds
    session+turn+workspace unconditionally; None/empty is refused as an
    untrusted binding, never silently bound on session+turn alone."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sessions = Path(self.tmp.name) / "sessions"

    def tearDown(self):
        self.tmp.cleanup()

    def test_workspace_omitted_is_a_required_keyword_error(self):
        sid, tid = str(uuid.uuid4()), "r31-turn-1"
        fx.seed_codex_rollout(self.sessions, sid, tid)
        with self.assertRaises(TypeError):
            br.codex_attestation_for_turn(sid, tid, self.sessions)
        with self.assertRaises(TypeError):
            br.codex_rollout_for_session(sid, self.sessions)

    def test_workspace_none_or_empty_holds_untrusted(self):
        sid, tid = str(uuid.uuid4()), "r31-turn-2"
        fx.seed_codex_rollout(self.sessions, sid, tid)
        for bad in (None, "", "   "):
            for fn in (
                    lambda w=bad: br.codex_attestation_for_turn(
                        sid, tid, self.sessions, workspace=w),
                    lambda w=bad: br.codex_rollout_for_session(
                        sid, self.sessions, workspace=w)):
                with self.assertRaises(br.BrainHold) as ctx:
                    fn()
                self.assertEqual(ctx.exception.code, "untrusted_native_attestation")
        # rollout_path mode binds the same way: the workspace is still required
        f = fx.seed_codex_rollout(self.sessions, str(uuid.uuid4()), tid)
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_attestation_for_turn(sid, tid, "/nonexistent",
                                          workspace=None, rollout_path=f)
        self.assertEqual(ctx.exception.code, "untrusted_native_attestation")


class EverySessionMetaMustAgree(unittest.TestCase):
    """R3-2: ANY session_meta record whose payload id/cwd differs from the
    bound session/workspace HOLDs — a fork/resume surface never merges into
    one attestation."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sessions = Path(self.tmp.name) / "sessions"

    def tearDown(self):
        self.tmp.cleanup()

    def test_later_session_meta_for_another_session_holds(self):
        sid, tid = str(uuid.uuid4()), "r32-turn-1"
        other = str(uuid.uuid4())
        fx.seed_codex_rollout(self.sessions, sid, tid, extra_lines=(
            json.dumps({"type": "session_meta",
                        "payload": {"id": other, "cwd": "/seed/workspace"}}),))
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_attestation_for_turn(sid, tid, self.sessions,
                                          workspace="/seed/workspace")
        self.assertEqual(ctx.exception.code, "native_session_mismatch")

    def test_later_session_meta_with_other_cwd_holds(self):
        sid, tid = str(uuid.uuid4()), "r32-turn-2"
        fx.seed_codex_rollout(self.sessions, sid, tid, extra_lines=(
            json.dumps({"type": "session_meta",
                        "payload": {"id": sid, "cwd": "/elsewhere"}}),))
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_attestation_for_turn(sid, tid, self.sessions,
                                          workspace="/seed/workspace")
        self.assertEqual(ctx.exception.code, "native_session_mismatch")

    def test_later_session_meta_without_payload_fields_holds(self):
        sid, tid = str(uuid.uuid4()), "r32-turn-3"
        fx.seed_codex_rollout(self.sessions, sid, tid, extra_lines=(
            json.dumps({"type": "session_meta", "payload": {}}),))
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_attestation_for_turn(sid, tid, self.sessions,
                                          workspace="/seed/workspace")
        self.assertEqual(ctx.exception.code, "native_session_mismatch")

    def test_identical_second_session_meta_still_binds(self):
        sid, tid = str(uuid.uuid4()), "r32-turn-4"
        fx.seed_codex_rollout(self.sessions, sid, tid, extra_lines=(
            json.dumps({"type": "session_meta",
                        "payload": {"id": sid, "cwd": "/seed/workspace"}}),))
        att = br.codex_attestation_for_turn(sid, tid, self.sessions,
                                            workspace="/seed/workspace")
        self.assertEqual((att.model, att.effort), ("gpt-6.2-sol", "high"))

    def test_mismatch_surfaces_through_path_mode_too(self):
        sid, tid = str(uuid.uuid4()), "r32-turn-5"
        other = str(uuid.uuid4())
        f = fx.seed_codex_rollout(self.sessions, sid, tid, extra_lines=(
            json.dumps({"type": "session_meta",
                        "payload": {"id": other, "cwd": "/elsewhere"}}),))
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_attestation_for_turn(sid, tid, "/nonexistent",
                                          workspace="/seed/workspace",
                                          rollout_path=f)
        self.assertEqual(ctx.exception.code, "native_session_mismatch")



class CodexExecRollout(unittest.TestCase):
    """The headless ``codex exec`` reader the managed Codex adapter uses: the
    rollout is found by the dispatch's own working directory (exec takes no
    session id), its single turn attests, and the direct path stays unproven."""

    WS = "/seed/review-0001"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sessions = Path(self.tmp.name) / "sessions"

    def tearDown(self):
        self.tmp.cleanup()

    def test_rollout_found_by_workspace_attests_its_single_turn(self):
        sid = "019a3c5e-7b21-7d4f-9a86-2e41c0b7f3d9"   # exec ids are UUIDv7
        fx.seed_codex_rollout(self.sessions, str(uuid.uuid4()), "t-other",
                              workspace="/seed/review-0002")
        fx.seed_codex_rollout(self.sessions, sid, "t-1", workspace=self.WS)
        got, att = br.codex_attestation_for_exec(self.sessions, self.WS)
        self.assertEqual(got, sid)
        self.assertEqual((att.source, att.model, att.effort),
                         ("codex_turn_context", "gpt-6.2-sol", "high"))

    def test_zero_or_two_rollouts_for_one_workspace_hold(self):
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_attestation_for_exec(self.sessions, self.WS)
        self.assertEqual(ctx.exception.code, "native_attestation_missing")
        fx.seed_codex_rollout(self.sessions, str(uuid.uuid4()), "t-1", workspace=self.WS)
        fx.seed_codex_rollout(self.sessions, str(uuid.uuid4()), "t-2", workspace=self.WS)
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_attestation_for_exec(self.sessions, self.WS)
        self.assertEqual(ctx.exception.code, "native_attestation_missing")

    def test_rollouts_older_than_the_dispatch_are_not_opened(self):
        import os
        f = fx.seed_codex_rollout(self.sessions, str(uuid.uuid4()), "t-1", workspace=self.WS)
        os.utime(f, ns=(10**18, 10**18))
        with self.assertRaises(br.BrainHold):
            br.codex_attestation_for_exec(self.sessions, self.WS, not_before_ns=2 * 10**18)
        self.assertEqual(
            br.codex_attestation_for_exec(self.sessions, self.WS,
                                          not_before_ns=10**18)[1].effort, "high")

    def test_a_second_turn_or_a_foreign_session_meta_holds(self):
        sid = str(uuid.uuid4())
        fx.seed_codex_rollout(self.sessions, sid, "t-1", workspace=self.WS, extra_lines=(
            json.dumps({"type": "turn_context",
                        "payload": {"model": "gpt-6.2-sol", "effort": "low",
                                    "turn_id": "t-2"}}),))
        with self.assertRaises(br.BrainHold) as ctx:
            br.codex_attestation_for_exec(self.sessions, self.WS)
        self.assertEqual(ctx.exception.code, "native_attestation_conflict")
        ws2 = "/seed/review-0003"
        fx.seed_codex_rollout(self.sessions, str(uuid.uuid4()), "t-1", workspace=ws2,
                              extra_lines=(json.dumps({"type": "session_meta", "payload": {
                                  "id": str(uuid.uuid4()), "cwd": ws2}}),))
        with self.assertRaises(br.BrainHold):
            br.codex_attestation_for_exec(self.sessions, ws2)

    def test_proven_sources_admit_codex_only_when_named(self):
        sel, _ = br.resolve_brain_route(load_candidate(), "reviewer",
                                        fresh_pair(opus_quota=0), now_epoch=NOW,
                                        proven_sources={"codex_turn_context"})
        self.assertEqual((sel["profile_ref"], sel["native_source"]),
                         (SOL, "codex_turn_context"))
        with self.assertRaises(br.BrainHold):
            br.resolve_brain_route(load_candidate(), "reviewer", fresh_pair(opus_quota=0),
                                   now_epoch=NOW)
        with self.assertRaises(br.BrainHold) as ctx:
            br.resolve_brain_route(load_candidate(), "reviewer", fresh_pair(),
                                   now_epoch=NOW, proven_sources={"invented_source"})
        self.assertEqual(ctx.exception.code, "untrusted_native_attestation")


if __name__ == "__main__":
    # load from this namespace explicitly: runpy-style invocation leaves
    # sys.modules['__main__'] pointing at the launcher, not at these tests
    cases = [v for v in list(globals().values())
             if isinstance(v, type) and issubclass(v, unittest.TestCase)]
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(c)
                               for c in cases)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
