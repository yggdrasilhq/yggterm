# yggterm Next Upgrade Plan

Status: **Plan. The code freeze ended 2026-12-25; see the note below.**
Baseline commit: `origin/main` at `57e723457` (workspace version `3.2.120`)

> **Progress note, 2026-12-26.** Checked in git against `main` at `27de86f09`.
> Sections 4 and 5 still describe the baseline commit, including their line
> numbers. "Waiting" means the work is committed but not merged.
>
> | Item | State |
> | --- | --- |
> | Bug 8, `[11.126]`, unreaped `ssh` children | Fixed on `main` (merge `9ce31966e`); live proof still owed |
> | Bug 5, `[11.42]`, delete order | Waiting: a change that keeps rows in place when a row is closed or reopened |
> | Bug 9, `[11.134]`, state-file writers | Waiting: a change that lets only the serving daemon write the row layout |
> | Bug 10, `[11.168]`, terminal identity | Waiting: a change that keeps light or dark terminal identity with the session |
> | Bugs 1-4, 6, 7 | No new fix on `main` since the baseline, and no waiting work found |
> | WP-0, hygiene | Waiting: invented names in place of private ones, and a fix to the docs check |
> | WP-1, daemon stability | `ssh` half on `main`; state-file half waiting (bug 9) |
> | WP-2, terminal identity | Waiting (bug 10) |
> | WP-3, rail and viewport | Delete order waiting (bug 5); no work found for the rest |
> | WP-4, read-model adapter | Waiting: typed reading of what the fleet core reports |
> | WP-5 to WP-10 | No work found |
>
> Two display fixes close to WP-3 and WP-7 also wait: one keeps background
> terminals mounted, the other makes every terminal follow the shared glyph
> atlas when it moves. They are not among the ten bugs.

This document prepares the next yggterm upgrade so implementation can begin on
2026-12-25 without a planning meeting. Writing it changed no product code.

---

## 1. Direction and Boundaries

The upgrade keeps **Rust and Dioxus** and revamps the interface around the
`ygg` CLI core and the window-frame contract of a shared UI library that is not
yet published ("the frame library" below):

- **Keep Rust + Dioxus:** The earlier TypeScript rewrite plan is reversed.
  `yggterm` remains in this repository and builds on the frame library (a
  Dioxus base and design language) and `emd-renderer`.
- **Window frame:** Rounded-corner chrome with no OS titlebar;
  main body inset 3 px inside the frame; native window buttons inside the
  frame; top-edge hover bar (a pill); left and right sidebars/docks;
  spatio-temporal workspace views; two-way chrome hooks between apps.
  Existing corner-clipping laws from `design/11-yggterm-overlay.md` carry
  forward: 10 px radius unmaximized via page `clip-path`, 0 px when maximized,
  never gated on desktop-environment sniffing, verified in pixels by
  `scripts/corner-contract.sh`.
- **Separation of authority:** `ygg` core owns fleet enrollment, session
  lifecycle, auth status, attention state, and queued/managed dispatch.
  `yggterm` is the desktop shell for inspecting and micro-managing those
  sessions, plus rendering local/remote PTYs and document surfaces.
- **`libyggterm` deprecation:** `yggui` / `yggui-contract` are deprecated
  once cross-daemon remote UI drawing moves into the frame library. Until then,
  existing tags stay pinned as a compatibility dependency.
- **Design rules carried forward (`design/00-core-system.md`,
  `design/11-yggterm-overlay.md`, `design/notebooks/`):**
  - One clear floating main canvas; quiet supportive side chrome; no nested
    card stacks.
  - Status dot column flush left in its own fixed gutter; title track owns the
    row at rest; actions appear on hover/selection/focus-within.
  - Single shared blink clock (2400 ms) for working indicators; steady amber
    for attention; green = durable/keep-alive, blue = transient, red = dead.
  - One short muted line beneath settings controls; reasons live in tooltips.
  - Partitioned sidebars: top controls <= 30%, main list majority, pinned
    status footer.
  - Three separate identities never conflated: workspace row, daemon runtime,
    and display copy. Terminal mode renders PTY truth only.

---

## 2. What the App Should Show

Now that `ygg` owns sessions and a queue places work across hosts and
accounts, the interface needs five first-class operational views alongside the
terminal viewport and document surfaces:

