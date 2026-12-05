#!/usr/bin/env python3
"""Unit tests for cloud harness memory mirror support in ygg-memory.py."""

import hashlib
import importlib.util
import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
YGG_MEMORY_SCRIPT = HERE.parent / "ygg-memory.py"

FAILURES = []


def check(name, ok, detail=""):
    print(f"{'ok  ' if ok else 'FAIL'}  {name}{('  — ' + detail) if detail and not ok else ''}")
    if not ok:
        FAILURES.append(name)


def load_module(script_path):
    spec = importlib.util.spec_from_file_location("ygg_memory", str(script_path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _publish_door(mod, root: Path, tmp_root: Path, ns: str, fname: str, content: str, harness: str = "claude", target: str = None):
    src = tmp_root / fname
    src.write_text(content, encoding="utf-8")

    class ArgsPublish:
        pass

    args = ArgsPublish()
    args.root = str(root)
    args.harness = harness
    args.ns = ns
    args.file = str(src)
    args.kind = None
    args.summary = None
    args.target_harness = target
    args.as_name = None
    args.dest = None
    args.json = True
    mod.cmd_publish(args)


def _delete_door(mod, root: Path, ns: str, fname: str, harness: str = "claude"):
    class ArgsDelete:
        pass

    args = ArgsDelete()
    args.root = str(root)
    args.harness = harness
    args.ns = ns
    args.file = fname
    args.json = True
    mod.cmd_delete(args)


def _sync_ns(mod, root: Path, harness: str, ns: str):
    class ArgsSync:
        pass

    args = ArgsSync()
    args.root = str(root)
    args.harness = harness
    args.ns = ns
    args.fleet = False
    args.quick = False
    args.mesh = None
    args.local_dir = None
    args.json = True
    mod.cmd_sync(args)


def _sync_all(mod, root: Path, harness: str):
    class ArgsSyncAll:
        pass

    args = ArgsSyncAll()
    args.root = str(root)
    args.harness = harness
    args.ns = None
    args.all = True
    args.local_dir = None
    args.json = True
    mod.cmd_sync_harness(args)


def test_review_regressions(mod, tmp_root):
    import json
    import types

    for reverse in (False, True):
        root = tmp_root / ("concurrent-reversed" if reverse else "concurrent-forward")
        door = root / "namespaces/-union/note.md"
        door.parent.mkdir(parents=True)
        door.write_text("# shared\n", encoding="utf-8")
        for target in ("all", "codex"):
            mod.append_journal_entry(root, "-union", "note.md", "note", "create", "claude", "example", target_harness=target, base_version=None)
        read_records = mod.read_journal_entries
        sync_namespace = mod.CloudHarnessAdapter.sync_namespace
        mod.read_journal_entries = lambda *a, **kw: list(reversed(read_records(*a, **kw))) if reverse else read_records(*a, **kw)
        try:
            mod.CloudHarnessAdapter.sync_namespace = lambda *a, **kw: (0, 0, 0)
            missing = mod._sync_cloud_harness(root, "dots", namespaces={"-union"})
            mod.CloudHarnessAdapter.sync_namespace = sync_namespace
            result = mod._sync_cloud_harness(root, "dots", namespaces={"-union"})
            mirror = root / "mirrors/dots/-union/note.md"
            check("concurrent target union " + str(reverse), missing["status"] == "error" and result["status"] == "ok" and mirror.is_file() and mirror.read_text() == "# shared\n" and not mod.unseen_journal_entries(root, mod.load_watermark(root, "dots"), "-union", "dots"))
        finally:
            mod.read_journal_entries = read_records
            mod.CloudHarnessAdapter.sync_namespace = sync_namespace

    root = tmp_root / "review-causal-order"
    _publish_door(mod, root, tmp_root, "-order", "note.md", "# first\n", target="codex")
    _publish_door(mod, root, tmp_root, "-order", "note.md", "# second\n")
    read_records = mod.read_journal_entries
    sync_namespace = mod.CloudHarnessAdapter.sync_namespace
    mod.read_journal_entries = lambda *a, **kw: list(reversed(read_records(*a, **kw)))
    mod.CloudHarnessAdapter.sync_namespace = lambda *a, **kw: (0, 0, 0)
    try:
        result = mod._sync_cloud_harness(root, "dots", namespaces={"-order"})
        pending = mod.unseen_journal_entries(root, mod.load_watermark(root, "dots"), "-order", "dots")
        check("reversed journal validates causal target before acknowledgement", "-order" in result["failed_namespaces"] and bool(pending))
    finally:
        mod.read_journal_entries = read_records
        mod.CloudHarnessAdapter.sync_namespace = sync_namespace

    for variant in ("forged", "leaf-link", "parent-link"):
        root = tmp_root / ("review-object-" + variant)
        _publish_door(mod, root, tmp_root, "-object", "note.md", "# original\n")
        record = next(r for r in mod.read_journal_entries(root, namespace="-object") if r.get("file") == "note.md")
        obj = mod.object_path(root, record["digest"])
        obj.unlink()
        if variant == "forged":
            obj.write_text("# forged\n")
        elif variant == "leaf-link":
            outside = tmp_root / "object-outside"
            outside.write_text("# original\n")
            obj.symlink_to(outside)
        else:
            outside = tmp_root / "object-dir-outside"
            outside.mkdir()
            (outside / obj.name).write_text("# original\n")
            obj.parent.rmdir()
            obj.parent.symlink_to(outside, target_is_directory=True)
        (root / "namespaces/-object/note.md").unlink()
        try:
            result = mod._sync_cloud_harness(root, "dots", namespaces={"-object"})
            refused = "-object" in result["failed_namespaces"]
        except (OSError, ValueError):
            refused = True
        check("object " + variant + " refused on recovery", refused and not (root / "namespaces/-object/note.md").exists())

    root = tmp_root / "review-cases"
    for ns, name in (("-legacy", "old.md"), ("-index", "MEMORY.md")):
        record = mod.append_journal_entry(root, ns, name, "note", "create", "claude", "example")
        if ns == "-legacy":
            path = mod.get_journal_path(root)
            rows = [json.loads(line) for line in path.read_text().splitlines()]
            rows[-1].pop("version_id", None)
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    result = mod._sync_cloud_harness(root, "dots")
    watermark = mod.load_watermark(root, "dots")
    for ns in ("-legacy", "-index"):
        check(ns + " absent door remains pending", ns in result["failed_namespaces"] and bool(mod.unseen_journal_entries(root, watermark, ns, "dots")))

    root = tmp_root / "review-symlink"
    _publish_door(mod, root, tmp_root, "-linked", "note.md", "# original\n")
    outside = tmp_root / "outside-review"
    outside.mkdir()
    (outside / "note.md").write_text("# untouched\n")
    shutil.rmtree(root / "namespaces" / "-linked")
    (root / "namespaces" / "-linked").symlink_to(outside, target_is_directory=True)
    try:
        mod._sync_cloud_harness(root, "dots")
    except (OSError, ValueError):
        pass
    check("journal discovery does not materialize symlink namespace", (outside / "note.md").read_text() == "# untouched\n")

    root = tmp_root / "review-target"
    _publish_door(mod, root, tmp_root, "-target", "note.md", "# scoped\n", target="codex")
    mod._sync_cloud_harness(root, "dots")
    check("journal target prevents existing door mirror exposure", not (root / "mirrors/dots/-target/note.md").exists())
    shutil.rmtree(root / "namespaces")
    mod._sync_cloud_harness(root, "dots")
    check("journal target prevents recovered mirror exposure", not (root / "mirrors/dots/-target/note.md").exists())

    root = tmp_root / "review-ack"
    for ns in ("-one", "-two"):
        mod.append_journal_entry(root, ns, "note.md", "note", "create", "claude", "example")
    path = mod.get_journal_path(root)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for row in rows:
        row.pop("event_id", None)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    wm = mod.load_watermark(root, "dots")
    wm["seen_legacy_seq"] = {"-one": 0}
    mod.save_watermark(root, wm)
    mod.cmd_ack(types.SimpleNamespace(root=str(root), harness="dots", ns="-one", all=True, json=True, files=None))
    wm = mod.load_watermark(root, "dots")
    check("manual ack advances requested legacy namespace", not mod.unseen_journal_entries(root, wm, "-one", "dots"))
    check("manual ack preserves unrelated legacy namespace", bool(mod.unseen_journal_entries(root, wm, "-two", "dots")))

    root = tmp_root / "review-scans"
    for i in range(6):
        _publish_door(mod, root, tmp_root, f"-case-{i}", "note.md", "# example\n")
    shutil.rmtree(root / "namespaces")
    original = mod.read_journal_entries
    calls = []
    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    mod.read_journal_entries = counted
    try:
        mod._sync_cloud_harness(root, "dots")
    finally:
        mod.read_journal_entries = original
    check("cloud pass reads journal once", len(calls) == 1, str(len(calls)))

    root = tmp_root / "review-parent-link"
    _publish_door(mod, root, tmp_root, "-linked", "note.md", "# source\n")
    outside = tmp_root / "outside-parent"
    outside.mkdir()
    (outside / "-linked").mkdir()
    (outside / "-linked" / "note.md").write_text("# untouched\n")
    shutil.rmtree(root / "namespaces")
    (root / "namespaces").symlink_to(outside, target_is_directory=True)
    try:
        mod._sync_cloud_harness(root, "dots")
    except (OSError, ValueError):
        pass
    check("parent symlink cannot redirect recovery", (outside / "-linked" / "note.md").read_text() == "# untouched\n")

    root = tmp_root / "review-nested-link"
    door = root / "namespaces/-linked/sub/note.md"
    door.parent.mkdir(parents=True)
    door.write_text("# original\n")
    mod.append_journal_entry(root, "-linked", "sub/note.md", "note", "create", "claude", "example")
    outside = tmp_root / "outside-nested"
    outside.mkdir()
    (outside / "note.md").write_text("# untouched\n")
    shutil.rmtree(door.parent)
    door.parent.symlink_to(outside, target_is_directory=True)
    try:
        mod._sync_cloud_harness(root, "dots")
    except (OSError, ValueError):
        pass
    check("nested symlink cannot redirect recovery", (outside / "note.md").read_text() == "# untouched\n")

    root = tmp_root / "review-swap-link"
    door = root / "namespaces/-linked/sub/note.md"
    door.parent.mkdir(parents=True)
    door.write_text("# original\n")
    mod.append_journal_entry(root, "-linked", "sub/note.md", "note", "create", "claude", "example")
    outside = tmp_root / "outside-swap"
    outside.mkdir()
    (outside / "note.md").write_text("# untouched\n")
    original_walk = mod._walk_dir_chain_nofollow
    swapped = []
    def swap_before_walk(base_fd, parts, **kwargs):
        if parts == ("namespaces", "-linked", "sub") and not swapped:
            door.parent.rename(door.parent.with_name("held"))
            door.parent.symlink_to(outside, target_is_directory=True)
            swapped.append(True)
        return original_walk(base_fd, parts, **kwargs)
    mod._walk_dir_chain_nofollow = swap_before_walk
    refused = False
    try:
        mod._sync_cloud_harness(root, "dots")
    except (OSError, ValueError):
        refused = True
    finally:
        mod._walk_dir_chain_nofollow = original_walk
    check("directory swap is refused", bool(swapped) and refused and (outside / "note.md").read_text() == "# untouched\n")

    root = tmp_root / "review-conflict-link"
    door = root / "namespaces/-linked/note.md"
    door.parent.mkdir(parents=True)
    door.write_text("# original\n")
    mod.append_journal_entry(root, "-linked", "note.md", "note", "create", "claude", "example")
    outside = tmp_root / "outside-conflict"
    outside.mkdir()
    (outside / "sentinel").write_text("# untouched\n")
    root.joinpath("conflicts").symlink_to(outside, target_is_directory=True)
    refused = False
    try:
        mod._sync_cloud_harness(root, "dots")
    except (OSError, ValueError):
        refused = True
    check("conflict parent symlink is refused", refused and (outside / "sentinel").read_text() == "# untouched\n" and len(list(outside.iterdir())) == 1)

    root = tmp_root / "review-retarget"
    _publish_door(mod, root, tmp_root, "-scope", "note.md", "# shared\n")
    mod._sync_cloud_harness(root, "dots")
    _publish_door(mod, root, tmp_root, "-scope", "note.md", "# private\n", target="codex")
    first = mod._sync_cloud_harness(root, "dots")
    second = mod._sync_cloud_harness(root, "dots")
    check("retarget removal and later sync succeed", first["status"] == second["status"] == "ok" and not (root / "mirrors/dots/-scope/note.md").exists())

    root = tmp_root / "review-index-edit"
    _publish_door(mod, root, tmp_root, "-index", "MEMORY.md", "# historical\n")
    index = root / "namespaces/-index/MEMORY.md"
    index.write_text("# current\n")
    result = mod._sync_cloud_harness(root, "dots")
    check("edited index mirrors and passes gate", result["status"] == "ok" and (root / "mirrors/dots/-index/MEMORY.md").read_text() == "# current\n")

    root = tmp_root / "review-ack-index"
    for i in range(5):
        _publish_door(mod, root, tmp_root, f"-indexed-{i}", "note.md", "# example\n")
    original_ack = mod._ack_from_records
    sizes = []
    def measured(records, watermark, namespace, harness):
        sizes.append((namespace, len(records), all(r.get("ns") == namespace for r in records)))
        return original_ack(records, watermark, namespace, harness)
    mod._ack_from_records = measured
    try:
        mod._sync_cloud_harness(root, "dots")
    finally:
        mod._ack_from_records = original_ack
    check("ack uses namespace indexed snapshot", len(sizes) == 5 and all(item[2] for item in sizes), str(sizes))

    import threading
    import time
    root = tmp_root / "review-fairness"
    holder = mod._flock_open(root / ".ygg-memory.lock")
    order = []
    def writer():
        lock = mod._flock_open_writer(root)
        order.append("writer")
        mod._flock_close(lock)
    def sync():
        lock = mod._flock_open(root / ".ygg-memory.lock", timeout_seconds=3)
        order.append("sync")
        mod._flock_close(lock)
    thread = threading.Thread(target=writer)
    thread.start()
    time.sleep(0.1)
    follower = threading.Thread(target=sync)
    follower.start()
    time.sleep(0.1)
    mod._flock_close(holder)
    thread.join(4)
    follower.join(4)
    check("waiting writer precedes later sync", order == ["writer", "sync"], str(order))
    old = os.environ.get("YGG_MEMORY_WRITER_LOCK_WAIT")
    os.environ["YGG_MEMORY_WRITER_LOCK_WAIT"] = "inf"
    try:
        try:
            mod._writer_lock_timeout()
        except ValueError:
            refused = True
        else:
            refused = False
        check("infinite writer timeout refused", refused)
    finally:
        if old is None:
            os.environ.pop("YGG_MEMORY_WRITER_LOCK_WAIT", None)
        else:
            os.environ["YGG_MEMORY_WRITER_LOCK_WAIT"] = old


def run_tests():
    mod = load_module(YGG_MEMORY_SCRIPT)
    mod._run_fleet_sync = lambda *args, **kwargs: None
    tmp_root = Path(tempfile.mkdtemp(prefix="ygg-mem-cloud-test-"))

    try:
        root = tmp_root / "memory"
        ns_alpha = "-test-proj-alpha"
        ns_beta = "-test-proj-beta"

        # 1. Built-in cloud harness registry and normalization
        check("dots in built-in cloud harnesses", "dots" in mod.get_cloud_harnesses(root))
        check("normalize_harness_name accepts Dots", mod.normalize_harness_name("Dots", root=root) == "dots")
        adapter = mod.get_harness_adapter("dots", root=root)
        check("get_harness_adapter returns CloudHarnessAdapter for dots", isinstance(adapter, mod.CloudHarnessAdapter))

        # 2. Unregistered unknown name is rejected with the existing error
        rejected = False
        err_msg = ""
        try:
            mod.get_harness_adapter("unregistered-cloud-xyz", root=root)
        except ValueError as exc:
            rejected = True
            err_msg = str(exc)
        check("unregistered harness raises ValueError", rejected)
        check("unregistered error keeps existing message", err_msg == "Unsupported harness memory backend: unregistered-cloud-xyz", err_msg)

        # 3. Publish doors and sync for built-in cloud harness 'dots'
        _publish_door(
            mod,
            root,
            tmp_root,
            ns_alpha,
            "finding-widget-cache.md",
            """---
name: finding-widget-cache
description: "Widget cache invalidates on schema bump."
metadata:
  type: finding
---

# Widget Cache
Invalidates on schema bump.
""",
        )
        _publish_door(
            mod,
            root,
            tmp_root,
            ns_alpha,
            "steer-gemini-only.md",
            """---
name: steer-gemini-only
description: "Gemini specific guidance."
metadata:
  type: steer
  target_harness: gemini
---

# Gemini Only
""",
        )

        _sync_ns(mod, root, "dots", ns_alpha)

        mirror_alpha = root / "mirrors" / "dots" / ns_alpha
        check("mirror directory created", mirror_alpha.is_dir())
        check("shared door mirrored to dots", (mirror_alpha / "finding-widget-cache.md").is_file())
        check("MEMORY.md mirrored to dots", (mirror_alpha / "MEMORY.md").is_file())
        check("other-harness steer NOT mirrored to dots", not (mirror_alpha / "steer-gemini-only.md").exists())
        check(
            "mirrored content matches hub door",
            (mirror_alpha / "finding-widget-cache.md").read_text(encoding="utf-8")
            == (mod.get_namespace_dir(root, ns_alpha) / "finding-widget-cache.md").read_text(encoding="utf-8"),
        )

        # 4. Watermark updated for dots
        wm = mod.load_watermark(root, "dots")
        check("watermark acknowledges synced namespace for dots", not mod.unseen_journal_entries(root, wm, ns_alpha, "dots"))
        check("watermark last_sync_ts populated for dots", bool(wm.get("last_sync_ts")))

        # 5. Mirror imports nothing back into hub
        (mirror_alpha / "cloud-scratch-note.md").write_text("# Should not import\n", encoding="utf-8")
        seq_before = mod.get_latest_seq(root)
        _sync_ns(mod, root, "dots", ns_alpha)
        check("mirror sync imports nothing", mod.get_latest_seq(root) == seq_before)
        check("untracked file in mirror is cleaned up", not (mirror_alpha / "cloud-scratch-note.md").exists())

        # 6. Retiring a door removes its mirror file on next sync
        _delete_door(mod, root, ns_alpha, "finding-widget-cache.md")
        _sync_ns(mod, root, "dots", ns_alpha)
        check("retired door removed from mirror", not (mirror_alpha / "finding-widget-cache.md").exists())

        # 7. Config-file registered cloud harness works (including sync_all and help text)
        cfg_dir = root / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "cloud-harnesses").write_text("# example cloud harness\nskybox\n", encoding="utf-8")

        check("skybox recognized in registry", "skybox" in mod.get_cloud_harnesses(root))
        check("normalize_harness_name accepts skybox", mod.normalize_harness_name("Skybox", root=root) == "skybox")
        sky_adapter = mod.get_harness_adapter("skybox", root=root)
        check("get_harness_adapter returns CloudHarnessAdapter for skybox", isinstance(sky_adapter, mod.CloudHarnessAdapter))

        _publish_door(
            mod,
            root,
            tmp_root,
            ns_beta,
            "note-beta-layout.md",
            """---
name: note-beta-layout
description: "Beta layout uses two panes."
metadata:
  type: note
---

# Beta Layout
Two panes.
""",
        )

        _sync_all(mod, root, "skybox")
        mirror_beta_sky = root / "mirrors" / "skybox" / ns_beta
        check("sync_all mirrors beta door for config harness", (mirror_beta_sky / "note-beta-layout.md").is_file())
        sky_wm = mod.load_watermark(root, "skybox")
        check("sync_all acknowledges namespace for config harness", not mod.unseen_journal_entries(root, sky_wm, ns_beta, "skybox"))

        # 8. Unknown harness prompt lists built-in and config cloud harnesses
        class ArgsUnknown:
            pass

        args_unk = ArgsUnknown()
        args_unk.root = str(root)
        args_unk.harness = None
        args_unk.ns = None
        args_unk.all = False
        args_unk.json = False
        orig_env = {
            k: os.environ.pop(k, None)
            for k in (
                "CLAUDE_PROJECT_DIR",
                "CLAUDE_SESSION_ID",
                "ANTIGRAVITY_SESSION",
                "GEMINI_CLI",
                "CODEX_SESSION",
                "CODEX_HOME",
                "GROK_SESSION",
                "MUSE_SESSION",
                "ZCODE_APP_VERSION",
                "ZCODE_RUNTIME_ENV",
            )
        }
        help_msg = ""
        try:
            mod.cmd_sync_harness(args_unk)
        except SystemExit as exc:
            help_msg = str(exc)
        finally:
            for k, v in orig_env.items():
                if v is not None:
                    os.environ[k] = v
        check("known harnesses help lists dots", "dots" in help_msg, help_msg)
        check("known harnesses help lists config harness skybox", "skybox" in help_msg, help_msg)

        # 9. Writer lock waiting: publish waits for a 3s lock holder, fails with
        # YGG_MEMORY_WRITER_LOCK_WAIT=1, and prints one stderr notice after 5s.
        import contextlib
        import io
        import subprocess
        import time

        def _spawn_lock_holder(lock_file: Path, hold_seconds: float):
            ready_file = lock_file.with_suffix(".ready")
            if ready_file.exists():
                ready_file.unlink()
            code = (
                "import fcntl, pathlib, sys, time\n"
                "lp = pathlib.Path(sys.argv[1])\n"
                "rf = pathlib.Path(sys.argv[2])\n"
                "secs = float(sys.argv[3])\n"
                "lp.parent.mkdir(parents=True, exist_ok=True)\n"
                "f = open(lp, 'a+')\n"
                "fcntl.flock(f, fcntl.LOCK_EX)\n"
                "rf.write_text('locked')\n"
                "time.sleep(secs)\n"
                "fcntl.flock(f, fcntl.LOCK_UN)\n"
                "f.close()\n"
            )
            proc = subprocess.Popen([sys.executable, "-c", code, str(lock_file), str(ready_file), str(hold_seconds)])
            deadline = time.monotonic() + 5.0
            while not ready_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            return proc

        lock_file = root / ".ygg-memory.lock"
        orig_wait_env = os.environ.pop("YGG_MEMORY_WRITER_LOCK_WAIT", None)
        try:
            holder = _spawn_lock_holder(lock_file, 3.0)
            try:
                _publish_door(
                    mod,
                    root,
                    tmp_root,
                    ns_beta,
                    "note-lock-wait-ok.md",
                    """---
name: note-lock-wait-ok
description: "Published after waiting for lock."
metadata:
  type: note
---

# Lock Wait OK
""",
                )
                check("publish succeeds after waiting 3s for lock holder", (root / "namespaces" / ns_beta / "note-lock-wait-ok.md").is_file())
            finally:
                holder.wait(timeout=10)

            os.environ["YGG_MEMORY_WRITER_LOCK_WAIT"] = "1"
            holder = _spawn_lock_holder(lock_file, 3.0)
            lock_err = ""
            try:
                _publish_door(
                    mod,
                    root,
                    tmp_root,
                    ns_beta,
                    "note-lock-wait-fail.md",
                    """---
name: note-lock-wait-fail
description: "Should fail when wait override is 1s."
metadata:
  type: note
---

# Lock Wait Fail
""",
                )
            except RuntimeError as exc:
                lock_err = str(exc)
            finally:
                holder.wait(timeout=10)
            check(
                "publish with YGG_MEMORY_WRITER_LOCK_WAIT=1 fails with existing message",
                lock_err.startswith("Lock held by another process:"),
                lock_err,
            )

            os.environ["YGG_MEMORY_WRITER_LOCK_WAIT"] = "10"
            holder = _spawn_lock_holder(lock_file, 5.5)
            err_buf = io.StringIO()
            try:
                with contextlib.redirect_stderr(err_buf):
                    lk = mod._flock_open_writer(root)
                    mod._flock_close(lk)
            finally:
                holder.wait(timeout=10)
            notice_lines = [ln for ln in err_buf.getvalue().splitlines() if "waiting for the memory lock held by a sync" in ln]
            check("writer prints one stderr notice after waiting 5s", len(notice_lines) == 1, err_buf.getvalue())

        finally:
            if orig_wait_env is not None:
                os.environ["YGG_MEMORY_WRITER_LOCK_WAIT"] = orig_wait_env
            else:
                os.environ.pop("YGG_MEMORY_WRITER_LOCK_WAIT", None)

        # 10. Config harness name validation: invalid names ignored with warning
        (cfg_dir / "cloud-harnesses").write_text(
            "skybox\n../escape\nbad/slash\n1leading-digit\n" + ("a" * 33) + "\n",
            encoding="utf-8",
        )
        cfg_err = io.StringIO()
        with contextlib.redirect_stderr(cfg_err):
            parsed_harnesses = mod.get_cloud_harnesses(root)
        check("valid config harness skybox kept", "skybox" in parsed_harnesses)
        check("traversal config harness rejected", "../escape" not in parsed_harnesses)
        check("slash config harness rejected", "bad/slash" not in parsed_harnesses)
        check("digit-leading config harness rejected", "1leading-digit" not in parsed_harnesses)
        check("overlong config harness rejected", ("a" * 33) not in parsed_harnesses)
        check("invalid config harness names emit warnings", cfg_err.getvalue().count("WARNING:") == 4, cfg_err.getvalue())
        (cfg_dir / "cloud-harnesses").write_text("skybox\n", encoding="utf-8")

        # 11. Permissions: 0700 dirs and 0400 files even under umask 000
        import stat

        ns_perm = "-test-proj-perm"
        _publish_door(
            mod,
            root,
            tmp_root,
            ns_perm,
            "note-perm-check.md",
            """---
name: note-perm-check
description: "Check mirror permissions under umask 000."
metadata:
  type: note
---

# Perm Check
""",
        )
        old_umask = os.umask(0o000)
        try:
            _sync_ns(mod, root, "dots", ns_perm)
        finally:
            os.umask(old_umask)
        mirror_perm_dir = root / "mirrors" / "dots" / ns_perm
        mirror_perm_file = mirror_perm_dir / "note-perm-check.md"
        check("mirror root dir is 0700 under umask 000", stat.S_IMODE((root / "mirrors").stat().st_mode) == 0o700)
        check("mirror harness dir is 0700 under umask 000", stat.S_IMODE((root / "mirrors" / "dots").stat().st_mode) == 0o700)
        check("mirror ns dir is 0700 under umask 000", stat.S_IMODE(mirror_perm_dir.stat().st_mode) == 0o700)
        check("mirror door file is 0400 under umask 000", stat.S_IMODE(mirror_perm_file.stat().st_mode) == 0o400)

        # 12. Symlink hardening: symlinked mirror dir, planted target symlink, symlinked source door
        outside_dir = tmp_root / "outside-target"
        outside_dir.mkdir(parents=True, exist_ok=True)
        outside_secret = outside_dir / "secret.txt"
        outside_secret.write_text("KEEP-PRIVATE", encoding="utf-8")

        # 12a. Symlinked mirror dir: nothing written outside the mirror
        ns_symdir = "-test-proj-symdir"
        _publish_door(
            mod,
            root,
            tmp_root,
            ns_symdir,
            "note-symdir.md",
            "---\nname: note-symdir\ndescription: \"Symdir test.\"\nmetadata:\n  type: note\n---\n\n# Symdir\n",
        )
        (root / "mirrors" / "dots" / ns_symdir).symlink_to(outside_dir)
        symdir_rejected = False
        try:
            _sync_ns(mod, root, "dots", ns_symdir)
        except OSError:
            symdir_rejected = True
        check("symlinked mirror dir rejected", symdir_rejected)
        check("nothing written into symlinked mirror target", not (outside_dir / "note-symdir.md").exists())
        (root / "mirrors" / "dots" / ns_symdir).unlink()

        # 12b. Planted symlink at target name + symlinked source door
        ns_symfile = "-test-proj-symfile"
        _publish_door(
            mod,
            root,
            tmp_root,
            ns_symfile,
            "note-planted.md",
            "---\nname: note-planted\ndescription: \"Planted target.\"\nmetadata:\n  type: note\n---\n\n# Planted\n",
        )
        mirror_symfile = root / "mirrors" / "dots" / ns_symfile
        mirror_symfile.mkdir(parents=True, exist_ok=True)
        (mirror_symfile / "note-planted.md").symlink_to(outside_secret)
        (mod.get_namespace_dir(root, ns_symfile) / "symlink-leak.md").symlink_to(outside_secret)

        sym_err = io.StringIO()
        with contextlib.redirect_stderr(sym_err):
            _sync_ns(mod, root, "dots", ns_symfile)
        check("planted target symlink replaced with regular file", not (mirror_symfile / "note-planted.md").is_symlink() and (mirror_symfile / "note-planted.md").is_file())
        check("outside secret untouched by planted target symlink", outside_secret.read_text(encoding="utf-8") == "KEEP-PRIVATE")
        check("symlinked source door NOT copied to mirror", not (mirror_symfile / "symlink-leak.md").exists())
        check("symlinked source door reported on stderr", "skipping symlinked source door" in sym_err.getvalue(), sym_err.getvalue())

        # 13. Ordering: mirror runs AFTER materialize_store (single-ns and --all)
        import json
        import uuid

        def _append_unmaterialized_update_and_delete(ns_name: str, update_name: str, update_body: str, retire_name: str):
            upd_src = tmp_root / f"unmat-{ns_name}-{update_name}"
            upd_src.write_text(update_body, encoding="utf-8")
            upd_digest = mod.store_content_object(root, upd_src)
            jpath = mod.get_journal_path(root)
            latest_seq = mod.get_latest_seq(root)
            upd_head = mod.latest_version_for(root, ns_name, update_name)
            del_head = mod.latest_version_for(root, ns_name, retire_name)
            events = [
                {
                    "seq": latest_seq + 1,
                    "event_id": str(uuid.uuid4()),
                    "origin": "peer-host",
                    "ts": int(time.time()),
                    "iso": "2026-12-04T13:40:00+00:00",
                    "ns": ns_name,
                    "file": update_name,
                    "kind": "note",
                    "action": "update",
                    "harness": "claude",
                    "target_harness": "all",
                    "summary": "Unmaterialized peer update.",
                    "digest": upd_digest,
                    "version_id": f"event:{uuid.uuid4()}",
                    "base_version": upd_head,
                    "base_versions": [],
                },
                {
                    "seq": latest_seq + 2,
                    "event_id": str(uuid.uuid4()),
                    "origin": "peer-host",
                    "ts": int(time.time()),
                    "iso": "2026-12-04T13:40:01+00:00",
                    "ns": ns_name,
                    "file": retire_name,
                    "kind": "note",
                    "action": "delete",
                    "harness": "claude",
                    "target_harness": "all",
                    "summary": f"deleted {retire_name}",
                    "digest": None,
                    "version_id": f"event:{uuid.uuid4()}",
                    "base_version": del_head,
                    "base_versions": [del_head] if del_head else [],
                },
            ]
            with open(jpath, "a", encoding="utf-8") as jf:
                for ev in events:
                    jf.write(json.dumps(ev) + "\n")

        ns_order = "-test-proj-order"
        _publish_door(
            mod,
            root,
            tmp_root,
            ns_order,
            "note-order-keep.md",
            "---\nname: note-order-keep\ndescription: \"v1\"\nmetadata:\n  type: note\n---\n\n# v1\n",
        )
        _publish_door(
            mod,
            root,
            tmp_root,
            ns_order,
            "note-order-retire.md",
            "---\nname: note-order-retire\ndescription: \"retire\"\nmetadata:\n  type: note\n---\n\n# retire\n",
        )
        _sync_ns(mod, root, "dots", ns_order)

        updated_text = "---\nname: note-order-keep\ndescription: \"v2\"\nmetadata:\n  type: note\n---\n\n# v2\n"
        _append_unmaterialized_update_and_delete(ns_order, "note-order-keep.md", updated_text, "note-order-retire.md")
        _sync_ns(mod, root, "dots", ns_order)
        mirror_order = root / "mirrors" / "dots" / ns_order
        check("single-ns sync mirrors updated door after materialize", (mirror_order / "note-order-keep.md").read_text(encoding="utf-8") == updated_text)
        check("single-ns sync removes retired door after materialize", not (mirror_order / "note-order-retire.md").exists())

        ns_order_all = "-test-proj-order-all"
        _publish_door(
            mod,
            root,
            tmp_root,
            ns_order_all,
            "note-all-keep.md",
            "---\nname: note-all-keep\ndescription: \"v1\"\nmetadata:\n  type: note\n---\n\n# v1\n",
        )
        _publish_door(
            mod,
            root,
            tmp_root,
            ns_order_all,
            "note-all-retire.md",
            "---\nname: note-all-retire\ndescription: \"retire\"\nmetadata:\n  type: note\n---\n\n# retire\n",
        )
        _sync_all(mod, root, "dots")
        updated_all_text = "---\nname: note-all-keep\ndescription: \"v2-all\"\nmetadata:\n  type: note\n---\n\n# v2-all\n"
        _append_unmaterialized_update_and_delete(ns_order_all, "note-all-keep.md", updated_all_text, "note-all-retire.md")
        _sync_all(mod, root, "dots")
        mirror_order_all = root / "mirrors" / "dots" / ns_order_all
        check("sync_all mirrors updated door after materialize", (mirror_order_all / "note-all-keep.md").read_text(encoding="utf-8") == updated_all_text)
        check("sync_all removes retired door after materialize", not (mirror_order_all / "note-all-retire.md").exists())

        # 14. Startup path materializes before mirroring and acknowledging (Item 2)
        ns_startup = "-test-proj-order-startup"
        _publish_door(
            mod,
            root,
            tmp_root,
            ns_startup,
            "note-startup-keep.md",
            "---\nname: note-startup-keep\ndescription: \"v1\"\nmetadata:\n  type: note\n---\n\n# v1\n",
        )
        _publish_door(
            mod,
            root,
            tmp_root,
            ns_startup,
            "note-startup-retire.md",
            "---\nname: note-startup-retire\ndescription: \"retire\"\nmetadata:\n  type: note\n---\n\n# retire\n",
        )

        class ArgsStartup:
            pass

        args_startup = ArgsStartup()
        args_startup.root = str(root)
        args_startup.harness = "dots"
        args_startup.mesh = None
        args_startup.json = True
        mod.cmd_startup(args_startup)

        updated_startup_text = "---\nname: note-startup-keep\ndescription: \"v2-startup\"\nmetadata:\n  type: note\n---\n\n# v2-startup\n"
        _append_unmaterialized_update_and_delete(ns_startup, "note-startup-keep.md", updated_startup_text, "note-startup-retire.md")
        mod.cmd_startup(args_startup)
        mirror_startup = root / "mirrors" / "dots" / ns_startup
        check("startup mirrors updated door after materialize", (mirror_startup / "note-startup-keep.md").read_text(encoding="utf-8") == updated_startup_text)
        check("startup removes retired door after materialize", not (mirror_startup / "note-startup-retire.md").exists())

        # 15. Failed materialization (missing objects / conflicts) prevents ack & exits non-zero naming ns (Item 7)
        ns_missing = "-test-proj-missing"
        _publish_door(
            mod,
            root,
            tmp_root,
            ns_missing,
            "note-missing-ok.md",
            "---\nname: note-missing-ok\ndescription: \"ok\"\nmetadata:\n  type: note\n---\n\n# ok\n",
        )
        _sync_all(mod, root, "dots")
        wm_before_missing = mod.load_watermark(root, "dots")
        seq_before_missing = dict(wm_before_missing.get("seen_origin_seq", {}).get(ns_missing, {}))

        # Append a journal event whose digest has no object file on disk.
        bad_digest = "0" * 64
        jpath = mod.get_journal_path(root)
        next_seq = mod.get_latest_seq(root) + 1
        with open(jpath, "a", encoding="utf-8") as jf:
            jf.write(json.dumps({
                "seq": next_seq,
                "event_id": f"event-missing-{uuid.uuid4()}",
                "origin": "origin-missing-test",
                "ts": int(time.time()),
                "iso": "2026-12-04T19:30:00+00:00",
                "ns": ns_missing,
                "file": "note-missing-obj.md",
                "kind": "note",
                "action": "create",
                "harness": "claude",
                "target_harness": "all",
                "summary": "missing object",
                "digest": bad_digest,
                "version_id": f"event:{uuid.uuid4()}",
                "base_version": None,
                "base_versions": [],
            }) + "\n")

        # Also publish a healthy sibling namespace to verify partial ack works in --all.
        ns_good_sib = "-test-proj-good-sib"
        _publish_door(
            mod,
            root,
            tmp_root,
            ns_good_sib,
            "note-good-sib.md",
            "---\nname: note-good-sib\ndescription: \"good\"\nmetadata:\n  type: note\n---\n\n# good\n",
        )

        missing_err = io.StringIO()
        missing_exited = False
        try:
            with contextlib.redirect_stderr(missing_err):
                _sync_all(mod, root, "dots")
        except SystemExit as exc:
            missing_exited = (exc.code != 0)
        wm_after_missing = mod.load_watermark(root, "dots")
        seq_after_missing = dict(wm_after_missing.get("seen_origin_seq", {}).get(ns_missing, {}))
        seq_after_good_sib = dict(wm_after_missing.get("seen_origin_seq", {}).get(ns_good_sib, {}))
        check("sync_all exits non-zero on missing object", missing_exited, missing_err.getvalue())
        check("sync_all missing object error names namespace", ns_missing in missing_err.getvalue(), missing_err.getvalue())
        check("sync_all missing object leaves failing namespace watermark unchanged", seq_after_missing == seq_before_missing, f"{seq_before_missing} -> {seq_after_missing}")
        check("sync_all still acknowledges healthy sibling namespace", bool(seq_after_good_sib), f"{seq_after_good_sib}")

        # Conflict in --all
        ns_conflict = "-test-proj-conflict"
        _publish_door(
            mod,
            root,
            tmp_root,
            ns_conflict,
            "note-conflict.md",
            "---\nname: note-conflict\ndescription: \"c0\"\nmetadata:\n  type: note\n---\n\n# c0\n",
        )
        _sync_ns(mod, root, "dots", ns_conflict)
        wm_before_conflict = mod.load_watermark(root, "dots")
        seq_before_conflict = dict(wm_before_conflict.get("seen_origin_seq", {}).get(ns_conflict, {}))

        c1_bytes = b"---\nname: note-conflict\ndescription: \"c1\"\nmetadata:\n  type: note\n---\n\n# c1\n"
        c2_bytes = b"---\nname: note-conflict\ndescription: \"c2\"\nmetadata:\n  type: note\n---\n\n# c2\n"
        c1_dig = hashlib.sha256(c1_bytes).hexdigest()
        c2_dig = hashlib.sha256(c2_bytes).hexdigest()
        mod.object_path(root, c1_dig).parent.mkdir(parents=True, exist_ok=True)
        mod.object_path(root, c1_dig).write_bytes(c1_bytes)
        mod.object_path(root, c2_dig).parent.mkdir(parents=True, exist_ok=True)
        mod.object_path(root, c2_dig).write_bytes(c2_bytes)
        c_seq = mod.get_latest_seq(root)
        with open(jpath, "a", encoding="utf-8") as jf:
            for idx, (dig, orig) in enumerate(((c1_dig, "orig-a"), (c2_dig, "orig-b")), 1):
                jf.write(json.dumps({
                    "seq": c_seq + idx,
                    "event_id": f"event-conf-{idx}-{uuid.uuid4()}",
                    "origin": orig,
                    "ts": int(time.time()) + idx,
                    "iso": "2026-12-04T19:31:00+00:00",
                    "ns": ns_conflict,
                    "file": "note-conflict.md",
                    "kind": "note",
                    "action": "create",
                    "harness": "claude",
                    "target_harness": "all",
                    "summary": f"conf {idx}",
                    "digest": dig,
                    "version_id": f"event:{uuid.uuid4()}",
                    "base_version": None,
                    "base_versions": [],
                }) + "\n")

        conflict_err = io.StringIO()
        conflict_exited = False
        try:
            with contextlib.redirect_stderr(conflict_err):
                _sync_all(mod, root, "dots")
        except SystemExit as exc:
            conflict_exited = (exc.code != 0)
        wm_after_conflict = mod.load_watermark(root, "dots")
        seq_after_conflict = dict(wm_after_conflict.get("seen_origin_seq", {}).get(ns_conflict, {}))
        check("sync_all exits non-zero on conflict", conflict_exited, conflict_err.getvalue())
        check("sync_all conflict error names namespace", ns_conflict in conflict_err.getvalue(), conflict_err.getvalue())
        check("sync_all conflict leaves failing namespace watermark unchanged", seq_after_conflict == seq_before_conflict, f"{seq_before_conflict} -> {seq_after_conflict}")

        # 16. Failed removal of stale mirror file is an error: not acknowledged, reported (Item 8)
        ns_rmfail = "-test-proj-rmfail"
        _publish_door(
            mod,
            root,
            tmp_root,
            ns_rmfail,
            "note-rmfail-keep.md",
            "---\nname: note-rmfail-keep\ndescription: \"keep\"\nmetadata:\n  type: note\n---\n\n# keep\n",
        )
        _sync_ns(mod, root, "dots", ns_rmfail)
        wm_before_rmfail = mod.load_watermark(root, "dots")
        seq_before_rmfail = dict(wm_before_rmfail.get("seen_origin_seq", {}).get(ns_rmfail, {}))

        stale_sub = root / "mirrors" / "dots" / ns_rmfail / "sub"
        stale_sub.mkdir(mode=0o700, exist_ok=True)
        stale_file = stale_sub / "stale-door.md"
        stale_file.write_text("# stale\n", encoding="utf-8")
        os.chmod(stale_sub, 0o500)
        try:
            # Publish a new door so there is a new event to potentially acknowledge.
            _publish_door(
                mod,
                root,
                tmp_root,
                ns_rmfail,
                "note-rmfail-new.md",
                "---\nname: note-rmfail-new\ndescription: \"new\"\nmetadata:\n  type: note\n---\n\n# new\n",
            )
            rmfail_err = io.StringIO()
            rmfail_exited = False
            try:
                with contextlib.redirect_stderr(rmfail_err):
                    _sync_ns(mod, root, "dots", ns_rmfail)
            except SystemExit as exc:
                rmfail_exited = (exc.code != 0)
            wm_after_rmfail = mod.load_watermark(root, "dots")
            seq_after_rmfail = dict(wm_after_rmfail.get("seen_origin_seq", {}).get(ns_rmfail, {}))
            check("failed mirror removal exits non-zero", rmfail_exited, rmfail_err.getvalue())
            check("failed mirror removal reported on stderr", ns_rmfail in rmfail_err.getvalue() and "stale-door.md" in rmfail_err.getvalue(), rmfail_err.getvalue())
            check("failed mirror removal does not acknowledge namespace", seq_after_rmfail == seq_before_rmfail, f"{seq_before_rmfail} -> {seq_after_rmfail}")
        finally:
            os.chmod(stale_sub, 0o700)

        # Repeated timeouts must release resources while the holder is still locked.
        import fcntl
        import threading
        leak_lock = tmp_root / "leak.lock"
        leak_holder = open(leak_lock, "a+")
        fcntl.flock(leak_holder, fcntl.LOCK_EX)
        threads_before = set(threading.enumerate())
        fds_before = set(os.listdir("/proc/self/fd"))
        timeout_count = 0
        for _ in range(4):
            try:
                mod._flock_open(leak_lock, timeout_seconds=0.05)
            except RuntimeError:
                timeout_count += 1
        check("repeated held lock attempts time out", timeout_count == 4)
        check("timeouts leave no extra threads while held", set(threading.enumerate()) == threads_before)
        check("timeouts leave no extra fds while held", set(os.listdir("/proc/self/fd")) == fds_before)
        fcntl.flock(leak_holder, fcntl.LOCK_UN)
        leak_holder.close()

        # Journal-only namespaces must be processed by both cloud entry points.
        for operation in ("all", "startup"):
            journal_root = tmp_root / ("journal-only-" + operation)
            good_ns, bad_ns = "-test-good", "-test-missing"
            body = "---\nname: note\ndescription: test\nmetadata:\n  type: note\n---\n\n# Journal only\n"
            _publish_door(mod, journal_root, tmp_root, good_ns, "note.md", body)
            bad_record = mod.append_journal_entry(journal_root, bad_ns, "missing.md", "note", "create", "claude", "Missing object", origin="example")
            modern_record = mod.append_journal_entry(journal_root, "-test-modern-missing", "missing.md", "note", "create", "claude", "Missing object", origin="example")
            journal_path = mod.get_journal_path(journal_root)
            records = [json.loads(line) for line in journal_path.read_text().splitlines()]
            records[-2]["digest"] = "f" * 64
            records[-1]["digest"] = "f" * 64
            records[-2].pop("event_id")  # Legacy records also need selective acknowledgment.
            journal_path.write_text("".join(json.dumps(record) + "\n" for record in records))
            shutil.rmtree(journal_root / "namespaces")
            check(operation + " starts without namespace directories", not (journal_root / "namespaces").exists())
            try:
                if operation == "all":
                    _sync_all(mod, journal_root, "dots")
                else:
                    startup_args = ArgsStartup()
                    startup_args.root, startup_args.harness = str(journal_root), "dots"
                    startup_args.mesh, startup_args.json = None, True
                    mod.cmd_startup(startup_args)
            except (SystemExit, RuntimeError):
                pass
            check(operation + " materializes journal-only namespace", (journal_root / "namespaces" / good_ns / "note.md").is_file())
            mirror = journal_root / "mirrors" / "dots" / good_ns / "note.md"
            check(operation + " mirrors journal-only namespace", mirror.is_file() and mirror.read_text(encoding="utf-8") == body)
            watermark = mod.load_watermark(journal_root, "dots")
            good_pending = mod.unseen_journal_entries(journal_root, watermark, good_ns, "dots")
            bad_pending = mod.unseen_journal_entries(journal_root, watermark, bad_ns, "dots")
            check(operation + " acknowledges materialized namespace", not good_pending)
            check(operation + " does not acknowledge failed legacy namespace", any(r["seq"] == bad_record["seq"] for r in bad_pending))
            modern_pending = mod.unseen_journal_entries(journal_root, watermark, "-test-modern-missing", "dots")
            check(operation + " does not acknowledge failed modern namespace", any(r.get("event_id") == modern_record["event_id"] for r in modern_pending))

        # Process exit test: child times out on held lock and exits cleanly without hanging or holding lock
        leak_holder2 = open(leak_lock, "a+")
        fcntl.flock(leak_holder2, fcntl.LOCK_EX)
        child_code = (
            "import importlib.util, pathlib, sys\n"
            "spec = importlib.util.spec_from_file_location('ym', sys.argv[1])\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(mod)\n"
            "try:\n"
            "    mod._flock_open(pathlib.Path(sys.argv[2]), timeout_seconds=0.1)\n"
            "    sys.exit(2)\n"
            "except RuntimeError:\n"
            "    sys.exit(0)\n"
        )
        child = subprocess.run(
            [sys.executable, "-c", child_code, str(YGG_MEMORY_SCRIPT), str(leak_lock)],
            timeout=5,
            capture_output=True,
            text=True,
        )
        check("timed-out child process exits cleanly with code 0", child.returncode == 0, child.stderr)
        fcntl.flock(leak_holder2, fcntl.LOCK_UN)
        leak_holder2.close()
        probe2 = open(leak_lock, "a+")
        try:
            fcntl.flock(probe2, fcntl.LOCK_EX | fcntl.LOCK_NB)
            child_lock_free = True
            fcntl.flock(probe2, fcntl.LOCK_UN)
        except BlockingIOError:
            child_lock_free = False
        finally:
            probe2.close()
        check("lock is free after timed-out child process exits and holder releases", child_lock_free)

        test_review_regressions(mod, tmp_root)

    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s): {', '.join(FAILURES)}")
        sys.exit(1)
    print("\nAll cloud harness memory tests passed.")


if __name__ == "__main__":
    run_tests()
