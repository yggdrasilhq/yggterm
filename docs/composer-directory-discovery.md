# Composer directory discovery — scope, limits, and adoption

**Status: integrated source, NOT activated.** The adapter and wrapper
wiring live in `tools/swarmharness/`, but nothing in any live install
has been touched. Activation belongs to the owner after independent
review (CI / privacy / main + the native bounded metadata-only check
described at the end of this document). All test evidence to date comes
from invented fixtures on real temp filesystems; **real runtime proof
on the operational host is PENDING** and is listed as an adoption
precondition, not a claim made here.

## The bug this repairs

The kernel's census is deliberately a **strict regular-file census**:
`composer.census` types every non-regular-file entry as a
`not-a-regular-file` gap. The owner-approved enrollment manifest
(`~/.yggterm/config/swarm/composer-sources.json`) already names two
session corpora as **directories** — two large `.jsonl` trees (one
shallow, one nested several levels deep). Through the unmodified
wrapper those entries reach the kernel as directory paths, are typed as
gaps, and the two corpora have **never entered the census**: ticks mined
only the separately enrolled single-file sources and reported success
with zero observations attributable to the session trees. `SUPPORTED_SOURCES`
already accepts the kinds; the boundary rejected the *shape*.

Pinned proof: `tools/swarmharness/test_composer_discovery.py`,
class `TwoDirectoryBug` — directories through the wrapper produce
`census_sources == 0`, `gaps == 2`, `status "not-a-regular-file"`, while
the identical bytes enrolled as plain files mine fine.

## The design: adapter at the wrapper boundary, kernel byte-identical

`composer_discovery.py` sits next to `composer-tick.py` (imported as a
sibling, no path config). The wrapper's `main()` calls
`expand_enrollments(sources, state_dir, bounds)` **before** the kernel
tick; the returned discovery report is attached to the tick record and
printed as a coverage line. The kernel never sees a directory: it
receives per-FILE `{path, closed: False}` entries and keeps its strict
regular-file census, detectors, anchors, partial-record pending
semantics and every invariant exactly as accepted.

`composer.py` (sha256
`e3701ff4209c3dfba798d07c599bb89c29ddf7b2041e344b089ccb3ad6a145b4`)
is byte-identical to the accepted kernel — asserted by
`KernelApiPreserved.test_kernel_file_untouched`. There is no kernel
refactor, no new timer, no daemon: the adapter runs once inside the
existing hourly tick.

Contract highlights (full contract in the module docstring):

* **Authority stays with the manifest.** Roots are only the paths the
  owner enrolled. The durable cache (`STATE/discovery.json`) is
  knowledge, never authority: a cached path is handed to the kernel only
  after selection-time revalidation against the manifest-authorized root.
* **Metadata only.** Discovery is `os.scandir` +
  `entry.stat(follow_symlinks=False)`. The adapter never opens or reads
  corpus bytes; the kernel's bounded reader stays the only content
  reader. State stores relative paths and `(dev, ino, size, mtime_ns)`
  tuples — never session content, tokens, or prompts (asserted by a
  canary test). Nothing inside a root is ever created, moved, or renamed.
* **No-follow, regular-only.** Directory and file symlinks are never
  followed; only regular `st_nlink == 1` `.jsonl` files within
  `max_depth` are enrolled. Dot entries, foreign extensions, hardlinks,
  FIFOs and oversized files are typed, counted skips.
* **Fair cohorts.** A persisted round-robin ring over the full
  discovered list hands at most `min(cohort_cap, max_pages)` revalidated
  files to the kernel per tick — no latest-only starvation, no
  old-subtree starvation. `cohort_cap` is capped by the kernel's
  `max_pages` so every enrolled file keeps its kernel page chance within
  one cohort.
* **Hardened state.** The state file is opened `O_NOFOLLOW|O_NONBLOCK`,
  must be regular, is size-capped before reading (and the read loop is
  hard-capped even if the size field raced), and is parsed strictly
  (duplicate keys and non-finite constants are malformed). Walk frames
  and cache rows are component-validated — no absolute paths, no `..`,
  no dot components — so corrupt state can never point the walk or the
  census outside an enrolled root. Any violation is a typed reset with a
  tally; a discovery reset never touches kernel-owned state (cursors,
  observations — asserted byte-identical under malformed state).
