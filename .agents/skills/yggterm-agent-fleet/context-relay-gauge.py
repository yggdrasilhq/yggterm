#!/usr/bin/env python3
"""context-relay-gauge — tell a session how much of its window is gone, BEFORE the wall.

⛔⛔ THE DEFECT THIS EXISTS FOR — measured, not imagined (one campaign, 2026-08-09/10).

One session ran a relay for 8.5 hours on `opus[1m]` with
`autoCompactEnabled:false`. It grew 49k → **976,493** tokens and at 00:00:37 the API
began answering **"Prompt is too long"**. It never recovered. The booter then kicked
the corpse every ~10 minutes for the next TEN HOURS, and the owner found it by
looking at a screen.

★ THE THREE FACTS THAT MAKE THIS A TOOL AND NOT A REMINDER:

 1. **Nothing in the loop measured context.** The campaign door told the session HOW
    to spawn a successor and never WHEN. A rule with no trigger is a wish. Every
    other campaign survived only because a HUMAN stopped it in time — of 62 fleet
    sessions above 500k tokens, this is the only one that ever hit the wall, and it
    is the only one that was being driven by a machine instead of a person.

 2. **A dead session is INVISIBLE to an activity watchdog, because it answers
    FASTER than a live one.** `ygg-babysit.classify()` reads the transcript's
    *mtime*; "Prompt is too long" comes back in 5–66 ms and still writes three rows,
    so every boot reset the age to ~0 and the log reads `WORKING 0.1m` about a
    session that had been dead for two hours. ⇒ **An error returned faster than a
    success looks like health to anything that measures activity rather than
    outcome.** (Routed to the yggterm campaign, whose code that is. Not fixed here.)

 3. ⇒ So the check must run INSIDE the session, on the way IN, on every prompt —
    the one moment that is guaranteed to happen and cannot be forgotten by a fresh
    agent whose discipline resets every session. It fires on the booter's kick too,
    which is precisely the caller that has no judgement of its own.

★ WHY A THRESHOLD. A relay hands over a WRITTEN brief plus a repo state, and it lands
  best with runway (~300k tokens on a 1M window). That is the protection wherever the
  CLI's native compaction is OFF (settings `autoCompactEnabled:false`, or DISABLE_AUTO_COMPACT
  / DISABLE_COMPACT in the environment): the handover messages apply there. Where native
  compaction is configured ON, the gauge commands no relay; instead it asks for handover
  notes before the session compacts (see `claude_compaction_policy` and `compaction_point`).
  Where an auto-compaction window is configured, the CLI compacts at that window minus
  33k tokens, so the advice is measured against that point and not against the model's
  window: a percentage of a 1M window would first speak after a 500k window had already
  compacted. A compaction keeps only a summary, so the gauge must warn early enough for
  the notes to be written first. An actual overflow is always a HOLD.

Hook mode never fails a session. Explicit CLI --report failures must remain
visible: the native Codex reader reports unknown/exit 3 rather than guessing
another session or silently returning a healthy-looking success.

⛔ IT IS SILENT BELOW `NOTICE`. A warning printed on every turn is read on none.

Usage:
    context-relay-gauge.py                 # hook mode: JSON on stdin (UserPromptSubmit)
    context-relay-gauge.py --report        # CLI mode: always print, even when green
    context-relay-gauge.py --session <uuid> [--report]

Env overrides (percent of window): CTX_NOTICE=55 CTX_LAND=70 CTX_CRITICAL=85

Contract, evidence rules and the compaction/error policy for Claude sessions:
docs/spec-claude-context-calibration.md (repository root). This script is the reference
implementation of that spec; where the two disagree, fix the one that drifted.
"""
import json
import os
import sys
from pathlib import Path

HOME = Path.home()
PROJECTS = HOME / ".claude" / "projects"
# ⭐ The gauge PUBLISHES its reading. An external watchdog cannot see a session's
#    token count — that number exists only inside the CLI — and fact (2) above is
#    what happens when it has to guess from file mtimes instead. One small file
#    per session turns "is it about to die" from an inference into a lookup.
PUBLISH = HOME / ".claude" / "context-gauge"

# zcode (taught 2026-09-04, owner-directed): the rollout dir holds one
# `model-io-<session>.jsonl` per session — the model I/O log, not a Claude
# transcript. Same publish/verdict plane; a different reader below.
ZCODE_ROLLOUT = HOME / ".zcode" / "cli" / "rollout"

# AutoClaw (z.ai desktop, pi-runtime; taught 2026-10-16): each agent run lands
# under `<AutoClaw config>/accounts/<acct>/runtime/traces/<run-id>/` as
# `transcript-<session>.jsonl`. The truth is already computed BY the harness:
# every `assistant` entry carries `payload.data.usage.contextTokens` (exact
# context used) and `usage.windowTokens` (the model's real window) plus
# `payload.data.model.model` (e.g. "zai_glm-5.3-flash"). We read those
# directly — no window table needed, no "ASSUMED" risk. Session ids are the
# transcript's own uuid; the session marker `<!-- autoclaw-session:<id> -->`
# is not needed because AutoClaw names the file after the session.
AUTOCLAW_CONFIGS = tuple(sorted((HOME / ".config").glob("AutoClaw*")))

_THRESHOLD_ERROR = False
NOTICE, LAND, CRITICAL = 55, 70, 85
try:
    NOTICE, LAND, CRITICAL = (int(os.environ.get("CTX_NOTICE", "55")),
                             int(os.environ.get("CTX_LAND", "70")),
                             int(os.environ.get("CTX_CRITICAL", "85")))
    if not 0 <= NOTICE < LAND < CRITICAL <= 100:
        raise ValueError("invalid threshold order/range")
except ValueError:
    # Keep module import/hook nonfatal; main refuses to use fallback values
    # for an explicit reading. Never leak an arbitrary environment value.
    _THRESHOLD_ERROR = True

# ⚠ Read from the END. These transcripts reach 6 MB and this runs on every prompt;
#   a full parse would put a visible pause in front of every thing the owner types.
TAIL_BYTES = 3_000_000


# ⛔⛔ THE 2026-08-20 INSTANCE THIS TABLE EXISTS FOR: a Fable session at 186k/1M (19%,
#   /context-verified) was told "93% of the 200k window — THE WALL IS CLOSE" and relayed
#   twice off the false wall; the owner killed the spun successors by hand. Fable's window
#   is NATIVELY 1M with no `[1m]` selector anywhere — env, settings and suffix heuristics
#   all miss it. The model id in the transcript's assistant records is the truth the API
#   actually answered with; map THAT, and when the model is not in the table say so
#   instead of asserting 200k.
# ⛔⛔ THE 2026-08-21 INSTANCE — THE SAME BUG, ONE MODEL LATER, AND THE FIX ABOVE WAS
#   SCOPED TO FABLE SO IT DID NOT TRANSFER. An Opus 5 session at 179.7k/1M (18%,
#   /context-verified) was told "90% of the 200k window — THE WALL IS CLOSE AND IT IS NOT
#   SURVIVABLE". It refused a 103-image reading job it had ~816k of room for, and was three
#   steps into retiring itself when the owner ran /context and caught it.
#   ⭐ THE DANGEROUS PART IS NOT THE NUMBER, IT IS THE CONFIDENCE: because "opus" sat in the
#   200k table, window_for returned assumed=False, which SUPPRESSES the "WINDOW ASSUMED —
#   verify with /context" banner. The one safety valve the Fable fix added was switched off
#   by the very table that was wrong. A bare-family token ("opus") cannot carry a window,
#   because the window changes BETWEEN GENERATIONS of the same family.
#   ⇒ Opus 5's window is NATIVELY 1M on this plan — settings.json reads plain
#   `claude-opus-5`, there is no `[1m]` suffix in env, settings or the transcript, so every
#   selector heuristic below misses it. Match the GENERATION, never the family, and let
#   anything unrecognised fall through to assumed=True rather than asserting 200k.
# ⛔⛔ THE 2026-11-12 INSTANCE — THE SAME RULE, BROKEN BY TWO BARE FAMILY TOKENS: "haiku" and
#   "sonnet" sat in the 200k table, so a claude-haiku-5-5 session (native CLI
#   modelUsage.contextWindow 1000000) was read as a 200k window with assumed=False, which
#   asserted a wall at ~95% of a session that had used ~190k. Family tokens are removed. The
#   only 200k authority a model may carry is an exact id whose window was measured.
KNOWN_1M_MODEL_TOKENS = ("fable", "opus-5", "opus5")
# Whole-id matches measured from the native CLI's modelUsage.contextWindow. A substring is NOT
# used here: a future id that merely shares a prefix must earn its own entry.
KNOWN_1M_EXACT_MODEL_IDS = ("claude-haiku-5-5",)
# ⛔ "opus" alone is NOT in this table on purpose — opus-4 is 200k and opus-5 is 1M.
# No Sonnet or Haiku id has a measured 200k window in this gauge, so none is listed.
KNOWN_200K_MODEL_TOKENS = ("opus-4",)
# zcode/GLM (taught 2026-09-04, owner instrument): GLM-5.3-Flash variant
# `max` has a 2M window — the harness's own context indicator read 20.8%
# where this gauge's formula (input+cacheRead+cacheWrite = 423,902 tokens)
# lands 21.2% of 2M (sub-point agreement), while the 1M assumption read a
# The token matches the MODEL FAMILY on purpose: the [max]/[high] suffix is
# a reasoning-effort variant, not a window property (another host's [high] session
# reads the same model); the window is the model's. Measured on [max] against
# the owner's instrument; the effort variants share the model.
KNOWN_2M_MODEL_TOKENS = ("glm-5.3-flash",)


