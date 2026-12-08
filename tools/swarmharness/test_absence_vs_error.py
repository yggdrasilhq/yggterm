"""Absence versus error, across the whole closed module set of the managed path.

THE RULE: only ENOENT/ENOTDIR on the EXACT path means "absent". Any other lookup
error (EIO, EACCES, ELOOP, ...) is never absence: it preserves every record and
holds. Two enforcements:

1. STRUCTURAL (an AST scan of every module in the stager's closed set):
   - no error-swallowing predicate is called at all (``Path.exists``/``is_dir``/
     ``is_file``/``is_symlink`` and ``os.path.exists``/``isdir``/``isfile``/
     ``lexists``/``islink`` all turn every OSError into False);
   - every broad handler (``OSError``/``Exception``/bare/``PermissionError``) around
     a lookup primitive that does NOT raise is on an explicit allowlist, keyed by
     (module, function) with an exact count and a category saying why the swallowed
     error cannot become absence. A new handler, a changed count or a stale entry
     fails the test: the allowlist is a reviewed inventory, not a wildcard.

2. BEHAVIOURAL (EIO injected on exact paths): recovery, the orphan sweep, the
   cleanup, the dispatch entry, the dispatcher's own journal and the configuration
   loader each keep every record and hold.

Every identity is invented.
"""

from __future__ import annotations

import ast
import collections
import errno
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from . import broker_worker_adapter as bwa
from . import composer_review as cr
from . import swarmconfig as sc
from . import test_composer_managed_dispatch as mcd
from .auth_run_lease import LeaseState
from .test_managed_attempt_states import BATCH, _World, lease

HERE = Path(__file__).resolve().parent

# Predicates that swallow every OSError into False (Python >= 3.12 delegates the
# Path forms to os.path, which catches OSError and ValueError).
SWALLOWING_PREDICATES = frozenset({
    "exists", "lexists", "isdir", "isfile", "islink", "is_dir", "is_file",
    "is_symlink", "is_mount", "is_fifo", "is_socket", "is_block_device",
    "is_char_device",
})

# Calls that LOOK something up on the filesystem (a handler around one decides
# what a failed lookup means).
LOOKUP_PRIMITIVES = frozenset({
    "stat", "lstat", "fstat", "open", "read", "read_text", "read_bytes", "listdir",
    "scandir", "iterdir", "readlink", "realpath", "resolve", "access", "samestat",
    "glob", "rglob", "_read_capped", "_read_exact", "_journal_load", "_lookup",
    "_present", "_read_storage_text", "_parse_json_file",
    # durable_fs open entry points: the same lookup error, behind one mechanism
    "open_lock", "open_fd_lock", "open_fd_durable", "open_nondurable", "open_stream_durable",
})

BROAD = frozenset({"OSError", "IOError", "EnvironmentError", "Exception",
                   "BaseException", "PermissionError", "<bare>"})

# Why a swallowed lookup error here cannot be taken for absence:
#   hold        - the handler returns a typed hold / hold exit, or sets a flag that does
#   verifier    - a verifier's refusal (False/None never equals the expected value)
#   contain     - fails closed: the error reads as PRESENT / held / deny-everything /
#                 containment, the opposite of absence
#   unknown     - an explicit third value ("unknown visibility", "no fresh evidence")
#                 that blocks use and is distinct from "absent"
#   report      - status/diagnostic text only; no decision or deletion follows
#   process     - /proc lookups treat ESRCH as a confirmed vanished process
#   best_effort - a fallback after the decision is made; it never removes a record
#                 whose state it could not read
CATEGORIES = frozenset({"hold", "verifier", "contain", "unknown", "report", "best_effort", "process"})

