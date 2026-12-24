#!/usr/bin/env python3
"""A resolve to identical content must not leave a sync holding the old version.

A resolve whose result equals the delivered copy makes a new head with the same
digest. A version map that only refreshes when the digest changes keeps the
superseded id, and the next native edit publishes against it and forks the note.

Run with an optional runner path to falsify an older implementation. The store,
the native directories and HOME are all temporary, and all data is synthetic.
"""
import contextlib
import importlib.util
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

RUNNER = Path(sys.argv.pop(1)) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1] / "ygg-memory.py"

_HOME = tempfile.TemporaryDirectory()
os.environ["HOME"] = _HOME.name
spec = importlib.util.spec_from_file_location("superseded_head_runner", RUNNER)
ym = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ym)

NS = "-synthetic-area"
NOTE = "note.md"


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / "hub" / "memory"
        self.root.mkdir(parents=True)

    def heads(self, ns=NS, filename=NOTE):
        return ym.causal_heads_for(self.root, ns, filename, coalesce=False)

    def diverge(self, ns=NS, filename=NOTE):
        """A second writer publishes from the parent of the current head."""
        (head,) = self.heads(ns, filename)
        hub = ym.get_namespace_dir(self.root, ns) / filename
        live = hub.read_text(encoding="utf-8")
        hub.write_text(live + "Concurrent line.\n", encoding="utf-8")
        ym.append_journal_entry(self.root, ns, filename, "note", "upsert", "grok",
                                "concurrent", base_version=head["base_version"])
        ym.materialize_store(self.root)
        self.assertEqual(len(self.heads(ns, filename)), 2)

    def resolve(self, content, ns=NS, filename=NOTE):
        reviewed = self.base / "reviewed.md"
        reviewed.write_text(content, encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            ym.cmd_resolve(SimpleNamespace(root=str(self.root), harness="grok", ns=ns,
                                           file=filename, using=str(reviewed), json=True))
        (head,) = self.heads(ns, filename)
        return head["version_id"]

    def assert_one_head(self, containing, ns=NS, filename=NOTE):
        heads = self.heads(ns, filename)
        self.assertEqual(len(heads), 1, f"forked: {[h['harness'] for h in heads]}")
        hub = ym.get_namespace_dir(self.root, ns) / filename
        self.assertIn(containing, hub.read_text(encoding="utf-8"))


class ProjectMemory(Store):
    def setUp(self):
        super().setUp()
        self.native = self.base / "native"
        self.native.mkdir()
        self.doc = self.native / NOTE
        self.doc.write_text("First.\n", encoding="utf-8")
        self.sync()
        self.doc.write_text("Second.\n", encoding="utf-8")
        self.sync()

    def sync(self):
        return ym._sync_project_memory_namespace(self.root, "claude", NS, self.native)

    def recorded(self):
        return ym.load_watermark(self.root, "claude")["sync_versions"][NS][NOTE]

    def resolve_to_delivered_copy(self):
        delivered = self.doc.read_text(encoding="utf-8")
        self.diverge()
        return self.resolve(delivered)

    def test_edit_after_resolve_and_sync_keeps_one_head(self):
        resolved = self.resolve_to_delivered_copy()
        self.sync()
        self.assertEqual(self.recorded(), resolved)
        self.doc.write_text("Third.\n", encoding="utf-8")
        self.sync()
        self.assert_one_head("Third.")

    def test_edit_after_resolve_before_any_sync_keeps_one_head(self):
        self.resolve_to_delivered_copy()
        self.doc.write_text("Third.\n", encoding="utf-8")
        self.sync()
        self.assert_one_head("Third.")

    def test_removal_after_resolve_leaves_one_head(self):
        self.resolve_to_delivered_copy()
        self.sync()
        self.doc.unlink()
        self.sync()
        self.assertEqual([h["action"] for h in self.heads()], ["delete"])

    def publish_elsewhere(self, content):
        """Another writer's linear revision, not yet delivered to the native copy."""
        (ym.get_namespace_dir(self.root, NS) / NOTE).write_text(content, encoding="utf-8")
        ym.append_journal_entry(self.root, NS, NOTE, "note", "upsert", "grok", "elsewhere")

    def test_edit_after_two_identical_resolves_keeps_one_head(self):
        self.resolve_to_delivered_copy()
        self.resolve_to_delivered_copy()
        self.doc.write_text("Third.\n", encoding="utf-8")
        self.sync()
        self.assert_one_head("Third.")

    def test_edit_across_an_undelivered_revert_still_conflicts(self):
        delivered = self.doc.read_text(encoding="utf-8")
        self.publish_elsewhere("Changed.\n")
        self.publish_elsewhere(delivered)
        self.doc.write_text("Third.\n", encoding="utf-8")
        self.sync()
        self.assertEqual(len(self.heads()), 2)

    def test_edit_after_a_delivered_revert_keeps_one_head(self):
        delivered = self.doc.read_text(encoding="utf-8")
        self.publish_elsewhere("Changed.\n")
        self.publish_elsewhere(delivered)
        self.sync()
        self.doc.write_text("Third.\n", encoding="utf-8")
        self.sync()
        self.assert_one_head("Third.")

    def test_edit_beside_a_different_resolution_still_conflicts(self):
        self.diverge()
        self.resolve("Reviewed result.\n")
        self.doc.write_text("Third.\n", encoding="utf-8")
        self.sync()
        self.assertEqual(len(self.heads()), 2)


class NativeTree(Store):
    def setUp(self):
        super().setUp()
        self.native = self.base / "native"
        self.native.mkdir()
        self.doc = self.native / NOTE
        self.doc.write_text("First.\n", encoding="utf-8")
        self.sync()
        self.doc.write_text("Second.\n", encoding="utf-8")
        self.sync()
        (self.door,) = [p.name for p in ym.get_namespace_dir(self.root, NS).glob("native-*.md")]

    def sync(self):
        return ym._sync_native_tree(self.root, "zcode", NS, self.native, "memory",
                                    target_harness="all")

    def resolve_to_delivered_copy(self):
        delivered = (ym.get_namespace_dir(self.root, NS) / self.door).read_text(encoding="utf-8")
        self.diverge(filename=self.door)
        return self.resolve(delivered, filename=self.door)

    def test_edit_after_resolve_and_sync_keeps_one_head(self):
        resolved = self.resolve_to_delivered_copy()
        self.sync()
        (state,) = ym.load_watermark(self.root, "zcode")["native_documents"].values()
        self.assertEqual(state["delivered_version"], resolved)
        self.doc.write_text("Third.\n", encoding="utf-8")
        self.sync()
        self.assert_one_head("Third.", filename=self.door)

    def test_edit_after_resolve_before_any_sync_keeps_one_head(self):
        self.resolve_to_delivered_copy()
        self.doc.write_text("Third.\n", encoding="utf-8")
        self.sync()
        self.assert_one_head("Third.", filename=self.door)


class CloudMirror(Store):
    def setUp(self):
        super().setUp()
        self.native = self.base / "native"
        self.native.mkdir()
        for text in ("First.\n", "Second.\n"):
            (self.native / NOTE).write_text(text, encoding="utf-8")
            ym._sync_project_memory_namespace(self.root, "claude", NS, self.native)
        self.adapter = ym.CloudHarnessAdapter("dots")

    def check(self, sync):
        sync()
        delivered = (ym.get_namespace_dir(self.root, NS) / NOTE).read_text(encoding="utf-8")
        self.diverge()
        resolved = self.resolve(delivered)
        sync()
        self.assertEqual(ym.load_watermark(self.root, "dots")["sync_versions"][NS][NOTE], resolved)

    def test_single_namespace_pass_records_the_new_head(self):
        self.check(lambda: self.adapter.sync_namespace(self.root, "dots", NS))

    def test_pass_over_preread_records_records_the_new_head(self):
        self.check(lambda: ym._sync_cloud_harness(self.root, "dots", [NS]))


if __name__ == "__main__":
    unittest.main()
