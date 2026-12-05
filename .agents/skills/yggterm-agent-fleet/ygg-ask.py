#!/usr/bin/env python3
"""ygg ask: hand a bounded task to a named harness on another host.

TARGET HOST (the host whose harness does the work):
  ygg fleet setup [--owner LOGIN] [--snippet-out FILE] [--json]   dry run: prints the plan
  ygg fleet setup --apply                                         as root: account, sshd, spool
  ygg fleet grant <caller> --harness claude,codex --class read,repo-check
                  --scope <dir>:ro|rw --expires 30d [--key <pubkey-file>]
  ygg fleet revoke <caller>
  ygg fleet grants [--json]
  ygg ask serve --once [--board <board>]      run by the shipped user timer
  <lib>/ygg-ask.py gateway                    sshd ForceCommand for the receiving account
  <lib>/ygg-ask.py keys-sync                  as root: render the managed key file

CALLER (the machine that holds the caller key):
  ygg ask <host>:<harness> --task-file F --scope <dir>[:ro|:rw] [--class C] [--key K] [--json]
  ygg ask --result <host> <receipt> [--key K] [--json]
  ygg ask shortcuts --pairs host:harness,... [--dir DIR] [--key K]

Isolation model. Callers log in as a dedicated account whose sshd Match block
forces the gateway, exposes the authenticating key (ExposeAuthInfo), and
allows no tty, forwarding or user environment. The caller is whoever holds a
key bound to a current grant; nothing the caller types names it. The gateway
only validates and spools; it never runs a harness. The owner's watcher
re-checks the grant generation under the lifecycle lock, opens the granted
directory by a no-follow descriptor walk against its pinned identity, and
launches the harness inside bubblewrap with only that directory bound, a
fresh tmpfs home, and the harness binary and its auth file read-only.

What this does NOT do: it does not limit network egress (the harness needs
its provider), give claude a shell (repo-check through claude is read-only
reasoning), queue for quota, wait for results or reroute a refusal.
"""
import contextlib
import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import select
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:  # python3 -I does not add the script directory
    sys.path.insert(0, str(HERE))

import ygg_ask_policy as policy  # noqa: E402

MAX_STDIN = policy.MAX_REQUEST + 16384      # JSON envelope around the largest task
STDIN_DEADLINE = 15                         # seconds for a caller to deliver its request
RESULT_CAP = 65536                          # bytes of harness output kept and returned
OUTPUT_HARD_CAP = 16 << 20                  # bytes read before a job is stopped
REPLY_CAP = 262144                          # encoded gateway reply, both ends
INBOX_CAP = 200
LOCK_TIMEOUT = 60
HARNESS_TIMEOUT = int(os.environ.get("YGG_ASK_TIMEOUT", "1800"))
RECEIPT = re.compile(r"[0-9a-f]{32}\Z")
GATEWAY_COMMAND = re.compile(r"(submit|result [0-9a-f]{32})\Z")
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}\Z")
KEY_TYPES = frozenset({
    "ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
    "ssh-rsa", "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com",
})
SHORTCUT_MARK = "# ygg-ask-shortcut"
GATEWAY_REFUSAL = "gateway: only `submit` and `result <receipt>` are accepted"
CONF_NAME = "ygg-ask-system.json"
DEFAULTS = {"account": "yggask", "spool": "/var/lib/ygg-ask", "keys_file": "/etc/ygg-ask/keys/yggask",
            "lib_dir": "/usr/local/lib/ygg-ask", "python": "/usr/bin/python3",
            "sshd_dropin": "/etc/ssh/sshd_config.d/ygg-ask.conf", "sudoers": "/etc/sudoers.d/ygg-ask"}
MANAGED = re.compile(
    r'restrict,command="(?P<cmd>[^"\\]*)" (?P<type>[a-z0-9@.-]+) (?P<body>[A-Za-z0-9+/]+={0,2}) '
    r"ygg-ask caller=(?P<caller>[A-Za-z0-9][A-Za-z0-9_.-]{0,63}) principal=(?P<principal>[0-9a-f]{16}) "
    r"generation=(?P<generation>[0-9]{1,12})\Z")
JOB_HOME = "/job/home"
SANDBOX_ETC = ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/host.conf", "/etc/gai.conf",
               "/etc/passwd", "/etc/group", "/etc/localtime", "/etc/ssl", "/etc/ca-certificates",
               "/etc/pki", "/etc/alternatives", "/etc/ld.so.cache", "/etc/ld.so.conf", "/etc/ld.so.conf.d")


class Refused(Exception):
    def __init__(self, message, code=6, status="refused"):
        super().__init__(message)
        self.code, self.status = code, status


# ── configuration and storage ────────────────────────────────────────────────

def load_conf(trusted_only=False):
    """System configuration. The gateway and keys-sync (trusted_only) read ONLY
    the root-owned file beside their own script and never the environment.
    Owner-side commands may also use $YGG_ASK_CONF or the installed copy."""
    candidates = [HERE / CONF_NAME]
    if not trusted_only:
        if os.environ.get("YGG_ASK_CONF"):
            candidates = [Path(os.environ["YGG_ASK_CONF"])]
        else:
            candidates.append(Path(DEFAULTS["lib_dir"]) / CONF_NAME)
    data = None
    for c in candidates:
        try:
            data = json.loads(c.read_text(encoding="utf-8"))
            break
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            raise Refused("system configuration unreadable", code=3, status="blocked")
    if data is None:
        if trusted_only:
            raise Refused("ygg ask is not set up on this host", code=3, status="blocked")
        data = {}
    if not isinstance(data, dict):
        raise Refused("system configuration malformed", code=3, status="blocked")
    conf = dict(DEFAULTS)
    conf.update({k: v for k, v in data.items() if k in DEFAULTS or k in ("owner", "owner_home")})
    if not trusted_only:
        me = pwd.getpwuid(os.getuid())
        conf.setdefault("owner", me.pw_name)
        conf.setdefault("owner_home", str(Path.home()))
    for k in ("spool", "keys_file", "lib_dir", "python", "owner_home", "sshd_dropin", "sudoers"):
        v = conf.get(k)
        if not isinstance(v, str) or not v.startswith("/") or any(c in v for c in '"\\\n\r\x00 '):
            raise Refused("system configuration has an invalid " + k, code=3, status="blocked")
    return conf


def paths(conf):
    s, home = Path(conf["spool"]), Path(conf["owner_home"])
    g = s / "grants"
    return {"spool": s, "grants": g, "gen": g / ".generation", "lifecycle": g / ".lifecycle.lock",
            "serve_lock": g / ".serve.lock", "inbox": s / "inbox", "work": s / "work", "done": s / "done",
            "gw_ledger": s / "audit" / "gateway.ledger.jsonl", "keys": Path(conf["keys_file"]),
            "ask_ledger": home / ".ygg" / "ask" / "ledger.jsonl",
            "grant_ledger": home / ".ygg" / "fleet" / "grants.ledger.jsonl"}


