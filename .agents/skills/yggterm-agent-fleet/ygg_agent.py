#!/usr/bin/env python3
"""`ygg agent ls|inspect|resume`: what each agent session is doing, and resuming one.

Evidence comes from two places only: the session's own native record (the
transcript the harness writes, matched by session id) and the process table of
the host that holds it. Screen text and prompt-looking strings are never read.
Anything that cannot be observed reads `unknown`.

Liveness for a harness is COMPLETE or UNAVAILABLE, never partial. Only absence
(a pid or file that vanished mid-scan, another user's process, a kernel thread)
is skipped; any other failure of any read in `observe_processes` makes that
harness unavailable for the whole scan. Then its sessions read `unknown`,
`agent resume` refuses with `session_liveness_unresolved`, and `status`
reports the host unobserved. The verdict is rebuilt on every scan.

A workspace is shown only as `ws-` and 12 hex of the sha256 of its directory;
no path or path component reaches the wire, the screen or the cache.

A handle is a hash of (host, harness, session id), so the owning host recognises
it again without keeping a table. The one thing written down is a private cache of
what each transcript said, so a listing only reads the files that changed. It can
be deleted at any time, and process liveness is never taken from it.
"""
from __future__ import annotations

import concurrent.futures
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

import ygg_v1
from ygg_v1 import UsageError, V1Error

HARNESSES = ("claude-code", "codex")
BINARIES = {"claude-code": "claude", "codex": "codex"}
# `codex resume <id>` and `claude --resume <id>`, as the CLI registry spells them.
RESUME_SELECTOR = {"claude-code": "--resume", "codex": "resume"}
STORE_OVERRIDES = ("CLAUDE_CONFIG_DIR", "CODEX_HOME")

ATTENTION = ygg_v1.SESSION_STATES
EVIDENCE = frozenset({
    "process_registry", "process_argv", "process_open_file", "process_dead", "pid_reused",
    "no_process", "harness_process_unbound", "process_table_unavailable",
    "native_status_busy", "native_status_waiting", "native_status_idle",
    "tool_call_pending", "turn_open", "turn_closed", "no_turn_evidence",
})
IDLE_AFTER_SECONDS = 300
# One peer reply has to fit the reply bound, so a longer listing comes in pages.
PAGE_ROWS = 800
HEAD_BYTES = 512 * 1024
TAIL_BYTES = 256 * 1024
AGENT_SSH_TIMEOUT_SECONDS = 30
# Raise when `read_session` changes what it derives from the same bytes.
FACTS_SCHEMA = 2
# A cold scan can outlast the caller waiting on it; what was read so far is kept.
CHECKPOINT_SECONDS = 5

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
RE_UUID = re.compile(_UUID)
RE_ROLLOUT = re.compile(r"rollout-.*-(" + _UUID + r")\.jsonl")
RE_HANDLE = re.compile(r"ygg_[0-9a-f]{16}")
RE_PREFIX = re.compile(r"[0-9a-fA-F-]{8,36}")
RE_LABEL = re.compile(r"ws-[0-9a-f]{12}|unknown")

ROW_KEYS = frozenset({
    "host", "harness", "session_id", "handle", "workspace",
    "started_at", "last_activity_at", "attention", "evidence",
})


# ---------------------------------------------------------------------------
# Native records
# ---------------------------------------------------------------------------

def store_files(home: Path, harness: str) -> dict:
    """{session id: (path, stat)} for the active store; the newest file wins
    when one id has several. A store that cannot be listed is not an empty one."""
    found: dict = {}

    def entries(directory):
        try:
            with os.scandir(directory) as it:
                return list(it)
        except (FileNotFoundError, NotADirectoryError):
            return []
        except OSError as exc:
            raise V1Error("store_unreadable") from exc

    def add(entry, session_id):
        try:
            info = entry.stat()
        except FileNotFoundError:
            return  # removed while we were looking
        except OSError as exc:
            raise V1Error("store_unreadable") from exc  # it may be the match
        if session_id not in found or info.st_mtime > found[session_id][1].st_mtime:
            found[session_id] = (Path(entry.path), info)

    if harness == "claude-code":
        for project in entries(home / ".claude" / "projects"):
            if not project.is_dir():
                continue
            for entry in entries(project.path):
                stem, ext = os.path.splitext(entry.name)
                if ext == ".jsonl" and RE_UUID.fullmatch(stem):
                    add(entry, stem)
    else:
        pending = [home / ".codex" / "sessions"]
        while pending:
            for entry in entries(pending.pop()):
                if entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
                    continue
                match = RE_ROLLOUT.fullmatch(entry.name)
                if match:
                    add(entry, match.group(1))
    return found