* **Typed failure everywhere.** Lock contention beyond `lock_timeout`
  is a typed HOLD tick (nothing enrolled, coverage partial). Missing,
  replaced, or unscannable roots are typed statuses; coverage is never
  zero-healthy in those cases.

Default bounds (overridable via manifest `bounds.discovery.*`):
`cohort_cap` 8, `max_dir_visits` 64, `max_file_stats` 512 per root,
`max_depth` 8, `max_file_bytes` 256 MiB, `max_files_per_root` 60000,
`state_max_bytes` 8 MiB, `max_names_per_dir` 20000, `max_notes` 8,
`lock_timeout` 10 s.

## Coverage semantics

The report's `coverage` field is honest by construction:

* `complete` requires that every root's metadata sweep has FINISHED, with
  no hold standing, no error, and no cache purge this tick. A sweep may
  span several ticks through the persisted cursor. "Complete" means the
  policy-eligible metadata sweep finished: it does not mean every byte was
  read or every corpus object was enrolled (declared policy exclusions,
  below, do not block it). The note names discovered counts as floors as of
  visit time — files created after a root's sweep are found next cycle.
* Any hold (width, unscannable subtree, depth, oversize, vanished or
  replaced directory), cap, cache purge, budget stop, or inaccessible root
  ⇒ `partial`, with `files_known_total` named as a **floor** and unvisited
  backlog explicitly **UNKNOWN**. Each root's report carries the `holds`
  standing on it (a count per typed reason), so a carried cause stays
  attributable on later ticks. A width-capped directory is never
  masked behind a "first N served" claim: the directory is a typed
  width HOLD (subtree unsupported, contents UNKNOWN) while sibling
  subtrees still sweep.
* Kernel counts in the tick record (`census_sources`,
  `scanned_lineages`, `enrolled_lineages`) stay cohort-local by design
  and are reported alongside the corpus-level discovery totals so they
  can never be read as corpus coverage.

## Why the timer printed a clean noop (measured from source)

The two symptoms are one chain, not two bugs:

1. The wrapper handed the directory roots straight to `composer.tick`.
2. `composer.census` types each directory as `not-a-regular-file`, so no
   session file is ever read and `census_sources == 0`.
3. No observations means no eligible pattern, so `propose_claims` never
   appends and `outbox.jsonl` is never created.
4. `composer_review.main()` checks `OUTBOX.exists()` first and prints
   `{"review": "noop", "why": "outbox-absent"}` with rc 0. A silent noop
   reads as healthy, which is why it went unnoticed.

Pinned at the consumer by `RedBeforeFix` in
`tools/swarmharness/test_composer_discovery_chain.py`.

## Producer-to-consumer chain (what the timer actually runs)

`composer-tick.py` mines, then calls `composer_review.main()` in-process.
`PlantedFailureThroughTimer` drives that real path over invented corpora
with `claim_cap=1` (one planted item) and a missing review transport
(`COMPOSER_REVIEW_BIN` pointing at a nonexistent file), so the review fails
closed before any model call. The evidence it checks is durable and linked:

* the tick's review record carries the batch id that `build_batch` derives
  from the outbox rows;
* `review-holds.jsonl` holds a row with that same `batch`, status
  `review-unavailable:transport-absent`;
* `review-attempts.json` names `last_batch` and `transport-absent`;
* the immutable `reviews/batch-<id>/outbox-snapshot.jsonl` re-derives the
  planted item's `proposal_identity`.

Repeated ticks append no duplicate proposal (every proposal id unique) and
create exactly one batch directory. Every hold row is linked to that batch.

## Named-UNKNOWN and the sweep hold