def _exact_model_id(model):
    """The model id as the transcript states it, lower-cased, minus a client-side selector."""
    return (model or "").strip().lower().split("[", 1)[0]


def _selector_1m_present():
    """True when a `[1m]` selector is set in the environment (ANTHROPIC_MODEL, CLAUDE_MODEL), in
    settings `model`, or in the settings `env` block. This is configuration, not evidence about the
    session that is running: it can be unrelated to the session's model, or stale because a command
    line `--model` override replaced it. So it is only ever a reason to mark a window UNVERIFIED."""
    sources = [os.environ.get("ANTHROPIC_MODEL", ""), os.environ.get("CLAUDE_MODEL", "")]
    try:
        settings = json.loads((HOME / ".claude" / "settings.json").read_text())
    except Exception:
        settings = {}
    if isinstance(settings, dict):
        sources.append(str(settings.get("model", "")))
        block = settings.get("env") if isinstance(settings.get("env"), dict) else {}
        sources += [str(block.get("ANTHROPIC_MODEL", "")), str(block.get("CLAUDE_MODEL", ""))]
    return any("[1m]" in src for src in sources)


def window_for(observed_max, model=""):
    """(window_tokens, assumed). `window_tokens` is None when capacity is UNKNOWN, and then
    `assumed` is True. An unknown window is never a percentage and never a handover.

    ⛔ Observed usage is a LOWER BOUND on capacity, not a measurement of it. A session that
      has reached 900k tokens proves the window is at least 900k; it cannot say whether the
      window is 1M, 2M or larger. So observation may REFUTE a 200k assumption (usage above
      200k rules out a 200k window for a model whose 200k was recorded) but it never
      ASSERTS a size. Earlier revisions returned 1M with assumed=False once usage passed
      250k; that is the false certainty this function now refuses.

    ⛔ SESSION-BOUND EVIDENCE ONLY. The transcript's model id is the one fact this function
      can bind to the running session, and it is used as such: exact measured ids, the native
      1M families, and the 200k refutation above. A `[1m]` selector in settings or env is NOT
      evidence. It is a configured preference, and a `--model` override on the command line can
      make even a matching selector stale. So a selector never ASSERTS a window. Where a 200k
      assumption would rest on an unbound selector, the window is UNVERIFIED instead."""
    m = (model or "").lower()
    if any(tok in m for tok in KNOWN_2M_MODEL_TOKENS):
        return 2_000_000, False
    if any(tok in m for tok in KNOWN_1M_MODEL_TOKENS):
        return 1_000_000, False
    if _exact_model_id(model) in KNOWN_1M_EXACT_MODEL_IDS:
        return 1_000_000, False
    if any(tok in m for tok in KNOWN_200K_MODEL_TOKENS) and observed_max <= 200_000:
        # ⛔ A `[1m]` selector anywhere in config or env makes this 200k assumption AMBIGUOUS:
        #   the session may really be the 1M variant, and no hook can bind the selector to this
        #   session. A selector cannot raise capacity to 1M, and it cannot be ignored either,
        #   so the window is UNVERIFIED rather than asserted as 200k.
        if _selector_1m_present():
            return None, True
        return 200_000, False
    return None, True


# ── Claude native compaction policy (measured 2026-11-12) ─────────────────
# The CLI compacts its own context. A hook can read two things: the CONFIGURED value
# (settings `autoCompactEnabled`) and the disabling variables the CLI honours. Only
# DISABLE_AUTO_COMPACT and DISABLE_COMPACT are real switches; CLAUDE_CODE_DISABLE_AUTOCOMPACT
# is not, and is deliberately not read. Managed or command-line overrides are invisible from
# a hook, so no state below claims the CLI's effective policy.
COMPACT_DISABLE_ENV_NAMES = ("DISABLE_AUTO_COMPACT", "DISABLE_COMPACT")
COMPACTION_OFF_STATES = ("env-disabled", "configured-off")
_TRUTHY = ("1", "true", "yes", "on")


def claude_compaction_policy(settings=None, environ=None):
    """(state, detail). state is one of:
      env-disabled    a disabling variable is set (process environment or settings `env`)
      configured-off  settings say autoCompactEnabled:false, with no variable overriding it
      configured-on   settings say autoCompactEnabled:true (effective policy not measured)
      unknown         autoCompactEnabled is absent or not a boolean (nothing measured)
    `settings` and `environ` are injectable so the policy can be tested without a home dir."""
    env = os.environ if environ is None else environ
    if settings is None:
        try:
            settings = json.loads((HOME / ".claude" / "settings.json").read_text())
        except Exception:
            settings = {}
    if not isinstance(settings, dict):
        settings = {}
    session_env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    for name in COMPACT_DISABLE_ENV_NAMES:
        for source in (env, session_env):
            if str(source.get(name, "")).strip().lower() in _TRUTHY:
                return "env-disabled", name
    flag = settings.get("autoCompactEnabled")
    if flag is True:
        return "configured-on", "autoCompactEnabled:true"
    if flag is False:
        return "configured-off", "autoCompactEnabled:false"
    return "unknown", "autoCompactEnabled absent"


# Claude Code reads CLAUDE_AUTOCOMPACT_PCT_OVERRIDE (process environment or settings `env`) as
# the percentage of the window at which it compacts on its own. Without it, native compaction
# fires only near the end of a large window, and the first turn after it re-reads everything
# uncached. The gauge names the configured value so the reader knows how much runway is left
# before the compaction, and therefore how soon the handover notes must be written.
AUTOCOMPACT_PCT_ENV = "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"


def autocompact_threshold(settings=None, environ=None):
    """The configured auto-compaction percentage, or None when none is set or it is not a number."""
    env = os.environ if environ is None else environ
    if settings is None:
        try:
            settings = json.loads((HOME / ".claude" / "settings.json").read_text())
        except Exception:
            settings = {}
    session_env = settings.get("env") if isinstance(settings, dict) and isinstance(
        settings.get("env"), dict) else {}
    for source in (env, session_env):
        raw = str(source.get(AUTOCOMPACT_PCT_ENV, "")).strip()
        if raw:
            try:
                value = float(raw)
            except ValueError:
                continue
            if 0 < value <= 100:
                return int(value) if value.is_integer() else value
    return None


# Claude Code compacts at its auto-compaction window minus this much (measured on 2.1.355:
# a 500k window compacts at 467k, a 183k window at 150k). The window is the settings value
# `autoCompactWindow` (per model, else top level), or CLAUDE_CODE_AUTO_COMPACT_WINDOW, which
# overrides it and which a running session takes up when the settings `env` block changes.
COMPACT_WINDOW_ENV = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
COMPACT_RESERVE = 33_000
COMPACT_NOTE_AT = 80                   # percent of the compaction point: write the notes