def _records(blob: bytes) -> list:
    out = []
    for line in blob.split(b"\n"):
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue  # blank, truncated or still being written
        if type(record) is dict:
            out.append(record)
    return out


def read_ends(path: Path) -> tuple[list, list]:
    """Bounded head and tail of a transcript; a long one is never read whole."""
    with open(path, "rb") as fh:
        head = fh.read(HEAD_BYTES)
        size = os.fstat(fh.fileno()).st_size
        if size <= TAIL_BYTES:
            fh.seek(0)
            tail = fh.read()
        else:
            fh.seek(size - TAIL_BYTES)
            fh.readline()
            tail = fh.read()
    return _records(head), _records(tail)


def _epoch(value) -> float | None:
    if type(value) is not str:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _payload(record: dict) -> dict:
    value = record.get("payload")
    return value if type(value) is dict else {}


def own_records(harness: str, session_id: str, records: list) -> list:
    """Claude records name their session; a line naming another one is not
    evidence about this one. Codex binds the whole file through `session_meta`."""
    if harness == "claude-code":
        return [r for r in records if r.get("sessionId") == session_id]
    return records


def claude_turn(records: list) -> tuple[str | None, bool]:
    """-> (turn: 'open' | 'closed' | None, a tool_use still has no tool_result)."""
    turn, pending = None, set()
    for record in records:
        if record.get("isSidechain") or record.get("isMeta"):
            continue
        kind = record.get("type")
        message = record.get("message")
        message = message if type(message) is dict else {}
        content = message.get("content")
        blocks = [b for b in content if type(b) is dict] if type(content) is list else []
        if kind == "assistant":
            uses = {str(b.get("id")) for b in blocks if b.get("type") == "tool_use"}
            pending |= uses
            if uses:
                turn = "open"
            elif message.get("stop_reason") in ("end_turn", "stop_sequence"):
                turn, pending = "closed", set()
        elif kind == "user":
            results = {str(b.get("tool_use_id")) for b in blocks if b.get("type") == "tool_result"}
            if results:
                pending -= results
            else:
                pending = set()  # a new prompt: older calls will never be answered
            turn = "open"
        elif kind == "system" and record.get("subtype") == "turn_duration":
            turn, pending = "closed", set()
    return turn, bool(pending)


def codex_turn(records: list) -> tuple[str | None, bool]:
    turn, pending = None, set()
    for record in records:
        payload = _payload(record)
        kind, event = record.get("type"), payload.get("type")
        if kind == "event_msg" and event in ("task_started", "task_complete", "turn_aborted"):
            turn, pending = ("open" if event == "task_started" else "closed"), set()
        elif kind == "response_item":
            call = str(payload.get("call_id"))
            if event in ("function_call", "custom_tool_call", "local_shell_call"):
                pending.add(call)
            elif event in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
                pending.discard(call)
    return turn, bool(pending)


def read_session(harness: str, session_id: str, path: Path) -> dict | None:
    """The facts one native record holds, or None when the file is not a
    session of this id (empty, metadata only, or naming another session)."""
    head, tail = read_ends(path)
    if harness == "codex":
        if not head or head[0].get("type") != "session_meta" or _payload(head[0]).get("id") != session_id:
            return None
        meta = _payload(head[0])
        cwd = meta.get("cwd")
        started = _epoch(meta.get("timestamp")) or _epoch(head[0].get("timestamp"))
    else:
        head = own_records(harness, session_id, head)
        tail = own_records(harness, session_id, tail)
        cwds = [r["cwd"] for r in head + tail if type(r.get("cwd")) is str]
        if not cwds:
            return None
        # `claude --resume` looks in the directory the record is filed under,
        # which is not the first cwd once a session has moved.
        cwd = next((c for c in cwds if re.sub(r"[^A-Za-z0-9]", "-", c) == path.parent.name), cwds[0])
        started = next((t for t in (_epoch(r.get("timestamp")) for r in head) if t is not None), None)
    last = max((t for t in (_epoch(r.get("timestamp")) for r in tail) if t is not None), default=None)
    turn, pending = (claude_turn if harness == "claude-code" else codex_turn)(tail)
    return {"cwd": cwd if type(cwd) is str and cwd.startswith("/") else None,
            "started": started, "last": last, "turn": turn, "pending": pending}


# ---------------------------------------------------------------------------
# Facts cache
# ---------------------------------------------------------------------------

def facts_path(root: Path) -> Path:
    return root / "run" / "cache" / "agent-facts.json"


