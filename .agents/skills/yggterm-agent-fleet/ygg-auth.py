#!/usr/bin/env python3
"""ygg-auth — the fleet auth-rotation plane (base tier, like booter/monitor/ygg-ci).

DEFECT THIS EXISTS FOR (owner, 2026-09-20):
  One subscription per harness strands the fleet: when codex hits its usage
  limit, every codex row on the host parks until it resets, and the only
  remedy was a human hand-editing ~/.codex/auth.json. The owner keeps
  multiple paid subscriptions per harness precisely so the fleet can rotate;
  the switch just did not exist. Proven prototype: switch-chatgpt.py on the
  litellm LXC (device-code login + per-account snapshots), productized here
  for the fleet's own harnesses.

SHAPE:
  Per harness, ONE live auth file (~/.codex/auth.json for codex) and a local
  profile store ~/.yggterm/auth/<harness>/<email-slug>.json holding VERBATIM
  harness auth records. Verbatim, not normalized: restore = byte-faithful
  swap, so format evolution (codex added auth_mode + last_refresh) cannot
  corrupt a stored profile.

  capture-on-leave is the rotation invariant: before a switch overwrites the
  live file it re-snapshots the CURRENT live record into its own profile,
  because the harness refreshes tokens in place while running. Switching is
  therefore lossless in both directions.

  Agents rotate themselves: on a usage-limit wall, `ygg-auth.py rotate`
  moves the active cache to the next eligible local profile. Existing runs
  may need restart/resume. `fallback` accepts only typed consumer errors under
  an explicit host-local policy; it never replays a request. Login requires
  the owner's browser; usage and refresh also touch provider endpoints.

LAWS THIS TOOL LIVES UNDER:
  - Harness Isolation Law (SKILL.md §5): private harness stores are private.
    ygg-auth is the ONE sanctioned writer, whole-file atomic swap only —
    never edit a harness auth file piecemeal.
  - Memory-sync law: credentials never travel between machines. The store is
    per-host, never in ~/.yggterm/memory, never posted, never logged.
  - Redaction: no verb prints a token value. Only email, plan, account id,
    expiry. Errors never echo file contents.

VERBS:
  policy status [--harness H] [--json] validated host-local policy
  fallback --error-code CODE --event-id ID --expected-active-hash HASH
                                   one policy-authorized local activation
  status  [--harness H|all] [--json] live binding + stored profile inventory
  list    [--harness H] [--json]   stored profiles only
  capture [--harness H] [--name S] snapshot the live record into the store
  switch  <slug> [--harness H] [--json]  capture-on-leave, then atomic swap
  rotate  [--harness H] [--fast] [--cooldown-minutes N] [--json]
                                   rotate off the current profile (rate-limit
                                   verb); ranks candidates by MEASURED headroom
                                   from the usage endpoint, clock heuristic when
                                   --fast or the API is down; the vacated account
                                   goes on cooldown (default 30 min)
  login   [--harness H] [--name S] [--no-notify]
                                   device-code OAuth (codex; owner completes it);
                                   the code also lands on a pinned infra/auth
                                   card that auto-closes when the poll ends
  login   --harness codex --start [--name S] [--no-notify] [--json]
                                   the same device flow without blocking: returns the
                                   code, the verification URL, an expiry and a login_id
  login   --harness codex --status LOGIN_ID [--json]
                                   one poll of a started login: pending | ok | expired
                                   | error (ok completes it like the blocking login)
  login   --harness claude [--code CODE [--activate] [--no-propagate]]
                                   two-step PKCE: the first call prints an
                                   authorize URL (open it signed in as the target
                                   account), the second takes the code the page
                                   shows, stores the profile here as the account's
                                   new WRITER and pushes it to every other host at
                                   once; the live account is not touched unless
                                   --activate
  accounts [--only H,H] [--fleet] [--measure] [--json]
                                   THE ACCOUNT API: every account this host (--fleet:
                                   every host, merged) holds, one versioned JSON
                                   document, never a token
  gateway [--scope read|control]   forced-command door for another machine's key: runs ONE allowlisted
                                   ygg-auth sentence from $SSH_ORIGINAL_COMMAND, nothing else
  forget  <slug> [--harness H] [--local]
                                   remove an account fleet-wide (files moved aside)
  sync    [--harness H] [--slug S] [--now] [--discover-only]
                                   keep every account fresh on this host: the
                                   writer refreshes, readers pull an access-only
                                   copy, and (claude) accounts held elsewhere are
                                   installed here. --now compares with the fleet
                                   immediately instead of when a token runs down
  autoswitch --harness claude [--dry-run] [--force] [--publish]
                                   the rate-limit reflex: when the live account's
                                   5h/7d window is at/over 98% and another stored
                                   account has headroom, switch to it (hold 10 min,
                                   vacated account cools until its window resets)
  publish --harness claude [--dry-run]
                                   POST this host's measured per-account usage to
                                   the dashboard feed (destination from env or the
                                   per-host llmproxy.json, never from code)
  import  <file> [--harness H] [--name S]
                                   convert a foreign auth record (the litellm
                                   prototype's flat {access_token, refresh_token,
                                   id_token, expires_at, account_id}) into this
                                   harness's shape and store it — seeds profiles
                                   without a browser login
  fetch   <host> <slug> [--harness H] [--activate]
  give    <host> <slug> [--harness H] [--dest P]
                                   export a stored profile VERBATIM to a consumer
                                   host (llmproxy et al pick it up in-container)
                                   copy a profile from another fleet host's store
                                   over ssh (owner-authorized use; the record is
                                   pulled, never pushed) and optionally activate it.
                                   Destinations self-learn: a working user@host is
                                   remembered under its bare alias
  usage   [--harness H] [--slug S] [--json]
                                   measured rate-limit state per profile from
                                   chatgpt.com/backend-api/codex/usage — per-plan
                                   windows (5h/7d on plus, longer on free) with
                                   used_percent and resets; read-only, never refreshes
  refresh [<slug>] [--harness H] [--force]
                                   renew tokens via the OAuth refresh grant and
                                   persist atomically (default: the live profile).
                                   ⛔ single-writer, now ENFORCED from provenance:
                                   refreshing a lineage owned by another host
                                   refuses without --force
  exec    [--harness H] [--preflight-only] [--measure] [--json]
          [--typed-failure CODE --event-id ID --observed-active-hash HASH]
          -- <native argv...>
                                   prove the bound grant, then replace this
                                   process with the native argv (signals, args
                                   and the exit code are the native CLI's own;
                                   no restart, no replay). --preflight-only is
                                   a bounded read that prints the activation
                                   receipt and spawns nothing. An expired but
                                   refreshable grant takes ONE canonical
                                   refresh; a typed adapter-observed failure
                                   takes ONE policy-authorized fallback.
  fleet   [--hosts a,b,c] [--save]
                                   accounts × hosts matrix over ssh — who is live
                                   on what, per host (dream ACK-68ce18afa6)
  doctor  [--harness H] [--json]   flag stale replicas against each lineage's
                                   recorded writer; re-fetch where it says STALE
  provenance [--harness H] [--json]
                                   the raw lineage sidecar (writer, stamps)
  adopt   [--harness H] [--name S] [--json]
                                   adopt the account the litellm proxy currently
                                   holds — its live auth.json is the only fresh
                                   copy of its lineages (dream ACK-447fefa6b4)
  litellm-switch <slug> [--harness H]
                                   push a stored profile INTO litellm, restart the
                                   stack, verify health; litellm owns the lineage
                                   afterward — re-adopt to re-sync the fleet
  harnesses                        the registry: what each harness supports

Applies to NEW harness invocations: a running codex/claude session keeps the
tokens it loaded at start and refreshes within its account.

CODEX_HOME / CLAUDE_CONFIG_DIR are honored, so `codex-litellm`
(~/.codex-litellm) can carry its own rotation set: CODEX_HOME=~/.codex-litellm
ygg-auth.py rotate.

Exit codes: 0 ok · 2 nothing to rotate to · 3 live auth file missing ·
4 login not supported for the harness · 5 auth/network protocol failure ·
6 bad usage (unknown harness/slug).
"""
import argparse
import base64
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import math
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

def _default_store_root():
    """~/.ygg/auth is the store. The legacy ~/.yggterm/auth is used only on a host that has
    not been migrated yet (no ~/.ygg at all)."""
    new, old = os.path.expanduser("~/.ygg/auth"), os.path.expanduser("~/.yggterm/auth")
    return old if (os.path.isdir(old) and not os.path.isdir(os.path.dirname(new))) else new


STORE_ROOT = os.environ.get("YGG_AUTH_HOME") or _default_store_root()
LOCK_FILE = os.path.join(STORE_ROOT, ".lock")
DEFAULT_COOLDOWN_MINUTES = 30
def _self_name():
    """This host's name in the fleet roster. The kernel hostname can differ from the
    roster alias (one host reports a vendor name), and provenance writer stamps must
    use the alias or every peer comparison silently misses this host. An explicit
    `.host-alias` file wins; the kernel name is the fallback."""
    try:
        with open(os.path.join(STORE_ROOT, ".host-alias")) as f:
            alias = f.read().strip()
            if alias:
                return alias
    except OSError:
        pass
    return socket.gethostname()


HOSTNAME = _self_name()
FLEET_HOSTS_FILE = os.path.join(STORE_ROOT, ".fleet-hosts")
SSH_DESTS_FILE = os.path.join(STORE_ROOT, ".ssh-dests.json")
PROVENANCE_FILE = os.path.join(STORE_ROOT, ".provenance")
# llmproxy era (2026-09-30): the `litellm` lxc guest is decommissioned; the
# LITELLM_* names survive as the deprecated alias for the llmproxy guest.
LLMPROXY_SSH_HOST = "llmproxy"   # direct ssh target (wired where the owner uses it)
LITELLM_VIA_HOST = "hostd"       # fallback jump: lxc-attach into the llmproxy guest
LITELLM_CONTAINER = "llmproxy"
LITELLM_TOKEN_DIR = "/root/chatgpt_tokens"
LLMPROXY_SERVICE = "llmproxy.service"
ASSIGNMENTS_FILE = os.path.join(STORE_ROOT, ".assignments.json")

CHATGPT_AUTH_BASE = "https://auth.openai.com"
CHATGPT_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_USER_AGENT = "codex_cli_rs/0.0.0"
# Measured live 2026-09-20 (dev, real token): bearer + ChatGPT-Account-Id →
# {email, plan_type, rate_limit:{allowed, limit_reached, primary_window{used_percent,
# limit_window_seconds, reset_after_seconds, reset_at}, secondary_window{...}}}.
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/codex/usage"
DEVICE_CODE_TIMEOUT_SECONDS = 900
POLL_INTERVAL_SECONDS = 5


def harness_auth_file(harness):
    """The harness's live auth file, honoring the CLIs' own relocation env vars."""
    home = os.environ.get("CODEX_HOME") if harness == "codex" else None
    if harness == "codex":
        return os.path.join(home or os.path.expanduser("~/.codex"), "auth.json")
    if harness == "claude":
        home = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
        return os.path.join(home, ".credentials.json")
    if harness == "zcode":
        # 2.0.0 (owner 2026-10-25): the portable zcode auth is the PLAINTEXT
        # provider_config.json — the enc:v1 credentials.json values are
        # safeStorage-bound to the host keyring and cannot decrypt elsewhere
        # (the retired zcode-tui startup sync shipped exactly this file).
        override = os.environ.get("ZCODE_AUTH_FILE")
        return override or os.path.join(os.path.expanduser("~"), ".zcode", "v2", "provider_config.json")
    if harness == "autoclaw":
        override = os.environ.get("AUTOCLAW_PLAN_FILE")
        return override or os.path.join(os.path.expanduser("~"), ".config", "zcode-tui", "autoclaw-plan.json")
    raise KeyError(harness)


HARNESSES = {
    "codex": {
        "auth_file": harness_auth_file,
        "login": "device-code (auth.openai.com; the owner completes the browser step)",
        "live_note": "switch/rotate/login tear down the codex app-server daemon — it caches auth "
                     "at startup and every TUI delegates auth to it; a TUI that read auth itself "
                     "keeps its loaded tokens until restarted",
    },
    "claude": {
        "auth_file": harness_auth_file,
        "login": "two-step OAuth (PKCE): `login` prints a URL, the owner approves in a browser, "
                 "`login --code <code>` stores the account WITHOUT touching the live one",
        "live_note": "one WRITER host per account holds the refresh grant and refreshes it; every other host holds a "
                     "READER copy (access token only) pulled by `sync`; a re-login anywhere is pushed to all hosts; "
                     "identity from the CLI account block / profile endpoint; quota from oauth/usage; `autoswitch` is "
                     "the rate-limit reflex; switching also repoints ~/.claude.json oauthAccount",
    },
    # Plan harnesses (zcode-tui 2.0.0): the official apps are the SSOTs and
    # login is a per-host, owner-performed step inside them; ygg-auth
    # replicates the resulting portable auth records with lineage.
    "zcode": {
        "auth_file": harness_auth_file,
        "login": None,
        "live_note": "plaintext provider_config.json (the zai-api key that authenticates turns); "
                     "credentials.json is host-keyring-bound and is NOT replicated — per-host "
                     "desktop sign-in mints it; the coding-plan api key is picked up by consumers (llmproxy's internal seeder)",
    },
    "agy": {
        "auth_file": lambda harness: os.environ.get("AGY_OAUTH_TOKEN") or os.path.expanduser("~/.gemini/antigravity-cli/antigravity-oauth-token"),
        "login": None,
        "live_note": "OBSERVED: the antigravity CLI owns and refreshes its own OAuth token file; ygg auth reports "
                     "the identity and the quota buckets (replayed from the CLI's own quota RPC). No switching yet.",
    },
    "autoclaw": {
        "auth_file": harness_auth_file,
        "login": None,
        "live_note": "the mined AutoClaw plan (identity+credential, host-agnostic — the "
                     "agent-refresh pair answers from any machine); mined by "
                     "`zcode-tui autoclaw setup` where the official app is signed in",
    },
}


class AuthError(Exception):
    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


# Provider identity for receipts — public names only, never account data.
PROVIDERS = {"codex": "openai", "claude": "anthropic", "zcode": "zai", "autoclaw": "zai", "agy": "google"}


def provider_of(harness):
    return PROVIDERS.get(harness, "unknown")


def require_harness(harness):
    if harness not in HARNESSES:
        raise AuthError(6, f"unknown harness {harness!r}; known: {', '.join(sorted(HARNESSES))}")
    return harness


def store_dir(harness):
    return os.path.join(STORE_ROOT, harness)


def decode_jwt_claims(token):
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        return json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
    except Exception:
        return {}


def identity_of(record, harness="codex"):
    """Claims only — this dict is what every verb is allowed to print."""
    if harness in ("zcode", "autoclaw"):
        return _plan_identity(record, harness)
    if harness == "claude":
        return claude_identity(record)
    tokens = record.get("tokens") if isinstance(record.get("tokens"), dict) else record
    id_token = tokens.get("id_token") or ""
    access_token = tokens.get("access_token") or ""
    id_claims = decode_jwt_claims(id_token) if id_token else {}
    access_claims = decode_jwt_claims(access_token) if access_token else {}
    auth_claim = (id_claims.get("https://api.openai.com/auth")
                  or access_claims.get("https://api.openai.com/auth") or {})
    profile_claim = access_claims.get("https://api.openai.com/profile") or {}
    email = id_claims.get("email") or profile_claim.get("email")
    account_id = tokens.get("account_id") or auth_claim.get("chatgpt_account_id")
    expires_at = record.get("expires_at") or access_claims.get("exp") or 0
    try:
        expired = bool(expires_at) and time.time() > float(expires_at)
    except (TypeError, ValueError):
        expired = False
    plan = auth_claim.get("chatgpt_plan_type")
    if not plan and not access_token and record.get("OPENAI_API_KEY"):
        plan = "api-key"
    return {
        "slug": slug_for(email) if email else None,
        "email": email or "unknown",
        "plan": plan or "unknown",
        "account_id": account_id or "none",
        "expires_at": expires_at,
        "expired": expired,
    }


def _zcode_account_uuid(record):
    """The zai account UUID, when the host also carries the (host-bound)
    credentials.json — its account-provider key names carry it. Identity
    hint only; the replicated record itself is provider_config.json."""
    cred = os.path.join(os.path.dirname(HARNESSES["zcode"]["auth_file"]("zcode")), "credentials.json")
    try:
        doc = json.loads(open(cred, encoding="utf-8").read())
    except (OSError, ValueError):
        return None
    for k in doc:
        if k.startswith("account-provider:coding-plan:"):
            parts = k.split(":")
            if len(parts) >= 6:
                return parts[5]
    return None


def _plan_identity(record, harness):
    """Identity for the plan-harness records — claims/fingerprints only."""
    if harness == "zcode":
        # provider_config.json: the zai-api key is the identity-bearing part;
        # never print it. Account UUID when the sibling credentials exist.
        key = None
        try:
            for rule in (record.get("config", {}).get("providerConfigRules", {}).get("providerRules") or []):
                access = rule.get("config", {}).get("access") or {}
                if access.get("type") == "api-key" and access.get("apiKey"):
                    key = access["apiKey"]
                    break
        except AttributeError:
            key = None
        uuid = _zcode_account_uuid(record)
        return {
            "slug": f"zai-{uuid[:8]}" if uuid else None,
            "email": "unknown",
            "plan": "zai-coding-plan",
            "account_id": uuid or "none",
            "key_fingerprint": hashlib.sha256(key.encode()).hexdigest()[:12] if key else None,
            "expires_at": None,
            "expired": False,
        }
    # autoclaw: the mined plan; the agentaccess JWT carries user_id + jti
    # (the account email) + exp — measured live 2026-10-25.
    auth = record.get("auth") or {}
    claims = decode_jwt_claims(auth.get("accessToken") or "")
    email = claims.get("jti") if "@" in str(claims.get("jti") or "") else None
    exp = claims.get("exp") or 0
    try:
        expired = bool(exp) and time.time() > float(exp)
    except (TypeError, ValueError):
        expired = False
    return {
        "slug": slug_for(email) if email else (f"autoclaw-{claims.get('user_id')}" if claims.get("user_id") else None),
        "email": email or "unknown",
        "plan": "autoclaw-credits",
        "account_id": str(claims.get("user_id") or "none"),
        "expires_at": exp or None,
        "expired": expired,
    }


def slug_for(email):
    return re.sub(r"[^a-zA-Z0-9_\-.]", "_", email).lower()


# Cooldown state is OPERATIONAL, not identity — the one thing that cannot be
# derived from the stored record (consult 2026-09-20: blind round-robin cycles
# straight back into a quota-locked account). Sidecar file, never credentials.
def cooldown_path(harness):
    return os.path.join(store_dir(harness), ".cooldown.json")


def load_cooldowns(harness):
    """Missing sidecar = no cooldowns. A PRESENT but corrupt sidecar fails
    closed (fresh-P4-cooldown): reading corruption as an empty table would
    silently erase a live exclusion and re-activate a cooling account."""
    path = cooldown_path(harness)
    if not os.path.exists(path):
        return {}
    try:
        doc = read_json(path)
    except (OSError, ValueError) as exc:
        raise AuthError(5, f"cooldown metadata at {path} is unreadable; refusing "
                           "to treat corruption as 'no cooldown'",
                        {"reason": "invalid_metadata"}) from exc
    if not isinstance(doc, dict) or any(
            not isinstance(slug, str) or not slug
            or isinstance(until, bool) or not isinstance(until, (int, float))
            or not math.isfinite(until)
            for slug, until in doc.items()):
        raise AuthError(5, f"cooldown metadata at {path} is malformed; refusing "
                           "to treat corruption as 'no cooldown'",
                        {"reason": "invalid_metadata"})
    return doc


def save_cooldowns(harness, data):
    atomic_write_json(cooldown_path(harness), data)


def mark_cooldown(harness, slug, minutes):
    if minutes <= 0:
        return None
    until = time.time() + minutes * 60
    data = load_cooldowns(harness)
    until = max(until, data.get(slug, 0))
    data[slug] = until
    save_cooldowns(harness, data)
    return until


def cooling_until(harness, slug):
    until = load_cooldowns(harness).get(slug)
    return float(until) if until and float(until) > time.time() else None


# Provenance — dream ACK-68ce18afa6. The auth record itself stays VERBATIM
# (restore = byte-faithful swap), so lineage facts live in a sidecar:
#   slug -> {writer, writer_updated_at, source, fetched_from, updated_at}
# writer = the host that owns the lineage (the only one that may refresh it);
# writer_updated_at = the writer's own mutation stamp, copied at fetch time,
# which is what `doctor` compares to flag stale replicas.
def provenance_path(harness):
    return os.path.join(store_dir(harness), ".provenance.json")


def load_provenance(harness):
    """Missing sidecar = no lineage. A PRESENT but corrupt sidecar fails
    closed with a schema-validated read (fresh-P4-lineage): reading corruption
    as an empty table would turn a held foreign-writer grant refreshable."""
    path = provenance_path(harness)
    if not os.path.exists(path):
        return {}
    try:
        doc = read_json(path)
    except (OSError, ValueError) as exc:
        raise AuthError(5, f"lineage metadata at {path} is unreadable; refusing "
                           "to treat corruption as 'no writer'",
                        {"reason": "invalid_metadata"}) from exc
    if not isinstance(doc, dict) or any(
            not isinstance(slug, str) or not slug or not isinstance(entry, dict)
            for slug, entry in doc.items()):
        raise AuthError(5, f"lineage metadata at {path} is malformed; refusing "
                           "to treat corruption as 'no writer'",
                        {"reason": "invalid_metadata"})
    for entry in doc.values():
        writer = entry.get("writer")
        if (not isinstance(writer, str) or not writer.strip()
                or writer != writer.strip() or writer.lower() == "unknown"
                or any(ord(c) < 32 for c in writer)):
            raise AuthError(5, "lineage metadata has invalid writer evidence",
                            {"reason": "invalid_metadata"})
    return doc


def save_provenance(harness, prov):
    atomic_write_json(provenance_path(harness), prov)


def record_hash(record):
    return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()[:16]


def stamp_provenance(harness, slug, record=None, **kw):
    prov = load_provenance(harness)
    entry = prov.get(slug) or {}
    entry.update(kw)
    entry.setdefault("writer", HOSTNAME)
    if record is not None:
        entry["content_hash"] = record_hash(record)
    entry["updated_at"] = time.time()
    prov[slug] = entry
    save_provenance(harness, prov)
    return entry


def get_writer(harness, slug):
    return (load_provenance(harness).get(slug) or {}).get("writer")


# Self-learning ssh destinations — dream ACK-62a8b4abe4. Hosts disagree about
# who an alias is (one host: root, another: pi); remember per host which
# destination actually reached a store, and try memories before the raw alias.
def load_ssh_dests():
    try:
        return read_json(SSH_DESTS_FILE)
    except (OSError, ValueError):
        return {}


def remember_ssh_dest(dest):
    if "@" not in dest:
        return
    bare = dest.split("@", 1)[1]
    mem = load_ssh_dests()
    variants = mem.get(bare, [])
    if dest not in variants:
        mem[bare] = [dest] + variants
        atomic_write_json(SSH_DESTS_FILE, mem)


def ssh_dest_candidates(dest):
    if "@" in dest:
        return [dest]
    # A learned destination is the only one tried. The bare alias can resolve to a
    # different login (one host's alias reaches root), i.e. a different store.
    mem = load_ssh_dests().get(dest, [])
    return mem or [dest]


def load_fleet_hosts():
    try:
        with open(FLEET_HOSTS_FILE) as f:
            return [h.strip() for h in f.read().split(",") if h.strip()]
    except OSError:
        return []


def save_fleet_hosts(hosts):
    os.makedirs(STORE_ROOT, exist_ok=True)
    with open(FLEET_HOSTS_FILE, "w") as f:
        f.write(",".join(hosts))


