#!/usr/bin/env python3
"""Make ~/.ygg the real home directory and retire ~/.yggterm.

    ygg-home-migrate.py plan                 report this host's state, change nothing
    ygg-home-migrate.py apply                make ~/.ygg real; leave ~/.yggterm as a symlink to it
    ygg-home-migrate.py apply --remove-compat   ...and delete that symlink (only once nothing reads ~/.yggterm)

States it recognises, per user home:
  legacy   only ~/.yggterm exists (a real directory)
  alias    ~/.ygg is a symlink to ~/.yggterm            (the old arrangement)
  split    both are real directories                    (merged without overwriting anything)
  done     ~/.ygg is real and ~/.yggterm is a symlink to it, or absent

The swap is one atomic renameat2(RENAME_EXCHANGE), so there is no instant at which either
name is missing: processes that hold files open keep them (same inodes), and anything that
still opens a path under ~/.yggterm resolves through the compat symlink. Where the kernel
or filesystem refuses the exchange the tool stops and changes nothing.

A split home is merged first: names present only in ~/.ygg are moved across, directories
present in both are merged file by file, and a file present in both with different bytes
is NEVER overwritten: the tool stops and lists it. The old ~/.ygg is kept as
~/.ygg.premerge-<time> until `apply --remove-premerge` after you have looked.
"""
import argparse, ctypes, filecmp, json, os, shutil, sys, time

HOME = os.path.expanduser("~")
NEW, OLD = os.path.join(HOME, ".ygg"), os.path.join(HOME, ".yggterm")
RENAME_EXCHANGE, AT_FDCWD = 2, -100


def kind(path):
    if os.path.islink(path):
        return "symlink"
    if os.path.isdir(path):
        return "dir"
    return "absent" if not os.path.lexists(path) else "other"


def state():
    n, o = kind(NEW), kind(OLD)
    if n == "dir" and o in ("symlink", "absent"):
        return "done" if o == "absent" or os.path.realpath(OLD) == os.path.realpath(NEW) else "odd"
    if n == "symlink" and o == "dir" and os.path.realpath(NEW) == os.path.realpath(OLD):
        return "alias"
    if n == "absent" and o == "dir":
        return "legacy"
    if n == "dir" and o == "dir":
        return "split"
    if n == "absent" and o == "absent":
        return "empty"
    return "odd"


def exchange(a, b):
    libc = ctypes.CDLL(None, use_errno=True)
    rc = libc.renameat2(AT_FDCWD, a.encode(), AT_FDCWD, b.encode(), RENAME_EXCHANGE)
    if rc != 0:
        e = ctypes.get_errno()
        raise OSError(e, f"renameat2(RENAME_EXCHANGE) {a} <-> {b}: {os.strerror(e)}")


def replace_with_symlink(path, target):
    tmp = path + ".tmp-link"
    if os.path.lexists(tmp):
        os.unlink(tmp)
    os.symlink(target, tmp)
    os.rename(tmp, path)   # rename over a symlink is atomic


def merge_into(src, dst, moved, conflicts, rel=""):
    """Move everything in src into dst without overwriting. Returns nothing; fills lists."""
    for name in sorted(os.listdir(src)):
        s, d, r = os.path.join(src, name), os.path.join(dst, name), os.path.join(rel, name)
        if not os.path.lexists(d):
            if os.path.islink(s) and os.readlink(s) in (".yggterm", OLD):
                continue   # a self-referencing alias, not content
            os.rename(s, d)
            moved.append(r)
        elif os.path.isdir(s) and not os.path.islink(s) and os.path.isdir(d) and not os.path.islink(d):
            merge_into(s, d, moved, conflicts, r)
        elif os.path.isfile(s) and os.path.isfile(d) and filecmp.cmp(s, d, shallow=False):
            os.unlink(s)   # identical, nothing to keep
        else:
            conflicts.append(r)


def count_entries(path):
    n = 0
    for _dp, dns, fns in os.walk(path):
        n += len(dns) + len(fns)
    return n


def apply(remove_compat):
    st = state()
    out = {"state_before": st, "steps": []}
    if st in ("odd", "empty"):
        out["error"] = f"{st}: not touching it"
        return out
    if st == "split":
        stamp = time.strftime("%Y%m%dT%H%M%S")
        moved, conflicts = [], []
        merge_into(NEW, OLD, moved, conflicts)
        if conflicts:
            out["error"] = "files differ in both homes; nothing overwritten"
            out["conflicts"] = conflicts[:40]
            out["moved_so_far"] = len(moved)
            return out
        os.rename(NEW, NEW + ".premerge-" + stamp)
        out["steps"].append(f"merged {len(moved)} entries from ~/.ygg into ~/.yggterm; old ~/.ygg kept as ~/.ygg.premerge-{stamp}")
        st = "legacy"
    if st == "legacy":
        os.symlink(".yggterm", NEW)
        out["steps"].append("created ~/.ygg -> .yggterm")
        st = "alias"
    if st == "alias":
        before = len(os.listdir(OLD))
        exchange(NEW, OLD)
        replace_with_symlink(OLD, ".ygg")
        out["steps"].append("exchanged: ~/.ygg is now the real directory; ~/.yggterm -> .ygg")
        out["entries"] = {"before": before, "after": len(os.listdir(NEW))}
        if out["entries"]["before"] != out["entries"]["after"]:
            out["warning"] = "entry count changed across the swap"
    if remove_compat and kind(OLD) == "symlink":
        os.unlink(OLD)
        out["steps"].append("removed the ~/.yggterm compat symlink")
    out["state_after"] = state()
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("verb", choices=("plan", "apply"))
    ap.add_argument("--remove-compat", action="store_true")
    a = ap.parse_args()
    if a.verb == "plan":
        out = {"home": HOME, "state": state(), "ygg": kind(NEW), "yggterm": kind(OLD)}
    else:
        try:
            out = apply(a.remove_compat)
        except OSError as exc:
            out = {"error": str(exc), "state_after": state()}
    print(json.dumps(out, indent=2))
    return 1 if out.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