def compaction_window(model, settings=None, environ=None):
    """(window_tokens, where it is set) for the configured auto-compaction window, or (None, None)."""
    env = os.environ if environ is None else environ
    if settings is None:
        try:
            settings = json.loads((HOME / ".claude" / "settings.json").read_text())
        except Exception:
            settings = {}
    if not isinstance(settings, dict):
        settings = {}
    block = lambda key: settings.get(key) if isinstance(settings.get(key), dict) else {}
    exact = _exact_model_id(model)
    per_model = next((v for k, v in block("modelSettings").items() if isinstance(v, dict)
                      and (exact == k or exact.startswith(k + "-20"))), {})
    for value, source in ((block("env").get(COMPACT_WINDOW_ENV), COMPACT_WINDOW_ENV),
                          (env.get(COMPACT_WINDOW_ENV), COMPACT_WINDOW_ENV),
                          (per_model.get("autoCompactWindow"), "settings, for this model"),
                          (settings.get("autoCompactWindow"), "settings")):
        try:
            tokens = int(value)
        except (TypeError, ValueError):
            continue
        if tokens >= 100_000:
            return tokens, source
    return None, None


def compaction_point(model, model_window=None):
    """(tokens at which the session compacts, window, where it is set), or None when unconfigured."""
    window, source = compaction_window(model)
    if window is None:
        return None
    if model_window:
        window = min(window, model_window)
    return window - COMPACT_RESERVE, window, source


def _lowered_for_quota():
    """True while the fleet's queue holds this host's window down because quota is nearly out."""
    try:
        state = json.loads((HOME / ".ygg" / "run" / "window.json").read_text())
        return not state.get("restored")
    except Exception:
        return False


def compaction_message(used, at, window, source):
    """What to say near the compaction point, or None well below it."""
    if used < at * COMPACT_NOTE_AT / 100:
        return None
    where = (f"auto-compaction window {window:,}, from {source}"
             + (", lowered while the account's quota is nearly used up" if _lowered_for_quota() else ""))
    override = ("This OVERRIDES any standing relay-at-70% nudge in steering text: the session "
                "continues in place after compacting, and no successor session is needed.")
    if used < at:
        return (f"CONTEXT GAUGE — {used:,} tokens. Claude Code compacts this session at about "
                f"{at:,} ({where}).\n"
                "WRITE THE HANDOVER NOTES NOW, before the compaction does it for you: current state, "
                "open threads, decisions taken and the next step, into the memory or ledger that owns "
                f"them. A compaction keeps only a summary. Then keep working. {override}")
    return (f"⚠ CONTEXT GAUGE — {used:,} tokens, past the compaction point of about {at:,} "
            f"({where}).\n"
            "Claude Code compacts before its next request. Make sure the handover notes are written. "
            f"If this message repeats, compaction is not happening: ask the operator to run /compact. {override}")


def _threshold_clause():
    pct = autocompact_threshold()
    if pct is None:
        return "; no early threshold is set, so it fires only near the end of the window"
    return f"; {AUTOCOMPACT_PCT_ENV}={pct} asks it to compact at {pct}% of the window"


def _policy_sentence(state, detail):
    """One honest line about native compaction. It names what was measured, and nothing more."""
    if state == "env-disabled":
        return f"Native auto-compaction is OFF: {detail} is set in the environment."
    if state == "configured-off":
        return ("Native auto-compaction is configured OFF (settings autoCompactEnabled:false); "
                "this gauge does not measure the CLI's effective policy.")
    if state == "configured-on":
        # CONDITIONAL override: it applies because the setting reads true. Standing steer text
        # written before this gauge measured compaction still names a relay at 70%; while
        # compaction is configured on, that instruction is superseded by this line.
        return ("Native auto-compaction is configured on (settings autoCompactEnabled:true"
                + _threshold_clause() + "); this gauge does not measure the CLI's effective "
                "policy. This line OVERRIDES any standing relay-at-70% nudge in steering text: "
                "while compaction is on, the session continues in place after compacting, so this "
                "gauge asks for handover notes and a compaction, not a successor session.")
    return ("Native auto-compaction is not set in settings (autoCompactEnabled absent); "
            "this gauge does not measure the CLI's effective policy. A standing relay-at-70% "
            "nudge is not applied here, because nothing measured says compaction is off, and this "
            "gauge commands no relay.")


# Wording for a session whose native compaction is configured on, or not measured. Nothing here
# commands a relay (a successor session); it asks for handover notes and an in-place compaction,
# and nothing says that no compaction is armed.
NATIVE_COMPACTION_MESSAGES = {
    "NOTICE": (
        "CONTEXT GAUGE — {pct}% of the {win} window used ({used:,} tokens). {policy}\n"
        "WRITE THE HANDOVER NOTES NOW, before the compaction does it for you: current state, open "
        "threads, decisions taken and the next step, into the memory or ledger that owns them. "
        "A compaction keeps only a summary, and anything not written down is lost with it. Then "
        "keep working the unit in flight."
    ),
    "LAND": (
        "⚠ CONTEXT GAUGE — {pct}% of the {win} window used ({used:,} tokens). {policy}\n"
        "COMPACT NOW. Finish the current tool step, update the handover notes, then ask the "
        "operator to run /compact (or let the configured threshold fire). Every turn past this "
        "point makes the eventual uncached re-read more expensive. No successor session is needed: "
        "compaction continues this one in place."
    ),
    "CRITICAL": (
        "⚠ CONTEXT GAUGE — {pct}% of the {win} window used ({used:,} tokens). {policy}\n"
        "URGENT: the window is nearly full and compaction has not happened. Write the handover "
        "notes in your next step and ask the operator to run /compact; start nothing new before "
        "it. A turn that returns 'Prompt is too long' is a different state, reported on its own "
        "as an overflow, and that is the one state where you HOLD."
    ),
}

# A window the gauge has not measured has no percentage and no verdict band. Usage is shown only
# as a lower bound. The silence floor is the 55% NOTICE point of the 200k default this gauge once
# assumed; it decides WHEN to say something, never what percentage is claimed.
UNVERIFIED_NOTE_FLOOR = 110_000
UNVERIFIED_WINDOW_MESSAGE = (
    "⚠ CONTEXT GAUGE — WINDOW UNVERIFIED. Model '{model}' has no measured window in this gauge. "
    "The {used:,} tokens seen in the last request are a LOWER BOUND on the window, not a "
    "measurement of it, so no percentage is computed and this is not a handover instruction. "
    "Run /context and trust IT."
)
# Added when a `[1m]` selector is configured. It explains why no window is asserted, and it does not
# say which window the selector names, because the selector cannot be bound to this session.
UNVERIFIED_SELECTOR_SENTENCE = (
    " A `[1m]` selector is set in config or env, but it cannot be bound to this session, so it is "
    "not used as evidence of the window.")

# The API's own overflow report, as a native refusal row (never prose). Shown whatever the
# window, the band or the compaction policy. It carries no keep-working advice on purpose.
OVERFLOW_HOLD_MESSAGE = (
    "⛔ CONTEXT OVERFLOW — the last assistant turn is a native refusal that returned 'Prompt is "
    "too long'. That is the API's own report, not a gauge estimate. HOLD: do not retry the same "
    "context in a loop. Report it; the next step is an operator decision (a manual /compact or a "
    "fresh session). A later turn that completes normally clears this state."
)


