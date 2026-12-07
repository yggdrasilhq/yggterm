"""Cycle 19 part A tests for kinds K1 (directory-chain durability) and K6 (tail-repair + SQLite hot-journal recovery)."""

from __future__ import annotations

import ast
import errno
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from collections import Counter

from tools.swarmharness import broker_worker_adapter as bwa
from tools.swarmharness import composer_review as cr
from tools.swarmharness import review_invocation as broker_module
from tools.swarmharness import review_jobs as jobs
from tools.swarmharness import swarmconfig as sc
from tools.swarmharness import test_broker_worker_adapter as tbw

HERE = Path(cr.__file__).resolve().parent

def _discover_k1_modules() -> tuple[str, ...]:
    """Discover every non-test .py module recursively under tools/swarmharness
    (including subpackages and hyphenated scripts), excluding durable_fs.py itself."""
    found: list[str] = []
    for p in HERE.rglob("*.py"):
        rel = p.relative_to(HERE).as_posix()
        if any(part.startswith(".") or part == "__pycache__" for part in p.relative_to(HERE).parts[:-1]):
            continue
        if p.name.startswith("test_") or rel == "durable_fs.py":
            continue
        found.append(rel)
    return tuple(sorted(found))


# Cross-part sites owned by the parallel worker; ordinals are within each function.
K1_EXEMPT_SITES: dict[tuple[str, str, str, int], str] = {
    ("auth_lease_authority.py", "_flock", "open", 0): "cross-part b: advisory lock",
    ("broker_worker_adapter.py", "_op_lock", "open", 0): "cross-part b: advisory lock",
    ("broker_worker_adapter.py", "_supervise", "open", 0): "cross-part a: child capture streams sealed at exit",
    ("review_invocation.py", "launch", "write", 0): "cross-part b: invocation broker pipe/stdio write",
    ("review_invocation.py", "launch", "open", 0): "cross-part a: invocation broker stdio/record open",
    ("review_invocation.py", "launch", "open", 1): "cross-part a: invocation broker stdio/record open",
    ("review_invocation.py", "launch", "open", 2): "cross-part a: invocation broker stdio/record open",
    ("review_invocation.py", "launch", "write", 1): "cross-part b: invocation broker pipe/stdio write",
    ("review_invocation.py", "launch", "write", 2): "cross-part b: invocation broker pipe/stdio write",
    ("review_invocation.py", "launch", "write", 3): "cross-part b: invocation broker pipe/stdio write",
    ("review_jobs.py", "_locked", "mkdir", 0): "cross-part b: job store lock dir",
    ("review_jobs.py", "_locked", "open", 0): "cross-part b: advisory job lock",
    ("review_jobs.py", "_locked", "open", 1): "cross-part a: SQLite store initialization",
    ("review_jobs.py", "_recover_interrupted_transaction", "open", 0): "cross-part a: SQLite hot-journal recovery",
    ("review_jobs.py", "_recover_interrupted_transaction", "unlink", 0): "cross-part a: SQLite hot-journal recovery",
}


def _call_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    return getattr(func, "id", "")


def _is_raw_durable_write_call(call: ast.Call) -> bool:
    name = _call_name(call)
    if isinstance(call.func, ast.Attribute):
        if name in {"unlink", "rmdir", "touch"}:
            return True
        if (isinstance(call.func.value, ast.Name) and call.func.value.id == "os"
                and name in {"write", "ftruncate"}):
            return True
        if (isinstance(call.func.value, ast.Name) and call.func.value.id == "shutil"
                and name in {"copy", "copy2", "copyfile", "copytree", "move", "rmtree"}):
            return True
    if name == "replace":
        # Only flag os.replace(...) or Path.replace(target) (1 arg), not dataclasses.replace or str.replace(old, new).
        if not isinstance(call.func, ast.Attribute):
            return False
        is_os = isinstance(call.func.value, ast.Name) and call.func.value.id == "os"
        if not is_os and len(call.args) != 1:
            return False
    if name in ("mkdir", "makedirs", "replace", "rename", "link", "write_text", "write_bytes"):
        return True
    if name == "open":
        flags = {
            n.attr if isinstance(n, ast.Attribute) else getattr(n, "id", None)
            for arg in call.args
            for n in ast.walk(arg)
        }
        if flags & {"O_CREAT", "O_WRONLY", "O_RDWR", "O_APPEND", "O_TRUNC"}:
            return True
        modes = list(call.args[1:2]) + [k.value for k in call.keywords if k.arg == "mode"]
        if isinstance(call.func, ast.Attribute):
            modes += list(call.args[:1])
        return any(
            isinstance(m, ast.Constant) and isinstance(m.value, str) and set(m.value) & set("xaw+")
            for m in modes
        )
    return False


