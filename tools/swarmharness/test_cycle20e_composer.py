"""Cycle 20 part E tests for DELTA-19 items 6/19, 17 (K1), 18 (K2), and 22 (K6)."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.swarmharness import broker_worker_adapter as bwa
from tools.swarmharness import composer
from tools.swarmharness import composer_review as cr
from tools.swarmharness import durable_fs
from tools.swarmharness import test_cycle19a_durability_and_recovery as tc19a
from tools.swarmharness import test_cycle19c_fence as tc19c


def _journal_truncation_calls(source):
    """Find raw or generic truncation, regardless of adjacent classifiers."""
    found = []
    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.function = "<module>"
        def visit_FunctionDef(self, node):
            old, self.function = self.function, node.name
            self.generic_visit(node)
            self.function = old
        visit_AsyncFunctionDef = visit_FunctionDef
        def visit_Call(self, node):
            callee = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            destructive = callee in {"truncate", "ftruncate", "truncate_durable", "truncate_fd_durable"}
            if callee == "open":
                source_text = ast.unparse(node).lower()
                journal = any(word in source_text for word in ("journal", "ledger", "repair"))
                modes = list(node.args[1:2]) + [kw.value for kw in node.keywords if kw.arg == "mode"]
                if isinstance(node.func, ast.Attribute) and not (isinstance(node.func.value, ast.Name) and node.func.value.id == "os"):
                    modes += list(node.args[:1])
                truncate_flag = "o_trunc" in source_text or any(
                    isinstance(arg, ast.Constant) and isinstance(arg.value, str) and "w" in arg.value
                    for arg in modes)
                destructive = journal and truncate_flag
            if destructive:
                found.append((self.function, callee, node.lineno))
            self.generic_visit(node)
    Visitor().visit(ast.parse(source))
    return found

class Cycle20EK1Tests(unittest.TestCase):
    def test_cycle20e_k1_composer_outbox_writes_route_through_durable_fs(self):
        self.assertTrue(hasattr(composer, "durable_fs"))
        with tempfile.TemporaryDirectory() as tmp:
            outbox = Path(tmp) / "state" / "outbox.jsonl"
            with mock.patch.object(
                composer.durable_fs,
                "publish_atomic",
                wraps=durable_fs.publish_atomic,
            ) as spy:
                composer._atomic_append_jsonl(outbox, [{"id": "a", "title": "t"}])
                self.assertEqual(spy.call_count, 1)
                composer._atomic_write_jsonl(outbox, [{"id": "b", "title": "t2"}])
                self.assertEqual(spy.call_count, 2)
            rows = [json.loads(line) for line in outbox.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([r["id"] for r in rows], ["b"])

    def test_cycle20e_k1_scanner_discovers_all_nontest_modules(self):
        modules = tc19a._discover_k1_modules()
        expected: set[str] = set()
        for dirpath, dirnames, filenames in os.walk(tc19a.HERE):
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "__pycache__"]
            for fname in filenames:
                if not fname.endswith(".py") or fname.startswith("test_"):
                    continue
                rel = (Path(dirpath) / fname).relative_to(tc19a.HERE).as_posix()
                if rel != "durable_fs.py":
                    expected.add(rel)
        self.assertEqual(set(modules), expected)
        self.assertIn("introspection/store.py", modules)
        self.assertIn("introspection/adapters.py", modules)
        for key in tc19a.K1_EXEMPT_SITES:
            self.assertEqual(len(key), 4)
            self.assertIsInstance(key[3], int)


class Cycle20EK2Tests(unittest.TestCase):
    def test_cycle20e_k2_polarity_rejects_else_and_negated_isinstance(self):
        else_src = (
            "def f(v):\n"
            "    if isinstance(v, Mismatch):\n"
            "        pass\n"
            "    else:\n"
            "        _retract_marker('b')\n"
        )
        not_src = (
            "def f(v):\n"
            "    if not isinstance(v, Mismatch):\n"
            "        _retract_marker('b')\n"
        )
        true_src = (
            "def f(v):\n"
            "    if isinstance(v, Mismatch):\n"
            "        _retract_marker('b')\n"
        )

        def _chain_for_call(src: str) -> list[ast.AST]:
            tree = ast.parse(src)
            found: list[ast.AST] = []

            def walk(node: ast.AST, parents: list[ast.AST]) -> None:
                if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_retract_marker":
                    found.extend(parents + [node])
                for c in ast.iter_child_nodes(node):
                    if not found:
                        walk(c, parents + [node])

            walk(tree, [])
            return found

        self.assertFalse(tc19c._has_positive_isinstance_guard(_chain_for_call(else_src), "Mismatch"))
        self.assertFalse(tc19c._has_positive_isinstance_guard(_chain_for_call(not_src), "Mismatch"))
        self.assertTrue(tc19c._has_positive_isinstance_guard(_chain_for_call(true_src), "Mismatch"))

    def test_cycle20e_k2_guard_must_bind_to_acted_on_variable(self):
        """Negative controls: guarding a different variable or splitting sibling
        exclusions across different variables must fail."""
        wrong_var_src = (
            "def f(v, other):\n"
            "    if isinstance(other, Mismatch):\n"
            "        _retract_marker('b', verification=v)\n"
        )
        split_siblings_src = (
            "def f(v, other):\n"
            "    if isinstance(v, Retryable):\n"
            "        return\n"
            "    if isinstance(other, Mismatch):\n"
            "        return\n"
            "    _clear_managed_intent('b')\n"
        )
        same_siblings_src = (
            "def f(v):\n"
            "    if isinstance(v, Retryable):\n"
            "        return\n"
            "    if isinstance(v, Mismatch):\n"
            "        return\n"
            "    _clear_managed_intent('b')\n"
        )

        def _chain(src: str, target_callee: str) -> list[ast.AST]:
            tree = ast.parse(src)
            found: list[ast.AST] = []

            def walk(node: ast.AST, parents: list[ast.AST]) -> None:
                if isinstance(node, ast.Call) and getattr(node.func, "id", "") == target_callee:
                    found.extend(parents + [node])
                for c in ast.iter_child_nodes(node):
                    if not found:
                        walk(c, parents + [node])

            walk(tree, [])
            return found

        self.assertFalse(
            tc19c._has_positive_isinstance_guard(
                _chain(wrong_var_src, "_retract_marker"), "Mismatch", target_var="v"
            )
        )
        self.assertFalse(
            tc19c._has_positive_isinstance_guard(
                _chain(split_siblings_src, "_clear_managed_intent"),
                "Verified",
                excluded_siblings=("Retryable", "Mismatch"),
            )
        )
        self.assertTrue(
            tc19c._has_positive_isinstance_guard(
                _chain(same_siblings_src, "_clear_managed_intent"),
                "Verified",
                excluded_siblings=("Retryable", "Mismatch"),
                target_var="v",
            )
        )

    def test_cycle20e_k2_allowlist_keyed_per_callsite_with_ordinal(self):
        for key in tc19c.Cycle19CStaticCompleteness.ALLOWLIST:
            self.assertEqual(len(key), 4)
            self.assertIsInstance(key[3], int)


class Cycle20EK6Tests(unittest.TestCase):
    def test_cycle20e_k6_both_tail_repairs_use_shared_helper(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger_dir = root / "recovery"
            ledger_dir.mkdir()
            ledger = ledger_dir / cr._RECOVERY_LEDGER_NAME
            valid_row = json.dumps({"schema": 1, "outcome": "ok"}).encode("utf-8") + b"\n"
            corrupt_complete = valid_row + b"{not-json\n"
            torn = valid_row + b'{"schema":1,"partial'

            with mock.patch.object(
                durable_fs,
                "classify_unterminated_jsonl_tail",
                wraps=durable_fs.classify_unterminated_jsonl_tail,
            ) as spy:
                # 1. Recovery ledger: newline-terminated corrupt row is held (not truncated).
                ledger.write_bytes(corrupt_complete)
                fd = os.open(ledger, os.O_RDWR)
                try:
                    cr._repair_recovery_ledger_tail(fd, ledger_dir)
                finally:
                    os.close(fd)
                self.assertEqual(ledger.read_bytes(), corrupt_complete)
                self.assertGreaterEqual(spy.call_count, 1)

                # 2. Recovery ledger: unterminated torn fragment IS truncated.
                ledger.write_bytes(torn)
                fd = os.open(ledger, os.O_RDWR)
                try:
                    cr._repair_recovery_ledger_tail(fd, ledger_dir)
                finally:
                    os.close(fd)
                self.assertEqual(ledger.read_bytes(), valid_row)

                # 3. Dispatch journal: calls the exact same shared helper.
                calls_before = spy.call_count
                jpath = root / "journal.jsonl"
                row0 = {"event": "opened", "requested": {"prompt": "x"}, "fingerprint": "f0"}
                h0 = hashlib.sha256(
                    json.dumps(row0, sort_keys=True, separators=(",", ":")).encode("utf-8")
                ).hexdigest()
                j_line0 = (
                    json.dumps(
                        {"seq": 0, "prev": "0" * 64, "record_hash": h0, "row": row0},
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8")
                    + b"\n"
                )
                jpath.write_bytes(j_line0 + b'{"seq":1,"partial')
                self.assertTrue(bwa.repair_unterminated_journal_tail(jpath))
                self.assertEqual(jpath.read_bytes(), j_line0)
                self.assertGreater(spy.call_count, calls_before)

                # 4. Native auth observation acquisition + repair journals both call shared helper.
                from tools.swarmharness.native_auth_observation import TrustedAcquisitionLog
                obs_dir = root / "obs"
                obs_dir.mkdir(mode=0o700)
                acq_path = obs_dir / "acq.jsonl"
                acq = TrustedAcquisitionLog(acq_path)
                acq.append(nonce="n1", payload={"k": 1})
                kept_acq = acq_path.read_bytes()
                acq_path.write_bytes(kept_acq + b'{"acquisition_id":"torn')
                repair_path = acq_path.with_name(acq_path.name + ".repairs.jsonl")
                repair_path.write_bytes(b'{"truncated_bytes":')
                repair_path.chmod(0o600)
                calls_before = spy.call_count
                TrustedAcquisitionLog(acq_path)
                self.assertEqual(acq_path.read_bytes(), kept_acq)
                self.assertGreaterEqual(spy.call_count - calls_before, 2)

    def test_cycle21_k6_completeness_every_tail_truncation_uses_shared_helper(self):
        violations = []
        cross_part = []
        for name in tc19a._discover_k1_modules():
            source = (tc19a.HERE / name).read_text(encoding="utf-8")
            for fn, callee, line in _journal_truncation_calls(source):
                site = (name, fn, callee)
                if site == ("broker_worker_adapter.py", "repair_unterminated_journal_tail", "truncate_durable"):
                    cross_part.append((site, line))
                else:
                    violations.append((site, line))
        durable_sites = _journal_truncation_calls((tc19a.HERE / "durable_fs.py").read_text())
        self.assertEqual([("truncate_torn_jsonl_tail", "ftruncate")],
                         [(fn, callee) for fn, callee, _ in durable_sites])
        self.assertEqual([], violations)
        self.assertEqual(1, len(cross_part))

    def test_cycle22_k6_independent_truncation_is_detected(self):
        source = """def repair(fd):
    durable_fs.classify_unterminated_jsonl_tail(fd)
    os.ftruncate(fd, 0)
