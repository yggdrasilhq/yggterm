"""The Codex adapter of managed dispatch, through the INSTALLED tick.

The same invented deployment as ``test_composer_managed_assembly`` (remote lease
authority behind a fake ``ssh``, activated config on this machine's own host claim,
staged bootstrap), enrolled for the Codex route instead: the reviewer lane is a Codex
profile and the CLI is a fake ``codex`` that answers ``app-server`` JSON-RPC and runs
``exec`` by writing the rollout a real one writes. No real CLI, no network, no real
``~/.codex``: the Codex home is a private directory inside the evidence root.
"""

from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid

from . import brain_route_fixture as fx
from . import broker_worker_adapter as bwa
from . import composer_review as cr
from . import test_composer_managed_assembly as asm
from .auth_run_lease import LeaseState, LeaseStore
from .native_codex_producer import codex_account_fingerprint

EMAIL = "reviewer@example.invalid"
ACCOUNT, BINDING, PROFILE = "openai-account-a", "sol-editor", "sol-high"
MODEL, EFFORT = "gpt-6.2-sol", "high"

# The fake Codex CLI. `app-server` answers one JSON-RPC request per line (the bracket
# the producer sends); `exec` reads the brief from stdin, reads the staged snapshot
# from its working directory and writes the rollout a real `codex exec` writes:
# session_meta (id + cwd) first, then the turn_context of its single turn.
FAKE_CODEX = r'''#!{python} -I
import hashlib, json, os, sys, time, uuid
args = sys.argv[1:]
home = os.environ["CODEX_HOME"]
settings = json.load(open({settings!r}))
mode = settings.get("mode", "normal")
with open(settings["argv_log"], "a") as log:
    log.write(json.dumps({{"argv": args, "env": sorted(
        k for k in os.environ if k.startswith(("CODEX_", "OPENAI_", "CLAUDE_", "ANTHROPIC_")))}}) + "\n")
if args == ["app-server"]:
    account = {{"account": None, "requiresOpenaiAuth": True}} if mode == "logged_out" else {{
        "account": {{"type": "chatgpt", "email": {email!r}, "planType": "plus"}},
        "requiresOpenaiAuth": True}}
    now = int(time.time())
    for line in sys.stdin:
        req = json.loads(line)
        if "id" not in req:
            continue
        method = req["method"]
        if method == "initialize":
            result = {{"userAgent": "codex/0.0"}}
        elif method == "account/read":
            result = account
        elif method == "account/rateLimits/read":
            result = {{"rateLimits": {{
                "primary": {{"usedPercent": 10, "windowDurationMins": 300, "resetsAt": now + 3 * 3600}},
                "secondary": {{"usedPercent": 20, "windowDurationMins": 10080, "resetsAt": now + 3 * 86400}},
                "rateLimitReachedType": None}}, "ordinaryUsageAllowed": True}}
        else:
            result = None
        sys.stdout.write(json.dumps({{"id": req["id"], "result": result}}) + "\n")
        sys.stdout.flush()
    sys.exit(0)
if args[:1] == ["exec"] and args[-1] == "-":
    body = sys.stdin.read()
    assert body
    snapshot = open("outbox-snapshot.jsonl", "rb").read()
    assert hashlib.sha256(snapshot).hexdigest() == settings["snapshot_sha256"], "wrong snapshot"
    model = args[args.index("--model") + 1]
    effort = args[args.index("-c") + 1].split("=", 1)[1].strip('"')
    if mode == "wrong_model":              # the CLI ran something other than the argv asked
        model = "gpt-other"
    cwd = os.path.realpath(args[args.index("--cd") + 1])
    assert cwd == os.path.realpath(os.getcwd())
    sid = str(uuid.uuid4())
    day = time.strftime("%Y/%m/%d", time.gmtime())
    sessions = os.path.join(home, "sessions", day)
    os.makedirs(sessions, exist_ok=True)
    path = os.path.join(sessions, "rollout-%s-%s.jsonl" % (time.strftime("%Y-%m-%dT%H-%M-%S"), sid))
    with open(path, "w") as out:
        out.write(json.dumps({{"type": "session_meta", "payload": {{
            "id": sid, "cwd": cwd, "originator": "codex_exec", "source": "exec"}}}}) + "\n")
        out.write(json.dumps({{"type": "turn_context", "payload": {{
            "turn_id": "turn-1", "cwd": cwd, "model": model, "effort": effort}}}}) + "\n")
    if mode == "pause":                    # a slow but healthy review
        time.sleep(settings.get("pause_s", 6))
    print("VERDICT %s defer - more independent observations required" % settings["proposal"])
    print("BATCH %s reviewed=1 accepts=0 rebut=0 defers=1" % settings["batch"])
    sys.exit(0)
sys.exit(3)
'''