def read_usage_zcode(path):
    """(used, observed_max, dead, model) from a zcode `model-io-*.jsonl` rollout.

    Row shape (measured 2026-09-04): `type == "model_io"`, top-level
    `sessionId`, `model` is a DICT (`{modelId, providerId, variant, ...}`),
    and `response.usage` is camelCase
    (`inputTokens/outputTokens/totalTokens/cacheReadTokens/cacheWriteTokens`).
    ⛔ `totalTokens` is input+output only — it EXCLUDES the cache reads that
    are most of a live context (measured: inputTokens 781 + cacheRead 190464
    = next row's inputTokens 191245). Context used is therefore the Claude
    formula's camelCase twin: input + cacheRead + cacheWrite."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > TAIL_BYTES:
                fh.seek(size - TAIL_BYTES)
                fh.readline()
            blob = fh.read().decode("utf-8", errors="ignore")
    except OSError:
        return 0, 0, False, ""

    used = 0
    observed_max = 0
    dead = False
    model = ""
    for line in blob.splitlines():
        if '"model_io"' not in line:
            continue
        try:
            row = json.loads(line)
        except Exception:
            continue
        if row.get("type") != "model_io":
            continue
        dead = dead or "Prompt is too long" in line
        u = (row.get("response") or {}).get("usage") or {}
        input_tok = u.get("inputTokens", 0)
        cache_read = u.get("cacheReadTokens", 0)
        cache_write = u.get("cacheWriteTokens", 0)
        # Convention auto-detect (instrument-vs-gauge fix, 2026-10-06):
        # INCLUSIVE rows (zcode) carry cacheRead INSIDE inputTokens —
        # 390546 = 390208 cache + 338 fresh — and input+cacheRead+cacheWrite
        # double-counted the cache (77% gauge vs 38% instrument). EXCLUSIVE
        # rows (the 2026-09-04 claude-style measurement above) need the sum.
        if cache_read and input_tok <= cache_read:
            total = input_tok + cache_read + cache_write
        else:
            total = input_tok
        if total <= 0:
            continue
        used = total
        observed_max = max(observed_max, total)
        m = row.get("model") or {}
        if isinstance(m, dict):
            # The variant rides along ([max] etc.) — window tables key on the
            # exact measured shape, not the model family (Issue: GLM 2M).
            model = (m.get("modelId") or "") + (
                f"[{m.get('variant')}]" if m.get("variant") else "")
        else:
            model = str(m) or model
    return used, observed_max, dead, model

def read_usage_autoclaw(path):
    """(used, observed_max, dead, model, window) from an AutoClaw transcript.

    Row shape (measured 2026-10-16): `entryType == "assistant"`,
    `payload.data.usage` = {contextTokens, windowTokens, input, cacheRead,
    cacheWrite, ...} — the harness has ALREADY computed the context total
    (contextTokens) and the real model window (windowTokens). Using them
    directly removes the two classic gauge failure modes: window-table
    guessing and the inclusive/exclusive cache convention trap.
    `compactAtTokens` in the row also explains drops: AutoClaw auto-compacts.
    """
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > TAIL_BYTES:
                fh.seek(size - TAIL_BYTES)
                fh.readline()
            blob = fh.read().decode("utf-8", errors="ignore")
    except OSError:
        return 0, 0, False, "", 0

    used = 0
    observed_max = 0
    dead = False
    model = ""
    window = 0
    ctx_series = []
    for line in blob.splitlines():
        if '"assistant"' not in line:
            continue
        try:
            row = json.loads(line)
        except Exception:
            continue
        if row.get("entryType") != "assistant":
            continue
        data = (row.get("payload") or {}).get("data") or {}
        u = data.get("usage") or {}
        total = u.get("contextTokens", 0)
        if total <= 0:
            continue
        dead = dead or data.get("finishReason") == "length"
        used = total
        ctx_series.append(total)
        observed_max = max(observed_max, total)
        m = data.get("model") or {}
        model = (m.get("model") if isinstance(m, dict) else str(m)) or model
        window = u.get("windowTokens", 0) or window
    projected = project_next_request(ctx_series)
    return used, observed_max, dead, model, window, projected


def project_next_request(rows):
    """Projected contextTokens of the NEXT request, from observed growth.

    Measured 2026-10-18 on a live GLM-5.3-Flash session: contextTokens is the
    PROMPT weight of that request, and the assistant's output does NOT carry
    into the next request's prompt (AutoClaw strips thinking; only persisted
    content + tool results + injections grow the prompt, ~0.2-3k/turn even
    when output is 6-12k). So next = last + median(recent growth). The old
    code reported the LAST COMPLETED request and lagged every decision by one
    turn. Compaction boundaries (big negative deltas) are excluded from the
    median so a post-compact read is not dragged backward.
    """
    deltas = []
    prev = None
    for total in rows:
        if total <= 0:
            continue
        if prev is not None and total >= prev:
            deltas.append(total - prev)
        prev = total
    if not rows:
        return 0
    last = rows[-1]
    if not deltas:
        return last
    recent = sorted(deltas[-3:])
    median = recent[len(recent) // 2]
    return last + median


# ── Claude transcript markers (requirements A and D) ─────────────────────
# The CLI writes a refused or failed turn as its OWN assistant row, not as model prose:
#   • `isApiErrorMessage: true` is the CLI's discriminator on error records (measured record:
#     ygg-babysit.py and ygg_transcript.py key on it, with `apiErrorStatus`/`error`).
#   • `message.model == "<synthetic>"` is the model id the CLI writes on refused turns (this
#     gauge's own measured note on the overflow row). It is a FALLBACK only: an explicit marker
#     (`true` or `false`) decides, and the fallback applies when the marker key is absent.
# Prose is NOT a marker. A normal successful report may quote 'Prompt is too long' verbatim, and
# that must never read as an overflow. Only a native refusal row carrying the API text counts.
NATIVE_REFUSAL_MODEL = "<synthetic>"
API_OVERFLOW_TEXT = "Prompt is too long"


def _claude_text(msg):
    """The text blocks of an assistant message, joined. Tool blocks and images are ignored."""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content
                        if isinstance(p, dict) and p.get("type") == "text")
    return ""


def _is_native_refusal(row, msg):
    """True when the CLI, rather than the model, wrote this assistant row.

    ⛔ When the marker key is PRESENT it decides, and only `true` is a refusal. An explicit
      `false`, or any invalid non-boolean, is an ordinary row, even when the model is
      `<synthetic>`: the CLI's ordinary synthetic rows carry the marker `false` and may quote the
      overflow text. The `<synthetic>` model fallback applies ONLY when the key is ABSENT, for
      transcripts that predate the marker. The text is never used to guess the source."""
    if "isApiErrorMessage" in row:
        return row["isApiErrorMessage"] is True
    return msg.get("model") == NATIVE_REFUSAL_MODEL


def _claude_tokens(usage, key):
    value = usage.get(key, 0)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def read_usage(path):
    """(used, observed_max, dead, model) from the tail of a Claude transcript.

    ⛔ `used` is the LAST assistant row carrying a non-zero native usage total, not the max.
      A `/clear` or a compaction DROPS the count, and a max would report the pre-compaction
      peak forever. A refused turn carries usage 0, which must not read as "context is empty".

    ⛔ USAGE IS ADDITIVE for Claude. `input_tokens` is the fresh (uncached) part of a request;
      `cache_read_input_tokens` and `cache_creation_input_tokens` are separate counts, and the
      request's context is their sum. The SKILL's measurement formula sums the same three keys.
      Earlier code used a convention auto-detect that dropped cache writes whenever reads were
      zero, and dropped fresh input whenever it exceeded the reads. That detect belongs to the
      zcode adapter, whose rows are inclusive, and it is not used here.

    ⛔ `dead` is decided by the LAST assistant row alone. It is True only when that row is a
      native refusal (see `_is_native_refusal`) whose text is the API's overflow string. A
      later normal turn clears it. An ordinary report that quotes the string stays False."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > TAIL_BYTES:
                fh.seek(size - TAIL_BYTES)
                fh.readline()          # discard the partial line we landed inside
            blob = fh.read().decode("utf-8", errors="ignore")
    except OSError:
        return 0, 0, False, ""

    used = 0
    observed_max = 0
    dead = False
    model = ""
    for line in blob.splitlines():
        if '"assistant"' not in line:
            continue
        try:
            row = json.loads(line)
        except Exception:
            continue
        if not isinstance(row, dict) or row.get("type") != "assistant":
            continue
        msg = row.get("message") if isinstance(row.get("message"), dict) else {}
        dead = _is_native_refusal(row, msg) and API_OVERFLOW_TEXT in _claude_text(msg)
        u = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
        total = (_claude_tokens(u, "input_tokens")
                 + _claude_tokens(u, "cache_read_input_tokens")
                 + _claude_tokens(u, "cache_creation_input_tokens"))
        if total > 0:
            used = total
            observed_max = max(observed_max, total)
            name = msg.get("model")
            if isinstance(name, str) and name and name != NATIVE_REFUSAL_MODEL:
                model = name
    return used, observed_max, dead, model


