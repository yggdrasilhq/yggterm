"""Admission rules for host-targeted requests (`ygg ask`).

Admission decides whether a request falls inside a caller's grant: harness,
class, a directory beneath a granted scope, and the mode. It is not the
boundary that constrains the work; that is the sandbox the watcher builds
(ygg-ask.py, `sandbox_argv`), which binds only the scope it opened.

Two checks happen at different times and with different powers:
- the gateway (the receiving account, which cannot see the owner's files)
  checks a request LEXICALLY against the grant's recorded paths;
- the watcher (the owner) re-checks it at launch and opens the scope by a
  no-follow descriptor walk from the pinned grant directory (`open_scope`).
"""
import os
import re
import stat
import time
from pathlib import Path

CALLER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
HARNESSES = frozenset({"claude", "codex"})
CLASSES = frozenset({"read", "repo-check"})
# Owner gates. No grant can carry these, whatever spelling a caller tries; they
# are named so a refusal can say why rather than "unknown class".
NEVER_GRANTABLE = frozenset({
    "mail", "message", "messages", "outward", "post", "spend", "spending", "payment",
    "filing", "filings", "credential-export", "credentials", "account-switch", "switch",
})
MAX_REQUEST = 65536
MAX_GRANT_SECONDS = 365 * 86400
MAX_SCOPE_DEPTH = 32
DURATION = re.compile(r"([1-9][0-9]{0,4})([mhd])\Z")
COMPONENT = re.compile(r"[^/\x00]{1,255}\Z")


class ScopeChanged(Exception):
    """The granted directory or a component beneath it is not what was granted."""


def caller_name(value):
    if not isinstance(value, str) or not CALLER.fullmatch(value) or value in (".", ".."):
        raise ValueError("invalid caller")
    return value


def class_list(values):
    """Validate requested grant classes; never-grantable ones are named."""
    out = []
    for value in values:
        if value in NEVER_GRANTABLE:
            raise ValueError("never grantable: " + value + " (an owner gate, not a grant class)")
        if value not in CLASSES:
            raise ValueError("unknown class: " + str(value) + "; grantable: " + ", ".join(sorted(CLASSES)))
        if value not in out:
            out.append(value)
    if not out:
        raise ValueError("no class given")
    return out


def harness_list(values):
    out = []
    for value in values:
        if value not in HARNESSES:
            raise ValueError("unknown harness: " + str(value) + "; supported: " + ", ".join(sorted(HARNESSES)))
        if value not in out:
            out.append(value)
    if not out:
        raise ValueError("no harness given")
    return out


def duration_seconds(text):
    m = DURATION.fullmatch(text or "")
    if not m:
        raise ValueError("duration must look like 30d, 12h or 45m")
    seconds = int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]
    if seconds > MAX_GRANT_SECONDS:
        raise ValueError("a grant lasts at most 365d")
    return seconds


def split_mode(text):
    path, sep, mode = (text or "").rpartition(":")
    if not sep or mode not in ("ro", "rw") or not path or "\x00" in path:
        raise ValueError("scope must look like DIR:ro or DIR:rw")
    return path, mode


def pin_scope(text):
    """At grant time: resolve the directory once and pin its identity."""
    path, mode = split_mode(text)
    resolved = Path(path).expanduser().resolve(strict=True)
    st = os.stat(resolved)
    if not os.path.isdir(resolved):
        raise ValueError("scope is not a directory")
    return {"path": str(resolved), "mode": mode, "dev": st.st_dev, "ino": st.st_ino}


def components(path):
    """Absolute path -> components, refusing anything that is not plain."""
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError("not absolute")
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if any(p == ".." or not COMPONENT.fullmatch(p) for p in parts) or len(parts) > MAX_SCOPE_DEPTH:
        raise ValueError("path has a parent reference or an invalid component")
    return parts