def ensure_dir(path, mode=0o750):
    path.mkdir(parents=True, exist_ok=True, mode=mode)
    return path


def fsync_dir(path):
    fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path, data, mode=0o640):
    tmp = path.with_name("." + path.name + ".tmp-" + secrets.token_hex(4))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        os.fchmod(fd, mode)
        os.write(fd, data if isinstance(data, bytes) else data.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    fsync_dir(path.parent)


def append_ledger(path, record):
    try:
        ensure_dir(path.parent, 0o700)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, (json.dumps(dict(record, ts=round(time.time(), 3)), sort_keys=True) + "\n").encode())
        finally:
            os.close(fd)
    except OSError:
        pass   # the audit trail is best effort; it never decides anything


def read_json(path):
    try:
        with open(path, "rb") as fh:
            return json.loads(fh.read(4 << 20).decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def emit(obj):
    print(json.dumps(obj, sort_keys=True))


def printable(text):
    """Terminal-safe text: control characters other than newline and tab are escaped."""
    return "".join(c if c in "\n\t" or (ord(c) >= 32 and ord(c) != 127 and not 0x80 <= ord(c) < 0xa0)
                   else "\\x%02x" % ord(c) if ord(c) < 256 else "\\u%04x" % ord(c) for c in text)


@contextlib.contextmanager
def lifecycle(conf, create):
    """The one lock that serializes grant, revoke, key edits, admission and launch."""
    p = paths(conf)["lifecycle"]
    try:
        if create:
            ensure_dir(p.parent)
            fd = os.open(str(p), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o640)
        else:
            fd = os.open(str(p), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise Refused("lifecycle lock unavailable (is ygg ask set up?)", code=3, status="blocked")
    try:
        end = time.monotonic() + LOCK_TIMEOUT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > end:
                    raise Refused("busy; try again", code=3, status="blocked")
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def load_grant(conf, caller):
    g = read_json(paths(conf)["grants"] / (caller + ".json"))
    return g if isinstance(g, dict) and g.get("caller") == caller else None


def all_grants(conf):
    d = paths(conf)["grants"]
    out = []
    for f in sorted(d.glob("*.json")) if d.is_dir() else []:
        g = read_json(f)
        if isinstance(g, dict) and g.get("caller") == f.stem:
            out.append(g)
    return out


def next_generation(conf):
    p = paths(conf)["gen"]
    try:
        current = int(p.read_text().strip() or "0")
    except FileNotFoundError:
        current = 0
    except ValueError:
        raise Refused("generation counter is corrupt; refusing to reuse generations", code=3)
    atomic_write(p, str(current + 1) + "\n", 0o640)
    return current + 1


# ── keys ─────────────────────────────────────────────────────────────────────

def key_fingerprint(key_type, body):
    import base64
    import binascii
    if key_type not in KEY_TYPES:
        raise ValueError("unsupported key type")
    try:
        blob = base64.b64decode(body.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError):
        raise ValueError("key body is not base64")
    tlen = int.from_bytes(blob[:4], "big") if len(blob) >= 4 else -1
    if blob[4:4 + tlen].decode("ascii", "replace") != key_type:
        raise ValueError("key body does not match its type")
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")


def read_pubkey(path):
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused("cannot read public key file (" + type(exc).__name__ + ")", code=2)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if len(lines) != 1:
        raise Refused("public key file must hold exactly one key", code=2)
    parts = lines[0].split()
    if len(parts) < 2:
        raise Refused("public key must start with its key type and carry no options", code=2)
    try:
        fp = key_fingerprint(parts[0], parts[1])
    except ValueError as exc:
        raise Refused("public key rejected: " + str(exc), code=2)
    return {"type": parts[0], "body": parts[1], "fingerprint": fp}


def gateway_command(conf):
    return "%s -I -S %s/ygg-ask.py gateway" % (conf["python"], conf["lib_dir"])


def managed_entry(line):
    """A line is managed only if it is our full record with a valid key."""
    m = MANAGED.fullmatch(line)
    if not m:
        return None
    try:
        return dict(m.groupdict(), fingerprint=key_fingerprint(m["type"], m["body"]))
    except ValueError:
        return None


def line_fingerprints(line):
    """Every key a non-managed authorized_keys line could authorize."""
    toks, out = line.split(), set()
    for i, t in enumerate(toks[:-1]):
        if t in KEY_TYPES:
            with contextlib.suppress(ValueError):
                out.add(key_fingerprint(t, toks[i + 1]))
    return out


def render_keys(conf, grants, raw):
    """Unmanaged lines keep their exact bytes and order; managed lines are
    rendered from the current, unexpired grants and appended."""
    lines = raw.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    keep = []
    for ln in lines:
        try:
            managed = managed_entry(ln.decode("utf-8"))
        except UnicodeDecodeError:
            managed = None
        if managed is None:
            keep.append(ln)
    now = time.time()
    want = []
    for g in sorted(grants, key=lambda g: g["caller"]):
        k = g.get("key")
        if not k or not now < g.get("expires_at", 0):
            continue
        want.append(('restrict,command="%s" %s %s ygg-ask caller=%s principal=%s generation=%d' % (
            gateway_command(conf), k["type"], k["body"], g["caller"], g["principal"], g["generation"])).encode())
    out = keep + want
    return b"\n".join(out) + b"\n" if out else b""


def unmanaged_fingerprints(conf):
    p = paths(conf)["keys"]
    try:
        raw = p.read_bytes()
    except (FileNotFoundError, PermissionError):
        return set()
    out = set()
    for ln in raw.decode("utf-8", "replace").splitlines():
        if not ln.strip().startswith("#") and managed_entry(ln) is None:
            out |= line_fingerprints(ln)
    return out


def sync_keys_locked(conf):
    """Rewrite the managed key file. Caller holds the lifecycle lock."""
    p = paths(conf)["keys"]
    for q in (p, p.parent):
        if q.is_symlink():
            raise Refused("refusing to edit a key file reached through a symlink: " + str(q), code=6)
    raw = p.read_bytes() if p.exists() else b""
    new = render_keys(conf, all_grants(conf), raw)
    if new == raw:
        return "unchanged"
    if raw:
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
        bak = p.with_name(p.name + ".bak-" + stamp + "-" + secrets.token_hex(3))
        fd = os.open(str(bak), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
    atomic_write(p, new, 0o644)
    return "updated"


def keys_writable(conf):
    p = paths(conf)["keys"]
    return os.access(p, os.W_OK) if p.exists() else os.access(p.parent, os.W_OK)


def sync_keys_after_lock(conf):
    """When the owner cannot write the root-owned key file, setup's sudoers
    rule lets it run exactly the installed keys-sync."""
    lib = Path(conf["lib_dir"]) / "ygg-ask.py"
    cmd = ["sudo", "-n", conf["python"], "-I", "-S", str(lib), "keys-sync"]
    if lib.exists() and shutil.which("sudo"):
        try:
            if subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=60).returncode == 0:
                return "updated"
        except (OSError, subprocess.TimeoutExpired):
            pass
    return "pending: run " + shlex.join(cmd[:1] + cmd[2:])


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
                          "--key": True, "--json": False}, repeat=("--scope",))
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
        scopes = [policy.pin_scope(raw) for raw in o["--scope"]]
    except (ValueError, OSError, RuntimeError) as exc:
        raise Refused(str(exc), code=6 if "never grantable" in str(exc) else 2)
    key = read_pubkey(o["--key"]) if "--key" in o else None
    conf = load_conf()
    p = paths(conf)
    with lifecycle(conf, create=True):
        previous = load_grant(conf, caller)
        key = key or (previous or {}).get("key")
        if key:
            for g in all_grants(conf):
                if g["caller"] != caller and (g.get("key") or {}).get("fingerprint") == key["fingerprint"]:
                    raise Refused("this key is already bound to caller " + g["caller"])
            if key["fingerprint"] in unmanaged_fingerprints(conf):
                raise Refused("this key is already authorized in the key file outside ygg ask")
        now = time.time()
        grant = {"schema_version": 2, "caller": caller,
                 "principal": previous["principal"] if previous else secrets.token_hex(8),
                 "generation": next_generation(conf), "harnesses": harnesses, "classes": classes,
                 "scopes": scopes, "granted_at": round(now), "expires_at": round(now + lifetime), "key": key}
        ensure_dir(p["grants"])
        atomic_write(p["grants"] / (caller + ".json"), json.dumps(grant, indent=2, sort_keys=True) + "\n")
        key_state = sync_keys_locked(conf) if keys_writable(conf) else None
    if key_state is None:
        key_state = sync_keys_after_lock(conf)
    append_ledger(p["grant_ledger"], {"event": "grant", "caller": caller, "principal": grant["principal"],
                                      "generation": grant["generation"], "harnesses": harnesses,
                                      "classes": classes, "scopes": [s["path"] + ":" + s["mode"] for s in scopes],
                                      "expires_at": grant["expires_at"], "keys": key_state,
                                      "key_fingerprint": (key or {}).get("fingerprint")})
    result = {"ok": True, "grant": grant, "keys": key_state}
    if o.get("--json"):
        emit(result)
    else:
        print("granted %s (generation %d): %s / %s on %s until %s; keys %s" % (
            caller, grant["generation"], ",".join(harnesses), ",".join(classes),
            " ".join(s["path"] + ":" + s["mode"] for s in scopes),
            time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(grant["expires_at"])), key_state))
    return 0


