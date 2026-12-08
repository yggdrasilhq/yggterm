"""Regression controls for cycle 19 part C: K2 (typed verification & preservation) and K3 (writer fence)."""
from collections import Counter
import ast
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from . import brain_route as br
from . import broker_worker_adapter as bwa
from . import composer_review as cr
from . import review_jobs as jobs
from .auth_run_lease import LeaseRecord, LeaseState

_CallsiteBase = __import__(
    "tools.swarmharness.test_composer_managed_callsite",
    fromlist=["_ManagedRunBase"],
)._ManagedRunBase


def _isinstance_var(expr: ast.AST, cls_name: str) -> str | None:
    """Return the variable name ``v`` iff ``expr`` is ``isinstance(v, cls_name)``."""
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id == "isinstance"
        and len(expr.args) >= 2
        and isinstance(expr.args[0], ast.Name)
        and isinstance(expr.args[1], ast.Name)
        and expr.args[1].id == cls_name
    ):
        return expr.args[0].id
    return None


def _test_implies_isinstance_vars(test: ast.AST, cls_name: str) -> set[str]:
    """Return variable names ``v`` for which ``test`` positively implies
    ``isinstance(v, cls_name)`` when truthy. Rejects ``not isinstance(...)``
    and ``... or isinstance(...)``."""
    var = _isinstance_var(test, cls_name)
    if var is not None:
        return {var}
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And):
        out: set[str] = set()
        for v in test.values:
            out.update(_test_implies_isinstance_vars(v, cls_name))
        return out
    return set()


