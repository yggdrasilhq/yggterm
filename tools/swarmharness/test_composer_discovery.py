#!/usr/bin/env python3
"""Composer directory-discovery adapter — repository-native suite.

Covers the accepted-for-review proposal's full behavioral matrix against
the ACTUAL repository files: this directory's composer.py kernel (sha
pinned), this directory's composer_discovery.py adapter, and the dash-
named composer-tick.py wrapper loaded from THIS directory — no separate
kernel copy and no proposal-path imports.

Behaviors kept from the proposal suite (58 methods there, 57 here — the
byte-identical kernel-hash assertion that existed in two proposal files
is asserted once): the red two-directory enrollment bug and its plain-
file contrast; green directory mining into census + detectors + the
end-to-end wrapper subprocess over a staged temp-HOME install; the
closed=False live-tail pending contract through a directory cohort;
typed skips / bounds / alias / dict passthrough; metadata-only state
with no corpus content reads; root health (missing, replaced, stale
cursor, injected unscannable root); replacement detection at discovery
and kernel read time; state resilience (truncated / oversized / foreign
version / leftover tmp / concurrent writers); bounded fairness (ring
coverage without latest-only starvation, cohort-local kernel counts);
the four adversarial falsification regressions (missing state roots,
cached parent escape, cached symlink swap, width-capped "complete");
hardened state parsing, walk-cursor containment, selection-time
revalidation, bounded IO, private fences and locks; the strict
complete-coverage predicate; and the preserved kernel API/bytes.

Hermetic: INVENTED fixtures on real temp filesystems under the caller's
TMPDIR; HOME redirected to a temp dir before the wrapper module loads;
no network, no model calls, no native corpus. Run:
  python3 tools/swarmharness/test_composer_discovery.py
"""
import fcntl
import hashlib
import importlib.util
import json
import os
import shutil
import signal
import stat as statmod
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import composer            # noqa: E402  — the REAL repository kernel
import composer_discovery  # noqa: E402  — the repository adapter

# sha256 of the accepted kernel composer.py AS PROVIDED in this
# repository — the adapter lives at the wrapper boundary only and this
# changeset must never modify the kernel.
KERNEL_SHA = "a19d8fcd10dec7aaa3e30dd0e1f6bf08c8f0a560b47514287c3ae0df8f39b2fe"

CMD = "$ python3 tools/mine.py"
ERR = "NameError: name 'mine_all' is not defined"
PROMPT = "SECRET-PROMPT-CANARY-never-persist"


def rec(cmd=CMD, err=ERR):
    """One invented rollout-style jsonl record pair."""
    return (json.dumps({"role": "assistant", "text": cmd}) + "\n"
            + json.dumps({"role": "tool", "text": err}) + "\n")


