"""Authority-minted attempt ids (B5/K5 provenance), the review-request binding of the
lease job id (K4/K5), and the typed write/reply boundary of the lease store and the
lease authority (K5 completeness).

The boundary tests are structural and runtime, not a data-flow proof: every SQL
statement and every reply payload is built by ONE named sink per table or reply; a
sink accepts only frozen typed values whose constructors run each field's qualifier
unconditionally, and asserts that type at run time. The static half is a plain check
that SQL and replies are built nowhere else; each negative control is a realistic
bypass applied to the real source text.
"""
import ast
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from . import auth_lease_authority as ala
from . import auth_run_lease as arl
from .auth_run_admission import _test_only_unbound_admission
from .auth_run_lease import HoldCause, LeaseState, LeaseStore, compute_job_id
from .review_jobs import Hold, LocalAttemptMinter, Store
from .test_id_fixtures import fixture_binding, fixture_review_job_id, mint_attempt_id
from .test_review_jobs import envelope

_HERE = Path(__file__).resolve().parent
LEASE_SRC = (_HERE / "auth_run_lease.py").read_text()
AUTH_SRC = (_HERE / "auth_lease_authority.py").read_text()
SECRET = "sk_live_SECRET_PAYLOAD_12345"
INSTANCE = "c" * 64
REVIEW = fixture_review_job_id("review")


def _scratch() -> tempfile.TemporaryDirectory:
    root = Path(os.environ.get("TMPDIR") or Path.home() / ".ygg" / "scratchpad")
    root.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryDirectory(dir=root)


def _fields(attempt, review=REVIEW, **over):
    fields = dict(attempt_id=attempt, provider="openai", pool_id="pool-1", host_id="host-1",
                  slot_id="slot-1", binding_id="binding-1", evidence_digest="b" * 64,
                  valid_until=1100, policy_revision=1, stop_generation=0,
                  producer_code="codex_ro", producer_instance_id=INSTANCE,
                  review_job_id=review)
    fields.update(over)
    return fields


class _LocalStoreCase(unittest.TestCase):
    def setUp(self):
        tmp = _scratch()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.now = 1000
        self.path = self.dir / "leases.sqlite"
        self.store = LeaseStore(self.path, clock=lambda: self.now)
        self.store.initialize(1, 0)

    def reserve(self, attempt, review=REVIEW, **over):
        fields = _fields(attempt, review, **over)
        job = compute_job_id(fields)
        fields.pop("attempt_id")
        return self.store.reserve(attempt, job, **fields)


