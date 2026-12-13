#!/usr/bin/env python3
"""`ygg auth status`: native sign-in health and quota, per host and harness.

Everything here is asked of the provider's own CLI, on the host that holds the
sign-in. This module never opens a credential file, never makes a provider
request of its own and never moves a token between hosts. A peer is asked the
same question about itself over the pinned SSH path, and only the rows that
pass the wire validator come back.

  claude-code  `claude auth status --json` for health. For quota, the usage
               cache the CLI keeps in its own `.claude.json`; when that is old,
               one `claude -p /usage` run (no model turn) lets the CLI renew it.
  codex        `codex app-server`: `account/read` without a token refresh, then
               `account/rateLimits/read`.

`ok` means the provider answered for this sign-in: the CLI's local word alone
is not enough. What cannot be measured or confirmed is `unknown` with a closed
reason. Rows are observed afresh on every call; ygg keeps no cache of its own.
"""
from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import threading
import time

import ygg_v1 as v1

AUTH_STATUS_ARGS = ["auth", "status", "--json"]
# Safe mode keeps the user's hooks, plugins and MCP servers out of a status
# check; no session persistence keeps it out of their resume list.
USAGE_ARGS = ["-p", "/usage", "--output-format", "json", "--safe-mode", "--no-session-persistence"]
AUTH_TIMEOUT_S = 15
USAGE_TIMEOUT_S = 45
APP_SERVER_TIMEOUT_S = 20
PEER_TIMEOUT_S = 100        # above the sum of the three probes a peer may run
CLAUDE_FRESH_S = 600        # an older reading is asked for again, and labelled stale if not renewed
WINDOW_SECONDS = {"5h": 5 * 3600, "weekly": 7 * 86400}
# Where user-level installs put the CLIs; a non-interactive SSH PATH has none of them.
USER_BIN_DIRS = (".local/bin", ".ygg/ynpm/bin", ".yggterm/ynpm/bin")
SIGNED_OUT_RE = re.compile(r"\b401\b|unauthorized|(log|sign) ?in again|logged out|refresh token|run /login"
                           r"|token.{0,20}(expired|invalidated|revoked)", re.I)
# The lines `/usage` prints only once it has figures for the account.
USAGE_LINE_RE = re.compile(r"^Current (session|week)", re.M)
PLAN_RE = re.compile(r"^[a-z0-9_]{1,32}$")


def probe_env() -> dict:
    """The environment a native CLI is asked in. API keys and the variables of a
    surrounding agent session, its store overrides included, would answer for
    something other than this host's own sign-in."""
    env = {k: v for k, v in os.environ.items()
           if not (k.startswith(v1.SECRET_ENV_PREFIXES) or k.startswith("CLAUDECODE")
                   or any(s in k for s in v1.SECRET_ENV_SUBSTRINGS))}
    home = Path.home()
    env["PATH"] = os.pathsep.join([env.get("PATH", os.defpath)] + [str(home / d) for d in USER_BIN_DIRS])
    return env


# ---- running a native CLI ----------------------------------------------------

def _spawn(argv: list, env: dict, stdin):
    # Its own process group: a CLI launcher's child must die with it.
    return subprocess.Popen(argv, env=env, cwd=str(Path.home()), stdin=stdin, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, start_new_session=True)


def _kill(proc) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    proc.wait()


def run_json(argv: list, env: dict, timeout: float) -> tuple[int, dict | None]:
    """-> (exit code, the JSON object printed, or None)."""
    try:
        proc = _spawn(argv, env, subprocess.DEVNULL)
    except OSError:
        return -1, None
    try:
        out, _ = proc.communicate(timeout=timeout)
        doc = json.loads(out.decode("utf-8"))
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return -1, None
    finally:
        _kill(proc)
    return proc.returncode, doc if isinstance(doc, dict) else None


def ask_app_server(codex: str, env: dict) -> dict:
    """-> {request id: reply} for the account and rate-limit reads; what did not
    arrive in time is absent."""
    requests = [
        {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "ygg", "version": v1.YGG_VERSION}}},
        {"method": "initialized"},
        {"id": 2, "method": "account/read", "params": {"refreshToken": False}},
        {"id": 3, "method": "account/rateLimits/read"},
    ]
    replies: dict = {}
    try:
        proc = _spawn([codex, "app-server"], env, subprocess.PIPE)
    except OSError:
        return replies
    timer = threading.Timer(APP_SERVER_TIMEOUT_S, _kill, (proc,))
    timer.start()
    try:
        # stdin stays open while reading: the server exits when it closes.
        proc.stdin.write("".join(json.dumps(r) + "\n" for r in requests).encode("utf-8"))
        proc.stdin.flush()
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") in (2, 3) and "method" not in msg:
                replies[msg["id"]] = msg
            if len(replies) == 2:
                break
    except OSError:
        pass
    finally:
        timer.cancel()
        _kill(proc)
        for stream in (proc.stdin, proc.stdout):
            try:
                stream.close()
            except OSError:
                pass
    return replies