def lexical_scope(grant, text, owner_home):
    """Gateway-side: map a requested `DIR[:ro|:rw]` onto one granted scope.

    Returns (scope index, relative components, mode). `~/` means the owner's
    home. Nothing here touches the filesystem; the watcher re-checks for real.
    """
    if not isinstance(text, str):
        raise ValueError("invalid scope")
    if not text.endswith((":ro", ":rw")):
        text += ":ro"
    path, mode = split_mode(text)
    if path == "~" or path.startswith("~/"):
        path = owner_home.rstrip("/") + path[1:]
    wanted = components(path)
    rw_denied = False
    for i, scope in enumerate(grant.get("scopes") or []):
        root = components(scope["path"])
        if wanted[:len(root)] == root:
            if scope["mode"] == "ro" and mode == "rw":
                rw_denied = True
                continue
            return i, wanted[len(root):], mode
    raise ValueError("read-write requested under a read-only grant" if rw_denied else "scope outside the grant")


def admit(grant, request, owner_home, now=None):
    """Return (reason, scope) where reason is None when admitted."""
    try:
        now = time.time() if now is None else now
        if not isinstance(grant, dict) or not isinstance(request, dict):
            return "malformed grant or request", None
        expiry = grant["expires_at"]
        if isinstance(expiry, bool) or not isinstance(expiry, (int, float)) or not expiry < float("inf"):
            return "malformed grant", None
        if not now < expiry:
            return "grant expired", None
        if not set(grant["harnesses"]) <= HARNESSES or not set(grant["classes"]) <= CLASSES:
            return "malformed grant", None
        if request["harness"] not in grant["harnesses"]:
            return "harness not granted", None
        if request["class"] not in grant["classes"]:
            return "class not granted", None
        task = request["task"]
        if not isinstance(task, str) or not task.strip() or len(task.encode("utf-8")) > MAX_REQUEST:
            return "task empty or too large", None
        try:
            return None, lexical_scope(grant, request["scope"], owner_home)
        except ValueError as exc:
            return str(exc), None
    except (KeyError, TypeError, AttributeError):
        return "malformed grant or request", None


def open_scope(scope, rel):
    """Watcher-side: open the granted directory by a no-follow walk from `/`,
    check its pinned identity on the descriptor itself, then walk `rel`
    beneath it the same way. Returns a directory descriptor that the sandbox
    binds; the name is never resolved again after this."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    root = components(scope["path"])
    rel = list(rel)
    if any(p == ".." or not COMPONENT.fullmatch(p) for p in rel):
        raise ScopeChanged("invalid component beneath the scope")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        if not root:
            raise ScopeChanged("refusing to grant the filesystem root")
        for i, part in enumerate(root + rel):
            try:
                nfd = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                raise ScopeChanged("cannot open %r without following links (%s)" % (part, exc.strerror))
            os.close(fd)
            fd = nfd
            if i == len(root) - 1:
                st = os.fstat(fd)
                if (st.st_dev, st.st_ino) != (scope["dev"], scope["ino"]):
                    raise ScopeChanged("the granted directory was replaced")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _unescape_mount(path):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), path)


def scope_hazards(fd, limit=1000000, mountinfo=None):
    """Return a reason the opened scope must not be served, or None.

    bubblewrap binds recursively, so a mount nested anywhere under the scope
    would come along into /work; refuse instead. A socket or device node in
    the scope would let a job reach a service or a device even through a
    read-only bind; refuse those too. The walk never follows links and stops
    with a refusal beyond `limit` entries rather than guessing."""
    real = os.readlink("/proc/self/fd/%d" % fd)
    if mountinfo is None:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as fh:
            mountinfo = fh.read()
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) > 4:
            point = _unescape_mount(fields[4])
            if point.startswith(real.rstrip("/") + "/"):
                return "a mount is nested inside the scope at " + point
    root_dev = os.fstat(fd).st_dev
    seen = 0
    for _dirpath, dirnames, filenames, dfd in os.fwalk(".", dir_fd=fd, follow_symlinks=False):
        for name in dirnames + filenames:
            seen += 1
            if seen > limit:
                return "the scope has more than %d entries; too large to verify" % limit
            try:
                st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISSOCK(st.st_mode):
                return "the scope contains a socket (%s)" % name
            if stat.S_ISCHR(st.st_mode) or stat.S_ISBLK(st.st_mode):
                return "the scope contains a device node (%s)" % name
            if stat.S_ISDIR(st.st_mode) and st.st_dev != root_dev:
                return "a different filesystem is mounted inside the scope (%s)" % name
    return None