class MintedAttemptTests(_LocalStoreCase):
    """Item 6: the authority mints the attempt id; reserve consumes only its own mint."""

    def test_minted_id_reserves_once_and_replay_is_refused(self):
        attempt = mint_attempt_id(self.store)
        self.assertEqual(str(uuid.UUID(attempt)), attempt)
        first = self.reserve(attempt)
        self.assertTrue(first.ok and first.created, first.hold)
        replay = self.reserve(attempt)
        self.assertFalse(replay.ok or replay.created)
        self.assertEqual((replay.hold.cause, replay.hold.detail),
                         (HoldCause.CONFLICT, "attempt_id_replay"))
        self.assertEqual(replay.lease, first.lease)

    def test_caller_chosen_uuid_is_refused_and_writes_nothing(self):
        invented = str(uuid.uuid4())
        refused = self.reserve(invented)
        self.assertEqual((refused.hold.cause, refused.hold.detail),
                         (HoldCause.NOT_FOUND, "attempt_id_unknown"))
        self.assertIsNone(self.store.get_lease(invented))
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM leases").fetchone()[0], 0)

    def test_expired_mint_is_refused_and_orphans_are_swept(self):
        orphan = mint_attempt_id(self.store)
        self.now += arl.MINT_TTL_S
        expired = self.reserve(orphan, valid_until=self.now + 100)
        self.assertEqual((expired.hold.cause, expired.hold.detail),
                         (HoldCause.EXPIRED, "attempt_id_expired"))
        self.assertIsNone(self.store.get_lease(orphan))
        mint_attempt_id(self.store)            # a later mint sweeps the expired orphan
        with sqlite3.connect(self.path) as db:
            rows = db.execute("SELECT attempt_id FROM minted_attempts").fetchall()
        self.assertNotIn((orphan,), rows)
        self.assertEqual(self.reserve(orphan, valid_until=self.now + 100).hold.detail,
                         "attempt_id_unknown")

    def test_a_refused_or_rolled_back_reservation_does_not_consume_the_mint(self):
        attempt = mint_attempt_id(self.store)
        stale = self.reserve(attempt, policy_revision=2)
        self.assertEqual(stale.hold.detail, "fence_mismatch")
        with patch.object(self.store, "_row_to_lease", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.reserve(attempt)
        self.assertTrue(self.reserve(attempt).ok)

    def test_concurrent_reservations_of_one_mint_consume_it_once(self):
        attempt = mint_attempt_id(self.store)
        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(self.reserve, [attempt] * 4))
        self.assertEqual(sum(o.created for o in outcomes), 1)
        self.assertEqual(sum(o.hold is not None and o.hold.detail == "attempt_id_replay"
                             for o in outcomes), 3)

    def test_unreserved_mint_recovers_as_no_effect(self):
        # a crash after the binding names the minted id but before reserve: recovery
        # finds no lease row, and the cancel it issues is the existing no-effect path
        attempt = mint_attempt_id(self.store)
        self.assertIsNone(self.store.get_lease(attempt))
        released = self.store.release(attempt)
        self.assertEqual(released.hold.cause, HoldCause.NOT_FOUND)
        self.assertIsNone(self.store.get_lease(attempt))

    def test_version_three_store_upgrades_and_its_attempts_are_never_reserved_again(self):
        legacy = self.dir / "v3.sqlite"
        with sqlite3.connect(legacy) as db:
            for statement in arl._V3_SCHEMA.values():
                db.execute(statement)
            db.execute("INSERT INTO lease_meta VALUES (1, 3, 1, 0)")
            old = str(uuid.uuid4())
            fields = _fields(old)
            db.execute("INSERT INTO leases VALUES (?,?,?,?,?,?,?,?,?,?,?,'reserved',NULL,"
                       "'codex_ro:x:y',1000,0,NULL,NULL)",
                       (old, compute_job_id(fields), "openai", "pool-1", "host-1", "slot-1",
                        "binding-1", "b" * 64, 1100, 1, 0))
        store = LeaseStore(legacy, clock=lambda: self.now)
        with self.assertRaises(arl.LeaseSchemaError):
            store.get_lease(old)
        store.upgrade()
        self.assertEqual(store.get_metadata().schema_version, arl.SCHEMA_VERSION)
        self.assertEqual(store.get_lease(old).state, LeaseState.RESERVED)
        fields = _fields(old)
        job = compute_job_id(fields)
        fields.pop("attempt_id")
        self.assertEqual(store.reserve(old, job, **fields).hold.detail, "attempt_id_unknown")
        store.upgrade()                                 # idempotent

    def test_upgrade_never_creates_a_store(self):
        empty = self.dir / "empty.sqlite"
        empty.touch()
        LeaseStore(empty).upgrade()
        with sqlite3.connect(empty) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sqlite_schema").fetchone()[0], 0)
        with self.assertRaises(sqlite3.Error):
            LeaseStore(self.dir / "absent.sqlite").upgrade()
        self.assertFalse((self.dir / "absent.sqlite").exists())


class ReviewJobClaimTests(_LocalStoreCase):
    """Item 6: the review-job claim journals the minted id; no silent self-minting."""

    def job_store(self):
        job = Store(self.dir / "job", clock=lambda: self.now)
        job.admit(envelope())
        return job

    def test_claim_journals_the_minted_id_and_reconciles_only_that_id(self):
        job = self.job_store()
        attempt = mint_attempt_id(self.store)
        request = dict(operation_id=str(uuid.uuid4()), expected_revision=0, generation=0,
                       data={"lease_seconds": 60}, attempt_id=attempt)
        self.assertEqual(job.change("claim", **request).state["attempt"]["attempt_id"], attempt)
        self.assertTrue(job.change("claim", **request).reconciled)
        self.assertEqual(job.claimed_attempt_for_operation(request["operation_id"]), attempt)
        with self.assertRaises(Hold):
            job.change("claim", **dict(request, attempt_id=mint_attempt_id(self.store)))

    def test_claim_without_a_minted_id_is_refused(self):
        job = self.job_store()
        for attempt in (None, "not-a-uuid"):
            with self.subTest(attempt=attempt), self.assertRaises(Hold):
                job.change("claim", operation_id=str(uuid.uuid4()), expected_revision=0,
                           generation=0, data={"lease_seconds": 60}, attempt_id=attempt)
        self.assertEqual(job.get().state["state"], "waiting")

    def test_explicit_local_minter_for_unmanaged_jobs(self):
        job = self.job_store()
        attempt = LocalAttemptMinter().mint_attempt()
        state = job.change("claim", operation_id=str(uuid.uuid4()), expected_revision=0,
                           generation=0, data={"lease_seconds": 60}, attempt_id=attempt).state
        self.assertEqual(state["attempt"]["attempt_id"], attempt)


