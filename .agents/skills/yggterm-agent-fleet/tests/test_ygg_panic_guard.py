#!/usr/bin/env python3
"""The resource watch's self-healing reap: it keeps scratch that is in use, and
it runs on the machine that was measured. Everything happens in throwaway
directories; the stand-in `du` only makes the guard believe it is over budget."""
from __future__ import annotations

import argparse
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

FLEET = Path(__file__).resolve().parents[1]
GUARD = FLEET.parents[2] / "scripts" / "ygg-scratch-guard.sh"
spec = importlib.util.spec_from_file_location("ygg_panic", FLEET / "ygg-panic.py")
panic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(panic)

OLD = time.time() - 3 * 86400


def age(path: Path) -> None:
    for item in sorted(path.rglob("*"), reverse=True):
        os.utime(item, (OLD, OLD))
    os.utime(path, (OLD, OLD))


class GuardReap(unittest.TestCase):
    def test_reaps_only_trees_with_no_recent_file(self):
        # Without this seam the guard would act on the real /tmp.
        self.assertIn("YGG_SCRATCH_GUARD_TMPFS", GUARD.read_text())
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            mount, home, stub = base / "mount", base / "home", base / "bin"
            stub.mkdir(parents=True)
            home.mkdir()
            (stub / "du").write_text('#!/bin/sh\nfor a; do d="$a"; done\nprintf "9999\\t%s\\n" "$d"\n')
            (stub / "du").chmod(0o755)
            stale = mount / "claude-1000" / "finished"
            live = mount / "claude-1000" / "working"
            stale_feed, live_feed = mount / "codex-litellm-old", mount / "codex-litellm-live"
            for d in (stale, live, stale_feed, live_feed):
                (d / "session").mkdir(parents=True)
                (d / "session" / "notes").write_text("x")
                age(d)
            # A fresh write deep inside leaves every parent's mtime old.
            for d in (live, live_feed):
                os.utime(d / "session" / "notes", None)
            env = dict(os.environ, HOME=str(home), PATH=f"{stub}:{os.environ['PATH']}",
                       YGG_SCRATCH_GUARD_TMPFS=str(mount))
            subprocess.run(["bash", str(GUARD), "--enforce"], env=env, capture_output=True, timeout=120)
            self.assertFalse(stale.exists())
            self.assertFalse(stale_feed.exists())
            self.assertTrue((live / "session" / "notes").exists())
            self.assertTrue((live_feed / "session" / "notes").exists())


class TickReapsWhereItMeasured(unittest.TestCase):
    def tick(self, measured: dict, dry_run: bool) -> list:
        calls = []

        def fake_run(cmd, timeout=300):
            calls.append(cmd)
            return 0, ""

        with tempfile.TemporaryDirectory() as raw:
            state = Path(raw)
            with patch.multiple(panic, STATE=state, SUBS=state / "subs", LATEST=state / "latest.json",
                                HISTORY=state / "history.jsonl", run=fake_run,
                                measure=lambda: dict(measured)):
                panic.cmd_tick(argparse.Namespace(dry_run=dry_run))
        return calls

    BREACH = {"panic": True, "panics": "PANIC 900MB of ours on tmpfs", "host": "desk"}

    def test_reap_names_the_measured_host(self):
        self.assertEqual(self.tick(self.BREACH, False),
                         [[str(panic.GUARD_SH), "--host", "desk", "--enforce"]])

    def test_dry_run_and_unnamed_host_reap_nothing(self):
        self.assertEqual(self.tick(self.BREACH, True), [])
        self.assertEqual(self.tick({k: v for k, v in self.BREACH.items() if k != "host"}, False), [])


if __name__ == "__main__":
    unittest.main()