| Surface | What it shows | Primary actions |
| --- | --- | --- |
| **Attention** (default landing badge / top filter) | Action-required items sorted by urgency: stalled/unanswered inputs, expired/refused auth grants, held queue jobs, daemon version skew or pending handover, owner-gated steps | Jump to session/job, inspect evidence, resume, dismiss once cleared |
| **Jobs** | Queue view: queued, running, held, completed, failed; target host, branch/lane, attempt/batch identity, elapsed time, exit verdict | Filter by state/host, open live attached PTY or log tail, cancel/retry where allowed |
| **Reviews** | Review gates attached to jobs: pending, accept, revise; blocking vs non-blocking finding counts, diff/report preview via `emd-renderer` | Open review report, jump to target branch/session |
| **Accounts & Room** | Per-harness account list, writer vs reader lineage state (healthy, stale, dead/refused), quota headroom and reset window, which account is placed on which host/route (no secret values ever shown) | Inspect lineage health, refresh status, view placement summary |
| **Hosts** | Enrolled machines: reachability, dispatch state (`off`, `installed`, `live`, `unknown`), daemon version/skew, live runtime count, zombie-child / health warnings | Open shell on host, filter sessions/jobs by host, inspect diagnostics |

Existing core surfaces remain:

- **Terminal viewport:** Direct attachment to daemon-owned PTYs via xterm.js
  (splits remain views orthogonal to row sets).
- **Document / notebook surface:** Extended markdown rendered by
  `emd-renderer` (review reports, design notebooks, plans).
- **Browser / web surfaces:** Existing tab cascade and focus rules stay intact.

---

## 3. Existing Parts: Keep, Replace, or Retire

| Component / Path | Disposition | Rationale |
| --- | --- | --- |
| `crates/yggterm-core` | **Keep** | Shared types, `agent_cli` brand colors/descriptors, `row_set` / `row_set_outline`, titles, transcript, startpage, privacy tests. |
| `crates/yggterm-server` | **Keep & trim** | Owns daemon PTYs, stream/snapshot protocol, remote bootstrap, `app_control`, and `row_order_ledger`. Needs zombie reaping (`lib.rs`), single-writer state safety (`daemon.rs`), and per-session terminal identity (`managed_cli/mod.rs`). |
| `crates/yggterm-shell` | **Keep & refactor** | Main Dioxus UI. `shell/state.rs` (94,516 lines), `shell/viewport.rs` (27,652 lines), and `shell/terminal_scripts.rs` (17,611 lines) are too monolithic; add a clean read-model adapter for `ygg` views instead of growing `state.rs`. |
| `crates/yggterm-shell/src/shell/titlebar.rs` | **Replace** | Replace current custom titlebar with the frame library's frameless chrome (3 px inset body, native buttons inside frame, top-edge hover bar). |
| `crates/yggterm-shell/src/shell/sidebar.rs` & `right_rail.rs` | **Revamp** | Keep the fixed status-dot gutter, row sets, and <= 30% knob partition; add `ygg` operational views (Attention, Jobs, Reviews, Accounts, Hosts). |
| `crates/yggterm-shell/src/terminal_*` & `reveal_cover.rs` | **Keep** | Battle-tested PTY write bridge, replay policy, receipt/fence machinery, and mouse-mode probing. |
| `vendor/dioxus-desktop`, `vendor/dioxus-interpreter-js`, `vendor/wry` | **Replace gradually** | Converge patches into the frame library once it is ready; keep vendored workspace tests running until cutover. |
| `yggui` / `yggui-contract` (`libyggterm` v0.14.5) | **Retire** | Deprecated (see section 1). Archive only after cross-daemon remote UI drawing moves to the frame library. |
| `emd-renderer` | **Keep (re-point)** | Re-point workspace dependency from `libyggterm` git tag to the standalone `emd-renderer` repository when extracted. |
| `tools/swarmharness/` & `.agents/skills/yggterm-agent-fleet/` | **Hand off / freeze** | Moving out to the fleet core's own codebase; stop adding duplicate logic here and consume `ygg` CLI/structured output instead. |
| `crates/yggterm-gtk-glue`, `yggterm-platform`, `yggterm-ghostty-bridge`, `yggterm-wpe`, `yggterm-webprobe` | **Keep** | Low-level platform/compositor/probe crates. |

### Open dreams absorbed into this plan

Open proposals relevant to the yggterm upgrade:

- **Internal-name hygiene in public yggterm:** Remove remaining internal
  service/coordination names flagged during extraction review (see WP-0).
