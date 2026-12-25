#!/usr/bin/env python3
"""A live daemon must stay reachable by name through every kind of roll.

Starts real daemons in a throwaway home, puts one fake agent CLI on a real PTY,
and then takes the owning daemon's socket name away in the ways a roll does.
After each step it attaches the way a client does (through the NEWEST daemon)
and checks four things:

  * the text the CLI printed before the roll is still readable,
  * a line typed now is answered by the CLI,
  * the CLI's process id is the one it was born with,
  * the CLI was started exactly once, so nothing began a second resume.

It also dials every socket name in the home and fails if one accepts a
connection and never answers: that is a bound name nobody is serving.

Usage: daemon_name_rig.py --old <yggterm-headless> --new <yggterm-headless> [--case NAME]

`--old` and `--new` must report different versions. `--old` is also used, as a
second copy on disk, for the same-version replacement case. Every process gets
HOME, YGGTERM_HOME, XDG_DATA_HOME and XDG_RUNTIME_DIR inside the scratch home,
and the rig only ever signals processes whose environment names that home.
"""
import argparse
import contextlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

FAKE_CLI = r'''#!/bin/bash
echo "$$ $*" >> "$RIG_LOG"
echo "RIG-READY pid=$$"
while IFS= read -r line; do echo "RIG-GOT[$line] pid=$$"; done
'''


class Rig:
    opened = []  # so a case that fails half way is still cleaned up

    def __init__(self, base, handoff):
        self.home = Path(tempfile.mkdtemp(prefix="n", dir=base))
        Rig.opened.append(self)
        self.ygg = self.home / ".yggterm"
        for sub in (".yggterm", "bin", "data", "run", "work"):
            (self.home / sub).mkdir()
        os.chmod(self.home / "run", 0o700)
        self.log = self.home / "cli.log"
        cli = self.home / "bin" / "rig-agent"
        cli.write_text(FAKE_CLI)
        cli.chmod(0o755)
        self.env = {
            "HOME": str(self.home),
            "YGGTERM_HOME": str(self.ygg),
            "XDG_DATA_HOME": str(self.home / "data"),
            "XDG_RUNTIME_DIR": str(self.home / "run"),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "PATH": f"{self.home / 'bin'}:/usr/bin:/bin",
            "SHELL": "/bin/bash",
            "TERM": "xterm-256color",
            "LANG": "C.UTF-8",
            "RIG_LOG": str(self.log),
            # The rig decides when a daemon goes away, never an idle timer.
            "YGGTERM_DAEMON_IDLE_SHUTDOWN_MS": "3600000",
            "YGGTERM_SKIP_ACTIVE_EXEC_HANDOFF": "1",
        }
        if not handoff:
            # The state under test is an owner that CANNOT hand its rows over.
            self.env["YGGTERM_ENABLE_PTY_FD_HANDOFF"] = "0"

    # -- processes ---------------------------------------------------------
    def start(self, binary, tag, home_spelling=None):
        env = dict(self.env)
        if home_spelling:
            env["YGGTERM_HOME"] = str(home_spelling)
        out = open(self.home / f"daemon-{tag}.log", "ab")
        proc = subprocess.Popen(
            [str(binary), "server", "daemon"], env=env, cwd=self.home,
            stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True,
        )
        return proc

    def ours(self):
        needle = str(self.home).encode()
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit() or int(entry.name) == os.getpid():
                continue
            try:
                environ = (entry / "environ").read_bytes()
            except OSError:
                continue
            if any(v.startswith(b"HOME=") and v[5:] == needle for v in environ.split(b"\0")):
                yield int(entry.name)

    def close(self):
        for _ in range(5):
            pids = list(self.ours())
            if not pids:
                break
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            time.sleep(0.3)
        shutil.rmtree(self.home, ignore_errors=True)

    # -- the wire ----------------------------------------------------------
    @staticmethod
    def ask(path, request, timeout=20):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(timeout)
            stream.connect(str(path))
            stream.sendall((json.dumps(request) + "\n").encode())
            buf = b""
            while b"\n" not in buf:
                chunk = stream.recv(65536)
                if not chunk:
                    break
                buf += chunk
        if not buf.strip():
            raise RuntimeError("empty answer")
        return json.loads(buf.split(b"\n", 1)[0])

    def pid_at(self, path, timeout=5):
        try:
            return self.find(self.ask(path, {"kind": "status"}, timeout), "server_pid")
        except (OSError, RuntimeError, ValueError) as error:
            return f"{type(error).__name__}: {error}"

    @classmethod
    def find(cls, value, key):
        if isinstance(value, dict):
            if key in value:
                return value[key]
            value = list(value.values())
        if isinstance(value, list):
            for item in value:
                found = cls.find(item, key)
                if found is not None:
                    return found
        return None

    def names(self):
        """Every socket name in the home, and which daemon answers there."""
        table = {}
        for path in sorted(self.ygg.glob("server-*.sock*")):
            if ".lock" in path.name:
                continue
            table[path.name] = self.pid_at(path, 3)
        return table

    def trace(self, *events):
        counts = {}
        for path in self.ygg.glob("*trace*.jsonl"):
            text = path.read_text(errors="replace")
            for event in events:
                counts[event] = counts.get(event, 0) + text.count(f'"{event}"')
        return counts


