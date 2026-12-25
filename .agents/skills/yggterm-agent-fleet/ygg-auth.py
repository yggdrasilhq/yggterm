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

  On usage or authentication failure, stop and report it. A human or
  coordinator checks for running sessions and places accounts between jobs.
  An explicit `fallback` command accepts typed errors under a host-local
  policy and never replays a request. Login requires the owner's browser;
  usage and refresh also touch provider endpoints.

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
                                   explicitly place another profile between jobs; ranks
                                   candidates by MEASURED headroom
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
                                   is reported without switching or launching.
  fleet   [--hosts a,b,c] [--save]
                                   accounts × hosts matrix over ssh — who is live
                                   on what, per host (dream ACK-68ce18afa6)
  doctor  [--harness H] [--json]   flag stale replicas against each lineage's
                                   recorded writer; re-fetch where it says STALE.
                                   A reader copy is compared by access token only
                                   (`behind` = older but not yet expired; `expired`
                                   = no newer token to pull, check the writer)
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
import hmac
import http.client
import json
import os
import re
import shlex
import shutil
import signal
import socket
import ssl
import threading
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
# Measured live 2026-09-20 (real token): bearer + ChatGPT-Account-Id →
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
                     "identity from the CLI account block / profile endpoint; quota from oauth/usage; "
                     "switching also repoints ~/.claude.json oauthAccount",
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
    silently erase a live exclusion and re-activate a cooling account. Observed key stores are never rotated, so
    they have no cooldown table and the sidecar is not opened for them."""
    if harness in NO_ROSTER_HARNESSES:
        return {}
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
    """Observed key stores carry no OAuth lineage: nothing is read from any sidecar there. Otherwise: missing sidecar = no lineage. A PRESENT but corrupt sidecar fails
    closed with a schema-validated read (fresh-P4-lineage): reading corruption
    as an empty table would turn a held foreign-writer grant refreshable."""
    if harness in NO_ROSTER_HARNESSES:
        return {}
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
# who an alias is (one host: root, another: a user account); remember per host which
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


_VALID_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(@[A-Za-z0-9][A-Za-z0-9._-]*)?$", re.ASCII)


def valid_host(h):
    """True iff h is a safe ssh host or user@host (no leading '-', max 253 chars)."""
    return isinstance(h, str) and 1 <= len(h) <= 253 and bool(_VALID_HOST_RE.fullmatch(h))


def require_valid_host(h, what="host"):
    if not valid_host(h):
        raise AuthError(6, f"invalid {what}: {h!r}")
    return h


def ssh_dest_candidates(dest):
    require_valid_host(dest, "ssh host")
    if "@" in dest:
        return [dest]
    # A learned destination is the only one tried. The bare alias can resolve to a
    # different login (one host's alias reaches root), i.e. a different store.
    mem = [c for c in load_ssh_dests().get(dest, []) if valid_host(c)]
    return mem or [dest]


def load_fleet_hosts():
    try:
        with open(FLEET_HOSTS_FILE) as f:
            # commas and lines separate; a space inside an entry stays a bad host
            hosts = [h.strip() for line in f.read().splitlines()
                     for h in line.split("#", 1)[0].split(",") if h.strip()]
    except OSError:
        return []
    for h in hosts:
        require_valid_host(h, "fleet host")
    return hosts


def save_fleet_hosts(hosts):
    if _READ_ONLY[0]:
        return
    for h in hosts:
        require_valid_host(h, "fleet host")
    os.makedirs(STORE_ROOT, exist_ok=True)
    with open(FLEET_HOSTS_FILE, "w") as f:
        f.write(",".join(hosts) + "\n")


def remote_command(argv) -> str:
    """Quote a remote command argv vector into a single POSIX shell string for ssh."""
    return shlex.join(str(a) for a in argv)


# A peer receives this script on stdin, so it has no file to read its own bytes back from. A peer
# verb can still need them: a writer that renews inside `access` asks ITS peers first, and `sync`
# does the same. The bootstrap keeps the bytes it was handed where _self_bytes() finds them.
REMOTE_BOOTSTRAP = ("import sys; _YGG_PIPED_SOURCE = sys.stdin.buffer.read(); "
                    "exec(compile(_YGG_PIPED_SOURCE, '<stdin>', 'exec'))")


def ssh_script(host_dest, argv, script_bytes, timeout=40):
    """Run this script on a remote host via stdin (no remote install needed)."""
    if not isinstance(host_dest, str) or host_dest.startswith("-") or not valid_host(host_dest):
        raise AuthError(6, f"invalid ssh destination: {host_dest!r}")
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host_dest,
           remote_command(["python3", "-c", REMOTE_BOOTSTRAP, *argv])]
    try:
        return subprocess.run(cmd, input=script_bytes, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None


def peer_argv(argv):
    """Ensure peer invocations carry --read-only when this process is read-only."""
    out = list(argv)
    if _READ_ONLY[0] and "--read-only" not in out:
        out.append("--read-only")
    return out


def peer_script(host_dest, argv, script_bytes, timeout=40):
    """Invoke this script on a peer host, forwarding --read-only when active."""
    return ssh_script(host_dest, peer_argv(argv), script_bytes, timeout=timeout)


def read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# A read-only run (display-only verbs, gateway --scope read, --read-only) turns this on for the whole process:
# every write choke point returns without writing so "it persists nothing" is a property of the process.
_READ_ONLY = [False]
READ_ONLY_REFUSED_VERBS = frozenset({
    "publish", "login", "switch", "rotate", "sync", "forget", "assign",
    "capture", "reconcile", "fallback", "redeem", "refresh",
    "fetch", "import", "adopt", "litellm-switch", "give", "exec",
})


def atomic_write_json(path, record, mode=0o600):
    if _READ_ONLY[0]:
        return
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
        if _READ_ONLY[0]:
            return self
        os.makedirs(STORE_ROOT, exist_ok=True)
        self.fd = os.open(LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None
        return False


def live_record(harness, required=False):
    path = HARNESSES[harness]["auth_file"](harness)
    if path is None:      # an observed harness holds no live file: nothing is looked up
        if required:
            raise AuthError(3, f"{harness} has no live auth file")
        return None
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
    require_token_harness(require_harness(args.harness), "reconcile", allow=("codex",))
    result = reconcile_native_codex()
    if getattr(args, 'fleet', False):
        # Each enrolled peer PULLS this writer's stored portable profile.
        # No native activation, no keyrings, no remote refresh, no broad sync.
        script = _self_bytes()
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
                proc = peer_script(destination, ['fetch', HOSTNAME, result['reconciled'], '--harness', 'codex', '--json'], script)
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
    if is_reader_record(record):
        # A reader copy holds no grant, so capturing it cannot make this host the writer:
        # the sentinel in its place names who is.
        rt = (_claude_oauth(record).get("refreshToken") if "claudeAiOauth" in record
              else _tokens_of(record).get("refresh_token"))
        claim = {"writer": rt[len(READER_RT_PREFIX):], "role": "reader"}
    else:
        claim = {"writer": HOSTNAME, "role": "writer"}
        entry = load_provenance(harness).get(slug) or {}
        declined = entry.get("declined_epoch")
        if (entry.get("writer") not in (None, HOSTNAME) and declined is not None
                and (_native_epoch(record) or 0) <= declined):
            # The grant the election declined, captured again by `switch` or `reconcile`:
            # the copy is kept and the writer stays the other host. A newer login claims.
            claim = {}
    stamp_provenance(harness, slug, record=record, source="capture",
                     writer_updated_at=time.time(), **claim)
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
    if harness in NO_PROFILE_HARNESSES:  # explicit no-profile path: its store holds a feed, which is never parsed as a profile
        return []
    if harness in KEY_STORE_HARNESSES:   # observed key store: public labels from the one catalogue, no record is read here
        return [{"slug": e.label, "filename": e.label + ".json", "path": e.path, "expired": False, "invalid_record": False,
                 "observed": True} for e in _observed_store(harness, read=False) if not isinstance(e.rec, _Overflow)]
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
    a swapped file never reaches a running daemon (measured,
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


# Native CLIs that rewrite their own live auth file without a lock we can
# share. Only codex is listed: its refresh rewrites auth.json in place.
NATIVE_CLI_NAMES = {"codex": ("codex",)}
NATIVE_CLI_PREFIXES = {"codex": ("codex-code-mode-host",)}


def _native_home_from_env(harness, env):
    if harness == "codex":
        if env.get("CODEX_HOME"):
            return env["CODEX_HOME"]
        if env.get("HOME"):
            return os.path.join(env["HOME"], ".codex")
    return None


PROC_ROOT = "/proc"


class _ProcUnreadable(Exception):
    """A process that could write the auth file could not be inspected."""


# The three reads the detector makes, as seams a test can replace.
def _proc_uid(base):
    return os.stat(base).st_uid


def _proc_readlink(path):
    return os.readlink(path)


def _proc_read(path):
    with open(path, "rb") as fh:
        return fh.read()


def _proc_gone_or_zombie(base):
    """True when the process has exited (or is a zombie): it cannot write."""
    try:
        return _proc_read(os.path.join(base, "stat")).decode("utf-8", "replace").rsplit(")", 1)[1].split()[0] == "Z"
    except (FileNotFoundError, ProcessLookupError):
        return True
    except (OSError, IndexError):
        return False


def native_cli_pids(harness, home, proc_root=None):
    """PIDs of native CLI processes (any subcommand: daemon, TUI, exec) whose
    auth home is `home`, or None when the process table cannot be read.

    Only a process running as the auth home's owner can write its owner-only
    auth file, and the owner can read that process's /proc entries; processes
    of other uids are skipped. For a same-uid process that is alive and not a
    zombie, anything that cannot be read raises _ProcUnreadable and the caller
    fails CLOSED rather than guess. The one exception is a non-dumpable
    process, whose exe and environ the kernel guards even from its owner: it
    is identified by cmdline and comm (always readable), and holds when those
    look like the CLI or cannot be read either.

    Identity is the resolved executable (/proc/<pid>/exe): its basename must
    be the CLI's, so a process merely CALLED codex is not one, and a wrapper
    that execs codex under another name still is. A node launcher counts when
    its script is the CLI's. The home comes only from the process
    environment (CODEX_HOME, else HOME/.codex); a same-uid CLI whose home
    cannot be resolved holds as well."""
    names = NATIVE_CLI_NAMES.get(harness)
    if not names:
        return []
    prefixes = NATIVE_CLI_PREFIXES.get(harness, ())
    proc_root = proc_root or PROC_ROOT
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return None
    if not any(e.isdigit() for e in entries):
        return None   # a mount with no processes in it is not a process table
    try:
        owner = os.stat(home).st_uid
    except OSError:
        owner = os.getuid()

    def is_cli(name):
        return bool(name) and (name in names or name.startswith(prefixes))

    def read(base, what, reader):
        try:
            return reader(os.path.join(base, what))
        except OSError:
            if _proc_gone_or_zombie(base):
                return None
            raise _ProcUnreadable(f"{os.path.basename(base)}: {what} unreadable")

    target = os.path.realpath(home)
    pids = []
    for entry in entries:
        if not entry.isdigit() or int(entry) == os.getpid():
            continue
        base = os.path.join(proc_root, entry)
        try:
            if _proc_uid(base) != owner:
                continue   # another uid cannot open this owner-only home
        except FileNotFoundError:
            continue       # exited during the scan
        except OSError:
            raise _ProcUnreadable(f"{entry}: owner unreadable")
        try:
            link = _proc_readlink(os.path.join(base, "exe"))
        except OSError:
            if _proc_gone_or_zombie(base):
                continue
            # A non-dumpable same-uid process (measured: systemd --user,
            # sshd-session, ssh-agent, gpg-agent) guards exe and environ even
            # from its owner, but not cmdline or comm. Holding on every such
            # process would hold forever on any real host, so its identity
            # comes from those two: anything codex-like, or anything whose
            # cmdline and comm are unreadable too, holds.
            raw = read(base, "cmdline", _proc_read)
            comm = read(base, "comm", _proc_read)
            if raw is None or comm is None:
                continue
            argv = [os.path.basename(t.decode("utf-8", "replace")).removesuffix(".js")
                    for t in raw.split(b"\0") if t][:2]
            comm = comm.decode("utf-8", "replace").strip()
            if (not argv and not comm) or is_cli(comm) or any(is_cli(a) for a in argv):
                raise _ProcUnreadable(f"{entry}: exe unreadable for a process that may be the CLI")
            continue
        exe = os.path.basename(link.removesuffix(" (deleted)"))
        if not (is_cli(exe) or exe.startswith("node")):
            continue   # one readlink rules out nearly every process on a busy host
        if not is_cli(exe):
            raw = read(base, "cmdline", _proc_read)
            if raw is None:
                continue
            argv = [t.decode("utf-8", "replace") for t in raw.split(b"\0") if t]
            if not (len(argv) > 1 and is_cli(os.path.basename(argv[1]).removesuffix(".js"))):
                continue
        raw = read(base, "environ", _proc_read)
        if raw is None:
            continue
        env = {}
        for chunk in raw.split(b"\0"):
            k, sep, v = chunk.partition(b"=")
            if sep:
                env[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
        resolved = _native_home_from_env(harness, env)
        if not resolved:
            raise _ProcUnreadable(f"{entry}: auth home unresolvable")
        if os.path.realpath(resolved) == target:
            pids.append(int(entry))
    return sorted(pids)


def native_writer_hold(harness):
    """Refuse (named hold, nothing written) while a native CLI for this
    harness's auth home is running: it may rewrite the file at any moment.
    Fails closed: a process table, or a same-uid process, that cannot be
    read is a hold too."""
    path = HARNESSES[harness]["auth_file"](harness)
    if not path:
        return
    try:
        pids = native_cli_pids(harness, os.path.dirname(path))
    except _ProcUnreadable as exc:
        raise AuthError(5, f"cannot rule out a running native {harness} CLI ({exc}); "
                           "live auth not replaced",
                        {"reason": "native_cli_unverifiable", "detail": str(exc)})
    if pids is None:
        raise AuthError(5, f"cannot read the process table to rule out a running native "
                           f"{harness} CLI; live auth not replaced",
                        {"reason": "native_cli_unverifiable"})
    if pids:
        raise AuthError(5, f"a native {harness} CLI is running for this auth home (pid "
                           f"{', '.join(map(str, pids))}); live auth not replaced",
                        {"reason": "native_cli_running", "pids": pids})


def _live_snapshot(path):
    """(bytes, inode) of the live auth file, or None when it is absent."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    try:
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks), os.fstat(fd).st_ino
    finally:
        os.close(fd)


def _validated_snapshot(harness, validated):
    """Snapshot the live file and require it to be the record just validated."""
    snap = _live_snapshot(HARNESSES[harness]["auth_file"](harness))
    try:
        same = snap is not None and json.loads(snap[0].decode("utf-8")) == validated
    except (UnicodeDecodeError, ValueError):
        same = False
    if not same:
        raise AuthError(5, "live auth changed during sync; write held", {"reason": "live_changed"})
    return snap