class ReviewRequestBindingTests(_LocalStoreCase):
    """Item 8: the lease job id hashes the review job id; the controller refuses a
    reservation whose review job differs from the durable binding's."""

    def test_review_job_id_alone_changes_the_lease_job_id(self):
        attempt = mint_attempt_id(self.store)
        self.assertIn("review_job_id", arl._JOB_ID_FIELDS)
        self.assertNotEqual(compute_job_id(_fields(attempt)),
                            compute_job_id(_fields(attempt, fixture_review_job_id("other"))))

    def test_store_refuses_a_job_id_that_does_not_hash_the_review_job(self):
        attempt = mint_attempt_id(self.store)
        fields = _fields(attempt)
        job = compute_job_id(fields)
        fields.pop("attempt_id")
        fields["review_job_id"] = fixture_review_job_id("other")
        with self.assertRaisesRegex(ValueError, "job_id_mismatch"):
            self.store.reserve(attempt, job, **fields)
        self.assertTrue(self.reserve(attempt).ok)       # the mint was not consumed

    def test_controller_refuses_review_job_differing_from_binding(self):
        controller = _test_only_unbound_admission(self.store, clock=lambda: float(self.now))
        attempt = mint_attempt_id(self.store)
        job = compute_job_id(_fields(attempt))
        other = fixture_review_job_id("other")
        for binding in (fixture_binding(attempt, job, other),
                        fixture_binding(mint_attempt_id(self.store), job, REVIEW),
                        fixture_binding(attempt, "d" * 64, REVIEW), None,
                        {**fixture_binding(attempt, job, REVIEW), "job_id": None}):
            with self.subTest(binding=binding):
                result = controller.reserve(attempt, job, {}, review_job_id=REVIEW,
                                            binding=binding)
                self.assertIsNone(result.reservation)
                self.assertEqual(result.decision.reason, "review_job_binding_mismatch")
        self.assertIsNone(self.store.get_lease(attempt))
        self.assertTrue(self.reserve(attempt).ok)


class RemoteAuthorityTests(_LocalStoreCase):
    """Items 6 and 8 over the authority protocol."""

    def setUp(self):
        super().setUp()
        os.chmod(self.path, 0o600)
        stat = os.stat(self.path)
        config = ala.AuthorityConfig(
            "authority", str(self.path), "controller", (("pool-1", "host-1", "slot-1"),),
            bindings=("binding-1",))
        ala.initialize_authority(config)
        self.server = ala.LeaseAuthorityServer(config, clock=lambda: self.now)
        server = self.server

        class Transport:
            def exchange(self, request):
                return server.handle(request.rstrip(b"\n"))

        self.remote = ala.RemoteLeaseStore(Transport(), "authority", controller_id="controller",
                                           expected_identity=(stat.st_dev, stat.st_ino),
                                           sleep=lambda _: None)

    def remote_reserve(self, attempt, review=REVIEW, **over):
        fields = _fields(attempt, review, **over)
        job = compute_job_id(fields)
        fields.pop("attempt_id")
        return self.remote.reserve(attempt, job, **fields)

    def raw(self, op, args, op_id):
        return json.loads(self.server.handle(json.dumps({
            "v": ala.PROTOCOL_VERSION, "op": op, "args": args, "op_id": op_id,
            "authority_id": "authority", "db_identity": list(self.server.db_identity),
            "controller_id": "controller"}).encode()))

    def test_remote_mint_then_reserve_then_replay(self):
        attempt = self.remote.mint_attempt()
        receipt = self.remote_reserve(attempt)
        self.assertTrue(receipt.ok, receipt.hold)
        self.assertEqual(receipt.lease.attempt_id, attempt)
        again = self.remote_reserve(attempt)
        self.assertFalse(again.ok)
        self.assertEqual(again.hold.detail, "attempt_id_replay")

    def test_remote_mint_is_idempotent_per_operation_id(self):
        first = self.raw("mint_attempt", {}, "op-mint-" + "a" * 16)
        second = self.raw("mint_attempt", {}, "op-mint-" + "a" * 16)
        self.assertEqual(first["result"], second["result"])
        self.assertTrue(second["replayed"])
        third = self.raw("mint_attempt", {}, "op-mint-" + "b" * 16)
        self.assertNotEqual(third["result"]["attempt_id"], first["result"]["attempt_id"])
        self.assertEqual(self.raw("mint_attempt", {"attempt_id": str(uuid.uuid4())},
                                  "op-mint-" + "c" * 16)["code"], "bad_args")

    def test_remote_reserve_of_an_invented_id_is_refused_with_a_fixed_reason(self):
        invented = str(uuid.uuid4())
        refused = self.remote_reserve(invented)
        self.assertEqual((refused.hold.cause, refused.hold.detail),
                         (HoldCause.NOT_FOUND, "attempt_id_unknown"))
        self.assertIsNone(self.store.get_lease(invented))

    def test_remote_reserve_binds_the_review_job(self):
        attempt = self.remote.mint_attempt()
        fields = _fields(attempt)
        job = compute_job_id(fields)
        fields.pop("attempt_id")
        fields["review_job_id"] = fixture_review_job_id("other")
        with self.assertRaises(ValueError):
            self.remote.reserve(attempt, job, **fields)
        self.assertIsNone(self.store.get_lease(attempt))
        self.assertTrue(self.remote_reserve(attempt).ok)

    def test_authority_upgrades_a_version_three_store_before_serving(self):
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE minted_attempts")
            db.execute("DROP TABLE attempt_clock")
            db.execute("UPDATE lease_meta SET schema_version = 3")
        self.assertEqual(self.remote.mint_attempt().count("-"), 4)
        self.assertEqual(self.store.get_metadata().schema_version, arl.SCHEMA_VERSION)


