#!/usr/bin/env python3
"""Tests for sequential native global-instruction updates and strict sync diagnostics."""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ygg-memory.py"


def load_module():
    spec = importlib.util.spec_from_file_location("ygg_memory_global_sync_parent", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def sync_stores(mod, a: Path, b: Path) -> None:
    ja, jb = mod.get_journal_path(a), mod.get_journal_path(b)
    ca = ja.read_text(encoding="utf-8") if ja.exists() else ""
    cb = jb.read_text(encoding="utf-8") if jb.exists() else ""
    mod._merge_journals(ja, cb)
    mod._merge_journals(jb, ca)
    for src, dst in ((a, b), (b, a)):
        src_obj, dst_obj = src / "objects", dst / "objects"
        if not src_obj.exists():
            continue
        for item in src_obj.rglob("*"):
            if item.is_file():
                target = dst_obj / item.relative_to(src_obj)
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(item.read_bytes())


def main() -> int:
    mod = load_module()
    failures: list[str] = []

    def check(label: str, cond: bool, detail: str = "") -> None:
        if cond:
            print(f"PASS: {label}")
        else:
            msg = f"FAIL: {label}" + (f" ({detail})" if detail else "")
            print(msg)
            failures.append(msg)

    door_name = "native-codex-global-instructions.md"

    with tempfile.TemporaryDirectory(prefix="ygg-global-sync-parent-") as td:
        tmp = Path(td)

        # 1. Two sequential stamps with identical-digest sibling imports converge cleanly.
        a, b = tmp / "seq_a", tmp / "seq_b"
        ia, ib = tmp / "seq_native_a" / "AGENTS.md", tmp / "seq_native_b" / "AGENTS.md"
        ia.parent.mkdir()
        ib.parent.mkdir()
        for store in (a, b):
            mod.get_namespace_dir(store, mod.GLOBAL_NAMESPACE)

        ia.write_text("# steer v0\n", encoding="utf-8")
        mod.sync_instruction_document(a, "codex", ia)
        sync_stores(mod, a, b)
        mod.materialize_store(b)
        mod.sync_instruction_document(b, "codex", ib)

        # Stamp 1 arrives on both stores before journal sync -> two raw heads, same digest.
        ia.write_text("# steer v1\n", encoding="utf-8")
        ib.write_text("# steer v1\n", encoding="utf-8")
        mod.sync_instruction_document(a, "codex", ia)
        mod.sync_instruction_document(b, "codex", ib)
        sync_stores(mod, a, b)
        r1a = mod.materialize_store(a)
        r1b = mod.materialize_store(b)
        check("stamp 1 coalesces with zero conflicts", r1a["conflicts"] == 0 and r1b["conflicts"] == 0, str((r1a, r1b)))

        # Stamp 2 lands sequentially on A after A refreshes from the merged journal.
        raw_v1 = mod.causal_heads_for(a, mod.GLOBAL_NAMESPACE, door_name, coalesce=False)
        check("stamp 1 created two raw sibling heads", len(raw_v1) == 2, str(len(raw_v1)))
        mod.sync_instruction_document(a, "codex", ia)
        ia.write_text("# steer v2\n", encoding="utf-8")
        mod.sync_instruction_document(a, "codex", ia)
        sync_stores(mod, a, b)
        r2a = mod.materialize_store(a)
        r2b = mod.materialize_store(b)
        heads_v2 = mod.causal_heads_for(a, mod.GLOBAL_NAMESPACE, door_name, coalesce=True)
        check("stamp 2 supersedes all identical-digest v1 siblings", r2a["conflicts"] == 0 and r2b["conflicts"] == 0, str((r2a, r2b)))
        check("stamp 2 leaves one semantic head", len(heads_v2) == 1, str(len(heads_v2)))

        # 2. Delayed import on a third store that skipped v1 and received v2 later.
        c = tmp / "seq_c"
        ic = tmp / "seq_native_c" / "AGENTS.md"
        ic.parent.mkdir()
        mod.get_namespace_dir(c, mod.GLOBAL_NAMESPACE)
        sync_stores(mod, a, c)
        mod.materialize_store(c)
        ic.write_text("# steer v2\n", encoding="utf-8")
        mod.sync_instruction_document(c, "codex", ic)
        # Stamp 3 lands on B (which also imports v2 first).
        mod.sync_instruction_document(b, "codex", ib)
        ib.write_text("# steer v3\n", encoding="utf-8")
        mod.sync_instruction_document(b, "codex", ib)
        sync_stores(mod, b, a)
        sync_stores(mod, b, c)
        r3a = mod.materialize_store(a)
        r3c = mod.materialize_store(c)
        check("delayed import plus stamp 3 converges cleanly", r3a["conflicts"] == 0 and r3c["conflicts"] == 0, str((r3a, r3c)))

        # 3. Genuine concurrent divergent edits stay conflicted.
        da, db = tmp / "div_a", tmp / "div_b"
        ida, idb = tmp / "div_native_a" / "AGENTS.md", tmp / "div_native_b" / "AGENTS.md"
        ida.parent.mkdir()
        idb.parent.mkdir()
        for store in (da, db):
            mod.get_namespace_dir(store, mod.GLOBAL_NAMESPACE)

        ida.write_text("# base\n", encoding="utf-8")
        mod.sync_instruction_document(da, "codex", ida)
        sync_stores(mod, da, db)
        mod.materialize_store(db)
        mod.sync_instruction_document(db, "codex", idb)

        # Identical v1 on both hosts.
        ida.write_text("# shared v1\n", encoding="utf-8")
        idb.write_text("# shared v1\n", encoding="utf-8")
        mod.sync_instruction_document(da, "codex", ida)
        mod.sync_instruction_document(db, "codex", idb)
        sync_stores(mod, da, db)
        mod.materialize_store(da)
        mod.materialize_store(db)
        mod.sync_instruction_document(da, "codex", ida)
        mod.sync_instruction_document(db, "codex", idb)

        # Divergent edits from v1.
        ida.write_text("# branch alpha\n", encoding="utf-8")
        idb.write_text("# branch beta\n", encoding="utf-8")
        mod.sync_instruction_document(da, "codex", ida)
        mod.sync_instruction_document(db, "codex", idb)
        sync_stores(mod, da, db)
        rdiv = mod.materialize_store(da)
        div_heads = mod.causal_heads_for(da, mod.GLOBAL_NAMESPACE, door_name, coalesce=True)
        expected_door = f"{mod.GLOBAL_NAMESPACE}/{door_name}"
        check("divergent concurrent edits keep conflict", rdiv["conflicts"] == 1, str(rdiv))
        check("divergent conflict leaves only the two divergent heads", len(div_heads) == 2, str(len(div_heads)))
        check("materialize_store reports conflict_doors", rdiv.get("conflict_doors") == [expected_door], str(rdiv))

        # 4. Strict cmd_sync stderr names the conflicted door and resolve hint.
        args = argparse.Namespace(
            root=str(da),
            harness="claude",
            ns="-sample-area",
            local_dir=str(tmp / "div_local"),
            fleet=False,
            mesh=None,
            quick=False,
            json=False,
        )
        stderr = io.StringIO()
        exit_code = None
        with contextlib.redirect_stderr(stderr):
            try:
                mod.cmd_sync(args)
            except SystemExit as exc:
                exit_code = exc.code
        err_text = stderr.getvalue()
        check("strict cmd_sync exits 2 on _global conflict", exit_code == 2, str(exit_code))
        check("strict cmd_sync stderr names conflicted door", expected_door in err_text, err_text)
        check(
            "strict cmd_sync stderr includes resolve hint",
            f"ygg-memory resolve --ns {mod.GLOBAL_NAMESPACE} --file {door_name} --using" in err_text,
            err_text,
        )

    if failures:
        print(f"\n{len(failures)} check(s) failed.")
        return 1
    print("\nALL CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