Missing, unstatable, and unscannable paths each name `contents UNKNOWN` in
the per-path note, and the sweep is never reported `complete` over them.
The unscannable-subtree branch previously skipped the subtree but left the
sweep marked complete. It is now a persisted hold (`subtree-unscannable`),
the same as a width hold. Holds are stored per typed reason under the root
key `holds`. The older boolean `width_debt` is read only as a migration
input (it becomes `dir-width-hold`) and is never written.

## Current limits (stated, not hidden)

1. **Stat-to-open race (residual, out of scope).** Between the
   selection-time revalidation (the root opened once, `O_NOFOLLOW` unless
   it is a declared alias, its identity proven by `fstat`; then each
   parent and the leaf lstat'd relative to that descriptor —
   descriptor-chained on platforms with dir_fd lstat, so no component is
   resolved through the root name; on other platforms the checks fall
   back to string-path lstats and that window stays open) and the
   kernel's own `open`, there remains a window in which a
   **non-cooperating same-UID writer** can replace the file (e.g. swap
   in a symlink) after it was checked and before it is read. This is
   **not cryptographically prevented** — POSIX permission checks cannot
   close a same-UID TOCTOU without kernel support. Curing it requires a
   kernel API change (open-with-identity), which is explicitly out of
   scope for this changeset. The kernel's read-time lineage /
   generation / record-integrity checks remain the content authority:
   a swapped file's bytes must still pass those checks or the read is
   typed and re-scanned, never silently mined.
2. **Eventual replacement detection at the discovery level.** A file
   replaced under the same path is re-detected on the root's next sweep,
   not at write time. Read-time kernel checks cover integrity meanwhile.
3. **Sweep latency.** With defaults a root is fully re-swept every
   `ceil(dirs / max_dir_visits)` ticks and every known file re-enrolled
   every `ceil(files / min(cohort_cap, max_pages))` ticks. A corpus with
   ≥10000 files takes many ticks for full first coverage; coverage stays
   explicitly `partial` with unknown backlog until sweeps complete.
   Raising `max_pages` / `cohort_cap` in the manifest is the owner's
   speed lever; the adapter never exceeds the kernel's page budget.
4. **Concurrent writers.** Serialized by a private flock on
   `STATE/discovery.lock`. A crashed writer costs at most a typed
   reset/reorder of discovery metadata; kernel dedupe protects mining,
   and no evidence is lost.
5. **Unenrolled-by-policy entries.** Dot-files, foreign extensions,
   symlinks, hardlinks and non-regular entries are counted policy skips,
   not enrollments. If the owner intends any of these as corpus, that is a
   separate manifest/adapter policy proposal. Oversized `.jsonl` files are
   NOT a policy exclusion: they are persisted `oversized` debt, so coverage
   stays partial over them.
6. **Alias following is declared, never inferred (R5, R6).** A root whose
   name is a link is followed only when the owner declares it in the
   manifest on that tick — `bounds.discovery.aliases:
   {"/path/to/root": true}`. The manifest declaration is the ONLY alias
   channel: a persisted `alias: true` is a RECORD of a past declaration,
   never an authority (R6/R5-F3), so removing the declaration revokes
   following — the same link is then a durable `root-replaced` hold,
   never served through the link, until the owner re-declares or the
   enrolled directory is restored. ANY typed reset of `discovery.json`
   (oversize, foreign version, corrupt, dropped record) erases the
   records, and a link standing at a root with no record is then a
   **durable `root-replaced` hold** anchored to the link's own lstat
   identity — on a reset tick and on a genuine first enrollment alike;
   the target is never statted, opened or scanned. The tick's finding
   for that no-record class is named `link-undeclared` (R6/R5-F2): an
   undeclared link stands at the name — which includes a manifest FILE
   entry that is a symlink (a symlinked file source must be declared in
   `bounds.discovery.aliases` to pass through; MIGRATION NOTE for
   owners: a file source that used to be mined through a symlink is now
   withheld until declared) — while the durable debt remains the same
   root-replaced hold. The adapter cannot manufacture that reset itself:
   `_save_state` size-checks the payload against `state_max_bytes`
   BEFORE any file is written, so an over-cap save is a typed hold
   (`state-oversize`, previous good state kept, persistence NOT
   confirmed) instead of the oversize file whose load would reset. A
   state written before the `alias` record existed is held, not
   followed, when its root is a link. Deleting a root's state entry is
   NOT a re-enrollment channel. The release channels are: the owner
   declaration — which releases a standing hold on a REAL directory too
   (R6/R5-F1: a real directory restored under a held name re-sweeps from
   the top under the declaration, serves rows on the release tick while
   the carried debt shows, and reads `ok` once the debt clears) — or the
   path being a real directory whose identity the persisted record can
   prove (for a reset-with-link the persisted identity is the link's, so
   recovery to the original directory needs the owner's declaration —
   the conservative stand, since the enrolled identity is unknowable
   after the reset).
   RESIDUAL (stated, not hidden, R6): under a SUSTAINED `state-oversize`
   hold the ring offset and walk cursor never persist, so the same
   cohort may be served on every oversize tick until the state fits
   again — a fairness cost of fail-closed persistence. It IS reachable (a
   corpus whose per-file records outgrow `state_max_bytes`; R6 review
   measured the same 5-row cohort on 4 consecutive ticks) and it is loud:
   every such tick reads coverage `partial` with `state-oversize` named.
   Owner remedy: raise `state_max_bytes` or lower `max_files_per_root`.