def ssh_script(host_dest, argv, script_bytes, timeout=40):
    """Run this script on a remote host via stdin (no remote install needed)."""
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host_dest,
           "python3", "-", *argv]
    try:
        return subprocess.run(cmd, input=script_bytes, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None


def read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def atomic_write_json(path, record, mode=0o600):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-auth-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(record, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.chmod(directory, 0o700)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


class fleet_lock:
    """Exclusive fleet-wide lock over every mutating verb; readers need none."""

    def __init__(self):
        self.fd = None

    def __enter__(self):
        os.makedirs(STORE_ROOT, exist_ok=True)
        self.fd = os.open(LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)
        return False


def live_record(harness, required=False):
    path = HARNESSES[harness]["auth_file"](harness)
    if not os.path.exists(path):
        if required:
            raise AuthError(3, f"no live auth file at {path} — run `login` first")
        return None
    try:
        return read_json(path)
    except (OSError, ValueError) as exc:
        raise AuthError(3, f"live auth file at {path} is unreadable ({type(exc).__name__}); refusing to touch it")


def capture(harness, name=None, lock_held=False):
    """Snapshot the live record verbatim into the store. Returns (slug, path)."""
    if not lock_held:
        with fleet_lock():
            return capture(harness, name=name, lock_held=True)
    record = live_record(harness, required=True)
    ident = identity_of(record, harness)
    if not ident["slug"] and not name:
        raise AuthError(3, "live record carries no usable identity; pass --name to store it anyway")
    slug = slug_for(name or ident["slug"])
    path = os.path.join(store_dir(harness), f"{slug}.json")
    return _capture_locked(harness, record, slug, path, ident)


def _native_epoch(record):
    """Native refresh timestamp orders records; expiry/mtime do not prove lineage."""
    if "claudeAiOauth" in record:
        # A claude credential has no refresh stamp, but its access token always lives
        # CLAUDE_ACCESS_LIFETIME_S, so the issue time is recoverable from the expiry.
        exp = _num(_claude_oauth(record).get("expiresAt"))
        return exp / 1000 - CLAUDE_ACCESS_LIFETIME_S if exp is not None else None
    value = record.get("last_refresh")
    if type(value) is not str:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _same_codex_identity(left, right):
    a, b = identity_of(left), identity_of(right)
    return bool(a["slug"] and a["slug"] == b["slug"] and
                a["account_id"] != "none" and a["account_id"] == b["account_id"])


def reconcile_native_codex():
    """Capture a native login/refresh under the vault fence, without activation.

    A newer native refresh may establish a local writer. Ambiguous/downgrade
    evidence holds; callers cannot use a later filesystem mtime as authority.
    """
    with fleet_lock():
        for _ in range(3):
            path = HARNESSES['codex']['auth_file']('codex')
            before = _live_fingerprint(path)
            native = live_record('codex', required=True)
            ident = identity_of(native)
            if not ident['slug'] or ident['account_id'] == 'none' or not usable_record(native, 'codex'):
                raise AuthError(5, 'native identity is not eligible for reconciliation')
            target = os.path.join(store_dir('codex'), ident['slug'] + '.json')
            if os.path.exists(target):
                stored = read_json(target)
                if record_hash(native) == record_hash(stored):
                    return {'reconciled': ident['slug'], 'changed': False, 'native_unchanged': True}
                if not _same_codex_identity(native, stored):
                    raise AuthError(5, 'native and stored account identity differ; retaining both')
                a, b = _native_epoch(native), _native_epoch(stored)
                if a is None or b is None or a <= b:
                    raise AuthError(5, 'native freshness is ambiguous or older; refusing vault downgrade',
                                    {'reason': 'native_freshness_unresolved'})
            if _live_fingerprint(path) != before:
                continue
            _capture_locked('codex', native, ident['slug'], target, ident)
            return {'reconciled': ident['slug'], 'changed': True, 'native_unchanged': True}
        raise AuthError(5, 'native login kept changing; reconciliation held')


def cmd_reconcile(args):
    if require_harness(args.harness) != 'codex':
        raise AuthError(6, 'native reconciliation currently supports codex only')
    result = reconcile_native_codex()
    if getattr(args, 'fleet', False):
        # Each enrolled peer PULLS this writer's stored portable profile.
        # No native activation, no keyrings, no remote refresh, no broad sync.
        script = open(os.path.abspath(__file__), 'rb').read()
        peers = {}
        hosts = load_fleet_hosts()
        if not hosts:
            raise AuthError(5, 'fleet pull requested without enrolled hosts; local reconciliation retained')
        expected = record_hash(read_json(os.path.join(store_dir('codex'), result['reconciled']+'.json')))
        for host in hosts:
            if host == HOSTNAME:
                continue
            proc = None
            for destination in ssh_dest_candidates(host):
                proc = ssh_script(destination, ['fetch', HOSTNAME, result['reconciled'], '--harness', 'codex', '--json'], script)
                if proc is not None and proc.returncode == 0:
                    remember_ssh_dest(destination)
                    break
            try:
                reply = json.loads(proc.stdout) if proc is not None and proc.returncode == 0 else {}
            except (ValueError, AttributeError):
                reply = {}
            verified = (isinstance(reply,dict) and reply.get('slug') == result['reconciled']
                        and reply.get('activated') is False and reply.get('stored_record_hash') == expected)
            peers[host] = {'stored': verified,
                           'active_account_changed': False}
        result['peers'] = peers
        if any(not v['stored'] for v in peers.values()):
            raise AuthError(5, 'native login reconciled locally; some fleet pulls held', result)
    return result


def _capture_locked(harness, record, slug, path, ident):
    atomic_write_json(path, record)
    stamp_provenance(harness, slug, record=record, writer=HOSTNAME, source="capture",
                     writer_updated_at=time.time())
    return {**ident, "slug": slug, "path": path}


def usable_record(record, harness):
    if not isinstance(record, dict):
        return False
    if harness == "codex":
        tokens = record.get("tokens") if isinstance(record.get("tokens"), dict) else record
        return bool(tokens.get("access_token") or record.get("OPENAI_API_KEY"))
    if harness == "claude":
        return isinstance(record.get("claudeAiOauth"), dict) and bool(record["claudeAiOauth"].get("accessToken"))
    if harness == "autoclaw":
        return isinstance(record.get("auth"), dict) and bool(record["auth"].get("accessToken"))
    try:
        rules = record["config"]["providerConfigRules"]["providerRules"]
        return any(rule["config"].get("access", {}).get("type") == "api-key"
                   and bool(rule["config"]["access"].get("apiKey")) for rule in rules)
    except (KeyError, TypeError, AttributeError):
        return False


def stored_profiles(harness):
    directory = store_dir(harness)
    if not os.path.isdir(directory):
        return []
    profiles = []
    for fname in sorted(os.listdir(directory)):
        if not (fname.startswith("auth_") or fname.endswith(".json")) or fname.startswith("."):
            continue
        if not fname.endswith(".json"):
            continue
        path = os.path.join(directory, fname)
        try:
            record = read_json(path)
        except (OSError, ValueError):
            profiles.append({"slug": fname[:-5], "path": path, "filename": fname,
                             "expired": False, "unreadable": True})
            continue
        if not isinstance(record, dict):
            profiles.append({"slug": fname[:-5], "path": path, "filename": fname,
                             "expired": False, "unreadable": True})
            continue
        try:
            ident = identity_of(record, harness)
        except (TypeError, ValueError, AttributeError):
            ident = {"expired": False}
        ident.update({"slug": fname[:-5], "path": path, "filename": fname,
                      "invalid_record": not usable_record(record, harness)})
        profiles.append(ident)
    return profiles


def _live_fingerprint(path):
    st = os.stat(path)
    return (st.st_mtime_ns, st.st_size)


def _proc_env(pid):
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            raw = fh.read().split(b"\0")
    except (OSError, ValueError):
        return None
    env = {}
    for chunk in raw:
        key, sep, value = chunk.partition(b"=")
        if sep:
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


def _pid_starttime(pid):
    """The /proc stat starttime field, or None when the pid is gone/reused —
    the identity pin that keeps a recycled pid from reading as a survivor."""
    try:
        with open(f"/proc/{pid}/stat", "r") as fh:
            return fh.read().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def _pid_gone(pid):
    try:
        with open(f"/proc/{pid}/stat", "r") as fh:
            return fh.read().rsplit(")", 1)[1].split()[0] == "Z"
    except (OSError, IndexError):
        return True


def codex_daemon_pids(home):
    """PIDs of the codex app-server family bound to `home`.

    codex runs a managed `codex app-server` daemon per CODEX_HOME and every
    TUI delegates auth to it; the daemon reads auth.json ONCE at startup, so
    a swapped file never reaches a running daemon (measured on dev,
    2026-10-28: switch reported success while the TUI kept the old account).

    Matching is structural, by the process's OWN environment — never by
    substring:
      • the home codex would resolve FOR IT must equal `home`: CODEX_HOME
        when set, else $HOME/.codex from that process's HOME (never this
        process's expanduser: a sandboxed switch has a different HOME, and
        equating the two once matched — and killed — an unrelated live
        daemon, caught by the teardown screens); a process with neither
        CODEX_HOME nor HOME is left alone;
      • argv[0] must BE a codex binary and argv[1] the daemon SUBCOMMAND:
        basename `codex` + argv[1] `app-server`, or a `codex-code-mode-host`
        binary — the ynpm node wrapper, other tools, and any resume PROMPT
        (even the single word "app-server" at a later position) never
        qualify, because a prompt can never sit in the subcommand slot.

    TUI processes (`codex resume …`) therefore never match, and zombies are
    skipped: a reaped-late daemon still exposes cmdline/environ but can
    serve no auth. Without /proc (non-Linux), warns and returns [] — the
    caller proceeds, telling the user to restart codex by hand.
    """
    try:
        entries = os.listdir("/proc")
    except OSError:
        print("⚠️  no /proc here — cannot check for running codex daemons; "
              "if codex is running, restart it to pick up the new auth", file=sys.stderr)
        return []
    target = os.path.realpath(home)
    pids = []
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == os.getpid():
            continue
        env = _proc_env(pid)
        if env is None:
            continue
        if _pid_gone(pid):
            continue
        env_home = env.get("CODEX_HOME")
        if not env_home:
            daemon_home_env = env.get("HOME")
            if not daemon_home_env:
                continue  # cannot resolve the daemon's own home — leave it alone
            env_home = os.path.join(daemon_home_env, ".codex")
        if os.path.realpath(env_home) != target:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                argv = [tok.decode("utf-8", "replace") for tok in fh.read().split(b"\0") if tok]
        except OSError:
            continue
        if not argv:
            continue
        exe = os.path.basename(argv[0])
        # subcommand shape: `codex app-server …` or a codex-code-mode-host
        # binary. argv[1] is the SUBCOMMAND slot — a resume PROMPT (even the
        # single word "app-server") can never sit there, so prompt text can
        # never summon the kill list onto the owner's live session.
        is_family = exe.startswith("codex-code-mode-host") or (
            exe == "codex" and len(argv) > 1 and argv[1] == "app-server")
        if not is_family:
            continue
        pids.append(pid)
    return sorted(pids)


def stop_codex_daemons(home, grace_seconds=3.0):
    """Pull the codex app-server family for `home` down: SIGTERM, wait for
    exit, SIGKILL stragglers, wait again. Returns only the pids CONFIRMED
    stopped (death checked against the pre-kill starttime, so a recycled
    pid never reads as a survivor); a pid that outlives SIGKILL is reported
    and omitted — never counted as stopped."""
    pids = codex_daemon_pids(home)
    if not pids:
        return []
    starts = {pid: _pid_starttime(pid) for pid in pids}

    def dead(pid):
        if _pid_gone(pid):
            return True  # zombie: the parent has not reaped it yet, but it can serve no auth
        now = _pid_starttime(pid)
        return now is None or now != starts.get(pid)

    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.time() + grace_seconds
    while time.time() < deadline and not all(dead(pid) for pid in pids):
        time.sleep(0.1)
    for pid in pids:
        if not dead(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    deadline = time.time() + 1.0
    while time.time() < deadline and not all(dead(pid) for pid in pids):
        time.sleep(0.1)
    stopped = [pid for pid in pids if dead(pid)]
    for pid in pids:
        if pid not in stopped:
            print(f"⚠️  codex app-server pid {pid} did not stop — proceeding; restart it manually",
                  file=sys.stderr)
    return stopped


def _create_native_if_absent(path, record):
    """Publish complete native bytes without overwriting a concurrent login."""
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix='.auth-create-', dir=directory)
    try:
        with os.fdopen(descriptor, 'w') as output:
            os.fchmod(output.fileno(), 0o600)
            json.dump(record, output, indent=2)
            output.flush();os.fsync(output.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            raise AuthError(5, 'native login appeared before publication; retained') from None
        folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:os.fsync(folder)
        finally:os.close(folder)
    finally:
        os.unlink(temporary)


def _exchange_native_paths(left, right):
    """Linux exchange preserves the exact displaced inode. No replace fallback."""
    import ctypes
    if not sys.platform.startswith('linux'):
        raise AuthError(5, 'native exchange unsupported on this platform; activation held')
    library = ctypes.CDLL(None, use_errno=True)
    exchange = getattr(library, 'renameat2', None)
    if exchange is None:
        raise AuthError(5, 'native exchange unavailable; activation held')
    exchange.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    exchange.restype = ctypes.c_int
    if exchange(-100, os.fsencode(left), -100, os.fsencode(right), 2) != 0:
        raise AuthError(5, 'native exchange failed; recovery slots retained', {'errno': ctypes.get_errno()})
    descriptor = os.open(os.path.dirname(right), os.O_RDONLY | os.O_DIRECTORY)
    try:os.fsync(descriptor)
    finally:os.close(descriptor)


def _publish_native_preserving_displaced(path, record, expected_record):
    """Retain every displaced grant; concurrent native login wins or holds.

    Atomic exchange is the publication linearization point. A concurrent
    native writer need not honor our flock. Recovery slots remain private
    evidence, including when storage or restoration cannot be reconciled.
    """
    descriptor, slot = tempfile.mkstemp(prefix='.auth-displaced-', dir=os.path.dirname(path))
    with os.fdopen(descriptor, 'w') as output:
        os.fchmod(output.fileno(), 0o600)
        json.dump(record, output, indent=2);output.flush();os.fsync(output.fileno())
    _exchange_native_paths(slot, path)
    displaced = read_json(slot)
    # Store the displaced record before any possible restoration exchange.
    def retain(value):
        atomic_write_json(os.path.join(store_dir('codex'), '.recovery', record_hash(value)+'.json'), value)
    retain(displaced)
    if record_hash(displaced) == record_hash(expected_record):
        return  # The exact expected record was replaced; slot remains pinned.
    ours = record_hash(record)
    for _ in range(3):
        current = read_json(path)
        if record_hash(current) != ours:
            # A later native writer already won. Preserve it in place.
            retain(current)
            raise AuthError(5, 'concurrent native login retained; activation held')
        _exchange_native_paths(slot, path)
        previous = read_json(slot)
        retain(previous)
        if record_hash(previous) == ours:
            raise AuthError(5, 'concurrent native login restored; activation held')
        # Another login committed between our read and restoration. It is
        # now in slot, and the record just restored is the one we own.
        ours = record_hash(displaced)
        displaced = previous
    raise AuthError(5, 'concurrent native publication unresolved; all displaced grants retained')


def switch(harness, slug, lock_held=False, expected_active_hash=None, expected_absent=False):
    """capture-on-leave, then byte-faithful atomic swap to the named profile.

    The live file is re-read if the harness rewrote it mid-swap: OAuth refresh
    rotates refresh tokens, so capturing a stale record would store (and later
    restore) a revoked token — consult 2026-09-20. The replace happens only
    when the file is fingerprint-unchanged from the read; three attempts, then
    fail loudly rather than swap silently stale.
    """
    if not lock_held:
        with fleet_lock():
            return switch(harness, slug, lock_held=True, expected_active_hash=expected_active_hash,
                          expected_absent=expected_absent)
    slug = slug_for(slug)  # accept the raw email; store/lookup use one normalization
    target = os.path.join(store_dir(harness), f"{slug}.json")
    if not os.path.exists(target):
        known = ", ".join(p["slug"] or "?" for p in stored_profiles(harness)) or "(none stored)"
        raise AuthError(6, f"no stored profile {slug!r} for {harness}; stored: {known}")
    live_path = HARNESSES[harness]["auth_file"](harness)
    target_record = read_json(target)
    current = live_record(harness)
    entry_hash = record_hash(current) if current is not None else None
    expected_absent = expected_absent or current is None
    if expected_absent and current is not None:
        raise AuthError(5, 'native login appeared after expected absence; retained')
    if expected_active_hash is not None and (current is None or record_hash(current) != expected_active_hash):
        raise AuthError(5, 'active auth changed during fallback; refusing replacement')
    # Re-select the target AFTER capture. Previously same-account activation
    # captured the fresh native login then overwrote it from the stale local
    # variable read above. A same-account no-op must never roll auth backward.
    if harness == 'codex' and current is not None and _same_codex_identity(current, target_record):
        if record_hash(current) != record_hash(target_record):
            a, b = _native_epoch(current), _native_epoch(target_record)
            if a is None or b is None or a <= b:
                raise AuthError(5, 'same-account freshness unresolved; retaining native login')
            _capture_locked(harness, current, slug, target, identity_of(current))
        return {'switched_to': slug, 'identity': identity_of(current),
                'captured_before_leaving': None, 'daemons_stopped': [],
                'activation': 'already_active_native_preserved', 'native_health': 'unknown'}
    # (identity calls below are harness-scoped)

    # The app-server daemon caches auth at startup and every TUI delegates
    # auth to it — swapping under a live daemon leaves every session on the
    # OLD account while status already reports the new one (dev 2026-10-28,
    # dream ACK-59bf86a578). Pull it down FIRST so nothing writes or serves
    # the old tokens across the swap; sweep again after, for a daemon a
    # client respawned mid-window (it may have read the previous file).
    daemon_home = os.path.dirname(live_path)
    daemons_stopped = []
    if harness == "codex":
        daemons_stopped = stop_codex_daemons(daemon_home)
        if daemons_stopped:
            print(f"⬇  stopped codex app-server daemon(s) {daemons_stopped} — they cache auth "
                  f"at startup and would keep serving the previous account", file=sys.stderr)

    captured = None
    outgoing_record_hash = None
    after_stop = live_record(harness)
    if (record_hash(after_stop) if after_stop is not None else None) != entry_hash:
        raise AuthError(5, 'native login changed during initial teardown; activation held')
    if os.path.exists(live_path):
        swapped = False
        for _ in range(3):
            before = _live_fingerprint(live_path)
            current = live_record(harness, required=True)
            if expected_absent:
                raise AuthError(5, 'native login appeared during activation; retained')
            outgoing_record_hash = record_hash(current)
            if expected_active_hash is not None and record_hash(current) != expected_active_hash:
                raise AuthError(5, "active auth changed during fallback; refusing replacement")
            current_ident = identity_of(current, harness)
            outgoing = active_slug(harness, current) or ("unbound-" + record_hash(current)[:12])
            if record_hash(current) != record_hash(target_record):
                captured = _capture_locked(harness, current, outgoing,
                                           os.path.join(store_dir(harness), outgoing + ".json"), current_ident)
            if _live_fingerprint(live_path) != before:
                continue  # the harness rewrote mid-read; its tokens would be lost — redo
            if harness == 'codex':
                _publish_native_preserving_displaced(live_path, target_record, current)
            else:
                atomic_write_json(live_path, target_record)
            swapped = True
            break
        if not swapped:
            raise AuthError(5, f"the live auth file kept changing during capture ({live_path}); not switching")
    else:
        _create_native_if_absent(live_path, target_record)

    swapped = identity_of(live_record(harness, required=True), harness)
    if swapped["slug"] and swapped["slug"] != slug:
        raise AuthError(5, f"post-switch verification failed: live file reports {swapped['slug']!r}")
    if harness == "codex":
        respawned = stop_codex_daemons(daemon_home)
        if respawned:
            print(f"⬇  stopped respawned codex app-server daemon(s) {respawned} — spawned during "
                  f"the swap window, may have read the previous auth", file=sys.stderr)
            daemons_stopped += respawned
        # a dying daemon can flush its OLD tokens after the swap — re-verify
        # the live file post-sweep and repair from the same in-store record.
        # Drift is judged by digest, the same standard the fallback verb
        # demands: an identity that cannot report a slug (minimal records)
        # must never read as drift.
        for _ in range(3):
            current = live_record(harness, required=True)
            swapped = identity_of(current, harness)
            if record_hash(current) == record_hash(target_record):
                break
            if _same_codex_identity(current, target_record):
                a, b = _native_epoch(current), _native_epoch(target_record)
                if a is not None and b is not None and a > b:
                    # Native re-login/refresh won after activation. Preserve it
                    # and update the vault; never replay a consumed older grant.
                    _capture_locked(harness, current, slug, target, swapped)
                    target_record = current
                    break
            if record_hash(current) != outgoing_record_hash:
                raise AuthError(5, 'unexpected native auth change during switch; retaining it for reconciliation')
            print("⚠️  the live auth file drifted during daemon teardown — re-writing "
                  f"{slug}", file=sys.stderr)
            _publish_native_preserving_displaced(live_path, target_record, current)
        else:
            raise AuthError(5, f"the live auth file kept drifting during daemon teardown ({live_path})")
    if record_hash(live_record(harness, required=True)) != record_hash(target_record):
        raise AuthError(5, "post-switch verification failed: active record differs from target")
    result = {"switched_to": slug, "identity": swapped, "captured_before_leaving": captured,
              "daemons_stopped": daemons_stopped}
    if harness == "claude":
        result["claude_json"] = claude_apply_account(slug)
    return result


SCHEMA_VERSION = 1
TYPED_FAILURES = ("auth_invalid", "token_expired", "rate_limited")


# Harnesses whose quota is a credit BALANCE read by an observer. The codex-shaped meter (rotation
# ranking, the exec receipt) measures windows through the codex usage endpoint and must never be
# pointed at them, even though they do measure quota.
CREDIT_HARNESSES = ("autoclaw",)


def capabilities(harness):
    require_harness(harness)
    observed = harness in OBSERVED_HARNESSES
    return {"capture": not observed, "switch": not observed, "rotate": not observed, "fallback": not observed,
            "oauth_refresh": harness in ("codex", "claude"),
            "quota_measurement": harness in ("codex", "claude", "zcode", "agy", "vercel", "jev", "autoclaw"),
            "login": harness in ("codex", "claude"), "native_exec": not observed,
            "native_health_verification": False,
            "host_keyring_migration": False}


def require_capable(harness, verb, capability):
    """Entry guard for every verb that touches a live file, activates, or exports a stored record: a harness
    whose capabilities say the operation does not apply (the observed ones hold no live file and no profile
    to hand over) is refused with a typed error BEFORE any file, process or network is touched."""
    caps = capabilities(harness)
    if not caps.get(capability):
        raise AuthError(6, f"{verb} unsupported for {harness}: it is observed only ({capability} does not apply)",
                        {"reason": "unsupported_operation", "capabilities": caps})
    return harness


def rotation_policy(harness):
    path = os.path.join(store_dir(harness), ".policy.json")
    if not os.path.exists(path):
        return {"version": 1, "mode": "assignment", "automatic_fallback": False,
                "source_authority": "legacy-default"}
    try:
        doc = read_json(path)
        keys = {"version", "mode", "host", "profiles", "source_authority", "automatic_fallback"}
        valid = (isinstance(doc, dict) and set(doc) == keys and type(doc["version"]) is int
                 and doc["version"] == 1 and doc["mode"] in ("assignment", "local-pool")
                 and doc["host"] == HOSTNAME and isinstance(doc["profiles"], list)
                 and bool(doc["profiles"]) and all(isinstance(x, str) and x and slug_for(x) == x for x in doc["profiles"])
                 and isinstance(doc["source_authority"], str) and bool(doc["source_authority"].strip())
                 and type(doc["automatic_fallback"]) is bool)
    except (OSError, ValueError, TypeError, KeyError):
        valid = False
    if not valid:
        raise AuthError(6, "invalid rotation policy; refusing selection", {"reason": "invalid_policy"})
    return doc


def cmd_policy(args):
    harness = require_harness(args.harness)
    return {"schema_version": SCHEMA_VERSION, "harness": harness, "policy": rotation_policy(harness)}


def health_path(harness):
    return os.path.join(store_dir(harness), ".health.json")


def read_metadata(path):
    if not os.path.exists(path):
        return {}
    try:
        doc = read_json(path)
        if not isinstance(doc, dict):
            raise ValueError()
        return doc
    except (OSError, ValueError):
        raise AuthError(5, "auth metadata unreadable; refusing operation", {"reason": "invalid_metadata"})


def profile_health(harness, slug, record):
    path = health_path(harness)
    data = read_metadata(path)
    entry = data.get(slug, {})
    if not isinstance(entry, dict) or (entry and entry.get("state") not in ("reauthorization_required", "failed")):
        raise AuthError(5, "invalid auth health metadata", {"reason": "invalid_metadata"})
    if entry.get("record_hash") != record_hash(record):
        return {"state": "unknown", "reason": None}
    return entry


def record_failure(harness, slug, reason):
    # Never retain server response bodies: they may echo credentials.
    if reason not in (*TYPED_FAILURES, "refresh_invalid"):
        raise AuthError(6, "unsupported failure reason")
    path = health_path(harness)
    data = read_metadata(path)
    record = read_json(os.path.join(store_dir(harness), slug + ".json"))
    prior = data.get(slug, {})
    event = {"reason": reason, "at": time.time(), "record_hash": record_hash(record)}
    data[slug] = {**event, "state": "reauthorization_required" if reason in ("auth_invalid", "refresh_invalid") else "failed",
                  "history": prior.get("history", []) + [event]}
    atomic_write_json(path, data)


def active_slug(harness, record=None):
    record = live_record(harness) if record is None else record
    if record is None:
        return None
    digest = record_hash(record)
    for p in stored_profiles(harness):
        if not p.get("unreadable") and record_hash(read_json(p["path"])) == digest:
            return p["slug"]
    return identity_of(record, harness)["slug"]


def rotate_score(p, measure=True, harness="codex"):
    """Ascending key: measured available, unknown, measured exhausted.

    Negative headroom puts MORE remaining capacity first; only existing
    windows participate. Missing/invalid meters remain unknown.
    """
    if not measure:
        return (2, 0, p["slug"])
    try:
        if harness == "claude":
            snap = claude_measure(p["slug"], active_slug("claude"), allow_refresh=True)
        else:
            snap = usage_snapshot(read_json(p["path"]))
    except (OSError, ValueError):
        snap = {"ok": False}
    if snap.get("http_status") in (401, 403):
        return (4, 0, p["slug"])
    if snap.get("ok"):
        windows = [w for w in (snap.get("primary"), snap.get("secondary")) if w is not None]
        used = [w.get("used_percent") if isinstance(w, dict) else None for w in windows]
        valid = bool(used) and all(type(x) in (int, float) and math.isfinite(x) and 0 <= x <= 100 for x in used)
        if snap.get("limit_reached") or snap.get("allowed") is False:
            return (3, 0, p["slug"])
        if valid:
            headroom = min(100 - x for x in used)
            return (0 if headroom > 0 else 3, -headroom, p["slug"])
    return (2, 0, p["slug"])


def selection_inventory(harness):
    policy = rotation_policy(harness)
    current = active_slug(harness)
    counts = dict(stored=0, current=0, policy_filtered=0, expired=0, cooling=0,
                  reauthorization_required=0, failed=0, unreadable=0, invalid_record=0, eligible=0)
    candidates, reasons = [], {}
    for p in stored_profiles(harness):
        counts["stored"] += 1
        slug = p["slug"]
        if slug == current:
            reason = "current"
        elif ((policy["mode"] == "local-pool" and slug not in policy["profiles"])
              or (policy["mode"] == "assignment" and assignment_of(slug) not in (None, HOSTNAME))):
            reason = "policy_filtered"
        elif p.get("unreadable"):
            reason = "unreadable"
        elif p.get("invalid_record"):
            reason = "invalid_record"
        else:
            health = profile_health(harness, slug, read_json(p["path"]))
            if health["state"] in ("reauthorization_required", "failed"):
                reason = health["state"]
            elif p["expired"]:
                reason = "expired"
            elif cooling_until(harness, slug):
                reason = "cooling"
            else:
                reason = "eligible"
                candidates.append(p)
        counts[reason] += 1
        reasons[slug] = reason
    return candidates, {"counts": counts, "reasons": reasons, "policy": policy}


def pick_rotate_target(harness, measure=True):
    candidates, report = selection_inventory(harness)
    if not candidates:
        raise AuthError(2, "no eligible local profile; inspect selection counts and reasons", report)
    measure = measure and capabilities(harness)["quota_measurement"] and harness not in CREDIT_HARNESSES
    ranked = [(rotate_score(p, measure, harness), p) for p in candidates]
    for score, p in ranked:
        if score[0] == 4:
            record_failure(harness, p["slug"], "auth_invalid")
            report["reasons"][p["slug"]] = "reauthorization_required"
            report["counts"]["reauthorization_required"] += 1
        elif score[0] == 3:
            report["reasons"][p["slug"]] = "quota_exhausted"
    usable = [(score, p) for score, p in ranked if score[0] not in (3, 4)]
    if not usable:
        report["counts"]["quota_exhausted"] = sum(score[0] == 3 for score, _ in ranked)
        report["counts"]["eligible"] = 0
        raise AuthError(2, "no eligible profile after quota/auth measurement", report)
    return min(usable, key=lambda item: item[0])[1], True


def require_token_harness(harness, verb, allow=("codex",)):
    if harness not in allow:
        raise AuthError(6, f"{verb} unsupported for {harness}; local capture/switch/rotate remain available",
                        {"reason": "unsupported_operation", "capabilities": capabilities(harness)})


def cmd_status(args):
    if args.harness == "all":
        return {"schema_version": SCHEMA_VERSION, "harnesses": {
            h: cmd_status(argparse.Namespace(harness=h)) for h in HARNESSES},
            "coverage": "registered adapters only"}
    harness = require_harness(args.harness)
    ident = identity_of(live_record(harness), harness) if os.path.exists(HARNESSES[harness]["auth_file"](harness)) else None
    profiles = stored_profiles(harness)
    prov = load_provenance(harness)
    binding = active_slug(harness)
    for p in profiles:
        p["live"] = p["slug"] == binding
        p["stored_freshness"] = "unreadable" if p.get("unreadable") else ("expired" if p["expired"] else ("clock_fresh" if p.get("expires_at") else "unknown"))
        p["auth_health"] = ({"state": "unknown", "reason": "unreadable"} if p.get("unreadable")
                            else profile_health(harness, p["slug"], read_json(p["path"])))
        p["quota"] = {"state": "unknown", "measured": False}
        cooling = cooling_until(harness, p["slug"]) if p["slug"] else None
        p["cooling_until"] = cooling
        p["cooldown_minutes_left"] = round((cooling - time.time()) / 60) if cooling else 0
        p["provenance"] = prov.get(p["slug"] or "")
    _, selection = selection_inventory(harness)
    out = {
        "schema_version": SCHEMA_VERSION,
        "active_binding": binding, "native_health": "unknown",
        "active_record_hash": record_hash(live_record(harness)) if ident else None,
        "capabilities": capabilities(harness), "selection": selection,
        "harness": harness,
        "host": HOSTNAME,
        "auth_file": HARNESSES[harness]["auth_file"](harness),
        "live": ident,
        "profiles": [{k: v for k, v in p.items() if k != "path"} for p in profiles],
    }
    if harness == 'codex' and ident:
        native = live_record(harness)
        match = next((p for p in profiles if p['slug'] == binding and not p.get('unreadable')), None)
        out['native_vault_sync'] = ('missing' if match is None else
            'in_sync' if record_hash(read_json(match['path'])) == record_hash(native) else 'drift_reconcile_required')
    return out


def cmd_list(args):
    out = cmd_status(args)
    return {"harness": out["harness"], "profiles": out["profiles"]}


def cmd_capture(args):
    harness = require_capable(require_harness(args.harness), "capture", "capture")
    with fleet_lock():
        got = capture(harness, name=args.name, lock_held=True)
    return {"captured": got["slug"], "path": got["path"], "email": got["email"], "plan": got["plan"]}


def cmd_switch(args):
    harness = require_capable(require_harness(args.harness), "switch", "switch")
    if not args.slug:
        raise AuthError(6, "switch needs a profile slug (see `list`)")
    slug = slug_for(args.slug)
    home = assignment_of(slug)
    if home and home != HOSTNAME and not getattr(args, "force", False) and not _store_is_reader(harness, slug):
        raise AuthError(
            6, f"{slug}'s deterministic home is {home!r} — this host is {HOSTNAME!r}. "
               f"Run the switch there, reassign with `assign {slug} {HOSTNAME}`, or override with --force (owner).")
    with fleet_lock():
        health = {'state': 'unknown', 'measured': False}
        original_native = live_record(harness)
        expected_native_hash = record_hash(original_native) if original_native is not None else None
        if harness == 'codex' and os.environ.get('YGG_AUTH_NO_PREFRESH') != '1' and _store_is_reader(harness, slug):
            # A reader copy is refreshed by PULLING from its writer, never by a grant here.
            cur = read_json(_store_path(harness, slug))
            exp = access_expiry(cur)
            if exp is None or exp - time.time() <= ACCESS_PULL_AHEAD_S:
                writer = get_writer(harness, slug) or "unknown"
                try:
                    bundle = pull_access(harness, slug, writer, _self_bytes())
                    apply_reader_bundle(harness, slug, bundle, writer, lock_held=True)
                except AuthError as exc:
                    recover_lineage(harness, slug, _self_bytes(), exc, lock_held=True)
        if harness == 'codex' and os.environ.get('YGG_AUTH_NO_PREFRESH') != '1':
            target_path = os.path.join(store_dir(harness), slug + '.json')
            target = read_json(target_path) if os.path.exists(target_path) else None
            if target is not None:
                native = live_record(harness)
                same_live = native is not None and _same_codex_identity(native, target)
                candidate = native if same_live else target
                probe = usage_snapshot(candidate)
                if probe.get('ok') is not True:
                    # Refresh only a dormant lineage owned here, never the
                    # outgoing account or a grant cached by the live runtime.
                    if same_live or get_writer(harness, slug) != HOSTNAME:
                        raise AuthError(5, 'target authentication not verified; native login retained',
                                        {'reason': 'target_auth_unverified', 'http_status': probe.get('http_status')})
                    if probe.get('http_status') not in (401, 403) and not identity_of(candidate)['expired']:
                        raise AuthError(5, 'target authentication probe unavailable; switch held')
                    before_refresh = live_record(harness)
                    if (record_hash(before_refresh) if before_refresh is not None else None) != expected_native_hash:
                        raise AuthError(5, 'native login changed during target probe; refresh held')
                    fresh = refresh_grant(candidate)
                    # A rotated grant must be retained even if validation later
                    # fails. Validate identity before native activation.
                    atomic_write_json(os.path.join(store_dir(harness), '.recovery', record_hash(fresh) + '.json'), fresh)
                    if not _same_codex_identity(candidate, fresh):
                        raise AuthError(5, 'refreshed target identity changed; activation held')
                    _capture_locked(harness, fresh, slug, target_path, identity_of(fresh))
                    probe = usage_snapshot(fresh)
                    if probe.get('ok') is not True:
                        raise AuthError(5, 'refreshed target retained but authentication unverified; switch held')
                health = {'state': 'usage_authenticated', 'measured': True,
                          'quota_allowed': probe.get('allowed'), 'limit_reached': probe.get('limit_reached')}
        if original_native is None and live_record(harness) is not None:
            raise AuthError(5, 'native login appeared during validation; activation held')
        result = switch(harness, args.slug, lock_held=True, expected_active_hash=expected_native_hash,
                        expected_absent=original_native is None)
        result['target_authentication'] = health
    return result


def cmd_rotate(args):

    harness = require_capable(require_harness(args.harness), "rotate", "rotate")
    with fleet_lock():
        target, _ = pick_rotate_target(harness, measure=not args.fast)
        vacated_slug = active_slug(harness)
        vacated = {"slug": vacated_slug} if vacated_slug else None
        result = switch(harness, target["slug"], lock_held=True)
        cooldown = None
        if (vacated and vacated["slug"] and vacated["slug"] != target["slug"]
                and args.cooldown_minutes > 0):
            cooldown = {"slug": vacated["slug"],
                        "until": mark_cooldown(harness, vacated["slug"], args.cooldown_minutes)}
    result.update(schema_version=SCHEMA_VERSION, outcome="activated", actual_effect="unknown",
                  native_health="unknown", session_action="resume_or_restart_required",
                  replay_authorized=False, vacated_to_cooldown=cooldown)
    return result


def cmd_fallback(args):
    """One typed consumer event, one local activation, no request replay."""
    harness = require_capable(require_harness(args.harness), "fallback", "fallback")
    if args.error_code not in TYPED_FAILURES or not args.event_id or len(args.event_id) > 128:
        raise AuthError(6, "fallback requires a typed error and bounded event id")
    with fleet_lock():
        policy = rotation_policy(harness)
        if not policy["automatic_fallback"]:
            raise AuthError(6, "automatic fallback disabled by policy", {"reason": "policy_disabled"})
        event_path = os.path.join(store_dir(harness), ".fallback-events.json")
        events = read_metadata(event_path)
        request = {"error_code": args.error_code, "expected_active_hash": args.expected_active_hash}
        if args.event_id in events:
            event = events[args.event_id]
            if not isinstance(event, dict) or "request" not in event:
                raise AuthError(5, "invalid fallback event metadata", {"reason": "invalid_metadata"})
            if event["request"] != request:
                raise AuthError(6, "event id reused with a different request")
            if "result" not in event:
                raise AuthError(5, "fallback event already attempted; inspect status before retry",
                                {"reason": "event_incomplete", "replay_authorized": False})
            return event["result"]
        record = live_record(harness, required=True)
        if record_hash(record) != args.expected_active_hash:
            raise AuthError(5, "active auth changed since consumer error; refusing fallback")
        slug = active_slug(harness, record)
        if not slug:
            raise AuthError(6, "active profile has no vault binding; capture with an explicit name first")
        # Persist intent BEFORE any auth mutation. Crash/retry cannot switch twice.
        events[args.event_id] = {"request": request, "at": time.time()}
        atomic_write_json(event_path, events)
        captured = capture(harness, name=slug, lock_held=True)
        if record_hash(read_json(captured["path"])) != args.expected_active_hash:
            raise AuthError(5, "active auth changed during fallback capture; refusing activation")
        if args.error_code == "rate_limited":
            mark_cooldown(harness, slug, DEFAULT_COOLDOWN_MINUTES)
        else:
            record_failure(harness, captured["slug"], args.error_code)
        target, _ = pick_rotate_target(harness, measure=False)
        result = switch(harness, target["slug"], lock_held=True, expected_active_hash=args.expected_active_hash)
        result.update(schema_version=SCHEMA_VERSION, outcome="activated", event_id=args.event_id,
                      actual_effect="unknown", native_health="unknown", replay_authorized=False,
                      session_action="resume_or_restart_required")
        events[args.event_id]["result"] = result
        atomic_write_json(event_path, events)
        return result


def bound_slug_by_digest(harness, record):
    """The vault slug whose stored record is byte-identical to `record`, or None.

    Unlike active_slug this never falls back to identity heuristics: a binding
    is PROVEN only by digest equality (the same standard the fallback verb
    demands before it will activate anything)."""
    digest = record_hash(record)
    for p in stored_profiles(harness):
        if p.get("unreadable"):
            continue
        try:
            if record_hash(read_json(p["path"])) == digest:
                return p["slug"]
        except (OSError, ValueError):
            continue
    return None


def _quota_evidence(snap):
    """True only when the snapshot carries at least one supported, well-formed
    quota reading: a usable window with a numeric used_percent, or an explicit
    boolean limit verdict. HTTP success alone is NOT quota evidence
    (fresh-P6): an empty payload stays unmeasured, never zero."""
    for w in (snap.get("primary"), snap.get("secondary")):
        if isinstance(w, dict):
            used = w.get("used_percent")
            if (type(used) in (int, float) and not isinstance(used, bool)
                    and math.isfinite(used) and 0 <= used <= 100):
                return True
    return any(type(flag) is bool for flag in (snap.get("limit_reached"), snap.get("allowed")))


def meter_snapshot(harness, record, measure=False):
    """Identity-safe quota meter for the exec receipt. Measuring is explicit
    (--measure): it is the preflight's ONLY optional network touch and exists
    only for adapters with quota_measurement. Everything else stays unknown —
    an unknown meter is never reported as free, and a response without valid
    quota evidence is never labeled measured (fresh-P6)."""
    if not measure:
        return {"measured": False, "state": "unknown"}
    if not capabilities(harness)["quota_measurement"] or harness in CREDIT_HARNESSES:
        return {"measured": False, "state": "unsupported"}
    snap = claude_usage_snapshot(record) if harness == "claude" else usage_snapshot(record)
    if not snap.get("ok"):
        return {"measured": False, "state": "unknown",
                "error_class": "http" if snap.get("http_status") else "unavailable"}
    if not _quota_evidence(snap):
        return {"measured": False, "state": "unknown",
                "error_class": "no_quota_evidence"}

    def win(w):
        if not isinstance(w, dict):
            return None
        return {"used_percent": w.get("used_percent"),
                "reset_in_minutes": w.get("reset_in_minutes")}

    return {"measured": True, "state": "measured", "plan_type": snap.get("plan_type"),
            "limit_reached": snap.get("limit_reached"), "allowed": snap.get("allowed"),
            "primary": win(snap.get("primary")), "secondary": win(snap.get("secondary"))}


def _exec_gate(harness, allow_refresh):
    """Prove the bound grant before any native spawn. Returns
    (gate, record, decided_hash, action).

    Fail-closed: unusable records, unprovable vault bindings, recorded auth
    failures and foreign lineages block the launch — expiry alone is NOT proof
    of a dead grant, but an expired grant must still be renewed before a
    process may use it: exactly ONE canonical refresh, single-writer lineage
    enforced, when allow_refresh. No other network happens here."""
    record = live_record(harness, required=True)
    if not usable_record(record, harness):
        raise AuthError(5, "live auth record is unusable; the grant cannot be proven",
                        {"reason": "grant_unproven"})
    slug = bound_slug_by_digest(harness, record)
    ident = identity_of(record, harness)
    gate = {"active_binding": slug, "record_hash": record_hash(record),
            "expired": bool(ident.get("expired")), "refreshable": False,
            "health_state": "unknown"}
    if slug is None:
        raise AuthError(5, "live record matches no vault profile — capture it first "
                           "(`capture`); an unproven grant cannot launch",
                        {"reason": "grant_unproven", **gate})
    health = profile_health(harness, slug, record)
    gate["health_state"] = health["state"]
    if health["state"] in ("reauthorization_required", "failed"):
        raise AuthError(5, f"profile {slug} carries a recorded auth failure "
                           f"({health.get('reason')}); reauthorization or a "
                           "policy-authorized fallback must come first",
                        {"reason": "auth_health_failed", **gate})
    if not gate["expired"]:
        return gate, record, gate["record_hash"], None
    tokens = record.get("tokens") if isinstance(record.get("tokens"), dict) else record
    refreshable = bool(tokens.get("refresh_token")) and capabilities(harness)["oauth_refresh"]
    gate["refreshable"] = refreshable
    writer = get_writer(harness, slug)
    if writer not in (None, "unknown", HOSTNAME):
        # Lineage law before any refresh path: a foreign writer's grant is
        # HELD here — never copied, never refreshed on this host.
        raise AuthError(5, f"{slug}'s lineage is owned by {writer}; refresh there — "
                           "this host holds the grant, it does not copy foreign secrets",
                        {"reason": "foreign_writer_held", **gate})
    if not allow_refresh:
        raise AuthError(5, "access grant is expired; preflight is a read-only receipt",
                        {"reason": "refresh_required" if refreshable else "reauthorization_required",
                         **gate})
    if not refreshable:
        raise AuthError(5, "access grant is expired and this adapter has no refresher",
                        {"reason": "reauthorization_required", **gate})
    # ONE bounded refresh through the canonical adapter. refresh_profile
    # records refresh_invalid on a typed rejection; there is no retry loop.
    fresh = refresh_profile(harness, slug, record)
    if not usable_record(fresh, harness):
        raise AuthError(5, "refresh returned an unusable grant; holding the launch",
                        {"reason": "grant_unproven", **gate})
    pre_refresh_hash = gate["record_hash"]
    # fresh-P3: the fleet lock cannot serialize a NATIVE writer. Re-read the
    # live file before persisting: if a native owner rewrote the grant while
    # we were refreshing, their newer grant is authoritative — never overwrite
    # it with our older minted response. The minted response is preserved as
    # lineage (its refresh token may still be live), never activated.
    current_native = live_record(harness, required=True)
    raced = record_hash(current_native) != pre_refresh_hash
    if raced:
        atomic_write_json(os.path.join(store_dir(harness), f".refresh-lineage-{slug}.json"),
                          {"schema_version": SCHEMA_VERSION, "reason": "refresh_race_preserved",
                           "slug": slug, "pre_refresh_hash": pre_refresh_hash,
                           "minted_response_hash": record_hash(fresh),
                           "native_record_hash": record_hash(current_native),
                           "minted": fresh})
        stamp_provenance(harness, slug, record=current_native,
                         source="exec-preflight-refresh-race-preserved",
                         writer_updated_at=time.time())
        record = current_native
    else:
        atomic_write_json(HARNESSES[harness]["auth_file"](harness), fresh)
        atomic_write_json(os.path.join(store_dir(harness), slug + ".json"), fresh)
        stamp_provenance(harness, slug, record=fresh, source="exec-preflight-refresh",
                         writer_updated_at=time.time())
        record = fresh
    gate.update(record_hash=record_hash(record), refreshed_once=True,
                health_state="unknown", refresh_persisted=not raced)
    if not usable_record(record, harness):
        raise AuthError(5, "native rebound grant is unusable; holding the launch",
                        {"reason": "grant_unproven", **gate})
    # fresh-P5: recompute expiry with the canonical identity rules on the
    # record that will actually be launched — a hardcoded expired=False would
    # admit a dead grant. A grant still expired after its one refresh is held.
    gate["expired"] = bool(identity_of(record, harness).get("expired"))
    if gate["expired"]:
        raise AuthError(5, "refreshed grant remains expired by the canonical identity "
                           "rules; holding the launch",
                        {"reason": "refresh_still_expired", **gate})
    if raced:
        rebound = bound_slug_by_digest(harness, record)
        if rebound is None:
            raise AuthError(5, "native grant rewritten during refresh matches no vault "
                               "profile; capture it before launch",
                            {"reason": "grant_unproven", **gate})
        gate["active_binding"] = rebound
        rebound_health = profile_health(harness, rebound, record)
        gate["health_state"] = rebound_health["state"]
        if rebound_health["state"] in ("reauthorization_required", "failed"):
            raise AuthError(5, "native rebound profile carries a recorded auth failure",
                            {"reason": "auth_health_failed", **gate})
    return gate, record, gate["record_hash"], "refresh_once"


def cmd_exec(args):
    """Prove the bound grant, then (unless --preflight-only) replace this
    process with the native argv: the child inherits the activated native
    cache, its own signals, args and exit code. No restart and no replay —
    a nonzero child exit is observed, never retried; a new launch needs a new
    parent decision (with a fresh typed event when policy authorizes one)."""
    harness = require_capable(require_harness(args.harness), "exec", "native_exec")
    native_argv = list(args.native_argv or [])
    if native_argv and native_argv[0] == "--":
        # argparse's REMAINDER keeps the `--`; a native argv never starts with it
        native_argv = native_argv[1:]
    if not args.preflight_only and not native_argv:
        raise AuthError(6, "exec needs native argv after `--` (or --preflight-only)")
    if bool(args.typed_failure) != bool(args.event_id) or \
            (args.typed_failure and not args.observed_active_hash):
        raise AuthError(6, "--typed-failure needs --event-id and --observed-active-hash together")
    if args.preflight_only and args.typed_failure:
        # fresh-P1: a typed fallback is a mutating activation — it switches the
        # binding, cools or fails the old profile, captures, and journals an
        # event. Preflight-only is a read-only receipt, so the mutating
        # combination is rejected BEFORE any effect can happen.
        raise AuthError(6, "--preflight-only is read-only and cannot execute a typed "
                           "fallback; run the fallback without it",
                        {"reason": "preflight_read_only"})
    # fresh-P2: policy and every required metadata file are validated BEFORE
    # any refresh, activation, metering or state write — an invalid policy
    # must have zero side effects.
    policy = rotation_policy(harness)
    fallback_result = None
    if args.typed_failure:
        # ONE policy-authorized fallback for the adapter's typed pre-turn
        # failure. The canonical verb enforces the policy gate, event dedup,
        # the observed-hash CAS and never replays the failed request.
        fallback_result = cmd_fallback(argparse.Namespace(
            harness=harness, error_code=args.typed_failure, event_id=args.event_id,
            expected_active_hash=args.observed_active_hash, json=False))
    with fleet_lock():
        # A metadata writer can finish while this caller waits for the lock.
        # Validate the policy for the serialized decision, before any effect.
        policy = rotation_policy(harness)
        gate, record, decided_hash, action = _exec_gate(harness,
                                                        allow_refresh=not args.preflight_only)
        meter = meter_snapshot(harness, record, measure=args.measure)
    # Bounded post-lock re-check: a concurrent native rewrite between the
    # decision and the spawn means the verified binding is gone — refuse
    # rather than launch against unverified auth. (An in-flight in-place
    # refresh by the harness itself remains the capture-on-leave norm.)
    current = live_record(harness, required=True)
    if record_hash(current) != decided_hash:
        raise AuthError(5, "native auth changed between verification and launch; refusing to spawn",
                        {"reason": "concurrent_change", "decided_hash": decided_hash,
                         "observed_hash": record_hash(current)})
    receipt = {
        "schema_version": SCHEMA_VERSION,
        "verb": "exec",
        "outcome": "ready",
        "harness": harness,
        "provider": provider_of(harness),
        "host": HOSTNAME,
        "active_binding": gate["active_binding"],
        "grant_binding": {"proven": True, "record_hash": gate["record_hash"],
                          "expired": gate["expired"], "refreshable": gate["refreshable"],
                          "health_state": gate["health_state"]},
        "activation": {"performed": action == "refresh_once",
                       "kind": action or "none_required",
                       "fallback": bool(fallback_result)},        "policy": {"mode": policy["mode"], "automatic_fallback": policy["automatic_fallback"],
                   "source_authority": policy["source_authority"]},
        "meter": meter,
        "native_health": "unknown",
        "actual_effect": "unknown",
        "session_action": "child_native_auth_proof_required",
        "native_exec": {"spawned": not args.preflight_only, "argv_len": len(native_argv)},
    }
    if action == "refresh_once":
        # Truthful receipt (fresh-P1/fresh-P3): report whether the minted
        # grant was actually persisted, or preserved-as-lineage after a race.
        receipt["activation"]["minted_grant_persisted"] = bool(gate.get("refresh_persisted"))
    if fallback_result:
        receipt["fallback_event_id"] = args.event_id
        receipt["fallback_switched_to"] = fallback_result.get("switched_to")
    if args.preflight_only:
        return receipt
    if args.json:
        sys.stderr.write(json.dumps(receipt) + "\n")
        sys.stderr.flush()
    return _exec_spawn(native_argv, receipt)


def _exec_spawn(native_argv, receipt=None):
    """Replace this process with the native argv — same pid, so the parent's
    signal target, argv and exit code are the native CLI's own. The receipt
    rides along only for offline seams; os.execvp never returns here."""
    try:
        os.execvp(native_argv[0], native_argv)
    except OSError as exc:
        raise AuthError(6, f"native process could not start: {native_argv[0]!r} "
                           f"({exc.strerror or type(exc).__name__})",
                        {"reason": "native_exec_failed"})


def cmd_harnesses(args):
    out = {}
    for name, spec in sorted(HARNESSES.items()):
        out[name] = {
            "auth_file": spec["auth_file"](name),
            "login": spec["login"],
            "live_note": spec["live_note"],
            "capabilities": capabilities(name),
        }
    return {"schema_version": SCHEMA_VERSION, "harnesses": out, "store": STORE_ROOT,
            "coverage": "registered adapters only; other harnesses unsupported"}


def now_rfc3339_nanos():
    dt = datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + ".%09dZ" % (dt.microsecond * 1000)


def _msgboard_post(args_list):
    """Best-effort msgGraph post; the plane exists on fleet hosts, not everywhere."""
    msgboard = os.path.expanduser("~/data/msggraph/bin/msgboard")
    if not os.path.exists(msgboard):
        return None
    try:
        proc = subprocess.run([msgboard, *args_list], capture_output=True, text=True, timeout=20)
    except (subprocess.TimeoutExpired, OSError):
        return None
    m = re.search(r"ACK-[0-9a-f]+", proc.stdout)
    return m.group(0) if m else None


# ── Codex device-code login ──────────────────────────────────────────────────────────────────
# One flow, two ways to drive it. The BLOCKING login (`login`) requests a code, prints it and polls
# until the human has approved it in a browser. The STEPPED login (`login --start`, then
# `login --status <id>`) is the same flow cut at its two seams, so a UI can show the code and poll:
# `--start` requests the code, persists the pending flow and returns at once; each `--status` call
# polls the provider ONCE and, when the approval has landed, completes exactly as the blocking login
# does. Both finish through `_device_store` and `_login_finish`.
DEVICE_VERIFY_PATH = "/codex/device"
LOGIN_ID_RE = re.compile(r"[0-9a-f]{32}")
LOGIN_KEEP_S = 2 * 3600         # a finished or abandoned stepped flow is swept this long after it was last touched


def _device_post_json(url, payload, as_form=False):
    if as_form:
        data = urllib.parse.urlencode(payload).encode()
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
    else:
        data = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json"}
    headers["User-Agent"] = CODEX_USER_AGENT
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _device_request():
    """Ask the provider for a device code: {device_auth_id, user_code, interval}."""
    try:
        code = _device_post_json(f"{CHATGPT_AUTH_BASE}/api/accounts/deviceauth/usercode",
                                 {"client_id": CHATGPT_CLIENT_ID})
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise AuthError(5, f"device-code request failed: {exc}")
    device_auth_id = code.get("device_auth_id")
    user_code = code.get("user_code") or code.get("usercode")
    if not device_auth_id or not user_code:
        raise AuthError(5, "device-code response missing device_auth_id/user_code")
    return {"device_auth_id": device_auth_id, "user_code": user_code,
            "interval": int(code.get("interval", POLL_INTERVAL_SECONDS))}


def _device_poll_once(device_auth_id, user_code):
    """One poll. Returns the authorization data when the human has approved, None while they have not.
    Raises urllib.error.HTTPError (anything but 'not yet') or URLError/OSError/ValueError (the network)."""
    try:
        got = _device_post_json(f"{CHATGPT_AUTH_BASE}/api/accounts/deviceauth/token",
                                {"device_auth_id": device_auth_id, "user_code": user_code})
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 404):
            return None
        raise
    return got if all(k in got for k in ("authorization_code", "code_challenge", "code_verifier")) else None


def _device_exchange(auth_code_data):
    """Trade the approved authorization for tokens; returns the record codex keeps."""
    try:
        tokens = _device_post_json(
            f"{CHATGPT_AUTH_BASE}/oauth/token",
            {"grant_type": "authorization_code", "code": auth_code_data["authorization_code"],
             "redirect_uri": f"{CHATGPT_AUTH_BASE}/deviceauth/callback",
             "client_id": CHATGPT_CLIENT_ID, "code_verifier": auth_code_data["code_verifier"]},
            as_form=True)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise AuthError(5, f"token exchange failed: {exc}")
    if not all(k in tokens for k in ("access_token", "refresh_token", "id_token")):
        raise AuthError(5, "token exchange response missing required fields")
    return {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": tokens["id_token"],
            "access_token": tokens["access_token"],
            "refresh_token": tokens["refresh_token"],
            "account_id": tokens.get("account_id") or identity_of(tokens).get("account_id") or "none",
        },
        "last_refresh": now_rfc3339_nanos(),
    }


def _device_store(harness, slug, record, ident):
    """Make the new login the account's stored AND live record, capturing whoever was live. The
    teardown of a running codex daemon is the same one switch() does: it caches auth at startup."""
    with fleet_lock():
        live_path = HARNESSES[harness]["auth_file"](harness)
        if harness == "codex":
            stop_codex_daemons(os.path.dirname(live_path))
        captured = None
        if os.path.exists(live_path):
            current = live_record(harness, required=True)
            current_ident = identity_of(current, harness)
            if current_ident["slug"] and current_ident["slug"] != slug:
                captured = _capture_locked(harness, current, current_ident["slug"],
                                           os.path.join(store_dir(harness), f"{current_ident['slug']}.json"),
                                           current_ident)
        atomic_write_json(os.path.join(store_dir(harness), f"{slug}.json"), record)
        atomic_write_json(live_path, record)
        try:   # a sign-in makes this host the account's writer; a bad sidecar must not undo the sign-in
            stamp_provenance(harness, slug, record=record, writer=HOSTNAME, source="login", role="writer",
                             writer_updated_at=time.time())
        except AuthError:
            pass
        if harness == "codex":
            respawned = stop_codex_daemons(os.path.dirname(live_path))
            if respawned:
                print(f"⬇  stopped respawned codex app-server daemon(s) {respawned} after login",
                      file=sys.stderr)
            final = identity_of(live_record(harness, required=True), harness)
            if final["slug"] and final["slug"] != slug:
                # a dying daemon flushed stale tokens over the fresh login
                print("⚠️  the live auth file drifted during login teardown — re-writing "
                      f"{slug}", file=sys.stderr)
                atomic_write_json(live_path, record)
    return {"logged_in": slug, "identity": ident, "captured_before_leaving": captured}


def _login_finish(harness, out, propagate=True):
    """What follows a stored login, blocking or stepped: lift a forget tombstone, tell the fleet."""
    if isinstance(out, dict) and out.get("logged_in"):
        _set_forgotten(harness, out["logged_in"], clear=True)
        if propagate:
            out["propagated"] = fleet_propagate(harness, out["logged_in"])
    return out


def device_login(harness, name=None, notify=True, force=False):
    """Ported from the proven litellm prototype: codex device-code OAuth.
    Dream ACK-52ebf788f0: the code is the one thing a human must touch, so it
    also goes where the owner actually looks — a pinned msgGraph card that
    auto-closes when the poll completes."""
    if HARNESSES[harness]["login"] is None:
        raise AuthError(4, f"login is not implemented for {harness}: {HARNESSES[harness]['live_note']}")

    if not force:
        _sign_in_gate(harness, name)

    code = _device_request()
    device_auth_id, user_code, interval = code["device_auth_id"], code["user_code"], code["interval"]

    print(f"  1) open  {CHATGPT_AUTH_BASE}{DEVICE_VERIFY_PATH}  in a browser")
    print(f"  2) enter the code:  {user_code}")
    print(f"  polling every {interval}s (timeout {DEVICE_CODE_TIMEOUT_SECONDS // 60} min)…", file=sys.stderr)
    notify_ack = _device_card(user_code) if notify else None
    if notify_ack:
        print(f"  card posted: {notify_ack} (infra/auth)", file=sys.stderr)

    deadline = time.time() + DEVICE_CODE_TIMEOUT_SECONDS
    auth_code_data = None
    while time.time() < deadline:
        try:
            auth_code_data = _device_poll_once(device_auth_id, user_code)
            if auth_code_data is not None:
                break
        except urllib.error.HTTPError as exc:
            raise AuthError(5, f"device poll failed: HTTP {exc.code}")
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise AuthError(5, f"device poll failed: {exc}")
        sys.stderr.write(".")
        sys.stderr.flush()
        time.sleep(interval)
    if auth_code_data is None:
        if notify_ack:
            _msgboard_post(["answer", "infra/auth", notify_ack, "--body",
                            f"⛔ poll timed out on {HOSTNAME} — run login again for a fresh code"])
        raise AuthError(5, "timed out waiting for browser authorization")

    record = _device_exchange(auth_code_data)
    ident = identity_of(record)
    slug = slug_for(name) if name else ident["slug"] or "unnamed-account"
    if notify_ack:
        _msgboard_post(["answer", "infra/auth", notify_ack, "--body",
                        f"✅ login completed on {HOSTNAME} as {ident['email']} ({ident['plan']}); "
                        f"profile {slug} stored + live"])
    return _device_store(harness, slug, record, ident)


def _device_card(user_code):
    """The pinned infra/auth card carrying the code (best effort; None when the board is absent)."""
    return _msgboard_post([
        "post", "infra/auth", "--kind", "question", "--ttl-days", "0",
        "--tags", "ygg-auth,device-login",
        "--body",
        f"⏳ device login needed on {HOSTNAME} (codex): open "
        f"{CHATGPT_AUTH_BASE}{DEVICE_VERIFY_PATH} and enter code {user_code} "
        f"(expires in {DEVICE_CODE_TIMEOUT_SECONDS // 60} min). This card "
        f"auto-closes when the poll completes."])


# -- the stepped login ---------------------------------------------------------------------------
# State lives in one 0600 file per flow beside the store: `.login-<id>.json`. It holds what the poll
# needs (the device_auth_id and user code the provider issued) and, once finished, the outcome with
# no token in it — so asking again after the answer was lost over ssh repeats the answer.
def _login_path(login_id):
    if not isinstance(login_id, str) or not LOGIN_ID_RE.fullmatch(login_id):
        raise AuthError(6, "login: that is not a login id", {"reason": "bad_login_id"})
    return os.path.join(store_dir("codex"), f".login-{login_id}.json")


def _login_view(doc):
    """The flow as a client sees it: state and what it needs to show, never anything the poll needs."""
    view = {"state": doc["state"], "harness": "codex", "login_id": doc["login_id"],
            "user_code": doc.get("user_code"), "verification_url": CHATGPT_AUTH_BASE + DEVICE_VERIFY_PATH,
            "expires_at": doc.get("expires_at"), "interval": doc.get("interval")}
    for key in ("logged_in", "identity", "captured_before_leaving", "propagated", "error", "warning"):
        if doc.get(key) is not None:
            view[key] = doc[key]
    return view


def _login_sweep():
    directory = store_dir("codex")
    if not os.path.isdir(directory):
        return
    for fname in os.listdir(directory):
        if fname.startswith(".login-") and (fname.endswith(".json") or fname.endswith(".lock")):
            path = os.path.join(directory, fname)
            try:
                if time.time() - os.stat(path).st_mtime > LOGIN_KEEP_S:
                    os.unlink(path)
            except OSError:
                pass


def device_login_start(harness, name=None, notify=True, force=False, propagate=True):
    """Request a device code and return at once. The caller shows the code and polls `device_login_status`."""
    if harness != "codex":
        raise AuthError(6, f"login --start is the codex device flow; {harness} has its own login")
    if not force:
        _sign_in_gate(harness, name)
    _login_sweep()
    code = _device_request()
    now = time.time()
    doc = {"state": "pending", "login_id": os.urandom(16).hex(), "harness": harness, "name": name,
           "device_auth_id": code["device_auth_id"], "user_code": code["user_code"], "interval": code["interval"],
           "created_at": now, "expires_at": now + DEVICE_CODE_TIMEOUT_SECONDS, "last_polled_at": None,
           "propagate": bool(propagate), "notify_ack": _device_card(code["user_code"]) if notify else None}
    atomic_write_json(_login_path(doc["login_id"]), doc)
    return _login_view(doc)


def _login_close_card(doc, text):
    if doc.get("notify_ack"):
        _msgboard_post(["answer", "infra/auth", doc["notify_ack"], "--body", text])


def _login_terminal(path, doc, state, **fields):
    doc.update(state=state, finished_at=time.time(), **fields)
    for secret in ("device_auth_id",):
        doc.pop(secret, None)
    atomic_write_json(path, doc)
    return doc


def device_login_status(login_id):
    """Poll the provider ONCE for this flow. pending | ok | expired | error; terminal answers are kept and repeated."""
    path = _login_path(login_id)
    if not os.path.exists(path):
        raise AuthError(6, f"login: unknown login id {login_id}", {"reason": "unknown_login"})
    lock_fd = os.open(path[:-5] + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:   # another poll of this flow is in flight: it will settle the answer
            return _login_view(read_json(path))
        try:
            doc = read_json(path)
        except (OSError, ValueError):
            raise AuthError(6, f"login: unknown login id {login_id}", {"reason": "unknown_login"})
        if doc.get("state") != "pending":
            return _login_view(doc)
        now = time.time()
        if now >= doc["expires_at"]:
            _login_close_card(doc, f"⛔ device code expired on {HOSTNAME} — start the login again for a fresh code")
            return _login_view(_login_terminal(path, doc, "expired"))
        if doc.get("last_polled_at") and now - doc["last_polled_at"] < doc.get("interval", 0):
            return _login_view(doc)       # the provider's own pacing: not yet time to ask again
        doc["last_polled_at"] = now
        doc.pop("warning", None)
        try:
            granted = _device_poll_once(doc["device_auth_id"], doc["user_code"])
        except urllib.error.HTTPError as exc:
            _login_close_card(doc, f"⛔ device login failed on {HOSTNAME}: HTTP {exc.code}")
            return _login_view(_login_terminal(path, doc, "error", error=f"device poll failed: HTTP {exc.code}"))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            doc["warning"] = f"device poll could not reach the provider: {type(exc).__name__}"
            atomic_write_json(path, doc)
            return _login_view(doc)
        if granted is None:
            atomic_write_json(path, doc)
            return _login_view(doc)
        try:   # the authorization code is single-use: whatever happens next, this flow is over
            record = _device_exchange(granted)
            ident = identity_of(record)
            slug = slug_for(doc["name"]) if doc.get("name") else ident["slug"] or "unnamed-account"
            _login_close_card(doc, f"✅ login completed on {HOSTNAME} as {ident['email']} ({ident['plan']}); "
                                   f"profile {slug} stored + live")
            stored = _device_store("codex", slug, record, ident)
        except (AuthError, OSError) as exc:
            _login_close_card(doc, f"⛔ device login failed on {HOSTNAME}: {exc}")
            return _login_view(_login_terminal(path, doc, "error", error=str(exc)))
        _login_terminal(path, doc, "ok", **stored)
        propagate = bool(doc.get("propagate", True))
        extra = _login_finish("codex", {"logged_in": slug}, propagate=propagate)
        if extra.get("propagated") is not None:
            doc["propagated"] = extra["propagated"]
            atomic_write_json(path, doc)
        return _login_view(doc)
    finally:
        os.close(lock_fd)


def cmd_login(args):
    require_token_harness(require_harness(args.harness), "login", allow=("codex", "claude"))
    start, status = getattr(args, "start", False), getattr(args, "status", None)
    if start and status:
        raise AuthError(6, "login: --start and --status are two different steps; pass one")
    if args.harness == "claude":
        if start or status:
            raise AuthError(6, "login --start/--status are the codex device flow; claude's login is `login`, then `login --code`")
        return cmd_login_claude(args)
    if start:
        return device_login_start(args.harness, name=args.name, notify=not args.no_notify,
                                  force=getattr(args, "force", False),
                                  propagate=not getattr(args, "no_propagate", False))
    if status:
        return device_login_status(status)

    out = device_login(require_harness(args.harness), name=args.name,
                       notify=not args.no_notify, force=getattr(args, "force", False))
    return _login_finish(args.harness, out, propagate=not getattr(args, "no_propagate", False))


def import_foreign(path, harness, name=None, writer=None):
    """Convert a flat litellm-prototype record into the harness's own shape.

    The prototype on the litellm LXC stores {access_token, refresh_token,
    id_token, expires_at, account_id}; codex wants auth_mode + tokens.{...} +
    last_refresh. The OAuth grants are the same — conversion re-wraps them,
    it does not mint anything.
    """
    require_harness(harness)
    try:
        flat = read_json(path)
    except (OSError, ValueError) as exc:
        raise AuthError(6, f"cannot read {path}: {type(exc).__name__}")
    if not isinstance(flat, dict) or not all(k in flat for k in ("access_token", "refresh_token", "id_token")):
        raise AuthError(6, "not a flat litellm auth record (need access_token, refresh_token, id_token)")
    if "tokens" in flat:
        raise AuthError(6, "record already carries a tokens block — import the flat prototype format, or use `capture`")
    record = {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": flat["id_token"],
            "access_token": flat["access_token"],
            "refresh_token": flat["refresh_token"],
            "account_id": flat.get("account_id") or identity_of(flat).get("account_id") or "none",
        },
        "last_refresh": now_rfc3339_nanos(),
    }
    ident = identity_of(record)
    slug = slug_for(name) if name else ident["slug"]
    if not slug:
        raise AuthError(6, "record carries no usable identity; pass --name to store it anyway")
    with fleet_lock():
        atomic_write_json(os.path.join(store_dir(harness), f"{slug}.json"), record)
    stamp_provenance(harness, slug, record=record, writer=writer or HOSTNAME, source="import",
                     writer_updated_at=time.time())
    return {"imported": slug, "identity": {k: v for k, v in ident.items() if k != "slug"}}


def cmd_import(args):
    require_token_harness(require_harness(args.harness), "import")

    if not args.file:
        raise AuthError(6, "import needs the path to the foreign auth record")
    return import_foreign(args.file, require_harness(args.harness), name=args.name)


def fetch_remote(host, harness, slug, activate=False):
    """Install a READER copy of an account whose refresh grant lives on `host`
    (or on the writer `host` reports). No refresh token crosses: the writer serves
    an access bundle, and this host stores it with the reader sentinel."""
    require_harness(harness)
    slug = slug_for(slug)
    script_bytes = _self_bytes()
    writer = host
    ev = _remote_evidence(host, harness, slug, script_bytes)
    if ev.get("kind") == "reader" and ev.get("writer") and ev["writer"] != host:
        writer = ev["writer"]
    bundle = pull_access(harness, slug, writer, script_bytes)
    with fleet_lock():
        apply_reader_bundle(harness, slug, bundle, writer, lock_held=True)
    if activate:
        # Re-enter through the checked activation route after releasing the lock.
        result = cmd_switch(argparse.Namespace(harness=harness, slug=slug, force=False))
        return {**result, "fetched_from": writer, "activated": True}
    return {"fetched_from": writer, "slug": slug, "writer": writer, "activated": False,
            "access_expires_at": bundle.get("access_expires_at")}


# ── Lineage law (2026-11-16) ─────────────────────────────────────────────────
# A refresh token ROTATES on every use. Two hosts holding copies of one family
# race: whichever refreshes first kills the other, and the loser is told
# "refresh grant rejected: HTTP 401". That is not an expiry; it is a second
# writer. The architecture that ends it:
#   WRITER  the one host whose record holds the live refresh grant. Only the
#           writer calls the refresh grant, and only when the access token is
#           close to expiry, so the family is used at least every ~7 days and
#           an account never idles long enough to need a sign-in.
#   READER  every other host. It holds the access + id token and a sentinel in
#           place of the refresh token. A reader cannot rotate the family, and
#           the provider rejecting a sentinel costs the family nothing.
#   Readers pull a fresh access bundle from the writer before expiry (sync).
#           Refresh grants never cross hosts.
#   RECOVERY a dead writer grant moves the lineage to the newest live copy
#           elsewhere (one candidate: an older token is a rotated-out one).
#   SIGN-IN refused while any fleet host refreshed the account within 30 days,
#           or while a host that may hold it cannot be read.
READER_RT_PREFIX = "ygg-reader:"
ACCESS_REFRESH_AHEAD_S = 3 * 86400   # writer refreshes when the access token has < 3 days left
ACCESS_PULL_AHEAD_S = 2 * 86400      # reader pulls when the access token has < 2 days left
SIGN_IN_IDLE_FLOOR_S = 30 * 86400    # sign-in only after 30 days with no refresh anywhere


def _self_bytes():
    """This script's own bytes. Sent over ssh so a peer runs exactly this revision."""
    with open(os.path.abspath(__file__), "rb") as f:
        return f.read()


def _tokens_of(record):
    return record.get("tokens") if isinstance(record.get("tokens"), dict) else record


def is_reader_record(record):
    if "claudeAiOauth" in record:
        rt = _claude_oauth(record).get("refreshToken")
    else:
        rt = _tokens_of(record).get("refresh_token")
    return isinstance(rt, str) and rt.startswith(READER_RT_PREFIX)


def access_expiry(record):
    if "claudeAiOauth" in record:
        exp = _num(_claude_oauth(record).get("expiresAt"))
        return exp / 1000 if exp is not None else None
    exp = decode_jwt_claims(_tokens_of(record).get("access_token") or "").get("exp")
    return float(exp) if type(exp) in (int, float) else None


def claude_access_bundle(record, slug):
    """What a claude writer hands a reader: the access token and who it belongs to. The
    credential carries no email, so the account block travels with it. Never the grant."""
    oauth = _claude_oauth(record)
    acct = claude_accounts().get(slug) or {}
    keep = ("email", "plan", "account_uuid", "organization_uuid", "rate_limit_tier", "display_name", "oauth_account")
    return {"kind": "claude", "access_token": oauth.get("accessToken"),
            "access_expires_at": access_expiry(record), "expires_at_ms": oauth.get("expiresAt"),
            "refresh_expires_at_ms": oauth.get("refreshTokenExpiresAt"), "scopes": oauth.get("scopes"),
            "subscription_type": oauth.get("subscriptionType"), "rate_limit_tier": oauth.get("rateLimitTier"),
            "account_uuid": oauth.get("accountUuid"), "organization_uuid": oauth.get("organizationUuid"),
            "account": {k: acct.get(k) for k in keep if acct.get(k) is not None},
            "family": claude_family(record)}


def claude_reader_record(bundle, writer):
    oauth = {"accessToken": bundle["access_token"], "refreshToken": READER_RT_PREFIX + writer,
             "expiresAt": bundle.get("expires_at_ms"), "scopes": bundle.get("scopes") or [],
             "subscriptionType": bundle.get("subscription_type"), "rateLimitTier": bundle.get("rate_limit_tier")}
    for key, field in (("refresh_expires_at_ms", "refreshTokenExpiresAt"), ("account_uuid", "accountUuid"),
                       ("organization_uuid", "organizationUuid")):
        if bundle.get(key) is not None:
            oauth[field] = bundle[key]
    return {"claudeAiOauth": {k: v for k, v in oauth.items() if v is not None}}


def access_bundle(record, harness="codex", slug=None):
    """The only thing a writer hands a reader: access + id token, never the grant."""
    if harness == "claude":
        return claude_access_bundle(record, slug)
    t = _tokens_of(record)
    return {"access_token": t.get("access_token"), "id_token": t.get("id_token"),
            "account_id": t.get("account_id"), "last_refresh": record.get("last_refresh"),
            "access_expires_at": access_expiry(record)}


def reader_record(bundle, writer):
    if bundle.get("kind") == "claude":
        return claude_reader_record(bundle, writer)
    return {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
            "tokens": {"id_token": bundle["id_token"], "access_token": bundle["access_token"],
                       "refresh_token": READER_RT_PREFIX + writer,
                       "account_id": bundle["account_id"]},
            "last_refresh": bundle["last_refresh"]}


def _store_path(harness, slug):
    return os.path.join(store_dir(harness), slug + ".json")


def _store_is_reader(harness, slug):
    path = _store_path(harness, slug)
    try:
        return os.path.exists(path) and is_reader_record(read_json(path))
    except (OSError, ValueError):
        return False


def local_lineage(harness, slug):
    """The newest copy of one account on THIS host: (source, record), or (None, None).
    Codex rewrites the live file in place, so live is often newer than the store;
    native refresh order decides, and a tie goes to live."""
    found = []
    live = live_record(harness)
    if live is not None and identity_of(live, harness)["slug"] == slug:
        found.append(("live", live))
    path = _store_path(harness, slug)
    if os.path.exists(path):
        found.append(("store", read_json(path)))
    if not found:
        return None, None
    return max(found, key=lambda c: ((_native_epoch(c[1]) or 0), c[0] == "live"))


def _restart_codex_for(harness):
    if harness == "codex":
        # codex app-server daemons cache the grant they were started with; a
        # rotated-out grant left in a daemon's memory fails its next refresh.
        stop_codex_daemons(os.path.dirname(HARNESSES[harness]["auth_file"](harness)))


def _persist_writer(harness, slug, rec, refreshed):
    """Keep this host's writer copy canonical. A refresh also rewrites the live
    file when it IS this lineage, and restarts the daemons that cache it."""
    atomic_write_json(_store_path(harness, slug), rec)
    stamp_provenance(harness, slug, record=rec, writer=HOSTNAME, role="writer",
                     source="refresh" if refreshed else "capture", writer_updated_at=time.time(),
                     **({"family": claude_family(rec)} if harness == "claude" else {}))
    if harness == "claude":
        recovery = os.path.join(store_dir("claude"), ".recovery", record_hash(rec) + ".json")
        if os.path.exists(recovery):
            os.unlink(recovery)
    if refreshed:
        live = live_record(harness)
        if live is not None and identity_of(live, harness)["slug"] == slug:
            atomic_write_json(HARNESSES[harness]["auth_file"](harness), rec)
            _restart_codex_for(harness)


def _writer_access(harness, slug):
    """Writer side. Returns (access bundle, refreshed?) for a lineage this host
    refreshes. A READ never rotates: the grant runs only when the access token is
    near expiry. The refresh token is never in the return value."""
    with fleet_lock():
        src, rec = local_lineage(harness, slug)
        if rec is None:
            raise AuthError(6, f"no {slug} lineage on this host", {"reason": "no_lineage"})
        if is_reader_record(rec):
            writer = get_writer(harness, slug)
            raise AuthError(6, f"{slug} is a reader copy here; its writer is {writer}",
                            {"reason": "not_writer", "writer": writer})
        exp = access_expiry(rec)
        ahead = CLAUDE_REFRESH_AHEAD_S if harness == "claude" else ACCESS_REFRESH_AHEAD_S
        if exp is not None and exp - time.time() > ahead:
            if src == "live":
                _persist_writer(harness, slug, rec, refreshed=False)
            return access_bundle(rec, harness, slug), False
        if profile_health(harness, slug, rec).get("state") == "reauthorization_required":
            # The provider refused this exact grant. Presenting it again on every sync
            # adds nothing and repeats the refusal; a new grant changes the hash and re-arms.
            raise AuthError(5, f"{slug}: this grant was refused by the provider and is not presented again",
                            {"reason": "reauth_required"})
        why = _refresh_gate(fleet_evidence(harness, slug, _self_bytes()), _native_epoch(rec) or 0,
                            strict=harness != "claude")
        if why:
            raise AuthError(5, f"refresh held for {slug}: {why}", {"reason": "held_unproven"})
        fresh = refresh_profile(harness, slug, rec)   # raises refresh_invalid on a dead grant
        _persist_writer(harness, slug, fresh, refreshed=True)
        return access_bundle(fresh, harness, slug), True


def _refresh_gate(rows, local_epoch, strict=True):
    """A grant may be presented to the provider ONLY when this host can prove it holds
    the newest grant: the roster is known, every peer answered, and no peer holds a newer
    writer grant. Anything less holds the refresh. Presenting a rotated-out grant can get
    the whole family revoked, and a peer that cannot be read might hold a newer one."""
    if not load_fleet_hosts():
        return "fleet roster missing: cannot prove this grant is the newest"
    peers = [r for r in rows if r.get("host") != HOSTNAME]
    # `strict` is off for claude: its access token lives hours, not days, so a laptop that is
    # asleep must not freeze every other host's refresh. Only a REACHABLE newer writer holds it.
    if strict and any(r.get("kind") == "unreachable" for r in peers):
        return "a peer is unreachable: cannot prove this grant is the newest"
    newer = [r for r in peers if r.get("kind") == "writer" and (r.get("last_refresh_epoch") or 0) > local_epoch]
    if newer:
        return f"{newer[0].get('host')} holds a newer grant: this one is superseded"
    return None


def apply_reader_bundle(harness, slug, bundle, writer, lock_held=False, supersede=False):
    """Reader side: install an access-only copy of a lineage whose writer is `writer`.
    Refuses to demote a writer copy that is NEWER than the bundle (that would throw
    away this host's live grant), unless `supersede`, which only recovery passes
    after this host's own grant has just been rejected."""
    if not lock_held:
        with fleet_lock():
            return apply_reader_bundle(harness, slug, bundle, writer, lock_held=True, supersede=supersede)
    is_claude = bundle.get("kind") == "claude"
    required = ("access_token",) if is_claude else ("access_token", "id_token", "account_id", "last_refresh")
    for key in required:
        if not isinstance(bundle.get(key), str) or not bundle.get(key):
            raise AuthError(5, f"{writer} returned an incomplete access bundle", {"reason": "bad_bundle"})
    if is_claude and (not isinstance(bundle.get("account"), dict) or not bundle["account"].get("email")
                      or not isinstance(bundle.get("expires_at_ms"), (int, float))):
        raise AuthError(5, f"{writer} returned an incomplete access bundle", {"reason": "bad_bundle"})
    rec = reader_record(bundle, writer)
    if is_claude:
        # The credential carries no email: register who this is BEFORE the identity check.
        if slug_for(bundle["account"]["email"]) != slug:
            raise AuthError(5, f"{writer} returned an access bundle for a different account; not stored",
                            {"reason": "identity_mismatch"})
        claude_save_account(slug, families=[bundle.get("family")], **bundle["account"])
    # The bundle must be THIS account. A wrong store (another login behind the same
    # alias) must never be accepted under this slug.
    ident = identity_of(rec, harness)
    if ident.get("slug") != slug:
        raise AuthError(5, f"{writer} returned an access bundle for a different account; not stored",
                        {"reason": "identity_mismatch"})
    new_epoch = _native_epoch(rec) or 0
    _src, local = local_lineage(harness, slug)
    live = live_record(harness)
    live_here = live is not None and identity_of(live, harness)["slug"] == slug
    if not supersede:
        if local is not None and not is_reader_record(local) and (_native_epoch(local) or 0) >= new_epoch:
            raise AuthError(5, f"this host holds a writer grant for {slug} at least as new as {writer}'s; "
                               "not demoting it", {"reason": "local_writer_newer"})
        if live_here and not is_reader_record(live) and (_native_epoch(live) or 0) >= new_epoch:
            raise AuthError(5, f"the live {slug} login here is a writer at least as new as {writer}'s; "
                               "not demoting it", {"reason": "live_writer_newer"})
    atomic_write_json(_store_path(harness, slug), rec)
    stamp_provenance(harness, slug, record=rec, writer=writer, role="reader",
                     source="sync", writer_updated_at=time.time())
    # Rewrite the live file and restart the daemons that cache it ONLY when the record
    # actually changed. A reader pulls every run; restarting on an unchanged record would
    # interrupt running codex work every few hours for nothing.
    if live_here and record_hash(live) != record_hash(rec):
        atomic_write_json(HARNESSES[harness]["auth_file"](harness), rec)
        _restart_codex_for(harness)
        if is_claude:
            claude_apply_account(slug)
    _merge_peer_usage(harness, slug, bundle.get("usage"), writer)
    return {"slug": slug, "writer": writer, "access_expires_at": bundle.get("access_expires_at")}


def pull_access(harness, slug, writer, script_bytes):
    """Ask the writer for its current access bundle over ssh. The writer runs THIS
    revision from stdin, so no remote install is needed. The bundle is parsed here
    and never printed; the refresh grant is never requested."""
    last = "no destination tried"
    for dest in ssh_dest_candidates(writer):
        proc = ssh_script(dest, ["access", "--harness", harness, "--slug", slug, "--for-reader"],
                          script_bytes, timeout=60)
        if proc is None:
            last = f"ssh {dest} timed out"
            continue
        if proc.returncode != 0:
            last = f"ssh {dest}: {proc.stderr.decode('utf-8', 'replace').strip()[-200:] or proc.returncode}"
            continue
        try:
            bundle = json.loads(proc.stdout.decode("utf-8"))
        except ValueError:
            last = f"{dest}: unparseable access bundle"
            continue
        remember_ssh_dest(dest)
        return bundle
    raise AuthError(5, f"could not pull {slug} access from {writer}: {last}", {"reason": "pull_failed"})


def local_evidence(harness, slug):
    """What this host holds for one account: kinds and times only, never a token."""
    _src, rec = local_lineage(harness, slug)
    if rec is None:
        return {"kind": "absent"}
    if is_reader_record(rec):
        return {"kind": "reader", "writer": get_writer(harness, slug),
                "access_expires_at": access_expiry(rec)}
    of_record = get_writer(harness, slug)
    return {"kind": "writer" if (of_record in (None, HOSTNAME) or harness == "claude") else "orphan",
            "of_record": of_record, "last_refresh_epoch": _native_epoch(rec),
            "access_expires_at": access_expiry(rec)}


def _remote_evidence(host, harness, slug, script_bytes):
    last = "no destination tried"
    for dest in ssh_dest_candidates(host):
        proc = ssh_script(dest, ["evidence", "--harness", harness, "--slug", slug, "--json"],
                          script_bytes, timeout=30)
        if proc is None:
            last = f"ssh {dest} timed out"
            continue
        if proc.returncode == 0:
            try:
                ev = json.loads(proc.stdout.decode("utf-8"))
            except ValueError:
                last = f"{dest}: unparseable evidence"
                continue
            if isinstance(ev, dict) and "kind" in ev:
                remember_ssh_dest(dest)
                return ev
        last = f"ssh {dest}: {proc.stderr.decode('utf-8', 'replace').strip()[-160:] or proc.returncode}"
    raise AuthError(5, f"could not read {slug} evidence from {host}: {last}", {"reason": "unreachable"})


def fleet_evidence(harness, slug, script_bytes):
    """One row per fleet host, self included. Peers answer through their own read-only
    `evidence` verb: it never refreshes and never prints a token."""
    rows = [{**local_evidence(harness, slug), "host": HOSTNAME}]
    for host in load_fleet_hosts():
        if host == HOSTNAME:
            continue
        try:
            rows.append({**_remote_evidence(host, harness, slug, script_bytes), "host": host})
        except AuthError:
            rows.append({"host": host, "kind": "unreachable"})
    return rows


def _reauth_refused(slug, rows, failure):
    """No live grant anywhere. Sign-in is the last resort, and only after 30 idle days."""
    ages = [f"{r['host']}={(time.time() - r['last_refresh_epoch']) / 86400:.1f}d"
            for r in rows if r.get("last_refresh_epoch")]
    newest = max((r["last_refresh_epoch"] for r in rows if r.get("last_refresh_epoch")), default=None)
    if newest is not None and time.time() - newest < SIGN_IN_IDLE_FLOOR_S:
        msg = (f"{slug}: a grant was refused inside the 30-day window ({', '.join(ages)}). "
               "That is not an expiry. Investigate before any sign-in.")
        reason = "refused_inside_window"
    else:
        msg = (f"{slug}: no host holds a live grant ({', '.join(ages) or 'no copies'}). "
               "Sign-in is the only path now.")
        reason = "reauth_required"
    return AuthError(5, msg, {"reason": reason, "failure": str(failure)[:200]})


def recover_lineage(harness, slug, script_bytes, failure, lock_held=False):
    """This host's grant for the lineage is dead. Only a copy NEWER than the dead one can
    be live: any older copy was rotated out before it, and presenting it can make the
    provider revoke the whole family. Try the newest such copy, and only that one. On
    success this host becomes a reader of it."""
    _src, rec = local_lineage(harness, slug)
    dead_epoch = (_native_epoch(rec) or 0) if rec is not None else 0
    rows = fleet_evidence(harness, slug, script_bytes)
    cands = [r for r in rows if r.get("kind") == "writer" and r.get("host") != HOSTNAME
             and (r.get("last_refresh_epoch") or 0) > dead_epoch]
    if not cands:
        raise _reauth_refused(slug, rows, failure)
    best = max(cands, key=lambda r: r["last_refresh_epoch"])
    try:
        bundle = pull_access(harness, slug, best["host"], script_bytes)
        apply_reader_bundle(harness, slug, bundle, best["host"], lock_held=lock_held, supersede=True)
    except AuthError as exc:
        raise _reauth_refused(slug, rows, f"{failure}; {best['host']}: {exc}")
    return {"slug": slug, "state": "lineage_moved", "writer": best["host"]}


def _sync_state():
    try:
        return read_json(os.path.join(STORE_ROOT, ".sync-state.json"))
    except (OSError, ValueError):
        return {}


def _due(key, every_s):
    """True (and stamped) when `key` has not run for `every_s` seconds."""
    st = _sync_state()
    if time.time() - st.get(key, 0) < every_s:
        return False
    st[key] = time.time()
    try:
        atomic_write_json(os.path.join(STORE_ROOT, ".sync-state.json"), st)
    except OSError:
        pass
    return True


def _claude_sync_reader(slug, rec, of_record, script_bytes, force):
    """A claude reader pulls only when its access token is within CLAUDE_PULL_AHEAD_S of
    expiry (or when forced), from the NEWEST reachable writer, not from whoever the
    provenance last named: a re-login elsewhere makes that host the writer."""
    left = (access_expiry(rec) or 0) - time.time()
    if is_reader_record(rec) and not force and left > CLAUDE_PULL_AHEAD_S:
        return {"slug": slug, "state": "reader_fresh", "writer": of_record, "note": f"{left / 3600:.1f}h of access left"}
    rows = fleet_evidence("claude", slug, script_bytes)
    cands = [r for r in rows if r.get("kind") == "writer" and r.get("host") != HOSTNAME]
    writer = max(cands, key=lambda r: r.get("last_refresh_epoch") or 0)["host"] if cands else of_record
    if not writer or writer == HOSTNAME:
        return {"slug": slug, "state": "reader_no_writer", "note": "no reachable host holds a grant for this account"}
    try:
        bundle = pull_access("claude", slug, writer, script_bytes)
        apply_reader_bundle("claude", slug, bundle, writer)
        return {"slug": slug, "state": "reader_pulled", "writer": writer}
    except AuthError as exc:
        return {"slug": slug, "state": "pull_failed", "writer": writer, "note": str(exc)[:200]}


# ── Fleet roster: which accounts exist, everywhere ───────────────────────────
# Every host holds every account (as a reader copy unless it is the writer), so no host
# ever signs in twice. Three rules keep that true without a coordinator:
#   • ADD: any account a peer holds is installed here (`discover_accounts`).
#   • REMOVE: `forget` writes a tombstone {slug: time}; peers adopt it and drop their copy
#     unless that copy is newer than the tombstone (a re-login after a forget wins).
#   • TELL: a login pushes `sync --now` to every peer at once, so the roster does not
#     wait for the next timer tick.
FORGET_KEEP_S = 90 * 86400


def _forgotten_path(harness):
    return os.path.join(store_dir(harness), ".forgotten.json")


def load_forgotten(harness):
    try:
        doc = read_json(_forgotten_path(harness))
    except (OSError, ValueError):
        return {}
    return {k: float(v) for k, v in doc.items() if isinstance(doc, dict) and isinstance(v, (int, float))} if isinstance(doc, dict) else {}


def _set_forgotten(harness, slug, ts=None, clear=False):
    doc = load_forgotten(harness)
    if clear:
        if slug not in doc:
            return
        doc.pop(slug)
    else:
        doc[slug] = ts or time.time()
    cutoff = time.time() - FORGET_KEEP_S
    doc = {k: v for k, v in doc.items() if v > cutoff}
    atomic_write_json(_forgotten_path(harness), doc)


def _slug_mtime(harness, slug):
    """When this host last wrote the account: its stored file, else the live file it is."""
    for path in (os.path.join(store_dir(harness), f"{slug}.json"), HARNESSES[harness]["auth_file"](harness)):
        try:
            if os.path.exists(path):
                return os.path.getmtime(path)
        except OSError:
            continue
    return 0.0


def _drop_sidecar_entry(path, slug):
    try:
        doc = read_json(path)
    except (OSError, ValueError):
        return
    if not isinstance(doc, dict):
        return
    changed = doc.pop(slug, None) is not None
    inner = doc.get("accounts")
    if isinstance(inner, dict) and inner.pop(slug, None) is not None:
        changed = True
    if changed:
        atomic_write_json(path, doc)


def forget_local(harness, slug, ts=None, lock_held=False):
    """Remove an account from THIS host: the stored file is moved to `.forgotten/` (kept, 0600,
    reversible by hand), every sidecar entry is dropped, and a tombstone is recorded so
    discovery does not bring it back. Refuses the live account."""
    slug = slug_for(slug)
    live = live_record(harness)
    if live is not None and identity_of(live, harness)["slug"] == slug:
        raise AuthError(6, f"{slug} is the live account on this host; switch to another account first")
    def work():
        src = os.path.join(store_dir(harness), f"{slug}.json")
        moved = False
        if os.path.exists(src):
            keep = os.path.join(store_dir(harness), ".forgotten")
            os.makedirs(keep, mode=0o700, exist_ok=True)
            os.replace(src, os.path.join(keep, f"{slug}.{int(time.time())}.json"))
            moved = True
        for name in (".provenance.json", ".accounts.json", ".cooldown.json", ".health.json", ".usage-cache.json"):
            _drop_sidecar_entry(os.path.join(store_dir(harness), name), slug)
        _set_forgotten(harness, slug, ts)
        return moved
    if lock_held:
        return work()
    with fleet_lock():
        return work()


def _remote_roster(host, harness, script_bytes):
    for dest in ssh_dest_candidates(host):
        proc = ssh_script(dest, ["slugs", "--harness", harness, "--json"], script_bytes, timeout=40)
        if proc is None or proc.returncode != 0:
            continue
        try:
            doc = json.loads(proc.stdout.decode("utf-8"))
        except ValueError:
            continue
        doc = doc.get("data", doc) if isinstance(doc, dict) else {}
        if isinstance(doc.get("slugs"), list):
            remember_ssh_dest(dest)
            return {"slugs": [x for x in doc["slugs"] if isinstance(x, str)],
                    "forgotten": doc.get("forgotten") if isinstance(doc.get("forgotten"), dict) else {},
                    "modified": doc.get("modified") if isinstance(doc.get("modified"), dict) else {}}
    return None


def discover_accounts(harness, script_bytes, force=False):
    """Converge this host's roster with the fleet's: install what a peer holds, drop what a peer
    forgot. Throttled (every CLAUDE_DISCOVERY_EVERY_S) unless forced; a peer that cannot be
    reached is skipped, never fatal."""
    if not _due("discover:" + harness, 0 if force else CLAUDE_DISCOVERY_EVERY_S):
        return []
    have, out = set(stored_slugs(harness)), []
    live_rec = live_record(harness)
    live_slug = identity_of(live_rec, harness)["slug"] if live_rec is not None else None
    for host in load_fleet_hosts():
        if host == HOSTNAME:
            continue
        roster = _remote_roster(host, harness, script_bytes)
        if roster is None:
            continue
        tomb = load_forgotten(harness)
        for slug, ts in roster["forgotten"].items():
            if not isinstance(ts, (int, float)) or tomb.get(slug, 0) >= ts:
                continue
            if slug in have:
                if slug == live_slug or _slug_mtime(harness, slug) >= ts:
                    continue   # live here, or re-created after the forget: the account stays
                try:
                    forget_local(harness, slug, ts)
                    have.discard(slug)
                    out.append({"slug": slug, "state": "forgotten", "seen_on": host})
                except AuthError as exc:
                    out.append({"slug": slug, "state": "forget_failed", "seen_on": host, "note": str(exc)[:160]})
            else:
                _set_forgotten(harness, slug, ts)
        tomb = load_forgotten(harness)
        for slug in sorted(set(roster["slugs"]) - have):
            t = tomb.get(slug)
            if t and (roster["modified"].get(slug) or 0) <= t:
                continue   # forgotten, and the peer's copy is not newer than the forget
            try:
                res = fetch_remote(host, harness, slug)
                have.add(slug)
                _set_forgotten(harness, slug, clear=True)
                out.append({"slug": slug, "state": "installed", "writer": res.get("writer"), "seen_on": host})
            except AuthError as exc:
                out.append({"slug": slug, "state": "install_failed", "seen_on": host, "note": str(exc)[:160]})
    return out


def fleet_propagate(harness, slug=None, script_bytes=None, extra=()):
    """Tell every other host NOW (after a login, or a forget) instead of waiting for its
    timer. `sync --now` also installs an account the host has never held."""
    script_bytes = script_bytes or _self_bytes()
    out = []
    for host in load_fleet_hosts():
        if host == HOSTNAME:
            continue
        state = "unreachable"
        for dest in ssh_dest_candidates(host):
            argv = ["sync", "--harness", harness, "--now", "--json", *extra]
            if slug:
                argv += ["--slug", slug]
            proc = ssh_script(dest, argv, script_bytes, timeout=120)
            if proc is None:
                continue
            if proc.returncode != 0:
                state = f"error rc={proc.returncode}"
                continue
            remember_ssh_dest(dest)
            try:
                doc = json.loads(proc.stdout.decode("utf-8"))
                doc = doc.get("data", doc)
                row = next((r for r in doc.get("lineages", []) if r.get("slug") == slug), None)
                disc = next((r for r in doc.get("discovered", []) if r.get("slug") == slug), None)
                state = (disc or {}).get("state") or (row or {}).get("state") or "synced"
            except ValueError:
                state = "synced"
            break
        out.append({"host": host, "state": state})
    return out


claude_discover = lambda script_bytes, force=False: discover_accounts("claude", script_bytes, force)
claude_propagate = lambda slug, script_bytes=None: fleet_propagate("claude", slug, script_bytes)


def sync_lineage(harness, slug, script_bytes, force=False):
    """One account on this host. A reader pulls when due. A writer keeps its grant
    alive when due. A writer-capable copy this host does not own is demoted by pulling
    from its writer. Never refreshes a grant it does not own."""
    _src, rec = local_lineage(harness, slug)
    if rec is None:
        return {"slug": slug, "state": "absent"}
    of_record = get_writer(harness, slug)
    if harness == "claude" and is_reader_record(rec):
        return _claude_sync_reader(slug, rec, of_record, script_bytes, force)
    if is_reader_record(rec) or (of_record not in (None, HOSTNAME) and harness != "claude"):
        writer = of_record or "unknown"
        # A reader asks its writer on EVERY run, not only near expiry: the writer answers
        # from its own copy unless its access token is close to expiry, and the reader's
        # copy of last_refresh then tracks the writer's latest refresh (never stale).
        try:
            bundle = pull_access(harness, slug, writer, script_bytes)
            apply_reader_bundle(harness, slug, bundle, writer)
            return {"slug": slug, "state": "reader_pulled", "writer": writer}
        except AuthError as exc:
            if not is_reader_record(rec):
                return {"slug": slug, "state": "orphan_unresolved", "writer": writer,
                        "note": str(exc)[:160]}
            return recover_lineage(harness, slug, script_bytes, exc)
    # A writer-capable copy that another host holds a NEWER grant for is a rotated-out
    # member of the family. Presenting it can make the provider revoke the whole family,
    # so it is never refreshed here: it is demoted by pulling from the newest writer.
    local_epoch = _native_epoch(rec) or 0
    # claude: asking every peer on every tick would wake a laptop for nothing; the question
    # "does someone hold a newer grant" is asked at most every CLAUDE_DISCOVERY_EVERY_S.
    ask_peers = harness != "claude" or _due("peers:" + slug, 0 if force else CLAUDE_DISCOVERY_EVERY_S)
    rows = fleet_evidence(harness, slug, script_bytes) if ask_peers else []
    newer = [r for r in rows if r.get("host") != HOSTNAME and r.get("kind") == "writer"
             and (r.get("last_refresh_epoch") or 0) > local_epoch]
    if newer:
        best = max(newer, key=lambda r: r["last_refresh_epoch"])
        try:
            bundle = pull_access(harness, slug, best["host"], script_bytes)
            apply_reader_bundle(harness, slug, bundle, best["host"])
            return {"slug": slug, "state": "superseded_moved", "writer": best["host"]}
        except AuthError as exc:
            return {"slug": slug, "state": "superseded_unresolved", "writer": best["host"],
                    "note": str(exc)[:160]}
    # read the family we last announced BEFORE _writer_access, which stamps provenance itself
    prev = (load_provenance(harness).get(slug) or {}).get("family") if harness == "claude" else None
    try:
        _bundle, refreshed = _writer_access(harness, slug)
        row = {"slug": slug, "state": "writer_refreshed" if refreshed else "writer_fresh"}
        if harness == "claude":
            fam = claude_family(local_lineage(harness, slug)[1] or {})
            if fam and fam != prev:
                stamp_provenance(harness, slug, family=fam)
                # a new login family (a re-login, or a native login this host has not announced):
                # this host now holds the newest grant. Tell everyone.
                row["propagated"] = claude_propagate(slug, script_bytes)
                row["state"] = "writer_relogged" if prev else "writer_announced"
        return row
    except AuthError as exc:
        if exc.details.get("reason") == "held_unproven":
            return {"slug": slug, "state": "held", "note": str(exc)[:200]}
        if exc.details.get("reason") == "reauth_required":
            return {"slug": slug, "state": "reauth_required", "note": str(exc)[:200]}
        if exc.details.get("reason") != "refresh_invalid":
            raise
        return recover_lineage(harness, slug, script_bytes, exc)


def stored_slugs(harness):
    if harness in ("vercel", "opencode"):      # observed key stores: only admitted labels, never a raw file name
        return sorted(e.label for e in _observed_store(harness) if not isinstance(e.rec, _Overflow))
    slugs = set()
    d = store_dir(harness)
    if os.path.isdir(d):
        slugs |= {f[:-5] for f in os.listdir(d) if f.endswith(".json") and not f.startswith(".")}
    live = live_record(harness)
    if live is not None and identity_of(live, harness)["slug"]:
        slugs.add(identity_of(live, harness)["slug"])
    return sorted(slugs)


def cmd_sync(args):
    """Timer verb: keep every lineage on this host alive and the roster complete. Readers pull,
    writers refresh when due, accounts a peer holds are installed, accounts a peer forgot are
    dropped. Safe to run any time; a fresh copy costs nothing and makes no request."""
    harness = require_harness(args.harness)
    require_token_harness(harness, "sync", allow=("codex", "claude"))
    script_bytes = _self_bytes()
    force = bool(getattr(args, "now", False))
    named = slug_for(args.slug) if getattr(args, "slug", None) else None
    discovered = discover_accounts(harness, script_bytes, force or (named is not None and named not in stored_slugs(harness)))
    policy_pull = sync_router_policy(script_bytes, force) if harness == "codex" else None
    rows = []
    if getattr(args, "discover_only", False):
        scope = []
    else:
        scope = [named] if named else stored_slugs(harness)
    for slug in scope:
        try:
            rows.append(sync_lineage(harness, slug, script_bytes, force))
        except AuthError as exc:
            rows.append({"slug": slug, "state": "error", "reason": exc.details.get("reason"),
                         "message": str(exc)[:240]})
    out = {"harness": harness, "lineages": rows}
    if discovered:
        out["discovered"] = discovered
    if policy_pull:
        out["router_policy"] = policy_pull
    return out


# ── Router policy: the file a codex routing service obeys, owned here ───────────────────────
# A service that fronts the codex accounts decides which one to use from a small policy:
#     {"mode": "rotate"|"pinned", "pinned": <slug|null>, "disabled": [<slug>...],
#      "updated_at": <epoch>, "updated_by": <host>}
# ygg auth is its only writer. `router-policy` prints it; `router-policy set ...` validates against
# the accounts this host stores and writes `<store>/codex/.router-policy.json` atomically (0600).
# It converges like roster state: every `sync` asks the peers and the newest stamp wins (a tie goes
# to the larger `updated_by`, so every host picks the same winner); a pulled policy keeps the
# writer's stamp. A stamp from the far future, or a body of the wrong shape, is ignored.
ROUTER_POLICY_MODES = ("rotate", "pinned")
ROUTER_POLICY_FILE = ".router-policy.json"
ROUTER_POLICY_FUTURE_S = 300
ROUTER_POLICY_EVERY_S = 300
ROUTER_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9_.\-]{0,127}")
ROUTER_ARG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@+\-]{0,127}")   # what the gateway lets through as a slug or email