def wait(check, seconds, step=0.25):
    end = time.monotonic() + seconds
    while True:
        value = check()
        if value or time.monotonic() > end:
            return value
        time.sleep(step)


class Row:
    def __init__(self, rig, sock):
        self.rig = rig
        answer = rig.ask(sock, {
            "kind": "start_command_session", "cwd": str(rig.home / "work"),
            "title_hint": "rig row", "launch_command": "exec rig-agent resume",
            "source_label": None,
        })
        self.key = rig.find(answer, "active_session_path")
        if not self.key:
            match = re.search(r"\S+://\S+", json.dumps(answer))
            self.key = match.group(0).strip('",') if match else None
        assert self.key, f"no row key in {json.dumps(answer)[:600]}"
        rig.ask(sock, {"kind": "terminal_ensure", "path": self.key})
        text = wait(lambda: "RIG-READY" in self.text(sock) and self.text(sock), 20)
        assert text, f"the CLI never appeared: {self.text(sock)[-300:]!r}"
        self.pid = int(re.search(r"RIG-READY pid=(\d+)", text).group(1))

    def text(self, sock):
        answer = self.rig.ask(sock, {
            "kind": "terminal_read", "path": self.key, "cursor": 0, "resolve_owner": True})
        chunks = self.rig.find(answer, "chunks") or []
        return "".join(chunk.get("data", "") for chunk in chunks)

    def opens(self, sock):
        try:
            answer = self.rig.ask(sock, {"kind": "terminal_ensure", "path": self.key}, 60)
        except (OSError, RuntimeError, ValueError):
            return False
        return answer.get("kind") != "error"

    def click(self, case, sock, label):
        """A client opens the row at a bad moment. Any answer will do, as long
        as nothing starts a second CLI."""
        try:
            answer = self.rig.ask(sock, {"kind": "terminal_ensure", "path": self.key}, 60)
            case.notes.append(f"{label}: {json.dumps(answer)[:260]}")
        except (OSError, RuntimeError, ValueError) as error:
            case.notes.append(f"{label}: {type(error).__name__}: {error}")
        time.sleep(1)
        status = self.rig.ask(sock, {"kind": "status"})
        owned = self.rig.find(status, "owned_terminal_session_keys") or []
        case.expect(self.key not in owned, f"{label}: a click started a second terminal")

    def check(self, sock, label):
        """Attach from a fresh client through `sock`. Returns a list of faults."""
        faults = []
        token = f"{label}-{time.monotonic_ns() % 100000}"
        try:
            self.rig.ask(sock, {"kind": "terminal_ensure", "path": self.key}, 60)
            if not wait(lambda: "RIG-READY" in self.text(sock), 10):
                faults.append("the text from before the roll is gone")
            self.rig.ask(sock, {"kind": "terminal_write", "path": self.key, "data": token + "\r"})
            want = f"RIG-GOT[{token}] pid={self.pid}"
            if not wait(lambda: want in self.text(sock), 10):
                faults.append(f"typed input was not answered by pid {self.pid}")
        except (OSError, RuntimeError, ValueError) as error:
            faults.append(f"attach failed: {type(error).__name__}: {error}")
        try:
            os.kill(self.pid, 0)
        except OSError:
            faults.append(f"the CLI (pid {self.pid}) is dead")
        starts = self.rig.log.read_text().splitlines()
        if len(starts) != 1:
            faults.append(f"the CLI was started {len(starts)} times: {starts}")
        return faults