7. **Real runtime proof pending.** Every number in this document and in
   the suite comes from invented fixtures on temp filesystems. No live
   corpus was read, enrolled, or measured during this changeset.

## Test evidence

`python3 tools/swarmharness/test_composer_discovery.py` from the
repository root (private temp `HOME`/`TMPDIR`; hermetic, no network):

* `test_composer_discovery_chain.py`: 6 tests, all green, covering the
  producer-to-consumer chain above, the RED consumer pin, empty and missing
  and unscannable paths named UNKNOWN, and the idempotent repeated tick.
* 99 tests, all green in this workspace (94 kept from R5 plus 5 new
  R6 regressions pinning the R5 findings: the declaration releasing a
  restored real directory, the declaration as the only alias channel,
  the named-withheld symlinked file source, and the key-naming
  mistyped-alias note), covering: the red
  two-directory bug and plain-file contrast; green directory mining into
  census + detectors; an end-to-end subprocess rehearsal that stages the
  **actual repository** kernel/wrapper/adapter into a temp-HOME install
  layout and runs `composer-tick.py` twice; the closed=False live-tail
  pending contract through a directory cohort; typed skips and bounds;
  metadata-only state with no corpus content reads; root health;
  replacement detection (discovery tally + kernel read-time notes);
  state resilience; bounded fairness without starvation; the four
  adversarial falsification regressions; hardened state parsing, walk
  containment, selection revalidation, bounded IO, private fences and
  locks; the strict coverage predicate; the preserved kernel bytes/API;
  the `MultiTickDebtHonesty` review regressions (B-01..B-03); the R2/R3
  review regressions; and the `ReviewR5Regressions` class: any typed
  reset (oversize, foreign version, mistyped record) holds a link
  instead of adopting it, a standing hold survives a reset, an over-cap
  save is a typed hold with the previous state kept, first enrollment of
  an undeclared link is held, a declared alias is followed, a held tick
  stats nothing under a replaced root's target, and a drift-at-selection
  tick never reads status ok.

The pre-existing composer suites
(`test_composer_live_tail`, `test_composer_raw_offsets`,
`test_composer_source_race`, `test_composer_store_repair`,
`test_composer_stream_repair`, `test_composer_review`) still pass
unchanged.

## Adoption (owner, after review) — next to the kernel

1. Run the suite above plus the existing composer suites in a private
   temp HOME; confirm the kernel sha above is unchanged.
2. Privacy gate: confirm metadata-only state and no content reads
   (`Safety.test_no_content_reads_and_state_is_metadata_only`).