def _validator(info: os.stat_result) -> list:
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _usable(entry) -> bool:
    """A [validator, facts] pair the rest of the scan can take without checking."""
    if type(entry) is not list or len(entry) != 2:
        return False
    facts = entry[1]
    if facts is None:
        return True
    return (type(facts) is dict and set(facts) == {"workspace", "started", "last", "turn", "pending"}
            and type(facts["workspace"]) is str and RE_LABEL.fullmatch(facts["workspace"]) is not None
            and all(facts[k] is None or type(facts[k]) is float for k in ("started", "last"))
            and facts["turn"] in (None, "open", "closed") and type(facts["pending"]) is bool)


def load_facts(root: Path) -> dict:
    """{"<harness>:<id>": [validator, facts or None]}. Anything that is not this
    user's own well formed cache reads as empty, and the scan rebuilds it."""
    try:
        with open(facts_path(root), "rb") as fh:
            if os.fstat(fh.fileno()).st_uid != os.getuid():
                return {}
            doc = json.loads(fh.read())
        if doc["schema"] != FACTS_SCHEMA:
            return {}
        return {key: entry for key, entry in doc["sessions"].items() if _usable(entry)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return {}


def save_facts(root: Path, sessions: dict) -> None:
    """Replaced whole and never locked: the last writer wins. A cache that
    cannot be written only costs the next scan its reading."""
    if not (root / "root.json").is_file():
        return  # a listing must not bring a root into being
    try:
        data = json.dumps({"schema": FACTS_SCHEMA, "sessions": sessions}, separators=(",", ":"))
        ygg_v1.atomic_write_bytes(facts_path(root), data.encode("ascii"), mode=0o600)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Processes
# ---------------------------------------------------------------------------

def proc_root() -> Path:
    return Path(os.environ.get("YGG_PROC_ROOT") or "/proc")


def _harness_of(argv: list) -> tuple[str | None, list]:
    """-> (harness this process can host a session for, its arguments)."""
    if not argv:
        return None, []
    name, args = os.path.basename(argv[0]), argv[1:]
    if name in ("node", "bun") and args:
        if "claude-code" in args[0]:
            name = "claude"
        else:
            name = os.path.basename(args[0])  # codex.js only launches the real binary
        args = args[1:]
    if name in ("claude", "claude.exe"):
        # `remote-control` only launches: each session it serves is a child that registers itself
        helper = args[:1] in (["daemon"], ["mcp"]) or "remote-control" in args
        return (None, []) if helper else ("claude-code", args)
    if name == "codex":
        helper = args[:1] == ["mcp-server"] or args[:2] in (["app-server", "proxy"], ["app-server", "daemon"])
        return (None, []) if helper else ("codex", args)
    return None, []


class _Scan:
    """The one place a liveness read may fail. `read` returns the value, or
    ABSENT when the thing is not there; any failure other than absence blinds
    the harnesses that read was for."""

    def __init__(self):
        self.blind: set = set()

    def read(self, harnesses, fn, *args):
        try:
            return fn(*args)
        except (FileNotFoundError, ProcessLookupError):
            return ABSENT  # the pid or file went away mid-scan
        except Exception:  # noqa: BLE001 - EIO, EACCES, garbage: never read as absence
            self.blind.update(harnesses)
            return ABSENT


ABSENT = object()


def _start_field(path: Path) -> str:
    """Field 22 of /proc/<pid>/stat; with the pid it names one process."""
    return path.read_bytes().rsplit(b")", 1)[1].split()[19].decode("ascii")


def _registry_entry(root: Path, path: Path) -> tuple:
    """-> (doc, session id, pid, start). Claude names the file after its pid, so
    one that does not parse is passed over only when that pid is gone."""
    try:
        doc = json.loads(path.read_bytes())
        return doc, str(doc["sessionId"]), int(doc["pid"]), str(doc["procStart"])
    except (ValueError, KeyError, TypeError, RecursionError):
        os.stat(root / path.stem)  # FileNotFoundError: its process is gone
        raise


def _argv(directory: Path) -> list:
    if directory.stat().st_uid != os.getuid():
        return []  # another user's process cannot host one of our sessions
    return [a.decode("utf-8", "replace") for a in (directory / "cmdline").read_bytes().split(b"\0") if a]


def observe_processes(home: Path) -> dict:
    """{harness: view or None}. A view is {'live': {id: (evidence, registry
    doc)}, 'gone': {id: evidence}, 'named': {id}, 'unbound': bool}.

    THE INVARIANT: a harness's view is COMPLETE or it is None (unavailable).
    Only absence may be skipped: a pid or file that vanished mid-scan
    (ENOENT/ESRCH), another user's process, a kernel thread with an empty
    command line. Every other failure, anywhere (listing the process table,
    a pid's status, command line or descriptors, the Claude registry, a Codex
    descriptor), makes that harness None, and every consumer must handle None:
    attention reads `unknown`, resume refuses, status reports the host
    unobserved. Nothing is kept between scans.

    Claude Code registers each process (pid, start time, session, status) under
    its home; Codex does not, so a codex process is bound by the rollout it
    holds open. An id on a command line only says how a process started (it may
    have switched sessions since), so it proves neither life nor exit."""
    root, scan = proc_root(), _Scan()
    views = {h: {"live": {}, "gone": {}, "named": set(), "unbound": False} for h in HARNESSES}
    pids = scan.read(HARNESSES, os.listdir, root)
    if pids is ABSENT:
        scan.blind.update(HARNESSES)  # a missing process table is not an empty one
        pids = []
    pids = [n for n in pids if n.isdigit()]
    claude = ("claude-code",)
    registry = scan.read(claude, os.listdir, home / ".claude" / "sessions")
    accounted = set()
    for name in sorted(registry if registry is not ABSENT else ()):
        if not (name[:1].isdigit() and name.endswith(".json")):
            continue
        entry = scan.read(claude, _registry_entry, root, home / ".claude" / "sessions" / name)
        if entry is ABSENT:
            continue
        doc, session_id, pid, born = entry
        now_born = scan.read(claude, _start_field, root / str(pid) / "stat")
        if now_born == born:
            views["claude-code"]["live"][session_id] = ("process_registry", doc)
            accounted.add(pid)
        else:  # if the read was blinded, the whole view is dropped below
            views["claude-code"]["gone"][session_id] = "process_dead" if now_born is ABSENT else "pid_reused"
    sessions_dir = str(home / ".codex" / "sessions") + os.sep
    for name in pids:
        if int(name) in accounted:
            continue
        directory = root / name
        argv = scan.read(HARNESSES, _argv, directory)  # unknown which harness it is
        harness, args = _harness_of(argv if argv is not ABSENT else [])
        if harness is None:
            continue
        held = set()
        if harness == "codex":
            fds = scan.read((harness,), os.listdir, directory / "fd")
            if fds is ABSENT:
                continue  # exited between the two reads, or blinded codex
            for fd in fds:
                target = scan.read((harness,), os.readlink, directory / "fd" / fd)
                if target is ABSENT:
                    continue
                match = RE_ROLLOUT.fullmatch(os.path.basename(target))
                if match and target.startswith(sessions_dir):
                    held.add(match.group(1))
        view = views[harness]
        for session_id in held:
            view["live"].setdefault(session_id, ("process_open_file", {}))
        if not held:
            flags = ("--resume", "-r", "--session-id") if harness == "claude-code" else ("resume",)
            view["unbound"] = True
            view["named"].update(a for flag, a in zip(args, args[1:]) if flag in flags and RE_UUID.fullmatch(a))
    return {h: (None if h in scan.blind else views[h]) for h in HARNESSES}


def attention(key: tuple, facts: dict, seen: dict, now: float) -> tuple[str, list]:
    view = seen[key[0]]
    if view is None:
        return "unknown", ["process_table_unavailable"]
    live = view["live"].get(key[1])
    if live is None:
        if key[1] in view["named"]:
            return "unknown", ["process_argv"]
        if key[1] in view["gone"]:
            return "exited", [view["gone"][key[1]]]
        if view["unbound"]:
            return "unknown", ["harness_process_unbound"]  # it may be this one
        return "exited", ["no_process"]
    evidence, doc = [live[0]], live[1]
    status = doc.get("status")
    if facts["pending"]:
        evidence.append("tool_call_pending")
    if status == "waiting":
        return "needs_attention", evidence + ["native_status_waiting"]
    # A call without a result is waiting on a person unless the harness itself
    # says it is busy running it.
    if facts["pending"] and status != "busy":
        return "needs_attention", evidence
    if status == "busy":
        return "running", evidence + ["native_status_busy"]
    since = facts["last"]
    if status in ("idle", "shell"):
        evidence.append("native_status_idle")
        updated = doc.get("statusUpdatedAt")
        since = updated / 1000 if type(updated) in (int, float) else since
    elif facts["turn"] == "open":
        return "running", evidence + ["turn_open"]
    elif facts["turn"] == "closed":
        evidence.append("turn_closed")
    else:
        return "unknown", evidence + ["no_turn_evidence"]
    quiet = since is not None and now - since >= IDLE_AFTER_SECONDS
    return ("idle" if quiet else "waiting_for_input"), evidence


# ---------------------------------------------------------------------------
# One host
# ---------------------------------------------------------------------------

def handle_for(host_id: str, harness: str, session_id: str) -> str:
    return "ygg_" + hashlib.sha256(f"{host_id}|{harness}|{session_id}".encode()).hexdigest()[:16]


def workspace_label(cwd: str | None) -> str:
    """`ws-` and the first 12 hex of sha256 of the recorded directory, so
    sessions in one directory share a label and no part of a path, not even
    its last name, leaves the host or reaches the cache. Enrollment has no
    per-directory alias to prefer, so this is the only form."""
    if not cwd:
        return "unknown"
    canonical = os.path.normpath(cwd).encode("utf-8", "surrogateescape")
    return "ws-" + hashlib.sha256(canonical).hexdigest()[:12]


def matches(match: str | None, handle: str, session_id: str) -> bool:
    if match is None:
        return True
    if match.startswith("ygg_"):
        return handle == match
    return session_id.lower().startswith(match.lower())


def _iso(ts: float | None) -> str | None:
    try:
        return None if ts is None else ygg_v1.utc_now_iso(ts)
    except (ValueError, OverflowError, OSError):
        return None


def scan_host(root: Path, host: str, host_id: str, harnesses: tuple, match: str | None = None,
              after: tuple | None = None, limit: int | None = None) -> tuple[list, str | None, tuple]:
    """-> (rows newest first, cursor of the next page or None, the harnesses
    whose liveness could not be observed). Pages run in (harness, id) order,
    so activity between two pages cannot move a session past the cursor."""
    home = Path.home()
    seen = observe_processes(home)
    cache = load_facts(root)
    candidates, listed, dirty = [], set(), False
    for harness in harnesses:
        for session_id, (path, info) in store_files(home, harness).items():
            listed.add(f"{harness}:{session_id}")
            handle = handle_for(host_id, harness, session_id)
            if matches(match, handle, session_id) and (after is None or (harness, session_id) > after):
                candidates.append((harness, session_id, handle, path, info))
    candidates.sort()
    # Judged against everything listed, not the page or match asked for.
    for key in [k for k in cache if k.partition(":")[0] in harnesses and k not in listed]:
        del cache[key]
        dirty = True
    saved = time.monotonic()
    rows, cursor, done, now = [], None, None, time.time()
    for harness, session_id, handle, path, info in candidates:
        if limit is not None and len(rows) >= limit:
            cursor = "session:%s:%s" % done
            break
        done = (harness, session_id)
        key, valid = f"{harness}:{session_id}", _validator(info)
        hit = cache.get(key)
        if hit is not None and hit[0] == valid:
            facts = hit[1]
        else:
            try:
                facts = read_session(harness, session_id, path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise V1Error("store_unreadable") from exc
            if facts is not None:  # the cache keeps the label, never the directory
                facts = dict(facts, workspace=workspace_label(facts.pop("cwd")))
            # Stamped with the stat taken before the read: a file that grew in
            # between no longer matches it and is read again next time.
            cache[key], dirty = [valid, facts], True
            if time.monotonic() - saved >= CHECKPOINT_SECONDS:
                save_facts(root, cache)
                saved, dirty = time.monotonic(), False
        if facts is None:
            continue
        state, evidence = attention((harness, session_id), facts, seen, now)
        rows.append({
            "host": host, "harness": harness, "session_id": session_id, "handle": handle,
            "workspace": facts["workspace"], "started_at": _iso(facts["started"]),
            "last_activity_at": _iso(facts["last"] or info.st_mtime), "attention": state, "evidence": evidence,
        })
    if dirty:
        save_facts(root, cache)
    rows.sort(key=lambda r: r["last_activity_at"] or "", reverse=True)
    return rows, cursor, tuple(h for h in harnesses if seen[h] is None)


def validate_data(data: dict) -> None:
    need, is_re = ygg_v1._need, ygg_v1._is_re
    if not data:
        return
    need(set(data) <= {"sessions", "next", "host_id", "plan"} and "sessions" in data, "invalid agent data keys")
    cursor = data.get("next")
    need(cursor is None or (type(cursor) is str and cursor.startswith("session:") and len(cursor) <= 64),
         "invalid cursor")
    need("host_id" not in data or is_re(data["host_id"], ygg_v1.RE_ID, 64), "invalid host_id")
    need(type(data["sessions"]) is list, "invalid sessions")
    for row in data["sessions"]:
        need(type(row) is dict and set(row) == ROW_KEYS, "invalid session keys")
        need(is_re(row["host"], ygg_v1.RE_ALIAS, 64), "invalid host")
        need(row["harness"] in HARNESSES, "invalid harness")
        need(is_re(row["session_id"], RE_UUID, 36), "invalid session_id")
        need(is_re(row["handle"], RE_HANDLE, 20), "invalid handle")
        need(type(row["workspace"]) is str and RE_LABEL.fullmatch(row["workspace"]), "invalid workspace")
        for key in ("started_at", "last_activity_at"):
            if row[key] is not None:
                ygg_v1.validate_iso(row[key], key)
        need(row["attention"] in ATTENTION, "invalid attention")
        need(type(row["evidence"]) is list and len(row["evidence"]) <= 8
             and all(type(e) is str and e in EVIDENCE for e in row["evidence"]), "invalid evidence")
    if "plan" in data:
        plan = data["plan"]
        need(type(plan) is dict and set(plan) == {"host", "via", "argv"} and is_re(plan["host"], ygg_v1.RE_ALIAS, 64)
             and plan["via"] in ("local", "ssh"), "invalid plan")
        need(type(plan["argv"]) is list and len(plan["argv"]) == 3
             and all(type(a) is str and len(a) <= 64 and "/" not in a for a in plan["argv"]), "invalid argv")


# ---------------------------------------------------------------------------
# The fleet
# ---------------------------------------------------------------------------

def _identity(root: Path) -> tuple[dict, str, str]:
    """-> (enrolled hosts, this host's name, this host's id). Listing local
    sessions needs neither enrollment nor an initialised root."""
    hosts_doc, _, _ = ygg_v1.read_fleet_views(root)
    enrolled = hosts_doc.get("hosts") if type(hosts_doc.get("hosts")) is dict else {}
    own = ygg_v1.read_root_json(root)
    return enrolled, ygg_v1.self_name(hosts_doc), own["host_id"] if own else "local"


def _probe_peer(root: Path, alias: str, entry: dict, harness: str, match: str | None) -> list:
    enrollment = ygg_v1.Enrollment(root, alias, entry)
    if enrollment.transport == "tailscale_ssh":
        ygg_v1.verify_tailscale_enrollment(enrollment)
    rows, after = [], "start"
    while after is not None:
        rc, out = ygg_v1.ssh_call(enrollment, "agent_ls", harness=harness, match=match, after=after,
                                  timeout=AGENT_SSH_TIMEOUT_SECONDS)
        if rc == 127 and not out.strip():
            raise V1Error("remote_path_missing", source=alias)
        data = ygg_v1._peer_envelope(rc, out, "agent", ["agent", "ls"], alias)["data"]
        if not data or data.get("host_id") != entry["host_id"]:
            raise V1Error("identity_drift", source=alias)
        rows.extend(dict(row, host=alias) for row in data["sessions"])
        after = data.get("next")
    return rows


def gather(root: Path, host_filter: str, harness: str, match: str | None) -> dict:
    """Ask every targeted host. A host that does not answer contributes no
    rows and one coverage entry saying so."""
    enrolled, self_n, host_id = _identity(root)
    if host_filter not in ("all", self_n) and host_filter not in enrolled:
        raise V1Error("not_found", source=host_filter)
    out = {"sessions": [], "coverage": [], "errors": [], "enrolled": enrolled, "self": self_n}

    def answered(alias, rows):
        out["sessions"].extend(rows)
        out["coverage"].append(ygg_v1.make_coverage(alias, "live", "ok"))

    def failed(alias, code):
        quality, _ = ygg_v1._unreachable_quality(code)
        out["coverage"].append(ygg_v1.make_coverage(alias, quality, ygg_v1._reason_for(code)))
        out["errors"].append(ygg_v1.make_error_record(alias, code))

    if host_filter in ("all", self_n):
        harnesses = HARNESSES if harness == "all" else (harness,)
        try:
            answered(self_n, scan_host(root, self_n, host_id, harnesses, match)[0])
        except V1Error as exc:
            failed(self_n, exc.error_code)
    targets = {a: e for a, e in enrolled.items()
               if host_filter in ("all", a) and a != self_n and ygg_v1.RE_ALIAS.fullmatch(a)}
    if targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
            futures = {pool.submit(_probe_peer, root, a, e, harness, match): a for a, e in targets.items()}
            for future in concurrent.futures.as_completed(futures):
                alias = futures[future]
                try:
                    answered(alias, future.result())
                except V1Error as exc:
                    failed(alias, exc.error_code)
                except Exception:  # noqa: BLE001 - one host's fault never aborts the listing
                    failed(alias, "contract_hash_mismatch")
    out["sessions"].sort(key=lambda r: r["last_activity_at"] or "", reverse=True)
    out["coverage"].sort(key=lambda c: c["source"])
    return out


# ---------------------------------------------------------------------------
# Verbs
# ---------------------------------------------------------------------------

def _host_arg(args: dict) -> str:
    host = args.get("host") or "all"
    if host != "all" and not ygg_v1._is_re(host, ygg_v1.RE_ALIAS, 64):
        raise UsageError("--host must be an enrolled alias or 'all'")
    if args.get("local") and args.get("host"):
        raise UsageError("--local cannot be combined with --host")
    return host


def parse_ref(ref: str) -> tuple[str, str]:
    """-> (harness or 'all', handle | full id | id prefix)."""
    if ref.startswith("session:"):
        _, harness, session_id = (ref.split(":", 2) + [""])[:3]
        if harness in HARNESSES and RE_UUID.fullmatch(session_id):
            return harness, session_id
    elif RE_HANDLE.fullmatch(ref) or RE_PREFIX.fullmatch(ref):
        return "all", ref
    raise UsageError("a reference is a session id, an id prefix of 8 or more characters, "
                     "a ygg_ handle or session:<harness>:<id>")


def _line(row: dict) -> str:
    return "%-17s %-11s %-12s %s  %-24s %s  %s" % (
        row["attention"], row["harness"], row["host"], row["session_id"], row["workspace"],
        row["last_activity_at"] or "-", row["handle"])


def _report(command: list, args: dict, ok: bool, sessions: list, coverage: list,
            errors: list, extra: dict | None = None) -> int:
    data = dict({"sessions": sessions}, **(extra or {}))
    if args.get("json"):
        ygg_v1.emit(ygg_v1.make_envelope(command, ok, data, coverage, errors, "agent"), "agent")
        return 0 if ok else 3
    for row in sessions:
        print(_line(row))
        if command[1] == "inspect":
            print("  started %s  evidence: %s" % (row["started_at"] or "-", ", ".join(row["evidence"])))
    for error in errors:
        sys.stderr.write("ygg %s: %s: %s\n" % (" ".join(command), error["source"], error["remediation"]))
    if any(c["quality"] != "live" for c in coverage):
        sys.stderr.write("coverage incomplete: sessions on the hosts above are unknown\n")
    return 0 if ok else 3


def cmd_ls(args: dict) -> int:
    root = ygg_v1.resolve_ygg_root(args.get("root"))
    harness = args.get("harness") or "all"
    match = args.get("match")
    if match is not None and not (RE_HANDLE.fullmatch(match) or RE_PREFIX.fullmatch(match)):
        raise UsageError("--match takes a handle or an id prefix")
    if args.get("local"):
        _host_arg(args)
        _, self_n, host_id = _identity(root)
        harnesses = HARNESSES if harness == "all" else (harness,)
        after = args.get("after")
        if after not in (None, "start") and not after.startswith("session:"):
            raise UsageError("--after takes 'start' or a cursor")
        rows, cursor, _ = scan_host(root, self_n, host_id, harnesses, match,
                                 after=None if after in (None, "start") else parse_ref(after),
                                 limit=PAGE_ROWS if after else None)
        return _report(["agent", "ls"], args, True, rows, [ygg_v1.make_coverage(self_n, "live", "ok")], [],
                       {"host_id": host_id, "next": cursor})
    found = gather(root, _host_arg(args), harness, match)
    return _report(["agent", "ls"], args, not found["errors"], found["sessions"], found["coverage"],
                   found["errors"])


def resolve(root: Path, command: list, args: dict) -> tuple[dict | None, dict, int]:
    """-> (the one matching row, what was gathered, exit code when there is none).
    Uniqueness is only claimed when every targeted host answered."""
    harness, match = parse_ref(str(args.get("ref") or ""))
    found = gather(root, _host_arg(args), harness, match)
    rows = found["sessions"]
    code = None
    if found["errors"]:
        code = "incomplete_coverage_cannot_prove_uniqueness"
    elif not rows:
        code = "not_found"
    elif len(rows) > 1:
        code = "ambiguous_reference"
    if code is None:
        return rows[0], found, 0
    errors = [ygg_v1.make_error_record("local", code), *found["errors"]]
    return None, found, _report(command, args, False, rows, found["coverage"], errors)


def cmd_inspect(args: dict) -> int:
    root = ygg_v1.resolve_ygg_root(args.get("root"))
    row, found, code = resolve(root, ["agent", "inspect"], args)
    if row is None:
        return code
    return _report(["agent", "inspect"], args, True, [row], found["coverage"], [])


def resume_argv(harness: str, session_id: str) -> list:
    return [BINARIES[harness], RESUME_SELECTOR[harness], session_id]


def cmd_resume(args: dict) -> int:
    root = ygg_v1.resolve_ygg_root(args.get("root"))
    if args.get("local"):
        if args.get("dry_run"):
            raise UsageError("--dry-run cannot be combined with --local")
        return _resume_here(root, args)
    row, found, code = resolve(root, ["agent", "resume"], args)
    if row is None:
        return code
    alias, local = row["host"], row["host"] == found["self"]
    argv = resume_argv(row["harness"], row["session_id"])
    if args.get("dry_run"):
        plan = {"host": alias, "via": "local" if local else "ssh", "argv": argv}
        if args.get("json"):
            return _report(["agent", "resume"], args, True, [row], found["coverage"], [], {"plan": plan})
        print("would run on %s (%s) in %s: %s" % (alias, plan["via"], row["workspace"], " ".join(argv)))
        return 0
    ref = "session:%s:%s" % (row["harness"], row["session_id"])
    if local:
        return _resume_here(root, dict(args, ref=ref, expect_host_id=None))
    enrollment = ygg_v1.Enrollment(root, alias, found["enrolled"][alias])
    sys.stdout.flush()
    ygg_v1.exec_interactive(enrollment, "agent_resume", ref=ref, host_id=enrollment.entry["host_id"])
    return 3  # exec_interactive does not return


def find_binary(name: str) -> str | None:
    """PATH, then the places a per-user install lands that a non-interactive
    ssh session leaves out of PATH."""
    home = Path.home()
    extra = [home / ".local" / "bin", home / ".ygg" / "ynpm" / "bin", home / ".yggterm" / "ynpm" / "bin"]
    return shutil.which(name) or shutil.which(name, path=os.pathsep.join(map(str, extra)))


def _resume_here(root: Path, args: dict) -> int:
    """The owning host's half: lock, look again, then run the official CLI in
    the recorded directory and hold the lock until it ends."""
    harness, session_id = parse_ref(str(args.get("ref") or ""))
    if harness == "all":
        raise UsageError("--local resume takes session:<harness>:<id>")
    expect = args.get("expect_host_id")
    own = ygg_v1.read_root_json(root)
    if expect is not None and (own is None or own["host_id"] != expect):
        raise V1Error("host_id_mismatch")
    locks = ygg_v1.ensure_dir(root / "run" / "locks", 0o700)
    # Not inherited: a server the agent leaves behind must not keep the lock.
    fd = os.open(str(locks / f"resume-{harness}-{session_id}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise V1Error("resume_locked") from exc
        home = Path.home()
        entry = store_files(home, harness).get(session_id)
        facts = read_session(harness, session_id, entry[0]) if entry else None
        if facts is None:
            raise V1Error("not_found")
        view = observe_processes(home)[harness]
        if view is None:
            # Something we could not read may be this session's own process.
            raise V1Error("session_liveness_unresolved")
        if session_id in view["live"]:
            raise V1Error("session_already_live")
        if not facts["cwd"] or not os.path.isdir(facts["cwd"]):
            raise V1Error("session_cwd_missing")
        argv = resume_argv(harness, session_id)
        binary = find_binary(argv[0])
        if binary is None:
            raise V1Error("unsupported_binary")
        env = {k: v for k, v in os.environ.items() if k not in STORE_OVERRIDES + ("YGG_REMOTE_HOP",)}
        env["PWD"] = facts["cwd"]
        return _run_foreground([binary, *argv[1:]], facts["cwd"], env)
    finally:
        os.close(fd)


def _run_foreground(argv: list, cwd: str, env: dict) -> int:
    sys.stdout.flush()
    try:
        child = subprocess.Popen(argv, cwd=cwd, env=env)
    except OSError as exc:
        raise V1Error("session_open_failed") from exc
    # The terminal signals the whole foreground group: the CLI decides what
    # Ctrl-C means, and this waiter must outlive it to keep the lock.
    for signum in (signal.SIGINT, signal.SIGQUIT):
        signal.signal(signum, signal.SIG_IGN)
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda number, _frame: child.send_signal(number))
    code = child.wait()
    return code if code >= 0 else 128 - code


def dispatch(path: tuple, args: dict) -> int:
    verbs = {"ls": cmd_ls, "inspect": cmd_inspect, "resume": cmd_resume}
    return ygg_v1.run_verb(list(path), args, verbs[path[1]])