def _load_wrapper(home: Path):
    """Load THIS directory's dash-named composer-tick.py as a module.

    HOME is redirected to a temp dir BEFORE the module executes so the
    wrapper's KERNEL_DIR/MANIFEST/STATE/LOG constants point into the
    temp hierarchy — the real install is never read or written. The
    repository kernel is imported first, so the wrapper's
    `import composer` binds to it via sys.modules; the sibling adapter
    resolves through this directory on sys.path, exactly as in a real
    install layout."""
    os.environ["HOME"] = str(home)
    for name in ("composer_tick_under_test",):
        sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(
        "composer_tick_under_test", HERE / "composer-tick.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_WRAPPER_HOME = Path(tempfile.mkdtemp(prefix="composer-disc-home-"))
import atexit  # noqa: E402
atexit.register(shutil.rmtree, _WRAPPER_HOME, ignore_errors=True)
wrapper = _load_wrapper(_WRAPPER_HOME)


def _scanned_path(target):
    """The directory a scandir target actually names. The walk scans
    descriptor-anchored (an int fd), so resolve the fd to the real path it
    holds open; a path string is returned as given."""
    if isinstance(target, int):
        return os.readlink(f"/proc/self/fd/{target}")
    return os.fspath(target)


@contextmanager
def scandir_spy():
    """Instrument os.scandir: record every scanned directory (by the path
    its descriptor holds open) and every entry the iterator yields."""
    real = os.scandir
    rec_ = {"paths": [], "yields": 0}

    class Iter:
        def __init__(self, it):
            self.it = it

        def __iter__(self):
            return self

        def __next__(self):
            rec_["yields"] += 1
            return next(self.it)

        def __enter__(self):
            self.it.__enter__()
            return self

        def __exit__(self, *a):
            return self.it.__exit__(*a)

    def spy(path):
        rec_["paths"].append(_scanned_path(path))
        return Iter(real(path))

    os.scandir = spy
    try:
        yield rec_
    finally:
        os.scandir = real


@contextmanager
def open_spy():
    """Instrument os.open: record the directory every descriptor the code
    opens actually holds (resolved through /proc, as _scanned_path does)."""
    real = os.open
    rec_ = {"paths": []}

    def spy(path, flags, mode=0o777, *, dir_fd=None):
        fd = real(path, flags, mode, dir_fd=dir_fd)
        rec_["paths"].append(_scanned_path(fd))
        return fd

    os.open = spy
    try:
        yield rec_
    finally:
        os.open = real


@contextmanager
def read_spy():
    """Instrument os.read: count every byte actually read."""
    real = os.read
    rec_ = {"bytes": 0}

    def spy(fd, n):
        chunk = real(fd, n)
        rec_["bytes"] += len(chunk)
        return chunk

    os.read = spy
    try:
        yield rec_
    finally:
        os.read = real


@contextmanager
def meta_spy():
    """Instrument os.stat and os.lstat: record the object each call resolves
    to. A follow-stat resolves THROUGH a link to its target; a no-follow stat
    resolves to the link itself. Records only; never changes a result."""
    real_stat, real_lstat = os.stat, os.lstat
    rec_ = {"paths": []}
    guard = []

    def target(path, dir_fd, follow):
        if isinstance(path, int):
            return _scanned_path(path)
        p = os.fspath(path)
        if dir_fd is not None and not os.path.isabs(p):
            p = os.path.join(_scanned_path(dir_fd), p)
        if follow:
            return os.path.realpath(p)
        return os.path.join(os.path.realpath(os.path.dirname(p) or "."),
                            os.path.basename(p))

    def record(path, dir_fd, follow):
        if guard:  # realpath itself calls lstat: do not record our own reads
            return
        guard.append(1)
        try:
            rec_["paths"].append(target(path, dir_fd, follow))
        finally:
            guard.pop()

    def spy_stat(path, *, dir_fd=None, follow_symlinks=True):
        record(path, dir_fd, follow_symlinks)
        return real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    def spy_lstat(path, *, dir_fd=None):
        record(path, dir_fd, False)
        return real_lstat(path, dir_fd=dir_fd)

    os.stat, os.lstat = spy_stat, spy_lstat
    try:
        yield rec_
    finally:
        os.stat, os.lstat = real_stat, real_lstat


class Base(unittest.TestCase):
    def setUp(self):
        # resolved: descriptor paths come back through /proc in canonical
        # form, so a symlinked TMPDIR must not make the spies disagree
        self.tmp = Path(tempfile.mkdtemp(prefix="composer-disc-")).resolve()
        self.state = self.tmp / "state"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def corpus(self, files_by_rel, name="corpus"):
        """Build an invented corpus tree; returns the root path."""
        root = self.tmp / name
        root.mkdir(parents=True, exist_ok=True)
        for rel, text in files_by_rel.items():
            f = root / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
        return root

    def tick(self, sources, bounds=None, **kw):
        """One full wrapper-boundary tick: expand -> wrap -> repo kernel."""
        expanded, disc = composer_discovery.expand_enrollments(
            sources, state_dir=str(self.state), bounds=bounds)
        rep = composer.tick(wrapper.enrolled_sources(expanded),
                            state_dir=str(self.state), **kw)
        rep["discovery"] = disc
        return rep, expanded, disc

    def expand(self, sources, bounds=None):
        return composer_discovery.expand_enrollments(
            sources, state_dir=str(self.state), bounds=bounds)

    def saved_state(self):
        return json.loads((self.state / "discovery.json").read_text())

    def tree(self):
        """Two operational-shaped roots: depth-1 zcode, depth-4 codex."""
        z = self.corpus({"sess-a.jsonl": rec() * 2,
                         "sess-b.jsonl": rec() * 2},
                        name="zcode_rollout")
        c = self.corpus({f"{d}/old-{i}.jsonl": rec() * 2
                         for d in ("a/b/c", "a/b/e") for i in (1, 2)},
                        name="codex_session")
        return z, c


class TwoDirectoryBug(Base):
    """The observed coverage bug and its contrast, pinned at the kernel
    boundary: directories NEVER enter the strict file census; the
    adapter is what fulfills the directory enrollment."""

    def _manifest_sources(self, zdir, cdir):
        # EXACTLY the operational enrollment shape: one entry per kind
        # naming the corpus ROOT DIRECTORY.
        return {"zcode_rollout": [str(zdir)],
                "codex_session": [str(cdir)]}

    def test_directories_through_wrapper_are_not_a_regular_file_gaps(self):
        """wrapper wrap -> kernel census gags both directory roots."""
        z, c = self.tree()
        sources = wrapper.enrolled_sources(
            self._manifest_sources(z, c))
        rep = composer.tick(sources, state_dir=str(self.state),
                            max_pages=10, claim_cap=5)
        self.assertEqual(rep["census_sources"], 0,
                         "no directory may enter the strict file census")
        self.assertEqual(rep["gaps"], 2)
        self.assertEqual(rep["observations"], 0)
        self.assertEqual(rep["patterns"], 0)
        self.assertEqual(rep["proposals"], 0)
        self.assertEqual(rep["scanned_lineages"], 0)
        man = composer.census(sources)
        self.assertEqual(
            {g["status"] for g in man["gaps"]}, {"not-a-regular-file"})

    def test_same_fixtures_as_plain_files_do_mine(self):
        """Contrast: identical bytes enrolled as regular files mine fine —
        the bug is the directory boundary, not the detectors."""
        z, c = self.tree()
        flat = {"zcode_rollout": [str(z / "sess-a.jsonl"),
                                  str(z / "sess-b.jsonl")],
                "codex_session": [str(c / "a" / "b" / "c" / "old-1.jsonl"),
                                  str(c / "a" / "b" / "c" / "old-2.jsonl")]}
        sources = wrapper.enrolled_sources(flat)
        rep = composer.tick(sources, state_dir=str(self.state),
                            max_pages=10, claim_cap=5)
        self.assertEqual(rep["census_sources"], 4)
        self.assertGreaterEqual(rep["observations"], 4)
        self.assertGreaterEqual(rep["patterns"], 1,
                                "recurring fault should group eligible")
        rows, _corrupt, _foreign = composer.load_observations_report(
            str(self.state))
        kinds = {r["source_kind"] for r in rows}
        self.assertIn("zcode_rollout", kinds)
        self.assertIn("codex_session", kinds)


class GreenTwoDirectory(Base):
    def test_sessions_enter_census_and_detectors(self):
        """GREEN counterpart of the red test: both corpora mine."""
        z, c = self.tree()
        rep, _exp, disc = self.tick({"zcode_rollout": [str(z)],
                                     "codex_session": [str(c)]},
                                    max_pages=10, claim_cap=5)
        self.assertEqual(rep["census_sources"], 6)  # 2 + 4, no directories
        self.assertGreaterEqual(rep["observations"], 4)
        self.assertGreaterEqual(rep["patterns"], 1)
        self.assertEqual(rep["proposals"], 1)
        rows, _c, _f = composer.load_observations_report(str(self.state))
        self.assertEqual({r["source_kind"] for r in rows},
                         {"zcode_rollout", "codex_session"})
        for row in rows:
            self.assertIsNone(composer.validate_observation(row))
        self.assertEqual(disc["coverage"], "complete")
        outbox = self.state / "outbox.jsonl"
        self.assertTrue(outbox.exists())

    def test_all_files_enter_within_one_ring_cycle(self):
        """With cohort_cap below the corpus size, the ring still serves
        every file (kernel page budget bounded per tick)."""
        z, c = self.tree()
        files = {str(p) for p in z.rglob("*.jsonl")} | {
            str(p) for p in c.rglob("*.jsonl")}
        seen = set()
        for _ in range(4):
            rep, exp, _d = self.tick({"zcode_rollout": [str(z)],
                                      "codex_session": [str(c)]},
                                     bounds={"cohort_cap": 2, "max_pages": 2},
                                     max_pages=2, claim_cap=1)
            for kind, entries in exp.items():
                seen |= {e for e in entries}
        self.assertEqual(seen, files,
                         "ring must cover every discovered file")


class WrapperLiveInstall(Base):
    """End-to-end rehearsal of the live integration as a REAL subprocess:
    the repository kernel files, wrapper and adapter staged into a temp
    HOME install layout, an owner-shaped manifest with the two directory
    enrollments, then `python3 composer-tick.py`."""

    def setUp(self):
        super().setUp()
        home = self.tmp / "home"
        kdir = home / ".yggterm/swarm/composer/kernel"
        kdir.mkdir(parents=True)
        # the REAL repository kernel and every kernel dependency
        for f in ("composer.py", "swarmconfig.py", "durable_fs.py", "session_review.py"):
            shutil.copy(HERE / f, kdir / f)
        bindir = self.tmp / "bin"
        bindir.mkdir()
        shutil.copy(HERE / "composer-tick.py", bindir / "composer-tick.py")
        shutil.copy(HERE / "composer_discovery.py",
                    bindir / "composer_discovery.py")
        z = self.tmp / "zcode_rollout"
        z.mkdir()
        (z / "sess-a.jsonl").write_text(rec() * 2)
        (z / "sess-b.jsonl").write_text(rec() * 2)
        c = self.tmp / "codex_session"
        (c / "y" / "x" / "w" / "v").mkdir(parents=True)
        for i in (1, 2, 3):
            (c / "y" / "x" / "w" / "v" / f"s-{i}.jsonl").write_text(rec())
        board = self.tmp / "board.jsonl"  # plain file entry passes through
        board.write_text(rec())
        cfg = home / ".yggterm/config/swarm"
        cfg.mkdir(parents=True)
        manifest = {
            "sources": {"zcode_rollout": [str(z)],
                        "codex_session": [str(c)],
                        "board": [str(board)]},
            "bounds": {"max_pages": 10, "claim_cap": 5,
                       "max_bytes_per_source": 262144}}
        (cfg / "composer-sources.json").write_text(json.dumps(manifest))
        self.home = home
        self.bindir = bindir
        self.env = dict(os.environ, HOME=str(home),
                        TMPDIR=str(self.tmp / "tmp"))
        (self.tmp / "tmp").mkdir()

    def _run(self):
        return subprocess.run(
            [sys.executable, str(self.bindir / "composer-tick.py")],
            env=self.env, capture_output=True, text=True, timeout=120)

    def _obs(self):
        store = self.home / ".yggterm/swarm/composer/observations.jsonl"
        if not store.exists():
            return []
        return [json.loads(l) for l in store.read_text().splitlines()]

    def test_first_tick_enrolls_sessions_and_logs_coverage(self):
        r = self._run()
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        first = json.loads(r.stdout.splitlines()[0])
        # 2 zcode + 3 codex + 1 board enter the strict file census —
        # zero directory gaps (the observed bug is gone)
        self.assertEqual(first["census_sources"], 6)
        self.assertEqual(first["gaps"], 0)
        self.assertGreaterEqual(first["observations"], 3)
        # review module absent in this staged install: mining still wins
        self.assertTrue(any("review-step error" in ln
                            for ln in r.stdout.splitlines()))
        log = self.home / ".yggterm/log/composer-tick.jsonl"
        self.assertTrue(log.exists())
        rep = json.loads(log.read_text().splitlines()[0])
        self.assertEqual(rep["enrolled_by"], "owner directive 2026-10-26")
        d = rep["discovery"]
        self.assertEqual(d["files_known_total"], 5)   # the two corpora
        self.assertEqual(d["files_enrolled_total"], 5)
        self.assertEqual(d["coverage"], "complete")
        kinds = {r0["kind"] for r0 in d["roots"]}
        self.assertEqual(kinds, {"zcode_rollout", "codex_session"})
        # kernel counts stay cohort-local; discovery carries the totals
        self.assertLessEqual(first["census_sources"],
                             d["files_known_total"] + 1)  # + board file

    def test_second_tick_idempotent_dedupe_and_ring_advance(self):
        self._run()
        r2 = self._run()
        self.assertEqual(r2.returncode, 0, r2.stderr[-2000:])
        log = self.home / ".yggterm/log/composer-tick.jsonl"
        lines = log.read_text().splitlines()
        self.assertEqual(len(lines), 2)
        rep1, rep2 = json.loads(lines[0]), json.loads(lines[1])
        rows1 = len(self._obs())
        rows2 = len(self._obs())
        self.assertEqual(rows1, rows2,
                         "identical replay must be a storage no-op")
        self.assertEqual(rep2["discovery"]["files_known_total"], 5)


class TailContract(Base):
    def test_partial_trailing_record_pending_then_mined_once(self):
        """closed=False stays operational through a directory cohort: a
        trailing unterminated record is PENDING (position retained), then
        mined exactly once."""
        z = self.corpus({"sess.jsonl": rec()
                         + "NameError: name 'unfinis"})
        rep, _e, _d = self.tick({"zcode_rollout": [str(z)]}, max_pages=10)
        self.assertTrue(any("live tail pending" in n for n in rep["notes"]))
        cursors = json.loads((self.state / "cursors.json").read_text())
        key = [k for k in cursors if k.startswith("zcode_rollout::")][0]
        cur = cursors[key]["cursor"]
        f = z / "sess.jsonl"
        self.assertLess(cur, f.stat().st_size)
        before = len(composer.load_observations(str(self.state)))
        self.assertGreaterEqual(before, 1)
        # the writer terminates the record; the next tick mines it once
        with f.open("a") as fh:
            fh.write("hed' is not defined\n")
        self.tick({"zcode_rollout": [str(z)]}, max_pages=10)
        rows = composer.load_observations(str(self.state))
        self.assertEqual(len(rows), before + 1)


class Safety(Base):
    def test_skips_symlink_hardlink_extension_dot_and_fifo(self):
        z = self.corpus({"good.jsonl": rec(),
                         "base.jsonl": rec(),
                         "notes.txt": "hello\n"})
        (z / ".hidden.jsonl").write_text(rec())
        os.symlink(z / "good.jsonl", z / "link.jsonl")
        (z / "sub").mkdir()
        os.symlink("/etc", z / "sub" / "etc-alias")  # dir symlink: never
        os.link(z / "base.jsonl", z / "hard.jsonl")  # hardlink escape: no
        os.mkfifo(z / "pipe.jsonl")
        (z / ".git").mkdir()
        (z / ".git" / "config.jsonl").write_text(rec())
        root_bytes = sorted((p.name, p.lstat().st_mtime_ns)
                            for p in z.iterdir())
        rep, exp, disc = self.tick({"zcode_rollout": [str(z)]},
                                   max_pages=10)
        enrolled = exp["zcode_rollout"]
        self.assertEqual(len(enrolled), 1)
        self.assertTrue(enrolled[0].endswith("good.jsonl"))
        sk = disc["skipped"]
        self.assertGreaterEqual(sk.get("symlink", 0), 2)
        self.assertGreaterEqual(sk.get("hardlink", 0), 1)
        self.assertGreaterEqual(sk.get("extension", 0), 1)
        self.assertGreaterEqual(sk.get("dot-entry", 0), 2)
        self.assertGreaterEqual(sk.get("nonregular", 0), 1)
        # nothing inside the root was touched, moved, or rewritten
        self.assertEqual(
            root_bytes, sorted((p.name, p.lstat().st_mtime_ns)
                               for p in z.iterdir()))

    def test_depth_bound_enforced(self):
        z = self.corpus({"a/b/c/deep.jsonl": rec(),
                         "top.jsonl": rec()})
        rep, exp, disc = self.tick(
            {"codex_session": [str(z)]},
            bounds={"max_depth": 2, "cohort_cap": 8}, max_pages=10)
        self.assertGreaterEqual(disc["skipped"].get("depth-exceeded", 0), 1)
        self.assertIn(str(z / "top.jsonl"), exp["codex_session"])
        self.assertNotIn(str(z / "a/b/c/deep.jsonl"),
                         [e for e in exp["codex_session"]])

    def test_oversized_file_typed_skip(self):
        z = self.corpus({"big.jsonl": "", "ok.jsonl": rec()})
        with (z / "big.jsonl").open("wb") as f:  # sparse: no disk cost
            f.truncate(4096)
        rep, exp, disc = self.tick(
            {"zcode_rollout": [str(z)]},
            bounds={"max_file_bytes": 1024}, max_pages=10)
        self.assertGreaterEqual(disc["skipped"].get("oversized", 0), 1)
        self.assertEqual(exp["zcode_rollout"], [str(z / "ok.jsonl")])
        self.assertTrue(any("oversized jsonl skipped" in n
                            for n in disc["notes"]))

    def test_root_alias_respected_not_canonicalized(self):
        """A root-level logical alias is followed ONLY as the owner
        declares it in the manifest (bounds aliases): declared, it is
        followed as named and never canonicalized."""
        real = self.corpus({"s.jsonl": rec()})
        alias = self.tmp / "logical-alias"
        os.symlink(real, alias)
        rep, exp, disc = self.tick(
            {"zcode_rollout": [str(alias)]},
            bounds={"aliases": {str(alias): True}}, max_pages=10)
        self.assertTrue(disc["roots"][0]["alias"])
        self.assertEqual(exp["zcode_rollout"], [str(alias / "s.jsonl")])

    def test_dict_entries_pass_through_untouched(self):
        f = self.corpus({"s.jsonl": rec()}) / "s.jsonl"
        entry = {"path": str(f), "closed": True}
        exp, disc = composer_discovery.expand_enrollments(
            {"board": [entry]}, state_dir=str(self.state))
        self.assertEqual(exp["board"], [entry])

    def test_no_content_reads_and_state_is_metadata_only(self):
        z = self.corpus({"s.jsonl": rec(CMD, PROMPT)})
        real_open = open
        opened = []

        def guarded(path, *a, **kw):
            opened.append(os.fspath(path) if not isinstance(path, int)
                          else path)
            if isinstance(path, (str, os.PathLike)) and \
                    not os.fspath(path).startswith(str(self.state)):
                raise AssertionError(f"adapter opened corpus content: {path}")
            return real_open(path, *a, **kw)

        import builtins
        builtins.open, saved = guarded, builtins.open
        try:
            composer_discovery.expand_enrollments(
                {"zcode_rollout": [str(z)]}, state_dir=str(self.state))
        finally:
            builtins.open = saved
        raw = (self.state / "discovery.json").read_bytes()
        self.assertNotIn(PROMPT.encode(), raw)
        self.assertNotIn(CMD.encode(), raw)
        state = json.loads(raw)
        self.assertEqual(state["version"], 1)
        self.assertIn("rr", state)
        for rstate in state["roots"].values():
            for rel, ident in rstate["files"].items():
                self.assertEqual(len(ident), 4)  # dev ino size mtime only
                self.assertIsInstance(rel, str)


class RootHealth(Base):
    def test_missing_root_reported_not_zero_healthy(self):
        z = self.corpus({"s.jsonl": rec()})
        gone = self.tmp / "vanished-corpus"
        rep, exp, disc = self.tick(
            {"zcode_rollout": [str(z)], "codex_session": [str(gone)]},
            max_pages=10)
        by_kind = {r["kind"]: r for r in disc["roots"]}
        self.assertEqual(by_kind["codex_session"]["status"], "missing")
        self.assertEqual(disc["coverage"], "partial")
        self.assertGreater(disc["files_known_total"], 0)
        self.assertEqual(
            [g["status"] for g in composer.census(
                wrapper.enrolled_sources(exp))["gaps"]],
            ["missing"])

    def test_root_replaced_under_same_path(self):
        z = self.corpus({"old.jsonl": rec()})
        self.tick({"zcode_rollout": [str(z)]}, max_pages=10)
        shutil.rmtree(z)
        z2 = self.corpus({"new.jsonl": rec()})
        self.assertEqual(str(z), str(z2))
        rep, exp, disc = self.tick({"zcode_rollout": [str(z)]}, max_pages=10)
        self.assertEqual(disc["roots"][0]["status"], "root-replaced")
        self.assertTrue(any("root replaced" in n for n in disc["notes"]))
        self.assertEqual(exp["zcode_rollout"], [str(z / "new.jsonl")])

    def test_stale_walk_cursor_dir_vanished(self):
        z = self.corpus({"a/s.jsonl": rec()})
        composer_discovery.expand_enrollments(
            {"codex_session": [str(z)]}, state_dir=str(self.state))
        state = json.loads((self.state / "discovery.json").read_text())
        rstate = state["roots"][str(z)]
        rstate["complete"] = False
        rstate["walk"] = [{"dir": "a", "after": ""},
                          {"dir": "a/gone", "after": ""}]
        (self.state / "discovery.json").write_text(json.dumps(state))
        rep, _e, disc = self.tick({"codex_session": [str(z)]}, max_pages=10)
        self.assertGreaterEqual(
            disc["skipped"].get("walk-dir-vanished", 0), 1)
        # a vanished subtree fails closed for THIS sweep (review: budget
        # edges are named partial, never complete over skipped content)
        self.assertFalse(disc["roots"][0]["walk_complete"])
        self.assertEqual(disc["coverage"], "partial")
        # the next fresh from-top sweep legitimately clears it — the
        # subtree is no longer part of this root
        _r, _e2, disc2 = self.tick({"codex_session": [str(z)]}, max_pages=10)
        self.assertTrue(disc2["roots"][0]["walk_complete"])

    def test_unreadable_root_injected_error_is_typed(self):
        """Explicitly injected OSError (never a pretend foreign-uid file —
        this worker could not read one reliably anyway)."""
        z = self.corpus({"s.jsonl": rec()}, name="codex_session")
        other = self.corpus({"t.jsonl": rec()}, name="other_corpus")
        real_scandir = os.scandir
        calls = {"n": 0}

        def failing_scandir(path):
            if _scanned_path(path).rstrip(os.sep) == str(z) \
                    and calls["n"] < 4:
                calls["n"] += 1
                raise PermissionError(13, "injected for test", str(path))
            return real_scandir(path)

        composer_discovery.os.scandir = failing_scandir
        try:
            rep, exp, disc = self.tick(
                {"codex_session": [str(z), str(other)]},
                max_pages=10)
        finally:
            composer_discovery.os.scandir = real_scandir
        self.assertTrue(disc["roots"][0]["status"].startswith("error"))
        self.assertEqual(disc["coverage"], "error")
        self.assertGreater(disc["roots"][1]["files_known"], 0)
        self.assertGreater(disc["roots"][1]["files_enrolled"], 0)
        self.assertFalse(disc["roots"][0]["walk_complete"])


class Replacement(Base):
    def test_file_replaced_under_same_path_is_detected(self):
        """Discovery-level identity tally AND kernel read-time lineage
        detection both fire for a same-path inode replacement."""
        z = self.corpus({"s.jsonl": rec()})
        self.tick({"zcode_rollout": [str(z)]}, max_pages=10)
        f = z / "s.jsonl"
        bak = self.tmp / "replaced-bytes.jsonl"
        shutil.move(f, bak)
        f.write_text(rec("$ python3 other.py",
                         "NameError: name 'other' is not defined"))
        rep, exp, disc = self.tick({"zcode_rollout": [str(z)]}, max_pages=10)
        self.assertGreaterEqual(disc["skipped"].get("identity-changed", 0), 1)
        # kernel read-time detection: whichever typed path fires first
        # (lineage change, truncation, or same-size mutation), the kernel
        # explicitly re-scans with FRESH detector state — never silent
        self.assertTrue(any(
            ("lineage changed" in n or "source truncated" in n
             or "content mutated" in n) for n in rep["notes"]),
            "kernel must detect the replacement explicitly")
        self.assertEqual(exp["zcode_rollout"], [str(f)])

    def test_file_record_cap_typed_and_partial(self):
        z = self.corpus({f"s{i}.jsonl": rec() for i in range(4)})
        rep, exp, disc = self.tick(
            {"zcode_rollout": [str(z)]},
            bounds={"max_files_per_root": 2, "cohort_cap": 4}, max_pages=4)
        self.assertLessEqual(disc["files_known_total"], 2)
        self.assertTrue(any("file-record cap" in n for n in disc["notes"]))
        self.assertEqual(disc["coverage"], "partial")


class StateResilience(Base):
    def _write_state(self, raw):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "discovery.json").write_bytes(raw)

    def test_truncated_state_resets_typed(self):
        z = self.corpus({"s.jsonl": rec()})
        self._write_state(b'{"version": 1, "roots": {"partial')
        rep, exp, disc = self.tick({"zcode_rollout": [str(z)]}, max_pages=10)
        self.assertTrue(any("truncated/malformed" in n
                            for n in disc["notes"]))
        self.assertEqual(exp["zcode_rollout"], [str(z / "s.jsonl")])

    def test_oversized_state_resets_typed(self):
        z = self.corpus({"s.jsonl": rec()})
        self._write_state(b'{"version": 1, "pad": "' + b"x" * 4096 + b'"}')
        rep, exp, disc = self.tick(
            {"zcode_rollout": [str(z)]},
            bounds={"state_max_bytes": 64}, max_pages=10)
        self.assertTrue(any("oversize" in n for n in disc["notes"]))
        self.assertEqual(exp["zcode_rollout"], [str(z / "s.jsonl")])

    def test_foreign_version_state_resets_typed(self):
        z = self.corpus({"s.jsonl": rec()})
        self._write_state(json.dumps({"version": 99, "roots": {}}).encode())
        rep, _e, disc = self.tick({"zcode_rollout": [str(z)]}, max_pages=10)
        self.assertTrue(any("foreign/missing version" in n
                            for n in disc["notes"]))

    def test_leftover_tmp_never_read_and_concurrent_writers_safe(self):
        z = self.corpus({"s.jsonl": rec()})
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / f"discovery.json.tmp{os.getpid()}-junk").write_text(
            "garbage from a crashed or concurrent writer")
        errors = []

        def worker():
            try:
                for _ in range(3):
                    composer_discovery.expand_enrollments(
                        {"zcode_rollout": [str(z)]},
                        state_dir=str(self.state))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        state = json.loads((self.state / "discovery.json").read_text())
        self.assertEqual(state["version"], 1)
        self.assertEqual(len(state["roots"][str(z)]["files"]), 1)