# ---- shaping one row ---------------------------------------------------------

def _quota(state: str, reason: str, windows=(), as_of: float | None = None) -> dict:
    return {"state": state, "reason": reason, "as_of": None if as_of is None else v1.utc_now_iso(as_of),
            "windows": list(windows)}


def _no_quota(reason: str = "no_admitted_native_observation") -> dict:
    return _quota("unknown", reason)


def _row(host: str, harness: str, health: str, reason: str, quota: dict | None = None,
         account: str | None = None, plan=None) -> dict:
    plan = plan.lower() if isinstance(plan, str) else None
    return {"host": host, "harness": harness, "account": account,
            "plan": plan if plan and PLAN_RE.match(plan) else None,
            "auth_health": health, "health_reason": reason, "as_of": v1.utc_now_iso(),
            "quota": quota or _no_quota()}


def account_label(email) -> str | None:
    """The local profile slug for this sign-in, the name `ygg auth list` uses."""
    if not isinstance(email, str) or not email:
        return None
    return re.sub(r"[^a-zA-Z0-9_\-.]", "_", email).lower()[:64]


def _window(name: str, used, resets_at: float | None) -> dict | None:
    if type(used) not in (int, float) or not 0 <= used <= 10000:
        return None
    try:
        resets = None if resets_at is None else v1.utc_now_iso(resets_at)
    except (OverflowError, OSError, ValueError):
        resets = None
    return {"window": name, "used_pct": min(100, int(round(used))), "resets_at": resets}


def _epoch(text) -> float | None:
    if not isinstance(text, str):
        return None
    try:
        stamp = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp.timestamp() if stamp.tzinfo else None


# ---- Claude Code -------------------------------------------------------------

def _claude_cache() -> tuple[dict | None, bool]:
    """-> (the CLI's usage cache, whether it belongs to the signed-in account)."""
    try:
        doc = json.loads((Path.home() / ".claude.json").read_text(encoding="utf-8"))
        cache = doc["cachedUsageUtilization"]
        if type(cache["utilization"]) is not dict or type(cache["fetchedAtMs"]) not in (int, float):
            return None, False
    except (OSError, ValueError, KeyError, TypeError):
        return None, False
    owner = doc.get("oauthAccount")
    uuid_now = owner.get("accountUuid") if isinstance(owner, dict) else None
    return cache, bool(uuid_now) and cache.get("accountUuid") == uuid_now


def probe_usage(claude: str, env: dict) -> tuple[str, str]:
    """Run `/usage` -> the (health, reason) its answer supports."""
    rc, doc = run_json([claude, *USAGE_ARGS], env, USAGE_TIMEOUT_S)
    text = str((doc or {}).get("result", ""))
    if rc != 0 or doc is None or doc.get("is_error"):
        # Only a failure is searched: a normal report is free to mention 401.
        if SIGNED_OUT_RE.search(text):
            return "reauthorization_required", "provider_rejected"
        return "unknown", "probe_failed"
    return ("ok", "ok") if USAGE_LINE_RE.search(text) else ("unknown", "probe_failed")


def claude_quota(claude: str, env: dict, refresh: bool) -> tuple[str, str, dict]:
    """-> (health, reason, quota). A recent reading for this account stands for
    the provider's answer; anything older is asked for again."""
    cache, ours = _claude_cache()
    health, reason = "ok", "ok"
    if refresh or not ours or time.time() - cache["fetchedAtMs"] / 1000 > CLAUDE_FRESH_S:
        health, reason = probe_usage(claude, env)
        cache, ours = _claude_cache()
    if health == "reauthorization_required":
        return health, reason, _no_quota("probe_failed")
    return health, reason, _cached_quota(cache, ours, health != "ok")