# --------------------------------------------------------------------------
# Item 7: the typed boundary
# --------------------------------------------------------------------------

_QUALIFIERS = frozenset({
    "qualify_attempt_id", "qualify_job_id", "qualify_provider", "qualify_pool_id",
    "qualify_host_id", "qualify_slot_id", "qualify_binding_id", "qualify_producer_code",
    "qualify_producer_instance_id", "_qualify_optional_producer_code", "_req_sha256",
    "_req_int", "_req_str", "_qualify_op_id", "_qualify_optional_sha256",
    "_qualify_optional_epoch", "_qualify_issued_at", "_qualify_header_int",
    "_qualify_legacy_version", "_qualify_schema_names", "_qualify_boot_id", "_require_type",
})
_RAW_CALLER = frozenset({"a", "args", "raw_args", "req"})
_TX_CONTROL = ("PRAGMA ", "BEGIN", "COMMIT", "ROLLBACK")


def _tuple_names(tree, name):
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == name):
            return {elt.value for elt in node.value.elts}
    return set()


def _scoped_calls(tree):
    """(enclosing function qualname, call node) for every call in the module."""
    out = []

    def visit(node, scope):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, scope + [child.name])
            elif isinstance(child, ast.ClassDef):
                visit(child, scope + [child.name])
            else:
                if isinstance(child, ast.Call):
                    out.append((".".join(scope), child))
                visit(child, scope)
    visit(tree, [])
    return out


def _functions(tree):
    found = {}

    def visit(node, scope):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.ClassDef)):
                name = ".".join(scope + [child.name])
                found[name] = child
                visit(child, scope + [child.name])
    visit(tree, [])
    return found


def _body(fn):
    body = list(fn.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]
    return body


def _constant_strings(node):
    if isinstance(node, ast.Constant) and type(node.value) is str:
        return [node.value]
    if isinstance(node, ast.IfExp):
        a, b = _constant_strings(node.body), _constant_strings(node.orelse)
        return a + b if a is not None and b is not None else None
    return None


def _names_in(node):
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _module_constants(tree):
    """Module-level UPPER_CASE names bound once to a literal number or string."""
    bound = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            literal = isinstance(node.value, ast.Constant) and type(node.value.value) in (int, str)
            bound[name] = literal and name not in bound and name.isupper()
    return {name for name, ok in bound.items() if ok}


def _top_level_calls(fn):
    """Calls made by an UNCONDITIONAL top-level statement of ``fn`` (they dominate
    every exit, because a typed constructor may not return early)."""
    calls = []
    for stmt in _body(fn):
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            calls.append(stmt.value)
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign)) and isinstance(stmt.value, ast.Call):
            calls.append(stmt.value)
    return calls


def _first_require_type(fn, param):
    body = _body(fn)
    if not body:
        return False
    stmt = body[0]
    return (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Name) and stmt.value.func.id == "_require_type"
            and stmt.value.args and isinstance(stmt.value.args[0], ast.Name)
            and stmt.value.args[0].id == param)


def _typed_classes(tree, sink_fns):
    """The value types the sinks accept: the names in their runtime assertions."""
    names = set()
    for fn in sink_fns:
        first = _body(fn)[0]
        names |= {a.id for a in first.value.args[1:] if isinstance(a, ast.Name)}
    return {node.name: node for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name in names}