def cmd_revoke(argv):
    o, pos = _opts(argv, {"--json": False})
    if len(pos) != 1 or not policy.CALLER.fullmatch(pos[0]):
        raise Refused("usage: ygg fleet revoke <caller>", code=2)
    caller = pos[0]
    conf = load_conf()
    p = paths(conf)
    with lifecycle(conf, create=True):
        gfile = p["grants"] / (caller + ".json")
        had = gfile.exists()
        if had:
            gfile.unlink()
            fsync_dir(gfile.parent)
        generation = next_generation(conf)
        key_state = sync_keys_locked(conf) if keys_writable(conf) else None
    if key_state is None:
        key_state = sync_keys_after_lock(conf)
    append_ledger(p["grant_ledger"], {"event": "revoke", "caller": caller, "had_grant": had,
                                      "generation": generation, "keys": key_state})
    result = {"ok": had, "caller": caller, "grant_removed": had, "keys": key_state}
    if o.get("--json"):
        emit(result)
    else:
        print("revoked %s: grant %s, keys %s" % (caller, "removed" if had else "absent", key_state))
    return 0 if had else 1


def cmd_grants(argv):
    o, pos = _opts(argv, {"--json": False})
    if pos:
        raise Refused("usage: ygg fleet grants [--json]", code=2)
    now, rows = time.time(), []
    for g in all_grants(load_conf()):
        exp = g.get("expires_at", 0)
        rows.append({"caller": g["caller"], "generation": g.get("generation"), "harnesses": g.get("harnesses"),
                     "classes": g.get("classes"),
                     "scopes": [s["path"] + ":" + s["mode"] for s in g.get("scopes") or []],
                     "expires_at": exp, "state": "active" if now < exp else "expired",
                     "key_fingerprint": (g.get("key") or {}).get("fingerprint")})
    if o.get("--json"):
        emit({"ok": True, "grants": rows})
    elif not rows:
        print("no grants on this host")
    else:
        for r in rows:
            print("%-20s %-8s %s / %s on %s until %s" % (
                r["caller"], r["state"], ",".join(r["harnesses"] or []), ",".join(r["classes"] or []),
                " ".join(r["scopes"]), time.strftime("%Y-%m-%d", time.gmtime(r["expires_at"] or 0))))
    return 0


def cmd_keys_sync(argv):
    if argv:
        raise Refused("usage: keys-sync (no arguments)", code=2)
    conf = load_conf(trusted_only=True)
    with lifecycle(conf, create=True):
        state = sync_keys_locked(conf)
    emit({"ok": True, "keys": state})
    return 0


# ── setup (target host, root) ────────────────────────────────────────────────

ACCEPT_ENV_OK = re.compile(r"(LANG|LC_\*|LC_[A-Z]+|LANGUAGE|COLORTERM|NO_COLOR)\Z")


def sshd_snippet(conf):
    return """# Managed by `ygg fleet setup`. Callers of `ygg ask` log in as {account}; the
# gateway is forced, the key that authenticated is exposed to it, and nothing
# else (tty, forwarding, user rc, passwords) is available to this account.
Match User {account}
    AuthorizedKeysFile {keys}
    AuthorizedKeysCommand none
    AuthenticationMethods publickey
    PubkeyAuthentication yes
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    HostbasedAuthentication no
    ForceCommand {force}
    ExposeAuthInfo yes
    PermitTTY no
    PermitUserRC no
    DisableForwarding yes
    AllowTcpForwarding no
    AllowStreamLocalForwarding no
    AllowAgentForwarding no
    X11Forwarding no
    PermitTunnel no
    MaxSessions 4
""".format(account=conf["account"], keys=conf["keys_file"], force=gateway_command(conf))