- **CI `docs-ssot` vs a linked-in bug queue:** Keep automated checks from
  quarantining unrelated lanes when an external bug queue changes.
- **Dispersal gap on deploy:** Ensure deploy updates shipped scripts/verbs
  consistently or delegates them to `ygg`.
- **Auth reader-copy `doctor` status:** Stop reporting valid reader copies as
  stale solely because the refresh grant is intentionally replaced with a
  sentinel; compare shared fields only (owned by `ygg` / auth tooling, surfaced
  truthfully in the Accounts & Room view).
- **Single-writer auth lineage election:** Reject second writers at capture
  time and surface refused/dead grants clearly in the Accounts & Room view.
- **Multi-account lanes (post-v1):** Design the Accounts & Room view to render
  *N* accounts per harness even if v1 dispatches one placed account per route.

---

## 4. Top 10 Daily-Use Open Bugs (Checked Against `57e723457`)

Each item was selected from the open bug queue for direct daily-use impact and
checked against the code in this worktree (`origin/main` at `57e723457`).
This is a snapshot at that commit; what is open now is answered only by the
queue. That file is not in the public tree: internal checkouts link it in at
`docs/pending-bugs.md`.

| # | Bug | Daily-use symptom | Status in `57e723457` | Code evidence | Target WP |
| --- | --- | --- | --- | --- | --- |
| 1 | **[11.229]** Viewport client remainders | Blank terminal after reveal deadline (`reason:deadline bytes:0`), keep-alive race on remove, wrong-grid reused hosts | **PARTIALLY FIXED** | Reused-host resize repair is wired (`launch.rs:1839-1901` calls `spawn_terminal_startup_resize_repair`). `ConfirmedGone` exists (`app_control.rs:1898`, `lib.rs:13878,16814`) and `reveal_deadline_reached` remains (`state.rs:39054,39075,39322`). | WP-3 |
| 2 | **[11.178]** Warm mount eval stall & supersede guard | Mount stalls under spawn churn; concurrent mounts can supersede across hosts; dead IPC leg residue | **PARTIALLY FIXED** | Per-host liveness keying is fixed (`__yggtermMountDispatchedByHost` in `terminal_scripts.rs:313,369,14612`; locked in `tests.rs:23103,75455`). Page-wide supersede guard and stall-queue root cause remain open. | WP-7 |
| 3 | **[11.215]** Split-create appear latency | Creating a split takes ~120–196 ms DOM (p50 164 ms), 1.6–2.4x over the <= 100 ms bar | **STILL PRESENT** | `split/create` commits directly in `state.rs:43402` with no fast-path isolation from post-commit layout/render churn. | WP-7 |
| 4 | **[11.53]** Paint-demand watchdog drumming | Rescue loop drums 1/s while window is hidden; rAF starvation | **PARTIALLY FIXED** | `document.hidden` defer guard (`visible_paint_demand_hidden_defer`) is implemented (`terminal_scripts.rs:8954-8960`) and unit-locked (`tests.rs:12068`). Live proof on a visible-row strand remains owed. | WP-3 |
| 5 | **[11.42]** Deleting a live row pulls rows below up | Removing a row jumps unnumbered rows below to right after the last numbered seat | **STILL PRESENT** | `RowOrderLedger::record_live_order` (`crates/yggterm-server/src/row_order_ledger.rs:128-174`) re-anchors absent rows only against surviving live anchors; interaction with `row_set_outline` grouping is unresolved. | WP-3 |
| 6 | **[11.34]** Squish composite | One viewport host stacks multiple session frames/canvas layers side by side | **STILL PRESENT (unproven live)** | `terminal_surface_visible` (`viewport.rs:178,429-431`) and `visible_canvas_layer_count` (`state.rs:69809,71158,72594,73189`) rely on state-derived visibility with no hard DOM single-visible-canvas invariant or deliberate repro. | WP-3 |
| 7 | **[11.87]** Switch storm starves UI thread | 10–15 s freezes on row switches and drag-reorder; ghost frames and lag | **STILL PRESENT** | `state.rs` (94,516 lines) and `viewport.rs` (27,652 lines) remain monolithic; `handler_describe_rows` clones the full snapshot (`state.rs:67699`). | WP-7 |
| 8 | **[11.126]** (+ Dec 2026 recurrence) Unreaped `ssh <defunct>` children | Long-lived daemon accumulates thousands of zombie `ssh` processes, slowing `/proc` walks and risking PID exhaustion | **STILL PRESENT** | In `crates/yggterm-server/src/lib.rs:22748-22761`, an early `?` on `stdin.write_all` drops `child` before `wait_remote_command_with_timeout`, leaking a zombie. No scoped reaper exists for failed ssh helpers. | WP-1 |
| 9 | **[11.134]** `server-state.json` multi-writer overwrite | Stale writer drops newly created rows at next restore (last writer wins) | **STILL PRESENT** | `write_persisted_state_if_changed` (`daemon.rs:31753-31799`) only skips writes when hash + file identity match `previous`, so if another writer updated the file it still overwrites. `write_persisted_state` (`daemon.rs:31801`) is unconditional. | WP-1 |
| 10 | **[11.168]** Host-global terminal identity | Any client's theme sync flips every row's color world mid-life (dark CLI text on light background) | **STILL PRESENT** | `sync_terminal_identity_appearance_with_profile` (`crates/yggterm-server/src/managed_cli/mod.rs:1513-1546`) mutates process-wide `env::set_var(...)` on every sync. | WP-2 |

