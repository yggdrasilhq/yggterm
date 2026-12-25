"""Two faults that failed without a word, and what the fixed syncs may write.

A snoozed ask never came back. A roster written without a trailing newline read
as empty, so the session-start syncs skipped on every start. The sync scripts
run here for real, with real rsync; `ssh` is a shim that treats each peer name
as a sandbox home on this machine.
"""

import contextlib
import datetime
import importlib.util
import io
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

FLEET = Path(__file__).resolve().parent.parent
REPO = FLEET.parents[2]
SYNCS = ("fleet-skill-sync.sh", "fleet-binary-sync.sh", "fleet-daemon-audit.sh")

SHIM = """#!/usr/bin/env bash
while [ $# -gt 0 ]; do
  case "$1" in
    -o|-l) shift 2 ;;
    -*) shift ;;
    *) break ;;
  esac
done
host="$1"; shift
[ -d "$SHIM_PEERS/$host" ] || exit 255
export HOME="$SHIM_PEERS/$host"
cd "$HOME" && exec bash -c "$*"
"""


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def fleet(tmp_path):
    shim = tmp_path / "shim"
    shim.mkdir()
    (shim / "ssh").write_text(SHIM)
    (shim / "ssh").chmod(0o755)
    here, peers = tmp_path / "here", tmp_path / "peers"
    (here / ".yggterm/auth").mkdir(parents=True)
    peers.mkdir()

    class Fleet:
        home = here

        def peer(self, name):
            (peers / name / ".yggterm").mkdir(parents=True, exist_ok=True)
            return peers / name

        def roster(self, text):
            (here / ".yggterm/auth/.fleet-hosts").write_text(text)

        def run(self, script):
            env = dict(os.environ, HOME=str(here), SHIM_PEERS=str(peers),
                       PATH=f"{shim}:{os.environ['PATH']}")
            env.pop("YGG_FLEET_MESH", None)
            proc = subprocess.run(["bash", str(FLEET / script)], env=env,
                                  capture_output=True, text=True, timeout=60)
            assert proc.returncode == 0, proc.stderr
            return proc.stdout

    return Fleet()


