#!/usr/bin/env python3
"""What the session-start syncs must leave alone once they run.

    python3 tests/test_fleet_sync_guards.py

Both syncs run for real here, with the real `rsync`, between throwaway homes on
this machine. The stand-in `ssh` maps a peer name to a directory, so no host is
contacted.

`rsync -u` keeps the newer of two regular files, but not when either side is a
symlink: a link of any age replaces a file, a file of any age replaces a link.
An installer that links an entry owns it on that host, so the syncs must not
carry such a name in either direction.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent
FAILURES = []
OLD, NEW = 1_000_000_000, 1_700_000_000

FAKE_SSH = r'''#!/usr/bin/env python3
import os, subprocess, sys
args = sys.argv[1:]
while args and args[0].startswith("-"):
    args = args[2:] if args[0] in ("-o", "-l", "-i", "-p") else args[1:]
peer = os.path.join(os.environ["FAKE_PEERS"], args[0])
if not os.path.isdir(peer):
    sys.exit(255)
# Every home is a directory on this machine, so the runner's absolute paths are
# rewritten to the peer's. Relative paths resolve from the peer's home.
command = " ".join(args[1:]).replace(os.environ["FAKE_RUNNER_HOME"], peer)
# A peer that answers commands but cannot be transferred with.
if command.startswith("rsync --server") and os.path.exists(os.path.join(peer, "refuse-rsync")):
    sys.exit(12)
sys.exit(subprocess.call(["bash", "-c", command], cwd=peer, env=dict(os.environ, HOME=peer)))
'''


def check(name, ok, detail=""):
    print(f"{'ok  ' if ok else 'FAIL'}  {name}{('  — ' + detail) if detail and not ok else ''}")
    if not ok:
        FAILURES.append(name)


def put(path, text, mtime=OLD):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    os.utime(path, (mtime, mtime))


def link(path, target, mtime=NEW):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)
    os.utime(path, (mtime, mtime), follow_symlinks=False)


def state(path):
    if path.is_symlink():
        return f"link:{os.readlink(path)}"
    if path.is_file():
        return f"file:{path.read_text()}"
    return "dir" if path.is_dir() else "absent"


def fleet(tmp):
    """Homes for the runner and two peers, and the environment to run under."""
    runner, peers, bindir = tmp / "runner", tmp / "peers", tmp / "bin"
    for home in (runner, peers / "alpha", peers / "beta"):
        (home / ".yggterm").mkdir(parents=True)
    bindir.mkdir()
    put(bindir / "ssh", FAKE_SSH)
    (bindir / "ssh").chmod(0o755)
    env = {"HOME": str(runner), "PATH": f"{bindir}:/usr/bin:/bin", "FAKE_PEERS": str(peers),
           "FAKE_RUNNER_HOME": str(runner), "YGG_FLEET_MESH": "alpha,beta"}
    return runner, peers / "alpha", peers / "beta", env


def run_script(script, env):
    done = subprocess.run(["bash", str(SCRIPTS / script)], env=env, timeout=120,
                          capture_output=True, text=True, stdin=subprocess.DEVNULL)
    check(f"{script}: exits 0", done.returncode == 0, f"rc={done.returncode} {done.stderr[-300:]}")
    return done.stdout + done.stderr


def binary_sync():
    with tempfile.TemporaryDirectory() as tmp:
        runner, alpha, beta, env = fleet(Path(tmp))
        bins = lambda home: home / ".local" / "bin"
        apps = lambda home: home / ".yggterm" / "apps"
        # The last peer in the roster installed this one as a link into a
        # directory only it has.
        link(bins(beta) / "ypkg", "/nonexistent/beta/generation/ypkg")
        put(bins(runner) / "ypkg", "runner copy")
        put(bins(alpha) / "ypkg", "alpha copy")
        put(apps(runner) / "ypkg.json", "{}")
        # The runner links this one; a peer holds an older regular file.
        link(bins(runner) / "ylinked", "/nonexistent/runner/ylinked")
        put(bins(beta) / "ylinked", "beta regular")
        # A dangling link is still a link.
        link(bins(runner) / "ygone", "/nonexistent/runner/ygone", mtime=OLD)
        put(bins(alpha) / "ygone", "alpha regular", NEW)
        # An ordinary tool still converges on the newest copy.
        put(bins(runner) / "ytool", "old tool", OLD)
        put(bins(alpha) / "ytool", "new tool", NEW)

        out = run_script("fleet-binary-sync.sh", env)

        for label, home, name, want in (
            ("the runner keeps its file under a peer's link name", runner, "ypkg", "file:runner copy"),
            ("the peer keeps its link", beta, "ypkg", "link:/nonexistent/beta/generation/ypkg"),
            ("the third host is not handed the link", alpha, "ypkg", "file:alpha copy"),
            ("the runner keeps its link", runner, "ylinked", "link:/nonexistent/runner/ylinked"),
            ("an older file is not replaced by a link", beta, "ylinked", "file:beta regular"),
            ("a dangling link is left in place", runner, "ygone", "link:/nonexistent/runner/ygone"),
            ("the newest tool reaches the runner", runner, "ytool", "file:new tool"),
            ("the newest tool reaches every peer", beta, "ytool", "file:new tool"),
        ):
            got = state(bins(home) / name)
            check(f"binary: {label}", got == want, f"{name} is {got}\n{out[-600:]}")
        check("binary: no manifest for a linked name", state(apps(alpha) / "ypkg.json") == "absent")
        check("binary: the names left alone are reported",
              "left to their installers" in out and "ypkg" in out, out[-600:])


def skill_sync():
    with tempfile.TemporaryDirectory() as tmp:
        runner, alpha, beta, env = fleet(Path(tmp))
        skills = lambda home: home / ".claude" / "skills"
        put(skills(alpha) / "theirs" / "SKILL.md", "from alpha")
        put(skills(runner) / "mine" / "SKILL.md", "from runner")
        # Installed as a link on one peer, held as a directory on the runner.
        put(alpha / "store" / "SKILL.md", "linked")
        link(skills(alpha) / "shared", str(alpha / "store"))
        put(skills(runner) / "shared" / "SKILL.md", "runner directory", NEW)
        # State the agent CLI manages for itself.
        put(skills(runner) / "synced" / "bucket" / "SKILL.md", "per account")
        put(skills(runner) / ".trash" / "old" / "SKILL.md", "deleted")
        # Owned by gstack on a peer.
        (skills(alpha) / "gstack" / "owned").mkdir(parents=True)
        put(skills(runner) / "owned" / "SKILL.md", "gstack skill")

        out = run_script("fleet-skill-sync.sh", env)

        check("skill: a peer's skill arrives", state(skills(runner) / "theirs" / "SKILL.md") == "file:from alpha", out[-600:])
        for peer in (alpha, beta):
            check(f"skill: the runner's skill reaches {peer.name}",
                  state(skills(peer) / "mine" / "SKILL.md") == "file:from runner", out[-600:])
            for name in ("synced", ".trash", "owned"):
                check(f"skill: {name} is not sent to {peer.name}", not (skills(peer) / name).exists())
        check("skill: the peer keeps its linked skill", state(skills(alpha) / "shared") == f"link:{alpha / 'store'}",
              state(skills(alpha) / "shared"))
        check("skill: a linked skill is not sent on", not (skills(beta) / "shared").exists())
        check("skill: the runner keeps its directory",
              state(skills(runner) / "shared" / "SKILL.md") == "file:runner directory")


def skill_sync_reports_a_failed_transfer():
    with tempfile.TemporaryDirectory() as tmp:
        runner, alpha, beta, env = fleet(Path(tmp))
        env["YGG_FLEET_MESH"] = "alpha"
        put(runner / ".claude" / "skills" / "mine" / "SKILL.md", "from runner")
        put(alpha / "refuse-rsync", "")
        out = run_script("fleet-skill-sync.sh", env)
        check("skill: a failed transfer is reported", "failed" in out, out[-600:])
        check("skill: a failed transfer is not called converged", "already converged" not in out, out[-600:])


def run():
    binary_sync()
    skill_sync()
    skill_sync_reports_a_failed_transfer()
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s)")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(run())