class _CodexBase(asm._AssemblyBase):
    """The invented deployment, enrolled for the Codex route."""

    binding_ref, profile_ref = BINDING, PROFILE

    def setUp(self) -> None:
        super().setUp()
        self.codex_dir = self.home / "codex-bin"
        self.codex_dir.mkdir(mode=0o700)
        self.codex = self.codex_dir / "codex"
        self.codex_settings = self.codex_dir / "settings.json"
        self.argv_log = self.base / "codex-argv.log"
        # the operator's sign-in and the CLI's rollouts live in the evidence root
        self.codex_home = self.dispatch_root / "codex-home"
        self.codex_home.mkdir(mode=0o700)
        (self.codex_home / "auth.json").write_text("{}")
        os.chmod(self.codex_home / "auth.json", 0o600)
        self.fingerprint = codex_account_fingerprint(EMAIL)

    def _write_claude(self, mode: str = "normal") -> None:   # the base's CLI writer
        rows, _faults = cr.load_outbox_bytes(cr.OUTBOX.read_bytes())
        batch, entries = cr.build_batch(rows)
        import hashlib
        self.codex_settings.write_text(json.dumps(
            {"batch": batch, "proposal": entries[0]["id"], "mode": mode,
             "argv_log": str(self.argv_log),
             "snapshot_sha256": hashlib.sha256("".join(
                 cr._canonical(e["row"]) + "\n" for e in entries).encode()).hexdigest()}))
        self.codex.write_text(FAKE_CODEX.format(
            python=sys.executable, settings=str(self.codex_settings), email=EMAIL))
        self.codex.chmod(0o700)

    def _assembly(self, **overrides) -> dict:
        data = super()._assembly()
        del data["claude_executable"], data["claude_config_dir"]
        data.update(codex_executable=str(self.codex), codex_home=str(self.codex_home),
                    account_fingerprints={ACCOUNT: self.fingerprint})
        data.update(overrides)
        return data

    def _enroll(self, assembly=None, **overrides) -> None:
        self._write_claude()
        data = dict(
            route_harness="codex", producer_code="codex_native",
            qualified_producers={"codex": "codex_native"},
            lease_authority_path=None, lease_authority_remote=self._remote(),
            authorizer_policy={"mode": "strict", "require_plan_binding": True,
                               "allowed_executables": [os.path.realpath(self.codex)]},
            dispatch_assembly=self._assembly() if assembly is None else assembly)
        data.update(overrides)
        self._write_enrollment(**data)

    def _config(self, mode: str = "normal") -> Path:
        staged = self._stage_generation()
        self._enroll()
        self._write_claude(mode)
        return self._write_config(staged)

    @staticmethod
    def _emitted(stdout: str) -> list[dict]:
        return [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]

    def _rollouts(self) -> list[Path]:
        return sorted((self.codex_home / "sessions").rglob("rollout-*.jsonl"))

    def _ops(self) -> list[Path]:
        root = self.dispatch_root / "ops"
        return sorted(p for p in root.iterdir() if (p / "journal.jsonl").exists()) if root.exists() else []