ALLOWLIST = {
    ("auth_run_lease.py", "_verify_opened_identity"): (1, "contain"),
    ("brain_observations.py", "_tail_has_request"): (1, "unknown"),
    ("brain_observations.py", "claude_evidence"): (2, "unknown"),
    ("broker_worker_adapter.py", "_boot_id"): (1, "unknown"),
    ("broker_worker_adapter.py", "_proc_stat"): (1, "process"),
    ("broker_worker_adapter.py", "_drain_pipe"): (1, "verifier"),
    ("broker_worker_adapter.py", "_group_running"): (2, "unknown"),
    ("broker_worker_adapter.py", "_supervise"): (1, "verifier"),
    ("composer_managed_assembly.py", "_snapshot_identity"): (2, "verifier"),
    ("composer_managed_entry.py", "matches_path"): (1, "verifier"),
    ("composer_managed_entry.py", "reconcile_main"): (1, "hold"),   # an unopenable review lock refuses the reconcile (rc 2)
    ("composer_managed_runner.py", "_authorize"): (2, "verifier"),   # + resolve error refuses the grant
    ("composer_managed_runner.py", "_require_dispatch_bound"): (1, "hold"),
    ("composer_managed_runner.py", "_terminal_evidence_digest"): (1, "verifier"),
    ("composer_managed_runner.py", "run"): (1, "hold"),
    ("composer_review.py", "_derive_attempt_state"): (1, "hold"),
    ("composer_review.py", "_dispatch_run"): (5, "hold"),   # + another batch's pending acceptance lookup error holds (cycle 25: the managed outbox lookup moved into _snapshot_managed_basis)
    ("composer_review.py", "_legacy_lock_held"): (1, "contain"),
    ("composer_review.py", "_managed_presence_check"): (1, "contain"),   # probe-lock open error reads as legacy ACTIVE
    ("composer_review.py", "_legacy_timer_marked"): (1, "contain"),
    ("composer_review.py", "_systemd_user_unit_linked"): (1, "contain"),
    ("composer_review.py", "_main"): (2, "hold"),
    ("composer_review.py", "_accepted_durably_result"): (1, "hold"),   # a marker lookup error is unverifiable (pending), never non-acceptance
    ("composer_review.py", "_journal_load_result"): (1, "verifier"),
    ("composer_review.py", "_lock_outbox_writers"): (1, "hold"),  # an unopenable outbox lock holds (outbox-busy)
    ("composer_review.py", "_marker_durable_at"): (1, "verifier"),
    ("composer_review.py", "_marker_published"): (1, "verifier"),
    ("composer_review.py", "_read_capped"): (1, "verifier"),
    ("composer_review.py", "_read_verified_result"): (1, "verifier"),
    ("composer_review.py", "_persist_refusal"): (1, "hold"),   # unreadable binding/intent: refusal unpersisted -> hold
    ("composer_review.py", "_snapshot_managed_basis"): (2, "hold"),   # unreadable miners' outbox: hold:outbox-unreadable; unremovable retired mirror: hold:storage-failure
    ("composer_review.py", "_retract_marker"): (2, "contain"),   # an unreadable marker or prior record leaves the marker untouched (never discards a generation)
    ("composer_review.py", "_marker_generation"): (1, "hold"),   # an unreadable marker is Retryable: recovery holds pending
    ("composer_review.py", "_verify_persisted_binding"): (1, "verifier"),   # an unreadable binding is Retryable, never a match
    ("composer_review.py", "_recover_pending_managed_intents"): (1, "hold"),
    ("composer_review.py", "_verify_job_exit_and_captures_result"): (1, "verifier"),
    ("composer_review.py", "attempts_ledger_usable"): (1, "hold"),
    ("composer_review.py", "managed_enrolled"): (1, "contain"),
    ("composer_review.py", "needs_state"): (1, "report"),
    ("composer_review.py", "observation_count"): (1, "report"),
    ("composer_review.py", "post_board"): (1, "report"),
    ("composer_review.py", "record_hold"): (1, "best_effort"),
    ("durable_fs.py", "sweep_stale_temps_at"): (4, "best_effort"),   # an unreadable temp is SKIPPED (kept), never removed
    ("durable_fs.py", "write_cache"): (1, "best_effort"),   # an unopenable cache dir skips the stale-temp sweep only
    ("composer_review.py", "resource_bound"): (1, "report"),
    ("swarmconfig.py", "_committed_hashes"): (1, "contain"),
    ("swarmconfig.py", "_accept_locked"): (1, "hold"),
    ("swarmconfig.py", "acks"): (1, "report"),
    ("swarmconfig.py", "deny_list"): (1, "contain"),
    ("swarmconfig.py", "load"): (3, "contain"),   # + release-scan and durability lookup errors -> containment
}