def check_effective(text, conf):
    """Violations in `sshd -T -C user=<account>,...` output; empty means safe."""
    seen = {}
    accept = []
    for ln in text.splitlines():
        k, _, v = ln.strip().partition(" ")
        if k == "acceptenv":
            accept += v.split()
        elif k:
            seen[k.lower()] = v.strip()
    want = {"forcecommand": gateway_command(conf), "authorizedkeysfile": conf["keys_file"],
            "authorizedkeyscommand": "none", "exposeauthinfo": "yes", "permittty": "no",
            "permituserrc": "no", "permituserenvironment": "no", "allowtcpforwarding": "no",
            "allowagentforwarding": "no", "x11forwarding": "no", "passwordauthentication": "no",
            "kbdinteractiveauthentication": "no", "strictmodes": "yes"}
    bad = ["%s is %r, needs %r" % (k, seen.get(k), v) for k, v in want.items() if seen.get(k) != v]
    bad += ["acceptenv lets the client set %s" % a for a in accept if not ACCEPT_ENV_OK.fullmatch(a)]
    return bad


def setup_plan(conf, owner, group):
    a, s = conf["account"], conf["spool"]
    lib = conf["lib_dir"]
    return [
        ("account", "useradd --system --user-group --home-dir %s/home --no-create-home --shell /bin/sh "
                    "--password '*' %s   (skipped if it exists)" % (s, a)),
        ("spool", "install -d -o root -g root -m 0755 %s" % s),
        ("spool", "install -d -o %s -g %s -m 2750 %s/grants %s/work %s/done" % (owner, a, s, s, s)),
        ("spool", "install -d -o %s -g %s -m 2770 %s/inbox" % (a, group, s)),
        ("spool", "install -d -o %s -g %s -m 0700 %s/audit" % (a, a, s)),
        ("spool", "install -o %s -g %s -m 0640 /dev/null %s/grants/.lifecycle.lock" % (owner, a, s)),
        ("keys", "install -d -o root -g root -m 0755 %s" % os.path.dirname(conf["keys_file"])),
        ("keys", "install -o root -g root -m 0644 /dev/null %s   (kept if present)" % conf["keys_file"]),
        ("code", "install -d -o root -g root -m 0755 %s; copy ygg-ask.py, ygg_ask_policy.py and %s "
                 "(root-owned, 0644/0755)" % (lib, CONF_NAME)),
        ("sshd", "write %s (the Match block below), then sshd -t" % conf["sshd_dropin"]),
        ("sshd", "sshd -T -C user=%s,host=localhost,addr=127.0.0.1 must pass check_effective; "
                 "otherwise the drop-in is removed and setup refuses" % a),
        ("sudoers", "write %s: %s ALL=(root) NOPASSWD: %s -I -S %s/ygg-ask.py keys-sync; visudo -cf" % (
            conf["sudoers"], owner, conf["python"], lib)),
        ("keys", "%s -I -S %s/ygg-ask.py keys-sync" % (conf["python"], lib)),
        ("sshd", "systemctl reload ssh"),
    ]


def _run(argv):
    r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise Refused("setup step failed: %s: %s" % (shlex.join(argv), r.stderr.strip()[-300:]), code=3)
    return r.stdout


def setup_apply(conf, owner, group):
    import grp
    a, s = conf["account"], Path(conf["spool"])
    try:
        pwd.getpwnam(a)
    except KeyError:
        _run(["useradd", "--system", "--user-group", "--home-dir", str(s / "home"), "--no-create-home",
              "--shell", "/bin/sh", "--password", "*", a])
    uid_o, uid_a = pwd.getpwnam(owner).pw_uid, pwd.getpwnam(a).pw_uid
    gid_a, gid_o = grp.getgrnam(a).gr_gid, grp.getgrnam(group).gr_gid

    def mk(path, uid, gid, mode):
        path.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            raise Refused("refusing symlinked setup path " + str(path), code=3)
        os.chown(path, uid, gid)
        os.chmod(path, mode)
    mk(s, 0, 0, 0o755)
    for d in ("grants", "work", "done"):
        mk(s / d, uid_o, gid_a, 0o2750)
    mk(s / "inbox", uid_a, gid_o, 0o2770)
    mk(s / "audit", uid_a, gid_a, 0o700)
    lock = s / "grants" / ".lifecycle.lock"
    lock.touch(exist_ok=True)
    os.chown(lock, uid_o, gid_a)
    os.chmod(lock, 0o640)
    keys = Path(conf["keys_file"])
    mk(keys.parent, 0, 0, 0o755)
    if not keys.exists():
        atomic_write(keys, b"", 0o644)
    lib = Path(conf["lib_dir"])
    mk(lib, 0, 0, 0o755)
    for name in ("ygg-ask.py", "ygg_ask_policy.py"):
        atomic_write(lib / name, (HERE / name).read_bytes(), 0o755 if name.endswith("ask.py") else 0o644)
    stored = {k: conf[k] for k in DEFAULTS}
    stored.update(owner=owner, owner_home=pwd.getpwnam(owner).pw_dir)
    atomic_write(lib / CONF_NAME, json.dumps(stored, indent=2, sort_keys=True) + "\n", 0o644)
    dropin = Path(conf["sshd_dropin"])
    atomic_write(dropin, sshd_snippet(conf), 0o644)
    try:
        _run(["sshd", "-t"])
        bad = check_effective(_run(["sshd", "-T", "-C", "user=%s,host=localhost,addr=127.0.0.1" % a]), conf)
        if bad:
            raise Refused("effective sshd configuration is unsafe: " + "; ".join(bad), code=6)
    except Refused:
        dropin.unlink()
        raise
    sudoers = Path(conf["sudoers"])
    tmp = sudoers.with_name(".ygg-ask.check")
    atomic_write(tmp, "%s ALL=(root) NOPASSWD: %s -I -S %s/ygg-ask.py keys-sync\n" % (
        owner, conf["python"], conf["lib_dir"]), 0o440)
    try:
        _run(["visudo", "-cf", str(tmp)])
        os.replace(tmp, sudoers)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
    with lifecycle(conf, create=True):
        sync_keys_locked(conf)
    _run(["systemctl", "reload", "ssh"])


def cmd_setup(argv):
    o, pos = _opts(argv, {"--apply": False, "--owner": True, "--snippet-out": True, "--json": False})
    if pos:
        raise Refused("usage: ygg fleet setup [--apply] [--owner LOGIN] [--snippet-out FILE] [--json]", code=2)
    conf = load_conf()
    owner = o.get("--owner") or os.environ.get("SUDO_USER") or conf["owner"]
    try:
        group = __import__("grp").getgrgid(pwd.getpwnam(owner).pw_gid).gr_name
    except KeyError:
        raise Refused("unknown owner login " + owner, code=2)
    snippet = sshd_snippet(conf)
    if o.get("--snippet-out"):
        Path(o["--snippet-out"]).write_text(snippet)
    plan = setup_plan(conf, owner, group)
    if o.get("--apply"):
        if os.geteuid() != 0:
            raise Refused("setup --apply changes sshd and creates an account; run it as root", code=6)
        setup_apply(conf, owner, group)
        emit({"ok": True, "applied": True, "steps": [s for _, s in plan]})
        return 0
    if o.get("--json"):
        emit({"ok": True, "applied": False, "steps": [{"area": a, "step": s} for a, s in plan],
              "sshd_snippet": snippet,
              "apply": "sudo %s -I %s fleet-setup --apply --owner %s" % (sys.executable, Path(__file__).resolve(),
                                                                          owner)})
    else:
        print("ygg fleet setup: DRY RUN, nothing was changed. Steps --apply would take:")
        for area, step in plan:
            print("  [%s] %s" % (area, step))
        print("\nsshd drop-in:\n" + snippet)
        print("apply with: sudo %s -I %s fleet-setup --apply --owner %s" % (sys.executable,
                                                                           Path(__file__).resolve(), owner))
    return 0