class CodexProductionTickTests(_CodexBase):
    def test_a_codex_enrollment_reaches_launch_and_a_verified_receipt(self) -> None:
        cfg = self._config()
        proc = self._run_real_tick(cfg)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self._emitted(proc.stdout)[-1]["review"], "advisory-ok", proc.stdout)
        # activation: the bracket ran against the pinned home; the launch is exact
        calls = [json.loads(line) for line in self.argv_log.read_text().splitlines()]
        brackets = [c for c in calls if c["argv"] == ["app-server"]]
        launches = [c for c in calls if c["argv"][:1] == ["exec"]]
        self.assertGreaterEqual(len(brackets), 2)          # planning + activation
        self.assertEqual(len(launches), 1)
        argv = launches[0]["argv"]
        workspace = argv[argv.index("--cd") + 1]
        self.assertEqual(argv, ["exec", "--model", MODEL, "-c",
                                f'model_reasoning_effort="{EFFORT}"', "--sandbox", "read-only",
                                "--skip-git-repo-check", "--ignore-user-config", "--color",
                                "never", "--cd", workspace, "-"])
        self.assertTrue(Path(workspace).is_relative_to(os.path.realpath(self.dispatch_root)))
        # the launch carried the observed credential context and nothing else
        self.assertEqual(launches[0]["env"], ["CODEX_HOME"])
        # the dispatcher journaled the child; the authority's row is RELEASED with the
        # derived terminal reference
        (op,) = self._ops()
        journal = bwa.Journal(op / "journal.jsonl")
        journal.read()
        for event in ("opened", "child_started", "child_exited", "outcome"):
            self.assertIsNotNone(journal.last(event), event)
        evidence = json.loads((op / cr._TERMINAL_EVIDENCE).read_text())
        self.assertEqual(evidence["exit_code"], 0)
        row = LeaseStore(self.store_path).get_lease(evidence["attempt_id"])
        self.assertEqual(row.state, LeaseState.RELEASED)
        self.assertEqual(row.terminal_ref, asm._digest(evidence))
        # the native session is the one the rollout names, and stays private
        (rollout,) = self._rollouts()
        meta = json.loads(rollout.read_text().splitlines()[0])["payload"]
        self.assertEqual(evidence["session"], meta["id"])
        self.assertEqual(meta["cwd"], workspace)
        self.assertNotIn(meta["id"], proc.stdout + proc.stderr)
        # a second tick replays the durable marker: no second launch
        again = self._run_real_tick(cfg)
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(len(self._ops()), 1)

    def test_a_rollout_naming_another_model_is_refused(self) -> None:
        proc = self._run_real_tick(self._config("wrong_model"))
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotEqual(self._emitted(proc.stdout)[-1].get("review"), "advisory-ok")
        self.assertEqual(len(self._ops()), 1)              # launched once, never again

    def test_a_signed_out_home_holds_before_any_launch(self) -> None:
        proc = self._run_real_tick(self._config("logged_out"))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertFalse(any(json.loads(line)["argv"][:1] == ["exec"]
                             for line in self.argv_log.read_text().splitlines()))
        self.assertEqual(self._ops(), [])


class CodexEnrollmentTests(_CodexBase):
    """The Codex enrollment is built from its own schema, with the same named holds."""

    def test_the_valid_codex_enrollment_builds_one_dispatch(self) -> None:
        self._enroll()
        built = self._build()
        self.assertNotIsInstance(built, asm.cme.UnavailableManagedRunner, built)
        self.assertIsInstance(built.runner.prepare, asm.cma.CodexPreparation)
        self.assertEqual(built.quota_source_factory.__self__.attested_native_source,
                         "codex_turn_context")
        self.assertEqual(built.receipt_authority.codex_sessions_dir,
                         self.codex_home / "sessions")

    def test_each_invalid_codex_input_has_its_named_hold(self) -> None:
        elsewhere = self.home / "codex-elsewhere"
        elsewhere.mkdir(mode=0o700)
        claude_shaped = dict(self._assembly(), claude_executable=str(self.codex),
                             claude_config_dir=str(self.codex_home))
        del claude_shaped["codex_executable"], claude_shaped["codex_home"]
        cases = {
            "claude_keys": (claude_shaped, "managed_not_enrolled", "dispatch_assembly_schema"),
            "home_absent": (self._assembly(codex_home=str(self.dispatch_root / "absent")),
                            "managed_not_enrolled", "assembly_codex_home_absent"),
            "home_outside": (self._assembly(codex_home=str(elsewhere)), "managed_not_enrolled",
                             "dispatch_assembly_config_outside_evidence"),
            "home_is_state": (self._assembly(codex_home=str(self.state_root)),
                              "managed_not_enrolled", "dispatch_assembly_roots_overlap"),
        }
        for name, (assembly, code, reason) in cases.items():
            with self.subTest(name):
                self._enroll(assembly=assembly)
                self.assertHeld(self._build(), code, reason)
                self.assertIn(reason, cr._FIXED_HOLD_REASONS)