def _scan_k1_source(mod_name, source):
    tree = ast.parse(source, filename=mod_name)
    counts = Counter()
    sites = []
    def visit(node, fn_name, write_flags):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn_name, write_flags = node.name, set()
        elif isinstance(node, ast.Assign) and any(
            isinstance(x, ast.Attribute) and x.attr in {"O_CREAT", "O_WRONLY", "O_RDWR", "O_APPEND", "O_TRUNC"}
            for x in ast.walk(node.value)
        ):
            write_flags.update(t.id for t in node.targets if isinstance(t, ast.Name))
        if isinstance(node, ast.Call):
            cname = _call_name(node)
            indirect = (cname == "open" and len(node.args) > 1 and
                        isinstance(node.args[1], ast.Name) and node.args[1].id in write_flags)
            if _is_raw_durable_write_call(node) or indirect:
                base = (mod_name, fn_name, cname)
                ordinal = counts[base]
                counts[base] += 1
                sites.append(((*base, ordinal), node.lineno))
        for child in ast.iter_child_nodes(node):
            visit(child, fn_name, write_flags)
    visit(tree, "<module>", set())
    return sites


def _record_dir_fsyncs():
    synced: list[str] = []
    real_fsync = os.fsync

    def spy(fd: int):
        try:
            target = os.readlink(f"/proc/self/fd/{fd}")
            if os.path.isdir(target):
                synced.append(target)
        except OSError:
            pass
        return real_fsync(fd)

    return synced, spy


def _minimal_valid_cfg() -> dict:
    return tbw.policy_fixture()