def version_of(binary, env=None):
    text = subprocess.run([str(binary), "--version"], capture_output=True, text=True,
                          env=env, timeout=30).stdout
    return re.search(r"\d+\.\d+\.\d+", text).group(0)


class Case:
    def __init__(self, args, handoff):
        self.rig = Rig(args.base, handoff)
        self.old, self.new = args.old, args.new
        self.faults, self.notes = [], []
        self.old_sock = self.rig.ygg / f"server-{args.old_version.replace('.', '-')}.sock"
        # A longer path makes a daemon move its socket out of the home.
        assert len(str(self.old_sock)) < 90, f"--base is too deep: {self.old_sock}"
        self.new_sock = self.rig.ygg / f"server-{args.new_version.replace('.', '-')}.sock"

    def boot(self, binary, sock, tag, spelling=None):
        proc = self.rig.start(binary, tag, spelling)
        ok = wait(lambda: self.rig.pid_at(sock, 2) == proc.pid, 30)
        assert ok, f"{tag} daemon never answered on {sock.name}: {self.rig.pid_at(sock)}"
        return proc.pid

    def update(self, sock, binary, version):
        """Ask the daemon to put this build in its place, as an update does."""
        answer = self.rig.ask(sock, {
            "kind": "hot_restart", "daemon_executable": str(binary),
            "expected_version": version, "expected_build_id": None,
            "reason": "rig", "force": True}, 60)
        self.notes.append(f"update: {json.dumps(answer)[:300]}")

    def expect(self, truth, fault):
        if not truth:
            self.faults.append(fault)

    def attach(self, row, sock, label):
        self.faults += [f"{label}: {fault}" for fault in row.check(sock, label)]

    def attach_once_gone(self, row, sock, pid, label):
        """A daemon that handed its rows over must be able to leave without
        taking them along."""
        gone = wait(lambda: not Path(f"/proc/{pid}/exe").exists(), 40, 0.5)
        self.expect(gone, f"{label}: the daemon that handed over never left")
        self.attach(row, sock, label)

    def every_name_answers(self, label):
        table = self.rig.names()
        self.notes.append(f"{label}: {table}")
        for name, answer in table.items():
            if isinstance(answer, str) and "timeout" in answer.lower():
                self.faults.append(f"{label}: {name} accepts connections and never answers")
        return table


def case_roll_with_handoff(args):
    """An ordinary update to a new version. The rows may move at once or stay
    with the old daemon until they are quiet; both must work for the user."""
    case = Case(args, handoff=True)
    case.boot(case.old, case.old_sock, "old")
    row = Row(case.rig, case.old_sock)
    case.update(case.old_sock, case.new, args.new_version)
    case.expect(wait(lambda: isinstance(case.rig.pid_at(case.new_sock, 2), int), 30),
                "the new daemon never came up")
    wait(lambda: row.opens(case.new_sock), 30, 2)
    case.attach(row, case.new_sock, "after-roll")
    time.sleep(15)  # the settling after a handover, and the first owner checks
    case.attach(row, case.new_sock, "after-settling")
    case.every_name_answers("after-roll")
    return case


def case_roll_owner_stays(args):
    """The old daemon cannot hand over, so it stays; its name must stay too."""
    case = Case(args, handoff=False)
    old = case.boot(case.old, case.old_sock, "old")
    row = Row(case.rig, case.old_sock)
    case.boot(case.new, case.new_sock, "new")
    case.expect(case.rig.pid_at(case.old_sock) == old, "the roll took the old daemon's name")
    case.attach(row, case.new_sock, "after-roll")
    case.every_name_answers("after-roll")
    return case