def _check_typed_class(cls):
    errors = []
    frozen = any(isinstance(d, ast.Call) and getattr(d.func, "id", "") == "dataclass"
                 and any(k.arg == "frozen" and getattr(k.value, "value", None) is True
                         for k in d.keywords) for d in cls.decorator_list)
    if not frozen:
        errors.append(f"{cls.name}: not a frozen dataclass")
    fields = []
    for stmt in cls.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            init_false = (isinstance(stmt.value, ast.Call)
                          and any(k.arg == "init" and getattr(k.value, "value", True) is False
                                  for k in stmt.value.keywords))
            if not init_false:
                fields.append(stmt.target.id)
    post = next((s for s in cls.body if isinstance(s, ast.FunctionDef)
                 and s.name == "__post_init__"), None)
    if post is None:
        if fields:
            errors.append(f"{cls.name}: fields without a qualifying constructor")
        return errors
    if any(isinstance(n, ast.Return) for n in ast.walk(post)):
        errors.append(f"{cls.name}.__post_init__: early return (qualification not dominant)")
    qualified = set()
    for call in _top_level_calls(post):
        if isinstance(call.func, ast.Name) and call.func.id in _QUALIFIERS and call.args:
            arg = call.args[0]
            if (isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name)
                    and arg.value.id == "self"):
                qualified.add(arg.attr)
    for name in fields:
        if name not in qualified:
            errors.append(f"{cls.name}.{name}: not unconditionally qualified")
    if cls.name == "_ReserveRequest" and not any(
            isinstance(c.func, ast.Name) and c.func.id == "_require_job_binding"
            for c in _top_level_calls(post)):
        errors.append("_ReserveRequest: job id binding not unconditional")
    return errors


def lease_boundary_violations(src: str) -> list[str]:
    """Every SQL statement of the lease store runs in a named sink or reader (or the
    constant transaction control), each sink asserts its typed value at run time,
    and every typed value qualifies each field unconditionally."""
    tree = ast.parse(src)
    errors = []
    sinks, readers = _tuple_names(tree, "SQL_SINKS"), _tuple_names(tree, "SQL_READERS")
    constants = _module_constants(tree)
    fns = _functions(tree)
    if not sinks or not readers or not (sinks | readers) <= set(fns):
        return ["sink/reader registry missing"]
    for scope, call in _scoped_calls(tree):
        func = call.func
        if isinstance(func, ast.Attribute) and func.attr == "connect" and scope != "LeaseStore._tx":
            errors.append(f"{scope}: opens a connection outside _tx")
        if not (isinstance(func, ast.Attribute)
                and func.attr in ("execute", "executemany", "executescript")):
            continue
        sql = call.args[0] if call.args else None
        strings = _constant_strings(sql) if sql is not None else None
        if scope == "LeaseStore._tx":
            if strings is None or not all(t.startswith(_TX_CONTROL) for t in strings) \
                    or len(call.args) > 1:
                errors.append(f"{scope}: non-constant transaction statement")
        elif scope in readers:
            if strings is None or not all(t.startswith(("SELECT ", "PRAGMA ")) and "=" not in
                                          t.split(" WHERE ")[0] for t in strings):
                errors.append(f"{scope}: reader runs a non-query")
            params = {fn_arg.arg for fn_arg in fns[scope].args.args} - {"conn"}
            if len(call.args) > 1 and not _names_in(call.args[1]) <= params:
                errors.append(f"{scope}: parameter outside its typed query")
        elif scope in sinks:
            param = [a.arg for a in fns[scope].args.args if a.arg != "conn"][0]
            subscript_schema = (isinstance(sql, ast.Subscript) and isinstance(sql.value, ast.Name)
                                and sql.value.id == "_SCHEMA")
            formatted = (isinstance(sql, ast.JoinedStr) and all(
                isinstance(v, ast.Constant) or (isinstance(v, ast.FormattedValue)
                                                and _names_in(v.value) == {param})
                for v in sql.values))
            if strings is None and not subscript_schema and not formatted:
                errors.append(f"{scope}: non-constant statement")
            if len(call.args) > 1 and not _names_in(call.args[1]) <= {param} | constants:
                errors.append(f"{scope}: parameter not taken from the typed value")
        else:
            errors.append(f"{scope}: executes SQL outside the sinks: {ast.unparse(call)[:80]}")
    sink_fns = []
    for name in sorted(sinks | readers):
        fn = fns[name]
        params = [a.arg for a in fn.args.args if a.arg != "conn"]
        if not params:
            if name in sinks:
                errors.append(f"{name}: a sink without a typed value")
            continue
        if not _first_require_type(fn, params[0]):
            errors.append(f"{name}: no runtime type assertion before the connection")
        else:
            sink_fns.append(fn)
    classes = _typed_classes(tree, sink_fns)
    for cls in classes.values():
        errors.extend(_check_typed_class(cls))
    # A typed value cannot be forged around its constructor.
    for scope, call in _scoped_calls(tree):
        text = ast.unparse(call.func)
        if text in ("object.__new__", "object.__setattr__") or text.endswith(".__new__"):
            owner = scope.split(".")[0]
            # TerminalReference is a read-side str wrapper, not a sink value: its
            # constructor qualifies every field and nothing writes it to a table
            if scope == "TerminalReference.__new__":
                continue
            if not (owner in classes and scope.endswith("__post_init__")):
                errors.append(f"{scope}: forges a typed value")
    return errors