class Cycle19AK1Tests(unittest.TestCase):
    def test_cycle19a_k1_pinned_publication_and_no_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pinned = root / "pinned"
            pinned.mkdir()
            fd = os.open(pinned, os.O_RDONLY | os.O_DIRECTORY)
            try:
                pinned.rename(root / "moved")
                pinned.mkdir()
                synced, spy = _record_dir_fsyncs()
                with mock.patch.object(os, "fsync", side_effect=spy):
                    cr.durable_fs.publish_atomic_at(fd, "record", b"durable")
                    cr.durable_fs.link_noreplace_at(fd, "record", "intent")
                self.assertEqual((root / "moved" / "intent").read_bytes(), b"durable")
                self.assertFalse((pinned / "record").exists())
                self.assertIn(str(root / "moved"), synced)
                with self.assertRaises(FileExistsError):
                    cr.durable_fs.link_noreplace_at(fd, "record", "intent")
            finally:
                os.close(fd)

    def test_cycle19a_k1_append_syncs_created_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger"
            synced, spy = _record_dir_fsyncs()
            with mock.patch.object(os, "fsync", side_effect=spy):
                fd = cr.durable_fs.open_append_durable(path)
                try:
                    cr.durable_fs.append_durable(fd, b"row\n")
                finally:
                    os.close(fd)
            self.assertEqual(path.read_bytes(), b"row\n")
            self.assertIn(tmp, synced)

    def test_cycle19a_k1_missing_floor_is_synced_and_invalid_floor_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            floor = root / 'new-floor'
            target = floor / 'nested' / 'leaf'
            synced, spy = _record_dir_fsyncs()
            with mock.patch.object(os, 'fsync', side_effect=spy):
                cr.durable_fs.make_dirs_durable(target, stop_at=floor)
            self.assertIn(str(root), synced)
            self.assertIn(str(floor), synced)
            self.assertIn(str(target.parent), synced)
            with self.assertRaises(ValueError):
                cr.durable_fs.sync_dir_chain(target, stop_at=root / 'other')

    def test_cycle19a_k1_enrollment_syncs_full_state_dir_chain_including_retry(self):
        with tempfile.TemporaryDirectory(prefix="c19a-enroll-") as tmp:
            base = Path(tmp)
            state = base / "swarm" / "composer"
            with mock.patch.object(cr, "STATE", state), \
                    mock.patch.object(cr, "MARKER", state / "dispatch.json"), \
                    mock.patch.dict(os.environ, {"HOME": str(base)}):
                synced, spy = _record_dir_fsyncs()
                with mock.patch.object(os, "fsync", side_effect=spy):
                    cr.record_managed_enrollment({"host": "h1"})
                self.assertIn(str(state), synced)
                self.assertIn(str(state.parent), synced)
                self.assertIn(str(base), synced)

                # Retry when directories already exist must still sync the chain.
                synced.clear()
                with mock.patch.object(os, "fsync", side_effect=spy):
                    cr.record_managed_enrollment({"host": "h1"})
                self.assertIn(str(state), synced)
                self.assertIn(str(state.parent), synced)
                self.assertIn(str(base), synced)

                # Control: marker is readable and reports enrolled.
                self.assertTrue(cr.managed_enrolled())

    def test_cycle19a_k1_swarmconfig_first_seal_and_receipt_sync_state_dir_chain(self):
        with tempfile.TemporaryDirectory(prefix="c19a-sc-") as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir(mode=0o755)
            cfg = _minimal_valid_cfg()
            cid = cfg["identity"]["change_id"]
            synced, spy = _record_dir_fsyncs()
            with mock.patch.object(os, "fsync", side_effect=spy):
                receipt = sc.accept(cfg, proposed_by="owner", state_dir=state_dir, change_id=cid)
            self.assertEqual(receipt["decision"], "accepted")

            cfg_dir = state_dir / "config"
            releases_dir = cfg_dir / "releases"
            receipts_dir = cfg_dir / "receipts"
            self.assertIn(str(state_dir), synced)
            self.assertIn(str(cfg_dir), synced)
            self.assertIn(str(releases_dir), synced)
            self.assertIn(str(receipts_dir), synced)
            # config/ must be synced AFTER receipts/ is created (not only before).
            last_receipts = max(i for i, p in enumerate(synced) if p == str(receipts_dir))
            last_cfg = max(i for i, p in enumerate(synced) if p == str(cfg_dir))
            last_state = max(i for i, p in enumerate(synced) if p == str(state_dir))
            self.assertGreater(last_cfg, last_receipts)
            self.assertGreater(last_state, last_receipts)

            # Control: load returns active.
            loaded = sc.load(state_dir)
            self.assertEqual(loaded["mode"], "active")

    def test_cycle19a_k1_swarmconfig_load_confirms_durability_under_lock_before_active(self):
        with tempfile.TemporaryDirectory(prefix="c19a-load-") as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir(mode=0o755)
            cfg = _minimal_valid_cfg()
            cid = cfg["identity"]["change_id"]
            receipt = sc.accept(cfg, proposed_by="owner", state_dir=state_dir, change_id=cid)
            self.assertEqual(receipt["decision"], "accepted")

            # If confirming durability fails under load(), it must NOT report active.
            real_fsync = os.fsync

            def fail_dir_fsync(fd: int):
                try:
                    target = os.readlink(f"/proc/self/fd/{fd}")
                    if target == str(state_dir):
                        raise OSError(errno.EIO, "simulated dir sync failure")
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        raise
                return real_fsync(fd)

            with mock.patch.object(os, "fsync", side_effect=fail_dir_fsync):
                loaded_bad = sc.load(state_dir)
            self.assertNotEqual(loaded_bad["mode"], "active")
            self.assertEqual(loaded_bad["mode"], "containment_only")
            self.assertTrue(any(f["code"] == "checkpoint_unreadable" for f in loaded_bad["faults"]))

            # Control: when fsync succeeds, load() syncs pointer + release chain and returns active.
            synced, spy = _record_dir_fsyncs()
            with mock.patch.object(os, "fsync", side_effect=spy):
                loaded_ok = sc.load(state_dir)
            self.assertEqual(loaded_ok["mode"], "active")
            self.assertIn(str(state_dir), synced)
            self.assertIn(str(state_dir / "config"), synced)

    def test_cycle19a_k1_load_expands_state_directory_before_sync(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"HOME": tmp}):
            state = Path(tmp) / "state"
            state.mkdir()
            cfg = _minimal_valid_cfg()
            self.assertEqual(sc.accept(cfg, proposed_by="owner", state_dir=state,
                                       change_id=cfg["identity"]["change_id"])["decision"], "accepted")
            synced, spy = _record_dir_fsyncs()
            with mock.patch.object(os, "fsync", side_effect=spy):
                self.assertEqual(sc.load("~/state")["mode"], "active")
            self.assertIn(str(state), synced)
            other = Path(tmp) / "other"
            other.mkdir()
            self.assertEqual(sc.accept(cfg, proposed_by="owner", state_dir="~/other",
                                       change_id=cfg["identity"]["change_id"])["decision"], "accepted")

    def test_cycle19a_k1_completeness_static_scan(self):
        modules = _discover_k1_modules()
        self.assertIn("composer.py", modules)
        observed = []
        for name in modules:
            observed.extend(_scan_k1_source(name, (HERE / name).read_text(encoding="utf-8")))
        actual = {site for site, _ in observed}
        self.assertEqual(set(K1_EXEMPT_SITES), actual,
                         "raw filesystem writes must pass through durable_fs")
        cross_part = {"auth_run_lease.py", "auth_lease_authority.py", "auth_run_admission.py",
                      "review_invocation.py", "broker_worker_adapter.py", "composer_managed_assembly.py",
                      "composer_managed_runner.py", "review_jobs.py"}
        for site, reason in K1_EXEMPT_SITES.items():
            self.assertIn(site[0], cross_part)
            self.assertTrue(reason.startswith(("cross-part a:", "cross-part b:")))

    def test_cycle22_k1_new_raw_write_is_rejected(self):
        sites = _scan_k1_source("new_module.py", "def save(path):\n    path.write_text('data')\n")
        unexpected = [site for site, _ in sites if site not in K1_EXEMPT_SITES]
        self.assertEqual([("new_module.py", "save", "write_text", 0)], unexpected)



