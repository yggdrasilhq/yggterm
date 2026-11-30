"""Tests for brain_observations: the local-evidence observation producer.

Run:  python3 -I -c "import sys,runpy; sys.path.insert(0,'<tools/swarmharness>'); \
      runpy.run_path('<tools/swarmharness>/test_brain_observations.py', run_name='__main__')"

Offline and hermetic: a temporary projects directory, no network, no model,
no auth or credential read. Names are invented.
"""
import contextlib
import json
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import brain_observations as bo  # noqa: E402
import brain_route as br  # noqa: E402
import brain_route_fixture as fx  # noqa: E402

NOW = 1_800_000_000
OPUS = "opus-high-reviewer"
SOL = "sol-high"
HOST = "host-a"


@contextlib.contextmanager
def widen_proven(*sources):
    """Test-only: treat extra native sources as attestable, to exercise the
    pilot join. Production never widens this set (same helper as
    test_brain_route; duplicated here so suites stay runnable standalone)."""
    old = br.PROVEN_NATIVE_SOURCES
    br.PROVEN_NATIVE_SOURCES = frozenset(old | set(sources))
    try:
        yield
    finally:
        br.PROVEN_NATIVE_SOURCES = old


def api_request(model="claude-opus-5-5", effort="high"):
    return json.dumps({"type": "api-request", "params": {
        "model": model, "output_config": {"effort": effort}}})


def write_transcript(projects, lines, *, mtime=NOW - 60):
    d = projects / "p"
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{uuid.uuid4()}.jsonl"
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    import os
    os.utime(f, (mtime, mtime))
    return f


def quota(profile_ref):
    return {"quota_remaining": 50, "quota_reset_epoch_s": NOW + 3600,
            "rate_limited": False, "observed_at_epoch_s": NOW}