---

## 5. Ordered Work Packages (One Worker Each)

Each package is scoped for a single worker lane branching from `origin/main`
after 2026-12-25.

### WP-0: Baseline hygiene and public privacy cleanup
- **Scope:** Remove remaining internal coordination names flagged during
  extraction review (board/unit examples, review-round identifiers) from
  public files and docs; ensure `scripts/check-docs-ssot.sh` handles a
  linked-in bug queue cleanly.
- **Depends on:** None.
- **Checks:** `scripts/check-privacy.sh`, `scripts/check-docs-ssot.sh`.
- **Laptop display needed:** No.

### WP-1: Daemon stability — reap `ssh` children and guard `server-state.json`
- **Scope:** Fix `[11.126]` in `crates/yggterm-server/src/lib.rs` (ensure every
  `Command::new("ssh")` spawn kills and waits on error paths, including early
  `stdin.write_all` failure, and add a targeted regression test). Fix
  `[11.134]` in `crates/yggterm-server/src/daemon.rs` (add a freshness check /
  single-writer rule so non-canonical or stale-view writers cannot overwrite a
  newer `server-state.json` without merging or refusing).
- **Depends on:** None (can run in parallel with WP-0).
- **Checks:** `cargo test -p yggterm-server` covering ssh error-path reaping
  and stale-fingerprint write refusal; 24 h defunct-count check on a fresh
  daemon post-deploy.
- **Laptop display needed:** No.

### WP-2: Per-session terminal identity (`[11.168]`)
- **Scope:** Stop mutating process-global env vars in
  `crates/yggterm-server/src/managed_cli/mod.rs:1513-1546` when a client syncs
  theme/appearance. Store terminal color profile and appearance per session /
  client attachment so a light client and dark client on the same host never
  corrupt each other's CLI replies.
- **Depends on:** WP-1.
- **Checks:** Unit tests in `yggterm-server` for two concurrent sessions with
  opposite appearances answering OSC 10/11 independently.
- **Laptop display needed:** No (final visual check in WP-10).

### WP-3: Live-rail delete order & viewport bug verification (`[11.42]`, `[11.53]`, `[11.229]`, `[11.34]`)
- **Scope:** Add a failing repro and fix for `[11.42]` in
  `crates/yggterm-server/src/row_order_ledger.rs` (preserve unnumbered tail
  positions when deleting a row beside a numbered seat). Add a DOM-level
  single-visible-canvas invariant check for `[11.34]`, and document live-proof
  probes for `[11.53]` and `[11.229]`'s remaining arms.
- **Depends on:** WP-1.
- **Checks:** `cargo test -p yggterm-server row_order_ledger`; headless/live
  probe verifying zero extra visible canvas layers during rapid switching.
- **Laptop display needed:** Yes (for `[11.34]` and `[11.53]` live proof).

### WP-4: Typed `ygg` core read-model adapter
- **Scope:** Add a small standalone module (e.g.
  `crates/yggterm-shell/src/ygg_model.rs`) that reads structured state from
  `ygg` for: **hosts**, **attention**, **jobs**, **reviews**, and **accounts &
  room** (using fake/fixture JSON in tests — zero secret fields). Keep it
  decoupled from `shell/state.rs` so it can be tested headless and swapped
  when the `ygg` socket/CLI contract evolves.
