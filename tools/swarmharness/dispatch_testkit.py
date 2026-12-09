"""Shared fixtures for the dispatch test modules.

One copy of each helper that several test modules used to define on their own with
identical behaviour. Everything here is invented-data plumbing: temp roots, id
helpers, a forked crash harness and a few small shared constants. Nothing here
imports a test module, so any test module may import it without a cycle.
"""
from __future__ import annotations

import ast
import errno
import hashlib
import multiprocessing
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid

from . import broker_worker_adapter as _adapter

# Invented brain labels shared by the brain test modules.
OPUS = "opus-high-reviewer"
SOL = "sol-high"


def uid() -> str:
    """A fresh random operation or job id."""
    return str(uuid.uuid4())


def eio() -> OSError:
    """One invented transient read error."""
    return OSError(errno.EIO, 'invented transient read error')


def job_digest(name: str) -> str:
    """A stable 64-hex review-job id derived from a short test name."""
    return hashlib.sha256(f"job:{name}".encode()).hexdigest()


def is_advisory_marker(name, data) -> bool:
    """True when ``name``/``data`` is a write of the dispatch marker carrying advisory-ok."""
    raw = data if isinstance(data, bytes) else data.encode()
    return name == "dispatch.json" and b'"advisory-ok"' in raw


def call_name(call: ast.Call) -> str:
    """The called name of an ``ast.Call`` (attribute name or bare identifier)."""
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def make_tree_writable(root: Path) -> None:
    """Make every directory under ``root`` writable again so a tree can be removed."""
    if not root.exists():
        return
    for cur, dirs, _files in os.walk(root, topdown=True, followlinks=False):
        cur_path = Path(cur)
        os.chmod(cur_path, 0o755)
        for d in dirs:
            dp = cur_path / d
            if not dp.is_symlink():
                os.chmod(dp, 0o755)


class AttemptMinter:
    """Names → minted attempt ids against whichever store the test currently uses.

    A test module owns one instance. ``reset(store)`` binds the store the next
    ``att(name)`` calls mint from and forgets every earlier name."""

    def __init__(self):
        self.store = None
        self._attempts = {}

    def reset(self, store) -> None:
        self._attempts.clear()
        self.store = store

    def att(self, name: str) -> str:
        if name not in self._attempts:
            self._attempts[name] = self.store.mint_attempt()
        return self._attempts[name]


def silence_inherited_tests(cls, keep_prefix: str | None = None):
    """Reuse ``cls`` for its fixtures without re-running the cases it inherits.

    Every inherited ``test_*`` attribute is shadowed with ``None``; cases the class
    defines itself (and, when given, names starting with ``keep_prefix``) still run.
    Returns ``cls`` so it also works as a decorator."""
    for name in dir(cls):
        if not name.startswith("test_") or name in vars(cls):
            continue
        if keep_prefix is not None and name.startswith(keep_prefix):
            continue
        setattr(cls, name, None)
    return cls


class TempRootCase(unittest.TestCase):
    """A TestCase with one private temp directory in ``self.root``, removed afterwards.

    Subclasses set ``root_prefix``. Cleanup restores permissions first so a tree a
    test made read-only can still be deleted."""

    root_prefix = 'dispatch-test-'

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix=self.root_prefix))
        self.addCleanup(self.cleanup)
        self.root.chmod(0o700)

    def cleanup(self):
        for path in sorted(self.root.rglob('*'), reverse=True):
            try:
                path.chmod(0o700)
            except OSError:
                pass
        subprocess.run(['rm', '-rf', str(self.root)], check=False)


class CrashAfterExitRowMixin:
    """Mix into a broker dispatch fixture (needs ``options``, ``store``, ``dispatcher``).

    ``crash_after_exit_row()`` forks a dispatcher run that dies the moment the exit
    row (the journal ``outcome`` event) is about to be written, then asserts it died
    there. The parent is left holding exactly the durable state of that crash."""

    def crash_after_exit_row(self):
        context = multiprocessing.get_context('fork')

        def child(options, store, dispatcher):
            original = _adapter.Journal.append

            def patched(target, event, **data):
                if event == 'outcome':
                    os._exit(23)
                return original(target, event, **data)
            _adapter.Journal.append = patched
            dispatcher.dispatch(store, **options)

        worker = context.Process(target=child,
                                 args=(self.options, self.store, self.dispatcher))
        worker.start()
        worker.join(15)
        self.assertEqual(worker.exitcode, 23)