class Evidence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.projects = Path(self.tmp.name) / "projects"
        self.projects.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_fresh_api_request_on_model_and_effort_is_auth_evidence(self):
        write_transcript(self.projects, [json.dumps({"type": "user"}), api_request()])
        self.assertEqual(bo.claude_evidence(self.projects, "claude-opus-5-5", "high", NOW),
                         NOW - 60)

    def test_wrong_effort_or_model_is_not_evidence(self):
        write_transcript(self.projects, [api_request(effort="medium")])
        write_transcript(self.projects, [api_request(model="claude-haiku-5-5")])
        self.assertIsNone(bo.claude_evidence(self.projects, "claude-opus-5-5", "high", NOW))

    def test_prose_and_non_request_records_are_not_evidence(self):
        write_transcript(self.projects, [
            json.dumps({"type": "assistant", "params": {
                "model": "claude-opus-5-5", "output_config": {"effort": "high"}}}),
            "claude-opus-5-5 high, said in prose"])
        self.assertIsNone(bo.claude_evidence(self.projects, "claude-opus-5-5", "high", NOW))

    def test_evidence_expires_after_the_auth_window(self):
        write_transcript(self.projects, [api_request()], mtime=NOW - bo.AUTH_EVIDENCE_MAX_AGE_S - 5)
        self.assertIsNone(bo.claude_evidence(self.projects, "claude-opus-5-5", "high", NOW))
        write_transcript(self.projects, [api_request()], mtime=NOW - bo.AUTH_EVIDENCE_MAX_AGE_S + 5)
        self.assertIsNotNone(bo.claude_evidence(self.projects, "claude-opus-5-5", "high", NOW))

    def test_future_dated_transcript_is_not_evidence(self):
        write_transcript(self.projects, [api_request()], mtime=NOW + 3600)
        self.assertIsNone(bo.claude_evidence(self.projects, "claude-opus-5-5", "high", NOW))

    def test_read_is_bounded_to_the_transcript_tail(self):
        filler = json.dumps({"type": "user", "text": "x" * 1024})
        lines = [api_request()] + [filler] * (bo.TAIL_BYTES // 1000 + 64)
        write_transcript(self.projects, lines)
        self.assertIsNone(bo.claude_evidence(self.projects, "claude-opus-5-5", "high", NOW))

    def test_missing_projects_directory_is_no_evidence(self):
        self.assertIsNone(bo.claude_evidence(self.projects / "absent", "m", "high", NOW))


class Collect(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.projects = Path(self.tmp.name) / "projects"
        self.projects.mkdir()
        self.cfg = fx.fixture_config()

    def tearDown(self):
        self.tmp.cleanup()

    def test_no_quota_source_means_no_observation_so_the_route_holds(self):
        write_transcript(self.projects, [api_request()])
        self.assertEqual(bo.collect(self.cfg, role="reviewer", now_epoch=NOW, host_id=HOST,
                                    projects_dir=self.projects, quota_source=None), [])

    def test_claude_lane_is_valid_on_evidence_and_codex_lane_is_unknown(self):
        write_transcript(self.projects, [api_request()])
        out = {o["profile_ref"]: o for o in bo.collect(
            self.cfg, role="reviewer", now_epoch=NOW, host_id=HOST,
            projects_dir=self.projects, quota_source=quota)}
        self.assertEqual(out[OPUS]["auth_state"], "valid")
        self.assertEqual(out[OPUS]["account_id"], self.cfg["catalog"]["bindings"]["opus-reviewer"]["account"])
        self.assertEqual(out[SOL]["auth_state"], "unknown")  # codex: no proven local evidence

    def test_no_evidence_is_unknown_never_valid(self):
        out = {o["profile_ref"]: o for o in bo.collect(
            self.cfg, role="reviewer", now_epoch=NOW, host_id=HOST,
            projects_dir=self.projects, quota_source=quota)}
        self.assertEqual(out[OPUS]["auth_state"], "unknown")

    def test_observations_are_closed_schema_and_resolver_accepts_them(self):
        write_transcript(self.projects, [api_request()])
        obs = bo.collect(self.cfg, role="reviewer", now_epoch=NOW, host_id=HOST,
                         projects_dir=self.projects, quota_source=quota)
        for o in obs:
            self.assertEqual(set(o), {"profile_ref", "host_id", "account_id", "auth_state",
                                      "quota_remaining", "quota_reset_epoch_s", "rate_limited",
                                      "observed_at_epoch_s"})
        sel, _ = br.resolve_brain_route(self.cfg, "reviewer", obs, now_epoch=NOW)
        self.assertEqual(sel["profile_ref"], OPUS)

    def test_quota_missing_a_field_omits_the_lane(self):
        partial = lambda ref: {"quota_remaining": 3}  # noqa: E731
        self.assertEqual(bo.collect(self.cfg, role="reviewer", now_epoch=NOW, host_id=HOST,
                                    projects_dir=self.projects, quota_source=partial), [])

    def test_unknown_role_or_malformed_config_yields_nothing(self):
        self.assertEqual(bo.collect(self.cfg, role="author", now_epoch=NOW, host_id=HOST,
                                    projects_dir=self.projects, quota_source=quota), [])
        self.assertEqual(bo.collect("not-a-config", role="reviewer", now_epoch=NOW,
                                    host_id=HOST, projects_dir=self.projects,
                                    quota_source=quota), [])

    def test_producer_never_names_an_auth_or_credential_path(self):
        src = (HERE / "brain_observations.py").read_text(encoding="utf-8")
        for forbidden in (".yggterm/auth", "keyring", "auth.json", "subprocess",
                          "socket", "urllib", "http"):
            self.assertNotIn(forbidden, src, forbidden)


class QuotaFeedContract(unittest.TestCase):
    """The minimum already-qualified quota feed contract for a pilot, and the
    pilot join demonstrated on fixtures (native-evidence delta, 2026-11-19).

    The CONTRACT is the typed adapter seam this producer already exposes and
    the suites already qualify: quota_source(profile_ref) -> mapping with
    quota_remaining, quota_reset_epoch_s, rate_limited (+ optional
    observed_at_epoch_s) -> collect() emits the closed-schema observation ->
    the resolver freshness/exhaustion checks consume it. There is NO
    already-qualified PRODUCER for the codex lane: the dream quota calendars
    carry schedule gates only (no remaining capacity, no account/host
    binding), and the remaining-quota plane lives in the auth store, which
    this producer is forbidden to read. Production therefore passes no
    quota_source and every route HOLDs observation_missing — the intended
    fail-closed state."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.projects = Path(self.tmp.name) / "projects"
        self.projects.mkdir()
        self.sessions = Path(self.tmp.name) / "sessions"
        self.cfg = fx.fixture_config()

    def tearDown(self):
        self.tmp.cleanup()

    def pilot_quota_source(self, remaining=7, reset=None, rate=False, observed=None):
        """The adapter SHAPE a qualified producer must supply per lane. The
        values are synthetic; a real producer must be sanitized, local and
        bound to the lane's account and host, with real units, a real reset
        and a real observation time — none of which exists yet. Both lanes
        are supplied, because a lane without an observation is omitted and
        the whole route holds observation_missing."""
        def one():
            return {"quota_remaining": remaining,
                    "quota_reset_epoch_s": reset if reset is not None else NOW + 3600,
                    "rate_limited": rate,
                    "observed_at_epoch_s": observed if observed is not None else NOW}
        table = {SOL: one(), OPUS: one()}
        return lambda ref: table.get(ref)

    def test_quota_adapter_contract_produces_closed_observations(self):
        write_transcript(self.projects, [api_request()])
        obs = bo.collect(self.cfg, role="reviewer", now_epoch=NOW, host_id=HOST,
                         projects_dir=self.projects,
                         quota_source=self.pilot_quota_source())
        self.assertEqual({o["profile_ref"] for o in obs}, {SOL, OPUS})
        for o in obs:
            self.assertEqual(set(o), {"profile_ref", "host_id", "account_id",
                                      "auth_state", "quota_remaining",
                                      "quota_reset_epoch_s", "rate_limited",
                                      "observed_at_epoch_s"})
            self.assertEqual(o["host_id"], HOST)

    def test_stale_or_reset_binding_quotas_flow_through_to_the_resolver(self):
        # quota observed out of the resolver's window: with both lanes stale
        # the route holds observation_stale, naming the lanes
        with widen_proven("codex_turn_context"):
            obs = bo.collect(self.cfg, role="reviewer", now_epoch=NOW, host_id=HOST,
                             projects_dir=self.projects,
                             quota_source=self.pilot_quota_source(
                                 observed=NOW - br.MAX_OBSERVATION_AGE_S - 1,
                                 reset=NOW + 60))
            with self.assertRaises(br.BrainHold) as ctx:
                br.resolve_brain_route(self.cfg, "reviewer", obs, now_epoch=NOW)
        self.assertEqual(ctx.exception.code, "observation_stale")
        # an exhausted, rate-limited quota carries its reset into the
        # no-capacity hold (the fixture starves both lanes)
        with widen_proven("codex_turn_context"):
            obs = bo.collect(self.cfg, role="reviewer", now_epoch=NOW, host_id=HOST,
                             projects_dir=self.projects,
                             quota_source=self.pilot_quota_source(
                                 remaining=0, rate=True, reset=NOW + 120))
            with self.assertRaises(br.BrainHold) as ctx:
                br.resolve_brain_route(self.cfg, "reviewer", obs, now_epoch=NOW)
        self.assertEqual(ctx.exception.code, "no_eligible_capacity")
        self.assertEqual(ctx.exception.next_reset_epoch_s, NOW + 120)

    def test_pilot_join_quota_fixture_plus_codex_rollout_selects_and_attests(self):
        sid, tid = str(uuid.uuid4()), "pilot-turn-join"
        ws = str(Path(self.tmp.name) / "workspace")
        fx.seed_codex_rollout(self.sessions, sid, tid, workspace=ws)
        write_transcript(self.projects, [api_request()])
        # Production truth, unchanged by this delta: the producer has no codex
        # auth evidence, so the codex lane stays auth "unknown" and
        # ineligible — even with the proven set widened, the route selects
        # the attestable opus lane and names sol's reasons in skipped.
        obs = bo.collect(self.cfg, role="reviewer", now_epoch=NOW, host_id=HOST,
                         projects_dir=self.projects,
                         quota_source=self.pilot_quota_source())
        sol_obs = next(o for o in obs if o["profile_ref"] == SOL)
        self.assertEqual(sol_obs["auth_state"], "unknown")
        sel, _ = br.resolve_brain_route(self.cfg, "reviewer", obs, now_epoch=NOW)
        self.assertEqual(sel["profile_ref"], OPUS)
        self.assertTrue(any("auth_unknown" in r for r in sel["skipped"]))
        # Without widening, the pilot's owner-pair pin still holds
        # attestation-unproven (the unpinned route simply takes opus, above).
        with self.assertRaises(br.BrainHold) as ctx:
            br.resolve_brain_route(self.cfg, "reviewer", obs, now_epoch=NOW,
                                   pins={"model": "gpt-6.2-sol", "effort": "high"})
        self.assertEqual(ctx.exception.code, "attestation-unproven")
        # The sol-level join a qualified headless run must enable, exercised
        # at the resolver layer with the typed observation its qualified
        # producer would emit (fresh, account/host-bound, real units): the
        # rollout reader binds the launched session/turn/workspace and the
        # attestation admits the selection. widen is test-only; production
        # never widens PROVEN_NATIVE_SOURCES.
        typed = dict(sol_obs)
        typed["auth_state"] = "valid"
        with widen_proven("codex_turn_context"):
            sel_sol, _ = br.resolve_brain_route(
                self.cfg, "reviewer",
                [typed, next(o for o in obs if o["profile_ref"] == OPUS)],
                now_epoch=NOW)
            self.assertEqual(sel_sol["profile_ref"], SOL)
        att = br.codex_attestation_for_turn(sid, tid, self.sessions, workspace=ws)
        self.assertIs(br.verify_native_binding(att, sel_sol), sel_sol)


if __name__ == "__main__":
    cases = [v for v in list(globals().values())
             if isinstance(v, type) and issubclass(v, unittest.TestCase)]
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(c)
                               for c in cases)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