class CodexRecoveryTests(_CodexBase):
    """Exactly-once across a controller crash, as for the Claude route: the next tick
    never launches a second review, and an attempt whose exit was never observed is
    preserved for reconciliation rather than guessed."""

    def test_a_killed_controller_is_preserved_and_never_relaunched(self) -> None:
        cfg = self._config("pause")
        proc = subprocess.Popen(
            [sys.executable, "-I", "-B", str(self.bootstrap), "--config", str(cfg)],
            env={"HOME": str(self.home), "COMPOSER_STATE": str(self.composer_state),
                 "PATH": f"{self.bindir}:{os.environ.get('PATH', '')}"},
            cwd=str(self.base), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            pid = None
            deadline = time.time() + 90
            while pid is None and time.time() < deadline:
                for journal in (self.dispatch_root / "ops").glob("*/journal.jsonl"):
                    for line in journal.read_text().splitlines():
                        row = (json.loads(line).get("row") or {}) if line.strip() else {}
                        if row.get("event") == "child_started":
                            pid = row["child"]["pid"]
                time.sleep(0.2)
            self.assertIsNotNone(pid, "the child never started")
            proc.kill()                                     # the controller dies mid-review
            proc.communicate(timeout=60)
        finally:
            if proc.poll() is None:
                proc.kill()
        deadline = time.time() + 60                         # the orphaned review finishes
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
                time.sleep(0.2)
            except ProcessLookupError:
                break
        # the binding written before the launch names where, and from when, the
        # rollout of this attempt is found
        rows, _faults = cr.load_outbox_bytes(cr.OUTBOX.read_bytes())
        binding = json.loads(cr._batch_file(
            self.dispatch_root, "binding", cr.build_batch(rows)[0]).read_text())
        self.assertEqual(binding["provider"], "openai")
        (rollout,) = self._rollouts()
        self.assertEqual(json.loads(rollout.read_text().splitlines()[0])["payload"]["cwd"],
                         binding["workspace"])
        self.assertLessEqual(binding["bound_at_ns"], rollout.stat().st_mtime_ns)
        for _ in range(2):                                  # settled once, idempotently
            tick = self._run_real_tick(cfg)
            out = tick.stdout + tick.stderr
            self.assertEqual(tick.returncode, 2, out)
            self.assertEqual(self._emitted(tick.stdout)[-1]["status"],
                             "hold:managed-reconciliation", out)
            self.assertEqual(len(self._ops()), 1, out)      # one launch, ever
            self.assertEqual(len(self._rollouts()), 1, out)
        lease = LeaseStore(self.store_path).get_lease(binding["attempt_id"])
        self.assertEqual(lease.state, LeaseState.STARTING)  # never released on a guess


class CodexRecoveryReadbackTests(unittest.TestCase):
    """The recovery read-back of a Codex attempt (used when the exit was journaled
    but the outcome was not): it re-reads the attestation from the rollout the
    binding locates, and tells an unavailable read from an absent rollout."""

    WS = "/example/evidence/reviews/review-0001"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "evidence"
        self.root.mkdir(mode=0o700)
        (self.root / "broker").mkdir(mode=0o700)
        self.sessions = self.root / "codex-home" / "sessions"
        self.rollout = fx.seed_codex_rollout(self.sessions, str(uuid.uuid4()), "turn-1",
                                             workspace=self.WS)
        store = mock.Mock(get_lease=mock.Mock(return_value=None), authority_path=self.root / "l")
        authority = cr.ManagedReceiptAuthority(
            self.root, store, codex_sessions_dir=cr.enrolled_codex_sessions_dir(
                {"codex_home": str(self.root / "codex-home")}, self.root))
        self.f = {"binding": {"operation_id": "op-1", "provider": "openai",
                              "workspace": self.WS, "bound_at_ns": 1,
                              "broker_root": str(self.root / "broker")},
                  "authority": authority, "batch_dir": self.root / "batch",
                  "intent_sha256": "a" * 64, "op_dir": self.root / "ops" / "op-1"}

    def test_the_rollout_attests_the_recovered_attempt(self) -> None:
        got = cr._recovery_dispatcher(self.f).readback(b"VERDICT x\n")
        self.assertEqual(got, {"model": "gpt-6.2-sol", "provider": "openai", "effort": "high"})

    def test_a_transient_read_error_is_unavailable_not_a_decoder_failure(self) -> None:
        real = Path.read_bytes

        def read_bytes(path):
            if path == self.rollout:
                raise OSError(errno.EIO, "invented transient read error")
            return real(path)
        with mock.patch.object(Path, "read_bytes", read_bytes), \
                self.assertRaises(OSError) as caught:
            cr._recovery_dispatcher(self.f).readback(b"VERDICT x\n")
        self.assertTrue(bwa._evidence_unavailable(caught.exception))

    def test_absent_rollouts_and_unbound_attempts_are_decoder_failures(self) -> None:
        for binding in ({"workspace": None}, {"bound_at_ns": None},
                        {"workspace": "/example/elsewhere"}):
            f = dict(self.f, binding=dict(self.f["binding"], **binding))
            with self.subTest(binding=binding), self.assertRaises(ValueError):
                cr._recovery_dispatcher(f).readback(b"VERDICT x\n")
        self.rollout.unlink()
        with self.assertRaises(ValueError):
            cr._recovery_dispatcher(self.f).readback(b"VERDICT x\n")


def setUpModule():
    asm.setUpModule()


def tearDownModule():
    asm.tearDownModule()


if __name__ == "__main__":
    unittest.main()