def closed_module_set():
    """The stager's closed set, read from its source (no import side effects)."""
    tree = ast.parse((HERE / "stage_managed_composer.py").read_text())
    for node in tree.body:
        target = (node.target if isinstance(node, ast.AnnAssign)
                  else node.targets[0] if isinstance(node, ast.Assign) else None)
        if getattr(target, "id", "") == "TRANSITIVE_DEPS":
            return sorted(ast.literal_eval(node.value))
    raise AssertionError("TRANSITIVE_DEPS not found in the stager")


def _exception_names(node):
    if node is None:
        return {"<bare>"}
    if isinstance(node, ast.Tuple):
        return set().union(*(_exception_names(e) for e in node.elts))
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Attribute):
        return {node.attr}
    return {"?"}


def _call_name(call):
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")


def _raises_for_nonabsence(handler, constants, errno_names):
    """Prove every non-absence branch raises; unknown conditions explore both arms."""
    def condition(node, err):
        if not isinstance(node, ast.Compare) or len(node.ops) != 1:
            return None
        left, right = node.left, node.comparators[0]
        if not (isinstance(left, ast.Attribute) and left.attr == "errno"
                and isinstance(left.value, ast.Name) and left.value.id == handler.name):
            return None
        def number(expr):
            if isinstance(expr, ast.Constant) and type(expr.value) is int:
                return expr.value
            if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name) and expr.value.id in errno_names:
                return getattr(errno, expr.attr, None)
            return None
        if isinstance(right, (ast.Tuple, ast.List, ast.Set, ast.Name)):
            values = (constants.get(right.id) if isinstance(right, ast.Name) else [number(item) for item in right.elts])
            if values is None:
                return None
            if None in values:
                return None
            if isinstance(node.ops[0], ast.In):
                return err in values
            if isinstance(node.ops[0], ast.NotIn):
                return err not in values
        value = number(right)
        if value is None:
            return None
        if isinstance(node.ops[0], (ast.Eq, ast.Is)):
            return err == value
        if isinstance(node.ops[0], (ast.NotEq, ast.IsNot)):
            return err != value
        return None

    def paths(statements, err):
        active = {"next"}
        for stmt in statements:
            if "next" not in active:
                break
            active.remove("next")
            if isinstance(stmt, ast.Raise):
                active.add("raise")
            elif isinstance(stmt, (ast.Return, ast.Break, ast.Continue)):
                active.add("other")
            elif isinstance(stmt, ast.If):
                result = condition(stmt.test, err)
                if result is not False:
                    active.update(paths(stmt.body, err))
                if result is not True:
                    active.update(paths(stmt.orelse, err))
            elif isinstance(stmt, ast.Try) and not any(
                    isinstance(n, (ast.Return, ast.Break, ast.Continue)) for n in ast.walk(stmt)):
                # A nested cleanup can finish or raise, but cannot return normally.
                active.update(("next", "raise"))
            else:
                # Complex control flow cannot prove propagation.
                active.add("other" if isinstance(stmt, (ast.Try, ast.For, ast.While, ast.With, ast.Match)) else "next")
        return active

    # Evaluate every errno the runtime exposes, plus an unknown error number.
    numbers = {v for k, v in vars(errno).items() if k.startswith("E") and type(v) is int}
    numbers.update(node.value for node in ast.walk(handler)
                   if isinstance(node, ast.Constant) and type(node.value) is int)
    unknown = 1000000
    while unknown in numbers:
        unknown += 1
    numbers.add(unknown)
    return all(paths(handler.body, n) == {"raise"} for n in numbers - {errno.ENOENT, errno.ENOTDIR})