3. Install order (review B-04 — the wrapper's adapter import is
   unconditional): install `composer_discovery.py` FIRST, next to the
   live `composer-tick.py`, and only then the new `composer-tick.py`.
   Verify before arming the timer:
   `python3 -c "import sys; sys.path.insert(0,'<kernel dir>'); import composer_discovery"`.
   No manifest edit is REQUIRED for real-directory roots — existing
   directory entries are already the owner's intention; optional
   `bounds.discovery` overrides only. A root that is (or may become) a
   SYMLINK and should be followed as named must be declared under
   `bounds.discovery.aliases`; undeclared links are held.
4. Real runtime proof: watch the tick log's `discovery.roots[*]` for the
   two native roots — expect status ok, `files_known` growing in bounded
   cohorts, coverage moving partial→complete, and zero
   `not-a-regular-file` gaps for directory-enrolled kinds. Until that is
   observed and recorded, live behavior is UNPROVEN.
5. Rollback: restore the PREVIOUS `composer-tick.py` (the one without
   the adapter import). Deleting only the sibling `composer_discovery.py`
   is NOT a rollback — the new wrapper fails at import on the next tick
   (review B-04). After restoring the wrapper, leftover discovery state
   files (`discovery.json`, `discovery.lock`) are inert and may be
   removed.

## Persistent hold debt (coverage honesty across ticks)

A hold — over-width directory, unscannable subtree, depth-exceeded,
oversized jsonl — is recorded on the root state the moment it is
detected, so a budget stop mid-sweep can never lose it. While debt
stands, the root is never `walk_complete`, and coverage can never read
`complete` over a subtree that was never enumerated (review B-01/B-02).
Debt is carried for the rest of the sweep it was found in: resuming a
mid-sweep cursor never clears it, and no external state edit does. A
sweep that ends with debt restarts from the top, and that from-top sweep
re-tests each held subtree: hold again → recorded again; clean → swept.
So a root is complete only after a hold-free from-top sweep. Holds found
in a tick are named in that tick's `coverage_note`; a hold carried from
an earlier tick is not repeated in later notes, and its root stays
`walk_complete: false` until the re-test.

A mid-walk rename or vanish is a persisted hold (`walk-dir-vanished`)
too, not a per-tick flag: a budget stop can land between the vanish and
the end of the sweep, and the cursor-carried sweep that follows must not
complete over a subtree sorted behind its cursor.

A cached directory replaced by a link between ticks is a persisted hold
(`walk-dir-replaced`). The resumed walk opens each frame descriptor-
anchored from the root, every component `O_NOFOLLOW` relative to its
parent's descriptor, so the link is refused and never traversed. On a
platform without that capability nothing is scanned unconfined: the root
reports `error`; nothing is scanned.