def put(path, content, mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    if mtime:
        os.utime(path, (mtime, mtime))


# --- the roster ---

@pytest.mark.parametrize("script", SYNCS)
@pytest.mark.parametrize("ending", ["", "\n"])
def test_shell_readers_take_the_last_line(fleet, script, ending):
    fleet.roster("gone-a,gone-b" + ending)
    out = fleet.run(script)
    assert "no fleet roster" not in out
    assert "gone-a" in out and "gone-b" in out


@pytest.mark.parametrize("text", ["a,b", "a,b\n", "a\nb\n", "# the mesh\na, b  # two\n"])
def test_python_readers_agree(tmp_path, monkeypatch, text):
    roster = tmp_path / ".yggterm/auth/.fleet-hosts"
    roster.parent.mkdir(parents=True)
    roster.write_text(text)

    auth = load("auth_roster_nl", FLEET / "ygg-auth.py")
    auth.FLEET_HOSTS_FILE = str(roster)
    assert auth.load_fleet_hosts() == ["a", "b"]
    for name, path in (("disperse_nl", FLEET / "ygg-disperse.py"),
                       ("fleet_nl", FLEET / "ygg-fleet.py")):
        mod = load(name, path)
        mod.FLEET_HOSTS_FILE = roster
        got = mod.fleet_hosts(None) if name == "disperse_nl" else mod.fleet_hosts()
        assert got == ["a", "b"], name
    site = load("site_nl", REPO / "tools/swarmharness/ygg_site.py")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(site, "load", lambda: {})
    assert site.fleet_hosts() == ["a", "b"]


def test_the_writer_ends_the_line(tmp_path):
    auth = load("auth_roster_writer", FLEET / "ygg-auth.py")
    auth.STORE_ROOT = str(tmp_path)
    auth.FLEET_HOSTS_FILE = str(tmp_path / ".fleet-hosts")
    auth.save_fleet_hosts(["a", "b"])
    assert (tmp_path / ".fleet-hosts").read_text() == "a,b\n"


# --- what the syncs may write ---

needs_rsync = pytest.mark.skipif(not shutil.which("rsync"), reason="rsync absent")


@needs_rsync
def test_skill_sync_adds_and_never_replaces(fleet):
    peer = fleet.peer("peer")
    mine, theirs = fleet.home / ".claude/skills", peer / ".claude/skills"
    fleet.roster("peer")
    put(mine / "only-here/SKILL.md", "here")
    put(theirs / "only-there/SKILL.md", "there")
    # The peer's copy is newer by mtime and shorter.
    put(mine / "log/FIRINGS.md", "one\ntwo\n", mtime=1_000_000)
    put(theirs / "log/FIRINGS.md", "one\n", mtime=2_000_000)
    # A link here, a plain directory there: the installer owns the name.
    put(fleet.home / "install/managed/SKILL.md", "installed")
    (mine / "managed").symlink_to(fleet.home / "install/managed")
    put(theirs / "managed/SKILL.md", "stray")
    put(theirs / "synced/account/SKILL.md", "harness")
    put(theirs / ".trash/old/SKILL.md", "deleted")

    out = fleet.run("fleet-skill-sync.sh")

    assert (theirs / "only-here/SKILL.md").read_text() == "here"
    assert (mine / "only-there/SKILL.md").read_text() == "there"
    assert (mine / "log/FIRINGS.md").read_text() == "one\ntwo\n"
    assert (theirs / "log/FIRINGS.md").read_text() == "one\n"
    assert (mine / "managed").is_symlink()
    assert (theirs / "managed/SKILL.md").read_text() == "stray"
    assert not (mine / "synced").exists() and not (mine / ".trash").exists()
    assert "differ between hosts" in out and "log/FIRINGS.md" in out
    assert "FAILED" not in out

    # Once someone reconciles the file, the report goes quiet.
    put(theirs / "log/FIRINGS.md", "one\ntwo\n")
    again = fleet.run("fleet-skill-sync.sh")
    assert "already converged" in again and "differ between hosts" not in again


@needs_rsync
def test_binary_sync_leaves_links_and_leftovers_alone(fleet):
    peer = fleet.peer("peer")
    mine, theirs = fleet.home / ".local/bin", peer / ".local/bin"
    fleet.roster("peer")
    put(mine / "ytool", "new", mtime=2_000_000)
    put(theirs / "ytool", "old!", mtime=1_000_000)
    # A plain file here, a link there: neither side may change.
    put(mine / "ypkg", "plain", mtime=2_000_000)
    put(peer / "gen/ypkg", "installed", mtime=1_000_000)
    theirs.mkdir(parents=True, exist_ok=True)
    (theirs / "ypkg").symlink_to(peer / "gen/ypkg")
    for junk in ("yggterm.test", "yggterm-refresh-copy", "ytool.pre-change"):
        put(mine / junk, "junk")

    fleet.run("fleet-binary-sync.sh")

    assert (theirs / "ytool").read_text() == "new"
    assert (mine / "ytool").read_text() == "new"
    assert not (mine / "ypkg").is_symlink() and (mine / "ypkg").read_text() == "plain"
    assert (theirs / "ypkg").is_symlink() and (theirs / "ypkg").read_text() == "installed"
    assert sorted(p.name for p in theirs.iterdir()) == ["ypkg", "ytool"]


# --- the snooze ---

def test_a_snooze_ends(tmp_path):
    mem = load("memory_snooze", FLEET / "ygg-memory.py")

    def asks(action, **kw):
        class Args:
            root, json, asks_action = str(tmp_path), False, action
        for key, value in kw.items():
            setattr(Args, key, value)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            mem.cmd_asks(Args)
        return out.getvalue()

    day = datetime.timedelta(days=1)
    today = datetime.date.today()
    for ask_id, until in (("ask-past", today - day), ("ask-today", today), ("ask-ahead", today + day)):
        asks("add", ask_id=ask_id, kind="decision", request="decide")
        asks("snooze", ask_id=ask_id, until=until.isoformat())

    out = asks("list")
    assert "ask-past" in out and "ask-today" in out and "ask-ahead" not in out
    assert "decision|open" in out
    with pytest.raises(SystemExit):
        asks("snooze", ask_id="ask-past", until="next week")