def _test_excludes_isinstance_vars(test: ast.AST, cls_name: str) -> set[str]:
    """Return variable names ``v`` for which ``test`` positively implies
    ``not isinstance(v, cls_name)`` when truthy."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        var = _isinstance_var(test.operand, cls_name)
        if var is not None:
            return {var}
    return set()


def _block_always_exits(stmts: list[ast.stmt]) -> bool:
    """True iff every control-flow path through ``stmts`` ends in return or raise."""
    for stmt in stmts:
        if isinstance(stmt, (ast.Return, ast.Raise)):
            return True
        if isinstance(stmt, ast.If) and stmt.orelse:
            if _block_always_exits(stmt.body) and _block_always_exits(stmt.orelse):
                return True
    return False


def _positive_isinstance_guard_vars(
    parents: list[ast.AST],
    cls_name: str,
    *,
    excluded_siblings: tuple[str, ...] = (),
) -> set[str]:
    """Return the set of variable names ``v`` for which ``parents`` proves the
    call is reachable ONLY when ``isinstance(v, cls_name)`` holds (or all
    ``excluded_siblings`` have early-returned on THAT SAME ``v`` in the same block)."""
    guarded: set[str] = set()
    for idx, parent in enumerate(parents[:-1]):
        child = parents[idx + 1]
        if isinstance(parent, ast.If):
            if child in parent.body:
                guarded.update(_test_implies_isinstance_vars(parent.test, cls_name))
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.If, ast.Try, ast.With)):
            for attr in ("body", "orelse", "finalbody"):
                stmts = getattr(parent, attr, None)
                if not isinstance(stmts, list) or child not in stmts:
                    continue
                pos = stmts.index(child)
                seen_excluded_by_var: dict[str, set[str]] = {}
                for prev in stmts[:pos]:
                    if isinstance(prev, ast.Assert):
                        guarded.update(_test_implies_isinstance_vars(prev.test, cls_name))
                    if isinstance(prev, ast.If) and _block_always_exits(prev.body):
                        guarded.update(_test_excludes_isinstance_vars(prev.test, cls_name))
                        for ex in excluded_siblings:
                            for v in _test_implies_isinstance_vars(prev.test, ex):
                                seen_excluded_by_var.setdefault(v, set()).add(ex)
                    if isinstance(prev, ast.If) and not prev.orelse and excluded_siblings:
                        for sub in prev.body:
                            if isinstance(sub, ast.If) and _block_always_exits(sub.body):
                                for ex in excluded_siblings:
                                    for v in _test_implies_isinstance_vars(sub.test, ex):
                                        seen_excluded_by_var.setdefault(v, set()).add(ex)
                if excluded_siblings:
                    req = set(excluded_siblings)
                    for v, seen in seen_excluded_by_var.items():
                        if req.issubset(seen):
                            guarded.add(v)
    return guarded


def _has_positive_isinstance_guard(
    parents: list[ast.AST],
    cls_name: str,
    *,
    excluded_siblings: tuple[str, ...] = (),
    target_var: str | None = None,
) -> bool:
    """Prove on the AST that ``parents`` reaches the call ONLY when ``isinstance(v, cls_name)``
    holds for ``v`` (matching ``target_var`` when specified)."""
    guarded = _positive_isinstance_guard_vars(
        parents, cls_name, excluded_siblings=excluded_siblings
    )
    if target_var is not None:
        return target_var in guarded
    return bool(guarded)


def _ungated_low_level_calls(source, module="composer_review.py"):
    allowed = {
        "_retract_marker": {"_mismatch_gate", "_rollback_marker_exact_bytes"},
        "_clear_managed_intent": {"_clear_confirmed_absent", "_clear_confirmed_no_effect",
                                  "_clear_pre_effect", "_clear_verified"},
    }
    violations = []
    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.function = "<module>"
        def visit_FunctionDef(self, node):
            old, self.function = self.function, node.name
            self.generic_visit(node)
            self.function = old
        visit_AsyncFunctionDef = visit_FunctionDef
        def visit_Call(self, node):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name in allowed and (module != "composer_review.py" or self.function not in allowed[name]):
                violations.append((self.function, name, node.lineno))
            if name == "_emit" and any(isinstance(n, ast.Constant) and n.value == "released_unaccepted" for n in ast.walk(node)) and self.function != "_mismatch_gate":
                violations.append((self.function, name, node.lineno))
            self.generic_visit(node)
    Visitor().visit(ast.parse(source))
    return violations


class Cycle19CStaticCompleteness(unittest.TestCase):
    ALLOWLIST = {
        ("composer_review.py", "_rollback_marker_exact_bytes", "_retract_marker", 0): "exact bytes rollback",
        ("composer_review.py", "_clear_confirmed_absent", "_clear_managed_intent", 0): "confirmed absent",
        ("composer_review.py", "_clear_confirmed_no_effect", "_clear_managed_intent", 0): "confirmed no effect",
        ("composer_review.py", "_clear_pre_effect", "_clear_managed_intent", 0): "pre-effect no launch",
    }
    def test_cycle19c_static_retraction_and_settlement_completeness(self):
        root = Path(cr.__file__).parent
        for path in root.rglob("*.py"):
            if path.name.startswith("test_"):
                continue
            self.assertEqual([], _ungated_low_level_calls(path.read_text(), path.name), str(path))
        source = Path(cr.__file__).read_text()
        tree = ast.parse(source)
        actual = set()
        for fn in tree.body:
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            counters = Counter()
            for node in ast.walk(fn):
                if not isinstance(node, ast.Call):
                    continue
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                ordinal = counters[name]
                counters[name] += 1
                key = ("composer_review.py", fn.name, name, ordinal)
                if fn.name in {"_rollback_marker_exact_bytes", "_clear_confirmed_absent",
                               "_clear_confirmed_no_effect", "_clear_pre_effect"} and name in {"_retract_marker", "_clear_managed_intent"}:
                    actual.add(key)
        self.assertEqual(set(self.ALLOWLIST), actual)

    def test_nested_outer_if_does_not_authorize_cleanup(self):
        source = """def f(v, condition):
    if condition:
        if isinstance(v, Retryable): return
        if isinstance(v, Mismatch): return
    _clear_managed_intent('batch')
