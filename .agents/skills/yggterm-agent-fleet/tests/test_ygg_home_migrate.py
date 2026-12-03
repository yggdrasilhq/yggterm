#!/usr/bin/env python3
"""ygg-home-migrate: every starting state ends with ~/.ygg real, nothing lost, nothing overwritten."""
import json, os, subprocess, sys, tempfile

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "ygg-home-migrate.py")
PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name + ((" — " + detail) if detail and not cond else ""))


def run(home, *argv):
    p = subprocess.run([sys.executable, SCRIPT, *argv], env={**os.environ, "HOME": home}, capture_output=True, text=True)
    return p.returncode, json.loads(p.stdout or "{}")


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").write(text)


with tempfile.TemporaryDirectory() as root:
    # alias (the old arrangement) with an open file held across the swap
    h = os.path.join(root, "alias"); os.makedirs(h)
    write(h + "/.yggterm/auth/codex/a.json", "A"); write(h + "/.yggterm/vault/x", "V")
    os.symlink(".yggterm", h + "/.ygg")
    held = open(h + "/.yggterm/vault/x")
    rc, out = run(h, "plan"); check("plan sees the alias state", out["state"] == "alias", str(out))
    ino = os.stat(h + "/.yggterm/auth/codex/a.json").st_ino
    rc, out = run(h, "apply")
    check("alias: ~/.ygg becomes the real directory", rc == 0 and os.path.isdir(h + "/.ygg") and not os.path.islink(h + "/.ygg"), str(out))
    check("alias: ~/.yggterm stays as a symlink to it", os.path.islink(h + "/.yggterm") and os.readlink(h + "/.yggterm") == ".ygg")
    check("alias: same inode, so open files survive", os.stat(h + "/.ygg/auth/codex/a.json").st_ino == ino and held.read() == "V")
    rc, out = run(h, "apply"); check("alias: a second apply is a no-op", rc == 0 and out["state_before"] == "done" and not out["steps"], str(out))
    rc, out = run(h, "apply", "--remove-compat"); check("--remove-compat deletes only the symlink",
        rc == 0 and not os.path.lexists(h + "/.yggterm") and os.path.exists(h + "/.ygg/auth/codex/a.json"), str(out))

    # legacy
    h = os.path.join(root, "legacy"); os.makedirs(h)
    write(h + "/.yggterm/a", "1")
    rc, out = run(h, "apply"); check("legacy: moved to ~/.ygg with a compat link", rc == 0 and os.path.isfile(h + "/.ygg/a") and os.path.islink(h + "/.yggterm"), str(out))

    # split, mergeable
    h = os.path.join(root, "split"); os.makedirs(h)
    write(h + "/.yggterm/big/data", "D"); write(h + "/.yggterm/scratchpad/one", "1"); write(h + "/.yggterm/same", "S")
    write(h + "/.ygg/auth/k.json", "K"); write(h + "/.ygg/scratchpad/two", "2"); write(h + "/.ygg/same", "S")
    rc, out = run(h, "apply")
    check("split: unique names and nested files are merged, nothing lost",
          rc == 0 and all(os.path.exists(h + "/.ygg/" + p) for p in ("big/data", "auth/k.json", "scratchpad/one", "scratchpad/two", "same")), str(out))
    check("split: the old ~/.ygg is kept aside", any(n.startswith(".ygg.premerge-") for n in os.listdir(h)))

    # split, conflicting
    h = os.path.join(root, "conflict"); os.makedirs(h)
    write(h + "/.yggterm/cfg", "OLD"); write(h + "/.ygg/cfg", "NEW")
    rc, out = run(h, "apply")
    check("conflict: differing file stops the tool, both copies intact",
          rc != 0 and out.get("conflicts") == ["cfg"] and open(h + "/.yggterm/cfg").read() == "OLD" and open(h + "/.ygg/cfg").read() == "NEW", str(out))

    h = os.path.join(root, "empty"); os.makedirs(h)
    rc, out = run(h, "apply"); check("empty: untouched", rc != 0 and not os.path.lexists(h + "/.ygg"), str(out))
print(f"\n{len(PASS)} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
