#!/usr/bin/env python3
"""The session-start fleet scripts read every host of the roster file.

    python3 tests/test_fleet_roster_shell.py

A roster of one line with no final newline was read as empty: `read` returns
non-zero on an unterminated last line, so a plain `while read` loop never ran
its body. Both syncs then reported "no fleet roster" beside a roster that
existed, and the daemon audit reported agreement between no hosts at all.

Each case runs the real script under a throwaway HOME with stand-in `ssh`,
`rsync` and `hostname`, so no host is contacted and nothing is transferred.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent
FAILURES = []
ROSTER_SCRIPTS = ("fleet-skill-sync.sh", "fleet-binary-sync.sh", "fleet-daemon-audit.sh")


def check(name, ok, detail=""):
    print(f"{'ok  ' if ok else 'FAIL'}  {name}{('  — ' + detail) if detail and not ok else ''}")
    if not ok:
        FAILURES.append(name)


def stub(directory, name, body):
    path = directory / name
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)


def run_with_roster(script, content, env_mesh=None):
    """Return (hosts the script tried to reach, its output)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        home, bindir, log = tmp / "home", tmp / "bin", tmp / "ssh.log"
        (home / ".yggterm" / "auth").mkdir(parents=True)
        bindir.mkdir()
        if content is not None:
            (home / ".yggterm" / "auth" / ".fleet-hosts").write_text(content)
        # ssh records the destination (the first argument after the -o pairs)
        # and fails as an unreachable host would.
        stub(bindir, "ssh", 'while [ "$1" = "-o" ]; do shift 2; done\n'
                            f'echo "$1" >> "{log}"\nexit 255')
        stub(bindir, "rsync", "exit 1")
        stub(bindir, "hostname", "echo runner")
        env = {"HOME": str(home), "PATH": f"{bindir}:/usr/bin:/bin"}
        if env_mesh is not None:
            env["YGG_FLEET_MESH"] = env_mesh
        done = subprocess.run(["bash", str(SCRIPTS / script)], env=env, timeout=60,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL)
        reached = set(log.read_text().split()) if log.exists() else set()
        check(f"{script}: exits 0 for roster {content!r}", done.returncode == 0,
              f"rc={done.returncode} {done.stderr[-300:]}")
        return reached, done.stdout + done.stderr


def run():
    rosters = (
        ("one unterminated line", "alpha", {"alpha"}),
        ("one unterminated comma list", "alpha,beta", {"alpha", "beta"}),
        ("unterminated last of two lines", "alpha\nbeta", {"alpha", "beta"}),
        ("terminated file", "alpha\nbeta\n", {"alpha", "beta"}),
        ("comment then unterminated line", "# hosts\nalpha # first", {"alpha"}),
    )
    for script in ROSTER_SCRIPTS:
        for label, content, expected in rosters:
            reached, out = run_with_roster(script, content)
            check(f"{script}: {label}", reached == expected,
                  f"reached {sorted(reached)}, expected {sorted(expected)}: {out[-300:]}")
        for label, content in (("missing file", None), ("empty file", ""),
                               ("comment only", "# nothing yet")):
            reached, out = run_with_roster(script, content)
            check(f"{script}: {label} is reported as no roster",
                  not reached and "no fleet roster" in out, f"reached {sorted(reached)}: {out[-300:]}")
        reached, _ = run_with_roster(script, "alpha", env_mesh="gamma")
        check(f"{script}: the environment overrides the file", reached == {"gamma"},
              f"reached {sorted(reached)}")

    if FAILURES:
        print(f"FAILED: {len(FAILURES)} check(s)")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(run())