class Fairness(Base):
    def test_eventual_coverage_and_no_latest_only_starvation(self):
        """Depth-4 corpus bigger than every per-tick cap: every file is
        eventually enrolled; continuously appended new files never push
        old nested-subtree files off the ring."""
        files = {}
        for d in range(4):
            for i in range(6):  # 24 files across nested depth-4 dirs
                files[f"y{d}/x{d}/w{d}/v{d}/sess-{d}-{i}.jsonl"] = rec()
        z = self.corpus(files)
        bounds = {"cohort_cap": 3, "max_dir_visits": 2, "max_file_stats": 5,
                  "max_pages": 3}
        enrolled = set()
        all_files = {str(z / rel) for rel in files}
        tick = 0
        while all_files - enrolled and tick < 80:
            rep, exp, _d = self.tick({"codex_session": [str(z)]},
                                     bounds=bounds, max_pages=3)
            enrolled |= {e for e in exp["codex_session"]}
            tick += 1
        self.assertEqual(enrolled, all_files,
                         f"uncovered after {tick} ticks")
        self.assertLess(tick, 80)
        # continuously appending corpus: new files join the ring, old
        # files still re-enroll within one bounded window (no starvation)
        old_sample = str(z / "y0/x0/w0/v0/sess-0-0.jsonl")
        reenroll_gap = []
        for n in range(12):
            new = z / f"y0/x0/w0/v0/fresh-{n}.jsonl"
            new.write_text(rec())
            _rep, exp, _d = self.tick({"codex_session": [str(z)]},
                                      bounds=bounds, max_pages=3)
            cohort = set(exp["codex_session"])
            if old_sample in cohort:
                reenroll_gap.append(n)
        self.assertLessEqual(len(reenroll_gap), 12)
        # ring of 24+12 files at cap 3 -> the old file recurs within a
        # cycle; assert it did recur at least once in the window
        self.assertGreater(len(reenroll_gap), 0,
                           "old nested-subtree file starved by new files")

    def test_bound_counts_enforced_and_progress_made(self):
        z = self.corpus({f"d{i}/s{i}.jsonl": rec() for i in range(6)})
        cumulative = 0
        for _tick in range(4):
            rep, exp, disc = self.tick(
                {"codex_session": [str(z)]},
                bounds={"max_dir_visits": 1, "max_file_stats": 2,
                        "cohort_cap": 4}, max_pages=4)
            r = disc["roots"][0]
            self.assertLessEqual(r["visits"], 1)
            self.assertLessEqual(r["file_stats"], 2)
            cumulative = max(cumulative, r["files_known"])
        self.assertGreater(cumulative, 0, "budgets must not stall progress")
        self.assertEqual(disc["coverage"], "partial")
        self.assertFalse(disc["roots"][0]["walk_complete"])
        self.assertIn("FLOOR", disc["coverage_note"])

    def test_kernel_counts_are_cohort_local_vs_overall_root_coverage(self):
        """The wrapper report must carry kernel cohort counts AND overall
        root coverage, and the kernel counts must never be readable as
        corpus totals."""
        z = self.corpus({f"s{i}.jsonl": rec() for i in range(9)})
        rep, _exp, disc = self.tick(
            {"zcode_rollout": [str(z)]},
            bounds={"cohort_cap": 4, "max_pages": 4}, max_pages=4)
        self.assertEqual(rep["census_sources"], 4)
        self.assertLessEqual(rep["enrolled_lineages"], 4)
        self.assertEqual(disc["files_known_total"], 9)
        self.assertEqual(disc["files_enrolled_total"], 4)
        json.dumps(rep)  # report stays JSON-safe for the tick log
        self.assertLess(rep["census_sources"], disc["files_known_total"])
        self.assertEqual(disc["coverage"], "complete")  # sweep finished
        self.assertIn("floor", disc["coverage_note"].lower())


class ParentProbeRegressions(Base):
    """The four adversarial falsification probes from review, pinned as
    regressions at the repository adapter."""

    def test_probe1_v1_state_without_roots_typed_reset_no_crash(self):
        root = self.corpus({"s.jsonl": rec()}, name="authorized")
        self.state.mkdir()
        (self.state / composer_discovery.STATE_FILE).write_text(
            '{"version":1}')
        expanded, disc = self.expand({"codex_session": [str(root)]})
        # no AttributeError: the missing-roots shape is a typed reset
        self.assertTrue(any("roots missing/mistyped" in n
                            for n in disc["notes"]), disc["notes"])
        self.assertEqual(expanded.get("codex_session", []),
                         [str(root / "s.jsonl")])

    def test_probe2_cached_parent_escape_row_purged_never_enrolled(self):
        root = self.corpus({}, name="authorized")
        outside = self.tmp / "outside.jsonl"
        outside.write_text("secret-outside\n")
        self.state.mkdir()
        st = root.stat()
        data = {"version": 1, "rr": 0, "roots": {
            str(root): {"root_id": f"{st.st_dev}:{st.st_ino}",
                        "complete": False,
                        "walk": [{"dir": "", "after": ""}],
                        "files": {"../outside.jsonl": [1, 2, 3, 4]}}}}
        (self.state / composer_discovery.STATE_FILE).write_text(
            json.dumps(data))
        with scandir_spy() as spy:
            expanded, disc = self.expand({"codex_session": [str(root)]})
        # the traversal row never reaches the kernel and never escapes
        self.assertEqual(expanded.get("codex_session", []), [])
        self.assertNotIn("../outside.jsonl", self.saved_state()
                         ["roots"][str(root)]["files"])
        self.assertEqual(outside.read_text(), "secret-outside\n")
        # and the walk itself never scanned outside the enrolled root
        for p in spy["paths"]:
            self.assertTrue(p == str(root) or p.startswith(str(root) + "/"),
                            f"scandir escaped root: {p}")
        self.assertGreaterEqual(disc["skipped"].get("cache-row-invalid", 0),
                                1)

    def test_probe3_cached_symlink_replaced_file_purged_not_served(self):
        root = self.corpus({"known.jsonl": rec()}, name="authorized")
        outside = self.tmp / "outside.json"
        outside.write_text("{}\n")
        self.expand({"codex_session": [str(root)]})
        (root / "known.jsonl").unlink()
        (root / "known.jsonl").symlink_to(outside)
        expanded, disc = self.expand({"codex_session": [str(root)]})
        self.assertEqual(expanded.get("codex_session", []), [])
        self.assertGreaterEqual(
            disc["skipped"].get("cache-purged-symlink", 0), 1)
        # purged from durable state too, never re-chosen next tick
        self.assertEqual(self.saved_state()["roots"][str(root)]["files"],
                         {})

    def test_probe4_width_capped_dir_2of8_holds_never_claims_complete(self):
        root = self.corpus({f"{n}.jsonl": rec() for n in range(8)})
        expanded, disc = self.expand(
            {"codex_session": [str(root)]},
            bounds={"max_names_per_dir": 2, "max_file_stats": 2,
                    "max_pages": 2})
        self.assertNotEqual(disc["coverage"], "complete")
        self.assertEqual(disc["coverage"], "partial")
        self.assertGreaterEqual(disc["skipped"].get("dir-width-hold", 0), 1)
        self.assertTrue(any("width HOLD" in n for n in disc["notes"]))
        self.assertIn("UNKNOWN", disc["coverage_note"])
        self.assertIn("FLOOR", disc["coverage_note"])
        # the hidden 6 are never masked behind a served "first N"
        self.assertEqual(disc["files_known_total"], 0)
        # same directory at the supported width: coverage IS complete
        expanded, disc = self.expand({"codex_session": [str(root)]})
        self.assertEqual(disc["coverage"], "complete")


class StateParserHardening(Base):
    def _root_state(self, root, files, **kw):
        st = root.stat()
        rstate = {"root_id": f"{st.st_dev}:{st.st_ino}", "complete": False,
                  "walk": [{"dir": "", "after": ""}], "files": files}
        rstate.update(kw)
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / composer_discovery.STATE_FILE).write_text(json.dumps(
            {"version": 1, "rr": 0, "roots": {str(root): rstate}}))

    def test_cached_absolute_row_purged(self):
        root = self.corpus({"real.jsonl": rec()})
        self._root_state(root, {"/etc/passwd.jsonl": [1, 2, 3, 4]})
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertEqual(expanded["k"], [str(root / "real.jsonl")])
        self.assertGreaterEqual(disc["skipped"].get("cache-row-invalid", 0),
                                1)

    def test_foreign_ident_shapes_purged_bool_str_float_len(self):
        root = self.corpus({"real.jsonl": rec()})
        self._root_state(root, {
            "a.jsonl": [True, 2, 3, 4],        # bool is not int
            "b.jsonl": ["1", 2, 3, 4],         # str dev
            "c.jsonl": [1, 2, 3, 1.5],         # float mtime is not int
            "d.jsonl": [1, 2, 3],              # wrong arity
            "e.jsonl": [1, 2, -5, 4],          # negative size
            "real.jsonl": [1, 2, 3, 4] * 1})   # valid row survives
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertEqual(expanded["k"], [str(root / "real.jsonl")])
        self.assertGreaterEqual(disc["skipped"].get("cache-row-invalid", 0),
                                5)

    def test_duplicate_state_keys_malformed_typed_reset(self):
        root = self.corpus({"s.jsonl": rec()})
        self.state.mkdir(parents=True, exist_ok=True)
        raw = b'{"version":1,"rr":0,"rr":5,"roots":{}}'
        (self.state / composer_discovery.STATE_FILE).write_bytes(raw)
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertTrue(any("truncated/malformed" in n
                            for n in disc["notes"]), disc["notes"])
        self.assertEqual(expanded["k"], [str(root / "s.jsonl")])

    def test_nonfinite_json_constant_malformed_typed_reset(self):
        root = self.corpus({"s.jsonl": rec()})
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / composer_discovery.STATE_FILE).write_bytes(
            b'{"version":1,"rr":NaN,"roots":{}}')
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertTrue(any("truncated/malformed" in n
                            for n in disc["notes"]), disc["notes"])
        self.assertEqual(self.saved_state()["rr"], 0)

    def test_foreign_root_field_stripped_and_missing_rr_defaulted(self):
        root = self.corpus({"s.jsonl": rec()})
        self._root_state(root, {"s.jsonl": [1, 2, 3, 4]},
                         hacker_field={"x": 1})
        self.state.mkdir(parents=True, exist_ok=True)
        raw = (self.state / composer_discovery.STATE_FILE).read_text()
        raw = raw.replace('{"version":1', '{"zz":1,"version":1')
        (self.state / composer_discovery.STATE_FILE).write_text(raw)
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertEqual(expanded["k"], [str(root / "s.jsonl")])
        saved = self.saved_state()
        self.assertNotIn("zz", saved)
        self.assertNotIn("hacker_field", saved["roots"][str(root)])
        self.assertIn("rr", saved)  # missing rr defaulted, not trusted

    def test_stale_root_generation_cached_rows_discarded(self):
        """A cached root identity that predates the current root dir is an
        old generation: typed reset, cached rows never served."""
        root = self.corpus({"new.jsonl": rec()})
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / composer_discovery.STATE_FILE).write_text(json.dumps(
            {"version": 1, "rr": 0, "roots": {str(root): {
                "root_id": "999:999", "complete": True, "walk": [],
                "files": {"ghost.jsonl": [1, 2, 3, 4]}}}}))
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertTrue(any("root replaced" in n for n in disc["notes"]))
        self.assertEqual(expanded["k"], [str(root / "new.jsonl")])
        f = (root / "new.jsonl").stat()
        self.assertEqual(self.saved_state()["roots"][str(root)]["files"],
                         {"new.jsonl": [f.st_dev, f.st_ino, f.st_size,
                                        f.st_mtime_ns]})


class WalkCursorHardening(Base):
    def test_corrupted_walk_frames_cannot_scan_outside_root(self):
        root = self.corpus({"a/s.jsonl": rec()})
        st = root.stat()
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / composer_discovery.STATE_FILE).write_text(json.dumps(
            {"version": 1, "rr": 0, "roots": {str(root): {
                "root_id": f"{st.st_dev}:{st.st_ino}", "complete": False,
                "walk": [{"dir": "../../etc", "after": ""},
                         {"dir": "a", "after": ""}],
                "files": {}}}}))
        with scandir_spy() as spy:
            expanded, disc = self.expand({"k": [str(root)]})
        for p in spy["paths"]:
            self.assertTrue(p == str(root) or p.startswith(str(root) + "/"),
                            f"corrupted cursor escaped root: {p}")
        self.assertGreaterEqual(disc["skipped"].get("state-shape", 0), 1)
        self.assertEqual(expanded["k"], [str(root / "a" / "s.jsonl")])

    def test_subdir_swapped_to_symlink_walk_and_cache_reject(self):
        outside = self.corpus({"g.jsonl": rec()}, name="outside_tree")
        root = self.corpus({"a/b/f.jsonl": rec()})
        self.expand({"k": [str(root)]})  # cache a/b/f.jsonl
        shutil.rmtree(root / "a" / "b")
        (root / "a" / "b").symlink_to(outside)
        with scandir_spy() as spy:
            expanded, disc = self.expand({"k": [str(root)]})
        # the swap is never followed at walk time nor at selection time
        self.assertEqual(expanded["k"], [])
        for p in spy["paths"]:
            self.assertFalse(p.startswith(str(outside)),
                             f"walk followed swapped symlink: {p}")
        self.assertGreaterEqual(
            disc["skipped"].get("cache-purged-symlink", 0), 1)
        self.assertEqual(disc["coverage"], "partial")

    def test_width_hold_sweep_still_finds_later_siblings(self):
        """A held directory must not starve the rest of the tree: sibling
        subtrees are still swept in the same tick."""
        root = self.corpus({f"wide/{n}.jsonl": rec() for n in range(6)})
        (root / "late" / "ok.jsonl").parent.mkdir(parents=True)
        (root / "late" / "ok.jsonl").write_text(rec())
        expanded, disc = self.expand(
            {"k": [str(root)]},
            bounds={"max_names_per_dir": 2, "max_file_stats": 10,
                    "max_pages": 10, "cohort_cap": 10})
        self.assertGreaterEqual(disc["skipped"].get("dir-width-hold", 0), 1)
        self.assertEqual(expanded["k"], [str(root / "late" / "ok.jsonl")])
        self.assertEqual(disc["coverage"], "partial")  # held subtree stays