def scan_source(source):
    """``(predicate_calls, swallowing_handlers)`` of one module: predicate calls as
    ``(line, function, name)``; non-raising broad handlers around a lookup as a
    Counter keyed by function."""
    tree = ast.parse(source)
    predicates, handlers = [], collections.Counter()
    errno_names = {alias.asname or alias.name for node in ast.walk(tree)
                   if isinstance(node, ast.Import) for alias in node.names if alias.name == "errno"}
    constants = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            continue
        value = node.value
        if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in ("set", "frozenset") and len(value.args) == 1:
            value = value.args[0]
        if isinstance(value, (ast.Set, ast.Tuple, ast.List)):
            numbers = [getattr(errno, x.attr, None) if isinstance(x, ast.Attribute)
                       and isinstance(x.value, ast.Name) and x.value.id in errno_names else None for x in value.elts]
            if None not in numbers:
                constants[node.targets[0].id] = numbers
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                aliases[alias.asname or alias.name] = alias.name
    # Resolve simple aliases conservatively, including aliases of aliases.
    assignments = [n for n in ast.walk(tree) if isinstance(n, (ast.Assign, ast.AnnAssign))]
    for _ in range(len(assignments) + 1):
        for node in assignments:
            value = node.value
            name = (value.attr if isinstance(value, ast.Attribute) else
                    aliases.get(value.id, value.id) if isinstance(value, ast.Name) else "")
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and name:
                    aliases[target.id] = name
    def visit(node, function):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.Call):
            name = _call_name(node)
            name = aliases.get(name, name) if isinstance(node.func, ast.Name) else name
            # scandir can be mishandled during iteration; walk/glob suppress errors.
            if name in SWALLOWING_PREDICATES | {"scandir", "walk", "glob", "rglob"}:
                predicates.append((node.lineno, function, name))
        if isinstance(node, ast.Try):
            looked = {(aliases.get(_call_name(c), _call_name(c))
                       if isinstance(c.func, ast.Name) else _call_name(c))
                      for stmt in node.body for c in ast.walk(stmt)
                      if isinstance(c, ast.Call)} & LOOKUP_PRIMITIVES
            for handler in node.handlers:
                if not (_exception_names(handler.type) & BROAD) or not looked:
                    continue
                if _raises_for_nonabsence(handler, constants, errno_names):
                    continue
                handlers[function] += 1
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, "<module>")
    return predicates, handlers


def scan(module):
    return scan_source((HERE / module).read_text())


class StructuralRule(unittest.TestCase):
    def test_the_closed_set_is_the_stagers(self):
        modules = closed_module_set()
        self.assertIn("composer_review.py", modules)
        self.assertIn("broker_worker_adapter.py", modules)
        self.assertGreaterEqual(len(modules), 20)
        for module in modules:
            self.assertTrue((HERE / module).is_file(), module)

    def test_no_error_swallowing_predicate_in_the_closed_set(self):
        found = []
        for module in closed_module_set():
            found += [f"{module}:{line} {fn}() calls .{name}()"
                      for line, fn, name in scan(module)[0]]
        self.assertEqual(found, [], "an existence predicate swallows lookup errors; "
                                   "use the module's strict lookup (None only for "
                                   "ENOENT/ENOTDIR)")

    def test_every_swallowing_handler_is_inventoried_with_a_category(self):
        observed = {}
        for module in closed_module_set():
            for function, count in scan(module)[1].items():
                observed[(module, function)] = count
        unlisted = {k: v for k, v in observed.items() if k not in ALLOWLIST}
        changed = {k: (v, ALLOWLIST[k][0]) for k, v in observed.items()
                   if k in ALLOWLIST and ALLOWLIST[k][0] != v}
        stale = sorted(k for k in ALLOWLIST if k not in observed)
        self.assertEqual(unlisted, {}, "a new handler swallows a lookup error: re-raise "
                                       "it, or classify it in ALLOWLIST with a reason")
        self.assertEqual(changed, {}, "(observed, allowlisted) counts differ")
        self.assertEqual(stale, [], "allowlist entries no longer present: remove them")
        self.assertEqual({c for _n, c in ALLOWLIST.values()} - CATEGORIES, set())

    def test_the_scanner_catches_both_failure_shapes(self):
        # self-test on an invented module, so a broken scanner cannot pass vacuously
        source = (
            "import os\n"
            "def f(p):\n"
            "    return p.exists()\n"
            "def g(p):\n"
            "    try:\n"
            "        os.lstat(p)\n"
            "    except OSError:\n"
            "        return None\n"
            "def h(p):\n"
            "    try:\n"
            "        os.lstat(p)\n"
            "    except OSError as e:\n"
            "        if e.errno != 2:\n"
            "            raise\n"
            "        return None\n")
        predicates, handlers = scan_source(source)
        self.assertEqual([(fn, name) for _l, fn, name in predicates], [("f", "exists")])
        self.assertEqual(dict(handlers), {"g": 1})

    def test_scanner_rejects_partial_reraise_aliases_and_suppressing_scans(self):
        source = """import os
from pathlib import Path
from os.path import exists as imported
p = os.path.exists
q = p
r = imported
def f(path):
    try:
        os.stat(path)
    except OSError as e:
        if e.errno == 2:
            raise
        return None
def g(path):
    q(path)
    r(path)
    os.scandir(path)
    os.walk(path, onerror=None)
    Path(path).glob('*')
"""
        predicates, handlers = scan_source(source)
        self.assertEqual(dict(handlers), {"f": 1})
        self.assertEqual([name for _, _, name in predicates], ["exists", "exists", "scandir", "walk", "glob"])