def _cached_quota(cache: dict | None, ours: bool, probe_failed: bool) -> dict:
    if cache is None:
        return _no_quota("probe_failed" if probe_failed else "no_admitted_native_observation")
    if not ours:
        return _no_quota("identity_fingerprint_changed")
    fetched = cache["fetchedAtMs"] / 1000
    age = time.time() - fetched
    windows = []
    for key, name in (("five_hour", "5h"), ("seven_day", "weekly")):
        raw = cache["utilization"].get(key)
        if not isinstance(raw, dict):
            continue
        resets = _epoch(raw.get("resets_at"))
        # A window that has rolled over since the reading says nothing about now.
        if (resets <= time.time()) if resets is not None else (age >= WINDOW_SECONDS[name]):
            continue
        # `utilization` is the figure the CLI itself displays.
        shown = raw.get("utilization")
        window = _window(name, raw.get("utilization_precise") if shown is None else shown, resets)
        if window:
            windows.append(window)
    stale = age > CLAUDE_FRESH_S
    why = "probe_failed" if probe_failed else ("observation_stale" if stale else "ok")
    if not windows:
        return _no_quota("observation_stale" if why == "ok" else why)
    return _quota("stale" if stale else "measured", why, windows, fetched)


def observe_claude(host: str, env: dict, refresh: bool) -> dict:
    claude = shutil.which("claude", path=env["PATH"])
    if claude is None:
        return _row(host, "claude-code", "unknown", "unsupported_binary")
    _, status = run_json([claude, *AUTH_STATUS_ARGS], env, AUTH_TIMEOUT_S)
    if status is None or type(status.get("loggedIn")) is not bool:
        return _row(host, "claude-code", "unknown", "probe_failed", _no_quota("probe_failed"))
    if not status["loggedIn"]:
        return _row(host, "claude-code", "reauthorization_required", "not_signed_in")
    account = account_label(status.get("email"))
    plan = status.get("subscriptionType")
    expires = _epoch(status.get("loginExpiresAt"))
    if expires is not None and expires <= time.time():
        return _row(host, "claude-code", "expired", "login_expired", account=account, plan=plan)
    # An API key or a third-party provider is only known to be configured here.
    if status.get("apiProvider") != "firstParty" or status.get("authMethod") != "claude.ai":
        return _row(host, "claude-code", "unknown", "unverified", account=account, plan=plan)
    health, reason, quota = claude_quota(claude, env, refresh)
    return _row(host, "claude-code", health, reason, quota, account, plan)


# ---- codex -------------------------------------------------------------------

def codex_quota(result) -> dict:
    limits = result.get("rateLimits") if isinstance(result, dict) else None
    windows = []
    for key in ("primary", "secondary"):
        raw = limits.get(key) if isinstance(limits, dict) else None
        if not isinstance(raw, dict):
            continue
        name = {300: "5h", 10080: "weekly"}.get(raw.get("windowDurationMins"))
        if name is None:
            continue
        resets = raw.get("resetsAt")
        window = _window(name, raw.get("usedPercent"), resets if type(resets) is int else None)
        if window:
            windows.append(window)
    if not windows:
        return _no_quota()
    return _quota("measured", "ok", windows, time.time())


def observe_codex(host: str, env: dict, refresh: bool) -> dict:
    """Every call is a live read, so `refresh` changes nothing here."""
    codex = shutil.which("codex", path=env["PATH"])
    if codex is None:
        return _row(host, "codex", "unknown", "unsupported_binary")
    replies = ask_app_server(codex, env)
    read = replies.get(2, {}).get("result")
    if not isinstance(read, dict):
        return _row(host, "codex", "unknown", "probe_failed", _no_quota("probe_failed"))
    account = read.get("account")
    if not isinstance(account, dict):
        if read.get("requiresOpenaiAuth") is True:
            return _row(host, "codex", "reauthorization_required", "not_signed_in")
        return _row(host, "codex", "unknown", "not_signed_in")   # another model provider is configured
    label, plan = account_label(account.get("email")), account.get("planType")
    if account.get("type") != "chatgpt":   # a stored key: nothing here asks its provider
        return _row(host, "codex", "unknown", "unverified", account=label, plan=plan)
    limits = replies.get(3, {})
    if "result" in limits:
        return _row(host, "codex", "ok", "ok", codex_quota(limits["result"]), label, plan)
    # `account/read` only reports what is stored; without a provider answer the
    # sign-in is not confirmed. The error text is classified and dropped.
    error = limits.get("error")
    if isinstance(error, dict) and SIGNED_OUT_RE.search(str(error.get("message", ""))):
        return _row(host, "codex", "reauthorization_required", "provider_rejected", account=label, plan=plan)
    return _row(host, "codex", "unknown", "probe_failed", _no_quota("probe_failed"), label, plan)


OBSERVERS = {"claude-code": observe_claude, "codex": observe_codex}


def local_rows(host: str, harness: str, refresh: bool) -> list:
    env = probe_env()

    def one(name):
        try:
            return OBSERVERS[name](host, env, refresh)
        except Exception:  # noqa: BLE001 - one harness never takes the view down
            return _row(host, name, "unknown", "probe_failed", _no_quota("probe_failed"))

    names = list(OBSERVERS) if harness == "all" else [harness]
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(names)) as pool:
        return list(pool.map(one, names))