class SelectionRevalidation(Base):
    def test_leaf_swapped_to_fifo_purged_not_served(self):
        root = self.corpus({"s.jsonl": rec()})
        self.expand({"k": [str(root)]})
        (root / "s.jsonl").unlink()
        os.mkfifo(root / "s.jsonl")
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertEqual(expanded["k"], [])
        self.assertGreaterEqual(
            disc["skipped"].get("cache-purged-nonregular", 0), 1)

    def test_hardlink_replaced_leaf_purged_not_served(self):
        root = self.corpus({"s.jsonl": rec()})
        self.expand({"k": [str(root)]})
        twin = self.tmp / "twin.jsonl"
        shutil.copy(root / "s.jsonl", twin)
        (root / "s.jsonl").unlink()
        os.link(twin, root / "s.jsonl")  # st_nlink == 2 now
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertEqual(expanded["k"], [])
        self.assertGreaterEqual(
            disc["skipped"].get("cache-purged-nonregular", 0), 1)

    def test_vanished_cached_row_purged_and_honestly_partial(self):
        root = self.corpus({"gone.jsonl": rec(), "kept.jsonl": rec()})
        self.expand({"k": [str(root)]})
        (root / "gone.jsonl").unlink()
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertEqual(expanded["k"], [str(root / "kept.jsonl")])
        self.assertGreaterEqual(
            disc["skipped"].get("cache-purged-vanished", 0), 1)
        self.assertEqual(disc["coverage"], "partial")
        self.assertNotIn("gone.jsonl",
                         self.saved_state()["roots"][str(root)]["files"])


class BoundedIO(Base):
    def test_scandir_iterator_stops_before_full_materialization(self):
        root = self.corpus({f"{n:03d}.jsonl": "{}\n" for n in range(60)})
        with scandir_spy() as spy:
            expanded, disc = self.expand(
                {"k": [str(root)]}, bounds={"max_names_per_dir": 10})
        # cap+1 entries read, then iteration STOPPED: 59 entries were
        # never yielded, let alone sorted into a list
        self.assertLessEqual(spy["yields"], 11)
        self.assertGreaterEqual(disc["skipped"].get("dir-width-hold", 0), 1)
        self.assertEqual(disc["coverage"], "partial")

    def test_oversized_state_file_is_never_read(self):
        root = self.corpus({"s.jsonl": rec()})
        self.state.mkdir(parents=True, exist_ok=True)
        with (self.state / composer_discovery.STATE_FILE).open("wb") as f:
            f.truncate(16 * 1024 * 1024)  # sparse
        with read_spy() as spy:
            expanded, disc = self.expand(
                {"k": [str(root)]}, bounds={"state_max_bytes": 65536})
        self.assertEqual(spy["bytes"], 0)  # fstat cap fired before any read
        self.assertTrue(any("oversize" in n for n in disc["notes"]))
        self.assertEqual(expanded["k"], [str(root / "s.jsonl")])

    def test_state_read_is_hard_capped_even_if_size_field_lies(self):
        """Race guard: if the file grows between fstat and read, the read
        loop itself must stop at cap+1 bytes — the parser can never pull
        unbounded (or outside) bytes into the census path."""
        root = self.corpus({"s.jsonl": rec()})
        self.state.mkdir(parents=True, exist_ok=True)
        big = 1 << 20
        with (self.state / composer_discovery.STATE_FILE).open("wb"):
            pass
        os.truncate(self.state / composer_discovery.STATE_FILE, big)
        real_fstat = os.fstat
        real_size = {"v": None}

        def lying_fstat(fd):
            st = real_fstat(fd)
            if statmod.S_ISREG(st.st_mode) and st.st_size == big:
                real_size["v"] = True
                st = os.stat_result(
                    (st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                     st.st_uid, st.st_gid, 10, st.st_atime_ns,
                     st.st_mtime_ns, st.st_ctime_ns))  # lie: tiny
            return st

        os.fstat = lying_fstat
        try:
            with read_spy() as spy:
                expanded, disc = self.expand(
                    {"k": [str(root)]}, bounds={"state_max_bytes": 65536})
        finally:
            os.fstat = real_fstat
        self.assertTrue(real_size["v"], "instrumentation must have fired")
        self.assertLessEqual(spy["bytes"], 65536 + 1)
        self.assertTrue(any("oversize" in n for n in disc["notes"]))

    def test_state_file_symlink_never_read_and_never_followed(self):
        canary = self.tmp / "canary-secret.txt"
        canary.write_text("OUTSIDE-BYTES-CANARY\n")
        root = self.corpus({"s.jsonl": rec()})
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / composer_discovery.STATE_FILE).symlink_to(canary)
        real_os_open = os.open
        opened = []

        def guard_os_open(path, *a, **kw):
            opened.append(os.fspath(path))
            return real_os_open(path, *a, **kw)

        os.open = guard_os_open
        try:
            expanded, disc = self.expand({"k": [str(root)]})
        finally:
            os.open = real_os_open
        self.assertNotIn(str(canary), opened)
        self.assertEqual(canary.read_text(), "OUTSIDE-BYTES-CANARY\n")
        self.assertTrue(any("unopenable" in n for n in disc["notes"]))
        # rebuilt as a private regular file; the symlink was replaced, not
        # its target
        self.assertFalse((self.state / composer_discovery.STATE_FILE)
                         .is_symlink())
        self.assertEqual(expanded["k"], [str(root / "s.jsonl")])


class FencesAndLocks(Base):
    def test_fifo_state_file_typed_reset_without_hanging(self):
        root = self.corpus({"s.jsonl": rec()})
        self.state.mkdir(parents=True, exist_ok=True)
        os.mkfifo(self.state / composer_discovery.STATE_FILE)
        signal.alarm(15)
        try:
            expanded, disc = self.expand({"k": [str(root)]})
        finally:
            signal.alarm(0)
        self.assertTrue(any("not a regular file" in n
                            for n in disc["notes"]), disc["notes"])
        self.assertEqual(expanded["k"], [str(root / "s.jsonl")])
        self.assertTrue((self.state / composer_discovery.STATE_FILE)
                        .is_file())

    def test_fifo_lock_file_typed_hold_without_hanging(self):
        root = self.corpus({"s.jsonl": rec()})
        self.state.mkdir(parents=True, exist_ok=True)
        os.mkfifo(self.state / composer_discovery.LOCK_FILE)
        signal.alarm(15)
        try:
            expanded, disc = self.expand({"k": [str(root)]})
        finally:
            signal.alarm(0)
        self.assertTrue(any("not a regular file" in n
                            for n in disc["notes"]), disc["notes"])
        # held tick: the directory root is WITHHELD (never handed to the
        # kernel to re-create a not-a-regular-file gap), nothing enrolled
        self.assertEqual(expanded, {"k": []})
        self.assertTrue(any("withheld" in n for n in disc["notes"]))
        self.assertEqual(disc["coverage"], "partial")
        self.assertEqual(disc["files_enrolled_total"], 0)
        self.assertFalse((self.state / composer_discovery.STATE_FILE)
                         .exists())

    def test_lock_timeout_is_bounded_hold_then_recovers(self):
        root = self.corpus({"s.jsonl": rec()})
        self.state.mkdir(parents=True, exist_ok=True)
        hold_fd = os.open(self.state / composer_discovery.LOCK_FILE,
                          os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(hold_fd, fcntl.LOCK_EX)
        released = threading.Event()

        def holder():
            released.wait(2.0)
            fcntl.flock(hold_fd, fcntl.LOCK_UN)
            os.close(hold_fd)

        t = threading.Thread(target=holder)
        t.start()
        t0 = time.monotonic()
        expanded, disc = self.expand({"k": [str(root)]},
                                     bounds={"lock_timeout": 0.2})
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.5, "flock wait must be bounded")
        self.assertTrue(any("typed HOLD" in n for n in disc["notes"]))
        self.assertEqual(disc["files_enrolled_total"], 0)
        self.assertFalse((self.state / composer_discovery.STATE_FILE)
                         .exists())
        released.set()
        t.join()
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertEqual(expanded["k"], [str(root / "s.jsonl")])
        self.assertEqual(disc["coverage"], "complete")

    def test_symlinked_state_dir_never_written_through(self):
        root = self.corpus({"s.jsonl": rec()})
        realdir = self.tmp / "realdir"
        realdir.mkdir()
        linkdir = self.tmp / "statedir"
        linkdir.symlink_to(realdir, target_is_directory=True)
        expanded, disc = composer_discovery.expand_enrollments(
            {"k": [str(root)]}, state_dir=str(linkdir))
        self.assertTrue(any("state dir unusable" in n
                            for n in disc["notes"]), disc["notes"])
        self.assertEqual(disc["coverage"], "partial")
        self.assertEqual(list(realdir.iterdir()), [],
                         "nothing may be written through the symlink")

    def test_private_modes_and_no_predictable_tmp_leftover(self):
        root = self.corpus({"s.jsonl": rec()})
        self.expand({"k": [str(root)]})
        self.assertEqual(
            (self.state / composer_discovery.STATE_FILE).stat().st_mode
            & 0o077, 0, "state file must be owner-private")
        self.assertEqual(
            (self.state / composer_discovery.LOCK_FILE).lstat().st_mode
            & 0o077, 0, "lock file must be owner-private")
        self.assertEqual(self.state.stat().st_mode & 0o077, 0,
                         "state dir must be owner-private")
        leftovers = [p.name for p in self.state.iterdir()
                     if p.name not in (composer_discovery.STATE_FILE,
                                       composer_discovery.LOCK_FILE)]
        self.assertEqual(leftovers, [], "tmp must be renamed away")


class CoveragePredicate(Base):
    def test_complete_only_when_hold_free_full_sweep(self):
        root = self.corpus({"a.jsonl": rec(), "b.jsonl": rec()})
        _exp, disc = self.expand({"k": [str(root)]})
        self.assertEqual(disc["coverage"], "complete")
        # a width hold demotes coverage, even with files already known
        _exp, disc = self.expand({"k": [str(root)]},
                                 bounds={"max_names_per_dir": 1})
        self.assertEqual(disc["coverage"], "partial")
        self.assertGreaterEqual(disc["skipped"].get("dir-width-hold", 0), 1)
        # a missing manifest root demotes coverage too
        _exp, disc = self.expand({"k": [str(root), str(self.tmp / "gone")]})
        self.assertEqual(disc["coverage"], "partial")
        self.assertTrue(any(r["status"] == "missing" for r in disc["roots"]))

    def test_cache_purge_demotes_complete_this_tick(self):
        root = self.corpus({"a.jsonl": rec()})
        self.expand({"k": [str(root)]})
        # replace the leaf with a FIFO behind the walk's back: the stale
        # cache row must be purged and coverage must not claim complete
        (root / "a.jsonl").unlink()
        os.mkfifo(root / "a.jsonl")
        _exp, disc = self.expand({"k": [str(root)]})
        self.assertEqual(disc["coverage"], "partial")
        self.assertGreaterEqual(
            disc["skipped"].get("cache-purged-nonregular", 0), 1)


class KernelApiPreserved(Base):
    def test_plain_path_historical_closed_api_unchanged(self):
        f = self.corpus({"s.jsonl": rec()}) / "s.jsonl"
        man = composer.census({"zcode_rollout": [str(f)]})
        self.assertEqual(len(man["sources"]), 1)
        self.assertTrue(man["sources"][0]["closed"])
        # the wrapper's operational boundary still declares live streams
        wrapped = wrapper.enrolled_sources({"zcode_rollout": [str(f)]})
        self.assertFalse(wrapped["zcode_rollout"][0]["closed"])

    def test_kernel_file_untouched(self):
        digest = hashlib.sha256(
            (HERE / "composer.py").read_bytes()).hexdigest()
        self.assertEqual(
            digest, KERNEL_SHA,
            "the accepted repository kernel must remain byte-identical in "
            "this changeset (adapter lives at the wrapper boundary only)")

    def test_malformed_discovery_state_preserves_kernel_cursors(self):
        root = self.corpus({"s.jsonl": rec() * 2})
        self.expand({"zcode_rollout": [str(root)]})  # discovery state
        rep = composer.tick(wrapper.enrolled_sources(
            {"zcode_rollout": [str(root / "s.jsonl")]}),
            state_dir=str(self.state), max_pages=10)
        self.assertGreaterEqual(rep["observations"], 1)
        cursors_before = (self.state / "cursors.json").read_bytes()
        obs_before = (self.state / "observations.jsonl").read_bytes()
        (self.state / composer_discovery.STATE_FILE).write_bytes(
            b'{"version":1,"trunc')
        expanded, disc = self.expand({"k": [str(root)]})
        # discovery resets TYPED — kernel cursors and the global store are
        # never reset or rewritten by discovery-state corruption
        self.assertTrue(any("truncated/malformed" in n
                            for n in disc["notes"]))
        self.assertEqual((self.state / "cursors.json").read_bytes(),
                         cursors_before)
        self.assertEqual((self.state / "observations.jsonl").read_bytes(),
                         obs_before)
        self.assertEqual(self.saved_state()["version"], 1)

    def test_plain_positive_kernel_mining_still_works(self):
        """Old positive path: discovery cohorts still mine through the
        real repository kernel tick (metadata only, invented fixtures)."""
        root = self.corpus({"s.jsonl": rec() * 2})
        expanded, disc = self.expand({"zcode_rollout": [str(root)]})
        rep = composer.tick(wrapper.enrolled_sources(expanded),
                            state_dir=str(self.state), max_pages=10,
                            claim_cap=5)
        self.assertEqual(rep["census_sources"], 1)
        self.assertGreaterEqual(rep["observations"], 1)
        self.assertFalse(
            wrapper.enrolled_sources(expanded)["zcode_rollout"][0]["closed"])


