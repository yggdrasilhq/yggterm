# Claude Native Activation Producer Spec

## Evidence & Bracket

The Claude activation producer (`tools/swarmharness/native_claude_producer.py`,
contract `"claude_native"` for harness `"claude"`, provider `"anthropic"`,
source `"claude_native_usage"`, group `"claude-default"`, plan `"subscription"`,
trust class `"native_readonly"`) acquires quota/auth state via an injected
`runner(argv, env) -> (rc, stdout_bytes)` with `CLAUDE_CONFIG_DIR` pinned by
the controller:

1. `claude auth status` (pre-bracket): requires `rc == 0`, valid JSON with no
   duplicate keys, `loggedIn is True`, `apiProvider == "firstParty"`,
   `authMethod == "claude.ai"`, `configDirectory == CLAUDE_CONFIG_DIR`,
   non-empty `orgId`, `email`, `planTier`, and `loginExpiresAt > now` (checked
   against a fresh clock sample taken after the status call).
2. `claude -p "/usage" --output-format json`: requires `rc == 0`, valid JSON
   with no duplicate keys, `type == "result"`, `is_error is False`,
   `num_turns == 0`, and zero cost (`total_cost_usd == 0`).
3. Clock sample `acquired_at` taken immediately after the usage call.
4. `claude auth status` (post-bracket): checked against a fresh clock sample
   taken after the post-status call; must pass the same checks with identical
   `(orgId, email, planTier, configDirectory, loginExpiresAt)` and
   `loginExpiresAt > post_now`.
5. Credential stability across the bracket: before the first `auth status` call
   and after the last `auth status` call, the producer takes an `lstat`-metadata
   snapshot of the pinned `CLAUDE_CONFIG_DIR` itself (`st_dev`, `st_ino` and
   type) as well as regular files directly inside it whose names are in
   `CLAUDE_CREDENTIAL_FILENAMES` (`{".credentials.json", "credentials.json"}`;
   type, device, inode, size, `st_mtime_ns`, `st_ctime_ns`), without ever reading
   credential contents. A non-directory or symlinked `CLAUDE_CONFIG_DIR` (or
   credential symlink) holds, and any metadata difference, added file or removed
   file holds `credential_changed_during_bracket`. The directory's own
   timestamps are not compared: the CLI rewrites its state file in that
   directory on every run, so they move on every real bracket. A credential
   file added and removed inside one bracket is therefore not detected; that
   requires the controller's own UID (C12, out of scope).
6. Runner failures (`BaseException` included) across all three calls are
   sanitized before propagation: `SystemExit` codes are bounded to `0..255`
   (others map to `1`), `KeyboardInterrupt` is raised fresh, and any other
   failure raises `ClaudeProducerHold` with a fixed stage code.
7. Emitted evidence `valid_until` is capped at `min(existing bound, loginExpiresAt)`.

## Identity, Parsing & Acquisition Log

- Raw `email` and `orgId` are never stored or emitted; `account_fingerprint` is
  a domain-separated SHA-256 digest over canonical `(orgId, email)` and is
  bound to `account_id` via the provenance verifier and `TrustedAcquisitionLog`.
  Instance binding in `native_auth_observation` enforces exact object identity
  (`is`) for `(producer, acquisition_log, provenance_verifier)`.
- Strictly parses `"Current session: <pct>% used · resets <Mon D, H[:MM]am|pm> (<Zone>)"`
  (`five_hour`) and `"Current week (all models): <pct>% used · resets ..."`
  (`weekly`), rejecting missing, duplicate, whitespace-prefixed, or unknown
  quota lines while allowing the measured informational footer lines. Later CLI
  releases print a progress note before the reset (`· 2h 5m of 5h`, `· day 2 of 7`)
  and drop the minutes of an on-the-hour reset (`9am`); both are accepted. The note
  is bounded, cannot contain another separator or a percent sign, and never feeds
  a number. A window that has not been opened prints only `<line>: 0% used`, with
  no reset; it is accepted at exactly 0% with the reset bound one window length
  (5 h, 7 d) after the acquisition, the latest it could reset once first used.
- The CLI reads the windows from Anthropic's usage endpoint at call time. A
  rate-limited fetch (HTTP 429, for example while another poller on the host is
  reading the same account) prints the header line only; the parser then finds no
  window and the producer holds. The next tick retries.
  Local reset times are round-tripped through `zoneinfo` across both folds
  (`fold=0, 1`), rejecting nonexistent DST gap times and selecting the earliest
  valid future occurrence within 8 days after `acquired_at`.
- Normalizes percent to remaining capacity via `auth_pool_codex.percent_window_observation`.
- Appends `{acquisition_id, nonce, acquired_at, payload_sha256}` (with sealed
  `observed_at`, `binding_id`, `account_fingerprint`) to `TrustedAcquisitionLog`
  before returning; the wrapper never appends.

## What This Does NOT Prove

- The `/usage` text is a CLI display surface, not a signed or machine-schema
  API response; its percentages and reset strings are trusted only insofar as
  the local Claude CLI binary emits them. The `/usage` display supplies neither
  account identity nor upstream sample time.
- Identity binding is temporal within one controller-pinned `CLAUDE_CONFIG_DIR`
  on one host: the bracket shows the same `(orgId, email, planTier,
  configDirectory, loginExpiresAt)` was active before and after `/usage`, not
  that `/usage` itself carried an account identifier.
