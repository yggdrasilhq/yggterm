# Codex Native Activation Producer and Managed Route Spec

The Codex adapter of managed dispatch. It is a delta on the Claude route
(`spec-claude-activation-producer.md`, `spec-composer-managed-callsite.md`): the
lease authority, admission, staging, the dispatcher and its journal, terminal
evidence, release and crash recovery are the same code. Only four parts are
Codex-specific, and this page describes only those.

## 1. Activation evidence (`native_codex_producer.py`)

Contract `"codex_native"` for harness `"codex"`, provider `"openai"`, source
`"codex_native_status"`, group `"codex-default"`, plan `"subscription"`, trust class
`"native_readonly"` (the contract already in `native_auth_observation`). The
producer observes the sign-in held in ONE controller-pinned `CODEX_HOME` through
the CLI's own `codex app-server` (stdio JSON-RPC), in one process and one bracket:

1. `initialize`, `initialized`;
2. `account/read` with `refreshToken: false` (never a token refresh);
3. `account/rateLimits/read`;
4. `account/read` again.

The injected runner writes one request at a time and waits for its reply (the
production runner is `composer_managed_assembly._app_server_runner`: one deadline
for the whole exchange, bounded output, process group always killed).

- **Identity.** Both `account/read` replies must name a ChatGPT sign-in
  (`type == "chatgpt"`, non-empty `email` and `planType`) and be identical. A
  missing sign-in, an API-key sign-in, a change between the two reads, or an
  unreadable reply (non-JSON line, duplicate key, two replies to one id) holds.
  `account_fingerprint` is SHA-256 over canonical `{"domain": "codex-account-v1",
  "email": ...}`; the raw email is never stored or emitted. The enrolled
  `account_fingerprints` hold this digest.
- **Quota.** Both windows (`primary`, `secondary`) are required, each with an
  integer `usedPercent` in 0..100 and an integer epoch `resetsAt`. The backend's
  own verdicts are passed as a pair: when `ordinaryUsageAllowed` is a boolean, the
  payload carries `allowed` and `limit_reached` (`rateLimitReachedType` set); when
  it is absent the percentages decide. A missing or malformed window yields
  `ok: false, auth: unknown`: no quota is never read as available quota.
- **Credential stability.** Before the server starts and after it exits the
  producer compares the pinned home's identity (type, device, inode) and the full
  `lstat` of `auth.json` (never its contents). A change holds
  `credential_changed_during_bracket`. Unlike the Claude producer, the home's own
  timestamps are not compared: the CLI writes its state and logs beside the
  credential on every run, so they move in every healthy bracket.
- **Executable.** The declared CLI is bound by `(path, dev, inode)` before and
  after the bracket and sealed in the acquisition record, exactly as for Claude.
- **Credential context.** `credential_context()` is `CODEX_HOME` plus every
  `CODEX_*`/`OPENAI_*` key the producer passes. The runner's launch-environment
  check now covers `CLAUDE_*`, `ANTHROPIC_*`, `CODEX_*` and `OPENAI_*`, so a launch
  carries exactly the observed context and never another harness's.

## 2. Launch (`CodexPreparation`)

    codex exec --model M -c model_reasoning_effort="E" --sandbox read-only
               --skip-git-repo-check --ignore-user-config --color never
               --cd <review dir> -

The brief is on stdin (the broker's 0400 artifact); stdout is the final message,
which carries the verdict lines, the same contract as `claude -p`. The user's
`config.toml` is ignored, so the argv alone decides model and effort; the sign-in
still comes from the pinned `CODEX_HOME`. `--ephemeral` is never passed: the
rollout is the attestation.

## 3. Session and attestation (`brain_route.codex_attestation_for_exec`)

`codex exec` takes no session id, so the controller cannot choose one. Every
dispatch already has a fresh private `review-<random>` working directory, and the
rollout records it: the reader walks `<CODEX_HOME>/sessions`, opens only
`rollout-*.jsonl` files modified at or after the dispatch was bound, and requires
EXACTLY ONE whose first record is `session_meta` with `cwd` equal to that
directory. The session id is read from that record. The rollout must then pass
the existing checks (every `session_meta` names the same id and cwd) and hold
exactly one `turn_context` turn, whose `model` and `effort` are the attestation.
Zero or two candidates hold `native_attestation_missing`; two turns hold
`native_attestation_conflict`.

The direct (unmanaged) path still refuses Codex: `codex_turn_context` is admitted
only through `resolve_brain_route(..., proven_sources=...)`, which a managed run
passes as exactly the native source its enrolled preparation reads back.

## 4. Recovery

The batch binding the runner writes before launch now also records `workspace`
(the review directory) and `bound_at_ns`. A Codex attempt (`provider == "openai"`)
is recovered with a readback that re-locates the rollout from those two fields
under the ENROLLED `<codex_home>/sessions` (pinned on `ManagedReceiptAuthority` as
`codex_sessions_dir`, inside the evidence root). An unavailable read re-raises
(retried as pending recovery); an absent or invalid rollout is a decoder failure
and settles `unresolved`. As for Claude, an attempt whose exit was never observed
is preserved for reconciliation and never relaunched.

## Enrollment

`producer_code: "codex_native"`, `route_harness: "codex"`, and a
`dispatch_assembly` with `codex_executable` and `codex_home` in place of the Claude
pair (`codex_home` is a private directory INSIDE `dispatch_root`, distinct from
`state_root`; trusted-directory failures hold `assembly_codex_home_*`). The lease
authority must accept `codex_native` (`auth_run_lease.SUPPORTED_PRODUCER_CODES`).
The operator signs the CLI in to that home (`CODEX_HOME=<codex_home> codex login`);
tokens are never copied from another home.

## What this does not prove

- `account/read` names the sign-in's email, not a workspace: two ChatGPT
  workspaces under one email share a fingerprint.
- Account and host are controller-bound, not child-attested: the rollout attests
  model and effort only (as the Claude transcript does).
- The rollout format and the `cwd` it records are the CLI's, read as observed on
  one CLI version; a CLI that canonicalises the working directory differently
  makes the lookup find nothing and the dispatch holds (fail closed).