def _eio_on(*targets, func="lstat"):
    """Patch ``os.<func>`` so it raises EIO for exactly ``targets`` (paths)."""
    wanted = {os.fspath(t) for t in targets}
    real = getattr(os, func)

    def fake(path, *a, **k):
        if not isinstance(path, int) and os.fspath(path) in wanted:
            raise OSError(errno.EIO, "injected EIO")
        return real(path, *a, **k)
    return mock.patch.object(os, func, side_effect=fake)


class RecoveryNeverTakesAnErrorForAbsence(_World):
    def _bound_reserved(self):
        self.bound(row=lease(LeaseState.RESERVED))

    def _assert_untouched(self, result):
        self.assertIsInstance(result, cr._RecoveryHold)
        self.assertTrue(result.pending)
        self.assertTrue(self.intent_present())
        self.assertTrue(self.binding_present())
        self.assertEqual([c for c in self.store.calls if c[0] == "release"], [])

    def test_eio_on_the_binding_read_is_a_lookup_error(self):
        self._bound_reserved()
        binding = cr._batch_file(self.root, "binding", BATCH)
        with _eio_on(binding, func="open"):
            self.assertEqual(self.derive(), cr.ST_LOOKUP_ERROR)
            result = self.recover()
        self._assert_untouched(result)

    def test_eio_on_the_intent_read_is_a_lookup_error(self):
        self._bound_reserved()
        with _eio_on(self.batch_dir / cr._MANAGED_INTENT, func="open"):
            self.assertEqual(self.derive(), cr.ST_LOOKUP_ERROR)
            result = self.recover()
        self._assert_untouched(result)

    def test_eio_on_either_kept_marker_is_a_lookup_error(self):
        for kind in cr._KEPT_KINDS:
            with self.subTest(kind=kind):
                if not self.intent_present():
                    self._bound_reserved()
                with _eio_on(cr._batch_file(self.root, kind, BATCH)):
                    result = self.recover()
                self._assert_untouched(result)

    def test_eio_on_the_journal_and_markers_is_a_lookup_error(self):
        self.bound("opened", row=lease(LeaseState.RESERVED))
        for path, func in ((self.journal, "open"),
                           (self.op_dir / "journal.unresolved.json", "lstat"),
                           (self.op_dir / cr._TERMINAL_EVIDENCE, "lstat")):
            with self.subTest(path=path.name), _eio_on(path, func=func):
                self.assertEqual(self.derive(), cr.ST_LOOKUP_ERROR)
                self._assert_untouched(self.recover())

    def test_eio_on_the_dispatch_root_identity_is_a_lookup_error(self):
        self._bound_reserved()
        with _eio_on(self.root):
            self.assertEqual(self.derive(), cr.ST_LOOKUP_ERROR)

    def test_the_orphan_sweep_removes_nothing_on_a_lookup_error(self):
        # a binding whose intent cannot be LOOKED UP is not an orphan
        self._bound_reserved()
        intent = self.batch_dir / cr._MANAGED_INTENT
        with _eio_on(intent):
            rc, _deferred = cr._recover_pending_managed_intents(self.authority)
        self.assertEqual(rc, 2)
        self.assertTrue(self.binding_present())
        self.assertTrue(self.intent_present())

    def test_the_orphan_sweep_still_finishes_a_confirmed_orphan(self):
        self._bound_reserved()
        (self.batch_dir / cr._MANAGED_INTENT).unlink()       # confirmed absent
        rc, _deferred = cr._recover_pending_managed_intents(self.authority)
        self.assertIsNone(rc)
        self.assertFalse(self.binding_present())

    def test_an_unlistable_recovery_directory_holds(self):
        self._bound_reserved()
        with _eio_on(self.root / cr._RECOVERY_DIR, func="listdir"):
            rc, _deferred = cr._recover_pending_managed_intents(self.authority)
        self.assertEqual(rc, 2)
        self.assertTrue(self.binding_present())

    def test_the_cleanup_raises_before_touching_the_binding(self):
        self._bound_reserved()
        with _eio_on(self.batch_dir / cr._MANAGED_INTENT):
            with self.assertRaises(OSError):
                cr._clear_managed_intent(self.batch_dir, self.root)
        self.assertTrue(self.intent_present())
        self.assertTrue(self.binding_present())

    def test_the_cleanup_stops_at_the_first_unreadable_record(self):
        self._bound_reserved()
        cr._persist_kept(self.root, "refused", BATCH, "a" * 64)
        binding = cr._batch_file(self.root, "binding", BATCH)
        with _eio_on(binding):
            with self.assertRaises(OSError):
                cr._clear_managed_intent(self.batch_dir, self.root)
        self.assertTrue(binding.exists())
        self.assertTrue(cr._batch_file(self.root, "refused", BATCH).exists())


