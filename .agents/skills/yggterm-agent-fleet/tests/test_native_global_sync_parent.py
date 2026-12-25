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
            f"ygg-memory resolve --ns={mod.GLOBAL_NAMESPACE} --file {door_name} --using" in err_text,
            err_text,
        )

        # 5. Late-arriving duplicate copy of stamp 1 must not block unrelated work.
        la, lb = tmp / "late_a", tmp / "late_b"
        ila, ilb = tmp / "late_native_a" / "AGENTS.md", tmp / "late_native_b" / "AGENTS.md"
        ila.parent.mkdir()
        ilb.parent.mkdir()
        for store in (la, lb):
            mod.get_namespace_dir(store, mod.GLOBAL_NAMESPACE)

        # Stamp 1 arrives on both stores independently (no journal sync yet).
        ila.write_text("# steer v1\n", encoding="utf-8")
        ilb.write_text("# steer v1\n", encoding="utf-8")
        mod.sync_instruction_document(la, "codex", ila)
        mod.sync_instruction_document(lb, "codex", ilb)

        # Stamp 2 is published on A before B's v1 journal entry is ever imported.
        ila.write_text("# steer v2\n", encoding="utf-8")
        mod.sync_instruction_document(la, "codex", ila)

        # Now B's late v1 journal arrives on A.
        sync_stores(mod, la, lb)
        rlate_a = mod.materialize_store(la)
        rlate_b = mod.materialize_store(lb)
        late_heads = mod.causal_heads_for(la, mod.GLOBAL_NAMESPACE, door_name, coalesce=True)
        check("late duplicate stamp 1 converges with zero conflicts", rlate_a["conflicts"] == 0 and rlate_b["conflicts"] == 0, str((rlate_a, rlate_b)))
        check("late duplicate stamp 1 leaves only stamp 2 head", len(late_heads) == 1, str(len(late_heads)))

        # Unrelated strict project sync must exit 0.
        late_args = argparse.Namespace(
            root=str(la),
            harness="claude",
            ns="-unrelated-project",
            local_dir=str(tmp / "late_local"),
            fleet=False,
            mesh=None,
            quick=False,
            json=False,
        )
        late_out = io.StringIO()
        late_err = io.StringIO()
        late_exit = 0
        with contextlib.redirect_stdout(late_out), contextlib.redirect_stderr(late_err):
            try:
                mod.cmd_sync(late_args)
            except SystemExit as exc:
                late_exit = exc.code
        check("strict cmd_sync for unrelated project succeeds after late stamp 1", late_exit == 0, f"exit={late_exit} stderr={late_err.getvalue()}")

        # 6. Chained multi-stamp lag (v0 -> v1 -> v2 on A, independent v0 -> v1 arriving late from B).
        ma, mb = tmp / "chain_a", tmp / "chain_b"
        ima, imb = tmp / "chain_native_a" / "AGENTS.md", tmp / "chain_native_b" / "AGENTS.md"
        ima.parent.mkdir()
        imb.parent.mkdir()
        for store in (ma, mb):
            mod.get_namespace_dir(store, mod.GLOBAL_NAMESPACE)

        ima.write_text("# chain v0\n", encoding="utf-8")
        imb.write_text("# chain v0\n", encoding="utf-8")
        mod.sync_instruction_document(ma, "codex", ima)
        mod.sync_instruction_document(mb, "codex", imb)

        ima.write_text("# chain v1\n", encoding="utf-8")
        imb.write_text("# chain v1\n", encoding="utf-8")
        mod.sync_instruction_document(ma, "codex", ima)
        mod.sync_instruction_document(mb, "codex", imb)

        ima.write_text("# chain v2\n", encoding="utf-8")
        mod.sync_instruction_document(ma, "codex", ima)

        sync_stores(mod, ma, mb)
        rchain_a = mod.materialize_store(ma)
        rchain_b = mod.materialize_store(mb)
        check("chained late duplicate stamps converge cleanly", rchain_a["conflicts"] == 0 and rchain_b["conflicts"] == 0, str((rchain_a, rchain_b)))

        # 7. A revert (A -> B -> A) must NOT collapse with an earlier A and hide a conflict.
        ra, rb = tmp / "rev_a", tmp / "rev_b"
        ira, irb = tmp / "rev_native_a" / "AGENTS.md", tmp / "rev_native_b" / "AGENTS.md"
        ira.parent.mkdir()
        irb.parent.mkdir()
        for store in (ra, rb):
            mod.get_namespace_dir(store, mod.GLOBAL_NAMESPACE)

        ira.write_text("# state A\n", encoding="utf-8")
        mod.sync_instruction_document(ra, "codex", ira)
        sync_stores(mod, ra, rb)
        mod.materialize_store(rb)
        mod.sync_instruction_document(rb, "codex", irb)

        # A publishes B, then reverts back to A.
        ira.write_text("# state B\n", encoding="utf-8")
        mod.sync_instruction_document(ra, "codex", ira)
        ira.write_text("# state A\n", encoding="utf-8")
        mod.sync_instruction_document(ra, "codex", ira)

        # B imports the revert journal before publishing its pending edit from original A.
        sync_stores(mod, ra, rb)
        irb.write_text("# peer edit from original A\n", encoding="utf-8")
        mod.sync_instruction_document(rb, "codex", irb)

        sync_stores(mod, ra, rb)
        rrev_a = mod.materialize_store(ra)
        rrev_b = mod.materialize_store(rb)
        rev_heads = mod.causal_heads_for(ra, mod.GLOBAL_NAMESPACE, door_name, coalesce=True)
        check("revert vs concurrent edit from original A keeps conflict", rrev_a["conflicts"] == 1 and rrev_b["conflicts"] == 1, str((rrev_a, rrev_b)))
        check("revert conflict keeps both heads", len(rev_heads) == 2, str(len(rev_heads)))

        # 8. Peer that skips a stamp (v0 -> v1 -> v2 on A, v0 -> v2 on B) then A stamps v3.
        sa, sb = tmp / "skip_a", tmp / "skip_b"
        isa, isb = tmp / "skip_native_a" / "AGENTS.md", tmp / "skip_native_b" / "AGENTS.md"
        isa.parent.mkdir()
        isb.parent.mkdir()
        for store in (sa, sb):
            mod.get_namespace_dir(store, mod.GLOBAL_NAMESPACE)

        isa.write_text("# skip v0\n", encoding="utf-8")
        mod.sync_instruction_document(sa, "codex", isa)
        sync_stores(mod, sa, sb)
        mod.materialize_store(sb)
        mod.sync_instruction_document(sb, "codex", isb)

        isa.write_text("# skip v1\n", encoding="utf-8")
        mod.sync_instruction_document(sa, "codex", isa)
        isa.write_text("# skip v2\n", encoding="utf-8")
        mod.sync_instruction_document(sa, "codex", isa)

        isb.write_text("# skip v2\n", encoding="utf-8")
        mod.sync_instruction_document(sb, "codex", isb)

        sync_stores(mod, sa, sb)
        rskip_m = mod.materialize_store(sa)
        check("skipped-stamp peer merges cleanly at v2", rskip_m["conflicts"] == 0, str(rskip_m))

        mod.sync_instruction_document(sa, "codex", isa)
        isa.write_text("# skip v3\n", encoding="utf-8")
        mod.sync_instruction_document(sa, "codex", isa)
        sync_stores(mod, sa, sb)
        rskip_a = mod.materialize_store(sa)
        rskip_b = mod.materialize_store(sb)
        skip_heads = mod.causal_heads_for(sa, mod.GLOBAL_NAMESPACE, door_name, coalesce=True)
        check("skipped-stamp peer stays clean after next stamp v3", rskip_a["conflicts"] == 0 and rskip_b["conflicts"] == 0, str((rskip_a, rskip_b)))
        check("skipped-stamp peer leaves one semantic head after v3", len(skip_heads) == 1, str(len(skip_heads)))

        # 9. New peer whose first import is v1 while existing store has v0 -> v1, then v2.
        na, nb = tmp / "new_a", tmp / "new_b"
        ina, inb = tmp / "new_native_a" / "AGENTS.md", tmp / "new_native_b" / "AGENTS.md"
        ina.parent.mkdir()
        inb.parent.mkdir()
        for store in (na, nb):
            mod.get_namespace_dir(store, mod.GLOBAL_NAMESPACE)

        ina.write_text("# new v0\n", encoding="utf-8")
        mod.sync_instruction_document(na, "codex", ina)
        ina.write_text("# new v1\n", encoding="utf-8")
        mod.sync_instruction_document(na, "codex", ina)

        inb.write_text("# new v1\n", encoding="utf-8")
        mod.sync_instruction_document(nb, "codex", inb)

        sync_stores(mod, na, nb)
        mod.materialize_store(na)
        mod.sync_instruction_document(na, "codex", ina)
        ina.write_text("# new v2\n", encoding="utf-8")
        mod.sync_instruction_document(na, "codex", ina)
        sync_stores(mod, na, nb)
        rnew_a = mod.materialize_store(na)
        rnew_b = mod.materialize_store(nb)
        check("fresh peer first-import v1 stays clean after v2", rnew_a["conflicts"] == 0 and rnew_b["conflicts"] == 0, str((rnew_a, rnew_b)))

        # 10. Late arrival of skipped-ahead v2 (v0 -> v2) after A has reached v3.
        ta, tb = tmp / "late_skip_a", tmp / "late_skip_b"
        ita, itb = tmp / "late_skip_native_a" / "AGENTS.md", tmp / "late_skip_native_b" / "AGENTS.md"
        ita.parent.mkdir()
        itb.parent.mkdir()
        for store in (ta, tb):
            mod.get_namespace_dir(store, mod.GLOBAL_NAMESPACE)

        ita.write_text("# late-skip v0\n", encoding="utf-8")
        mod.sync_instruction_document(ta, "codex", ita)
        sync_stores(mod, ta, tb)
        mod.materialize_store(tb)
        mod.sync_instruction_document(tb, "codex", itb)

        ita.write_text("# late-skip v1\n", encoding="utf-8")
        mod.sync_instruction_document(ta, "codex", ita)
        ita.write_text("# late-skip v2\n", encoding="utf-8")
        mod.sync_instruction_document(ta, "codex", ita)
        ita.write_text("# late-skip v3\n", encoding="utf-8")
        mod.sync_instruction_document(ta, "codex", ita)

        # B jumps from v0 straight to v2 and arrives only after A reached v3.
        itb.write_text("# late-skip v2\n", encoding="utf-8")
        mod.sync_instruction_document(tb, "codex", itb)

        sync_stores(mod, ta, tb)
        rlskip_a = mod.materialize_store(ta)
        rlskip_b = mod.materialize_store(tb)
        lskip_heads = mod.causal_heads_for(ta, mod.GLOBAL_NAMESPACE, door_name, coalesce=True)
        check("late skipped-ahead v2 after v3 converges cleanly", rlskip_a["conflicts"] == 0 and rlskip_b["conflicts"] == 0, str((rlskip_a, rlskip_b)))
        check("late skipped-ahead v2 after v3 leaves only v3 head", len(lskip_heads) == 1, str(len(lskip_heads)))

        # 11. Late copy of original content arriving after a revert (A -> B -> A vs independent A').
        qa, qb = tmp / "rev_late_a", tmp / "rev_late_b"
        iqa, iqb = tmp / "rev_late_native_a" / "AGENTS.md", tmp / "rev_late_native_b" / "AGENTS.md"
        iqa.parent.mkdir()
        iqb.parent.mkdir()
        for store in (qa, qb):
            mod.get_namespace_dir(store, mod.GLOBAL_NAMESPACE)

        iqa.write_text("# orig A\n", encoding="utf-8")
        mod.sync_instruction_document(qa, "codex", iqa)
        iqa.write_text("# mid B\n", encoding="utf-8")
        mod.sync_instruction_document(qa, "codex", iqa)
        iqa.write_text("# orig A\n", encoding="utf-8")
        mod.sync_instruction_document(qa, "codex", iqa)

        # Independent copy of original A on B arrives after A has reverted back to A.
        iqb.write_text("# orig A\n", encoding="utf-8")
        mod.sync_instruction_document(qb, "codex", iqb)

        sync_stores(mod, qa, qb)
        rrl_a = mod.materialize_store(qa)
        rrl_b = mod.materialize_store(qb)
        rrl_heads = mod.causal_heads_for(qa, mod.GLOBAL_NAMESPACE, door_name, coalesce=True)
        check("late copy of original content after revert converges cleanly", rrl_a["conflicts"] == 0 and rrl_b["conflicts"] == 0, str((rrl_a, rrl_b)))
        check("late copy of original content after revert leaves one head", len(rrl_heads) == 1, str(len(rrl_heads)))

        # 12. Resolution hint for dash-prefixed project namespace works when executed verbatim.
        pa = tmp / "proj_a"
        p_ns = "-other-project"
        p_file = "note.md"
        p_dir = mod.get_namespace_dir(pa, p_ns)
        (p_dir / p_file).write_text("base\n", encoding="utf-8")
        v_base = mod.append_journal_entry(pa, p_ns, p_file, "note", "upsert", "claude", "base", base_version=None)["version_id"]
        (p_dir / p_file).write_text("head one\n", encoding="utf-8")
        mod.append_journal_entry(pa, p_ns, p_file, "note", "upsert", "claude", "one", base_version=v_base)
        (p_dir / p_file).write_text("head two\n", encoding="utf-8")
        mod.append_journal_entry(pa, p_ns, p_file, "note", "upsert", "claude", "two", base_version=v_base)
        mod.materialize_store(pa)

        p_args = argparse.Namespace(
            root=str(pa),
            harness="claude",
            ns=p_ns,
            local_dir=str(tmp / "proj_local"),
            fleet=False,
            mesh=None,
            quick=False,
            json=False,
        )
        p_err = io.StringIO()
        p_exit = None
        with contextlib.redirect_stderr(p_err):
            try:
                mod.cmd_sync(p_args)
            except SystemExit as exc:
                p_exit = exc.code
        p_err_text = p_err.getvalue()
        expected_hint = f"ygg-memory resolve --ns={p_ns} --file {p_file} --using"
        check("dash-prefixed project hint uses --ns=", p_exit == 2 and expected_hint in p_err_text, p_err_text)

        merged = tmp / "merged.md"
        merged.write_text("merged\n", encoding="utf-8")
        import subprocess
        res = subprocess.run(
            [sys.executable, str(SCRIPT), "--root", str(pa), "resolve", f"--ns={p_ns}", "--file", p_file, "--using", str(merged)],
            capture_output=True,
            text=True,
            check=False,
        )
        check("resolve hint command with --ns= exits 0", res.returncode == 0, f"rc={res.returncode} stderr={res.stderr}")

        # 13. Restored version after a local draft stays conflicted and keeps B's copy.
        va, vb = tmp / "restore_a", tmp / "restore_b"
        iva, ivb = tmp / "restore_native_a" / "AGENTS.md", tmp / "restore_native_b" / "AGENTS.md"
        iva.parent.mkdir()
        ivb.parent.mkdir()
        for store in (va, vb):
            mod.get_namespace_dir(store, mod.GLOBAL_NAMESPACE)

        iva.write_text("# restore v1\n", encoding="utf-8")
        ivb.write_text("# restore v1\n", encoding="utf-8")
        mod.sync_instruction_document(va, "codex", iva)
        mod.sync_instruction_document(vb, "codex", ivb)

        # A moves to v2.
        iva.write_text("# restore v2\n", encoding="utf-8")
        mod.sync_instruction_document(va, "codex", iva)

        # B edits a local draft, then restores v1.
        ivb.write_text("# restore local draft\n", encoding="utf-8")
        mod.sync_instruction_document(vb, "codex", ivb)
        ivb.write_text("# restore v1\n", encoding="utf-8")
        mod.sync_instruction_document(vb, "codex", ivb)

        sync_stores(mod, va, vb)
        rres_a = mod.materialize_store(va)
        rres_b = mod.materialize_store(vb)
        res_heads = mod.causal_heads_for(vb, mod.GLOBAL_NAMESPACE, door_name, coalesce=True)
        check("restored version after draft keeps conflict", rres_a["conflicts"] == 1 and rres_b["conflicts"] == 1, str((rres_a, rres_b)))
        check("restored version after draft keeps both heads", len(res_heads) == 2, str(len(res_heads)))
        b_shared = mod.get_namespace_dir(vb, mod.GLOBAL_NAMESPACE) / door_name
        check("restored version does not overwrite B's shared copy with v2", "# restore v1\n" in b_shared.read_text(encoding="utf-8"), b_shared.read_text(encoding="utf-8"))

        # 14. Swap (A: X -> Y while B: Y -> X) keeps conflict and both heads.
        wa, wb = tmp / "swap_a", tmp / "swap_b"
        iwa, iwb = tmp / "swap_native_a" / "AGENTS.md", tmp / "swap_native_b" / "AGENTS.md"
        iwa.parent.mkdir()
        iwb.parent.mkdir()
        for store in (wa, wb):
            mod.get_namespace_dir(store, mod.GLOBAL_NAMESPACE)

        iwa.write_text("# swap X\n", encoding="utf-8")
        iwb.write_text("# swap Y\n", encoding="utf-8")
        mod.sync_instruction_document(wa, "codex", iwa)
        mod.sync_instruction_document(wb, "codex", iwb)

        iwa.write_text("# swap Y\n", encoding="utf-8")
        iwb.write_text("# swap X\n", encoding="utf-8")
        mod.sync_instruction_document(wa, "codex", iwa)
        mod.sync_instruction_document(wb, "codex", iwb)

        sync_stores(mod, wa, wb)
        rswap_a = mod.materialize_store(wa)
        rswap_b = mod.materialize_store(wb)
        swap_heads = mod.causal_heads_for(wa, mod.GLOBAL_NAMESPACE, door_name, coalesce=True)
        check("swap X->Y vs Y->X keeps conflict", rswap_a["conflicts"] == 1 and rswap_b["conflicts"] == 1, str((rswap_a, rswap_b)))
        check("swap X->Y vs Y->X keeps both heads", len(swap_heads) == 2, str(len(swap_heads)))

        # 15. Both stamp v1 then v2, and B rolls back to v1 -> keeps conflict and both heads.
        ba, bb = tmp / "rollback_a", tmp / "rollback_b"
        iba, ibb = tmp / "rollback_native_a" / "AGENTS.md", tmp / "rollback_native_b" / "AGENTS.md"
        iba.parent.mkdir()
        ibb.parent.mkdir()
        for store in (ba, bb):
            mod.get_namespace_dir(store, mod.GLOBAL_NAMESPACE)

        iba.write_text("# rb v1\n", encoding="utf-8")
        ibb.write_text("# rb v1\n", encoding="utf-8")
        mod.sync_instruction_document(ba, "codex", iba)
        mod.sync_instruction_document(bb, "codex", ibb)

        iba.write_text("# rb v2\n", encoding="utf-8")
        ibb.write_text("# rb v2\n", encoding="utf-8")
        mod.sync_instruction_document(ba, "codex", iba)
        mod.sync_instruction_document(bb, "codex", ibb)

        ibb.write_text("# rb v1\n", encoding="utf-8")
        mod.sync_instruction_document(bb, "codex", ibb)

        sync_stores(mod, ba, bb)
        rrb_a = mod.materialize_store(ba)
        rrb_b = mod.materialize_store(bb)
        rb_heads = mod.causal_heads_for(ba, mod.GLOBAL_NAMESPACE, door_name, coalesce=True)
        check("rollback to v1 after both stamped v2 keeps conflict", rrb_a["conflicts"] == 1 and rrb_b["conflicts"] == 1, str((rrb_a, rrb_b)))
        check("rollback to v1 keeps both heads", len(rb_heads) == 2, str(len(rb_heads)))

        # 16. Identical-content resolve and upsert events coalesce to one head (never drop both).
        ea = tmp / "eq_action"
        e_ns = mod.GLOBAL_NAMESPACE
        e_file = "native-resolve-upsert.md"
        e_dir = mod.get_namespace_dir(ea, e_ns)
        (e_dir / e_file).write_text("same body\n", encoding="utf-8")
        u_old = mod.append_journal_entry(ea, e_ns, e_file, "note", "upsert", "claude", "u1", base_version=None)["version_id"]
        r_old = mod.append_journal_entry(ea, e_ns, e_file, "note", "resolve", "claude", "r1", base_version=None)["version_id"]
        (e_dir / e_file).write_text("middle body\n", encoding="utf-8")
        mid = mod.append_journal_entry(ea, e_ns, e_file, "note", "upsert", "claude", "mid", base_versions=[u_old, r_old])["version_id"]
        (e_dir / e_file).write_text("same body\n", encoding="utf-8")
        mod.append_journal_entry(ea, e_ns, e_file, "note", "resolve", "claude", "r2", base_version=mid)
        mod.append_journal_entry(ea, e_ns, e_file, "note", "upsert", "claude", "u2", base_version=mid)
        eq_heads = mod.causal_heads_for(ea, e_ns, e_file, coalesce=True)
        check("resolve and upsert with identical content keep one head", len(eq_heads) == 1, str(len(eq_heads)))

    if failures:
        print(f"\n{len(failures)} check(s) failed.")
        return 1
    print("\nALL CHECKS PASSED.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