def router_policy_path():
    return os.path.join(store_dir("codex"), ROUTER_POLICY_FILE)


def _router_policy_default():
    return {"mode": "rotate", "pinned": None, "disabled": [], "updated_at": None, "updated_by": None}


def _router_policy_parse(doc):
    """The five policy fields in canonical form, or None when `doc` is not a policy."""
    if not isinstance(doc, dict):
        return None
    mode, pinned, disabled = doc.get("mode"), doc.get("pinned"), doc.get("disabled")
    at, by = doc.get("updated_at"), doc.get("updated_by")
    if mode not in ROUTER_POLICY_MODES:
        return None
    if pinned is not None and not (isinstance(pinned, str) and ROUTER_SLUG_RE.fullmatch(pinned)):
        return None
    if not isinstance(disabled, list) or not all(isinstance(x, str) and ROUTER_SLUG_RE.fullmatch(x) for x in disabled):
        return None
    if at is not None and (isinstance(at, bool) or not isinstance(at, (int, float))):
        return None
    if by is not None and not isinstance(by, str):
        return None
    return {"mode": mode, "pinned": pinned, "disabled": sorted(set(disabled)), "updated_at": at, "updated_by": by}


def load_router_policy():
    """(policy, invalid): the stored policy, or the default when there is none. A file that is
    unreadable or of the wrong shape reads as the default with invalid=True; `set` repairs it."""
    try:
        doc = read_json(router_policy_path())
    except FileNotFoundError:
        return _router_policy_default(), False
    except (OSError, ValueError):
        return _router_policy_default(), True
    parsed = _router_policy_parse(doc)
    return (parsed, False) if parsed is not None else (_router_policy_default(), True)