class DispatchEntryNeverTakesAnErrorForAbsence(unittest.TestCase):
    """The dispatch entry's intent and marker lookups (a full managed dispatch world,
    borrowed from the dispatch suite without inheriting its tests)."""

    setUp = mcd.ManagedComposerTests.setUp
    _main = mcd.ManagedComposerTests._main
    last_hold = mcd.ManagedComposerTests.last_hold

    def _intent_paths(self):
        rows, _faults = cr.load_outbox_bytes(cr.OUTBOX.read_bytes())
        return cr.REVIEWS / f"batch-{cr.build_batch(rows)[0]}" / cr._MANAGED_INTENT

    def test_eio_on_the_intent_lookup_holds_without_dispatch(self):
        runner = mock.Mock(side_effect=AssertionError("dispatched despite a lookup error"))
        with _eio_on(self._intent_paths()):
            self.assertEqual(self._main(mcd._PinnedFixtureRunner(runner)), 2)
        self.assertEqual(self.last_hold(), "hold:storage-failure")
        runner.assert_not_called()

    def test_eio_on_the_marker_read_holds_without_dispatch(self):
        cr.MARKER.write_text(json.dumps({"protocol": cr.REVIEW_PROTOCOL}))
        runner = mock.Mock(side_effect=AssertionError("dispatched despite a lookup error"))
        with _eio_on(cr.MARKER, func="open"):
            self.assertEqual(self._main(mcd._PinnedFixtureRunner(runner)), 2)
        self.assertEqual(self.last_hold(), "hold:storage-failure")
        runner.assert_not_called()

    def test_s1_an_authority_without_an_evidence_root_never_skips_the_barrier(self):
        # the fixture authority has no evidence root: the barrier cannot run, so the
        # acceptance is never published (it was skipped before, and a crash after)
        requests = []

        def run(request):
            requests.append(request)
            return mcd.ManagedComposerTests.valid_result(self, request)
        self.assertEqual(self._main(mcd._PinnedFixtureRunner(run)), 2)
        self.assertEqual(len(requests), 1)
        self.assertEqual(self.last_hold(), "hold:managed-terminal-unverified")
        self.assertNotEqual(cr.read_marker().get("status"), "advisory-ok")

    def test_eio_on_the_outbox_lookup_is_not_outbox_absent(self):
        runner = mock.Mock(side_effect=AssertionError("dispatched despite a lookup error"))
        with _eio_on(cr.OUTBOX, func="stat"):
            self.assertEqual(self._main(mcd._PinnedFixtureRunner(runner)), 2)
        self.assertEqual(self.last_hold(), "hold:outbox-unreadable")