def _replace_native_auth(harness, rec, snapshot):
    """Replace the live auth file only if it still holds the validated bytes
    and inode, and no native CLI for its home is running."""
    if _READ_ONLY[0]:
        return
    path = HARNESSES[harness]["auth_file"](harness)
    native_writer_hold(harness)
    directory = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-auth-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(rec, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        # Final compare, immediately before the rename. DOCUMENTED LIMIT: a
        # native writer that takes no shared lock can still rewrite the file
        # between this re-read and os.replace; no compare-and-replace can be
        # atomic against it. The process hold above makes that writer absent
        # in the ordinary case; this window is the accepted residue.
        if _live_snapshot(path) != snapshot:
            raise AuthError(5, "live auth changed after validation; replacement refused",
                            {"reason": "live_changed"})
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
    if _READ_ONLY[0]:
        raise AuthError(2, "native credential write is not allowed in read-only mode")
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
    if _READ_ONLY[0]:
        raise AuthError(2, "native credential write is not allowed in read-only mode")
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
    if _READ_ONLY[0]:
        raise AuthError(2, "switch is not allowed in read-only mode")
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
    # OLD account while status already reports the new one (2026-10-28,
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
            "quota_measurement": harness in ("codex", "claude", "zcode", "agy", "vercel", "jev", "juice", "autoclaw"),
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
    if harness in NO_ROSTER_HARNESSES:    # nothing is selected there, so there is no policy: the sidecar is never opened
        return None
    path = os.path.join(store_dir(harness), ".policy.json")
    if not os.path.exists(path):
        return {"version": 1, "mode": "any", "automatic_fallback": False,
                "source_authority": "legacy-default"}
    try:
        doc = read_json(path)
        keys = {"version", "mode", "host", "profiles", "source_authority", "automatic_fallback"}
        valid = (isinstance(doc, dict) and set(doc) == keys and type(doc["version"]) is int
                 and doc["version"] == 1 and doc["mode"] in ("any", "assignment", "local-pool")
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
    return {"schema_version": SCHEMA_VERSION, "harness": harness, "policy": rotation_policy(harness)}   # None for an observed harness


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
        if not p.get("unreadable") and not p.get("observed") and record_hash(read_json(p["path"])) == digest:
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
    if policy is None:     # an observed harness with no policy: every listed record is reported as observed, nothing is selectable
        listed = [p["slug"] for p in stored_profiles(harness)]
        return [], {"counts": {"stored": len(listed), "observed": len(listed), "eligible": 0},
                    "reasons": {slug: "observed" for slug in listed}, "policy": None}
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
        elif p.get("observed"):
            reason = "observed"                  # nothing to select: an observed harness holds no switchable profile
            counts.setdefault("observed", 0)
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


def unidentified_live_advice(harness):
    """For a live sign-in that no stored profile or account record names: what to do about it.
    None when there is no live sign-in, or it has a name."""
    if harness not in ("claude", "codex"):
        return None
    record = live_record(harness)
    if record is None or active_slug(harness, record) is not None:
        return None
    if harness == "codex" and identity_of(record, harness)["plan"] == "api-key":
        return None      # an API key names no account; that is not a fault
    if harness == "claude":
        fix = ("run `claude` once so it refreshes and records the account, then run this again; if it stays "
               "unnamed, sign in with `ygg auth login --harness claude`")
    else:
        fix = f"sign in again with `ygg auth login --harness {harness}`"
    return (f"this host is signed in, but the account could not be identified: {fix}. "
            "`switch` to a stored account keeps this sign-in as an unbound-* profile.")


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
    native = live_record(harness)
    ident = identity_of(native, harness) if native is not None else None
    profiles = stored_profiles(harness)
    prov = load_provenance(harness)
    binding = active_slug(harness)
    for p in profiles:
        p["live"] = p["slug"] == binding
        p["stored_freshness"] = ("observed" if p.get("observed") else "unreadable" if p.get("unreadable")
                                 else ("expired" if p["expired"] else ("clock_fresh" if p.get("expires_at") else "unknown")))
        p["auth_health"] = ({"state": "unknown", "reason": "observed" if p.get("observed") else "unreadable"}
                            if p.get("unreadable") or p.get("observed")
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
    advice = unidentified_live_advice(harness) if ident else None
    if advice:
        out["live_unidentified"] = advice
    if harness == 'codex' and ident:
        native = live_record(harness)
        match = next((p for p in profiles if p['slug'] == binding and not p.get('unreadable')), None)
        out['native_vault_sync'] = ('missing' if match is None else
            'in_sync' if record_hash(read_json(match['path'])) == record_hash(native) else 'drift_reconcile_required')
    return out


def cmd_list(args):
    out = cmd_status(args)
    return {"harness": out["harness"], "profiles": out["profiles"]}



def _outranks(row, harness, local_epoch, of_record):
    """Does this peer keep the lineage rather than us? With a newer grant, always. With the
    same codex grant, only when the peer is its writer of record and this host is not: two
    hosts that never claimed it, or a claim held here, are not the peer's to take."""
    if row.get("host") == HOSTNAME or row.get("kind") != "writer":
        return False
    theirs = row.get("last_refresh_epoch") or 0
    if theirs > local_epoch:
        return True
    return (harness == "codex" and theirs == local_epoch and theirs > 0
            and of_record != HOSTNAME and row.get("of_record") == row.get("host"))


def _capture_election(harness, name):
    """One writer per lineage, decided when a grant is first stored. A peer that outranks
    this login keeps it: claiming it here too makes two writers, and each rotation then
    kills the other. The refusal records that peer as the writer, so a later `sync` pulls
    from it, asleep or not, and does not claim the grant after all. A newer native login
    here wins. A peer that does not answer does not block the capture."""
    record = live_record(harness, required=True)
    slug = identity_of(record, harness)["slug"]
    if is_reader_record(record) or not (name or slug):
        return
    slug = slug_for(name or slug)
    mine = _native_epoch(record) or 0
    of_record = get_writer(harness, slug)
    for row in fleet_evidence(harness, slug, _self_bytes()):
        if not _outranks(row, harness, mine, of_record):
            continue
        with fleet_lock():
            # A stored copy newer than the peer's keeps its stamp: only the login is declined.
            stored = local_lineage(harness, slug)[1]
            if stored is None or _outranks(row, harness, _native_epoch(stored) or 0, of_record):
                stamp_provenance(harness, slug, writer=row["host"], role="reader", source="election",
                                 declined_epoch=mine, writer_updated_at=time.time())
        newer = (row.get("last_refresh_epoch") or 0) > mine
        raise AuthError(5, f"{slug}: {row['host']} already writes this account with "
                           f"{'a newer' if newer else 'this same'} grant; not captured here. "
                           f"Run `ygg auth sync --harness {harness} --slug {slug}` to hold a reader copy.",
                        {"reason": "writer_elsewhere", "writer": row["host"]})


def cmd_capture(args):
    harness = require_capable(require_harness(args.harness), "capture", "capture")
    if harness == "codex" and not _READ_ONLY[0]:
        _capture_election(harness, args.name)
    with fleet_lock():
        got = capture(harness, name=args.name, lock_held=True)
    return {"captured": got["slug"], "path": got["path"], "email": got["email"], "plan": got["plan"]}


def cmd_switch(args):
    harness = require_capable(require_harness(args.harness), "switch", "switch")
    if not args.slug:
        raise AuthError(6, "switch needs a profile slug (see `list`)")
    slug = slug_for(args.slug)
    # Any host may switch to any stored account, and every host may run the same account at once. The one
    # real constraint is that a single host holds an account's refresh grant (the lineage writer) while
    # every other host holds an access-token reader copy. So the only refusal left is the one that
    # protects that: a FULL grant on this host for an account whose writer is a different host would be
    # a second refresh writer. A home assignment is advisory and never refuses a switch.
    writer = (get_writer(harness, slug)
              if os.path.exists(os.path.join(store_dir(harness), f"{slug}.json")) else None)
    if (writer and writer not in (HOSTNAME, "unknown") and not getattr(args, "force", False)
            and not _store_is_reader(harness, slug)):
        raise AuthError(
            6, f"{slug}'s refresh grant belongs to {writer!r} (single-writer lineage) and this host holds a full copy "
               f"rather than a reader copy. Run `sync` here to convert it to a reader copy, or --force (owner).")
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
        if p.get("unreadable") or p.get("observed"):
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
    # D18: a running native CLI may rewrite the live file at any moment, so
    # hold before the provider sees the grant (nothing rotated or written),
    # and pin the bytes and inode this gate validated.
    native_writer_hold(harness)
    snapshot = _validated_snapshot(harness, record)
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
        # The store first: the rotated grant must survive a hold below.
        atomic_write_json(os.path.join(store_dir(harness), slug + ".json"), fresh)
        stamp_provenance(harness, slug, record=fresh, source="exec-preflight-refresh",
                         writer_updated_at=time.time())
        try:
            _replace_native_auth(harness, fresh, snapshot)
        except AuthError as exc:
            exc.details = {**gate, **exc.details, "refresh_persisted": "store"}
            raise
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
    if args.typed_failure:
        raise AuthError(5, "typed consumer failure; account placement requires an explicit command",
                        {"reason": args.typed_failure, "event_id": args.event_id,
                         "observed_active_hash": args.observed_active_hash})
    # Validate metadata before any refresh or state write.
    policy = rotation_policy(harness)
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
                       "fallback": False},
        "policy": {"mode": policy["mode"], "automatic_fallback": policy["automatic_fallback"],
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


def device_login(harness, name=None, notify=True, force=False):
    """Codex device-code OAuth; the code is shown only on this terminal."""
    if HARNESSES[harness]["login"] is None:
        raise AuthError(4, f"login is not implemented for {harness}: {HARNESSES[harness]['live_note']}")

    if not force:
        _sign_in_gate(harness, name)

    code = _device_request()
    device_auth_id, user_code, interval = code["device_auth_id"], code["user_code"], code["interval"]

    print(f"  1) open  {CHATGPT_AUTH_BASE}/codex/device  in a browser")
    print(f"  2) enter the code:  {user_code}")
    print(f"  polling every {interval}s (timeout {DEVICE_CODE_TIMEOUT_SECONDS // 60} min)…", file=sys.stderr)
    deadline = time.time() + DEVICE_CODE_TIMEOUT_SECONDS
    auth_code_data = None
    while time.time() < deadline:
        auth_code_data = _device_poll_once(device_auth_id, user_code)
        if auth_code_data is not None:
            break
        sys.stderr.write(".")
        sys.stderr.flush()
        time.sleep(interval)
    if auth_code_data is None:
        raise AuthError(5, "timed out waiting for browser authorization")

    record = _device_exchange(auth_code_data)
    ident = identity_of(record)
    slug = slug_for(name) if name else ident["slug"] or "unnamed-account"
    return _device_store(harness, slug, record, ident)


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
    if _READ_ONLY[0]:
        raise AuthError(2, "HTTP POST is not allowed in read-only mode")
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


# Everything the provider says about a failure is data, and none of it leaves this process: a failure
# becomes a fixed sentence plus, when there is one, the numeric HTTP status. The reason phrase, the
# transport's message and the body are never copied into an error, a flow file or a notification.
def _device_failure(what, exc):
    """The AuthError for a failed provider call: fixed words and the numeric status only."""
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code if type(exc.code) is int and 100 <= exc.code <= 599 else 0
        return AuthError(5, f"{what} failed: HTTP {code}" if code else f"{what} failed",
                         {"reason": "http", "http": code or None})
    if isinstance(exc, (urllib.error.URLError, OSError)):
        return AuthError(5, f"{what} failed: provider unreachable", {"reason": "unreachable"})
    return AuthError(5, f"{what} failed: unexpected reply", {"reason": "unexpected_reply"})


DEVICE_FIELD_MAX = 256              # longest id or user code taken from the provider
DEVICE_INTERVAL_MIN_S, DEVICE_INTERVAL_MAX_S = 1, 60


def _device_text(value, what):
    """A required provider string: non-empty, bounded, printable. Anything else is a malformed reply."""
    if not isinstance(value, str) or not 1 <= len(value) <= DEVICE_FIELD_MAX or not value.isprintable():
        raise AuthError(5, f"device-code response malformed: {what}", {"reason": "unexpected_reply"})
    return value


def _device_interval(value):
    """The poll interval the provider asked for, as whole seconds inside [MIN, MAX]. Absent means the default;
    a number or numeric text is clamped; anything else is a malformed reply."""
    if value is None:
        return POLL_INTERVAL_SECONDS
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}(\.[0-9]{1,3})?", value.strip()):
        value = float(value)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or (isinstance(value, float) and not math.isfinite(value)):
        raise AuthError(5, "device-code response malformed: interval", {"reason": "unexpected_reply"})
    return int(min(max(value, DEVICE_INTERVAL_MIN_S), DEVICE_INTERVAL_MAX_S))


def _device_request():
    """Ask the provider for a device code: {device_auth_id, user_code, interval}, validated."""
    try:
        code = _device_post_json(f"{CHATGPT_AUTH_BASE}/api/accounts/deviceauth/usercode",
                                 {"client_id": CHATGPT_CLIENT_ID})
    except (urllib.error.URLError, OSError, ValueError, RecursionError) as exc:
        raise _device_failure("device-code request", exc)
    if not isinstance(code, dict):
        raise AuthError(5, "device-code response malformed: not an object", {"reason": "unexpected_reply"})
    user_code = code.get("user_code") if code.get("user_code") is not None else code.get("usercode")
    return {"device_auth_id": _device_text(code.get("device_auth_id"), "device_auth_id"),
            "user_code": _device_text(user_code, "user_code"),
            "interval": _device_interval(code.get("interval"))}


def _device_poll_once(device_auth_id, user_code):
    """One poll. Returns the authorization data when the human has approved, None while they have not (a
    refusal that means 'not yet', or a reply that is not the grant). Raises AuthError with reason `http` for any
    other refusal and `unreachable` for the network: fixed words and the numeric status only."""
    try:
        got = _device_post_json(f"{CHATGPT_AUTH_BASE}/api/accounts/deviceauth/token",
                                {"device_auth_id": device_auth_id, "user_code": user_code})
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 404):
            return None
        raise _device_failure("device poll", exc)
    except (urllib.error.URLError, OSError, ValueError, RecursionError) as exc:
        raise _device_failure("device poll", exc)
    if isinstance(got, dict) and all(isinstance(got.get(k), str) and got.get(k) for k in ("authorization_code", "code_challenge", "code_verifier")):
        return got
    return None


def _device_exchange(auth_code_data):
    """Trade the approved authorization for tokens; returns the record codex keeps."""
    try:
        tokens = _device_post_json(
            f"{CHATGPT_AUTH_BASE}/oauth/token",
            {"grant_type": "authorization_code", "code": auth_code_data["authorization_code"],
             "redirect_uri": f"{CHATGPT_AUTH_BASE}/deviceauth/callback",
             "client_id": CHATGPT_CLIENT_ID, "code_verifier": auth_code_data["code_verifier"]},
            as_form=True)
    except (urllib.error.URLError, OSError, ValueError, RecursionError) as exc:
        raise _device_failure("token exchange", exc)
    if not isinstance(tokens, dict) or not all(isinstance(tokens.get(k), str) and tokens.get(k)
                                               for k in ("access_token", "refresh_token", "id_token")):
        raise AuthError(5, "token exchange response missing required fields", {"reason": "unexpected_reply"})
    account_id = tokens.get("account_id")
    return {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": tokens["id_token"],
            "access_token": tokens["access_token"],
            "refresh_token": tokens["refresh_token"],
            "account_id": (account_id if isinstance(account_id, str) and account_id else None)
                          or identity_of(tokens).get("account_id") or "none",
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


# -- the stepped login ---------------------------------------------------------------------------
# State lives in one 0600 file per flow beside the store: `.login-<id>.json`. While the flow waits for the
# human it holds what the poll needs (the device_auth_id and the user code the provider issued). The user
# code is shown to the UI through the start/status response and kept here and nowhere else: it is never
# handed to a notification sink, and it is deleted the moment the flow ends. Once the grant has been stored
# the flow moves to the `finalizing` stage, which holds no secret at all; `ok` is published only after
# finalization (clearing a forget marker, telling the fleet) has finished, and a failure there is retried by
# the next status call without exchanging the single-use code again.
LOGIN_FINALIZE_WARNING = "the login is stored; finalizing it failed and will be retried on the next status call"


def _login_path(login_id):
    if not isinstance(login_id, str) or not LOGIN_ID_RE.fullmatch(login_id):
        raise AuthError(6, "login: that is not a login id", {"reason": "bad_login_id"})
    return os.path.join(store_dir("codex"), f".login-{login_id}.json")


def _login_view(doc):
    """The flow as a client sees it: state and what it needs to show, never anything the poll needs."""
    view = {"state": doc["state"], "harness": "codex", "login_id": doc["login_id"]}
    if doc["state"] == "pending" and doc.get("stage") is None:
        view["user_code"] = doc.get("user_code")
    view.update(verification_url=CHATGPT_AUTH_BASE + DEVICE_VERIFY_PATH, expires_at=doc.get("expires_at"),
                interval=doc.get("interval"))
    for key in ("stage", "logged_in", "identity", "captured_before_leaving", "propagated", "error", "warning"):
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
    """Request a device code and return at once. The caller shows the code and polls `device_login_status`.
    `notify` is accepted for symmetry with the blocking login and ignored: the code goes to the UI response only."""
    if harness != "codex":
        raise AuthError(6, f"login --start is the codex device flow; {harness} has its own login")
    if _READ_ONLY[0]:
        raise AuthError(2, "login --start is not allowed in read-only mode")
    if not force:
        _sign_in_gate(harness, name)
    _login_sweep()
    code = _device_request()
    now = time.time()
    doc = {"state": "pending", "login_id": os.urandom(16).hex(), "harness": harness, "name": name,
           "device_auth_id": code["device_auth_id"], "user_code": code["user_code"], "interval": code["interval"],
           "created_at": now, "expires_at": now + DEVICE_CODE_TIMEOUT_SECONDS, "last_polled_at": None,
           "propagate": bool(propagate)}
    atomic_write_json(_login_path(doc["login_id"]), doc)
    return _login_view(doc)


def _login_terminal(path, doc, state, **fields):
    """End the flow: record the outcome and delete everything the poll needed, the user code included."""
    doc.update(state=state, finished_at=time.time(), **fields)
    for gone in ("device_auth_id", "user_code", "stage", "warning"):
        doc.pop(gone, None)
    atomic_write_json(path, doc)
    return doc


def _login_finalize(path, doc):
    """Finish a stored login: lift the forget marker and tell the fleet. Idempotent, so a failure leaves the
    flow in its `finalizing` stage and the next status call simply runs it again."""
    try:
        extra = _login_finish("codex", {"logged_in": doc["logged_in"]}, propagate=bool(doc.get("propagate", True)))
    except Exception:       # whatever failed, none of its words are kept: the flow only says it will retry
        doc["warning"] = LOGIN_FINALIZE_WARNING
        atomic_write_json(path, doc)
        return _login_view(doc)
    if extra.get("propagated") is not None:
        doc["propagated"] = extra["propagated"]
    return _login_view(_login_terminal(path, doc, "ok"))


def device_login_status(login_id):
    """Poll the provider at most ONCE for this flow (none while it is finalizing, paced, expired or finished).
    pending | ok | expired | error; terminal answers are kept and repeated."""
    if _READ_ONLY[0]:
        raise AuthError(2, "login --status is not allowed in read-only mode")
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
        if doc.get("stage") == "finalizing":
            return _login_finalize(path, doc)
        now = time.time()
        if now >= doc["expires_at"]:
            return _login_view(_login_terminal(path, doc, "expired"))
        if doc.get("last_polled_at") and now - doc["last_polled_at"] < doc.get("interval", 0):
            return _login_view(doc)       # the provider's own pacing: not yet time to ask again
        doc["last_polled_at"] = now
        doc.pop("warning", None)
        try:
            granted = _device_poll_once(doc["device_auth_id"], doc["user_code"])
        except AuthError as exc:
            if exc.details.get("reason") == "http":
                return _login_view(_login_terminal(path, doc, "error", error=str(exc)))
            doc["warning"] = "device poll could not reach the provider"
            atomic_write_json(path, doc)
            return _login_view(doc)
        if granted is None:
            atomic_write_json(path, doc)
            return _login_view(doc)
        try:   # the authorization code is single-use: whatever happens next, this flow cannot poll again
            record = _device_exchange(granted)
        except AuthError as exc:
            return _login_view(_login_terminal(path, doc, "error", error=str(exc)))
        try:
            ident = identity_of(record)
            slug = slug_for(doc["name"]) if doc.get("name") else ident["slug"] or "unnamed-account"
            stored = _device_store("codex", slug, record, ident)
        except (AuthError, OSError, ValueError, KeyError, TypeError):
            return _login_view(_login_terminal(path, doc, "error", error="login failed: the account could not be stored"))
        # the grant is stored: from here the flow only finalizes, and holds nothing the poll needed
        for gone in ("device_auth_id", "user_code"):
            doc.pop(gone, None)
        doc.update(stage="finalizing", **stored)
        atomic_write_json(path, doc)
        return _login_finalize(path, doc)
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
    if _READ_ONLY[0]:
        raise AuthError(2, "fetch is not allowed in read-only mode")
    script_bytes = _self_bytes()
    writer = host
    ev = _remote_evidence(host, harness, slug, script_bytes)
    # A reader names its writer; so does a host whose own copy is not the writer's (`orphan`).
    named = ev.get({"reader": "writer", "orphan": "of_record"}.get(ev.get("kind")))
    if named and named != host:
        writer = named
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
ACCESS_SERVE_FLOOR_S = 3600          # with less left, a held renewal is an error, not a deferral


def _self_bytes():
    """This script's own bytes. Sent over ssh so a peer runs exactly this revision."""
    piped = globals().get("_YGG_PIPED_SOURCE")   # set by REMOTE_BOOTSTRAP on a peer
    if piped:
        return piped
    try:
        with open(os.path.abspath(__file__), "rb") as f:
            return f.read()
    except (OSError, NameError):
        raise AuthError(5, "this script was piped to python without its bootstrap and cannot send itself "
                           "on to a peer; run an installed copy", {"reason": "no_self_source"})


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


def _require_same_codex_account(harness, first, second):
    """Refuse ambiguous or colliding Codex lineages before mutation."""
    if harness != "codex" or first is None or second is None:
        return
    a = identity_of(first, harness).get("account_id")
    b = identity_of(second, harness).get("account_id")
    if not a or not b or a == "none" or b == "none" or a != b:
        raise AuthError(5, "account identity collision or missing account id; sync held",
                        {"reason": "identity_collision"})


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
    if len(found) > 1:
        _require_same_codex_account(harness, found[0][1], found[1][1])
    return max(found, key=lambda c: ((_native_epoch(c[1]) or 0), c[0] == "live"))


def _restart_codex_for(harness):
    if harness == "codex":
        # codex app-server daemons cache the grant they were started with; a
        # rotated-out grant left in a daemon's memory fails its next refresh.
        stop_codex_daemons(os.path.dirname(HARNESSES[harness]["auth_file"](harness)))


def _persist_writer(harness, slug, rec, refreshed):
    """Keep this host's writer copy canonical. A refresh also rewrites the live
    file when it IS this lineage, and restarts the daemons that cache it."""
    if _READ_ONLY[0]:
        return
    live = live_record(harness)
    if live is not None and identity_of(live, harness)["slug"] == slug:
        _require_same_codex_account(harness, live, rec)
    snapshot = None
    if refreshed:
        live = live_record(harness)
        if live is not None and identity_of(live, harness)["slug"] == slug:
            _require_same_codex_account(harness, live, rec)
            # The bytes and inode this validation saw; replacement compares
            # against them immediately before the rename.
            snapshot = _validated_snapshot(harness, live)
    atomic_write_json(_store_path(harness, slug), rec)
    stamp_provenance(harness, slug, record=rec, writer=HOSTNAME, role="writer",
                     source="refresh" if refreshed else "capture", writer_updated_at=time.time(),
                     **({"family": claude_family(rec)} if harness == "claude" else {}))
    if harness == "claude":
        recovery = os.path.join(store_dir("claude"), ".recovery", record_hash(rec) + ".json")
        if os.path.exists(recovery):
            os.unlink(recovery)
    if refreshed and snapshot is not None:
        # The fresh grant is already in the store, so a hold here loses no
        # rotated grant; the live file is left to its native owner.
        _replace_native_auth(harness, rec, snapshot)
        _restart_codex_for(harness)


def _deferred_access(harness, slug, src, rec, exp):
    """A renewal is due but a native CLI holds the live file. Handing out the token that
    is already there rotates nothing, so while it has enough life left it is served as it
    is, with the reason. None: nothing holds the renewal, or too little is left to serve."""
    live = live_record(harness)
    if live is None or identity_of(live, harness)["slug"] != slug:
        return None
    try:
        native_writer_hold(harness)
        return None
    except AuthError as hold:
        if exp is None or exp - time.time() <= ACCESS_SERVE_FLOOR_S:
            return None
        if src == "live":
            _persist_writer(harness, slug, rec, refreshed=False)
        return {**access_bundle(rec, harness, slug), "renewal_deferred": hold.details.get("reason"),
                "renewal_deferred_note": str(hold)[:200]}


def _writer_access(harness, slug):
    """Writer side. Returns (access bundle, refreshed?) for a lineage this host
    refreshes. A READ never rotates: the grant runs only when the access token is
    near expiry, and waits while a native CLI holds the live file (the bundle then
    carries `renewal_deferred`). The refresh token is never in the return value."""
    with fleet_lock():
        src, rec = local_lineage(harness, slug)
        if rec is None:
            raise AuthError(6, f"no {slug} lineage on this host", {"reason": "no_lineage"})
        if is_reader_record(rec):
            writer = get_writer(harness, slug)
            raise AuthError(6, f"{slug} is a reader copy here; its writer is {writer}",
                            {"reason": "not_writer", "writer": writer})
        of_record = get_writer(harness, slug)
        if harness != "claude" and of_record not in (None, HOSTNAME):
            # A full grant, but the election gave the lineage to another host. Serving it
            # would stamp this host as the writer again. (claude follows the newest login.)
            raise AuthError(6, f"{slug}: the writer of record is {of_record}, not this host",
                            {"reason": "not_writer", "writer": of_record})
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
        # Asked before the fleet is: while this holds, nothing is presented, so no peer
        # (asleep or not) has a say in handing out what is already here.
        deferred = _deferred_access(harness, slug, src, rec, exp)
        if deferred is not None:
            return deferred, False
        why = _refresh_gate(fleet_evidence(harness, slug, _self_bytes()), _native_epoch(rec) or 0,
                            strict=harness != "claude")
        if why:
            raise AuthError(5, f"refresh held for {slug}: {why}",
                            {"reason": "held_unproven", "waiting_on_peer": why.startswith("a peer is unreachable")})
        live = live_record(harness)
        if live is not None and identity_of(live, harness)["slug"] == slug:
            # A refresh here would end in replacing native auth. Hold before
            # the provider sees the grant, so nothing is rotated or written.
            native_writer_hold(harness)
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
    _require_same_codex_account(harness, local, rec)
    if live_here:
        _require_same_codex_account(harness, live, rec)
    if not supersede:
        if local is not None and not is_reader_record(local) and (_native_epoch(local) or 0) >= new_epoch:
            raise AuthError(5, f"this host holds a writer grant for {slug} at least as new as {writer}'s; "
                               "not demoting it", {"reason": "local_writer_newer"})
        if live_here and not is_reader_record(live) and (_native_epoch(live) or 0) >= new_epoch:
            raise AuthError(5, f"the live {slug} login here is a writer at least as new as {writer}'s; "
                               "not demoting it", {"reason": "live_writer_newer"})
    replace_live = live_here and record_hash(live) != record_hash(rec)
    snapshot = None
    if replace_live:
        native_writer_hold(harness)    # held before any write
        snapshot = _validated_snapshot(harness, live)
    atomic_write_json(_store_path(harness, slug), rec)
    stamp_provenance(harness, slug, record=rec, writer=writer, role="reader",
                     source="sync", writer_updated_at=time.time())
    # Rewrite the live file and restart the daemons that cache it ONLY when the record
    # actually changed. A reader pulls every run; restarting on an unchanged record would
    # interrupt running codex work every few hours for nothing.
    if replace_live:
        _replace_native_auth(harness, rec, snapshot)
        _restart_codex_for(harness)
        if is_claude:
            claude_apply_account(slug)
    _merge_peer_usage(harness, slug, bundle.get("usage"), writer)
    return {"slug": slug, "writer": writer, "access_expires_at": bundle.get("access_expires_at")}


SSH_REJECTIONS = ("Permission denied", "Host key verification failed")


def pull_access(harness, slug, writer, script_bytes):
    """Ask the writer for its current access bundle over ssh. The writer runs THIS
    revision from stdin, so no remote install is needed. The bundle is parsed here
    and never printed; the refresh grant is never requested."""
    last, refusal, unreachable = "no destination tried", {}, True
    for dest in ssh_dest_candidates(writer):
        proc = peer_script(dest, ["access", "--harness", harness, "--slug", slug, "--for-reader", "--json"],
                           script_bytes, timeout=60)
        if proc is None:
            last = f"ssh {dest} timed out"
            continue
        if proc.returncode != 0:
            try:     # the writer's own refusal, with its reason; anything else is ssh's stderr
                error = json.loads(proc.stdout.decode("utf-8"))["error"]
                last = f"ssh {dest}: {str(error['message'])[:200]}"
                refusal = {"writer_reason": error.get("reason"), "named_writer": error.get("writer"),
                           "waiting_on_peer": bool(error.get("waiting_on_peer"))}
                unreachable = False
            except (ValueError, KeyError, TypeError, AttributeError):
                said = proc.stderr.decode("utf-8", "replace")
                last = f"ssh {dest}: {said.strip()[-200:] or proc.returncode}"
                # 255 is ssh itself failing. A rejected key is a fault to fix, not a sleeping host.
                if proc.returncode != 255 or any(s in said for s in SSH_REJECTIONS):
                    unreachable = False
            continue
        try:
            bundle = json.loads(proc.stdout.decode("utf-8"))
        except ValueError:
            last, unreachable = f"{dest}: unparseable access bundle", False
            continue
        remember_ssh_dest(dest)
        return bundle
    raise AuthError(5, f"could not pull {slug} access from {writer}: {last}",
                    {"reason": "pull_failed", "writer_reason": None, **refusal,
                     "writer_unreachable": unreachable})


def _pull_from(harness, slug, writer, script_bytes, local_epoch):
    """Become (or stay) a reader of `writer`. A full copy of the very grant the writer holds
    may be replaced by the reader copy: nothing is lost with it."""
    bundle = pull_access(harness, slug, writer, script_bytes)
    same = (harness == "codex" and local_epoch > 0
            and _native_epoch({"last_refresh": bundle.get("last_refresh")}) == local_epoch)
    apply_reader_bundle(harness, slug, bundle, writer, supersede=same)


def local_evidence(harness, slug):
    """What this host holds for one account: kinds and times only, never a token."""
    if harness in NO_PROFILE_HARNESSES:
        return {"kind": "absent"}
    if harness in KEY_STORE_HARNESSES:    # an observed key store: a public label names a record; no record is opened
        return {"kind": "observed" if resolve_slug(harness, slug) is not None else "absent"}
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
        proc = peer_script(dest, ["evidence", "--harness", harness, "--slug", slug, "--json"],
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


# Reasons a pulled copy cannot be installed that lie with THIS host's live file, not with the grant.
LOCAL_HOLDS = ("native_cli_running", "native_cli_unverifiable")


def _held_here(slug, writer, exc):
    """The `sync` row for a local hold. A running CLI is a wait; a process table that cannot be
    read is a fault and is raised as it is."""
    if exc.details.get("reason") != "native_cli_running":
        raise exc
    return {"slug": slug, "state": "local_deferred", "writer": writer, "note": str(exc)[:200]}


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
        if exc.details.get("reason") in LOCAL_HOLDS:
            raise          # a newer copy is there; only this host's live file is in the way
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
    if harness in NO_ROSTER_HARNESSES:    # an observed harness has no roster: a sidecar there is never read
        return {}
    try:
        doc = read_json(_forgotten_path(harness))
    except (OSError, ValueError):
        return {}
    return {k: float(v) for k, v in doc.items() if isinstance(doc, dict) and isinstance(v, (int, float))} if isinstance(doc, dict) else {}


def _set_forgotten(harness, slug, ts=None, clear=False):
    if harness in NO_ROSTER_HARNESSES:
        return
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


def _stored_record_path(harness, slug):
    """Where a stored account's record lives. An observed key store names records by public label, so the label is
    resolved through the one catalogue to its storage stem (a directory listing; no record is opened); a label the
    catalogue does not hold has no path."""
    if harness in NO_PROFILE_HARNESSES:
        return None
    if harness in KEY_STORE_HARNESSES:
        stem = resolve_slug(harness, slug)
        return None if stem is None else os.path.join(store_dir(harness), stem + ".json")
    return os.path.join(store_dir(harness), f"{slug}.json")


def _slug_mtime(harness, slug):
    """When this host last wrote the account: its stored file, else the live file it is."""
    for path in (_stored_record_path(harness, slug), HARNESSES[harness]["auth_file"](harness)):
        if path is None:
            continue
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
    if _READ_ONLY[0]:
        raise AuthError(2, "forget is not allowed in read-only mode")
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
        proc = peer_script(dest, ["slugs", "--harness", harness, "--json"], script_bytes, timeout=40)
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
            proc = peer_script(dest, argv, script_bytes, timeout=120)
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
            try:
                _pull_from(harness, slug, writer, script_bytes, _native_epoch(rec) or 0)
            except AuthError as exc:
                named = exc.details.get("named_writer")
                if exc.details.get("writer_reason") != "not_writer" or named in (None, writer, HOSTNAME):
                    raise
                writer = named          # the host asked has handed the lineage on: follow it once
                _pull_from(harness, slug, writer, script_bytes, _native_epoch(rec) or 0)
            return {"slug": slug, "state": "reader_pulled", "writer": writer}
        except AuthError as exc:
            if exc.details.get("reason") in LOCAL_HOLDS:
                return _held_here(slug, writer, exc)
            deferred = {"slug": slug, "state": "writer_deferred", "writer": writer, "note": str(exc)[:200]}
            if exc.details.get("writer_reason") == "native_cli_running" or exc.details.get("waiting_on_peer"):
                # The writer is alive and holding its own renewal: nothing to recover.
                return deferred
            unreachable = bool(exc.details.get("writer_unreachable"))
            if not is_reader_record(rec):
                return {"slug": slug, "state": "orphan_unresolved", "writer": writer,
                        "note": str(exc)[:160], "writer_unreachable": unreachable}
            try:
                return recover_lineage(harness, slug, script_bytes, exc)
            except AuthError as failed:
                if failed.details.get("reason") in LOCAL_HOLDS:
                    return _held_here(slug, writer, failed)
                # A writer that does not answer proves nothing about its grant.
                if not unreachable:
                    raise
                return deferred
    # A writer-capable copy that another host holds a NEWER grant for is a rotated-out
    # member of the family. Presenting it can make the provider revoke the whole family,
    # so it is never refreshed here: it is demoted by pulling from the newest writer.
    local_epoch = _native_epoch(rec) or 0
    # claude: asking every peer on every tick would wake a laptop for nothing; the question
    # "does someone hold a newer grant" is asked at most every CLAUDE_DISCOVERY_EVERY_S.
    ask_peers = harness != "claude" or _due("peers:" + slug, 0 if force else CLAUDE_DISCOVERY_EVERY_S)
    rows = fleet_evidence(harness, slug, script_bytes) if ask_peers else []
    newer = [r for r in rows if _outranks(r, harness, local_epoch, of_record)]
    if newer:
        best = max(newer, key=lambda r: r["last_refresh_epoch"])
        try:
            _pull_from(harness, slug, best["host"], script_bytes, local_epoch)
            return {"slug": slug, "state": "superseded_moved", "writer": best["host"]}
        except AuthError as exc:
            return {"slug": slug, "state": "superseded_unresolved", "writer": best["host"],
                    "note": str(exc)[:160]}
    # read the family we last announced BEFORE _writer_access, which stamps provenance itself
    prev = (load_provenance(harness).get(slug) or {}).get("family") if harness == "claude" else None
    try:
        _bundle, refreshed = _writer_access(harness, slug)
        row = {"slug": slug, "state": "writer_refreshed" if refreshed else "writer_fresh"}
        if _bundle.get("renewal_deferred"):
            row.update(state="writer_deferred", note=_bundle["renewal_deferred_note"])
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
    if harness in NO_PROFILE_HARNESSES:
        return []
    if harness in KEY_STORE_HARNESSES:         # observed key stores: only public labels, never a raw file name
        return sorted(e.label for e in _observed_store(harness, read=False) if not isinstance(e.rec, _Overflow))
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
    if by is not None:
        if not valid_host(by) or '@' in by:
            return None
        hosts = {host.rsplit('@', 1)[-1] for host in (HOSTNAME, *load_fleet_hosts())}
        if by not in hosts:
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
    if not valid_host(HOSTNAME) or '@' in HOSTNAME:
        raise AuthError(6, "router-policy: invalid local fleet name")
    if mode is not None and mode not in ROUTER_POLICY_MODES:
        raise AuthError(6, f"router-policy: mode must be one of {', '.join(ROUTER_POLICY_MODES)}", {"reason": "bad_mode"})
    if _READ_ONLY[0]:
        raise AuthError(2, "router-policy set is not allowed in read-only mode")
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
    if _READ_ONLY[0]:       # pulling a peer's policy writes the local file: a read-only process never does
        return None
    if not _due("router-policy:codex", 0 if force else ROUTER_POLICY_EVERY_S):
        return None
    best, source = load_router_policy()[0], None
    for host in load_fleet_hosts():
        if host == HOSTNAME:
            continue
        for dest in ssh_dest_candidates(host):
            proc = peer_script(dest, ["router-policy", "--harness", "codex", "--json"], script_bytes, timeout=40)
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
ACCOUNT_HARNESSES = ("claude", "codex", "zcode", "agy", "vercel", "opencode", "jev", "juice", "autoclaw")


def _window_view(w):
    if not isinstance(w, dict) or not isinstance(w.get("used_percent"), (int, float)):
        return None
    return {"used_percent": float(w["used_percent"]), "resets_at": _parse_reset_epoch(w.get("reset_at") if w.get("reset_at") is not None else w.get("resets_at")),
            "window_minutes": w.get("window_minutes"), "reset_in_minutes": w.get("reset_in_minutes")}


def _normalize_usage_windows(usage):
    """Normalize both fresh and cached/peer windows at the document boundary."""
    if not isinstance(usage, dict):
        return {}
    def clean(w):
        if not isinstance(w, dict):
            return w
        out = {k: v for k, v in w.items() if k != "reset_at"}
        out["resets_at"] = _parse_reset_epoch(w.get("resets_at") if w.get("resets_at") is not None else w.get("reset_at"))
        return out
    out = dict(usage)
    for key in ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet"):
        if key in out:
            out[key] = clean(out[key])
    if isinstance(out.get("windows"), list):
        out["windows"] = [clean(w) for w in out["windows"]]
    return out


# ── Codex banked reset credits ────────────────────────────────────────────────────────────
# A reset credit is a grant from the provider: a COUNT of resets the account may redeem, not how
# full a window is. The usage endpoint reports it beside the rate-limit windows; a snapshot keeps
# the count and the weekly headroom as plain numbers so a reader of the account document (or of a
# peer's cached reading) can decide whether `redeem` is worth calling without re-deriving either.
def _credit_count(credits):
    """A whole number >= 0, or None when the count is unknown."""
    n = credits.get("available_count") if isinstance(credits, dict) else None
    return n if type(n) is int and n >= 0 else None


def _banked_fields(snap):
    """{banked_reset_credits:int, banked_weekly_left:int|None} for one measured snapshot, derived
    from the raw fields when a snapshot predates them (an older cache, an older peer)."""
    snap = snap if isinstance(snap, dict) else {}
    count = snap.get("banked_reset_credits")
    if count == 0 and _credit_count(snap.get("reset_credits")) is None:
        count = None
    if not (type(count) is int and count >= 0):
        count = _credit_count(snap.get("reset_credits"))
    left = snap.get("banked_weekly_left")
    if not (type(left) in (int, float) and not isinstance(left, bool)):
        sw = snap.get("secondary")
        used = sw.get("used_percent") if isinstance(sw, dict) else None
        left = round(max(0, 100 - used)) if type(used) in (int, float) else None
    return {"banked_reset_credits": count, "banked_weekly_left": None if left is None else round(left)}


CODEX_PLANS = ("free", "plus", "pro", "team", "business", "enterprise", "edu", "unknown")


def _codex_plan(value):
    """The plan label a reader may see: one word of a closed vocabulary, never the provider's own text."""
    return value if isinstance(value, str) and value in CODEX_PLANS else "unknown"


def _banked_view(src):
    """The credit fields a codex usage view adds: count, weekly headroom, the plan, and whether
    a redeem is worth attempting (a paid plan with at least one credit). With no reading at all
    there is no plan to name."""
    fields = _banked_fields(src)
    plan = _codex_plan(src.get("plan_type")) if isinstance(src, dict) and src else None
    return {**fields, "plan_type": plan,
            "redeemable": (fields["banked_reset_credits"] or 0) > 0 and plan in CODEX_PLANS[1:-1]}


def _codex_reading_valid(snap):
    """A codex measurement counts only when it carries quota evidence: a rate_limit object with at least one
    window whose used_percent is a finite number in range. An HTTP 200 whose body is an error object, or a
    rate_limit that says nothing, is a failure, never a reading of zero."""
    return bool(snap.get("ok")) and any(
        isinstance(w, dict) and _obs_num(w.get("used_percent"), 0, 100) is not None
        for w in (snap.get("primary"), snap.get("secondary")))


def usage_view(snap, cached_at=None, with_banked=False):
    """A measurement (fresh or cached) in the one shape every consumer reads. `with_banked` adds the
    codex reset-credit fields (the other harnesses have no such grant)."""
    if not isinstance(snap, dict):
        return {"measured": False, "banked_resets": None, **(_banked_view(None) if with_banked else {})}
    ok = bool(snap.get("ok"))
    src = snap if ok else (snap.get("last_known") or {})
    banked_resets = _banked_fields(src)["banked_reset_credits"]
    view = {"measured": ok, "observed_at": src.get("observed_at") or cached_at,
            "limit_reached": src.get("limit_reached") if type(src.get("limit_reached")) is bool else None,
            "five_hour": _window_view(src.get("primary")), "seven_day": _window_view(src.get("secondary")),
            "seven_day_opus": _window_view(src.get("seven_day_opus")),
            "seven_day_sonnet": _window_view(src.get("seven_day_sonnet")),
            "banked_resets": banked_resets,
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
            if snap.get("ok") and not _codex_reading_valid(snap):
                snap = {"ok": False, "error": "the usage reply carried no quota evidence"}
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
# A local relay is reached directly: no environment proxy may stand between this process and a loopback address.
_RELAY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirect)


_UNREAD = object()   # the body could not be read at all (truncated, reset, over the bound)


_CONTENT_LENGTH_RE = re.compile(r"[0-9]{1,12}")


def _observer_body(resp, reject_exponents=False):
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
        def parse_number(value):
            if "e" in value.lower():
                raise ValueError("exponent not accepted")
            return float(value)
        return json.loads(text, **({"parse_float": parse_number} if reject_exponents else {})) if text.strip() else None
    except (ValueError, RecursionError):
        return None


def _juice_mcp_body(resp, request_id, deadline, sock=None):
    """Read one matching MCP response, bounding both elapsed time and total bytes."""
    raw = bytearray()
    event = []
    mode = None
    scan = 0
    skip_lf = False

    def parse(payload):
        def number(value):
            if "e" in value.lower():
                raise ValueError("exponent not accepted")
            return float(value)
        try:
            return json.loads(payload, parse_float=number)
        except (ValueError, RecursionError, UnicodeError):
            return None

    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _UNREAD
            # HTTPResponse.read1 performs at most one underlying read. Set its socket
            # timeout to the remaining wall time, including after every heartbeat.
            if sock is not None and getattr(sock, "fileno", lambda: -1)() != -1:
                sock.settimeout(remaining)
            read = getattr(resp, "read1", resp.read)
            chunk = read(min(4096, OBSERVE_MAX_BODY + 1 - len(raw)))
            if time.monotonic() >= deadline:
                return _UNREAD
            if not chunk:
                if mode == "sse":
                    return None
                headers = getattr(resp, "headers", None)
                declared = headers.get("Content-Length") if headers is not None else None
                if declared is not None and (not isinstance(declared, str)
                        or not _CONTENT_LENGTH_RE.fullmatch(declared.strip())
                        or int(declared.strip()) != len(raw)):
                    return _UNREAD
                return parse(bytes(raw)) if raw.strip() else None
            raw.extend(chunk)
            if len(raw) > OBSERVE_MAX_BODY:
                return _UNREAD
            if mode is None and raw.lstrip():
                mode = "json" if raw.lstrip().startswith((b"{", b"[")) else "sse"
            if mode != "sse":
                continue
            while True:
                if skip_lf:
                    if scan == len(raw):
                        break
                    if raw[scan] == 10:
                        scan += 1
                    skip_lf = False
                end = scan
                while end < len(raw) and raw[end] not in (10, 13):
                    end += 1
                if end == len(raw):
                    break
                line = bytes(raw[scan:end])
                scan = end + 1
                skip_lf = raw[end] == 13
                if not line:
                    if event:
                        doc = parse(b"\n".join(event))
                        event.clear()
                        if (isinstance(doc, dict) and type(doc.get("id")) is type(request_id)
                                and doc.get("id") == request_id and ("result" in doc or "error" in doc)):
                            return doc
                elif line.startswith(b"data:"):
                    value = line[5:]
                    event.append(value[1:] if value.startswith(b" ") else value)
    except (OSError, http.client.HTTPException, ValueError):
        return _UNREAD


def _observer_http_request(method, url, headers=None, body=None, timeout=12, opener=None, deadline=None, watchdog=None):
    """(status, parsed-json|None). Replaceable in tests. The ONE transport every observer shares, defensive once:
    it never raises, never follows a redirect, never reads more than a bounded body, never echoes anything the
    transport said about a failure, and returns a body ONLY for a 2xx reply. A non-2xx reply (a refused redirect
    included) is its numeric status and nothing else, so no observer can copy remote text from a failure."""
    data = json.dumps(body).encode() if body is not None else None
    deadline = deadline if deadline is not None else time.monotonic() + timeout
    try:
        req = urllib.request.Request(url, data=data, method=method, headers={"Accept": "application/json", **(headers or {}),
                                     **({"Content-Type": "application/json"} if data is not None else {})})
        with (opener or _OBSERVER_OPENER).open(req, timeout=timeout) as resp:
            sock = watchdog.current_socket() if watchdog is not None else None
            doc = (_juice_mcp_body(resp, body.get("id"), deadline, sock=sock)
                   if url == f"{JUICE_BASE}/mcp" and isinstance(body, dict)
                   else _observer_body(resp))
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


class _JuiceWatchdog:
    """Interrupt an in-flight connection and wake the caller at the absolute deadline."""
    def __init__(self):
        self.connection = None
        self.response_socket = None
        self.expired = threading.Event()
        self.lock = threading.Lock()

    def register(self, connection):
        with self.lock:
            self.connection = connection
            expired = self.expired.is_set()
        if expired:
            self.interrupt()

    def register_socket(self, sock):
        with self.lock:
            self.response_socket = sock
            expired = self.expired.is_set()
        if expired:
            self.interrupt()

    def current_socket(self):
        with self.lock:
            return self.response_socket or getattr(self.connection, "sock", None)

    def interrupt(self):
        self.expired.set()
        with self.lock:
            connection = self.connection
            sock = self.response_socket or getattr(connection, "sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


def _juice_opener(watchdog):
    class Connection(http.client.HTTPSConnection):
        def __init__(self, host, port=None, **kwargs):
            self.ssl_context = kwargs.get("context") or ssl.create_default_context()
            kwargs["context"] = self.ssl_context
            super().__init__(host, port=port, **kwargs)
            watchdog.register(self)

        def connect(self):
            http.client.HTTPConnection.connect(self)
            watchdog.register_socket(self.sock)
            if watchdog.expired.is_set():
                watchdog.interrupt()
                raise TimeoutError()
            self.sock = self.ssl_context.wrap_socket(
                self.sock, server_hostname=self.host, do_handshake_on_connect=False
            )
            watchdog.register_socket(self.sock)
            if watchdog.expired.is_set():
                watchdog.interrupt()
                raise TimeoutError()
            self.sock.do_handshake()

    class Handler(urllib.request.HTTPSHandler):
        def __init__(self):
            self.ssl_context = ssl.create_default_context()
            super().__init__(context=self.ssl_context)

        def https_open(self, req):
            return self.do_open(Connection, req, context=self.ssl_context)

    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirect, Handler)


_ORIGINAL_OBSERVER_OPENER = _OBSERVER_OPENER


def observer_http(method, url, headers=None, body=None, timeout=12, opener=None):
    if url != f"{JUICE_BASE}/mcp" or not isinstance(body, dict):
        return _observer_http_request(method, url, headers, body, timeout, opener)
    deadline = time.monotonic() + timeout
    watchdog = _JuiceWatchdog()
    done = threading.Event()
    result = []
    selected = opener or _OBSERVER_OPENER
    if selected is _ORIGINAL_OBSERVER_OPENER:
        selected = _juice_opener(watchdog)

    def request():
        try:
            result.append(_observer_http_request(method, url, headers, body, timeout, selected, deadline, watchdog))
        finally:
            done.set()

    def expire():
        watchdog.interrupt()
        done.set()

    timer = threading.Timer(max(0, deadline - time.monotonic()), expire)
    timer.daemon = True
    timer.start()
    worker = threading.Thread(target=request, daemon=True)
    worker.start()
    try:
        done.wait()
        if watchdog.expired.is_set() or time.monotonic() >= deadline or not result:
            return None, None
        return result[0]
    finally:
        timer.cancel()


OBSERVE_NUM_LIMIT = 10 ** 15      # beyond this a JSON number is not a reading (and not exactly representable as a float)


def _obs_num(v, lo=None, hi=None):
    """A finite JSON number inside [lo, hi], or None. Never raises: an integer is range-checked as an integer
    before anything converts it to a float (a 400-digit integer is a refusal, not an OverflowError)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if abs(v) > OBSERVE_NUM_LIMIT or (lo is not None and v < lo) or (hi is not None and v > hi):
        return None
    return v


def _win(name, used, resets_at=None, window_minutes=None, **extra):
    return {"name": name, "used_percent": None if used is None else max(0.0, min(100.0, float(used))),
            "resets_at": _parse_reset_epoch(resets_at), "window_minutes": window_minutes, **extra}


def _observed_usage(windows, level=None, error=None, observed_at=None):
    """Windows -> the shared usage shape: the generic `windows` list, plus five_hour/seven_day when present."""
    by = {w["name"]: w for w in windows}
    pick = lambda *names: next((by[n] for n in names if n in by and by[n]["used_percent"] is not None), None)
    shape = lambda w: None if w is None else {k: w[k] for k in ("used_percent", "resets_at", "window_minutes")}
    return {"measured": error is None and bool(windows), "observed_at": int(observed_at or time.time()),
            "five_hour": shape(pick("5h")), "seven_day": shape(pick("week", "7d")), "seven_day_opus": None,
            "seven_day_sonnet": None, "windows": windows, "level": level, "error": error, "stale": False}


def _bind_digest(secret, salt):
    if salt == "juicehmac":
        return hmac.new(str(secret).encode(), b"ygg-auth juice usage cache v1", hashlib.sha256).hexdigest()[:32]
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


OBSERVER_CACHE_VERSION = 3     # an entry without this version was written by a build that sanitised less: never served, never carried forward


def _finite_number(v):
    """A timestamp or count that is a reading: THE bounded-number helper (`_obs_num`), as a predicate."""
    return _obs_num(v) is not None


def _cache_entry(cache, slug):
    """The entry for a slug, or None when it is absent, malformed or of another cache version. The entry's
    timestamp must be a bounded number: any other type (a list, text, a boolean) or size makes it unusable."""
    e = cache.get(slug)
    ok = isinstance(e, dict) and e.get("v") == OBSERVER_CACHE_VERSION and type(e.get("v")) is int and _finite_number(e.get("at"))
    return e if ok else None


def _clean_refresh_note(ref):
    """{ok, reason, http, at} rebuilt from declared members, or None when it is not one."""
    if not isinstance(ref, dict) or not isinstance(ref.get("ok"), bool) or not _finite_number(ref.get("at")):
        return None
    reason, http = ref.get("reason"), ref.get("http")
    if ref["ok"]:
        return {"ok": True, "at": ref["at"]}
    if not isinstance(reason, str) or reason not in REFRESH_FAILURES:
        return None
    if http is not None and (type(http) is not int or not 100 <= http <= 599):
        return None
    return {"ok": False, "reason": reason, "http": http, "at": ref["at"]}


def _clean_bind(b):
    return ({"salt": b["salt"], "digest": b["digest"]}
            if isinstance(b, dict) and isinstance(b.get("salt"), str) and isinstance(b.get("digest"), str)
            and re.fullmatch(r"[0-9A-Za-z]{1,64}", b["salt"])
            and re.fullmatch(r"[0-9a-f]{32}" if b["salt"] == "juicehmac" else r"[0-9a-f]{64}", b["digest"]) else None)


def _clean_observed_entry(e, clean_usage):
    """THE entry sanitizer of an observed key store, used on every read AND before every write: an entry rebuilt
    from its DECLARED members only (v, at, usage, refresh, _bind): nothing else in the stored entry, and nothing
    but declared fields inside its reading, survives. An entry that is not of this version, or a reading or a
    note that does not validate, discards the whole entry (it is simply measured again)."""
    if not (isinstance(e, dict) and e.get("v") == OBSERVER_CACHE_VERSION and type(e.get("v")) is int and _finite_number(e.get("at"))):
        return None
    out = {"v": OBSERVER_CACHE_VERSION, "at": e["at"]}
    if "usage" in e:
        usage = clean_usage(e["usage"])
        if usage is None:
            return None
        out["usage"] = usage
    if "refresh" in e:
        ref = _clean_refresh_note(e["refresh"])
        if ref is None:
            return None
        out["refresh"] = ref
    if "_bind" in e:
        bind = _clean_bind(e["_bind"])
        if bind is None:
            return None
        out["_bind"] = bind
    if clean_usage is _clean_juice_usage:
        if not 0 <= out["at"] < 10 ** 10 or ("refresh" in out and not 0 <= out["refresh"]["at"] < 10 ** 10):
            return None
        out["at"] = int(out["at"])
        if "refresh" in out:
            out["refresh"]["at"] = int(out["refresh"]["at"])
    return out


def _read_observer_cache(path, harness=None, strict=False):
    """The entries of the current version and nothing else. Whatever an older build wrote (an entry with no
    version or another one, a file that is not an object) is dropped HERE, so no later merge can carry it into
    a rewritten file. For an observed key store (`harness` given) every surviving entry is also REBUILT from its
    declared members, and only a key that is one of this harness's public labels survives, so neither an
    undeclared member nor a foreign key ever reaches a reader or a rewritten file. A missing file is an empty
    cache; with `strict` any OTHER failure to read it is raised (OSError), so a writer can tell "nothing was
    stored" from "what is stored could not be read" and never replaces the second with the first."""
    try:
        cache = read_json(path) or {}
    except FileNotFoundError:
        return {}
    except OSError:
        if strict:
            raise
        return {}
    except ValueError:
        return {}
    if not isinstance(cache, dict):
        return {}
    clean_usage = OBSERVED_USAGE_CLEANERS.get(harness)
    if clean_usage is not None and harness in LABELLED_HARNESSES:
        label_re = re.compile(re.escape(harness) + r"-[0-9a-f]{8}", re.ASCII)
    elif clean_usage is not None:
        label_re = re.compile(re.escape(harness), re.ASCII)
    else:
        label_re = None
    out = {}
    for k in cache:
        if not isinstance(k, str) or (label_re is not None and not label_re.fullmatch(k)) or (e := _cache_entry(cache, k)) is None:
            continue
        if clean_usage is not None:
            e = _clean_observed_entry(e, clean_usage)
        if e is not None:
            out[k] = e
    return out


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


# A refresh failure is persisted only by observers that ask for it (`persist_failure=True`), and only as a code from
# this closed table plus a numeric HTTP status: never the provider's words, never free text of any origin.
REFRESH_FAILURES = {"auth_failed": "auth_failed HTTP {http}: the provider rejected this key",
                    "http_error": "HTTP {http}",
                    "unreachable": "unreachable",
                    "unexpected_credits": "unexpected credits shape",
                    "unexpected_catalogue": "unexpected catalogue response",
                    "credential_changed": "credential changed during the refresh",
                    "refresh_failed": "refresh failed",
                    "relay_login": "autoclaw relay: the plan's credential was rejected (the login must refresh)",
                    "relay_refused": "autoclaw relay refused the request",
                    "relay_not_loopback": "autoclaw relay must be on loopback; the configured address is refused",
                    "relay_no_plan": "no live autoclaw plan on this host to attribute the relay's balance to",
                    "relay_other_account": "this host's autoclaw relay serves another account",
                    "plan_unreadable": "the stored autoclaw plan could not be read"}
_FAILURE_PATTERNS = (("auth_failed", re.compile(r"auth_failed HTTP ([0-9]{3})(?![0-9])", re.ASCII)),
                     ("http_error", re.compile(r"HTTP ([0-9]{3})(?![0-9])", re.ASCII)))


def _failure_note(error, now):
    """What is stored of a failed refresh: {ok, reason, http, at} and nothing else. The observer's own error text is
    only ever matched against the table, never kept."""
    text = error if isinstance(error, str) else ""
    for reason, pat in _FAILURE_PATTERNS:
        hit = pat.match(text)
        if hit:
            return {"ok": False, "reason": reason, "http": int(hit.group(1)), "at": now}
    for reason, fixed in REFRESH_FAILURES.items():      # an observer's own fixed sentence is its table code
        if "{http}" not in fixed and text == fixed:
            return {"ok": False, "reason": reason, "http": None, "at": now}
    reason = ("unreachable" if text == "unreachable" else "unexpected_credits" if text.startswith("unexpected credits")
              else "unexpected_catalogue" if text.startswith("unexpected catalogue") else "refresh_failed")
    return {"ok": False, "reason": reason, "http": None, "at": now}


def _failure_text(ref):
    """The sentence for a stored failure note, rebuilt from the table; a note whose fields are not exactly a table
    code and a plausible status renders as the generic failure."""
    reason, http = ref.get("reason"), ref.get("http")
    if not isinstance(reason, str) or reason not in REFRESH_FAILURES:
        return REFRESH_FAILURES["refresh_failed"]
    if "{http}" in REFRESH_FAILURES[reason]:
        if type(http) is not int or not 100 <= http <= 599:
            return REFRESH_FAILURES["refresh_failed"]
        return REFRESH_FAILURES[reason].format(http=http)
    return REFRESH_FAILURES[reason]


def _serve_entry(hit):
    """What a cache entry says now: the last good figures, flagged stale beside the last refresh failure when
    the most recent refresh failed (that outcome is stored apart from the figures, so a passive read cannot
    present them as fresh); the failure alone when there never were figures. A failed refresh is marked
    `refresh_failed`: the one explicit statement of an outcome that consumers merge on."""
    usage = hit.get("usage") if isinstance(hit.get("usage"), dict) else None
    ref = hit.get("refresh") if isinstance(hit.get("refresh"), dict) else {}
    failed = ref.get("ok") is False
    err = _failure_text(ref) if failed else None
    if usage is None:
        if not failed:
            return {"measured": False}
        return {**_observed_usage([], error=err, observed_at=_obs_num(ref.get("at"))),
                "refresh_failed": True}
    return {**usage, "stale": True, "error": err, "refresh_failed": True} if failed else usage


class _NotStorable(OSError):
    """A reading that the entry sanitizer would not accept back: it is shown, never stored."""


def _observer_cached(harness, slug, fetch, measure, good=None, bind=_UNBOUND, current_bind=None, persist_failure=False, reject=None):
    """Serve a recent reading from the harness's usage cache; take a fresh one only when asked and due.
    `good(usage)` says which fetches are VALID readings (default: a measured one); only those become the stored
    figures. A failed refresh leaves the cache untouched (the last good reading is returned flagged stale beside
    the failure) unless the observer opts in with `persist_failure`, which stores the outcome apart from the
    figures as a fixed reason code and a numeric status only. `bind` is the credential the reading is about and
    `current_bind()` re-reads that credential from its record: a cached reading made under another credential is
    not served, and a writer commits only if the stored credential STILL equals the one it fetched with (compared
    as values, never as times), so a refresh that was on the network while the key was replaced cannot overwrite
    the newer key's reading, in either completion order. bind=None means the record holds no credential:
    nothing is served, fetched or kept. `reject(usage, bind)`, when given, says a STORED reading must not be
    used (it carries the credential it was made with): such an entry is dropped whole, wherever it is met, so it
    is neither served nor carried forward. A write goes through the same entry sanitizer as a read, and a failure
    to READ the stored cache under the lock (anything but its absence) replaces nothing."""
    if bind is None:
        return {"measured": False}
    if bind is not _UNBOUND and current_bind is None:
        raise ValueError("a credential-bound reading must say how to re-read its credential")
    good = good or (lambda u: u.get("measured"))
    path = _usage_cache_file(harness)
    def usable(e):    # an entry of this credential whose reading does not carry that credential
        return (e is not None and _bind_matches(e, bind)
                and (harness != "juice" or e.get("_bind", {}).get("salt") == "juicehmac")
                and not (reject is not None and isinstance(e.get("usage"), dict) and reject(e["usage"], bind)))
    hit = _cache_entry(_read_observer_cache(path, harness), slug)
    hit = hit if usable(hit) else {}
    if not (measure and time.time() - (hit.get("at") or 0) > OBSERVE_TTL_S):
        return _serve_entry(hit)
    usage = fetch()     # the network happens outside the lock
    ok = bool(good(usage))
    now = int(time.time()) if harness == "juice" else time.time()
    seen = hit        # the newest reading of THIS credential that has been seen; replaced by what the locked reread finds
    if not ok and not persist_failure:
        # nothing is written for a failure: the last good reading, flagged, with the failure beside it
        prior = hit.get("usage") if isinstance(hit.get("usage"), dict) else None
        return {**prior, "stale": True, "error": usage.get("error")} if prior else usage
    note = {"ok": True, "at": now} if ok else _failure_note(usage.get("error"), now)
    if _READ_ONLY[0]:
        if ok:
            return usage
        return _serve_entry({"usage": seen.get("usage"), "refresh": note})
    try:
        with _observer_cache_lock(harness):
            if bind is not _UNBOUND:
                try:
                    stored = current_bind()
                except (OSError, ValueError, TypeError):
                    stored = None
                if stored is None or stored != bind:      # the stored credential is no longer the one this fetch used
                    return {**_observed_usage([], error=REFRESH_FAILURES["credential_changed"]), "refresh_failed": True}
            cache = _read_observer_cache(path, harness, strict=True)     # unreadable is not absent: it raises, and nothing is replaced
            cur = _cache_entry(cache, slug)
            base = cur if usable(cur) else None   # this credential's earlier figures
            seen = base or {}      # under the lock this is the freshest view there is; the pre-fetch snapshot is for a lock never acquired
            if ok:
                entry = {"v": OBSERVER_CACHE_VERSION, "at": now, "usage": usage}
                if persist_failure:
                    entry["refresh"] = note      # the outcome record belongs to the observers that keep one; the others store figures only
            else:
                entry = {"v": OBSERVER_CACHE_VERSION, "at": (base or {}).get("at") or 0, "refresh": note}
                if base is not None and isinstance(base.get("usage"), dict):
                    entry["usage"] = base["usage"]
            if bind is not _UNBOUND:
                if base is not None and isinstance(base.get("_bind"), dict) and not ok:
                    entry["_bind"] = base["_bind"]
                else:
                    salt = "juicehmac" if harness == "juice" else os.urandom(8).hex()
                    entry["_bind"] = {"salt": salt, "digest": _bind_digest(bind, salt)}
            clean_usage = OBSERVED_USAGE_CLEANERS.get(harness)
            if clean_usage is not None:
                entry = _clean_observed_entry(entry, clean_usage)     # the one sanitizer, on the way out as on the way in
                if entry is None:
                    raise _NotStorable()
            cache[slug] = entry
            atomic_write_json(path, cache)
    except OSError:
        # the cache cannot be locked or written (a full disk, a read-only store): the fetch still happened, so a
        # good reading is shown as itself and a failed one degrades to the last good figures, flagged stale beside
        # the fixed failure text; nothing on disk was changed, and the document is still produced
        if ok:
            return usage
        return _serve_entry({"usage": seen.get("usage"), "refresh": note})
    if ok:
        return usage            # a good reading, shown as itself
    if "usage" not in entry:
        return {**usage, "refresh_failed": True}     # a first failure with nothing good to keep: shown as itself, marked
    return _serve_entry(entry)  # the last good figures, flagged stale, with the failure beside them


def _agy_token_path():
    return os.environ.get(AGY_TOKEN_ENV) or os.path.expanduser("~/.gemini/antigravity-cli/antigravity-oauth-token")


def _agy_fetch(access):
    status, doc = observer_http("POST", AGY_RPC_URL, {"Authorization": f"Bearer {access}", "User-Agent": AGY_UA},
                                {"project": "aicode-consumers"})
    if status in (401, 403):
        return _observed_usage([], error=f"auth_failed HTTP {status}: the CLI refreshes its own token on its next run")
    if status is None or status >= 400 or not isinstance(doc, dict):
        return _observed_usage([], error=f"HTTP {status}" if status else "unreachable")
    windows = []
    for g in doc.get("groups", []):
        for b in g.get("buckets", []):
            frac = b.get("remainingFraction")
            nm = str(b.get("window") or b.get("displayName") or b.get("bucketId") or "?")
            windows.append(_win(f"{g.get('displayName') or '?'} · {nm}", None if frac is None else (1 - frac) * 100,
                                b.get("resetTime"), group=g.get("displayName"), bucket=b.get("bucketId")))
    return _observed_usage(windows)


def observe_agy(measure=False):
    try:
        d = read_json(_agy_token_path())
    except (OSError, ValueError):
        return []
    tok = d.get("token") or {}
    email = d.get("id_token_email")
    if not (email and tok.get("access_token")):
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
    if status is None or not isinstance(doc, dict) or status >= 400 or not doc.get("success"):
        msg = (doc or {}).get("msg") if isinstance(doc, dict) else None
        return _observed_usage([], error=f"HTTP {status}: {str(msg)[:100]}" if status else "unreachable")
    windows = []
    for lim in (doc.get("data") or {}).get("limits", []):
        nm = {3: "5h", 6: "week"}.get(lim.get("unit"))
        if nm:
            reset = (lim.get("nextResetTime") or 0) / 1000 or None
            windows.append(_win(nm, lim.get("percentage") or 0, reset, 300 if nm == "5h" else 10080,
                                points={"bucket": lim.get("usage"), "used": lim.get("currentValue"),
                                        "remaining": lim.get("remaining")}))
    return _observed_usage(windows, level=(doc.get("data") or {}).get("level"))


def observe_zcode(measure=False):
    rows = []
    for slug in stored_slugs("zcode"):
        _src, rec = local_lineage("zcode", slug)
        if rec is None:
            continue
        ident = identity_of(rec, "zcode")
        key = _zcode_key(rec)
        usage = _observer_cached("zcode", slug, (lambda k=key: _zai_fetch(k)) if key else
                                 (lambda: _observed_usage([], error="no plan key in the stored record")), measure)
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
# {"total_balance":N}}, code 0 = ok) signs the gateway request with the plan's own credential. On a
# fleet host that relay is the autoclaw proxy (`autoclaw proxy`, default port 8731, bound to loopback)
# run by the same user that holds the live plan file, so it signs for exactly the live plan: the balance
# is attributed to the account whose plan this host runs and to no other. The relay answers HTTP 200 with
# an error envelope while the account token is mid-rotation: the last good balance is then re-served
# stale with the failure beside it. Everything the relay says is data: a failure becomes a fixed sentence
# (REFRESH_FAILURES) plus a numeric status, never the relay's own words and never the configured address.
AUTOCLAW_RELAY_ENV = "YGG_AUTOCLAW_RELAY"
AUTOCLAW_RELAY_DEFAULT = "http://127.0.0.1:8731"
AUTOCLAW_RELAY_LOGIN_CODE = 410000     # the gateway's "log in to continue" envelope


def _loopback_base(url):
    """The relay base URL when it is plain http to this machine (localhost or a loopback address) with no
    userinfo, path, query or fragment, else None. A relay address is an origin, not a place to keep a secret."""
    import ipaddress
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        parts.port   # raises on a malformed port
    except ValueError:
        return None
    if parts.scheme != "http" or not host or "@" in parts.netloc or parts.query or parts.fragment or parts.path not in ("", "/"):
        return None
    if host != "localhost":
        try:
            if not ipaddress.ip_address(host).is_loopback:
                return None
        except ValueError:
            return None
    return f"{parts.scheme}://{parts.netloc}"


def _credits_usage(balance=None, error=None, observed_at=None):
    """A credit balance in the shared usage shape: no windows, the number under `credits`."""
    now = observed_at or time.time()
    usage = _observed_usage([], error=error, observed_at=now)
    usage["measured"] = error is None and balance is not None
    if usage["measured"]:
        usage["credits"] = {"kind": "credits", "balance": balance, "as_of": now}
    return usage


def _autoclaw_fetch(base):
    status, doc = observer_http("GET", base + "/credits", opener=_RELAY_OPENER)
    if status is None:
        return _credits_usage(error="unreachable")
    if not 200 <= status < 300:
        return _credits_usage(error=f"HTTP {status}" if 100 <= status <= 599 else REFRESH_FAILURES["refresh_failed"])
    if not isinstance(doc, dict) or type(doc.get("code")) is not int:
        return _credits_usage(error=REFRESH_FAILURES["unexpected_credits"])
    if doc["code"] != 0:
        return _credits_usage(error=REFRESH_FAILURES["relay_login" if doc["code"] == AUTOCLAW_RELAY_LOGIN_CODE else "relay_refused"])
    data = doc.get("data")
    balance = _obs_num(data.get("total_balance")) if isinstance(data, dict) else None
    if balance is None:
        return _credits_usage(error=REFRESH_FAILURES["unexpected_credits"])
    return _credits_usage(balance=balance)


def _autoclaw_slugs(live_slug):
    """Stored plan names (from the file names alone, so a malformed plan costs only its own row) plus the live one."""
    directory = store_dir("autoclaw")
    names = {f[:-5] for f in os.listdir(directory) if f.endswith(".json") and not f.startswith(".")} if os.path.isdir(directory) else set()
    return sorted(names | ({live_slug} if live_slug else set()))


def observe_autoclaw(measure=False):
    try:
        live = live_record("autoclaw")
        live_slug = identity_of(live, "autoclaw")["slug"] if live is not None else None
    except Exception:       # an unreadable or malformed live plan: nothing is attributable, the document is still produced
        live_slug = None
    configured = os.environ.get(AUTOCLAW_RELAY_ENV) or AUTOCLAW_RELAY_DEFAULT
    base = _loopback_base(configured)
    rows = []
    for slug in _autoclaw_slugs(live_slug):
        try:
            _src, rec = local_lineage("autoclaw", slug)
            if rec is None:
                continue
            ident = identity_of(rec, "autoclaw")
            role = "reader" if is_reader_record(rec) else "writer"
            writer = get_writer("autoclaw", slug) or HOSTNAME
            cooling = cooling_until("autoclaw", slug)
        except Exception:   # one malformed plan is that account's row, never the whole document
            rows.append({"harness": "autoclaw", "slug": slug, "email": None, "plan": None, "live": False, "role": "unknown",
                         "writer": HOSTNAME, "access_expires_at": None, "refresh_expires_at": None, "auth_health": "unknown",
                         "cooling_until": None, "usage": _credits_usage(error=REFRESH_FAILURES["plan_unreadable"])})
            continue
        if base is None:
            fetch = lambda: _credits_usage(error=REFRESH_FAILURES["relay_not_loopback"])
        elif live_slug is None:
            fetch = lambda: _credits_usage(error=REFRESH_FAILURES["relay_no_plan"])
        elif slug != live_slug:
            fetch = lambda: _credits_usage(error=REFRESH_FAILURES["relay_other_account"])
        else:
            fetch = lambda b=base: _autoclaw_fetch(b)
        usage = _observer_cached("autoclaw", slug, fetch, measure, persist_failure=True)
        rows.append({"harness": "autoclaw", "slug": slug, "email": ident.get("email"), "plan": ident.get("plan"),
                     "live": slug == live_slug, "role": role, "writer": writer,
                     "access_expires_at": ident.get("expires_at") or None, "refresh_expires_at": None,
                     "auth_health": "ok" if usage.get("measured") and not usage.get("stale") else "unknown",
                     "cooling_until": cooling, "usage": usage})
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
OBSERVED_HARNESSES = ("agy", "vercel", "opencode", "jev", "juice")
_NO_LIVE_FILE = lambda harness: None   # observed: there is no live file, so there is no path to look up, parse or print
HARNESSES.update({
    "vercel": {"auth_file": _NO_LIVE_FILE, "login": None,
               "live_note": "OBSERVED: AI-gateway keys held in ygg auth's own store (<store>/vercel/<label>.json = "
                            "{\"key\": ...}); reports the credit balance the gateway states. No switching."},
    "opencode": {"auth_file": _NO_LIVE_FILE, "login": None,
                 "live_note": "OBSERVED: zen tier keys held in ygg auth's own store (<store>/opencode/<tier>-<label>.json "
                              "= {\"tier\": \"free|go\", \"key\": ...}); the service states no usage or balance, so only "
                              "identity and a reachability probe are reported. No switching."},
    "jev": {"auth_file": _NO_LIVE_FILE, "login": None,
            "live_note": "OBSERVED: the cached usage-ledger feed ($YGG_JEV_USAGE_VIEW, default <auth-store>/jev/usage-view.json, with ~/.ygg/jev/usage-view.json fallback); "
                         "whitelisted counts only, read locally with no network. No switching."},
    "juice": {"auth_file": _NO_LIVE_FILE, "login": None,
              "live_note": "OBSERVED: Juice design-taste API (MCP get_account); key read from $JUICE_API_KEY "
                           "or Infisical CLI (secret JUICE_API_KEY, piped, never on argv). No switching."},
})
PROVIDERS.update({"vercel": "vercel", "opencode": "opencode", "jev": "jev", "juice": "juice"})

OBSERVE_MAX_KEYS = 8             # credential records OPENED (and so credentialed probes made) per `accounts` call, across every credential-store observer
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
JUICE_BASE = "https://api.tryjuice.ai"
JUICE_USER_AGENT = "ygg-auth/3.2.120"
JUICE_SECRET_NAME = "JUICE_API_KEY"
JUICE_API_KEY_ENV = "JUICE_API_KEY"
JUICE_INFISICAL_BIN_ENV = "YGG_INFISICAL_BIN"
JUICE_INFISICAL_PROJECT_ENV = "JUICE_INFISICAL_PROJECT"
JUICE_INFISICAL_ENV_ENV = "JUICE_INFISICAL_ENV"
JUICE_LIMIT_KEYS = frozenset({"retention_days", "wait_timeout_max_ms", "max_active_jobs"})


_OVER_BOUND = object()   # a label past the per-call read bound: named, never opened
_NOT_OPENED = object()   # a label listed by a verb that has no use for the record's content


class _Overflow:
    """Admitted labels past OBSERVE_MAX_LABELS: counted, never listed individually."""
    def __init__(self, n):
        self.n = n


class _StoreEntry:
    """One admitted store label. `label` is the ONLY name that may appear in any output; the file name it came
    from stays private and is offered only as a comparison (`raw_startswith`). An opened record keeps its
    descriptor for the length of one call, so the credential can be re-read at commit time without opening
    the file a second time (`reread`)."""
    __slots__ = ("label", "rec", "_raw", "path", "_fd", "_ident")

    def __init__(self, label, rec, raw, path=None, fd=None, ident=None):
        self.label, self.rec, self._raw, self.path, self._fd, self._ident = label, rec, raw, path, fd, ident

    def raw_startswith(self, prefix):
        return self._raw.startswith(prefix)

    def reread(self):
        """The record as it is NOW, through the descriptor opened for the first read. After the bounded read the
        PATH is stat'ed again and must still be the very file the descriptor holds: same device, inode and
        modification time, and the descriptor itself unchanged across the read. Anything else (the path now names
        another file, the file was removed or rewritten while it was read, or it is no longer a bounded JSON
        object) discards the reading: None."""
        if self._fd is None:
            return None
        ident = lambda st: (st.st_dev, st.st_ino, st.st_mtime_ns)
        try:
            before = os.fstat(self._fd)
            rec = _bounded_record(self._fd, 0)
            after = os.fstat(self._fd)
            on_path = os.stat(self.path, follow_symlinks=False)
        except OSError:
            return None
        if rec is None or (before.st_dev, before.st_ino) != self._ident or ident(before) != ident(after) or ident(on_path) != ident(after):
            return None
        return rec

    def close(self):
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


OBSERVE_KEY_RE = re.compile(r"^[\x21-\x7e]{1,512}$")   # printable ASCII, no space: a bearer token, never a header injection
KEY_STORE_HARNESSES = ("vercel", "opencode")           # observed key stores: a directory of <stem>.json records, never switched
LABELLED_HARNESSES = KEY_STORE_HARNESSES               # every harness whose store holds a credential per file name
NO_PROFILE_HARNESSES = ("jev", "juice")              # observed, with no profiles at all: never parsed as OAuth records
# Observed harnesses own no roster and no rotation policy: every sidecar of the OAuth machinery (policy, forgotten,
# provenance, health, cooldown) is skipped for them, so nothing a stray file there says can reach a document.
NO_ROSTER_HARNESSES = KEY_STORE_HARNESSES + NO_PROFILE_HARNESSES


def public_label(harness, stem):
    """THE public name of a credential-store record, for every harness in LABELLED_HARNESSES and every verb:
    `<harness>-` plus the first 8 hex digits of sha256(stem). It takes the storage name and nothing else, has no
    exceptions and no judgement about what a name 'looks like', and the storage name itself is never printed."""
    return f"{harness}-{hashlib.sha256(stem.encode()).hexdigest()[:8]}"


def _store_stems(harness):
    """The admitted storage stems of a harness's store, sorted; a directory listing, no record is opened."""
    try:
        names = os.listdir(store_dir(harness))
    except OSError:
        return []
    return sorted(n[:-5] for n in names if n.endswith(".json") and not n.startswith(".") and OBSERVE_LABEL_RE.fullmatch(n[:-5]))


def _label_catalogue(harness):
    """[(label, stem)] — the ONE catalogue every verb resolves labels through. Names only: it lists a directory
    and opens nothing. Two stems that share a label (one chance in 2**32) keep the first in sorted order."""
    out, seen = [], set()
    for stem in _store_stems(harness):
        label = public_label(harness, stem)
        if label not in seen:
            seen.add(label)
            out.append((label, stem))
    return out


def resolve_slug(harness, given):
    """The storage stem a public label names, or None. A label resolves through the catalogue (a stat of the
    store; no record is opened)."""
    if harness not in LABELLED_HARNESSES or not isinstance(given, str):
        return None
    return next((stem for label, stem in _label_catalogue(harness) if label == given), None)


# One budget of credential-record opens per `accounts` call, shared by every credential-store observer.
_OPEN_BUDGET = [None]


def _open_budget():
    """The active call's budget, or (outside `local_accounts`) a fresh one for the observer being called."""
    return _OPEN_BUDGET[0] if _OPEN_BUDGET[0] is not None else {"left": OBSERVE_MAX_KEYS}


def _bounded_record(fd, pos=None):
    """A JSON object read from an OPENED descriptor, taking at most OBSERVE_MAX_RECORD_BYTES + 1 bytes whatever
    the file's stat said (pos=None reads forward, otherwise from that offset); None when it is over the bound,
    unreadable, not JSON or not an object."""
    chunks, total = [], 0
    try:
        while total <= OBSERVE_MAX_RECORD_BYTES:
            want = OBSERVE_MAX_RECORD_BYTES + 1 - total
            chunk = os.read(fd, want) if pos is None else os.pread(fd, want, pos + total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    except OSError:
        return None
    if total > OBSERVE_MAX_RECORD_BYTES:
        return None
    try:
        rec = json.loads(b"".join(chunks).decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    return rec if isinstance(rec, dict) else None


def _open_record(path):
    """(rec, fd, ident): a store record read through ONE opened descriptor (a regular file, never followed through
    a symlink). The descriptor stays open for the caller to close; it is None when the record is unusable."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None, None, None
    try:
        st = os.fstat(fd)
        rec = _bounded_record(fd) if stat.S_ISREG(st.st_mode) else None
    except OSError:
        rec = None
    if rec is None:
        os.close(fd)
        return None, None, None
    return rec, fd, (st.st_dev, st.st_ino)


def _observed_store(harness, read=True):
    """[_StoreEntry], in catalogue order: THE label catalogue every verb uses (public labels only). At most
    OBSERVE_MAX_LABELS entries are listed (the rest become one `+overflow` entry carrying their count). With
    read=True records are OPENED (bounded, through the descriptor; the caller closes the entries) while the
    call's shared budget lasts, and a later label comes back as _OVER_BOUND, never read; with read=False
    nothing is opened (_NOT_OPENED), for verbs that only need the names."""
    d, cat = store_dir(harness), _label_catalogue(harness)
    out, budget = [], _open_budget()
    for label, stem in cat[:OBSERVE_MAX_LABELS]:
        path = os.path.join(d, stem + ".json")
        if not read:
            out.append(_StoreEntry(label, _NOT_OPENED, stem, path))
        elif budget["left"] <= 0:
            out.append(_StoreEntry(label, _OVER_BOUND, stem, path))
        else:
            budget["left"] -= 1
            rec, fd, ident = _open_record(path)
            out.append(_StoreEntry(label, rec, stem, path, fd, ident))
    if len(cat) > OBSERVE_MAX_LABELS:
        out.append(_StoreEntry(OBSERVE_OVERFLOW_LABEL, _Overflow(len(cat) - OBSERVE_MAX_LABELS), OBSERVE_OVERFLOW_LABEL))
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


_DECIMAL_RE = re.compile(r"-?[0-9]{1,20}(\.[0-9]{1,20})?", re.ASCII)


def _decimal_text(v):
    """The provider's own decimal text, matched whole: ASCII digits, an optional sign and fraction, nothing
    before, after or between (no whitespace, no trailing newline, no other script's digits). Exact JSON
    integers become text; a JSON float has already lost its digits and is refused."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        v = str(v)
    return v if isinstance(v, str) and _DECIMAL_RE.fullmatch(v) else None


def _credits_carry(balance_text, used_text, key):
    """True when either figure's own text contains the credential: not a reading, wherever it comes from (a fresh
    response, a stored one being served, a stored one being carried forward)."""
    return key in balance_text or key in used_text


def _vercel_reject(usage, key):
    c = usage.get("credits") if isinstance(usage, dict) else None
    return isinstance(c, dict) and _credits_carry(str(c.get("balance_text")), str(c.get("used_text")), key)


def _vercel_fetch(key):
    status, doc = observer_http("GET", f"{VERCEL_BASE}/v1/credits", {"Authorization": f"Bearer {key}"})
    if status in (401, 403):
        return _observed_failure(f"auth_failed HTTP {status}: the gateway rejected this key")
    if status is None or status >= 300:   # a redirect is refused by the transport, so a 3xx is a failure too
        return _observed_failure(f"HTTP {status}" if status else "unreachable")
    bal, used = (_decimal_text(doc.get(k)) for k in ("balance", "total_used")) if isinstance(doc, dict) else (None, None)
    if bal is None or used is None or _credits_carry(bal, used, key):
        # no figure, or a figure whose own text would carry the credential: not a reading, the last good one stays
        return _observed_failure("unexpected credits shape")
    usage = _observed_usage([])
    usage.update(measured=True, credits={"kind": "balance", "balance_text": bal, "used_text": used})
    return usage


def observe_vercel(measure=False):
    rows, entries = [], _observed_store("vercel")
    try:
        for e in entries:
            row = _observed_bound_row("vercel", "vercel-ai-gateway", e)
            if row is not None:
                rows.append(row)
                continue
            if (key := _record_key(e.rec)) is None:
                usage, health = _observed_failure("no usable key in the stored record"), "reauthorization_required"
            else:
                usage = _observer_cached("vercel", e.label, lambda k=key: _vercel_fetch(k), measure, bind=key, persist_failure=True,
                                         current_bind=lambda e=e: _record_key(e.reread()), reject=_vercel_reject)
                health = _key_health(usage)
            rows.append(_observed_key_row("vercel", e.label, "vercel-ai-gateway", usage, health))
    finally:
        for e in entries:
            e.close()
    return rows


OPENCODE_OK_STATUS = 200      # the router's own success test: exactly 200, not any 2xx
OPENCODE_MAX_MODELS = 10 ** 6


def _opencode_probe():
    """The router's own request: GET the free base's /models, which is PUBLIC (no credential is sent), expecting
    200 and {"data": [{"id": ...}, ...]}. A good probe is a parsed, non-empty catalogue. It proves the service is
    reachable and says nothing about any key; no usage or balance endpoint exists to ask."""
    status, doc = observer_http("GET", OPENCODE_CATALOGUE_URL)
    if status is None:
        return _observed_failure("unreachable")
    usage = _observed_failure(OPENCODE_NO_QUOTA)
    ids = None
    if status == OPENCODE_OK_STATUS and isinstance(doc, dict) and isinstance(doc.get("data"), list):
        ids = [x["id"] for x in doc["data"] if isinstance(x, dict) and isinstance(x.get("id"), str) and x["id"]]
    usage["probe"] = {"reachable": status < 500, "http": status, "models": None if ids is None else len(ids),
                      "observed_at": usage["observed_at"], "key_checked": False}
    if status == OPENCODE_OK_STATUS:
        if not ids:
            usage["error"] = f"unexpected catalogue response; {OPENCODE_NO_QUOTA}"
    elif 200 <= status < 300:
        usage["error"] = f"unexpected catalogue response (HTTP {status}, the router requires {OPENCODE_OK_STATUS}); {OPENCODE_NO_QUOTA}"
    else:
        usage["error"] = f"HTTP {status}; {OPENCODE_NO_QUOTA}"
    return usage


def _opencode_probe_ok(usage):
    """Only a probe that returned the router's exact success status and a parsed, non-empty catalogue is worth
    keeping as the last good reading; a failure, an empty answer or any other status must not replace it. Every
    field is checked for its exact type (a boolean is not a count) and nothing is coerced."""
    probe = usage.get("probe") if isinstance(usage, dict) else None
    return (isinstance(probe, dict) and type(probe.get("http")) is int and probe["http"] == OPENCODE_OK_STATUS
            and type(probe.get("models")) is int and 1 <= probe["models"] <= OPENCODE_MAX_MODELS
            and probe.get("reachable") is True and _finite_number(probe.get("observed_at")))


def _clean_vercel_usage(u):
    """A stored vercel reading rebuilt from its declared members: a measured balance, as decimal text. None when
    it is not one."""
    if not isinstance(u, dict) or u.get("measured") is not True or not _finite_number(u.get("observed_at")):
        return None
    c = u.get("credits")
    bal, used = (_decimal_text(c.get(k)) for k in ("balance_text", "used_text")) if isinstance(c, dict) and c.get("kind") == "balance" else (None, None)
    if bal is None or used is None:
        return None
    usage = _observed_usage([], observed_at=u["observed_at"])
    usage.update(measured=True, credits={"kind": "balance", "balance_text": bal, "used_text": used})
    return usage


def _clean_opencode_usage(u):
    """A stored opencode reading rebuilt from its declared members: the last good catalogue probe, never a key
    check. None when it is not one."""
    if not _opencode_probe_ok(u) or not _finite_number(u.get("observed_at")):
        return None
    p = u["probe"]
    usage = _observed_failure(OPENCODE_NO_QUOTA)
    usage["observed_at"] = u["observed_at"]
    usage["probe"] = {"reachable": True, "http": p["http"], "models": p["models"], "observed_at": p["observed_at"],
                      "key_checked": False}
    return usage


def _juice_num(v):
    """Keep only bounded money rounded to cents before it leaves this boundary."""
    n = _obs_num(v, 0)
    if n is None or n >= 10 ** 7:
        return None
    n = round(n, 2)
    return n if n < 10 ** 7 else None


def _juice_money_text(v):
    """Canonical non-negative decimal text for a Juice USD amount."""
    num = _juice_num(v)
    if num is None:
        return None
    if isinstance(num, int):
        return str(num)
    text = f"{num:.2f}".rstrip("0").rstrip(".")
    return text or "0"


def _juice_limits(raw):
    if not isinstance(raw, dict):
        return None
    out = {}
    for k, v in raw.items():
        if isinstance(k, str) and k in JUICE_LIMIT_KEYS:
            if type(v) is int and 0 <= v < 10 ** 7:
                out[k] = v
    return out or None


def _juice_count(value):
    return value if type(value) is int and 0 <= value <= 10 ** 6 else None


def _clean_juice_usage(u):
    """A stored juice reading rebuilt from its declared members: balance, unit cost, limits, active_jobs."""
    if not isinstance(u, dict) or u.get("measured") is not True or not _finite_number(u.get("observed_at")) or not 0 < u["observed_at"] < 10 ** 10:
        return None
    c = u.get("credits")
    if not isinstance(c, dict) or c.get("kind") != "balance":
        return None
    avail = _juice_num(c.get("available_usd"))
    bal = _juice_num(c.get("balance_usd"))
    held = _juice_num(c.get("held_usd"))
    est = _juice_num(c.get("estimated_per_design_usd"))
    jobs = c.get("active_jobs")
    if jobs is not None and (isinstance(jobs, bool) or type(jobs) is not int or not 0 <= jobs <= 10 ** 6):
        return None
    designs = _juice_count(c.get("designs_left"))
    in_flight = _juice_count(c.get("in_flight_designs"))
    limits = _juice_limits(c.get("limits")) if c.get("limits") is not None else None
    if c.get("limits") is not None and not isinstance(c["limits"], dict):
        return None
    if all(v is None for v in (avail, bal, held, est, jobs, designs, in_flight, limits)):
        return None
    if held is not None:
        used_ref = held
    elif bal is not None and avail is not None and bal >= avail:
        used_ref = bal - avail
    else:
        used_ref = None
    credits = {
        "kind": "balance",
        "available_usd": avail,
        "balance_usd": bal,
        "held_usd": held,
        "estimated_per_design_usd": est,
        "balance_text": _juice_money_text(avail) if avail is not None else None,
        "used_text": _juice_money_text(used_ref) if used_ref is not None else None,
        "unit_cost_text": _juice_money_text(est) if est is not None else None,
        "active_jobs": jobs,
        "designs_left": designs,
        "in_flight_designs": in_flight,
        "limits": limits,
    }
    usage = _observed_usage([], observed_at=int(u["observed_at"]))
    usage.update(measured=True, credits=credits)
    return usage


OBSERVED_USAGE_CLEANERS = {"vercel": _clean_vercel_usage, "opencode": _clean_opencode_usage, "juice": _clean_juice_usage}


def _opencode_bind(rec):
    """The credential an opencode record holds, as one value: its tier and its key, or None when either is unusable."""
    tier = rec.get("tier") if isinstance(rec, dict) else None
    key = _record_key(rec)
    return f"{tier}\0{key}" if isinstance(tier, str) and tier in OPENCODE_BASES and key else None


def observe_opencode(measure=False):
    rows, memo = [], {}

    def probe():      # one catalogue request per call, however many labels are due
        if "usage" not in memo:
            memo["usage"] = _opencode_probe()
        return {**memo["usage"], "probe": dict(memo["usage"]["probe"])} if "probe" in memo["usage"] else dict(memo["usage"])
    entries = _observed_store("opencode")
    try:
        for e in entries:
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
                        usage = _observer_cached("opencode", e.label, probe, measure, good=_opencode_probe_ok, bind=f"{tier}\0{key}", persist_failure=True,
                                                 current_bind=lambda e=e: _opencode_bind(e.reread()))
                        if not usage.get("error"):   # a passive row says why there is nothing to measure
                            usage = {**usage, "error": OPENCODE_NO_QUOTA}
                        elif OPENCODE_NO_QUOTA not in usage["error"]:    # a persisted failure keeps its status and still says why quota is unmeasured
                            usage = {**usage, "error": f"{usage['error']}; {OPENCODE_NO_QUOTA}"}
                        # the public catalogue never authenticates a key, so this is never "ok" and never a rejection
                        health = "unknown"
            rows.append(_observed_key_row("opencode", e.label, plan, usage, health))
    finally:
        for e in entries:
            e.close()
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
JEV_BALANCE_STATES = frozenset({"unknown", "ok", "low", "exhausted"})   # never rendered; a state outside the closed set is a producer this build does not know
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
    """An object field: only an ABSENT key means empty; anything present, null included, must BE an object. Presence
    is tested on what the producer wrote, before any default is applied (neither null nor an empty list is an absent
    object)."""
    if key not in parent:
        return {}
    v = parent[key]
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
    if p95 is not None and _obs_num(p95, 0, 3_600_000) is None:     # the one bounded-number helper: type, then range, then finiteness
        raise _JevRefused("feed_latency_invalid")
    w = _jev_obj(doc, "window_utc", "feed_shape_invalid")
    cov = _jev_obj(doc, "coverage", "feed_shape_invalid")
    bal = _jev_obj(doc, "balance", "feed_shape_invalid")      # never rendered; still has to be what it claims to be
    if "state" in bal and (not isinstance(bal["state"], str) or bal["state"] not in JEV_BALANCE_STATES):    # present means validated: null is not "absent"
        raise _JevRefused("feed_balance_invalid")
    if "complete" in cov and not isinstance(cov["complete"], bool):
        raise _JevRefused("feed_coverage_invalid")
    reasons = cov["partial_reasons"] if "partial_reasons" in cov else []      # only an ABSENT field defaults; an explicit null is not a list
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
    override = os.environ.get(JEV_VIEW_ENV)
    paths = [override] if override else [os.path.join(STORE_ROOT, "jev", "usage-view.json"),
                                        os.path.expanduser("~/.ygg/jev/usage-view.json")]
    try:
        for path in paths:
            try:
                doc = _jev_read(path)
                break
            except _JevRefused as exc:
                if str(exc) != "feed_absent" or path == paths[-1]:
                    raise
        gen, counters = _jev_clean(doc, time.time())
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


def _juice_infisical_bin():
    return os.environ.get(JUICE_INFISICAL_BIN_ENV) or "infisical"


def _juice_project():
    """Resolve the private project setting without executing either configuration file."""
    def valid(value):
        return value if value and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) else None

    value = valid(os.environ.get(JUICE_INFISICAL_PROJECT_ENV))
    if value:
        return value
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    paths = [os.path.join(config, "ygg", "juice.env"),
             os.path.expanduser("~/.yggterm/skills/juice/scripts/juice-gen.sh"),
             os.path.expanduser("~/.claude/skills/juice/scripts/juice-gen.sh")]
    if os.environ.get("YGG_SKILLS_DIR"):
        paths.append(os.path.join(os.environ["YGG_SKILLS_DIR"], "juice/scripts/juice-gen.sh"))
    for index, path in enumerate(paths):
        try:
            with open(path, encoding="utf-8") as f:
                content = f.read(65537)
            if len(content) > 65536:
                continue
        except (OSError, UnicodeError):
            continue
        pattern = (r'^\s*JUICE_INFISICAL_PROJECT\s*=\s*["\']?([A-Za-z0-9_-]+)["\']?\s*$'
                   if index == 0 else
                   r'^\s*PROJECT_ID="\$\{JUICE_INFISICAL_PROJECT:-([A-Za-z0-9_-]+)\}"\s*$')
        match = re.search(pattern, content, re.MULTILINE)
        if match and valid(match.group(1)):
            return match.group(1)
    return None


def _juice_configured():
    if (os.environ.get(JUICE_API_KEY_ENV) or os.environ.get(JUICE_INFISICAL_BIN_ENV)
            or _juice_project()):
        return True
    if os.path.exists(os.path.expanduser("~/.infisical.json")) or os.path.isdir(os.path.expanduser("~/.infisical")):
        return True
    return os.path.isdir(store_dir("juice"))


def _juice_key_error(key):
    # The required prefix contains letters, so no bounded number can represent a valid key.
    if not isinstance(key, str) or not re.fullmatch(r"ms_(?:live|test)_[A-Za-z0-9_-]{16,}", key):
        return "juice unconfigured: set a valid JUICE_API_KEY (ms_live_ or ms_test_ plus at least 16 letters, digits, hyphens or underscores)"
    return None


def _juice_read_key():
    """Read JUICE_API_KEY from env or via Infisical CLI with stdout piped; never put the secret on argv."""
    env_key = (os.environ.get(JUICE_API_KEY_ENV) or "").strip()
    if env_key:
        error = _juice_key_error(env_key)
        return (None, error) if error else (env_key, None)
    bin_path = _juice_infisical_bin()
    cmd = [bin_path, "secrets", "get", JUICE_SECRET_NAME, "--plain", "--silent"]
    proj = _juice_project()
    if not proj:
        return None, "juice unconfigured: set JUICE_INFISICAL_PROJECT or configure ygg/juice.env"
    cmd.extend(["--projectId", proj])
    env_name = os.environ.get(JUICE_INFISICAL_ENV_ENV) or os.environ.get("YGG_JUICE_INFISICAL_ENV")
    if env_name:
        cmd.extend(["--env", env_name])
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10, check=False)
    except UnicodeDecodeError:
        return None, "infisical_failed"
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None, "infisical_unavailable"
    if proc.returncode != 0:
        return None, "infisical_failed"
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    key = lines[-1] if lines else ""
    error = _juice_key_error(key)
    return (None, error) if error else (key, None)


def _juice_echoed(value, key):
    """Reject strings containing any case-insensitive 12-character key fragment."""
    if isinstance(value, str):
        secret, value = key.casefold(), value.casefold()
        return any(secret[i:i + 12] in value for i in range(max(0, len(secret) - 11)))
    if isinstance(value, dict):
        return any(_juice_echoed(v, key) for v in value.values())
    if isinstance(value, list):
        return any(_juice_echoed(v, key) for v in value)
    return False


def _juice_fetch(key=None):
    if key is None:
        key, err = _juice_read_key()
        if err is not None:
            return _observed_failure(err)
    error = _juice_key_error(key)
    if error:
        return _observed_failure(error)
    status, doc = observer_http("POST", f"{JUICE_BASE}/mcp",
        {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
         "Accept": "application/json, text/event-stream", "User-Agent": JUICE_USER_AGENT},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "get_account", "arguments": {}}})
    if status in (401, 403):
        return _observed_failure(f"auth_failed HTTP {status}: the API rejected this key")
    if status is None or status >= 300:
        return _observed_failure(f"HTTP {status}" if status else "unreachable")
    if not isinstance(doc, dict):
        return _observed_failure("unexpected_juice_shape")
    if doc.get("jsonrpc") != "2.0" or type(doc.get("id")) is not int or doc.get("id") != 1:
        return _observed_failure("unexpected_juice_shape")
    result = doc.get("result")
    if "error" in doc or (isinstance(result, dict) and result.get("isError") is True):
        return _observed_failure("juice_rpc_error")
    doc = result.get("structuredContent") if isinstance(result, dict) else None
    if not isinstance(doc, dict):
        return _observed_failure("unexpected_juice_shape")
    cobj = doc.get("credits") if isinstance(doc.get("credits"), dict) else {}
    avail = _juice_num(cobj.get("available_usd"))
    bal = _juice_num(cobj.get("balance_usd"))
    held = _juice_num(cobj.get("held_usd"))
    est_raw = cobj.get("estimated_per_design_usd")
    est = _juice_num(est_raw)
    raw_jobs = doc.get("active_jobs")
    if type(raw_jobs) is int and 0 <= raw_jobs <= 10 ** 6:
        jobs = raw_jobs
    else:
        jobs = None
    designs = _juice_count(cobj.get("designs_left"))
    in_flight = _juice_count(cobj.get("in_flight_designs"))
    limits = _juice_limits(doc.get("limits"))
    if all(v is None for v in (avail, bal, held, est, jobs, designs, in_flight, limits)):
        return _observed_failure("unexpected_juice_shape")
    bal_text = _juice_money_text(avail) if avail is not None else None
    if held is not None:
        used_ref = held
    elif bal is not None and avail is not None and bal >= avail:
        used_ref = bal - avail
    else:
        used_ref = None
    used_text = _juice_money_text(used_ref) if used_ref is not None else None
    unit_text = _juice_money_text(est) if est is not None else None
    usage = _observed_usage([], observed_at=int(time.time()))
    usage.update(measured=True, credits={
        "kind": "balance",
        "available_usd": avail,
        "balance_usd": bal,
        "held_usd": held,
        "estimated_per_design_usd": est,
        "balance_text": bal_text,
        "used_text": used_text,
        "unit_cost_text": unit_text,
        "active_jobs": jobs,
        "designs_left": designs,
        "in_flight_designs": in_flight,
        "limits": limits,
    })
    # Check the entire emitted reading, including numeric fields and metadata,
    # before it can reach either the caller or the persistent cache.
    if key in json.dumps(usage, ensure_ascii=True) or _juice_echoed(usage, key):
        return _observed_failure("unexpected_juice_shape")
    return usage


def observe_juice(measure=False, require=False):
    """Read Juice credit balance via Infisical CLI + MCP get_account (cached when measure=False)."""
    if not require and not _juice_configured():
        return []
    key, err = _juice_read_key()
    if err is not None:
        usage = _observed_failure(err) if measure or err.startswith("juice unconfigured:") else {"measured": False}
    else:
        usage = _observer_cached("juice", "juice", lambda: _juice_fetch(key), measure, bind=key,
                                 current_bind=lambda: _juice_read_key()[0], persist_failure=True)
    has_key = err is None
    health = _key_health(usage, has_key=has_key)
    return [_observed_key_row("juice", "juice", "juice-api", usage, health)]


OBSERVERS.update({"vercel": observe_vercel, "opencode": observe_opencode, "jev": observe_jev, "juice": observe_juice})


def local_accounts(harnesses=ACCOUNT_HARNESSES, measure=False):
    outer = _OPEN_BUDGET[0]
    _OPEN_BUDGET[0] = {"left": OBSERVE_MAX_KEYS}     # ONE record-open budget for every credential-store observer in this call
    try:
        return _local_accounts(harnesses, measure)
    finally:
        _OPEN_BUDGET[0] = outer


def _local_accounts(harnesses, measure):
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
    for row in rows:
        row["usage"] = _normalize_usage_windows(row.get("usage"))
    doc = {"schema": ACCOUNTS_SCHEMA, "host": HOSTNAME, "generated_at": int(time.time()), "accounts": rows}
    sections = _router_policy_section(harnesses)
    if sections:
        doc["harnesses"] = sections
    return doc


# Observed key stores are NOT replicated: each key lives on the host that holds it and that host measures it. For
# these harnesses the fleet views contain THIS HOST'S rows only; no peer is asked, and nothing a peer says about
# them is parsed, merged, cached or echoed. The fleet document states that, per harness, as a fixed field.
THIS_HOST_SCOPE = "this-host"
THIS_HOST_HARNESSES = NO_ROSTER_HARNESSES


def _reading_wins(u, cur):
    """Whether host reading `u` should replace the merged reading `cur`. A reading that carries a balance beats one
    that does not, however newer the second is (a host that could not reach its relay says nothing about the
    balance a peer just read); otherwise the newer wins, and a measured one beats an unmeasured one."""
    has = lambda x: isinstance(x.get("credits"), dict)
    if has(u) != has(cur):
        return has(u)
    return (u.get("observed_at") or 0) > (cur.get("observed_at") or 0) or bool(u.get("measured") and not cur.get("measured"))


def fleet_accounts(harnesses=ACCOUNT_HARNESSES, measure=False, persist=True):
    """Every host's view merged: one row per account with who holds it, who writes it, who has
    it live, and the freshest reading. A host that cannot be reached is listed, not hidden.
    Harnesses in THIS_HOST_HARNESSES are read from this host alone and carry `scope: "this-host"`."""
    script_bytes = _self_bytes()
    docs = {HOSTNAME: local_accounts(harnesses, measure)}
    hosts = {HOSTNAME: {"reachable": True, "age_s": 0}}
    peer_harnesses = tuple(h for h in harnesses if h not in THIS_HOST_HARNESSES)
    for host in (load_fleet_hosts() if peer_harnesses else []):
        if host == HOSTNAME:
            continue
        hosts[host] = {"reachable": False, "age_s": None}
        for dest in ssh_dest_candidates(host):
            argv = ["accounts", "--json", "--only", ",".join(peer_harnesses)]
            proc = peer_script(dest, argv, script_bytes, timeout=60)
            if proc is None or proc.returncode != 0:
                continue
            try:
                doc = json.loads(proc.stdout.decode("utf-8"))
                doc = doc.get("data", doc)
            except ValueError:
                continue
            if isinstance(doc, dict) and doc.get("schema") == ACCOUNTS_SCHEMA:
                if persist:      # a display-only caller learns nothing it did not already know
                    remember_ssh_dest(dest)
                docs[host] = doc
                hosts[host] = {"reachable": True, "age_s": max(0, int(time.time() - doc.get("generated_at", time.time())))}
                break
    merged = {}
    for host, doc in docs.items():
        for a in doc.get("accounts", []):
            if host != HOSTNAME and a.get("harness") in THIS_HOST_HARNESSES:
                continue      # a peer that sends a row for an observed key store anyway is not heard
            m = merged.setdefault((a["harness"], a["slug"]), {
                "harness": a["harness"], "slug": a["slug"], "email": a.get("email"), "plan": a.get("plan"),
                "writer": None, "live_on": [], "held_by": {}, "usage": {"measured": False}, "cooling_until": None})
            m["email"] = m["email"] or a.get("email")
            m["plan"] = m["plan"] or a.get("plan")
            u = _normalize_usage_windows(a.get("usage") or {})
            u_has_data = bool(u.get("windows") or u.get("credits") or u.get("counters")
                              or any(u.get(k) for k in ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet")))
            m["held_by"][host] = {"role": a["role"], "live": a["live"], "access_expires_at": a.get("access_expires_at"),
                                  "refresh_expires_at": a.get("refresh_expires_at"), "auth_health": a.get("auth_health"),
                                  "reading": {"observed_at": u.get("observed_at"), "measured": bool(u.get("measured")),
                                              "stale": bool(u.get("stale")), "has_data": u_has_data}}
            if a["live"]:
                m["live_on"].append(host)
            if a["role"] == "writer" and m["writer"] is None:
                m["writer"] = host
            if a.get("cooling_until") and a["cooling_until"] > (m["cooling_until"] or 0):
                m["cooling_until"] = a["cooling_until"]
            cur = m["usage"]
            if _reading_wins(u, cur):
                m["usage"] = {**u, "from_host": host}
    accounts = sorted(merged.values(), key=lambda m: (m["harness"], m["slug"]))
    for m in accounts:
        states = [h["auth_health"] for h in m["held_by"].values()]
        m["auth_health"] = ("ok" if "ok" in states else "reauthorization_required"
                            if states and all(x == "reauthorization_required" for x in states) else "unknown")
        if m["harness"] in THIS_HOST_HARNESSES:
            m["scope"] = THIS_HOST_SCOPE
    out = {"schema": FLEET_SCHEMA, "generated_at": int(time.time()), "hosts": hosts, "accounts": accounts}
    scopes = {h: THIS_HOST_SCOPE for h in harnesses if h in THIS_HOST_HARNESSES}
    if scopes:
        out["scopes"] = scopes
    if "codex" in harnesses:   # the newest policy any reachable host holds, and which host that was
        seen = [(host, ((doc.get("harnesses") or {}).get("codex") or {}).get("router_policy")) for host, doc in docs.items()]
        seen = [(h, p) for h, p in seen if isinstance(p, dict) and _router_policy_parse(p) is not None]
        if seen:
            host, pol = max(seen, key=lambda hp: (_router_policy_key(hp[1]), hp[0] == HOSTNAME))
            # only what the validator returns is published: a peer's object is data, and any member of it
            # beyond the canonical fields (or a `from_host` of its own) stops here
            out["harnesses"] = {"codex": {"router_policy": {**_router_policy_parse(pol), "from_host": host}}}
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
            snap = {**snap, **_banked_fields(snap), "plan_type": _codex_plan(snap.get("plan_type"))}
        return {"at": hit["at"], "snap": snap}
    return None


def _merge_peer_usage(harness, slug, usage, writer):
    """Keep a peer's reading only when it is newer than ours; it is evidence, never a replacement
    for measuring (a fresh local reading simply overwrites it)."""
    if not isinstance(usage, dict) or not isinstance(usage.get("snap"), dict) or not usage["snap"].get("ok"):
        return
    if harness == "codex" and not _codex_reading_valid(usage["snap"]):
        return      # a peer's evidence-free reading is no more a measurement than ours would be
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
    if bundle.get("renewal_deferred"):
        left = (bundle.get("access_expires_at") or 0) - time.time()
        print(f"⚠️  renewal deferred, serving the current access token ({left / 3600:.1f}h left): "
              f"{bundle['renewal_deferred_note']}", file=sys.stderr)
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
    require_valid_host(args.host, "host")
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

    if not isinstance(payload, dict):
        return {"ok": False, "error": "unexpected reply"}
    rl = payload.get("rate_limit") if isinstance(payload.get("rate_limit"), dict) else {}

    def window(w):
        if not isinstance(w, dict):
            return None
        secs = lambda v: _obs_num(v, 0) or 0
        reset_at = _parse_reset_epoch(w.get("reset_at"))
        after = _obs_num(w.get("reset_after_seconds"), 0)
        if after is None and reset_at is not None:
            after = max(0, reset_at - time.time())
        return {"used_percent": w.get("used_percent"),
                "window_minutes": round(secs(w.get("limit_window_seconds")) / 60),
                "reset_at": reset_at,
                "reset_in_minutes": round(after / 60) if after is not None else None}

    pw, sw = window(rl.get("primary_window")), window(rl.get("secondary_window"))
    # BANKED = OpenAI granted a rate-limit-reset credit that is still available
    # (owner 2026-09-30: it is the credit, not window fullness — windows are
    # the windows). Paid plans only; free accounts have no reset credits.
    credits = payload.get("reset_credits")
    if not isinstance(credits, dict):
        credits = payload.get("rate_limit_reset_credits")   # the field's earlier name
    gift = _credit_count(credits)
    banked = (gift or 0) > 0 and _codex_plan(payload.get("plan_type")) in CODEX_PLANS[1:-1]
    quota = {"ok": True,
            "email": payload.get("email"),
            "plan_type": payload.get("plan_type"),
            "limit_reached": rl.get("limit_reached") if type(rl.get("limit_reached")) is bool else None,
            "allowed": rl.get("allowed") if type(rl.get("allowed")) is bool else None,
            "primary": pw,
            "secondary": sw,
            "banked": banked,
            "banked_weekly_left": (round(max(0, 100 - sw["used_percent"]))
                                   if sw and type(sw.get("used_percent")) in (int, float) else None),
            "banked_reset_credits": gift,
            "reset_credits": credits}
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
        require_valid_host(host, "ssh host")
        remote_cmd = remote_command([
            "sh", "-c",
            'mkdir -p "$1" && cat > "$2.tmp" && mv "$2.tmp" "$2"',
            "_", STORE_ROOT, ASSIGNMENTS_FILE,
        ])
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, remote_cmd],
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
    require_valid_host(args.host, "host")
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
    if _READ_ONLY[0]:
        raise AuthError(2, "redeem is not allowed in read-only mode")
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
    if _READ_ONLY[0]:
        raise AuthError(2, "HTTP POST is not allowed in read-only mode")
    req = urllib.request.Request(
        base + "/codex/rate-limit-reset-credits/consume?client_version=1.2.0",
        data=json.dumps({"redeem_request_id": credits[0]["id"]}).encode(),
        headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        out = json.loads(resp.read().decode())
    return {"redeemed": out.get("code") == "reset",
            "credit": out.get("credit", {}), "slug": args.slug or "(live)"}


def cmd_usage(args):
    require_token_harness(require_harness(args.harness), "usage", allow=("codex", "claude", "jev", "juice"))

    harness = require_harness(args.harness)
    if harness in ("jev", "juice"):
        rows = observe_juice(measure=True, require=True) if harness == "juice" else observe_jev(measure=True)
        out = []
        for r in rows:
            slug = r.get("slug") or harness
            if args.slug and slug != args.slug:
                continue
            u = r.get("usage") or {}
            out.append({"slug": slug, "live": bool(r.get("live")), "access_expired": False,
                        "auth_health": r.get("auth_health") or "unknown",
                        "observed_at": u.get("observed_at"), "usage": u})
        if args.slug and not out:
            raise AuthError(6, f"no stored profile {args.slug!r} for {harness}")
        return {"harness": harness, "accounts": out}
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
        accounts = [
            {"slug": r["slug"], "live": r["live"], "access_expired": False, "usage": r["usage"],
             "auth_health": r["auth_health"], "cooling_until": r["cooling_until"]}
            for r in rows if not args.slug or r["slug"] == slug_for(args.slug)]
        return {"harness": harness, "accounts": accounts + _unidentified_usage_rows(harness, args.slug)}
    live_ident = identity_of(live_record(harness)) if os.path.exists(live_path) else None
    for p in targets:
        record = read_json(p["path"])
        snap = usage_snapshot(record)
        out.append({"slug": p["slug"], "live": bool(live_ident and p["slug"] == live_ident["slug"]),
                    "access_expired": p["expired"], "usage": {k: v for k, v in usage_view(snap, with_banked=True).items() if k != "plan_type"}})
    return {"harness": harness, "accounts": out + _unidentified_usage_rows(harness, args.slug)}


def _unidentified_usage_rows(harness, asked_slug):
    """The unnamed live sign-in as its own usage row, so it is not silently left out."""
    advice = None if asked_slug else unidentified_live_advice(harness)
    if not advice:
        return []
    return [{"slug": None, "live": True, "unidentified": True, "advice": advice,
             "usage": {"ok": False, "measured": False, "error": advice}}]


def refresh_grant(record):
    """OAuth refresh grant — the same client_id codex itself uses. ROTATES the
    refresh token: the caller MUST persist the returned record immediately."""
    if _READ_ONLY[0]:
        raise AuthError(2, "credential refresh is not allowed in read-only mode")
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
        proc = peer_script(dest, ["status", "--json"], script_bytes)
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
        # a peer's stderr is never copied into the result: a fixed reason and the numeric status only
        last = {"error": f"ssh {dest}: peer status failed, exit {proc.returncode}"}
    return last


def cmd_fleet(args):
    if _READ_ONLY[0] and getattr(args, "save", False):
        raise AuthError(2, "fleet --save is not allowed in read-only mode")
    harness = require_harness(args.harness)
    rows = {}
    if harness in THIS_HOST_HARNESSES:
        # an observed key store is not replicated: this host's status only, no peer is asked and none is echoed,
        # and the shared roster is neither read nor written on its behalf
        if getattr(args, "save", False):
            raise AuthError(6, f"--save unsupported for {harness}: it is read from this host alone, so there is no fleet roster to save",
                            {"reason": "unsupported_operation", "capabilities": capabilities(harness)})
        hosts = [HOSTNAME]
        rows[HOSTNAME] = cmd_status(type("NS", (), {"harness": harness})())
    else:
        if args.hosts:
            hosts = [h.strip() for h in args.hosts.split(",") if h.strip()]
            for h in hosts:
                require_valid_host(h, "host")
            if args.save:
                save_fleet_hosts(hosts)
        else:
            hosts = load_fleet_hosts() or [HOSTNAME]
        script_bytes = _self_bytes()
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
    out = {"harness": harness, "hosts": hosts, "accounts": slugs, "rows": rows}
    if harness in THIS_HOST_HARNESSES:
        out["scope"] = THIS_HOST_SCOPE
    return out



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
    script_bytes = _self_bytes()
    remote_prov = {}
    for host in hosts_needed:
        require_valid_host(host, "peer host")
        for dest in ssh_dest_candidates(host):
            proc = peer_script(dest, ["provenance", "--harness", harness, "--json"], script_bytes, timeout=30)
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
            mine_now = access_view(harness, slug)
            if "error" in remote:
                findings.append({"slug": slug, "state": "writer-unreachable", "writer": writer,
                                 "note": f"could not reach {writer}: {remote['error']}"})
            elif mine_now.get("holds") == "reader":
                findings.append({"slug": slug, "writer": writer,
                                 **_reader_finding(mine_now, remote.get(slug) or {}, writer)})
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


def access_view(harness, slug):
    """The part of an account's record that a writer and its readers have in common: a digest of the
    access token (never the token), its expiry, and whether this copy also holds the refresh grant.
    Empty when this host has no readable copy."""
    try:
        _src, record = local_lineage(harness, slug)
        if record is None:
            return {}
        token = (_claude_oauth(record).get("accessToken") if "claudeAiOauth" in record
                 else _tokens_of(record).get("access_token"))
        if not isinstance(token, str) or not token:
            return {}
        return {"holds": "reader" if is_reader_record(record) else "grant",
                "access_digest": hashlib.sha256(token.encode()).hexdigest()[:16],
                "access_expires_at": access_expiry(record)}
    except (AuthError, OSError, ValueError, TypeError, AttributeError):
        return {}


def _reader_finding(mine, theirs, writer):
    """A reader copy never equals the writer's record (it has no refresh grant), so only the access
    token is compared. An older token that has not expired still works and is not stale. An expired
    token is never fresh: when the writer has nothing newer, renewal is stuck on the writer."""
    def expired(view):
        expiry = view.get("access_expires_at")
        return expiry is not None and expiry <= time.time()
    if theirs.get("holds") == "reader":
        return {"state": "STALE", "note": f"{writer} no longer holds the grant — run `sync --now`"}
    if not theirs.get("access_digest"):
        return {"state": "writer-unverified", "note": f"{writer} has no readable copy of this account"}
    same = theirs["access_digest"] == mine["access_digest"]
    if expired(mine) and (same or expired(theirs)):
        return {"state": "expired", "note": f"token expired; check renewal on {writer}, then run `sync`"}
    if same:
        return {"state": "fresh", "note": "reader copy has the writer's current access token"}
    if (mine.get("access_expires_at") or 0) > time.time():
        return {"state": "behind", "note": "writer has a newer token; this one still works until expiry"}
    return {"state": "STALE", "note": f"expired and {writer} has a newer token — run `sync`"}


def cmd_provenance(args):
    harness = require_harness(args.harness)
    return {slug: {**entry, **access_view(harness, slug)} for slug, entry in load_provenance(harness).items()}


def _litellm_ssh(cmd_argv, stdin_bytes=None, timeout=30):
    """llmproxy transport: direct `ssh llmproxy` first (the wired path), then
    the hostd jump with lxc-attach for hosts without the direct config."""
    require_valid_host(LLMPROXY_SSH_HOST, "ssh host")
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", LLMPROXY_SSH_HOST,
           remote_command(cmd_argv)]
    try:
        proc = subprocess.run(cmd, input=stdin_bytes, capture_output=True, timeout=timeout)
        if proc.returncode == 0:
            return proc
    except subprocess.TimeoutExpired:
        proc = None
    require_valid_host(LITELLM_VIA_HOST, "ssh host")
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", LITELLM_VIA_HOST,
           remote_command(["lxc-attach", "-n", LITELLM_CONTAINER, "--", *cmd_argv])]
    try:
        return subprocess.run(cmd, input=stdin_bytes, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None


def cmd_adopt(args):
    """Dream ACK-447fefa6b4: adopt what the litellm proxy currently holds.
    Its live auth.json is the only place its lineages stay fresh (rotation)."""
    harness = require_capable(require_harness(args.harness), "adopt", "capture")
    proc = _litellm_ssh(["cat", f"{LITELLM_TOKEN_DIR}/auth.json"])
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
    writer = _litellm_ssh([
        "sh", "-c",
        'cat > "$1/auth.json.tmp" && mv "$1/auth.json.tmp" "$1/auth.json" && chmod 600 "$1/auth.json"',
        "_", LITELLM_TOKEN_DIR,
    ], stdin_bytes=payload, timeout=30)
    if writer is None or writer.returncode != 0:
        err = writer.stderr.decode("utf-8", "replace").strip()[:160] if writer else "timed out"
        raise AuthError(5, f"writing litellm auth.json failed: {err}")
    snap = _litellm_ssh(["cp", f"{LITELLM_TOKEN_DIR}/auth.json", f"{LITELLM_TOKEN_DIR}/auth_{slug}.json"])
    restart = _litellm_ssh(["systemctl", "restart", LLMPROXY_SERVICE], timeout=60)
    if restart is None or restart.returncode != 0:
        raise AuthError(5, "llmproxy auth written but the service restart failed — check "
                           f"{LLMPROXY_SERVICE} on {LLMPROXY_SSH_HOST}")
    healthy = False
    for _ in range(6):
        time.sleep(2)
        probe = _litellm_ssh([
            "python3", "-c",
            "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:4000/health',timeout=5).status)",
        ], timeout=20)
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
    require_valid_host(args.host, "host")
    slug = slug_for(args.slug)
    store_file = os.path.join(store_dir(harness), f"{slug}.json")
    if not os.path.exists(store_file):
        raise AuthError(6, f"no stored profile {slug!r} for {harness}")
    record = read_json(store_file)
    dest = args.dest or f"~/.yggterm/auth-given/{harness}/{slug}.json"
    payload = (json.dumps(record, indent=2) + "\n").encode()
    if args.dest:
        remote_cmd = remote_command([
            "sh", "-c",
            'mkdir -p "$HOME/.yggterm/auth-given/$1" && '
            'chmod 700 "$HOME/.yggterm/auth-given" "$HOME/.yggterm/auth-given/$1" 2>/dev/null; '
            'cat > "$2.tmp" && chmod 600 "$2.tmp" && mv "$2.tmp" "$2"',
            "_", harness, args.dest,
        ])
    else:
        remote_cmd = remote_command([
            "sh", "-c",
            'mkdir -p "$HOME/.yggterm/auth-given/$1" && '
            'chmod 700 "$HOME/.yggterm/auth-given" "$HOME/.yggterm/auth-given/$1" 2>/dev/null; '
            'd="$HOME/.yggterm/auth-given/$1/$2.json"; '
            'cat > "$d.tmp" && chmod 600 "$d.tmp" && mv "$d.tmp" "$d"',
            "_", harness, slug,
        ])
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", args.host, remote_cmd]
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
        advice = status.get("live_unidentified")
        if advice:
            lines.append(f"live: ⚠ unidentified sign-in ({live['plan']}) account {live['account_id']} — {state}")
            lines.append(f"  {advice}")
        else:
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
            lines.append(f"  {p.get('slug') or '(unnamed)':<40} {p.get('plan') or 'unknown':<10}{suffix}")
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
    if _READ_ONLY[0] and (str(method).upper() != "GET" or body is not None):
        raise AuthError(2, "HTTP POST is not allowed in read-only mode")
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
    if _READ_ONLY[0]:
        return None      # learning an identity writes the sidecar; a display-only read leaves it unknown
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
    if _READ_ONLY[0]:
        return {"claude_json": "skipped", "reason": "read-only"}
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
    return _parse_reset_epoch(text)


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
    if _READ_ONLY[0]:
        raise AuthError(2, "credential refresh is not allowed in read-only mode")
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
    allow_refresh = allow_refresh and not _READ_ONLY[0]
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
    view `usage` and `publish` both read."""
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
    if _READ_ONLY[0]:
        raise AuthError(2, "HTTP POST is not allowed in read-only mode")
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
    require_token_harness(require_harness(args.harness), "publish", allow=("claude",))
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
    if _READ_ONLY[0]:
        raise AuthError(2, "login is not allowed in read-only mode")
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
GATEWAY_READ = frozenset({"accounts", "board", "usage", "status", "list", "slugs", "harnesses", "evidence", "fleet",
                          "policy", "doctor", "provenance", "router-policy"})
GATEWAY_CONTROL = GATEWAY_READ | frozenset({"switch", "rotate", "sync", "forget", "assign",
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
        if "=" in t and t.split("=", 1)[1].startswith("-"):
            raise AuthError(6, "gateway: option-shaped values are not accepted")
    i = 0
    while i < len(toks) and toks[i].startswith("-"):
        i += 2 if toks[i] == "--harness" else 1
    verb = toks[i] if i < len(toks) else ""
    if verb not in allowed:
        raise AuthError(6, f"gateway: {verb or '?'} is not allowed in scope {scope}; allowed: " + ", ".join(sorted(allowed)))
    if verb == "board" and any(t == "--watch" or t.startswith("--watch=") for t in toks):
        raise AuthError(6, "gateway: --watch is not allowed over gateway")
    if verb == "router-policy":
        _gateway_router_policy(scope, toks, i)
    if "--json" not in toks:
        toks.append("--json")
    return toks


# ── Usage board (YGG-AUTH-BOARD/1) ───────────────────────────────────────────
# A display of what the account document already holds. It never measures and never writes: the readers it calls
# are asked for what they already have (`measure=False`, and for the fleet view `persist=False`). Every string it
# shows is either a member of a closed vocabulary below or is computed here (numbers, ages, host names the local
# configuration already lists); nothing a peer or a provider wrote as prose is copied, filtered or echoed.
BOARD_SCHEMA = "YGG-AUTH-BOARD/1"
BOARD_DEFAULT_HARNESSES = ("claude", "codex")
BOARD_STALE_S = 300
BOARD_FUTURE_S = 60          # a reading stamped further ahead than this is not believed to be current
BOARD_PLANS = ("free", "plus", "pro", "max", "team", "business", "enterprise", "edu", "unknown")
BOARD_ROLES = ("writer", "reader", "unreconciled", "native", "unknown")
BOARD_HEALTH = ("ok", "reauthorization_required", "failed", "unknown")
BOARD_ERRORS = ("unmeasured", "unreachable", "timeout", "auth_required", "unavailable", "malformed", "unknown")
BOARD_WINDOWS = ("5h", "weekly", "monthly", "other", "weekly opus", "weekly sonnet")
BOARD_COUNTER_KEYS = frozenset({"calls", "successes", "failures", "input_tokens", "output_tokens"}
                               | {f"http_{c}" for c in JEV_CLASSES})
BOARD_READINGS = ("current", "stale", "unavailable")
BOARD_MODEL_GROUPS = {
    "claude": "claude",
    "gemini pro": "gemini-pro",
    "gemini-pro": "gemini-pro",
    "gemini flash": "gemini-flash",
    "gemini-flash": "gemini-flash",
    "gemini": "gemini",
    "openai": "openai",
    "gpt": "gpt",
}
_BOARD_EMAIL_RE = re.compile(r"[a-z0-9._+-]{1,64}@[a-z0-9._+-]{1,120}", re.ASCII)
_BOARD_ERROR_HINTS = (          # (code, substrings of the producer's text); the text itself is never kept
    ("auth_required", ("auth_failed", "reauth", "unauthor", "forbidden", "http 401", "http 403")),
    ("timeout", ("timeout", "timed out")),
    ("unreachable", ("unreachable", "connection", "dns", "network")),
    ("malformed", ("unexpected", "malformed", "not json", "shape", "invalid")),
    ("unavailable", ("no usage", "no balance", "unsupported", "unavailable", "not supported", "no endpoint")),
    ("unmeasured", ("unmeasured", "not measured")),
)


def _board_known_hosts():
    """The only host names the board will print: this one and the ones the local fleet list names."""
    return {HOSTNAME, *load_fleet_hosts()}


def _board_vocab(val, vocab, default="unknown"):
    return val if isinstance(val, str) and val in vocab else default


def _board_label(a):
    """Allowlist: email-shaped (local@domain); everything else becomes public_label(harness, slug)."""
    harness = a.get("harness") if isinstance(a.get("harness"), str) and a.get("harness") else "acct"
    email = a.get("email")
    if isinstance(email, str) and _BOARD_EMAIL_RE.fullmatch(email):
        return email
    slug = a.get("slug")
    if isinstance(slug, str) and slug:
        if _BOARD_EMAIL_RE.fullmatch(slug):
            return slug
        return public_label(harness, slug)
    return "unlabelled"


def _board_error_code(err, default="unknown"):
    if not isinstance(err, str) or not err.strip():
        return default
    low = err.lower()
    for code, needles in _BOARD_ERROR_HINTS:
        if any(n in low for n in needles):
            return code
    return "unknown"


def _board_num(val, lo=None):
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        return None
    return float(val) if lo is None or val > lo else None


def _parse_reset_epoch(val):
    if isinstance(val, bool):
        return None
    if isinstance(val, str):
        s = val.strip()
        if not s or len(s) > 48:
            return None
        try:
            if re.fullmatch(r'\d{8}', s):
                raise ValueError
            val = float(s)
        except ValueError:
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                val = dt.timestamp()
            except (ValueError, OverflowError, OSError):
                return None
    if isinstance(val, (int, float)):
        try:
            val = float(val)
        except (ValueError, OverflowError, OSError):
            return None
        if math.isfinite(val):
            if val > 1e11:
                val /= 1000
            if 946684800 <= val <= 4102444800:
                return val
    return None


def _board_window_label(minutes, name=None):
    """The label comes from the window's length; a provider's own wording only ever selects among these."""
    m = _board_num(minutes, 0)
    if m is not None:
        if 240 <= m <= 360:
            return "5h"
        if 9000 <= m <= 11000:
            return "weekly"
        if 40000 <= m <= 46000:
            return "monthly"
        return "other"
    tail = name.rsplit("·", 1)[-1].strip().lower() if isinstance(name, str) else ""
    return {"5h": "5h", "weekly": "weekly", "week": "weekly", "7d": "weekly", "monthly": "monthly"}.get(tail, "other")


def _board_window_item(label, w, now):
    if not isinstance(w, dict):
        return None
    pct = _board_num(w.get("used_percent"))
    ep = _parse_reset_epoch(w.get("resets_at") if w.get("resets_at") is not None else w.get("reset_at"))
    return {"name": label, "used_percent": None if pct is None else max(0.0, min(100.0, pct)),
            "resets_at": None if ep is None else int(round(ep)),
            "resets_in_s": None if ep is None else max(0, int(round(ep - now)))}


def _board_model_group(raw, seen_unknown):
    if not isinstance(raw, str) or not raw.strip():
        return None
    key = raw.strip().lower()
    if key in BOARD_MODEL_GROUPS:
        return BOARD_MODEL_GROUPS[key]
    if key not in seen_unknown:
        seen_unknown[key] = f"model-group-{len(seen_unknown) + 1}"
    return seen_unknown[key]


def _board_windows(usage, now):
    if not isinstance(usage, dict):
        return []
    out = []
    if isinstance(usage.get("windows"), list) and usage["windows"]:
        seen_unknown = {}
        for w in usage["windows"][:16]:
            if isinstance(w, dict):
                base = _board_window_label(w.get("window_minutes"), w.get("name"))
                raw_group = w.get("group")
                if not raw_group and isinstance(w.get("name"), str) and "·" in w["name"]:
                    raw_group = w["name"].split("·", 1)[0]
                grp = _board_model_group(raw_group, seen_unknown)
                label = f"{grp} {base}" if grp else base
                item = _board_window_item(label, w, now)
                if item is not None:
                    out.append(item)
        return out
    for key, label in (("five_hour", "5h"), ("seven_day", "weekly"),
                       ("seven_day_opus", "weekly opus"), ("seven_day_sonnet", "weekly sonnet")):
        item = _board_window_item(label, usage.get(key), now)
        if item is not None:
            out.append(item)
    return out


def _board_credits(usage, harness=None):
    c = usage.get("credits") if isinstance(usage, dict) else None
    if not isinstance(c, dict) or c.get("kind") != "balance":
        return None
    bal, used = _decimal_text(c.get("balance_text")), _decimal_text(c.get("used_text"))
    total = _juice_money_text(c.get("balance_usd")) if c.get("balance_usd") is not None else None
    unit = _decimal_text(c.get("unit_cost_text")) if harness == "juice" else None
    jobs = c.get("active_jobs") if harness == "juice" else None
    jobs = jobs if type(jobs) is int and 0 <= jobs <= 10 ** 6 else None
    limits = _juice_limits(c.get("limits")) if harness == "juice" else None
    designs = _juice_count(c.get("designs_left")) if harness == "juice" else None
    in_flight = _juice_count(c.get("in_flight_designs")) if harness == "juice" else None
    if all(v is None for v in (bal, used, total, unit, jobs, designs, in_flight, limits)):
        return None
    out = {"kind": "balance", "balance_text": bal, "used_text": used}
    if harness == "juice":
        for key in ("available_usd", "balance_usd", "held_usd", "estimated_per_design_usd"):
            out[key] = _juice_num(c.get(key))
        out.update(active_jobs=jobs, designs_left=designs, in_flight_designs=in_flight, limits=limits)
        if unit is not None:
            out["unit_cost_text"] = unit
        out["used_kind"] = ("held" if _juice_num(c.get("held_usd")) is not None
                            else "balance_minus_available" if used is not None else "unknown")
    if total is not None:
        out["total_text"] = total
    return out


def _board_counters(usage):
    c = usage.get("counters") if isinstance(usage, dict) else None
    if not isinstance(c, dict):
        return None
    vals = c.get("values") if isinstance(c.get("values"), dict) else {}
    out = {"kind": "counts",
           "values": {k: v for k, v in vals.items()
                      if k in BOARD_COUNTER_KEYS and type(v) is int and 0 <= v < 10 ** 15}}
    est = _decimal_text(c.get("estimated_cost_text"))
    if est is not None:
        out["estimated_cost_text"] = est
    rate = _decimal_text(c.get("rate_usd_per_1m_input_text"))
    if rate is not None:
        out["rate_usd_per_1m_input_text"] = rate
    if c.get("complete") is False:
        out["complete"] = False
        reasons = [r for r in (c.get("partial_reasons") or []) if isinstance(r, str) and r in JEV_PARTIAL_REASONS]
        if reasons:
            out["partial_reasons"] = reasons
    p = c.get("period") if isinstance(c.get("period"), dict) else None
    if p:
        since = _jev_period(p.get("since"))
        until = _jev_period(p.get("until"))
        scope = _jev_enum(p.get("scope"), JEV_WINDOW_SCOPES)
        if since or until or scope:
            out["period"] = {"since": since, "until": until, "scope": scope}
    return out


def _usage_state(u, now, has_data=None):
    if not isinstance(u, dict):
        return None, "unavailable"
    if has_data is None:
        has_data = bool(_board_windows(u, now) or _board_credits(u) or _board_counters(u))
    observed_at = _board_num(u.get("observed_at"), 0)
    age = None if observed_at is None else now - observed_at
    current = (u.get("measured") is True and has_data and not u.get("stale") and age is not None
               and -BOARD_FUTURE_S <= age <= BOARD_STALE_S)
    state = "current" if current else "stale" if has_data else "unavailable"
    age_s = max(0, int(round(age))) if age is not None and age >= -BOARD_FUTURE_S else None
    return age_s, state


def _board_account_row(a, host, now, known):
    u = a.get("usage") if isinstance(a.get("usage"), dict) else {}
    keep = lambda h: h if isinstance(h, str) and h in known else None
    if "live_on" in a:        # a fleet row
        live_on = sorted({keep(h) for h in (a.get("live_on") or []) if keep(h)})
        held_by = a.get("held_by") if isinstance(a.get("held_by"), dict) else {}
        mine = held_by.get(host) if isinstance(held_by.get(host), dict) else {}
        role_raw = mine.get("role")
    else:
        live_on = [host] if a.get("live") is True else []
        role_raw = a.get("role")
        held_by = None
    windows, credits, counters = _board_windows(u, now), _board_credits(u, a.get("harness")), _board_counters(u)
    has_data = bool(windows or credits or counters)
    observed_at = _board_num(u.get("observed_at"), 0)
    if observed_at is not None and a.get("harness") in ("juice", "jev"):
        observed_at = int(observed_at)
    age_s, reading = _usage_state(u, now, has_data=has_data)
    current = reading == "current"
    if held_by is not None:
        readings = []
        for h_name in sorted(held_by, key=str):
            h_info = held_by[h_name] if isinstance(held_by[h_name], dict) else {}
            r_info = h_info.get("reading") if isinstance(h_info.get("reading"), dict) else None
            if r_info is not None:
                h_age, h_state = _usage_state(r_info, now, has_data=bool(r_info.get("has_data")))
            elif h_name == u.get("from_host"):
                h_age, h_state = age_s, reading
            else:
                h_age, h_state = None, "unavailable"
            readings.append({"host": h_name if h_name in known else "?", "age_s": h_age, "state": h_state})
    else:
        readings = [{"host": host if host in known else "?", "age_s": age_s, "state": reading}]
    err = u.get("error")
    reason = None if current else _board_error_code(err, "unmeasured" if reading == "unavailable" else None)
    cooling = _board_num(a.get("cooling_until"), 0)
    br = a.get("banked_resets") if "banked_resets" in a else u.get("banked_resets")
    return {
        "label": _board_label(a), "plan": _board_vocab(a.get("plan"), BOARD_PLANS),
        "live": host in live_on, "live_on": live_on,
        "role": _board_vocab(role_raw, BOARD_ROLES), "writer": keep(a.get("writer")),
        "health": _board_vocab(a.get("auth_health"), BOARD_HEALTH), "cooling_until": cooling,
        "windows": windows, "credits": credits, "counters": counters,
        "banked_resets": br if type(br) is int and 0 <= br < 10 ** 6 else None,
        "observed_at": observed_at, "reading": reading, "stale": reading == "stale",
        "unmeasured_reason": reason, "from_host": keep(u.get("from_host")),
        "readings": readings,
    }


def _board_hosts(doc, known):
    """Per-host reachability and freshness, as the document states it. A document that carries no host table is
    this host alone."""
    table = doc.get("hosts") if isinstance(doc.get("hosts"), dict) else {HOSTNAME: {"reachable": True, "age_s": 0}}
    out = []
    for name in sorted(table, key=str):
        row = table[name] if isinstance(table[name], dict) else {}
        age = row.get("age_s")
        out.append({"host": name if name in known else "?", "reachable": row.get("reachable") is True,
                    "age_s": age if type(age) is int and age >= 0 else None})
    return out


def _pick_next_with_headroom(harnesses_out, now=None):
    """The least-used account that could take over: not live here, not cooling, not needing re-login, and with a
    CURRENT reading under 100%. A stale or unavailable reading is never evidence of headroom."""
    if now is None:
        now = time.time()
    best = None
    for h_block in harnesses_out:
        for acct in h_block["accounts"]:
            if (acct["live"] or acct["reading"] != "current" or acct["health"] in ("reauthorization_required", "failed")
                    or (acct["cooling_until"] is not None and acct["cooling_until"] > now)):
                continue
            pcts = [w["used_percent"] for w in acct["windows"] if w["used_percent"] is not None]
            if not pcts or max(pcts) >= 100.0:
                continue
            if best is None or max(pcts) < best[0]:
                best = (max(pcts), {"harness": h_block["harness"], "label": acct["label"]})
    return best[1] if best is not None else None


def build_board_doc(accounts_doc, harnesses, now=None):
    """Build YGG-AUTH-BOARD/1 strictly from an account document (local or fleet)."""
    now = float(now if now is not None else time.time())
    doc = accounts_doc if isinstance(accounts_doc, dict) else {}
    known = _board_known_hosts()
    fleet = doc.get("schema") == FLEET_SCHEMA
    hosts = _board_hosts(doc, known)
    scopes = doc.get("scopes") if isinstance(doc.get("scopes"), dict) else {}
    gen = _board_num(doc.get("generated_at"), 0)
    by_harness = {h: [] for h in harnesses}
    for a in (doc.get("accounts") if isinstance(doc.get("accounts"), list) else []):
        if isinstance(a, dict) and a.get("harness") in by_harness:
            by_harness[a["harness"]].append(_board_account_row(a, HOSTNAME, now, known))
    blocks = [{"harness": h, "scope": "fleet" if fleet and scopes.get(h) != THIS_HOST_SCOPE else "this-host",
               "accounts": by_harness[h]} for h in harnesses]
    return {
        "schema": BOARD_SCHEMA, "host": HOSTNAME, "generated_at": int(gen if gen is not None else now),
        "fleet": fleet, "complete": all(h["reachable"] for h in hosts), "hosts": hosts,
        "harnesses": blocks, "next_with_headroom": _pick_next_with_headroom(blocks, now=now),
    }


def _format_age(age_s):
    s = max(0, int(round(age_s)))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h"
    return f"{s // 86400}d"


def _format_reset(resets_at, resets_in_s, now):
    ep = _parse_reset_epoch(resets_at)
    diff = resets_in_s if resets_in_s is not None else (max(0, int(round(ep - now))) if ep is not None else None)
    if diff is None:
        return ""
    if diff <= 0:
        return "now"
    if diff < 3600:
        return f"in {max(1, diff // 60)}m"
    if diff < 24 * 3600:
        return f"in {diff // 3600}h {(diff % 3600) // 60:02d}m"
    if ep is not None:
        dt = datetime.fromtimestamp(ep)
        now_dt = datetime.fromtimestamp(now)
        if (dt.date() - now_dt.date()).days == 1:
            return f"tomorrow {dt:%H:%M}"
        return f"{dt:%b %d %H:%M}"
    return f"in {diff // 3600}h"


def _threshold_color(pct, stale=False):
    if stale or pct is None:
        return "\x1b[90m"
    if pct < 60.0:
        return "\x1b[32m"
    if pct <= 85.0:
        return "\x1b[33m"
    return "\x1b[31m"


def _paint(text, ansi, color):
    return f"{ansi}{text}\x1b[0m" if color and ansi else text


def _board_none_line(block, hosts):
    down = [h["host"] for h in hosts if not h["reachable"]]
    if block.get("scope") == "this-host":
        return "(none on this host)"
    if down:
        return "(none seen; unreachable: " + ", ".join(down) + ")"
    return "(no accounts)"


def render_board(board, width=None, color=None, now=None):
    """Render YGG-AUTH-BOARD/1 for terminal display (honours NO_COLOR, non-tty, and width)."""
    import shutil
    if now is None:
        now = float(board.get("generated_at") or time.time())
    if width is None:
        width = shutil.get_terminal_size((80, 24)).columns
    if color is None:
        color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    compact = width < 60
    fill_ch, empty_ch = ("█", "░") if color else ("#", "-")
    hosts = board.get("hosts") or []
    grey = "\x1b[90m"
    lines = []
    for h_block in board.get("harnesses", []):
        lines.append(_paint(h_block["harness"].upper(), "\x1b[1m", color))
        accts = h_block.get("accounts") or []
        if not accts:
            lines.append(_paint("  " + _board_none_line(h_block, hosts), grey, color))
            lines.append("")
            continue
        for acct in accts:
            current = acct.get("reading") == "current"
            marker = "●" if acct.get("live_on") else "○"
            badges = []
            if acct.get("cooling_until") and acct["cooling_until"] > now:
                badges.append(f"walled until {datetime.fromtimestamp(acct['cooling_until']):%H:%M}")
            elif current:
                for w in acct.get("windows", []):
                    if w.get("used_percent") is not None and w["used_percent"] >= 100.0:
                        ep = _parse_reset_epoch(w.get("resets_at"))
                        badges.append(f"walled until {datetime.fromtimestamp(ep):%H:%M}" if ep else "walled")
                        break
            if acct.get("health") == "reauthorization_required":
                badges.append("reauth needed")
            if acct.get("banked_resets"):
                n = acct["banked_resets"]
                badges.append(f"banked: {n} reset" + ("" if n == 1 else "s"))
            if acct.get("reading") == "stale":
                badges.append("stale (" + (_format_age(now - acct["observed_at"]) if acct.get("observed_at") is not None
                                           else "age unknown") + ")")
            elif acct.get("reading") == "unavailable":
                badges.append("unavailable")
            if board.get("fleet") and h_block.get("scope") == "fleet":
                if acct.get("live_on"):
                    badges.append("live: " + ",".join(acct["live_on"]))
                if acct.get("writer"):
                    badges.append("writer: " + acct["writer"])
                if acct.get("from_host"):
                    badges.append("from " + acct["from_host"])

            if compact:
                w_lim = max(20, width)
                state_tag = ("[stale]" if acct.get("reading") == "stale"
                             else "[unavailable]" if acct.get("reading") == "unavailable"
                             else "[walled]" if any(b.startswith("walled") for b in badges)
                             else "[reauth]" if "reauth needed" in badges
                             else "")
                if acct.get("windows"):
                    w_bits = [f"{w['name']} {int(round(w['used_percent']))}%"
                              for w in acct["windows"] if w.get("used_percent") is not None]
                    num_part = " ".join(w_bits)
                elif acct.get("credits"):
                    c = acct["credits"]
                    if c.get("balance_text") is not None:
                        num_part = f"${c['balance_text']} left"
                    elif c.get("total_text") is not None:
                        num_part = f"avail ? (total ${c['total_text']})"
                    else:
                        num_part = "avail ?"
                elif acct.get("counters"):
                    num_part = f"calls {(acct['counters'].get('values') or {}).get('calls', 0)}"
                else:
                    num_part = f"— {acct.get('unmeasured_reason') or 'unmeasured'}"
                head = f"  {marker} {acct['label']}"
                if state_tag:
                    full = f"{head} {state_tag} {num_part}".strip() if num_part else f"{head} {state_tag}"
                    if len(full) <= w_lim:
                        line = full
                    else:
                        no_num = f"{head} {state_tag}"
                        if len(no_num) <= w_lim:
                            line = no_num
                        else:
                            avail = w_lim - len(f"  {marker}  {state_tag}")
                            if avail >= 1:
                                line = f"  {marker} {acct['label'][:avail]} {state_tag}"
                            else:
                                line = f"{marker} {state_tag}"[:w_lim]
                else:
                    full = f"{head} {num_part}".strip() if num_part else head
                    line = full[:w_lim]
                lines.append(line)
                continue

            plan_s = f" ({acct['plan']})" if acct.get("plan") and acct["plan"] != "unknown" else ""
            badge_s = ("  " + " · ".join(badges)) if badges else ""
            lines.append(f"  {marker} {acct['label']}{plan_s}{badge_s}")
            if acct.get("windows"):
                for w in acct["windows"]:
                    pct = w.get("used_percent")
                    if pct is None:
                        bar, pct_s, ansi = empty_ch * 20, "  —%", grey
                    else:
                        filled = max(0, min(20, int(round((pct / 100.0) * 20))))
                        bar = fill_ch * filled + empty_ch * (20 - filled)
                        pct_s = f"{int(round(pct)):3d}%"
                        ansi = _threshold_color(pct, stale=not current)
                    reset_s = _format_reset(w.get("resets_at"), w.get("resets_in_s"), now)
                    lines.append(f"    {w['name']:<12} {_paint(bar, ansi, color)} {_paint(pct_s, ansi, color)}  {reset_s}".rstrip())
            elif acct.get("credits"):
                c = acct["credits"]
                bal_s = f"${float(c['balance_text']):.2f} left" if c.get("balance_text") is not None else "available unknown"
                kind = c.get("used_kind")
                label = {"held": "held", "balance_minus_available": "balance minus available"}.get(kind, "spent")
                used_s = (f"${float(c['used_text']):.2f} {label}" if c.get("used_text") is not None
                          else "held unknown" if kind == "unknown" else "spent unknown")
                parts = [bal_s, used_s]
                if c.get("total_text") is not None:
                    parts.append(f"total ${float(c['total_text']):.2f}")
                txt = "credits " + " · ".join(parts)
                lines.append("    " + _paint(txt, "" if current else grey, color))
            elif acct.get("counters"):
                c = acct["counters"]
                vals = c.get("values") or {}
                txt = f"calls {vals.get('calls', 0)} ({vals.get('successes', 0)} ok, {vals.get('failures', 0)} fail)"
                if c.get("estimated_cost_text"):
                    txt += f" · est ${c['estimated_cost_text']}"
                if c.get("complete") is False:
                    reasons = [r for r in (c.get("partial_reasons") or []) if r]
                    txt += f" · partial ({', '.join(reasons)})" if reasons else " · partial"
                p = c.get("period") if isinstance(c.get("period"), dict) else None
                if p and (p.get("since") or p.get("until")):
                    txt += f" · {p.get('since') or '?'}..{p.get('until') or '?'}"
                lines.append("    " + _paint(txt, "" if current else grey, color))
            else:
                lines.append("    " + _paint(f"— {acct.get('unmeasured_reason') or 'unmeasured'}", grey, color))
        lines.append("")

    if board.get("fleet") and hosts:
        bits = [f"{h['host']} " + ("ok" + (f" ({_format_age(h['age_s'])})" if h.get("age_s") else "") if h["reachable"]
                                    else "unreachable") for h in hosts]
        lines.append("hosts: " + " · ".join(bits))
        if not board.get("complete"):
            lines.append(_paint("incomplete: unreachable hosts may hold accounts or live sessions not shown above", grey, color))
    if board.get("next_with_headroom"):
        nwh = board["next_with_headroom"]
        lines.append(f"next with headroom: {nwh['harness']}/{nwh['label']}")
    host = board.get("host") or HOSTNAME
    lines.append(_paint(f"{host} · {datetime.fromtimestamp(now).strftime('%H:%M:%S')} · last known readings; "
                        "the board never measures (`accounts --measure` refreshes)", grey, color))
    return "\n".join(lines)


def _resolve_board_harnesses(args):
    if getattr(args, "all", False):
        return ACCOUNT_HARNESSES
    raw = getattr(args, "harness", None)
    if raw is None:
        return BOARD_DEFAULT_HARNESSES
    if raw.strip() == "all":
        return ACCOUNT_HARNESSES
    names = tuple(dict.fromkeys(h.strip() for h in raw.split(",") if h.strip()))
    if not names:
        raise AuthError(2, f"no harness specified; available: {', '.join(ACCOUNT_HARNESSES)}")
    for h in names:
        if h not in ACCOUNT_HARNESSES:
            raise AuthError(2, f"unknown harness {h!r}; available: {', '.join(ACCOUNT_HARNESSES)}")
    return names


def cmd_board(args):
    if getattr(args, "watch", None) is not None:
        if args.json:
            raise AuthError(2, "--json and --watch cannot be combined")
        if not sys.stdout.isatty():
            raise AuthError(2, "--watch requires a tty on stdout")
    harnesses = _resolve_board_harnesses(args)
    # the board displays; it neither measures nor persists (no usage cache, no learned ssh destination)
    prev_ro = _READ_ONLY[0]
    _READ_ONLY[0] = True
    try:
        doc = fleet_accounts(harnesses, persist=False) if args.fleet else local_accounts(harnesses)
    finally:
        _READ_ONLY[0] = prev_ro
    return build_board_doc(doc, harnesses)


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
    prev = _READ_ONLY[0]
    if scope == "read":
        _READ_ONLY[0] = True
    try:
        return main(argv)
    finally:
        _READ_ONLY[0] = prev


class _StrictParser(argparse.ArgumentParser):
    """Every option is spelled in full. An abbreviation would reach a gated option (`--meas`, `--sav`) by a
    spelling the gateway's allowlist never saw, on every verb."""
    def __init__(self, *a, **kw):
        kw["allow_abbrev"] = False
        super().__init__(*a, **kw)


def main(argv=None):
    raw = sys.argv[1:] if argv is None else list(argv)
    if raw[:1] == ["gateway"]:
        return gateway_main(raw[1:])
    parser = _StrictParser(
        prog="ygg-auth.py",
        description="Fleet auth-rotation plane: fast multi-account switching for harness CLIs.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Refresh grants never leave their writer host; readers hold access tokens only. Output never prints tokens.")
    parser.add_argument("--harness", default=None, help="target harness (default codex)")
    parser.add_argument("--read-only", action="store_true",
                        help="read-only mode: never persist anything to disk")
    # Subparsers re-declare --harness with a SUPPRESS default so it may sit on
    # either side of the verb (`--harness claude capture` AND `capture --harness
    # claude`) without the sub-default clobbering the top-level value.
    sub_parent = argparse.ArgumentParser(add_help=False)
    sub_parent.add_argument("--harness", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    sub_parent.add_argument("--read-only", action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="verb", required=True, parser_class=_StrictParser)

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

    p = sub.add_parser("board", parents=[sub_parent],
                       help="usage board for agents and humans: last known readings of claude,codex by default; never measures")
    p.add_argument("--all", action="store_true", help="include all supported harnesses")
    p.add_argument("--fleet", action="store_true", help="include per-host liveness and writer from the fleet")
    p.add_argument("--watch", nargs="?", const=30, type=int, default=None,
                   help="refresh in place on a tty every N seconds (default 30, min 10)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_board)

    p = sub.add_parser("slugs", parents=[sub_parent], help="machine verb: the account names this host holds")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_slugs)

    p = sub.add_parser("access", parents=[sub_parent],
                       help="writer side of a reader pull (machine verb; emits access tokens on stdout only)")
    p.add_argument("--slug", required=True)
    p.add_argument("--for-reader", action="store_true")
    p.add_argument("--json", action="store_true", help="report a refusal as JSON, with its reason")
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

    p = sub.add_parser("rotate", parents=[sub_parent], help="explicitly switch to the freshest profile between jobs")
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
                   help="report an adapter-observed typed failure without switching or launching")
    p.add_argument("--event-id", default=None,
                   help="bounded event id for the reported failure")
    p.add_argument("--observed-active-hash", default=None,
                   help="the active record digest the adapter observed failing")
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
                   help="accepted for compatibility; device codes are never posted")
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
    if args.verb != "board" and args.harness is None:
        args.harness = "codex"
    os.umask(0o077)  # consult 2026-09-20: nothing this tool writes is ever group/other-readable
    args.json = getattr(args, "json", False)
    prev_ro = _READ_ONLY[0]
    if getattr(args, "read_only", False):
        _READ_ONLY[0] = True
    if not _READ_ONLY[0] and getattr(args, "harness", None) in ("claude", "all") and args.verb in ("status", "list", "capture", "switch", "rotate", "fleet"):
        global _CLAUDE_NET_LEARN
        _CLAUDE_NET_LEARN = True   # one profile call per UNKNOWN credential, then cached in the sidecar
    try:
        if _READ_ONLY[0] and (
            args.verb in READ_ONLY_REFUSED_VERBS
            or (args.verb in ("policy", "router-policy") and getattr(args, "action", None) == "set")
            or (args.verb == "fleet" and getattr(args, "save", False))
        ):
            raise AuthError(2, f"{args.verb} is not allowed in read-only mode")
        out = args.func(args)
    except AuthError as exc:
        if args.json:
            print(json.dumps({"schema_version": SCHEMA_VERSION, "outcome": "error", "harness": args.harness,
                              "error": {"code": exc.code, "message": str(exc), **exc.details}}))
        else:
            print(f"⛔ {exc}", file=sys.stderr)
        return exc.code
    finally:
        _READ_ONLY[0] = prev_ro
    if args.json:
        if not out.get("_printed"):     # `access` has written its bundle already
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
        elif args.verb == "login" and out.get("state") == "pending" and out.get("stage") == "finalizing":
            print(f"  login stored for {out.get('logged_in')}; finishing up ({out.get('warning') or 'in progress'})")
            print(f"  then: ygg auth login --harness codex --status {out['login_id']}")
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
        elif args.verb == "publish":
            if out.get("dry_run"):
                print(json.dumps(out["payload"], indent=2))
            else:
                print(f"feed {'ok' if out.get('ok') else 'FAILED'} ({out.get('accounts', 0)} accounts)")
        elif args.verb == "usage" and args.harness == "juice":
            if not out["accounts"]:
                print("  juice: no quota reading available")
            for acct in out["accounts"]:
                u = acct["usage"]
                name = acct["slug"]
                obs = u.get("observed_at")
                when = datetime.fromtimestamp(obs, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if isinstance(obs, (int, float)) else "?"
                if not u.get("measured") and not u.get("credits"):
                    oneline = " ".join((u.get("error") or "unmeasured").split())
                    print(f"  {name:<20} ⛔ {oneline[:90]} (at {when})")
                    continue
                c = u.get("credits") or {}
                flag = "stale" if u.get("stale") else "ok"
                avail = c.get("available_usd")
                bal = c.get("balance_usd")
                held = c.get("held_usd")
                est = c.get("estimated_per_design_usd")
                parts = [f"${avail:.2f} available" if isinstance(avail, (int, float)) else "available unknown"]
                if isinstance(bal, (int, float)):
                    parts.append(f"balance ${bal:.2f}")
                if isinstance(held, (int, float)) and held > 0:
                    parts.append(f"held ${held:.2f}")
                elif held is None:
                    parts.append("held unknown")
                unit_s = f"${_juice_money_text(est)}/design" if est is not None else "unit cost ?"
                jobs_s = f" | {c['active_jobs']} active" if c.get("active_jobs") is not None else ""
                err_s = f" ({u['error']})" if u.get("stale") and u.get("error") else ""
                print(f"  {name:<20} {flag:<8} {', '.join(parts)} | {unit_s}{jobs_s} | as of {when}{err_s}")
        elif args.verb == "usage" and args.harness == "jev":
            if not out["accounts"]:
                print("  jev: no usage feed found")
            for acct in out["accounts"]:
                u = acct["usage"]
                name = acct["slug"]
                obs = u.get("observed_at")
                when = datetime.fromtimestamp(obs, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if isinstance(obs, (int, float)) else "?"
                if not u.get("measured"):
                    oneline = " ".join((u.get("error") or "unmeasured").split())
                    print(f"  {name:<20} ⛔ {oneline[:90]} (at {when})")
                    continue
                c = u.get("counters") or {}
                vals = c.get("values") or {}
                calls = vals.get("calls", 0)
                ok_c = vals.get("successes", 0)
                bad_c = vals.get("failures", 0)
                est_s = f"est ${c['estimated_cost_text']}" if c.get("estimated_cost_text") else "est $?"
                rate_s = f"${c['rate_usd_per_1m_input_text']}/1M input tok" if c.get("rate_usd_per_1m_input_text") else "rate ?"
                p = c.get("period") or {}
                since_s, until_s = p.get("since") or "?", p.get("until") or "?"
                period_s = f"{since_s}..{until_s}"
                if p.get("scope"):
                    period_s += f" ({p['scope']})"
                reasons = [r for r in (c.get("partial_reasons") or []) if r]
                cov_s = f"partial ({', '.join(reasons)})" if reasons else "partial"
                flag = "stale" if u.get("stale") else "partial"
                print(f"  {name:<20} {flag:<8} {calls} calls ({ok_c} ok, {bad_c} fail) | {est_s} | {rate_s} | {cov_s} | period {period_s} | as of {when}")
        elif args.verb == "usage" and args.harness == "claude":
            def cw(w):
                if not w:
                    return "—"
                when = f"{w['reset_in_minutes'] // 60}h{w['reset_in_minutes'] % 60:02d}m" if w.get("reset_in_minutes") is not None else "?"
                return f"{w['used_percent']:5.1f}% (resets {when})"
            for acct in out["accounts"]:
                u = acct["usage"]
                if acct.get("unidentified"):
                    print(f"  {'(unidentified sign-in) ←live':<44} ⛔ {acct['advice']}")
                    continue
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
                if acct.get("unidentified"):
                    print(f"  {'(unidentified sign-in) ←live':<44} ⛔ {acct['advice']}")
                    continue
                name = acct["slug"] + (" ←live" if acct["live"] else "")
                if not u.get("measured"):
                    oneline = " ".join((u.get("error") or "unknown error").split())
                    print(f"  {name:<44} ⛔ {oneline[:90]}")
                    continue
                pri, sec = u["five_hour"], u["seven_day"]
                def w(x):
                    if not x:
                        return "—"
                    minutes = x.get('reset_in_minutes')
                    when = f"in {minutes}m" if minutes is not None else f"at {x.get('resets_at') or '?'}"
                    return f"{x['used_percent']}% used, resets {when}"
                if u.get("limit_reached"):
                    flag = "⛔ LIMIT"
                elif (sec or {}).get("used_percent", 0) >= 100:
                    flag = "⏳ WALLED"
                elif u.get("redeemable"):
                    flag = "⭐ BANKED"
                else:
                    flag = "ok"
                print(f"  {name:<44} {flag:<8} {w(pri)} | {w(sec)}")
        elif args.verb == "refresh":
            print(f"🔄 refreshed {out['refreshed']}; persisted to {out['persisted']}")
        elif args.verb == "fleet":
            for host, row in out["rows"].items():
                if row.get("error"):
                    print(f"  {host:<12} ⛔ {row['error'][:80]}")
                    continue
                live = (row.get("live") or {}).get("slug") or ("(unidentified)" if row.get("live") else "(none)")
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
                mark = "⛔" if f["state"] in ("STALE", "expired") else "·"
                if f["state"] in ("STALE", "expired", "writer-unreachable"):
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
        elif args.verb == "board":
            if args.watch is not None:
                interval = max(10, args.watch)
                try:
                    while True:
                        sys.stdout.write("\x1b[2J\x1b[H" + render_board(out) + "\n")
                        sys.stdout.flush()
                        time.sleep(interval)
                        out = cmd_board(args)
                except KeyboardInterrupt:
                    pass
            else:
                print(render_board(out))
        else:
            print("Auth " + args.verb.replace("_", " "))
            print("\n".join(render_fields(out)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