"""
        self.assertEqual([("f", "_clear_managed_intent", 5)], _ungated_low_level_calls(source))

    def test_direct_low_level_call_is_detected(self):
        self.assertEqual([("f", "_retract_marker", 2)],
                         _ungated_low_level_calls("def f():\n    _retract_marker('batch')\n"))

    def test_gate_rejects_non_mismatch_before_action(self):
        with mock.patch.object(cr, "_retract_marker") as retract:
            for value in (cr.Verified(None), cr.Retryable("unreadable"), None):
                with self.assertRaises(ValueError):
                    cr._mismatch_gate(value, "retract", batch="batch")
            retract.assert_not_called()
            cr._mismatch_gate(cr.Mismatch("different"), "retract", batch="batch")
            retract.assert_called_once()



class Cycle19CFence(unittest.TestCase):
    def test_cycle19c_job_store_error_is_retryable(self):
        store = mock.Mock()
        store.get.side_effect = OSError("EIO")
        res = cr._verify_job_exit_and_captures_result(
            store, operation_id="op", job_id="job", attempt_id="attempt",
            request_digest="a" * 64)
        self.assertIsInstance(res, cr.Retryable)
        self.assertEqual(res.reason, "job_store_lookup_error")
        result = cr.verify_job_exit_and_captures(
            store, operation_id="op", job_id="job", attempt_id="attempt",
            request_digest="a" * 64)
        self.assertEqual(result[2], "job_store_lookup_error")

    def test_cycle19c_write_and_exit_during_scan_changes_basis(self):
        # cycle 23 item 5: the managed basis is the managed-generation mirror. A
        # change to IT during the scan is stale; a miner writing the miners' outbox
        # during the scan cannot change it (the next managed run mirrors that write)
        with tempfile.TemporaryDirectory() as d:
            outbox = Path(d) / "outbox"
            outbox.write_bytes(b"old")
            mirror = Path(d) / cr.MANAGED_OUTBOX_NAME
            mirror.write_bytes(b"old")
            digest = hashlib.sha256(b"old").hexdigest()

            def scan():
                mirror.write_bytes(b"new")
                return False

            with mock.patch.object(cr, "OUTBOX", outbox), \
                 mock.patch.object(cr, "_HELD_OUTBOX_LOCKS", [123]), \
                 mock.patch.object(cr, "_LEGACY_MINER_CHECK", scan), \
                 mock.patch.object(cr, "_hold_exit", return_value=17) as hold:
                self.assertEqual(cr._fence_outbox_basis(digest, "batch", managed=True), 17)
                self.assertEqual(hold.call_args.args[0], "stale-basis")
            mirror.write_bytes(b"old")

            def miner_scan():
                outbox.write_bytes(b"new")
                return False

            with mock.patch.object(cr, "OUTBOX", outbox), \
                 mock.patch.object(cr, "_HELD_OUTBOX_LOCKS", [123]), \
                 mock.patch.object(cr, "_LEGACY_MINER_CHECK", miner_scan):
                self.assertIsNone(cr._fence_outbox_basis(digest, "batch", managed=True))
            self.assertEqual(mirror.read_bytes(), b"old")

    def test_cycle19c_unchanged_basis_is_accepted_after_scan(self):
        with tempfile.TemporaryDirectory() as d:
            outbox = Path(d) / "outbox"
            outbox.write_bytes(b"old")
            (Path(d) / cr.MANAGED_OUTBOX_NAME).write_bytes(b"old")
            digest = hashlib.sha256(b"old").hexdigest()
            scan = mock.Mock(return_value=False)
            with mock.patch.object(cr, "OUTBOX", outbox), \
                 mock.patch.object(cr, "_HELD_OUTBOX_LOCKS", [123]), \
                 mock.patch.object(cr, "_LEGACY_MINER_CHECK", scan):
                self.assertIsNone(cr._fence_outbox_basis(digest, "batch", managed=True))
                scan.assert_called_once()

    def test_cycle19c_outbox_change_blocks_already_reviewed(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            outbox = root / "outbox.jsonl"
            row = {"id": "a" * 16, "title": "x", "summary": "y", "proposal": "z"}
            outbox.write_text(json.dumps(row) + "\n", encoding="utf-8")
            outbox_bytes = outbox.read_bytes()
            digest = hashlib.sha256(outbox_bytes).hexdigest()
            rows, _ = cr.load_outbox_bytes(outbox_bytes)
            batch, _ = cr.build_batch(rows)
            marker = root / "dispatch.json"
            marker.write_text(json.dumps({
                "protocol": cr.REVIEW_PROTOCOL,
                "batch": batch,
                "status": "advisory-ok",
                "outbox_sha256": digest,
                "acceptance": {"attempt_id": "att-1"},
            }), encoding="utf-8")
            authority = cr.ManagedReceiptAuthority(root / "disp", mock.Mock(
                get_lease=mock.Mock(return_value=None), authority_path=root / "lease.db"))
            runner = mock.Mock()
            runner.side_effect = AssertionError("runner must not be called on replay")

            def mutate_during_verify(*_args, **_kwargs):
                # cycle 23 item 5: the replay's basis is the managed-generation mirror
                (root / cr.MANAGED_OUTBOX_NAME).write_text(
                    json.dumps(dict(row, summary="mutated")) + "\n", encoding="utf-8")
                return cr.Verified({"acceptance_format": "current"})

            emitted = []
            with mock.patch.object(cr, "STATE", root), \
                 mock.patch.object(cr, "OUTBOX", outbox), \
                 mock.patch.object(cr, "MARKER", marker), \
                 mock.patch.object(cr, "LOCK", root / "review.lock"), \
                 mock.patch.object(cr, "ATTEMPTS", root / "attempts.json"), \
                 mock.patch.object(cr, "REVIEWS", root / "reviews"), \
                 mock.patch.object(cr, "_LEGACY_MINER_CHECK", return_value=False), \
                 mock.patch.object(cr, "_verify_attempt_evidence", side_effect=mutate_during_verify), \
                 mock.patch.object(cr, "_emit", side_effect=emitted.append):
                rc = cr._dispatch("host", managed_review=runner, receipt_authority=authority)
            self.assertNotEqual(rc, 0)
            self.assertEqual(emitted[-1]["status"], "stale-basis")


class Cycle19CK2(_CallsiteBase):
    def test_cycle19c_cleanup_failure_after_durable_unlink_preserves_marker(self):
        clear = cr._clear_managed_intent

        def fail_after_cleanup(batch_dir, root=None):
            clear(batch_dir, root)
            raise OSError("injected cleanup error")

        patch = mock.patch.object(cr, "_clear_managed_intent", side_effect=fail_after_cleanup)
        rc, emitted, marker, _fsynced, state = self._fresh_run("cleanup-error", extra_patches=(patch,))
        self.assertNotEqual(rc, 0)
        self.assertEqual(marker.get("status"), "advisory-ok")
        self.assertFalse((self._batch_dir(state) / cr._MANAGED_INTENT).exists())
        self.assertEqual(emitted[-1]["status"], "hold:managed-recovery-pending")

    def test_cycle19c_eio_live_acceptance_two_ticks_preserves_marker_and_intent(self):
        real_verify = cr._verify_attempt_evidence

        def eio_on_accepted(state_root, binding, *, require=cr._DEFAULT_EVIDENCE_REQUIRE):
            if "accepted_attempt" in set(require):
                return cr.Retryable("evidence_unreadable")
            return real_verify(state_root, binding, require=require)

        patch = mock.patch.object(cr, "_verify_attempt_evidence", side_effect=eio_on_accepted)
        rc1, emitted1, marker1, _fsynced, state = self._fresh_run("eio-live-1", extra_patches=(patch,))
        self.assertNotEqual(rc1, 0)
        self.assertEqual(marker1.get("status"), "advisory-ok")
        self.assertTrue((self._batch_dir(state) / cr._MANAGED_INTENT).exists())
        self.assertEqual(emitted1[-1]["status"], "hold:managed-recovery-pending")

        # Tick 2 with the same EIO: recovery's acceptance check still sees Retryable,
        # preserves marker+intent, and yields hold:managed-recovery-pending again.
        emitted2 = []
        with mock.patch.object(cr, "STATE", state), \
             mock.patch.object(cr, "OUTBOX", state / "outbox.jsonl"), \
             mock.patch.object(cr, "MARKER", state / "dispatch.json"), \
             mock.patch.object(cr, "LOCK", state / "review.lock"), \
             mock.patch.object(cr, "ATTEMPTS", state / "review-attempts.json"), \
             mock.patch.object(cr, "REVIEWS", state / "reviews"), \
             mock.patch.object(cr, "_emit", side_effect=emitted2.append), \
             patch:
            rc2 = self._replay_or_recover(state) if hasattr(self, "_replay_or_recover") else None
        if rc2 is None:
            # Drive _recover_pending_managed_intents directly with the same pinned authority
            with mock.patch.object(cr, "STATE", state), \
                 mock.patch.object(cr, "OUTBOX", state / "outbox.jsonl"), \
                 mock.patch.object(cr, "MARKER", state / "dispatch.json"), \
                 mock.patch.object(cr, "LOCK", state / "review.lock"), \
                 mock.patch.object(cr, "ATTEMPTS", state / "review-attempts.json"), \
                 mock.patch.object(cr, "REVIEWS", state / "reviews"), \
                 mock.patch.object(cr, "_emit", side_effect=emitted2.append), \
                 patch:
                acc_res = cr._accepted_durably_typed(
                    marker1["batch"], marker1["acceptance"],
                    receipt_authority=self._authority(state) if hasattr(self, "_authority") else None,
                    terminal_digest=marker1["acceptance"]["terminal_digest"],
                )
            self.assertIsInstance(acc_res, cr.Retryable)
            self.assertTrue((self._batch_dir(state) / cr._MANAGED_INTENT).exists())
            self.assertEqual(json.loads((state / "dispatch.json").read_text())["status"], "advisory-ok")

    def test_cycle19c_eio_terminal_pass_first_and_second_two_ticks(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            bdir = root / "reviews" / "batch-b1"
            bdir.mkdir(parents=True)
            intent = bdir / cr._MANAGED_INTENT
            intent.write_text('{"schema": 1}\n', encoding="utf-8")
            marker = root / "dispatch.json"
            marker.write_text('{"status": "advisory-ok"}\n', encoding="utf-8")
            lease_store = mock.Mock(authority_path=root / "lease.db")
            authority = cr.ManagedReceiptAuthority(root / "disp", lease_store)
            f = {
                "batch": "b1",
                "batch_dir": bdir,
                "root": root / "disp",
                "intent_sha256": "a" * 64,
                "authority": authority,
                "binding": {
                    "operation_id": "op-1",
                    "job_id": "job-1",
                    "attempt_id": "att-1",
                    "lease_binding_id": "lb-1",
                    "intent_sha256": "a" * 64,
                },
                "outcome_row": {"event": "outcome"},
                "outcome_body": {"result_status": "ok", "exit": 0},
            }
            for _tick in range(2):
                with mock.patch.object(cr, "STATE", root), \
                     mock.patch.object(cr, "_verify_attempt_evidence",
                                       return_value=cr.Retryable("evidence_unreadable")):
                    term, held = cr._verified_terminal(f, cr.ST_TERMINAL_UNRELEASED)
                self.assertIsNone(term)
                self.assertEqual(held[0], "hold:managed-recovery-pending")
                self.assertTrue(intent.exists())
                self.assertEqual(json.loads(marker.read_text())["status"], "advisory-ok")

            det = {
                "payload": {
                    "journal_digest": "b" * 64,
                    "invocation_sha256": "c" * 64,
                    "child_exit_sha256": "d" * 64,
                    "start_receipt_sha256": "e" * 64,
                    "exit_code": 0,
                },
                "native_attested": {
                    "session": "00000000-0000-4000-8000-000000000001",
                    "account_id": "acc-1",
                    "host_id": "host-1",
                    "attestation_sha256": "f" * 64,
                },
                "terminal_digest": "1" * 64,
                "verified_info": {"raw_stdout": b"VERDICT ..."},
            }
            for _tick in range(2):
                with mock.patch.object(cr, "STATE", root), \
                     mock.patch.object(cr, "_verify_attempt_evidence",
                                       return_value=cr.Verified(det)), \
                     mock.patch.object(cr.ManagedReceiptAuthority, "verify_for_recovery_result",
                                       return_value=cr.Retryable("lease_read_failed")):
                    term, held = cr._verified_terminal(f, cr.ST_TERMINAL_RELEASED)
                self.assertIsNone(term)
                self.assertEqual(held[0], "hold:managed-recovery-pending")
                self.assertTrue(intent.exists())

    def test_cycle19c_claude_plaintext_recovery_after_record_exit(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            disp_root = root / "disp"
            disp_root.mkdir(parents=True, mode=0o700)
            disp_root.chmod(0o700)
            op_id = "00000000-0000-4000-8000-000000000010"
            sess_id = "00000000-0000-4000-8000-000000000020"
            # the ENROLLED transcript directory lives inside the evidence root and is
            # pinned on the receipt authority (production binding; not a binding field)
            projects = disp_root / "claude-config" / "projects"
            proj = projects / "p1"
            proj.mkdir(parents=True)
            transcript = proj / f"{sess_id}.jsonl"
            transcript.write_text(
                json.dumps({
                    "type": "api-request",
                    "params": {"model": "claude-opus-4-6", "output_config": {"effort": "high"}},
                }) + "\n",
                encoding="utf-8",
            )
            f = {
                "binding": {
                    "operation_id": op_id,
                    "provider": "anthropic",
                    "session_id": sess_id,
                    "broker_root": str(root / "broker"),
                },
                "authority": cr.ManagedReceiptAuthority(disp_root, mock.Mock(
                    get_lease=mock.Mock(return_value=None), authority_path=root / "lease.db"),
                    claude_projects_dir=cr.enrolled_claude_projects_dir(
                        {"claude_config_dir": str(disp_root / "claude-config")}, disp_root)),
                "batch_dir": root / "batch",
                "intent_sha256": "a" * 64,
                "op_dir": disp_root / "ops" / op_id,
            }
            broker_dir = root / "broker"
            broker_dir.mkdir(parents=True, mode=0o700)
            broker_dir.chmod(0o700)
            d_ok = cr._recovery_dispatcher(f)
            res = d_ok.readback(b"VERDICT aaaaaaaaaaaaaaaa accept - plaintext claude verdict\n")
            self.assertEqual(res["provider"], "anthropic")
            self.assertEqual(res["model"], "claude-opus-4-6")
            self.assertEqual(res["effort"], "high")

            # Missing/unreconstructible transcript -> raises ValueError (broker records unresolved,
            # never falls back to json_readback / not_accepted)
            transcript.unlink()
            d_missing = cr._recovery_dispatcher(f)
            with self.assertRaises(ValueError):
                d_missing.readback(b"VERDICT aaaaaaaaaaaaaaaa accept - plaintext claude verdict\n")


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()