"""
        self.assertEqual([("repair", "ftruncate", 3)], _journal_truncation_calls(source))
        self.assertEqual([("repair", "open", 2)],
                         _journal_truncation_calls("def repair(journal):\n    journal.open('w')\n"))
        self.assertEqual([("repair", "open", 2)],
                         _journal_truncation_calls("def repair(journal):\n    os.open(journal, os.O_TRUNC)\n"))


class Cycle21K2K5RecoveryClassificationTests(unittest.TestCase):
    def test_act_cancel_and_clear_malformed_id_is_terminal_hold_and_preserves_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            batch_dir = root / "batch-b1"
            batch_dir.mkdir()
            intent = batch_dir / cr._MANAGED_INTENT
            marker = root / "marker.json"
            intent.write_text('{"intent_id":"i1"}\n', encoding="utf-8")
            marker.write_text('{"batch":"b1"}\n', encoding="utf-8")

            class _FakeLeaseStore:
                def __init__(self, exc):
                    self.exc = exc

                def release(self, attempt_id, *, expect_job_id=None, expect_binding_id=None):
                    raise self.exc

                def get_lease(self, attempt_id):
                    raise self.exc

            store = _FakeLeaseStore(ValueError("malformed attempt_id"))
            f = {
                "root": root,
                "batch": "b1",
                "batch_dir": batch_dir,
                "intent_sha256": "a" * 64,
                "binding": {
                    "operation_id": "op-1",
                    "job_id": "bad job!",
                    "attempt_id": "bad attempt!",
                    "lease_binding_id": "lb-1",
                },
                "authority": mock.Mock(lease_store=store),
            }
            act = cr._act_cancel_and_clear(cr.ST_UNOPENED_CANCELLABLE)
            held = act(f)
            self.assertEqual(held[0], "hold:managed-reconciliation")
            self.assertFalse(held.pending)
            self.assertTrue(intent.exists())
            self.assertTrue(marker.exists())

            store.exc = OSError("network timeout")
            pending = act(f)
            self.assertEqual(pending[0], "hold:managed-recovery-pending")
            self.assertTrue(pending.pending)

    def test_derive_attempt_state_malformed_attempt_id_is_binding_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reviews = root / "reviews"
            batch_dir = reviews / "batch-b1"
            batch_dir.mkdir(parents=True)
            ops_root = root / "ops"
            (ops_root / "op-1").mkdir(parents=True)
            digest = "b" * 64
            (batch_dir / cr._MANAGED_INTENT).write_text(
                json.dumps({"request_sha256": digest, "intent_id": "i1", "binding": True}),
                encoding="utf-8",
            )
            binding_path = cr._batch_file(root, "binding", "b1")
            binding_path.parent.mkdir(parents=True, exist_ok=True)
            binding_path.write_text(
                json.dumps({
                    "schema": 1,
                    "batch": "b1",
                    "intent_sha256": digest,
                    "intent_id": "i1",
                    "operation_id": "op-1",
                    "job_id": "job-1",
                    "attempt_id": "bad attempt!",
                    "lease_binding_id": "lb-1",
                    "store_root": str(root),
                    "dispatch_root": str(root),
                    "evidence_root": str(root),
                }),
                encoding="utf-8",
            )
            store = mock.Mock()
            store.get_lease.side_effect = ValueError("malformed attempt_id")
            authority = mock.Mock(dispatch_root=root, ops_root=ops_root, lease_store=store)
            with mock.patch.object(cr, "REVIEWS", reviews):
                state, _ = cr._derive_attempt_state(batch_dir, authority)
                self.assertEqual(state, cr.ST_BINDING_INVALID)
                store.get_lease.side_effect = OSError("connection refused")
                state_err, _ = cr._derive_attempt_state(batch_dir, authority)
                self.assertEqual(state_err, cr.ST_AUTHORITY_UNREACHABLE)

    def test_accepted_durably_and_verify_terminal_classify_validation_errors(self):
        binding = {
            "operation_id": "op-1",
            "job_id": "job-1",
            "lease_binding_id": "lb-1",
            "attempt_id": "att-1",
            "intent_sha256": "c" * 64,
        }
        with mock.patch.object(cr, "_verify_attempt_evidence", side_effect=ValueError("bad id")):
            res = cr._accepted_durably_result("b1", binding, terminal_digest="d" * 64)
            self.assertIsInstance(res, cr.Mismatch)
        with mock.patch.object(cr, "_verify_attempt_evidence", side_effect=OSError("io error")):
            res = cr._accepted_durably_result("b1", binding, terminal_digest="d" * 64)
            self.assertIsInstance(res, cr.Retryable)

        bad_job_store = mock.Mock()
        bad_job_store.get.side_effect = ValueError("bad job id")
        res = cr._verify_job_exit_and_captures_result(
            bad_job_store, operation_id="op-1", job_id="j1", attempt_id="a1", request_digest="e" * 64
        )
        self.assertIsInstance(res, cr.Mismatch)
        err_job_store = mock.Mock()
        err_job_store.get.side_effect = OSError("io error")
        res = cr._verify_job_exit_and_captures_result(
            err_job_store, operation_id="op-1", job_id="j1", attempt_id="a1", request_digest="e" * 64
        )
        self.assertIsInstance(res, cr.Retryable)


class Cycle21KLeaseJobIdTests(unittest.TestCase):
    def test_cycle21k_all_comparison_sites_use_lease_job_id_and_refuse_mismatch(self):
        from types import SimpleNamespace
        review_job_id = "review-job-" + "a" * 16
        lease_job_id = "lease-job-" + "b" * 16
        wrong_lease_job_id = "wrong-job-" + "c" * 16
        binding = {
            "attempt_id": "att-k-1",
            "job_id": review_job_id,
            "lease_job_id": lease_job_id,
            "lease_binding_id": "lb-k-1",
            "operation_id": "op-k-1",
            "intent_sha256": "d" * 64,
        }
        matching_row = SimpleNamespace(
            attempt_id="att-k-1",
            job_id=lease_job_id,
            binding_id="lb-k-1",
            host_id="host-1",
            state=SimpleNamespace(value="reserved"),
            terminal_ref=None,
        )
        review_job_row = SimpleNamespace(
            attempt_id="att-k-1",
            job_id=review_job_id,
            binding_id="lb-k-1",
            host_id="host-1",
            state=SimpleNamespace(value="reserved"),
            terminal_ref=None,
        )
        wrong_row = SimpleNamespace(
            attempt_id="att-k-1",
            job_id=wrong_lease_job_id,
            binding_id="lb-k-1",
            host_id="host-1",
            state=SimpleNamespace(value="reserved"),
            terminal_ref=None,
        )

        # Site 1: _lease_class
        self.assertEqual(cr._lease_class(matching_row, binding), "reserved")
        self.assertEqual(cr._lease_class(review_job_row, binding), "mismatch")
        self.assertEqual(cr._lease_class(wrong_row, binding), "mismatch")

        # Site 2: _tuple_condition (_release_args)
        class _Store:
            def __init__(self, row):
                self._row = row

            def get_lease(self, attempt_id):
                return self._row

            def release(self, attempt_id, *, terminal_ref=None, expect_job_id=None, expect_binding_id=None):
                return None

        self.assertEqual(
            cr._tuple_condition(_Store(matching_row), binding),
            {"expect_job_id": lease_job_id, "expect_binding_id": "lb-k-1"},
        )

        # Site 3: ManagedReceiptAuthority._row (used by verify_for_release_result)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = _Store(matching_row)
            store.authority_path = root / "leases.db"
            auth = cr.ManagedReceiptAuthority(dispatch_root=root, lease_store=store)
            term = cr.ManagedTerminalReceipt(
                terminal_digest="e" * 64,
                journal_digest="f" * 64,
                invocation_sha256="1" * 64,
                child_exit_sha256="2" * 64,
                start_receipt_sha256="3" * 64,
                job_id=review_job_id,
                attempt_id="att-k-1",
                operation_id="op-k-1",
                lease_state="pending",
                lease_terminal_ref="e" * 64,
                lease_job_id=lease_job_id,
            )
            payload = {"binding_id": "lb-k-1", "host_id": "host-1"}
            self.assertIs(auth._row(term, payload), matching_row)
            store._row = review_job_row
            self.assertIsNone(auth._row(term, payload))
            store._row = wrong_row
            self.assertIsNone(auth._row(term, payload))

        # Site 4: _verify_attempt_evidence (lease_unreleased)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            op_dir = root / "ops" / "op-k-1"
            op_dir.mkdir(parents=True)
            ev_binding = {
                **binding,
                "dispatch_root": str(root),
                "ops_root": str(root / "ops"),
                "lease_store": _Store(matching_row),
            }
            fake_rows = [
                {"event": "child_started"},
                {"event": "child_exited"},
                {"event": "outcome"},
                {"event": "native_attested", "host_id": "host-1"},
            ]
            with mock.patch.object(cr, "_journal_rows_result", return_value=cr.Verified(fake_rows)):
                res_ok = cr._verify_attempt_evidence(root, ev_binding, require=("lease_unreleased",))
                self.assertIsInstance(res_ok, cr.Verified)
                ev_binding["lease_store"] = _Store(review_job_row)
                res_rev = cr._verify_attempt_evidence(root, ev_binding, require=("lease_unreleased",))
                self.assertIsInstance(res_rev, cr.Mismatch)
                ev_binding["lease_store"] = _Store(wrong_row)
                res_wrong = cr._verify_attempt_evidence(root, ev_binding, require=("lease_unreleased",))
                self.assertIsInstance(res_wrong, cr.Mismatch)

    def test_cycle21k_legacy_binding_never_accepts_mismatching_lease_and_rejects_malformed(self):
        from types import SimpleNamespace
        legacy_job_id = "legacy-job-" + "a" * 16
        post21j_lease_job_id = "canonical-job-" + "b" * 16
        legacy_binding = {
            "attempt_id": "att-leg-1",
            "job_id": legacy_job_id,
            "lease_binding_id": "lb-leg-1",
            "operation_id": "op-leg-1",
            "intent_sha256": "d" * 64,
        }
        mismatching_row = SimpleNamespace(
            attempt_id="att-leg-1",
            job_id=post21j_lease_job_id,
            binding_id="lb-leg-1",
            host_id="host-1",
            state=SimpleNamespace(value="reserved"),
            terminal_ref=None,
        )
        matching_legacy_row = SimpleNamespace(
            attempt_id="att-leg-1",
            job_id=legacy_job_id,
            binding_id="lb-leg-1",
            host_id="host-1",
            state=SimpleNamespace(value="reserved"),
            terminal_ref=None,
        )
        # Legacy binding without lease_job_id refuses a mismatching (e.g. post-21J) lease
        self.assertEqual(cr._lease_class(mismatching_row, legacy_binding), "mismatch")
        self.assertEqual(cr._lease_class(matching_legacy_row, legacy_binding), "reserved")

        # Malformed lease_job_id raises ValueError and classifies as Mismatch reconciliation hold
        malformed_binding = {**legacy_binding, "lease_job_id": ""}
        with self.assertRaises(ValueError):
            cr._binding_lease_job_id(malformed_binding)
        try:
            cr._lease_class(matching_legacy_row, malformed_binding)
        except ValueError as exc:
            classified = cr._classify_recovery_or_verify_error(exc, retryable_reason="authority_unreachable")
            self.assertIsInstance(classified, cr.Mismatch)
        else:
            self.fail("expected ValueError for malformed lease_job_id")


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