# ---- fleet -------------------------------------------------------------------

def peer_rows(root: Path, alias: str, harness: str, refresh: bool) -> list:
    enr = v1._enrollment_for(root, alias)
    who = v1.remote_whoami(enr)[0]
    if any(who[k] != enr.entry.get(k) for k in v1.WHOAMI_DATA_KEYS):
        raise v1.V1Error("identity_drift", source=alias)
    rc, out = v1.ssh_call(enr, "auth_status_local", harness=harness, refresh=refresh, timeout=PEER_TIMEOUT_S)
    if rc == 127 and not out.strip():
        raise v1.V1Error("remote_path_missing", source=alias)
    env = v1._peer_envelope(rc, out, "auth_status", ["auth", "status"], alias)
    # The row is named by this host's enrollment, never by what the peer calls itself.
    return [dict(row, host=alias) for row in env["data"].get("accounts", [])]


def _render(rows: list, errors: list) -> None:
    for r in rows:
        who = r["account"] or "-"
        if r["plan"]:
            who += " (" + r["plan"] + ")"
        reason = "" if r["health_reason"] == "ok" else " (" + r["health_reason"] + ")"
        print("%s  %s  %s  sign-in: %s%s" % (r["host"], r["harness"], who, r["auth_health"], reason))
        q = r["quota"]
        if q["state"] == "unknown":
            print("    quota: unknown (%s)" % q["reason"])
            continue
        parts = ["%s %d%% used, resets %s" % (w["window"], w["used_pct"], w["resets_at"] or "unknown")
                 for w in q["windows"]]
        stale = "" if q["state"] == "measured" else "stale, " + q["reason"] + ", "
        print("    quota: %s  [%sas of %s]" % ("; ".join(parts), stale, q["as_of"]))
    for e in errors:
        print("%s  unknown (%s): %s" % (e["source"], e["error_code"], e["remediation"]))


def cmd_auth_status(args: dict) -> int:
    as_json, refresh = bool(args.get("json")), bool(args.get("refresh"))
    local_only, host = bool(args.get("local")), args.get("host") or "all"
    harness = {"claude": "claude-code"}.get(args.get("harness"), args.get("harness") or "all")
    if harness != "all" and harness not in OBSERVERS:
        raise v1.UsageError("--harness must be claude-code, codex or all")
    if host != "all" and not v1._is_re(host, v1.RE_ALIAS, 64):
        raise v1.UsageError("--host must be an enrolled alias or 'all'")
    if local_only and args.get("host"):
        raise v1.UsageError("--local cannot be combined with --host")
    root = v1.resolve_ygg_root(args.get("root"))
    hosts_doc = v1.read_fleet_views(root, read_only=True)[0]
    self_n = v1.self_name(hosts_doc)
    enrolled = hosts_doc.get("hosts") if type(hosts_doc.get("hosts")) is dict else {}
    local_id = (v1.read_root_json(root) or {}).get("host_id")

    errors: list = []
    jobs: dict = {}
    if local_only or host in ("all", self_n):
        jobs[self_n] = lambda: local_rows(self_n, harness, refresh)
    if not local_only:
        if host not in ("all", self_n) and host not in enrolled:
            raise v1.V1Error("not_found", source=host)
        for alias, entry in enrolled.items():
            if host not in ("all", alias) or not v1._is_re(alias, v1.RE_ALIAS, 64):
                continue
            if alias == self_n or (local_id and type(entry) is dict and entry.get("host_id") == local_id):
                errors.append(v1.make_error_record(alias, "identity_drift"))
                continue
            jobs[alias] = lambda a=alias: peer_rows(root, a, harness, refresh)

    rows, coverage = [], []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(8, len(jobs)))) as pool:
        futures = {name: pool.submit(job) for name, job in jobs.items()}
        for name in sorted(futures):
            try:
                rows.extend(futures[name].result())
                coverage.append(v1.make_coverage(name, "live", "ok", ttl=v1.SNAPSHOT_TTL_SECONDS))
                continue
            except v1.V1Error as exc:
                code = exc.error_code
            except Exception:  # noqa: BLE001 - never leak a traceback or peer text
                code = "contract_hash_mismatch"
            errors.append(v1.make_error_record(name, code))
            coverage.append(v1.make_coverage(name, v1._unreachable_quality(code)[0], v1._reason_for(code)))

    if as_json:
        v1.emit(v1.make_envelope(["auth", "status"], not errors, {"accounts": rows}, coverage, errors,
                                 "auth_status"), "auth_status")
    else:
        _render(rows, errors)
    return 3 if errors else 0
