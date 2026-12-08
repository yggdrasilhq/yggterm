"""Production dispatch assembly (rounds D1, D1b): the installed tick builds its own dispatch.

Every identity here is invented. The real tick selects the route from an activated
config on this machine's own host claim, takes its quota from the native observation
path, and posts to an absent board; nothing in it is substituted. The only seam is a
fake ``ssh`` that reaches a local lease authority and a fake Claude CLI. The managed
tick, the enrollment factory, the assembly, the runner, the dispatcher, the job store
and the lease authority are all the real, staged code.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import time
import unittest
from unittest import mock

from . import broker_worker_adapter as bwa
from . import composer_managed_assembly as cma
from . import composer_managed_entry as cme
from . import composer_review as cr
from . import review_invocation as invocation
from . import swarmconfig as sc
from .auth_lease_authority import AuthorityConfig, RoutingTable, initialize_authority
from .auth_run_lease import LeaseState, LeaseStore
from .native_claude_producer import claude_account_fingerprint
from .test_auth_lease_authority import InProcessTransport
from .test_composer_managed_callsite import (
    REPO_ROOT, _CallsiteBase, _load_managed_tick_module)
from . import brain_route_fixture as fx

ORG_ID = "org-example-0001"
EMAIL = "reviewer@example.invalid"
ACCOUNT = "anthropic-account-a"
HOST = cr.host_id()           # the machine's own claim: route selection reads it unpatched
POOL, SLOT = "pool-m", "slot-m"
MODEL, EFFORT = "claude-opus-5-5", "high"
BINDING, PROFILE = "opus-reviewer", "opus-high-reviewer"

# The fake Claude CLI: `auth status`, `-p /usage` and a review run that writes the
# session transcript the native attestation is read back from.
FAKE_CLAUDE = r'''#!{python} -I
import datetime, hashlib, json, os, sys, time
args = sys.argv[1:]
cfg = os.environ["CLAUDE_CONFIG_DIR"]
settings = json.load(open({settings!r}))
mode = settings.get("mode", "normal")
def stamp(offset):
    d = datetime.datetime.fromtimestamp(time.time() + offset, datetime.timezone.utc)
    hour = d.hour % 12 or 12
    return "%s %d, %d:%02d%s (UTC)" % (d.strftime("%b"), d.day, hour, d.minute,
                                       "am" if d.hour < 12 else "pm")
if args == ["auth", "status"]:
    print(json.dumps({{
        "loggedIn": mode != "logged_out", "authMethod": "claude.ai", "apiProvider": "firstParty",
        "loginExpiresAt": settings["login_expires_at"],
        "email": {email!r}, "orgId": {org!r}, "orgName": "Example Org",
        "subscriptionType": "max", "planTier": "max", "configDirectory": cfg}}))
elif args[:3] == ["-p", "/usage", "--output-format"]:
    text = ("Current session: 10% used \u00b7 resets " + stamp(3 * 3600) + "\n"
            "Current week (all models): 20% used \u00b7 resets " + stamp(3 * 86400) + "\n")
    print(json.dumps({{"type": "result", "subtype": "success", "is_error": False,
                       "num_turns": 0, "total_cost_usd": 0, "result": text,
                       "session_id": "00000000-0000-4000-8000-000000000001"}}))
elif "--session-id" in args:
    body = sys.stdin.read()
    assert body
    # the reviewer reads the staged snapshot from its working directory; a missing
    # file raises here and the child fails
    snapshot = open("outbox-snapshot.jsonl", "rb").read()
    assert hashlib.sha256(snapshot).hexdigest() == settings["snapshot_sha256"], "wrong snapshot"
    open(settings["read_log"], "w").write(hashlib.sha256(snapshot).hexdigest())
    if mode == "hang":                   # a real child that stays alive until it is killed
        time.sleep(300)
    if mode == "pause":                  # a slow but healthy review (competing ticks)
        time.sleep(settings.get("pause_s", 8))
    sid = args[args.index("--session-id") + 1]
    model = args[args.index("--model") + 1]
    effort = args[args.index("--effort") + 1]
    proj = os.path.join(cfg, "projects", "example-project")
    os.makedirs(proj, exist_ok=True)
    with open(os.path.join(proj, sid + ".jsonl"), "w") as out:
        out.write(json.dumps({{"type": "api-request", "params": {{
            "model": model, "output_config": {{"effort": effort}}}}}}) + "\n")
    if mode in ("garbage", "garbage_lock"):      # a result the controller must refuse
        if mode == "garbage_lock":               # ... while the recovery records are unwritable
            os.chmod(settings["lock_dir"], 0o500)
        print("no verdict lines here")
        sys.exit(0)
    if mode == "remove":                 # the snapshot disappears under the reviewer
        os.unlink("outbox-snapshot.jsonl")
    if mode == "tamper":                 # ... or is replaced by another file
        os.unlink("outbox-snapshot.jsonl")
        open("outbox-snapshot.jsonl", "w").write("{{}}\n")
        os.chmod("outbox-snapshot.jsonl", 0o400)
    print("VERDICT %s defer - more independent observations required" % settings["proposal"])
    print("BATCH %s reviewed=1 accepts=0 rebut=0 defers=1" % settings["batch"])
else:
    sys.exit(3)
'''


class _AssemblyBase(_CallsiteBase):
    """A complete invented deployment: remote authority, claude CLI, policy, gate."""

    def setUp(self) -> None:
        super().setUp()
        # lease authority (what the fake ssh reaches)
        authority_dir = self.base / "authority"
        authority_dir.mkdir(mode=0o700)
        self.store_path = str(authority_dir / "leases.sqlite")
        LeaseStore(self.store_path).initialize(1, 0)
        os.chmod(self.store_path, 0o600)
        st = os.stat(self.store_path)
        self.identity = (st.st_dev, st.st_ino)
        self.routing_path = self.home / "lease-routing.json"
        routing = {"schema_version": 1, "controller_id": "ctl-m", "authorities": [{
            "authority_id": "auth-m", "host": "lease.example.test",
            "forced_command": "ygg-lease-authority", "db_identity": list(self.identity)}],
            "routes": [{"pool_id": POOL, "host_id": HOST, "slot_id": SLOT,
                        "authority_id": "auth-m"}]}
        self._write_private(self.routing_path, json.dumps(routing))
        self.server_config_path = self.home / "lease-server.json"
        self._write_private(self.server_config_path, json.dumps(
            RoutingTable.from_mapping(routing).authority_config(
                "auth-m", self.store_path, str(self.routing_path), bindings=(BINDING,))))
        self.server_config = AuthorityConfig("auth-m", self.store_path, "ctl-m",
                                             ((POOL, HOST, SLOT),), bindings=(BINDING,))
        initialize_authority(self.server_config)      # a new authority is initialized explicitly
        self.transport = InProcessTransport(self.server_config)
        # the fake ssh: runs the real server entry locally (no network)
        self.bindir = self.base / "bin"
        self.bindir.mkdir()
        self.ssh_log = self.base / "ssh-requests.log"
        ssh = self.bindir / "ssh"
        self.ssh_kill = self.base / "ssh-kill-after"
        self.ssh_drop = self.base / "ssh-drop-reply"
        ssh.write_text(
            f"#!{sys.executable}\nimport json, os, signal, subprocess, sys\n"
            f"os.chdir({str(REPO_ROOT)!r})\n"
            f"data = sys.stdin.buffer.read()\n"
            f"open({str(self.ssh_log)!r}, 'ab').write(data + b'\\n')\n"
            f"try:\n"
            f"    op = json.loads(data).get('op')\n"
            f"except Exception:\n"
            f"    op = None\n"
            f"out = subprocess.run([sys.executable, '-B', '-m', "
            f"'tools.swarmharness.auth_lease_authority', 'serve-one', '--config', "
            f"{str(self.server_config_path)!r}], input=data, capture_output=True)\n"
            # a LOST RESPONSE: the authority committed, the reply never arrives ("op:count")
            f"drop = {str(self.ssh_drop)!r}\n"
            f"if os.path.exists(drop):\n"
            f"    name, _, count = open(drop).read().strip().partition(':')\n"
            f"    if name == op and int(count or 1) > 0:\n"
            f"        left = int(count or 1) - 1\n"
            f"        if left: open(drop, 'w').write('%s:%d' % (name, left))\n"
            f"        else: os.unlink(drop)\n"
            f"        sys.exit(255)\n"
            f"sys.stdout.buffer.write(out.stdout)\nsys.stdout.flush()\n"
            # a crash of the CONTROLLER (our parent) right after the authority answered
            f"trigger = {str(self.ssh_kill)!r}\n"
            f"if os.path.exists(trigger) and open(trigger).read().strip() == op:\n"
            f"    os.unlink(trigger)\n"
            f"    os.kill(os.getppid(), signal.SIGKILL)\n"
            f"sys.exit(out.returncode)\n")
        ssh.chmod(0o700)
        # the claude CLI, its config directory and state
        self.claude_dir = self.home / "claude-bin"
        self.claude_dir.mkdir(mode=0o700)
        self.claude = self.claude_dir / "claude"
        self.claude_settings = self.claude_dir / "settings.json"
        # B5: the CLI's transcripts must live in the private evidence root
        self.claude_config = self.dispatch_root / "claude-config"
        self.claude_config.mkdir(mode=0o700)
        # the managed state (stdin artifact, job and broker stores) is a subtree of the
        # enrolled private evidence root too
        self.state_root = self.dispatch_root / "state"
        self.state_root.mkdir(mode=0o700)
        # ONE activated swarm config serves route selection (default state), the
        # editor policy of the dispatcher and the admission: the reviewer is a single
        # Claude lane on THIS machine's own host claim
        self.policy_state = self.home / ".yggterm" / "swarm"
        cfg = fx.fixture_config()
        cfg["fleet"] = dict(cfg["fleet"], authority_host=HOST, dispatch_host=HOST, hosts=[HOST])
        cfg["maintenance"]["supervisor"]["controller_host"] = HOST
        for account in cfg["catalog"]["accounts"].values():
            account["permitted_hosts"] = [HOST]
        reviewer = cfg["roles"]["reviewer"]
        reviewer.update(default_binding_ref=BINDING, binding_refs=[BINDING],
                        fallback_binding_refs=[])
        reviewer["routing"] = {"preferred_profile_ref": PROFILE, "fallback_profile_refs": [],
                               "max_concurrent_slots": 8, "parallel": {"strategy": "single"}}
        receipt = sc.accept(cfg, proposed_by="owner", state_dir=self.policy_state,
                            change_id=cfg["identity"]["change_id"])
        assert receipt["decision"] == "accepted", receipt
        self.gate = self.home / "memory-gate.py"
        self.gate.write_text(
            "import sys\nsys.stdout.write('{\"status\":\"ok\",\"harness\":\"example\","
            "\"namespace\":\"-example\",\"conflicts\":0,\"missing_objects\":0}')\n")
        self.gate.chmod(0o600)
        self.fingerprint = claude_account_fingerprint(ORG_ID, EMAIL)
        self.route = dict(self.selection, harness="claude", adapter_ref="consult-claude-v1",
                          model=MODEL, native_effort=EFFORT, reasoning=EFFORT,
                          native_source="claude_output_config", account_id=ACCOUNT,
                          binding_ref=BINDING, host_id=HOST)
        self._patch_review_env(harness="claude")

    # -- builders ------------------------------------------------------------

    def _write_claude(self, mode: str = "normal") -> None:
        rows, _faults = cr.load_outbox_bytes(cr.OUTBOX.read_bytes())
        batch, entries = cr.build_batch(rows)
        self.claude_settings.write_text(json.dumps(
            {"batch": batch, "proposal": entries[0]["id"], "mode": mode,
             "snapshot_sha256": hashlib.sha256("".join(
                 cr._canonical(e["row"]) + "\n" for e in entries).encode()).hexdigest(),
             "read_log": str(self.base / "snapshot-read.log"),
             "lock_dir": str(self.dispatch_root / "recovery"),
             # fixed at write time: the identity must be identical before and after /usage
             "login_expires_at": time.strftime("%Y-%m-%dT%H:%M:%S.000Z",
                                               time.gmtime(time.time() + 86400 * 30))}))
        self.claude.write_text(FAKE_CLAUDE.format(
            python=sys.executable, settings=str(self.claude_settings), email=EMAIL, org=ORG_ID))
        self.claude.chmod(0o700)

    def _assembly(self, **overrides) -> dict:
        data = {
            "claude_executable": str(self.claude),
            "claude_config_dir": str(self.claude_config),
            "account_fingerprints": {ACCOUNT: self.fingerprint},
            "state_root": str(self.state_root),
            "policy": {"state_dir": str(self.policy_state),
                       "live_yaml": str(self.home / "unused.yaml"), "host_ref": HOST},
            "gate": {"harness": "example", "namespace": "-example", "source": str(self.gate),
                     "source_sha256": hashlib.sha256(self.gate.read_bytes()).hexdigest()},
        }
        data.update(overrides)
        return data

    def _remote(self, **overrides) -> dict:
        spec = {"routing_path": str(self.routing_path), "pool_id": POOL, "host_id": HOST,
                "slot_id": SLOT}
        spec.update(overrides)
        return spec

    def _enroll(self, assembly=None, **overrides) -> None:
        self._write_claude()
        data = dict(
            route_harness="claude", producer_code="claude_native",
            qualified_producers={"claude": "claude_native"},
            lease_authority_path=None, lease_authority_remote=self._remote(),
            authorizer_policy={"mode": "strict", "require_plan_binding": True,
                               "allowed_executables": [os.path.realpath(self.claude)]},
            dispatch_assembly=self._assembly() if assembly is None else assembly)
        data.update(overrides)
        self._write_enrollment(**data)

    def _build(self, **kw):
        deps = cme.ManagedDependencies(lease_transport_factory=lambda _e: self.transport, **kw)
        return cme.build_managed_dispatch({"enrollment_path": str(self.enrollment_path)},
                                          dependencies=deps)

    def _run_real_tick(self, cfg: Path):
        """The installed bootstrap itself (isolated interpreter, verified generation);
        only PATH differs from a deployment: ``ssh`` is the local fake."""
        return self._run_tick(cfg, extra_env={
            "PATH": f"{self.bindir}:{os.environ.get('PATH', '')}"})

    def assertHeld(self, built, code: str, reason: str) -> None:
        self.assertIsInstance(built, cme.UnavailableManagedRunner, built)
        self.assertEqual((built.hold_code, built.reason), (code, reason))
        self.assertFalse(cr.managed_enrolled(), "a hold must not publish the enrollment marker")


class ProductionTickTests(_AssemblyBase):
    """(a) The installed tick, with NO injected dependency and NO substituted route
    selection, host claim or board post, dispatches to a verified receipt."""

    def _tick(self, mode: str = "normal"):
        staged = self._stage_generation()
        self._enroll()
        self._write_claude(mode)
        return staged, self._run_real_tick(self._write_config(staged))

    def _evidence(self) -> tuple[Path, dict]:
        ops = list((self.dispatch_root / "ops").iterdir())
        self.assertEqual(len(ops), 1)
        return ops[0], json.loads((ops[0] / cr._TERMINAL_EVIDENCE).read_text())

    def test_valid_remote_enrollment_reaches_launch_and_a_verified_receipt(self) -> None:
        staged, proc = self._tick()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("managed-tick-refused", proc.stderr)
        emitted = [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]
        self.assertEqual(emitted[-1]["review"], "advisory-ok", emitted)
        # the enrollment marker exists only because the whole assembly was built
        self.assertTrue((self.composer_state / cr.MANAGED_ENROLLED_MARKER_NAME).exists())
        marker = json.loads((self.composer_state / "dispatch.json").read_text())
        self.assertEqual(marker["status"], "advisory-ok")
        # launch: the child ran under the dispatcher (journal)
        op, evidence = self._evidence()
        journal = bwa.Journal(op / "journal.jsonl")
        journal.read()
        for event in ("opened", "child_started", "child_exited", "outcome"):
            self.assertIsNotNone(journal.last(event), event)
        # verified receipt: terminal evidence is durable and the authority's row is RELEASED
        self.assertEqual(evidence["exit_code"], 0)
        row = LeaseStore(self.store_path).get_lease(evidence["attempt_id"])
        self.assertEqual(row.state, LeaseState.RELEASED)
        self.assertEqual(row.terminal_ref, _digest(evidence))
        # the native identity came from the transcript the CLI wrote, inside the
        # private evidence root, and the raw session stays in private evidence only
        transcripts = list((self.claude_config / "projects").rglob("*.jsonl"))
        self.assertEqual(len(transcripts), 1)
        self.assertEqual(evidence["session"], transcripts[0].stem)
        self.assertNotIn(evidence["session"], proc.stdout + proc.stderr)
        # a second tick replays the durable marker: no second dispatch
        again = self._run_real_tick(self._write_config(staged))
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(len(list((self.dispatch_root / "ops").iterdir())), 1)

    def test_a_second_batch_dispatches_after_the_first(self) -> None:
        """A broker's invocation storage is single-use: every dispatch needs its own,
        or the second batch of any deployment would hold for reconciliation forever."""
        staged, proc = self._tick()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        other = dict(self.proposal, pattern_id="example-second-batch")
        cr.OUTBOX.write_bytes(json.dumps(other).encode() + b"\n")
        self._write_claude()
        again = self._run_real_tick(self._write_config(staged))
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(self._emitted(again)[-1]["review"], "advisory-ok")
        ops = list((self.dispatch_root / "ops").iterdir())
        self.assertEqual(len(ops), 2)
        for op in ops:
            evidence = json.loads((op / cr._TERMINAL_EVIDENCE).read_text())
            row = LeaseStore(self.store_path).get_lease(evidence["attempt_id"])
            self.assertEqual(row.state, LeaseState.RELEASED)

    @staticmethod
    def _emitted(proc) -> list[dict]:
        return [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]

    def test_the_reviewer_reads_the_exact_staged_snapshot(self) -> None:
        _staged, proc = self._tick()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        # the fake CLI opened outbox-snapshot.jsonl in its own working directory and
        # asserted its digest; the digest it read is the one the request is bound to
        _op, evidence = self._evidence()
        read = (self.base / "snapshot-read.log").read_text()
        self.assertEqual(read, evidence["snapshot_sha256"])
        # the reviewer's working directory was a private subtree of the evidence root,
        # and the proposal copy is gone once the terminal record is durable
        reviews = self.dispatch_root / "reviews"
        self.assertEqual(stat.S_IMODE(reviews.stat().st_mode), 0o700)
        self.assertEqual(list(reviews.iterdir()), [])

    def test_a_dispatch_writes_no_proposal_evidence_outside_the_private_evidence_root(self) -> None:
        """B5: the ONLY holders of proposal text are the enrolled private evidence root
        (reviewer snapshot, stdin artifact, job and broker stores, ops, config) and the
        composer's own batch tree (its private-evidence, written before any dispatch)."""
        marker = self.proposal["pattern_id"].encode()
        allowed = (self.dispatch_root, self.composer_state / "reviews")
        # the miners' outbox is the proposal outbox itself; NOTHING else outside the
        # private roots, with no exemption (cycle 25 item 8: the managed basis is held
        # in memory, the only durable copy is the private batch snapshot)
        sources = (cr.OUTBOX, self.composer_state / "outbox.jsonl")

        def holders() -> set[Path]:
            found = set()
            for root in (self.home, self.base):
                for path in root.rglob("*"):
                    if path.is_file() and not path.is_symlink():
                        try:
                            if marker in path.read_bytes():
                                found.add(path)
                        except OSError:
                            pass
            return found

        self._enroll()
        before = holders()
        for path in before:
            self.assertIn(path, sources, path)         # only the proposal outbox itself
        _staged, proc = self._tick()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        after = holders()
        for path in after - set(sources):
            self.assertTrue(any(root in path.parents for root in allowed), path)
        # the dispatch did put copies inside the evidence root (the test sees them) ...
        inside = [p for p in after if self.dispatch_root in p.parents]
        self.assertTrue(any("run-" in str(p) for p in inside), inside)
        # ... and nothing is left in the reviewers' area
        self.assertEqual([p for p in (self.dispatch_root / "reviews").rglob("*") if p.is_file()], [])

    def _assert_snapshot_refused(self, mode: str) -> None:
        _staged, proc = self._tick(mode)
        emitted = [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(emitted[-1]["review"], "hold", emitted)
        self.assertNotEqual(emitted[-1].get("review"), "advisory-ok")
        self.assertFalse((self.composer_state / "dispatch.json").exists())
        # the child ran and exited 0, but nothing was released: no terminal evidence
        op = list((self.dispatch_root / "ops").iterdir())[0]
        self.assertFalse((op / cr._TERMINAL_EVIDENCE).exists())

    def test_a_snapshot_that_disappears_under_the_reviewer_never_yields_advisory_ok(self) -> None:
        self._assert_snapshot_refused("remove")

    def test_a_snapshot_that_is_substituted_never_yields_advisory_ok(self) -> None:
        self._assert_snapshot_refused("tamper")

    def test_a_child_that_cannot_find_its_snapshot_fails(self) -> None:
        self._stage_generation()
        self._enroll()
        self._write_claude()
        proc = subprocess.run(
            [str(self.claude), "-p", "--session-id", "x", "--model", MODEL, "--effort", EFFORT],
            input="brief", cwd=str(self.base), capture_output=True, text=True,
            env={"CLAUDE_CONFIG_DIR": str(self.claude_config)})
        self.assertNotEqual(proc.returncode, 0)

    def test_the_authority_never_sees_the_native_session(self) -> None:
        """HM-1 (B5): only the digest and the bound identifiers cross to the authority."""
        _staged, proc = self._tick()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        _op, evidence = self._evidence()
        session = evidence["session"].encode()
        requests = self.ssh_log.read_bytes()
        self.assertIn(b"terminal_digest", requests)         # the release did carry evidence
        self.assertNotIn(session, requests)
        for field in ("stdout_sha256", "journal_digest", "request_sha256", "exit_code"):
            self.assertNotIn(field.encode(), requests)
        # the authority's own persistence (store, operation ledger, config) neither
        authority = Path(self.store_path).parent
        for path in authority.iterdir():
            self.assertNotIn(session, path.read_bytes(), path.name)
        ledger = sqlite3.connect(f"file:{self.store_path}.ops.sqlite3?mode=ro", uri=True)
        try:
            dump = "\n".join(str(row) for row in ledger.execute(
                "SELECT * FROM ops")).encode()
        finally:
            ledger.close()
        self.assertIn(b"terminal_digest", dump)
        self.assertNotIn(session, dump)

    def test_without_a_fresh_native_observation_route_selection_holds_by_name(self) -> None:
        _staged, proc = self._tick("logged_out")
        emitted = [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(emitted[-1]["status"], "hold:observation_missing", emitted)
        self.assertFalse((self.dispatch_root / "ops").exists() and
                         list((self.dispatch_root / "ops").iterdir()))
        self.assertFalse((self.composer_state / "dispatch.json").exists())

    def test_a1_direct_reviewer_refuses_and_runs_no_subprocess_once_enrolled(self) -> None:
        _staged, proc = self._tick()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(cr.managed_enrolled())          # reachable now: O1 is built
        (self.composer_state / "dispatch.json").unlink()
        with mock.patch("subprocess.run", side_effect=AssertionError("subprocess")), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("subprocess")):
            self.assertEqual(cr.main(), 2)
        self.assertEqual(cr._emit.call_args[0][0]["status"], "hold:managed-enrolled-legacy-refused")
        cr.resolve_transport.assert_not_called()
        self.assertFalse(cr.MARKER.exists())


class LocalFormRefusalTests(_AssemblyBase):
    """(c) O5: the installed path refuses the local lease authority enrollment form."""

    def test_local_form_in_the_enrollment_file_is_refused_with_a_named_hold(self) -> None:
        self._enroll(lease_authority_path=str(self.lease_path), lease_authority_remote=None)
        self.assertHeld(self._build(), "managed_not_enrolled", "lease_authority_local_refused")
        self.assertHeld(cme.build_managed_dispatch({"enrollment_path": str(self.enrollment_path)}),
                        "managed_not_enrolled", "lease_authority_local_refused")

    def test_local_form_through_the_installed_tick_holds_and_publishes_no_marker(self) -> None:
        staged = self._stage_generation()
        self._enroll(lease_authority_path=str(self.lease_path), lease_authority_remote=None)
        proc = self._run_real_tick(self._write_config(staged))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("lease_authority_local_refused", proc.stdout)
        self.assertFalse((self.composer_state / cr.MANAGED_ENROLLED_MARKER_NAME).exists())

    def test_only_the_explicit_test_seam_admits_the_local_form(self) -> None:
        self._enroll(lease_authority_path=str(self.lease_path), lease_authority_remote=None)
        seam = cme.ManagedDependencies(allow_local_lease_authority=True)
        held = cme.build_managed_dispatch({"enrollment_path": str(self.enrollment_path)},
                                          dependencies=seam)
        # past the local check, the production assembly itself needs the remote form
        self.assertHeld(held, "managed_dispatch_unavailable",
                        "dispatch_assembly_requires_remote_authority")


class MissingPieceTests(_AssemblyBase):
    """(b) Each missing or invalid piece yields its named hold and no marker."""

    def test_the_valid_deployment_builds_one_dispatch_and_publishes_the_marker(self) -> None:
        self._enroll()
        built = self._build()
        self.assertIsInstance(built, cme.ManagedDispatch)
        self.assertTrue(cr.managed_enrolled())
        self.assertIsInstance(built.runner.prepare, cma.ClaudePreparation)
        registration = built.runner.qualified_producers["claude"]
        self.assertTrue(registration.verify_live_objects())

    def test_without_the_assembly_object_nothing_is_opened(self) -> None:
        self._enroll(dispatch_assembly=None)
        self.assertHeld(self._build(), "managed_dispatch_unavailable",
                        "dispatch_assembly_unavailable")
        self.assertEqual(self.transport.requests, [])

    def test_each_invalid_assembly_input_has_its_named_hold(self) -> None:
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        in_ops = self.dispatch_root / "ops" / "claude-here"
        (self.dispatch_root / "ops").mkdir(mode=0o700)
        in_ops.mkdir(mode=0o700)
        nested = self.claude_config / "state-inside"
        nested.mkdir(mode=0o700)
        in_reviews = self.dispatch_root / "reviews" / "claude-here"
        (self.dispatch_root / "reviews").mkdir(mode=0o700)
        in_reviews.mkdir(mode=0o700)
        bad_gate = dict(self._assembly()["gate"], source_sha256="0" * 64)
        cases = {
            "schema": (dict(extra=1), "managed_not_enrolled", "dispatch_assembly_schema"),
            "fingerprint": (dict(account_fingerprints={ACCOUNT: "xyz"}),
                            "managed_not_enrolled", "dispatch_assembly_schema"),
            "state_root": (dict(state_root=str(self.home / "absent")), "managed_not_enrolled",
                           "assembly_state_root_absent"),
            "workspace_key_is_gone": (dict(workspace=str(self.home)), "managed_not_enrolled",
                                      "dispatch_assembly_schema"),
            "claude_config": (dict(claude_config_dir=str(self.dispatch_root / "absent")),
                              "managed_not_enrolled", "assembly_claude_config_dir_absent"),
            # B5: a config directory outside the private evidence root is a separate sink
            "config_outside": (dict(claude_config_dir=str(elsewhere)), "managed_not_enrolled",
                               "dispatch_assembly_config_outside_evidence"),
            "config_is_the_evidence_root": (dict(claude_config_dir=str(self.dispatch_root)),
                                            "managed_not_enrolled",
                                            "dispatch_assembly_config_outside_evidence"),
            "config_in_ops": (dict(claude_config_dir=str(in_ops)), "managed_not_enrolled",
                              "dispatch_assembly_config_outside_evidence"),
            "config_in_reviews": (dict(claude_config_dir=str(in_reviews)),
                                  "managed_not_enrolled",
                                  "dispatch_assembly_config_outside_evidence"),
            # B5: managed state outside the evidence root, or in its reserved subtrees
            "state_outside": (dict(state_root=str(elsewhere)), "managed_not_enrolled",
                              "dispatch_assembly_state_outside_evidence"),
            "state_is_the_evidence_root": (dict(state_root=str(self.dispatch_root)),
                                           "managed_not_enrolled",
                                           "dispatch_assembly_state_outside_evidence"),
            "state_in_ops": (dict(state_root=str(in_ops)), "managed_not_enrolled",
                             "dispatch_assembly_state_outside_evidence"),
            "state_in_reviews": (dict(state_root=str(in_reviews)), "managed_not_enrolled",
                                 "dispatch_assembly_state_outside_evidence"),
            "overlap": (dict(state_root=str(nested)), "managed_not_enrolled",
                        "dispatch_assembly_roots_overlap"),
            "unallowed": (dict(claude_executable=sys.executable), "managed_not_enrolled",
                          "dispatch_assembly_executable_unallowed"),
            "unresolved": (dict(claude_executable=str(self.home / "no-such-claude")),
                           "managed_not_enrolled", "dispatch_assembly_executable_unresolved"),
            "policy": (dict(policy=dict(self._assembly()["policy"], state_dir=str(elsewhere))),
                       "managed_dispatch_unavailable", "dispatch_assembly_policy_unavailable"),
            "gate": (dict(gate=bad_gate), "managed_dispatch_unavailable",
                     "dispatch_assembly_gate_unavailable"),
        }
        for name, (override, code, reason) in cases.items():
            with self.subTest(name):
                self._enroll(assembly=self._assembly(**override))
                self.assertHeld(self._build(), code, reason)

    def test_an_unreadable_acquisition_log_holds(self) -> None:
        log = self.state_root / cma.ACQUISITION_LOG_NAME
        log.write_text("")
        log.chmod(0o644)
        self._enroll()
        self.assertHeld(self._build(), "managed_dispatch_unavailable",
                        "dispatch_assembly_log_unavailable")

    def test_only_the_claude_route_is_assemblable(self) -> None:
        self._enroll(route_harness="codex", producer_code="codex_ro",
                     qualified_producers={"codex": "codex_ro"})
        self.assertHeld(self._build(), "managed_dispatch_unavailable",
                        "dispatch_assembly_producer_unsupported")

    def test_broker_and_dispatcher_failures_are_named(self) -> None:
        self._enroll()
        with mock.patch.object(cma.invocation, "Broker", side_effect=invocation.Hold("x")):
            self.assertHeld(self._build(), "managed_dispatch_unavailable",
                            "dispatch_assembly_broker_unavailable")
        with mock.patch.object(cma.bwa, "Dispatcher", side_effect=bwa.Hold("x")):
            self.assertHeld(self._build(), "managed_dispatch_unavailable",
                            "dispatch_assembly_dispatcher_unavailable")

    def test_a_half_injected_producer_pair_is_unbound(self) -> None:
        self._enroll()
        built = self._build(producer=object())
        self.assertIsInstance(built, cme.UnavailableManagedRunner)
        self.assertEqual((built.hold_code, built.reason),
                         ("activation_route_unqualified", "producer_registration_unbound"))
        self.assertFalse(cr.managed_enrolled())

    def test_an_unreachable_authority_holds_with_no_local_fallback(self) -> None:
        self._enroll()
        self.transport.drop_all = True
        self.assertHeld(self._build(), "managed_not_enrolled", "lease_authority_unavailable")

    def test_prepare_refuses_a_route_that_is_not_the_enrolled_one(self) -> None:
        self._enroll()
        built = self._build()
        prepare = built.runner.prepare
        base = cr.ManagedReviewRequest(
            "b-1", self.base / "b", "0" * 64, hashlib.sha256(b"s").hexdigest(), b"s", b"brief",
            json.dumps(self.route).encode())
        for field, value, reason in (
                ("host_id", "other-host", "dispatch_assembly_route_mismatch"),
                ("native_source", "codex_turn_context", "dispatch_assembly_route_mismatch"),
                ("account_id", "stranger", "dispatch_assembly_account_unenrolled")):
            with self.subTest(field):
                request = cr.ManagedReviewRequest(
                    base.batch, base.batch_dir, base.outbox_sha256, base.snapshot_sha256,
                    base.snapshot, base.brief, json.dumps(dict(self.route, **{field: value})).encode())
                with self.assertRaises(cr.ManagedHold) as raised:
                    prepare(request)
                self.assertEqual((raised.exception.code, raised.exception.detail["reason"]),
                                 ("managed_dispatch_unavailable", reason))
        bad_batch = cr.ManagedReviewRequest(
            "../escape", base.batch_dir, base.outbox_sha256, base.snapshot_sha256,
            base.snapshot, base.brief, base.route)
        with self.assertRaises(cr.ManagedHold) as raised:
            prepare(bad_batch)
        self.assertEqual(raised.exception.detail["reason"], "dispatch_assembly_batch_invalid")
        self.assertEqual(list(self.state_root.glob("run-*")), [])

    def test_the_quota_source_never_reports_an_expired_observation(self) -> None:
        """N1: freshness is judged at USE time, with a sample taken after acquisition."""
        self._enroll()
        prepare = self._build().runner.prepare
        cfg = json.loads(json.dumps({"catalog": {
            "execution_profiles": {PROFILE: {"binding_ref": BINDING,
                                             "reasoning_override": EFFORT}},
            "bindings": {BINDING: {"status": "admitted", "harness": "claude", "model": MODEL,
                                   "reasoning": EFFORT, "account": ACCOUNT}},
            "harnesses": {"claude": {"adapter_ref": "consult-claude-v1"}},
            "accounts": {ACCOUNT: {"permitted_hosts": [HOST]}}}}))
        base = 1_800_000_000
        observation = {"auth": "valid", "capacity": "available",
                       "observed_at": base, "valid_until": base + 300}
        source = prepare.quota_source_factory(cfg, HOST, base)

        class Clock:
            def __init__(self, now):
                self.now = now

            def time(self):
                return self.now

        for now, fresh in ((base + 10, True),        # used while valid
                           (base + 300, False),      # expired exactly at use time
                           (base + 4000, False),     # expired during a slow acquisition
                           (base - 5, False)):       # dated in the future
            with self.subTest(now=now), \
                    mock.patch.object(prepare, "_planning_observation",
                                      return_value=dict(observation)), \
                    mock.patch.object(cma, "time", Clock(now)):
                got = source(PROFILE)
                self.assertEqual(got is not None, fresh)
                if fresh:
                    self.assertEqual(got["auth_state"], "valid")
        # no observation at all is no observation
        with mock.patch.object(prepare, "_planning_observation", return_value=None):
            self.assertIsNone(source(PROFILE))

    def test_every_reason_the_assembly_can_emit_is_in_the_closed_set(self) -> None:
        sources = [Path(cma.__file__).read_text(), Path(cme.__file__).read_text()]
        literals = set()
        for source in sources:
            literals |= set(re.findall(r'AssemblyHold\("([a-z_]+)"\)', source))
            literals |= set(re.findall(r'_fail\("([a-z_]+)"\)', source))
            literals |= set(re.findall(r'_Untrusted\("([a-z_]+)"\)', source))
            literals |= set(re.findall(r'_hold\(\s*(?:"[a-z_]+"|HOLD_DISPATCH_UNAVAILABLE),'
                                       r'\s*"([a-z_]+)"', source))
        self.assertIn("dispatch_assembly_planning_held", literals)
        self.assertIn("lease_authority_local_refused", literals)
        for reason in literals:
            self.assertIn(reason, cr._FIXED_HOLD_REASONS, reason)
        suffixes = {name.split("assembly_state_root_", 1)[1] for name in cr._FIXED_HOLD_REASONS
                    if name.startswith("assembly_state_root_")}
        self.assertGreater(len(suffixes), 8)
        for prefix in ("assembly_state_root", "assembly_claude_config_dir"):
            for suffix in suffixes:
                self.assertIn(f"{prefix}_{suffix}", cr._FIXED_HOLD_REASONS)

    def test_the_assembly_module_is_in_the_staged_closed_set(self) -> None:
        from . import stage_managed_composer as smc

        self.assertIn("composer_managed_assembly.py", smc.CLOSED_MODULE_SET)
        self.assertEqual(_load_managed_tick_module().CLOSED_MODULE_SET, smc.CLOSED_MODULE_SET)


class ProductionTickRecoveryTests(_AssemblyBase):
    """D2: restart and recovery through the installed tick with NO injected dependencies."""

    def _setup_tick(self, mode: str = "normal"):
        staged = self._stage_generation()
        self._enroll()
        self._write_claude(mode)
        return self._write_config(staged)

    @staticmethod
    def _emitted(proc) -> list[dict]:
        return [json.loads(line) for line in proc.stdout.splitlines() if line.startswith("{")]

    @classmethod
    def _recovered(cls, proc) -> dict:
        found = [e for e in cls._emitted(proc) if e.get("review") == "recovered"]
        assert len(found) == 1, proc.stdout
        return found[0]

    def _batch_dir(self) -> Path:
        rows, _faults = cr.load_outbox_bytes(cr.OUTBOX.read_bytes())
        batch, _entries = cr.build_batch(rows)
        return self.composer_state / "reviews" / f"batch-{batch}"

    def _ledger_entries(self) -> list[dict]:
        # inside the enrolled private evidence root, with the bindings
        path = self.dispatch_root / cr._RECOVERY_DIR / cr._RECOVERY_LEDGER_NAME
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def test_intent_without_binding_is_cleared_with_no_effect(self) -> None:
        cfg = self._setup_tick()
        bdir = self._batch_dir()
        bdir.mkdir(parents=True, mode=0o700)
        digest = hashlib.sha256(b"example-intent").hexdigest()
        (bdir / cr._MANAGED_INTENT).write_text(json.dumps({"schema": 1, "request_sha256": digest, "intent_id": "i1", "binding": True}) + "\n")
        proc = self._run_real_tick(cfg)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        # the stale intent was settled with no effect, then the tick did its own work
        self.assertEqual(self._recovered(proc)["outcome"], "intent_without_binding_cleared")
        self.assertEqual(self._emitted(proc)[-1]["review"], "advisory-ok")
        self.assertFalse((bdir / cr._MANAGED_INTENT).exists())
        self.assertEqual(len(list((self.dispatch_root / "ops").iterdir())), 1)   # only that one
        entries = self._ledger_entries()
        self.assertEqual(entries[0]["outcome"], "intent_without_binding_cleared")

    def test_prepare_time_hold_clears_intent_and_next_tick_proceeds(self) -> None:
        cfg = self._setup_tick("logged_out")
        proc = self._run_real_tick(cfg)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        bdir = self._batch_dir()
        self.assertFalse((bdir / cr._MANAGED_INTENT).exists())
        self._write_claude("normal")
        proc2 = self._run_real_tick(cfg)
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        emitted = [json.loads(line) for line in proc2.stdout.splitlines() if line.startswith("{")]
        self.assertEqual(emitted[-1]["review"], "advisory-ok", emitted)

    def test_crash_after_binding_before_launch_recovers_with_no_effect(self) -> None:
        cfg = self._setup_tick()
        bdir = self._batch_dir()
        bdir.mkdir(parents=True, mode=0o700)
        digest = hashlib.sha256(b"prelaunch-intent").hexdigest()
        (bdir / cr._MANAGED_INTENT).write_text(json.dumps({"schema": 1, "request_sha256": digest, "intent_id": "i1", "binding": True}) + "\n")
        from tools.swarmharness.test_id_fixtures import (
            fixture_attempt_id, fixture_job_id, mint_attempt_id, reserve_for_review)
        op_id = fixture_attempt_id("crash-op")
        att_id = mint_attempt_id(LeaseStore(self.store_path))
        job_id = fixture_job_id("crash-job")
        run_job = self.state_root / "run-deadbeef" / "job"
        run_job.mkdir(parents=True, mode=0o700)
        reserved = reserve_for_review(
            LeaseStore(self.store_path), att_id, review_job_id=job_id, binding_id=BINDING,
            host_id=HOST, provider="anthropic", pool_id=POOL, slot_id=SLOT,
            evidence_digest="a" * 64,
            policy_revision=1, stop_generation=0, valid_until=int(time.time()) + 600,
            producer_code="claude_native", producer_instance_id="e" * 64)
        self.assertTrue(reserved.ok, reserved.hold)
        cr.write_managed_binding(self.dispatch_root, bdir.name[len("batch-"):], {
            "schema": 1, "batch": bdir.name[len("batch-"):], "intent_sha256": digest, "intent_id": "i1",
            "operation_id": op_id, "job_id": job_id, "attempt_id": att_id,
            "lease_job_id": reserved.lease.job_id,
            "lease_binding_id": BINDING, "store_root": str(run_job),
            "dispatch_root": str(self.dispatch_root), "broker_root": "",
        })
        proc = self._run_real_tick(cfg)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self._recovered(proc)["outcome"], "no_effect_cleared")
        self.assertFalse((bdir / cr._MANAGED_INTENT).exists())
        self.assertFalse(cr._batch_file(self.dispatch_root, "binding", bdir.name[len("batch-"):]).exists())
        self.assertEqual(LeaseStore(self.store_path).get_lease(att_id).state, LeaseState.RELEASED)

    def test_crash_after_terminal_evidence_before_release_finishes_release(self) -> None:
        cfg = self._setup_tick()
        proc = self._run_real_tick(cfg)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        op_dir = list((self.dispatch_root / "ops").iterdir())[0]
        evidence = json.loads((op_dir / cr._TERMINAL_EVIDENCE).read_text())
        term_digest = _digest(evidence)
        # Simulate crash right after terminal evidence was published, before release & marker:
        with sqlite3.connect(self.store_path) as conn:
            conn.execute("UPDATE leases SET state = 'starting', terminal_ref = NULL WHERE attempt_id = ?",
                         (evidence["attempt_id"],))
            conn.commit()
        (self.composer_state / "dispatch.json").unlink()
        bdir = self._batch_dir()
        (bdir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": evidence["request_sha256"], "intent_id": "i1", "binding": True}) + "\n")
        cr.write_managed_binding(self.dispatch_root, bdir.name[len("batch-"):], {
            "schema": 1, "batch": bdir.name[len("batch-"):],
            "intent_sha256": evidence["request_sha256"], "intent_id": "i1",
            "operation_id": evidence["operation_id"], "job_id": evidence["job_id"],
            "lease_job_id": LeaseStore(self.store_path).get_lease(evidence["attempt_id"]).job_id,
            "attempt_id": evidence["attempt_id"], "lease_binding_id": evidence["binding_id"],
            "store_root": str(list(self.state_root.glob("run-*"))[0] / "job"),
            "dispatch_root": str(self.dispatch_root), "broker_root": "",
        })
        # a crash BEFORE the release: the runner never returned, so no released
        # result was recorded (cycle 25 item 10 resumes only a recorded one)
        (bdir / "private-evidence" / cr._released_record_name(evidence["request_sha256"])).unlink()
        proc2 = self._run_real_tick(cfg)
        # the release is finished once, with the exact digest ...
        self.assertEqual(self._recovered(proc2)["outcome"], "released_unaccepted")
        row = LeaseStore(self.store_path).get_lease(evidence["attempt_id"])
        self.assertEqual(row.state, LeaseState.RELEASED)
        self.assertEqual(row.terminal_ref, term_digest)
        # ... but the controller never accepted that result (its marker was lost), so
        # the intent is PRESERVED and the batch is not reviewed again until reconciled
        self.assertEqual(proc2.returncode, 2, proc2.stdout + proc2.stderr)
        self.assertEqual(self._emitted(proc2)[-1]["status"], "hold:managed-reconciliation")
        self.assertTrue((bdir / cr._MANAGED_INTENT).exists())
        self.assertEqual(len(list((self.dispatch_root / "ops").iterdir())), 1)

    def test_authority_unreachable_during_recovery_holds_then_recovers(self) -> None:
        cfg = self._setup_tick()
        proc = self._run_real_tick(cfg)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        op_dir = list((self.dispatch_root / "ops").iterdir())[0]
        evidence = json.loads((op_dir / cr._TERMINAL_EVIDENCE).read_text())
        with sqlite3.connect(self.store_path) as conn:
            conn.execute("UPDATE leases SET state = 'starting', terminal_ref = NULL WHERE attempt_id = ?",
                         (evidence["attempt_id"],))
            conn.commit()
        (self.composer_state / "dispatch.json").unlink()
        bdir = self._batch_dir()
        (bdir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": evidence["request_sha256"], "intent_id": "i1", "binding": True}) + "\n")
        cr.write_managed_binding(self.dispatch_root, bdir.name[len("batch-"):], {
            "schema": 1, "batch": bdir.name[len("batch-"):],
            "intent_sha256": evidence["request_sha256"], "intent_id": "i1",
            "operation_id": evidence["operation_id"], "job_id": evidence["job_id"],
            "lease_job_id": LeaseStore(self.store_path).get_lease(evidence["attempt_id"]).job_id,
            "attempt_id": evidence["attempt_id"], "lease_binding_id": evidence["binding_id"],
            "store_root": str(list(self.state_root.glob("run-*"))[0] / "job"),
            "dispatch_root": str(self.dispatch_root), "broker_root": "",
        })
        # a crash BEFORE the release: the runner never returned, so no released
        # result was recorded (cycle 25 item 10 resumes only a recorded one)
        (bdir / "private-evidence" / cr._released_record_name(evidence["request_sha256"])).unlink()
        ssh = self.bindir / "ssh"
        orig_ssh = ssh.read_text()
        ssh.write_text("#!/bin/sh\nexit 255\n")
        ssh.chmod(0o700)
        held = self._run_real_tick(cfg)
        self.assertEqual(held.returncode, 2, held.stdout + held.stderr)
        self.assertTrue((bdir / cr._MANAGED_INTENT).exists())
        # Idempotent while unreachable: running again holds with intent kept.
        held2 = self._run_real_tick(cfg)
        self.assertEqual(held2.returncode, 2, held2.stdout + held2.stderr)
        self.assertTrue((bdir / cr._MANAGED_INTENT).exists())
        # Restore authority: next tick recovers.
        ssh.write_text(orig_ssh)
        ssh.chmod(0o700)
        recovered = self._run_real_tick(cfg)
        self.assertEqual(self._recovered(recovered)["outcome"], "released_unaccepted")
        self.assertEqual(recovered.returncode, 2, recovered.stdout + recovered.stderr)
        self.assertTrue((bdir / cr._MANAGED_INTENT).exists())      # preserved, not re-reviewed
        self.assertEqual(LeaseStore(self.store_path).get_lease(evidence["attempt_id"]).state,
                         LeaseState.RELEASED)

    def test_g2a_run_dir_parent_fsynced_before_reserve_and_missing_record_holds_without_launch(self) -> None:
        cfg = self._setup_tick()
        enrollment_path = json.loads(cfg.read_text())["enrollment_path"]
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "PATH": f"{self.bindir}:{os.environ.get('PATH', '')}"}):
            dispatch = __import__("tools.swarmharness.composer_managed_entry", fromlist=["build_managed_dispatch"]).build_managed_dispatch(
                {"enrollment_path": enrollment_path}
            )
            sync_targets: list[str] = []
            reserve_at: list[int] = []
            real_sync = cr._sync_dir_path
            real_reserve = dispatch.receipt_authority.lease_store.reserve

            def spy_sync(path):
                sync_targets.append(str(path))
                return real_sync(path)

            def spy_reserve(*args, **kwargs):
                reserve_at.append(len(sync_targets))
                return real_reserve(*args, **kwargs)

            with mock.patch.object(cr, "_sync_dir_path", spy_sync), \
                 mock.patch.object(dispatch.receipt_authority.lease_store, "reserve", spy_reserve):
                snap = b"{}"
                snap_sha = hashlib.sha256(snap).hexdigest()
                brief_with_snap = cr.embed_snapshot_in_brief(b"brief", snap)
                ctx = dispatch.runner.prepare(cr.ManagedReviewRequest(
                    "b-g2a-1", self._batch_dir(), "a" * 64, snap_sha, snap, brief_with_snap,
                    json.dumps({
                        "harness": "claude", "host_id": HOST, "native_source": "claude_output_config",
                        "binding_ref": BINDING, "account_id": ACCOUNT, "model": "claude-opus-4-6",
                        "native_effort": "high",
                    }).encode(),
                    intent_id="i-g2a-1",
                ))
            self.assertIsNotNone(ctx)
            self.assertEqual(len(reserve_at), 1)
            self.assertIn(str(self.state_root), sync_targets[:reserve_at[0]])
            dispatch.receipt_authority.lease_store.release(ctx["attempt_id"])

            # Now verify that missing broker.json before launch holds with dispatch_assembly_storage_failed without launch
            dispatch2 = __import__("tools.swarmharness.composer_managed_entry", fromlist=["build_managed_dispatch"]).build_managed_dispatch(
                {"enrollment_path": enrollment_path}
            )
            from tools.swarmharness import review_invocation as ri
            real_cp = ri.Broker._checkpoint

            def drop_broker_record(self_broker, name):
                if name == "before_authorize":
                    (self_broker.storage.root / "broker.json").unlink()
                return real_cp(self_broker, name)

            from tools.swarmharness.composer_managed_runner import ManagedRunnerHold
            with mock.patch.object(ri.Broker, "_checkpoint", drop_broker_record):
                with self.assertRaises((cr.ManagedHold, ManagedRunnerHold)) as raised:
                    dispatch2.runner(cr.ManagedReviewRequest(
                        "b-g2a-1b", self._batch_dir(), "a" * 64, snap_sha, snap, brief_with_snap,
                        json.dumps({
                            "harness": "claude", "host_id": HOST, "native_source": "claude_output_config",
                            "binding_ref": BINDING, "account_id": ACCOUNT, "model": "claude-opus-4-6",
                            "native_effort": "high",
                        }).encode(),
                        intent_id="i-g2a-1b",
                    ))
            self.assertEqual(raised.exception.detail["reason"], "dispatch_assembly_storage_failed")

    def test_g2a_recovery_runs_under_lock_when_outbox_removed_after_crash(self) -> None:
        cfg = self._setup_tick()
        proc = self._run_real_tick(cfg)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        op_dir = list((self.dispatch_root / "ops").iterdir())[0]
        evidence = json.loads((op_dir / cr._TERMINAL_EVIDENCE).read_text())
        with sqlite3.connect(self.store_path) as conn:
            conn.execute("UPDATE leases SET state = 'starting', terminal_ref = NULL WHERE attempt_id = ?",
                         (evidence["attempt_id"],))
            conn.commit()
        (self.composer_state / "dispatch.json").unlink()
        bdir = self._batch_dir()
        (bdir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": evidence["request_sha256"], "intent_id": "i-outbox", "binding": True}) + "\n")
        cr.write_managed_binding(self.dispatch_root, bdir.name[len("batch-"):], {
            "schema": 1, "batch": bdir.name[len("batch-"):],
            "intent_sha256": evidence["request_sha256"], "intent_id": "i-outbox",
            "operation_id": evidence["operation_id"], "job_id": evidence["job_id"],
            "lease_job_id": LeaseStore(self.store_path).get_lease(evidence["attempt_id"]).job_id,
            "attempt_id": evidence["attempt_id"], "lease_binding_id": evidence["binding_id"],
            "store_root": str(list(self.state_root.glob("run-*"))[0] / "job"),
            "dispatch_root": str(self.dispatch_root), "broker_root": "",
        })
        # Remove the outbox after the crash: recovery must still settle the attempt!
        cr.OUTBOX.unlink()
        proc2 = self._run_real_tick(cfg)
        self.assertEqual(self._recovered(proc2)["outcome"], "released_unaccepted")
        self.assertEqual(LeaseStore(self.store_path).get_lease(evidence["attempt_id"]).state, LeaseState.RELEASED)

    def test_g2a_recovery_refuses_release_when_sealed_stderr_tampered_after_crash(self) -> None:
        cfg = self._setup_tick()
        proc = self._run_real_tick(cfg)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        op_dir = list((self.dispatch_root / "ops").iterdir())[0]
        evidence = json.loads((op_dir / cr._TERMINAL_EVIDENCE).read_text())
        with sqlite3.connect(self.store_path) as conn:
            conn.execute("UPDATE leases SET state = 'starting', terminal_ref = NULL WHERE attempt_id = ?",
                         (evidence["attempt_id"],))
            conn.commit()
        (self.composer_state / "dispatch.json").unlink()
        bdir = self._batch_dir()
        (bdir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": evidence["request_sha256"], "intent_id": "i-stderr", "binding": True}) + "\n")
        cr.write_managed_binding(self.dispatch_root, bdir.name[len("batch-"):], {
            "schema": 1, "batch": bdir.name[len("batch-"):],
            "intent_sha256": evidence["request_sha256"], "intent_id": "i-stderr",
            "operation_id": evidence["operation_id"], "job_id": evidence["job_id"],
            "lease_job_id": LeaseStore(self.store_path).get_lease(evidence["attempt_id"]).job_id,
            "attempt_id": evidence["attempt_id"], "lease_binding_id": evidence["binding_id"],
            "store_root": str(list(self.state_root.glob("run-*"))[0] / "job"),
            "dispatch_root": str(self.dispatch_root), "broker_root": "",
        })
        # Tamper the sealed stderr after crash:
        ev_dir = list(self.state_root.glob("run-*"))[0] / "invocation"
        (ev_dir / "stderr").write_bytes(b"tampered-stderr")
        proc2 = self._run_real_tick(cfg)
        self.assertEqual(proc2.returncode, 2, proc2.stdout + proc2.stderr)
        self.assertEqual(self._emitted(proc2)[-1]["status"], "hold:managed-reconciliation")
        self.assertTrue((bdir / cr._MANAGED_INTENT).exists())
        self.assertEqual(LeaseStore(self.store_path).get_lease(evidence["attempt_id"]).state, LeaseState.STARTING)

    def test_g2a_installed_tick_recovers_with_torn_log_and_while_acquisition_held(self) -> None:
        cfg = self._setup_tick()
        proc = self._run_real_tick(cfg)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        op_dir = list((self.dispatch_root / "ops").iterdir())[0]
        evidence = json.loads((op_dir / cr._TERMINAL_EVIDENCE).read_text())
        with sqlite3.connect(self.store_path) as conn:
            conn.execute("UPDATE leases SET state = 'starting', terminal_ref = NULL WHERE attempt_id = ?",
                         (evidence["attempt_id"],))
            conn.commit()
        (self.composer_state / "dispatch.json").unlink()
        bdir = self._batch_dir()
        (bdir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": evidence["request_sha256"], "intent_id": "i-torn", "binding": True}) + "\n")
        cr.write_managed_binding(self.dispatch_root, bdir.name[len("batch-"):], {
            "schema": 1, "batch": bdir.name[len("batch-"):],
            "intent_sha256": evidence["request_sha256"], "intent_id": "i-torn",
            "operation_id": evidence["operation_id"], "job_id": evidence["job_id"],
            "lease_job_id": LeaseStore(self.store_path).get_lease(evidence["attempt_id"]).job_id,
            "attempt_id": evidence["attempt_id"], "lease_binding_id": evidence["binding_id"],
            "store_root": str(list(self.state_root.glob("run-*"))[0] / "job"),
            "dispatch_root": str(self.dispatch_root), "broker_root": "",
        })
        # a crash BEFORE the release: the runner never returned, so no released
        # result was recorded (cycle 25 item 10 resumes only a recorded one)
        (bdir / "private-evidence" / cr._released_record_name(evidence["request_sha256"])).unlink()
        # Append a torn partial row to the acquisition log AND break executable so new acquisition is held
        acq_log = self.state_root / "claude-acquisitions.jsonl"
        with acq_log.open("ab") as fh:
            fh.write(b'{"acquisition_id":"torn-partial')
        self.claude.unlink()
        proc2 = self._run_real_tick(cfg)
        # Recovery still ran and released the lease even while new acquisition is held!
        self.assertEqual(self._recovered(proc2)["outcome"], "released_unaccepted")
        self.assertEqual(LeaseStore(self.store_path).get_lease(evidence["attempt_id"]).state, LeaseState.RELEASED)
        # And the torn acquisition log loads cleanly after truncation:
        from tools.swarmharness.native_auth_observation import TrustedAcquisitionLog
        loaded = TrustedAcquisitionLog(acq_log)
        self.assertGreaterEqual(len(loaded._records), 1)

    def test_g2b_snapshot_in_brief_binds_request_digest_and_refuses_brief_without_snapshot(self) -> None:
        cfg = self._setup_tick()
        enrollment_path = json.loads(cfg.read_text())["enrollment_path"]
        from tools.swarmharness import composer_managed_entry as cme
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "PATH": f"{self.bindir}:{os.environ.get('PATH', '')}"}):
            dispatch = cme.build_managed_dispatch({"enrollment_path": enrollment_path})
            snap1 = b'{"id":"p1","val":1}\n'
            snap2 = b'{"id":"p1","val":2}\n'
            route_bytes = json.dumps({
                "harness": "claude", "host_id": HOST, "native_source": "claude_output_config",
                "binding_ref": BINDING, "account_id": ACCOUNT, "model": "claude-opus-4-6",
                "native_effort": "high",
            }).encode()
            req1 = cr.ManagedReviewRequest(
                "b-g2b-7", self._batch_dir(), "a" * 64,
                hashlib.sha256(snap1).hexdigest(), snap1,
                cr.embed_snapshot_in_brief(b"brief", snap1), route_bytes, intent_id="i-7a",
            )
            req2 = cr.ManagedReviewRequest(
                "b-g2b-7", self._batch_dir(), "a" * 64,
                hashlib.sha256(snap2).hexdigest(), snap2,
                cr.embed_snapshot_in_brief(b"brief", snap2), route_bytes, intent_id="i-7b",
            )
            self.assertNotEqual(req1.digest, req2.digest)
            req_no_snap = cr.ManagedReviewRequest(
                "b-g2b-7", self._batch_dir(), "a" * 64,
                hashlib.sha256(snap1).hexdigest(), snap1,
                b"brief-without-snapshot", route_bytes, intent_id="i-7c",
            )
            with self.assertRaises(cr.ManagedHold) as raised:
                dispatch.runner.prepare(req_no_snap)
            self.assertEqual(raised.exception.detail["reason"], "dispatch_assembly_snapshot_not_in_brief")

            # Decoder also refuses a brief without the snapshot
            ctx = dispatch.runner.prepare(req1)
            try:
                bad_decoder = dispatch.runner.prepare._decoder(
                    req_no_snap, json.loads(route_bytes), ctx["operation_id"],
                    "00000000-0000-4000-8000-000000000001",
                    ctx["dispatcher"], Path(ctx["cwd"]) / cr.SNAPSHOT_NAME,
                    (0, 0, hashlib.sha256(snap1).hexdigest()),
                )
                from tools.swarmharness.composer_managed_runner import ManagedRunnerHold
                with self.assertRaises(ManagedRunnerHold) as dec_raised:
                    bad_decoder(b"stdout")
                self.assertEqual(dec_raised.exception.detail["reason"], "snapshot_missing_from_brief")
            finally:
                dispatch.receipt_authority.lease_store.release(ctx["attempt_id"])
                ctx["cleanup"]()

    def test_g2b_concurrent_first_use_ticks_one_dispatches_one_busy(self) -> None:
        cfg = self._setup_tick()
        # Add a short delay to the fake claude executable so both ticks overlap
        claude_text = self.claude.read_text(encoding="utf-8")
        self.claude.write_text(claude_text.replace("import sys", "import sys, time; time.sleep(0.6)", 1),
                               encoding="utf-8")
        os.chmod(self.claude, 0o700)
        cmd = [sys.executable, "-I", "-B", str(self.bootstrap), "--config", str(cfg)]
        env = {"HOME": str(self.home), "PATH": f"{self.bindir}:{os.environ.get('PATH', '')}"}
        p1 = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p2 = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        out1, err1 = p1.communicate(timeout=30)
        out2, err2 = p2.communicate(timeout=30)
        rcs = sorted([p1.returncode, p2.returncode])
        self.assertEqual(rcs, [0, 3], f"expected [0, 3], got {(p1.returncode, out1, err1)} and {(p2.returncode, out2, err2)}")
        loser_out = out1 if p1.returncode == 3 else out2
        self.assertEqual(json.loads(loser_out.strip().splitlines()[-1])["review"], "busy")


class ConservativeRefusalKeepsTheBindingTests(ProductionTickRecoveryTests):
    """A reserve the client refuses conservatively (the reply's lifetime ran out on the
    wire) can still be COMMITTED at the authority. The typed hold clears the intent and
    binding, so it is only taken once the authority confirms the exact lease is gone."""

    def _prepare_with_refused_reserve(self, release_fails: bool):
        from .auth_run_admission import AdmissionResult
        from .auth_run_lease import Hold, HoldCause, ReserveReceipt
        cfg = self._setup_tick()
        enrollment_path = json.loads(cfg.read_text())["enrollment_path"]
        with mock.patch.dict(os.environ, {"HOME": str(self.home),
                                          "PATH": f"{self.bindir}:{os.environ.get('PATH', '')}"}):
            dispatch = cme.build_managed_dispatch({"enrollment_path": enrollment_path})
            store = dispatch.receipt_authority.lease_store
            real_reserve = cma.AdmissionController.reserve
            seen = {}

            def refused(controller, *args, **kwargs):
                result = real_reserve(controller, *args, **kwargs)
                lease = result.reservation.lease
                seen["attempt_id"] = lease.attempt_id
                return AdmissionResult(result.decision, ReserveReceipt(
                    False, True, False, lease, Hold(HoldCause.EXPIRED, "deadline_crossed_before_ack")))

            snap = b"{}"
            request = cr.ManagedReviewRequest(
                "b-c25r-1", self._batch_dir(), "a" * 64, hashlib.sha256(snap).hexdigest(), snap,
                cr.embed_snapshot_in_brief(b"brief", snap),
                json.dumps({"harness": "claude", "host_id": HOST, "native_source": "claude_output_config",
                            "binding_ref": BINDING, "account_id": ACCOUNT, "model": "claude-opus-4-6",
                            "native_effort": "high"}).encode(), intent_id="i-c25r-1")
            patches = [mock.patch.object(cma.AdmissionController, "reserve", refused)]
            if release_fails:
                from .auth_lease_authority import LeaseAuthorityUnavailable

                def down(*_a, **_k):
                    raise LeaseAuthorityUnavailable("timeout")
                patches += [mock.patch.object(store, "release", down),
                            mock.patch.object(store, "get_lease", down)]
            for patch in patches:
                patch.start()
                self.addCleanup(patch.stop)
            try:
                dispatch.runner.prepare(request)
            except Exception as raised:  # noqa: BLE001 - the test inspects the exact type
                held = raised
            else:
                self.fail("prepare accepted a refused reservation")
            lease_state = None
            if not release_fails:
                lease_state = store.get_lease(seen["attempt_id"]).state
            return held, seen["attempt_id"], lease_state

    def test_refused_reserve_is_cancelled_before_the_typed_hold(self) -> None:
        held, _attempt_id, lease_state = self._prepare_with_refused_reserve(release_fails=False)
        self.assertIsInstance(held, cr.ManagedHold)
        self.assertEqual(held.detail["reason"], "dispatch_assembly_reservation_held")
        # the authority no longer considers the exact lease live
        self.assertIs(lease_state, LeaseState.RELEASED)

    def test_unconfirmed_cancellation_keeps_the_binding_with_a_non_typed_hold(self) -> None:
        from .composer_managed_runner import ManagedRunnerHold
        held, _attempt_id, _store = self._prepare_with_refused_reserve(release_fails=True)
        self.assertIsInstance(held, ManagedRunnerHold)
        self.assertEqual(held.code, "pre_effect_refused")
        self.assertEqual(held.detail["reason"], "reservation_unconfirmed")


for _name in dir(ProductionTickRecoveryTests):
    if _name.startswith("test_") and _name not in vars(ConservativeRefusalKeepsTheBindingTests):
        setattr(ConservativeRefusalKeepsTheBindingTests, _name, None)


def _digest(payload) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