- Does not prove remote Anthropic server-side quota enforcement or cross-host
  credential uniqueness outside the pinned config directory.

## Instance Identity (single registry)

The producer holds no registry of its own. `NativeClaudeProducer` mints its
instance id at construction through `native_auth_observation.register_instance`,
exactly like `TrustedProducer` and `TrustedAcquisitionLog`; the provenance
verifier registers through `register_provenance_verifier`. One registry serves
every harness:

- Bindings are made under one lock (`bind_instance`: first binder wins, a
  contested id is refused, bindings are never replaced) and held by strong
  reference, so an id survives garbage collection of every other reference.
  "Absent" is a private sentinel, never `None`: `None` cannot be bound or
  registered, an id bound to a stray `None` cannot be rebound, and an unknown id
  never identifies `None`.
- Activation evidence qualifies only when producer, log and verifier are each
  the exact object their own instance id names (`is` identity). A claimed id, a
  matching `log_id`, a `verifier_id` label, an unregistered object or a plain
  callable never qualifies; the observation holds.
- Evidence carries the digest of the three instance ids
  (`producer_instance_digest`). `QualifiedProducerRegistration("claude_native",
  producer, verifier)` computes the same digest, and the runner and admission
  refuse evidence whose digest differs from the configured instance.
- The registered objects are re-checked when the observation is sealed.

## Operating the dedicated config directory (measured on a live host)

- **Seed it with an access-only credential copy, and keep feeding it.** A config
  directory that holds a copy of a refresh grant is a second writer of that token
  family (refresh tokens rotate), so the managed directory should hold a copy whose
  refresh token is unusable. The CLI refreshes well before the access token expires;
  with an unusable refresh token that attempt fails and the CLI rewrites its own
  credential file as logged out. Nothing is lost (the producer holds on the next
  bracket), but the directory stays logged out until a fresher access copy is
  written into it, so the operator runs a feed before each tick.
- **The first CLI run normalises the credential file** (it adds a field and replaces
  the file). Run one `auth status` after seeding, before the first bracket, or the
  first bracket holds `credential_changed_during_bracket`.
- **The usage windows come from a rate-limited endpoint the CLI caches.** `/usage`
  prints the windows from the CLI's own cache while it is fresh and fetches when it
  is stale; another poller reading the same account can keep the fetch at HTTP 429.
  A dispatch takes three brackets in quick succession, so it proceeds only when the
  first bracket of the tick fetches successfully or finds a fresh cache.

## Known Limitations

- **Unchanged-identity switch-and-restore during `/usage`:** Credential
  `lstat` metadata is verified across the bracket for `CLAUDE_CREDENTIAL_FILENAMES`
  without reading contents; an attacker who restores identical `lstat` metadata
  (`st_dev`, `st_ino`, `st_size`, `st_mtime_ns`, `st_ctime_ns`, file type) is
  out of scope (same-UID, C12).
- **Observer fixed-`now` vs advancing clock (`native_auth_observation.py`, `observe_native_auth`):**
  The observer compares post-usage `acquired_at` against a fixed `now` supplied
  before acquisition; an advancing-clock check can turn a healthy reading into
  a hold (deferred N1).
- **Unhashable `str` subclass in `auth_pool_codex` (`auth_pool_codex.py:39`):**
  Hash lookup raises `TypeError` for an unhashable `str` subclass that prior
  equality checks accepted (deferred N3).
- **Route-gate test realism (`test_composer_managed_runner.py`, `ClaudeRouteQualificationTests`):** The
  route test registers an instance-bound registration and stops at `prepare`; the
  full production run (planning and activation brackets, dispatch, transcript
  attestation, release) is exercised by `test_composer_managed_assembly` against an
  invented CLI.
  Substitution of the claude producer, log or verifier is rejected through the
  runner and admission (`RunnerInstanceBindingAllHarnessTests`), (the end-to-end gap is closed by the assembly test above).

- **Executables are replaced atomically (R10).** The producer and the grant bind the native executable by device and inode, which covers atomic replacement. An in-place modification of the installed executable by the controller's own UID is same-UID tampering (R6, C12), N1 and out of scope; installers must replace executables atomically.
- **Filesystem requirement (R6).** Bracket stability relies on nanosecond `st_mtime_ns` and `st_ctime_ns` of the credential files. Run the producer only on filesystems with nanosecond timestamps (ext4, ZFS, btrfs, XFS). On coarse-timestamp or attribute-caching filesystems, an add-use-remove inside one timestamp tick is undetectable. Such tampering requires the controller's own UID and is out of scope under the same-UID trust boundary (C12).
- **Acquisition durability (cycle 5, item 5):** an acquisition is exposed (returned, or found by nonce for admission) only after its row is fsynced AND the log's directory is fsynced, under the append lock, on every append; every directory the log creates is synced into its parent. A failed directory sync raises and nothing is exposed.
- **Torn acquisition-log tail repair (G2-A item 13):** `TrustedAcquisitionLog` detects a torn last row on load, truncates it to the last complete row under the log's exclusive `flock` with `fsync`, and records the truncation (`truncations` / `last_truncation`). The managed tick still runs start-of-tick recovery even when new acquisition/assembly is held.
