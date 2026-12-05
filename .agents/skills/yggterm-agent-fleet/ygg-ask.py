#!/usr/bin/env python3
"""ygg ask: hand a bounded task to a named harness on another host.

Two halves, one file.

TARGET HOST (the host whose harness does the work):
  ygg fleet grant <caller> --harness claude,codex --class read,repo-check
                  --scope <dir>:ro|rw --expires 30d [--key <pubkey-file>]
  ygg fleet revoke <caller>
  ygg fleet grants [--json]
  ygg ask gateway --caller <caller>      (the forced command; never typed by hand)
  ygg ask serve --once [--board <board>] (run by the shipped user timer)

CALLER (the machine that holds the caller key):
  ygg ask <host>:<harness> --task-file F --scope <dir>[:ro|:rw] [--class C] [--key K] [--json]
  ygg ask --result <host> <receipt> [--key K] [--json]
  ygg ask shortcuts --pairs host:harness,... [--dir DIR] [--key K]

Authentication is the caller's SSH key. Its authorized_keys line on the target
forces `ygg ask gateway --caller <name>`, so the caller name comes from the key
the target accepted, never from anything the caller types. The gateway accepts
exactly `submit` (a JSON request on stdin) and `result <receipt>`, validates a
submission against the caller's grant before spooling it, and never runs a
shell. The watcher re-checks the grant when it serves the request, so a revoke
between submit and serve wins. A board, when configured, receives a one-line
audit mirror written by the target; it is never read as authority.

What this does NOT do: it does not constrain a natural-language task beyond
the harness's own sandbox (codex: --sandbox read-only|workspace-write; claude:
a tool allowlist with no shell and no web tools). It does not queue for quota,
wait for results, or reroute a refused request.
"""
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:  # python3 -I does not add the script directory
    sys.path.insert(0, str(HERE))

import ygg_ask_policy as policy  # noqa: E402

MAX_STDIN = policy.MAX_REQUEST + 16384     # JSON envelope around the largest task
RESULT_CAP = 65536                          # bytes of harness output stored and returned
INBOX_CAP = 200                             # pending requests before submit refuses
HARNESS_TIMEOUT = int(os.environ.get("YGG_ASK_TIMEOUT", "1800"))
RECEIPT = re.compile(r"[0-9a-f]{32}\Z")
HOST = re.compile(r"(?:[a-z_][a-z0-9_.-]{0,31}@)?[A-Za-z0-9][A-Za-z0-9.-]{0,252}\Z")
KEY_TYPES = frozenset({
    "ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
    "ssh-rsa", "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com",
})
KEY_OPTIONS = "no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding,restrict"
SHORTCUT_MARK = "# ygg-ask-shortcut"
GATEWAY_REFUSAL = "gateway: only `submit` and `result <receipt>` are accepted"


class Refused(Exception):
    def __init__(self, message, code=6, status="refused"):
        super().__init__(message)
        self.code, self.status = code, status


# ── storage ──────────────────────────────────────────────────────────────────

def ygg_root():
    try:
        import ygg_v1
        return ygg_v1.resolve_ygg_root()
    except Exception:
        return Path(os.environ.get("YGG_ROOT") or Path.home() / ".ygg")


def paths():
    root = ygg_root()
    return {"grants": root / "fleet" / "grants", "grant_ledger": root / "fleet" / "grants.ledger.jsonl",
            "inbox": root / "ask" / "inbox", "work": root / "ask" / "work", "done": root / "ask" / "done",
            "ask_ledger": root / "ask" / "ledger.jsonl", "lock": root / "ask" / "serve.lock"}