def _router_policy_key(policy):
    return (policy.get("updated_at") or 0, policy.get("updated_by") or "")


def router_policy_view(policy=None, invalid=False):
    """The policy as a client reads it, plus what this host can say about it."""
    if policy is None:
        policy, invalid = load_router_policy()
    view = dict(policy)
    if invalid:
        view["invalid"] = True
    stored = set(stored_slugs("codex"))
    names = set(policy["disabled"]) | ({policy["pinned"]} if policy["pinned"] else set())
    missing = sorted(names - stored)
    if missing:
        view["not_stored_here"] = missing
    return view


def _router_slug(value, what):
    slug = slug_for(value) if isinstance(value, str) else ""
    if not ROUTER_SLUG_RE.fullmatch(slug):
        raise AuthError(6, f"router-policy: {what} is not an account name", {"reason": "bad_slug"})
    return slug


def set_router_policy(mode=None, pin=None, unpin=False, disable=(), enable=()):
    """Validate against the accounts this host stores, then write atomically. Nothing is written
    unless the whole request is valid."""
    if mode is not None and mode not in ROUTER_POLICY_MODES:
        raise AuthError(6, f"router-policy: mode must be one of {', '.join(ROUTER_POLICY_MODES)}", {"reason": "bad_mode"})
    if pin and unpin:
        raise AuthError(6, "router-policy: --pin and --unpin are opposites; pass one", {"reason": "conflict"})
    if mode is None and not pin and not unpin and not disable and not enable:
        raise AuthError(6, "router-policy set: nothing to set (--mode, --pin/--unpin, --disable, --enable)", {"reason": "empty"})
    with fleet_lock():
        cur, _invalid = load_router_policy()
        stored = set(stored_slugs("codex"))
        off = {_router_slug(x, "--disable value") for x in disable}
        on = {_router_slug(x, "--enable value") for x in enable}
        if off & on:
            raise AuthError(6, "router-policy: the same account is both disabled and enabled", {"reason": "conflict"})
        unknown = sorted(off - stored)
        if unknown:
            raise AuthError(6, f"router-policy: cannot disable an account this host does not store: {', '.join(unknown)}",
                            {"reason": "unknown_account"})
        stale = sorted(x for x in on if x not in stored and x not in cur["disabled"])
        if stale:   # an entry left behind by a forgotten account may be enabled away; nothing else
            raise AuthError(6, f"router-policy: cannot enable an account that is neither stored nor disabled: {', '.join(stale)}",
                            {"reason": "unknown_account"})
        disabled = (set(cur["disabled"]) | off) - on
        pinned = cur["pinned"]
        if unpin:
            pinned = None
        if pin:
            pinned = _router_slug(pin, "--pin value")
            if pinned not in stored:
                raise AuthError(6, f"router-policy: cannot pin an account this host does not store: {pinned}",
                                {"reason": "unknown_account"})
        if pinned in disabled:
            raise AuthError(6, f"router-policy: {pinned} cannot be both pinned and disabled", {"reason": "conflict"})
        new_mode = mode or cur["mode"]
        if new_mode == "pinned" and pinned is None:
            raise AuthError(6, "router-policy: mode pinned needs an account to pin (--pin)", {"reason": "conflict"})
        policy = {"mode": new_mode, "pinned": pinned, "disabled": sorted(disabled),
                  "updated_at": time.time(), "updated_by": HOSTNAME}
        atomic_write_json(router_policy_path(), policy)
    return policy


def sync_router_policy(script_bytes, force=False):
    """Ask the peers for their policy and keep the newest stamp. A peer that cannot be reached, or
    answers with something that is not a policy, is skipped."""
    if not _due("router-policy:codex", 0 if force else ROUTER_POLICY_EVERY_S):
        return None
    best, source = load_router_policy()[0], None
    for host in load_fleet_hosts():
        if host == HOSTNAME:
            continue
        for dest in ssh_dest_candidates(host):
            proc = ssh_script(dest, ["router-policy", "--harness", "codex", "--json"], script_bytes, timeout=40)
            if proc is None or proc.returncode != 0:
                continue
            try:
                doc = json.loads(proc.stdout.decode("utf-8"))
            except ValueError:
                continue
            doc = doc.get("data", doc) if isinstance(doc, dict) else None
            theirs = _router_policy_parse(doc) if isinstance(doc, dict) and not doc.get("invalid") else None
            remember_ssh_dest(dest)
            if theirs and theirs["updated_at"] is not None and theirs["updated_at"] <= time.time() + ROUTER_POLICY_FUTURE_S \
                    and _router_policy_key(theirs) > _router_policy_key(best):
                best, source = theirs, host
            break
    if source is None:
        return None
    with fleet_lock():
        if _router_policy_key(load_router_policy()[0]) >= _router_policy_key(best):
            return None
        atomic_write_json(router_policy_path(), best)
    return {"state": "updated", "from": source, "updated_at": best["updated_at"]}


def cmd_router_policy(args):
    harness = require_harness(args.harness)
    if harness != "codex":
        raise AuthError(6, f"router-policy is the codex routing policy; {harness} has none", {"reason": "unsupported_operation"})
    wants_set = bool(args.mode or args.pin or args.unpin or args.disable or args.enable)
    if args.action != "set":
        if wants_set:
            raise AuthError(6, "router-policy: pass `set` to change the policy", {"reason": "empty"})
        return {"harness": harness, **router_policy_view()}
    policy = set_router_policy(args.mode, args.pin, args.unpin, args.disable, args.enable)
    out = {"harness": harness, **router_policy_view(policy)}
    if not args.no_propagate:
        out["propagated"] = fleet_propagate(harness, None, extra=("--discover-only",))
    return out


def _router_policy_section(harnesses):
    """`{"codex": {"router_policy": ...}}` for the account document, or {} when codex is not asked for."""
    return {"codex": {"router_policy": router_policy_view()}} if "codex" in harnesses else {}


# ── The account API ──────────────────────────────────────────────────────────
# ygg auth is the source of truth for every account the fleet holds; a dashboard is only a
# consumer. One versioned document, never a token:
#   YGG-AUTH-ACCOUNTS/1  {schema, host, generated_at, accounts:[row...]}            (this host)
#   YGG-AUTH-FLEET/1     {schema, generated_at, hosts:{h:{reachable,age_s}}, accounts:[merged...]}
# Verb: `accounts [--fleet] [--measure]`. Another machine (a dashboard host) asks through `gateway`.
ACCOUNTS_SCHEMA = "YGG-AUTH-ACCOUNTS/1"
FLEET_SCHEMA = "YGG-AUTH-FLEET/1"
CODEX_MEASURE_EVERY_S = 600
ACCOUNT_HARNESSES = ("claude", "codex", "zcode", "agy", "vercel", "opencode", "jev", "autoclaw")


def _window_view(w):
    if not isinstance(w, dict) or not isinstance(w.get("used_percent"), (int, float)):
        return None
    return {"used_percent": float(w["used_percent"]), "resets_at": w.get("reset_at") or w.get("resets_at"),
            "window_minutes": w.get("window_minutes")}


# ── Codex banked reset credits ────────────────────────────────────────────────────────────
# A reset credit is a grant from the provider: a COUNT of resets the account may redeem, not how
# full a window is. The usage endpoint reports it beside the rate-limit windows; a snapshot keeps
# the count and the weekly headroom as plain numbers so a reader of the account document (or of a
# peer's cached reading) can decide whether `redeem` is worth calling without re-deriving either.
CODEX_NO_EVIDENCE = "reply carried no quota evidence"
PLAN_LABELS = frozenset(("free", "plus", "pro", "team", "business", "enterprise", "edu", "unknown"))


def _plan_label(v):
    """A provider plan name passes only from a fixed vocabulary; anything else is "unknown"."""
    v = v.strip().lower() if isinstance(v, str) else v
    return v if isinstance(v, str) and v in PLAN_LABELS else "unknown"


def _numeric_percent(v):
    return type(v) in (int, float) and math.isfinite(v) and 0 <= v <= 100


def _credit_count(credits):
    """The redeemable count out of a provider credits object: a whole number >= 0, else 0."""
    n = credits.get("available_count") if isinstance(credits, dict) else None
    return n if type(n) is int and n > 0 else 0


def _banked_fields(snap):
    """{banked_reset_credits:int, banked_weekly_left:int|None} for one measured snapshot, derived
    from the raw fields when a snapshot predates them (an older cache, an older peer)."""
    snap = snap if isinstance(snap, dict) else {}
    count = snap.get("banked_reset_credits")
    if not (type(count) is int and count >= 0):
        count = _credit_count(snap.get("reset_credits"))
    left = snap.get("banked_weekly_left")
    if not (type(left) in (int, float) and not isinstance(left, bool)):
        sw = snap.get("secondary")
        used = sw.get("used_percent") if isinstance(sw, dict) else None
        left = round(max(0, 100 - used)) if type(used) in (int, float) else None
    return {"banked_reset_credits": count, "banked_weekly_left": None if left is None else round(left)}


def _banked_view(src):
    """The credit fields a codex usage view adds: count, weekly headroom, the plan, and whether
    a redeem is worth attempting (a paid plan with at least one credit)."""
    fields = _banked_fields(src)
    plan = _plan_label(src.get("plan_type")) if isinstance(src, dict) else "unknown"
    return {**fields, "plan_type": plan,
            "redeemable": fields["banked_reset_credits"] > 0 and plan not in ("unknown", "free")}


def usage_view(snap, cached_at=None, with_banked=False):
    """A measurement (fresh or cached) in the one shape every consumer reads. `with_banked` adds the
    codex reset-credit fields (the other harnesses have no such grant)."""
    if not isinstance(snap, dict):
        return {"measured": False, **(_banked_view(None) if with_banked else {})}
    ok = bool(snap.get("ok"))
    src = snap if ok else (snap.get("last_known") or {})
    view = {"measured": ok, "observed_at": src.get("observed_at") or cached_at,
            "five_hour": _window_view(src.get("primary")), "seven_day": _window_view(src.get("secondary")),
            "seven_day_opus": _window_view(src.get("seven_day_opus")),
            "seven_day_sonnet": _window_view(src.get("seven_day_sonnet")),
            "error": None if ok else snap.get("error"), "stale": bool(snap.get("stale"))}
    if with_banked:
        view.update(_banked_view(src))
    return view