The root name is decided once per tick, from one `lstat` taken before
anything follows a link. A root's link-following is decided from the
owner's manifest declaration standing on THIS tick (`bounds.discovery.
aliases`); the persisted `alias` field of its root state is the record of
a past declaration, never authority (R6/R5-F3): a root that is a link is
followed as named while the declaration stands — including its first
enrollment and after any state reset — and a root enrolled as a real
directory is never followed. If a root is a link on a later tick without
a standing declaration — whether its record says `alias` or not — the
tick takes a **durable `root-replaced`
hold**. Nothing under the link's target is walked, statted, opened or
scanned; no row of the root is served; the root is never complete; its
status reads `root-replaced`. The hold is persisted and stands on every
later tick. It is cleared only by a from-top sweep of the enrolled
directory itself (an identity equal to the persisted `root_id`), which is
the same re-test rule as every other hold, or by the owner's declaration
(R6/R5-F1: the declaration releases a standing hold on a real directory
too — the restored tree re-sweeps from the top and reads `ok` once the
carried debt clears). Undeclared, a different directory at the
same path does not clear it and is not adopted (under the declaration it
is adopted after a typed reset — the declaration is the owner's release). The owner declares an
alias in the manifest — `bounds.discovery.aliases` mapping the root path
to `true` — and a declared link is followed as named on every tick,
including its first enrollment and after any state reset. Removing a
root's entry from `discovery.json` is NOT a re-enrollment channel: a
link standing at a root with no record (cleared entry, typed reset, or
first enrollment without the declaration) is held with the link's own
lstat identity as its anchor, and its target is never read; the tick's
finding for that class is named `link-undeclared` (R6/R5-F2 — the name
covers a manifest FILE entry that is a symlink: an undeclared symlinked
file source is withheld, and only the declaration lets it pass through).
A root state
with no `alias` record (written before this rule, or one that does not
parse) is migrated: a real directory is recorded as `alias: false`, and
a link is held, never adopted.

The root is opened once per tick as that anchor (`O_NOFOLLOW` unless it
is a declared alias), and its identity must equal the tick's `root_id`
before any entry is read. Every frame is then opened relative to the
anchor, so the root name is not resolved again during the walk. A root
whose identity changed before its walk, or that became a link during it,
is a persisted `root-replaced` hold: nothing is scanned, and the sweep is
never complete over it. After the sweep the root name is read once more
(without following a link unless the root is a declared alias); a name
that no longer resolves to the swept identity is the same hold, and that
sweep's rows are not attributable to the root. This post-walk check is
**best-effort**: a swap after it and before selection is not seen by that
sweep. Selection then opens the root once (`O_NOFOLLOW` for a non-alias
root, so no metadata of a link's target is read), proves its identity by
`fstat`, and lstats each parent and the leaf relative to that descriptor
(descriptor-chained, so no component resolves through the root name; on
platforms without dir_fd lstat the checks fall back to string paths and
limit 1's window applies). The rows of a root that drifted are purged
(`cache-purged-root-drift`), the root is not complete, it reads
`root-replaced` — never `ok` — for that tick, and the durable hold is
recorded at the next tick.
The anchor is an identity proof, not a freeze: a directory renamed out of
the root after its frame was read is still read through its descriptor
for that frame, and the rows it yields are purged at selection by the
per-row parent and leaf revalidation (lstat of each parent and of the
leaf), not by the root identity check.

The record cap (`max_files_per_root`) gates only rows that would be NEW: a
known file at exactly the cap still advances the cursor and refreshes its
identity. A genuinely over-cap root parks with a persisted `record-cap`
hold, named per root in `roots[].holds` and in the coverage note, and stays
partial. Each re-detected tick increments that count, so a stalled root's
count grows while it stays stalled.

A directory is enrolled once per kind. The same directory spelled twice
within one kind (a trailing slash, a `..` path, or a symlink alias) is named
as a duplicate and is not walked again. Across kinds it is named as enrolled
under multiple kinds, and each kind keeps its own stratum. Symlinks are never
followed and are typed counted skips; content behind a link is outside
the root's containment, so they do not create debt. Subtree-level
policy exclusions (dot-named entries, symlinks) remain counted skips
that do not make coverage partial — a stated policy, not a hole.

## Uncertainty observations — falsifiable candidates, not transcripts

The Composer's job includes noticing when a worker's (Haiku-class)
report carries a doubt, an assumption, or a confidence that later
evidence contradicts. The contract for recording these:

* **Candidate, not certification.** An uncertainty observation is a
  falsifiable candidate: `{observation, evidence pointer, candidate
  pattern hypothesis, action taken, evaluation criteria}`. It is never
  stored as a thought transcript, never worded as a success claim, and
  never promoted because the recorder felt sure.
* **Recurrence gate.** One uncertainty is not a pattern. Promotion to a
  pattern requires: recurring evidence across independent instances, an
  action actually taken in response, and a held-out evaluation showing
  the action changed the outcome. Anything less stays a candidate with
  its counter-evidence open.
* **Wrong confidence is in scope.** A report asserting success where
  evidence shows otherwise, or asserting certainty where the artifact
  is unverified, is exactly the class to log — with the contradicting
  evidence, never the assertion alone.
* **Repair autonomy unchanged.** Logging an uncertainty candidate
  grants no authority to repair kernel state outside the accepted
  review boundaries; candidates route to review like any other
  proposal.
