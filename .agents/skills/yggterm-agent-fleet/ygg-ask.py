#!/usr/bin/env python3
"""ygg ask: hand a bounded task to a named harness on another host.

TARGET HOST (the host whose harness does the work):
  ygg fleet setup [--owner LOGIN] [--snippet-out FILE] [--json]   dry run: prints the plan
  ygg fleet setup --apply                                         as root: account, sshd, spool
  ygg fleet grant <caller> --harness claude,codex --class read,repo-check
                  --scope <dir>:ro|rw --expires 30d [--key <pubkey-file> [--replace-key]]
  ygg fleet revoke <caller>
  ygg fleet grants [--json]
  ygg ask serve --once [--board <board>]      run by the shipped user timer
  <lib>/ygg-ask.py gateway                    sshd ForceCommand for the receiving account
  <lib>/ygg-ask-keys-sync                     as root (sudoers): render the managed key file

CALLER (the machine that holds the caller key):
  ygg ask <host>:<harness> --task-file F --scope <dir>[:ro|:rw] [--class C] [--key K] [--known-hosts F] [--json]
  ygg ask --result <host> <receipt> [--key K] [--known-hosts F] [--json]
  ygg ask shortcuts --pairs host:harness,... [--dir DIR] [--key K]

Isolation model. Callers log in as a dedicated account whose sshd Match block
forces the gateway and exposes the authenticating key. The caller is whoever
holds a key bound to a current grant, checked under the lifecycle lock on
every call. The gateway only validates and spools. The owner's watcher
re-checks the grant generation under the same lock, opens the granted
directory by a no-follow descriptor walk against its pinned identity, refuses
a scope with nested mounts or sockets, and runs the harness in bubblewrap
with its own network namespace: only the scope at /work, a size-limited tmpfs
home, the harness binary, and a Unix socket to a per-job broker.

The broker (D21) runs on the host for one job. It holds the real provider
credential, which never enters the sandbox, and forwards only that job's
model requests: one fixed upstream, an endpoint allowlist, a per-job token,
request and byte budgets, and expiry when the job ends. Inside the sandbox a
small forwarder exposes the broker on the sandbox's own loopback, and the
harness is pointed at it with its documented base-URL setting.

Offered harnesses. A harness is offered only when the owner has placed a
provider API key for the broker (claude: an Anthropic API key, codex: an
OpenAI API key). Subscription sign-ins (Claude account login, ChatGPT login)
are NOT offered: their backends are not documented base-URL targets.
"""
import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import pwd
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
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
BROKER_PORT = 18080
RECEIPT = re.compile(r"[0-9a-f]{32}\Z")
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
GATEWAY_COMMAND = re.compile(r"(submit|result [0-9a-f]{32})\Z")
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}\Z")
KEY_TYPES = frozenset({
    "ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
    "ssh-rsa", "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com",
})
SHORTCUT_MARK = "# ygg-ask-shortcut"
GATEWAY_REFUSAL = "gateway: only `submit` and `result <receipt>` are accepted"
CONF_NAME = "ygg-ask-system.json"
KEYS_SYNC_WRAPPER = "ygg-ask-keys-sync"
DEFAULTS = {"account": "yggask", "spool": "/var/lib/ygg-ask", "keys_file": "/etc/ygg-ask/keys/yggask",
            "lib_dir": "/usr/local/lib/ygg-ask", "python": "/usr/bin/python3",
            "sshd_dropin": "/etc/ssh/sshd_config.d/ygg-ask.conf", "sudoers": "/etc/sudoers.d/ygg-ask"}
PATH_KEYS = tuple(k for k in DEFAULTS if k != "account") + ("owner_home",)
LOGIN = re.compile(r"[a-z_][a-z0-9_-]{0,31}\Z")
MANAGED = re.compile(
    r'restrict,command="(?P<cmd>[^"\\]*)" (?P<type>[a-z0-9@.-]+) (?P<body>[A-Za-z0-9+/]+={0,2}) '
    r"ygg-ask caller=(?P<caller>[A-Za-z0-9][A-Za-z0-9_.-]{0,63}) principal=(?P<principal>[0-9a-f]{16}) "
    r"generation=(?P<generation>[0-9]{1,12})\Z")
JOB = "/job"
JOB_HOME = JOB + "/home"
SANDBOX_ETC = ("/etc/hosts", "/etc/nsswitch.conf", "/etc/passwd", "/etc/group", "/etc/localtime",
               "/etc/ssl", "/etc/ca-certificates", "/etc/alternatives", "/etc/ld.so.cache",
               "/etc/ld.so.conf", "/etc/ld.so.conf.d")
TMPFS_SIZES = {"/tmp": 512 << 20, "/home": 1 << 20, JOB: 256 << 20, "/dev/shm": 64 << 20}

# Per-harness broker contract: the documented base-URL setting, the fixed
# upstream, and the only requests a job may make.
PROVIDERS = {
    "claude": {"credential": "anthropic.key", "upstream": "https://api.anthropic.com",
               "allow": frozenset({("POST", "/v1/messages"), ("POST", "/v1/messages/count_tokens")}),
               "auth": lambda key: {"x-api-key": key}},
    "codex": {"credential": "openai.key", "upstream": "https://api.openai.com",
              "allow": frozenset({("POST", "/v1/responses"), ("GET", "/v1/models")}),
              "auth": lambda key: {"authorization": "Bearer " + key}},
}
BUDGET = {"max_requests": 200, "max_request_bytes": 8 << 20, "max_request_total": 64 << 20,
          "max_response_total": 256 << 20}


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
    conf.update({k: v for k, v in data.items()
                 if k in PATH_KEYS or k in ("account", "owner", "gateway_uid", "broker_upstreams", "broker_budget")})
    if not trusted_only:
        me = pwd.getpwuid(os.getuid())
        conf.setdefault("owner", me.pw_name)
        conf.setdefault("owner_home", str(Path.home()))
    for k in PATH_KEYS:
        v = conf.get(k)
        if not isinstance(v, str) or not v.startswith("/") or any(c in v for c in '"\\\n\r\x00 '):
            raise Refused("system configuration has an invalid " + k, code=3, status="blocked")
    if not isinstance(conf.get("account"), str) or not LOGIN.fullmatch(conf["account"]):
        raise Refused("system configuration has an invalid account", code=3, status="blocked")
    if "gateway_uid" in conf and (not isinstance(conf["gateway_uid"], int) or isinstance(conf["gateway_uid"], bool)):
        raise Refused("system configuration has an invalid gateway_uid", code=3, status="blocked")
    return conf


def gateway_uid(conf):
    if "gateway_uid" in conf:
        return conf["gateway_uid"]
    try:
        return pwd.getpwnam(conf["account"]).pw_uid
    except KeyError:
        return None