def case_name_taken(args):
    """The state first seen live: the name is a link to the newer daemon."""
    case = Case(args, handoff=False)
    old = case.boot(case.old, case.old_sock, "old")
    row = Row(case.rig, case.old_sock)
    case.boot(case.new, case.new_sock, "new")
    case.old_sock.unlink()
    case.old_sock.symlink_to(case.new_sock)
    row.click(case, case.new_sock, "while the name is taken")
    case.expect(wait(lambda: case.rig.pid_at(case.old_sock) == old, 25),
                "the old daemon never took its name back")
    time.sleep(3)  # room for the duplicate cleanup, which runs in the background
    case.attach(row, case.new_sock, "after-reclaim")
    case.every_name_answers("after-reclaim")
    return case


def case_owner_too_busy(args):
    """The owner is alive and does not answer for a while. Silence is not a no."""
    case = Case(args, handoff=False)
    old = case.boot(case.old, case.old_sock, "old")
    row = Row(case.rig, case.old_sock)
    case.boot(case.new, case.new_sock, "new")
    os.kill(old, signal.SIGSTOP)
    try:
        row.click(case, case.new_sock, "while the owner is silent")
    finally:
        os.kill(old, signal.SIGCONT)
    # A client keeps trying; the row must come back by itself.
    wait(lambda: row.opens(case.new_sock), 45, 2)
    time.sleep(3)
    case.attach(row, case.new_sock, "after-silence")
    return case


def case_replaced_then_bumped(args):
    """A same-version rebuild takes the name for good, then a version bump
    turns that name into a link. The first daemon still owns the row."""
    case = Case(args, handoff=False)
    first = case.boot(case.old, case.old_sock, "first")
    row = Row(case.rig, case.old_sock)
    rebuilt = case.rig.home / "rebuilt" / "yggterm-headless"
    rebuilt.parent.mkdir()
    shutil.copy2(case.old, rebuilt)
    case.update(case.old_sock, rebuilt, args.old_version)
    second = wait(lambda: isinstance(case.rig.pid_at(case.old_sock, 2), int)
                  and case.rig.pid_at(case.old_sock, 2) != first
                  and case.rig.pid_at(case.old_sock, 2), 30)
    case.expect(second, "the rebuilt daemon never took over the name")
    case.attach(row, case.old_sock, "after-replace")
    linger = case.rig.ygg / case.old_sock.name.replace(".sock", f"-linger-{first}.sock")
    case.expect(wait(linger.exists, 25), "the first daemon never opened a fallback name")
    case.expect(case.rig.pid_at(linger) == first, "the fallback name does not reach its daemon")
    case.boot(case.new, case.new_sock, "new")
    if isinstance(second, int):
        # What the replaced daemon does when it retires: name becomes a link.
        # It may have gone by itself already, having nothing left to serve.
        with contextlib.suppress(ProcessLookupError):
            os.kill(second, signal.SIGKILL)
        case.old_sock.unlink(missing_ok=True)
        case.old_sock.symlink_to(case.new_sock)
    case.expect(wait(lambda: case.rig.pid_at(case.old_sock, 2) == first, 25),
                "the first daemon never took its name back")
    case.expect(case.rig.pid_at(linger) == first,
                f"the fallback name went deaf: {case.rig.pid_at(linger)}")
    case.attach(row, case.new_sock, "after-bump")
    case.every_name_answers("after-bump")
    return case