def reply_boundary_violations(src: str) -> list[str]:
    """Every reply payload is built by a named reply sink from a typed store value;
    ``_envelope`` accepts only a ``_Reply``; ``_execute`` builds no payload itself."""
    tree = ast.parse(src)
    errors = []
    sinks = _tuple_names(tree, "REPLY_SINKS")
    fns = _functions(tree)
    if not sinks or not sinks <= set(fns) or "_Reply" not in fns:
        return ["reply sink registry missing"]
    for name in sinks:
        fn = fns[name]
        required = {a.arg for a in fn.args.args}
        asserted = {c.args[0].id for c in _top_level_calls(fn)
                    if isinstance(c.func, ast.Name) and c.func.id == "_require_type"
                    and c.args and isinstance(c.args[0], ast.Name)}
        if not required <= asserted:
            errors.append(f"{name}: parameters without a runtime type assertion")
    post = next((s for s in fns["_Reply"].body if isinstance(s, ast.FunctionDef)
                 and s.name == "__post_init__"), None)
    if post is None or not any(isinstance(c.func, ast.Name) and c.func.id == "_check_reply"
                               for c in _top_level_calls(post)):
        errors.append("_Reply: payload shape not checked by its constructor")
    envelope = fns.get("LeaseAuthorityServer._envelope")
    if envelope is None or not any(
            isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            and n.func.id == "_require_type" and len(n.args) == 2
            and isinstance(n.args[1], ast.Name) and n.args[1].id == "_Reply"
            for n in ast.walk(envelope)):
        errors.append("_envelope: result is not asserted to be a _Reply")
    for scope, call in _scoped_calls(tree):
        if isinstance(call.func, ast.Name) and call.func.id == "_Reply" and scope not in sinks:
            errors.append(f"{scope}: builds a _Reply outside the reply sinks")
        if (isinstance(call.func, ast.Attribute) and call.func.attr in ("execute", "executemany")
                and not scope.startswith("_Ledger.")):
            errors.append(f"{scope}: executes SQL outside the ledger")
    execute = fns.get("LeaseAuthorityServer._execute")
    if execute is None:
        return errors + ["_execute missing"]
    forbidden = {"LeaseRecord", "ReserveReceipt", "BeginReceipt", "ReleaseReceipt", "Hold",
                 "FenceState", "_Reply", "dict", "replace", "encode_lease", "_encode_hold"}
    for node in ast.walk(execute):
        if isinstance(node, (ast.Dict, ast.DictComp)):
            errors.append(f"_execute: builds a payload itself: {ast.unparse(node)[:80]}")
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in forbidden):
            errors.append(f"_execute: constructs {node.func.id}")
        if isinstance(node, ast.Return) and not (
                isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name)
                and node.value.func.id in sinks):
            errors.append(f"_execute: answers without a reply sink: {ast.unparse(node)[:80]}")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id in sinks:
            for arg in node.args:
                if _raw_caller_value(arg):
                    errors.append(f"_execute: raw caller field reaches {node.func.id}")
    return errors