def paths(conf):
    s, home = Path(conf["spool"]), Path(conf["owner_home"])
    g = s / "grants"
    return {"spool": s, "grants": g, "gen": g / ".generation", "lockdir": s / "lock",
            "lifecycle": s / "lock" / "lifecycle.lock", "inbox": s / "inbox", "work": s / "work",
            "done": s / "done", "gw_ledger": s / "audit" / "gateway.ledger.jsonl", "keys": Path(conf["keys_file"]),
            "private": home / ".ygg" / "ask", "serve_lock": home / ".ygg" / "ask" / "serve.lock",
            "run": home / ".ygg" / "ask" / "run", "credentials": home / ".ygg" / "ask" / "credentials",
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
    """Terminal-safe text. Newline and tab pass; every other control, format
    (including bidirectional overrides) and separator character is escaped."""
    out = []
    for c in str(text):
        if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn"):
            out.append(c)
        else:
            out.append("\\x%02x" % ord(c) if ord(c) < 256 else "\\u%04x" % ord(c))
    return "".join(out)


@contextlib.contextmanager
def lifecycle(conf, create):
    """The one lock that serializes grant, revoke, key edits, admission, result
    lookup and launch. It lives in a root-owned directory once set up, and it
    is only ever opened read-only, never followed through a link."""
    p = paths(conf)
    try:
        fd = os.open(str(p["lifecycle"]), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        if not create:
            raise Refused("lifecycle lock unavailable (is ygg ask set up?)", code=3, status="blocked")
        try:
            ensure_dir(p["lockdir"], 0o755)
            fd = os.open(str(p["lifecycle"]), os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o644)
        except OSError:
            raise Refused("lifecycle lock unavailable (is ygg ask set up?)", code=3, status="blocked")
    except OSError:
        raise Refused("lifecycle lock unavailable", code=3, status="blocked")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused("lifecycle lock is not a regular file", code=3, status="blocked")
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
    ensure_dir(p.parent)
    try:
        current = int(p.read_text().strip() or "0")
    except FileNotFoundError:
        current = 0
    except ValueError:
        raise Refused("generation counter is corrupt; refusing to reuse generations", code=3)
    atomic_write(p, str(current + 1) + "\n", 0o640)
    return current + 1


# ── broker credentials (owner) ───────────────────────────────────────────────

def broker_credential(conf, harness):
    """The real provider key, read only by the host-side broker. A harness
    without one is not offered."""
    path = paths(conf)["credentials"] / PROVIDERS[harness]["credential"]
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise Refused("%s is not offered on this host: no broker API key at %s (subscription sign-ins are "
                      "not offered; see ygg ask --help)" % (harness, path), status="blocked")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise Refused("%s is not offered: %s must be a regular file owned by you with mode 0600"
                          % (harness, path), status="blocked")
        key = os.read(fd, 4097).decode("utf-8", "replace").strip()
    finally:
        os.close(fd)
    if not key or len(key) > 4096 or any(c in key for c in "\r\n\x00 "):
        raise Refused("%s is not offered: the broker key file is empty or malformed" % harness, status="blocked")
    return key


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


def managed_entry(line, conf):
    """Managed means our full record, OUR forced command, and a valid key.
    Anything else, however similar, belongs to someone else."""
    m = MANAGED.fullmatch(line)
    if not m or m["cmd"] != gateway_command(conf):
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
    """Unmanaged lines keep their exact bytes and order (and the file keeps a
    missing final newline when nothing is appended); managed lines are
    rendered from the current, unexpired grants and appended."""
    lines = raw.split(b"\n")
    trailing = raw.endswith(b"\n")
    if trailing:
        lines.pop()
    elif lines == [b""]:
        lines = []
    keep = []
    for ln in lines:
        try:
            managed = managed_entry(ln.decode("utf-8"), conf)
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
    if not want:
        return b"\n".join(keep) + (b"\n" if keep and trailing else b"")
    return b"".join(ln + b"\n" for ln in keep + want)


def unmanaged_fingerprints(conf):
    p = paths(conf)["keys"]
    try:
        raw = p.read_bytes()
    except (FileNotFoundError, PermissionError):
        return set()
    out = set()
    for ln in raw.decode("utf-8", "replace").splitlines():
        if not ln.strip().startswith("#") and managed_entry(ln, conf) is None:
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
    if new == raw and p.exists():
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
    rule lets it run exactly the installed, digest-pinned wrapper."""
    wrapper = Path(conf["lib_dir"]) / KEYS_SYNC_WRAPPER
    cmd = ["sudo", "-n", str(wrapper)]
    if wrapper.exists() and shutil.which("sudo"):
        try:
            if subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=60).returncode == 0:
                return "updated"
        except (OSError, subprocess.TimeoutExpired):
            pass
    return "pending: run sudo " + str(wrapper)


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
                          "--key": True, "--replace-key": False, "--json": False}, repeat=("--scope",))
    if len(pos) != 1:
        raise Refused("usage: ygg fleet grant <caller> --harness H[,H] --class C[,C] --scope DIR:ro|rw "
                      "--expires 30d [--key PUBKEY [--replace-key]]", code=2)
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
    conf = load_conf()
    for h in harnesses:
        broker_credential(conf, h)      # a harness the broker cannot serve is not grantable
    key = read_pubkey(o["--key"]) if "--key" in o else None
    p = paths(conf)
    with lifecycle(conf, create=True):
        previous = load_grant(conf, caller)
        now = time.time()
        old_key = (previous or {}).get("key")
        if key and old_key and old_key["fingerprint"] != key["fingerprint"] and not o.get("--replace-key"):
            raise Refused("caller %s already holds a different key; pass --replace-key to rotate it "
                          "(its earlier receipts become unreadable)" % caller)
        key = key or old_key
        if key:
            for g in all_grants(conf):
                if g["caller"] != caller and (g.get("key") or {}).get("fingerprint") == key["fingerprint"]:
                    raise Refused("this key is already bound to caller " + g["caller"])
            if key["fingerprint"] in unmanaged_fingerprints(conf):
                raise Refused("this key is already authorized in the key file outside ygg ask")
        # Same holder, same key, still live: the principal carries over. A new
        # name holder, a rotated key or a lapsed grant starts a new principal.
        same_holder = (previous is not None and now < previous.get("expires_at", 0)
                       and (old_key or {}).get("fingerprint") == (key or {}).get("fingerprint"))
        grant = {"schema_version": 2, "caller": caller,
                 "principal": previous["principal"] if same_holder else secrets.token_hex(8),
                 "generation": next_generation(conf), "harnesses": harnesses, "classes": classes,
                 "scopes": scopes, "granted_at": round(now), "expires_at": round(now + lifetime), "key": key}
        ensure_dir(p["grants"])
        atomic_write(p["grants"] / (caller + ".json"), json.dumps(grant, indent=2, sort_keys=True) + "\n")
        key_state = sync_keys_locked(conf) if keys_writable(conf) else None
    if key_state is None:
        key_state = sync_keys_after_lock(conf)
    append_ledger(p["grant_ledger"], {"event": "grant", "caller": caller, "principal": grant["principal"],
                                      "new_principal": not same_holder, "generation": grant["generation"],
                                      "harnesses": harnesses, "classes": classes,
                                      "scopes": [s["path"] + ":" + s["mode"] for s in scopes],
                                      "expires_at": grant["expires_at"], "keys": key_state,
                                      "key_fingerprint": (key or {}).get("fingerprint")})
    result = {"ok": True, "grant": grant, "keys": key_state, "new_principal": not same_holder}
    if o.get("--json"):
        emit(result)
    else:
        print("granted %s (generation %d%s): %s / %s on %s until %s; keys %s" % (
            caller, grant["generation"], ", new principal" if not same_holder else "", ",".join(harnesses),
            ",".join(classes), " ".join(s["path"] + ":" + s["mode"] for s in scopes),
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
    conf = load_conf()
    now, rows = time.time(), []
    for g in all_grants(conf):
        exp = g.get("expires_at", 0)
        rows.append({"caller": g["caller"], "generation": g.get("generation"), "harnesses": g.get("harnesses"),
                     "classes": g.get("classes"),
                     "scopes": [s["path"] + ":" + s["mode"] for s in g.get("scopes") or []],
                     "expires_at": exp, "state": "active" if now < exp else "expired",
                     "key_fingerprint": (g.get("key") or {}).get("fingerprint")})
    offered = {}
    for h in sorted(PROVIDERS):
        try:
            broker_credential(conf, h)
            offered[h] = "offered"
        except Refused as exc:
            offered[h] = str(exc)
    if o.get("--json"):
        emit({"ok": True, "grants": rows, "harnesses": offered})
    else:
        for h, state in offered.items():
            print("%-7s %s" % (h, state))
        if not rows:
            print("no grants on this host")
        for r in rows:
            print("%-20s %-8s %s / %s on %s until %s" % (
                r["caller"], r["state"], ",".join(r["harnesses"] or []), ",".join(r["classes"] or []),
                " ".join(r["scopes"]), time.strftime("%Y-%m-%d", time.gmtime(r["expires_at"] or 0))))
    return 0


def cmd_keys_sync(argv):
    if argv:
        raise Refused("usage: keys-sync (no arguments)", code=2)
    conf = load_conf(trusted_only=True)
    with lifecycle(conf, create=False):
        state = sync_keys_locked(conf)
    emit({"ok": True, "keys": state})
    return 0


# ── setup (target host, root) ────────────────────────────────────────────────

ACCEPT_ENV_OK = re.compile(r"(LANG|LANGUAGE|LC_\*|LC_[A-Z]+)\Z")
# Contexts the effective configuration is checked in: every Match a host
# might carry on address, port or host name must leave the account as strict.
SSHD_CONTEXTS = tuple("user=%s,host=%s,addr=%s,laddr=%s,lport=%d" % ("{account}", h, a, la, p)
                      for h, a, la in (("client.example.test", "127.0.0.1", "127.0.0.1"),
                                       ("client.example.test", "::1", "::1"),
                                       ("client.example.test", "192.0.2.10", "192.0.2.1"),
                                       ("client.example.test", "198.51.100.20", "203.0.113.1"),
                                       ("client.example.test", "2001:db8::10", "2001:db8::1"),
                                       ("localhost", "198.51.100.40", "198.51.100.1"))
                      for p in (22, 2222))


def sshd_snippet(conf):
    return """# Managed by `ygg fleet setup`. Callers of `ygg ask` log in as {account}; the
# gateway is forced, the key that authenticated is exposed to it, and nothing
# else (tty, forwarding, user rc, passwords, certificates) is available.
Match User {account}
    AuthorizedKeysFile {keys}
    AuthorizedKeysCommand none
    AuthorizedPrincipalsFile none
    AuthorizedPrincipalsCommand none
    TrustedUserCAKeys none
    AuthenticationMethods publickey
    PubkeyAuthentication yes
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    HostbasedAuthentication no
    GSSAPIAuthentication no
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
    PermitOpen none
    PermitListen none
    GatewayPorts no
    ChrootDirectory none
    MaxSessions 4
""".format(account=conf["account"], keys=conf["keys_file"], force=gateway_command(conf))


def parse_effective(text):
    """`sshd -T` output -> {lowercased keyword: [values...]}; keywords are
    case-insensitive and some repeat (one line per AcceptEnv pattern)."""
    seen = {}
    for ln in text.splitlines():
        k, _, v = ln.strip().partition(" ")
        if k:
            seen.setdefault(k.lower(), []).append(v.strip())
    return seen


def check_effective(text, conf):
    """Violations in one `sshd -T -C ...` output; empty means safe."""
    seen = parse_effective(text)
    want = {"forcecommand": gateway_command(conf), "authorizedkeysfile": conf["keys_file"],
            "authorizedkeyscommand": "none", "authorizedprincipalsfile": "none",
            "authorizedprincipalscommand": "none", "trustedusercakeys": "none", "exposeauthinfo": "yes",
            "permittty": "no", "permituserrc": "no", "permituserenvironment": "no", "disableforwarding": "yes",
            "allowtcpforwarding": "no", "allowstreamlocalforwarding": "no", "allowagentforwarding": "no",
            "x11forwarding": "no", "permittunnel": "no", "gatewayports": "no", "passwordauthentication": "no",
            "kbdinteractiveauthentication": "no", "hostbasedauthentication": "no", "pubkeyauthentication": "yes",
            "authenticationmethods": "publickey", "strictmodes": "yes", "chrootdirectory": "none"}
    bad = []
    for k, v in want.items():
        got = seen.get(k)
        norm = [g.lower() for g in got] if got and v in ("yes", "no", "none") else got
        if norm != [v]:
            bad.append("%s is %r, needs %r" % (k, got, v))
    if seen.get("gssapiauthentication", ["no"])[0].lower() != "no":
        bad.append("gssapiauthentication is enabled")
    for k in ("setenv",):
        if any(x.lower() not in ("", "none") for x in seen.get(k, [])):
            bad.append("%s is set: %r" % (k, seen[k]))
    for line in seen.get("acceptenv", []):
        for pat in line.split():
            if not ACCEPT_ENV_OK.fullmatch(pat):
                bad.append("acceptenv lets the client set %s" % pat)
    return bad


def verify_effective(conf, sshd_T):
    """Run the check in every context; -> list of "context: violation"."""
    out = []
    for ctx in SSHD_CONTEXTS:
        ctx = ctx.format(account=conf["account"])
        try:
            text = sshd_T(ctx)
        except Refused as exc:
            out.append("%s: %s" % (ctx, exc))
            continue
        out += ["%s: %s" % (ctx, v) for v in check_effective(text, conf)]
    return out


def keys_sync_wrapper(conf):
    return "#!/bin/sh\n# installed by ygg fleet setup; pinned by digest in sudoers\nexec %s -I -S %s/ygg-ask.py keys-sync\n" % (
        conf["python"], conf["lib_dir"])


def sudoers_rule(conf, owner, wrapper_bytes):
    digest = hashlib.sha256(wrapper_bytes).hexdigest()
    return '%s ALL=(root) NOPASSWD: sha256:%s %s/%s ""\n' % (owner, digest, conf["lib_dir"], KEYS_SYNC_WRAPPER)


class SystemOps:
    """Every privileged effect of setup goes through here, so tests can run
    the whole transaction under a temporary prefix without root."""
    root_uid = 0
    root_gid = 0
    chain_floor = "/"

    def ownership(self, st):
        return st.st_uid, st.st_gid

    def user(self, name):
        try:
            p = pwd.getpwnam(name)
        except KeyError:
            return None
        import grp
        groups = sorted(g.gr_name for g in grp.getgrall() if name in g.gr_mem)
        return {"uid": p.pw_uid, "gid": p.pw_gid, "home": p.pw_dir, "shell": p.pw_shell, "groups": groups,
                "password": self.password_field(name)}

    def password_field(self, name):
        try:
            with open("/etc/shadow") as fh:
                for ln in fh:
                    f = ln.split(":")
                    if f[0] == name:
                        return f[1]
        except OSError:
            return None
        return None

    def group_gid(self, name):
        import grp
        try:
            return grp.getgrnam(name).gr_gid
        except KeyError:
            return None

    def run(self, argv):
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            raise Refused("setup step failed: %s: %s" % (shlex.join(argv), r.stderr.strip()[-300:]), code=3)
        return r.stdout

    def useradd(self, conf):
        self.run(["useradd", "--system", "--user-group", "--home-dir", conf["spool"] + "/home", "--no-create-home",
                  "--shell", "/bin/sh", "--password", "*", conf["account"]])

    def userdel(self, conf):
        self.run(["userdel", conf["account"]])

    def fchown(self, fd, uid, gid):
        os.fchown(fd, uid, gid)

    def sshd_test(self):
        self.run(["sshd", "-t"])

    def sshd_T(self, ctx):
        return self.run(["sshd", "-T", "-C", ctx])

    def visudo_check(self, path):
        self.run(["visudo", "-cf", str(path)])

    def reload_sshd(self):
        self.run(["systemctl", "reload", "ssh"])


def verify_root_chain(path, ops):
    """Every existing directory from the floor down to `path` must be owned by
    root and writable by nobody else, or a grantee could swap what root runs."""
    p = Path(path)
    chain = [p] + list(p.parents)
    floor = Path(ops.chain_floor)
    for d in chain:
        try:
            st = os.lstat(d)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            raise Refused("refusing a symlink in a root-controlled path: %s" % d, code=6)
        if st.st_uid != ops.root_uid or st.st_mode & 0o022:
            raise Refused("%s must be owned by root and not group- or world-writable" % d, code=6)
        if d == floor:
            break


class Transaction:
    """Each step records how to undo itself; a failure undoes in reverse."""

    def __init__(self):
        self.undo, self.changed = [], []

    def rollback(self):
        for fn in reversed(self.undo):
            with contextlib.suppress(Exception):
                fn()


def _open_dir_nofollow(path):
    try:
        return os.open(str(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise Refused("refusing %s: not a plain directory (%s)" % (path, exc.strerror), code=6)


def setup_dir(txn, ops, path, uid, gid, mode):
    path = Path(path)
    pfd = _open_dir_nofollow(path.parent)
    try:
        created = False
        try:
            os.mkdir(path.name, 0o700, dir_fd=pfd)
            created = True
        except FileExistsError:
            pass
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=pfd)
        except OSError as exc:
            raise Refused("refusing %s: not a plain directory (%s)" % (path, exc.strerror), code=6)
    finally:
        os.close(pfd)
    try:
        st = os.fstat(fd)
        if ops.ownership(st) + (stat.S_IMODE(st.st_mode),) != (uid, gid, mode) or created:
            prev = ops.ownership(st) + (stat.S_IMODE(st.st_mode),)
            ops.fchown(fd, uid, gid)
            os.fchmod(fd, mode)
            txn.changed.append("dir " + str(path))
            if created:
                txn.undo.append(lambda: os.rmdir(path))
            else:
                def restore(path=path, prev=prev):
                    f = _open_dir_nofollow(path)
                    try:
                        ops.fchown(f, prev[0], prev[1])
                        os.fchmod(f, prev[2])
                    finally:
                        os.close(f)
                txn.undo.append(restore)
    finally:
        os.close(fd)


def setup_file(txn, ops, path, data, mode, uid=None, gid=None, keep_existing=False):
    """Publish `data` at `path` (root-owned directory), idempotently, with the
    previous bytes kept for rollback. Never follows a link at the final name."""
    path = Path(path)
    uid = ops.root_uid if uid is None else uid
    gid = ops.root_gid if gid is None else gid
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise Refused("refusing to replace a non-regular file: %s" % path, code=6)
            prev = os.read(fd, 1 << 24)
        finally:
            os.close(fd)
    except FileNotFoundError:
        prev, st = None, None
    except OSError as exc:
        raise Refused("refusing to touch %s: %s (a link or special file)" % (path, exc.strerror), code=6)
    if keep_existing and prev is not None:
        return False
    if prev == data and st is not None and ops.ownership(st) + (stat.S_IMODE(st.st_mode),) == (uid, gid, mode):
        return False
    tmp = path.with_name("." + path.name + ".ygg-ask-" + secrets.token_hex(4))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, data)
        ops.fchown(fd, uid, gid)
        os.fchmod(fd, mode)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    txn.changed.append("file " + str(path))
    if prev is None:
        txn.undo.append(lambda: path.unlink())
    else:
        def restore(path=path, prev=prev, mode=stat.S_IMODE(st.st_mode)):
            t = path.with_name("." + path.name + ".ygg-ask-restore")
            t.write_bytes(prev)
            os.chmod(t, mode)
            os.replace(t, path)
        txn.undo.append(restore)
    return True


def setup_plan(conf, owner):
    a, s = conf["account"], conf["spool"]
    lib = conf["lib_dir"]
    return [
        ("account", "verify or create %s: system uid, shell /bin/sh, home %s/home, own group only, no password"
                    % (a, s)),
        ("paths", "every directory above the spool, lock, key file, code, drop-in and sudoers must be root-owned "
                  "and writable by nobody else"),
        ("spool", "%s and %s/home and %s/lock: root:root 0755" % (s, s, s)),
        ("spool", "%s/grants, %s/work, %s/done: %s:%s 2750" % (s, s, s, owner, a)),
        ("spool", "%s/inbox: %s:%s 2770 (the account's own group, never the owner's)" % (s, owner, a)),
        ("spool", "%s/audit: %s:%s 0700" % (s, a, a)),
        ("spool", "%s/lock/lifecycle.lock: root:root 0644 (opened read-only by everyone)" % s),
        ("keys", "%s: root:root 0644, created empty if absent, never overwritten here" % conf["keys_file"]),
        ("code", "%s: root-owned ygg-ask.py, ygg_ask_policy.py, %s, %s" % (lib, CONF_NAME, KEYS_SYNC_WRAPPER)),
        ("sudoers", "%s: %s may run sha256-pinned %s/%s with no arguments; visudo -cf before publishing"
                    % (conf["sudoers"], owner, lib, KEYS_SYNC_WRAPPER)),
        ("sshd", "write %s, then sshd -t, then sshd -T in %d contexts must pass the strict check"
                 % (conf["sshd_dropin"], len(SSHD_CONTEXTS))),
        ("keys", "render the managed key file from current grants"),
        ("sshd", "systemctl reload ssh, only when the drop-in changed"),
        ("rollback", "any failure restores every file, mode and owner changed in this run"),
    ]


def setup_apply(conf, owner, ops):
    """Idempotent and transactional. Returns the list of changes."""
    a, s = conf["account"], Path(conf["spool"])
    o = ops.user(owner)
    if o is None:
        raise Refused("unknown owner login " + owner, code=2)
    for target in (s, s / "lock", Path(conf["keys_file"]).parent, conf["lib_dir"],
                   Path(conf["sshd_dropin"]).parent, Path(conf["sudoers"]).parent):
        verify_root_chain(Path(target).parent, ops)
    txn = Transaction()
    try:
        acct = ops.user(a)
        if acct is None:
            ops.useradd(conf)
            txn.undo.append(lambda: ops.userdel(conf))
            txn.changed.append("account " + a)
            acct = ops.user(a)
        problems = []
        if acct is None:
            problems.append("could not be created")
        else:
            if acct["uid"] >= 1000 or acct["uid"] == ops.root_uid:
                problems.append("uid %d is not a system uid" % acct["uid"])
            if acct["shell"] != "/bin/sh":
                problems.append("shell is %s" % acct["shell"])
            if acct["home"] != str(s / "home"):
                problems.append("home is %s" % acct["home"])
            if acct["groups"]:
                problems.append("has supplementary groups %s" % ",".join(acct["groups"]))
            if acct["gid"] != ops.group_gid(a):
                problems.append("primary group is not its own")
            if acct["password"] not in ("*", "!", "!*", "!!", "*LK*"):
                problems.append("has a usable or unknown password state")
        if problems:
            raise Refused("existing account %s is not safe to reuse: %s" % (a, "; ".join(problems)), code=6)
        uid_a, gid_a, uid_o = acct["uid"], ops.group_gid(a), o["uid"]
        r, rg = ops.root_uid, ops.root_gid
        for path, uid, gid, mode in ((s, r, rg, 0o755), (s / "home", r, rg, 0o755), (s / "lock", r, rg, 0o755),
                                     (s / "grants", uid_o, gid_a, 0o2750), (s / "work", uid_o, gid_a, 0o2750),
                                     (s / "done", uid_o, gid_a, 0o2750), (s / "inbox", uid_o, gid_a, 0o2770),
                                     (s / "audit", uid_a, gid_a, 0o700),
                                     (Path(conf["keys_file"]).parent, r, rg, 0o755),
                                     (Path(conf["lib_dir"]), r, rg, 0o755)):
            setup_dir(txn, ops, path, uid, gid, mode)
        setup_file(txn, ops, s / "lock" / "lifecycle.lock", b"", 0o644, keep_existing=True)
        setup_file(txn, ops, Path(conf["keys_file"]), b"", 0o644, keep_existing=True)
        lib = Path(conf["lib_dir"])
        setup_file(txn, ops, lib / "ygg-ask.py", (HERE / "ygg-ask.py").read_bytes(), 0o755)
        setup_file(txn, ops, lib / "ygg_ask_policy.py", (HERE / "ygg_ask_policy.py").read_bytes(), 0o644)
        stored = {k: conf[k] for k in DEFAULTS}
        stored.update(owner=owner, owner_home=o["home"], gateway_uid=uid_a)
        setup_file(txn, ops, lib / CONF_NAME, (json.dumps(stored, indent=2, sort_keys=True) + "\n").encode(), 0o644)
        wrapper = keys_sync_wrapper(conf).encode()
        setup_file(txn, ops, lib / KEYS_SYNC_WRAPPER, wrapper, 0o755)
        verify_root_chain(lib / KEYS_SYNC_WRAPPER, ops)
        rule = sudoers_rule(conf, owner, wrapper).encode()
        sudoers = Path(conf["sudoers"])
        staged = sudoers.with_name(".ygg-ask-check-" + secrets.token_hex(4))
        try:
            fd = os.open(str(staged), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o440)
            try:
                os.write(fd, rule)
            finally:
                os.close(fd)
            ops.visudo_check(staged)
        finally:
            with contextlib.suppress(FileNotFoundError):
                staged.unlink()
        setup_file(txn, ops, sudoers, rule, 0o440)
        dropin_changed = setup_file(txn, ops, Path(conf["sshd_dropin"]), sshd_snippet(conf).encode(), 0o644)
        ops.sshd_test()
        bad = verify_effective(conf, ops.sshd_T)
        if bad:
            raise Refused("effective sshd configuration is unsafe: " + "; ".join(bad[:8]), code=6)
        with lifecycle(conf, create=False):
            if sync_keys_locked(conf) == "updated":
                txn.changed.append("keys " + conf["keys_file"])
        if dropin_changed:
            ops.reload_sshd()
        return txn.changed
    except BaseException:
        txn.rollback()
        raise


def cmd_setup(argv):
    o, pos = _opts(argv, {"--apply": False, "--owner": True, "--snippet-out": True, "--json": False})
    if pos:
        raise Refused("usage: ygg fleet setup [--apply] [--owner LOGIN] [--snippet-out FILE] [--json]", code=2)
    conf = load_conf()
    owner = o.get("--owner") or os.environ.get("SUDO_USER") or conf["owner"]
    snippet = sshd_snippet(conf)
    if o.get("--snippet-out"):
        Path(o["--snippet-out"]).write_text(snippet)
    plan = setup_plan(conf, owner)
    if o.get("--apply"):
        if os.geteuid() != 0:
            raise Refused("setup --apply changes sshd and creates an account; run it as root", code=6)
        changed = setup_apply(conf, owner, SystemOps())
        emit({"ok": True, "applied": True, "changed": changed})
        return 0
    apply = "sudo %s -I %s fleet-setup --apply --owner %s" % (sys.executable, Path(__file__).resolve(), owner)
    if o.get("--json"):
        emit({"ok": True, "applied": False, "steps": [{"area": a, "step": s} for a, s in plan],
              "sshd_snippet": snippet, "apply": apply})
    else:
        print("ygg fleet setup: DRY RUN, nothing was changed. Steps --apply would take:")
        for area, step in plan:
            print("  [%s] %s" % (area, step))
        print("\nsshd drop-in:\n" + snippet)
        print("apply with: " + apply)
    return 0


# ── gateway (sshd ForceCommand, receiving account) ───────────────────────────

def identify(conf):
    """Caller under the lifecycle lock: the one current grant whose key
    authenticated this session. Missing or odd auth info fails closed."""
    path = os.environ.get("SSH_USER_AUTH", "")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except (OSError, ValueError):
        raise Refused("caller not recognised")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise Refused("caller not recognised")
        raw = os.read(fd, 65536)
    finally:
        os.close(fd)
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeDecodeError:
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
        raise Refused("caller not recognised")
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


def parse_request(raw):
    try:
        req = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refused("request is not JSON")
    if not isinstance(req, dict) or set(req) != {"harness", "class", "scope", "task"} \
            or not all(isinstance(v, str) for v in req.values()):
        raise Refused("request must be an object with exactly harness, class, scope and task strings")
    return req


def submit_locked(conf, grant, req):
    p = paths(conf)
    reason, scope = policy.admit(grant, req, conf["owner_home"])
    if reason:
        append_ledger(p["gw_ledger"], {"event": "refused-by-grant", "caller": grant["caller"],
                                       "reason": reason, "harness": req["harness"], "class": req["class"]})
        raise Refused(reason, status="refused-by-grant")
    if len(list(p["inbox"].glob("*.json"))) >= INBOX_CAP:
        raise Refused("spool full; try later", status="blocked")
    index, rel, mode = scope
    seed = json.dumps({"caller": grant["caller"], "request": req, "time_ns": time.time_ns(),
                       "nonce": secrets.token_hex(8)}, sort_keys=True)
    receipt = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]
    record = {"receipt": receipt, "caller": grant["caller"], "principal": grant["principal"],
              "generation": grant["generation"], "harness": req["harness"], "class": req["class"],
              "scope_index": index, "rel": rel, "mode": mode,
              "scope": "/".join([grant["scopes"][index]["path"]] + rel) + ":" + mode,
              "task": req["task"], "submitted_at": round(time.time(), 3),
              "request_sha256": hashlib.sha256(json.dumps(req, sort_keys=True).encode()).hexdigest()}
    # 0644 inside a 2770 directory owned by the owner with the account's own
    # group: readable by the owner, unreachable for everyone else.
    atomic_write(p["inbox"] / (receipt + ".json"), json.dumps(record, sort_keys=True), 0o644)
    append_ledger(p["gw_ledger"], {"event": "submitted", "caller": grant["caller"], "receipt": receipt,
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


def result_locked(conf, grant, receipt):
    state, rec = find_receipt(conf, receipt)
    # Another principal's receipt answers exactly like a missing one: no oracle.
    if rec is None or (rec.get("caller"), rec.get("principal")) != (grant["caller"], grant["principal"]):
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
        raw = read_stdin(MAX_STDIN, STDIN_DEADLINE) if original == "submit" else None
        req = parse_request(raw) if raw is not None else None
        # Identity and the grant are read under the lock at the moment of use,
        # so a revoke that wins the lock is seen even on an open connection.
        with lifecycle(conf, create=False):
            grant = identify(conf)
            if req is not None:
                result = submit_locked(conf, grant, req)
            else:
                result = result_locked(conf, grant, original[len("result "):])
    except Refused as exc:
        emit({"ok": False, "status": exc.status, "error": str(exc)})
        return exc.code
    except OSError:
        emit({"ok": False, "status": "blocked", "error": "spool unavailable on this host"})
        return 3
    emit(result)
    return 0


# ── broker (target host, one per job) ────────────────────────────────────────

HOP_HEADERS = frozenset({"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
                         "trailers", "transfer-encoding", "upgrade", "host", "content-length", "authorization",
                         "x-api-key", "proxy-connection"})


class Broker:
    """Forwards one job's model requests to one fixed upstream with the real
    credential. Everything else is refused; it stops when the job ends."""

    def __init__(self, sock_path, harness, credential, upstream, budget, expires_at):
        from urllib.parse import urlsplit
        self.path, self.harness = str(sock_path), harness
        self.allow = PROVIDERS[harness]["allow"]
        self.auth = PROVIDERS[harness]["auth"](credential)
        self.upstream = urlsplit(upstream)
        if self.upstream.scheme not in ("https", "http") or not self.upstream.hostname:
            raise Refused("broker upstream is not a URL", code=3, status="blocked")
        self.budget = dict(BUDGET, **(budget or {}))
        self.expires_at = expires_at
        self.token = secrets.token_urlsafe(32)
        self.stats = {"requests": 0, "refused": 0, "request_bytes": 0, "response_bytes": 0, "log": []}
        self.lock = threading.Lock()
        self.closed = False
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            self.sock.bind(self.path)
        finally:
            os.umask(old)
        self.sock.listen(16)
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.closed = True
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        self.sock.close()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)

    def _accept(self):
        while not self.closed:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _note(self, method, path, status):
        with self.lock:
            if len(self.stats["log"]) < 500:
                self.stats["log"].append([method, path[:200], status])
            if status >= 400:
                self.stats["refused"] += 1

    @staticmethod
    def _refuse(conn, status, message):
        body = json.dumps({"type": "error", "error": {"type": "ygg_ask_broker", "message": message}}).encode()
        reason = {400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
                  411: "Length Required", 413: "Payload Too Large", 429: "Too Many Requests",
                  502: "Bad Gateway"}.get(status, "Error")
        with contextlib.suppress(OSError):
            conn.sendall(("HTTP/1.1 %d %s\r\ncontent-type: application/json\r\ncontent-length: %d\r\n"
                          "connection: close\r\n\r\n" % (status, reason, len(body))).encode() + body)

    def _serve(self, conn):
        method, path = "?", "?"
        try:
            conn.settimeout(300)
            f = conn.makefile("rb")
            line = f.readline(8193).decode("latin-1")
            parts = line.split()
            if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
                return self._refuse(conn, 400, "malformed request line")
            method, target = parts[0], parts[1]
            path = target.split("?", 1)[0]
            headers, size = [], 0
            while True:
                h = f.readline(8193)
                size += len(h)
                if size > 65536 or len(headers) > 100:
                    return self._refuse(conn, 400, "headers too large")
                if h in (b"\r\n", b"\n", b""):
                    break
                k, _, v = h.decode("latin-1").partition(":")
                headers.append((k.strip(), v.strip()))
            low = {k.lower(): v for k, v in headers}
            if self.closed or time.time() > self.expires_at:
                self._note(method, path, 403)
                return self._refuse(conn, 403, "this job has ended")
            presented = low.get("x-api-key") or (low.get("authorization", "")[7:]
                                                 if low.get("authorization", "").lower().startswith("bearer ") else "")
            if not hmac.compare_digest(presented.encode(), self.token.encode()):
                self._note(method, path, 401)
                return self._refuse(conn, 401, "unknown job token")
            if (method, path) not in self.allow or not target.startswith("/") or "\\" in target:
                self._note(method, path, 404)
                return self._refuse(conn, 404, "endpoint not allowed for this job")
            if "transfer-encoding" in low:
                self._note(method, path, 411)
                return self._refuse(conn, 411, "chunked request bodies are not accepted")
            try:
                length = int(low.get("content-length", "0"))
            except ValueError:
                return self._refuse(conn, 400, "bad content-length")
            if length < 0 or length > self.budget["max_request_bytes"]:
                self._note(method, path, 413)
                return self._refuse(conn, 413, "request body over the per-request budget")
            with self.lock:
                if self.stats["requests"] >= self.budget["max_requests"] or \
                        self.stats["request_bytes"] + length > self.budget["max_request_total"]:
                    refused = True
                else:
                    refused = False
                    self.stats["requests"] += 1
                    self.stats["request_bytes"] += length
            if refused:
                self._note(method, path, 429)
                return self._refuse(conn, 429, "this job's request budget is spent")
            body = f.read(length) if length else b""
            if len(body) != length:
                return self._refuse(conn, 400, "short body")
            self._forward(conn, method, target, headers, body)
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(OSError):
                conn.close()

    def _forward(self, conn, method, target, headers, body):
        import http.client
        u = self.upstream
        cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
        up = cls(u.hostname, u.port, timeout=300)
        out = {k: v for k, v in headers if k.lower() not in HOP_HEADERS}
        out.update(self.auth)
        if method != "GET":
            out["content-length"] = str(len(body))
        try:
            up.request(method, u.path.rstrip("/") + target, body=body if method != "GET" else None, headers=out)
            r = up.getresponse()
        except (OSError, http.client.HTTPException):
            self._note(method, target, 502)
            return self._refuse(conn, 502, "upstream unreachable")
        self._note(method, target.split("?", 1)[0], r.status)
        head = "HTTP/1.1 %d %s\r\n" % (r.status, r.reason)
        for k, v in r.getheaders():
            if k.lower() not in HOP_HEADERS:
                head += "%s: %s\r\n" % (k, v)
        conn.sendall((head + "connection: close\r\n\r\n").encode("latin-1"))
        while True:
            chunk = r.read1(65536)
            if not chunk:
                break
            with self.lock:
                over = self.stats["response_bytes"] + len(chunk) > self.budget["max_response_total"]
                if not over:
                    self.stats["response_bytes"] += len(chunk)
            if over or self.closed:
                break
            conn.sendall(chunk)
        up.close()


# Runs INSIDE the sandbox (bound read-only from this string): exposes the
# broker's Unix socket on the sandbox's own loopback, then runs the harness.
FORWARDER = r'''
import socket, subprocess, sys, threading
port, path = int(sys.argv[1]), sys.argv[2]
cmd = sys.argv[sys.argv.index("--") + 1:]
srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", port))
srv.listen(64)
def pump(a, b):
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except OSError:
        pass
    for s, how in ((b, socket.SHUT_WR), (a, socket.SHUT_RD)):
        try:
            s.shutdown(how)
        except OSError:
            pass
def handle(c):
    u = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        u.connect(path)
    except OSError:
        c.close()
        return
    t = threading.Thread(target=pump, args=(u, c), daemon=True)
    t.start()
    pump(c, u)
    t.join()
    c.close()
    u.close()
def loop():
    while True:
        c, _ = srv.accept()
        threading.Thread(target=handle, args=(c,), daemon=True).start()
threading.Thread(target=loop, daemon=True).start()
sys.exit(subprocess.call(cmd))
'''


# ── serve (target host, owner) ───────────────────────────────────────────────

PROMPT = """You are serving a delegated request on this host, from caller "{caller}", under a grant.
Class: {klass}. Your working directory /work is the granted scope ({mode}); nothing else of this
host's files or network is available to you. Never send mail or messages, spend money, file anything,
export credentials or switch accounts; those are owner gates and no grant can carry them.
If you will not do the task, make the first line of your reply "DECLINED: <reason>".
If you cannot complete it, make the first line "BLOCKED: <reason>".
--- task ---
{task}
"""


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


def harness_tools(klass, mode):
    """Capabilities follow the CLASS and the mount: read never runs commands or
    edits; repo-check may run commands, and edits only on a read-write scope."""
    tools = ["Read", "Grep", "Glob"]
    if klass == "repo-check":
        tools.append("Bash")
        if mode == "rw":
            tools += ["Edit", "Write"]
    return tools


def harness_inner(harness, exe, klass, mode):
    if harness == "codex":
        writable = klass == "repo-check" and mode == "rw"
        provider = ('model_providers.yggask={ name = "ygg ask broker", base_url = "http://127.0.0.1:%d/v1", '
                    'env_key = "YGG_ASK_BROKER_TOKEN", wire_api = "responses" }' % BROKER_PORT)
        return [exe, "exec", "--skip-git-repo-check", "--ignore-user-config", "--ephemeral",
                "-c", 'model_provider="yggask"', "-c", provider, "-c", 'approval_policy="never"',
                "--sandbox", "workspace-write" if writable else "read-only", "-C", "/work", "-"]
    tools = ",".join(harness_tools(klass, mode))
    return [exe, "-p", "--output-format", "text", "--tools", tools, "--allowedTools", tools,
            "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "user",
            "--disable-slash-commands", "--permission-mode", "dontAsk"]


def harness_env(harness, token):
    base = "http://127.0.0.1:%d" % BROKER_PORT
    if harness == "claude":
        return {"ANTHROPIC_BASE_URL": base, "ANTHROPIC_API_KEY": token,
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
                "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1"}
    return {"YGG_ASK_BROKER_TOKEN": token, "CODEX_HOME": JOB_HOME + "/.codex"}


def sandbox_argv(conf, rec, scope_fd, fwd_fd, broker):
    """bubblewrap with its own network namespace: system dirs read-only,
    size-limited tmpfs mounts, the scope at /work by descriptor, the harness
    binary, and the broker socket. No credential file of any kind."""
    exe, binds = harness_binds(rec["harness"])
    if not exe:
        return None
    a = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
         "--ro-bind", "/usr", "/usr"]
    for d in ("/bin", "/sbin", "/lib", "/lib32", "/lib64"):
        if os.path.islink(d):
            a += ["--symlink", os.readlink(d), d]
        elif os.path.isdir(d):
            a += ["--ro-bind", d, d]
    for e in SANDBOX_ETC:
        a += ["--ro-bind-try", e, e]
    a += ["--proc", "/proc", "--dev", "/dev"]
    for mnt in ("/tmp", "/home", JOB, "/dev/shm"):
        a += ["--size", str(TMPFS_SIZES[mnt]), "--tmpfs", mnt]
    a += ["--dir", JOB_HOME, "--dir", JOB_HOME + "/.codex", "--dir", JOB_HOME + "/.claude"]
    for b in binds:
        a += ["--ro-bind", b, b]
    a += ["--ro-bind-data", str(fwd_fd), JOB + "/forwarder.py", "--bind", broker.path, JOB + "/broker.sock"]
    env = {"HOME": JOB_HOME, "LANG": "C.UTF-8", "TERM": "dumb", "YGG_ASK_RECEIPT": rec["receipt"],
           "YGG_ASK_CALLER": rec["caller"],
           "PATH": ":".join(dict.fromkeys([os.path.dirname(b) for b in binds[1:]] +
                                          ["/usr/local/bin", "/usr/bin", "/bin"]))}
    env.update(harness_env(rec["harness"], broker.token))
    a += ["--ro-bind-fd" if rec["mode"] == "ro" else "--bind-fd", str(scope_fd), "/work", "--chdir", "/work"]
    for k, v in sorted(env.items()):
        a += ["--setenv", k, v]
    return a + ["--", conf["python"], "-I", "-S", JOB + "/forwarder.py", str(BROKER_PORT), JOB + "/broker.sock",
                "--"] + harness_inner(rec["harness"], exe, rec["class"], rec["mode"])


def start_broker(conf, rec):
    harness = rec["harness"]
    credential = broker_credential(conf, harness)
    upstream = (conf.get("broker_upstreams") or {}).get(harness) or PROVIDERS[harness]["upstream"]
    run = ensure_dir(paths(conf)["run"], 0o700)
    os.chmod(run, 0o700)
    sock = run / (rec["receipt"][:12] + ".sock")
    with contextlib.suppress(FileNotFoundError):
        sock.unlink()
    return Broker(sock, harness, credential, upstream, conf.get("broker_budget"),
                  time.time() + HARNESS_TIMEOUT + 60)


def launch(conf, rec):
    """Final admission and process start under the lifecycle lock.
    -> (proc, broker, None, None) or (None, None, status, reason)."""
    with lifecycle(conf, create=True):
        grant = load_grant(conf, rec["caller"])
        if grant is None:
            return None, None, "refused-by-grant", "grant revoked"
        if (grant.get("principal"), grant.get("generation")) != (rec["principal"], rec["generation"]):
            return None, None, "refused-by-grant", "grant changed since admission (generation %s, now %s)" % (
                rec["generation"], grant.get("generation"))
        if not time.time() < grant.get("expires_at", 0):
            return None, None, "refused-by-grant", "grant expired"
        if rec["harness"] not in grant["harnesses"] or rec["class"] not in grant["classes"]:
            return None, None, "refused-by-grant", "harness or class no longer granted"
        try:
            scope = grant["scopes"][rec["scope_index"]]
        except (IndexError, TypeError, KeyError):
            return None, None, "refused-by-grant", "scope no longer granted"
        if scope["mode"] == "ro" and rec["mode"] != "ro":
            return None, None, "refused-by-grant", "read-write requested under a read-only grant"
        if not shutil.which("bwrap"):
            return None, None, "blocked", "bubblewrap is not installed on this host"
        try:
            scope_fd = policy.open_scope(scope, rec["rel"])
        except (policy.ScopeChanged, ValueError, OSError) as exc:
            return None, None, "blocked", "scope changed: " + str(exc)
        broker, fwd_r = None, None
        try:
            hazard = policy.scope_hazards(scope_fd)
            if hazard:
                return None, None, "blocked", "scope not served: " + hazard
            try:
                broker = start_broker(conf, rec)
            except Refused as exc:
                return None, None, "blocked", str(exc)
            fwd_r, fwd_w = os.pipe()
            os.write(fwd_w, FORWARDER.encode())
            os.close(fwd_w)
            argv = sandbox_argv(conf, rec, scope_fd, fwd_r, broker)
            if argv is None:
                broker.close()
                return None, None, "blocked", rec["harness"] + " is not installed on this host"
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, pass_fds=(scope_fd, fwd_r),
                                    start_new_session=True, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")})
        except OSError as exc:
            if broker:
                broker.close()
            return None, None, "blocked", "sandbox failed to start (" + type(exc).__name__ + ")"
        finally:
            os.close(scope_fd)
            if fwd_r is not None:
                os.close(fwd_r)
    return proc, broker, None, None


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


def finish(conf, rec, status, reason, kept=b"", total=0, sha=None, exit_code=None, board=None, broker=None):
    p = paths(conf)
    text = kept.decode("utf-8", "replace") if kept else None
    done = {k: rec.get(k) for k in ("receipt", "caller", "principal", "generation", "harness", "class", "scope",
                                    "submitted_at", "request_sha256")}
    done.update(status=status, reason=reason, exit_code=exit_code, finished_at=round(time.time(), 3),
                result=text, truncated=total > len(kept), output_bytes=total, output_sha256=sha,
                result_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest() if text is not None else None)
    if broker is not None:
        done["broker"] = {k: broker.stats[k] for k in ("requests", "refused", "request_bytes", "response_bytes")}
    done["mirrored"] = mirror(board, done)
    target = p["done"] / (rec["receipt"] + ".json")
    if not target.exists():           # a completion is never overwritten
        atomic_write(target, json.dumps(done, sort_keys=True), 0o640)
    with contextlib.suppress(FileNotFoundError):
        (p["work"] / (rec["receipt"] + ".json")).unlink()
        fsync_dir(p["work"])
    append_ledger(p["ask_ledger"], {"event": "served", "receipt": rec["receipt"], "caller": rec["caller"],
                                    "status": status, "reason": reason, "output_sha256": sha,
                                    "broker": done.get("broker")})
    return done


def valid_record(rec):
    return (isinstance(rec, dict) and RECEIPT.fullmatch(str(rec.get("receipt", "")))
            and policy.CALLER.fullmatch(str(rec.get("caller", ""))) and rec.get("harness") in policy.HARNESSES
            and rec.get("class") in policy.CLASSES and rec.get("mode") in ("ro", "rw")
            and isinstance(rec.get("rel"), list) and isinstance(rec.get("scope_index"), int)
            and isinstance(rec.get("task"), str))


def read_claimed(path, uid):
    """A spool record counts only if the gateway account wrote it: a regular
    file with one link, owned by that uid."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None, "unreadable"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return None, "not a plain file"
        if uid is None or st.st_uid != uid:
            return None, "not written by the gateway account"
        raw = os.read(fd, 4 << 20)
    finally:
        os.close(fd)
    try:
        return json.loads(raw.decode("utf-8")), None
    except (UnicodeDecodeError, ValueError):
        return None, "not JSON"


def cmd_serve(argv):
    o, pos = _opts(argv, {"--once": False, "--board": True, "--json": False})
    if pos or not o.get("--once"):
        raise Refused("usage: ygg ask serve --once [--board BOARD] (the timer provides the loop)", code=2)
    board = o.get("--board") or os.environ.get("YGG_ASK_AUDIT_BOARD")
    conf = load_conf()
    p = paths(conf)
    for d in ("grants", "inbox", "work", "done"):
        ensure_dir(p[d])
    ensure_dir(p["private"], 0o700)
    uid = gateway_uid(conf)
    lock = os.open(str(p["serve_lock"]), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            emit({"ok": True, "busy": True, "served": []})
            return 0
        served, dropped = [], []
        # Under the serve lock anything in work/ belongs to a server that died.
        # A completion already published is kept; anything else is closed as
        # interrupted and never re-run.
        for f in sorted(p["work"].glob("*.json")):
            if (p["done"] / f.name).exists():
                f.unlink()
                fsync_dir(p["work"])
                continue
            rec, _ = read_claimed(f, uid)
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
            rec, why = read_claimed(claimed, uid)
            if why or not valid_record(rec) or claimed.name != rec["receipt"] + ".json":
                claimed.unlink()
                dropped.append({"file": f.name, "reason": why or "malformed"})
                continue
            if (p["done"] / claimed.name).exists():
                claimed.unlink()
                continue
            proc, broker, status, reason = launch(conf, rec)
            if proc is None:
                served.append(finish(conf, rec, status, reason, board=board))
                continue
            prompt = PROMPT.format(caller=rec["caller"], klass=rec["class"], mode=rec["mode"],
                                   task=rec["task"]).encode("utf-8")
            try:
                status, reason, kept, total, sha, rc = collect(proc, prompt)
            finally:
                broker.close()          # the job's credential path ends with the job
            served.append(finish(conf, rec, status, reason, kept, total, sha, rc, board=board, broker=broker))
        for d in dropped:
            append_ledger(p["ask_ledger"], dict(d, event="dropped"))
        emit({"ok": True, "busy": False, "dropped": dropped,
              "served": [{"receipt": d["receipt"], "status": d["status"]} for d in served]})
        return 0
    finally:
        os.close(lock)


# ── caller side ──────────────────────────────────────────────────────────────

def default_key():
    return os.environ.get("YGG_ASK_KEY") or str(Path.home() / ".ssh" / "id_ygg_ask")


def host_trust(host, known_hosts):
    """-> (hostname, known_hosts bytes, HostKeyAlgorithms or None, transport).
    An enrolled host must have its pin; otherwise an explicit known_hosts file
    is required. An unavailable registry never falls back to ambient trust."""
    try:
        import ygg_v1
    except ImportError:
        raise Refused("the fleet registry module is unavailable, so host trust cannot be checked; refusing",
                      code=3, status="blocked")
    root = ygg_v1.resolve_ygg_root()
    try:
        hosts_doc = ygg_v1.read_fleet_views(root, read_only=True)[0]
    except Exception as exc:
        raise Refused("fleet registry unreadable (%s); refusing to guess trust" % getattr(exc, "error_code", exc),
                      code=3, status="blocked")
    entry = (hosts_doc.get("hosts") or {}).get(host)
    if entry is not None:
        try:
            enr = ygg_v1.Enrollment(root, host, entry)
        except Exception as exc:
            raise Refused("host %s is enrolled but its pinned host key is missing or invalid (%s); re-run ygg join"
                          % (host, getattr(exc, "error_code", exc)), code=3, status="blocked")
        pin = enr.pin
        line = "%s %s %s\n" % (enr.host, pin["algorithm"], pin["key"])
        return enr.host, line.encode(), ygg_v1.host_key_algorithms_for(pin["algorithm"]), "pinned"
    if not known_hosts:
        raise Refused("host %s is not enrolled; run ygg join, or pass --known-hosts FILE with its host key" % host,
                      code=3, status="blocked")
    try:
        data = Path(known_hosts).expanduser().read_bytes()
    except OSError as exc:
        raise Refused("cannot read --known-hosts (%s)" % type(exc).__name__, code=2)
    if len(data) > 65536:
        raise Refused("--known-hosts file is too large", code=2)
    return host, data, None, "known-hosts-file"


def write_ssh_config(host, key, account, known_hosts):
    """A private, per-invocation directory: this caller's key, this host's
    pinned key copy, and a config no other caller or call can replace."""
    if not HOST.fullmatch(host):
        raise Refused("invalid host (an alias like buildbox; the login is always the ask account)", code=2)
    key = str(Path(key).expanduser().absolute())
    if not Path(key).is_file():
        raise Refused("caller key not found: " + key, code=2)
    hostname, kh, algos, transport = host_trust(host, known_hosts)
    for v in (key, hostname):
        if any(c in v for c in ' "\\\n\r\t'):
            raise Refused("paths with spaces or quotes cannot be written into the ssh config", code=2)
    base = ensure_dir(Path.home() / ".ygg" / "ask" / "ssh", 0o700)
    os.chmod(base, 0o700)
    d = Path(tempfile.mkdtemp(prefix="call-", dir=base))
    (d / "known_hosts").write_bytes(kh)
    lines = ["# generated by ygg ask for one call; removed when it ends", "Host ygg-ask-" + host,
             "    HostName " + hostname, "    User " + account, "    IdentityFile " + key,
             "    IdentitiesOnly yes", "    IdentityAgent none", "    PubkeyAuthentication yes",
             "    PasswordAuthentication no", "    KbdInteractiveAuthentication no",
             "    HostbasedAuthentication no", "    GSSAPIAuthentication no",
             "    PreferredAuthentications publickey", "    ControlMaster no", "    ControlPath none",
             "    ControlPersist no", "    BatchMode yes", "    StrictHostKeyChecking yes",
             "    UserKnownHostsFile " + str(d / "known_hosts"), "    GlobalKnownHostsFile /dev/null",
             "    UpdateHostKeys no", "    VerifyHostKeyDNS no", "    CheckHostIP no", "    ForwardAgent no",
             "    ForwardX11 no", "    ClearAllForwardings yes", "    PermitLocalCommand no", "    RequestTTY no",
             "    ConnectTimeout 10", "    LogLevel ERROR"]
    if algos:
        lines.append("    HostKeyAlgorithms " + algos)
    atomic_write(d / "config", "\n".join(lines) + "\n", 0o600)
    return d, transport


def run_capped(argv, stdin_bytes, cap, timeout):
    """Both streams are read with a cap; a peer that floods is cut off."""
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    bufs = {proc.stdout: bytearray(), proc.stderr: bytearray()}
    over = threading.Event()

    def pump(stream, limit):
        buf = bufs[stream]
        while True:
            chunk = stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536)
            if not chunk:
                return
            if len(buf) + len(chunk) > limit:
                over.set()
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                return
            buf += chunk
    ts = [threading.Thread(target=pump, args=(proc.stdout, cap), daemon=True),
          threading.Thread(target=pump, args=(proc.stderr, 16384), daemon=True)]
    for t in ts:
        t.start()
    with contextlib.suppress(OSError):
        proc.stdin.write(stdin_bytes or b"")
        proc.stdin.close()
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise
    for t in ts:
        t.join(timeout=5)
    return rc, bytes(bufs[proc.stdout]), bytes(bufs[proc.stderr]), over.is_set()


def call_gateway(host, key, command, account, known_hosts=None, stdin_bytes=b""):
    d, transport = write_ssh_config(host, key, account, known_hosts)
    try:
        argv = ["ssh", "-F", str(d / "config"), "-T", "ygg-ask-" + host, command]
        try:
            rc, out, err, over = run_capped(argv, stdin_bytes, REPLY_CAP + 4096, 90)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Refused("host unreachable (" + type(exc).__name__ + ")", code=3, status="blocked")
    finally:
        shutil.rmtree(d, ignore_errors=True)
    if over:
        raise Refused("the host's reply exceeds the reply limit", code=3, status="blocked")
    if rc == 255:
        raise Refused("ssh failed: " + printable(err.decode("utf-8", "replace").strip()[-300:]), code=3,
                      status="blocked")
    try:
        reply = json.loads(out.decode("utf-8"))
        if not isinstance(reply, dict):
            raise ValueError
    except (UnicodeDecodeError, ValueError):
        raise Refused("the host did not answer as a ygg ask gateway (is the key granted there?)", code=3,
                      status="blocked")
    reply["host"], reply["transport"] = host, transport
    return rc, reply


def _field(value, pattern=None, kind=str):
    """A reply field fit for a terminal: the right type, an expected shape."""
    if not isinstance(value, kind) or isinstance(value, bool):
        return "?"
    if pattern is not None and not pattern.fullmatch(str(value)):
        return "?"
    return printable(str(value))


STATUS = re.compile(r"(queued|running|done|declined|blocked|refused|refused-by-grant)\Z")


def cmd_submit(target, argv):
    o, pos = _opts(argv, {"--task-file": True, "--scope": True, "--class": True, "--key": True,
                          "--account": True, "--known-hosts": True, "--json": False})
    host, sep, harness = target.rpartition(":")
    if pos or not sep or harness not in policy.HARNESSES or "--task-file" not in o or "--scope" not in o:
        raise Refused("usage: ygg ask <host>:<claude|codex> --task-file F --scope DIR[:ro|:rw] "
                      "[--class read] [--key K] [--known-hosts F] [--json]", code=2)
    try:
        task = Path(o["--task-file"]).expanduser().read_bytes()
    except OSError as exc:
        raise Refused("cannot read task file (" + type(exc).__name__ + ")", code=2)
    if len(task) > policy.MAX_REQUEST:
        raise Refused("task file larger than %d bytes" % policy.MAX_REQUEST, code=2)
    req = {"harness": harness, "class": o.get("--class", "read"), "scope": o["--scope"],
           "task": task.decode("utf-8", "replace")}
    rc, reply = call_gateway(host, o.get("--key") or default_key(), "submit", o.get("--account", "yggask"),
                             o.get("--known-hosts"), json.dumps(req).encode("utf-8"))
    if o.get("--json"):
        emit(reply)
    elif reply.get("ok") and RECEIPT.fullmatch(str(reply.get("receipt"))):
        print("receipt %s (%s on %s, queued)" % (reply["receipt"], harness, host))
        print("next: ygg ask --result %s %s" % (host, reply["receipt"]))
    else:
        print("%s: %s" % (_field(reply.get("status"), STATUS), _field(reply.get("error"))), file=sys.stderr)
        return rc or 3
    return rc


def cmd_result(argv):
    o, pos = _opts(argv, {"--key": True, "--account": True, "--known-hosts": True, "--json": False})
    if len(pos) != 2 or not RECEIPT.fullmatch(pos[1]):
        raise Refused("usage: ygg ask --result <host> <receipt> [--key K] [--json]", code=2)
    rc, reply = call_gateway(pos[0], o.get("--key") or default_key(), "result " + pos[1],
                             o.get("--account", "yggask"), o.get("--known-hosts"))
    if o.get("--json"):
        emit(reply)
    elif not reply.get("ok"):
        print("%s: %s" % (_field(reply.get("status"), STATUS), _field(reply.get("error"))), file=sys.stderr)
    else:
        reason = reply.get("reason")
        print("status %s%s" % (_field(reply.get("status"), STATUS),
                               " (" + _field(reason) + ")" if reason else ""))
        if isinstance(reply.get("result"), str) and reply["result"]:
            print(printable(reply["result"].rstrip("\n")))
        if reply.get("truncated") is True:
            print("[result truncated; %s bytes of output, sha256 %s]" % (
                _field(reply.get("output_bytes"), kind=int), _field(reply.get("output_sha256"), HEX64)))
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