class DispatcherJournalNeverTakesAnErrorForAbsence(unittest.TestCase):
    def setUp(self):
        base = Path(tempfile.mkdtemp(prefix="journal-eio-"))
        self.addCleanup(shutil.rmtree, base, True)
        self.op = base / "ops" / "op"
        self.op.mkdir(parents=True)
        self.journal = bwa.Journal(self.op / "journal.jsonl")
        self.journal.append("opened")

    def test_an_unreadable_unresolved_marker_raises_instead_of_reading_as_none(self):
        marker = self.op / "journal.unresolved.json"
        marker.write_text("{}")
        with _eio_on(marker):
            with self.assertRaises(OSError):
                bwa._present_strict(marker)
        self.assertTrue(bwa._present_strict(marker))
        self.assertFalse(bwa._present_strict(self.op / "absent.json"))

    def test_proc_visibility_errors_are_not_no_such_process(self):
        target = Path("/proc") / str(os.getpid()) / "stat"
        with mock.patch.object(Path, "read_text",
                               side_effect=OSError(errno.EACCES, "injected")):
            with self.assertRaises(OSError):
                bwa._proc_stat(os.getpid())
        with mock.patch.object(Path, "read_text",
                               side_effect=FileNotFoundError(errno.ENOENT, "gone")):
            self.assertIsNone(bwa._proc_stat(os.getpid()))
        self.assertIsNotNone(bwa._proc_stat(os.getpid()))
        del target


class ConfigLoaderNeverTakesAnErrorForAbsence(unittest.TestCase):
    """An unreadable activation pointer is neither genesis (accept would skip the
    parent and authority checks) nor "no checkpoint" (load would act on an older
    release): it is a recorded fault and containment."""

    def setUp(self):
        self.state = Path(tempfile.mkdtemp(prefix="config-eio-"))
        self.addCleanup(shutil.rmtree, self.state, True)
        active = self.state / "config" / "active.json"
        active.parent.mkdir(parents=True)
        active.write_text(json.dumps({"content_hash": "c" * 64}))
        self.active = active

    def test_head_lookup_error_raises_in_the_strict_form_and_is_none_for_display(self):
        with _eio_on(self.active):
            with self.assertRaises(OSError):
                sc._active_head_strict(self.state)
            self.assertIsNone(sc.active_head(self.state))
        self.assertEqual(sc._active_head_strict(self.state)["content_hash"], "c" * 64)

    def test_load_holds_in_containment_and_never_falls_back_on_a_lookup_error(self):
        with _eio_on(self.active), \
                mock.patch.object(sc, "_committed_hashes",
                                  side_effect=AssertionError("fell back to last_good")):
            result = sc.load(self.state)
        self.assertEqual(result["mode"], "containment_only")
        self.assertIn("checkpoint_unreadable", [f["code"] for f in result["faults"]])

    def test_accept_refuses_on_an_unreadable_head(self):
        with _eio_on(self.active), \
                mock.patch.object(sc, "validate", return_value=[]):
            receipt = sc.accept({"identity": {}}, proposed_by="example-proposer",
                                state_dir=self.state)
        self.assertEqual(receipt["decision"], "rejected_stale")
        self.assertIn("active_unreadable",
                      [f.get("code") for f in receipt.get("faults", [])])
        self.assertEqual(json.loads(self.active.read_text())["content_hash"], "c" * 64)



def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()

if __name__ == "__main__":
    unittest.main()