def _raw_caller_value(node) -> bool:
    """A caller field used as a reply value, not merely as a store call argument."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and (
            isinstance(node.func.value, ast.Name) and node.func.value.id == "s"):
        return False                       # a store read: its result is the store's
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) \
            and node.value.id in _RAW_CALLER:
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
            and isinstance(node.func.value, ast.Name) and node.func.value.id in _RAW_CALLER:
        return True
    return any(_raw_caller_value(child) for child in ast.iter_child_nodes(node))


def _load(name, src):
    """Execute a mutated copy of a module (dataclasses need it registered while their
    classes are built; it is unregistered afterwards)."""
    module = types.ModuleType(f"{__package__}._mutated_{name}")
    module.__package__ = __package__
    sys.modules[module.__name__] = module
    try:
        exec(compile(src, f"<mutated {name}>", "exec"), module.__dict__)
    finally:
        sys.modules.pop(module.__name__, None)
    return module


def _mutate(src, old, new):
    assert src.count(old) == 1, old
    return src.replace(old, new)


def _accepts_raw_value(module) -> list[str]:
    """Runtime table: each typed write value refuses a raw caller value in each field.
    Returns the fields that ACCEPTED it (must be empty)."""
    key = module._AttemptKey(str(uuid.uuid4()))
    base = _fields(key.attempt_id)
    base["job_id"] = module.compute_job_id(base)
    base["op_id"] = None
    accepted = []
    for field in base:
        # an operation stamp is an opaque caller id by design (the authority stamps only
        # its digest key): it is bounded to a charset, so the raw probe carries a space
        raw = "op stamp" if field == "op_id" else SECRET
        probe = dict(base, **{field: raw})
        if field != "job_id":
            # re-bind the job id so ONLY the probed field is wrong
            probe["job_id"] = module.compute_job_id(probe)
        try:
            module._ReserveRequest(**probe)
        except (ValueError, TypeError):
            continue
        accepted.append(f"_ReserveRequest.{field}")
    for cls, args in ((module._AttemptKey, (SECRET,)), (module._OpStampQuery, ("",)),
                      (module._ExpireLease, (key, SECRET, None)),
                      (module._ExpireLease, (key, 1, " pad ")),
                      (module._StartLease, (key, SECRET, None)),
                      (module._ReleaseLease, (key, SECRET, None)),
                      (module._MetaFence, (SECRET, 0)),
                      (module._HeaderToken, (1 << 40, 0)),
                      (module._SchemaCreate, (("leases; DROP",),)),
                      (module._MintConsumption, (key.attempt_id,)),
                      (module._NewLease, (SECRET, 1.0))):
        try:
            cls(*args)
        except (ValueError, TypeError):
            continue
        accepted.append(cls.__name__)
    return accepted


class TypedBoundaryTests(unittest.TestCase):
    """Item 7: structural and runtime enforcement, with realistic negative controls."""

    def test_the_real_sources_keep_the_boundary(self):
        self.assertEqual(lease_boundary_violations(LEASE_SRC), [])
        self.assertEqual(reply_boundary_violations(AUTH_SRC), [])
        self.assertEqual(_accepts_raw_value(arl), [])

    def test_sinks_assert_their_type_at_run_time(self):
        tmp = _scratch()
        self.addCleanup(tmp.cleanup)
        store = LeaseStore(Path(tmp.name) / "l.sqlite")
        store.initialize(1, 0)
        with store._tx(immediate=True) as conn:
            for sink in (arl._sink_leases, arl._sink_minted, arl._sink_meta, arl._sink_schema,
                         arl._sink_header, arl._read_leases, arl._read_minted):
                for raw in (SECRET, {"attempt_id": SECRET}, (SECRET,), None):
                    with self.subTest(sink=sink.__name__, raw=raw), self.assertRaises(TypeError):
                        sink(conn, raw)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0], 0)

    def test_replies_assert_their_type_and_shape_at_run_time(self):
        tmp = _scratch()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "l.sqlite"
        LeaseStore(path).initialize(1, 0)
        os.chmod(path, 0o600)
        server = ala.LeaseAuthorityServer(ala.AuthorityConfig(
            "authority", str(path), "controller", (("pool-1", "host-1", "slot-1"),),
            bindings=("binding-1",)))
        with self.assertRaises(TypeError):
            server._envelope("e" * 64, ok=True, replayed=False, result={"leak": SECRET})
        with self.assertRaises(ValueError):
            ala._reply_reserve_refused(None, SECRET)
        with self.assertRaises(ValueError):
            ala._Reply("reserve", {"ok": False, "created": False, "launch_granted": False,
                                   "lease": None, "hold": {"cause": "conflict", "detail": SECRET}})
        with self.assertRaises(ValueError):
            ala._reply_recorded("get_lease", {"lease": {"attempt_id": SECRET}})
        with self.assertRaises(TypeError):
            ala._reply_reserve({"ok": True})
        with self.assertRaises(ValueError):
            ala._Reply("mint_attempt", {"attempt_id": SECRET})
        self.assertNotIn(SECRET, server._envelope("e" * 64, ok=True, replayed=False,
                                                  result=ala._reply_identity()).decode())

    def test_negative_control_conditional_qualifier(self):
        # the reviewed bypass: a qualifier that runs only under a condition
        conditional = _mutate(LEASE_SRC, "        qualify_pool_id(self.pool_id)\n",
                              "        if self.pool_id.startswith(\"pool\"):\n"
                              "            qualify_pool_id(self.pool_id)\n")
        self.assertIn("_ReserveRequest.pool_id: not unconditionally qualified",
                      lease_boundary_violations(conditional))
        self.assertIn("_ReserveRequest.pool_id", _accepts_raw_value(_load("cond", conditional)))
        early = _mutate(LEASE_SRC, "        qualify_attempt_id(self.attempt_id)\n        qualify_job_id(self.job_id)\n",
                        "        qualify_attempt_id(self.attempt_id)\n"
                        "        if self.op_id == \"trusted\":\n            return\n"
                        "        qualify_job_id(self.job_id)\n")
        self.assertIn("_ReserveRequest.__post_init__: early return (qualification not dominant)",
                      lease_boundary_violations(early))
        nested = _mutate(LEASE_SRC, "        _require_job_binding(self)\n",
                         "        if self.producer_code:\n            _require_job_binding(self)\n")
        self.assertIn("_ReserveRequest: job id binding not unconditional",
                      lease_boundary_violations(nested))

    def test_negative_control_raw_value_reaches_conn_execute(self):
        direct = _mutate(LEASE_SRC, "            _sink_leases(conn, _NewLease(request, issued_at))\n",
                         "            _sink_leases(conn, _NewLease(request, issued_at))\n"
                         "            conn.execute(\"UPDATE leases SET pool_id = ? WHERE attempt_id = ?\",\n"
                         "                         (pool_id, attempt_id))\n")
        self.assertTrue(any(e.startswith("LeaseStore.reserve: executes SQL outside the sinks")
                            for e in lease_boundary_violations(direct)))
        raw_param = _mutate(LEASE_SRC, "(change.key.attempt_id,))\n    return conn.execute(\n        \"DELETE FROM minted",
                            "(attempt_id,))\n    return conn.execute(\n        \"DELETE FROM minted")
        self.assertIn("_sink_minted: parameter not taken from the typed value",
                      lease_boundary_violations(raw_param))
        unasserted = _mutate(LEASE_SRC, "    _require_type(change, _MintedAttempt, _MintConsumption, _MintSweep)\n", "")
        self.assertIn("_sink_minted: no runtime type assertion before the connection",
                      lease_boundary_violations(unasserted))
        forged = _mutate(LEASE_SRC, "        key = request.key\n",
                         "        key = object.__new__(_AttemptKey)\n"
                         "        object.__setattr__(key, \"attempt_id\", attempt_id)\n")
        self.assertIn("LeaseStore.reserve: forges a typed value", lease_boundary_violations(forged))
        dynamic = _mutate(LEASE_SRC, "    return conn.execute(\"SELECT expires_at, reserved FROM minted_attempts WHERE attempt_id = ?\",",
                          "    return conn.execute(\"SELECT expires_at, reserved FROM minted_attempts WHERE attempt_id = '%s'\" % query.attempt_id or \"\",")
        self.assertIn("_read_minted: reader runs a non-query", lease_boundary_violations(dynamic))

    def test_negative_control_reply_built_with_raw_caller_field(self):
        literal = _mutate(AUTH_SRC, "            return _reply_reserve(r)\n",
                          "            return {\"ok\": r.ok, \"created\": r.created, \"launch_granted\": False,\n"
                          "                    \"lease\": None, \"hold\": {\"cause\": \"conflict\", \"detail\": a[\"pool_id\"]}}\n")
        errors = reply_boundary_violations(literal)
        self.assertTrue(any(e.startswith("_execute: builds a payload itself") for e in errors))
        self.assertTrue(any(e.startswith("_execute: answers without a reply sink") for e in errors))
        through_sink = _mutate(AUTH_SRC, "                return _reply_reserve_refused(existing, \"attempt_id_replay\")\n",
                               "                return _reply_reserve_refused(existing, a[\"pool_id\"])\n")
        self.assertIn("_execute: raw caller field reaches _reply_reserve_refused",
                      reply_boundary_violations(through_sink))
        smuggled = _mutate(AUTH_SRC, "            return _reply_reserve(r)\n",
                           "            return _reply_recorded(op, {\"ok\": False, \"created\": False, "
                           "\"launch_granted\": False, \"lease\": None, \"hold\": {\"cause\": \"conflict\", "
                           "\"detail\": a[\"pool_id\"]}})\n")
        self.assertTrue(any(e.startswith("_execute: builds a payload itself")
                            for e in reply_boundary_violations(smuggled)))
        unchecked = _mutate(AUTH_SRC, "            _require_type(fields[\"result\"], _Reply)\n", "")
        self.assertIn("_envelope: result is not asserted to be a _Reply",
                      reply_boundary_violations(unchecked))
        # and at run time the mutated authority's reply is refused before it is sent
        module = _load("auth_literal", literal)
        tmp = _scratch()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "l.sqlite"
        LeaseStore(path).initialize(1, 0)
        os.chmod(path, 0o600)
        config = module.AuthorityConfig(
            "authority", str(path), "controller", (("pool-1", "host-1", "slot-1"),),
            bindings=("binding-1",))
        module.initialize_authority(config)
        server = module.LeaseAuthorityServer(config)
        attempt = LeaseStore(path).mint_attempt()
        # within the authority's reservation bound, so the reply sink is reached
        fields = _fields(attempt, valid_until=int(time.time()) + 600)
        fields["job_id"] = compute_job_id(fields)
        reply = json.loads(server.handle(json.dumps({
            "v": ala.PROTOCOL_VERSION, "op": "reserve", "args": fields,
            "op_id": "op-literal-" + "a" * 16, "authority_id": "authority",
            "db_identity": list(server.db_identity), "controller_id": "controller"}).encode()))
        self.assertEqual(reply.get("code"), "internal")
        self.assertNotIn("pool-1", json.dumps(reply))


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