- **Depends on:** WP-0.
- **Checks:** Unit tests for parsing healthy, degraded, empty, stale-reader,
  and refused-grant payloads; verify no credential fields are modeled or
  rendered.
- **Laptop display needed:** No.

### WP-5: Window-frame shell chrome
- **Scope:** Replace `crates/yggterm-shell/src/shell/titlebar.rs` with the frame
  library's frameless frame: rounded outer corners (10 px unmaximized, 0 px
  maximized), 3 px inset main body, native window buttons inside the frame,
  and a top-edge hover bar. Preserve `clip-path` clipping and
  OS-capability detection rules.
- **Depends on:** WP-4 (can run after WP-1 if the frame library crate is available).
- **Checks:** `scripts/corner-contract.sh` on headless Wayland compositor;
  manual check of resize handles, maximize/unmaximize, and hover bar.
- **Laptop display needed:** Yes.

### WP-6: Left rail & right dock revamp for `ygg`-owned views
- **Scope:** Update `crates/yggterm-shell/src/shell/sidebar.rs` and
  `right_rail.rs` to surface Attention, Jobs, Reviews, Accounts & Room, and
  Hosts using `ygg_model.rs`. Enforce design notebook rules: fixed status-dot
  gutter, <= 30% top controls, pinned footer, single blink clock, short muted
  phrases with tooltips.
- **Depends on:** WP-4, WP-5.
- **Checks:** Screenshot comparison against `design/notebooks/06-worked-examples.emd`
  and `08-design-catalogue.emd` (partitions -> heading voice -> row grid ->
  status column -> title track -> field skin).
- **Laptop display needed:** Yes.

### WP-7: Switch-storm & split-create latency pass (`[11.87]`, `[11.215]`, `[11.178]`)
- **Scope:** Isolate `split/create` (`state.rs:43402`) from unnecessary full
  post-commit churn; avoid full-snapshot cloning in `handler_describe_rows`
  (`state.rs:67699`); narrow page-wide supersede handling on concurrent mounts
  (`[11.178]`). Move new logic out of `state.rs` into dedicated submodules.
- **Depends on:** WP-3, WP-6.
- **Checks:** Re-run split-create latency probe (target <= 100 ms DOM) and
  ui/block telemetry during rapid row switches/drag-reorder (target p95 <= 50 ms).
- **Laptop display needed:** Yes.

### WP-8: Cut over `emd-renderer` and retire `libyggterm` seam
- **Scope:** Switch `emd-renderer` workspace dependency to its standalone repo;
  remove dead `yggui`/`yggui-contract` usages once the frame library supplies
  the shared widgets and contracts.
- **Depends on:** WP-5, WP-6.
- **Checks:** Clean `cargo check --workspace` and `cargo test --workspace` with
  no duplicate contract crates in `Cargo.lock`.
- **Laptop display needed:** No.

### WP-9: Cross-daemon remote UI drawing & two-way chrome hooks spike
- **Scope:** Validate launching a remote app whose state/rendering lives on a
  remote host while its UI draws inside the local window frame over the
  `ygg` daemon protocol, plus two-way chrome hook registration. Document the
  minimal contract before implementing full migration.
- **Depends on:** WP-5, WP-8.
- **Checks:** End-to-end prototype doc + passing loopback/remote-host test.
- **Laptop display needed:** Yes.

### WP-10: Integrated acceptance pass on the live desktop
- **Scope:** Verify all upgraded surfaces together on the display-attached
  laptop: corner contract, maximize/restore, focus changes, hover bar,
  Attention/Jobs/Reviews/Accounts/Hosts views, light+dark concurrent sessions
  (`[11.168]`), row deletion (`[11.42]`), split latency (`[11.215]`), and
  zero zombie `ssh` growth.
- **Depends on:** WP-1 through WP-9.
- **Checks:** `scripts/corner-contract.sh`, `scripts/check-privacy.sh`,
  targeted `cargo test` suites, and live pixel review.
- **Laptop display needed:** Yes.

---

## 6. Frozen / Owner-Gated Items

- **Code freeze (ended 2026-12-25):** Until then, no product-code changes except
  urgent incident fixes for the running v1.
- **Frame library:** Its publication is decided separately from this plan.
- **Platform builds:** Windows/macOS packaging milestones are separate from
  this plan.
- **Credential actions:** Account sign-ins and quota resets stay manual; the
  Accounts & Room view is read-only for credentials and never displays tokens.