def transcript_for(session_id):
    if not session_id:
        return None

    # zcode: `~/.zcode/cli/rollout/model-io-<session>.jsonl` (owner-directed
    # 2026-09-04). Session ids are `sess_<uuid>`; the rollout file is the only
    # per-session transcript zcode keeps.
    zcode = ZCODE_ROLLOUT / f"model-io-{session_id}.jsonl"
    if zcode.exists():
        return str(zcode)
    # AutoClaw: `/<config>/accounts/<acct>/runtime/traces/<run>/transcript-<session>.jsonl`
    # A session may resume across runs, so the newest matching file wins.
    for cfg in AUTOCLAW_CONFIGS:
        hits = list(cfg.glob(f"accounts/*/runtime/traces/*/transcript-{session_id}.jsonl"))
        if hits:
            return str(max(hits, key=lambda f: f.stat().st_mtime))
    return None
    hits = list(PROJECTS.glob(f"*/{session_id}.jsonl"))
    return str(hits[0]) if hits else None


def publish(session_id, payload):
    try:
        PUBLISH.mkdir(parents=True, exist_ok=True)
        (PUBLISH / f"{session_id}.json").write_text(json.dumps(payload))
    except Exception:
        pass


def verdict(pct, notice=None, land=None, critical=None):
    """Verdict at optional per-CLI thresholds (defaults: the Claude Code set)."""
    n = NOTICE if notice is None else notice
    l = LAND if land is None else land
    c = CRITICAL if critical is None else critical
    if pct >= c:
        return "CRITICAL"
    if pct >= l:
        return "LAND"
    if pct >= n:
        return "NOTICE"
    return "OK"


def codex_usage(session_id, codex_home=None):
    """Read only an exact session's native counter; never a latest-file guess.

    Input already contains cached input. The native context window is
    mandatory: cumulative account usage and model-name window guesses are
    not substitutes. Offsets/hashes bind the reported counter to its record.
    """
    import hashlib
    import uuid
    session_id = str(uuid.UUID(session_id))
    root = Path(codex_home or os.environ.get("CODEX_HOME") or HOME / ".codex")
    candidates = set()
    for directory in (root / "sessions", root / "archived_sessions"):
        if directory.is_dir():
            candidates.update(p.resolve() for p in directory.glob(f"**/*{session_id}.jsonl"))
    if len(candidates) != 1:
        raise ValueError("missing_or_ambiguous_exact_codex_rollout")
    path = candidates.pop()
    with path.open("rb") as source:
        header = json.loads(source.readline(1048576))
        if (not isinstance(header, dict) or header.get("type") != "session_meta"
                or not isinstance(header.get("payload"), dict) or header["payload"].get("id") != session_id):
            raise ValueError("codex_rollout_identity_mismatch")
        size = path.stat().st_size
        start = max(0, size - 8388608)
        source.seek(start)
        if start:
            source.readline()  # known partial first line, never a record
        offset = source.tell()
        blob = source.read(8388608)
    used = cached = window = None
    usage_offset = window_offset = None
    usage_hash = window_hash = None
    observed_at = None
    primary = None
    for raw in blob.splitlines(keepends=True):
        at = offset
        offset += len(raw)
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except ValueError as exc:
            raise ValueError("codex_rollout_tail_corrupt_or_partial") from exc
        if not isinstance(record, dict):
            raise ValueError("codex_rollout_record_shape_invalid")
        payload = record.get("payload")
        if not isinstance(payload, dict):
            raise ValueError("codex_rollout_payload_shape_invalid")
        if record.get("type") == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info")
            if not isinstance(info, dict):
                used = window = None
                continue
            reported = info.get("model_context_window")
            if type(reported) is int and reported > 0:
                window, window_offset = reported, at
                window_hash = hashlib.sha256(raw).hexdigest()
            else:
                window = window_offset = window_hash = None
            usage = info.get("last_token_usage") or {}
            if not isinstance(usage, dict):
                used = None
                continue
            value = usage.get("input_tokens")
            used = value if type(value) is int and value >= 0 else None
            cached = usage.get("cached_input_tokens")
            usage_offset, usage_hash = at, hashlib.sha256(raw).hexdigest()
            observed_at = record.get("timestamp")
        elif record.get("type") == "token_usage_record":
            usage = payload.get("usage") or {}
            if not isinstance(usage, dict):
                primary = (None, None, at, hashlib.sha256(raw).hexdigest(), record.get("timestamp"))
                continue
            value = usage.get("input_tokens")
            primary = (value if type(value) is int and value >= 0 else None,
                       usage.get("cached_input_tokens"), at,
                       hashlib.sha256(raw).hexdigest(), record.get("timestamp"))
    if primary is not None:
        # The per-request record owns input; token_count supplies the window.
        # A later summary must not replace the native input with an aggregate.
        used, cached, usage_offset, usage_hash, observed_at = primary
    elif start:
        raise ValueError("codex_primary_usage_not_found_in_bounded_tail")
    if used is None or window is None:
        raise ValueError("codex_native_input_or_window_unavailable")
    if used > 2**64 - 1 or window > 2**64 - 1:
        raise ValueError("codex_native_counter_outside_wire_range")
    if cached is not None and (type(cached) is not int or not 0 <= cached <= used):
        raise ValueError("codex_cached_counter_inconsistent")
    return {"session": session_id, "cli": "codex", "quality": "verified",
            "measurement_kind": "native-context-input",
            "usage_record_kind": "token_usage_record" if primary is not None else "legacy-token-count",
            "used": used, "window": window, "cached_input_tokens": cached,
            "cache_included_in_input": True, "window_assumed": False,
            "source": str(path), "usage_record_offset": usage_offset,
            "usage_record_sha256": usage_hash, "window_record_offset": window_offset,
            "window_record_sha256": window_hash, "observed_at": observed_at,
            "footer_crosscheck": "unavailable-not-probed"}