def _account_usage(harness, slug, rec, live_slug, measure):
    cache_path = os.path.join(store_dir(harness), ".usage-cache.json")
    cache = _claude_usage_cache() if harness == "claude" else (read_json(cache_path) if os.path.exists(cache_path) else {})
    hit = cache.get(slug) or {}
    if measure:
        if harness == "claude":
            return usage_view(claude_measure(slug, live_slug, allow_refresh=False, use_cache=True))
        if time.time() - hit.get("at", 0) > CODEX_MEASURE_EVERY_S and not is_expired_access(rec):
            snap = usage_snapshot(rec)
            if snap.get("ok"):
                cache[slug] = {"at": time.time(), "snap": snap}
                atomic_write_json(cache_path, cache)
                hit = cache[slug]
            elif hit.get("snap"):
                hit = {"at": hit.get("at", 0), "snap": {**snap, "last_known": hit["snap"]}}
            else:
                return usage_view(snap, with_banked=True)
    snap = hit.get("snap")
    return usage_view(snap, hit.get("at"), with_banked=True)


def is_expired_access(rec):
    exp = access_expiry(rec)
    return exp is not None and exp < time.time()


# ── Observed harnesses ───────────────────────────────────────────────────────
# Some harnesses own their grant themselves (the CLI refreshes its own token file), or are plan
# keys rather than OAuth lineages. ygg auth still has to see them: identity, health and usage go
# through the same account document as every other harness, produced by an OBSERVER that reads the
# harness's own files and asks the provider's usage endpoint. One observer per harness; each
# returns rows already in the document's shape. A new harness is one function in OBSERVERS.
OBSERVE_TTL_S = 300
AGY_TOKEN_ENV = "AGY_OAUTH_TOKEN"
AGY_RPC_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary"
AGY_UA = "antigravity/cli/1.4.7 (aidev_client; os_type=linux; arch=amd64; cl=1006008713; auth_method=consumer)"
ZAI_BASE = "https://api.z.ai"


OBSERVE_MAX_BODY = 1 << 20      # a provider reply is a few hundred bytes; a megabyte is already hostile


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Credentialed probes talk to ONE configured origin. A redirect would carry the bearer key to whatever
    host the reply names, so none is followed: the 3xx comes back to the caller as the failure it is."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OBSERVER_OPENER = urllib.request.build_opener(_RefuseRedirect)


_UNREAD = object()   # the body could not be read at all (truncated, reset, over the bound)


_CONTENT_LENGTH_RE = re.compile(r"[0-9]{1,12}")


def _observer_body(resp):
    """The bounded, parsed JSON body of a 2xx reply; None when it is empty or is not JSON; _UNREAD when the
    transport failed while reading it or the framing is malformed. No fault text survives either way."""
    try:
        raw = resp.read(OBSERVE_MAX_BODY + 1)
    except (OSError, http.client.HTTPException):
        return _UNREAD
    if len(raw) > OBSERVE_MAX_BODY:
        return _UNREAD
    headers = getattr(resp, "headers", None)
    declared = headers.get("Content-Length") if headers is not None else None
    if declared is not None:
        # ASCII digits only: str.isdigit() admits characters int() then refuses
        if not isinstance(declared, str) or not _CONTENT_LENGTH_RE.fullmatch(declared.strip()):
            return _UNREAD
        if int(declared.strip()) != len(raw):
            return _UNREAD   # a short read is not an EOF the transport reports as an error, so check the framing here
    try:
        text = raw.decode("utf-8", "replace")
        return json.loads(text) if text.strip() else None
    except (ValueError, RecursionError):
        return None


def observer_http(method, url, headers=None, body=None, timeout=12):
    """(status, parsed-json|None). Replaceable in tests. The ONE transport every observer shares, defensive once:
    it never raises, never follows a redirect, never reads more than a bounded body, never echoes anything the
    transport said about a failure, and returns a body ONLY for a 2xx reply. A non-2xx reply (a refused redirect
    included) is its numeric status and nothing else, so no observer can copy remote text from a failure."""
    data = json.dumps(body).encode() if body is not None else None
    try:
        req = urllib.request.Request(url, data=data, method=method, headers={"Accept": "application/json", **(headers or {}),
                                     **({"Content-Type": "application/json"} if data is not None else {})})
        with _OBSERVER_OPENER.open(req, timeout=timeout) as resp:
            doc = _observer_body(resp)
            if doc is _UNREAD:
                return None, None
            return (resp.status, doc) if 200 <= resp.status < 300 else (resp.status, None)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, None      # the body of a failure is never read
        finally:
            exc.close()
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        return None, None


def _win(name, used, resets_at=None, window_minutes=None, **extra):
    return {"name": name, "used_percent": None if used is None else max(0.0, min(100.0, float(used))),
            "resets_at": resets_at, "window_minutes": window_minutes, **extra}


def _observed_usage(windows, level=None, error=None, observed_at=None):
    """Windows -> the shared usage shape: the generic `windows` list, plus five_hour/seven_day when present."""
    by = {w["name"]: w for w in windows}
    pick = lambda *names: next((by[n] for n in names if n in by and by[n]["used_percent"] is not None), None)
    shape = lambda w: None if w is None else {k: w[k] for k in ("used_percent", "resets_at", "window_minutes")}
    return {"measured": error is None and bool(windows), "observed_at": observed_at or time.time(),
            "five_hour": shape(pick("5h")), "seven_day": shape(pick("week", "7d")), "seven_day_opus": None,
            "seven_day_sonnet": None, "windows": windows, "level": level, "error": error, "stale": False}


def _bind_digest(secret, salt):
    return hashlib.sha256(salt.encode() + b"\0" + str(secret).encode()).hexdigest()


_UNBOUND = object()   # a reading that is about an identity, not about one credential (agy: the token rotates every run)


def _bind_matches(entry, secret):
    """True when a cache entry was produced under this credential. The entry keeps only a salted digest, in a
    private field of the cache file; nothing derived from the credential is ever part of a returned reading.
    No credential (None) matches nothing: a record without a key has no reading to inherit."""
    if secret is _UNBOUND:
        return True
    if secret is None:
        return False
    b = entry.get("_bind") if isinstance(entry, dict) else None
    return (isinstance(b, dict) and isinstance(b.get("salt"), str) and isinstance(b.get("digest"), str)
            and b["digest"] == _bind_digest(secret, b["salt"]))


def _read_observer_cache(path):
    try:
        cache = read_json(path) or {}
    except (OSError, ValueError):
        return {}
    return cache if isinstance(cache, dict) else {}


@contextlib.contextmanager
def _observer_cache_lock(harness):
    """Advisory lock on a sibling file: the reread-merge-replace of a harness's cache is one critical section,
    so concurrent measures (a timer and an interactive call) each keep their own readings."""
    os.makedirs(store_dir(harness), mode=0o700, exist_ok=True)
    fd = os.open(_usage_cache_file(harness) + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)   # closing releases the lock


def _observer_cached(harness, slug, fetch, measure, good=None, bind=_UNBOUND):
    """Serve a recent reading from the harness's usage cache; take a fresh one only when asked and due.
    `good(usage)` says which fetches are worth keeping (default: a measured one). `bind` is the credential the
    reading is about: a cached reading made under another credential is not served and not kept, and a writer
    whose credential was replaced while it was on the network cannot overwrite the newer credential's reading.
    bind=None means the record holds no credential: nothing is served, nothing is fetched, nothing is kept."""
    if bind is None:
        return {"measured": False}
    good = good or (lambda u: u.get("measured"))
    path = _usage_cache_file(harness)
    hit = _read_observer_cache(path).get(slug) or {}
    if not _bind_matches(hit, bind):
        hit = {}
    if measure and time.time() - hit.get("at", 0) > OBSERVE_TTL_S:
        started = time.time()
        usage = fetch()     # the network happens outside the lock
        if good(usage):
            entry = {"at": time.time(), "usage": usage}
            if bind is not _UNBOUND:
                salt = os.urandom(8).hex()
                entry["_bind"] = {"salt": salt, "digest": _bind_digest(bind, salt)}
            with _observer_cache_lock(harness):
                cache = _read_observer_cache(path)
                cur = cache.get(slug)
                # a reading under ANOTHER credential that landed after this fetch began belongs to a newer
                # credential: this writer was superseded, so its reading is dropped rather than evicting it
                if (bind is not _UNBOUND and isinstance(cur, dict) and isinstance(cur.get("at"), (int, float))
                        and cur["at"] >= started and not _bind_matches(cur, bind)):
                    return _observed_failure("credential changed during the refresh")
                cache[slug] = entry
                atomic_write_json(path, cache)
            return usage
        if hit.get("usage"):   # keep the last good reading, flagged, with the failure beside it
            return {**hit["usage"], "stale": True, "error": usage.get("error")}
        return usage
    return hit.get("usage") or {"measured": False}


_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}$")


def _agy_token_path():
    return os.environ.get(AGY_TOKEN_ENV) or os.path.expanduser("~/.gemini/antigravity-cli/antigravity-oauth-token")


_PLAIN_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._()/+-]{0,47}$")
_CRED_PREFIXES = ("sk-", "vk-", "ghp_")


def _credential_shaped(text, secrets=()):
    """True for text that merely LOOKS like a credential: it contains a given secret, starts with a common key
    prefix, or is a long token-shaped run (>= 24 of [A-Za-z0-9_-]) mixing character classes."""
    t = str(text)
    if any(s and str(s) in t for s in secrets):
        return True
    if t.lower().startswith(_CRED_PREFIXES):
        return True
    if len(t) >= 24 and re.fullmatch(r"[A-Za-z0-9_-]+", t):
        return sum(bool(re.search(r, t)) for r in ("[a-z]", "[A-Z]", "[0-9]")) >= 2
    return False


def _plain_text(v, secrets=()):
    """Remote or record-derived text may enter a document only as a short plain label that does not look like a
    credential; anything else is dropped (None), never repaired or echoed."""
    return v if isinstance(v, str) and _PLAIN_LABEL_RE.fullmatch(v) and not _credential_shaped(v, secrets) else None


def _iso_or_none(v):
    if not isinstance(v, str) or len(v) > 40:
        return None
    try:
        datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return v


def _agy_fetch(access):
    status, doc = observer_http("POST", AGY_RPC_URL, {"Authorization": f"Bearer {access}", "User-Agent": AGY_UA},
                                {"project": "aicode-consumers"})
    if status in (401, 403):
        return _observed_usage([], error=f"auth_failed HTTP {status}: the CLI refreshes its own token on its next run")
    if status is None:
        return _observed_usage([], error="unreachable")
    if not 200 <= status < 300:
        return _observed_usage([], error=f"HTTP {status}")
    if not isinstance(doc, dict) or not isinstance(doc.get("groups", []), list):
        return _observed_usage([], error="unexpected quota response")
    windows = []
    for g in doc.get("groups", []):
        g = g if isinstance(g, dict) else {}
        group = _plain_text(g.get("displayName"), (access,))
        for b in g.get("buckets", []) if isinstance(g.get("buckets"), list) else []:
            if not isinstance(b, dict):
                continue
            frac = _num(b.get("remainingFraction"))
            nm = next((t for t in (_plain_text(b.get(k), (access,)) for k in ("window", "displayName", "bucketId")) if t), "?")
            windows.append(_win(f"{group or '?'} · {nm}", None if frac is None else (1 - frac) * 100,
                                _iso_or_none(b.get("resetTime")), group=group, bucket=_plain_text(b.get("bucketId"), (access,))))
    return _observed_usage(windows)