# ── gateway (sshd ForceCommand, receiving account) ───────────────────────────

def identify(conf):
    """The caller is the grant whose key authenticated this session."""
    path = os.environ.get("SSH_USER_AUTH", "")
    try:
        with open(path, "rb") as fh:
            lines = fh.read(65536).decode("utf-8").splitlines()
    except (OSError, UnicodeDecodeError, ValueError):
        raise Refused("caller not recognised")
    keys = [ln.split() for ln in lines if ln.startswith("publickey ")]
    if len(keys) != 1 or len(keys[0]) < 3:
        raise Refused("caller not recognised")
    try:
        fp = key_fingerprint(keys[0][1], keys[0][2])
    except ValueError:
        raise Refused("caller not recognised")
    found = [g for g in all_grants(conf) if (g.get("key") or {}).get("fingerprint") == fp]
    if len(found) != 1:
        raise Refused("caller not recognised")
    if not time.time() < found[0].get("expires_at", 0):
        raise Refused("grant expired", status="refused-by-grant")
    return found[0]


def read_stdin(limit, deadline):
    end, buf = time.monotonic() + deadline, bytearray()
    while True:
        left = end - time.monotonic()
        if left <= 0:
            raise Refused("request not received in time")
        ready, _, _ = select.select([0], [], [], left)
        if not ready:
            continue
        chunk = os.read(0, 65536)
        if not chunk:
            return bytes(buf)
        buf += chunk
        if len(buf) > limit:
            raise Refused("request too large (limit %d bytes)" % limit)


def gateway_submit(conf, ident):
    raw = read_stdin(MAX_STDIN, STDIN_DEADLINE)
    try:
        req = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("request is not JSON")
    if not isinstance(req, dict) or set(req) != {"harness", "class", "scope", "task"} \
            or not all(isinstance(v, str) for v in req.values()):
        raise Refused("request must be an object with exactly harness, class, scope and task strings")
    p = paths(conf)
    with lifecycle(conf, create=False):
        grant = load_grant(conf, ident["caller"])
        if grant is None or (grant["principal"], grant["generation"]) != (ident["principal"], ident["generation"]):
            raise Refused("grant changed during the request; retry", status="refused-by-grant")
        reason, scope = policy.admit(grant, req, conf["owner_home"])
        if reason:
            append_ledger(p["gw_ledger"], {"event": "refused-by-grant", "caller": ident["caller"],
                                           "reason": reason, "harness": req["harness"], "class": req["class"]})
            raise Refused(reason, status="refused-by-grant")
        if len(list(p["inbox"].glob("*.json"))) >= INBOX_CAP:
            raise Refused("spool full; try later", status="blocked")
        index, rel, mode = scope
        seed = json.dumps({"caller": ident["caller"], "request": req, "time_ns": time.time_ns(),
                           "nonce": secrets.token_hex(8)}, sort_keys=True)
        receipt = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
        record = {"receipt": receipt, "caller": ident["caller"], "principal": grant["principal"],
                  "generation": grant["generation"], "harness": req["harness"], "class": req["class"],
                  "scope_index": index, "rel": rel, "mode": mode,
                  "scope": "/".join([grant["scopes"][index]["path"]] + rel) + ":" + mode,
                  "task": req["task"], "submitted_at": round(time.time(), 3),
                  "request_sha256": hashlib.sha256(json.dumps(req, sort_keys=True).encode()).hexdigest()}
        atomic_write(p["inbox"] / (receipt + ".json"), json.dumps(record, sort_keys=True), 0o640)
    append_ledger(p["gw_ledger"], {"event": "submitted", "caller": ident["caller"], "receipt": receipt,
                                   "generation": grant["generation"], "scope": record["scope"]})
    return {"ok": True, "receipt": receipt, "status": "queued"}


def find_receipt(conf, receipt):
    p = paths(conf)
    for _ in range(4):   # a request moves inbox -> work -> done; look again across a rename
        for state, d in (("done", p["done"]), ("running", p["work"]), ("queued", p["inbox"])):
            rec = read_json(d / (receipt + ".json"))
            if isinstance(rec, dict):
                return state, rec
        time.sleep(0.05)
    return None, None