def case_replaced_in_place(args):
    """A same-version rebuild on a quiet host, with the handover available."""
    case = Case(args, handoff=True)
    first = case.boot(case.old, case.old_sock, "first")
    row = Row(case.rig, case.old_sock)
    rebuilt = case.rig.home / "rebuilt" / "yggterm-headless"
    rebuilt.parent.mkdir()
    shutil.copy2(case.old, rebuilt)
    case.update(case.old_sock, rebuilt, args.old_version)
    case.expect(wait(lambda: case.rig.pid_at(case.old_sock, 2) not in (None, first)
                     and isinstance(case.rig.pid_at(case.old_sock, 2), int), 30),
                "the rebuilt daemon never took over the name")
    wait(lambda: row.opens(case.old_sock), 30, 2)
    case.attach(row, case.old_sock, "after-replace")
    case.attach_once_gone(row, case.old_sock, first, "after-the-first-left")
    case.every_name_answers("after-replace")
    return case


def case_home_under_two_names(args):
    """The same home reached through two paths, one a link to the other."""
    case = Case(args, handoff=False)
    alias = case.rig.home / ".ygg"
    alias.symlink_to(".yggterm")
    old = case.boot(case.old, case.old_sock, "old")
    row = Row(case.rig, case.old_sock)
    # A link already stands at the old name when the new daemon starts, so only
    # the kernel can say whose name it is.
    case.boot(case.new, alias / case.new_sock.name, "new", spelling=alias)
    env = dict(case.rig.env, YGGTERM_HOME=str(alias))
    seen = subprocess.run([str(case.new), "server", "daemons", "--json"], env=env,
                          capture_output=True, text=True, timeout=60).stdout
    case.notes.append(f"daemons: {seen[:700]}")
    case.old_sock.unlink()
    case.old_sock.symlink_to(case.new_sock)
    seen = subprocess.run([str(case.new), "server", "daemons", "--json"], env=env,
                          capture_output=True, text=True, timeout=60).stdout
    case.notes.append(f"daemons while taken: {seen[:900]}")
    case.expect(str(old) in seen, "the census cannot see the daemon whose name was taken")
    case.expect(wait(lambda: case.rig.pid_at(case.old_sock) == old, 25),
                "the old daemon never took its name back")
    case.attach(row, alias / case.new_sock.name, "after-roll")
    case.every_name_answers("after-roll")
    return case


CASES = {name[5:]: fn for name, fn in list(globals().items()) if name.startswith("case_")}
EVENTS = ("versioned_socket_name_reclaimed", "versioned_socket_alias_declined",
          "lingering_daemon_socket_bound", "same_version_socket_bequeathed",
          "existing_socket_owner_reused", "superseded_self_retire_sweep",
          "preserved_owner_kept_unheard", "ensure_waits_for_live_owner",
          "duplicate_legacy_owned_runtime_prune", "hot_restart_same_version_cold_swap_armed")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--old", type=Path, required=True)
    parser.add_argument("--new", type=Path, required=True)
    parser.add_argument("--case", choices=sorted(CASES), action="append")
    parser.add_argument("--base", default=None, help="parent directory for scratch homes")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()
    args.base = args.base or str(Path.home() / ".yggterm" / "scratchpad")
    Path(args.base).mkdir(parents=True, exist_ok=True)
    clean = {"PATH": "/usr/bin:/bin", "HOME": args.base, "YGGTERM_HOME": args.base,
             "XDG_DATA_HOME": args.base, "YGGTERM_SKIP_ACTIVE_EXEC_HANDOFF": "1"}
    args.old_version, args.new_version = version_of(args.old, clean), version_of(args.new, clean)
    assert args.old_version != args.new_version, "the two binaries report one version"
    # Daemons recognise each other by the name on the command line.
    for binary in (args.old, args.new):
        assert binary.name.startswith("yggterm"), f"{binary} must be named yggterm-headless"
    failed = 0
    for name in args.case or CASES:
        try:
            case = CASES[name](args)
            faults = case.faults
            print(f"{'FAIL' if faults else 'PASS'} {name}")
            for line in faults + case.notes:
                print(f"    {line}")
            print(f"    trace: {case.rig.trace(*EVENTS)}")
        except AssertionError as error:
            faults = [str(error)]
            print(f"FAIL {name}\n    {error}")
        finally:
            while Rig.opened:
                rig = Rig.opened.pop()
                if not args.keep:
                    rig.close()
        failed += bool(faults)
        sys.stdout.flush()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