def observe_agy(measure=False):
    try:
        d = read_json(_agy_token_path())
    except (OSError, ValueError):
        return []
    d = d if isinstance(d, dict) else {}
    tok = d.get("token") if isinstance(d.get("token"), dict) else {}
    email = d.get("id_token_email")
    if not (isinstance(email, str) and _EMAIL_RE.fullmatch(email) and isinstance(tok.get("access_token"), str) and tok["access_token"]):
        return []
    slug = slug_for(email)
    expiry = tok.get("expiry")
    exp_epoch = None
    try:
        exp_epoch = datetime.fromisoformat(str(expiry).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        pass
    usage = _observer_cached("agy", slug, lambda: _agy_fetch(tok["access_token"]), measure)
    # a 401 on a token the CLI itself refreshes is "waiting for the CLI's next run", not a lost login;
    # only a token file with no refresh grant at all needs the owner
    health = ("reauthorization_required" if not tok.get("refresh_token")
              else "ok" if usage.get("measured") and not usage.get("stale") else "unknown")
    return [{"harness": "agy", "slug": slug, "email": email, "plan": "antigravity", "live": True, "role": "native",
             "writer": HOSTNAME, "access_expires_at": exp_epoch, "refresh_expires_at": None, "auth_health": health,
             "cooling_until": None, "usage": usage}]


def _zcode_key(record):
    try:
        for rule in (record.get("config", {}).get("providerConfigRules", {}).get("providerRules") or []):
            access = rule.get("config", {}).get("access") or {}
            if access.get("type") == "api-key" and access.get("apiKey"):
                return access["apiKey"]
    except AttributeError:
        pass
    return None


def _zai_fetch(key):
    status, doc = observer_http("GET", f"{ZAI_BASE}/api/monitor/usage/quota/limit", {"Authorization": f"Bearer {key}"})
    if status is None:
        return _observed_usage([], error="unreachable")
    if not 200 <= status < 300:
        return _observed_usage([], error=f"HTTP {status}")
    data = doc.get("data") if isinstance(doc, dict) else None
    if not isinstance(doc, dict) or doc.get("success") is not True or not isinstance(data, dict) \
            or not isinstance(data.get("limits", []), list):
        return _observed_usage([], error="unexpected quota response")
    windows = []
    for lim in data.get("limits", []):
        if not isinstance(lim, dict) or not isinstance(lim.get("unit"), int):
            continue
        nm = {3: "5h", 6: "week"}.get(lim["unit"])
        pct = _num(lim.get("percentage"))
        if nm and pct is not None:
            reset = (_num(lim.get("nextResetTime")) or 0) / 1000 or None
            windows.append(_win(nm, pct, reset, 300 if nm == "5h" else 10080,
                                points={"bucket": _num(lim.get("usage")), "used": _num(lim.get("currentValue")),
                                        "remaining": _num(lim.get("remaining"))}))
    return _observed_usage(windows, level=_plain_text(data.get("level"), (key,)))


def observe_zcode(measure=False):
    rows = []
    for slug in stored_slugs("zcode"):
        _src, rec = local_lineage("zcode", slug)
        if rec is None:
            continue
        ident = identity_of(rec, "zcode")
        key = _zcode_key(rec)
        usage = (_observer_cached("zcode", slug, lambda k=key: _zai_fetch(k), measure, bind=key) if key
                 else _observed_failure("no plan key in the stored record"))   # a keyless record inherits no reading
        rows.append({"harness": "zcode", "slug": slug, "email": ident.get("email"), "plan": ident.get("plan"),
                     "live": False, "role": "reader" if is_reader_record(rec) else "writer",
                     "writer": get_writer("zcode", slug) or HOSTNAME, "access_expires_at": None,
                     "refresh_expires_at": None,
                     "auth_health": "ok" if usage.get("measured") else ("unknown" if key else "reauthorization_required"),
                     "cooling_until": cooling_until("zcode", slug), "usage": usage})
    return rows


# ── autoclaw: a wallet CREDIT balance, read through the local signing relay ────────────────────
# Autoclaw's metric is not a rate-limit window but a balance of credits. The balance is not behind a
# key this tool holds: a signing relay running beside the plan (`GET /credits` -> {"code":0,"data":
# {"total_balance":N}}, code 0 = ok) signs the gateway request with the plan's own credential. So the
# observer asks that relay, over loopback only, and attributes the balance to the account whose plan
# this host runs (the live plan file) and to no other. The relay fails while the account token is
# mid-rotation: the last good balance is then re-served stale with the failure beside it.
AUTOCLAW_RELAY_ENV = "YGG_AUTOCLAW_RELAY"
AUTOCLAW_RELAY_DEFAULT = "http://127.0.0.1:8731"


def _loopback_base(url):
    """The relay base URL when it points at this machine (http/https to localhost or a loopback address), else None."""
    import ipaddress
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        parts.port   # raises on a malformed port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    if host != "localhost":
        try:
            if not ipaddress.ip_address(host).is_loopback:
                return None
        except ValueError:
            return None
    return url.rstrip("/")


def _credits_usage(balance=None, error=None, observed_at=None):
    """A credit balance in the shared usage shape: no windows, the number under `credits`."""
    now = observed_at or time.time()
    usage = _observed_usage([], error=error, observed_at=now)
    usage["measured"] = error is None and balance is not None
    if usage["measured"]:
        usage["credits"] = {"kind": "credits", "balance": balance, "as_of": now}
    return usage


def _autoclaw_fetch(base):
    status, doc = observer_http("GET", base + "/credits")
    if status is None:
        return _credits_usage(error=f"autoclaw relay unreachable at {base}")
    if status >= 400:
        return _credits_usage(error=f"autoclaw relay answered HTTP {status}")
    if not isinstance(doc, dict):
        return _credits_usage(error=f"autoclaw relay answered HTTP {status} without a JSON body")
    if doc.get("code") != 0:
        msg = " ".join(str(doc.get("msg") or "").split())[:100]
        return _credits_usage(error=f"autoclaw relay answered code {doc.get('code')}: {msg}".rstrip(": "))
    data = doc.get("data")
    balance = data.get("total_balance") if isinstance(data, dict) else None
    if type(balance) not in (int, float) or not math.isfinite(balance):
        return _credits_usage(error="autoclaw relay answered without a numeric total_balance")
    return _credits_usage(balance=balance)


def observe_autoclaw(measure=False):
    try:
        live = live_record("autoclaw")
        slugs = stored_slugs("autoclaw")
    except AuthError:   # an unreadable plan file must not take the whole account document down with it
        return []
    live_slug = identity_of(live, "autoclaw")["slug"] if live is not None else None
    configured = os.environ.get(AUTOCLAW_RELAY_ENV) or AUTOCLAW_RELAY_DEFAULT
    base = _loopback_base(configured)
    rows = []
    for slug in slugs:
        _src, rec = local_lineage("autoclaw", slug)
        if rec is None:
            continue
        ident = identity_of(rec, "autoclaw")
        if base is None:
            fetch = lambda: _credits_usage(error="autoclaw relay must be on loopback; the configured address is refused")
        elif live_slug is None:
            fetch = lambda: _credits_usage(error="no live autoclaw plan on this host to attribute the relay's balance to")
        elif slug != live_slug:
            fetch = lambda: _credits_usage(error="this host's autoclaw relay serves another account")
        else:
            fetch = lambda b=base: _autoclaw_fetch(b)
        usage = _observer_cached("autoclaw", slug, fetch, measure)
        rows.append({"harness": "autoclaw", "slug": slug, "email": ident.get("email"), "plan": ident.get("plan"),
                     "live": slug == live_slug, "role": "reader" if is_reader_record(rec) else "writer",
                     "writer": get_writer("autoclaw", slug) or HOSTNAME,
                     "access_expires_at": ident.get("expires_at") or None, "refresh_expires_at": None,
                     "auth_health": "ok" if usage.get("measured") and not usage.get("stale") else "unknown",
                     "cooling_until": cooling_until("autoclaw", slug), "usage": usage})
    return rows


OBSERVERS = {"agy": observe_agy, "zcode": observe_zcode, "autoclaw": observe_autoclaw}


# ── Observed harnesses, second batch: vercel · opencode · jev ────────────────
# Three more observers in the same contract as the two above. They differ in WHAT they can say:
#   vercel   a prepaid credit meter: a BALANCE (decimal text), never a percent window, never summed;
#   opencode a key-per-tier proxy with NO usage or balance endpoint at all: identity + a reachability
#            probe, reported as exactly that (usage.measured stays false, with an honest error);
#   jev      a local usage ledger fed as a cached whitelisted document: counters, no network.
# Consumers render a usage object from these optional fields, no special cases per harness:
#   usage.windows   [{name, used_percent, resets_at, window_minutes, ...}]   (percent windows)
#   usage.credits   {kind:"balance", balance_text, used_text}                (a balance; text, never floats)
#   usage.counters  {kind:"counts", values:{name:int}, period, ...}          (counts over a period)
#   usage.probe     {reachable, http, models, observed_at, key_checked}      (reachability only)
OBSERVED_HARNESSES = ("agy", "vercel", "opencode", "jev")
_NO_LIVE_FILE = lambda harness: os.path.join(store_dir(harness), ".no-live-file")   # observed: nothing to switch
HARNESSES.update({
    "vercel": {"auth_file": _NO_LIVE_FILE, "login": None,
               "live_note": "OBSERVED: AI-gateway keys held in ygg auth's own store (<store>/vercel/<label>.json = "
                            "{\"key\": ...}); reports the credit balance the gateway states. No switching."},
    "opencode": {"auth_file": _NO_LIVE_FILE, "login": None,
                 "live_note": "OBSERVED: zen tier keys held in ygg auth's own store (<store>/opencode/<tier>-<label>.json "
                              "= {\"tier\": \"free|go\", \"key\": ...}); the service states no usage or balance, so only "
                              "identity and a reachability probe are reported. No switching."},
    "jev": {"auth_file": _NO_LIVE_FILE, "login": None,
            "live_note": "OBSERVED: the cached usage-ledger feed ($YGG_JEV_USAGE_VIEW, default ~/.ygg/jev/usage-view.json); "
                         "whitelisted counts only, read locally with no network. No switching."},
})
PROVIDERS.update({"vercel": "vercel", "opencode": "opencode", "jev": "jev"})

OBSERVE_MAX_KEYS = 8             # credential records OPENED (and probes made) per call, per harness
OBSERVE_MAX_LABELS = 256         # admitted labels LISTED per harness; the rest are summarised in one row
OBSERVE_MAX_RECORD_BYTES = 16 * 1024
OBSERVE_OVER_BOUND = "not fetched: over the per-call bound"
OBSERVE_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
OBSERVE_OVERFLOW_LABEL = "+overflow"      # not a legal label, so it can never collide with one
VERCEL_BASE = "https://ai-gateway.vercel.sh"
OPENCODE_BASES = {"free": "https://opencode.ai/zen/v1", "go": "https://opencode.ai/zen/go/v1"}
OPENCODE_CATALOGUE_URL = OPENCODE_BASES["free"] + "/models"   # the router's own request: the free base's public catalogue
OPENCODE_NO_QUOTA = "no quota endpoint exists for this service; reachability probe only"
JEV_SCHEMA = "JEV-USAGE-VIEW/1"
JEV_VIEW_ENV = "YGG_JEV_USAGE_VIEW"


_OVER_BOUND = object()   # a label past the per-call read bound: named, never opened


class _Overflow:
    """Admitted labels past OBSERVE_MAX_LABELS: counted, never listed individually."""
    def __init__(self, n):
        self.n = n


class _StoreEntry:
    """One admitted store label. `label` is the ONLY name that may appear in any output; the file name it came
    from stays private and is offered only as a comparison (`raw_startswith`), never as a value."""
    __slots__ = ("label", "rec", "_raw")

    def __init__(self, label, rec, raw):
        self.label, self.rec, self._raw = label, rec, raw

    def raw_startswith(self, prefix):
        return self._raw.startswith(prefix)


OBSERVE_KEY_RE = re.compile(r"^[\x21-\x7e]{1,512}$")   # printable ASCII, no space: a bearer token, never a header injection


def _public_label(raw, secrets=()):
    """The one admission rule for a label derived from a file name: a name that merely looks like a credential
    (contains a stored key, starts with a key prefix, or is a long mixed-class token) is replaced by
    label-<first 8 hex of sha256(name)> in every output."""
    return "label-" + hashlib.sha256(raw.encode()).hexdigest()[:8] if _credential_shaped(raw, secrets) else raw


def _observed_store(harness):
    """[_StoreEntry], sorted by file name: THE label catalogue every read verb uses. A file name is admitted when it
    is [A-Za-z0-9._-]{1,64}.json and not a dot-file sidecar. At most OBSERVE_MAX_LABELS admitted labels are listed
    (the rest become one `+overflow` entry carrying their count); only the first OBSERVE_MAX_KEYS are OPENED (a
    later label comes back as _OVER_BOUND, never read). An opened record that is too large, unreadable or not an
    object comes back as None. Labels pass through _public_label, with the opened record's key as a secret."""
    d = store_dir(harness)
    try:
        names = sorted(f[:-5] for f in os.listdir(d) if f.endswith(".json") and not f.startswith(".")
                       and OBSERVE_LABEL_RE.match(f[:-5]))
    except OSError:
        return []
    out = []
    for i, raw in enumerate(names[:OBSERVE_MAX_LABELS]):
        if i >= OBSERVE_MAX_KEYS:
            out.append(_StoreEntry(_public_label(raw), _OVER_BOUND, raw))
            continue
        rec = None
        path = os.path.join(d, raw + ".json")
        try:
            st = os.lstat(path)
            if stat.S_ISREG(st.st_mode) and st.st_size <= OBSERVE_MAX_RECORD_BYTES:
                rec = read_json(path)
        except (OSError, ValueError):
            rec = None
        rec = rec if isinstance(rec, dict) else None
        key = rec.get("key") if rec else None
        out.append(_StoreEntry(_public_label(raw, (key,) if isinstance(key, str) and len(key) >= 6 else ()), rec, raw))
    if len(names) > OBSERVE_MAX_LABELS:
        out.append(_StoreEntry(OBSERVE_OVERFLOW_LABEL, _Overflow(len(names) - OBSERVE_MAX_LABELS), OBSERVE_OVERFLOW_LABEL))
    return out


def _observed_bound_row(harness, plan, entry):
    """The row for a label that was listed but not opened (past the read bound, or the overflow summary); None for
    an entry that was opened and is the observer's own business."""
    if isinstance(entry.rec, _Overflow):
        return _observed_key_row(harness, entry.label, plan, _observed_failure(f"label overflow: {entry.rec.n} more"), "unknown")
    if entry.rec is _OVER_BOUND:
        return _observed_key_row(harness, entry.label, plan, _observed_failure(OBSERVE_OVER_BOUND), "unknown")
    return None


def _record_key(rec):
    """The bearer key a record holds, or None. Anything that could not be a token (spaces, control characters,
    non-ASCII) is refused here, so it can neither reach a request header nor be mistaken for a key."""
    k = rec.get("key") if isinstance(rec, dict) else None
    k = k.strip() if isinstance(k, str) else None
    return k if k and OBSERVE_KEY_RE.match(k) else None


def _observed_failure(error):
    """A usage object that carries no reading, only the reason."""
    return _observed_usage([], error=error)


def _observed_key_row(harness, slug, plan, usage, health):
    return {"harness": harness, "slug": slug, "email": None, "plan": plan, "live": False, "role": "native",
            "writer": HOSTNAME, "access_expires_at": None, "refresh_expires_at": None, "auth_health": health,
            "cooling_until": None, "usage": usage}


def _key_health(usage, has_key=True):
    """ok only on a fresh measured reading; a rejected key needs the owner; anything else is unknown."""
    if not has_key or str(usage.get("error") or "").startswith("auth_failed"):
        return "reauthorization_required"
    return "ok" if usage.get("measured") and not usage.get("stale") else "unknown"


_DECIMAL_RE = re.compile(r"^-?\d{1,20}(\.\d{1,20})?$")


def _decimal_text(v):
    """The provider's own decimal text. Exact JSON integers become text; a JSON float has already lost
    its digits and is refused."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        v = str(v)
    return v if isinstance(v, str) and _DECIMAL_RE.match(v) else None


def _vercel_fetch(key):
    status, doc = observer_http("GET", f"{VERCEL_BASE}/v1/credits", {"Authorization": f"Bearer {key}"})
    if status in (401, 403):
        return _observed_failure(f"auth_failed HTTP {status}: the gateway rejected this key")
    if status is None or status >= 300:   # a redirect is refused by the transport, so a 3xx is a failure too
        return _observed_failure(f"HTTP {status}" if status else "unreachable")
    bal, used = (_decimal_text(doc.get(k)) for k in ("balance", "total_used")) if isinstance(doc, dict) else (None, None)
    if bal is None or used is None:
        return _observed_failure("unexpected credits shape")
    usage = _observed_usage([])
    usage.update(measured=True, credits={"kind": "balance", "balance_text": bal, "used_text": used})
    return usage


def observe_vercel(measure=False):
    rows = []
    for e in _observed_store("vercel"):
        row = _observed_bound_row("vercel", "vercel-ai-gateway", e)
        if row is not None:
            rows.append(row)
            continue
        if (key := _record_key(e.rec)) is None:
            usage, health = _observed_failure("no usable key in the stored record"), "reauthorization_required"
        else:
            usage = _observer_cached("vercel", e.label, lambda k=key: _vercel_fetch(k), measure, bind=key)
            health = _key_health(usage)
        rows.append(_observed_key_row("vercel", e.label, "vercel-ai-gateway", usage, health))
    return rows


def _opencode_probe():
    """The router's own request: GET the free base's /models, which is PUBLIC (no credential is sent), expecting
    200 and {"data": [{"id": ...}, ...]}. A good probe is a parsed, non-empty catalogue. It proves the service is
    reachable and says nothing about any key; no usage or balance endpoint exists to ask."""
    status, doc = observer_http("GET", OPENCODE_CATALOGUE_URL)
    if status is None:
        return _observed_failure("unreachable")
    usage = _observed_failure(OPENCODE_NO_QUOTA)
    ids = None
    if 200 <= status < 300 and isinstance(doc, dict) and isinstance(doc.get("data"), list):
        ids = [x["id"] for x in doc["data"] if isinstance(x, dict) and isinstance(x.get("id"), str) and x["id"]]
    usage["probe"] = {"reachable": status < 500, "http": status, "models": None if ids is None else len(ids),
                      "observed_at": usage["observed_at"], "key_checked": False}
    if 200 <= status < 300:
        if not ids:
            usage["error"] = f"unexpected catalogue response; {OPENCODE_NO_QUOTA}"
    else:
        usage["error"] = f"HTTP {status}; {OPENCODE_NO_QUOTA}"
    return usage


def _opencode_probe_ok(usage):
    """Only a probe that returned a parsed, non-empty catalogue is worth keeping as the last good reading; a
    failure, an empty answer or a malformed 2xx must not replace it."""
    probe = usage.get("probe") if isinstance(usage, dict) else None
    return (isinstance(probe, dict) and isinstance(probe.get("http"), int) and 200 <= probe["http"] < 300
            and isinstance(probe.get("models"), int) and probe["models"] >= 1)


def observe_opencode(measure=False):
    rows, memo = [], {}

    def probe():      # one catalogue request per call, however many labels are due
        if "usage" not in memo:
            memo["usage"] = _opencode_probe()
        return {**memo["usage"], "probe": dict(memo["usage"]["probe"])} if "probe" in memo["usage"] else dict(memo["usage"])
    for e in _observed_store("opencode"):
        plan, rec = "opencode", e.rec
        row = _observed_bound_row("opencode", plan, e)
        if row is not None:
            rows.append(row)
            continue
        if rec is None:
            usage, health = _observed_failure("record unreadable, oversize or not an object"), "reauthorization_required"
        else:
            tier = rec.get("tier")
            if not (isinstance(tier, str) and tier in OPENCODE_BASES):
                usage, health = _observed_failure("record has no valid tier (free|go)"), "reauthorization_required"
            elif not e.raw_startswith(tier + "-"):
                usage, health = (_observed_failure(f"record tier does not match its name (expected {tier}-<label>)"),
                                 "reauthorization_required")
            else:
                plan = f"opencode-{tier}"
                key = _record_key(rec)
                if key is None:
                    usage, health = _observed_failure("no usable key in the stored record"), "reauthorization_required"
                else:
                    usage = _observer_cached("opencode", e.label, probe, measure, good=_opencode_probe_ok, bind=f"{tier}\0{key}")
                    if not usage.get("error"):   # a passive row says why there is nothing to measure
                        usage = {**usage, "error": OPENCODE_NO_QUOTA}
                    # the public catalogue never authenticates a key, so this is never "ok" and never a rejection
                    health = "unknown"
        rows.append(_observed_key_row("opencode", e.label, plan, usage, health))
    return rows


class _JevRefused(Exception):
    pass


JEV_MAX_BYTES = 64 * 1024
JEV_MAX_AGE_S = 2 * 3600
JEV_FUTURE_S = 300
JEV_MAX_COUNT = 10 ** 13
JEV_CLASSES = ("2xx", "3xx", "4xx", "5xx", "error")
JEV_PARTIAL_REASONS = frozenset({
    "local_observations_only", "usage_unconfirmed_on_some_successes", "inferred_event_times", "store_absent",
    "store_refused", "raw_events_trimmed_by_retention", "recorded_period_token_completeness_unproven",
    "latency_from_retained_raw_events_only", "shadow_log_successes_only"})
JEV_WINDOW_SCOPES = frozenset({"recorded_period_monthly_aggregate"})
JEV_LATENCY_SCOPES = frozenset({"retained_raw_events"})
_JEV_PERIOD_RE = re.compile(r"^\d{4}-\d{2}(-\d{2})?$")


def _jev_epoch(text):
    if not isinstance(text, str) or len(text) > 40:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _jev_count(v):
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= JEV_MAX_COUNT:
        raise _JevRefused("feed_count_invalid")
    return v


def _jev_enum(v, allowed):
    """A present value must be a string that is a member of `allowed`; None is accepted only where the caller
    says a value may be absent (the list elements never may be)."""
    if v is None:
        return None
    if not isinstance(v, str) or v not in allowed:
        raise _JevRefused("feed_text_invalid")
    return v


def _jev_member(v, allowed):
    if not isinstance(v, str) or v not in allowed:
        raise _JevRefused("feed_text_invalid")
    return v


def _jev_period(v):
    """A calendar period: YYYY-MM, YYYY-MM-DD (both real calendar values) or a UTC instant."""
    if v is None:
        return None
    if not isinstance(v, str):
        raise _JevRefused("feed_text_invalid")
    if _jev_epoch(v) is not None:
        return v
    if _JEV_PERIOD_RE.fullmatch(v):
        try:
            datetime.strptime(v, "%Y-%m-%d" if len(v) == 10 else "%Y-%m")
            return v
        except ValueError:
            pass
    raise _JevRefused("feed_text_invalid")


def _jev_instant(v):
    if v is not None and _jev_epoch(v) is None:
        raise _JevRefused("feed_text_invalid")
    return v


_JEV_MONEY_RE = re.compile(r"^\d{1,16}(\.\d{1,16})?([eE][+-]?\d{1,3})?$")


def _jev_money(v):
    """Non-negative decimal text; nothing Python's float() would merely tolerate (underscores, padding, signs)."""
    if v is None:
        return None
    if not isinstance(v, str) or len(v) > 24 or not _JEV_MONEY_RE.fullmatch(v):
        raise _JevRefused("feed_money_invalid")
    try:
        f = float(v)
    except ValueError:
        raise _JevRefused("feed_money_invalid")
    if not math.isfinite(f):
        raise _JevRefused("feed_money_invalid")
    return v


def _jev_obj(parent, key, reason):
    """An object field: absent or null means empty; anything else present must BE an object. The check is on
    what the producer wrote, before any default is applied (an empty list is not an absent object)."""
    v = parent.get(key)
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise _JevRefused(reason)
    return v


def _jev_reject_constant(name):
    raise _JevRefused("feed_non_finite_number")


def _jev_read(path):
    """One bounded read of a regular file (never a symlink, never a device); the parsed JSON."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise _JevRefused("feed_absent")
    except OSError:
        raise _JevRefused("feed_unreadable")
    if not stat.S_ISREG(st.st_mode):
        raise _JevRefused("feed_not_regular_file")
    if st.st_size > JEV_MAX_BYTES:
        raise _JevRefused("feed_too_large")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        raise _JevRefused("feed_unreadable")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _JevRefused("feed_not_regular_file")
        chunks, total = [], 0
        while total <= JEV_MAX_BYTES:
            chunk = os.read(fd, JEV_MAX_BYTES + 1 - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        raw = b"".join(chunks)
    except OSError:
        raise _JevRefused("feed_unreadable")
    finally:
        os.close(fd)
    if len(raw) > JEV_MAX_BYTES:
        raise _JevRefused("feed_too_large")
    try:
        return json.loads(raw.decode("utf-8"), parse_constant=_jev_reject_constant)
    except _JevRefused:
        raise
    except (ValueError, UnicodeDecodeError):
        raise _JevRefused("feed_not_json")


def _jev_clean(doc, now):
    """The whitelist: every field is a count, an enum or a format; nothing a producer writes as prose
    reaches the document. Returns (generated_epoch, counters) or raises _JevRefused with a named reason."""
    if not isinstance(doc, dict) or doc.get("schema") != JEV_SCHEMA:
        raise _JevRefused("feed_unknown_schema")
    gen = _jev_epoch(doc.get("generated_at_utc"))
    if gen is None:
        raise _JevRefused("feed_time_invalid")
    if gen - now > JEV_FUTURE_S:
        raise _JevRefused("feed_time_in_future")
    if now - gen > JEV_MAX_AGE_S:
        raise _JevRefused("feed_stale")
    t = doc.get("totals")
    if not isinstance(t, dict):
        raise _JevRefused("feed_totals_invalid")
    classes = _jev_obj(t, "http_status_classes", "feed_classes_invalid")
    if not set(classes) <= set(JEV_CLASSES):
        raise _JevRefused("feed_classes_invalid")
    lat, rate = _jev_obj(t, "latency_ms", "feed_totals_invalid"), _jev_obj(t, "rate", "feed_totals_invalid")
    p95 = lat.get("p95")
    # range first: a huge JSON integer is rejected without ever being converted to a float
    if p95 is not None and (isinstance(p95, bool) or not isinstance(p95, (int, float))
                            or not 0 <= p95 <= 3_600_000 or not math.isfinite(p95)):
        raise _JevRefused("feed_latency_invalid")
    w = _jev_obj(doc, "window_utc", "feed_shape_invalid")
    cov = _jev_obj(doc, "coverage", "feed_shape_invalid")
    _jev_obj(doc, "balance", "feed_shape_invalid")      # never rendered; still has to be what it claims to be
    reasons = cov.get("partial_reasons")
    if reasons is None:
        reasons = []
    if not isinstance(reasons, list) or len(reasons) > 16:
        raise _JevRefused("feed_coverage_invalid")
    calls, ok, bad = _jev_count(t.get("calls")), _jev_count(t.get("successes")), _jev_count(t.get("failures"))
    if None in (calls, ok, bad):
        raise _JevRefused("feed_totals_incomplete")      # the producer always states the call triple; absence is not zero
    if ok + bad != calls:
        raise _JevRefused("feed_counts_incoherent")
    values = {"calls": calls, "successes": ok, "failures": bad,
              "input_tokens": _jev_count(t.get("input_tokens")), "output_tokens": _jev_count(t.get("output_tokens"))}
    values.update({f"http_{k}": _jev_count(v) for k, v in classes.items()})
    return gen, {
        "kind": "counts", "values": values,
        "period": {"since": _jev_period(w.get("since")), "until": _jev_period(w.get("until")),
                   "scope": _jev_enum(w.get("scope"), JEV_WINDOW_SCOPES)},
        "latency_ms": {"count": _jev_count(lat.get("count")), "p95": p95, "scope": _jev_enum(lat.get("scope"), JEV_LATENCY_SCOPES)},
        "estimated_cost_text": _jev_money(t.get("estimated_cost_usd")),
        "rate_usd_per_1m_input_text": _jev_money(rate.get("usd_per_1m_input_tokens")),
        "rate_as_of": _jev_instant(rate.get("as_of_utc")),
        # the feed can never claim completeness, and it has no authoritative balance to offer
        "complete": False, "partial_reasons": [_jev_member(r, JEV_PARTIAL_REASONS) for r in reasons]}


def observe_jev(measure=False):
    """A local read: no network, so `measure` changes nothing. No feed means jev is not on this host (no row);
    a feed that fails the whitelist is a row with the named reason and no figures."""
    path = os.environ.get(JEV_VIEW_ENV) or os.path.expanduser("~/.ygg/jev/usage-view.json")
    try:
        gen, counters = _jev_clean(_jev_read(path), time.time())
    except _JevRefused as exc:
        if str(exc) == "feed_absent":
            return []
        usage, health = _observed_failure(str(exc)), "unknown"
    except (RecursionError, OverflowError, ValueError, TypeError):
        usage, health = _observed_failure("feed_shape_invalid"), "unknown"
    else:
        usage = _observed_usage([], observed_at=gen)
        usage.update(measured=True, counters=counters)
        health = "ok"
    return [_observed_key_row("jev", "jev", "jev-usage-ledger", usage, health)]


OBSERVERS.update({"vercel": observe_vercel, "opencode": observe_opencode, "jev": observe_jev})


def local_accounts(harnesses=ACCOUNT_HARNESSES, measure=False):
    rows = []
    harnesses = tuple(dict.fromkeys(harnesses))     # a repeated name is one harness: its store is read once
    for harness in harnesses:
        if harness in OBSERVERS:
            rows.extend(OBSERVERS[harness](measure))
            continue
        live_rec = live_record(harness)
        live_slug = identity_of(live_rec, harness)["slug"] if live_rec is not None else None
        claude_meta = claude_accounts() if harness == "claude" else {}
        try:
            health = read_json(health_path(harness))
        except (OSError, ValueError):
            health = {}
        for slug in stored_slugs(harness):
            _src, rec = local_lineage(harness, slug)
            if rec is None:
                continue
            ident = claude_meta.get(slug) or {} if harness == "claude" else identity_of(rec, harness)
            prov_writer = get_writer(harness, slug)
            role = ("reader" if is_reader_record(rec)
                    else "writer" if prov_writer in (None, HOSTNAME) else "unreconciled")
            h = health.get(slug) if isinstance(health, dict) else None
            rexp = None
            if harness == "claude":
                rms = _num(_claude_oauth(rec).get("refreshTokenExpiresAt"))
                rexp = rms / 1000 if rms and rms > 1e11 else None
            rows.append({
                "harness": harness, "slug": slug, "email": ident.get("email"), "plan": ident.get("plan"),
                "live": slug == live_slug, "role": role,
                "writer": prov_writer or HOSTNAME,
                "access_expires_at": access_expiry(rec), "refresh_expires_at": rexp,
                "auth_health": (h.get("state") if isinstance(h, dict) else None) or "unknown",
                "cooling_until": cooling_until(harness, slug),
                "usage": _account_usage(harness, slug, rec, live_slug, measure)})
            if rows[-1]["auth_health"] == "unknown" and rows[-1]["usage"].get("measured"):
                rows[-1]["auth_health"] = "ok"
    doc = {"schema": ACCOUNTS_SCHEMA, "host": HOSTNAME, "generated_at": time.time(), "accounts": rows}
    sections = _router_policy_section(harnesses)
    if sections:
        doc["harnesses"] = sections
    return doc


def fleet_accounts(harnesses=ACCOUNT_HARNESSES, measure=False):
    """Every host's view merged: one row per account with who holds it, who writes it, who has
    it live, and the freshest reading. A host that cannot be reached is listed, not hidden."""
    script_bytes = _self_bytes()
    harnesses = tuple(dict.fromkeys(harnesses))
    docs = {HOSTNAME: local_accounts(harnesses, measure)}
    hosts = {HOSTNAME: {"reachable": True, "age_s": 0}}
    for host in load_fleet_hosts():
        if host == HOSTNAME:
            continue
        hosts[host] = {"reachable": False, "age_s": None}
        for dest in ssh_dest_candidates(host):
            argv = ["accounts", "--json", "--only", ",".join(harnesses)]
            proc = ssh_script(dest, argv, script_bytes, timeout=60)
            if proc is None or proc.returncode != 0:
                continue
            try:
                doc = json.loads(proc.stdout.decode("utf-8"))
                doc = doc.get("data", doc)
            except ValueError:
                continue
            if isinstance(doc, dict) and doc.get("schema") == ACCOUNTS_SCHEMA:
                remember_ssh_dest(dest)
                docs[host] = doc
                hosts[host] = {"reachable": True, "age_s": max(0, int(time.time() - doc.get("generated_at", time.time())))}
                break
    merged = {}
    for host, doc in docs.items():
        for a in doc.get("accounts", []):
            m = merged.setdefault((a["harness"], a["slug"]), {
                "harness": a["harness"], "slug": a["slug"], "email": a.get("email"), "plan": a.get("plan"),
                "writer": None, "live_on": [], "held_by": {}, "usage": {"measured": False}, "cooling_until": None})
            m["email"] = m["email"] or a.get("email")
            m["plan"] = m["plan"] or a.get("plan")
            m["held_by"][host] = {"role": a["role"], "live": a["live"], "access_expires_at": a.get("access_expires_at"),
                                  "refresh_expires_at": a.get("refresh_expires_at"), "auth_health": a.get("auth_health")}
            if a["live"]:
                m["live_on"].append(host)
            if a["role"] == "writer" and m["writer"] is None:
                m["writer"] = host
            if a.get("cooling_until") and a["cooling_until"] > (m["cooling_until"] or 0):
                m["cooling_until"] = a["cooling_until"]
            u = a.get("usage") or {}
            cur = m["usage"]
            if (u.get("observed_at") or 0) > (cur.get("observed_at") or 0) or (u.get("measured") and not cur.get("measured")):
                m["usage"] = {**u, "from_host": host}
    accounts = sorted(merged.values(), key=lambda m: (m["harness"], m["slug"]))
    for m in accounts:
        states = [h["auth_health"] for h in m["held_by"].values()]
        m["auth_health"] = ("ok" if "ok" in states else "reauthorization_required"
                            if states and all(x == "reauthorization_required" for x in states) else "unknown")
    out = {"schema": FLEET_SCHEMA, "generated_at": time.time(), "hosts": hosts, "accounts": accounts}
    if "codex" in harnesses:   # the newest policy any reachable host holds, and which host that was
        seen = [(host, ((doc.get("harnesses") or {}).get("codex") or {}).get("router_policy")) for host, doc in docs.items()]
        seen = [(h, p) for h, p in seen if isinstance(p, dict) and _router_policy_parse(p) is not None]
        if seen:
            host, pol = max(seen, key=lambda hp: (_router_policy_key(hp[1]), hp[0] == HOSTNAME))
            out["harnesses"] = {"codex": {"router_policy": {**pol, "from_host": host}}}
    return out


def cmd_accounts(args):
    names = list(dict.fromkeys(h for h in (args.only or ",".join(ACCOUNT_HARNESSES)).split(",") if h))
    for h in names:
        require_token_harness(require_harness(h), "accounts", allow=ACCOUNT_HARNESSES)
    if args.fleet:
        return fleet_accounts(tuple(names), measure=args.measure)
    return local_accounts(tuple(names), measure=args.measure)


def cmd_slugs(args):
    """Machine verb for peers: which accounts this host holds (names only), what it has
    forgotten, and when each account last changed here."""
    harness = require_harness(args.harness)
    slugs = stored_slugs(harness)
    return {"harness": harness, "slugs": slugs, "forgotten": load_forgotten(harness),
            "modified": {sl: _slug_mtime(harness, sl) for sl in slugs}}


def cmd_forget(args):
    """Remove an account from the whole fleet (default) or this host only (--local). The stored
    file is moved to `.forgotten/`, never deleted; the live account is refused."""
    harness = require_harness(args.harness)
    require_token_harness(harness, "forget", allow=("codex", "claude"))
    if not args.slug:
        raise AuthError(6, "forget needs <slug>")
    slug = slug_for(args.slug)
    moved = forget_local(harness, slug)
    out = {"harness": harness, "slug": slug, "forgotten_here": True, "stored_file_moved": moved}
    if not args.local:
        out["propagated"] = fleet_propagate(harness, None, extra=("--discover-only",))
    return out


def _usage_cache_file(harness):
    return os.path.join(store_dir(harness), ".usage-cache.json")


def _peer_usage(harness, slug):
    """This host's latest SUCCESSFUL reading of an account, offered to readers with the access
    bundle so a host that has never measured it (or is throttled) still has a recent number."""
    try:
        hit = (read_json(_usage_cache_file(harness)) or {}).get(slug) or {}
    except (OSError, ValueError):
        return None
    snap = hit.get("snap")
    if isinstance(snap, dict) and snap.get("ok") and isinstance(hit.get("at"), (int, float)):
        if harness == "codex":   # offer the credit fields even from a cache written before they existed
            snap = {**snap, **_banked_fields(snap)}
        return {"at": hit["at"], "snap": snap}
    return None


def _merge_peer_usage(harness, slug, usage, writer):
    """Keep a peer's reading only when it is newer than ours; it is evidence, never a replacement
    for measuring (a fresh local reading simply overwrites it)."""
    if not isinstance(usage, dict) or not isinstance(usage.get("snap"), dict) or not usage["snap"].get("ok"):
        return
    at = usage.get("at")
    if not isinstance(at, (int, float)) or at > time.time() + 60:
        return
    path = _usage_cache_file(harness)
    try:
        cache = read_json(path) or {}
    except (OSError, ValueError):
        cache = {}
    if (cache.get(slug) or {}).get("at", 0) >= at:
        return
    cache[slug] = {"at": at, "snap": {**usage["snap"], "from_peer": writer}}
    try:
        atomic_write_json(path, cache)
    except OSError:
        pass


def cmd_access(args):
    """Writer side of a reader's pull. Emits the access bundle on stdout and never the
    refresh grant. Refuses a terminal, so a token cannot land in scrollback or a log."""
    if not args.for_reader:
        raise AuthError(6, "access is a machine verb for readers; pass --for-reader")
    if sys.stdout.isatty():
        raise AuthError(6, "refusing to print access tokens to a terminal")
    harness = require_capable(require_harness(args.harness), "access", "capture")
    if not args.slug:
        raise AuthError(6, "access needs --slug")
    bundle, _refreshed = _writer_access(harness, slug_for(args.slug))
    peer = _peer_usage(harness, slug_for(args.slug))
    if peer:
        bundle = {**bundle, "usage": peer}
    sys.stdout.write(json.dumps(bundle))
    sys.stdout.flush()
    return {"_printed": True}


def cmd_evidence(args):
    harness = require_harness(args.harness)
    if not args.slug:
        raise AuthError(6, "evidence needs --slug")
    return local_evidence(harness, slug_for(args.slug))


def _sign_in_gate(harness, name):
    """Sign-in is the last resort. Refused while any fleet host refreshed this account
    within 30 days, and refused while a host that may hold it cannot be read."""
    if not name:
        raise AuthError(6, "login needs --name <account email>, so the fleet can be checked "
                           "for a live lineage first", {"reason": "name_required"})
    slug = slug_for(name)
    rows = fleet_evidence(harness, slug, _self_bytes())
    epochs = [r["last_refresh_epoch"] for r in rows if r.get("kind") == "writer" and r.get("last_refresh_epoch")]
    if epochs:
        newest = max(epochs)
        age = time.time() - newest
        if age < SIGN_IN_IDLE_FLOOR_S:
            on = [r["host"] for r in rows if r.get("kind") == "writer" and r.get("last_refresh_epoch") == newest]
            raise AuthError(5, f"{slug} is live: refreshed {age / 86400:.1f} days ago on {', '.join(on)}. "
                               "No sign-in. Run `ygg auth sync` to move it here.", {"reason": "lineage_live"})
    unreachable = [r["host"] for r in rows if r.get("kind") == "unreachable"]
    if unreachable:
        raise AuthError(5, f"cannot prove {slug} has no live lineage: unreachable {', '.join(unreachable)}. "
                           "Retry when they answer, or --force (owner).", {"reason": "lineage_unproven"})


def cmd_fetch(args):
    if not args.host or not args.slug:
        raise AuthError(6, "fetch needs <host> <slug>")
    return fetch_remote(args.host, require_capable(require_harness(args.harness), "fetch", "capture"), args.slug,
                        activate=bool(args.activate))


def usage_snapshot(record):
    """One measured rate-limit snapshot for a record. Network per call."""
    tokens = record.get("tokens") if isinstance(record.get("tokens"), dict) else record
    access = tokens.get("access_token") or ""
    if not access:
        return {"ok": False, "error": "no access token in record"}
    req = urllib.request.Request(CODEX_USAGE_URL, headers={
        "Authorization": f"Bearer {access}",
        "ChatGPT-Account-Id": tokens.get("account_id") or "",
        "User-Agent": CODEX_USER_AGENT,
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": f"HTTP {exc.code}", "http_status": exc.code}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"ok": False, "error": type(exc).__name__}

    # HTTP success is not quota evidence: a 200 error object must never read as a measurement (and so must
    # never replace a good reading). The reply is accepted only when it carries a rate_limit object with at
    # least one numeric window; nothing else the provider said is repeated.
    rl = payload.get("rate_limit") if isinstance(payload, dict) else None
    if not isinstance(rl, dict):
        return {"ok": False, "error": CODEX_NO_EVIDENCE}

    def number(v, default=0):
        return v if type(v) in (int, float) and math.isfinite(v) else default

    def window(w):
        if not isinstance(w, dict):
            return None
        return {"used_percent": w.get("used_percent"),
                "window_minutes": round(number(w.get("limit_window_seconds")) / 60),
                "reset_at": w.get("reset_at"),
                "reset_in_minutes": round(number(w.get("reset_after_seconds")) / 60)}

    pw, sw = window(rl.get("primary_window")), window(rl.get("secondary_window"))
    if not any(w is not None and _numeric_percent(w.get("used_percent")) for w in (pw, sw)):
        return {"ok": False, "error": CODEX_NO_EVIDENCE}
    plan_type = _plan_label(payload.get("plan_type"))
    # BANKED = OpenAI granted a rate-limit-reset credit that is still available
    # (owner 2026-09-30: it is the credit, not window fullness — windows are
    # the windows). Paid plans only; free accounts have no reset credits.
    credits = payload.get("reset_credits")
    if not isinstance(credits, dict):
        credits = payload.get("rate_limit_reset_credits")   # the field's earlier name
    gift = _credit_count(credits)
    banked = gift > 0 and plan_type not in ("unknown", "free")
    quota = {"ok": True,
            "email": payload.get("email"),
            "plan_type": plan_type,
            "limit_reached": rl.get("limit_reached") if type(rl.get("limit_reached")) is bool else None,
            "allowed": rl.get("allowed") if type(rl.get("allowed")) is bool else None,
            "primary": pw,
            "secondary": sw,
            "banked": banked,
            "banked_weekly_left": (round(max(0, 100 - sw["used_percent"]))
                                   if sw and type(sw.get("used_percent")) in (int, float) else None),
            "banked_reset_credits": gift,
            "reset_credits": {"available_count": gift}}
    quota["evidence"] = "quota" if _quota_evidence(quota) else "none"
    return quota


def load_assignments():
    if os.path.exists(ASSIGNMENTS_FILE):
        try:
            return read_json(ASSIGNMENTS_FILE) or {}
        except ValueError:
            return {}
    return {}


def save_assignments(a):
    atomic_write_json(ASSIGNMENTS_FILE, a)


def assignment_of(slug):
    """slug -> home host, or None when unassigned (unassigned = any host may hold it)."""
    a = load_assignments().get(slug or "")
    return (a or {}).get("host") if isinstance(a, dict) else None


def push_assignments():
    """Propagate the assignments file to every saved fleet host (deterministic
    only works if every host reads the same table)."""
    hosts = load_fleet_hosts()
    pushed, failed = [], []
    for host in hosts:
        if host == HOSTNAME:
            continue
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host,
             f"mkdir -p {STORE_ROOT} && cat > {ASSIGNMENTS_FILE}.tmp && "
             f"mv {ASSIGNMENTS_FILE}.tmp {ASSIGNMENTS_FILE}"],
            input=(json.dumps(load_assignments(), indent=2) + "\n").encode(),
            capture_output=True, timeout=20)
        (pushed if proc.returncode == 0 else failed).append(host)
    return {"pushed": pushed, "failed": failed}


def cmd_assign(args):
    """Deterministic home assignment: an account lives on ONE host. switch/rotate
    refuse to activate it elsewhere (owner override: --force)."""
    if args.harness in HARNESSES:
        require_capable(args.harness, "assign", "capture")   # an observed harness has no home to assign
    if not args.slug or not args.host:
        raise AuthError(6, "assign needs a slug and a host (or --clear with a slug)")
    a = load_assignments()
    if args.clear:
        a.pop(slug_for(args.slug), None)
    else:
        a[slug_for(args.slug)] = {"host": args.host,
                                  "since": now_rfc3339_nanos(), "by": f"{HOSTNAME}/{os.environ.get('USER','agent')}"}
    with fleet_lock():
        save_assignments(a)
    prop = push_assignments()
    return {"assignments": a, "propagated": prop}


REDEEM_LOCK = ".redeem-locked"


def redeem_gate(slug):
    """A banked reset credit is a one-shot, irreversible grant from the provider: spending it by
    accident cannot be undone. So spending is a human act, and three independent things must all
    hold before a single byte goes to the provider: no lock file in the store, a person at a
    terminal (stdin and stderr both ttys), and the exact phrase typed back. There is no flag,
    environment variable or remote sentence that bypasses any of them. Listing credits and reading
    counts never needs this gate; only the consume call does."""
    if os.path.exists(os.path.join(STORE_ROOT, REDEEM_LOCK)):
        raise AuthError(2, f"redeem is locked: {os.path.join(STORE_ROOT, REDEEM_LOCK)} exists. "
                           "Only the account's owner removes it, deliberately, and only to spend a credit.")
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise AuthError(2, "redeem needs a person at a terminal; it is refused for scripts, agents and remote sentences")
    phrase = f"redeem {slug or 'live'}"
    sys.stderr.write(f"This SPENDS a one-shot banked reset credit and cannot be undone.\nType exactly: {phrase}\n> ")
    sys.stderr.flush()
    if sys.stdin.readline().strip() != phrase:
        raise AuthError(2, "confirmation phrase did not match; nothing was sent")


def cmd_redeem(args):
    redeem_gate(args.slug)
    require_token_harness(require_harness(args.harness), "redeem")

    """Redeem the account's banked rate-limit-reset credit (fresh weekly + 5h).
    The same action as llmproxy's web "use reset" button — explicit call only."""
    harness = require_harness(args.harness)
    live_path = HARNESSES[harness]["auth_file"](harness)
    if args.slug:
        slug = slug_for(args.slug)
        path = os.path.join(store_dir(harness), f"{slug}.json")
        if not os.path.exists(path):
            raise AuthError(6, f"no stored profile {slug!r} for {harness}")
        record = read_json(path)
    elif os.path.exists(live_path):
        record = live_record(harness, required=True)
    else:
        raise AuthError(6, "no live record; pass a slug")
    tokens = record.get("tokens") or record
    headers = {"Authorization": "Bearer " + tokens["access_token"],
               "ChatGPT-Account-Id": tokens.get("account_id", ""),
               "User-Agent": CODEX_USER_AGENT, "Content-Type": "application/json"}
    base = "https://chatgpt.com/backend-api"
    req = urllib.request.Request(base + "/codex/rate-limit-reset-credits?client_version=1.2.0",
                                 headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        credits = [c for c in json.loads(resp.read().decode()).get("credits", [])
                   if c.get("status") == "available"]
    if not credits:
        return {"redeemed": False, "reason": "no available reset credit",
                "slug": args.slug or "(live)"}
    req = urllib.request.Request(
        base + "/codex/rate-limit-reset-credits/consume?client_version=1.2.0",
        data=json.dumps({"redeem_request_id": credits[0]["id"]}).encode(),
        headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        out = json.loads(resp.read().decode())
    return {"redeemed": out.get("code") == "reset",
            "credit": out.get("credit", {}), "slug": args.slug or "(live)"}


def cmd_usage(args):
    require_token_harness(require_harness(args.harness), "usage", allow=("codex", "claude"))

    harness = require_harness(args.harness)
    profiles = stored_profiles(harness)
    targets = []
    if args.slug:
        slug = slug_for(args.slug)
        targets = [p for p in profiles if p["slug"] == slug]
        if not targets:
            raise AuthError(6, f"no stored profile {slug!r} for {harness}")
    else:
        targets = profiles
    out = []
    live_path = HARNESSES[harness]["auth_file"](harness)
    if harness == "claude":
        global _CLAUDE_NET_LEARN
        _CLAUDE_NET_LEARN = True
        with fleet_lock():
            rows = claude_rows(allow_refresh=True, use_cache=False)
        return {"harness": harness, "accounts": [
            {"slug": r["slug"], "live": r["live"], "access_expired": False, "usage": r["usage"],
             "auth_health": r["auth_health"], "cooling_until": r["cooling_until"]}
            for r in rows if not args.slug or r["slug"] == slug_for(args.slug)]}
    live_ident = identity_of(live_record(harness)) if os.path.exists(live_path) else None
    for p in targets:
        record = read_json(p["path"])
        snap = usage_snapshot(record)
        out.append({"slug": p["slug"], "live": bool(live_ident and p["slug"] == live_ident["slug"]),
                    "access_expired": p["expired"], "usage": snap})
    return {"harness": harness, "accounts": out}


def refresh_grant(record):
    """OAuth refresh grant — the same client_id codex itself uses. ROTATES the
    refresh token: the caller MUST persist the returned record immediately."""
    if is_reader_record(record):
        raise AuthError(6, "reader copy: the refresh grant belongs to this account's writer; run `ygg auth sync`",
                        {"reason": "not_writer"})
    tokens = record.get("tokens") if isinstance(record.get("tokens"), dict) else record
    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        raise AuthError(6, "record carries no refresh_token — cannot refresh")
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token", "refresh_token": refresh_token,
        "client_id": CHATGPT_CLIENT_ID,
    }).encode()
    req = urllib.request.Request(f"{CHATGPT_AUTH_BASE}/oauth/token", data=body, headers={
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": CODEX_USER_AGENT,
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            got = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        reason = "refresh_invalid" if exc.code in (400, 401, 403) else "refresh_unavailable"
        raise AuthError(5, f"refresh grant rejected: HTTP {exc.code}", {"reason": reason, "http_status": exc.code})
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise AuthError(5, "refresh grant unavailable", {"reason": "refresh_unavailable"})
    if not isinstance(got, dict):
        raise AuthError(5, 'refresh response is not an object')
    if isinstance(got.get('refresh_token'), str) and got['refresh_token']:
        recovery = json.loads(json.dumps(record))
        container = recovery['tokens'] if isinstance(recovery.get('tokens'), dict) else recovery
        container['refresh_token'] = got['refresh_token']
        if isinstance(got.get('access_token'), str):
            container['access_token'] = got['access_token']
        if isinstance(got.get('id_token'), str):
            container['id_token'] = got['id_token']
        atomic_write_json(os.path.join(store_dir('codex'), '.recovery', record_hash(recovery) + '.json'), recovery)
    if not got.get("access_token"):
        raise AuthError(5, "refresh response missing access_token")
    new = json.loads(json.dumps(record))  # deep copy, verbatim shape preserved
    container = new["tokens"] if "tokens" in new else new
    container["access_token"] = got.get("access_token")
    if got.get("refresh_token"):  # rotation: the old one is dead the moment this returns
        container["refresh_token"] = got["refresh_token"]
    if got.get("id_token"):
        container["id_token"] = got["id_token"]
    if "last_refresh" in new:
        new["last_refresh"] = now_rfc3339_nanos()
    # fresh-P5: the minted grant defines the new expiry — reconcile the
    # persisted top-level expires_at from the response. Retaining the dead
    # token's expiry made the refreshed record read as expired forever.
    if "expires_at" in new:
        got_in = got.get("expires_in")
        if type(got_in) in (int, float) and got_in > 0 and math.isfinite(got_in):
            new["expires_at"] = time.time() + got_in
        else:
            claims = decode_jwt_claims(container.get("access_token") or "")
            if claims.get("exp"):
                new["expires_at"] = claims["exp"]
    return new


def _fleet_host_status(host, script_bytes):
    """One host's status --json, via stdin-executed script (no remote install).
    Returns the parsed payload or an {"error": ...} dict. Self is handled by
    the caller — this always goes over ssh."""
    last = {"error": f"no destination for {host}"}
    for dest in ssh_dest_candidates(host):
        proc = ssh_script(dest, ["status", "--json"], script_bytes)
        if proc is None:
            last = {"error": f"ssh {dest} timed out"}
            continue
        if proc.returncode == 0:
            try:
                parsed = json.loads(proc.stdout.decode("utf-8"))
                remember_ssh_dest(dest)
                return parsed
            except ValueError:
                last = {"error": f"{dest}: unparseable output"}
                continue
        err = proc.stderr.decode("utf-8", "replace").strip()[:120]
        last = {"error": f"ssh {dest}: {err or proc.returncode}"}
    return last


def cmd_fleet(args):
    harness = require_harness(args.harness)
    if args.hosts:
        hosts = [h.strip() for h in args.hosts.split(",") if h.strip()]
        if args.save:
            save_fleet_hosts(hosts)
    else:
        hosts = load_fleet_hosts() or [HOSTNAME]
    script_bytes = open(os.path.abspath(__file__), "rb").read()
    rows = {}
    for host in hosts:
        if host == HOSTNAME:
            rows[host] = cmd_status(type("NS", (), {"harness": harness})())
        else:
            rows[host] = _fleet_host_status(host, script_bytes)
    slugs = []
    for row in rows.values():
        for p in row.get("profiles", []) or []:
            s = p.get("slug")
            if s and s not in slugs:
                slugs.append(s)
    return {"harness": harness, "hosts": hosts, "accounts": slugs, "rows": rows}


def cmd_doctor(args):
    harness = require_harness(args.harness)
    prov = load_provenance(harness)
    findings = []
    hosts_needed = set()
    for slug, entry in prov.items():
        writer = entry.get("writer")
        if not writer or writer in (HOSTNAME, "unknown", "litellm"):
            continue
        hosts_needed.add(writer)
    script_bytes = open(os.path.abspath(__file__), "rb").read()
    remote_prov = {}
    for host in hosts_needed:
        for dest in ssh_dest_candidates(host):
            proc = ssh_script(dest, ["provenance", "--harness", harness, "--json"], script_bytes, timeout=30)
            if proc is not None and proc.returncode == 0:
                try:
                    remote_prov[host] = json.loads(proc.stdout.decode("utf-8"))
                    remember_ssh_dest(dest)
                except ValueError:
                    remote_prov[host] = {"error": "unparseable"}
                break
        else:
            remote_prov[host] = {"error": "unreachable"}

    for slug in sorted(prov):
        entry = prov[slug]
        writer = entry.get("writer")
        if not writer:
            findings.append({"slug": slug, "state": "no-lineage",
                             "note": "no provenance recorded; capture or fetch to stamp it"})
        elif writer == HOSTNAME:
            findings.append({"slug": slug, "state": "writer-here",
                             "note": "this host owns the lineage"})
        elif writer == "litellm":
            findings.append({"slug": slug, "state": "writer-litellm",
                             "note": "lineage rotates inside litellm; re-adopt from its live auth.json, never refresh here"})
        elif writer == "unknown":
            findings.append({"slug": slug, "state": "writer-unknown",
                             "note": "imported without a known writer; treat as dormant"})
        else:
            remote = remote_prov.get(writer) or {}
            if "error" in remote:
                findings.append({"slug": slug, "state": "writer-unreachable", "writer": writer,
                                 "note": f"could not reach {writer}: {remote['error']}"})
            else:
                their_entry = remote.get(slug) or {}
                their_hash = their_entry.get("content_hash")
                my_hash = entry.get("content_hash")
                if their_hash and my_hash:
                    state = "fresh" if their_hash == my_hash else "STALE"
                    note = ("records identical — stamp drift only" if state == "fresh"
                            else f"writer's copy differs — re-fetch from {writer}")
                    findings.append({"slug": slug, "state": state, "writer": writer, "note": note})
                    continue
                theirs = their_entry.get("writer_updated_at") or 0
                mine = entry.get("writer_updated_at") or 0
                if theirs > mine + 1:
                    mins = round((theirs - mine) / 60)
                    findings.append({"slug": slug, "state": "STALE", "writer": writer,
                                     "note": f"writer moved ahead ~{mins}m ago — re-fetch from {writer}"})
                else:
                    findings.append({"slug": slug, "state": "fresh", "writer": writer})
    return {"harness": harness, "host": HOSTNAME, "findings": findings}


def cmd_provenance(args):
    return load_provenance(require_harness(args.harness))


def _litellm_ssh(cmd_argv, stdin_bytes=None, timeout=30):
    """llmproxy transport: direct `ssh llmproxy` first (the wired path), then
    the hostd jump with lxc-attach for hosts without the direct config."""
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", LLMPROXY_SSH_HOST,
           cmd_argv]
    try:
        proc = subprocess.run(cmd, input=stdin_bytes, capture_output=True, timeout=timeout)
        if proc.returncode == 0:
            return proc
    except subprocess.TimeoutExpired:
        proc = None
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", LITELLM_VIA_HOST,
           f"lxc-attach -n {LITELLM_CONTAINER} -- {cmd_argv}"]
    try:
        return subprocess.run(cmd, input=stdin_bytes, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None


def cmd_adopt(args):
    """Dream ACK-447fefa6b4: adopt what the litellm proxy currently holds.
    Its live auth.json is the only place its lineages stay fresh (rotation)."""
    harness = require_capable(require_harness(args.harness), "adopt", "capture")
    proc = _litellm_ssh(f"cat {LITELLM_TOKEN_DIR}/auth.json")
    if proc is None:
        raise AuthError(5, f"ssh {LITELLM_VIA_HOST} → {LITELLM_CONTAINER} timed out")
    if proc.returncode != 0:
        raise AuthError(5, f"litellm read failed: {proc.stderr.decode('utf-8', 'replace').strip()[:160]}")
    try:
        flat = json.loads(proc.stdout.decode("utf-8"))
    except ValueError:
        raise AuthError(5, "litellm auth.json is not valid JSON")
    ident_preview = identity_of(flat)
    slug = slug_for(args.name) if args.name else ident_preview["slug"]
    if not slug:
        raise AuthError(6, "could not identify the litellm account; pass --name")
    record = convert_flat(flat, harness)
    ident = identity_of(record)
    with fleet_lock():
        atomic_write_json(os.path.join(store_dir(harness), f"{slug}.json"), record)
    stamp_provenance(harness, slug, record=record, writer="litellm", source="adopt",
                     writer_updated_at=time.time())
    return {"adopted": slug, "identity": {k: v for k, v in ident.items() if k != "slug"},
            "from": f"{LITELLM_VIA_HOST}:{LITELLM_CONTAINER}"}


def convert_flat(flat, harness):
    """Flat litellm record → the harness's own nested shape (verbatim codecs)."""
    if not isinstance(flat, dict) or not all(k in flat for k in ("access_token", "refresh_token", "id_token")):
        raise AuthError(6, "not a flat litellm auth record (need access_token, refresh_token, id_token)")
    if "tokens" in flat:
        raise AuthError(6, "record already carries a tokens block — import the flat prototype format, or use `capture`")
    return {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": flat["id_token"],
            "access_token": flat["access_token"],
            "refresh_token": flat["refresh_token"],
            "account_id": flat.get("account_id") or identity_of(flat).get("account_id") or "none",
        },
        "last_refresh": now_rfc3339_nanos(),
    }


def cmd_litellm_switch(args):
    """Push a stored profile INTO litellm (reverse of adopt), then restart its
    stack and verify health — the prototype's restart_litellm_stack, productized.
    ⚠ after this, litellm owns the lineage: refreshes there will orphan the
    fleet's copies (re-adopt to re-sync)."""
    harness = require_capable(require_harness(args.harness), "litellm-switch", "capture")
    if not args.slug:
        raise AuthError(6, "litellm-switch needs a profile slug")
    slug = slug_for(args.slug)
    store_file = os.path.join(store_dir(harness), f"{slug}.json")
    if not os.path.exists(store_file):
        raise AuthError(6, f"no stored profile {slug!r} for {harness}")
    nested = read_json(store_file)
    tokens = nested.get("tokens") or nested
    flat = {
        "access_token": tokens.get("access_token"),
        "refresh_token": tokens.get("refresh_token"),
        "id_token": tokens.get("id_token"),
        "account_id": tokens.get("account_id"),
        "expires_at": (identity_of(nested).get("expires_at") or 0),
    }
    payload = (json.dumps(flat, indent=2) + "\n").encode()
    writer = _litellm_ssh(f"sh -c 'cat > {LITELLM_TOKEN_DIR}/auth.json.tmp && "
                          f"mv {LITELLM_TOKEN_DIR}/auth.json.tmp {LITELLM_TOKEN_DIR}/auth.json && "
                          f"chmod 600 {LITELLM_TOKEN_DIR}/auth.json'",
                          stdin_bytes=payload, timeout=30)
    if writer is None or writer.returncode != 0:
        err = writer.stderr.decode("utf-8", "replace").strip()[:160] if writer else "timed out"
        raise AuthError(5, f"writing litellm auth.json failed: {err}")
    snap = _litellm_ssh(f"sh -c 'cp {LITELLM_TOKEN_DIR}/auth.json {LITELLM_TOKEN_DIR}/auth_{slug}.json'")
    restart = _litellm_ssh(f"systemctl restart {LLMPROXY_SERVICE}", timeout=60)
    if restart is None or restart.returncode != 0:
        raise AuthError(5, "llmproxy auth written but the service restart failed — check "
                           f"{LLMPROXY_SERVICE} on {LLMPROXY_SSH_HOST}")
    healthy = False
    for _ in range(6):
        time.sleep(2)
        probe = _litellm_ssh("python3 -c \"import urllib.request;print(urllib.request.urlopen("
                             "'http://127.0.0.1:4000/health',timeout=5).status)\"",
                             timeout=20)
        if probe is not None and probe.returncode == 0 and b"200" in probe.stdout:
            healthy = True
            break
    stamp_provenance(harness, slug, writer="litellm", source="litellm-switch",
                     writer_updated_at=time.time())
    return {"litellm_switched": slug, "healthy": healthy, "note": "litellm owns this lineage now; re-adopt after its refreshes"}




def cmd_give(args):
    """Export a stored profile VERBATIM to an authorized consumer host over
    ssh (owner 2026-10-25: llmproxy is INTERNAL — yggterm carries no llmproxy
    config knowledge; ygg-auth hands the auth to `ssh llmproxy`, and the
    llmproxy project picks it up inside its own container). The copy lands at
    <host>:~/.yggterm/auth-given/<harness>/<slug>.json (0600) unless --dest;
    provenance records the give. The consumer owns what happens next."""
    harness = require_capable(require_harness(args.harness), "give", "capture")
    if harness == "claude":
        raise AuthError(6, "give would export the refresh grant; claude hosts pull an access-only copy with `sync` instead")
    if not args.host or not args.slug:
        raise AuthError(6, "give needs <host> <slug>")
    slug = slug_for(args.slug)
    store_file = os.path.join(store_dir(harness), f"{slug}.json")
    if not os.path.exists(store_file):
        raise AuthError(6, f"no stored profile {slug!r} for {harness}")
    record = read_json(store_file)
    dest = args.dest or f"~/.yggterm/auth-given/{harness}/{slug}.json"
    payload = (json.dumps(record, indent=2) + "\n").encode()
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", args.host,
           f"mkdir -p ~/.yggterm/auth-given/{harness} && "
           f"chmod 700 ~/.yggterm/auth-given ~/.yggterm/auth-given/{harness} 2>/dev/null; "
           f"cat > {dest}.tmp && chmod 600 {dest}.tmp && mv {dest}.tmp {dest}"]
    proc = subprocess.run(cmd, input=payload, capture_output=True, timeout=30)
    if proc.returncode != 0:
        raise AuthError(5, f"give to {args.host} failed: {proc.stderr.decode('utf-8', 'replace').strip()[:160]}")
    stamp_provenance(harness, slug, record=record, writer=HOSTNAME, source="give",
                     given_to=args.host, writer_updated_at=time.time())
    return {"gave": slug, "harness": harness, "to": args.host, "dest": dest}