def run_codex(session_id, report=False, as_json=False, used_override=None, window_override=None):
    import datetime
    strict_report = report or as_json
    try:
        if used_override is not None or window_override is not None:
            raise ValueError("codex_overrides_are_not_native_measurements")
        result = codex_usage(session_id)
        result["pct"] = round(100 * result["used"] / result["window"], 2)
        result["verdict"] = verdict(result["pct"])
        result["dead"] = None  # context occupancy is not execution liveness
    except (ValueError, OSError, TypeError, OverflowError) as exc:
        result = {"session": session_id, "cli": "codex", "quality": "unknown",
                  "used": None, "window": None, "pct": None, "verdict": "UNKNOWN",
                  "error": str(exc).splitlines()[0][:160], "window_assumed": False}
    result["sampled_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    # CLI publication must be observable and atomic. Hook failure remains
    # nonfatal, but a failed --report cannot be a silent successful reading.
    try:
        import uuid
        destination_id = str(uuid.UUID(session_id))
        PUBLISH.mkdir(parents=True, exist_ok=True)
        path = PUBLISH / f"{destination_id}.json"
        temp = PUBLISH / f".{destination_id}.{os.getpid()}.tmp"
        temp.write_text(json.dumps(result, allow_nan=False))
        os.replace(temp, path)
        if json.loads(path.read_text()) != result:
            raise ValueError("codex_gauge_publication_readback_mismatch")
    except (ValueError, OSError):
        if strict_report:
            print("gauge: UNKNOWN — Codex publication failed", file=sys.stderr)
            return 3
    if as_json:
        print(json.dumps(result))
    elif report or result["verdict"] not in ("OK", "UNKNOWN"):
        if result["quality"] == "unknown":
            print("gauge: UNKNOWN — " + result["error"], file=sys.stderr)
        else:
            print(f"CONTEXT GAUGE — {result['pct']}% ({result['used']:,}/{result['window']:,}) "
                  f"Codex native input/window; cached input already included. {result['verdict']}. "
                  "Footer cross-check not probed.")
    return 3 if strict_report and result["quality"] == "unknown" else 0


# ⚠ The wording is deliberately an INSTRUCTION, not a statistic. "context 72%" is a
#   number an agent can note and ignore; "stop taking new work" is a thing it either
#   did or did not do, and the next session can tell which from the transcript.
MESSAGES = {
    "NOTICE": (
        "CONTEXT GAUGE — {pct}% of the {win} window used ({used:,} tokens).\n"
        "You are past the halfway mark. Do NOT open a new plane of work "
        "(a new subsystem, a large corpus, a long browser session) in THIS session. "
        "Finish the unit in flight, and DECIDE where the relay boundary goes.\n"
        "\u26d4 THE BOUNDARY IS YOURS TO EXECUTE, NOT HIS TO CHOOSE. If the next plane "
        "belongs to a fresh session, the default action is the HANDOVER, DONE: write the "
        "brief into the campaign's queue, spawn the successor, verify it is armed, stand "
        "down. A row spawn is reversible and the mechanism is documented \u21d2 the bar is "
        "REVERSIBILITY, not certainty.\n"
        "\u26d4 NEVER END THIS TURN ON A QUESTION \u2014 not \"shall I continue?\", not "
        "\"spawn or keep going?\". If you can name a recommendation you can act on it. "
        "Log the ambiguity in the owner-window file instead; he reads it at the END."
    ),
    "LAND": (
        "⛔ CONTEXT GAUGE — {pct}% of the {win} window used ({used:,} tokens). LAND THIS SESSION.\n"
        "Take no new work. In this order: (1) finish + commit + push the unit in flight; "
        "(2) update the campaign door memory and the repo queue with what is open; "
        "(3) spawn the successor with `terminal new --kind claude-code` and PROVE the brief "
        "arrived by grepping its transcript for your ACK token; (4) `ygg-booter.py unsubscribe`; "
        "(5) retire this row. You have runway to do all five — that is what this threshold is for."
    ),
    "CRITICAL": (
        "⛔⛔ CONTEXT GAUGE — {pct}% of the {win} window used ({used:,} tokens). "
        "THE WALL IS CLOSE AND IT IS NOT SURVIVABLE.\n"
        "Past ~98% every turn returns 'Prompt is too long' and this session is unrecoverable — "
        "no compaction is armed. Read NOTHING large. Commit what exists, write the handover to "
        "the campaign door memory, spawn the successor, unsubscribe from the booter, retire. "
        "If you must choose, the WRITTEN HANDOVER outranks the work in flight: unfinished work "
        "is recoverable from a brief, and a brief that was never written is not."
    ),
}

# ⛔ Owner-directed 2026-08-20: sessions grossly underestimate their own context, and this
#   gauge has been the amplifier. The CLI's own instrument outranks it, always.
RITUAL = (
    "\n⭐ THE CONTEXT RITUAL (owner-directed 2026-08-20): before ANY relay decision, verify "
    "with the CLI's own instrument — in Claude Code run /context and read the true window; "
    "for other CLIs read the PTY frame. A gauge is a hint; the instrument is the fact. If "
    "they disagree, the instrument wins and the gauge gets fixed IN THE SAME SESSION."
)


# ── opencode support (added 2026-08-27, first non-Claude-Code CLI) ─────────
# Sessions live in ~/.local/share/opencode/opencode.db (SQLite): table
# session_message, rows type='assistant' with a tokens JSON block
# {input, output, reasoning, cache:{read,write}}. The context window used
# is input + cache.read of the LAST assistant row carrying a non-zero
# block (identical semantics to read_usage's "last, not max" rule; the
# UI's own "tokens used" counter reports the same number).
OPENCODE_DB = HOME / ".local" / "share" / "opencode" / "opencode.db"
OPENCODE_WINDOW = 1_000_000
# Owner-directed 2026-08-27 (opencode, 1M window): 600-700k = consider
# packing up and spawning a fresh session; 900k = seal work and strongly
# consider a new session.
OPENCODE_NOTICE, OPENCODE_LAND, OPENCODE_CRITICAL = 60, 70, 90


def read_usage_opencode(session_id: str):
    """(used, model, dead) from opencode's session_message table."""
    import sqlite3

    con = sqlite3.connect(str(OPENCODE_DB), timeout=5)
    rows = con.execute(
        "SELECT data FROM session_message WHERE session_id = ? AND type = 'assistant' "
        "ORDER BY seq DESC LIMIT 40",
        (session_id,),
    ).fetchall()
    con.close()
    used = 0
    model = ""
    breakdown = {}
    for (data,) in rows:
        try:
            d = json.loads(data)
        except Exception:
            continue
        tok = d.get("tokens") or {}
        cache_read = (tok.get("cache") or {}).get("read") or 0
        total = (tok.get("input") or 0) + cache_read
        if total > 0:
            used = total
            model = d.get("modelID") or model
            breakdown = tok
            break  # newest non-empty block = current context
    return used, model, False, breakdown


def publish_opencode(session_id: str, payload: dict):
    PUBLISH.mkdir(parents=True, exist_ok=True)
    (PUBLISH / f"{session_id}.json").write_text(json.dumps(payload))


def run_opencode(session_id: str, report: bool, used_override=None, window_override=None):
    used, model, dead, breakdown = read_usage_opencode(session_id)
    if used_override:
        used, model, dead = used_override, "manual", False
    win = window_override or OPENCODE_WINDOW
    if used <= 0:
        if report:
            print(f"CONTEXT GAUGE — no token data found for opencode session {session_id}. "
                  "A missing or stale gauge is NO INFORMATION, never 'healthy'. "
                  "Feed the instrument value: --used N (opencode's own tokens-used counter).")
        return 0
    pct = round(100.0 * used / win)
    v = verdict(pct, OPENCODE_NOTICE, OPENCODE_LAND, OPENCODE_CRITICAL)
    publish_opencode(session_id, {
        "session": session_id, "cli": "opencode", "pct": pct, "used": used,
        "window": win, "model": model, "verdict": v, "dead": dead,
        "cwd": os.getcwd(), "breakdown": breakdown,
        "thresholds": {"notice": OPENCODE_NOTICE, "land": OPENCODE_LAND,
                       "critical": OPENCODE_CRITICAL},
    })
    win_label = f"{win // 1000}k"
    thresholds = (f"NOTICE {OPENCODE_NOTICE}% / LAND {OPENCODE_LAND}% / CRITICAL "
                  f"{OPENCODE_CRITICAL}%")
    if v != "OK":
        msg = MESSAGES[v].format(pct=pct, win=win_label, used=used)
        msg += (f"\n(opencode row: thresholds {thresholds} of the {win_label} window, "
                f"owner-directed 2026-08-27; relay = seal state + spawn a fresh "
                f"opencode session with the written handover.)")
        print(msg + RITUAL)
    elif report:
        print(f"CONTEXT GAUGE — {pct}% of the {win_label} window used ({used:,} tokens) "
              f"— opencode session {session_id}, model {model or '?'}. {v}; thresholds "
              f"{thresholds}.")
    return 0


# ── antigravity / gemini support ──────────────────────────────────────────
# Storage lives under ~/.gemini/antigravity-cli/ (or legacy ~/.gemini/).
# Transcripts: ~/.gemini/antigravity-cli/brain/<session_id>/.system_generated/logs/transcript_full.jsonl
# Presence: ~/.gemini/antigravity-cli/presence/<session_id>.lock
# Settings: ~/.gemini/antigravity-cli/settings.json
AGY_HOME = HOME / ".gemini" / "antigravity-cli"
AGY_BRAIN = AGY_HOME / "brain"
AGY_PRESENCE = AGY_HOME / "presence"
AGY_SETTINGS = AGY_HOME / "settings.json"
AGY_WINDOW = 1_000_000
AGY_NOTICE, AGY_LAND, AGY_CRITICAL = 60, 70, 90


def read_model_antigravity() -> str:
    try:
        if AGY_SETTINGS.exists():
            s = json.loads(AGY_SETTINGS.read_text())
            return str(s.get("model", ""))
    except Exception:
        pass
    return ""


def find_active_antigravity_session() -> str:
    try:
        if AGY_PRESENCE.exists():
            locks = list(AGY_PRESENCE.glob("*.lock"))
            if locks:
                locks.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                return locks[0].stem
    except Exception:
        pass
    return ""


# Baseline system context in Antigravity (system prompt + 18 tool JSON schemas + active skills/subagents):
# Measured ~26.5k tokens (System prompt ~10.4k, System tools ~14.0k, Skills/Subagents ~2.1k)
AGY_BASE_SYSTEM_TOKENS = 26_500


def read_usage_antigravity(session_id: str):
    """(used, model, dead, breakdown) for antigravity session."""
    model = read_model_antigravity()
    dead = False
    breakdown = {}
    used = 0
    sid = session_id if (session_id and session_id != "unknown") else find_active_antigravity_session()

    if sid:
        t_path = AGY_BRAIN / sid / ".system_generated" / "logs" / "transcript_full.jsonl"
        if not t_path.exists():
            t_path = AGY_BRAIN / sid / ".system_generated" / "logs" / "transcript.jsonl"
        if t_path.exists():
            try:
                user_chars = 0
                agent_chars = 0
                tool_chars = 0
                with open(t_path, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        try:
                            d = json.loads(line)
                            t = d.get("type")
                            if t == "USER_INPUT":
                                user_chars += len(d.get("content") or "")
                            elif t == "PLANNER_RESPONSE":
                                th = d.get("thinking") or ""
                                c = d.get("content") or ""
                                tc = json.dumps(d.get("tool_calls") or [])
                                agent_chars += len(th) + len(c)
                                tool_chars += len(tc)
                            elif t == "GENERIC":
                                c = d.get("content") or ""
                                tool_chars += len(c)
                        except Exception:
                            continue
                # Token density ratios: ~3.5 chars/tok for user text, ~3.1 chars/tok for agent/code/tool output
                user_tok = int(user_chars / 3.5) if user_chars else 0
                agent_tok = int(agent_chars / 3.1) if agent_chars else 0
                tool_tok = int(tool_chars / 3.1) if tool_chars else 0
                used = AGY_BASE_SYSTEM_TOKENS + user_tok + agent_tok + tool_tok
                breakdown = {
                    "base_system_tokens": AGY_BASE_SYSTEM_TOKENS,
                    "user_tokens": user_tok,
                    "agent_tokens": agent_tok,
                    "tool_tokens": tool_tok,
                    "total_tokens": used,
                }
            except Exception:
                pass
    return used, model, dead, breakdown


def publish_antigravity(session_id: str, payload: dict):
    PUBLISH.mkdir(parents=True, exist_ok=True)
    (PUBLISH / f"{session_id}.json").write_text(json.dumps(payload))


def run_antigravity(session_id: str, report: bool, used_override=None, window_override=None):
    used, model, dead, breakdown = read_usage_antigravity(session_id)
    if used_override:
        used, model, dead = used_override, model or "manual", False
    win = window_override or AGY_WINDOW
    if used <= 0:
        if report:
            print(f"CONTEXT GAUGE — no token data found for antigravity session {session_id}. "
                  "A missing or stale gauge is NO INFORMATION, never 'healthy'. "
                  "Feed the instrument value: --used N (from agy --output-format json or frame footer).")
        return 0
    pct = round(100.0 * used / win)
    v = verdict(pct, AGY_NOTICE, AGY_LAND, AGY_CRITICAL)
    publish_antigravity(session_id, {
        "session": session_id, "cli": "antigravity", "pct": pct, "used": used,
        "window": win, "model": model, "verdict": v, "dead": dead,
        "cwd": os.getcwd(), "breakdown": breakdown,
        "thresholds": {"notice": AGY_NOTICE, "land": AGY_LAND,
                       "critical": AGY_CRITICAL},
    })
    win_label = f"{win // 1000}k"
    thresholds = (f"NOTICE {AGY_NOTICE}% / LAND {AGY_LAND}% / CRITICAL "
                  f"{AGY_CRITICAL}%")
    if v != "OK":
        msg = MESSAGES[v].format(pct=pct, win=win_label, used=used)
        msg += (f"\n(antigravity row: thresholds {thresholds} of the {win_label} window; "
                f"relay = seal state + spawn a fresh antigravity session with the written handover.)")
        print(msg + RITUAL)
    elif report:
        print(f"CONTEXT GAUGE — {pct}% of the {win_label} window used ({used:,} tokens) "
              f"— antigravity session {session_id}, model {model or '?'}. {v}; thresholds "
              f"{thresholds}.")
    return 0


def main():
    argv = sys.argv[1:]
    report = "--report" in argv
    if _THRESHOLD_ERROR:
        if "--json" in argv:
            print(json.dumps({"quality":"unknown","verdict":"UNKNOWN",
                              "error":"invalid_threshold_configuration"}))
        elif report:
            print("gauge: UNKNOWN — invalid threshold configuration",file=sys.stderr)
        return 3 if report or "--json" in argv else 0
    cli = "claude"
    if "--cli" in argv:
        try:
            cli = argv[argv.index("--cli") + 1]
        except IndexError:
            pass
    used_override = None
    if "--used" in argv:
        try:
            used_override = int(argv[argv.index("--used") + 1])
        except (IndexError, ValueError):
            pass
    window_override = None
    if "--window" in argv:
        try:
            window_override = int(argv[argv.index("--window") + 1])
        except (IndexError, ValueError):
            pass
    if cli == "codex":
        # This new adapter has an explicit contract, including refusal of
        # guessed overrides and unknown flags. Legacy hook modes are unchanged.
        i = 0
        while i < len(argv):
            flag = argv[i]
            if flag in ("--report", "--json"):
                i += 1
            elif flag in ("--cli", "--session") and i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                i += 2
            else:
                print("gauge: invalid Codex report arguments", file=sys.stderr)
                return 2
        session_id = None
        if "--session" in argv:
            try:
                session_id = argv[argv.index("--session") + 1]
            except IndexError:
                pass
        session_id = session_id or os.environ.get("CODEX_THREAD_ID") or "unknown"
        return run_codex(session_id, report, "--json" in argv, used_override, window_override)
    if cli == "autoclaw":
        session_id = None
        if "--session" in argv:
            try:
                session_id = argv[argv.index("--session") + 1]
            except IndexError:
                pass
        session_id = session_id or os.environ.get("AUTOCLAW_SESSION_ID") or "unknown"
        return run_autoclaw(session_id, report, used_override, window_override)
    if cli == "opencode":
        session_id = None
        if "--session" in argv:
            try:
                session_id = argv[argv.index("--session") + 1]
            except IndexError:
                pass
        session_id = session_id or os.environ.get("OPENCODE_SESSION_ID") or "unknown"
        win_o = window_override or OPENCODE_WINDOW
        return run_opencode(session_id, report, used_override, win_o)
    if cli in ("antigravity", "gemini"):
        session_id = None
        if "--session" in argv:
            try:
                session_id = argv[argv.index("--session") + 1]
            except IndexError:
                pass
        session_id = (session_id or os.environ.get("ANTIGRAVITY_SESSION_ID") or
                      os.environ.get("GEMINI_SESSION_ID") or find_active_antigravity_session() or "unknown")
        win_o = window_override or AGY_WINDOW
        return run_antigravity(session_id, report, used_override, win_o)
    if used_override:
        session_id = None
        if "--session" in argv:
            try:
                session_id = argv[argv.index("--session") + 1]
            except IndexError:
                pass
        session_id = session_id or "unknown"
        win_o = window_override or 1_000_000
        return run_opencode(session_id, report, used_override, win_o)
    session_id = None
    if "--session" in argv:
        try:
            session_id = argv[argv.index("--session") + 1]
        except IndexError:
            pass

    path = None
    if not sys.stdin.isatty() and not session_id:
        try:
            payload = json.loads(sys.stdin.read() or "{}")
            session_id = payload.get("session_id")
            path = payload.get("transcript_path")
        except Exception:
            pass
    session_id = session_id or os.environ.get("CLAUDE_CODE_SESSION_ID")
    if not path or not os.path.exists(path):
        path = transcript_for(session_id)
    if not path:
        return 0

    # Dispatch by transcript shape: zcode rollouts carry `model_io` rows with
    # camelCase usage; Claude transcripts carry `assistant` rows. Filename
    # prefix is the cheap tell (both are JSONL).
    zcode = Path(path).name.startswith("model-io-")
    if zcode:
        used, observed_max, dead, model = read_usage_zcode(path)
    else:
        used, observed_max, dead, model = read_usage(path)
    win, assumed = window_for(observed_max, model)
    if used <= 0 and not dead:
        return 0
    # Native compaction is a Claude Code fact. Zcode rollouts keep their legacy handover text.
    compaction = None if zcode else claude_compaction_policy()
    measured = (not assumed) and win is not None and used > 0
    # Raw pressure: the band the usage reaches, kept even when it is not acted on.
    pct_exact = round(100.0 * used / win, 1) if measured else None
    pct = round(100.0 * used / win) if measured else None
    band = verdict(pct) if measured else None
    win_label = None
    if win is not None:
        win_label = (f"{win // 1_000_000}M"
                     if win >= 1_000_000 and win % 1_000_000 == 0
                     else f"{win // 1000}k")
    # A handover command needs a MEASURED window and a compaction policy that is off (or zcode).
    handover_policy = compaction is None or compaction[0] in COMPACTION_OFF_STATES
    point = None if handover_policy else compaction_point(model, win if measured else None)
    near = compaction_message(used, *point) if point else None

    if dead:
        # ⛔ A native overflow is a FAULT. It outranks the band, the window and the policy, and
        #   it is shown with no keep-working advice, so it cannot be read as a healthy reading.
        verdict_out, action, relay, fault = "FAULT", "hold", False, "native-overflow"
        notes = [OVERFLOW_HOLD_MESSAGE]
    elif point:
        # A compaction window is configured, so the compaction point is the boundary that
        #   matters. Advisory only; an unmeasured model still has no percentage and no band.
        verdict_out = "UNKNOWN" if not measured else "NOTICE" if near else "OK"
        action = "unverified" if not measured else "advisory" if near else "none"
        relay, fault = False, None
        notes = [near] if near else []
    elif not measured:
        # ⛔ Unknown capacity: no percentage, no band, no handover. Speak only past the floor.
        verdict_out, action, relay, fault = "UNKNOWN", "unverified", False, None
        notes = []
        if used >= UNVERIFIED_NOTE_FLOOR:
            notes.append(UNVERIFIED_WINDOW_MESSAGE.format(
                used=used, model=model or "unknown")
                + (UNVERIFIED_SELECTOR_SENTENCE if _selector_1m_present() else ""))
    elif handover_policy:
        # The legacy handover text is kept where compaction is OFF by setting or by variable.
        verdict_out = band
        action = ("relay" if band in ("LAND", "CRITICAL")
                  else "advisory" if band == "NOTICE" else "none")
        relay, fault = action == "relay", None
        notes = []
        if band != "OK":
            if compaction is None:
                notes.append(MESSAGES[band].format(pct=pct, win=win_label, used=used))
            else:
                notes.append(_policy_sentence(*compaction) + "\n"
                             + MESSAGES[band].format(pct=pct, win=win_label, used=used))
    else:
        # ⛔ Compaction configured ON, or not measured. The action verdict is advisory and can
        #   never say LAND or CRITICAL: a consumer that reads the verdict as a relay would relay
        #   a session whose text says not to. The raw band is published beside it.
        verdict_out = "NOTICE" if band != "OK" else "OK"
        action = "advisory" if band != "OK" else "none"
        relay, fault = False, None
        notes = []
        if band != "OK":
            notes.append(NATIVE_COMPACTION_MESSAGES[band].format(
                pct=pct, win=win_label, used=used, policy=_policy_sentence(*compaction)))

    publish(session_id or "unknown", {
        "session": session_id, "pct": pct, "pct_exact": pct_exact, "used": used,
        "window": win, "window_assumed": assumed, "model": model,
        "observed_max": observed_max,
        "pressure_band": band, "verdict": verdict_out, "dead": dead, "fault": fault,
        "action": action, "relay_recommended": relay,
        "compact_recommended": (not dead and (used >= point[0] if point else
                                measured and not handover_policy and band in ("LAND", "CRITICAL"))),
        "compact_at": point[0] if point else None,
        "compact_window": point[1] if point else None,
        "autocompact_pct": autocompact_threshold(),
        "compaction": compaction[0] if compaction else None,
        "cwd": os.getcwd(),
    })

    if notes:
        print("\n".join(notes) + RITUAL)
    elif report:
        if point:
            print(f"CONTEXT GAUGE — {used:,} tokens, model {model or '?'}. Claude Code compacts this "
                  f"session at about {point[0]:,} (auto-compaction window {point[1]:,}, from {point[2]}). "
                  "OK.")
        elif measured:
            tail = (f"OK; relay at {LAND}%." if handover_policy
                    else f"OK; handover notes at {NOTICE}%, compaction at {LAND}%.")
            print(f"CONTEXT GAUGE — {pct}% of the {win_label} window used "
                  f"({used:,} tokens) — model {model or '?'}, window known. {tail}")
        else:
            print(f"CONTEXT GAUGE — {used:,} tokens seen, model {model or '?'}, window UNVERIFIED. "
                  "No percentage and no handover from this gauge. Run /context.")
    return 0


# ── AutoClaw support (2026-10-16) ─────────────────────────────────────────
def run_autoclaw(session_id: str, report: bool, used_override=None, window_override=None):
    """AutoClaw gauge: read the run's transcript, publish, report.

    The window comes from the harness itself (usage.windowTokens) — never
    assumed; fallback to window_override or 1M with assumed=True only when a
    transcript has no window yet (fresh session, zero assistant rows)."""
    path = transcript_for(session_id)
    if not path:
        if report:
            print(f"CONTEXT GAUGE — no AutoClaw transcript found for session {session_id}. "
                  "A missing gauge is NO INFORMATION, never 'healthy'. "
                  "Pass --session <the transcript uuid> (traces/*/transcript-<id>.jsonl).")
        return 0
    used, observed_max, dead, model, window, projected = read_usage_autoclaw(path)
    if used_override:
        used, dead = used_override, False
        projected = used
    assumed = False
    if window_override:
        window, assumed = window_override, True
    if not window:
        window, assumed = 1_000_000, True
    if used <= 0:
        if report:
            print(f"CONTEXT GAUGE — no token data yet for AutoClaw session {session_id} "
                  f"({path}). NO INFORMATION, never 'healthy'.")
        return 0
    # ⛔ Gauge the NEXT request, not the last completed one (2026-10-18): the
    # transcript's last contextTokens is the PROMPT weight of the request that
    # already finished; the owner's next decision (relay? compact? stop?) weighs
    # what the next request will carry. Projection is self-calibrating from
    # observed growth — never output tokens, which AutoClaw strips from the
    # next prompt (measured: ~0.2-3k/turn growth on 6-12k outputs).
    effective = max(used, projected or 0)
    pct = round(100.0 * effective / window)
    v = verdict(pct)
    win_label = (f"{window // 1_000_000}M"
                 if window >= 1_000_000 and window % 1_000_000 == 0
                 else f"{window // 1000}k")
    publish(session_id, {
        "session": session_id, "cli": "autoclaw", "pct": pct, "used": used,
        "projected_next": projected,
        "window": window, "window_assumed": assumed, "model": model,
        "verdict": v, "dead": dead, "cwd": os.getcwd(),
    })
    if v != "OK":
        msg = MESSAGES[v].format(pct=pct, win=win_label, used=used)
        if assumed:
            msg = ("⚠ WINDOW ASSUMED — the transcript carried no windowTokens; "
                   "verify with the harness's own indicator.\n") + msg
        print(msg + RITUAL)
    elif report:
        proj_note = (f", {projected:,} projected next"
                     if projected and projected != used else "")
        print(f"CONTEXT GAUGE — {pct}% of the {win_label} window used "
              f"({used:,} tokens last request{proj_note}) — AutoClaw session {session_id}, "
              f"model {model or '?'}, window {'ASSUMED' if assumed else 'harness-reported'}. "
              f"{v}; relay at {LAND}%.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        if "--report" in sys.argv or "--json" in sys.argv:
            print("gauge: UNKNOWN — report failed (" + type(exc).__name__ + ")", file=sys.stderr)
            sys.exit(3)
        # A hook must not break its session or inject a traceback into context.
        sys.exit(0)