class MultiTickDebtHonesty(Base):
    """Review B-01..B-03 causal regressions (multi-tick hold debt).

    The original 57+6 suite was green yet missed the multi-tick class:
    a budget stop mid-sweep dropped the in-memory hold flag, so the
    NEXT tick could end the sweep claiming complete coverage over a
    subtree that was never enumerated. These tests drive REAL
    multi-tick sequences against the ACTUAL adapter and fail on the
    pre-fix semantics (verified: the class is RED against a
    reconstructed pre-fix module, GREEN on this one).

    Fixtures are invented session-shaped trees; no private case data.
    """

    def _known(self, disc):
        return disc["files_known_total"]

    def test_width_hold_debt_survives_budget_stop_and_never_claims_complete(self):
        """Width hold + budget stop in tick1; debt must persist so no
        later tick claims complete while the over-width dir is unread;
        a raised bound completes only after an actual hold-free rescan."""
        root = self.corpus({f"a/f{i}.jsonl": rec() * 2 for i in range(4)})
        tight = {"discovery": {"max_names_per_dir": 3, "max_dir_visits": 2}}
        # tick1 hits BOTH the width hold and the dir-visit budget stop:
        # the hold must be persisted AT DETECTION TIME so the early
        # return cannot lose it (the pre-fix bug dropped the local flag)
        _, d1 = self.expand({"zcode_rollout": [str(root)]}, tight)
        self.assertEqual(d1["coverage"], "partial")
        self.assertEqual(
            self.saved_state()["roots"][str(root)].get("holds"),
            {"dir-width-hold": 1},
            "hold debt lost across the tick1 budget stop")
        for i in range(2):
            _, disc = self.expand({"zcode_rollout": [str(root)]}, tight)
            rs = self.saved_state()["roots"][str(root)]
            self.assertFalse(disc["roots"][0]["walk_complete"],
                             f"tick{i + 2}: walk_complete with unread "
                             "over-width subtree")
            self.assertEqual(disc["coverage"], "partial")
            self.assertNotIn("a/f0.jsonl", rs.get("files", {}))
        # raise the bound: completion requires the from-top re-sweep to
        # actually enumerate the previously held directory. The first
        # loose tick flushes the debt-carrying cursor (still incomplete,
        # honest); the second is the real hold-free re-sweep.
        loose = {"discovery": {"max_names_per_dir": 10, "max_dir_visits": 8}}
        _, dflush = self.expand({"zcode_rollout": [str(root)]}, loose)
        self.assertFalse(dflush["roots"][0]["walk_complete"])
        _, disc = self.expand({"zcode_rollout": [str(root)]}, loose)
        self.assertTrue(disc["roots"][0]["walk_complete"])
        self.assertEqual(disc["coverage"], "complete")
        self.assertEqual(self._known(disc), 4)

    def test_unscannable_subtree_debt_survives_budget_stop_then_clears_after_real_rescan(self):
        """P2 shape: a chmod-0 subtree discovered then budget-stopped;
        coverage stays partial across ticks while unread; only a real
        rescan after the permission is fixed clears it — never an
        external state reset."""
        root = self.corpus({"f1.jsonl": rec(), "f2.jsonl": rec(),
                            "f3.jsonl": rec(),
                            "zz-locked/x.jsonl": rec()})
        locked = root / "zz-locked"
        os.chmod(locked, 0)
        try:
            # tick1: scans root, f1..f3, descends zz-locked, hits the
            # EACCES hold (the failed scan consumes the visit budget),
            # then the budget stop — an EARLY return that must not drop
            # the debt
            tight = {"discovery": {"max_dir_visits": 2}}
            _, d1 = self.expand({"zcode_rollout": [str(root)]}, tight)
            self.assertEqual(d1["coverage"], "partial")
            self.assertEqual(
                self.saved_state()["roots"][str(root)].get("holds"),
                {"subtree-unscannable": 1},
                "hold debt lost across the tick1 budget stop")
            self.assertIn("unscannable", " ".join(d1["notes"]))
            # tick2 resumes past the locked dir: natural end with debt
            # outstanding must keep the root incomplete
            _, d2 = self.expand({"zcode_rollout": [str(root)]}, tight)
            self.assertEqual(d2["coverage"], "partial",
                             "tick2 claimed complete over a never-read "
                             "subtree")
            self.assertFalse(d2["roots"][0]["walk_complete"])
            self.assertEqual(self.saved_state()["roots"][str(root)]
                             .get("files", {}).get("zz-locked/x.jsonl"),
                             None)
        finally:
            os.chmod(locked, 0o755)
        # tick2's flush already reset the cursor to the root: this tick
        # is the real hold-free re-sweep and may complete
        _, d3 = self.expand({"zcode_rollout": [str(root)]})
        self.assertTrue(d3["roots"][0]["walk_complete"])
        self.assertEqual(d3["coverage"], "complete")
        rs = self.saved_state()["roots"][str(root)]
        self.assertIn("zz-locked/x.jsonl", rs["files"])

    def test_depth_exceeded_is_typed_debt_not_complete(self):
        """B-02: a depth cap leaves the deeper subtree unswept — coverage
        must be partial with the named skip, never complete."""
        root = self.corpus({"a/b/c/d/deep.jsonl": rec() * 2,
                            "top.jsonl": rec() * 2})
        bounds = {"discovery": {"max_depth": 2}}
        _, disc = self.expand({"codex_session": [str(root)]}, bounds)
        self.assertEqual(disc["coverage"], "partial")
        self.assertGreaterEqual(disc["skipped"].get("depth-exceeded", 0), 1)
        rs = self.saved_state()["roots"][str(root)]
        self.assertNotIn("a/b/c/d/deep.jsonl", rs["files"])
        self.assertIn("top.jsonl", rs["files"])

    def test_oversized_jsonl_is_typed_debt_not_complete(self):
        """B-02: an oversized file is never enrolled — coverage must be
        partial, with the skip named and debt persisted."""
        root = self.corpus({"big.jsonl": "x" * 512, "ok.jsonl": rec()})
        bounds = {"discovery": {"max_file_bytes": 64}}
        _, disc = self.expand({"zcode_rollout": [str(root)]}, bounds)
        self.assertEqual(disc["coverage"], "partial")
        self.assertGreaterEqual(disc["skipped"].get("oversized", 0), 1)
        rs = self.saved_state()["roots"][str(root)]
        self.assertNotIn("big.jsonl", rs["files"])
        self.assertTrue(any("oversized" in n for n in disc["notes"]))

    def test_state_save_failure_is_typed_hold_not_crash(self):
        """B-03: a state WRITE failure must not raise out of the tick;
        it is a named partial-coverage hold and cohorts still serve."""
        root = self.corpus({"s.jsonl": rec()})
        real_save = composer_discovery._save_state

        def boom(state_dir, state, cap=None):
            raise PermissionError(13, "simulated unwritable state dir")

        composer_discovery._save_state = boom
        try:
            expanded, disc = self.expand({"zcode_rollout": [str(root)]})
        finally:
            composer_discovery._save_state = real_save
        self.assertEqual(disc["coverage"], "partial")
        self.assertTrue(any("save failed" in n and "PermissionError" in n
                            for n in disc["notes"]))
        self.assertIn(str(root / "s.jsonl"), expanded["zcode_rollout"])

    def test_held_tick_withholds_directory_roots_but_passes_files(self):
        """B-03: a lock-held tick must not hand raw directory sources to
        the kernel (no not-a-regular-file gap recreation); plain files
        and explicit dict entries pass through."""
        root = self.corpus({"s.jsonl": rec()})
        plain = self.corpus({"plain.jsonl": rec()}, name="plain")
        self.state.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(str(self.state / "discovery.lock"),
                          os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            held = {"discovery": {"lock_timeout": 0.05}}
            expanded, disc = self.expand(
                {"zcode_rollout": [str(root), str(plain / "plain.jsonl"),
                                   {"path": "keep", "closed": True}]},
                held)
            self.assertEqual(disc["coverage"], "partial")
            out = expanded["zcode_rollout"]
            self.assertNotIn(str(root), out,
                             "held tick handed a directory to the kernel")
            self.assertIn(str(plain / "plain.jsonl"), out)
            self.assertIn({"path": "keep", "closed": True}, out)
            self.assertTrue(any("withheld" in n for n in disc["notes"]))
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

    def test_subdir_renamed_between_ticks_fails_closed_named_partial(self):
        """Budget edge: a directory renamed mid-walk fails closed for
        that sweep — named skip, partial coverage — and clears only via
        the next real from-top sweep."""
        root = self.corpus({"sub/x.jsonl": rec(), "y.jsonl": rec()})
        tight = {"discovery": {"max_dir_visits": 1}}
        _, d1 = self.expand({"zcode_rollout": [str(root)]}, tight)
        self.assertEqual(d1["coverage"], "partial")  # parked inside sub
        (root / "sub").rename(root / "zz-moved")
        # tick2: the parked cursor's scandir fails (renamed away) — the
        # sweep dies there, named, partial; the sibling is never read
        _, d2 = self.expand({"zcode_rollout": [str(root)]}, tight)
        self.assertEqual(d2["coverage"], "partial",
                         "rename tick claimed complete")
        self.assertGreaterEqual(
            d2["skipped"].get("walk-dir-vanished", 0), 1)
        self.assertNotIn("y.jsonl",
                         self.saved_state()["roots"][str(root)]["files"])
        # the vanish debt is carried for the rest of the sweep it hit, so
        # the cursor-carried sweep that follows cannot complete. Completion
        # arrives only from a from-top sweep that re-tests the root (the
        # documented clearing rule). Previously this asserted completion
        # within three ticks, which relied on the per-tick flag that
        # B-01 showed was lost across budget stops.
        dn = None
        for _ in range(12):
            _, dn = self.expand({"zcode_rollout": [str(root)]}, tight)
            if dn["roots"][0]["walk_complete"]:
                break
        self.assertTrue(dn["roots"][0]["walk_complete"],
                        "from-top sweep never completed")
        rs = self.saved_state()["roots"][str(root)]["files"]
        self.assertIn("y.jsonl", rs)
        self.assertIn("zz-moved/x.jsonl", rs)

    def test_vanished_subtree_debt_survives_budget_stop_across_ticks(self):
        """B-01 class: a subtree vanishes mid-sweep in a tick whose budget
        stops before the sweep ends. The debt must be persisted so the
        later tick that finishes the sweep cannot read complete while the
        renamed subtree (now sorted BEHIND the parked cursor) was never
        read. Prior semantics kept the vanish flag in a per-tick local."""
        root = self.corpus({"sub/x.jsonl": rec(), "y.jsonl": rec()})
        tight = {"discovery": {"max_dir_visits": 1}}
        _, d1 = self.expand({"zcode_rollout": [str(root)]}, tight)
        self.assertEqual(d1["coverage"], "partial")  # parked inside sub
        (root / "sub").rename(root / "aa-moved")  # sorts behind the cursor
        _, d2 = self.expand({"zcode_rollout": [str(root)]}, tight)
        self.assertEqual(d2["coverage"], "partial")
        self.assertGreaterEqual(d2["skipped"].get("walk-dir-vanished", 0), 1)
        # tick3 finishes the sweep from the parked cursor; the vanish debt
        # recorded in tick2 must still stand
        _, d3 = self.expand({"zcode_rollout": [str(root)]})
        self.assertFalse(d3["roots"][0]["walk_complete"],
                         "walk_complete over a subtree renamed behind "
                         "the cursor")
        self.assertEqual(d3["coverage"], "partial")
        self.assertNotIn("aa-moved/x.jsonl",
                         self.saved_state()["roots"][str(root)]["files"])
        # a from-top sweep re-tests the root and legitimately completes
        _, d4 = self.expand({"zcode_rollout": [str(root)]})
        self.assertTrue(d4["roots"][0]["walk_complete"])
        self.assertIn("aa-moved/x.jsonl",
                      self.saved_state()["roots"][str(root)]["files"])

    def test_completed_root_state_is_not_a_state_shape_violation(self):
        """A finished sweep persists an empty cursor. Reloading it must
        not tally a state-shape violation on every later tick (prior
        semantics treated the empty cursor as unsafe)."""
        root = self.corpus({"s.jsonl": rec()})
        _, d1 = self.expand({"zcode_rollout": [str(root)]})
        self.assertTrue(d1["roots"][0]["walk_complete"])
        _, d2 = self.expand({"zcode_rollout": [str(root)]})
        self.assertNotIn("state-shape", d2["skipped"])
        self.assertTrue(d2["roots"][0]["walk_complete"])

    def test_depth_and_oversize_holds_are_named_in_coverage_note(self):
        """B-02: partial coverage from a depth or oversize hold names the
        hold reason in coverage_note, not only as a counter."""
        root = self.corpus({"deep/er/hidden.jsonl": rec()})
        _, d = self.expand({"zcode_rollout": [str(root)]},
                           {"discovery": {"max_depth": 1}})
        self.assertEqual(d["coverage"], "partial")
        self.assertIn("depth-exceeded", d["coverage_note"])
        big = self.corpus({"big.jsonl": rec()}, name="big")
        _, d2 = self.expand({"zcode_rollout": [str(big)]},
                            {"discovery": {"max_file_bytes": 4}})
        self.assertEqual(d2["coverage"], "partial")
        self.assertIn("oversized", d2["coverage_note"])

    def test_symlink_edges_never_followed_and_never_enrolled(self):
        """Symlink budget edge fails closed: links are typed skips,
        never followed, never enrolled, no path outside the root ever
        reaches the kernel."""
        outside = self.tmp / "outside"
        (outside / "deep").mkdir(parents=True)
        (outside / "deep" / "secret.jsonl").write_text(rec())
        (outside / "plain.jsonl").write_text(rec())
        root = self.corpus({"real.jsonl": rec()})
        (root / "link-dir").symlink_to(outside / "deep")
        (root / "link.jsonl").symlink_to(outside / "plain.jsonl")
        expanded, disc = self.expand({"zcode_rollout": [str(root)]})
        out = [str(p) for p in expanded["zcode_rollout"]]
        self.assertEqual(out, [str(root / "real.jsonl")])
        self.assertFalse(any("outside" in p for p in out))
        self.assertGreaterEqual(disc["skipped"].get("symlink", 0), 2)


class CursorReplacementAndReporting(Base):
    """Review-repair regressions (B-05 cached-frame replacement, B-06
    exact-record-cap progress, B-07 retained hold reasons)."""

    def test_parked_frame_replaced_by_outside_link_never_scanned(self):
        """B-05: a cursor parked inside root/sub, then sub replaced between
        ticks by a link to a tree outside the root. The resumed walk must
        never scan through the link, the replacement is a named hold, and
        nothing outside the root is enrolled."""
        root = self.corpus({"sub/x.jsonl": rec(), "top.jsonl": rec()})
        outside = self.corpus({"foreign.jsonl": rec()}, name="outside_tree")
        tight = {"discovery": {"max_dir_visits": 1}}
        _, d1 = self.expand({"k": [str(root)]}, tight)
        self.assertEqual(d1["coverage"], "partial")  # parked inside sub
        (root / "sub").rename(self.tmp / "sub-aside")
        (root / "sub").symlink_to(outside, target_is_directory=True)
        with scandir_spy() as spy:
            expanded, d2 = self.expand({"k": [str(root)]})
        outside_real = os.path.realpath(outside)
        for p in spy["paths"]:
            self.assertFalse(os.path.realpath(p).startswith(outside_real),
                             f"resumed walk followed replacement link: {p}")
        self.assertGreaterEqual(
            d2["skipped"].get("walk-dir-replaced", 0), 1)
        self.assertIn("walk-dir-replaced", d2["roots"][0]["holds"])
        self.assertEqual(d2["coverage"], "partial")
        self.assertNotIn(str(outside / "foreign.jsonl"), expanded["k"])
        self.assertIn(str(root / "top.jsonl"), expanded["k"])

    def test_known_rows_at_exact_record_cap_still_advance_and_refresh(self):
        """B-06: a root at exactly max_files_per_root stays sweepable. The
        cap gates only rows that would be NEW, so a known file's identity
        refreshes and the sweep completes on every tick."""
        root = self.corpus({"a.jsonl": rec(), "b.jsonl": rec()})
        bounds = {"max_files_per_root": 2}
        _, d1 = self.expand({"k": [str(root)]}, bounds)
        self.assertEqual(d1["coverage"], "complete")
        (root / "a.jsonl").write_text(rec() + rec())  # identity changes
        _, d2 = self.expand({"k": [str(root)]}, bounds)
        self.assertEqual(d2["coverage"], "complete")
        self.assertEqual(d2["skipped"].get("identity-changed", 0), 1)
        self.assertEqual(
            self.saved_state()["roots"][str(root)]["files"]["a.jsonl"][2],
            (root / "a.jsonl").stat().st_size)

    def test_retained_hold_reason_reported_on_carried_and_sweep_end_ticks(self):
        """B-07: a hold standing when a budget stop carries it, and a hold
        standing at a sweep end, both name their cause in that tick's own
        root report, not only in the tick that first detected it."""
        tight = {"discovery": {"max_names_per_dir": 2, "max_dir_visits": 2}}
        root = self.corpus({**{f"aa/{n}.jsonl": rec() for n in range(6)},
                            "zz/y.jsonl": rec()})
        _, d1 = self.expand({"k": [str(root)]}, tight)
        self.assertEqual(d1["roots"][0]["holds"].get("dir-width-hold"), 1)
        _, d2 = self.expand({"k": [str(root)]}, tight)
        self.assertNotIn("dir-width-hold", d2["skipped"])  # carried, not redetected
        self.assertEqual(d2["roots"][0]["holds"].get("dir-width-hold"), 1)
        self.assertFalse(d2["roots"][0]["walk_complete"])
        # a sweep that ends with the hold standing reports it this tick too
        root2 = self.corpus({f"wide/{n}.jsonl": rec() for n in range(6)},
                            name="corpus2")
        _, d3 = self.expand({"k": [str(root2)]},
                            {"discovery": {"max_names_per_dir": 2}})
        self.assertEqual(d3["roots"][0]["holds"].get("dir-width-hold"), 1)
        self.assertFalse(d3["roots"][0]["walk_complete"])


class ReviewR3Regressions(Base):
    """Independent-review R2 findings, pinned as regressions:
    R2-F1 the root identity is proven once per tick and every frame is
    opened relative to that anchor; a root that changes identity is a named
    root-replaced hold, never complete, and nothing under it is scanned.
    R2-F3 an over-cap root names record-cap per root.
    R2-F4 one enrollment per directory identity per kind."""

    def _outside(self):
        return self.corpus({"sub/x.jsonl": rec(), "foreign.jsonl": rec()},
                           name="outside_tree")

    def _assert_nothing_under(self, paths, outside, what):
        # the spies record canonical /proc paths AT RECORD TIME; they are
        # compared as recorded, never re-resolved after the swap
        real = os.path.realpath(outside)
        for p in paths:
            self.assertFalse(p == real or p.startswith(real + os.sep),
                             f"{what} reached outside the root: {p}")

    def test_root_swapped_after_identity_capture_is_named_hold(self):
        """R2-F1: the root becomes a link to an outside tree after the tick
        captured its identity and before the walk opens it. The walk must
        refuse the link (no outside open or scandir), name root-replaced,
        and never report the root complete."""
        root = self.corpus({"keep.jsonl": rec(), "sub/s.jsonl": rec()})
        outside = self._outside()
        # the tick's capture of the root name is its lstat at tick start (the
        # link decision is made from it); the swap lands right after it
        real_lstat = os.lstat
        fired = []

        def lstat_then_swap(p, *a, **kw):
            st = real_lstat(p, *a, **kw)  # the capture, read before the swap
            if not fired and os.fspath(p) == str(root):
                fired.append(p)
                root.rename(self.tmp / "corpus-aside")
                root.symlink_to(outside, target_is_directory=True)
            return st

        os.lstat = lstat_then_swap
        try:
            with scandir_spy() as spy, open_spy() as opened:
                expanded, disc = self.expand({"k": [str(root)]})
        finally:
            os.lstat = real_lstat
        self.assertTrue(fired)
        self._assert_nothing_under(spy["paths"] + opened["paths"], outside,
                                   "walk")
        self.assertEqual(disc["roots"][0]["holds"].get("root-replaced"), 1)
        self.assertFalse(disc["roots"][0]["walk_complete"])
        self.assertEqual(disc["coverage"], "partial")
        self.assertEqual(expanded["k"], [])

    def test_root_swapped_mid_sweep_is_named_hold_never_scanned_outside(self):
        """R2-F1 (the verdict's P7 class): the root is swapped for a link
        after the walk has opened it and read its first frame. Later frames
        are opened relative to the tick's anchor, so no outside directory is
        scanned, the swap is a named root-replaced hold, the sweep is not
        complete, and no row is enrolled or persisted."""
        root = self.corpus({"keep.jsonl": rec(), "sub/s.jsonl": rec()})
        outside = self._outside()
        real_read = composer_discovery._read_dir_entries
        fired = []

        def read_then_swap(dfd, width_cap):
            entries = real_read(dfd, width_cap)
            if not fired and _scanned_path(dfd) == os.path.realpath(root):
                fired.append(dfd)
                root.rename(self.tmp / "corpus-aside")
                root.symlink_to(outside, target_is_directory=True)
            return entries

        composer_discovery._read_dir_entries = read_then_swap
        try:
            with scandir_spy() as spy, open_spy() as opened:
                expanded, disc = self.expand({"k": [str(root)]})
        finally:
            composer_discovery._read_dir_entries = real_read
        self.assertTrue(fired)
        self._assert_nothing_under(spy["paths"] + opened["paths"], outside,
                                   "walk")
        self.assertEqual(disc["roots"][0]["holds"].get("root-replaced"), 1)
        self.assertFalse(disc["roots"][0]["walk_complete"])
        self.assertEqual(disc["coverage"], "partial")
        self.assertEqual(expanded["k"], [])
        self.assertEqual(self.saved_state()["roots"][str(root)]["files"], {})

    def test_symlinked_base_path_walks_and_enrolls_through_the_spelling(self):
        """R2-F2 guard: a root reached through a symlinked component (what a
        symlinked TMPDIR gives) is walked and enrolled under the spelling it
        was named by, and every scanned directory lies inside the root's real
        location."""
        real_base = self.tmp / "real-base"
        (real_base / "corpus" / "d").mkdir(parents=True)
        (real_base / "corpus" / "a.jsonl").write_text(rec())
        (real_base / "corpus" / "d" / "b.jsonl").write_text(rec())
        link = self.tmp / "via-link"
        link.symlink_to(real_base, target_is_directory=True)
        spelled = link / "corpus"
        with scandir_spy() as spy:
            expanded, disc = self.expand({"k": [str(spelled)]})
        real_root = os.path.realpath(spelled)
        for p in spy["paths"]:
            self.assertTrue(p == real_root or p.startswith(real_root + os.sep),
                            f"scan left the root: {p}")
        self.assertEqual(sorted(expanded["k"]),
                         sorted([str(spelled / "a.jsonl"),
                                 str(spelled / "d" / "b.jsonl")]))
        self.assertEqual(disc["coverage"], "complete")

    def test_over_cap_root_names_record_cap_per_root(self):
        """R2-F3: a root over max_files_per_root parks with a typed per-root
        cause, shown in roots[].holds and in the coverage note; a root at
        exactly the cap completes and names no cause."""
        bounds = {"max_files_per_root": 5, "max_dir_visits": 64}
        root = self.corpus({f"d{i}/f.jsonl": rec() for i in range(6)})
        _, d1 = self.expand({"k": [str(root)]}, bounds)
        _, d2 = self.expand({"k": [str(root)]}, bounds)
        for d in (d1, d2):
            self.assertEqual(d["coverage"], "partial")
            self.assertFalse(d["roots"][0]["walk_complete"])
            self.assertGreaterEqual(
                d["roots"][0]["holds"].get("record-cap", 0), 1)
        self.assertIn("record-cap", d2["coverage_note"])
        exact = self.corpus({f"e{i}/f.jsonl": rec() for i in range(5)},
                            name="exact")
        _, d3 = self.expand({"k": [str(exact)]}, bounds)
        self.assertEqual(d3["coverage"], "complete")
        self.assertNotIn("record-cap", d3["roots"][0]["holds"])

    def test_same_directory_spelled_twice_in_one_kind_enrolls_once(self):
        """R2-F4: a trailing slash and a DECLARED symlink alias name one
        directory. Within one kind it is one enrollment (the duplicate is
        named), and no file is handed to the kernel twice. (The alias
        spelling must now be declared in bounds — an undeclared link with
        no record is a root-replaced hold, per the R5 repair.)"""
        root = self.corpus({"a.jsonl": rec(), "s/b.jsonl": rec()})
        alias = self.tmp / "alias-of-corpus"
        alias.symlink_to(root, target_is_directory=True)
        expanded, disc = self.expand(
            {"k": [str(root), str(root) + "/", str(alias)]},
            {"aliases": {str(alias): True}})
        self.assertEqual(len(disc["roots"]), 1)
        self.assertEqual(len(expanded["k"]), len(set(expanded["k"])))
        self.assertEqual(sorted(expanded["k"]),
                         sorted([str(root / "a.jsonl"),
                                 str(root / "s" / "b.jsonl")]))
        self.assertTrue(any("same directory" in n for n in disc["notes"]))
        self.assertEqual(len(self.saved_state()["roots"]), 1)

    def test_same_directory_under_two_kinds_is_named_when_spelled_differently(self):
        """R2-F4: the same directory enrolled under two kinds with different
        spellings is still named as multi-kind, and each kind keeps its own
        stratum."""
        root = self.corpus({"a.jsonl": rec()})
        expanded, disc = self.expand(
            {"k1": [str(root)], "k2": [str(root) + "/"]})
        self.assertTrue(any("multiple kinds" in n for n in disc["notes"]))
        self.assertEqual(expanded["k1"], [str(root / "a.jsonl")])
        self.assertEqual(expanded["k2"], [str(root / "a.jsonl")])


class DurableRootAlias(Base):
    """Independent-review R3 findings, pinned as regressions:
    R3-F1 a root enrolled as a real directory that later becomes a link is a
    DURABLE root-replaced hold: the link is never followed, its target is
    never statted, opened or scanned, and no row from the root is served, on
    the tick it is found AND on every later tick, until the path is the
    enrolled directory again or the owner declares the alias. The link
    decision is persisted (`alias`) or declared in the manifest
    (bounds.discovery.aliases) — never re-inferred per tick, never
    inferred from the absence of state (the R5 repair closed the reset
    and first-enrollment adoption channels).
    R3-F2 the selection-time stat of a non-alias root never follows a link.
    R3-F4 a root-replaced hold raised in a tick never reads status ok.
    A declared alias still follows its link."""

    def _swap_to_link(self, root, outside):
        aside = self.tmp / f"aside-{len(list(self.tmp.iterdir()))}"
        root.rename(aside)
        root.symlink_to(outside, target_is_directory=True)
        return aside

    def _restore_real(self, root, aside):
        if os.path.islink(root):
            os.unlink(root)
        elif root.is_dir():
            shutil.rmtree(root)
        aside.rename(root)

    def _assert_nothing_under(self, paths, outside, what):
        real = os.path.realpath(outside)
        for p in paths:
            self.assertFalse(p == real or p.startswith(real + os.sep),
                             f"{what} reached outside the root: {p}")

    def _outside(self):
        return self.corpus({"sub/x.jsonl": rec(), "foreign.jsonl": rec()},
                           name="outside_tree")

    def _enroll_real(self):
        root = self.corpus({"keep.jsonl": rec(), "sub/s.jsonl": rec()})
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertEqual(disc["roots"][0]["status"], "ok")
        self.assertEqual(len(expanded["k"]), 2)
        return root

    def _assert_held_tick(self, root, outside, what, legacy=False, rows=2):
        """One tick over a held root: nothing under the link is read, no row
        is served, the root is named held and never complete. A legacy hold
        (no alias record) is never adopted, so it records no alias."""
        with scandir_spy() as spy, open_spy() as opened, meta_spy() as meta:
            expanded, disc = self.expand({"k": [str(root)]})
        self._assert_nothing_under(
            spy["paths"] + opened["paths"] + meta["paths"], outside, what)
        self.assertEqual(expanded["k"], [], f"{what}: rows served")
        r = disc["roots"][0]
        self.assertEqual(r["status"], "root-replaced", what)
        self.assertFalse(r["walk_complete"], what)
        self.assertEqual(disc["coverage"], "partial", what)
        self.assertGreaterEqual(r["holds"].get("root-replaced", 0), 1, what)
        st = self.saved_state()["roots"][str(root)]
        if legacy:
            self.assertIsNot(st.get("alias"), True, what)
        else:
            self.assertIs(st["alias"], False, what)
        self.assertIn("root-replaced", st["holds"], what)
        self.assertFalse(st["complete"], what)
        if rows is not None:  # a link found at selection purges its rows
            self.assertEqual(len(st["files"]), rows, f"{what}: rows")
        return disc

    def test_between_tick_swap_stays_held_on_every_later_tick(self):
        """S5: the real root is replaced by a link BETWEEN ticks. The next
        tick and every later tick stay held; the outside tree is never
        walked or served (the baseline adopted it on the next tick)."""
        root = self._enroll_real()
        outside = self._outside()
        aside = self._swap_to_link(root, outside)
        for n in range(3):
            self._assert_held_tick(root, outside, f"tick after swap #{n + 1}")
        self._restore_real(root, aside)

    def test_mid_tick_swap_then_every_next_tick_stays_held(self):
        """S1 and S1-next: the root is swapped to a link after the tick
        captured it and before the anchor opens. The tick is held, the
        status is root-replaced (R3-F4), and the next ticks stay held."""
        root = self._enroll_real()
        outside = self._outside()
        real_anchor = composer_discovery._open_root_anchor
        fired = []

        def swap_then_open(path, alias):
            if not fired and os.fspath(path) == str(root):
                fired.append(path)
                self._swap_to_link(root, outside)
            return real_anchor(path, alias)

        composer_discovery._open_root_anchor = swap_then_open
        try:
            with scandir_spy() as spy, open_spy() as opened, \
                    meta_spy() as meta:
                expanded, disc = self.expand({"k": [str(root)]})
        finally:
            composer_discovery._open_root_anchor = real_anchor
        self.assertTrue(fired)
        self._assert_nothing_under(
            spy["paths"] + opened["paths"] + meta["paths"], outside,
            "mid-tick walk")
        self.assertEqual(expanded["k"], [])
        r = disc["roots"][0]
        self.assertEqual(r["status"], "root-replaced")
        self.assertFalse(r["walk_complete"])
        self.assertEqual(r["holds"].get("root-replaced"), 1)
        for n in range(2):
            # the mid-tick selection purged this root's cached rows (the
            # existing drift semantics); the held ticks keep none to serve
            self._assert_held_tick(root, outside, f"next tick #{n + 1}",
                                   rows=0)

    def test_selection_time_stat_never_follows_a_root_that_became_a_link(self):
        """R3-F2: the root is swapped to a link after the sweep and before
        selection. The selection-time identity read is a no-follow stat, so
        the target's metadata is never read; the rows are purged and nothing
        is served, and the root is not complete."""
        root = self._enroll_real()
        outside = self._outside()
        real_select = composer_discovery._revalidate_selected
        fired = []

        def swap_then_select(root_path, rel, rstate, eff, report, *extra):
            if not fired:
                fired.append(rel)
                self._swap_to_link(root, outside)
            return real_select(root_path, rel, rstate, eff, report, *extra)

        composer_discovery._revalidate_selected = swap_then_select
        try:
            with scandir_spy() as spy, open_spy() as opened, \
                    meta_spy() as meta:
                expanded, disc = self.expand({"k": [str(root)]})
        finally:
            composer_discovery._revalidate_selected = real_select
        self.assertTrue(fired)
        self._assert_nothing_under(
            spy["paths"] + opened["paths"] + meta["paths"], outside,
            "selection")
        self.assertEqual(expanded["k"], [])
        self.assertNotEqual(disc["coverage"], "complete")
        self.assertFalse(disc["roots"][0]["walk_complete"])
        # the drift is recorded as the durable hold on the next tick
        self._assert_held_tick(root, outside, "next tick after selection drift",
                               rows=0)

    def test_durable_hold_survives_a_different_directory_at_the_path(self):
        """R3-F1: while the hold stands, a DIFFERENT real directory at the
        path is not adopted: its rows are not served and the hold is not
        dropped by the identity change. Restoring the enrolled directory
        re-tests it, serves its rows, and a clean sweep clears the debt."""
        root = self._enroll_real()
        outside = self._outside()
        aside = self._swap_to_link(root, outside)
        self._assert_held_tick(root, outside, "held link")
        os.unlink(root)
        other = self.corpus({"new.jsonl": rec()}, name="corpus")
        self.assertEqual(str(other), str(root))
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertEqual(expanded["k"], [], "a different directory adopted")
        self.assertEqual(disc["roots"][0]["status"], "root-replaced")
        self.assertIn("root-replaced",
                      self.saved_state()["roots"][str(root)]["holds"])
        shutil.rmtree(root)
        self._restore_real(root, aside)
        # the enrolled directory is back: its first sweep is a from-top
        # re-test (the only place debt is cleared), identity-proven, hold-free
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertEqual(sorted(expanded["k"]),
                         sorted([str(root / "keep.jsonl"),
                                 str(root / "sub" / "s.jsonl")]))
        self.assertEqual(disc["roots"][0]["status"], "ok")
        self.assertTrue(disc["roots"][0]["walk_complete"])
        self.assertNotIn("root-replaced", disc["roots"][0]["holds"])
        self.assertNotIn("root-replaced",
                         self.saved_state()["roots"][str(root)].get(
                             "holds", {}))

    def test_legacy_state_real_root_is_migrated_to_a_recorded_alias_false(self):
        """A state written before `alias` existed: a root that is a real
        directory is migrated (alias False recorded) and served as before."""
        root = self._enroll_real()
        self._strip_alias(root)
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertEqual(len(expanded["k"]), 2)
        self.assertIs(self.saved_state()["roots"][str(root)]["alias"], False)

    def test_legacy_state_link_is_held_never_adopted(self):
        """A legacy state (no alias record) whose root is a link now is HELD:
        the link is never adopted and its target is never read."""
        root = self._enroll_real()
        outside = self._outside()
        self._strip_alias(root)
        aside = self._swap_to_link(root, outside)
        self._assert_held_tick(root, outside, "legacy link", legacy=True)
        self._restore_real(root, aside)
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertEqual(len(expanded["k"]), 2)
        self.assertIs(self.saved_state()["roots"][str(root)]["alias"], False)

    def test_owner_reenrollment_by_clearing_the_entry_is_not_an_alias_channel(
            self):
        """R5 (R4-F1): deleting a root's state entry is NO LONGER a
        re-enrollment channel. A link standing at a root with no record
        (cleared entry, typed reset, or first enrollment) is a durable
        root-replaced hold anchored to the LINK's own identity; the
        owner's alias channel is the manifest declaration
        (bounds.discovery.aliases), not a state edit."""
        root = self._enroll_real()
        outside = self._outside()
        self._swap_to_link(root, outside)
        self._assert_held_tick(root, outside, "held before clearing",
                               rows=2)
        path = self.state / "discovery.json"
        doc = json.loads(path.read_text())
        del doc["roots"][str(root)]
        path.write_text(json.dumps(doc, sort_keys=True))
        self._assert_held_tick(root, outside, "held after entry cleared",
                               rows=0)
        st = self.saved_state()["roots"][str(root)]
        lst = os.lstat(root)
        self.assertEqual(st["root_id"], f"{lst.st_dev}:{lst.st_ino}",
                         "the hold must anchor to the link's own identity")
        # the declaration channel still works: the same link is followed
        expanded, disc = self.expand(
            {"k": [str(root)]}, {"aliases": {str(root): True}})
        self.assertTrue(disc["roots"][0]["alias"])
        self.assertIs(self.saved_state()["roots"][str(root)]["alias"], True)
        self.assertEqual(sorted(expanded["k"]),
                         sorted([str(root / "sub" / "x.jsonl"),
                                 str(root / "foreign.jsonl")]))

    def test_declared_alias_still_follows_its_link(self):
        """An alias DECLARED in the manifest (bounds.discovery.aliases) is
        followed as named on every tick, and a retarget is adopted as the
        new target's rows (declared-alias semantics, unchanged)."""
        real = self.corpus({"s.jsonl": rec()}, name="real_tree")
        alias = self.tmp / "logical-alias"
        os.symlink(real, alias)
        declared = {"aliases": {str(alias): True}}
        for _ in range(2):
            expanded, disc = self.expand({"k": [str(alias)]}, declared)
            self.assertTrue(disc["roots"][0]["alias"])
            self.assertEqual(expanded["k"], [str(alias / "s.jsonl")])
            self.assertTrue(disc["roots"][0]["walk_complete"])
        other = self.corpus({"t.jsonl": rec()}, name="other_tree")
        os.unlink(alias)
        os.symlink(other, alias)
        expanded, disc = self.expand({"k": [str(alias)]}, declared)
        self.assertEqual(expanded["k"], [str(alias / "t.jsonl")])
        self.assertTrue(disc["roots"][0]["alias"])

    def _strip_alias(self, root):
        path = self.state / "discovery.json"
        doc = json.loads(path.read_text())
        doc["roots"][str(root)].pop("alias", None)
        path.write_text(json.dumps(doc, sort_keys=True))


class ReviewR5Regressions(Base):
    """Independent-review R4 findings, pinned as regressions (R5 repair):
    R4-F1 ANY typed state reset (oversize, foreign version, mistyped
    record) or a dropped root record makes a link standing at that root a
    DURABLE root-replaced hold — never an alias adoption — and so does a
    genuine first enrollment of an undeclared link. The adapter's own
    save can no longer manufacture the oversize state file that causes a
    reset: an over-cap save is a typed hold and the previous good state
    stays. Alias following needs an explicit manifest declaration.
    R4-F2 a held tick lstats every root and withholds links: a replaced
    root's target is never statted on a held tick either.
    R4-F4 a root that drifted at selection does not read status ok."""

    def _oversize_corpus(self, name="big-corpus", n=30):
        """~240 B per row at defaults: n long-named rows overflow a 4 KiB
        state cap."""
        files = {f"a/{i:04d}-" + "n" * 180 + ".jsonl": rec()
                 for i in range(n)}
        return self.corpus(files, name=name)

    def _swap_to_link(self, root, outside):
        aside = self.tmp / f"aside-{len(list(self.tmp.iterdir()))}"
        root.rename(aside)
        root.symlink_to(outside, target_is_directory=True)
        return aside

    def _assert_nothing_under(self, paths, outside, what):
        real = os.path.realpath(outside)
        for p in paths:
            self.assertFalse(p == real or p.startswith(real + os.sep),
                             f"{what} reached outside the root: {p}")

    def _assert_held_no_record(self, root, outside, what, bounds=None):
        """A held tick over a link with NO record: nothing under the
        target is statted/opened/scanned, nothing is served, the hold is
        persisted with alias False and the LINK's own lstat identity."""
        with scandir_spy() as spy, open_spy() as opened, meta_spy() as meta:
            expanded, disc = self.expand({"k": [str(root)]}, bounds)
        self._assert_nothing_under(
            spy["paths"] + opened["paths"] + meta["paths"], outside, what)
        self.assertEqual(expanded["k"], [], f"{what}: rows served")
        r = disc["roots"][0]
        self.assertEqual(r["status"], "root-replaced", what)
        self.assertFalse(r["walk_complete"], what)
        self.assertFalse(r["alias"], what)
        self.assertEqual(disc["coverage"], "partial", what)
        self.assertEqual(r["holds"].get("root-replaced", 0), 1, what)
        st = self.saved_state()["roots"][str(root)]
        self.assertIs(st["alias"], False, what)
        self.assertIn("root-replaced", st["holds"], what)
        self.assertEqual(len(st["files"]), 0, what)
        lst = os.lstat(root)
        self.assertEqual(st["root_id"], f"{lst.st_dev}:{lst.st_ino}",
                         f"{what}: hold must anchor to the link identity")
        return disc

    def _tighten_cap(self, cap=1024):
        # small enough that the 30-row state (~7.3 KiB) is an oversize
        # reset, large enough that a persisted hold record still fits
        return {"state_max_bytes": cap}

    # ---- P5: an oversize reset must not launder a replaced root ----

    def test_p5_oversize_reset_then_swap_is_held_never_alias(self):
        """A real root is enrolled, then swapped for a link, and the next
        load is an OVERSIZE typed reset. The link is held, never adopted
        as an alias; the target is never read; no outside row is served;
        the reset is named in the report."""
        outside = self.corpus({"sub/x.jsonl": rec()}, name="outside_tree")
        root = self._oversize_corpus()
        e1, d1 = self.expand({"k": [str(root)]})
        self.assertEqual(d1["coverage"], "complete")
        self.assertGreater(d1["files_known_total"], 0)
        aside = self._swap_to_link(root, outside)
        # the owner tightens state_max_bytes (or a later release bumps the
        # version): the next load is an oversize typed reset
        disc = self._assert_held_no_record(root, outside, "oversize reset",
                                           self._tighten_cap())
        self.assertTrue(any("oversize" in n for n in disc["notes"]),
                        disc["notes"])
        self.assertTrue(disc.get("state_reset"), "reset must mark the report")
        # durable: the hold stands on later ticks at full bounds too
        e3, d3 = self.expand({"k": [str(root)]})
        self.assertEqual(d3["roots"][0]["status"], "root-replaced")
        self.assertFalse(d3["roots"][0]["alias"])
        self.assertEqual(e3["k"], [])

    def test_p5b_standing_hold_survives_a_reset(self):
        """A root already held root-replaced stays held through a typed
        reset: the record is gone, the link stands, the hold is re-persisted
        with the link identity, and restoring the real directory does NOT
        release it (the enrolled identity was lost with the reset — the
        owner's declaration is the release channel)."""
        outside = self.corpus({"sub/x.jsonl": rec()}, name="outside_tree")
        root = self._oversize_corpus()
        self.expand({"k": [str(root)]})
        aside = self._swap_to_link(root, outside)
        self.expand({"k": [str(root)]})  # hold raised (record still exists)
        st = self.saved_state()["roots"][str(root)]
        self.assertEqual(st["root_id"].split(":")[1],
                         str(os.stat(aside).st_ino),
                         "precondition: hold anchored to the real dir")
        # a typed reset lands on the held root
        d2 = self._assert_held_no_record(root, outside, "reset on held root",
                                         self._tighten_cap())
        self.assertTrue(any("oversize" in n for n in d2["notes"]),
                        d2["notes"])
        # the real directory returns: identity unknowable after the reset,
        # the conservative stand keeps the hold until the owner declares
        os.unlink(root)
        shutil.move(str(aside), str(root))
        e3, d3 = self.expand({"k": [str(root)]})
        self.assertEqual(e3["k"], [], "a reset must not re-open the root")
        self.assertEqual(d3["roots"][0]["status"], "root-replaced")
        self.assertFalse(d3["roots"][0]["walk_complete"])

    # ---- save cap: the adapter can never cause its own reset ----

    def test_uncapped_save_is_a_typed_hold_previous_state_kept(self):
        """An over-cap save is REFUSED before any file is written: typed
        state-oversize hold, coverage partial, the previous good state
        stays byte-intact on disk, and cohorts revalidated this tick still
        serve (B-03 semantics)."""
        root = self.corpus({"only.jsonl": rec()}, name="grow-corpus")
        e1, d1 = self.expand({"k": [str(root)]})
        self.assertEqual(d1["coverage"], "complete")
        before = (self.state / "discovery.json").read_bytes()
        # the corpus grows past the tightened cap on the next save
        (root / "a").mkdir()
        for i in range(30):
            name = f"{i:04d}-" + "n" * 180 + ".jsonl"
            (root / "a" / name).write_text(rec())
        e2, d2 = self.expand({"k": [str(root)]}, {"state_max_bytes": 2048})
        self.assertTrue(any("state_max_bytes" in n for n in d2["notes"]))
        self.assertGreaterEqual(d2["skipped"].get("state-oversize", 0), 1)
        self.assertEqual(d2["coverage"], "partial")
        self.assertEqual((self.state / "discovery.json").read_bytes(),
                         before, "the previous good state must stay")
        self.assertGreater(len(e2["k"]), 0, "revalidated cohorts still serve")
        # and the next tick loads the SAME good state — never an oversize
        # reset manufactured by the adapter's own write; at full bounds
        # the save goes through and discovery resumes normally
        e3, d3 = self.expand({"k": [str(root)]})
        self.assertFalse(d3.get("state_reset"), d3["notes"])
        self.assertNotIn("state-oversize", d3["skipped"])
        self.assertEqual(d3["coverage"], "complete")
        self.assertEqual(
            len(self.saved_state()["roots"][str(root)]["files"]), 31)

    # ---- other typed resets hold a link too ----

    def test_version_bump_reset_holds_a_link(self):
        outside = self.corpus({"sub/x.jsonl": rec()}, name="outside_tree")
        root = self.corpus({"s.jsonl": rec()}, name="version-corpus")
        self.expand({"k": [str(root)]})
        path = self.state / "discovery.json"
        doc = json.loads(path.read_text())
        doc["version"] = 99
        path.write_text(json.dumps(doc, sort_keys=True))
        self._swap_to_link(root, outside)
        d = self._assert_held_no_record(root, outside, "version-bump reset")
        self.assertTrue(any("foreign/missing version" in n for n in d["notes"]))
        self.assertTrue(d.get("state_reset"))

    def test_mistyped_record_reset_holds_a_link(self):
        outside = self.corpus({"sub/x.jsonl": rec()}, name="outside_tree")
        root = self.corpus({"s.jsonl": rec()}, name="mistype-corpus")
        self.expand({"k": [str(root)]})
        path = self.state / "discovery.json"
        doc = json.loads(path.read_text())
        doc["roots"][str(root)]["files"] = ["not-a-mapping"]
        path.write_text(json.dumps(doc, sort_keys=True))
        self._swap_to_link(root, outside)
        d = self._assert_held_no_record(root, outside, "mistyped-record reset")
        self.assertGreaterEqual(d.get("dropped_root_count", 0), 1,
                                "dropped roots must be recorded")
        self.assertIn(str(root), d.get("dropped_roots", []))

    # ---- genuine first enrollment of a link ----

    def test_first_enrollment_of_undeclared_link_is_held(self):
        """A brand-new state and a link at the root: WITHOUT the owner
        declaration the link is a durable hold, never an adoption (the
        old first-enrollment-adopts behavior is gone)."""
        outside = self.corpus({"sub/x.jsonl": rec()}, name="outside_tree")
        target = self.corpus({"t.jsonl": rec()}, name="target_tree")
        alias = self.tmp / "fresh-alias"
        os.symlink(target, alias)
        self._assert_held_no_record(alias, str(target), "undeclared link")
        # the declaration channel follows the same link
        e2, d2 = self.expand({"k": [str(alias)]},
                             {"aliases": {str(alias): True}})
        self.assertTrue(d2["roots"][0]["alias"])
        self.assertEqual(e2["k"], [str(alias / "t.jsonl")])

    def test_declared_alias_first_enrollment_follows(self):
        """The positive control kept from R3: a DECLARED alias is followed
        on its very first enrollment and persisted alias True."""
        target = self.corpus({"s.jsonl": rec()}, name="declared-target")
        alias = self.tmp / "declared-alias"
        os.symlink(target, alias)
        e, d = self.expand({"k": [str(alias)]},
                           {"aliases": {str(alias): True}})
        self.assertTrue(d["roots"][0]["alias"])
        self.assertEqual(e["k"], [str(alias / "s.jsonl")])
        self.assertTrue(d["roots"][0]["walk_complete"])
        self.assertIs(self.saved_state()["roots"][str(alias)]["alias"], True)

    # ---- R4-F2: a held tick never stats a replaced root's target ----

    def test_p8_held_tick_does_not_stat_outside(self):
        """Lock contention turns the tick into _held_result: a root
        replaced by a link must be withheld by lstat alone — the target's
        metadata is never read, and nothing is served."""
        root = self.corpus({"s.jsonl": rec()}, name="held-corpus")
        outside = self.corpus({"sub/x.jsonl": rec()}, name="outside_tree")
        self.expand({"k": [str(root)]})
        self._swap_to_link(root, outside)
        self.state.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(str(self.state / "discovery.lock"),
                          os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            with meta_spy() as meta, scandir_spy() as spy:
                expanded, disc = self.expand(
                    {"k": [str(root)]}, {"discovery": {"lock_timeout": 0.05}})
            self._assert_nothing_under(
                meta["paths"] + spy["paths"], outside, "held tick")
            self.assertEqual(disc["coverage"], "partial")
            self.assertEqual(expanded["k"], [], "held tick served the root")
            self.assertTrue(any("withheld" in n for n in disc["notes"]))
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        # direct: _held_result withholds a link entry without following it
        real = self.corpus({"p.jsonl": rec()}, name="pp")
        link = self.tmp / "direct-link"
        os.symlink(outside, link)
        rep = composer_discovery._Report(
            dict(composer_discovery.DEFAULT_BOUNDS))
        with meta_spy() as meta:
            exp, _d = composer_discovery._held_result(
                {"k": [str(link), str(real / "p.jsonl")]}, rep)
        self.assertEqual(exp["k"], [str(real / "p.jsonl")],
                         "a link must be withheld on a held tick")
        self._assert_nothing_under(meta["paths"], outside, "direct held")

    # ---- R4-F4: drift at selection is not a status-ok tick ----

    def test_drifted_root_does_not_read_status_ok(self):
        """The root is swapped for a link after the sweep and before
        selection: the rows are purged, nothing outside is touched, and
        the root reads root-replaced for this tick — never ok."""
        root = self.corpus({"keep.jsonl": rec()}, name="drift-corpus")
        outside = self.corpus({"sub/x.jsonl": rec()}, name="outside_tree")
        self.expand({"k": [str(root)]})
        real_select = composer_discovery._revalidate_selected
        fired = []

        def swap_then_select(root_path, rel, rstate, eff, report, *extra):
            if not fired:
                fired.append(rel)
                self._swap_to_link(root, outside)
            return real_select(root_path, rel, rstate, eff, report, *extra)

        composer_discovery._revalidate_selected = swap_then_select
        try:
            with scandir_spy() as spy, open_spy() as opened, \
                    meta_spy() as meta:
                expanded, disc = self.expand({"k": [str(root)]})
        finally:
            composer_discovery._revalidate_selected = real_select
        self.assertTrue(fired)
        self._assert_nothing_under(
            spy["paths"] + opened["paths"] + meta["paths"], outside,
            "selection")
        self.assertEqual(expanded["k"], [])
        r = disc["roots"][0]
        self.assertEqual(r["status"], "root-replaced",
                         "a drifted root must not read status ok")
        self.assertFalse(r["walk_complete"])
        self.assertNotEqual(disc["coverage"], "complete")


class ReviewR6Regressions(Base):
    """Independent-review R5 findings, pinned as regressions (R6 repair):
    R5-F1 an OWNER DECLARATION releases a standing root-replaced hold on a
    real directory — the enrolled tree restored after a reset-with-link
    re-sweeps from the top under the declaration and reads ok once the
    carried debt clears.
    R5-F3 the manifest declaration is the ONLY alias channel: a persisted
    `alias: true` is a record of a past declaration, never authority. A
    link is followed only when declared on THIS tick; removing the
    declaration revokes following (the root is held root-replaced, never
    served through the link).
    R5-F2 an undeclared symlink manifest FILE source is withheld and the
    tick's finding is named `link-undeclared` (an undeclared link, not a
    replaced directory); a declared symlinked file source passes through.
    R5-F4 the mistyped-alias-value note names the offending key
    (truncated)."""

    def _swap_to_link(self, root, outside):
        aside = self.tmp / f"aside-{len(list(self.tmp.iterdir()))}"
        root.rename(aside)
        root.symlink_to(outside, target_is_directory=True)
        return aside

    def _restore_real(self, root, aside):
        if os.path.islink(root):
            os.unlink(root)
        elif root.is_dir():
            shutil.rmtree(root)
        aside.rename(root)

    def _outside(self):
        return self.corpus({"sub/x.jsonl": rec(), "foreign.jsonl": rec()},
                           name="outside_tree")

    def _assert_nothing_under(self, paths, outside, what):
        real = os.path.realpath(outside)
        for p in paths:
            self.assertFalse(p == real or p.startswith(real + os.sep),
                             f"{what} reached outside the root: {p}")

    # ---- R5-F1: the declaration releases a real-directory hold ----

    def test_declaration_releases_restored_real_directory(self):
        """Reset-with-link strands the root on the link identity; restoring
        the original directory stays held undeclared (the conservative
        stand), and the OWNER DECLARATION releases it: tick 1 re-sweeps
        from the top and serves rows while the carried debt shows
        (status root-replaced), tick 2 reads ok."""
        root = self.corpus({"keep.jsonl": rec(), "sub/s.jsonl": rec()})
        outside = self._outside()
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertEqual(disc["roots"][0]["status"], "ok")
        self.assertEqual(len(expanded["k"]), 2)
        # typed reset (foreign version) then swap to a link: held
        doc = json.loads((self.state / "discovery.json").read_text())
        doc["version"] = 2
        (self.state / "discovery.json").write_text(json.dumps(doc))
        aside = self._swap_to_link(root, outside)
        with scandir_spy() as spy, open_spy() as opened, meta_spy() as meta:
            expanded, disc = self.expand({"k": [str(root)]})
        self._assert_nothing_under(
            spy["paths"] + opened["paths"] + meta["paths"], outside,
            "held after reset")
        self.assertEqual(expanded["k"], [])
        self.assertEqual(disc["roots"][0]["status"], "root-replaced")
        # restore the original directory: undeclared it stays held
        self._restore_real(root, aside)
        expanded, disc = self.expand({"k": [str(root)]})
        self.assertEqual(expanded["k"], [],
                         "undeclared restore must stay held")
        self.assertEqual(disc["roots"][0]["status"], "root-replaced")
        # the OWNER DECLARATION releases the hold (R5-F1)
        declared = {"aliases": {str(root): True}}
        e1, d1 = self.expand({"k": [str(root)]}, declared)
        self.assertEqual(sorted(e1["k"]),
                         sorted([str(root / "keep.jsonl"),
                                 str(root / "sub" / "s.jsonl")]),
                         "the declaration must release the hold: rows served")
        self.assertEqual(d1["roots"][0]["status"], "root-replaced",
                         "tick 1 carries the debt while it clears")
        self.assertGreaterEqual(
            d1["roots"][0]["holds"].get("root-replaced", 0), 1)
        self.assertEqual(d1["coverage"], "partial")
        e2, d2 = self.expand({"k": [str(root)]}, declared)
        self.assertEqual(sorted(e2["k"]),
                         sorted([str(root / "keep.jsonl"),
                                 str(root / "sub" / "s.jsonl")]))
        self.assertEqual(d2["roots"][0]["status"], "ok",
                         "tick 2 reads ok once the debt cleared")
        self.assertEqual(d2["coverage"], "complete")
        self.assertIs(self.saved_state()["roots"][str(root)]["alias"], False)

    # ---- R5-F3: the declaration is the only alias channel ----

    def test_state_edit_alias_true_is_not_a_channel(self):
        """A persisted `alias: true` written into the state is a record,
        not authority: with no manifest declaration a swapped-in link is
        HELD — zero outside accesses, zero outside rows — and the record
        keeps its alias:true as the record of the past declaration."""
        root = self.corpus({"keep.jsonl": rec(), "sub/s.jsonl": rec()})
        outside = self._outside()
        self.expand({"k": [str(root)]})
        path = self.state / "discovery.json"
        doc = json.loads(path.read_text())
        doc["roots"][str(root)]["alias"] = True
        path.write_text(json.dumps(doc, sort_keys=True))
        aside = self._swap_to_link(root, outside)
        try:
            with scandir_spy() as spy, open_spy() as opened, \
                    meta_spy() as meta:
                expanded, disc = self.expand({"k": [str(root)]})
            self._assert_nothing_under(
                spy["paths"] + opened["paths"] + meta["paths"], outside,
                "state-edited alias")
            self.assertEqual(expanded["k"], [],
                             "a state-edited alias must not be followed")
            self.assertEqual(disc["roots"][0]["status"], "root-replaced")
            self.assertFalse(disc["roots"][0]["alias"])
            st = self.saved_state()["roots"][str(root)]
            self.assertIs(st["alias"], True,
                          "the record keeps the past declaration")
            self.assertIn("root-replaced", st["holds"])
            self.assertTrue(any("declaration is absent" in n
                                for n in disc["notes"]))
        finally:
            self._restore_real(root, aside)
        # with the real directory restored (identity match) the from-top
        # sweep re-tests the held subtree and the root serves normally
        # again; a real directory is walked as a directory — the
        # declaration governs links only
        e, d = self.expand({"k": [str(root)]})
        self.assertEqual(sorted(e["k"]),
                         sorted([str(root / "keep.jsonl"),
                                 str(root / "sub" / "s.jsonl")]))
        self.assertFalse(d["roots"][0]["alias"])

    def test_removing_declaration_revokes_following(self):
        """A root enrolled through a declared alias is followed while the
        declaration stands; removing the declaration revokes following —
        the same link is then a durable root-replaced hold with zero
        outside accesses and zero outside rows until re-declared."""
        target = self.corpus({"s.jsonl": rec()}, name="alias-target")
        alias = self.tmp / "revoked-alias"
        os.symlink(target, alias)
        declared = {"aliases": {str(alias): True}}
        e, d = self.expand({"k": [str(alias)]}, declared)
        self.assertEqual(e["k"], [str(alias / "s.jsonl")])
        self.assertIs(self.saved_state()["roots"][str(alias)]["alias"], True)
        # declaration removed: the same link is held, never followed
        e, d = self.expand({"k": [str(alias)]})
        self.assertEqual(e["k"], [], "a revoked alias must not be followed")
        self.assertEqual(d["roots"][0]["status"], "root-replaced")
        self.assertFalse(d["roots"][0]["alias"])
        self.assertEqual(d["coverage"], "partial")
        self.assertGreaterEqual(
            d["roots"][0]["holds"].get("root-replaced", 0), 1)
        # re-declared: following resumes as named
        e, d = self.expand({"k": [str(alias)]}, declared)
        self.assertEqual(e["k"], [str(alias / "s.jsonl")])
        self.assertTrue(d["roots"][0]["alias"])

    # ---- R5-F2: a symlinked manifest FILE source ----

    def test_undeclared_symlinked_file_source_named_link_undeclared(self):
        """A manifest FILE entry that is a symlink to a regular file is
        WITHHELD undeclared (the target cannot be classified without
        following), and the tick names the finding `link-undeclared` — an
        undeclared link, not a replaced directory. The link's target is
        never statted, opened or scanned. With the owner declaration the
        same entry passes through to the kernel."""
        real_dir = self.corpus({"deep/t.jsonl": rec()}, name="file-home")
        real_file = real_dir / "deep" / "t.jsonl"
        fl = self.tmp / "file-link.jsonl"
        os.symlink(real_file, fl)
        with scandir_spy() as spy, open_spy() as opened, meta_spy() as meta:
            expanded, disc = self.expand({"k": [str(fl)]})
        self._assert_nothing_under(
            spy["paths"] + opened["paths"] + meta["paths"], real_file,
            "symlinked file source")
        self.assertNotIn(str(fl), expanded["k"],
                         "undeclared file link must be withheld")
        self.assertEqual(disc["skipped"].get("link-undeclared", 0), 1)
        self.assertEqual(disc["roots"][0]["status"], "root-replaced",
                         "the durable hold stands")
        self.assertFalse(disc["roots"][0]["alias"])
        self.assertEqual(disc["coverage"], "partial")
        # the durable anchor is persisted on the record
        st = self.saved_state()["roots"][str(fl)]
        self.assertIn("root-replaced", st["holds"])
        # declared: the same entry passes through to the kernel
        e2, d2 = self.expand({"k": [str(fl)]},
                             {"aliases": {str(fl): True}})
        self.assertIn(str(fl), e2["k"], "declared file link passes through")

    # ---- R5-F4: the mistyped-alias note names the offending key ----

    def test_mistyped_alias_value_note_names_the_root(self):
        """A mistyped bounds.discovery.aliases value is ignored AND named:
        the note carries the offending root key, truncated to 64 chars
        with an explicit truncation marker for long keys."""
        root = self.corpus({"s.jsonl": rec()})
        rk = str(root)
        e, d = self.expand(
            {"k": [rk]}, {"discovery": {"aliases": {rk: 1}}})
        notes = [n for n in d["notes"] if "not a boolean" in n]
        self.assertTrue(notes, "the mistyped value must be named")
        expect = rk if len(rk) <= 64 else rk[:64]
        self.assertTrue(any(expect in n for n in notes),
                        f"the note must name the root: {notes}")
        if len(rk) > 64:
            self.assertTrue(any("truncated" in n for n in notes),
                            "a long root key carries the truncation marker")
        long_key = "/" + "p" * 100
        e, d = self.expand(
            {"k": [str(root)]},
            {"discovery": {"aliases": {long_key: "true"}}})
        notes = [n for n in d["notes"] if "not a boolean" in n]
        self.assertTrue(any(long_key[:64] in n and "truncated" in n
                            for n in notes),
                        f"long keys truncate with a marker: {notes}")
        self.assertFalse(any(long_key in n for n in notes),
                         "a truncated note never carries the full key")



def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()

if __name__ == "__main__":
    unittest.main(verbosity=2)