def refresh_profile(harness, slug, record):
    if harness == "claude":
        try:
            return claude_refresh_grant(record)
        except AuthError as exc:
            if exc.details.get("reason") == "refresh_invalid" and slug:
                try:
                    record_failure("claude", slug, "refresh_invalid")
                except (OSError, ValueError):
                    pass   # a live-only lineage has no stored file to annotate
            raise
    try:
        fresh = refresh_grant(record)
    except AuthError as exc:
        if exc.details.get("reason") == "refresh_invalid" and slug:
            record_failure(harness, slug, "refresh_invalid")
        raise
    return fresh


def cmd_refresh(args):

    require_token_harness(require_harness(args.harness), "refresh", allow=("codex", "claude"))

    harness = require_harness(args.harness)
    live_path = HARNESSES[harness]["auth_file"](harness)
    if harness == "claude":
        # Only the WRITER's stored, non-live profile is refreshed from here (`sync` does the
        # fleet-aware version); the live grant belongs to the running CLI.
        if not args.slug:
            raise AuthError(6, "claude: the live grant is refreshed by the CLI itself; name a stored slug")
        slug = slug_for(args.slug)
        with fleet_lock():
            if slug == active_slug("claude"):
                raise AuthError(5, f"{slug} is the live account; the CLI refreshes its own grant")
            if not os.path.exists(os.path.join(store_dir("claude"), slug + ".json")):
                raise AuthError(6, f"no stored profile {slug!r} for claude")
            if is_reader_record(read_json(os.path.join(store_dir("claude"), slug + ".json"))):
                raise AuthError(5, f"{slug} is a reader copy here; its writer refreshes it. Run `ygg auth sync --harness claude`")
            claude_refresh_stored(slug)
        return {"refreshed": slug, "persisted": "store"}
    with fleet_lock():
        if args.slug:
            slug = slug_for(args.slug)
            store_file = os.path.join(store_dir(harness), f"{slug}.json")
            if not os.path.exists(store_file):
                raise AuthError(6, f"no stored profile {slug!r} for {harness}")
            writer = get_writer(harness, slug)
            if (writer and writer != HOSTNAME and writer != "unknown"
                    and not args.force):
                raise AuthError(
                    5, f"{slug}'s lineage is owned by {writer} (single-writer law, "
                       f"SKILL.md §3f) — refresh there, or re-fetch from {writer}; "
                       f"--force overrides")
            record = read_json(store_file)
            fresh = refresh_profile(harness, slug, record)
            atomic_write_json(store_file, fresh)
            stamp_provenance(harness, slug, record=fresh, source="refresh",
                             writer_updated_at=time.time())
            out = {"refreshed": slug, "persisted": "store"}
            live_ident = identity_of(live_record(harness)) if os.path.exists(live_path) else None
            if live_ident and live_ident["slug"] == slug:
                atomic_write_json(live_path, fresh)
                out["persisted"] = "store+live"
            return out
        record = live_record(harness, required=True)
        slug = active_slug(harness, record)
        writer = get_writer(harness, slug) if slug else None
        if writer not in (None, "unknown", HOSTNAME) and not args.force:
            raise AuthError(5, "live lineage owned by another writer; refresh there")
        if slug:
            capture(harness, name=slug, lock_held=True)
        fresh = refresh_profile(harness, slug, record)
        ident = identity_of(fresh)
        out = {"refreshed": ident["slug"] or "live", "persisted": "live"}
        atomic_write_json(live_path, fresh)
        if ident["slug"]:
            atomic_write_json(os.path.join(store_dir(harness), f"{ident['slug']}.json"), fresh)
            stamp_provenance(harness, ident["slug"], record=fresh, source="refresh",
                             writer_updated_at=time.time())
            out["persisted"] = "live+store"
        return out


def render_table(status):
    lines = []
    live = status["live"]
    if live:
        state = ("EXPIRED" if live["expired"] else
                 "clock current" if live.get("expires_at") else "expiry unknown")
        lines.append(f"live: {live['email']} ({live['plan']}) account {live['account_id']} — {state}")
    else:
        lines.append("live: (no auth file — run `login` or `switch`)")
    lines.append(f"native auth health: {status.get('native_health', 'unknown')}; quota: unmeasured")
    if status["profiles"]:
        lines.append("profiles:")
        for p in status["profiles"]:
            marks = []
            if p["live"]:
                marks.append("←live")
            elif p.get("cooldown_minutes_left"):
                marks.append(f"cooling {p['cooldown_minutes_left']}m")
            if p["expired"]:
                marks.append("EXPIRED")
            elif not p.get("expires_at"):
                marks.append("expiry unknown")
            marks.append("health " + ((p.get("auth_health") or {}).get("state") or "unknown"))
            suffix = ("  " + " ".join(marks)) if marks else ""
            lines.append(f"  {p['slug']:<40} {p.get('plan', 'unknown'):<10}{suffix}")
    else:
        lines.append("profiles: (none stored — `capture` the current account or `login` a new one)")
    return "\n".join(lines)


def render_fields(value, indent=0):
    """Readable metadata, using the same sanitized result as --json."""
    pad = " " * indent
    def scalar(item):
        if item is None:
            return "unknown"
        if isinstance(item, bool):
            return "yes" if item else "no"
        return str(item)
    lines = []
    if isinstance(value, dict):
        for key, item in value.items():
            label = str(key).replace("_", " ")
            if isinstance(item, (dict, list)) and item:
                lines.append(f"{pad}{label}:")
                lines.extend(render_fields(item, indent + 2))
            else:
                text = "none" if isinstance(item, (dict, list)) else scalar(item)
                lines.append(f"{pad}{label}: {text}")
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                lines.extend(render_fields(item, indent + 2))
                lines.append("")
            else:
                lines.append(f"{pad}- {scalar(item)}")
    else:
        lines.append(pad + scalar(value))
    return lines


# ── Claude adapter (owner request 2026-12-03) ───────────────────────────────
# Claude subscriptions rotate like codex ones, with three differences that
# shape everything below:
#   1. The credential record carries NO email. Identity comes from a sidecar
#      (`.accounts.json`, learned once from Anthropic's profile endpoint, or
#      from the CLI's own ~/.claude.json oauthAccount block for the live
#      record), never from the token.
#   2. Refresh tokens rotate, so a second copy of one is a second writer. The
#      codex lineage law applies unchanged: ONE writer host per account holds
#      the refresh grant and refreshes it; every other host holds a READER copy
#      (the access token plus a sentinel where the refresh token was) pulled
#      over ssh by `sync`. No host signs in twice, `sync` installs any account
#      another host holds, and a re-login anywhere is pushed to every host at
#      once (the newest grant wins and the old writer is demoted to a reader).
#   3. Access tokens live 8 hours, not days, so the windows are shorter than
#      codex's: the writer refreshes when under 3h is left, a reader pulls when
#      under 3h is left, and an unreachable peer does not hold a refresh (a
#      sleeping laptop must not freeze the fleet). A reader whose writer stays
#      away for the last 3h of its token needs the writer to return, or a login.
# Switching also swaps the `oauthAccount` block in ~/.claude.json so the CLI's
# own display and org context follow the credential.
CLAUDE_CLIENT_ID = os.environ.get("CLAUDE_CODE_OAUTH_CLIENT_ID") or "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
CLAUDE_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLAUDE_AUTHORIZE_URL = "https://claude.ai/oauth/authorize"
CLAUDE_REDIRECT_URI = "https://platform.claude.com/oauth/code/callback"
CLAUDE_API_BASE = "https://api.anthropic.com"
CLAUDE_BETA = "oauth-2025-04-20"
CLAUDE_USER_AGENT = "claude-cli/2.1.335 (external, cli)"
CLAUDE_LOGIN_SCOPES = ("user:file_upload user:inference user:mcp_servers user:plugins "
                       "user:privacy_consents:write user:profile user:sessions:claude_code")
CLAUDE_USAGE_TTL_S = 60
CLAUDE_ACCESS_LIFETIME_S = 8 * 3600     # an access token lives 8h, so issue time = expiry - 8h
CLAUDE_REFRESH_AHEAD_S = 3 * 3600       # the writer refreshes once less than this is left
CLAUDE_PULL_AHEAD_S = 3 * 3600          # a reader pulls once less than this is left
CLAUDE_DISCOVERY_EVERY_S = 1800         # how often hosts compare rosters and writers
CLAUDE_AUTOSWITCH_THRESHOLD = 98.0     # a window at/over this % counts as exhausted
CLAUDE_AUTOSWITCH_MIN_HEADROOM = 5.0   # target must be at least this far below the threshold
CLAUDE_AUTOSWITCH_HOLD_S = 600         # never flip twice inside this window
# Where `publish` sends the usage feed. Nothing about the destination lives in this file:
# it comes from the environment (LLMPROXY_URL / LLMPROXY_API_KEY) or from a per-host
# 0600 file <store root>/llmproxy.json  {"url": "...", "key": "..."}.
_CLAUDE_NET_LEARN = False   # verbs that may spend one profile call to learn an unknown identity


def claude_json_path():
    home = os.environ.get("CLAUDE_CONFIG_DIR")
    return os.path.join(home, ".claude.json") if home else os.path.expanduser("~/.claude.json")


def _claude_oauth(record):
    oauth = record.get("claudeAiOauth") if isinstance(record, dict) else None
    return oauth if isinstance(oauth, dict) else {}


def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def claude_access_expired(record, skew_s=60):
    exp = _num(_claude_oauth(record).get("expiresAt"))
    return exp is not None and exp < (time.time() + skew_s) * 1000


def claude_family(record):
    value = _num(_claude_oauth(record).get("refreshTokenExpiresAt"))
    return str(int(value)) if value is not None else None


def claude_http(method, url, access=None, body=None, timeout=15):
    """(status, parsed-json-or-None). Never raises, never echoes bodies."""
    headers = {"User-Agent": CLAUDE_USER_AGENT, "Accept": "application/json"}
    if access:
        headers["Authorization"] = f"Bearer {access}"
        headers["anthropic-beta"] = CLAUDE_BETA
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"null")
        except (ValueError, OSError):
            return exc.code, None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, {"error": type(exc).__name__}


# -- identity sidecar ---------------------------------------------------------
def claude_accounts_path():
    return os.path.join(store_dir("claude"), ".accounts.json")


def claude_accounts():
    try:
        doc = read_json(claude_accounts_path())
    except (OSError, ValueError):
        return {}
    accounts = doc.get("accounts") if isinstance(doc, dict) else None
    return accounts if isinstance(accounts, dict) else {}


def claude_save_account(slug, **fields):
    accounts = claude_accounts()
    entry = dict(accounts.get(slug) or {})
    families = list(entry.get("families") or [])
    for fam in fields.pop("families", None) or []:
        if fam and fam not in families:
            families.append(fam)
    entry.update({k: v for k, v in fields.items() if v is not None})
    entry["families"] = families[-8:]
    accounts[slug] = entry
    atomic_write_json(claude_accounts_path(), {"version": 1, "accounts": accounts})
    return entry


def claude_lookup(record):
    oauth = _claude_oauth(record)
    uuid, fam = oauth.get("accountUuid"), claude_family(record)
    for slug, entry in claude_accounts().items():
        if uuid and entry.get("account_uuid") == uuid:
            return slug, entry
        if fam and fam in (entry.get("families") or []):
            return slug, entry
    return None, None


def claude_json_oauth_account():
    try:
        doc = read_json(claude_json_path())
    except (OSError, ValueError):
        return None
    block = doc.get("oauthAccount") if isinstance(doc, dict) else None
    return block if isinstance(block, dict) and block.get("emailAddress") else None


def _is_live_record(record):
    live = live_record("claude") if os.path.exists(HARNESSES["claude"]["auth_file"]("claude")) else None
    if not live:
        return False
    a, b = _claude_oauth(live), _claude_oauth(record)
    return bool(a.get("refreshToken")) and a.get("refreshToken") == b.get("refreshToken") \
        or bool(a.get("accessToken")) and a.get("accessToken") == b.get("accessToken")


def claude_fetch_profile(record):
    access = _claude_oauth(record).get("accessToken")
    if not access or claude_access_expired(record):
        return None
    status, doc = claude_http("GET", f"{CLAUDE_API_BASE}/api/oauth/profile", access)
    if status != 200 or not isinstance(doc, dict):
        return None
    acct, org = doc.get("account") or {}, doc.get("organization") or {}
    if not acct.get("email"):
        return None
    plan = "max" if acct.get("has_claude_max") else "pro" if acct.get("has_claude_pro") else (
        str(org.get("organization_type") or "unknown").replace("claude_", ""))
    return {"email": acct["email"], "account_uuid": acct.get("uuid"), "organization_uuid": org.get("uuid"),
            "plan": plan, "display_name": acct.get("display_name"), "full_name": acct.get("full_name"),
            "organization_name": org.get("name"), "organization_type": org.get("organization_type"),
            "billing_type": org.get("billing_type"), "rate_limit_tier": org.get("rate_limit_tier"),
            "has_extra_usage": org.get("has_extra_usage_enabled"),
            "account_created_at": acct.get("created_at"),
            "subscription_created_at": org.get("subscription_created_at")}


def _oauth_account_block(profile):
    """The ~/.claude.json oauthAccount block for a profile. profileFetchedAt is
    deliberately omitted so the CLI re-fetches its own copy when it next wants it."""
    block = {"accountUuid": profile.get("account_uuid"), "emailAddress": profile.get("email"),
             "organizationUuid": profile.get("organization_uuid"),
             "hasExtraUsageEnabled": bool(profile.get("has_extra_usage")),
             "billingType": profile.get("billing_type"),
             "accountCreatedAt": profile.get("account_created_at"),
             "subscriptionCreatedAt": profile.get("subscription_created_at"),
             "displayName": profile.get("display_name"), "fullName": profile.get("full_name"),
             "organizationName": profile.get("organization_name"),
             "organizationType": profile.get("organization_type"),
             "organizationRateLimitTier": profile.get("rate_limit_tier")}
    return {k: v for k, v in block.items() if v is not None}


def claude_learn(record, live=None):
    """Teach the sidecar who a record belongs to. Returns (slug, entry) or None.
    Order: the CLI's own oauthAccount block (live record only, no network),
    then one profile call. Never guesses."""
    oauth = _claude_oauth(record)
    live = _is_live_record(record) if live is None else live
    block = claude_json_oauth_account() if live else None
    if block and oauth.get("accountUuid") and block.get("accountUuid") != oauth.get("accountUuid"):
        block = None   # the CLI file describes some other account; do not trust it
    profile = None
    if not block:
        if not _CLAUDE_NET_LEARN:
            return None
        profile = claude_fetch_profile(record)
        if not profile:
            return None
        email = profile["email"]
    else:
        email = block["emailAddress"]
    slug = slug_for(email)
    existing = claude_accounts().get(slug) or {}
    fields = dict(email=email, plan=(profile or {}).get("plan") or oauth.get("subscriptionType")
                  or existing.get("plan"),
                  account_uuid=(profile or {}).get("account_uuid") or block and block.get("accountUuid")
                  or oauth.get("accountUuid"),
                  organization_uuid=(profile or {}).get("organization_uuid") or block and block.get("organizationUuid")
                  or oauth.get("organizationUuid"),
                  rate_limit_tier=oauth.get("rateLimitTier"),
                  display_name=(profile or {}).get("display_name") or block and block.get("displayName"),
                  oauth_account=(_oauth_account_block(profile) if profile else block),
                  families=[claude_family(record)], learned_at=time.time())
    return slug, claude_save_account(slug, **fields)


def claude_identity(record):
    oauth = _claude_oauth(record)
    slug, entry = claude_lookup(record)
    if slug is None:
        learned = claude_learn(record)
        slug, entry = learned if learned else (None, None)
    exp, rexp = _num(oauth.get("expiresAt")), _num(oauth.get("refreshTokenExpiresAt"))
    now_ms = time.time() * 1000
    access_expired = exp is not None and exp < now_ms
    expired = (rexp is not None and rexp < now_ms) or (access_expired and not oauth.get("refreshToken"))
    entry = entry or {}
    return {"slug": slug, "email": entry.get("email") or "unknown",
            "plan": entry.get("plan") or oauth.get("subscriptionType") or "unknown",
            "account_id": entry.get("account_uuid") or oauth.get("accountUuid") or "none",
            "expires_at": exp / 1000 if exp is not None else None, "expired": expired,
            "access_expired": access_expired,
            "refresh_expires_at": rexp / 1000 if rexp is not None else None}


def claude_apply_account(slug):
    """Point ~/.claude.json's oauthAccount at the account now holding the
    credential. Read-modify-write with an mtime guard (the CLI rewrites this
    file often); mode preserved; NEVER chmods the containing directory."""
    entry = claude_accounts().get(slug) or {}
    block = entry.get("oauth_account")
    path = claude_json_path()
    if not block or not os.path.exists(path):
        return {"claude_json": "skipped", "reason": "no account block" if not block else "no file"}
    for _ in range(4):
        before = os.stat(path)
        try:
            doc = read_json(path)
        except (OSError, ValueError):
            return {"claude_json": "skipped", "reason": "unreadable"}
        if not isinstance(doc, dict):
            return {"claude_json": "skipped", "reason": "not an object"}
        doc["oauthAccount"] = block
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-claude-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(doc, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, stat.S_IMODE(before.st_mode))
            if os.stat(path).st_mtime_ns != before.st_mtime_ns:
                continue   # the CLI wrote meanwhile; redo from fresh bytes
            os.replace(tmp, path)
            return {"claude_json": "updated", "account": slug}
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    return {"claude_json": "skipped", "reason": "file kept changing"}


# -- usage / measurement ------------------------------------------------------
def _iso_epoch(text):
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def claude_usage_snapshot(record, identity=None):
    """Normalised like the codex snapshot: primary = 5-hour window, secondary = 7-day."""
    access = _claude_oauth(record).get("accessToken")
    if not access:
        return {"ok": False, "error": "no access token in record"}
    if claude_access_expired(record):
        return {"ok": False, "access_expired": True,
                "error": "access token expired; measurable once its holder refreshes"}
    # The usage endpoint throttles with a bare 429 (Retry-After: 0) when several
    # callers share an account; a short backoff almost always clears it.
    for delay in (0, 1.5, 4.0):
        time.sleep(delay)
        status, doc = claude_http("GET", f"{CLAUDE_API_BASE}/api/oauth/usage", access)
        if status != 429:
            break
    if status is None:
        return {"ok": False, "error": (doc or {}).get("error", "unavailable")}
    if status != 200 or not isinstance(doc, dict):
        return {"ok": False, "error": f"HTTP {status}", "http_status": status}
    now = time.time()

    def window(key, minutes):
        w = doc.get(key)
        if not isinstance(w, dict):
            return None
        used = _num(w.get("utilization_precise"))
        used = used if used is not None else _num(w.get("utilization"))
        if used is None:
            return None
        reset = _iso_epoch(w.get("resets_at")) if w.get("resets_at") else None
        return {"used_percent": used, "window_minutes": minutes, "reset_at": reset,
                "reset_in_minutes": max(0, round((reset - now) / 60)) if reset else None}

    primary, secondary = window("five_hour", 300), window("seven_day", 10080)
    snap = {"ok": True, "observed_at": now, "plan_type": (identity or {}).get("plan"),
            "primary": primary, "secondary": secondary,
            "seven_day_opus": window("seven_day_opus", 10080),
            "seven_day_sonnet": window("seven_day_sonnet", 10080),
            "extra_usage_enabled": bool((doc.get("extra_usage") or {}).get("is_enabled"))}
    walls = [w for w in (primary, secondary) if w]
    snap["limit_reached"] = any(w["used_percent"] >= 100 for w in walls) if walls else None
    snap["allowed"] = (not snap["limit_reached"]) if walls else None
    snap["evidence"] = "quota" if walls else "none"
    return snap