class Cycle19AK6Tests(unittest.TestCase):
    def _make_journal_line(self, seq: int, prev: str, row: dict) -> bytes:
        record_hash = hashlib.sha256(jobs._bytes(row)).hexdigest()
        return (
            json.dumps(
                {"seq": seq, "prev": prev, "record_hash": record_hash, "row": row},
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")

    def test_cycle19a_k6_one_tail_repair_rule_holds_complete_corrupt_row(self):
        with tempfile.TemporaryDirectory(prefix="c19a-k6-tail-") as tmp:
            root = Path(tmp)
            row0 = {"event": "opened", "requested": {"prompt": "hi"}, "fingerprint": "f0"}
            line0 = self._make_journal_line(0, "0" * 64, row0)

            # Case 1: Complete corrupt row (newline-terminated) must NEVER be truncated
            # by either ordinary recovery or cutover.
            corrupt_complete = line0 + b'{"seq":1,"prev":"bad","record_hash":"bad","row":{}}\n'
            j_ord = root / "ord.jsonl"
            j_ord.write_bytes(corrupt_complete)
            journal = bwa.Journal(j_ord)
            repaired_ord = journal.repair_trailing_partial()
            self.assertFalse(repaired_ord)
            self.assertEqual(j_ord.read_bytes(), corrupt_complete)
            with self.assertRaises(bwa.Hold) as held:
                journal.read()
            self.assertEqual(held.exception.code, "journal_unreadable")

            # Cutover helper on the same complete corrupt row: also never truncates.
            j_cut_dir = root / "op1"
            j_cut_dir.mkdir()
            j_cut = j_cut_dir / "journal.jsonl"
            j_cut.write_bytes(corrupt_complete)

            class _Reader:
                def _rel(self, p):
                    return str(p)

            cr._repair_torn_journal_tail(_Reader(), j_cut)
            self.assertEqual(j_cut.read_bytes(), corrupt_complete)
            self.assertIsNone(cr._journal_parse(j_cut.read_bytes()))

            # Case 2 (control): unterminated final fragment IS truncated by both.
            torn = line0 + b'{"seq":1,"partial'
            j_ord.write_bytes(torn)
            self.assertTrue(journal.repair_trailing_partial())
            self.assertEqual(j_ord.read_bytes(), line0)

            j_cut.write_bytes(torn)
            cr._repair_torn_journal_tail(_Reader(), j_cut)
            self.assertEqual(j_cut.read_bytes(), line0)

    def test_cycle19a_k6_sqlite_hot_journal_recovered_under_fence_before_identity_check(self):
        harness = tbw.DispatchTests("test_waiter_retries_same_exit_receipt_after_transient_store_busy")
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        store = harness.store
        job_dir = store.root
        st = store.get().state
        token = st["attempt"]["token"]
        attempt_id = st["attempt"]["attempt_id"]
        job_id = st["job_id"]
        op_id = tbw.uid()
        op_intent = tbw.uid()
        op_auth = tbw.uid()
        op_start = tbw.uid()
        plan = {
            "operation_id": op_id,
            "job_id": job_id,
            "attempt_id": attempt_id,
            "operation_ids": {"intent": op_intent, "authorize": op_auth, "record_start": op_start},
        }
        plan_digest = jobs.digest(plan)
        store.change("intent", operation_id=op_intent, expected_revision=st["revision"],
                     token=token, generation=0, data={"intent_sha256": plan_digest})
        store.change("authorize", operation_id=op_auth, expected_revision=st["revision"] + 1,
                     token=token, generation=0, data={})

        # Set up Dispatcher with opened journal + broker.json + intent.json (pre-child_started).
        disp = harness.dispatcher
        broker_root = disp.broker.storage.root
        op_dir = disp._op_dir(op_id)
        op_dir.mkdir(parents=True, exist_ok=True)
        j = bwa.Journal(op_dir / "journal.jsonl")
        j.append("opened", requested={"prompt": "x"}, fingerprint="fp1",
                 operation_ids=plan["operation_ids"])
        (broker_root / "intent.json").write_text(json.dumps(plan), encoding="utf-8")
        (broker_root / "broker.json").write_text(
            json.dumps({
                "invocation_digest": plan_digest,
                "broker_pid": 999999,
                "process_start_token": "12345",
                "process_group": 999999,
            }),
            encoding="utf-8",
        )

        # Spawn a real child process that begins an immediate SQLite transaction,
        # writes a dirty page (creating a real hot rollback journal), and then
        # gets killed with SIGKILL mid-transaction.
        db_path = job_dir / "store.sqlite"
        child_script = (
            "import sqlite3, sys, time\n"
            "db = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)\n"
            "db.execute('PRAGMA journal_mode=DELETE')\n"
            "db.execute('PRAGMA synchronous=FULL')\n"
            "db.execute('PRAGMA cache_size=1')\n"
            "db.execute('BEGIN IMMEDIATE')\n"
            "for i in range(100, 140):\n"
            "    db.execute('INSERT INTO records(n, payload, digest) VALUES (?, ?, ?)',\n"
            "               (i, 'x'*2000, '0'*64))\n"
            "sys.stdout.write('READY\\n')\n"
            "sys.stdout.flush()\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", child_script, str(db_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            line = proc.stdout.readline().strip()
            self.assertEqual(line, "READY")
            os.kill(proc.pid, signal.SIGKILL)
        finally:
            proc.wait(timeout=5)
            proc.stdout.close()
            proc.stderr.close()

        hot_journal = job_dir / "store.sqlite-journal"
        self.assertTrue(hot_journal.exists(), "expected real SQLite rollback journal on disk")

        # Recover must roll back the hot journal under the job fence before checking
        # broker identity, allowing the attempt to settle instead of failing store.get().
        outcome = disp.recover(op_id, authority_state="starting", store=store)
        self.assertIn("launch_effect_unresolved", outcome.reasons)
        self.assertFalse(hot_journal.exists(), "hot journal should be rolled back")

        # Control: a stale broker.json (mismatched job_id) still holds as broker_record_stale.
        op_id2 = tbw.uid()
        op_dir2 = disp._op_dir(op_id2)
        op_dir2.mkdir(parents=True, exist_ok=True)
        j2 = bwa.Journal(op_dir2 / "journal.jsonl")
        j2.append("opened", requested={"prompt": "x"}, fingerprint="fp1",
                  operation_ids=plan["operation_ids"])
        stale_plan = dict(plan, job_id="other-job")
        stale_digest = jobs.digest(stale_plan)
        (broker_root / "intent.json").write_text(json.dumps(stale_plan), encoding="utf-8")
        (broker_root / "broker.json").write_text(
            json.dumps({
                "invocation_digest": stale_digest,
                "broker_pid": 999999,
                "process_start_token": "12345",
                "process_group": 999999,
            }),
            encoding="utf-8",
        )
        with self.assertRaises(bwa.Hold) as held_stale:
            disp.recover(op_id2, authority_state="starting", store=store)
        self.assertEqual(held_stale.exception.code, "broker_record_stale")


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
