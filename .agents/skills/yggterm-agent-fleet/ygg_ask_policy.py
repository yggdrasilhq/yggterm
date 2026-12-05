"""Admission checks for host-targeted requests (`ygg ask`).

Admission is not an execution sandbox. The caller's task remains untrusted:
this module only decides whether a request falls inside a caller's grant. The
boundary that constrains what a harness can do once admitted is the harness's
own sandbox (see ygg-ask.py, `harness_argv`).
"""
import re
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
DURATION = re.compile(r"([1-9][0-9]{0,4})([mhd])\Z")


def caller_name(value):
    if not isinstance(value, str) or not CALLER.fullmatch(value) or value in (".", ".."):
        raise ValueError("invalid caller")
    return value


def scope_value(value):
    if not isinstance(value, str):
        raise ValueError("invalid scope")
    path, sep, mode = value.rpartition(":")
    if not sep or mode not in ("ro", "rw") or not path or "\x00" in path:
        raise ValueError("invalid scope")
    resolved = Path(path).expanduser().resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError("scope is not a directory")
    return str(resolved), mode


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


def _scopes(grant):
    scopes = grant.get("scopes")
    if scopes is None and "scope" in grant:
        scopes = [grant["scope"]]
    if not isinstance(scopes, list) or not scopes:
        raise ValueError("grant has no scope")
    return scopes


def check(grant, request, now=None):
    """Return None when admitted, else a short reason. Malformed input refuses."""
    try:
        now = time.time() if now is None else now
        if not isinstance(grant, dict) or not isinstance(request, dict):
            return "malformed grant or request"
        expiry = grant["expires_at"]
        if isinstance(expiry, bool) or not isinstance(expiry, (int, float)) or not expiry < float("inf"):
            return "malformed grant"
        if not now < expiry:
            return "grant expired"
        harnesses, classes = grant["harnesses"], grant["classes"]
        if not isinstance(harnesses, list) or not set(harnesses) <= HARNESSES:
            return "malformed grant"
        if not isinstance(classes, list) or not set(classes) <= CLASSES:
            return "malformed grant"
        if request["harness"] not in harnesses:
            return "harness not granted"
        if request["class"] not in classes:
            return "class not granted"
        task = request["task"]
        if not isinstance(task, str) or not task.strip() or len(task.encode("utf-8")) > MAX_REQUEST:
            return "task empty or too large"
        try:
            target, requested_mode = scope_value(request["scope"])
        except (ValueError, OSError, RuntimeError):
            return "scope is not an existing directory"
        rw_denied = False
        for scope in _scopes(grant):
            root, allowed_mode = scope_value(scope)
            if Path(target).is_relative_to(Path(root)):
                if allowed_mode == "ro" and requested_mode != "ro":
                    rw_denied = True
                    continue
                return None
        return "read-write requested under a read-only grant" if rw_denied else "scope outside the grant"
    except (KeyError, TypeError, ValueError, OSError, RuntimeError):
        return "malformed grant or request"


def permitted(grant, request, now=None):
    """Return False on malformed, expired, unsupported or out-of-scope input."""
    return check(grant, request, now) is None