def _claude_usage_cache():
    try:
        doc = read_json(os.path.join(store_dir("claude"), ".usage-cache.json"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def claude_refresh_grant(record):
    """OAuth refresh grant. ROTATES the refresh token; the caller must persist
    the returned record at once. A recovery copy is written first."""
    oauth = _claude_oauth(record)
    if not oauth.get("refreshToken"):
        raise AuthError(6, "record carries no refreshToken — cannot refresh")
    status, doc = claude_http("POST", CLAUDE_TOKEN_URL, None, {
        "grant_type": "refresh_token", "refresh_token": oauth["refreshToken"], "client_id": CLAUDE_CLIENT_ID})
    if status is None:
        raise AuthError(5, "refresh grant unavailable", {"reason": "refresh_unavailable"})
    if status != 200 or not isinstance(doc, dict) or not doc.get("access_token"):
        reason = "refresh_invalid" if status in (400, 401, 403) else "refresh_unavailable"
        raise AuthError(5, f"refresh grant rejected: HTTP {status}", {"reason": reason, "http_status": status})
    new = json.loads(json.dumps(record))
    out = new["claudeAiOauth"]
    out["accessToken"] = doc["access_token"]
    if doc.get("refresh_token"):
        out["refreshToken"] = doc["refresh_token"]
    expires_in = _num(doc.get("expires_in"))
    if expires_in:
        out["expiresAt"] = int((time.time() + expires_in) * 1000)
    atomic_write_json(os.path.join(store_dir("claude"), ".recovery", record_hash(new) + ".json"), new)
    return new


def claude_refresh_stored(slug):
    """Refresh a STORED, non-live profile this host WRITES, in place. Caller holds the lock."""
    path = os.path.join(store_dir("claude"), f"{slug}.json")
    record = read_json(path)
    try:
        fresh = claude_refresh_grant(record)
    except AuthError as exc:
        if exc.details.get("reason") == "refresh_invalid":
            record_failure("claude", slug, "refresh_invalid")
        raise
    atomic_write_json(path, fresh)
    stamp_provenance("claude", slug, record=fresh, writer=HOSTNAME, source="refresh",
                     writer_updated_at=time.time())
    recovery = os.path.join(store_dir("claude"), ".recovery", record_hash(fresh) + ".json")
    if os.path.exists(recovery):
        os.unlink(recovery)
    return fresh


def claude_measure(slug, live_slug, allow_refresh=True, use_cache=True):
    """One measured snapshot for a profile, cached CLAUDE_USAGE_TTL_S seconds.
    The LIVE account is measured from the live file and is never refreshed from
    here (the CLI owns that grant). A stored profile with a stale access token
    is refreshed first when allowed. A failed measurement keeps `last_known`."""
    cache = _claude_usage_cache()
    hit = cache.get(slug) or {}
    snap_hit = hit.get("snap")
    if use_cache and snap_hit and snap_hit.get("ok") and time.time() - hit.get("at", 0) < CLAUDE_USAGE_TTL_S:
        return {**snap_hit, "cached": True}
    is_live = slug == live_slug
    try:
        record = live_record("claude") if is_live else read_json(os.path.join(store_dir("claude"), f"{slug}.json"))
        if record is None:
            return {"ok": False, "error": "no record"}
        if not is_live and claude_access_expired(record):
            if is_reader_record(record):
                raise AuthError(5, f"access expired; waiting for {get_writer('claude', slug) or 'the writer'} to sync",
                                {"reason": "reader_expired"})
            if allow_refresh and not claude_expired_refresh(record):
                record = claude_refresh_stored(slug)
        snap = claude_usage_snapshot(record, claude_identity(record))
    except AuthError as exc:
        snap = {"ok": False, "error": str(exc), **{k: v for k, v in exc.details.items() if k == "reason"}}
    except (OSError, ValueError):
        snap = {"ok": False, "error": "unreadable record"}
    if snap.get("ok"):
        cache[slug] = {"at": time.time(), "snap": snap}
        try:
            atomic_write_json(os.path.join(store_dir("claude"), ".usage-cache.json"), cache)
        except OSError:
            pass
        return snap
    if snap_hit and snap_hit.get("ok"):
        snap["last_known"] = {"observed_at": snap_hit.get("observed_at"), "primary": snap_hit.get("primary"),
                              "secondary": snap_hit.get("secondary")}
        # An exhausted window cannot drop before its reset, so a throttled or
        # briefly unreachable meter must not hide a wall we already measured:
        # carry it forward (flagged stale) until that window resets.
        now = time.time()
        walls = [w for w in (snap_hit.get("primary"), snap_hit.get("secondary")) if w]
        if any(w["used_percent"] >= 100 and (w.get("reset_at") or 0) > now for w in walls):
            return {**snap_hit, "stale": True, "stale_reason": snap.get("error"), "cached": True}
    if snap.get("http_status") == 429:
        snap["rate_limited"] = True
    return snap


def claude_expired_refresh(record):
    rexp = _num(_claude_oauth(record).get("refreshTokenExpiresAt"))
    return rexp is not None and rexp < time.time() * 1000


def claude_rows(allow_refresh=True, use_cache=True):
    """One row per stored profile (+ the live account if unstored): the single
    view `usage`, `autoswitch`, `publish` all read."""
    live_rec = live_record("claude")
    live_ident = claude_identity(live_rec) if live_rec else None
    live_slug = active_slug("claude", live_rec) if live_rec else None
    profiles = {p["slug"]: p for p in stored_profiles("claude") if not p.get("unreadable")}
    if live_slug and live_slug not in profiles and live_rec is not None:
        profiles[live_slug] = {"slug": live_slug, **(live_ident or {}), "unstored": True}
    rows = []
    for slug, p in sorted(profiles.items()):
        is_live = slug == live_slug
        entry = claude_accounts().get(slug) or {}
        if p.get("unstored"):
            ident = live_ident
        else:
            try:
                ident = claude_identity(read_json(p["path"]))
            except (OSError, ValueError):
                ident = {"expired": False}
        health = {"state": "unknown"}
        if not p.get("unstored"):
            try:
                health = profile_health("claude", slug, read_json(p["path"]))
            except (AuthError, OSError, ValueError):
                pass
        cool = cooling_until("claude", slug)
        dead = ident.get("expired") or health.get("state") == "reauthorization_required"
        snap = ({"ok": False, "error": "refresh token expired or revoked; run `login --harness claude`"}
                if dead else claude_measure(slug, live_slug, allow_refresh=allow_refresh, use_cache=use_cache))
        rows.append({"slug": slug, "email": ident.get("email") or entry.get("email") or slug,
                     "plan": ident.get("plan"), "live": is_live, "host": HOSTNAME,
                     "refresh_expires_at": ident.get("refresh_expires_at"),
                     "access_expires_at": ident.get("expires_at"),
                     "auth_health": "reauthorization_required" if dead else
                                    ("ok" if snap.get("ok") else "unmeasured"),
                     "cooling_until": cool, "usage": snap, "stored": not p.get("unstored")})
    return rows


def _claude_exhausted(snap, threshold):
    if not snap.get("ok"):
        return None
    walls = [w for w in (snap.get("primary"), snap.get("secondary")) if w]
    if not walls:
        return None
    return any(w["used_percent"] >= threshold for w in walls)


CLAUDE_CANDIDATE_RECENT_S = 30 * 60   # a throttled meter may lean on a reading this fresh when CHOOSING a target


def _claude_candidate_view(usage, now=None):
    """The reading used to judge a switch TARGET. A throttled meter (HTTP 429) must not
    veto the only account with headroom: a window's usage only grows until it resets, so a
    recent last-known reading whose windows have not reset is sound evidence of headroom.
    Returns a usage-shaped dict (flagged `from_last_known`) or the input unchanged."""
    if usage.get("ok"):
        return usage
    lk = usage.get("last_known") or {}
    now = time.time() if now is None else now
    observed = lk.get("observed_at")
    walls = [w for w in (lk.get("primary"), lk.get("secondary")) if w]
    if not walls or observed is None or now - observed > CLAUDE_CANDIDATE_RECENT_S:
        return usage
    if any((w.get("reset_at") or 0) <= now for w in walls):
        return usage
    return {"ok": True, "primary": lk.get("primary"), "secondary": lk.get("secondary"), "observed_at": observed,
            "from_last_known": True}


def _claude_peak(snap):
    walls = [w["used_percent"] for w in (snap.get("primary"), snap.get("secondary")) if w]
    return max(walls) if walls else None


def cmd_autoswitch(args):
    """The rate-limit reflex: when the LIVE claude account is exhausted and
    another stored one has headroom, switch. Idempotent; safe on a timer."""
    global _CLAUDE_NET_LEARN
    _CLAUDE_NET_LEARN = True
    harness = require_harness(args.harness)
    if harness != "claude":
        raise AuthError(6, "autoswitch is implemented for claude (codex: `rotate`/`fallback`)")
    threshold = args.threshold
    state_path = os.path.join(store_dir("claude"), ".autoswitch.json")
    try:
        state = read_json(state_path)
    except (OSError, ValueError):
        state = {}
    result = {"schema_version": SCHEMA_VERSION, "harness": harness, "host": HOSTNAME, "threshold": threshold,
              "dry_run": bool(args.dry_run), "action": "none"}
    with fleet_lock():
        rows = claude_rows(allow_refresh=True)
        live = next((r for r in rows if r["live"]), None)
        result["live"] = live["slug"] if live else None
        if live is None:
            result["reason"] = "no live claude account"
        else:
            exhausted = _claude_exhausted(live["usage"], threshold)
            result["live_peak_percent"] = _claude_peak(live["usage"])
            if exhausted is None:
                result["reason"] = "live account not measurable; leaving it alone"
            elif not exhausted:
                result["reason"] = "live account has headroom"
            else:
                since = time.time() - state.get("last_switch_at", 0)
                candidates = []
                for r in rows:
                    if r["live"] or r["auth_health"] == "reauthorization_required" or r["cooling_until"]:
                        continue
                    view = _claude_candidate_view(r["usage"])
                    peak, ex = _claude_peak(view), _claude_exhausted(view, threshold)
                    if ex is False and peak is not None and peak <= threshold - args.min_headroom:
                        candidates.append((peak, r["slug"], r))
                if since < args.hold_seconds and not args.force:
                    result["reason"] = f"flipped {int(since)}s ago; holding for {args.hold_seconds}s"
                elif not candidates:
                    soonest = min((w["reset_at"] for r in rows for w in
                                   [(r["usage"].get("primary") or {})] if w.get("reset_at")), default=None)
                    result.update(reason="live account exhausted and no stored account has headroom",
                                  soonest_reset_at=soonest)
                else:
                    candidates.sort(key=lambda c: (c[0], c[1]))
                    target = candidates[0][2]
                    result.update(action="would_switch" if args.dry_run else "switched", to=target["slug"],
                                  to_peak_percent=candidates[0][0])
                    if not args.dry_run:
                        sw = switch("claude", target["slug"], lock_held=True)
                        resets = [w["reset_at"] for w in ((live["usage"].get("primary") or {}),
                                  (live["usage"].get("secondary") or {})) if w.get("reset_at")
                                  and w.get("used_percent", 0) >= threshold]
                        until = max(resets) if resets else time.time() + 3600
                        mark_cooldown("claude", live["slug"], max(1, round((until - time.time()) / 60)))
                        state.update(last_switch_at=time.time(), last_from=live["slug"], last_to=target["slug"])
                        atomic_write_json(state_path, state)
                        result.update(from_account=live["slug"], claude_json=sw.get("claude_json"),
                                      session_action="new sessions use the new account at once; a running session "
                                                     "re-reads credentials on its next token use — retry the turn")
        result["accounts"] = [{k: r[k] for k in ("slug", "live", "auth_health")} | {
            "peak_percent": _claude_peak(_claude_candidate_view(r["usage"]))} for r in rows]
        if args.publish:
            result["published"] = claude_publish(rows)
    return result


# -- feed to the llmproxy dashboard ------------------------------------------
def claude_feed_payload(rows):
    def win(w):
        return ({"used_percent": w["used_percent"], "resets_at": w.get("reset_at")} if w else None)
    accounts = []
    for r in rows:
        u = r["usage"]
        accounts.append({
            "slug": r["slug"], "email": r["email"], "plan": r["plan"], "live": r["live"],
            "auth_health": r["auth_health"], "cooling_until": r["cooling_until"],
            "refresh_expires_at": r["refresh_expires_at"],
            "observed_at": u.get("observed_at") if u.get("ok") else (u.get("last_known") or {}).get("observed_at"),
            "measured": bool(u.get("ok")), "error": None if u.get("ok") else u.get("error"),
            "five_hour": win(u.get("primary") if u.get("ok") else (u.get("last_known") or {}).get("primary")),
            "seven_day": win(u.get("secondary") if u.get("ok") else (u.get("last_known") or {}).get("secondary")),
            "seven_day_opus": win(u.get("seven_day_opus")), "seven_day_sonnet": win(u.get("seven_day_sonnet")),
            "extra_usage_enabled": u.get("extra_usage_enabled")})
    payload = {"schema": "CLAUDE-ACCOUNTS/1", "host": HOSTNAME, "generated_at": time.time(), "accounts": accounts}
    try:
        st = read_json(os.path.join(store_dir("claude"), ".autoswitch.json"))
        if st.get("last_switch_at"):
            payload["last_switch"] = {"at": st["last_switch_at"], "from": st.get("last_from"), "to": st.get("last_to")}
    except (OSError, ValueError, AttributeError):
        pass
    return payload


def claude_feed_target():
    """(url, key) of the usage feed, or (None, None) when this host has none configured."""
    url, key = os.environ.get("LLMPROXY_URL"), os.environ.get("LLMPROXY_API_KEY")
    if not (url and key):
        try:
            cfg = read_json(os.path.join(STORE_ROOT, "llmproxy.json"))
            url, key = url or cfg.get("url"), key or cfg.get("key")
        except (OSError, ValueError, AttributeError):
            pass
    return (url.rstrip("/"), key) if url and key else (None, None)


def claude_publish(rows):
    url, key = claude_feed_target()
    if not url:
        return {"ok": False, "error": "not configured (set LLMPROXY_URL and LLMPROXY_API_KEY, or write "
                                      f"{os.path.join(STORE_ROOT, 'llmproxy.json')})"}
    payload = claude_feed_payload(rows)
    req = urllib.request.Request(f"{url}/web/api/claude/feed", data=json.dumps(payload).encode(),
                                 headers={"Authorization": f"Bearer {key}",
                                          "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return {"ok": True, "http_status": resp.status, "accounts": len(payload["accounts"])}
    except urllib.error.HTTPError as exc:
        return {"ok": False, "http_status": exc.code}
    except (urllib.error.URLError, OSError) as exc:
        return {"ok": False, "error": type(exc).__name__}


def cmd_publish(args):
    global _CLAUDE_NET_LEARN
    _CLAUDE_NET_LEARN = True
    if require_harness(args.harness) != "claude":
        raise AuthError(6, "publish is implemented for claude")
    with fleet_lock():
        rows = claude_rows(allow_refresh=True)
    if args.dry_run:
        return {"schema_version": SCHEMA_VERSION, "dry_run": True, "payload": claude_feed_payload(rows)}
    return {"schema_version": SCHEMA_VERSION, "host": HOSTNAME, **claude_publish(rows)}


# -- login (two-step PKCE; the live account is never touched) ----------------
def _b64url(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def claude_login_start():
    import secrets
    verifier = _b64url(secrets.token_bytes(48))
    state = _b64url(secrets.token_bytes(24))
    pending = {"verifier": verifier, "state": state, "created_at": time.time()}
    atomic_write_json(os.path.join(store_dir("claude"), ".login-pending.json"), pending)
    query = urllib.parse.urlencode({
        "code": "true", "client_id": CLAUDE_CLIENT_ID, "response_type": "code",
        "redirect_uri": CLAUDE_REDIRECT_URI, "scope": CLAUDE_LOGIN_SCOPES,
        "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()),
        "code_challenge_method": "S256", "state": state})
    return {"step": "authorize", "url": f"{CLAUDE_AUTHORIZE_URL}?{query}",
            "next": "open the URL in a browser signed in to the target account, approve, then run "
                    "`ygg auth login --harness claude --code '<code shown on the page>'`"}


def claude_login_finish(code, activate=False, propagate=True):
    try:
        pending = read_json(os.path.join(store_dir("claude"), ".login-pending.json"))
    except (OSError, ValueError):
        raise AuthError(6, "no pending login; run `login --harness claude` first")
    if time.time() - pending.get("created_at", 0) > 1800:
        raise AuthError(6, "pending login expired (30 min); start again")
    code, _, pasted_state = code.strip().partition("#")
    if pasted_state and pasted_state != pending["state"]:
        raise AuthError(5, "state mismatch — the code belongs to a different login attempt")
    status, doc = claude_http("POST", CLAUDE_TOKEN_URL, None, {
        "grant_type": "authorization_code", "code": code, "state": pending["state"],
        "redirect_uri": CLAUDE_REDIRECT_URI, "client_id": CLAUDE_CLIENT_ID, "code_verifier": pending["verifier"]})
    if status != 200 or not isinstance(doc, dict) or not doc.get("access_token"):
        raise AuthError(5, f"code exchange rejected: HTTP {status}", {"http_status": status})
    now = time.time()
    scopes = str(doc.get("scope") or CLAUDE_LOGIN_SCOPES).split()
    record = {"claudeAiOauth": {
        "accessToken": doc["access_token"], "refreshToken": doc.get("refresh_token"),
        "expiresAt": int((now + (_num(doc.get("expires_in")) or 28800)) * 1000), "scopes": scopes}}
    profile = claude_fetch_profile(record)
    if not profile:
        raise AuthError(5, "signed in, but the profile could not be read; nothing stored")
    oauth = record["claudeAiOauth"]
    oauth["subscriptionType"] = profile["plan"]
    oauth["rateLimitTier"] = profile.get("rate_limit_tier")
    if profile.get("account_uuid"):
        oauth["accountUuid"] = profile["account_uuid"]
    if profile.get("organization_uuid"):
        oauth["organizationUuid"] = profile["organization_uuid"]
    slug = slug_for(profile["email"])
    with fleet_lock():
        path = os.path.join(store_dir("claude"), f"{slug}.json")
        atomic_write_json(path, record)
        claude_save_account(slug, email=profile["email"], plan=profile["plan"], account_uuid=profile.get("account_uuid"),
                            organization_uuid=profile.get("organization_uuid"),
                            rate_limit_tier=profile.get("rate_limit_tier"), display_name=profile.get("display_name"),
                            oauth_account=_oauth_account_block(profile), families=[claude_family(record)],
                            learned_at=time.time())
        stamp_provenance("claude", slug, record=record, writer=HOSTNAME, source="login", role="writer",
                         family=claude_family(record), writer_updated_at=time.time())
        os.unlink(os.path.join(store_dir("claude"), ".login-pending.json"))
    out = {"stored": slug, "email": profile["email"], "plan": profile["plan"], "activated": False}
    if activate:
        out.update(activated=True, **{k: v for k, v in switch("claude", slug).items() if k == "claude_json"})
    if propagate:
        out["propagated"] = claude_propagate(slug)
    return out


def cmd_login_claude(args):
    if getattr(args, "code", None):
        return claude_login_finish(args.code, activate=getattr(args, "activate", False),
                                   propagate=not getattr(args, "no_propagate", False))
    return claude_login_start()


# ── Gateway: another machine runs ygg-auth sentences, and only those ──────────────────
# No server, no open port. A machine that needs to see or steer accounts (a dashboard host, a
# future usage page) gets an ssh key whose authorized_keys entry forces
#     command="<ygg-auth.py> gateway --scope read|control"
# and `ssh host <sentence>` then runs exactly one allowlisted ygg-auth sentence. The client's
# words are DATA: tokenised, never passed to a shell; the verb must be on the scope's allowlist;
# paths and shell punctuation are refused; --json is forced. Grant-bearing verbs (access, give,
# exec, import, adopt, fetch, refresh) are on no list.
GATEWAY_READ = frozenset({"accounts", "usage", "status", "list", "slugs", "harnesses", "evidence", "fleet",
                          "policy", "doctor", "provenance", "router-policy"})
GATEWAY_CONTROL = GATEWAY_READ | frozenset({"switch", "rotate", "autoswitch", "sync", "forget", "assign",
                                           "capture", "reconcile", "fallback", "publish", "login"})
GATEWAY_NAMES = ("ygg-auth", "ygg-auth.py", "ygg", "auth")


def gateway_argv(scope, original):
    """Turn what a remote client asked for into a validated argv, or raise AuthError."""
    import shlex
    allowed = GATEWAY_CONTROL if scope == "control" else GATEWAY_READ
    if any(c in (original or "") for c in "\n\r\x00"):
        raise AuthError(6, "gateway: one sentence on one line")
    try:
        toks = shlex.split(original or "")
    except ValueError as exc:
        raise AuthError(6, f"gateway: unparseable sentence ({exc})")
    while toks and os.path.basename(toks[0]) in GATEWAY_NAMES and not toks[0].startswith("-"):
        toks = toks[1:]
    if not toks:
        raise AuthError(6, "gateway: empty sentence; allowed verbs: " + ", ".join(sorted(allowed)))
    for t in toks:
        if t.startswith(("/", "~")) or ".." in t or any(c in t for c in ";|&$`<>\n\r\\"):
            raise AuthError(6, "gateway: paths and shell punctuation are not accepted")
    i = 0
    while i < len(toks) and toks[i].startswith("-"):
        i += 2 if toks[i] == "--harness" else 1
    verb = toks[i] if i < len(toks) else ""
    if verb not in allowed:
        raise AuthError(6, f"gateway: {verb or '?'} is not allowed in scope {scope}; allowed: " + ", ".join(sorted(allowed)))
    if verb == "router-policy":
        _gateway_router_policy(scope, toks, i)
    if "--json" not in toks:
        toks.append("--json")
    return toks


# `router-policy` is the one allowlisted verb whose READ form and WRITE form share a name, so the
# gateway reads its words itself: the read form is two options at most; `set` is control-only and
# every option it takes is spelled exactly (no `--opt=value`, no abbreviations), with a value that
# looks like an account name or a mode, each given at most once.
_ROUTER_VALUE_OPTS = {"--mode": None, "--pin": ROUTER_ARG_RE, "--disable": ROUTER_ARG_RE, "--enable": ROUTER_ARG_RE}
_ROUTER_FLAG_OPTS = ("--unpin", "--no-propagate")


def _gateway_router_policy(scope, toks, verb_at):
    words = toks[:verb_at] + toks[verb_at + 1:]
    seen_set, seen = False, {}
    k = 0
    while k < len(words):
        w = words[k]
        if w == "set":
            if seen_set:
                raise AuthError(6, "gateway: router-policy takes `set` once")
            if scope != "control":
                raise AuthError(6, "gateway: router-policy set needs a control key")
            seen_set = True
        elif w == "--json":
            pass
        elif w == "--harness" or w in _ROUTER_VALUE_OPTS:
            if w != "--harness" and not seen_set:
                raise AuthError(6, f"gateway: router-policy {w} belongs after `set`")
            value = words[k + 1] if k + 1 < len(words) else None
            ok = (isinstance(value, str) and ROUTER_ARG_RE.fullmatch(value) is not None) if w == "--harness" or _ROUTER_VALUE_OPTS[w] else value in ROUTER_POLICY_MODES
            if not ok:
                raise AuthError(6, f"gateway: router-policy {w} needs a plain value")
            if w in seen and w in ("--harness", "--mode", "--pin"):
                raise AuthError(6, f"gateway: router-policy {w} is given once")
            seen[w] = seen.get(w, 0) + 1
            k += 1
        elif w in _ROUTER_FLAG_OPTS:
            if not seen_set:
                raise AuthError(6, f"gateway: router-policy {w} belongs after `set`")
            seen[w] = seen.get(w, 0) + 1
        else:
            raise AuthError(6, "gateway: router-policy takes `set` and its documented options only")
        k += 1
    if "--pin" in seen and "--unpin" in seen:
        raise AuthError(6, "gateway: router-policy --pin and --unpin are opposites")


def gateway_main(rest):
    scope = "read"
    if "--scope" in rest:
        scope = rest[rest.index("--scope") + 1] if rest.index("--scope") + 1 < len(rest) else ""
    if scope not in ("read", "control"):
        print(json.dumps({"outcome": "error", "error": {"code": 6, "message": "gateway: scope must be read or control"}}))
        return 6
    try:
        argv = gateway_argv(scope, os.environ.get("SSH_ORIGINAL_COMMAND", ""))
    except AuthError as exc:
        print(json.dumps({"outcome": "error", "error": {"code": exc.code, "message": str(exc)}}))
        return exc.code
    return main(argv)


def main(argv=None):
    raw = sys.argv[1:] if argv is None else list(argv)
    if raw[:1] == ["gateway"]:
        return gateway_main(raw[1:])
    parser = argparse.ArgumentParser(
        prog="ygg-auth.py",
        description="Fleet auth-rotation plane: fast multi-account switching for harness CLIs.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Refresh grants never leave their writer host; readers hold access tokens only. Output never prints tokens.")
    parser.add_argument("--harness", default="codex", help="target harness (default codex)")
    # Subparsers re-declare --harness with a SUPPRESS default so it may sit on
    # either side of the verb (`--harness claude capture` AND `capture --harness
    # claude`) without the sub-default clobbering the top-level value.
    sub_parent = argparse.ArgumentParser(add_help=False)
    sub_parent.add_argument("--harness", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="verb", required=True)

    p = sub.add_parser("sync", parents=[sub_parent],
                       help="keep this host's lineages alive: readers pull access, writers refresh when due")
    p.add_argument("--slug", help="limit to one account (default: every account on this host)")
    p.add_argument("--now", action="store_true", help="pull/compare now instead of waiting until the access token runs down")
    p.add_argument("--discover-only", action="store_true",
                   help="only converge the roster (install what peers hold, drop what they forgot); refresh nothing")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("forget", parents=[sub_parent],
                       help="remove an account from the whole fleet (--local: this host only); files are moved aside, not deleted")
    p.add_argument("slug", nargs="?")
    p.add_argument("--local", action="store_true", help="only this host")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_forget)

    p = sub.add_parser("accounts", parents=[sub_parent],
                       help="the account API: every account this host (or, with --fleet, every host) holds, as one JSON document, no tokens")
    p.add_argument("--only", help="comma list of harnesses (default: claude,codex)")
    p.add_argument("--fleet", action="store_true", help="merge every fleet host's view")
    p.add_argument("--measure", action="store_true", help="take fresh usage readings (network) instead of serving the cache")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_accounts)

    p = sub.add_parser("slugs", parents=[sub_parent], help="machine verb: the account names this host holds")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_slugs)

    p = sub.add_parser("access", parents=[sub_parent],
                       help="writer side of a reader pull (machine verb; emits access tokens on stdout only)")
    p.add_argument("--slug", required=True)
    p.add_argument("--for-reader", action="store_true")
    p.set_defaults(func=cmd_access)

    p = sub.add_parser("evidence", parents=[sub_parent],
                       help="what this host holds for one account: kinds and times, never tokens")
    p.add_argument("--slug", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_evidence)

    p = sub.add_parser("status", parents=[sub_parent], help="live identity + stored profiles")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("list", parents=[sub_parent], help="stored profiles")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("capture", parents=[sub_parent], help="snapshot the live record into the store")
    p.add_argument("--name", help="override the profile slug")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_capture)

    p = sub.add_parser("reconcile", parents=[sub_parent], help="capture a newer native login without changing the active account")
    p.add_argument("--fleet", action="store_true", help="ask enrolled peers to pull this profile into their vaults; never activate")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_reconcile)

    p = sub.add_parser("switch", parents=[sub_parent], help="switch to a stored profile (capture-on-leave)")
    p.add_argument("slug", nargs="?", help="profile slug or account email from `list`")
    p.add_argument("--json", action="store_true")
    p.add_argument("--force", action="store_true",
                   help="override the deterministic home assignment (owner)")
    p.set_defaults(func=cmd_switch)

    p = sub.add_parser("rotate", parents=[sub_parent], help="switch to the freshest profile — the rate-limit verb")
    p.add_argument("--fast", action="store_true",
                   help="skip usage measurement; rank by slug order + cooldowns only")
    p.add_argument("--cooldown-minutes", type=int, default=DEFAULT_COOLDOWN_MINUTES,
                   help=f"put the vacated account on cooldown (default {DEFAULT_COOLDOWN_MINUTES}; 0 disables)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_rotate)

    p = sub.add_parser("router-policy", parents=[sub_parent],
                       help="the codex routing policy this fleet owns: print it, or `set` mode/pin/disabled")
    p.add_argument("action", nargs="?", choices=["set"])
    p.add_argument("--mode", choices=ROUTER_POLICY_MODES)
    p.add_argument("--pin", metavar="SLUG", help="route everything to this account (mode pinned)")
    p.add_argument("--unpin", action="store_true")
    p.add_argument("--disable", action="append", default=[], metavar="SLUG", help="never route to this account (repeatable)")
    p.add_argument("--enable", action="append", default=[], metavar="SLUG", help="allow a disabled account again (repeatable)")
    p.add_argument("--no-propagate", action="store_true", help="do not tell the other hosts now; their next sync finds it")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_router_policy)

    p = sub.add_parser("policy", parents=[sub_parent], help="inspect validated local rotation policy")
    p.add_argument("action", choices=["status"])
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_policy)

    p = sub.add_parser("fallback", parents=[sub_parent], help="bounded typed-error activation for managed consumers")
    p.add_argument("--error-code", choices=TYPED_FAILURES, required=True)
    p.add_argument("--event-id", required=True)
    p.add_argument("--expected-active-hash", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_fallback)

    p = sub.add_parser("exec", parents=[sub_parent],
                       help="preflight the bound grant, then launch the native argv under it")
    p.add_argument("--preflight-only", action="store_true",
                   help="bounded read: print the activation receipt, spawn nothing, mutate nothing")
    p.add_argument("--measure", action="store_true",
                   help="opt-in quota measurement for the receipt (codex only; one usage read)")
    p.add_argument("--typed-failure", choices=TYPED_FAILURES, default=None,
                   help="adapter-observed typed pre-turn failure; triggers ONE policy-authorized fallback")
    p.add_argument("--event-id", default=None,
                   help="bounded event id for --typed-failure (dedup/no-replay)")
    p.add_argument("--observed-active-hash", default=None,
                   help="the active record digest the adapter observed failing (CAS)")
    p.add_argument("native_argv", nargs=argparse.REMAINDER,
                   help="native argv after `--` (kept verbatim: spaces, quotes, flags)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_exec)

    p = sub.add_parser("login", parents=[sub_parent],
                       help="sign in a NEW account: codex device-code; claude two-step PKCE (prints a URL, then --code)")
    p.add_argument("--code", help="claude: the code the approval page shows (finishes the login)")
    p.add_argument("--activate", action="store_true", help="claude: also make the new account live")
    p.add_argument("--no-propagate", action="store_true", help="do not push the new login to the other hosts")
    p.add_argument("--force", action="store_true",
                   help="owner override: sign in even when the fleet shows a live lineage")
    p.add_argument("--name", help="override the profile slug")
    p.add_argument("--no-notify", action="store_true",
                   help="do not post the device-code card to infra/auth")
    p.add_argument("--start", action="store_true",
                   help="codex: request the device code and return at once (state, user_code, verification_url, expires_at, login_id); poll with --status")
    p.add_argument("--status", metavar="LOGIN_ID",
                   help="codex: poll a started login once: pending | ok | expired | error (ok completes it like the blocking login)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_login)

    p = sub.add_parser("fleet", parents=[sub_parent],
                       help="accounts × hosts matrix over ssh (provenance-aware)")
    p.add_argument("--hosts", help="comma-separated host list (persisted with --save)")
    p.add_argument("--save", action="store_true", help="remember this host list as the default")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_fleet)

    p = sub.add_parser("doctor", parents=[sub_parent],
                       help="flag stale replicas against each lineage's writer")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("provenance", parents=[sub_parent],
                       help="the raw lineage sidecar (writer, stamps)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_provenance)

    p = sub.add_parser("adopt", parents=[sub_parent],
                       help="adopt the account the litellm proxy currently holds")
    p.add_argument("--name", help="override the profile slug")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_adopt)

    p = sub.add_parser("litellm-switch", parents=[sub_parent],
                       help="push a stored profile into litellm, restart, verify health")
    p.add_argument("slug", nargs="?", help="profile slug or account email")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_litellm_switch)

    p = sub.add_parser("import", parents=[sub_parent], help="convert a flat litellm-prototype record and store it")
    p.add_argument("file", nargs="?", help="path to the foreign auth record")
    p.add_argument("--name", help="override the profile slug")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("fetch", parents=[sub_parent], help="pull a profile from another fleet host's store")
    p.add_argument("host", nargs="?", help="ssh alias of the remote host")
    p.add_argument("slug", nargs="?", help="profile slug or account email")
    p.add_argument("--activate", action="store_true", help="also switch the live account to it")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("give", parents=[sub_parent],
                       help="export a stored profile verbatim to a consumer host (llmproxy et al)")
    p.add_argument("host", help="ssh destination that may consume the auth")
    p.add_argument("slug", help="profile slug")
    p.add_argument("--dest", default=None, help="remote path (default ~/.yggterm/auth-given/<harness>/<slug>.json)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_give)

    p = sub.add_parser("usage", parents=[sub_parent], help="measured rate-limit state per profile")
    p.add_argument("--slug", help="one profile instead of all")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_usage)

    p = sub.add_parser("redeem", parents=[sub_parent],
                       help="redeem the account's banked rate-limit-reset credit")
    p.add_argument("slug", nargs="?", help="stored profile (default: the live account)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_redeem)

    p = sub.add_parser("assign", parents=[sub_parent],
                       help="assign an account its deterministic home host")
    p.add_argument("slug", nargs="?")
    p.add_argument("host", nargs="?")
    p.add_argument("--clear", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_assign)

    p = sub.add_parser("autoswitch", parents=[sub_parent],
                       help="claude rate-limit reflex: switch off the live account when it is exhausted and another has headroom (timer-safe)")
    p.add_argument("--threshold", type=float, default=CLAUDE_AUTOSWITCH_THRESHOLD,
                   help=f"a window at/over this %% counts as exhausted (default {CLAUDE_AUTOSWITCH_THRESHOLD:g})")
    p.add_argument("--min-headroom", type=float, default=CLAUDE_AUTOSWITCH_MIN_HEADROOM,
                   help="the target must sit this many points under the threshold")
    p.add_argument("--hold-seconds", type=int, default=CLAUDE_AUTOSWITCH_HOLD_S,
                   help="never flip twice inside this window")
    p.add_argument("--force", action="store_true", help="ignore the hold window")
    p.add_argument("--dry-run", action="store_true", help="decide and report; switch nothing")
    p.add_argument("--publish", action="store_true", help="also push the account view to the llmproxy dashboard")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_autoswitch)

    p = sub.add_parser("publish", parents=[sub_parent],
                       help="push this host's claude account usage to the llmproxy dashboard feed")
    p.add_argument("--dry-run", action="store_true", help="print the payload instead of sending")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_publish)

    p = sub.add_parser("refresh", parents=[sub_parent], help="renew tokens via the OAuth refresh grant")
    p.add_argument("slug", nargs="?", help="stored profile (default: the live account)")
    p.add_argument("--force", action="store_true",
                   help="override the single-writer refusal (rotates the token out from the recorded writer)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_refresh)

    p = sub.add_parser("harnesses", parents=[sub_parent], help="registry: what each harness supports")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_harnesses)

    args = parser.parse_args(argv)
    os.umask(0o077)  # consult 2026-09-20: nothing this tool writes is ever group/other-readable
    if getattr(args, "harness", None) in ("claude", "all") and args.verb in ("status", "list", "capture", "switch", "rotate", "fleet"):
        global _CLAUDE_NET_LEARN
        _CLAUDE_NET_LEARN = True   # one profile call per UNKNOWN credential, then cached in the sidecar
    args.json = getattr(args, "json", False)
    try:
        out = args.func(args)
    except AuthError as exc:
        if args.json:
            print(json.dumps({"schema_version": SCHEMA_VERSION, "outcome": "error", "harness": args.harness,
                              "error": {"code": exc.code, "message": str(exc), **exc.details}}))
        else:
            print(f"⛔ {exc}", file=sys.stderr)
        return exc.code
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        if args.verb == "status":
            if args.harness == "all":
                print("Auth status — registered adapters")
                for name, status in out.get("harnesses", {}).items():
                    print(f"\n{name}")
                    print("\n".join("  " + line for line in render_table(status).splitlines()))
                print(f"\nCoverage: {out.get('coverage', 'unknown')}")
            else:
                print(render_table(out))
        elif args.verb == "switch":
            idt = out["identity"]
            print(f"✅ switched to {idt['email']} ({idt['plan']})")
            if out.get("captured_before_leaving"):
                print(f"   previous account captured: {out['captured_before_leaving']['slug']}")
        elif args.verb == "rotate":
            idt = out["identity"]
            print(f"🔄 rotated to {idt['email']} ({idt['plan']})")
            if out.get("captured_before_leaving"):
                print(f"   previous account captured: {out['captured_before_leaving']['slug']}")
            vac = out.get("vacated_to_cooldown")
            if vac:
                mins = max(1, round((vac["until"] - time.time()) / 60))
                print(f"   {vac['slug']} cooling for ~{mins}m (skip on next rotates)")
        elif args.verb == "capture":
            print(f"💾 captured {out['captured']} → {out['path']}")
        elif args.verb == "login" and args.harness == "claude":
            if out.get("step") == "authorize":
                print("Open this URL in a browser signed in to the target Claude account, approve, then paste the code:\n")
                print(out["url"])
                print("\nThen: ygg auth login --harness claude --code '<code>'")
            else:
                print(f"✅ stored {out['email']} ({out['plan']}) as {out['stored']}"
                      + (" and made it live" if out.get("activated") else " (live account untouched)"))
                for row in out.get("propagated", []):
                    print(f"   · {row['host']}: {row['state']}")
        elif args.verb == "login" and out.get("state") == "pending":
            print(f"  1) open  {out['verification_url']}  in a browser")
            print(f"  2) enter the code:  {out['user_code']}")
            if out.get("warning"):
                print(f"  ({out['warning']})")
            print(f"  then: ygg auth login --harness codex --status {out['login_id']}")
        elif args.verb == "login" and out.get("state") == "ok":
            idt = out["identity"]
            print(f"🎉 logged in as {idt['email']} ({idt['plan']}); profile {out['logged_in']} stored + live")
        elif args.verb == "login" and out.get("state"):
            print(f"⛔ login {out['state']}" + (f": {out['error']}" if out.get("error") else "")
                  + " — start again with `login --start`")
        elif args.verb == "login":
            idt = out["identity"]
            print(f"🎉 logged in as {idt['email']} ({idt['plan']}); profile {out['logged_in']} stored + live")
        elif args.verb == "import":
            idt = out["identity"]
            print(f"📥 imported {idt['email']} ({idt['plan']}) as {out['imported']} — stored, not live (use `switch`)")
        elif args.verb == "fetch":
            if out.get("switched_to") is not None:  # the discriminator that actually exists on the activated path
                idt = out["identity"]
                print(f"📡 fetched {out['switched_to']} from {out['fetched_from']} and activated: {idt['email']} ({idt['plan']})")
            else:
                print(f"📡 fetched {out['slug']} from {out['fetched_from']} — stored, not live (use `switch` or `--activate`)")
        elif args.verb == "access":
            pass  # cmd_access already wrote the bundle to stdout
        elif args.verb == "sync":
            for row in out["lineages"]:
                note = row.get("message") or row.get("note") or ""
                print(f"  {row['slug']:<38} {row['state']:<18} {(row.get('writer') or ''):<12} {note}")
            for row in out.get("discovered", []):
                print(f"  {row['slug']:<38} {row['state']:<18} {(row.get('writer') or ''):<12} {row.get('note') or ''}")
            if not out["lineages"]:
                print("  no lineages on this host")
        elif args.verb == "evidence":
            print(json.dumps(out, indent=2))
        elif args.verb == "autoswitch":
            act = out["action"]
            if act in ("switched", "would_switch"):
                print(f"{'🔄 switched' if act == 'switched' else '… would switch'} {out.get('from_account') or out.get('live')} → {out['to']} "
                      f"(target at {out['to_peak_percent']:.0f}%)")
                if out.get("session_action"):
                    print("   " + out["session_action"])
            else:
                live = out.get("live") or "(none)"
                peak = out.get("live_peak_percent")
                print(f"· no switch — live {live}" + (f" at {peak:.0f}%" if peak is not None else "") + f": {out.get('reason')}")
            if out.get("published"):
                print(f"   feed: {'ok' if out['published'].get('ok') else 'FAILED'}")
        elif args.verb == "publish":
            if out.get("dry_run"):
                print(json.dumps(out["payload"], indent=2))
            else:
                print(f"feed {'ok' if out.get('ok') else 'FAILED'} ({out.get('accounts', 0)} accounts)")
        elif args.verb == "usage" and args.harness == "claude":
            def cw(w):
                if not w:
                    return "—"
                when = f"{w['reset_in_minutes'] // 60}h{w['reset_in_minutes'] % 60:02d}m" if w.get("reset_in_minutes") is not None else "?"
                return f"{w['used_percent']:5.1f}% (resets {when})"
            for acct in out["accounts"]:
                u = acct["usage"]
                name = acct["slug"] + (" ←live" if acct["live"] else "")
                if not u.get("ok"):
                    print(f"  {name:<44} ⛔ {' '.join(str(u.get('error', 'unmeasured')).split())[:70]}")
                    continue
                flag = "⛔ LIMIT" if u.get("limit_reached") else "ok"
                cool = " cooling" if acct.get("cooling_until") else ""
                print(f"  {name:<44} {flag:<8} 5h {cw(u['primary'])} | 7d {cw(u['secondary'])}{cool}")
        elif args.verb == "usage":
            for acct in out["accounts"]:
                u = acct["usage"]
                name = acct["slug"] + (" ←live" if acct["live"] else "")
                if not u.get("ok"):
                    oneline = " ".join(u.get("error", "unknown error").split())
                    print(f"  {name:<44} ⛔ {oneline[:90]}")
                    continue
                pri, sec = u["primary"], u["secondary"]
                def w(x):
                    if not x:
                        return "—"
                    length = f"{x['window_minutes']}m-window"
                    return f"{length}: {x['used_percent']}% used, resets ~{x['reset_in_minutes']}m"
                if u.get("limit_reached"):
                    flag = "⛔ LIMIT"
                elif u.get("banked"):
                    flag = f"⭐ BANKED {u.get('banked_weekly_left', 0)}%"
                elif (u.get("secondary") or {}).get("used_percent", 0) >= 100:
                    flag = "⏳ WALLED"
                elif u.get("banked"):
                    flag = "\U0001F381 BANKED RESET"
                else:
                    flag = "ok"
                print(f"  {name:<44} {u['plan_type']:<6} {flag:<8} {w(pri)} | {w(sec)}")
        elif args.verb == "refresh":
            print(f"🔄 refreshed {out['refreshed']}; persisted to {out['persisted']}")
        elif args.verb == "fleet":
            for host, row in out["rows"].items():
                if row.get("error"):
                    print(f"  {host:<12} ⛔ {row['error'][:80]}")
                    continue
                live = (row.get("live") or {}).get("slug") or "(none)"
                marks = []
                for p in row.get("profiles", []) or []:
                    s = p.get("slug") or "?"
                    tag = "L" if p.get("live") else "·"
                    marks.append(f"{s}:{tag}")
                print(f"  {host:<12} live={live:<34} stored: {', '.join(marks) or '—'}")
            print(f"  (L = live on that host; accounts known: {len(out['accounts'])})")
        elif args.verb == "doctor":
            bad = 0
            for f in out["findings"]:
                mark = "⛔" if f["state"] in ("STALE",) else "·"
                if f["state"] in ("STALE", "writer-unreachable"):
                    bad += 1
                print(f"  {mark} {f['slug']:<38} {f['state']:<20} {f.get('note', '')[:70]}")
            if not out["findings"]:
                print("  no provenance recorded at all — capture or fetch to stamp lineages")
        elif args.verb == "adopt":
            idt = out["identity"]
            print(f"🛰  adopted {idt['email']} ({idt['plan']}) as {out['adopted']} from {out['from']} — writer is litellm; re-adopt to re-sync")
        elif args.verb == "exec" and args.preflight_only:
            print(f"✅ preflight ready: {out['harness']} bound to {out['active_binding']} "
                  f"({out['provider']}), record {out['grant_binding']['record_hash']}; "
                  f"meter {out['meter']['state']}; native_health unknown until the child proves its auth")
        elif args.verb == "exec":
            pass  # the process was replaced by the native argv; nothing of ours may print
        elif args.verb == "litellm-switch":
            health = "healthy" if out["healthy"] else "⚠ health check did not clear — check the container"
            print(f"🛰  litellm now runs {out['litellm_switched']} ({health}); lineage lives in litellm — re-adopt after its refreshes")
        else:
            print("Auth " + args.verb.replace("_", " "))
            print("\n".join(render_fields(out)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