def ensure_dir(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def atomic_write(path, data, mode=0o600):
    ensure_dir(path.parent)
    tmp = path.with_name("." + path.name + ".tmp-" + secrets.token_hex(4))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        os.fchmod(fd, mode)
        os.write(fd, data if isinstance(data, bytes) else data.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def append_ledger(path, record):
    ensure_dir(path.parent)
    record = dict(record, ts=round(time.time(), 3))
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def emit(obj, as_json=True):
    print(json.dumps(obj, sort_keys=True) if as_json else obj)


def load_grant(caller):
    return read_json(paths()["grants"] / (caller + ".json"))


# ── authorized_keys ──────────────────────────────────────────────────────────

def authorized_keys_path():
    return Path.home() / ".ssh" / "authorized_keys"


def read_pubkey(path):
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused("cannot read public key file (" + type(exc).__name__ + ")", code=2)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if len(lines) != 1:
        raise Refused("public key file must hold exactly one key", code=2)
    parts = lines[0].split()
    if len(parts) < 2 or parts[0] not in KEY_TYPES:
        raise Refused("public key must start with its key type and carry no options", code=2)
    import base64
    import binascii
    try:
        blob = base64.b64decode(parts[1].encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError):
        raise Refused("public key body is not base64", code=2)
    tlen = int.from_bytes(blob[:4], "big") if len(blob) >= 4 else -1
    if blob[4:4 + tlen].decode("ascii", "replace") != parts[0]:
        raise Refused("public key body does not match its type", code=2)
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
    return parts[0], parts[1], fp


def gateway_program(explicit=None):
    """What the forced command runs. The ygg router by default; this file when
    no router is installed (it accepts a leading `ask` word for that reason)."""
    found = explicit or os.environ.get("YGG_ASK_GATEWAY_BIN") or shutil.which("ygg")
    program = os.path.abspath(found) if found else str(Path(__file__).resolve())
    if any(c in program for c in '"\\\n\r'):
        raise Refused("gateway program path cannot be written into authorized_keys", code=2)
    return program


def forced_line(caller, key_type, key_body, program):
    command = shlex.join([program, "ask", "gateway", "--caller", caller])
    return 'command="%s",%s %s %s ygg-ask:%s' % (command, KEY_OPTIONS, key_type, key_body, caller)


def _marker(line):
    toks = line.split()
    return toks[-1][len("ygg-ask:"):] if toks and toks[-1].startswith("ygg-ask:") else None


def _backup(ak):
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    dest = ak.with_name(ak.name + ".bak-ygg-ask-" + stamp)
    atomic_write(dest, ak.read_bytes(), 0o600)
    return dest


def install_key(caller, key_type, key_body, program):
    """Install or replace this caller's forced-command line. Other lines are
    never edited; a key already authorized some other way is refused, because
    the forced command would be moot beside an unrestricted copy."""
    ak = authorized_keys_path()
    ensure_dir(ak.parent)
    os.chmod(ak.parent, 0o700)
    old = ak.read_text(encoding="utf-8").splitlines() if ak.exists() else []
    want = forced_line(caller, key_type, key_body, program)
    for line in old:
        owner = _marker(line)
        if key_body in line.split() and owner != caller:
            raise Refused("this key is already authorized " +
                          ("for caller " + owner if owner else "without the ygg ask forced command") +
                          "; refusing to add a second line for it", code=6)
    mine = [i for i, line in enumerate(old) if _marker(line) == caller]
    if [old[i] for i in mine] == [want]:
        return "unchanged"
    new = []
    for i, line in enumerate(old):
        if i in mine:
            if i == mine[0]:
                new.append(want)
            continue
        new.append(line)
    if not mine:
        new.append(want)
    if ak.exists():
        _backup(ak)
    atomic_write(ak, "\n".join(new) + "\n", 0o600)
    return "replaced" if mine else "installed"


def remove_key(caller):
    ak = authorized_keys_path()
    if not ak.exists():
        return "absent"
    old = ak.read_text(encoding="utf-8").splitlines()
    new = [line for line in old if _marker(line) != caller]
    if new == old:
        return "absent"
    _backup(ak)
    atomic_write(ak, "\n".join(new) + ("\n" if new else ""), 0o600)
    return "removed"


# ── grants (target host) ─────────────────────────────────────────────────────

def _csv(text):
    return [x.strip() for x in (text or "").split(",") if x.strip()]


def _opts(argv, spec, repeat=()):
    """Tiny strict option reader: spec maps flag -> takes_value."""
    out, pos, i = {}, [], 0
    while i < len(argv):
        a = argv[i]
        if a.startswith("--"):
            name, eq, val = a.partition("=")
            if name not in spec:
                raise Refused("unknown option " + name, code=2)
            if spec[name]:
                if not eq:
                    i += 1
                    if i >= len(argv):
                        raise Refused(name + " needs a value", code=2)
                    val = argv[i]
                if name in repeat:
                    out.setdefault(name, []).append(val)
                elif name in out:
                    raise Refused(name + " is given once", code=2)
                else:
                    out[name] = val
            else:
                out[name] = True
        else:
            pos.append(a)
        i += 1
    return out, pos


def cmd_grant(argv):
    o, pos = _opts(argv, {"--harness": True, "--class": True, "--scope": True, "--expires": True,
                          "--key": True, "--gateway-bin": True, "--json": False}, repeat=("--scope",))
    if len(pos) != 1:
        raise Refused("usage: ygg fleet grant <caller> --harness H[,H] --class C[,C] --scope DIR:ro|rw "
                      "--expires 30d [--key PUBKEY]", code=2)
    try:
        caller = policy.caller_name(pos[0])
    except ValueError:
        raise Refused("invalid caller name", code=2)
    for need in ("--harness", "--class", "--scope", "--expires"):
        if need not in o:
            raise Refused(need + " is required (a grant never defaults its reach or its lifetime)", code=2)
    try:
        harnesses = policy.harness_list(_csv(o["--harness"]))
        classes = policy.class_list(_csv(o["--class"]))
        lifetime = policy.duration_seconds(o["--expires"])
        scopes = []
        for raw in o["--scope"]:
            if not raw.endswith((":ro", ":rw")):
                raise ValueError("scope must end in :ro or :rw")
            root, mode = policy.scope_value(raw)
            scopes.append(root + ":" + mode)
    except (ValueError, OSError, RuntimeError) as exc:
        raise Refused(str(exc), code=6 if "never grantable" in str(exc) else 2)
    key = read_pubkey(o["--key"]) if "--key" in o else None
    now = time.time()
    grant = {"schema_version": 1, "caller": caller, "harnesses": harnesses, "classes": classes,
             "scopes": scopes, "granted_at": round(now), "expires_at": round(now + lifetime)}
    previous = load_grant(caller) or {}
    if key:
        grant["key_fingerprint"] = key[2]
    elif previous.get("key_fingerprint"):
        grant["key_fingerprint"] = previous["key_fingerprint"]
    p = paths()
    key_state = None
    if key:
        key_state = install_key(caller, key[0], key[1], gateway_program(o.get("--gateway-bin")))
    atomic_write(p["grants"] / (caller + ".json"), json.dumps(grant, indent=2, sort_keys=True) + "\n")
    append_ledger(p["grant_ledger"], {"event": "grant", "caller": caller, "harnesses": harnesses,
                                      "classes": classes, "scopes": scopes, "expires_at": grant["expires_at"],
                                      "key": key_state, "key_fingerprint": grant.get("key_fingerprint")})
    result = {"ok": True, "grant": grant, "authorized_keys": key_state}
    if o.get("--json"):
        emit(result)
    else:
        print("granted %s: %s / %s on %s until %s%s" % (
            caller, ",".join(harnesses), ",".join(classes), " ".join(scopes),
            time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(grant["expires_at"])),
            "; key " + key_state if key_state else ""))
    return 0


def cmd_revoke(argv):
    o, pos = _opts(argv, {"--json": False})
    if len(pos) != 1 or not policy.CALLER.fullmatch(pos[0]):
        raise Refused("usage: ygg fleet revoke <caller>", code=2)
    caller = pos[0]
    p = paths()
    gfile = p["grants"] / (caller + ".json")
    had = gfile.exists()
    if had:
        gfile.unlink()
    key_state = remove_key(caller)
    append_ledger(p["grant_ledger"], {"event": "revoke", "caller": caller, "had_grant": had, "key": key_state})
    result = {"ok": had or key_state == "removed", "caller": caller, "grant_removed": had, "authorized_keys": key_state}
    if o.get("--json"):
        emit(result)
    else:
        print("revoked %s: grant %s, key %s" % (caller, "removed" if had else "absent", key_state))
    return 0 if result["ok"] else 1


def cmd_grants(argv):
    o, pos = _opts(argv, {"--json": False})
    if pos:
        raise Refused("usage: ygg fleet grants [--json]", code=2)
    now, rows = time.time(), []
    gdir = paths()["grants"]
    for f in sorted(gdir.glob("*.json")) if gdir.is_dir() else []:
        g = read_json(f)
        if not isinstance(g, dict):
            rows.append({"caller": f.stem, "state": "unreadable"})
            continue
        exp = g.get("expires_at", 0)
        rows.append({"caller": g.get("caller", f.stem), "harnesses": g.get("harnesses"), "classes": g.get("classes"),
                     "scopes": g.get("scopes"), "expires_at": exp,
                     "state": "active" if isinstance(exp, (int, float)) and now < exp else "expired",
                     "key_fingerprint": g.get("key_fingerprint")})
    if o.get("--json"):
        emit({"ok": True, "grants": rows})
    elif not rows:
        print("no grants on this host")
    else:
        for r in rows:
            print("%-20s %-8s %s / %s on %s until %s" % (
                r["caller"], r["state"], ",".join(r.get("harnesses") or []), ",".join(r.get("classes") or []),
                " ".join(r.get("scopes") or []),
                time.strftime("%Y-%m-%d", time.gmtime(r.get("expires_at") or 0))))
    return 0


# ── gateway (forced command, target host) ────────────────────────────────────

def _find_receipt(receipt):
    p = paths()
    for state, d in (("done", p["done"]), ("running", p["work"]), ("queued", p["inbox"])):
        rec = read_json(d / (receipt + ".json"))
        if rec is not None:
            return state, rec
    return None, None


def gateway_submit(caller):
    raw = sys.stdin.buffer.read(MAX_STDIN + 1)
    if len(raw) > MAX_STDIN:
        raise Refused("request too large (limit %d bytes)" % MAX_STDIN)
    try:
        req = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("request is not JSON")
    if not isinstance(req, dict) or set(req) != {"harness", "class", "scope", "task"} \
            or not all(isinstance(v, str) for v in req.values()):
        raise Refused("request must be an object with exactly harness, class, scope and task strings")
    if not req["scope"].endswith((":ro", ":rw")):
        req["scope"] += ":ro"
    p = paths()
    grant = load_grant(caller)
    reason = "no grant for this caller" if grant is None else policy.check(grant, req)
    if reason:
        append_ledger(p["ask_ledger"], {"event": "refused-by-grant", "caller": caller, "reason": reason,
                                        "harness": req["harness"], "class": req["class"]})
        raise Refused(reason, status="refused-by-grant")
    if p["inbox"].is_dir() and len(list(p["inbox"].glob("*.json"))) >= INBOX_CAP:
        raise Refused("spool full; try later", status="blocked")
    root, mode = policy.scope_value(req["scope"])
    req["scope"] = root + ":" + mode
    now = time.time()
    seed = json.dumps({"caller": caller, "request": req, "time_ns": time.time_ns(),
                       "nonce": secrets.token_hex(8)}, sort_keys=True)
    receipt = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
    record = {"receipt": receipt, "caller": caller, "harness": req["harness"], "class": req["class"],
              "scope": req["scope"], "task": req["task"], "submitted_at": round(now, 3),
              "request_sha256": hashlib.sha256(json.dumps(req, sort_keys=True).encode()).hexdigest()}
    atomic_write(ensure_dir(p["inbox"]) / (receipt + ".json"), json.dumps(record, sort_keys=True))
    append_ledger(p["ask_ledger"], {"event": "submitted", "caller": caller, "receipt": receipt,
                                    "harness": req["harness"], "class": req["class"], "scope": req["scope"]})
    return {"ok": True, "receipt": receipt, "status": "queued"}


def gateway_result(caller, receipt):
    if not RECEIPT.fullmatch(receipt):
        raise Refused("unknown receipt")
    state, rec = _find_receipt(receipt)
    # Another caller's receipt answers exactly like a missing one: no oracle.
    if rec is None or rec.get("caller") != caller:
        raise Refused("unknown receipt")
    if state != "done":
        return {"ok": True, "receipt": receipt, "status": state}
    out = {k: rec.get(k) for k in ("status", "reason", "result", "result_sha256", "truncated",
                                   "harness", "finished_at")}
    return dict(out, ok=True, receipt=receipt)


def cmd_gateway(argv):
    o, pos = _opts(argv, {"--caller": True})
    caller = o.get("--caller", "")
    try:
        if pos or not policy.CALLER.fullmatch(caller):
            raise Refused("gateway: misconfigured forced command (caller)")
        original = os.environ.get("SSH_ORIGINAL_COMMAND", "")
        if any(c in original for c in "\n\r\x00"):
            raise Refused(GATEWAY_REFUSAL)
        words = original.split()
        if words == ["submit"]:
            result = gateway_submit(caller)
        elif len(words) == 2 and words[0] == "result":
            result = gateway_result(caller, words[1])
        else:
            raise Refused(GATEWAY_REFUSAL)
    except Refused as exc:
        emit({"ok": False, "status": exc.status, "error": str(exc)})
        return exc.code
    emit(result)
    return 0


# ── serve (target host) ──────────────────────────────────────────────────────

PROMPT = """You are serving a delegated request on this host, from caller "{caller}", under a grant.
Class: {klass}. Scope: {scope} ({mode}). Work only inside that directory.
Never send mail or messages, spend money, file anything, export credentials or switch accounts;
those are owner gates and no grant can carry them.
If you will not do the task, make the first line of your reply "DECLINED: <reason>".
If you cannot complete it, make the first line "BLOCKED: <reason>".
--- task ---
{task}
"""


def harness_argv(harness, mode, scope):
    """The enforcement boundary is the harness's own: codex gets an OS sandbox,
    claude gets a tool allowlist without a shell or the web."""
    if harness == "codex":
        return ["codex", "exec", "--skip-git-repo-check",
                "--sandbox", "read-only" if mode == "ro" else "workspace-write", "-C", scope, "-"]
    if harness == "claude":
        allowed = "Read,Grep,Glob" if mode == "ro" else "Read,Grep,Glob,Edit,Write"
        denied = "Bash,WebFetch,WebSearch,NotebookEdit" + (",Edit,Write" if mode == "ro" else "")
        return ["claude", "-p", "--output-format", "text", "--allowedTools", allowed, "--disallowedTools", denied]
    raise ValueError("unsupported harness")


def run_harness(rec):
    scope, mode = rec["scope"].rsplit(":", 1)
    argv = harness_argv(rec["harness"], mode, scope)
    exe = shutil.which(argv[0])
    if not exe:
        return "blocked", argv[0] + " is not installed on this host", b"", None
    env = {k: v for k, v in os.environ.items() if not k.startswith("SSH_")}
    env.update(YGG_ASK_CALLER=rec["caller"], YGG_ASK_RECEIPT=rec["receipt"])
    prompt = PROMPT.format(caller=rec["caller"], klass=rec["class"], scope=scope, mode=mode, task=rec["task"])
    try:
        proc = subprocess.run([exe, *argv[1:]], input=prompt.encode("utf-8"), cwd=scope, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=HARNESS_TIMEOUT)
    except subprocess.TimeoutExpired:
        return "blocked", "harness timed out after %ds" % HARNESS_TIMEOUT, b"", None
    except OSError as exc:
        return "blocked", "harness failed to start (" + type(exc).__name__ + ")", b"", None
    out = proc.stdout or b""
    first = out.decode("utf-8", "replace").lstrip().split("\n", 1)[0]
    if proc.returncode != 0:
        return "blocked", "harness exited %d" % proc.returncode, out, proc.returncode
    if first.startswith("DECLINED:"):
        return "declined", first[9:].strip()[:500], out, 0
    if first.startswith("BLOCKED:"):
        return "blocked", first[8:].strip()[:500], out, 0
    return "done", None, out, 0


def mirror(board, rec):
    """One audit line, best effort. The board is never read back as authority."""
    if not board or not shutil.which("msgboard"):
        return False
    line = "ygg ask: receipt %s caller %s harness %s status %s result-sha256 %s" % (
        rec["receipt"], rec["caller"], rec["harness"], rec["status"], (rec.get("result_sha256") or "-")[:16])
    key = hashlib.sha256((rec["receipt"] + rec["status"]).encode()).hexdigest()
    try:
        return subprocess.run(["msgboard", "post", board, "--kind", "note", "--body", line, "--harness", "ygg-ask",
                               "--tags", "ygg-ask", "--idempotency-key", key], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def finish(rec, status, reason, out=b"", exit_code=None, board=None):
    p = paths()
    done = {k: rec.get(k) for k in ("receipt", "caller", "harness", "class", "scope", "submitted_at", "request_sha256")}
    done.update(status=status, reason=reason, exit_code=exit_code, finished_at=round(time.time(), 3),
                result=out[:RESULT_CAP].decode("utf-8", "replace") if out else None,
                truncated=len(out) > RESULT_CAP, result_sha256=hashlib.sha256(out).hexdigest() if out else None)
    done["mirrored"] = mirror(board, done)
    atomic_write(ensure_dir(p["done"]) / (rec["receipt"] + ".json"), json.dumps(done, sort_keys=True))
    try:
        (p["work"] / (rec["receipt"] + ".json")).unlink()
    except FileNotFoundError:
        pass
    append_ledger(p["ask_ledger"], {"event": "served", "receipt": rec["receipt"], "caller": rec["caller"],
                                    "status": status, "reason": reason, "result_sha256": done["result_sha256"]})
    return done


def cmd_serve(argv):
    o, pos = _opts(argv, {"--once": False, "--board": True, "--json": False})
    if pos or not o.get("--once"):
        raise Refused("usage: ygg ask serve --once [--board BOARD] (the timer provides the loop)", code=2)
    board = o.get("--board") or os.environ.get("YGG_ASK_AUDIT_BOARD")
    p = paths()
    ensure_dir(p["inbox"]), ensure_dir(p["work"]), ensure_dir(p["done"])
    lock = os.open(str(p["lock"]), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            emit({"ok": True, "busy": True, "served": []})
            return 0
        served = []
        # Under the lock, anything left in work/ belongs to a server that died
        # mid-run. It is closed, never re-run: each request runs at most once.
        for f in sorted(p["work"].glob("*.json")):
            rec = read_json(f)
            if isinstance(rec, dict) and RECEIPT.fullmatch(rec.get("receipt", "")):
                served.append(finish(rec, "blocked", "interrupted: the server stopped mid-run", board=board))
            else:
                f.unlink()
        for f in sorted(p["inbox"].glob("*.json"), key=lambda x: (x.stat().st_mtime, x.name)):
            claimed = p["work"] / f.name
            try:
                os.rename(f, claimed)      # the claim: exactly one renamer wins
            except FileNotFoundError:
                continue
            rec = read_json(claimed)
            if not isinstance(rec, dict) or not RECEIPT.fullmatch(str(rec.get("receipt", ""))):
                claimed.unlink()
                continue
            grant = load_grant(rec["caller"])
            reason = "grant revoked" if grant is None else policy.check(grant, rec)
            if reason:
                served.append(finish(rec, "refused-by-grant", reason, board=board))
                continue
            status, why, out, code = run_harness(rec)
            served.append(finish(rec, status, why, out, code, board=board))
        emit({"ok": True, "busy": False,
              "served": [{"receipt": d["receipt"], "status": d["status"]} for d in served]})
        return 0
    finally:
        os.close(lock)


# ── caller side ──────────────────────────────────────────────────────────────

def default_key():
    return os.environ.get("YGG_ASK_KEY") or str(Path.home() / ".ssh" / "id_ygg_ask")


def ssh_argv(host, key, command):
    """Pinned transport when the host is enrolled with `ygg join`; otherwise a
    strict ssh using the caller's own known_hosts. A broken pin fails closed."""
    if not HOST.fullmatch(host) or host.startswith("-"):
        raise Refused("invalid host", code=2)
    ident = ["-i", key, "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-T"]
    login, _, alias = host.rpartition("@")
    enrollment = None
    try:
        import ygg_v1
        root = ygg_v1.resolve_ygg_root()
        if (ygg_v1.fleet_paths(root)["known_hosts"] / (alias + ".pub")).exists():
            enrollment = ygg_v1._enrollment_for(root, alias)
            cfg = ygg_v1.verify_ssh_config(root)
    except ImportError:
        enrollment = None
    except Exception as exc:
        raise Refused("pinned transport for " + alias + " refused: " + str(exc), code=3, status="blocked")
    if enrollment is not None:
        argv = ygg_v1.build_pinned_ssh_argv(
            cfg, login or enrollment.login, ygg_v1.fleet_paths(root)["known_hosts"] / (alias + ".pub"),
            enrollment.pin["algorithm"], enrollment.host, command)
        return [argv[0], *ident, *argv[1:]], "pinned"
    return ["ssh", *ident, "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ForwardAgent=no",
            "-o", "ForwardX11=no", "-o", "ClearAllForwardings=yes", "-o", "PermitLocalCommand=no",
            "-o", "ConnectTimeout=10", "--", host, command], "ssh-config"


def call_gateway(host, key, command, stdin_bytes=None):
    argv, transport = ssh_argv(host, key, command)
    try:
        proc = subprocess.run(argv, input=stdin_bytes if stdin_bytes is not None else b"",
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused("host unreachable (" + type(exc).__name__ + ")", code=3, status="blocked")
    if proc.returncode == 255:
        raise Refused("ssh failed: " + proc.stderr.decode("utf-8", "replace").strip()[-300:], code=3, status="blocked")
    try:
        reply = json.loads(proc.stdout[:RESULT_CAP * 2].decode("utf-8"))
        if not isinstance(reply, dict):
            raise ValueError
    except (UnicodeDecodeError, ValueError):
        raise Refused("the host did not answer as a ygg ask gateway (is the key granted there?)", code=3,
                      status="blocked")
    reply["host"], reply["transport"] = host, transport
    return proc.returncode, reply


def cmd_submit(target, argv):
    o, pos = _opts(argv, {"--task-file": True, "--scope": True, "--class": True, "--key": True, "--json": False})
    host, sep, harness = target.rpartition(":")
    if pos or not sep or harness not in policy.HARNESSES or "--task-file" not in o or "--scope" not in o:
        raise Refused("usage: ygg ask <host>:<claude|codex> --task-file F --scope DIR[:ro|:rw] "
                      "[--class read] [--key K] [--json]", code=2)
    try:
        task = Path(o["--task-file"]).expanduser().read_bytes()
    except OSError as exc:
        raise Refused("cannot read task file (" + type(exc).__name__ + ")", code=2)
    if len(task) > policy.MAX_REQUEST:
        raise Refused("task file larger than %d bytes" % policy.MAX_REQUEST, code=2)
    scope = o["--scope"] if o["--scope"].endswith((":ro", ":rw")) else o["--scope"] + ":ro"
    req = {"harness": harness, "class": o.get("--class", "read"), "scope": scope,
           "task": task.decode("utf-8", "replace")}
    rc, reply = call_gateway(host, o.get("--key") or default_key(), "submit", json.dumps(req).encode("utf-8"))
    if o.get("--json"):
        emit(reply)
    elif reply.get("ok"):
        print("receipt %s (%s on %s, queued)" % (reply["receipt"], harness, host))
        print("next: ygg ask --result %s %s" % (host, reply["receipt"]))
    else:
        print("%s: %s" % (reply.get("status", "refused"), reply.get("error")), file=sys.stderr)
    return rc


def cmd_result(argv):
    o, pos = _opts(argv, {"--key": True, "--json": False})
    if len(pos) != 2 or not RECEIPT.fullmatch(pos[1]):
        raise Refused("usage: ygg ask --result <host> <receipt> [--key K] [--json]", code=2)
    rc, reply = call_gateway(pos[0], o.get("--key") or default_key(), "result " + pos[1])
    if o.get("--json"):
        emit(reply)
    elif not reply.get("ok"):
        print("%s: %s" % (reply.get("status", "refused"), reply.get("error")), file=sys.stderr)
    else:
        print("status %s%s" % (reply["status"], " (" + reply["reason"] + ")" if reply.get("reason") else ""))
        if reply.get("result"):
            print(reply["result"].rstrip("\n"))
        if reply.get("truncated"):
            print("[result truncated; sha256 of the full output %s]" % reply.get("result_sha256"))
    return rc


def cmd_shortcuts(argv):
    o, pos = _opts(argv, {"--dir": True, "--key": True, "--pairs": True, "--ygg-bin": True, "--json": False})
    if pos or "--pairs" not in o:
        raise Refused("usage: ygg ask shortcuts --pairs host:harness,... [--dir DIR] [--key K]", code=2)
    d = Path(o.get("--dir") or Path.home() / ".ygg" / "dots").expanduser()
    key = str(Path(o.get("--key") or default_key()).expanduser())
    program = o.get("--ygg-bin") or os.environ.get("YGG_ASK_YGG_BIN") or shutil.which("ygg") \
        or str(Path(__file__).resolve())
    want = {}
    for pair in _csv(o["--pairs"]):
        host, sep, harness = pair.rpartition(":")
        if not sep or harness not in policy.HARNESSES or not HOST.fullmatch(host):
            raise Refused("bad pair " + repr(pair) + "; expected host:claude or host:codex", code=2)
        want[harness + "-" + host.rpartition("@")[2]] = (host, harness)
    ensure_dir(d)
    q = shlex.quote
    written, pruned = [], []
    for name, (host, harness) in sorted(want.items()):
        body = ("#!/bin/sh\n%s: generated by `ygg ask shortcuts`; regenerated and pruned by it\n"
                'if [ "$1" = "--result" ]; then shift; exec %s ask --result %s "$@" --key %s; fi\n'
                'exec %s ask %s --key %s "$@"\n') % (
            SHORTCUT_MARK, q(program), q(host), q(key), q(program), q(host + ":" + harness), q(key))
        target = d / name
        if not (target.exists() and target.read_text(encoding="utf-8", errors="replace") == body):
            atomic_write(target, body, 0o755)
        written.append(name)
    for f in sorted(d.iterdir()):
        if f.name in want or not f.is_file() or f.is_symlink():
            continue
        try:
            head = f.read_bytes()[:200].decode("utf-8", "replace").split("\n")
        except OSError:
            continue
        if len(head) > 1 and head[1].startswith(SHORTCUT_MARK):
            f.unlink()
            pruned.append(f.name)
    result = {"ok": True, "dir": str(d), "written": written, "pruned": pruned}
    if o.get("--json"):
        emit(result)
    else:
        print("shortcuts in %s: %s%s" % (d, ", ".join(written) or "none",
                                         "; pruned " + ", ".join(pruned) if pruned else ""))
    return 0


# ── dispatch ─────────────────────────────────────────────────────────────────

def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["ask"]:          # forced command written against this file directly
        argv = argv[1:]
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
        return 0 if argv else 2
    head, rest = argv[0], argv[1:]
    table = {"gateway": cmd_gateway, "serve": cmd_serve, "shortcuts": cmd_shortcuts, "--result": cmd_result,
             "fleet-grant": cmd_grant, "fleet-revoke": cmd_revoke, "fleet-grants": cmd_grants}
    try:
        if head in table:
            return table[head](rest)
        if ":" in head and not head.startswith("-"):
            return cmd_submit(head, rest)
        raise Refused("unknown ask command " + repr(head) + "; see ygg ask --help", code=2)
    except Refused as exc:
        if "--json" in argv:
            emit({"ok": False, "status": exc.status, "error": str(exc)})
        else:
            print("ygg ask: " + str(exc), file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    raise SystemExit(main())
