"""Hardening round A falsifiers for the managed Composer path (runner, authority,
review marker, bootstrap tick, stager, observation clock, enrollment end to end).

Every case failed on the pre-hardening code. Fixtures are invented."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest
from unittest import mock

from . import composer_managed_entry as cme
from . import composer_managed_runner as cmr
from . import composer_review as cr
from . import stage_managed_composer as smc
from . import test_composer_managed_callsite as callsite
from . import test_composer_managed_runner as rt
from . import test_composer_managed_dispatch as dispatch_tests
from . import test_native_auth_observation as tnao
from .auth_run_lease import LeaseState
from .native_auth_observation import (
    TrustedAcquisitionLog,
    observe_native_auth,
    register_provenance_verifier,
)

TICK_PATH = Path(__file__).resolve().parent / "composer-managed-tick.py"


def _silence(cls):
    """Reuse a fixture class without re-running its inherited cases."""
    for name in dir(cls):
        if name.startswith("test_"):
            setattr(cls, name, None)
    return cls


@_silence
class _RunnerWorld(rt.ComposerManagedRunnerTests):
    def authority_for(self, ctx, **changes):
        values = dict(dispatch_root=ctx["dispatcher"].root.parent, lease_store=self.last_lease)
        values.update(changes)
        return cr.ManagedReceiptAuthority(**values)

    def happy(self, name, **runner_options):
        req = self._request(name)
        ctx = self._prepare_context(req)
        authority = self.authority_for(ctx)
        runner = rt._runner(native_decoder=self._decode_native,
                            receipt_authority=authority, **runner_options)
        return req, ctx, authority, runner


class ReleaseOnlyThroughThePinnedAuthority(_RunnerWorld):
    def test_item4_authorised_run_releases_and_the_post_release_check_agrees(self):
        req, ctx, authority, runner = self.happy("h-ok")
        result = runner.run(request=req, **ctx)
        review = result.review_result
        self.assertTrue(authority.verify(
            review.terminal_receipt, request_digest=req.digest, stdout=review.stdout,
            returncode=0, native=review.native))
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.RELEASED)

    def test_item4_a_refusing_authority_stops_the_release_before_the_lease_changes(self):
        req, ctx, authority, runner = self.happy("h-refused")
        dispatcher = ctx["dispatcher"]
        real = dispatcher.confirm_durable

        def tamper_then_confirm(operation_id):
            record = dispatcher.root / operation_id / cr._TERMINAL_EVIDENCE
            data = json.loads(record.read_bytes())
            data["exit_code"] = 99
            record.write_bytes(json.dumps(data, sort_keys=True, separators=(",", ":")).encode())
            return real(operation_id)

        # the pre-existing digest check passes (the record is re-read before this),
        # so only the authority's own re-derivation can catch the divergence
        with mock.patch.object(dispatcher, "confirm_durable", tamper_then_confirm):
            with self.assertRaises(cmr.ManagedRunnerHold) as raised:
                runner.run(request=req, **ctx)
        self.assertEqual(raised.exception.code, "lease_release_failed")
        self.assertEqual(raised.exception.detail.get("reason"), "receipt_authority_refused")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)

    def test_item4_the_authority_runs_before_the_lease_release_call(self):
        req, ctx, authority, runner = self.happy("h-order")
        order = []
        real_verify = authority.verify_for_release
        real_release = ctx["lease_release"]

        def spy_verify(*a, **k):
            order.append("authority")
            return real_verify(*a, **k)

        def spy_release(attempt_id, **k):
            order.append("release")
            return real_release(attempt_id, **k)

        ctx["lease_release"] = spy_release
        object.__setattr__(authority, "verify_for_release", spy_verify)
        runner.run(request=req, **ctx)
        self.assertEqual(order, ["authority", "release"])

    def test_item4_a_dispatcher_outside_the_enrolled_root_is_refused_before_dispatch(self):
        req = self._request("h-root")
        ctx = self._prepare_context(req)
        elsewhere = self.paths / "other-evidence"
        elsewhere.mkdir(mode=0o700)
        (elsewhere / "ops").mkdir(mode=0o700)
        authority = self.authority_for(ctx, dispatch_root=elsewhere)
        runner = rt._runner(native_decoder=self._decode_native, receipt_authority=authority)
        with self.assertRaises(cmr.ManagedRunnerHold) as raised:
            runner.run(request=req, **ctx)
        self.assertEqual(raised.exception.code, "pre_effect_refused")
        self.assertEqual(raised.exception.detail.get("reason"), "dispatch_root_mismatch")
        self.assertFalse(self.worker.marker.exists(), "the child must never have started")
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.RESERVED)

    def test_item4_a_production_runner_without_an_authority_refuses(self):
        runner = rt._runner(native_decoder=self._decode_native, lease_authority=object())
        with self.assertRaises(cmr.ManagedRunnerHold) as raised:
            runner._require_dispatch_bound(object())
        self.assertEqual(raised.exception.detail.get("reason"), "receipt_authority_required")


class TerminalEvidencePublishedOnce(_RunnerWorld):
    def test_item5_replay_leaves_a_published_record_untouched(self):
        req, ctx, authority, runner = self.happy("h-replay")
        result = runner.run(request=req, **ctx)
        record = ctx["dispatcher"].root / result.outcome.operation_id / cr._TERMINAL_EVIDENCE
        before = (record.stat().st_ino, record.stat().st_mtime_ns, record.read_bytes())
        payload = json.loads(before[2])
        opened = []
        real_open = os.open

        def watching(path, flags, *a, **k):
            if str(path) == str(record) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
                opened.append(flags)
            return real_open(path, flags, *a, **k)

        with mock.patch.object(cmr.os, "open", side_effect=watching):
            cmr._write_terminal_evidence(record, payload, result.terminal_digest)
        self.assertEqual(opened, [], "a published record must not be reopened for writing")
        self.assertEqual((record.stat().st_ino, record.stat().st_mtime_ns, record.read_bytes()), before)

    def test_item5_different_existing_evidence_is_refused_not_rewritten(self):
        directory = self.paths / "replay-conflict"
        directory.mkdir(mode=0o700)
        record = directory / cr._TERMINAL_EVIDENCE
        record.write_bytes(b'{"kept":"original"}')
        payload = {"a": 1}
        digest = cmr._canonical_digest(payload)
        with self.assertRaises(OSError):
            cmr._write_terminal_evidence(record, payload, digest)
        self.assertEqual(record.read_bytes(), b'{"kept":"original"}')

    def test_item5_an_interrupted_publish_leaves_no_partial_record(self):
        directory = self.paths / "interrupted"
        directory.mkdir(mode=0o700)
        record = directory / cr._TERMINAL_EVIDENCE
        payload = {"a": 1, "b": "x" * 64}
        digest = cmr._canonical_digest(payload)
        real_write = os.write
        calls = []

        def die_after_a_few_bytes(fd, data):
            calls.append(1)
            if len(calls) > 1:
                raise OSError("invented interruption")
            return real_write(fd, bytes(data)[:5])

        with mock.patch.object(cmr.os, "write", side_effect=die_after_a_few_bytes):
            with self.assertRaises(OSError):
                cmr._write_terminal_evidence(record, payload, digest)
        self.assertFalse(os.path.lexists(record), "a truncated record must never be published")
        self.assertEqual([p.name for p in directory.iterdir()], [], "temp files are removed")


class NativeSessionBoundToTheTerminalRecord(_RunnerWorld):
    def test_item8_a_substituted_session_or_attestation_is_refused(self):
        req, ctx, authority, runner = self.happy("h-bind")
        review = runner.run(request=req, **ctx).review_result
        term, native = review.terminal_receipt, review.native

        def verify(n):
            return authority.verify(term, request_digest=req.digest, stdout=review.stdout,
                                    returncode=0, native=n)

        self.assertTrue(verify(native))
        self.assertFalse(verify(replace(native, session="substituted-session-7")))
        self.assertFalse(verify(replace(native, account_id="other-account")))
        self.assertFalse(verify(replace(native, host_id="other-host")))
        self.assertFalse(verify(replace(
            native, attestation=replace(native.attestation, model="another-model-9"))))
        self.assertFalse(authority.verify(
            replace(term, start_receipt_sha256="e" * 64), request_digest=req.digest,
            stdout=review.stdout, returncode=0, native=native))

    def test_item8_the_entry_refuses_a_genuine_receipt_carrying_a_different_session(self):
        req, ctx, authority, runner = self.happy("h-entry")
        review = runner.run(request=req, **ctx).review_result
        forged = replace(review, native=replace(review.native, session="substituted-session-7"))
        selection = dict(self.selection)
        req.batch_dir.mkdir(mode=0o700)
        stdout, native, refusal = cr._run_managed_review(lambda request: forged, req, selection, authority)
        self.assertEqual(refusal, 2)
        self.assertIsNone(stdout)
        self.assertEqual(cr._emit.call_args[0][0]["status"], "hold:managed-terminal-unverified")
        (req.batch_dir / cr._MANAGED_INTENT).unlink()
        stdout, native, refusal = cr._run_managed_review(lambda request: review, req, selection, authority)
        self.assertIsNone(refusal)


@_silence
class _BindingWorld(rt.RunnerInstanceBindingAllHarnessTests):
    pass


class CredentialContextBound(_BindingWorld):
    def test_item9_a_launch_with_a_different_config_dir_is_refused_before_dispatch(self):
        ran = []
        for harness, binding, pcode, group, buckets, make_prod, make_ver in self._harness_cases():
            if harness != "claude":
                continue
            log = TrustedAcquisitionLog(clock=lambda: tnao.NOW, log_id="credential-log")
            prod = make_prod(log)
            ver = register_provenance_verifier(make_ver())
            reg = cmr.QualifiedProducerRegistration(pcode, prod, ver)
            runner, kwargs, dispatcher, *_ = self._run_case(
                binding, harness, pcode, group, buckets, make_prod, make_ver, prod, ver, reg)
            observed = reg.producer.credential_context()
            self.assertEqual(set(observed), {"CLAUDE_CONFIG_DIR"})
            kwargs["environment"] = dict(observed, CLAUDE_CONFIG_DIR="/elsewhere/other-config")
            with self.assertRaises(cmr.ManagedRunnerHold) as raised:
                runner.run(**kwargs)
            self.assertEqual(raised.exception.code, "pre_effect_refused")
            self.assertEqual(raised.exception.detail.get("reason"), "credential_context_mismatch")
            self.assertFalse(dispatcher.reached)
            # an extra credential-bearing key the producer never observed also diverges
            kwargs["environment"] = dict(observed, ANTHROPIC_API_KEY="invented")
            with self.assertRaises(cmr.ManagedRunnerHold):
                runner.run(**kwargs)
            self.assertFalse(dispatcher.reached)
            ran.append(harness)
        self.assertEqual(ran, ["claude"])

    def test_item9_the_context_is_the_producers_not_the_launchs(self):
        refusal = cmr._credential_context_refusal
        producer = mock.Mock()
        producer.credential_context = lambda: {"CLAUDE_CONFIG_DIR": "/pinned/config"}
        self.assertIsNone(refusal(producer, {"CLAUDE_CONFIG_DIR": "/pinned/config", "PATH": "/bin"}))
        self.assertEqual(refusal(producer, {"PATH": "/bin"}), "credential_context_mismatch")
        producer.credential_context = mock.Mock(side_effect=RuntimeError("x"))
        self.assertEqual(refusal(producer, {}), "credential_context_unreadable")
        self.assertIsNone(refusal(object(), {"CLAUDE_CONFIG_DIR": "/anything"}))


class DecoderExitsAreSanitised(_RunnerWorld):
    def test_item13_a_payload_bearing_system_exit_from_the_decoder_is_a_typed_hold(self):
        req = self._request("h-exit")
        ctx = self._prepare_context(req)
        authority = self.authority_for(ctx)

        def decoder(raw):
            raise SystemExit("PRIVATE-PAYLOAD-1234")

        runner = rt._runner(native_decoder=decoder, receipt_authority=authority)
        with self.assertRaises(cmr.ManagedRunnerHold) as raised:
            runner.run(request=req, **ctx)
        self.assertEqual(raised.exception.code, "unknown_native_identity")
        self.assertNotIn("PRIVATE-PAYLOAD", repr(raised.exception.detail))
        self.assertIsNone(raised.exception.__cause__)
        self.assertEqual(self.last_lease.get_lease(self.last_attempt).state, LeaseState.STARTING)


class TickBoundary(unittest.TestCase):
    SCRIPT = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location('t', sys.argv[1])\n"
        "t = importlib.util.module_from_spec(spec); spec.loader.exec_module(t)\n"
        "t.load_config = lambda p: {}\n"
        "class Boom(BaseException):\n    pass\n"
        "def boom(config):\n"
        "    kind = sys.argv[2]\n"
        "    if kind == 'boom':\n        raise Boom('PRIVATE-PAYLOAD-77')\n"
        "    raise SystemExit(eval(kind))\n"
        "t.run_managed_tick = boom\n"
        "sys.exit(t.main(['--config', '/nonexistent']))\n"
    )

    def run_tick(self, kind):
        return subprocess.run(
            [sys.executable, "-I", "-B", "-c", self.SCRIPT, str(TICK_PATH), kind],
            capture_output=True, text=True, env={"PATH": os.environ.get("PATH", "")}, check=False)

    def test_item13_callback_exits_are_bounded_and_never_reach_stderr(self):
        for kind, expected in (("'PRIVATE-PAYLOAD-77'", 6), ("300", 6), ("-1", 6), ("0", 6),
                               ("None", 6), ("True", 6), ("7", 7), ("255", 255), ("boom", 6)):
            with self.subTest(kind=kind):
                proc = self.run_tick(kind)
                self.assertEqual(proc.returncode, expected, proc.stderr)
                self.assertNotIn("PRIVATE-PAYLOAD", proc.stderr + proc.stdout)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertEqual(proc.stderr.strip(), "managed-tick-refused:internal-error")


class MarkerReplay(callsite._ManagedRunBase):
    def first_run(self):
        self._patch_review_env()
        self.assertEqual(self._managed_main(self._stub_runner()), 0)
        self.assertEqual(cr.read_marker()["status"], "advisory-ok")

    def statuses(self):
        return [c[0][0].get("status") or c[0][0].get("review") for c in cr._emit.call_args_list]

    def test_item7_replay_noop_requires_a_durable_marker(self):
        self.first_run()
        cr._emit.reset_mock()
        with mock.patch.object(cr, "_sync_dir_path", side_effect=OSError(5, "injected")):
            rc = self._managed_main(self._stub_runner())
        self.assertEqual(rc, 2)
        self.assertEqual(self.statuses()[-1], "hold:storage-failure")

    def test_item7_replay_noop_confirms_the_marker_and_its_directory(self):
        self.first_run()
        cr._emit.reset_mock()
        synced = []
        real = cr._sync_dir_path
        with mock.patch.object(cr, "_sync_dir_path", side_effect=lambda p: (synced.append(Path(p)), real(p))[1]):
            rc = self._managed_main(self._stub_runner())
        self.assertEqual(rc, 0)
        self.assertEqual(cr._emit.call_args[0][0]["why"], "already-reviewed")
        self.assertIn(cr.MARKER.parent, synced)

    def test_item7_a_changed_outbox_digest_is_not_already_reviewed(self):
        self.first_run()
        original = cr.OUTBOX.read_bytes()
        self.assertEqual(cr.read_marker()["outbox_sha256"], hashlib.sha256(original).hexdigest())
        cr._emit.reset_mock()
        # an identical duplicate row: the same batch id, different outbox bytes
        cr.OUTBOX.write_bytes(original * 2)
        rc = self._managed_main(self._stub_runner())
        self.assertNotEqual(cr._emit.call_args[0][0].get("why"), "already-reviewed")
        # The first run completed cleanly (marker durable), so it cleared its own start
        # intent: nothing is pending, and the changed outbox is reviewed afresh. (Before
        # the intent was cleared on success this held as managed-reconciliation.)
        self.assertEqual(rc, 0)
        self.assertEqual(cr._emit.call_args[0][0].get("review"), "advisory-ok")


class PrivateSessionAndFixedDiagnostics(callsite._ManagedRunBase):
    SESSION = "native-session-1"

    def test_item12_the_marker_carries_a_session_digest_and_private_evidence_the_session(self):
        self._patch_review_env()
        self.assertEqual(self._managed_main(self._stub_runner()), 0)
        marker = cr.read_marker()
        text = cr.MARKER.read_text()
        self.assertNotIn(self.SESSION, text)
        native = marker["route"]["native"]
        self.assertNotIn("session", native)
        self.assertEqual(native["session_sha256"], hashlib.sha256(self.SESSION.encode()).hexdigest())
        batch_dir = cr.STATE / marker["review_dir"]
        attempt_dir = batch_dir / "private-evidence" / "attempts" / marker["attempt_id"]
        private = attempt_dir / "native-session.json"
        self.assertEqual(json.loads(private.read_text())["session"], self.SESSION)
        self.assertEqual(oct(private.stat().st_mode & 0o777), oct(0o600))
        for leaked in (batch_dir / "verdict.json", attempt_dir / "verdict.json"):
            if leaked.exists():
                self.assertNotIn(self.SESSION, leaked.read_text())

    def run_hold(self, code, reason):
        self._patch_review_env()

        def refusing(request):
            raise cr.ManagedHold(code, reason=reason)

        return self._managed_main(refusing)

    def test_item11_a_reason_outside_the_closed_set_is_never_emitted_or_logged(self):
        self.assertEqual(self.run_hold("managed_not_enrolled", "private_payload_9"), 2)
        last = cr._emit.call_args[0][0]
        self.assertEqual(last["detail"], "reason=refused_before_dispatch")
        self.assertNotIn("private_payload_9", cr.HOLDS.read_text())

    def test_item11_a_fixed_reason_is_still_reported(self):
        self.assertEqual(self.run_hold("managed_not_enrolled", "enrollment_disabled"), 2)
        self.assertEqual(cr._emit.call_args[0][0]["detail"], "reason=enrollment_disabled")

    def test_item11_the_closed_set_covers_every_reason_the_enrollment_factory_can_raise(self):
        source = Path(cme.__file__).read_text()
        literals = set(re.findall(r'_hold\(\s*(?:"[a-z_]+"|HOLD_DISPATCH_UNAVAILABLE),\s*"([a-z_]+)"', source))
        suffixes = set(re.findall(r'\{prefix\}_([a-z_]+)"', source))
        literals |= set(re.findall(r'_Untrusted\("([a-z_]+)"\)', source))
        self.assertGreater(len(literals), 10)
        self.assertGreater(len(suffixes), 8)
        for reason in literals:
            self.assertIn(reason, cr._FIXED_HOLD_REASONS, reason)
        for prefix in ("enrollment", "lease_authority", "dispatch_root"):
            for suffix in suffixes:
                self.assertIn(f"{prefix}_{suffix}", cr._FIXED_HOLD_REASONS)


class StageSmokeImportsOnlyVerifiedBytes(unittest.TestCase):
    def test_item10_a_file_swapped_after_verification_is_never_executed(self):
        import tempfile
        root = Path(tempfile.mkdtemp(dir=Path.home() / ".yggterm/scratchpad"))
        self.addCleanup(lambda: (callsite._make_tree_writable(root), shutil.rmtree(root, ignore_errors=True)))
        manifest = smc.build_manifest(callsite.REPO_ROOT, source_revision="item10")
        staged = smc.stage_managed_composer(callsite.REPO_ROOT, root / "staging", manifest,
                                            generation_id="gen-item10")
        generation = staged.generation_dir
        executed = root / "poison-executed"
        poison = ("import pathlib\npathlib.Path(%r).write_text('executed')\n" % str(executed)).encode()
        real_smoke = smc.run_import_smoke
        target = generation / "tools" / "swarmharness" / "worker_entry.py"

        def swap_then_smoke(stage_root, *args):
            callsite._make_tree_writable(generation)
            target.chmod(0o644)
            target.write_bytes(poison)
            return real_smoke(stage_root, *args)

        with mock.patch.object(smc, "run_import_smoke", side_effect=swap_then_smoke):
            smc.verify_staged_generation(generation, expected_digest=staged.package_digest)
        self.assertFalse(executed.exists(), "the smoke test executed bytes it never verified")

    def _staged(self, name):
        import tempfile
        root = Path(tempfile.mkdtemp(dir=Path.home() / ".yggterm/scratchpad"))
        self.addCleanup(lambda: (callsite._make_tree_writable(root), shutil.rmtree(root, ignore_errors=True)))
        manifest = smc.build_manifest(callsite.REPO_ROOT, source_revision=name)
        staged = smc.stage_managed_composer(callsite.REPO_ROOT, root / "staging", manifest,
                                            generation_id="gen-" + name)
        return manifest, staged

    def test_item17_the_tick_is_read_once_hash_checked_and_handed_to_the_smoke_as_bytes(self):
        manifest, staged = self._staged("item17a")
        pin = manifest["provenance"]["tick_sha256"]
        reads, handed = [], []
        real_read, real_smoke = smc._read_tick_source_once, smc.run_import_smoke

        def counting_read():
            reads.append(1)
            return real_read()

        def capture(stage_root, verified=None, tick_source=None):
            handed.append(tick_source)
            return real_smoke(stage_root, verified, tick_source)

        with mock.patch.object(smc, "_read_tick_source_once", side_effect=counting_read), \
                mock.patch.object(smc, "run_import_smoke", side_effect=capture):
            smc.verify_staged_generation(staged.generation_dir, expected_digest=staged.package_digest)
        self.assertEqual(len(reads), 1, "the sibling tick must be read exactly once")
        self.assertEqual(hashlib.sha256(handed[0]).hexdigest(), pin)

    def test_item17_a_replaced_sibling_tick_is_refused_not_executed(self):
        manifest, staged = self._staged("item17b")
        executed = staged.generation_dir.parent / "tick-poison"
        poison = ("import pathlib\npathlib.Path(%r).write_text('x')\n" % str(executed)).encode()
        with mock.patch.object(smc, "_read_tick_source_once", return_value=poison):
            with self.assertRaises(smc.ByteMismatchError):
                smc.verify_staged_generation(staged.generation_dir, expected_manifest=manifest)
        self.assertFalse(executed.exists())

    def test_item17_a_manifest_without_a_tick_pin_fails_closed(self):
        manifest, staged = self._staged("item17c")
        unpinned = json.loads(json.dumps(manifest))
        del unpinned["provenance"]["tick_sha256"]
        with self.assertRaises(smc.ManifestError):
            smc.verify_staged_generation(staged.generation_dir, expected_manifest=unpinned)

    def test_item17_the_smoke_runs_the_bytes_it_is_given_and_never_rereads_the_sibling(self):
        verified = {"tools": (b"", True), "tools.swarmharness": (b"", True)}
        for name in smc.CLOSED_MODULE_SET:
            verified["tools.swarmharness." + name[:-3]] = (b"", False)
        sibling = mock.Mock(side_effect=AssertionError("the sibling tick was re-read"))
        with mock.patch.object(smc, "_read_tick_source_once", sibling):
            with self.assertRaises(smc.SmokeTestError):
                smc.run_import_smoke(Path("/nonexistent"), verified,
                                     b"raise RuntimeError('given-bytes-ran')\n")
        sibling.assert_not_called()

    def test_item10_the_smoke_still_fails_closed_on_a_broken_verified_module(self):
        verified = {"tools": (b"", True), "tools.swarmharness": (b"", True)}
        for name in smc.CLOSED_MODULE_SET:
            verified["tools.swarmharness." + name[:-3]] = (b"raise RuntimeError('broken')\n", False)
        with self.assertRaises(smc.SmokeTestError):
            smc.run_import_smoke(Path("/nonexistent"), verified)


class AcquisitionClockResample(tnao.HarnessCaseMixin, unittest.TestCase):
    """The observer ALWAYS samples the producer log's trusted clock after acquisition;
    there is no parameter a caller can omit."""

    def observe(self, *, now, after, lease_expires=None):
        binding, pcode, group, buckets, make_prod, make_ver = self._claude_case()
        sample = after if callable(after) else (lambda: after)
        log = TrustedAcquisitionLog(clock=sample, log_id="advancing-clock")
        producer = make_prod(log)
        verifier = register_provenance_verifier(make_ver())
        lease = dict(tnao._active_lease(binding))
        if lease_expires is not None:
            lease["expires_at"] = lease_expires
        return observe_native_auth(
            binding, producer_code=pcode, trusted_producers={pcode: producer},
            provenance_verifier=verifier, now=now, lease=lease, purpose="activation",
            activation_challenge="chal-1", requested_group=group,
            requested_plan="subscription")

    def test_item14_there_is_no_optional_clock_parameter_to_omit(self):
        import inspect
        self.assertNotIn("clock", inspect.signature(observe_native_auth).parameters)

    def test_item14_an_acquisition_during_the_cli_calls_is_not_future_dated(self):
        before = tnao.NOW - 3  # the sample taken BEFORE the CLI calls
        self.assertEqual(self.observe(now=tnao.NOW, after=tnao.NOW).evidence, "lease_bound")
        # the same stale pre-acquisition sample, with no caller-supplied clock at all
        self.assertEqual(self.observe(now=before, after=tnao.NOW + 1).evidence, "lease_bound")

    def test_item14_the_resample_cannot_run_backwards_or_outlive_the_lease_or_freshness(self):
        before = tnao.NOW - 3
        self.assertNotEqual(self.observe(now=before, after=before - 1).evidence, "lease_bound")
        self.assertNotEqual(self.observe(now=before, after=float("nan")).evidence, "lease_bound")
        self.assertNotEqual(
            self.observe(now=before, after=lambda: 1 / 0).evidence, "lease_bound")
        # the lease was valid before the CLI calls and expired by the time they returned
        self.assertNotEqual(
            self.observe(now=before, after=tnao.NOW + 1, lease_expires=tnao.NOW).evidence,
            "lease_bound")
        # freshness still bounds the acquisition against the later sample
        self.assertNotEqual(self.observe(now=before, after=tnao.NOW + 4000).evidence, "lease_bound")

    def test_item14_an_untrusted_log_gives_no_sample_and_holds(self):
        binding, pcode, group, buckets, make_prod, make_ver = self._claude_case()
        producer = make_prod(TrustedAcquisitionLog(clock=lambda: tnao.NOW, log_id="x"))
        producer.acquisition_log = object()  # not a TrustedAcquisitionLog
        result = observe_native_auth(
            binding, producer_code=pcode, trusted_producers={pcode: producer},
            provenance_verifier=register_provenance_verifier(make_ver()), now=tnao.NOW,
            lease=dict(tnao._active_lease(binding)), purpose="activation",
            activation_challenge="chal-1", requested_group=group, requested_plan="subscription")
        self.assertNotEqual(result.evidence, "lease_bound")


class ExecutableBoundToTheProducer(_BindingWorld):
    """Item 9: the allowlist is required and the launched argv[0] is the very file
    (realpath, device, inode) the registered producer observed."""

    def _claude_runner(self, name):
        for harness, binding, pcode, group, buckets, make_prod, make_ver in self._harness_cases():
            if harness != "claude":
                continue
            log = TrustedAcquisitionLog(clock=lambda: tnao.NOW, log_id=name)
            prod = make_prod(log)
            ver = register_provenance_verifier(make_ver())
            reg = cmr.QualifiedProducerRegistration(pcode, prod, ver)
            runner, kwargs, dispatcher, *_ = self._run_case(
                binding, harness, pcode, group, buckets, make_prod, make_ver, prod, ver, reg)
            return reg, runner, kwargs, dispatcher
        raise AssertionError("no claude case")

    def _scratch(self):
        import tempfile
        root = Path(tempfile.mkdtemp(dir=Path.home() / ".yggterm/scratchpad"))
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        return root

    def test_item9_a_different_executable_is_refused_before_dispatch(self):
        reg, runner, kwargs, dispatcher = self._claude_runner("exe-other")
        other = self._scratch() / "other-exe"
        shutil.copyfile(sys.executable, other)  # same bytes, different inode
        other.chmod(0o700)
        kwargs["command"] = [str(other), "-I", "-c", "pass"]
        with self.assertRaises(cmr.ManagedRunnerHold) as raised:
            runner.run(**kwargs)
        self.assertEqual(raised.exception.detail.get("reason"), "executable_mismatch")
        self.assertFalse(dispatcher.reached)

    def test_item9_a_relative_or_missing_argv0_never_resolves(self):
        reg, runner, kwargs, dispatcher = self._claude_runner("exe-relative")
        for argv0 in ("python3", "./python3", "/nonexistent/claude", ""):
            kwargs["command"] = [argv0, "-I", "-c", "pass"]
            with self.assertRaises(cmr.ManagedRunnerHold) as raised:
                runner.run(**kwargs)
            self.assertEqual(raised.exception.detail.get("reason"), "executable_mismatch", argv0)
        self.assertFalse(dispatcher.reached)

    def test_item9_a_producer_that_names_no_executable_refuses_every_launch(self):
        refusal = cmr._executable_refusal
        cmd = [sys.executable, "-c", "pass"]
        self.assertEqual(refusal(object(), cmd), "executable_unobserved")
        silent = mock.Mock()
        silent.executable_identity = lambda: None
        self.assertEqual(refusal(silent, cmd), "executable_unobserved")
        broken = mock.Mock()
        broken.executable_identity = mock.Mock(side_effect=RuntimeError("x"))
        self.assertEqual(refusal(broken, cmd), "executable_unobserved")

    @staticmethod
    def _sealing(producer, sealed):
        """Give the producer double a log that seals ``sealed`` under challenge 'chal-x'."""
        log = TrustedAcquisitionLog(clock=lambda: tnao.NOW)
        log.append(nonce="chal-x", payload={}, acquired_at=tnao.NOW, executable=sealed)
        producer.acquisition_log = log
        return "chal-x"

    def test_item9_a_symlink_to_the_observed_file_is_the_same_executable(self):
        reg, runner, kwargs, dispatcher = self._claude_runner("exe-symlink")
        link = self._scratch() / "claude-link"
        os.symlink(sys.executable, link)
        from .native_auth_observation import resolve_executable_identity
        stub = mock.Mock()
        stub.executable_identity = reg.producer.executable_identity
        chal = self._sealing(stub, resolve_executable_identity(sys.executable))
        self.assertIsNone(cmr._executable_refusal(stub, [str(link), "-c", "pass"], chal))
        self.assertEqual(cmr._executable_refusal(stub, [str(link) + "-x", "-c", "pass"], chal),
                         "executable_mismatch")

    def test_item9_a_hardlink_is_the_same_file_and_a_swapped_file_is_not(self):
        from .native_auth_observation import resolve_executable_identity
        scratch = self._scratch()
        observed_file, alias = scratch / "observed", scratch / "alias"
        shutil.copyfile(sys.executable, observed_file)
        observed_file.chmod(0o700)
        os.link(observed_file, alias)
        producer = mock.Mock()
        producer.executable_identity = lambda: resolve_executable_identity(str(observed_file))
        chal = self._sealing(producer, resolve_executable_identity(str(observed_file)))
        # another path to the same device and inode is the same executable
        self.assertIsNone(cmr._executable_refusal(producer, [str(alias), "-c", "pass"], chal))
        self.assertIsNone(cmr._executable_refusal(producer, [str(observed_file), "-c", "pass"], chal))
        # the observed path, same bytes, but a new inode is a different executable
        pinned = resolve_executable_identity(str(observed_file))
        producer.executable_identity = lambda: pinned
        observed_file.unlink()
        alias.unlink()
        shutil.copyfile(sys.executable, observed_file)
        observed_file.chmod(0o700)
        self.assertEqual(cmr._executable_refusal(producer, [str(observed_file), "-c", "pass"]),
                         "executable_mismatch")

    def test_item9_the_grant_rechecks_the_executable_and_the_credential_context(self):
        reg, runner, kwargs, dispatcher = self._claude_runner("exe-grant")
        captured = {}

        class Capture:
            reached = False

            def dispatch(self, store, **kw):
                captured.update(kw)
                raise rt._Reached()

        kwargs["dispatcher"] = Capture()
        with self.assertRaises(cmr.ManagedRunnerHold):
            runner.run(**kwargs)
        self.assertIn("authorize", captured)
        authorize, request = captured["authorize"], kwargs["request"]
        # the attempt the case minted and the lease job it reserved
        attempt_r, job_r = self.last_run_case
        plan = {"job_id": job_r, "attempt_id": attempt_r,
                "command_digest": cmr.jobs.digest(tuple(kwargs["command"])),
                "environment_digest": cmr.jobs.digest(dict(kwargs["environment"])),
                "cwd": [captured["cwd"] if isinstance(captured["cwd"], str) else str(captured["cwd"]), 0, 0],
                "stdin_digest": cmr._sha256(request.brief),
                "local_subject_digest": request.snapshot_sha256}
        state = {"job_id": job_r, "attempt": {"attempt_id": attempt_r},
                 "envelope": {"original_request_sha256": request.digest,
                              "artifact_sha256": request.snapshot_sha256}}
        self.assertTrue(authorize(plan, state), "the positive control must grant")
        with mock.patch.object(cmr, "_executable_refusal", return_value="executable_mismatch"):
            self.assertFalse(authorize(plan, state))
        with mock.patch.object(cmr, "_credential_context_refusal", return_value="credential_context_mismatch"):
            self.assertFalse(authorize(plan, state))


class ExecutableAllowlistRequired(callsite._CallsiteBase):
    def test_item9_a_policy_without_an_allowlist_is_not_valid(self):
        for policy in ({"mode": "strict", "require_plan_binding": True},
                       {"mode": "strict", "require_plan_binding": True, "allowed_executables": []}):
            self.assertIsNone(cme._validate_policy(policy))
            with self.assertRaises(ValueError):
                cme.build_policy_authorizer(policy, "codex")

    def test_item9_the_authorizer_judges_argv0_by_realpath_device_and_inode(self):
        import pwd
        import tempfile
        # the fixture patches $HOME; scratch goes to the account's real disk-backed home
        scratch = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".yggterm/scratchpad"
        root = Path(tempfile.mkdtemp(dir=scratch))
        self.addCleanup(lambda: shutil.rmtree(root, ignore_errors=True))
        real = root / "tool"
        shutil.copyfile(sys.executable, real)
        real.chmod(0o700)
        link, hard, copy = root / "link", root / "hard", root / "copy"
        os.symlink(real, link)
        os.link(real, hard)
        shutil.copyfile(real, copy)
        copy.chmod(0o700)
        auth = cme.build_policy_authorizer(
            {"mode": "strict", "require_plan_binding": True, "allowed_executables": [str(real)]}, "codex")

        def plan(argv0):
            return {"route": {"harness": "codex"}, "argv": [argv0, "x"], "env": {}, "cwd": "/w",
                    "job_id": "j", "attempt_id": "a"}

        self.assertTrue(auth(plan(str(real)), {}))
        self.assertTrue(auth(plan(str(link)), {}))   # realpath reaches the allowlisted file
        self.assertTrue(auth(plan(str(hard)), {}))   # same device and inode
        self.assertFalse(auth(plan(str(copy)), {}))  # same bytes, different file
        self.assertFalse(auth(plan("tool"), {}))     # relative never resolves
        self.assertFalse(auth(plan("/nonexistent/tool"), {}))
        # the allowlisted name is re-resolved at every check: swapping the file out
        # from under the name drops the old identity
        real.unlink()
        shutil.copyfile(sys.executable, real)
        real.chmod(0o700)
        self.assertFalse(auth(plan(str(hard)), {}))
        self.assertTrue(auth(plan(str(real)), {}))


class EnrollmentThroughTheReceiptAuthority(callsite._CallsiteBase):
    """Enrollment -> factory-built authority -> main, over the dispatcher's real
    evidence layout (no Dispatcher.root handed to the authority by the test)."""

    def test_item16_enrolled_dispatch_releases_and_the_factory_authority_verifies(self):
        world = rt.ComposerManagedRunnerTests("test_verified_exit_real_child_releases_exactly_once")
        world.setUp()
        self.addCleanup(world.doCleanups)
        os.chmod(world.worker.base, 0o700)
        home = mock.patch.dict(os.environ, {"HOME": str(world.worker.base)})
        home.start()
        self.addCleanup(home.stop)

        captured = {}

        def capture(runner, request, selection, receipt_authority=None):
            captured["request"] = request
            return None, None, 99

        with mock.patch.object(cr, "_run_managed_review", side_effect=capture):
            self.assertEqual(cr.main(managed_review=lambda request: None,
                                     receipt_authority=cr.ManagedReceiptAuthority.__new__(
                                         cr.ManagedReceiptAuthority)), 99)
        request = captured["request"]
        ctx = world._prepare_context(request)
        ctx.pop("authorize")
        lease_file = Path(world.last_lease.authority_path)
        lease_file.chmod(0o600)
        stat = os.stat(lease_file)
        world.last_lease.bind_identity((stat.st_dev, stat.st_ino))
        enrollment = world.worker.base / "enrollment.json"
        # the enrolled evidence root is exactly the root the dispatcher was built on
        evidence_root = ctx["dispatcher"].root.parent
        self.assertEqual(ctx["dispatcher"].root, evidence_root / "ops")
        self._write_enrollment(enrollment, lease_authority_path=str(lease_file),
                               dispatch_root=str(evidence_root))
        built = cme.build_managed_dispatch(
            {"enrollment_path": str(enrollment)},
            dependencies=cme.ManagedDependencies(
                prepare=lambda _req: dict(ctx), native_decoder=world._decode_native,
                producer=rt._STACK_PRODUCER, verifier=rt._STACK_VERIFIER,
                allow_local_lease_authority=True))
        self.assertIsInstance(built, cme.ManagedDispatch)
        self.assertEqual(built.receipt_authority.ops_root, ctx["dispatcher"].root)
        self.assertIs(built.runner.receipt_authority, built.receipt_authority)
        rc = cr.main(managed_review=built.runner, receipt_authority=built.receipt_authority)
        self.assertEqual(rc, 0, cr._emit.call_args_list[-3:])
        self.assertEqual(cr.read_marker()["status"], "advisory-ok")
        self.assertEqual(world.last_lease.get_lease(world.last_attempt).state, LeaseState.RELEASED)


class EvidenceBarrierSweepTests(unittest.TestCase):
    """Class sweep S1: every barrier calls verify_attempt_evidence and fails closed."""

    def test_all_barriers_call_verify_attempt_evidence(self):
        """Every release/accept/replay point CALLS the one evidence barrier
        (``verify_attempt_evidence`` or its detail form): directly, or (recovery)
        through the function the state's action calls. Checked on the AST call graph
        of the module, not by text search."""
        import ast

        barrier = {"verify_attempt_evidence", "_verify_attempt_evidence_detail", "_verify_attempt_evidence"}  # the result-type core (cycle 19 K2); the two public names are adapters over it

        def graph(module):
            """name -> (barrier-relevant calls, referenced names) for every function
            (at any depth) and every module-level assignment (the action table)."""
            tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
            calls, refs = {}, {}

            def record(name, node):
                called = set()
                for c in ast.walk(node):
                    if isinstance(c, ast.Call):
                        f = c.func
                        called.add(f.attr if isinstance(f, ast.Attribute)
                                   else getattr(f, "id", ""))
                calls.setdefault(name, set()).update(called)
                refs.setdefault(name, set()).update(
                    n.id for n in ast.walk(node) if isinstance(n, ast.Name))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    record(node.name, node)
            for node in tree.body:
                if isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            record(target.id, node.value)
            return calls, refs

        def reaches(calls, refs, start, depth=6):
            seen, frontier = set(), {start}
            for _ in range(depth):
                nxt = set()
                for fn in frontier:
                    if calls.get(fn, set()) & barrier:
                        return True
                    nxt |= (calls.get(fn, set()) | refs.get(fn, set())) & set(calls)
                seen |= frontier
                frontier = nxt - seen
            return False

        cr_calls, cr_refs = graph(cr)
        cmr_calls, _ = graph(cmr)
        direct = [
            ("normal_release_runner", cmr_calls, "_verify_and_release"),
            ("authority_derive", cr_calls, "_derive_result"),
            ("already_reviewed_and_publish", cr_calls, "_dispatch_run"),
            ("artifact_reader", cr_calls, "read_managed_artifact"),
            ("recovery_terminal_verification", cr_calls, "_verified_terminal"),
            ("recovery_acceptance", cr_calls, "_accepted_durably_result"),
        ]
        for label, calls, fn in direct:
            with self.subTest(barrier=label):
                self.assertTrue(calls[fn] & barrier, f"{fn} does not call the barrier")
        for label, fn in (
            ("authority_derive", "_derive_result"),
            ("recovery_acceptance", "_accepted_durably_result"),
            ("recovery_terminal_verification", "_verified_terminal"),
            ("already_reviewed_and_publish", "_dispatch_run"),
            ("artifact_reader", "read_managed_artifact"),
        ):
            with self.subTest(barrier=label, typed_core=True):
                self.assertIn("_verify_attempt_evidence", cr_calls[fn],
                              f"{fn} does not call the typed _verify_attempt_evidence core")
        # recovery: every action that RELEASES a terminal lease or CLEARS after one
        # reaches the barrier, and the release/finish actions are the table's
        for state, fn in ((cr.ST_TERMINAL_UNRELEASED, "_act_release_terminal"),
                          (cr.ST_TERMINAL_RELEASED, "_act_finish_terminal")):
            with self.subTest(barrier="recovery_release", state=state):
                self.assertIs(cr._RECOVERY_ACTIONS[state], getattr(cr, fn))
                self.assertIn("_verified_terminal", cr_calls[fn])
        with self.subTest(barrier="recovery_release", state="finish_accepts_via_barrier"):
            self.assertIn("_accepted_durably_typed", cr_calls["_finish_terminal"])
            self.assertIn("_accepted_durably_result", cr_calls["_accepted_durably_typed"])
            self.assertIn("_verify_attempt_evidence", cr_calls["_accepted_durably_result"])
        self.assertTrue(reaches(cr_calls, cr_refs, "_recover_one_managed_intent"))
        # _dispatch_run calls it at BOTH already-reviewed and pre-publication
        d_start = Path(cr.__file__).read_text(encoding="utf-8").index("def _dispatch_run(")
        d_src = Path(cr.__file__).read_text(encoding="utf-8")[d_start:]
        d_src = d_src[:d_src.find("\ndef ", 10)]
        # (either call form of the ONE barrier; replay uses the detail form for its reason)
        self.assertGreaterEqual(d_src.count("verify_attempt_evidence(")
                                + d_src.count("_verify_attempt_evidence_detail("), 2)
        self.assertIn("accepted_attempt", d_src)

    def test_unreadable_exit_receipt_and_stderr_seal_refused_at_release(self):
        for target in ("exit_receipt", "stderr_seal"):
            with self.subTest(target=target):
                world = _RunnerWorld()
                world.setUp()
                self.addCleanup(world.doCleanups)
                self.addCleanup(world.tearDown)
                req, ctx, _authority, runner = world.happy(f"rel-{target}")
                dispatcher = ctx["dispatcher"]
                real_confirm = dispatcher.confirm_durable

                def break_after_runner_check(operation_id):
                    real_confirm(operation_id)
                    if target == "exit_receipt":
                        for p in ctx["store"].root.iterdir():
                            if p.is_file():
                                p.unlink()
                    else:
                        (dispatcher.root / operation_id / "stderr").unlink()

                with mock.patch.object(dispatcher, "confirm_durable", break_after_runner_check):
                    with self.assertRaises(cmr.ManagedRunnerHold) as raised:
                        runner.run(request=req, **ctx)
                self.assertEqual(raised.exception.code, "lease_release_failed")
                self.assertEqual(
                    world.last_lease.get_lease(world.last_attempt).state,
                    LeaseState.STARTING,
                )

    def test_legacy_marker_never_yields_already_reviewed_on_managed_path(self):
        env = EnrollmentThroughTheReceiptAuthority()
        env.setUp()
        self.addCleanup(env.doCleanups)
        self.addCleanup(env.tearDown)
        env._patch_review_env()
        data = cr.OUTBOX.read_bytes()
        outbox_sha = hashlib.sha256(data).hexdigest()
        rows, faults = cr.load_outbox_bytes(data)
        self.assertEqual(faults, [])
        batch, _ = cr.build_batch(rows)
        cr.write_marker({
            "protocol": cr.REVIEW_PROTOCOL,
            "batch": batch,
            "outbox_sha256": outbox_sha,
            "status": "advisory-ok",
            "review_dir": str(cr.REVIEWS / f"batch-{batch}"),
        })
        cr._emit.reset_mock()
        hold_runner = cr.ManagedHoldRunner("managed-enrolled", reason="refused_before_dispatch")
        rc = cr.main(managed_review=hold_runner)
        self.assertEqual(rc, 2)
        emitted = [c[0][0] for c in cr._emit.call_args_list]
        self.assertTrue(all(e.get("why") != "already-reviewed" for e in emitted))

    def test_corrupt_artifact_refused_at_already_reviewed(self):
        env = MarkerReplay()
        env.setUp()
        self.addCleanup(env.doCleanups)
        self.addCleanup(env.tearDown)
        env.first_run()
        marker = cr.read_marker()
        art = (cr.STATE / marker["review_dir"] / "private-evidence" / "attempts"
               / marker["attempt_id"] / "verdict.json")
        art.write_text('{"corrupt": true}\n', encoding="utf-8")
        cr._emit.reset_mock()
        rc = env._managed_main(env._stub_runner())
        self.assertEqual(rc, 2)
        emitted = cr._emit.call_args[0][0]
        self.assertEqual(emitted["status"], "hold:managed-reconciliation")
        self.assertNotEqual(emitted.get("why"), "already-reviewed")

    def test_unsynced_marker_refused_by_artifact_reader(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state"
            state.mkdir()
            payload = b'{"ok": true}\n'
            marker = {
                "protocol": cr.REVIEW_PROTOCOL,
                "status": "advisory-ok",
                "review_dir": "reviews/batch-test",
                "artifacts": {
                    "attempt_id": "attempt-1",
                    "verdict_json_sha256": hashlib.sha256(payload).hexdigest(),
                },
            }
            art = state / "reviews/batch-test/private-evidence/attempts/attempt-1/verdict.json"
            art.parent.mkdir(parents=True)
            art.write_bytes(payload)
            (state / "dispatch.json").write_text(json.dumps(marker), encoding="utf-8")
            with mock.patch.object(cr, "_marker_durable_at", return_value=False):
                with self.assertRaises(OSError):
                    cr.read_managed_artifact(
                        "verdict.json", state_root=state,
                        receipt_authority=dispatch_tests.fixture_read_authority())

    def test_substituted_terminal_digest_field_refused_on_recovery(self):
        world = _RunnerWorld()
        world.setUp()
        self.addCleanup(world.doCleanups)
        self.addCleanup(world.tearDown)
        req, ctx, authority, runner = world.happy("subst")
        dispatcher = ctx["dispatcher"]
        ctx["lease_release"] = mock.Mock(side_effect=OSError("simulated_crash_before_release"))
        with self.assertRaises(cmr.ManagedRunnerHold):
            runner.run(request=req, **ctx)
        self.assertEqual(world.last_lease.get_lease(world.last_attempt).state, LeaseState.STARTING)
        op_dirs = list(dispatcher.root.iterdir())
        self.assertEqual(len(op_dirs), 1)
        op_dir = op_dirs[0]
        term_path = op_dir / cr._TERMINAL_EVIDENCE
        tampered = json.loads(term_path.read_text(encoding="utf-8"))
        tampered["snapshot_sha256"] = "f" * 64
        term_path.write_text(
            json.dumps(tampered, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n",
            encoding="utf-8",
        )
        batch = "0123456789abcdef"
        batch_dir = world.paths / "reviews" / f"batch-{batch}"
        batch_dir.mkdir(parents=True, exist_ok=True)
        (batch_dir / cr._MANAGED_INTENT).write_text(
            json.dumps({"schema": 1, "request_sha256": req.digest, "intent_id": "i1", "binding": True}) + "\n",
            encoding="utf-8",
        )
        cr.write_managed_binding(authority.dispatch_root, batch, {
            "schema": 1, "batch": batch, "intent_sha256": req.digest, "intent_id": "i1",
            "operation_id": op_dir.name, "job_id": tampered["job_id"], "attempt_id": tampered["attempt_id"],
            "lease_binding_id": tampered["binding_id"], "store_root": str(ctx["store"].root),
            "dispatch_root": str(authority.dispatch_root), "broker_root": "",
        })
        held = cr._recover_one_managed_intent(batch_dir, authority)
        self.assertIsNotNone(held)
        self.assertEqual(held[0], "hold:managed-reconciliation")
        self.assertEqual(world.last_lease.get_lease(world.last_attempt).state, LeaseState.STARTING)

    def test_verdict_expanding_past_4mib_on_serialization_holds(self):
        env = MarkerReplay()
        env.setUp()
        self.addCleanup(env.doCleanups)
        self.addCleanup(env.tearDown)
        env._patch_review_env()
        data = cr.OUTBOX.read_bytes()
        rows, _ = cr.load_outbox_bytes(data)
        batch, entries = cr.build_batch(rows)
        # < 1 MiB raw stdout (passes _MANAGED_OUTPUT_CAP), expands > 4 MiB in verdict.json
        filler = "\x01" * 750_000
        self.assertLess(len(filler.encode("utf-8")), cr._MANAGED_OUTPUT_CAP)
        runner = env._stub_runner(reason=filler)
        cr._emit.reset_mock()
        rc = env._managed_main(runner)
        self.assertEqual(rc, 2)
        emitted = cr._emit.call_args[0][0]
        self.assertEqual(emitted["status"], "hold:managed-output-cap")
        self.assertNotEqual(cr.read_marker().get("status"), "advisory-ok")


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