def capped_reply(rec, receipt):
    out = {k: rec.get(k) for k in ("status", "reason", "harness", "finished_at", "output_bytes", "output_sha256")}
    text = rec.get("result") or ""
    truncated = bool(rec.get("truncated"))
    while True:
        reply = dict(out, ok=True, receipt=receipt, result=text, truncated=truncated,
                     result_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest())
        if len(json.dumps(reply, sort_keys=True).encode("utf-8")) <= REPLY_CAP:
            return reply
        text, truncated = text[:len(text) // 2], True


def gateway_result(conf, ident, receipt):
    state, rec = find_receipt(conf, receipt)
    # Another principal's receipt answers exactly like a missing one: no oracle.
    if rec is None or (rec.get("caller"), rec.get("principal")) != (ident["caller"], ident["principal"]):
        raise Refused("unknown receipt")
    if state != "done":
        return {"ok": True, "receipt": receipt, "status": state}
    return capped_reply(rec, receipt)


def cmd_gateway(argv):
    try:
        original = os.environ.get("SSH_ORIGINAL_COMMAND", "")
        if argv or not GATEWAY_COMMAND.fullmatch(original):
            raise Refused(GATEWAY_REFUSAL)
        conf = load_conf(trusted_only=True)
        ident = identify(conf)
        if original == "submit":
            result = gateway_submit(conf, ident)
        else:
            result = gateway_result(conf, ident, original[len("result "):])
    except Refused as exc:
        emit({"ok": False, "status": exc.status, "error": str(exc)})
        return exc.code
    except OSError:
        emit({"ok": False, "status": "blocked", "error": "spool unavailable on this host"})
        return 3
    emit(result)
    return 0


# ── serve (target host, owner) ───────────────────────────────────────────────

PROMPT = """You are serving a delegated request on this host, from caller "{caller}", under a grant.
Class: {klass}. Your working directory /work is the granted scope ({mode}); nothing else of this
host's files is available to you. Never send mail or messages, spend money, file anything, export
credentials or switch accounts; those are owner gates and no grant can carry them.
If you will not do the task, make the first line of your reply "DECLINED: <reason>".
If you cannot complete it, make the first line "BLOCKED: <reason>".
--- task ---
{task}
"""
CODEX_CONFIG = b'# written by ygg ask for one sandboxed job\napproval_policy = "never"\n'


def harness_binds(name):
    """(path to run inside, host paths to bind read-only at the same place)."""
    exe = shutil.which(name)
    if not exe:
        return None, []
    real = os.path.realpath(exe)
    binds = [real]
    parts = Path(real).parts
    if "node_modules" in parts:
        i = len(parts) - 1 - parts[::-1].index("node_modules")
        width = 3 if i + 1 < len(parts) and parts[i + 1].startswith("@") else 2
        binds = [str(Path(*parts[:i + width]))]
    try:
        with open(real, "rb") as fh:
            head = fh.read(256).split(b"\n", 1)[0].decode("utf-8", "replace")
    except OSError:
        head = ""
    if head.startswith("#!"):
        words = head[2:].split()
        interp = (shutil.which(words[1]) if words and words[0].endswith("/env") and len(words) > 1
                  else (words[0] if words else None))
        if interp:
            interp = os.path.realpath(interp)
            if not interp.startswith(("/usr/", "/bin/")):
                binds.append(interp)
    return real, binds


def harness_inner(harness, exe, mode):
    if harness == "codex":
        return [exe, "exec", "--skip-git-repo-check", "--ignore-user-config", "--ephemeral",
                "--sandbox", "read-only" if mode == "ro" else "workspace-write", "-C", "/work", "-"]
    tools = "Read,Grep,Glob" if mode == "ro" else "Read,Grep,Glob,Edit,Write"
    return [exe, "-p", "--output-format", "text", "--tools", tools, "--strict-mcp-config",
            "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "user", "--disable-slash-commands",
            "--permission-mode", "dontAsk" if mode == "ro" else "acceptEdits"]


def sandbox_argv(conf, rec, scope_fd, data_fd):
    """bubblewrap: system dirs read-only, a fresh tmpfs home, the scope at
    /work by descriptor, the harness and its auth file read-only. The owner's
    home, the spool and every other caller's files are simply not there."""
    exe, binds = harness_binds(rec["harness"])
    if not exe:
        return None
    a = ["bwrap", "--unshare-all", "--share-net", "--die-with-parent", "--new-session", "--clearenv",
         "--ro-bind", "/usr", "/usr"]
    for d in ("/bin", "/sbin", "/lib", "/lib32", "/lib64"):
        if os.path.islink(d):
            a += ["--symlink", os.readlink(d), d]
        elif os.path.isdir(d):
            a += ["--ro-bind", d, d]
    for e in SANDBOX_ETC:
        a += ["--ro-bind-try", e, e]
    a += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/home", "--tmpfs", "/job", "--dir", JOB_HOME]
    for b in binds:
        a += ["--ro-bind", b, b]
    home = Path(conf["owner_home"])
    env = {"HOME": JOB_HOME, "LANG": "C.UTF-8", "TERM": "dumb", "YGG_ASK_RECEIPT": rec["receipt"],
           "YGG_ASK_CALLER": rec["caller"],
           "PATH": ":".join(dict.fromkeys([os.path.dirname(b) for b in binds[1:]] +
                                          ["/usr/local/bin", "/usr/bin", "/bin"]))}
    for k in ("http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    if rec["harness"] == "claude":
        a += ["--dir", JOB_HOME + "/.claude", "--ro-bind-try", str(home / ".claude" / ".credentials.json"),
              JOB_HOME + "/.claude/.credentials.json"]
    else:
        codex_home = JOB_HOME + "/.codex"
        a += ["--dir", codex_home, "--ro-bind-try", str(home / ".codex" / "auth.json"), codex_home + "/auth.json",
              "--ro-bind-data", str(data_fd), codex_home + "/config.toml"]
        env["CODEX_HOME"] = codex_home
    a += ["--ro-bind-fd" if rec["mode"] == "ro" else "--bind-fd", str(scope_fd), "/work", "--chdir", "/work"]
    for k, v in sorted(env.items()):
        a += ["--setenv", k, v]
    return a + ["--"] + harness_inner(rec["harness"], exe, rec["mode"])


def launch(conf, rec):
    """Final admission and process start under the lifecycle lock.
    -> (proc, None, None) or (None, status, reason)."""
    with lifecycle(conf, create=True):
        grant = load_grant(conf, rec["caller"])
        if grant is None:
            return None, "refused-by-grant", "grant revoked"
        if (grant.get("principal"), grant.get("generation")) != (rec["principal"], rec["generation"]):
            return None, "refused-by-grant", "grant changed since admission (generation %s, now %s)" % (
                rec["generation"], grant.get("generation"))
        if not time.time() < grant.get("expires_at", 0):
            return None, "refused-by-grant", "grant expired"
        if rec["harness"] not in grant["harnesses"] or rec["class"] not in grant["classes"]:
            return None, "refused-by-grant", "harness or class no longer granted"
        try:
            scope = grant["scopes"][rec["scope_index"]]
        except (IndexError, TypeError, KeyError):
            return None, "refused-by-grant", "scope no longer granted"
        if scope["mode"] == "ro" and rec["mode"] != "ro":
            return None, "refused-by-grant", "read-write requested under a read-only grant"
        if not shutil.which("bwrap"):
            return None, "blocked", "bubblewrap is not installed on this host"
        try:
            scope_fd = policy.open_scope(scope, rec["rel"])
        except (policy.ScopeChanged, ValueError, OSError) as exc:
            return None, "blocked", "scope changed: " + str(exc)
        data_r = None
        try:
            data_r, data_w = os.pipe()
            os.write(data_w, CODEX_CONFIG)
            os.close(data_w)
            argv = sandbox_argv(conf, rec, scope_fd, data_r)
            if argv is None:
                return None, "blocked", rec["harness"] + " is not installed on this host"
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, pass_fds=(scope_fd, data_r),
                                    start_new_session=True, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")})
        except OSError as exc:
            return None, "blocked", "sandbox failed to start (" + type(exc).__name__ + ")"
        finally:
            os.close(scope_fd)
            if data_r is not None:
                os.close(data_r)
    return proc, None, None


def collect(proc, prompt):
    """Stream output under a hard budget. -> (status, reason, kept, total, sha, rc)."""
    def feed():
        with contextlib.suppress(OSError, ValueError):
            proc.stdin.write(prompt)
            proc.stdin.close()
    threading.Thread(target=feed, daemon=True).start()
    kept, total, digest = bytearray(), 0, hashlib.sha256()
    end = time.monotonic() + HARNESS_TIMEOUT
    fd = proc.stdout.fileno()
    stop = None
    while True:
        left = end - time.monotonic()
        if left <= 0:
            stop = "harness timed out after %ds" % HARNESS_TIMEOUT
            break
        ready, _, _ = select.select([fd], [], [], min(left, 1.0))
        if not ready:
            continue
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        total += len(chunk)
        digest.update(chunk)
        if len(kept) < RESULT_CAP:
            kept += chunk[:RESULT_CAP - len(kept)]
        if total > OUTPUT_HARD_CAP:
            stop = "output exceeded %d bytes; job stopped" % OUTPUT_HARD_CAP
            break
    if stop:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    try:
        rc = proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        rc = proc.wait()
    proc.stdout.close()
    sha = digest.hexdigest()
    if stop:
        return "blocked", stop, bytes(kept), total, sha, rc
    first = bytes(kept).decode("utf-8", "replace").lstrip().split("\n", 1)[0]
    if rc != 0:
        return "blocked", "harness exited %d" % rc, bytes(kept), total, sha, rc
    if first.startswith("DECLINED:"):
        return "declined", first[9:].strip()[:500], bytes(kept), total, sha, rc
    if first.startswith("BLOCKED:"):
        return "blocked", first[8:].strip()[:500], bytes(kept), total, sha, rc
    return "done", None, bytes(kept), total, sha, rc


def mirror(board, rec):
    """One audit line, best effort. The board is never read back as authority."""
    if not board or not shutil.which("msgboard"):
        return False
    line = "ygg ask: receipt %s caller %s harness %s status %s output-sha256 %s" % (
        rec["receipt"], rec["caller"], rec["harness"], rec["status"], (rec.get("output_sha256") or "-")[:16])
    key = hashlib.sha256((rec["receipt"] + rec["status"]).encode()).hexdigest()
    try:
        return subprocess.run(["msgboard", "post", board, "--kind", "note", "--body", line, "--harness", "ygg-ask",
                               "--tags", "ygg-ask", "--idempotency-key", key], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def finish(conf, rec, status, reason, kept=b"", total=0, sha=None, exit_code=None, board=None):
    p = paths(conf)
    text = kept.decode("utf-8", "replace") if kept else None
    done = {k: rec.get(k) for k in ("receipt", "caller", "principal", "generation", "harness", "class", "scope",
                                    "submitted_at", "request_sha256")}
    done.update(status=status, reason=reason, exit_code=exit_code, finished_at=round(time.time(), 3),
                result=text, truncated=total > len(kept), output_bytes=total, output_sha256=sha,
                result_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest() if text is not None else None)
    done["mirrored"] = mirror(board, done)
    target = p["done"] / (rec["receipt"] + ".json")
    if not target.exists():           # a completion is never overwritten
        atomic_write(target, json.dumps(done, sort_keys=True), 0o640)
    with contextlib.suppress(FileNotFoundError):
        (p["work"] / (rec["receipt"] + ".json")).unlink()
        fsync_dir(p["work"])
    append_ledger(p["ask_ledger"], {"event": "served", "receipt": rec["receipt"], "caller": rec["caller"],
                                    "status": status, "reason": reason, "output_sha256": sha})
    return done


def valid_record(rec):
    return (isinstance(rec, dict) and RECEIPT.fullmatch(str(rec.get("receipt", "")))
            and policy.CALLER.fullmatch(str(rec.get("caller", ""))) and rec.get("harness") in policy.HARNESSES
            and rec.get("mode") in ("ro", "rw") and isinstance(rec.get("rel"), list)
            and isinstance(rec.get("scope_index"), int) and isinstance(rec.get("task"), str))


def cmd_serve(argv):
    o, pos = _opts(argv, {"--once": False, "--board": True, "--json": False})
    if pos or not o.get("--once"):
        raise Refused("usage: ygg ask serve --once [--board BOARD] (the timer provides the loop)", code=2)
    board = o.get("--board") or os.environ.get("YGG_ASK_AUDIT_BOARD")
    conf = load_conf()
    p = paths(conf)
    for d in ("grants", "inbox", "work", "done"):
        ensure_dir(p[d])
    lock = os.open(str(p["serve_lock"]), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            emit({"ok": True, "busy": True, "served": []})
            return 0
        served = []
        # Under the serve lock anything in work/ belongs to a server that died.
        # A completion already published is kept; anything else is closed as
        # interrupted and never re-run.
        for f in sorted(p["work"].glob("*.json")):
            if (p["done"] / f.name).exists():
                f.unlink()
                fsync_dir(p["work"])
                continue
            rec = read_json(f)
            if valid_record(rec):
                served.append(finish(conf, rec, "blocked", "interrupted: the server stopped mid-run", board=board))
            else:
                f.unlink()
        for f in sorted(p["inbox"].glob("*.json"), key=lambda x: (x.stat().st_mtime, x.name)):
            claimed = p["work"] / f.name
            try:
                os.rename(f, claimed)      # the claim: exactly one renamer wins
            except FileNotFoundError:
                continue
            fsync_dir(p["inbox"])
            fsync_dir(p["work"])
            rec = read_json(claimed)
            if not valid_record(rec) or claimed.name != rec["receipt"] + ".json":
                claimed.unlink()
                continue
            if (p["done"] / claimed.name).exists():
                claimed.unlink()
                continue
            proc, status, reason = launch(conf, rec)
            if proc is None:
                served.append(finish(conf, rec, status, reason, board=board))
                continue
            prompt = PROMPT.format(caller=rec["caller"], klass=rec["class"], mode=rec["mode"],
                                   task=rec["task"]).encode("utf-8")
            status, reason, kept, total, sha, rc = collect(proc, prompt)
            served.append(finish(conf, rec, status, reason, kept, total, sha, rc, board=board))
        emit({"ok": True, "busy": False,
              "served": [{"receipt": d["receipt"], "status": d["status"]} for d in served]})
        return 0
    finally:
        os.close(lock)


# ── caller side ──────────────────────────────────────────────────────────────

def default_key():
    return os.environ.get("YGG_ASK_KEY") or str(Path.home() / ".ssh" / "id_ygg_ask")


def caller_ssh_config(host, key, account):
    """Write a per-host ssh config that uses exactly the delegation key, never
    a shared master connection, and the pinned host key when enrolled."""
    if not HOST.fullmatch(host):
        raise Refused("invalid host (an alias like buildbox; the login is always the ask account)", code=2)
    key = str(Path(key).expanduser().absolute())
    if not Path(key).is_file():
        raise Refused("caller key not found: " + key, code=2)
    hostname, known, algos, transport = host, str(Path.home() / ".ssh" / "known_hosts"), None, "known-hosts"
    try:
        import ygg_v1
    except ImportError:
        ygg_v1 = None
    if ygg_v1 is not None:
        root = ygg_v1.resolve_ygg_root()
        try:
            hosts_doc = ygg_v1.read_fleet_views(root, read_only=True)[0]
        except Exception as exc:
            raise Refused("fleet registry unreadable (%s); refusing to guess trust" % exc, code=3, status="blocked")
        entry = (hosts_doc.get("hosts") or {}).get(host)
        if entry is not None:
            try:
                enr = ygg_v1.Enrollment(root, host, entry)
            except Exception as exc:
                raise Refused("host %s is enrolled but its pinned host key is missing or invalid (%s); "
                              "re-run ygg join" % (host, getattr(exc, "error_code", exc)), code=3, status="blocked")
            hostname, transport = enr.host, "pinned"
            known = str(ygg_v1.fleet_paths(root)["known_hosts"] / (host + ".pub"))
            algos = ygg_v1.host_key_algorithms_for(enr.pin["algorithm"])
    lines = ["# generated by ygg ask for one host; regenerated on every call", "Host ygg-ask-" + host,
             "    HostName " + hostname, "    User " + account, "    IdentityFile " + key,
             "    IdentitiesOnly yes", "    IdentityAgent none", "    PubkeyAuthentication yes",
             "    PasswordAuthentication no", "    KbdInteractiveAuthentication no",
             "    HostbasedAuthentication no", "    GSSAPIAuthentication no",
             "    PreferredAuthentications publickey", "    ControlMaster no", "    ControlPath none",
             "    ControlPersist no", "    BatchMode yes", "    StrictHostKeyChecking yes",
             "    UserKnownHostsFile " + known, "    GlobalKnownHostsFile /dev/null", "    UpdateHostKeys no",
             "    VerifyHostKeyDNS no", "    CheckHostIP no", "    ForwardAgent no", "    ForwardX11 no",
             "    ClearAllForwardings yes", "    PermitLocalCommand no", "    RequestTTY no",
             "    ConnectTimeout 10", "    LogLevel ERROR"]
    if algos:
        lines.append("    HostKeyAlgorithms " + algos)
    for v in (key, known, hostname):
        if any(c in v for c in ' "\\\n\r\t'):
            raise Refused("paths with spaces or quotes cannot be written into the ssh config", code=2)
    d = ensure_dir(Path.home() / ".ygg" / "ask" / "ssh", 0o700)
    conf_path = d / (host + ".conf")
    atomic_write(conf_path, "\n".join(lines) + "\n", 0o600)
    return conf_path, transport


def call_gateway(host, key, command, account, stdin_bytes=b""):
    conf_path, transport = caller_ssh_config(host, key, account)
    argv = ["ssh", "-F", str(conf_path), "-T", "ygg-ask-" + host, command]
    try:
        proc = subprocess.run(argv, input=stdin_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused("host unreachable (" + type(exc).__name__ + ")", code=3, status="blocked")
    if proc.returncode == 255:
        raise Refused("ssh failed: " + printable(proc.stderr.decode("utf-8", "replace").strip()[-300:]), code=3,
                      status="blocked")
    if len(proc.stdout) > REPLY_CAP + 4096:
        raise Refused("the host's reply exceeds the reply limit", code=3, status="blocked")
    try:
        reply = json.loads(proc.stdout.decode("utf-8"))
        if not isinstance(reply, dict):
            raise ValueError
    except (UnicodeDecodeError, ValueError):
        raise Refused("the host did not answer as a ygg ask gateway (is the key granted there?)", code=3,
                      status="blocked")
    reply["host"], reply["transport"] = host, transport
    return proc.returncode, reply


def cmd_submit(target, argv):
    o, pos = _opts(argv, {"--task-file": True, "--scope": True, "--class": True, "--key": True,
                          "--account": True, "--json": False})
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
    req = {"harness": harness, "class": o.get("--class", "read"), "scope": o["--scope"],
           "task": task.decode("utf-8", "replace")}
    rc, reply = call_gateway(host, o.get("--key") or default_key(), "submit", o.get("--account", "yggask"),
                             json.dumps(req).encode("utf-8"))
    if o.get("--json"):
        emit(reply)
    elif reply.get("ok"):
        print("receipt %s (%s on %s, queued)" % (reply["receipt"], harness, host))
        print("next: ygg ask --result %s %s" % (host, reply["receipt"]))
    else:
        print(printable("%s: %s" % (reply.get("status", "refused"), reply.get("error"))), file=sys.stderr)
    return rc


def cmd_result(argv):
    o, pos = _opts(argv, {"--key": True, "--account": True, "--json": False})
    if len(pos) != 2 or not RECEIPT.fullmatch(pos[1]):
        raise Refused("usage: ygg ask --result <host> <receipt> [--key K] [--json]", code=2)
    rc, reply = call_gateway(pos[0], o.get("--key") or default_key(), "result " + pos[1],
                             o.get("--account", "yggask"))
    if o.get("--json"):
        emit(reply)
    elif not reply.get("ok"):
        print(printable("%s: %s" % (reply.get("status", "refused"), reply.get("error"))), file=sys.stderr)
    else:
        print(printable("status %s%s" % (reply.get("status"), " (" + str(reply["reason"]) + ")"
                                         if reply.get("reason") else "")))
        if reply.get("result"):
            print(printable(str(reply["result"]).rstrip("\n")))
        if reply.get("truncated"):
            print("[result truncated; %s bytes of output, sha256 %s]" % (reply.get("output_bytes"),
                                                                          reply.get("output_sha256")))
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
        want[harness + "-" + host] = (host, harness)
    ensure_dir(d, 0o755)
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
    if argv[:1] == ["gateway"]:          # the forced command: nothing else runs first
        return cmd_gateway(argv[1:])
    if argv[:1] == ["ask"]:
        argv = argv[1:]
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
        return 0 if argv else 2
    head, rest = argv[0], argv[1:]
    table = {"serve": cmd_serve, "shortcuts": cmd_shortcuts, "--result": cmd_result, "keys-sync": cmd_keys_sync,
             "fleet-grant": cmd_grant, "fleet-revoke": cmd_revoke, "fleet-grants": cmd_grants,
             "fleet-setup": cmd_setup}
    try:
        if head == "gateway":
            raise Refused("the gateway runs only as the sshd forced command", code=2)
        if head in table:
            return table[head](rest)
        if ":" in head and not head.startswith("-"):
            return cmd_submit(head, rest)
        raise Refused("unknown ask command " + repr(head) + "; see ygg ask --help", code=2)
    except Refused as exc:
        if "--json" in argv:
            emit({"ok": False, "status": exc.status, "error": str(exc)})
        else:
            print("ygg ask: " + printable(str(exc)), file=sys.stderr)
        return exc.code


if __name__ == "__main__":
    raise SystemExit(main())
