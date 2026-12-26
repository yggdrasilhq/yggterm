# Changelog

This file tracks user-visible changes in `yggterm`.

## A session survives the moments when its daemon cannot be reached

- **Opening a row during or just after an update no longer ends the session behind it.** The newest daemon used to treat "I could not reach the daemon that holds this session" as "that daemon does not have it", started a second process, and later had the original removed as the duplicate. It now waits for the owner, says so, and the row opens as soon as the owner answers. An owner that gives no answer in two checks in a row, minutes apart, is still given up, so nothing waits for ever.
- **A plain shell or command row survives an update that keeps the version number.** A quiet host used to take the fast path, which ends every terminal it cannot resume; and a terminal that had been handed over safely was replaced by a bare shell on the first click.
- **A home directory reached through a link no longer hides a running daemon** from `server daemons` and from the checks that protect its address.

## [11.215] a split create re-parents a still-live surface instead of re-mounting it

- **A split create no longer re-mounts a still-live terminal surface whose pane element was re-created — the re-parent raise.** The pane embedding re-creates the member's host element while the mount epoch is reused, and the reveal raise refused exactly there (measured: every split-path refusal carried was_ever_ready=false), so both panes paid the full mount pipeline on a live surface (warm eval -> vanish -> cold redo, first paint ~1.05 s behind a ~130 ms DOM stamp). A third raise arm now asks the page: when the xterm host registry still holds a LIVE term for this exact host id whose element is merely outside the re-created node, ONE redraw re-parents the live element into the fresh node and fits — no mount eval, no ensure, and no new lease/owner, so the owning read loop keeps pumping instead of being superseded. A refused probe stands down for the normal bootstrap (key-guarded handoff — the rig caught the first version of this very arm deadlocking both panes unmounted); split-create mount count per create measured 5-9 -> 1 on the rig. Also greened 4 stale-test reds pre-existing on main (warm-eval/version needles, the remove-arm liveness witness, the paint self-test host stub). ([11.215], the ux-speed epoch-reuse-remount-skip lane)


## [11.186] the retired chooser pane stops painting over the mounted desktop

A libyggterm app's `sidebar;close` used to be undeliverable to any client
whose live xterm host did not happen to be mounted at the emission instant:
the daemon retained nothing (close-cleared), the daemon-declare rebuild
honored `declare` only, the restore batch never asked about a held
contribution, and a cursor-0 attach seed could window the close bytes out
entirely — so a chooser pane mounted once and painted over the live surface
forever. The close is now RETAINED as the verb's state, the rebuild and the
restore batch both retire through one owner (`ShellState::retire_sidebar_
contribution`, traced under the live arm's category/name with the plane
named), and a cursor-0 seed rewrites consumed sidebar declares to the
same-length dead action `defunct` so a replay can never flash-mount a pane
the daemon knows is retired.

written
eased

- **A split's co-visible pane now mounts, reflows and paints its own member — it no longer sits on the stale full-width atlas at half width.** Creating a split promoted the hidden-retained member to a co-visible pane but the host-bootstrap decision still answered active-session-only, so that pane's host never mounted (`bootstrap_spawn_skipped_inactive_retained_host`), nothing ever fit/refreshed/painted it, and the pane kept the stale full-width texture until an unrelated trigger repainted it — the split heal's redraws found no host entry and silently did nothing. The bootstrap predicate now covers the third visibility widening the split design already names: a member of the ACTIVE split group is VISIBLE tier (`session_is_visible_split_pane`) and bootstraps like the focused pane; rows outside the group still skip. Law-tested (`co_visible_split_pane_member_bootstraps_its_host`); `uxprobe split` gained the per-member content assertion (pre-split daemon-PTY markers must be visible in BOTH panes' live buffers) and a per-member `split/render_span` assert. ([11.217], the ux-speed split-covisible-heal lane)

- **The probe now drives the alt-keypress close-all END-TO-END — the felt keyboard path to the bulk close-all dialog exists, works, and is baselined.** `uxprobe --actions closeall --closeall-via chord` opens the SAME bulk delete dialog through the §PURPOSE alt,E,O keytip walk (real bridge, synthetic window KeyboardEvents): ALT-tap → keytip overlay → E → the selected row's context menu → the Close All… item's BADGED letter (read off `data-keytip-tip`, so §5-ladder re-lettering is recorded, never guessed) → modal mounts. Walls measured per leg (tap→overlay, E→menu, letter→modal) + the in-app `modal_open_requested{bulk:true}` → `modal/shown` pair; accuracy asserted per iteration against the `ui/chord` faces (tap → walk_key → walk_key) and the real dispatch choke point's `context_menu_activate{close-all-live-sessions}`; a stale open keytip overlay is Escape-pre-dismissed once, then refused. First baseline on live GUI 3.2.115 (n=5, floors 65/169 ms): tap→overlay p50 41 max 48, E→menu p50 82 max 121, letter→modal p50 82 max 89, **full felt walk tap→modal p50 211 max 255 ms**, modal pair p50 34, cancel→gone p50 73 — 5/5 letter=o, 5/5 bulk=true, 0 accuracy failures, 0 rows left behind; the confirm leg stays blast-radius-gated. The keyboard walk is the FASTEST felt path to the bulk dialog measured (mouse-menu dispatch→mount was 300-578 ms in prior baselines). (alt-close-all-felt lane, ux-speed campaign)
- **The spawn probe now measures screen content, not marker silence — and catches a blank first screen by assertion.** A spawned row's honest paint end is the daemon screen holding nonblank content; the `xterm_paint` marker family does not answer idle-shell spawns (first_frame is write-scoped, settle has not fired on a spawn since the [11.171] marker rework), so `uxprobe --actions spawn` waited its full timeout for markers that never fire and recorded a null paint leg on healthy spawns — and would have called the blank-first-screen defect class ([11.176]: the daemon reads the prompt bytes but the screen buffer never fills, intermittent on current main) an unmeasured null instead of a failure. The spawn action now polls `terminal read-buffer` (content- and session-addressed) as the paint truth — `spawn_to_paint_ms` is the verb→content leg, `content_first_ms`/`nonblank_line_count` carry the readout — keeps the ytrace milestone ladder as a capped diagnostic, and asserts "no screen content … (blank first screen?)" when a live row shows neither. First numbers on the working daemon (7227be34aabc): verb→daemon ~350 ms, mount ~500-650 ms, prompt on screen in ~1-6 s warm. ([11.176] instrument, the ux-speed spawn-ladder lane)

## [11.174]-uxspeed the felt shift-drag stops resolving its drop on a stale mirror and stops lying about a satisfied drop

A multi-row set drag resolved its landing against the server mirror instead
of the sidebar the gesture happened on. The two views disagree around a
fresh spawn (`browser.rows` registers the row while the mirror waits for the
snapshot) and around a fresh snapshot (the mirror leads the redraw), and a
drop resolved on the wrong one broke accuracy both ways: a real move was
refused when the mirror lagged, and a set whose drop was already satisfied
on screen got REVERSED by a commit the drawn order never asked for. The
satisfied drop then fell through to the workspace tail and surfaced as the
misleading `tree_drop_ignored {reorder_plan_none}`. The live reorder now
resolves against the drag's own merged-rows cache (the drawn live-region
order, the same surface the ghost promised on) with the mirror as fallback,
and an already-satisfied drop is recorded as an honest
`live_session_reorder_noop {reason: set_already_positioned}` that ends the
gesture. The reorder plan keeps the set's drawn order (a block move) and
`live_session_reordered_paths_for_drop` keeps its old contract on top of the
new resolver. uxprobe `shiftdrag` now computes its expected landing from the
observed pre-gesture order (spawns front-seat - [D, C, B, A] is the normal
shape of a fresh batch), flips to the Before band when After is already
satisfied, and counts the real commit markers
(`live_session_reorder_persisted`/`row_set_arranged`) - its old counter
hunted `live_session_persist_dropped`, the daemon's persist-telemetry for
rows vanishing at swaps, an event that never fires on a drag.

## [11.208]-uxspeed the active-row close stops paying the selection-expansion crawl three times and re-parsing the title map

Closing the front row of a 425-row desktop stalled the UI thread for
~1.1-2.1 s in two blocks: the selection expansion crawl
(`all_sidebar_rows_for_selection`, the [11.125] class) ran up to eight full
sidebar merges over a growing expanded set on the main thread, the
delete-dialog openers resolved three selection sets back-to-back (three
crawls against one unchanged state), and every crawl round re-parsed the
title store's 500-placeholder `IN` clause through fresh sqlite prepares. The
crawl now memoizes its fixed point per merge-input set (one crawl, not
three), every caller is named on a `selection_crawl` trace event that fires
only when a crawl ran slow, the close arm's preflight legs
(pending/redirect/prepare/redirect-apply) carry their own wall times on a
`preflight_legs` stage, and the title store prepares are cached.

- **The warm-mount liveness gate now probes the page before redoing (the [11.178] adaptive arm).**
  The fixed 1.0 s bridge-silence deadline fired INSIDE the load-dependent warm-eval stall
  (~0.7-1.0 s quiet, unbounded churned), so a spawn whose mount was merely stalled paid a
  wasted redo-cold parse of the ~500 KB body — and a genuinely dropped eval waited the full
  second before the redo. The gate now dispatches a trivial `return 1 + 1` pipeline probe at
  T0+350 ms: an ANSWER while the mount is still bridge-silent proves the eval pipeline drains
  and the mount eval was dropped (redo cold, ~300 ms earlier than the old constant); a
  still-pending probe proves the page is stalled and the warm mount is queued behind the same
  congestion — the gate keeps waiting and re-probes (500 ms cadence, 8 s cap) instead of
  piling the redo into the stall. Trace: `warm_eval_gate_keep_waiting` names each wait
  (pipeline silent/degraded, probe count, waited ms); `warm_eval_vanish_redo_cold` now carries
  `gate: "adaptive_probe"`, the decision (`pipeline_alive_eval_lost` / `stall_cap`), probe
  count and waited ms.

- **The warm-mount redo can no longer double-mount the terminal host (the [11.178] race).**
  When the warm-eval liveness gate fires, the redo-cold installer and a late-resuming warm mount
  used to race the same host — last-writer-wins at registration could hand the host to the STALE
  closure. Both mount invoke sites (warm and cold) now stamp a monotonic
  `__yggtermMountAttempt` at invoke time and pass it into the mount body, which aborts a
  superseded instance at entry / host-ready / pre-construct with a `stale_mount_attempt_abort`
  debug instead of registering over the fresh mount (`TERMINAL_MOUNT_FN_VERSION` 1 → 2; the
  first mount after this update reinstalls cold once, then warm resumes as before). The
  companion idea from the same lane — widening the gate deadline 1.0 s → 2.5 s to sit "outside
  the stall tail" — was tried in main and REVERTED the same day: the stall tail is
  load-dependent (debug rig ~0.7 s quiet, >2.5 s loaded; live release under spawn churn ~2.9 s),
  so the widened deadline made every gated spawn pay deadline+redo and regressed spawn-to-paint
  from 2.0–2.3 s to 3.3–4.3 s. The 1.0 s gate + redo stays; the adaptive gate (web-process
  liveness or a trivial-eval pipeline probe before the redo) is the entry's named next step.

- **Closing the row you are looking at stops paying the 3-second teardown tax.**
  Closing the ACTIVE row cost 3111-3594 ms while an inactive row closed in
  469-612 ms — deterministic 5/5 at quiet floors — because every completion
  wake of the remove-session handler queued on the main-thread pump behind the
  dying active surface teardown storm (~1.3 s parked per await boundary; the
  daemon answered in ~130 ms and the PTY was dead by +250 ms — the wait was
  pure wake-chain, filed [11.204] by the ux-speed close-latency lane). The
  close now completes on ONE dedicated worker thread — round trip (the
  [11.154] re-delivery budget intact), redirect sync, teardown settle
  (100→25 ms), remote liveness, verification, and the response file itself —
  so the waiting verb is woken by the worker write, never by the pump, and
  the drain loop keeps serving `server app rows` polls and other verbs while
  the storm runs. The GUI-state apply floats on a small task; snapshot
  applies are sequence-stamped at world-read time so a superseded floating
  apply skips its already-superseded sync instead of resurrecting rows, and
  `server app rows` filters daemon-confirmed removals, answering the
  daemon truth within milliseconds of the removal even while the apply waits.
  Trade, documented in the arm: a verb taken in the window between arm return
  and the daemon answer can leave the sidebar row ghosting until the next
  background merge (self-healing, seconds); the rows verb is exact
  throughout. ([11.204], the ux-speed close-wake-chain lane)

- **The `row-expanded` verb reaches nested remote-folder rows.** A
  `__remote_folder__/<machine><path>` path resolved through the session
  synthesizer's catch-all — the folder is a group, the synthesizer has no
  arm for the prefix, so it minted a Document/Session row and the
  `SetRowExpanded` kind guard refused every one of them ("row is not
  expandable"): 7/7 nested remote-folder paths under a collapsed machine
  root, deterministic, while a hand could click the same expanders and the
  sidebar rendered them as groups — a disclosure a hand can reach and a
  verb cannot is half a feature. The resolver now synthesizes the folder's
  Group row exactly (kind Group, machine-key host label, real folder path)
  before the session synthesizer can shadow it — cheap, no merge rebuild on
  the UI thread — and the synthesized row carries the folder's REAL fold
  state, so open, close and re-open all behave exactly like the hand's
  chevron (a drawn-open shortcut was live-proven to no-op every expand
  request through the setter's state-equality short-circuit). The
  merge-scale A/B this verb was written for stands on its DOM workaround;
  the workaround is retired. ([11.201], the ux-speed row-expanded-reach lane)
- **A serving raise stops rebuilding the sidebar from scratch.** Every raise-path switch re-ran the shell snapshot's search-context memo check, and that check keyed on raw content hashes of EVERY row's preview lines — sip-hashing every block line of every live row just to decide nothing had changed — while the store's `live_sessions()` deep-cloned every row's preview blocks out on every call: perf on the live desktop put the sidebar rebuild complex at ~19% of raise-window GUI CPU (plus a ~16% allocator shadow) on the switch plane whose whole point is feeling instant ([11.180], measured by the raise-perf-capture lane). The preview is now Arc-shared and immutable — every preview write builds a new Arc, so pointer identity IS the content version — and the memo keys on that one pointer-checked stamp (`session_preview_stamp`) instead of the lines; view clones share the pointer instead of copying the blocks. Locks pin both halves: the stamp is stable while an Arc is held and moves on any replacement, and the memo skips on a steady raise yet rebuilds exactly once when a preview is replaced. ([11.180], the ux-speed raise-memo-fix lane)
- **A wedged terminal mount recovers instead of leaving the row permanently blank.** The [11.172/11.173] warm mount path — the ~1 KB version-probed eval that skips re-parsing the ~500 KB mount body — can WEDGE on a fresh spawn: the eval is created and never executes (no first `js_debug`, no `js_ready`, the eval future never settles) while the same document still answers the version probe, and the startup-restore recover loop re-mounted with the warm path every ~5 s, re-wedging until the recovery streak capped and the row stayed a lone cursor with no prompt, indefinitely ([11.176], intermittent and mostly-broken on current main — the daemon side is healthy throughout: the prompt bytes are read and the daemon screen holds the content). A stall now costs the warm path its privilege for that session: once the recovery streak is positive, re-mounts take the cold installer (the only path that ever shipped before [11.172]) until a Ready resets the streak — first attempts keep the warm fast path. Isolation-rig proven (spawn ×3): unfixed 1/3 painted with 2 permanent blanks; fixed 3/3 painted, the trace showing the expected warm-stall → recover → cold-install → first_frame ladder. ([11.176], the ux-speed spawn-screen-fix lane)
- **The spawn probe now measures screen content, not marker silence — and catches a blank first screen by assertion.** A spawned row's honest paint end is the daemon screen holding nonblank content; the `xterm_paint` marker family does not answer idle-shell spawns (first_frame is write-scoped, settle has not fired on a spawn since the [11.171] marker rework), so `uxprobe --actions spawn` waited its full timeout for markers that never fire and recorded a null paint leg on healthy spawns — and would have called the blank-first-screen defect class ([11.176]: the daemon reads the prompt bytes but the screen buffer never fills, intermittent on current main) an unmeasured null instead of a failure. The spawn action now polls `terminal read-buffer` (content- and session-addressed) as the paint truth — `spawn_to_paint_ms` is the verb→content leg, `content_first_ms`/`nonblank_line_count` carry the readout — keeps the ytrace milestone ladder as a capped diagnostic, and asserts "no screen content … (blank first screen?)" when a live row shows neither. First numbers on the working daemon (7227be34aabc): verb→daemon ~350 ms, mount ~500-650 ms, prompt on screen in ~1-6 s warm. ([11.176] instrument, the ux-speed spawn-ladder lane)
- **The forced-reveal verdict now carries its evidence.** `reveal_forced_incomplete` — the event that fires when a mount's client surface is near-blank and the reconcile force-writes the daemon's authoritative screen (measured on the live host: 208 forced verdicts vs 112 clean reveals in a 31-hour window, 97% at 0-2 client rows) — recorded only the client's own row count and a byte length, so a legitimately short screen (an idle/scratch row's bare prompt) was indistinguishable from a genuinely lost client frame, the blank-flash class the UX-speed bar bans. The daemon's authoritative row count rides the event now, plus the defer-chain age (how long the wrong frame stood) and the deadline flag, so the founding assumption of the quiet gate ("client near-empty ⇒ daemon near-empty") is measurable straight off the trace: daemon ≥3 rows while the client showed <3 is a lost frame; below that, the forced write was the right call on a short screen. The probe's switch action reads both counts and names the lost-frame case in its accuracy report. ([11.174], the ux-speed reveal-keying lane)
- **The warm mount eval actually engages.** The version gate that decides warm-vs-cold for the ~500 KB mount-body eval used a script shape whose value the eval bridge drops (a bare expression, then an IIFE — both cross as null), so every mount on the live build silently stayed cold and re-parsed the whole body (~513 ms on the web process' main thread); the preview find-pill's match label was emptied by the same shape bug. Both gates now cross via the bridge's only value-carrying shape (a top-level `return`), with behavioral locks pinning the contract. ([11.173])
- **The felt switch raises its retained surface instead of remounting it.** A switch to a row whose terminal host was already mounted, Ready, and daemon-owned still re-ran the full bootstrap: the xterm surface was re-initialized behind the mount eval's ~0.9 s wait — p50 1.34 s click-to-first-glyph for the most frequent UX action ([11.172], measured by the switch-paint-marker lane's probe on the live desktop). The reveal raise now serves such a switch as what the premount keep-set always promised: a CSS reveal of the retained canvas (whose BackgroundTrickle reads kept it current while hidden) — the bootstrap candidate is swallowed before any lease or mount task exists, the open attempt latches Ready through the same latch the mount's attach path uses (driving the HOT/COLD switch-gate histogram), `terminal_mount/reveal_served` names the raise in the trace, and a deliberately tiny stamp script emits `xterm_paint/reveal` (visibility geometry + buffer content, NO xterm construction) as the raise's paint-truth end — the mount chain's first_frame/settle correctly never fire on a raise, and the probe's switch action accepts both end families. First mounts, never-ready hosts, dead runtimes, and transport-degraded surfaces take the bootstrap path unchanged (locked). ([11.172], the ux-speed switch-raise-retained lane)
- **A terminal mount stops re-parsing half a megabyte of JavaScript.** Every mount that still evals the mount script (first spawns, fault recovery, epoch bumps — the reveal raise above removed the eval from retained reveals) re-evaluated the whole ~500 KB rendered script — ~500 KB of rendered JS whose text differs per call (host id, theme and flags are interpolated in) — whose text differs per call (host id, theme and flags are interpolated in), so the web process re-PARSED it on its main thread every time: the ui/block witness brackets a ~513 ms stall from eval dispatch to the eval's first statement (measured live 2026-09-27 on a build with the remount still in place), while the surface construction that parse was waiting in front of takes ~3 ms. The mount body is now installed once per document as a version-keyed `window.__yggtermMountFn`; every later mount evals a ~1 KB warm script that sets fresh per-mount parameters (one JSON object the body snapshots at entry, so overlapping mounts cannot cross parameters) and invokes it. A version probe gates the warm path — a page without the fn (first mount, reload, or a version mismatch after a body change) reinstalls cold with exactly the old behavior, and both eval shapes take their parameters from the same builder so they cannot drift. ([11.172] leg 1, the ux-speed switch-raise lane)
(terminal mount: install the mount body once per document, invoke it via a ~1KB version-probed warm eval ([11.172] leg 1))
- **The felt switch is measurable end to end.** A row-to-row switch between already-mounted rows emitted the activation and then went silent — no reveal ever reports on that path (the reveal family covers only first-reveal-after-boot), so the most frequent UX action had a begin and no end and activation-to-paint was unmeasurable ([11.171]). The measured truth: the switch REMOUNTS the surface, and the mount-to-paint chain was already reporting it — but its records carried only host_id, which no activation can be paired with. The paint chain now self-identifies its session (xterm_paint mount_open, the first_frame span and settle each carry session_path), and the ux-speed probe's switch action pairs activation - mount - first_frame - settle by host_id else session_path — never by time-proximity alone — asserting paint truth per click (rows painted, settle coverage); terminal_mount/reveal_forced_incomplete is the honest incomplete end. First honest numbers via the host_id bridge (n=6, clean window): click - activation ~200-380 ms wall, first glyph 1.3-2.0 s, settled 2.1-2.8 s — the dominant leg is the remount's JS wait, the next felt-switch target. ([11.171], the ux-speed switch-paint-marker lane)
- **Chords are identifiable in the trace plane, and close-all is probeable.** The input-latency chain's `input/keystroke` event carries shape only (bytes/chars/control) by law — so a chord (alt tap, accelerator, claimed shell chord, dialog key) was unidentifiable in the trace plane and chorded bulk actions (the alt,E,O close-all) were unmeasurable end to end ([11.113] gap 3, open since 2026-09-14). Every keytip-bridge message now emits `shell/ui/chord` at its one Rust terminus with face + identity — `tap`, `accel` (full mods+key), claimed `chord` id, `page_menu_item`, `modal_key`, `menu_key`, `follow_modal`, `walk_key` — plus the overlay/modal state at receive time; form field values are never carried and the derive face reports a count only. The bridge never sees PTY typing (invariant 7), so identity is content-safe by construction. The ux-speed probe gains a `closeall` action: the Live Sessions group row's real menu → Close All… → bulk confirm dialog timed as menu-open / click-to-mount / the in-app `modal_open_requested{bulk:true}` → `modal/shown` pair, CANCELLED with a survivors assert (every pre-existing session must survive a cancelled close-all); a chord leg drives the real alt-tap bridge for tap→overlay→row-menu walls and asserts the `ui/chord` faces; the confirm leg refuses unless every live session on screen is a probe scratch row — close-all closes ALL live sessions, so on any real desktop the probe says so instead of firing. ([11.113] chord half + close-all, the ux-speed chord-close-all lane)
- **Context menus are measurable end to end.** The trace plane saw a menu open and nothing else — no close, no item activation — so a menu's lifetime and its click→effect latency were unmeasurable, and the terminal right-click probe refused instantly with `terminal_host_dom_missing` whenever the row's viewport surface was lazily unmounted (3/3 on 2026-09-14), blind on exactly the rows it was asked to measure. The menu event family now has all three halves: `context_menu_open` (existing), `context_menu_close` (with `open_ms`, emitted only when a menu was actually open) and `context_menu_activate` (fired from the dispatch choke points only — page turns and disabled items never emit). The probe now waits a bounded 3 s for the surface, reports `host_wait_ms` and `menu_wait_ms` (right-click → menu observed in DOM), and the ux-speed probe's `menu` action asserts against the probe's real payload — its old accuracy check read a field that never existed on the reply, so every "pass" proved nothing. ([11.113] menu half, the ux-speed context-menu lane)
- **Synthetic pointer drags now land their drops.** The `server app pointer` verb's `move` dispatched every mid-gesture mouse-move with `buttons: 0` — a real mouse's moves carry the held buttons — so automation driving a press..move..release drag through separate verbs (the ux-speed felt driver among them) never satisfied the held-button move gates: the pending drag stayed unpromoted until the release's own transition, the drag "began" at the release point (live trace: begin 157 ms before end), zero hover targets were ever set, and every drop ended `tree_drop_ignored {no_drag_hover_target}`. Moves now carry the pointer's persisted held-button state; the felt path's begin fires at the threshold crossing, hovers resolve, drops land. ([11.130], the ux-speed felt-drop-accuracy lane)
- **A closed agent row stays closed even while its CLI keeps running.** The daemon owns (or spawns) the CLI's serve process, and the owned-runtime recovery sweep re-birthed a row for every session that process still held — so an opencode row the user closed came back on an ~11-minute timer (measured: the same tombstoned session re-born at 15:33:19 and 15:44:42), and each rebirth erased the close from the deny-list. The handover adoption walk did the same with a predecessor's rows. Both doors now ask the tombstone plane before any row lands: a close sticks even when the runtime legitimately lives on, while a deliberate re-open still re-opens and clears the memory as before. ([11.135], the trace-fixing campaign)
- **Devin rows are measurable by the daemon: the 11.6.12 CLI went from registered-unmeasured to fully measured against the real binary.** The registration's contracts were docs-sourced guesses and the store was a declared unknown; the devin-battery suite (8/8 twice live on 3000.10.27, the only fleet install, auth live) measured the truth and the descriptor now carries it: the trust gate is declared from its own rows (`Do you trust the authors of this directory?` → `Yes, trust`/`No, exit`, durable in `~/.local/share/devin/cli/trusted_workspaces.json`; print mode refuses an untrusted workspace by name), the composer glyph is `❭` U+276D (the registered `❯` was a placeholder one codepoint off), working is keyed on the live `Thinking · <N>s (esc twice to interrupt)` line, and the store is ONE SQLite db (`~/.local/share/devin/cli/sessions.db`: word-word slug ids, eager first-prompt titles, rows only for completed turns — the durable-startpage scan, the title reader, the membership probe, the newest-session-for-directory arm and the remote title probe all read it). `--permission-mode` is measured as `auto`/`accept-edits`/`smart`/`dangerous` with the four tiers shipped as presets — the registered `normal|dangerous|bypass` spellings do not exist on the binary. (11.6.12, the 3.3.0 CLI-integration family)
- **A closed row stays closed across restarts, even when the persisted state file has gone stale.** The shared `server-state.json` has several writers (the update-restart snapshot write, GUI-relaunch restores, routine persists on the serving daemon), so the file can hold rows the user closed after a given writer's view froze — and restore was the one admission path such a row could still slip through: it re-added whatever the file held, without asking the tombstone plane that every import asks, and the resurrected row then cleared its own tombstone on re-entry, eroding the deny-list. Measured on the GUI host 2026-09-15: six opencode rows the owner had deleted twice resurrected at every relaunch, the tombstone count going backwards (108→103) — the felt "my row setup is nuked to an old form on every restart". Cold restore now asks the same read-only plane once per batch before any row lands, skips the closed rows, and counts the vetoes in the restore span; the writer-law half (a stale writer can still drop NEW rows from the file) is filed as [11.134]. ([11.133], the trace-fixing campaign)
- **Dragging no longer re-renders the whole desktop every 8px.** The drag ghost's live position rode the one big ShellState signal: the pointer-move handlers wrote it through a full-state write per 8px of travel, and since the entire shell is one dioxus signal, every step re-rendered the whole `app` component — measured during real felt drags at 2-11 app renders per ~2.5s window with per-render max spikes of 157-223 ms, a cost that scales with the sidebar the ghost merely crosses. The ghost's position now lives in its own small signal, written by the same move stream and read by the two ghost leaf components alone (the cwd-tree ghost and the row-list ghost, the latter now its own leaf), so a pointer step re-renders the ghost and nothing else; the shell renders only at the drag's real edges — press, begin, a hover-target change, the drop. The state layer reports the begin transition so the ghost is born at the begin point and retired at release, escape, or clear — never painted at a stale position. ([11.129], the ux-speed drag-felt lane)
- **Dragging a row starts instantly and tracks the pointer again — the felt drag path no longer pays a sidebar merge per pointer event.** Two mouse-side defects the drag-cold fix ([11.125]) had left standing: every mouse-move a pressed row received before crossing the 6px drag threshold ran the full selection-expansion crawl (up to eight ~220 ms sidebar merges at the live tree's 855 paths / 2583 rows) just to re-find a row the mousedown had already handed the gesture, and the threshold was checked only AFTER that crawl — so the UI thread stalled exactly at gesture start and the drag engaged visibly late ("slow to start"). And every accepted hover step during a live drag rebuilt the entire merged sidebar list to answer one drop-target question — dozens of full merges per second while dragging, each on the UI thread, the drop indicator and ghost card visibly trailing the pointer ("laggy"). The pending drag now carries its row from arm time and checks the threshold first — pure math, zero row-list work per move at any tree size — and the merged rows are cached for the lifetime of ONE drag: filled on the first hover, reused for every hover after, retired with the gesture, so a drag resolves its drops against the same snapshot the user is looking at. A regression lock pins both halves (no row-list resolution in the move path; one merge per drag, proven by pointer identity). ([11.129], [11.129], the ux-speed drag-feel lane; the whole-shell-render-per-pointer-write residual is filed open as [11.129])
- **The hourly roll goes live on direct-channel hosts instead of being a dead write they never execute.** A host whose live stack runs the direct install (~/.local/share/yggterm/direct) never read a byte of the managed layout every deploy wrote — the roll printed four green copies and claimed "deployed" while landed fixes sat executed-never on disk, GUI convergence restarts only on a version-string bump, and the restart verb derived its pending update from an install-state the deploy never touched (preferred == current -> None): measured 2026-09-15 with three landed UX fixes stranded on the GUI host. The deploy now adopts the channel in its own shape per host — a newer version stages versions/<v>/ and flips the install-state; a same-version rebuild stages builds/<commit>/ and flips only active_executable, a path outside versions/ that makes no version claim, so the record's word stands and the pending update becomes visible to the guarded restart doors (the flip is one-shot by construction — preferred == current once adopted — the property the 2026-09-04 same-version convergence loop demands of anything that may restart a GUI on a rebuild). The deploy then fires the restart door unforced: the agent-lease guard can still defer it, and a deferral is reported as staged/deferred, never green. The install census also stops classifying the direct root as a sandbox, so the one GUI running the install is no longer invisible to the stale-GUI warning on exactly the host this defect is about. Follow-up, same day: a SUPERVISED stack (launched with YGGTERM_DIRECT_INSTALL_ROOT elsewhere — both live planes on the GUI host were pinned to ~/.yggterm) reads a shadow install-state the flip never touched, so the deploy now discovers pins from the live processes' own environment and flips those files too; the pinned shadow was the entire reason a manual restart still landed on the old build. ([11.121], [11.122], the ux-speed ship path)
- **The first drag of a batch no longer stalls the desktop eleven seconds.** A row-naming app-control verb (drag begin, menu, describe, close, group) that named a session the daemon already knew but the rendered sidebar had not promoted yet fell through `resolve_app_control_row`'s snapshot miss into the full expansion rebuild — seven iterative `search_expanded_paths` passes (trace: expanded_path_count growing 108→285), each re-merging the whole sidebar and pulling remote machine projections, all on the UI thread. Measured live 2026-09-15: the app's own block instrument recorded a 10 532 ms UI-thread stall ending exactly at `tree_drag_begin`, and the cold begin verb answered in 11.0-11.2 s twice while warm iterations of the same batch took ~0.5 s. The live-session synthesis that rebuild path already ended on now answers BEFORE the rebuild runs, so a not-yet-promoted session resolves in-memory; the rebuild stays the fallback for what synthesis cannot answer (groups, documents, stored-but-not-live rows). (The [11.114] cold-drag arm, ux-speed campaign)
- **zcode-tui's screen table tells the truth about its own release, so a degraded row can say Working again.** The [11.111] fill: the descriptor's working needles (`streaming…`, `● running`) and `○ idle` were measured on an earlier 0.5.x and never draw on 0.5.9 — a zcode-tui row whose NativeAnnounce went stale fell back to a screen matcher that could never answer Working. The declared table now matches the measured 0.5.9 chrome (`working · working…` status line, the `esc cancel · enter send` footer swap, `○ idle` dropped), and the §9 suite asserts declared==observed through a real pty. The suite itself got honest under concurrency: the rollout-store probe selects the drive's own file by new-name + sentinel-in-content instead of mtime recency (any sibling live zcode session — including the seat running the battery — bumps its own rollout's mtime, and an idle sibling's pruned jsonl can be reborn mid-poll), and the resume probe polls for the rederived conversation instead of sleeping a fixed 4.5 s that host load can outlast. ([11.111], the 3.3.0 CLI-integration family)
- **Rows that will never host an app stop asking about it every minute — the background churn that kept the UI thread stalling is cut ~7x at steady state.** The app-surface restore tick backs off a never-declaring row to one ask a minute and leaves it there forever; on a real desktop that was 28 paths (plain shells, dead remote sessions) × one ask a minute each — 852 absent asks in 45 idle minutes measured on the GUI host 2026-09-15, each fanning a batch verdict, a trace line and render work beside (the render-cause stream named the chain at ~7.6 renders/min). After eight consecutive absent asks (~4.3 minutes — about fifty times the five-second lateness the schedule was built for) the row settles to a ten-minute ceiling; a genuine handover still restarts the fast asks from the base interval, and a client restart resets the ledger entirely. (The [11.87] switch-storm remainder, ux-speed campaign)
- **The probe battery's zcode-tui suite is the measured §9 reference now, and it caught main's own descriptor drifting off main's own release.** The suite was a skeleton waiting for needles; it is now six green probes driving a real origin/main zcode-tui 0.5.9 through a real pty — first paint and settled idle chrome, the composer caret U+258F byte-exact at rest and while typing, a real turn with working-state sampling, the `.zcode/cli/rollout/model-io-sess_<uuid>.jsonl` store law (born lazily at the first model-io write, not at launch), `--resume` rederiving the conversation after a kill, and the panic falsifier. The measurement also falsifies the descriptor's screen table against today's binary: `streaming…` and `● running` never draw on 0.5.9 (the working state reads `working · working…` in the status line plus an `esc cancel · enter send` footer swap), and `○ idle` is gone — filed as [11.111] with the fill data, so a stale-announce row degrading to the screen matcher can finally say Working again once the zcode-tui seat lands it. ([11.111], the 3.3.0 CLI-integration family)
- **A kimi row's typed-but-unsent draft is visible to the daemon again.** Kimi 1.50 draws no composer glyph — its composer is the labeled rule region `── input ──` — and the draft guard anchored on the glyph alone, so every kimi row answered "cannot say" and the daemon could never see a half-typed sentence in one: a wake or programmatic send could type straight over the owner's own words. The draft guard grew the region arm the readiness gate already has (glyph-first per row, label-fallback anchor; the rows between the label and the chrome floor are the composer), measured live first with a type-without-send battery probe (6/6 green): kimi paints the draft on the rows directly below the label. The grid reading is what clears an adopted row's clean composer after a handover — the keystroke reconstruction is rebuilt from zero at every handover, so the grid is the only witness left — while the owning runtime's sticky arm still dominates after typing, by design. (11.6.6 follow-up, the 3.3.0 CLI-integration family)
- **kimi's fleet transcript table, titling law and title-probe gate agree with the registry again — main's yggterm-core suite is green for every CLI.** The 11.6.6-a landing moved the registry to kimi 1.50's real store (`.kimi/sessions/*/*/wire.jsonl`, md5-of-cwd buckets, bare-uuid session dirs) but left three consumers behind: the fleet `cli-stores.json` still pointed at the dead 0.27-era `.kimi-code`/state.json glob (now re-verified against a live store — the real session id substitutes into the template and matches its wire.jsonl exactly), the owner titling law's gate still demanded `Store` for a store that provably holds no title key (kimi is the one measured `Generated` exception, recorded in the test instead of being deleted), and kimi still shipped a remote title probe with no local reader — the exact drift its own gate test refuses. ([11.104])
- **ynpm converges the dev and npm channels instead of leaving one bin name answering two versions.** A dev install (local or fleet-imported) that is strictly newer than the npm-channel entry owning the same-named link in the integrated cli dir now repoints that link at the dev publication and says so, an explicit npm install that would leave a newer dev build shadowed now names the divergence instead of exiting silently, and `ynpm check` reads a converged link as converged rather than DRIFT. The 2026-09-14 morning: `ynpm dev` pushed zcode-tui 0.6.4 to all three fleet hosts correctly, yet two of them kept answering 0.5.7 through the stale npm-channel link (one host had been healed by hand a day earlier, the others not), and two `ynpm install` runs "completed" at 0.5.7 in silence while the dev channel served 0.6.4 — read as "the fleet install did not happen". ([11.110])
- **OpenCode's session rows no longer blink with a turn, and the sidebar knows which session the TUI is rendering even when nothing is running.** The tab mirror derived "which sessions exist" from the service's active-set endpoint — which is actually the WORKING set (sessions with an in-flight execution, empty whenever no turn runs, by the server's own design): rows spawned when a prompt landed and retired when it settled, the anchor's "Viewing" signal emptied on every quiet tick, and the anchor's identity could sit on its birth uuid — the phantom-resume class — while a real TUI rendered a real session. The mirror's universe is now the service's store list (turn recency orders it; a session leaves the sidebar when the store deletes it, not when a turn ends), the working set rides it as a per-session status, and viewing truth — which session the window is LOOKING at — comes from the surface the TUI actually writes, its own `OC | <title>` window title, with the service's viewed stream kept ahead of it for builds that have a writer. The service-side focus verb works too: it now posts the `{"idle": <epoch-ms>}` body the installed build requires (the old empty body was a guaranteed 400). ([11.6.3-a], [11.6.3-b], the 3.3.0 CLI-integration family)

- **muse rows are visible to the daemon again on Muse Code 1.2.1.** The descriptor's screen facts were measured on an August binary and the CLI has moved twice since: the declared composer glyph `⟩` is gone from today's screens (byte-exact re-measure: `❯` U+276F only), so the readiness probe never found the composer and every muse row sat `consuming_input: false` with deliveries timing out; two of three working needles (`working...`, `thinking...`, `esc to cancel`) never appear either, and the startup trust gate (`Do you trust this workspace?`) was undeclared entirely, so a row parked on it read as idle while typed input went nowhere. All of it re-measured on the live 1.2.1 before the edit (the binary had drifted past the queued fix's 1.1.1 baseline) — working is now keyed on the one live discriminator (`esc to interrupt`, the `◇ … · esc to interrupt` turn line; the persistent `◆` tool-event lines were measured and deliberately NOT adopted, they outlive the turn and would read working forever), the trust gate is declared from its own rows, and `muse resume <uuid>` is re-proven end-to-end (`resumed session <uuid>` banner, transcript rederives). (11.6.5, the 3.3.0 CLI-integration family)

- **Agent rows no longer pin their daemon forever, and a re-bound session reads its own store.** The progressive-migration release gate reads transcript freshness per CLI — but only codex, claude and opencode had readers, so every agy, muse, kimi, qwen, grok, pi and codex-litellm row answered "cannot say" and blocked its daemon's retirement forever: dev cycled four-plus daemon generations in one night, each lingering on the same blocked rows. Every registered CLI now has a recency arm reading the store its descriptor measured (agy's per-conversation sqlite, the session-directory layouts of grok/kimi/muse, qwen's and zcode-tui's named transcripts, both of pi's glob shapes), and the gate asks with the session id the identity chore actually bound — the agy row keyed `280cebaf…` has a store that only ever knew `04a3b380…`, so the right id, not the birth-id suffix, is what gets asked. A store that cannot answer still blocks; nothing widened but the ability to say "idle". ([11.100], the 3.3.0 CLI-integration family)

- **The row context menu says "Open App Here" now.** The app-launch submenu wore the internal platform name — "Open libyggterm App Here" on a session row and "Open libyggterm App" in the workspace tree. Both now read "Open App Here" / "Open App", parallel with "Open Terminal Here" and "Open Session Here"; the submenu contents (the per-app entries) are unchanged.
- **A ychrome picker on a remote row now lists the row's own machine's browser profiles.** The GUI's native profile-picker card enumerated the GUI host's web-profile jars for every session — a dev row's picker showed the GUI host's whole list and none of dev's (the felt "ychrome always opens on the GUI host"). The app's picker control server serves `/profiles` from the session host and the card fetches it through the egress-resolved control endpoint, falling back to local enumeration only when the fetch cannot answer. Live-proven 2026-09-12: a dev session's card draws dev's 57 profiles verbatim.
- **A remote shell row survives a daemon restart again, and an app riding it can no longer outlive its row.** The ssh birth sites key remote shells `live::<uuid>`, and `live::` is also the local-runtime key scheme — so the persist gate's local kind whitelist (Shell/agent only) captured every SshShell row and persist-dropped it on every pass: the row was erased at the next daemon restart while nothing closed its process tree, and an app running in it (ychrome with media playing) kept going with no row anywhere — six such rows measured across one evening on the GUI host, the owner hearing a dropped row's YouTube long after the row was gone. The persist gate now classifies SshShell rows by their TARGET before any key-scheme arm — the same answer the restore gate already gave the same row — so a remote shell row rides every persist and a loopback one stays local. The ghost-audio orphan (a backgrounded web surface whose session was erased keeps playing; the background hold never asks whether the session still exists) is filed as the open half of [11.98].
- **A retiring daemon no longer lingers forever holding duplicate terminals the successor already owns.** The handover sweep treated one specific refusal as a retriable failure: when the successor answered "I already run a live PTY for this session" (its own re-spawned copy, a different live child), the retiring daemon kept its redundant duplicate and asked again every minute — measured: eleven refusals across ten minutes, the retire never converging, a predecessor alive 19+ minutes past its own retirement holding five remote rows and the successor itself. The sweep now recognizes that refusal as permanent: the duplicate is torn down, the seat counts as drained, and the daemon's hands empty so it can retire and its sockets die with it.
- **A session served by a lingering old daemon opens instantly again, and the wait that cannot end now says so.** A same-label deploy rotation unlinks the predecessor daemon's socket path while progressive migration keeps it alive for hours owning rows nobody can dial — the owner's re-open of such a session burned the full 120 s resume deadline twice against a banner ("already running under yggterm … Waiting 84s so far") for a session that was healthy one bridge away. The predecessor now binds its own `server-<ver>-linger-<pid>.sock` the moment it detects a real successor bind at its name, the status probe discovers it, the bridge-owner matcher classifies it stale (bridge now, hot-update behind it), and the socket sweep reaps it a day after its pid dies. And when a resume's holder is provably a live yggterm daemon's row, the wait answers NAMED after a 15 s grace — which daemon serves the session, and that waiting cannot attach — instead of an anonymous 120 s wall. [11.97] (the 3.3.0 attach-SLA, 11.6.0 family)
- **kimi's store integration works again, and grok no longer reads idle mid-turn.** Two measured fills from the 3.3.0 CLI-integration family. kimi 1.50.0 moved its store BACK to `~/.kimi` — md5-of-cwd buckets, bare-uuid session dirs, no `state.json` — dead-ending the 2026-08-30 fix; the glob now anchors on `wire.jsonl`, the reader recovers the cwd from the session's own embedded system prompt (the bucket md5 verified against real bucket names), and kimi is `Generated`-titled again because the 1.50 store provably holds no title — the store-authority declaration had the live half refusing to generate over a store with nothing in it, so rows wore their birth titles forever. grok 1.0.24's declared working needles never appear on screen (measured false-IDLE-while-working, the dangerous direction for the hot-restart gate): the descriptor now carries the measured spinner line (`waiting for response`, `[stop]`), the `Ctrl+c:cancel` footer swap, and the `Ctrl+b:send to bg` background-agent hint, plus the live `active_sessions.json` tenancy registry documented where the rebind chain names it. kimi's glyphless composer (`── input ──` region) is filed as [11.6.6-b] — the readiness gate needs a second composer shape, not a fabricated glyph. (11.6.6 + 11.6.8, wave-2 batch fill seat)
- **One stalled remote machine can no longer freeze the whole daemon, and a daemon can no longer stay a version behind its own app.** The guihost outage of 2026-09-11 (the host's yggterm went fully dark — nothing launched, `server status` hung, the canonical socket held 3,100+ queued connections and answered none of them) measured out as a convoy of three defects, all fixed. The remote-bootstrap upload wrote its ~26 MB payload with no deadline; when a network dies behind an established ssh session the write blocks forever, and the blocked thread held the per-target resolve lock, the terminal-launch funnel held the GLOBAL runtime lock while waiting on it, and the accept loop's idle-shutdown check blocked on that same lock — so accepting connections itself froze and every client operation queued into the void. The upload is now bounded (300 s, child killed on expiry, the failure named instead of eternal), the accept loop's idle check uses `try_lock` and skips when the daemon is busy (accepting never waits behind the runtime lock again), the hot-restart successor executable can no longer be a DOWNGRADE (the direct channel's install-state.json had silently frozen at 3.2.105 through the outage while 3.2.111 was deployed, so every rotation respawned the old version — the daemon now refuses any hot-restart target older than itself), the remote-bootstrap upload prefers the RUNNING binary and its adjacent companion over the install registry (the binary you upload is the binary you are), and the host-panic watcher's tmpfs walk no longer crosses filesystems (one dead FUSE mount under the runtime dir parked it in `opendir` forever — du -x law). [11.101], [11.102], [11.103]
- **Agent-CLI provisioning now prefers the ynpm dev channel.** A machine that holds a locally built ynpm dev generation of a CLI (\`ynpm install --dev\`) was still being served the older registry build by the managed-CLI sweep — the dev-channel consult existed only on an unmerged lane, so dev builds silently lost to the registry on every row spawn (measured 2026-09-10: zcode-tui 0.6.0 installed via ynpm while every spawned row kept booting the 0.5.7 registry slot, and the legacy rolling \`dev/\` generation would have shadowed newer timestamped ones). The install plane now consults ynpm state first: a dev marker for the slug resolves the NEWEST dev generation (timestamped \`dev-*\` or legacy flat layouts) and stages it in place of the registry download, naming \`channel: ynpm-dev\` in the install report; anything missing or foreign-shaped degrades to the registry path exactly as before.
- **The descriptor schema is versioned at v2, and every CLI now answers the five integration capabilities — or names its gap.** The stone spec's schema-v2 increment is contract-first: the 35 descriptor fields stay untouched, and a new `descriptor_v2` module owns what was missing — the per-CLI rebind resolution chains as declared precedence data (announce → env marker → argv → fd-lock → store → server; array order = resolution order), THE phase enum the announce wire now parses into (one encoding for the hot-restart gate, the sidebar dot and a first-party TUI's announce frames, with a drift lock so the wire's string table and the enum can never disagree), a single screen classifier composing the per-state phrase tables in a documented precedence (startup gate, then question picker, then limit-wait, then working, then idle — the most dangerous misread first; an unmeasured CLI answers "no opinion" instead of a guessed quiet), and the per-CLI PTY-handoff support table. A table-driven test walks every registered CLI asserting all five capabilities are answered or declared-missing — the completeness gate the wave-2 per-CLI seats fill against. (11.6.0, spec §2/§9)
- **A programmatic send into a row parked on a first-run modal is now refused by name instead of vanishing into the modal.** agy's workspace-trust prompt ("Do you trust the contents of this project?") sat invisible to the daemon - the descriptor declared no startup gate, the sidebar read idle, and bytes typed into the picker were discarded while the trailing Enter silently confirmed trust (measured on agy 1.2.0: a lost turn never reached the CLI's input loop, and the folder landed in agy's trusted-workspaces as a side effect). The gate phrase is now declared from a measured screen, the daemon's guarded write path refuses programmatic sends against the row's OWN descriptor gate (a human's keystrokes still reach the picker), the send aborts its remaining lines on refusal - the Enter is exactly what would answer the gate - and the send answers accepted:false with the named reason instead of a success that lied. agy's command-permission picker is likewise declared so a question no longer has to masquerade as working. [11.94] (11.6.4, wave-1 seat C)
- **zcode-tui now announces itself — the first NativeAnnounce CLI.** A zcode-tui row no longer has its working state scraped off its screen: the TUI knows its session id and its turn lifecycle in-process and emits both as OSC 7717 announce frames (identity + phase: Working / Idle / QuestionPrompt / LimitWait / StartupGate) on every change plus a heartbeat. The daemon lifts the frames off the PTY it already owns, keeps the latest per row, and — while fresh — lets the announce outrank the screen-phrase matcher in BOTH directions when gating updates and lighting the sidebar dot; a stale announce (a TUI silent for 20 s) degrades to the old matcher. Pure-7717 heartbeats never count as session activity, so they cannot hold a daemon against retirement. (11.6.11, wave-1 seat B)
- **Reattach after a daemon swap no longer pays the /proc discovery tax when the daemon already knows the answer.** The handoff sweep now writes a witnessed ownership ledger (`~/.yggterm/ownership-ledger.json`): every row whose PTY crossed to the successor and was seated is recorded as `adopted { by_pid }` straight from the handoff ack, and a resume for such a session reads the ledger first and binds with zero discovery — no blind `/proc` scans, no 3-second poll iterations, no "already active outside Yggterm … waiting" banner (the felt 12-second codex wait). The consult sits BEFORE the saved-session gate, because a self-minting CLI is asked about yggterm's row id, which its store has never heard of — exactly the rows the ledger can vouch for. The `died_with_me` disposition (a holder that dies by design with its daemon; resume straight from the store id) is typed, served and consumed with the same shape, so every CLI's reattach path is ledger-first and only a ledger with nothing true to say falls back to the scan-and-banner behaviour. Stale records cannot lie: an adoption dies with its adopter's pid, a death sentence expires in minutes, and whoever a record satisfies clears it. Measured live on dev (isolated home, real handoff rotation): `AllMoved { moved: 1 }` → `reattach_ledger_written` → the predecessor exited clean with the row alive on the successor. Part of 11.6.0 (the 3.3.0 CLI-integration family, spec §4).
- **A daemon update no longer force-swaps through a working session, and the working signal that gates updates is per-CLI.** The hot-restart gate read "working" by matching EVERY registered CLI's footer phrases against ANY row's screen — a shell whose screen quoted an agent footer, or a row idling at a prompt that mentioned another CLI's wording, counted as a live turn — and a genuinely working turn was force-interrupted after 30 minutes with only a `continue` injected to soften it (measured the morning of the fix: a rotation released 2 of 4 sessions, left the old daemon unreachable while holding 9 PTY masters, and landed two codex rows on the twin-writer "open in another app" screen, which no `continue` repairs). The gate now asks each session by ITS OWN CLI's phrases (plain shells by their foreground job, app rows exempt), and a working session is deadline-exempt: its old daemon keeps serving it and the update lands when things go quiet. Spec sections 3.1, 5.1 and 11-13 written; per-CLI phrase-table audit filed as [11.93]. [11.92]
- **A daemon held back from an update for a day now tells you, by name.** With working turns no longer interruptible, a long-lived hold is legitimate — and silent. After 24 hours of continuous deferral the daemon raises a desktop notification naming the session rows holding it and why (`stale_daemon_update_held_24h` in the trace), repeats daily, and resets its clock when the hold clears — so "what yggterm understands" is something you can see without grepping a trace.
- **A working agent row no longer manufactures a fake "ghost" verdict every 3 seconds.** Control-only output (a CLI's spinner frames, cursor show/hide) is forwarded to your terminal but deliberately withheld from the daemon's authoritative screen model — so the ghost detector, which compares your viewport against that model at every settle, could never agree while a row was working: one codex row measured 501 out of 501 probes mismatched, each one a UI-thread dispatch, for hours — the felt row/modal lag on a busy desktop. The detector now knows which drains carried only control-only bytes and declines to pair them (counted on the mount, silent on the trace plane), and a mismatch that has already fired three times against an unchanged daemon frame backs off from once a second to once per 30 seconds, labelled as throttled so it can't be mistaken for healed. A real ghost — a mismatch on a settle that applied real bytes — still announces at full cadence.
- **Switching rows no longer re-asks the daemon about every quiet row at full speed, and the ask sits out while a row is attaching.** The surface-restore poll backs off per row — 2.5 s doubling to one ask per minute — but its schedule restarted whenever a row's runtime id read as unknown in a snapshot (a remote or preserved runtime the reporter cannot always see), so on a busy desktop the ask never climbed past the base window: one client measured 1,230 absent-declare asks in 8.5 minutes, 59-68 per never-declaring row where the design promises about 8. Only a known-different runtime id now restarts a row's schedule; an unreadable one keeps it. The poll also skips its tick while the row you are opening is mid-attach, so a switch no longer shares the UI's attention with a batch daemon round trip. Part of [11.87]: the same night's kernel witness attributes the big switch freezes to swap-in on a memory-pressured desktop (hundreds of major faults per freeze), which re-ranks the remaining work toward the memory-footprint bound.
- **A pending same-version handoff is now visible in `server status`.** Three deploys landed inside the 30-minute same-version handoff cooldown and the fleet had no way to see that a rotation was designed-in rather than stuck — the deferral lived only in the poll thread. The daemon status now carries the remaining cooldown, so an agent (or the owner) reads "retire in N ms" instead of guessing whether the daemon is wedged.

- **Slow-reveal notifications no longer blame reveals you never waited on.** An open-reveal attempt left behind by a click can sit for hours while you work in other rows — the ready-proof only latches when you return — and the completion then reported the whole wall time as a slow reveal: 33 cards in two days on one desktop, topped by a reveal that had allegedly taken 20.5 minutes. The card now fires only while the revealed row is still the one you are looking at; the full numbers stay in the reveal log and trace for the post-mortem.

- [11.79] the agent identity chore never re-points a row against its
  session-named runtime key; the key's id wins and already-drifted rows heal
  on the first tick (the wedged agy attach-wait, fixed).
- [11.78] the handover veil wording follows the facts — same-version
  handovers say "Sessions settling", never "Daemon updating"; a staged
  install registry older than the running binary no longer reads as a
  pending update.
- [11.77] filed: the same-version rotation cascade (five daemon generations
  in an hour with no deploy) and [11.80] the post-succession
  declare-registry emptiness — both OPEN with evidence.
- **Ghost rows can finally be swept — and the instrument says which rows are ghosts.** Every deploy re-restored a host's stored row set, so rows whose CLI process died long ago kept re-appearing in the sidebar as birth-named empty frames (measured: a host advertising 32 agent rows while ~4 real CLIs ran). `server rows live` now answers a per-row `holder` verdict from a process scan of the owning host — deliberately ignoring yggterm's own failed-restore wrappers, which is how a corpse read as alive before — and `server rows despawn <key>` closes the row on whichever host its key names and vetoes its re-import, so the next rotation cannot bring it back.
- **A ghost row can finally be evicted: `yggterm server rows despawn <session-key>`.** Rows whose CLI processes are long dead kept re-appearing in the sidebar after every deploy — plain close was never enough to keep a corpse down. Despawn removes the persisted live record AND tombstones the row's identity (the same memory that stops a peer daemon re-offering a closed row), so the corpse stops re-advertising across rotations. It refuses by name while a live runtime still holds the row — killing a working row remains close's job, and despawn never takes it.
- **An OpenCode row finally wears the session its TUI is actually running.** The identity rebind machinery was gated on a CLI holding its session FILE open, but OpenCode declares no such marker, so its rows froze at the yggterm birth uuid forever: the store-title lookup ran by an id opencode has never heard of and answered nothing, and the metadata panel showed a uuid where a `ses_…` id belongs. A CLI can now declare identity-by-argv (measured: `opencode2 --auto --session ses_…`), the same process-tree walk reads the command line under the marker walk's ambiguity laws — the flag matches as a whole token, a flag-shaped value names nothing, two different ids stay silent — and the persistence chore moves the row, so the real id flows to the store title, the metadata stamp and the SSOT audit. The boundary stays honest: an in-TUI `/sessions` switch moves neither the argv nor (measured) the store, so a row follows a switch at its next re-resume.
- **A codex row born from `start-codex` can finally find its way back to a conversation after a daemon swap.** Such rows carry a yggterm-minted id that codex itself has never heard of, and a re-spawn used to compose `codex resume <row id>` — which dies on the spot (probed: "No saved session found with ID …"), stranding the row with no conversation path and handing the user a bare codex error when a later resume attempt happened to name another live row's thread (a real -32600 "already has an active writer" dead-end measured on a live row tonight). The launch composition now asks whether the CLI was born with the row id at all: CLIs that pin the id at birth (Claude Code) keep the by-id resume; CLIs that mint their own (codex) re-open with their own picker so the user picks their conversation instead of hitting a wall. Refusal gates are untouched — a held PTY still can't be refused for a missing transcript.
- **A daemon that answers nothing now says WHY — bequeathed or wedged — and stops reading as broken when it is the handoff working.** Every host-wide read used to mark a bequeathed predecessor (a successor took its socket name) as a failure: "alive but answered nothing". The attach map now compares the inode at each bound path against the inodes the process actually holds: a name that belongs to another listener reads as a warning ("bequeathed predecessor: unaddressable by design; it retires when its drain empties"), while a daemon that still owns its name and answers nothing reads as the wedged failure it is. Counts it cannot observe are `null` instead of a lying zero, and the PTY masters a silent process holds are shown — the count that survives when nothing answers (one predecessor read as "owns 0" in JSON while holding 13 live PTYs, which cost the diagnosis session a wrong first step). The drain's blocked announcement now states its real selector (`re_resumable && migratable`) and carries the eligible count, so rows that read `migratable: true` while nothing moves are a reading, not a contradiction. And the preserved-owner registry prunes itself every minute instead of only when somebody reads it — orphaned holder entries persisted 12+ hours on a quiet host because the prune ran only at registry-touching loads.
- **A preserved-session registry entry can no longer outlive its holder on the strength of a recycled pid.** The prune's liveness instrument was a bare "does a process wear this pid" — on a busy host the dead daemon's pid is reborn as an unrelated process within hours, so entries whose holder had been gone for 12+ hours read as alive and survived even a load-time prune (measured: the entries outlived a daemon birth by 22 minutes). Holder liveness now checks identity — the pid must still wear a yggterm server daemon's name — and the periodic revalidation judges the holder before it probes the endpoint, because an entry whose address resolves to the current daemon would otherwise answer "fine, ask me again in five minutes" forever. A dead holder is dropped immediately, by name, on the trace.
- **The handoff-socket graveyard finally gets collected too.** Every daemon spawn binds a `pty-handoff-<version>.sock` listener, and the socket sweep never recognized the name shape: 218 of them, some months old, stood on one host beside the alias and lock litter that were already being reaped. They now live or die by the same census — a bound listener or a live daemon of that version keeps the file; everything else dies on the usual dead-a-day-confirmed rule.
- **`yggterm server map` — the live daemon attach map, one read instead of seven.** Every attach-defect session opened by hand-assembling `ps`, `/proc` reads, the client-instance dirs, the preserved-owners registry and per-socket dials; each hand-rolled cut answered a different subset and none named a state. The new verb dials every versioned socket itself (a 2 s budget per dial, answers timed), verifies every client-instance record against the process table, reads the preserved-owner registry without mutating it, and lists the remote machines with their recorded health — every row classified ok / warning / failed with the reason on the row: a live client whose daemon endpoint answers nothing, an orphaned holder, a binary replaced on disk under a running daemon, a deploy the daemon never rotated onto, a slow status answer. Every non-ok row is echoed onto the event trace (component `server-map`) so the next defect hunt reads what the map saw.
- **Agent rows finally follow their daemon across updates instead of pinning it forever.** The slow migration that moves each session off an old daemon onto its successor could never release an AGENT row: its liveness signal ("is the transcript still being written?") answered a blanket "cannot say" for every agent CLI, and cannot-say blocks — so after every deploy the old daemon kept every agent terminal until it died (measured: three daemon generations coexisting on one host). The daemon now reads each CLI's own record for the answer — codex's rollout file, Claude Code's session file, OpenCode's store row — and a transcript that has genuinely been quiet for the same idle threshold the other safety gates already require releases with them; one still growing (a stalled main loop with live subagents keeps writing) blocks, and a CLI without a readable record keeps the old protection.
- **A session parked on a daemon that just handed off stays reachable instead of being re-resumed into a wall.** After a same-version update, the successor inherits the registry entry that says "this row's terminal lives on the old daemon" — but the entry names the socket address the successor itself now answers, so it read as a stale adoption artifact and was purged. With the truth gone, a later generation believed the row's runtime dead, spawned a second copy of the agent, and the agent's own writer lock refused the twin raw into your row (codex: "already has an active writer"). The registry entry now carries the owner's process id, and an entry that self-resolves is re-pointed at the old daemon's renamed socket while that process is alive — purged only when it really is dead.
- **A daemon that handed off actually hands its sessions over now — even when the new daemon is the same version.** The slow migration that moves each preserved session from an old daemon to its successor only ran when it could see a strictly newer VERSION daemon; but the fleet's everyday update is a same-version newer-build swap, where the successor takes over the old daemon's own socket name — invisible to that check. So after every ordinary deploy the predecessor kept every live terminal forever (three daemon generations measured coexisting on one host, the successor owning zero of them), which is also the machine behind the stranded-GUI-at-zero-rows incident. The drain now recognizes the successor that answered on its own canonical socket, releases sessions to it, retires when its hands are empty, says so by name once a minute while it cannot, and traces which probe found the adopter.
- **An update can no longer be silently swallowed by a hung version probe.** The 20-second poll that notices a replaced binary and rotates the daemon onto it reads the new binary's version by spawning it — with an unbounded wait, on the rotation thread itself. One hung child (measured: a binary reaching for the daemon bind lock another daemon holds) blocked that thread forever, so every later deploy became invisible and stale daemons served for hours while fresh bytes sat on disk. The probe is now bounded at five seconds: a child past its bound is killed, the unanswered answer is traced (`disk_version_probe_unanswered`), and the same-version hysteresis treats unanswered as not-ours — failing toward rotation, never toward staleness.
- **The hourly usability probe no longer visits your desktop.** yggterm shipped a watchdog leg that every hour screenshotted the live GUI into `~/.yggterm/usability/` and spawned an ephemeral row — the “usability level-4 input probe” — to type a keystroke and read it back as log-keeping. Dynamic tracing on ytrace has replaced screenshot log-keeping, so the leg is removed outright: the check script, its contract doc, and the panic watcher’s invocation of it are gone. The resource-panic watch itself is untouched.
- **Reopening a stranded agent row now heals for every CLI, and the refusal names its own diagnosis.** The self-healing reap for restart-orphaned CLIs only recognized holders whose environment marker repeated the agent session id — true for the CLIs that name their row after the session, silently false for the newer ones that name the row after their own runtime uuid (OpenCode among them), so those orphans kept refusing every reopen with "kill this pid by hand" while a bounded, safe remedy existed (measured live: one OpenCode session refused for hours, its process provably yggterm-launched and reparented to init). A yggterm-stamped environment now proves yggterm birth whatever row it names; and any holder orphaned to init whose terminal output pipe is verifiably dead — a pts device only exists while someone holds its master — reads as the corpse it is whatever its stamp, since nobody can ever observe it again. Everything still observable keeps the wait-and-banner behaviour, and when a refusal does happen its trace now carries per-holder notes saying exactly why the reap did not arm.
- **The socket graveyard finally gets collected.** Every version ever deployed on a host left its socket-name symlink and lock file behind: the sweep kept anything resolving to the live daemon — correct for a rollback alias, measured 845 symlinks plus 785 lock files from versions that will never run again. An alias is now load-bearing only while its version is still installed under versions/; ancient aliases and their locks die on the same re-proved-sighting rule as every other removal, and versioned lock files are swept at all instead of being invisible.
- **A terminal row's own output can no longer mint an app surface behind your back.** The daemon retains whatever declares itself as a web surface over a row's terminal stream, and the restore machinery now rebuilds those surfaces passively — measured in an adversarial audit: one `printf` of a forged declare in a plain shell row grew a real browser view at an attacker-chosen URL within eight seconds, on a row nobody had opened. The daemon now retains web-surface state only for rows launched as a surface app; a plain shell emitting the same bytes is refused by name (`provenance_refused`) and its forgery never becomes a surface. Rows launched as the real app keep declaring exactly as before.
- **Reopening an agent row whose old CLI was stranded by a restart now heals itself instead of demanding a manual kill.** When a daemon handover (or a GUI restart) orphaned the CLI behind a row — its terminal and owning daemon gone, reparented to init, writing to a reader that no longer exists — reopening the row refused with "the session is held by process <pid>" and stayed broken until a person ran that kill by hand (measured live on a handover-lost remote-antigravity row during the 2026-09-05 abomination investigation). The resume path already knew how to end such a corpse — provably ours (its environ marker names the session) and orphaned (ppid 1) — inside its interactive wait; the ensure path now applies the same predicate and the same bounded remedy (one SIGTERM round to the process tree, one short yield, rescan) before refusing, so the row heals on the reopen itself. An external holder — a person's own live terminal — and anything that survives the reap still refuse exactly as before; nothing is killed that anyone can still observe.
- **The fleet memory tool no longer loses its own wiring on every reinstall.** The zcode memory adapter (the harness-specific discovery that reads ~/.zcode per-project memory dirs and bridges AGENTS.md) and the steer-render blank-line fix existed only in the installed ~/.local/bin copy on each host — bootstrap installs exactly once and never refreshes, so the repo carried none of it and any reinstall would have silently broken zcode fleet-memory sync. The drift is landed in the repo, byte-identical to what the installed base runs, with the get slice verbs from the previous bullet included.
- **An idle desktop no longer re-walks, re-renders, and re-logs the whole session tree every 8 seconds.** The background browser-tree refresh poll re-applied the walked tree unconditionally: every 8s cycle re-swapped an identical 677-session tree, merged the sidebar, re-rendered the root, and re-logged multi-kilobyte restore telemetry — measured live, the render plane burned ~25% of a core standing still and the UI thread stalled 29 times a minute (460 frozen seconds in an hour, the fleet monitor filing it as interface thrash). The refresh now fingerprints the walked tree and, when nothing changed, releases its latch, arms the next poll, and traces one throttled skip line — without a single write to the shell signal. The latch and next-due clock moved from shell fields to process atomics so the skip path can be genuinely free; the walk itself is unchanged, so real changes still land within one poll.
- **Reading a large memory door no longer means piping it through `sed` and hoping.** `ygg-memory get` prints the whole door and nothing but the door; seats that wanted a slice hand-assembled one with shell filters and sometimes mistook their own cut for the tool's output (one seat filed a phantom truncation defect on the fleet board doing exactly that). The verb now grows `--lines N` and `--grep PATTERN` — and every slice prints a loud `showing X of Y lines` marker on stderr, so a partial read can never again masquerade as the whole door.
- **The right and bottom edges of every terminal are the TUI's to paint now.** The terminal reserved an 8px layout gutter so the native scrollbar stayed draggable, and the canvas renderer rasterizes at integer cell sizes under the font's fractional metrics (8.01x18.08px cells paint 8x18) — together that stranded a 9px right + 4px bottom strip of every terminal card that no TUI cell could ever reach: measured live on a 921x904 card painting a 912x900 canvas, every fullscreen CLI (and every inline one, which also lost a column) showed the shell's own edge beyond its last painted row and column. The scrollbar is now drawn by the shell as a draggable overlay above the grid (hidden when there is no scrollback, as on the alternate screen), the grid is proposed from the full host box, and the render canvases stretch to the screen — every pixel of the card belongs to a grid cell again, with mouse mapping faithful to within a pixel. `docs/xterm-bugs.md` carries the entry (terminal-edge-unpaintable) and the superseded scrollbar-not-draggable / right-edge-glyph-clipped reservations.
- **A daemon swap can no longer leave a row's web surface dead until you click it.** The background poll that re-establishes app surfaces after a takeover trusted a surface record's EXISTENCE as proof it was up — so when a swap killed the app behind a surface, the client's own record survived as a corpse and the poll read it as "already up", skipping the row forever: measured on a live desktop, the active row's web surface stayed dead for ~6.5 minutes (its liveness probe re-detecting the loss every 30 seconds with no arm behind it) until the user's own click drove the one path that checks liveness. The poll now reads liveness, not existence: a record that is not live is restored like a missing one — the rebuild ask when the daemon can vouch for it, and a reload of the existing surface when only the client holds the truth (a successor daemon's declare registry starts empty after a swap).
- **A reopened GUI no longer walks every agent store before its first pixel.** Startup ran the full session-tree scan — every session file under ~/.codex, ~/.claude and friends — synchronously before resolving the daemon, warming it, or presenting anything: measured 5-6 seconds on quiet days and 9-12 on busy ones, paid on every launch. The window now presents immediately on a placeholder tree and the real one swaps in moments later through the loader that already existed for the failure path, selection intact.
- **A remote agent row whose runtime was lost in a daemon handover now says so by name instead of failing silently forever.** A remote row's every client resize crosses ssh to the machine that owns its terminal; once a handover there lost the runtime, that crossing answered "terminal session not found" six times and then went silent — while the row kept applying the remote app's frames for a grid nobody could correct, wrapping every line that spilled past the client's edge, and composting the screen into orphaned text fragments (measured live: a remote-antigravity row whose client/daemon divergence the frame-hash probe reported continuously for minutes, surviving every repair). The exhausted re-queue now emits one named `remote_pty_resize_unownable` verdict and the GUI's repair path names the same divorce beside its paint probes — greppable, alertable, honest — instead of leaving the state indistinguishable from a transient hiccup.
- **An idle terminal row can no longer log a paint repair every second for an hour, and a hidden window no longer spins the repair funnel.** A hidden window's animation frames never fire, so the full-repaint funnel registered work that could never run while the demand watchdog — whose timer keeps ticking when hidden — logged a rescue every second: measured 1,622 events across 57 minutes against one demand that was simply waiting out an 18.5-minute hidden window and was served the moment the window returned. The funnel now defers hidden windows: the repair demand is kept (it is served by the first tick after the window returns), no frames or timers spin while there is nothing to present, and the whole hidden period costs one trace line instead of thousands.
- **An idle terminal row can no longer log a paint repair every second for an hour.** The watchdog that rescues a stranded full-repaint demand re-armed the demand on every rescue, so a demand no gate would serve drove one rescue event per second for as long as the row lived — measured: 1,622 events across 57 minutes on an idle row, the demand it kept rescuing outstanding for over 18 minutes and never served. The repair attempt still rides every tick (it heals the moment its gate clears), but the trace now records the first rescue and then one per thirty, each carrying the state of every gate that could have refused — so the next stranding names its own cause instead of drumming.
- **Resizing a remote agent row can no longer be killed by an unrelated binary upload.** The remote PTY resize ran through the machinery that heals a missing remote binary: on a first error matching a broad fallback list it threw away the real answer, reset the remote binary cache, re-resolved, and could try to upload the whole binary to the remote host mid-resize — measured on a live desktop, five resizes for one row switch in four seconds all died exactly that way (error: "failed to upload yggterm binary"), leaving the row painting for the wrong screen through its reveal. The resize now runs resolve-and-run-once: warm cache, one command, honest error — no provisioning inside a keystroke-sized verb.
- **A daemon swap or hiccup no longer freezes typing in a recovering terminal row for up to 25 seconds.** The recovery dance that rebuilds a terminal surface after a failed read or write still had six of its steps running inside the terminal event loop — each a full daemon round-trip chain with multi-second timeouts, so when the daemon was mid-swap and slow to answer (exactly when recoveries fire), the row's keystrokes queued behind the whole cascade: measured 25.1 seconds on a live desktop during a deploy. All six now run as background work on the same channel as the first sweep's five, with the same checks, attempts and traces — and a source contract refuses any future inline call.
- **Every codex row pointed at one random session and no codex session could be resumed.** The daemon-side discovery that stamps a live codex row with the transcript id its own process minted silently skipped any row whose terminal process it could not see — which is every row across a daemon handover, so the precise birth-alias join starved and the GUI host fell back to guessing by working directory, handing every same-directory row the same transcript one poll at a time (and each wrong bind then hid the row from every later poll, making it permanent; resuming it failed because another process owned that transcript). The stamp now resolves the terminal process through the preserved owner and names every row it still cannot measure, the poll repairs rows frozen on wrong ids through the birth id their path still carries, the cwd guess refuses transcripts already aliased to the owner's own rows or bound to another live row, and every bind decision is traced. Applies to every self-minting CLI (Codex, Muse, Antigravity).
- **A 359-row desktop no longer spends a daemon round trip per row per minute just to learn that nothing declared.** The surface-restore poll asked about its budget of rows one at a time, every tick, forever - on a big desktop that was ~35 daemon round trips a minute with each reply dispatched on the UI thread (measured: waits up to half a second, inside a live UI-thrash storm). One batched ask now returns every live row's retained declares in a single round trip; the poll decides the overwhelmingly-common "nothing declared" case locally - no round trip, no dispatch - and spends single asks only on rows that can actually rebuild, plus a marker for rows whose terminal lives on a preserved owner elsewhere so locality is never lost. A daemon too old for the batch is remembered once and the old per-row asks continue unchanged.
- **The UI-thrash storm on a many-row desktop loses one of its two engines.** Every yggterm window — including the agent shadow viewers — ran the full background surface-restore poll, one retained-declare ask per live row per minute. On a 359-row desktop measured during a live thrash incident that was ~35 daemon round trips a minute per client, with the replies dispatched on the UI thread at up to half a second each — and the shadow's copy was pure duplicated load, because a shadow cannot own sessions and renders only what it is explicitly shown. Shadow viewers now skip the poll entirely; the active client keeps the exact schedule (and its late-declare pickup) unchanged.
- **Watching a video no longer competes with the shell's own bookkeeping for the same thread.** Every presented video frame crosses the GUI's UI thread, so the background snapshot that re-renders the whole shell every couple of seconds (and, once in a while, one that takes half a second) landed directly in the video's frame budget: measured on a live ychrome playback, the page's animation cadence carried holes up to ~276 ms while playing and cleaned up the moment the video paused. The shell already had the fix shape for typing — background snapshot applies stand down while keys are hot. The same gate now stands down while a web surface is actually presenting media: every presented frame renews a rolling deadline, background snapshot fetches and applies pause for it, and — because a film renews the deadline continuously, unlike typing — at least one apply still goes through every 15 seconds so row state can never starve. Sidebar status lines may lag up to that long while you watch; the video stops stuttering.
- **A crashed window can no longer leave a graveyard of ghost system scopes behind, and the launch path can no longer be killed by its own error messages.** Every launch puts the GUI in its own `yggterm-gui-<pid>.scope`, and a scope whose processes are all gone can stay registered as active for weeks (measured: 14 empty scopes, one from months ago) — every launch now sweeps the dead ones. And the notes the launch path leaves when it falls back to starting unbounded went through `eprintln!`, which panics on a dead stderr pipe — the same broken-pipe class that killed windows overnight (2026-09-04) — so those notes now go through a writer that cannot panic.
- **A slow or struggling daemon no longer freezes the keys you are typing into a recovering terminal.** When a remote terminal surface looks blank or disconnected, the GUI runs a short recovery dance - it asks the daemon for the terminal snapshot and, if needed, rebuilds the session. Those questions used to be asked from the middle of the terminal event loop, so every keystroke queued behind a full daemon round trip: measured holds of 1.4 s on remote agent rows, exactly when the daemon was least able to answer fast. All five recovery round trips now run as background work with their results applied on their own loop branch - same checks, same order, same traces, nothing waiting on the typing path.
- **A choppy video can no longer hide behind a perfect frame count.** The web-surface media probe counted the frames the video decoder presented — and a decoder can present every frame on schedule while the compositor walks them onto the screen in fits, which is exactly what "stats for nerds says nothing dropped but it stutters" is (measured on the live host: 60 fps presented, clock ratio 1.00, zero stalls, while the page's own animation cadence carried a 248 ms hole; pausing the video cleaned the cadence without touching the page). Every playback window now also records the compositor cadence the eye actually watches — frame rate, median/95th-percentile/worst inter-frame gap, and the count of gaps over 25 ms — or an explicit "could not see" mark when it could not fire, never a smooth-looking zero.

- **Clicking an agent row can no longer stall for minutes on a silent CLI download.** The remote resume/start paths ran the full blocking managed-CLI ensure before attaching: if a background refresh held the machine-wide install lock, the row waited for it (measured: 89 seconds); if npm had published a newer version, the row waited for a full download and install (measured: two and a half minutes, three tarballs) — all behind a banner that showed no progress — and could leave the new client talking to an older session service. The six interactive resume/start arms now use the cheap existence probe and leave downloading to the background refresh, where it already runs on a schedule.


- **A ychrome row (or any app with a profile chooser) no longer falls back to a bare terminal view after a daemon swap.** A no-arg `ychrome` launches into its profile picker and announces it with a one-time OSC `pick` — but the daemon treated that announcement as not-worth-keeping, so when a daemon takeover relaunched the row's app, the fresh `pick` could fly past during the client's reconnect window and nothing anywhere remembered the row was sitting at a chooser: the restore poll answered "no declare" every few seconds while the viewport showed the shell the picker was hiding behind (measured: a row stuck for 20+ minutes, its liveness probe re-detecting the loss every 30 seconds with no recovery arm). The daemon now retains the pick like any other web-surface state, and the client's rebuild path mounts the same native picker it would mount live — never a page, and never after the app has moved past the choice, because the post-choice `open` replaces the record and a `close` still clears it.

- **Switching to an idle fullscreen TUI no longer paints torn fragments over a blank canvas.** When a reveal wakes a sleeping fullscreen app (opencode and friends), the app's repaint arrives as position-addressed fragments — and if they land while the canvas is still settling, they paint duplicated columns and black bands that no later frame fully repairs (the "mid-cure composite"). The reveal now holds a cover over the paint path: from the moment the repaint is requested, live bytes buffer until the app's full frame has arrived (or one second passes — the bytes flush either way, nothing is dropped), and the canvas goes blank → whole frame, never blank → fragments. Released by screen-area of held bytes or the deadline, never on the keystroke path, and every hold/release is traced.

- **Same-version handoffs no longer leave a pile of dead `*.retired-<pid>` socket and lock files in the runtime directory.** The same-version bequest that lets a fresh daemon take over its predecessor's work renames the old socket and lock aside so existing clients keep being served while the predecessor drains — but the periodic sweep that cleans dead daemon sockets never recognized the retired shape (its parser only accepted names ending in `.sock`), so every same-version handoff added two files that nothing would ever clean: 76 of them accumulated on the GUI host in two days. The sweep now reads the retiring daemon's pid from the name itself: while that pid is alive the files are load-bearing and kept, and once it is gone they go out on the same proved-twice-over-a-day rule as every other dead socket — whether or not a daemon of that version happens to be running.

- **Same-version deploys no longer tear the daemon fleet down and rebuild it, minute after minute.** A deploy rewrote every installed copy with a fresh inode even when the bytes were identical — and every daemon running from such a copy reads its own exe as "(deleted)", which the retire poll took as an update: spawn a successor from the same mutable path, rename the live socket aside (every attached client drops), linger as a preserved owner waiting for a drain that the next rewrite re-arms. Measured on the GUI host: sixteen same-version takeovers in one hour, six daemons live at once, 347 client disconnects an hour, the UI blocking 6–11 times a minute — the whole felt storm of detaching, rows dropping and render churn from one wrong signal. `disk_binary_replaced` now means *different bytes on disk*: the poll compares the replacement against its own still-open inode through `/proc/self/exe` (latched on the replacement's size+mtime, so a poll costs a stat, not a 25 MB read), a byte-identical rewrite is traced and ignored, and only a genuinely new build retires the daemon. The deploy verb got the same law at the source: when a host already holds the exact bytes, the copy is reported done and the inode is kept.

- **Restarting yggterm no longer leaves an idle fullscreen TUI (opencode and friends) staring at a blank viewport for ~40 seconds.** A TUI that owns its whole screen repaints only when something signals it, and the kernel delivers that signal only when the terminal's size actually changes — so the resize every restart mount sent (asking for the grid the PTY already had) was honestly answered "no change", the TUI slept on, and the fresh client stared at an empty surface until the TUI happened to flush (measured: a 39.5 s reveal). A mount into an idle TUI now asks for a repaint: the daemon bounces the PTY's size one row and back — two real signals — and the TUI's current frame arrives as ordinary bytes, so what you first see is the TUI's own pixels, not a reconstruction. A deterministic TUI that repaints only on that signal locks the contract: the old identical resize must produce zero bytes, the repaint must produce a new frame.

- **A row, its metadata rail and its stored title can no longer disagree about what a session is called.** One live opencode row answered three ways at once: the sidebar said "Yggterm OpenCode" (working-directory name dressed up as a title), the rail said "New dev OpenCode" (the birth name), and the daemon's stored title was the shorthash shape the title law already forbids. Every fallback now answers with the one birth name the rail shows — `New {machine} {CLI}` — agents never get a directory-composed title again (plain shells keep theirs), the detector that regenerates past stored lies derives its family from the CLI registry instead of a hand list (which is exactly how "yggterm codex" was caught while "yggterm opencode" leaked for days), and the rail resolves a stored lie through the same fallback the row uses.

- **Ychrome now honors the legacy cache-breaking reload gesture everywhere a browser user expects it.** `Ctrl+F5` joins `Ctrl+Shift+R` at WebKit's real bypass-cache reload rather than becoming an ordinary refresh, and right-clicking a page now offers **Reload without cache** directly after WebKit's native Reload row. Keyboard and mouse share one engine terminus, so stale app bundles can be discarded without opening developer tools or changing the active tab's URL.

- **A squished or composited terminal is now diagnosable in one query.** `server app state` carried canvas-layer *counts* per terminal host, but the per-layer array — what actually proves the squish family's signature (several canvases painted with different content, all visible, stacked in one host) — lived only in describe-state builders whose full-capture path usually times out; the quick-fallback builder an agent's query actually reaches reported counts with `visible` hardcoded to "all of them". The per-layer array (index, size, on-screen rect, visibility, z-order) now rides the host entries of the builder that feeds `active_terminal_hosts`, and a source-contract test pins it there — the same trap shape an earlier probe documented, caught live a second time.

- **When the interface freezes, the block incident now carries the evidence that verdicts it.** A measured 40-second whole-GUI stall — every thread silent, then everything flushing at once — left no way to say WHY: the kernel counters that distinguish a memory-bound reclaim wall from a swap storm from a stop wedge live in the process's cgroup, and systemd destroys that cgroup the moment the frozen process exits. The block watchdog now snapshots its own fault, context-switch and cgroup memory/pressure counters at both ends of every measured stall and files the delta with the incident, so the next freeze classifies itself instead of starting a forensic session from zero.

- **Pasting while a web surface is up no longer hijacks the viewport to a terminal showing a clipboard file path.** The terminal panes' paste handler listened at window and document level in capture phase, so it heard pastes addressed to any surface; and because right-click "copy image" never moves keyboard focus, its stale-focus check kept passing for pastes the user was spending on a web surface — staging the clipboard image into a session directory, typing the file's path into that terminal, and pulling focus back to it. A paste whose event target lies outside a terminal host now belongs to that surface, full stop. The same session also caught the second half of the yank: the daemon's attach seeding was re-pointing the active session *after* the user had clicked elsewhere (every attach, measured 2.5 s after the click), and the GUI followed it. Attach seeding now preserves the active session — runtime plumbing, not user intent.

- **A row whose terminal came up fine no longer gets torn down and rebuilt by its own watchdog, forever.** Some rows could never prove readiness to the open-attempt ledger — the fast-proof path is structurally unreachable for them (it asks a local manifest that never lists their runtime keys) — so the attempt sat "pending" forever while the terminal behind it worked perfectly. A watchdog then read that pending state as a fault and remounted the healthy terminal, twice per cycle, every cycle: a full teardown, xterm rebuild and scrollback replay every couple of minutes, per row, for as long as the GUI was open — measured continuing on the newest build. The watchdog now recognizes a host that is mounted and already streaming the session's own bytes: it latches ready (which unblocks input gating too) and consumes no remount budget; genuinely stuck attempts still get the remount rescue exactly as before. Locked by a pair of tests: the live host latches, the stuck one still rearms.

- **Switching back to a row whose first mount was interrupted no longer rebuilds the whole terminal every time.** A mount that had already succeeded — host open, real output streaming — could still have its open attempt cancelled seconds later because the row had stopped being the active one mid-mount ("before its host could mount" — it hadn't; it had mounted). The cancellation threw away the proof that the host ever reached ready, so the reveal machinery never recognized the live host again and every later click on that row paid the full cold path: xterm rebuilt from scratch, scrollback replayed, a fifth to nearly half a second of UI-thread stall each — clicks around a sticky UI compounded exactly that into a stretch of multi-second input blocks. The cancel now recognizes a live host (the daemon is already forwarding its bytes) and latches ready instead of discarding it, so the next switch takes the same-epoch reveal the design always intended. Locked by a regression test reproducing the measured pending-with-live-output state.

- **A terminal flooded by an agent's output no longer burns half a core painting it.** An agent session watched across SSH — the product's core scenario — can stream tens of thousands of characters a second into the row you are watching; the paint path was already the fast one, yet the webview missed half its frame deadlines, burned ~50% of a core, and the machine got hot enough to notice. Each terminal surface now tracks its own write throughput: past 10K chars/s it drops to a ~15 fps flood cadence with largest-payload batching (a scrolling log is unreadable above that anyway), typing keeps its realtime echo unconditionally, and the regime transition is traced once per direction so a storm is visible in one query. Under a 20K chars/s flood the render process should now hold well under a quarter of a core with frames on budget.

- **A GUI that restarts onto a new build no longer comes back with no memory bound at all.** The bound is armed by re-execing the GUI into its own private systemd scope; the honest trace readback added earlier proves which scope a launch really landed in — and on the live GUI host it caught the relaunch chain defeating it: a successor spawned through an adoption restart inherited the scope marker through its environment but landed in the plain login session, `memory.high = max`, and the idempotent early return kept it there for life, unbounded, on exactly the reading that named the hazard. That reading now acts: inherited-and-bounded keeps the fast path, inherited-and-unbounded re-arms a fresh scope, and if the re-arm fails the trace's fallback reason names the unit the GUI was rescued from.

- **The web plane now carries a bound the kernel enforces against committed memory, not against residency.** WebKit's own memory policy reads RSS only, so on a swapping host the kernel quietly evicted the evidence and the threshold never fired while the footprint climbed. The GUI's scope now subdivides into `gui` / `web` / `helpers` child cgroups: the `memory` controller comes on for the family, every WebKit process is migrated into the `web` child, and that child carries `memory.high` + `memory.swap.max` derived from the same sanctioned share the engine policy already grants — together they bound what the machine actually committed, with reclaim pressure (never an OOM kill) as the failure mode. Children are born into `gui` and swept to their child by the render probe's existing walk; every launch records the armed shape, its bounds as the kernel confirmed them, and every migration.

## 3.2.0 (2026-08-28)

- **Asking the daemon a question no longer boots the entire desktop — for every verb, not just the client census.** The first fix moved `server app` ahead of the startup preamble; the measurement that followed showed the rest of the surface paying the same bill: every `server remote` spawn — **including `resume-codex`, the agent-resume handoff this product exists to perform** — and every `server terminal` call walked the desktop backend detection, the terminal renderer policy, the accessibility bridge, the WebKit compositing decision and its re-exec'd GL probe (158 ms of EGL init), plus a second full process boot from the allocator's arena tuning. None of it survives contact with a verb whose whole life is one socket request. The preamble now lives where its only reader is: at the GUI fallthrough, immediately before the window opens — a GUI launch still configures and still records its full GL story, and every one-shot verb keeps a single boot with no probe child. The allocator re-exec gained the same gate (long-lived invocations only; the daemon keeps its cap from birth by exact argv). Locked by source-order tests on the verb dispatch and a predicate test on the allocator gate.

- **A one-shot CLI verb no longer boots the entire desktop just to ask the daemon a question.** Every `server app …` invocation — the fleet monitor's client census among them, which runs about eight times a minute against a machine with a GUI — used to walk the full startup preamble first: desktop backend detection, the terminal renderer policy, the accessibility bridge, the WebKit compositing decision, and that decision's own cost, a re-exec of the whole binary whose only job is to load the GL stack and report what the host rasterizes with (158 ms of EGL init, measured). None of it is read by a verb whose whole life is one socket request, and the trace showed it plainly: three startup events per spawn, hundreds of spawns per hour, per GUI host. The family now routes before the preamble, in the same early region the automation and collection verbs already owned — the help routing moved with it, unchanged and relocked — and a census costs one process boot instead of two, with no probe child at all. Locked by a source-order test that fails the moment a `server app` arm is re-planted below the desktop configuration.

- **The render probe now reports what a web process actually costs the machine — including its swapped-out pages.** A WebKit process whose resident memory stays flat while its footprint climbs was invisible to every rollup on the plane: the per-role totals summed resident-only, and the growth was living in swap. Role events now carry a committed footprint (resident + swapped) per role, per process, with the swap field parsed from both `smaps_rollup` and the `status` fallback — so "is the transcript surface still growing" becomes one trace query instead of a hand-probe session.

- **A terminal surface is no longer born at 80×24 while its PTY lives somewhere else.** Every mount used to create the xterm at xterm's own default grid and rely on a post-mount fit to correct it — and when that race was lost, the PTY (already at the session's real size) answered the sync resize with a correct "nothing to do", the fit's grid change never repainted the canvas layer, and the TUI rendered squished into stale pixels beside a dead strip. Caught live with the paint trace: `mount_open {cols: 80, rows: 24}` beside a 169×65 PTY, the resize answered noop, and the Session Metadata panel showing the right size over a wrong picture. The mount now seeds the constructor with the session's current PTY geometry — the same "PTY size" the session panel displays — for every client (shadows already had a pin; this is a birth value only, and fitting still owns the window). No 80×24 phase, no letterbox, nothing to forget to repaint.

- **A version-convergence restart that relaunched you onto the truth no longer leaves the record — or your environment — three versions behind.** Two lies were caught live on the desktop host, in one window. First: a GUI that restarted itself onto the current build came back carrying `TERM_PROGRAM_VERSION` from its *grandparent* — an inherited environment variable naming a build three versions older than the code actually running (its own executable resolved to the current file). Every version census that reads a process environment then reports the ancestor's age as this process's. Both binaries now stamp their terminal-identity variables from their own compiled version at startup, single-threaded, before any thread can exist. Second: the install record that managed handoffs consult sat in the yggterm home while the promote step only searched the binary's parent directories — so it answered "nothing to update" every five minutes against a record right there on disk, and the recorded active version drifted stale with nothing noticing. The finder now falls back to the home root after the walk; locked by a test holding both shapes (binary outside the state's root wins by proximity; state only at home is still found).

- **The daemon no longer goes deaf for ten seconds every five minutes.** Every hot-restart request made the daemon answer a triage question — *is a duplicate of me already running? is a successor already up?* — by dialing every peer socket at the full 10-second client timeout while holding its one runtime lock, so one busy peer froze every other request behind it: measured on the desktop host as 387 of 392 hot-restart spans pinned in the 9–11 s bucket across three days of trace, with a `status` request recorded waiting 10.26 s behind the lock. Those probes now carry a 750 ms budget each — roughly seventy-five times a healthy peer's actual answer time — and a peer that cannot answer a yes/no question that fast was never going to own anything. Locked by a test that stands up a peer which accepts and never answers, and fails if the probe costs more than its budget.

- **A deploy can no longer take a host backwards, and the update restart found its binary again.** Two defects shared one night on the desktop host. The hourly roll shipped a build and restarted the window; minutes later a tool deploying from an older checkout quietly wrote the previous version back over every copy, clobbering the binary under three running windows — and nothing in the deploy asked "older than what is already there?", so four green checkmarks covered a regression, and the roll's own check saw the live process still current and skipped. Every deploy now asks each host what it already carries and refuses a strictly older build by name, per host, with the remedy in the message. And the restart itself was dead separately: the app's update flow trusts exactly one layout statement — a version-numbered directory — and the deployer had stopped writing it, so a window that needed relaunching was told "no matching binary found on disk" for a binary the deploy had just written, and a closed window stayed closed (measured live as the owner relaunching it by hand). The deployer now writes that versioned layout on every host and prunes only versions no running process still executes.

- **You can now tell whether a hidden web tab is actually hidden inside WebKit, instead of trusting the request that asked it to hide.** App state and render traces report the engine throttle latch, GTK visibility and mapping, web-process responsiveness, and explicit disagreement counts beside the reconciler's intended state. This turns the high-CPU hidden-tab failure from an inference into a directly catchable edge while keeping the standing probe out of the render loop.

- **Every managed agent CLI now has one traceable path from birth through launch, identity, title, and the final sidebar row.** The GUI classifies broken final titles and kind/icon mismatches without recording title text, reports zero rows explicitly for unexercised CLIs, and distinguishes a session's required Live Sessions and cwd-tree copies. Remote Codex rows also join their generated birth id to the real transcript id through the host daemon's exact alias, with cwd retained only for older-daemon compatibility, so worktrees no longer leave resumable sessions behind phantom ids and placeholder titles.

- **A session from one agent CLI was being checked against a different one's records, and then declared gone.** Clicking a saved Antigravity row failed with *"this session is no longer available on this machine, so this row cannot be restored"* — while its transcript and its presence lock were both sitting on disk the whole time. The check that decides whether a remote host still holds a session sent **the same request for every CLI**: the one that asks about Codex. Asked about an Antigravity session, the remote correctly answered "no such Codex session", and yggterm turned that into a verdict about a CLI it had never asked about — printing the right product's name over the wrong product's answer. **The per-CLI request already existed and was simply never called**, generated from the same registry that knows every CLI's store, so the repair is to ask the question of the CLI that wrote the file. Where a CLI has no remote arm to ask at all, the answer is now "keep the row" rather than "kill it": an absent probe is not evidence of an absent session, and of the two available answers only one can destroy something. ⚠ **The same question had already been fixed for local sessions, one function away** — the local path dispatches per CLI and deliberately keeps a row whose store it cannot read — and the fix never travelled to the caller beside it. **And the verdict could only ever be written, never withdrawn:** the "missing" mark is what blocks the launch, nothing removed it, so a row condemned by the wrong question stayed unopenable for the rest of its life even after the question was corrected. It is now retracted the moment the store answers that the session is there.

- **The tools that create, brief, supervise and destroy agent sessions could only ever be tested against real ones — so every fault in them was found on somebody's working machine.** Four of them reach the session plane by running a helper program on the machine where the window is; the path to that program was written into each of the four as a fixed value, and the *state* it works on was whichever one that program found for itself, i.e. the live one. There was a switch for **which machine** answers and none at all for **which state**, so a scratch copy of everything — its own database, its own sessions, its own bookkeeping — was reachable in principle and unreachable by these four in practice. That is the whole reason the three destructive faults fixed just before this one had to be discovered on live sessions: the branch that decides whether to destroy an abandoned session is, by construction, one a healthy run never takes, and there was nowhere else to make it take it. All four now read their target from the environment the person setting up a scratch copy is already setting: which state, which program, which machine. Pointing them at a scratch copy switches off the network hop as well, because a directory is a fact about one computer. **The half that looks finished and is not:** when the call does go to another machine, the state to work on has to be written into the command itself — the far end starts a fresh session and inherits nothing — and a check that only exercises the same-machine case passes over that, because there the setting is inherited for free. Both are exercised. **A mistake in the aim is now a "the plane did not answer" rather than a crash**, which is what every caller already knows how to refuse to act on. The tools' own bookkeeping follows the target too, so a rehearsal no longer writes made-up sessions into the roster the real supervisors read — except two safety lists, which are deliberately read from BOTH, because a scratch copy has no list and refusing one session too few means typing into somebody's half-written sentence. **Proven by doing the thing it exists to allow:** two different agent CLIs were started inside a scratch copy, and one of them used the delivery tool to hand a message to the other, which acted on it and wrote back — the first time that hand-off has been demonstrated without spending somebody's real session on it.

- **The watchdog that decides whether an agent session is stuck can now tell for three different agent CLIs instead of one — and the two machines making that call can no longer disagree.** Deciding "is this session mid-turn, finished, or out of quota?" was written for one CLI's record format, and written out a *second* time inside a script that gets shipped to whichever machine holds the session. Any other CLI came back as "nothing here", which reads as *idle* and is not: a stalled session of another CLI was indistinguishable from a finished one. The two copies were kept in agreement by a comment asking the next reader to remember, and the code itself spelled out the cost of forgetting — a local and a remote answer differing about whether an account has quota freezes half the fleet against a wall. There is one copy now, and the remote script is **generated** from it, so drift is not something anyone has to remember to avoid. **The obvious way to extend it would have been worse than the bug:** one CLI writes a "rate limits" block into a routine bookkeeping event on essentially every turn — nearly 7,000 times across 25 transcripts, present in 39 of 40 files — so matching on that phrase would have reported almost every one of its sessions as rate-limited and frozen them all. The real signal is a specific error the CLI records when the limit is actually exceeded, and the misleading one is now pinned by a test so the shortcut cannot come back. For the same reason another CLI's errors are deliberately *not* read as rate limits: every example on disk said the model service was overloaded, which clears on its own, rather than that an account was exhausted, which does not. Verified against 120 real sessions of the original CLI with no change in any verdict.

- **Reading a session's last words no longer means loading the entire session into memory — which had just become a way to exhaust a laptop from across the network.** Three tools answered *"what did this agent last say?"* by parsing the whole transcript file into memory. That was survivable only while they could reach one agent CLI's transcripts, whose largest file here is 36 MB. Teaching them to find **every** CLI's transcripts — the fix immediately before this one — put a **1,481 MB** file in front of the same line, on a timer, and one of the three runs on a *remote* machine over the network, so the gigabytes would have been allocated on somebody's laptop rather than on the build box. **The size distribution is what made this a trap rather than an obvious bug:** the typical transcript is 5.4 MB and the largest is 274 times that, so any limit chosen by glancing at a normal file is wrong by two orders of magnitude exactly where it matters — a long-running session. All three now read a bounded slice from the end of the file, widening the window once if the agent's last words sit behind a long run of tool output, and then stopping; the 1.48 GB transcript went from "parse the whole thing and report nothing" to an answer in hundredths of a second. **And they can now actually read what three different CLIs said**, each turn format taken off a real transcript rather than from documentation: one nests the text two levels inside a payload, one puts it in a plain string next to a separate field holding the model's private scratchpad, which is deliberately not read. **A CLI whose format has not been examined reports nothing rather than guessing** — this feeds the judgement of whether a session has stalled, so a tool call mistaken for speech would make a stuck session look healthy.

- **The tools that manage agent sessions were looking for every session's work in one CLI's filing cabinet, and one of them deleted sessions on the strength of finding nothing there.** Eleven places across seven tools asked *"has this session ever written a word?"* — before proving a briefing arrived, before reporting a session stalled, before harvesting a session's work, and before **destroying** one. All eleven looked in the same place: the transcript folder belonging to one particular agent CLI. Every CLI keeps its transcripts somewhere else and in a different shape — one names the file after the session, one decorates it with a timestamp, one names the containing folder instead and calls every file inside the same thing — so for a session of any other CLI the answer came back empty. **Empty is not an error; it is the same answer a session that has genuinely done nothing gives.** The tool that reaps abandoned sessions therefore had a test that, for those CLIs, could only ever answer "abandoned" — so a working session that was merely busy when its message timed out was liable to be shut down, which is precisely the outcome that tool's own design notes call far worse than the mess it exists to clear. There is now one place that knows where each CLI keeps a transcript and where the session's identity sits inside that path, checked against the registry by a test that fails the build if the two drift. Six of the layouts were confirmed by taking a real session's identity off a real machine and requiring it to find that exact file; the ones that could not be confirmed say so rather than guessing. **A bug of the same family was caught in the new code before it shipped**: the pattern used to search another machine over the network relied on a wildcard that the plain shell there does not understand, so it would have found nothing on three of the CLIs — silently, and read as "this session never wrote anything." It was caught by running the command rather than reading it.

- **Restarting the app used to drop you onto the web page of whatever session you were in, with its terminal blank — and it was one line deciding it.** When yggterm starts it works out which session you were last on and which surface to show. The code that rebuilt that session's address always wrote it in the form used by one particular agent CLI, because the address it was rebuilding from does not say which CLI wrote it. Every Claude Code row was therefore filed under one name and looked up under another, so the lookup found nothing — and *two* things follow from finding nothing, which is why the symptom came in a pair. The surface choice fell back to the web page, and the terminal was never asked to start, so switching back by hand showed an empty one. The warning was already written one function away, on its neighbour: *the scanner already knows which CLI wrote the file; re-deriving it here means guessing.* **A second, independent fault in the same gate** required a liveness flag that the save path deliberately strips, because a running process cannot be asserted alive across a restart — measured on a live machine, **0 of 1,483** saved sessions carried it, so that half of the condition was false on every restart regardless. It now asks the question that survives a restart: was this row restored as a live session. **Proven on the machine it affects.** A new record reports the decision itself — what was saved, what the row prefers, whether it supports a terminal, and both liveness readings side by side — because no instrument previously said which of four candidates chose your surface. On the desktop host, across two restarts on two builds, with a Claude Code row active: *supports terminal: yes, decided: terminal*. That field can only be yes if the lookup found the row, which is the exact lookup that used to miss.

- **The tools that manage agent sessions were calling most rows by the wrong name — and for five of them, by the same wrong name.** Every one of them worked out which session a row was by taking the last piece of its address, which is right only when the address happens to end in the session's id. A running session's address does end in it, which is why this held up for so long: the rows these tools touch most are running ones. **Rows at rest are addressed by the file they are stored in**, and that file is named however the CLI that wrote it chooses — sometimes the id decorated with a timestamp, and in one case the same file name for every session, with the id in the directory above. Measured against a live machine: **of 281 session rows, 246 were being called something that was not their id, and five collapsed onto a single shared name.** The consequences were quiet ones. A lookup for a session by its real id simply found nothing, so a notification about a stuck session landed on the tool that noticed it instead of the session that needed attention — which is worse than no notification, because it looks like it worked. The guard that stops these tools typing into a session a **person** is using is keyed by id, so for those rows it could not match, and five different sessions shared one identity for every purpose at once. **The id was never missing:** yggterm resolves it properly through the CLI registry, which knows that one store names the session's directory and another its file name, and publishes the answer on every row. The tools now ask for it instead of deriving their own, which deletes a second, worse copy of a question that already had an owner.

- **The report explaining an unreadable answer from the terminal server could kill the app instead of printing.** When a response cannot be understood, yggterm quotes the first part of it back so the failure is diagnosable at all — and it was cutting that quote at a fixed number of BYTES, which lands in the middle of a character as soon as the response carries an accent, a dash or an emoji. The result was a crash raised *inside the error handler*: a recoverable failure became a fatal one, and the message that would have explained it was what ended the process. **The case most likely to arrive here was the most likely to trigger it**: anything not valid text is converted for display first, which turns every unreadable byte into a three-byte replacement mark — so binary noise on the wire, exactly the thing that fails to parse, arrives as a dense run of multi-byte characters and a fixed cut lands inside one of them about two times in three. It now cuts by characters, and the length test asks the same unit the cut does, so the trailing `...` can no longer claim there was more when there was not. Nobody had hit this — which is a statement about what has been sent down that socket so far, not about safety. The two copies of the quoting code are now one, and the repair is pinned by a test that slides a multi-byte character across every byte offset around the cut, because a single probe can miss simply by landing on a boundary.

- **And a second cut of the same shape, in the code that recognises an agent process by name, was made unable to fail.** Linux hands back a running program's name cut to fifteen bytes, so comparing a longer name on its first fifteen bytes is correct — but it was written as a text cut, which crashes if the fifteenth byte falls inside a character. It could not happen today, because every name in the table happens to be plain ASCII; that made it a crash guarded by a list people edit rather than by the code that depends on it. The comparison is now done in bytes, matching what the system actually did, and the assumption is checked against the real table instead of being left as a remark in a comment.

- **A terminal that showed you nothing while holding forty-one lines of text — caught, for the first time, in the diagnostic log rather than on a screen.** With the new paint tracing running on a live machine for 38 minutes: 31 session mounts, 16 of which built a surface at all, 15 of those drew everything they held — and one did not draw a single row. The bytes arrived, the canvas accepted 32,871 characters of them, and the renderer never ran; four seconds later it still had not. **And the app had already concluded the opposite**: an internal check named for painting actually tests whether the terminal's page elements exist, and it had declared the session painted 611 ms earlier — which is what tells the recovery machinery to stand down, on the one session that needed it. That check is right eight times in nine, which is what makes the ninth reading dangerous rather than merely wrong. The cross-check is now a standing column in `scripts/paint-chain.py` instead of something a person has to go looking for. **The freeze also became a number**: the settle timer reports how late it was, and on that machine it ran up to 1.3 seconds late, more than a quarter of a second late on 6 of 21 mounts — a second in which the interface was not running at all, which is what "it ghosts and freezes when I switch" looks like from inside.

- **The app can now say whether YOU changed sessions or it did.** Yggterm could see that rows were being torn down and rebuilt behind your back, and could not tell whether the session you are looking at also changes on its own — because a person clicking a row and the app switching by itself produced exactly the same record. Every change of the active row now carries WHY: a click, a key, a start-page card, the control plane, a launch, a restore, or the app repairing itself after the row you were on disappeared. **The reason is a required argument, not a log line** — the active row has exactly one place it can be set, and code that changes it without saying why does not compile, because an unexplained switch and one nobody instrumented would otherwise look the same. Re-selecting the row you are already on is not a switch and costs nothing; it is counted and reported alongside the next real one. Three ways to misread the new record were found while proving it works and are written down beside it — the clearest being that a tool driving a synthetic click reaches the same code a hand does, on purpose, so "a person did this" means "this came through the click path", and the request that drove it is visible on the same timeline. Costs 1.2% of the diagnostic log.

- **Upgrading no longer takes a still-running terminal server's address away from it — which had been leaving live sessions that nothing could reach.** When a new version starts it points the old versions' names at itself, so anything still asking for an old one is rescued rather than stranded. It checks first whether somebody is already answering on that name, and leaves it alone if so. The check treated every failure as an empty line: a server too busy to answer inside the deadline, one still starting up, a timeout, a permission error — all read as "nobody is home", and the response to that is to delete the name and re-point it. **Deleting the name of a socket somebody is listening on cannot be undone**: it keeps running and keeps accepting, but no address reaches it ever again, and neither can any of the sessions it owns. Measured on a build machine minutes after an upgrade: two running servers still bound to their own names, both of those names now pointing at the newest one, so three names reached one server and two servers were unreachable. Sessions they owned were then refused by the wake watchdog on every pass as "cannot read this screen" — correctly, over an instrument that had gone blind. The check now has three answers instead of two, and only the kernel positively refusing the connection counts as empty. A connection that is accepted but does not answer is somebody, whoever they are. Stale names left by servers that really did exit are still reclaimed as before.

- **And the sweep that names running servers now counts only the ones serving the same home**, so sandbox servers running under private homes on a build machine no longer show up as coverage this sweep was supposed to have and did not — a permanent false shortfall is how a warning teaches people to ignore it. On the machine above it now reports three servers, one reached, and names the two that genuinely cannot be reached.

- **A session jammed by the watchdog's own unsent text can be recovered again, and the two notes telling you how were pointing at each other.** When a wake message lands in a composer and its Enter never does, the message sits there unsent and the session is refused every pass afterwards — correctly, because nothing may type on top of text it cannot account for. The way out was a cleaner that has since been deleted, and deleted for good reason: it was firing an interrupt into a live session every five and a half minutes for three hours. What survived the deletion were two comments, one in each of two tools, each naming the other as the place the remedy lives. Following either arrived nowhere, which is how one session sat refused for half an hour with an escalation naming a tool that could not have helped. There is now a real one: it delivers the stuck message if the terminal can still vouch for the line, clears it if a handover wiped that record, reads the result back rather than reporting the request, and refuses anything that is not character-for-character the watchdog's own text — because a composer holding something else may be holding your sentence.

- **And the reason such a session could never recover on its own is now measured.** The safe way to press Enter is to press it only if the line still reads exactly what was typed — compared against the record the terminal builds from the keystrokes it forwarded. That record is rebuilt from empty whenever a newer process adopts the session, so after a handover the comparison is nothing against four hundred and fifty-eight characters and the Enter can never fire. Confirmed on a live session: the screen visibly held all of it, and the terminal answered that it held none.

- **The check for "is anyone mid-sentence in there" now survives a daemon handover, everywhere it decides whether your line lives.** It had two independent readings — the keys actually typed, and the composer as drawn on screen — and only one consumer was using both. The other three were on the keystroke count alone, which is rebuilt from zero whenever a newer daemon adopts a session: so a session that changed hands reads *clean* while your unsent sentence is still standing in it, and the release takes a handover every hour. Those three are the ones that matter — the sweep that says whether an upgrade is safe to take, the test for whether a session may be migrated, and the refusal that stops a tool typing into a composer you are using. Two readers deliberately keep the keystroke count and now say why in the code: they ask the question *after* typing a marker of their own, so reading the screen would make them mistake their own probe for you.

- **And the sweep that reports whether anything is holding unsent text no longer claims to have asked every daemon when it asked one in four.** It fans out over sockets, and an upgrade replaces the older sockets with links to the newest — so several daemons collapse onto one reachable path and the rest are not silent, they are invisible, which its "nobody failed to answer" count could not distinguish from success. Measured on a host running five daemons: the old build reported *clear* and *nobody unable to answer*; the new one reports *blind*, names the four processes it never reached, and prints how many daemons are actually running. A daemon that is running and was never reached now counts against the verdict, and when the process list itself cannot be read the count is blank rather than zero — an unverifiable claim must not look like a confirmed one.

- **The watchdog that wakes idle sessions now picks up its own fixes, instead of running whatever code it happened to start with.** It is a loop that nothing restarts, and the one check it had for "am I running the current version" ran at startup — the single moment it is least likely to be false. Measured: the loop came up at 17:52 from a checkout that was current, the fix for a fleet-wide wake outage landed at 18:12, and at 19:45 twenty-three sessions were still unwakeable behind one account's exhausted credit balance because the running process predated the fix by twenty minutes, with its own log reporting a clean source throughout. Restarting it by hand fixed everything on the first pass. It now compares the file it is executing against the file on disk between passes and steps into the new one, keeping the same process id so every reader that tracks it stays correct; a copy that does not compile is left alone and retried, because a half-written file would otherwise take the watchdog down where nobody is watching.

- **And a fleet-wide wake freeze is now lifted the moment its own reason stops being one.** Running out of credits on one session used to freeze wakeups for every other session, on the reasoning that the limit is account-wide — true for a timed limit that a wait clears, false for an exhausted balance, which a wait does nothing for. That was split so a balance freezes only the session that hit it. But the record already written by the older code stayed in force: on the very restart that recognised the balance correctly and suspended that one session as designed, **eighteen others stayed frozen for another sixteen minutes behind a freeze armed from the very same message.** A standing freeze whose own recorded reason this code no longer reads as account-wide is now released rather than waited out. A freeze from a genuine timed limit still holds everything, and one a person declared by hand is never touched.

- **The terminal can now say whether a session actually got painted, instead of only that it started to.** Opening a session builds a fresh, empty canvas and then fills it, and until now every instrument in the app counted activity in a terminal already running rather than watching the boundary between the two — "the terminal mounted" and "your text is on screen" were the same event to all of them. That is exactly where the reported ghosting and half-drawn screens live: nothing has to fail for a viewport to be blank, because it *starts* blank. Three new records per session-open close it — the moment the blank surface exists, the moment the first characters reach it (split into accepted, parsed, drawn), and a check a second later asking how many of the rows this terminal holds text on have actually been drawn. **A count of frames could never answer that**, because the renderer only redraws the rows it thinks changed, so a screen showing two lines out of fifty has the same frame count as a healthy one. Measured on a test rig: the wait between an empty canvas and the first characters is **97% waiting for the session to say something and 3% drawing it**, three costs that used to be one number. `scripts/paint-chain.py` prints the whole chain, one line per open. **The probe was wrong twice before it shipped, both times in the flattering direction** — it first timed the canvas painting itself *empty* and called that "the text arrived", and it then counted those empty repaints as rows drawn, which would have hidden precisely the half-drawn screens it exists to find. It costs 1.6% of the diagnostic log, and it is bounded by how often sessions open rather than by how much they print.

- **A watchdog no longer reads its own delivered messages as something you left half-typed — which had made nineteen rows permanently unwakeable.** The agent CLI marks its composer with a glyph, and marks every message it has *already delivered* with the same one; every reader of "is there unsent text here" searched the whole screen for it. So a wake that WORKED read back as leftover text in the composer for as long as it stayed on screen — and nothing clears a transcript, so **each wake that succeeded made that row refuse every later one, for good.** Measured over one afternoon: 434 consecutive refusals, an interrupt fired into a live session every five and a half minutes for three hours, and a capture file grown to 172 KB by re-saving the same 1,978 characters. Beside it, the same detector was making two decisions that disagreed: the writer typed its message, could not see it on screen, correctly declined to press Enter — and then typed **another copy** on the next pass, because "I cannot see it" licensed *do not send* and *type again* at once. Rows were found holding a dozen unsent copies filling the viewport. The composer is now read as a **row** on the rendered screen rather than as text somewhere on it, a message that could not be confirmed is completed on the next pass instead of retyped, and Enter is pressed through the conditional form that fires only if the line still reads exactly what was written.

- **And the rule that told a person's typing from the CLI's own chrome had stopped being true.** It turned on one bit: the CLI drew its placeholders dim and your typing bright. Measured again on a live row holding a visibly unsent sentence, that sentence is now drawn dim as well — so the check answered "nothing typed here" over somebody's words, which is the direction that costs a sentence rather than a delay. It was also being fed the escape stream that paints the screen rather than the screen itself, where a 65-row display arrives as four lines. The check is deleted rather than patched, along with the tests that made it look healthy — every one of them fed it the composer alone on its own line, the one shape the real stream never produces. The daemon answers now, from the keys actually typed and from the rendered composer row together, and a daemon too old to answer says so instead of saying "nothing".

- **A conditional Enter reported success when nobody had pressed it.** It carries no text, so a daemon that never evaluated the condition — because it does not hold that row — replied to a write of nothing at all: nothing refused, nothing typed, and the reply read `accepted: true`. A tool reading that believed its message had been sent while it sat unsent in the composer. The reply now carries whether Enter was actually pressed. The same guard was being **dropped entirely** when a write was passed to an older daemon that still owns a row, so it was silently doing nothing for exactly the sessions a version-coexisting fleet keeps alive longest; it now travels.

- **The agent-CLI matrix now reports what a launch will find, not what an `ssh` happened to inherit.** It asked each remote machine which CLIs it had by running a probe over a bare `ssh` and walking that process's own `PATH` — which carries neither your own bin dir nor the yggterm-managed one a launch prepends. One machine reported **one CLI of ten** while a session launched by yggterm was running on it under a CLI the matrix called missing, and the modal offered to install the eight it already had. The report is now built by the same resolver the launch itself consults, so a cell and the click it describes cannot disagree. Measured on two machines against ground truth of 10/10: 1/10 and 7/10 before, 10/10 and 10/10 after. **Wrapping the probe in a login shell — the obvious fix, and the one the bug report proposed — is not enough:** it recovers your own bin dir and stops there, leaving the managed dir invisible, which on the second machine still read 7/10. Sharing the resolver is what closes it; sharing the shell is not. The matrix's local column is unchanged and still reads the running process's `PATH` — it is rendered on the interface thread, where consulting a login shell would mean a subprocess per redraw — and that gap is now tracked as its own bug.

- **A tool that types into your row can now press Enter only on the text it actually typed.** Typing a message and sending it are two separate writes, and anything you type in between gets submitted glued to the injected text — which is what happened: a supervision tool's text was spliced into the middle of a half-typed sentence and sent, because its own guard checked an empty line while those keystrokes were still in flight. `server terminal write --submit-iff-line-equals <text>` presses Enter only if the composer already reads exactly that, and refuses otherwise. It compares what has actually been sent to the terminal rather than what has appeared on screen, because the screen lags — and the refusal reports lengths, never the text, since the line it is refusing about may be yours. One gap remains and cannot be closed from the daemon: a keystroke still travelling from the app has not reached it yet.

- **A row quietly running a background agent no longer looks like one you left half-typed.** The CLI draws a dim line in its *empty* composer describing the task, plus a `← 1 agent` footer, and on a screen reading that is indistinguishable from a message somebody typed and never sent — the misread cost real time, and two probes agreed with it (a lone Enter correctly does nothing on an empty composer, so it looked stuck). `gate-screen` now reports the signature outright, so a reader can tell chrome from a draft without guessing. The write guard was believed unfooled because it decided on whether the first visible character was drawn dim. **That has since been measured false in both directions and the guard has been replaced** — see the composer entry below.

- **A once-a-second background tick stopped re-drawing the whole interface for nothing — and it was doing it precisely while you were using the app.** The tick that watches the input gate and keeps a restore card's bar moving skips itself when it has no work, but both of its "have I anything to do?" questions were broader than the work behind them. The gate half asked whether *any* row had a clock running, while the tick can only ever act on the row you are looking at — so one entry left behind by a row you had switched away from kept it awake for the rest of the session. And it could only be cleared by leaving the terminal view, selecting a non-agent row, or **unfocusing the window**, so the cost persisted exactly while you were working and vanished the moment you looked away, which is why it never showed up on an idle machine. The card half asked whether a card was on screen rather than whether it would change, so every long-lived card cost a full re-draw per second for its whole life. The one card that genuinely animates — the restore progress bar with its elapsed timer — is unchanged.

- **A terminal that opens onto a black canvas now asks again, and says so if it cannot.** The screen seed was a one-shot task whose de-duplication key was consumed when it was SPAWNED rather than when it succeeded, and nothing in that key changes when the daemon becomes readable — so a single empty answer taken during a daemon adoption stranded the row for the life of the mount. Measured: 13+ minutes of blank viewport while sibling rows pulled full screens through the same daemon ten seconds later, against a control case where a second request eight seconds after the empty one converged. The seed now re-asks on the same doubling backoff the declare plane already uses (2.5 s to a 60 s ceiling, six re-asks), hands the arm back if the row leaves the screen, and on exhaustion refuses in words — a card, a queryable `retained_rehydrate_refused` event, and the empty-surface verdict recorded so the existing recovery lane re-arms with a different read verb. **An empty answer is not a durable answer**, which the declare plane knew and the screen seed did not. The empty answer itself is now on the queryable trace plane too; it was the only witness to the blank window and could be found only by reading the file trace by hand.

- **A session that stops to ask you a question no longer reads as "working".** An agent CLI raising an interactive picker is still mid-turn, so the daemon reported it busy and every surface agreed — while the picker itself reads single keys, so typed sentences produced nothing anywhere and the row felt completely deaf, on precisely the session that was waiting for an answer. One such wait went 27 minutes. `awaiting_user_choice` is now a fourth state beside working / idle / limit-wait, detected from the CLI's own picker footer, and it takes precedence over "working" on the sidebar dot, on the metadata Status ("asking you a question") and in `gate-screen`, which prints an explicit STOPPED line because here a `working: true` reading is the misleading one. Raising a question puts up a card naming the keys that answer it, and a background row also raises the OS notification; answering it clears the card. Typing is deliberately NOT blocked: the options are numbered and one of them takes free text, so swallowing keystrokes would break the only way to answer.

- **A slow webview no longer freezes the whole interface once per batch.** The gate that waits for the webview to acknowledge an edit batch stops every render, effect and background task while it waits, and it waited the full two seconds every time — 13 times in one 17-minute stretch, felt as dead keystrokes. It now waits as before for the first couple, then stops freezing a webview that is already several acknowledgements behind, and reloads the page only if nothing is acknowledged at all for a sustained streak. **A timeout was never proof the interface was stale:** the edits are applied before the acknowledgement is sent, so an acknowledgement that arrives late means the webview was merely slow. Those are now counted separately (`webview_edit_acks_late`), and a single late one resets the streak, so a slow webview can never be reloaded.

- **A daemon that loses the startup race can no longer destroy the winner's handoff listener.** The pty-handoff listener bound — unlinking the socket path unconditionally — *before* the server-socket lock was checked, so a starter that then lost the lock exited leaving the path pointing at its own dead socket. Every retiring predecessor thereafter dialed the corpse into `Connection refused` "before the commit point", and no drain could converge: measured live, four losing starters re-broke the path at ~15 s intervals while a predecessor with 21 preserved PTYs — agent lanes and the user's own seats among them — knocked once a minute for an hour, unreachable by every input channel. The lock is now acquired before the listener binds; a loser exits having touched nothing.

- **Settings now answers "which agent CLIs are on this machine, and may yggterm install the rest?"** Measured across the fleet: one host carried all nine agent CLIs and the host beside it carried none of the eight non-Claude ones, and no surface anywhere reported the difference — it surfaced only as unrelated-looking symptoms (a kind that refused to launch, a spawn that could not be model-pinned "because the CLI is not installed locally"). A second Settings button, directly after the launch-flags one, opens a per-machine matrix of every registered CLI with its presence, and a primary action that installs everything missing. Because these are third-party programs fetched from their own vendors — one of them by running a vendor install script — the licence acknowledgement sits above the matrix that shows what would be installed and where, and nothing is fetched until it is given: consent to an abstraction is not consent. Consent has three states, not two, because "declined" and "never asked" must behave differently, and an unreadable settings value degrades to "never asked" rather than to permission. Presence is a lookup and never an execution (one vendor CLI unpacks 166 MB on first run). Every machine reports its own, each answering for itself; a host that has not been contacted, or whose yggterm predates the verb, reads "not probed" rather than "missing", so the button never offers installs against a host nobody has heard from. Spec: `docs/spec-agent-cli-install-modal.md`.

- **The start page header, the sidebar and the `ls` verbs count one universe again.** The GUI's local tree scan was handed the yggterm home (`~/.yggterm`) instead of the home the agent stores live under, so it walked `~/.yggterm/.codex/…`, found nothing, and every local durable session without a live row silently left the sidebar and the start page — the header read four fewer than `server startpage ls` on the same host, forever. "Which home do the stores live under" now has one owner (`agent_store_home`), read by the tree builder and all four verb sites. The header also counted a terminal-recipe document among RECENT WORK, which no verb counts; the page's universe is durable agent sessions only, and recipes stay reachable from the sidebar tree.

- **A row served by another daemon no longer freezes everything else while it answers.** Every request is served under one lock, and reading a row whose PTY belongs to a different daemon made that second round trip from inside the lock. Measured over 85 minutes on a busy host: 204 slow lock waits, 54% of them this one read, the worst 68 seconds — during which every other request on that daemon queued behind it. The condition is created by the update mechanism itself (after an update, rows are still owned by the previous daemon), so it recurred on whatever schedule updates land. The target is now resolved under a brief lock which is then released, and the round trip happens with nothing held.

- **A corrupt `server-state.json` no longer bricks the daemon, and the recovery says what it did.** Any unparseable state document stopped the daemon before it bound, and nobody ever saw why: the parse error goes to a spawned child's stderr, so the GUI reported only `local yggterm daemon did not become reachable` and the trace showed `spawned_daemon_exit code:1` — a dead app with no cause, for a fault whose remedy was deleting one file. The realistic trigger is not operator error: a truncated document is what a mid-write crash, a full disk or a power loss leaves on a 2.2 MB file that is rewritten whenever state changes and that holds your sessions. The remedy was already on disk and unread — every persist leaves the last *different* state in `server-state.previous.json`. The daemon now falls back to it, preserves the unreadable document verbatim as `server-state.corrupt-<ts>.json` rather than overwriting it, and reports the substitution in `server status` (`persisted_state_recovery`) plus a `ytrace` incident naming both files. **Recovering quietly would have been its own data loss** — the row list comes back a generation old — so the recovery is loud by design, and the lost-row figure is reported as an *estimate* because a document that cannot be parsed cannot be counted. With no usable backup the original parse error is returned unchanged rather than starting with an empty row list.

- **The terminal no longer stops reading your keystrokes while it waits on the daemon.** The event loop ran the daemon read to completion before it would look at input again, so a slow read held typing — up to the 10s request timeout — along with resize, clipboard and focus. Measured across an identical 6s daemon stall: the old build recorded a 5,964 ms block, the new one recorded none. A new `input/loop_block` probe reports which branch held the loop, because the existing keystroke probe is emitted *inside* the blocked branch and could never see its own stall.

- **Agent CLIs fill the whole terminal again.** Eight CLIs were shrunk to a 120×40 PTY on the theory that they render narrow. Measured against the daemon's own terminal parser, given a 173×63 grid, Grok Build paints to column 171, OpenCode to 172 and Pi to 173 — they fill whatever they are given, and the one CLI that really is narrow was unaffected by the clamp. Restarting a row re-applied it with nothing to undo it, so after every daemon update the affected rows painted into a corner of the window for the rest of their lives.

- **A daemon request is bounded end to end.** `set_read_timeout` bounds one read syscall, not the request, so a peer answering slowly but steadily was never timed out; two waits ran 41.6s and 68.8s past a 10s budget. `TcpStream::connect` had no timeout at all.

- **A self-minting CLI's session now survives a restart, which is the handoff yggterm exists to perform.** `muse` and `agy` mint their own session ids, so the uuid a row carried was one their store had never held — and only codex and Claude Code had a runtime-identity rebind, both hardcoded to one `SessionKind`. Every later CLI kept the phantom forever: `muse resume <phantom>` exits 1 (the PTY dies at open, so nothing persists) and `agy --conversation <phantom>` warns and starts a **brand new conversation at exit 0**, silently replacing the user's session under the same title. Rows are now bound to the id their CLI actually minted, resume refuses an id the CLI's own store denies (re-birthing instead, with an `agent_resume_miss` incident traced before the CLI runs), and the binding survives the restart it exists for. Descriptor-driven throughout — `store_membership_index` and `live_session_marker` — so a tenth CLI is a table row rather than a branch. ⛔ Antigravity's `conversation_summaries.db` is NOT authoritative: a CLI-created conversation is absent from it while remaining fully resumable, so membership reads the per-conversation artefacts instead.

- **A row over a dead launch process no longer reads as idle.** A launch that died before reaching its CLI kept `launch_phase: Running` over a corpse; a write to it answered a bare "write failed" that named the symptom and never the cause. It now answers *"this row's launch process has exited…"* with the last screen line, marks the row failed, and traces `launch_process_exited`.

- **Local codex, qwen and grok rows are no longer labelled Muse on the start page.** Its kind hand-list spelled three registry slugs wrong and had no arm for the codex family, then defaulted anything `local://` — the birth scheme every local CLI row uses — to Muse. Both surfaces now share one registry-derived `session_kind_for_row`.

- **A heartbeat no longer creates a web surface.** The viewport's `heartbeat`/`seen` path could mint a fresh webview via the live OSC declare while replaying scrollback (cursor-0 `open→seen` on a dormant session), dropping the user into an unexpected webview when an agent navigated. Only `open` may create a surface now; the daemon-rebuild path is age-checked (30s) and `f2857e8b` keeps the palette `.clone()` fix. Verified `cargo test -p yggterm-shell --lib web_surface` 74 passed.

- **yggtopo Dash now shows the fleet on Yggdrasil hosts.** On the GUI host the relay `seat-membership.json` was `{}` so Dash reported `0 live` while the daemon held 53 `live_sessions`. It now falls back to the daemon ground truth (`server snapshot` per `yggterm-diagnostics`, 54/54 there) and renders the 5-min Ring sparkline `▁▂▃▄▅▆▇█` (1s bucket, `Last 60s` table) — proof bundle `artifacts/demos/unreleased/ytop-dash-fallback-55e374a` with `--backend os` screenshots. Companion `yggtopo` commits `55e374a`/`017ef16` (Top `Daemon Cost` 4.5× sharing win + ZFS IOSTAT live).

- **Muse Code sessions now appear in Startpage, cwd-tree and title pickers.** Muse has been installed fleet-wide since 2026-08-08 but its store (`~/.local/share/muse/sessions/**/session.jsonl` + `session-index.db`) was not scanned, so the last five sessions were Muse and the tree showed no `M_` rows. It now scans with `session-index.db` `workspace_root→cwd` and `route_facts.cwd` fallback, excludes `/subagent/` and `/tool-outputs/`, and renders `M_ #86198f`. New `server cwdtree ls` groups the same scan by `cwd`; `server titles/startpage/cwdtree ls` now report pre-limit `durable_count` and `group_count`, and the `check-titles`/`check-cwdtree`/`check-startpage` oracles pass.

- **`--limit` on the trace commands was ignored, so every request returned the
  same 200 lines.** Asking for 50 and asking for 2000 both gave 200, with no
  error to say so, which left about **four seconds** of history to diagnose
  from on a busy machine. The flag is now honoured on all four trace commands
  and on both programs, and a value that is not a number is refused out loud
  instead of quietly becoming 200. Asking for 5,000 lines now reaches back
  **100 seconds** instead of 3.7.
- **A row's summary now describes that session, instead of a plausible project
  nobody here is working on.** Summaries, titles and précis are written from a
  session's own transcript — but the reader that fetched it only understood one
  agent CLI's file format, and a file it does not understand it reports as
  empty rather than as unreadable. So for every Claude Code session the
  summariser was handed nothing, and, asked for a paragraph about the work, it
  wrote a confident one about work that never happened. The reader now handles
  whichever CLI wrote the file. Summaries already stored that way do not
  correct themselves — a fluent invention does not look like the junk the
  refresh path watches for — so `scripts/audit-summary-grounding.py` finds them
  and `--clear` deletes them, after which they regenerate from the real
  transcript.

- **A row on another machine is now summarised from the session, not from its
  first sentence.** Summaries for those rows were written from the one-line
  preview the machine list uses — measured at around 120 characters, the opening
  of the session's first message. Asked for a paragraph about the objective, the
  progress and the blocker with a single real sentence to go on, the model kept
  that sentence and made up the rest, which is why the results read as
  convincing rather than obviously wrong. The transcript is now read first, and
  the preview is a last resort.

- **When there is genuinely too little to summarise, there is now no summary.**
  A description that is missing is honest; one that is invented answers the
  question wrongly and gives no sign it is guessing.

- **Removing a wrong summary now actually removes it.** A row's cached
  description had three homes, and deleting it from the one that generates it
  left the other two serving the old text — so a summary that was wrong stayed
  on screen no matter what was cleared. Worse, that stale copy was the reason
  nothing replaced it: a new summary is only written when the old one is missing
  or obviously junk, and a wrong-but-fluent one is neither, so it kept itself
  alive. A refresh that finds no summary now clears the cached one, and a
  freshly read summary outranks the cache instead of the other way round.

- **A summary can no longer be the request that asked for it.** Some rows wore
  a fragment of the summariser's own instructions as their description; that
  text is now recognised as the placeholder it is.

- **The command that pulls a lost session back into the list now works from
  either program.** Reconnecting a session that has dropped out of Live
  Sessions answered from one of the two programs only, and reported the command
  as unknown from the other — which is the program most people have on their
  path. It was the last command on that surface that still differed between
  them; all of them now answer from both.

- **Three more commands now work from whichever program you type.** The
  command that shows what the restart gate is looking at, the one that declares
  a hand-off so a pending upgrade can land at a quiet moment, and the headless
  browser plane all answered from one of the two programs and reported the
  command as unknown from the other. None of them involves a window, and the
  hand-off one is typed by the very sessions that had the wrong program on
  their path. All three answer from both now.

- **A session opened in a folder that only exists on another machine now says
  so, instead of quietly starting somewhere else.** Opening a session in a
  directory this machine does not have has always been allowed to proceed —
  it falls back to the nearest folder that does exist, and then to your home
  directory — but nothing said that had happened. The row went on describing
  itself as being in the folder you picked, so a session that was really
  running in your home directory looked, indefinitely, like one that was
  working where you meant. The launch now prints what it did, and the row's
  description leads with the correction instead of the claim.

- **Asking either program for the list of running background services now
  works.** The census that reports every service on the machine — which
  versions are running, how long, how much they hold — answered from only one
  of the two programs; the other reported the command as unknown, though the
  answer involves no window and nothing that program lacks. Both answer it now.

- **Five commands came back that had silently stopped existing.** A change
  earlier the same day merged two copies of the command dispatcher into one, and
  five commands did not survive the merge — reading a session's screen,
  scrolling it, switching the reading view's layout, setting the theme, and the
  whole sound surface. Nothing failed while they were gone: they simply answered
  "unsupported command", the code that implemented them was still there and still
  compiled, and the built-in help had been rewritten in the same change, so it no
  longer promised them either. The most expensive one was reading a session's
  screen, because the watchdog that wakes stalled sessions uses it to check what
  a session is showing before typing anything into it — with no way to look, it
  correctly refused to type, and stopped waking anything at all.
- **A command that nothing can invoke now fails the build.** Two checks: every
  command handler must be reachable from the dispatcher, and every command module
  must be reached at all. Run against the change that lost the five, they name
  all five and nothing else.

- **A row you opened an app in no longer disappears when you close the window.**
  Rows made by launching an app were treated as scratch: the software decided
  what was worth keeping from the row's type, and an app runs inside an ordinary
  shell, so a whole group of app rows someone had deliberately arranged could be
  cleared away by closing the window. Nothing on screen said those rows were
  disposable, and from the outside nothing about them was. A row created by
  launching an app is now kept by default, exactly like an agent session. Rows
  you did not ask for — a scratch shell, or one a tool explicitly marked as
  temporary — still close with the window, which is what that tier is for.
- **An app row now comes back as the app, instead of as an empty prompt.** The
  record kept which app and which action the row was, but it used that
  information once, on the first restart, and then forgot to write it down
  again — so the row survived one restart and came back blank on the next. A
  second fault hid underneath: the step that rebuilds the app's command only ran
  for rows that keep a transcript on disk, which agent sessions do and app rows
  do not, so the rebuild never ran for the only rows it was written for. Both
  are fixed; a restarted app row returns running its own app.
- **You can now ask where a row went.** When a row leaves the list, the software
  writes down which row it was, what it was called, when it went, and why —
  either somebody closed it, or the window closed and the row was not marked to
  be kept. Until now the only trace of a row being cleared away was its absence,
  which reads the same as never having existed, and that is what turned one
  accidental loss into a permanent mystery. Ask with `server rows departed`.
- **And the rows lost on 13 August were never closed at all.** They were left out
  of the file the next background service reads when it takes over, so that
  service never learned they existed — while the old one still had them and still
  listed them, which is why the two disagreed and why nothing recorded a closure.
  Rows kept by default no longer reach that step, and any row that does now leaves
  a record naming which check dropped it.
- **The document editor's page is back.** Opening a document row showed an empty
  viewport — or, worse, the row's own shell output apparently rendered as the
  document — while the file list beside it, the word and character counts and the
  view controls were all correct. The page itself never drew a single character.
  Three of the page's internal markers were written in a form the browser engine
  rejects outright, and refusing one of them made it abandon everything it was
  told to draw afterwards, permanently, without reporting a failure anywhere a
  person could see. The markers are now written in a form it accepts, and a test
  fails the build if that form is ever reintroduced anywhere in the interface.
  The two long-standing reports of "the document area is blank" and "the document
  area is full of garbled text" were one fault, not two.
- **A terminal no longer keeps drawing underneath the document that covers it.**
  It had been made unclickable but was still painting, which is why a page that
  failed to draw showed the terminal instead of showing nothing.
- **Screenshots of a document page now show the document.** A document row is
  still a shell underneath, so the screenshot tool treated it as a terminal and
  painted the terminal's contents over the page — meaning the one instrument used
  to confirm what is on screen was showing something else.

- **The diagnostic that was supposed to watch for slowdowns was itself one of
  the biggest things running.** Every time two parts of the background service
  wanted the same resource at the same moment, it wrote three lines to disk
  about it — tens of thousands of times a minute, and to a file nobody was
  reading. It now keeps a running tally in memory and writes a single summary
  once a minute, while still writing a full line for any delay long enough that
  a person would notice it. Measured on the live machine: **493 times less
  written**, with the rare, genuinely slow events still recorded individually.
  It also records those delays in microseconds rather than milliseconds — the
  old unit was too coarse for what it was measuring, so nearly every entry read
  as exactly zero.
- **A background service can no longer retire while a program is still attached
  to it, and a leftover staging folder no longer stops commands from working.**
  The set of attached programs is kept as one small file each inside a folder,
  and the write that publishes them stages through a `tmp` sub-folder in that
  same place. Two parts of the software walked that folder and disagreed about
  what a sub-folder means: one skipped anything that was not a plain file, the
  other tried to read it as a record. That produced two failures that look
  unrelated and share one cause. On a freshly created setup, every agent and
  script command failed outright — reporting that a directory is not a file —
  until the empty staging folder was deleted by hand. And because "I could not
  read the list" is deliberately treated as "do not retire, something may still
  be attached", a service whose staging folder happened to exist could never
  retire at all, which is the one thing a shutdown rule is not allowed to do.
  Underneath both sat a third problem pointing the other way: an unreadable
  folder used to be reported as an empty one, so a service could conclude that
  nothing was attached and shut down while a program was still using it. There
  is now a single walk of that folder shared by both parts. It skips only what
  it can prove is not a file, and anything it genuinely cannot read is reported
  as a failure to read rather than as an absence, so the three different
  questions — nothing is attached, this is not a record, I could not tell —
  get three different answers instead of one.

- **A running agent session appears in its folder again.** The sidebar shows a
  session twice on purpose: once under Live Sessions, and once inside the folder
  it is working in. The second one had quietly stopped appearing. Two separate
  pieces of code were each removing one of the two candidates for that slot —
  one dropped the saved-transcript row because the running row was going to
  cover it, and the other dropped the running row because a saved-transcript row
  existed — so between them they removed both and the folder came out empty
  while still displaying a count of what it contained. The only sessions that
  escaped were the ones with no transcript on disk at all, which is why the
  folder looked merely inconsistent rather than broken. One rule now decides
  what fills that slot.

- **Every app-control verb now works from both programs.** The command surface
  that agents and scripts drive was written out twice, once in each of the two
  programs that answer it, and the two copies had drifted: six commands existed
  in one and simply did not exist in the other, including playing a notification
  sound and setting the light or dark theme — neither of which needs a window at
  all. Asking for one of them from the wrong program reported that the command
  was unknown, while every other sign said the software was up to date, so it
  read as a missing feature rather than a missing copy. There is one list now,
  so a command that exists, exists everywhere. Two things that were quietly
  broken came out with it: answering a camera or microphone prompt with the
  request number written first failed as though no answer had been given, and
  the help text listed different commands depending on which program printed it.

- **One agent CLI can no longer be launched with another one's flags.** The
  flags a session is started with are configured per CLI, and they were being
  carried between machines in a single environment variable that named no CLI at
  all. Any launch composed afterwards read that one variable whatever CLI it was
  starting, so a permission flag belonging to one tool could be handed to a tool
  that has never heard of it — and because the flags are composed between the
  binary and its `resume` subcommand, the resulting command was malformed as
  well as wrong. Forwarded flags now travel as part of the request that asks for
  the launch, so they arrive attached to the CLI they were chosen for, and a
  launch on this machine reads only this machine's settings.

<!-- Known state at the 3.0.154 cut, recorded so a later reader does not find a
     red tree and assume it shipped unnoticed:
     · two launch-command tests failed on main AT THIS CUT
       (remote_resume_shell_command_wraps_prefix_and_cwd,
        stored_codex_litellm_sessions_use_litellm_resume_command).
       ✅ ROOT-CAUSED AND FIXED AFTER THE CUT — they were reporting a real
       kind-blind flag leak, and their own needle also read ambient host
       state. See the first entry above; nothing here is still red.
     · the daemon-side persisted-live-sessions work is NOT in 3.0.154; it was
       pushed to its own lane after this release was cut.
     · CORRECTION: 3.0.154 was first reported as causing no session deaths.
       One delegate session did die, 464 s after the release, ending mid
       tool-call. Cause not established. Do not cite this release as a clean
       counter-example to deploy-related deaths. -->

- **A machine no longer quietly accumulates background services forever.** After
  its program file was replaced on disk, a running background service handed its
  terminals to a fresh one — and then, five minutes later, did it again, and
  again, indefinitely, starting a brand-new service every time. One service was
  measured starting eleven of them in under an hour. It happened because the
  service asked a shared note on disk whether it had already handed over, and its
  successor tidied that note away as soon as it recognised itself, so the older
  one kept concluding it had never handed over at all. Each service now remembers
  its own handover, so it stops asking once a newer one is running. Machines left
  on for days no longer collect dozens of idle services, each taking a share of
  the processor.

  The same forgetfulness could also drop a service that was still holding live
  terminals into the shutdown path meant only for one holding none, which would
  have closed those terminals. That path now consults the service's own memory
  rather than the shared note any other service can erase.

- **A machine that takes its terminals back starts writing them down again.**
  Once a newer background service appeared, the older one stopped recording the
  state of its sessions for good — correct, because the newer one owned that
  record. But if the newer one then died and the older one picked its terminals
  back up, it carried on serving them while still refusing to record them, so
  those sessions existed only in memory: anything that stopped that process lost
  them for good. It now notices that nothing supersedes it any more and resumes
  recording, after about a minute of consistently seeing no newer service — long
  enough that a merely busy one is never mistaken for a dead one.

- **Updating no longer risks every session on the machine for two seconds.** When
  a new background service took over the running terminals, the old one handed
  them across and immediately quit — so for a couple of seconds the only process
  holding those terminals open was one that had just started. Anything that
  stopped it in that moment took every session with it, unrecoverably; seven
  agent sessions were lost that way. The old service now keeps holding the
  terminals open, without reading them, until the new one has proved it can stay
  alive — and if it cannot, the old service simply picks them all back up and
  carries on. Nothing is closed and nothing is retyped. Measured: an ordinary
  handover loses no output at all, and one where the new service is killed
  mid-swap keeps every session running.

- **An interrupted session is no longer left un-nudged (3.0.142).** When yggterm
  has waited half an hour to update and finally goes ahead anyway, it owes a
  `continue` to each session it interrupted. If that session's agent had not
  finished coming back up, the nudge was thrown away and never retried — the
  session got the interruption and none of the repair. It is now put back and
  tried again, within the same ten-minute window as before, and only when nothing
  was typed at all: a nudge that did land is still never sent twice.

- **Folding a group no longer hides its sessions from everything else (3.0.140).**
  Collapsing a group is meant to tidy the sidebar, and it did — but the same
  fold also removed those rows from the answer every background tool gets when
  it asks which sessions exist. With every group folded, nine live agent
  sessions became invisible to the supervision machinery at once, and one of
  those tools retired all nine on the strength of it while the sessions were
  healthy and working. The list now always reports every row and says
  separately which ones the sidebar is currently folding away, so tidying the
  screen can no longer make a session disappear. Folds still persist exactly as
  you set them.

- **A stale machine now fixes itself when you open yggterm (3.0.135).** If the
  running background service is too old and yggterm decides it cannot safely take
  it over, it used to write down that an update was owed and leave it there — and
  the only thing that ever reads that note is the old service itself, which on a
  machine far enough behind does not understand the note at all. One machine sat
  twelve versions behind for five and a half hours that way, and what the person
  at the keyboard saw was sessions they could not type into. yggterm now starts
  the up-to-date service itself, alongside the old one, and lets the old one hand
  its sessions over at its own pace. Nothing is closed, nothing is interrupted,
  and no terminal is lost.

- **A running yggterm can now say which source it was built from (3.0.133).**
  `yggterm --build-commit` could only ever answer for a file, and installing a
  new version replaces that file underneath the copy already running — so the
  question *"is the thing in front of me the build I just installed?"* had no
  answer. Now the running process says: the background service reports it in
  `yggterm-headless server status`, the window reports it in `server app
  clients`, and `server daemons` shows a BUILD column. A fleet deploy prints
  both planes side by side, so a machine whose files are current while its
  services are still finishing older work reads as exactly that, instead of
  reading as fully up to date.

- **A fleet deploy now names the source of every copy it finds, not just
  whether it matches (3.0.137).** The report used to say a version and a
  checksum, so two different builds sharing a version number showed up only as
  "these differ" — with no way to say which was which. Each copy is now asked
  directly, and copies too old to answer say so rather than being asked a
  question that would open a window on them.

- **A screenshot now says which authority decided it was safe to take
  (3.0.133).** The capture path asks the compositor whether this window is the
  one that would be photographed, and falls back to yggterm's own drawing when
  it is not. Previously it recorded that decision only when it refused, so a
  frame the compositor confirmed and a frame taken because the compositor could
  not be reached looked identical in the reply — and only one of those is
  trustworthy.

- **A daemon handing its sessions over now leaves its name behind (3.0.132).**
  Every yggterm version answers on a socket of its own, and a CLI started
  against one keeps asking for that exact name for as long as it lives. When a
  daemon retired, its name vanished with it — so an agent session pinned to the
  version that had just handed over got `No such file or directory` instead of a
  terminal, and on an agent CLI that error lands in the composer and leaves the
  row with nothing to type into. A retiring daemon now points its own name at
  its successor before it goes, which is the only moment both names are known at
  once. Nothing else changes: the successor was already serving.

- **You can now see what the update gate is looking at (3.0.132).** When yggterm
  holds an update back because a session is busy, `yggterm-headless server
  gate-screen` shows the screen it read and the verdict it reached, per session.
  It is read-only, it runs only when asked, and nothing it shows is written
  anywhere.

- **The status dots line up, and every title got wider (3.0.131).** The dots
  now sit in a fixed column of their own at the far left, identical on every
  row whatever its nesting — one unbroken line down the sidebar instead of a
  staircase. Nesting moves the title and nothing else. The disclosure control
  moved to the right, beside the close button, and appears on hover the way that
  button does; reclaiming its old slot is what gives every row's title more
  room, including rows that belong to no group at all. Titles start 17px
  further left than before.

- **The sidebar draws the outline it always knew about (3.0.129).** Rows have
  carried a seat number for a while — `6.0`, `6.1`, `6.1.1` — but the list drew
  every row flat and left you to rebuild the structure in your head from the
  numbers. Now a book collects under its head: `6.1` and `6.2` sit under `6.0`,
  `6.1.1` sits under `6.1`, as deep as the numbering goes, and several books can
  run side by side without knowing about one another. A head carries a
  disclosure control and a count; collapsing one folds its rows away and leaves
  the head where it was. Nesting is derived from the numbers themselves rather
  than stored, so renumbering a row moves it immediately and nothing can drift
  out of step. Indentation steps two levels and then holds — past that the row's
  own number carries the depth, because a title squeezed to nothing is worse
  than a column that stops stepping. A row with no number, or whose head is not
  on the list, stays exactly where it was.

- **A session that stopped accepting typing now recovers itself (3.0.128).**
  Once in a while a row would stop responding to input — no typing, no
  scrolling, a blank viewport, and nothing on screen saying why. It never came
  back on its own. The guard that decides whether a row is safe to type into
  refused rows it could not confirm were ready, and the escape hatch meant to
  release such a row sat behind the very check it could not pass, so the refusal
  was permanent. Measured before the fix: 11 episodes across 8 different
  sessions, one refused for nearly three minutes. A row whose terminal is
  demonstrably alive now gets its keyboard back after a last-resort wait, even
  when the app never saw it announce itself as ready. A row with no live
  terminal behind it is still refused, because typing into one would silently
  discard the keystrokes.

- **A daemon swap that cannot happen right now is remembered instead of
  forgotten (3.0.124).** A host that had a newer binary on disk asked its daemon
  to hand off exactly once, and if that one attempt did not produce a successor,
  nothing anywhere remembered a swap was still owed. On one machine that left
  the app running a newer build than the daemon serving it for the whole
  session; on another it had quietly stacked eighteen coexisting daemons, the
  oldest alive for twenty days. Two causes, both now fixed: the handoff never
  told the successor which version to come up as — so under a managed install
  the new process started, re-execed back to the old version, found the socket
  taken and exited, while the log recorded a successful spawn — and the loop
  that could have noticed and retried stopped after the first attempt. The host
  now keeps one durable record of the swap it owes, a newer build replaces that
  record rather than queueing behind it, and the retry runs on a five-minute
  floor until a daemon at or past the target is actually serving.
  `yggterm-headless server daemons` prints the owed swap and what the last
  attempt is waiting for, so a stale host says so instead of looking healthy.

- **The working dot blinks again, and it never did (3.0.122).** Every live
  session's status dot is meant to pulse while its agent is mid-turn — that is
  the only signal telling a human which of their sessions is actually working.
  Since 2026-07-21 none of them blinked: the phase was published as a CSS
  custom property animated on the root element, and WebKitGTK advances such an
  animation in the style system without ever repainting the elements that read
  it, so a working dot froze at whatever phase its last unrelated re-render
  sampled — usually invisible, while the idle dot beside it stayed solid. The
  clock is now a timer toggling one class, which is a change the paint path
  cannot ignore; there is still exactly one clock for the whole app, so the
  cost stays flat in the number of dots. The period is also slower, 2400 ms
  rather than 1100 ms: the old value was chosen while the blink did not paint,
  and the first sight of it running was too fast to read as a heartbeat.
- **A lone top-level session number reads as a number (3.0.122).** A
  childless top-level row now renders `4. gadgets: …` the way a book chapter
  does, instead of `4 gadgets: …` where the digit ran into the title. A row
  that heads a group keeps the bare number, and sub-rows always did — so a
  group's own rows still line up with one another. The dot is drawn, never
  stored, so no title can end up carrying two numbers.
- **An idle app stops re-rendering itself once a second for no reason
  (3.0.121).** The input gate's deadline tick ran every second for the life of
  the process and took a mutable borrow of the whole shell state to do it — and
  that borrow marks the state dirty when it is dropped, whether or not anything
  was written. At rest nothing was: the app redrew its entire root every second
  on a window with no sessions open in it at all. Measured on an idle app with
  zero sessions, idle redraws fell **61%**, from 1.65 to 0.65 per second. The
  tick now checks, without taking the borrow, whether it has anything to do.
  ⚠ This is a floor improvement, not a cure for the slow climb in CPU that a
  long-running app shows — that climb happens at a flat redraw rate and is a
  different defect, still open.

- **An agent row keeps the purpose it was created with, whatever letter that
  purpose happens to end on (3.0.120).** Three rows were created in one command
  with `--purpose`; two rendered their purpose and one did not, and the daemon's
  own tenancy record held the missing purpose all along. It looked like an
  ordering defect — the row that lost it was the first of the batch — and it was
  a spelling one. The purposes ended `A`, `B` and `C`. The copy layer's
  dangling-fragment rule, which correctly kills a generated title ending on
  `to` or `for`, reads a trailing `A` as the English article; the title composer
  asks that same judge whether the composed title would survive downstream, and
  on `true` it drops the purpose to save the title. So the row survived by
  losing the one thing that said what it was for. The judge now recognises an
  agent-plane title — `Agent <identity> <kind>`, optionally `: <purpose>` — as
  AUTHORED rather than generated: fixed text this build controls around the
  caller's own words, which none of the machine-copy heuristics apply to. The
  exemption is the whole shape, never the opening word, so a generated title
  that merely starts with `Agent` is still judged on its merits. `session_kind_label`
  moved to `yggterm-core` beside the slugs it is built from, because the copy
  layer needs the same vocabulary and a second copy of it is the drift this
  separation exists to prevent.
- **A cwd folder no longer lists its live rows upside down (3.0.116).** A folder
  holding several live local agent sessions showed them in an order nobody could
  name. It was reported as the start page's defect — alphabetical by session
  uuid — and the tie-break blamed for it had never decided an order: that
  function emits group headers only, and two sessions sharing a cwd produce the
  same header, so the second is discarded before the tie-break can matter. The
  real cause is one function over. Every row destined for the same folder shares
  an insert point, and the insertion runs back-to-front so earlier indices
  survive later inserts — but the tie ran forward, so each row pushed its
  predecessor down and the folder came out exactly reversed. Reversed is not a
  harmless permutation: it is the user's own Live Sessions numbering, upside
  down. Rows now sort most-recently-used first, over the same epoch map the
  start page orders by, with the Live Sessions order as the tie-break — which is
  load-bearing, because a purely local live row has no scan to timestamp it and
  the epoch is 0 for the whole folder. Found in passing: a fresh profile
  projected a live session's folder into the tree with **nothing inside it**;
  the folder scaffolding is now filled by the same injector every other path
  uses.
- **App control can type into the shell's own chrome (3.0.116).**
  `server app chrome type <selector> --data <text> [--clear] [--enter]
  [--assert <selector>@<attribute>]`. Nothing could do this: the terminal probes
  target a PTY, the web verbs drive a contributed app's page, and pointer
  commands reach a coordinate — so a chrome affordance could be proven to render
  and never proven to work, which is the state the start page's search box
  shipped in. The write goes through the native value setter plus a bubbling
  `input` event, because a framework-controlled field can swallow a plain
  property assignment before any listener hears it. `--assert` samples an
  attribute before the keystroke and again after the render settles **inside one
  evaluation**: two reads taken at two different moments cannot prove a field
  drove a re-render, since the difference between them may be time rather than
  the typing. The reply carries `value_before`/`value_after` so that
  `accepted:true` on a field that refused the input cannot read as success.
- **A row whose runtime the daemon owns can be opened again (3.0.114).** Some
  rows would not restore, and restarting did not recover them — the same rows
  failed the same way, forever. The cause is a resolver that answers with a name
  nothing holds: when the session map has no row for a runtime-lane key
  (`cc-runtime://<id>`), it folds the key down to `local://<id>`, which is right
  for a legacy adopted runtime and wrong for a daemon-owned one. It cannot tell
  the two apart, because the difference lives in the terminal map it cannot see.
  So every read, write, resize and close addressed a key that was never there,
  and the viewport painted `Error: terminal session not found: local://<id>` —
  including the close, which then removed nothing and left the real PTY running
  with no row anywhere, making the next orphan. Measured on the desktop host:
  four rows, all four with a live PTY the current daemon owned under its own
  name, one of them opened seven times in nine minutes. The daemon now prefers
  whichever spelling its terminal map actually answers to, and a request it
  still cannot serve emits `daemon/terminal_runtime/request_refused` naming
  which map held what — because the row list, the summary and the reveal log all
  reported that row as healthy, and there was no way to tell *gone* from *slow*.
- **A restore checks the row exists before it spends a cold-open budget on it
  (3.0.119).** 3.0.118 made it read the open's own error, which was necessary and
  not sufficient: measured live, opening a row the sidebar cannot see is
  ACCEPTED with no error at all and then simply never settles, so the row still
  cost the full 90 s to report a timeout that named the wrong thing. One
  `describe rows` for the whole batch now answers that up front, and those paths
  come back under `not_found` instead. A describe that FAILS is treated as "we
  could not look", never as "the row is not there" — the other reading turns one
  flaky read into a restore that silently does nothing.
- **A restore says "that row is not there" instead of waiting three minutes to
  say nothing (3.0.118).** `open` answers immediately, and by name, when a path
  resolves to no row — the ordinary outcome for a plain shell whose runtime was
  destroyed, because nothing is left to restore. `sessions restore` dropped that
  answer and waited for a readiness that could never arrive, spending the whole
  cold-open budget per row and then reporting a bare timeout. Caught taking the
  verb's own live proof: two unresolvable rows, three minutes, no information.
- **A restore can be told to bring back a row that was closed on purpose
  (3.0.117).** The deny-list stays the default and stays authoritative — that is
  the whole of the previous entry — but a relay retiring its predecessor's row
  uses the same `session remove` a person does, so a deliberately-closed row is
  sometimes exactly the one someone wants back. `--include-closed` restores them
  and reports them under `overridden_closed`, so the override is a named,
  visible act rather than a caller quietly going back to the loop this verb
  replaced.
- **A restore waits long enough for a cold open (3.0.115).** `sessions restore`
  inherited the 15 s app-control default, and restoring is the cold case by
  definition — the row is not live, so its open pays an ssh, a remote bootstrap
  and an agent CLI's first paint. Measured live: 19-24 s for a campaign row. The
  verb reported `failed` for a row that had come back perfectly. The open leg now
  has its own 90 s floor that `--timeout-ms` can raise and nothing lowers.
- **A restore no longer hands back the rows you deleted (3.0.114).** There was
  no restore verb, so recovering a lost set of rows meant hand-rolling one out
  of `app open` — and `open` is a user-intent verb that must stay permissive,
  because re-opening a row yourself is how a close is legitimately undone. A
  batch is not that intent, and the hand-rolled loop could not tell the
  difference: handed the full set it restored all of it, deletions included.
  `server app sessions restore <session-path>... [--dry-run]` is that verb. It
  checks every path against the same tombstone plane the daemon's own import and
  cold-restore already veto against, opens the survivors one at a time (issuing
  them together makes the GUI supersede all but the last), and the reply names
  `declined_closed_count` with the paths. `server app rows` now carries
  `close_remembered` per session row for the same reason: a deny-list nothing
  outside the daemon could read was a deny-list every restore ignored.
- **The start page can be used to find a session again (3.0.113).** It is the
  surface reached when the sidebar has failed, and it could not do that job.
  Four things changed. **It is ordered most-recently-used first, and it says so
  beside the heading** — the previous order was alphabetical by session uuid,
  because the rank key was the row path's file mtime and *none* of the 41
  session rows on a real host is a file path (they are `remote-cc://`,
  `local://`, `remote-session://`, `live::`), so the key was constant zero and
  every comparison fell through to a tie-break on the path text. The key is now
  resolved by session id against the scans that already timestamp these
  sessions. **It is searchable, over contents as well as titles** — the query
  runs against each session's generated summary, title, folder, host and id,
  using the same predicate the cwd tree searches with, so the two surfaces
  cannot disagree about what a query matches. **libyggterm app rows are gone
  from it** — ychrome and yedit rows are not sessions anyone resumes; they are
  identified by their persisted `Source` stamp rather than by their title.
  **Each card's button names its CLI and wears its brand colour** — *Open this
  Codex Session*, *Open this Claude Code Session* — from the agent-CLI registry,
  so a tenth CLI is a table row rather than a new branch. The verb and the
  colour were previously two `match`es that between them knew three of the nine
  registered CLIs and painted the rest identically.
- **Agent CLI brand colours are a design vocabulary, and they are legible
  (3.0.113).** Each registered CLI now owns a colour on its registry
  descriptor, recorded in `DESIGN.md`. Every value clears WCAG AA (≥4.5:1)
  against the white label it carries, enforced by a test — the amber the start
  page painted before this sat at 3.19:1 and failed AA at the size it actually
  rendered.
- **A new session is named for what it IS, not for whatever you right-clicked
  (3.0.113).** Starting a session from a row's context menu used to name the
  new row after *that row's* title plus the CLI slug, so two sidebar entries
  read almost identically until the CLI titled itself. A new row is now born
  `New Codex Session` / `New Claude Code Session` / `New Terminal`, per its own
  kind, and still renames itself when its first real title arrives. (A plain
  shell is still titled by its working directory, which is a separate rule.)

- **The input gate no longer shuts on a row you have selected before (3.0.112).**
  3.0.110 gave a stranded row a 5 s escape hatch and it fired 11 times in the
  first 25 minutes of ordinary use, which was the case for closing the window
  rather than living with it. The window is now closed: the branch that resolves
  the waiting open attempt — the only thing that opens the gate when a mount is
  skipped as redundant — was sitting behind a de-dup keyed on the bootstrap
  identity, which does not change when the same row is selected again at the same
  mount epoch. So the FIRST selection of a row was resolved and every later one
  was silently dropped. The key now includes the open request, so it still
  collapses the renders it was written for (this branch re-enters constantly
  while a lease is held) and still separates the selections it was never asked to
  distinguish. ⚖ The 5 s deadline stays as the floor, and the same defect in the
  sibling inactive-host skip is fixed with it. Measured on the desktop host: of
  33 opens, 8 stranded, and **every one was a repeat selection of a row whose
  first selection had taken this branch and been resolved** — the begin-time
  fingerprints of the stranded and the healthy opens were otherwise identical.
- **A row that renders perfectly and accepts no keystrokes now repairs itself
  (3.0.110).** Selecting a row clears its resume readiness and makes the
  keyboard depend entirely on a fresh open attempt reaching Ready. When the
  mount that would have marked it Ready is skipped as redundant — the host is
  already live and leased — the only release left is fast-ready on the first
  *meaningful* output byte, which an agent sitting idle at its prompt never
  emits. The row then refused every keystroke for the rest of its life while
  `document_focused`, `host_stdin_enabled` and every other instrument read
  healthy. Two changes: the existing-lease bootstrap skip now resolves the open
  attempt it orphans, and the gate has a deadline of its own — after 5 s (45 s
  when an attach is genuinely in flight, past the ~35 s retained-fault recovery
  budget) a surface that is mounted, has been Ready in this life, and whose PTY
  the daemon owns gets its readiness back. ⚖ It restores the existing owner of
  the answer rather than adding a bypass beside it, and a first cold resume —
  the case the gate exists for — fails the liveness test and is left alone.
  Live-proven on the desktop host in both directions: a stranded row restored at
  `denied_for_ms: 5038`, and a cold resume correctly refused at 26,531 ms with
  `was_ever_ready: false`.
- **Closing a row stopped calling every dead daemon on the fleet first (3.0.109).**
  `remove_session` was the second-largest consumer of daemon request time after
  `status` — p50 447 ms, p99 **10,590 ms**, max **44,991 ms** over 1,220 calls —
  and every agent row claim performs one. Cause: closing a row runs
  `prune_unrepresented_preserved_owners`, which issues a **blocking socket
  request to every other daemon that owns a preserved runtime**, inside the
  global runtime lock. On a host where deploys have left 24+ superseded daemons
  alive, each dead one costs the full request timeout while the daemon can serve
  nobody. The negative cache that fixes this already existed twenty lines away —
  `preserved_owner_for_runtime_key` has consulted it since the 2026-06-11
  incident where one `terminal_ensure` held the loop 30.7 s — and had simply
  never been applied here. ⚖ Cost only, not outcome: a failed probe already
  yielded "no status", and skipping a probe known to fail yields the same, so
  every prune decision is unchanged. Guarded by a test that walks *both* probe
  sites, because this is the second time a mitigation failed to travel from one
  function to its sibling.
- **The daemon's screen and the client now provably agree on emoji width
  (3.0.109).** The 3.0.108 fix corrected the client; this pins the daemon half
  (`vt100` on a modern `unicode-width`, which was right all along) so a
  dependency bump cannot re-open the gap from the other side. The invariant is
  the *pair* — neither test alone can see a divergence.

- **Emoji were painted one cell wide, so every line carrying one drifted (3.0.108).**
  The owner's "weird characters appearing here and there" are not stray glyphs at
  all — they are the *rest of the line*, one column out. Measured against the
  exact vendored bundle: xterm registers only Unicode v6 (`["6"]`), where
  `wcwidth(⭐)`, `wcwidth(⛔)`, `wcwidth(✅)` and `wcwidth(🚀)` are all **1**, while
  every modern agent CLI writes them as **2**. From the first emoji onward the
  writer and the renderer disagree about where each cell is, and a partial repaint
  strands the old glyph in the orphaned column — which is why scrolling clears it,
  since a full-line repaint re-lays the row out consistently. Fixed by registering
  a Unicode-11 provider over the bundle's own v6 table, widening exactly the
  Emoji_Presentation set and delegating everything else. ⚠ Text-presentation
  symbols deliberately stay narrow (`⚠`, `✻`, `❯`, `✔`, `ℹ`) — widening those
  would cause the identical drift in the opposite direction, and `⚠` rendering
  correctly in the owner's own frames is what confirmed the boundary. CJK was
  never affected.

- **3.0.106 caused a second render bug within 13 minutes; 3.0.107 fixes it, and
  the honest trace is what caught it.** Digits eaten out of a diff's line-number
  gutter and rectangular holes through the highlight — cells *missing* glyphs,
  the inverse of the orphan-cell bug. Cause: the heal re-fired against one
  13-minute-old rAF gap, 18 times, wiping the glyph atlas mid-session; every wipe
  re-rasterizes every glyph and cells painted before theirs lands come out blank.
  ⚠ **An unnecessary atlas clear is not a harmless one.** Two latent bugs that
  dropping the 600 ms window exposed: `atlasClearedAtMs === 0` means the atlas was
  built fresh at mount — the *healthiest* state — and was read as the stalest, so
  every fresh mount healed itself forever; and the latch was a per-host closure
  variable that reset on each mount and re-armed the ancient gap. The latch now
  lives on the page-global monitor, a never-cleared atlas only counts as stale if
  the host existed during the gap (`mountedAtMs`), and the preventive clear skips
  hosts that mounted after it. ⭐ Under the old hardcoded `healed: true` this
  regression would have been invisible — the 3.0.105 instrumentation paid for
  itself in a day.
- **The atlas defence is finally readable (3.0.107).** `preemptive_atlas_clear_count`
  and `stale_atlas_heal_count` now ride host health and aggregate into
  `runtime_truth` (`active_host_preemptive_atlas_clear_count`,
  `active_host_stale_atlas_heal_count`). Both counters existed and reached no
  instrument, so "did the defence run?" had no answer either way.
- **The garbled terminal is now PREVENTED, not repaired after you have seen it
  (3.0.106).** The owner sent the frame: not stray characters but the **entire
  terminal viewport with every glyph wrong**, top to bottom, while the sidebar and
  notifications beside it rendered perfectly — the WebGL glyph atlas indexed
  wholesale wrong. Detection can only ever fire after such a frame has been
  painted and seen, so it is the wrong instrument for this. The rAF gap monitor's
  first tick after a throttle ends now clears every mounted host's glyph atlas
  right there, before any render can paint from it, and stamps the timestamp the
  detector reads so the repair path stands down when prevention already did the
  work. The repair path remains as the backstop.
- **The stale-atlas heal stops missing the case that actually happens, and stops
  claiming it worked (3.0.105).** reported: stray characters appearing in
  the TUI and clearing on scroll. Confirmed in a faithful screenshot — orphan
  glyphs past the right margin of wrapped lines, and one row painted twice — and
  proven to be **ours**: the daemon's vt100 screen, which is the source of truth
  for what the terminal holds, contains that row exactly once, so the second copy
  is painted-but-not-in-buffer. On this Wayland host the WebGL renderer is
  active, making it the known stale-glyph-atlas family. The detector required the
  garbled render to land within **600 ms** of the rAF-throttle gap ending, but a
  glyph atlas that went stale during a gap stays stale until something clears it
  — so the everyday shape (window occluded, terminal repaints seconds later when
  the agent writes) was never detected and never healed. The window is gone; the
  per-episode latch, not a clock, bounds the heal.
- ⚠ **And the trace had been vouching for a repair nobody measured.** Every one of
  the 8 stale-atlas episodes on the owner's host recorded `healed: true` while he
  was looking at garble, because that field was the literal `true`, written before
  the heal was even scheduled. Detection now records `heal_scheduled` plus
  `render_lag_after_gap_ms`, and the heal traces its own outcome separately
  (`stale_atlas_heal_outcome{atlas_cleared, rows_refreshed, duration_ms}`).
  ⛔ The fix is **not yet proven on the owner's screen** — a GUI change needs a
  GUI restart and his was mid-session with live agent work.
- **The daemon stops re-reading 49.9 MB of transcripts every time it saves state
  (3.0.104).** Every `persist()` runs under the daemon's one global runtime
  mutex, so whatever it does, no other client is served meanwhile. It was
  re-deriving each live Claude Code session's identity from scratch: a `/proc`
  subtree walk, a scan of every `~/.claude/projects/*` directory, and a full read
  plus JSON parse of the session transcript — **49.9 MB across 9 rows** on the dev
  fleet host, on every request that changes daemon state, and growing all day as
  the transcripts grow. The codex path has been memoized since it was written;
  the Claude Code one was added as its mirror and copied the loop but not the
  cache. It is now memoized too, and — unlike the codex cache — **revalidated
  before every reuse**, because a Claude Code binding can move inside a living
  process: `/clear` rebinds it to a new session id and `/cd` re-homes the
  transcript. Reuse is gated on CC's own `~/.claude/sessions/<pid>.json` still
  naming the cached session and the transcript still being where it was, which
  costs two syscalls; anything the registry cannot vouch for is re-resolved in
  full, so a stale identity can never send `claude -r` at the wrong transcript.
- **The state-file backup no longer copies the document to save it (3.0.104).**
  `server-state.json` is 2.26 MB and every write first copied it to
  `server-state.previous.json` — reading and rewriting all of it, 4.5 MB of I/O,
  again inside the global lock. A hard link produces exactly the same result: after
  the new state is renamed into place the backup still names the old bytes. Two
  syscalls instead of a copy, with the copy kept as a fallback where links are
  unavailable. ⚠ The rename-failure path had to be fixed to match — it wrote
  *through* the state path, which once linked would have rewritten the backup as
  well and left two copies of the new state and none of the old.
- **Persist is now measured in its parts, and `persist_state_only` is measured at
  all (3.0.104).** New `server perf-summary` rows `daemon/persist_state_only`,
  `daemon_persist/cc_identity_refresh`, `daemon_persist/serialize` and
  `daemon_persist/write`. The reveal path calls `persist_state_only` twice while
  holding the runtime lock and it carried no span whatsoever, which is why both
  holes in the owner's 34.4 s row switch had to be attributed by elimination
  rather than ranked.
- **A refreshed identity now means the row moved (3.0.104).** The apply returned
  `true` unconditionally — "I wrote", not "it changed" — so every persist emitted
  one `claude_code_runtime_identity_refreshed` trace record per live Claude Code
  row (7 per persist on the dev host) and a genuine rebind was unfindable among
  them.
- **A request the daemon cannot answer yet is now on the record (3.0.103).** The
  daemon serves every client request under one global runtime mutex, and its
  `request`/`begin` trace fires only *after* that lock is acquired — so a request
  parked on the mutex left no trace at all, and a starved daemon looked exactly
  like an idle one. That blindness is why the owner's 64-second row switch
  (2026-08-10) read as "no client asked": the owning daemon held the lock for
  **34.4 s** across one reveal, produced the session's first bytes 24 s before it
  died, and could not answer the poll that would have delivered them — while
  three `server terminal resize` processes sat blocked, invisible. Contended
  acquisitions now bracket themselves with `request`/`lock_wait_begin` +
  `lock_wait_end{waited_ms}` and record a `daemon_lock_wait/<request>` row in
  `server perf-summary`, so contention is rankable beside the work starving it.
  The uncontended path is unchanged and untraced — `status` alone runs 620k times
  per fleet-day, so it takes the lock with `try_lock` and pays nothing. ⚠ This is
  the instrument, not the cure: getting the reveal path off the global lock is
  still open (`docs/pending-bugs.md`).
- **A phone can now be given the fleet without being given a shell (3.0.102).**
  New verb `server daemon-bridge`: newline-delimited JSON in on stdin, the
  daemon's answers out on stdout, one connection per request because that is the
  daemon's own model. It exists to be a **forced command** —
  `restrict,command="…yggterm-headless server daemon-bridge"` in
  `authorized_keys` — so a phone's key reaches the daemon protocol and nothing
  else. Without it, enrolling a phone means a bare key, and a bare key is a full
  shell as the user who owns the permanent Android signing keystore: a stolen
  phone would be a supply-chain compromise of every install, not a lost session.
  Proven end to end over ssh: the bridge answers, a requested shell command
  produces **no output at all**, and a port-forward attempt is refused
  `administratively prohibited`. ⚠ It is shell *denial*, not a sandbox — some
  daemon requests legitimately start processes. Narrowing which requests a device
  may send belongs in the daemon and is not built.
- It is a **raw line proxy** on purpose: it never deserializes `ServerRequest`,
  so a phone shipping on a store review cycle is not coupled to the daemon's enum
  and the bridge needs no release when a verb is added. It also names the daemon's
  worst failure shape — an unknown `kind` fails to deserialize *before* any
  response is written, so the socket just closes and a client sees a parse error
  on `""`, indistinguishable from a crash. That now comes back as an explicit
  `bridge_error` line **and the stream survives it**.

- **A session running delegates is no longer the easiest one on the machine to
  kill (3.0.101).** When an agent launches sub-agents and then waits for them,
  every liveness signal yggterm had went quiet: the screen loses its `esc to
  interrupt` footer, output stops, and `bash -c` gives the agent no separate
  foreground process group to notice. So the daemon's cold shutdown — the path
  that destroys PTYs — saw an idle session and was free to take it, stranding
  every delegate: processes that outlive the interruption, hold rows, and never
  learn their orchestrator is gone. Sessions like that are now a named blocker
  (`orchestrating`), read from the agent's OWN record of its delegates rather
  than guessed at from process ancestry, and the daemon waits for them **without
  a deadline** — the ruling, because a `continue` can repair a session
  but cannot re-adopt an orphaned fleet. The wait is bounded in the way that
  matters: it ends on its own the moment the delegates stop writing.
  ⚠ Measured while building this, across every transcript on the build host:
  **29.1% of 73,764 sub-agent records were written while the parent session
  looked silent for over a minute, with a worst case of 30.6 minutes** — longer
  than the 300 s window the gate used, and longer than the 30-minute deadline
  that is coming.
- **A shell that says it survives now actually has to (3.0.99).** `server attach`
  fell back to a plain, non-persistent login shell whenever the daemon could not
  be reached, and announced it with one line on **stderr**. On a desktop that is
  a shrug; on a phone stderr does not exist, so the product's one differentiator
  — *your session survives when the terminal closes* — could silently become the
  exact thing it differentiates against, and you would find out by losing work.
  Three changes: the fallback is now an explicit policy argument that **defaults
  to refusing** (a caller has to opt in with `--allow-plain-shell-fallback`), a
  refusal exits non-zero so a machine can detect it without parsing anything, and
  the announcement moved to **stdout**, which is the stream the PTY actually
  carries to every viewer. `session.json` also stopped lying: `backend` was
  written as `daemon-shell` *before* the attach was attempted and never
  corrected, so the metadata vouched for persistence a fallback session did not
  have — it now records the outcome, and carries the daemon's verbatim error
  when it degraded.
- **Attach now asks who OWNS the pty before asking the resolver (3.0.99).** It
  resolved the endpoint by version first, so a session held by an older
  coexisting daemon was not reattached — a second shell was created beside the
  user's live one. That is the constitution's own case ("a session owned by an
  OLDER daemon is still a first-class row, and clicking it must WORK").
  ⚠ ADR-0002 called routing this through `resolve_client_daemon_endpoint` "a
  one-line change"; reading the code says otherwise, and the ADR is wrong on that
  point — `ensure_local_daemon_running` means *make a daemon of my own version
  exist*, which on a fallback endpoint can never be satisfied and burns ~24 s
  holding the shared spawn lock before failing. It is now skipped exactly when it
  could not have succeeded.
- **Switching away from a row that is still opening no longer earns you a red
  error toast a minute later (3.0.98, completed in 3.0.100).** Click a session, change your mind,
  click another one: sixty seconds after you had moved on, the row you left
  raised *"The live terminal on dev did not become interactive in time."*
  Nothing had gone wrong on dev. The GUI skips the host bootstrap for a session
  that is no longer the active one — that is correct — but the skip branch wrote
  a trace event and **nothing else**, so the open attempt started by the click
  went on waiting for a mount that had already been decided against, and the
  only thing left that could end it was the 60 s ceiling. The spawn decision and
  the wait had no shared owner. ⇒ The skip now RESOLVES the attempt (after a
  1.5 s grace, so the one-round-trip lag between a click and the server's own
  idea of "active" cannot cancel the reveal it is meant to protect), the
  resume-timeout timer stands down on that signal instead of raising the toast,
  and a later reveal of the same row begins a fresh attempt so it keeps its own
  failure ceiling. Measured on the GUI host 2026-08-10: this is 4 of the 11
  reveals that never became ready in a 106-reveal sample, and the whole of the
  15:01 burst of three failures at once — at most one session can be active, so
  revealing three rows skips two of them by construction.
  ⇒ **And a cancelled reveal is no longer counted as a failed one.** It gets its
  own outcome (`reveal_cancelled`, distinct from `reveal_failed`) precisely
  because every question anyone asks of the failure log — *how many reveals never
  became ready, what is the cold-tier failure rate* — is a question about the
  remote side failing to answer, and a reveal the user themselves walked away
  from is not that. Locked by three tests, each falsified by mutation: the cancel
  fires for an abandoned reveal, it never fires for the session being revealed
  right now, and a fresh attempt after a cancel is not stood down by the old one.
  ⇒ **A second population, found in the live trace while proving the first
  (3.0.100).** A session created by `terminal new` that was never the active one
  reached the same 60 s ceiling with *nothing to fail* —
  `resume_timeout_cleared_inflight` at exactly 60 s with no `reveal_failed`
  beside it, because the failure latch found no attempt to latch, and the toast
  fired regardless. The timer now stands down for that case too (no open attempt
  **and** not the active terminal) while still doing every scrap of cleanup the
  failure path did: releasing the bootstrap lease, dropping the attach
  bookkeeping, finishing the surface request. Trading a false failure for a stuck
  lease would not have been a fix. ⚠ A user who IS looking at a terminal that
  never came up is still told, and an inactive session whose reveal is genuinely
  still in flight keeps its ceiling.

- **The `yggterm-server` test suite is green again — four red tests, all test
  hygiene, no production defect behind any of them.** They had failed at HEAD on
  `dev`, and a red bar teaches whoever runs the suite that red means "not mine".
  All four fed placeholder paths or ambient state to code that consults the real
  world: (1) `daemon_binary_is_legacy_allows_deleted_current_install_path`
  handed `/home/user/...` to a companion-resolver that stats the filesystem —
  now a `tempdir` with real files (and confirmed NOT the deploy blocker it was
  feared to be; the sole production caller reads live `/proc`); (2)/(3) the two
  remote-launch-contract tests performed a live `ssh` to resolve a cwd that does
  not exist on the host, which correctly collapsed `/home/user/gh/yggterm` to
  `/home` — now a `#[cfg(test)]` seam injects the resolver instead of shelling
  out; (4) `pty_runtime_answers_default_color_query_to_child` flaked only under
  `--workspace` because it read `YGGTERM_TERMINAL_COLOR_*` from the process env
  for both its expectation and the runtime, and a neighbour's `env::set_var`
  flipped the foreground between the two reads — the launch command now carries
  its full colour profile so both sides resolve from the command, not the
  environment. `cargo test --workspace --lib` is clean three runs running. This is the owner's headline
  symptom — *"sessions are untypeable even though I see a flawless rendering of
  the session"* — and the reason it survived so many "looks fine" checks is that
  the painted screen is genuinely correct throughout; only the connection is
  missing. `startup/initial_server_sync` recorded 37,297 ms with `{"ok": true}`,
  p90 48,542 ms, max 126,378 ms (n=37).
  ⇒ **The snapshot was never the cost.** `daemon_reuse` fires 9 ms before the
  span ends, so 37,287 of the 37,296 ms is spent before any data is fetched, in
  `ensure_daemon_running` → `reconcile_stale_daemon_on_startup`. The GUI at
  3.0.96 asked the 3.0.91 daemon for a hot-update handoff and promised **its
  own** version as the target, but the child is spawned from whatever
  `yggterm-headless` sits beside the GUI binary — on the owner's machine, 3.0.92.
  The child booted, found a registry expecting 3.0.96, correctly refused the
  regression, and exited 1. **The refusal is right; asking was the bug.**
  ⇒ The requester now asks the binary what it is before promising what it will
  be, using the SAME predicate the child applies
  (`hot_update_handoff_would_refuse_binary`), so the pre-flight cannot drift
  from the gate it predicts and `YGGTERM_ALLOW_HOT_UPDATE_TARGET_DOWNGRADE`
  still governs both at once. An impossible swap is skipped and traced
  (`startup_hot_swap_skipped_daemon_binary_older`), landing immediately on the
  preserve path it previously reached 37 s later with an identical outcome.
  ⚠ **The cost was a stack of deadlines, not work** — 10.2 s for the
  `hot_restart` request (this is the "near-constant duration" already flagged as
  a timeout), 15.4 s in `wait_for_daemon` (`0..100` × 150 ms), and 11.6 s for
  the *next* GUI instance queued behind the process guard while the first one
  did all that.
  ⭐ **Same shape as the remote-bootstrap bug fixed the same day** — *"expected
  3.0.92, got 3.0.91 forever, because every attempt bootstrapped 3.0.91 and then
  rejected it for not being 3.0.92"*. That fix probed the payload's real version;
  it never travelled to the local hot-swap path. The probe is now one shared
  owner, `yggterm_executable_reported_version`.

- **The one line that explained it was being written to `/dev/null`.** The
  hot-restart child spawn set `stderr(Stdio::null())` while its sibling
  `spawn_daemon_process` wrote both streams to the very `daemon.log` that the
  failure message tails back — so `refusing hot-update handoff target regression
  from 3.0.96 to 3.0.92` was discarded, and "daemon did not become reachable"
  instead quoted a tail left by an unrelated daemon days earlier (a 3-0-32
  socket's idle shutdown). Two siblings doing one job, only one of them logging.
  The hot-restart child now writes to the same file the reader quotes.

- **Every session on the machine refused input at once, behind screens that had
  already painted perfectly.** reported: *"sessions are untypeable even
  though I see a flawless rendering of the session"*, with the cause sitting in
  his own composer — `Error: timed out waiting for daemon spawn lock`.
  `acquire_daemon_spawn_lock` waited `for _ in 0..120` at 100 ms — **~12 s — for a
  lock that stays valid for 15 s while its holder is alive.** A waiter that gives
  up before the thing it waits on can even be declared stale can never wait out a
  legitimate holder, so every give-up in that 3 s gap is a spurious failure; and
  because `ensure_local_daemon_running` sits on the terminal read/write path, one
  slow daemon spawn locks out every session at once.
  ⇒ The wait is now a wall-clock deadline derived from the staleness window
  (`DAEMON_SPAWN_LOCK_WAIT_MS = DAEMON_SPAWN_LOCK_STALE_MS + 10 s`), not a loop
  count — the branches sleep for different durations, so an iteration count never
  corresponded to any particular amount of waiting, which is how the ceiling
  silently ended up shorter than the window it had to outlast. Two tests: the
  invariant (falsified against the shipped 12 s value — it fails with *"a 12000ms
  wait cannot outlast a 15000ms staleness window"*), and a source assertion that
  the wait stays a deadline.
  ⚠ **What held the lock that long was the 15 s daemon spawn removed in 3.0.94** —
  which is still not deployed to any daemon. This fix removes the guaranteed
  failure window; the daemon fix removes the cause.
  ⚠ **Deploy note that cost the owner his fix once already:** his launcher runs
  `~/.local/bin/yggterm` while an earlier install went only to
  `~/.yggterm/bin/yggterm`, so his own restart silently reverted it. Both copies
  are written now — the fleet audit hook has been saying "fix the deploy to write
  every copy" and it was right.

- **"What is swapping, and it is probably a lie." It was.** reported: every
  row switch feels like 18-20 s and arrives with a notification telling him to
  free RAM. The notification gated on `swap_pressured()` — `swap_used_kb > 512 MB`
  — and `swap_used` is a HISTORY counter. The doc comment on the neighbouring
  `reclaim_pressured` already said so in as many words (*"latches TRUE after one
  bad afternoon and never clears"*), and the memory-reclaim path had been fixed to
  stop reading it. **The notification was never updated.** Measured across every
  reveal on his machine's disk trace (n=106): `swap_pressured` was true on
  **106 of 106** — a predicate true on every sample discriminates nothing. Of the
  21 reveals that took 6 s or more, **zero** had `reclaim_pressured`, **zero** hit
  the 10% PSI thrash line (worst 0.23%), and the median machine had **9.4 GB of
  15.1 GB available**. Every one of those notices sent him to free RAM he already
  had.
  ⇒ The notification now always reports the duration, names memory only when
  `reclaim_pressured` agrees, and otherwise says what was **ruled out** — *"Memory
  is not the cause: 9362 MB of 15110 MB available and the kernel stalled on
  reclaim 0.00% of the time"* — so the next reader does not re-chase it. Pinned by
  a test carrying the live numbers, plus its opposite so a genuinely short machine
  is still told to free RAM.
  ⚠ **The slowness underneath is real and stays OPEN**, and it is worse than
  reported: hot reveals p50 676 ms but max 63.9 s, cold p90 **35.5 s**, and
  **11 of 106 reveals never became ready at all** (~60-122 s). Filed with the
  distribution and a first split to try. ⇒ **A diagnostic that asserts an
  unmeasured cause is worse than silence: it ends the investigation with the wrong
  answer, and this one ended it for weeks.**

- **"I cannot Ctrl+V screenshots" and "the row rename does nothing" were ONE bug,
  and it was already fixed — just not deployed.** The GUI logged the cause
  verbatim, twice within 40 seconds: `Rename Failed` and `clipboard_paste_failed`
  both carrying `remote yggterm protocol mismatch for dev: expected
  3.0.92@12072927657283082749, got 3.0.91@12072927657283082749`. **Same build_id
  on both sides — only the version STRING differed.** Every remote row verb and
  the image-paste staging go through the same `resolve_yggterm_binary`, so both
  were refused by one gate; text paste does not handshake, which is why it kept
  working and the failure read as "paste is broken" rather than "the remote is
  stale". 854b1f20 had already fixed the gate in 3.0.93 and deliberately shipped
  nothing.
  ⇒ Deployed the 3.0.94 **GUI binary only**, to the one path the GUI actually runs
  from, chosen because that host's own `install-state.json` names it
  `active_executable` — so the 3.0.93+ check reads its neighbouring headless
  (3.0.91) as the payload and accepts the remote's 3.0.91. **No daemon binary was
  replaced on either host**, which is what arms the cold-shutdown cascade.
  ⇒ **Proven, not asserted**: the remote resolve went from `protocol mismatch` to
  `installed_path_match`; a rename that had failed twice landed and verified by
  read-back; the superseded row retired properly instead of being killed; the
  remote host's binaries were still 3.0.91 afterwards and all eight live
  `resume-cc`/`start-cc` shims were still running; daemon counts unchanged on both
  hosts.
  ⇒ **Confirmed: "CTRL+V works"**, with a staged file on the remote host to
  match — which is the end of the path, not just the gate.
  ⚠ The restart itself took **18.5 s** to answer, against a 3 s bar — filed.
  ⚠ One thing recorded as evidence and NOT as conclusion: the same GUI process
  staged an image successfully at 12:58 and refused at 14:53. So the gate is not
  hit from process start; something made a served answer go back to probing
  (`cache_stale_served_while_revalidating` appears at 14:57). Cache expiry is the
  obvious candidate and has not been proven. It matters because it is the whole
  reason the failure read as intermittent — "it worked earlier today" was true.

- **A new daemon answered nothing for 15 seconds because it walked every agent
  transcript on the machine first — to fill an argument nobody has read since
  v2.1.31.** reported as *"even a new session does not want to start"*.
  `run_daemon` calls `DaemonRuntime::load` **before** it binds its socket, and
  load walked the whole codex + Claude Code corpus (17.8 GB / 807 files on `dev`)
  twice over: once via `load_codex_tree`, whose result went into a
  `YggtermServer::new` parameter named `_tree`, and once inside that constructor,
  which built an index of every Claude Code transcript on the machine. Until both
  finished the daemon was **not listening at all** — a spawn-then-immediately-ask
  caller reached nobody. ⇒ **Measured A/B on the same corpus, three runs each:
  time-to-first-answer 15.1 s → 0.14 s.**
  ⚠ Scoped honestly: this is 15 s of hard unavailability per daemon start, but it
  is NOT proven to be the owner's 13:00:40 `start-cc` that produced no process —
  that daemon's only walk was at 11:19:15, 100 minutes earlier. That symptom stays
  open in `docs/pending-bugs.md` and still wants its own root cause.
  The index is gone too: its only reader looks up ONE
  session whose transcript path it already holds, so it now reads that file — an
  O(1) answer to an O(1) question, and a fresher one, since the daemon never
  refreshed that index and a session created after daemon start was silently
  resumed at the default cwd instead of its own.
  ⚠ This is the same defect the background chore shed in 38885207 (*"walking
  4 GB to build an answer nobody reads"*), with the **startup** copy missed —
  worth remembering as a shape: when a wasteful call is deleted in one place,
  grep for its siblings before closing the entry.
  ⛔ Pre-3.0 daemons still running carry the old code and cannot be fixed by
  shipping; see `docs/pending-bugs.md`.

- **The fan: yggterm was 71% of the idle CPU on the owner's laptop, and 27
  daemons on `dev` were burning 8.12 cores between them — one root cause, three
  defects.** Measured 2026-08-10, not inferred. The chain: a declaring app
  (ychrome, yedit) re-emits its full OSC 7717 payload on a **~4 s heartbeat**, by
  design; the daemon's PTY reader stamped the session's activity clock on **every**
  chunk, including that one; so five `bash -i` shells nobody had touched in weeks
  reported `idle_ms` of 266, 1079, 1387, 1711 and 3433 against a 300,000 ms
  threshold. The hot-restart idle gate is an AND over owned sessions, so it could
  never open — **THE QUIET-GATE LAW, with the app itself as the thing that is
  never quiet.** Underneath it sat a second defect: a daemon owning a PTY had no
  exit at ALL, because the idle shutdown refuses while it owns anything and the
  lossless fd handoff — built, tested, and complete — was behind an opt-in nobody
  set. And a third: two poll loops (20 s and 5 s) answered "is a newer daemon
  live?" by pulling every peer's FULL status, which carries the machine's entire
  live-session roster — ~140 status round trips a second across 27 daemons to
  compute a boolean, O(N²·M) in a quantity that only ever grows.
  ⇒ Our own control traffic no longer moves the idle clock (one-directionally: a
  declare split across a chunk boundary still counts as activity, because
  discounting real output is the dangerous error and a spinner frame IS the agent
  working). A superseded daemon now hands every PTY to the newest live successor
  and exits. And supersession is asked through the version in the socket NAME, so
  a current daemon probes nothing and an old one probes 0-2 peers.
  ⚠ The daemons were never junk — most were holding the owner's live agent rows,
  which is version coexistence working as designed. The bug was that **nothing
  ever moved that work forward**, so the count could only grow, one per deploy.
  ⇒ **Proven live on `dev`, 2026-08-10**, all three: a session under a 2 s OSC
  heartbeat now accumulates idle time (5.4 s → 30.4 s → 55.4 s, in step with the
  clock, where the ceiling used to be ~2 s); a 3.0.90 daemon superseded by 3.0.91
  logged `superseded_self_retire_sweep AllMoved{moved:1}` and **exited**, with its
  shell still alive on the same pid, same start time, reparented to init — the
  first daemon on this fleet ever to retire itself; and the new daemon made **0**
  peer socket connects in 10 s against **57** from an old one in the same window.
  The daemon count did not grow across a version bump for the first time.
  ⛔ The 27 daemons already running are older binaries without this code, so the
  EXISTING pile still has to be drained by hand or as its sessions end.

- **Clicking a row could hang forever on a session that was perfectly healthy.**
  reported: a row left untouchable overnight, and a second one reproducing
  it live. The banner said *"still held by a yggterm process whose daemon exited
  without handing it over … this clears itself"* — and every clause of that was
  false. The daemon was alive and holding the PTY; nothing was going to clear;
  one row waited **3,293 s** before being killed by hand, the other **1,101 s**.
  Three fixes: **(a)** a Claude Code session born in the local lane is owned as
  `local://<id>` while the same session born in the remote lane is owned as
  `cc-runtime://<id>`, and both render as one row — so the "bind to the existing
  runtime first" guard, which was correct and already there, could not see it and
  fell through to a cold resume that collided with the session's own `claude`. A
  session's identity is its ID; the lane it was born in is not a second identity.
  **(b)** The wait now carries a deadline (120 s) and refuses rather than falling
  through into a transcript-corrupting second resume — an absence-gate waiting for
  a working process to EXIT can never end on its own. **(c)** The banner no longer
  asserts that a daemon died; that was never checked, and saying it cost the owner
  his morning.

- **A web surface's loading light never expired, so an unobserved surface blinked
  for the life of the row.** reported: *"on restart all my ychromes keep on
  blinking."* Measured on his GUI — 3 of 6 ychrome rows sat at
  `busy_reason: web_surface_loading` **45 minutes** after the restart that made
  them. A tab is born `loading: true`, which is correct (WebKit really did begin a
  load when it made the view), and the ONLY thing that clears it is the reconciler
  reading a live engine's `is-loading`. A surface whose engine is never polled
  therefore keeps its birth value forever. The light now carries the moment it
  rose and stops claiming the sidebar dot after 30 s. Past the ceiling a tab is
  either genuinely stuck or merely unobserved — indistinguishable from the
  sidebar, which is exactly why a timeout is the honest answer rather than a guess
  about which. ⇒ Same shape as the working-dot carry-forward shipped beside it:
  **the fix for a claim nobody clears is not to stop making it, it is to make it
  expire.**

- **The working dot was wrong in both directions at once, and the two causes are
  opposite.** (a) *No blink on working sessions*: `working` has two writers — the
  daemon's snapshot, which sets it from its OWN terminals and writes `None` for
  everything it does not own, and the WorkingFlags poll, which asks the preserved
  owner and is the informed one. `apply_snapshot` rebuilds the session map
  wholesale, so every apply overwrote the polled answer — "I don't know"
  clobbering "I asked and was told". On the owner's GUI the current daemon owned
  **3 of 45 rows**, so 42 rows were proxied and their dots stayed dark. The
  informed answer is now carried back over an uninformed `None`, **bounded** to
  ~3 poll ticks so a session whose owner has DIED goes honestly dark instead of
  blinking on a corpse. (b) *Every ychrome row blinking forever after a restart*:
  a plain shell's working state is the OS fact "a foreground command is running",
  which is a fair proxy for a shell and flatly wrong for an app row, whose whole
  job is to hold ONE long-lived foreground process. Measured on his machine: five
  `ychrome` children in state `Sl+` — the `+` is the foreground process group —
  one per launcher shell, hours old. An app row now reports `Some(false)`: an app
  that is running is not working. The recogniser sits beside the launch-command
  builder it inverts and is locked to it by a round-trip test, because two
  encodings of "this row is an app" is how the blink comes back.

- **The GUI was deep-copying a 19.2 MB adblock ruleset per web surface, 3.3
  times a second, on its main thread.** `web_surface_native_reconcile_loop`
  rebuilds a snapshot of every web surface on each 300 ms tick, and
  `web_surface_policy_gate` returned `SurfacePolicyGate::Ready(policy.clone())`
  — where `WebSurfacePolicy::adblock_rules` is a WebKit content-blocker JSON
  blob held as a `String`, measured at 19,213,613 bytes on the owner's machine.
  That is ~64 MB/s of `memmove` per surface in front of the render loop; it was
  the top stack in 11 of 24 samples taken while he reported the app hot and
  unusable, and its allocator churn contributed to the memory pressure that had
  put 8 GB into swap. The gate now hands out an `Arc`, so a tick costs a
  refcount bump. Guarded by
  `the_policy_gate_hands_out_a_handle_and_never_copies_the_ruleset`, which
  asserts pointer identity — the one property a deep copy cannot fake, and
  unlike a size or timing check it does not quietly pass on a small ruleset.
  ⇒ Anything reachable from a per-tick snapshot must be cheap to clone; a
  `String` field is only cheap until something puts a ruleset in it.

- **The daemon was writing every response to its sockets one JSON token at a
  time — 528 syscalls for a 2,169-byte reply.** `write_response` handed
  `serde_json::to_writer` a raw socket, and serde emits each token through its
  own `write`: one for `{`, one for `"`, one for `kind`, one for `:`. Measured
  on the owner's laptop while he reported the machine hot and unusable: an idle
  daemon issuing ~7,000 one-byte `sendto` calls per second, multiplied by every
  live daemon on the host. Responses are now serialized into memory and written
  once. The tell was in this function's own twin — `read_request` wraps its side
  in a `BufReader` and the write half wrapped nothing; an asymmetry between the
  two halves of one protocol is worth a look every time. Pinned by
  `a_daemon_response_costs_exactly_one_write`, which is mutation-proven: restore
  `to_writer` and it reports the exact old cost (528 writes).

- **A pasted newline is content, not Enter — the daemon's model of the composer
  said otherwise, and both of its readers acted on that.**
  `input_line_has_unsent_draft_after` reconstructs "is there unsent text in the
  composer" from forwarded input bytes. It skipped the bracketed-paste markers
  but read the newlines BETWEEN them on the un-escaped stream, so a pasted
  multi-line prompt cleared the very flag that protects it. The two readers are
  `--refuse-if-draft`, which would then type over the owner's pasted text, and
  `session_is_migratable` clause (b), whose own docstring calls losing unsent
  work "the cardinal sin" and which was therefore free to release that session
  across a hot restart. `ESC [ 200~` exists precisely so a receiver can tell a
  pasted newline from a pressed Enter; the predicate was discarding that
  distinction. Newlines inside a paste are now content, tracked by depth so an
  unbalanced closer cannot make every later newline look pasted.
  A/B on the real daemon wire (`draftprobe.sh`): a paste with no newline refuses
  on both binaries (the control), the same paste WITH newlines answers
  `refused_for_draft:false` on 3.0.84 and `true` on 3.0.85, and a bare newline
  outside a paste is unchanged on both.

- **You can now ask a specific background service, not just the one that
  answers by default.** The listing added in the previous release could name
  every service on the machine but no command could address any of them — asking
  an old one anything meant setting up a throwaway environment, which by
  definition could not contain the service you wanted to ask. `server status` and
  `server snapshot` now take `--endpoint`, which accepts a socket path, a version
  like `3.0.75`, or a process id straight out of the listing. The reply says
  which service answered and how it was picked, so "I asked the old one" can
  never be mistaken for "I asked mine". Read-only commands only.

- **A background nudge will no longer type over a sentence you were in the
  middle of.** yggterm's watchdogs wake a session that has gone quiet by typing
  into it — and typing APPENDS, so if you had half-written a message and stepped
  away, the nudge used to be glued onto the end of your sentence and the whole
  thing sent. A row you left mid-thought looks exactly like a row that has
  stalled, which is why this could happen at all. Writes made on your behalf now
  ask the terminal whether there is unsent text on the line first, and quietly
  skip the row if there is; it will be tried again on the next pass. Your own
  typing is unaffected.

- **`yggterm-headless server daemons` — one command that lists every background
  service on the machine.** yggterm keeps older services alive on purpose so that
  work already running is never interrupted by an update, but until now nothing
  could show you them: each command answered only for the service matching its
  own version. The new listing gives one line per service — version, how long it
  has been up, which binary it is running (flagged when that binary has since
  been replaced), how many terminals it is actually holding, and, if it is
  waiting to retire, what it is waiting for. It also distinguishes a service that
  is *about* to hand over from one that is deliberately staying put, which read
  identically before. `--json` for scripts. First run on the development machine
  found 28 of them, holding 58 terminals between them, the oldest running for 27
  days.

- **An internal safety check had been silently switched off for a week.** The
  project runs a set of architecture checks on every change; one of them pointed
  at a file that moved out to a separate library on 2 August. Rather than
  reporting that, the checker crashed on it — and a crash meant the five groups
  of checks that came after it stopped running too. Nothing had actually drifted
  in that week, but nothing would have been caught if it had. The checker now
  reports a missing subject and carries on, so one stale reference can no longer
  take the rest down with it, and the check now runs in the ordinary test suite
  instead of only on the build server.

- **A plain terminal is no longer closed by yggterm tidying up after an update.**
  An old background service retires once the sessions it is holding go quiet.
  For an agent session that is safe — the agent keeps its own history and simply
  picks up where it left off. For a plain terminal there is no history to pick
  up: the terminal *is* the thing, so closing it loses whatever was in it, and
  going quiet for five minutes was never a sign that you were finished with it.
  Yggterm now keeps a plain terminal's service alive for as long as the terminal
  is open, and says so plainly instead of counting down. Measured on the live
  machine before the fix: one service reported itself blocked from tidying up
  **823 times in a row over four and a half hours**, each time naming a single
  terminal — and each of those was a promise to close that terminal the moment
  it fell silent.

- **Opening a session that an older background service still owns is now
  immediate instead of taking twenty seconds.** After an update, sessions that
  were already running stay with the service that started them until they are
  done. Clicking one of those used to make yggterm upgrade that older service
  first and wait for the replacement to be ready — but it only waited eight
  seconds, and the replacement needs about fifteen, so the wait always ran out
  and yggterm then connected to the older service anyway: the one it could have
  used at the start. You paid eighteen seconds for a step that changed nothing.
  It now connects straight away and does the upgrade behind your session once it
  is on screen. Measured on a live machine: the session appears **0.7 seconds**
  after the connection is resolved, and the upgrade still happens.

- **Updating yggterm no longer kills the sessions that were running while it
  updated.** When a new version was installed, the old background service was
  supposed to hand its live terminals to the new one and step aside. Instead it
  looked for the new version in the wrong place, decided there wasn't one, and
  shut down cold — taking 55 running terminals with it, including a session that
  had been working for twenty minutes. Where it looked depended on how the
  update had been copied in: replacing the file in place worked, and moving the
  old file aside first did not, because the service was then looking for the
  file it had been moved out of rather than the new one sitting next to it. It
  now checks both places.

  The session you clicked on could also come back with a message saying it was
  "already active outside Yggterm" and telling you to close an external terminal
  — one that was never open, belonging to a process that had already exited. Once
  the old service was gone, yggterm could no longer recognise its own sessions
  and mistook them for somebody else's. It now recognises them by a marker the
  session carries itself, which survives the update. Yggterm still refuses to
  start a second copy of a session that is already running anywhere, but it now
  says which of the two it is looking at, names the right CLI, and shows how long
  it has been waiting instead of leaving one unchanging error on the screen.

- **Yggterm no longer deletes the agent CLI it is installing.** Setting up a CLI
  on another machine could leave that machine with the tool missing entirely,
  and the error blamed a missing `sh`. Neither part was what it looked like.
  Yggterm installs a CLI from several places at once — the row you just clicked
  asks for the one tool it needs, the hourly sweep refreshes all nine, and every
  running copy of yggterm does its own — and nothing stopped two of them writing
  the same toolchain at the same time. When that happened, one install deleted
  the half-written package directory the other was still working in, both
  failed, and the CLI was left absent. Installing it by hand afterwards worked,
  which made this look like a problem with how yggterm ran `npm` rather than how
  many times it ran it at once.

  Installs are now serialised across every copy of yggterm on a machine: the
  second one waits for the first instead of writing over it, and usually finds
  the tool already installed when its turn comes. Measured before the fix by
  running two installs of the same CLI while watching its directory — the
  directory vanished for about 150ms, both installs failed, and the CLI was
  gone.

- **A terminal you create without switching to it now opens when you go back to
  it — and is the right size in the meantime.** A session created in the
  background had nobody to say how big it should be, so it was born at a
  fallback 120×36 and, if you never opened it, stayed 120×36 for the rest of its
  life. That is what every row an agent creates looks like, because agents are
  asked to create rows without stealing your screen. Opening one afterwards then
  failed outright: the guard that protects you from a squished, broken-bottom
  terminal compared your real viewport against that 120×36 and refused.

  A session created with no viewer is now born at the size a terminal actually
  is on your desktop, so there is nothing to diverge. The guard is unchanged —
  it was right, and it stays. What was wrong underneath it was that a resize
  repaired the terminal within a few seconds while the check kept reading a copy
  of the old size for up to a minute afterwards, so it went on reporting a
  problem that had already been fixed; the copy is now refreshed as soon as
  anything resizes a terminal.

- **Six of the nine agent CLIs can now be started on another machine.** Asking
  for a remote `pi`, `opencode`, `qwen`, `kimi`, `muse` or `agy` row used to be
  impossible: two CLIs — codex and Claude Code — had a remote start, and every
  other kind fell past them into the plain-shell arm, so the row was born a bash
  prompt wearing the CLI's name, and the create reported success. The last
  version replaced that silent downgrade with a refusal that said so out loud,
  which was honest and still meant you could not do it.

  Now every CLI that can run on another machine can be started there, and it is
  the CLI's own registration that says so rather than a list kept somewhere else
  — its scheme names the row, its own wrapper starts the session, its own name
  appears in the metadata rail, and the Restore line hands you its own resume
  command to type by hand. A CLI that is local-only is still refused, by name,
  for the reason it is local-only.

  `--model` and `--permission-mode` travel with the launch too. They are
  composed on the machine that owns the CLI, because that is the only machine
  that knows how that CLI spells them — so a mode a CLI cannot express is
  refused there, by name, instead of being quietly dropped on the way over.

- **Yggterm now installs and updates every agent CLI across your whole fleet, on
  its own schedule.** The engine to do it has been there for a while — a refresh
  covers every registered CLI, and one CLI can be provisioned onto one machine
  by name — but nothing ever pointed it at more than one machine, and nothing
  ever fired it on a clock. Every refresh was triggered by you: opening a
  session, focusing a row, asking for one explicitly. A machine you had not
  opened in a week therefore never updated anything, and there was no way to ask
  for the fleet at all.

  Two things close that. A refresh can now be scoped to **every connected
  machine**, not just this one or one named one — `--fleet` on the
  `managed-cli-refresh` scenario, or `--machine-key '*'`. And every daemon
  sweeps that scope on its own six-hour cadence, so a machine goes stale only
  for as long as the product's own idea of stale.

  The sweep is deliberately quiet about it. Machines are refreshed one at a time
  with a pause between them — a fleet refresh runs `npm` and `uv` on every host,
  and four at once is a room full of fans — an unreachable machine is recorded
  and stepped over rather than stopping the rest, and only the current daemon
  sweeps, so the several daemon versions that coexist here do not each repeat
  the same work. It also waits five minutes after a daemon starts, so it never
  lands on top of a restart restoring your sessions, and a second sweep asked
  for while one is already running is declined rather than doubled — the clock
  and an explicit request will eventually coincide, and two fan-outs at once is
  every machine installing twice over.

  Two things were wrong on the way here and both were caught by running it for
  real rather than by a test. Asking for the whole fleet in the foreground ran
  the fan-out on the daemon's request path and **left the daemon unable to
  answer anything for four and a half minutes** — a fleet refresh is an ssh hop
  plus an install per machine, which is not a shape a request can have, so it is
  now always started rather than waited on, and reports itself through the
  trace. And the first sweep that did complete **failed on all four remote
  machines**, every one of them on the general 45-second remote-command budget,
  against work that had just taken 67 seconds locally: a provisioning command
  now gets a provisioning-sized budget. With both fixed, one sweep refreshed all
  five machines with nothing failed, while `server status` kept answering in
  ~50 ms throughout.

- **Muse, Kimi and Antigravity now start on a machine that has them.** All
  three were reported "not found" on a host carrying all three, while Pi,
  OpenCode and Qwen started fine on the same host. The split was exact: a
  session's shell inherits the daemon's own `PATH`, which is a bare
  `/usr/local/bin:/usr/bin:/bin:/usr/games`, and yggterm added only its managed
  npm directory to it. The three CLIs that arrive by npm land in that directory
  and worked; the three that arrive by uv, by a vendor installer, or by hand
  land in `~/.local/bin` — on your login `PATH`, on no path the session could
  see. Worse, `bash` printed `command not found` and stayed at a prompt, so the
  row looked like it was running.

  A session now searches for binaries exactly the way your own terminal does:
  your login `PATH`, in your own order, with yggterm's managed directory in
  front. The order matters as much as the contents — the first attempt at this
  fix hoisted every login directory above the system ones, which put a Plan 9
  `date` ahead of `/usr/bin/date` and broke a vendor launcher that asks for the
  time. The same list now answers both "is this CLI installed?" and "what can
  this session run?", so yggterm can no longer report a CLI as present and then
  fail to start it.

- **Asking for a remote agent session yggterm cannot start now says so, instead
  of quietly opening a shell.** Only Codex and Claude Code can currently be
  started on another machine. Asking for any of the other agent CLIs there used
  to produce a row that carried the CLI's name, reported success, and was
  actually a plain SSH shell — the kind of failure you only notice when the
  thing you expected to be running clearly is not. It now refuses by name and
  says which kinds do work. Starting those CLIs on a remote machine is still not
  possible; it is now visibly not possible.

- **A rail's own heading now selects, like everything under it.** The previous
  release made rail CONTENT selectable, which is what had been asked for, but it
  named only the rail's scrolling body — and a rail's title sits beside that
  body rather than inside it. So "Session Metadata" stayed uncopyable while
  every value beneath it copied fine. Rail headings are now included.

  The other surfaces that were assumed to need the same treatment turned out not
  to: measured across the whole window, the start page and notification cards
  were already fully selectable, and selection is not switched off globally the
  way the note describing this work claimed. What is genuinely not selectable is
  the sidebar tree and the titlebar, and both are deliberate — those are the
  surfaces you drag, and text selection is what dragging would turn into.

- **Launching an agent session on another machine now installs that machine's
  CLI.** The previous release honoured the owner's "auto install, update ALL
  clis in all connected systems" ruling for the machine yggterm runs on; a
  remote row still had to find its CLI already there. The attach path asked only
  which LOCAL CLI a row would exec, and answered "none" for every remote agent
  row — correctly, since their CLI runs elsewhere — but nothing then asked the
  other question, so the six newer CLIs simply never arrived on a remote host.
  The background machine refresh that was supposed to cover this could not: it
  is opt-in behind an environment variable that defaults off, so it reported
  work it had structurally declined to do. Launching a remote agent row now
  provisions that one CLI on the machine that will run it, through the same
  per-machine verb the remote binary already exposes.

  Focus stays free: the answer is cached per machine-and-CLI, so only the first
  launch of a given CLI on a given machine costs a round trip and every switch
  after it costs nothing. The install runs off the attach path — waiting for it
  would stall every other session on the machine, and cutting it short would
  leave a half-installed toolchain behind.

- **yggterm installs and updates EVERY agent CLI, by every method — not just the
  npm ones.** The ruling: *"yggterm should auto install, update ALL clis
  in all connected systems including localhost."* The provisioner asked one
  question — "does this CLI have an npm package?" — so `kimi` (a uv tool), `muse`
  (a vendor installer) and `agy` (fetchable only behind a sign-in) were never
  installed and never updated, while the refresh reported success for the six it
  did cover. It now dispatches per method: npm tools still share one batched
  `npm install -g` line, uv tools get `uv tool install --upgrade`, and a vendor
  installer is fetched over pinned HTTPS and run with `HOME` intact, no
  privilege escalation and stdin closed. A failure in one CLI's method no longer
  stops the next CLI's update.

- **A CLI yggterm cannot install can still be kept current.** Arrival and
  staying-current are now separate declarations in the registry. `agy` is a
  166 MB self-contained binary yggterm has no way to fetch, and it advertises
  `agy update` in its own `--help` — so yggterm runs THAT, and a CLI that ships
  its own updater is always preferred over re-running its install method. The
  registry now fails to build if any CLI is both unfetchable and unupdatable.

- **Rail text selects.** The session metadata rail draws a session's cwd, PID,
  daemon version and error strings — reading material you copy — but the shell
  root sets `user-select:none` so that dragging a row or the titlebar does not
  smear a selection across the chrome, and every rail inherited it. One block
  had bought itself out inline (the Connect command), so that was the only text
  in the whole rail you could select. The rule is now declared ONCE for the
  window, like the session-row and text-field rules beside it, and reaches every
  rail: metadata, settings, connect, notifications, the tab rail, and every
  contributed app pane. Controls keep their INLINE `user-select:none`, so a
  metadata group's heading still folds on a drag instead of selecting — the
  opt-out list stays the one already in the markup rather than a second list
  that could drift from it.

- **An app row now survives a DAEMON restart as itself, which is the half the
  create-time fix could not reach.** Born holding the app's command was not
  enough: the persisted form of a live row has never carried `launch_command` at
  all — the restore RE-DERIVES it, and for a shell the derivation is
  `exec '<shell>' -i`. So the row still came back as bare bash after a daemon
  swap, carrying `Runtime Restore Reason: update-restart`, which is exactly what
  he reported. The row now persists WHICH app verb it is, as the same
  `app:<name>:<verb>` token every launcher menu already speaks (it is the row's
  `Source` stamp, so there is no second field to drift), and the command is
  re-derived from it against the registry as it is THEN — not the path stored
  months ago. A row adopted off a peer daemon during a version handover carries
  the token across too. An app since uninstalled resolves to nothing and the row
  falls back to the plain shell it would otherwise have been, which is a visible
  empty prompt rather than an exec of a path that has moved.

- **An agent can now launch an app row.** `server app launch-app <app> [verb]`
  routes through the same owner the titlebar `+`, the cwd-tree row menu and the
  start page all use. Every other kind of row already had a headless door and an
  APP row had none — the only way to create one was a pointer click on a menu,
  on a Wayland desktop where absolute pointer injection does not map to screen
  pixels. So the app-launch path could not be exercised by the agent changing
  it, which is the same hole the contributed-pane action verb was added to close.
  The reply reports what the row was actually born with, not what was asked for.

- **`server app state` now reports what the right rail is actually DRAWING, not
  just what was asked for.** Chasing the report above, every instrument said the
  rail was `hidden` while a fully painted rail sat beside the row — and both
  readings were true, because **a rail that is not docked still renders a body**:
  the hover-reveal card draws the reveal mode, so the requested mode says nothing
  about what is on screen. The probe's new `shell.right_panel` block carries the
  pair (`requested_mode` / `rendered_mode`), whether the rail is `docked`, the
  pre-tenancy `raw_mode`, the `restore_mode` and `reveal_mode` behind it, the
  contributed pane being rendered together with the session that DECLARED it, and
  the session whose tab rail the body would draw. That last one is read off the
  overlay's own stamp rather than inferred from the active session:
  `WebSurfaceOverlayView` now carries the session it was looked up under, so
  "whose tab rail is this" is a field, not a guess. The rail component and the
  probe share ONE resolution (`rail_render_view`), so the pixels and the probe
  cannot disagree about which body is up.

- **An app row is now BORN with the app's command, so a restart brings the app
  back instead of a bare prompt.** His live ychrome row returned from a daemon
  swap as plain bash carrying `Runtime Restore Reason: update-restart`, which is
  the honest explanation of *"ychrome launch launches plain terminal"* for a row
  that has survived a deploy. The row was created as a plain shell and the app's
  command was TYPED into its PTY afterwards, so its stored launch command was
  `exec '/bin/bash' -i` and nothing on the wire said the row was ychrome — there
  was nothing for a restart to re-run. A local app launch now goes through the
  command-session door, which holds the command as the row's own launch command
  and stamps `Source: app:<name>`. The command keeps an interactive shell after
  the verb, deliberately: apps declare their surface and exit (`yedit` prints
  `yedit: document surface opened` and returns), so a bare verb would end the PTY
  seconds after the row was born. It also retires the guess the old path had to
  make — the typed command went to whatever the daemon called the ACTIVE session,
  not necessarily the row just created. Command sessions can now be seated under
  an anchor row like every other "…Here" launcher.

- **A contributed rail pane is now addressed by the session that DECLARED it, so
  one app's sidebar can no longer paint over another app's row.** Reported, with
  a screenshot: *"yedit launch opens blank viewport on libyggterm surface; I
  cannot see any files at all. Weird bugs: I see ychrome tabs sidebar in terminal
  (which is supposed to be yedit)."* Reproduced live on guihost: the `New Yedit` row
  selected, its own files nowhere, and ychrome's chrome — omnibox, Khan Academy
  tabs, its `tables` folder — painted in the rail beside it, while yedit's
  control endpoint was answering `/pane/notes` perfectly well the whole time.
  The right panel is a SINGLETON SLOT and its tenant carried only a pane id, so
  every tenancy test asked *"does the ACTIVE session offer a pane called this"*
  when the only correct question is *"is this pane's OWNER the session on
  screen"* — two apps that both declare `notes` were one pane. With the owner
  unnamed, `app_pane_fetch_schema` also had to resolve its control endpoint
  (and its page context — host, zoom, HTTPS) from whatever session happened to
  be active, so a switch mid-fetch could fill one app's open pane with another
  app's schema. `RightPanelMode::AppPane` now carries an `AppPaneRef { session,
  pane }`, stamped at open — the one moment the owner is unambiguous, because a
  rail button can only ever mean the active session's app. The tenancy tests,
  the reveal resolution, the vanished-pane release and the rail component's own
  check all ask both halves; the fetch takes the OWNING session exactly as its
  document twin already did. A pane whose owner is not on screen falls back to
  the user's own remembered view and returns for free when they switch back.
  `app right-panel pane:<id>` over the wire refuses to set a session-less
  tenancy rather than inventing one.

- **`server app state` now reports BOTH derivations of "is this app's surface in
  the viewport", side by side.** A yedit row renders its rail correctly while the
  viewport still shows a bash prompt, and until now the only way to compare the
  two answers that disagree was a dom-eval on a `data-` attribute plus inference
  — the filed regression says so in as many words: *"Both maps belong in the
  state dump."* They are not redundant, and which one is missing IS the
  diagnosis: `document_surfaces` is built only for the co-visible set (the active
  session plus the active split's members), so it can silently lack the very row
  it is rendering, while `document_surface_visible_for` is the live derivation
  and answers for any session at all. Each contribution now carries
  `document_surface_visible_live` beside `in_snapshot_map`; `true` with `false`
  is the bug shape, named. Both lists are sorted by session path so an operator
  diffing two dumps is not shown a change that never happened.

- **Launching a CLI that is not installed now FAILS the row, by name, instead of
  dropping you in a shell.** Reported: *"All CLIs might not be installed. I tried
  launching Muse Code and the viewport reported CLI binary not found."* A
  session's launch command is `bash -lc '<exports> && muse'`; with no `muse` on
  the machine, bash printed `muse: command not found`, exited that one command,
  and then **stayed alive at a prompt**. So the row went `healthy`, its launch
  phase went `Running`, its launch error stayed `none`, and the only instrument
  that could answer *"did my CLI actually start?"* was reading the terminal
  screen. Nine CLIs are first-class now and several are absent on any given
  host, so that was the common case, not an edge. Every local agent session's
  PTY passes through one funnel; it now checks — against the same launch-parity
  PATH resolution the provisioner already trusts, with no `--version` subprocess
  on the attach path — that the binary the exec will look for actually exists,
  and refuses the launch when it does not. The refusal names the CLI, the
  executable it looked for, and how that CLI gets installed, and it is recorded
  on the row (`last_launch_error`, status line, `Launch Error` metadata) rather
  than only on screen. A remote agent row is untouched: its CLI runs on the
  other machine, so the local probe says nothing about it.

- **A browser chord works again when the sidebar has focus.** Reported: *"legacy
  shortcuts in ychrome like CTRL+T works when viewport is active but not when
  sidebar is active."* Every legacy browser chord is `page_only`, and the window
  claimer stood a `page_only` row down unless one of its OWN surface webviews
  held the toplevel's focus — the sidebar lives in the shell's Dioxus webview,
  which never is one, so one click killed `Ctrl+T`, `Ctrl+R`, `Ctrl+L`, `F12`
  and the rest. The gate could not simply be widened to "the toplevel webview
  has focus": the terminal canvas lives in that SAME webview, and GTK cannot
  tell a sidebar click from a user typing at a PTY, so widening it would hand
  `Ctrl+R` to a page reload while the user meant readline's reverse-search.
  Instead the shell — the only layer that knows which viewport is in front —
  now pushes the finer answer to the host as DATA, exactly as it already pushes
  the claim table itself. A chord serves over shell focus only when the session
  viewport is showing, that session HAS a live web surface, no over-viewport
  modal is up, and no shell DOM control holds the keys. That last list had been
  written out twice (once for the PTY, once implied here); it is now
  `shell_dom_control_holds_keyboard`, named once and read by both, so a sidebar
  rename still eats its own `Ctrl+W` and cannot drift away from what the
  terminal believes. The arm also stands down for the surface's OWN controls —
  measured live rather than reasoned: without that clause, `Ctrl+T`'s
  typing-ready omnibox lost its very next `Ctrl+W` to a tab close instead of a
  word delete.

- **An exhausted policy fetch now re-arms after a minute, so an endpoint that
  comes back on the SAME port is finally noticed.** The repair rule above can
  only fire if a policy ever arrives, and after three failed fetches nothing
  ever fetched again: the refetch flag was `policy_attempts <
  MAX_POLICY_FETCH_ATTEMPTS` and only a CHANGED policy stamp reset the counter.
  A daemon that re-binds its old port sends no stamp change and no new url, so
  there was nothing for the ~4s heartbeat to notice — a boot race or a few
  seconds of a busy host made the surface permanently unprotected. Exhaustion
  now records WHEN it happened, and a pure `sidebar_policy_refetch_due` hands
  the contribution a fresh budget once a minute: ~1 fetch/min against an
  endpoint that is genuinely dead, and a transient refusal heals within a
  minute instead of never. The old cap's reason survives intact — *"a
  permanently broken endpoint must not mean one fetch every 4s for the life of
  the session"* — and zoom, appearance and document, which are cosmetic and
  gate nothing, keep the hard cap.

- **A web surface that opened without ad-block is now REBUILT once the policy
  arrives, instead of running unprotected for its whole life.** Userscripts and
  the adblock ruleset ride `init_script`, which binds at webview CREATION — so
  when a `ychrome daemon restart` left the GUI briefly fetching the retired
  daemon's control port, the fetch exhausted its attempts, the gate opened the
  page unblocked (a page with no adblock beats no page), and RELOADING COULD NOT
  FIX IT. Measured on a real YouTube page in a shadow session: every yggterm
  shim present, not one ychrome userscript, `window.__ytAdDefense` undefined —
  so pre-rolls played and SponsorBlock never ran, silently, until the user
  happened to close the tab. `web_surface_recreate_reason` — the reconciler's
  one owner of "must I destroy this webview" — now answers `policy_arrived`
  alongside its three context-fixed reasons. ⚠ It is asked only of a surface
  nobody is looking at: a background tab, a stashed session and an agent's
  headless surface repair the moment the policy lands, while the page in front
  of the user waits until they leave it, because the rebuild reloads the page
  and takes its scroll and its half-typed form with it. The notice now says so
  rather than describing a state the app will leave on its own.

- **The start page lists every session again — the scope now RANKS instead of
  dropping.** RECENT WORK was filtered by a `{machine_key, cwd}` scope taken
  from whichever row was selected, while the header said only "N shown". The
  same page read three times with a different row selected answered 188, then
  40, then 4 — so a row outside the scope looked exactly like a row that did not
  exist, which is what happened when a removed delegate could not be found to
  respawn it. In-scope work still leads the list (the page's own promise is
  "create work in this scope", and that ordering is what makes it true) and
  everything else follows instead of vanishing.

- **A session no longer appears twice on the start page.** The de-duplication
  matched on the session id when a row had one and on the path when it did not,
  so the two sidebar spellings of one live session — the live row, which knows
  its id, and the folder row, which does not — never met. It was invisible only
  because the scope filter dropped the second copy first; taking that filter
  away surfaced it, and both are fixed together.

- **"New Terminal" is its own button on the start page, not an item inside the
  session menu.** Being in that menu meant being sticky: choose a plain shell
  once and it became the face of the button you reach for to start an agent, so
  the next click started a shell. It had also gone from one of two entries to
  one of ten as the agent CLIs landed, which made the simplest thing on the page
  the hardest to find. It is always visible and always one click now.

- **The start page's split-button menu is no longer see-through.** The menu drew
  on the same colour as the button it hangs off, and that colour is a TINT — the
  right choice for a button, which has the page's own opaque background behind
  it, and the wrong one for a panel floating over whatever happens to be under
  it. The menu now takes the same fill as the right-click context menu, which is
  the reference the owner named.

- **Asking whether a session is listening now also tells you whether it is
  working.** The check proved that input reaches a session, and an idle session
  answers that exactly as well as a busy one — so a paused session read as a
  running one. The reply now carries what the session's own display says it is
  doing: working, idle, or unknown when the tool in question has never been
  observed mid-task. Unknown is deliberate and is never reported as idle, because
  idle is what gets read as finished.

- **A numbered session now lands in its place at birth, even in a sidebar that
  was numbered by hand.** Spawning a row with an outline number put it at the
  top of the list when none of the other rows carried a stored number — their
  numbers lived only in their titles, so there was nothing for the new row to
  sort against, and the order had to be repaired afterwards. A row without a
  stored number now falls back to the one its title still shows, so the new row
  is inserted directly where it belongs and nothing moves. The parse is narrow
  on purpose: `5.1 gadgets` and `0. Aug 7 2026` claim a place, `2026 audit` and
  `3 notes to file` do not.

- **A notification no longer sits flush against the titlebar.** With the titlebar
  pinned rather than auto-hidden, a top-centre toast was positioned from the
  window edge and landed against the chrome with no breathing room. It now
  clears the titlebar and keeps the same gap it has always had against a bare
  edge. The auto-hidden layout is unchanged.

- **You can now ask a session whether it is actually listening.** An agent
  session sometimes stops reading its input after a turn ends: the process is
  still alive, the prompt is still drawn, and the row looks exactly like one
  waiting for work — but everything typed or sent into it disappears, and the
  tools that send it report success. `server app terminal input-check <session>`
  asks the one question that separates the two, and sends nothing while asking,
  so it is safe to point at a session you are using. It answers that the session
  is listening, that it is wedged (with the command that clears it), or that the
  question cannot be answered yet because the session is mid-output — never a
  bare "not ready". If the prompt is holding something you typed and have not
  sent, it declines to check rather than clearing your line to find out.

- **The last character on a line is no longer cut off at the right edge of the
  terminal.** The terminal reserves a narrow strip on the right so the scrollbar
  stays grabbable, and that strip clips whatever is drawn under it — but the
  number of columns was still worked out from the full width of the window, so
  the terminal was always handed one column more than it could show. On a live
  session that was 1360 pixels of text inside a 1353-pixel window: seven of the
  final column's eight pixels were behind the strip, which is why a word ending
  near the right edge lost its last letter and why widening the window brought
  the letter back. The columns are now measured against the area that is
  actually painted, and the strip's width has a single owner that both the
  layout and the sizing read.

- **A new session lands where you asked, not at the top of the list.** Every way
  of starting a session put its row at the head of Live Sessions, so a session
  spawned into a numbered sidebar arrived above rows that outrank it and the
  order had to be repaired by hand. Sessions can now be given a position when
  they are created — an outline number (`--outline 6.1`) that is stored on the
  row and survives restarts and renames, or an anchor row to sit below
  (`--insert-after`) — and the position is applied as part of creating the
  session, so there is no moment where the list is briefly wrong.

- **Rows can be numbered after the fact, and the list can be re-sorted.**
  `session outline <row> <number>` numbers a row that already exists and moves it
  to where that number belongs; `sessions sort` re-derives the whole order from
  the numbers when things have drifted. Numbers are compared as numbers, so `10`
  comes after `2` rather than before it, and rows without a number keep their
  place at the end instead of being shuffled. Re-sorting an already-sorted list
  changes nothing.

- **A multi-line brief now arrives as one message, not as line 1 plus a queue.**
  Sending several lines to a Codex or Claude Code row wrote them as one Enter per
  line: the first line was submitted on its own, the agent started working on
  that fragment, and the rest piled up as queued messages it would pick up later
  as unrelated follow-ups. `terminal send` now refuses a multi-line payload for
  an agent row and names the verb that works, and `terminal submit` (and
  `terminal new --prompt`, which is the delegate-launch path) wraps the text so
  the whole block lands in the composer and submits together. Plain shells are
  unchanged — there several lines are several commands, which was always right.

- **Commands stopped being handed to a months-old copy of the app.** If the
  install record pointed at an older version than the one you are running, every
  command was quietly re-run by that older copy, so newer options were dropped
  without a word — a session opened with "don't switch to it" switched to it
  anyway, and one asked to clean itself up never did. `--version` could not show
  this, because it is one of the few things the old copy never got to answer.
  Relaunching the app could hit it too, starting an old window against a current
  daemon. A newer build now refuses to hand its work down to an older one, and it
  decides from where the target actually lives rather than from what the record
  claims — the record had been recording a new version against an old location.

- **Settings showed the wrong version, and offered to "update" you backwards.**
  The version in Settings came from the install record rather than from the app
  actually running, so it could read months out of date — and the button beside
  it offered to restart into whatever that record pointed at, with no check that
  it was newer. On one machine that meant a panel reading `2.11.0` under a
  "Restart now to update" button that would have replaced a current build with a
  July one. Settings now reports the running build, and a restart is only offered
  for a build that is genuinely ahead.

- **The start page's two buttons actually remember now.** They kept your last
  choice while the app was open and forgot it on the next launch, so the face you
  saw on the first frame was always the default rather than what you use. Both
  choices are written to the settings file and read back.

- **Typing in the rename box no longer throws the caret to the end.** Renaming a
  row, or editing an SSH connect field, put the cursor at the end of the line
  after every single keystroke — so putting a `1.` in front of a name was
  impossible without retyping the whole thing. The text those fields showed came
  from the snapshot, a copy rebuilt a beat behind what you had typed, and the
  field re-asserted that stale copy on every repaint. The field you are typing
  in now owns its own text until you commit it. A test locks the rule so the
  same mistake cannot return in a new field.

- **The start page is two buttons now, not seven, and they remember.** The row
  had grown one button per startable thing — New Codex Session, New Claude Code
  Session, New Terminal, New Ychrome, New Ychrome (Incognito), New Yedit, Open
  Yggdrasil Maker — which was cluttered and also misreported frequency, since
  seven equal buttons imply the seventh is as likely as the first. There is now
  one **New** button for sessions and one **Open** button for apps; each shows
  the member you last ran, with a caret for the rest. The choice is persisted,
  so the face is already right on the first frame after a restart, and the two
  families are independent — opening a browser does not re-aim the button you
  start work with. Nothing was dropped: every action the old row offered is in
  one of the two menus, and the menus keep a fixed order so the sticky face
  never moves the list under your hand.

- **Your sessions no longer vanish because a binary was one version behind.**
  Every yggterm client looked for a daemon socket named after its own version,
  and refused any daemon whose version string was not byte-identical — including
  a daemon NEWER than itself, which it logged as "stale". So a machine running
  a 3.0.39 client and a live 3.0.40 daemon rejected the daemon it could see,
  fell back to a socket no daemon had ever bound, and every row died with
  "socket connection failed". Restarting the GUI did not help, because the
  restart did not change either version. Reachability is now a serve-capability
  question — a daemon at or ahead of a client can serve it — while version
  equality goes on answering the deploy question it was written for.

- **A running session keeps its card on the start page, and opening it switches
  to the session instead of starting a second one.** Launching a session used to
  delete its own start page entry, so the page claimed the session did not
  exist while it was running a few pixels away. Live sessions now sort above
  stored ones, and a session's live row and its stored transcript collapse to a
  single card.

- **A session name you chose now survives everything.** Renaming a row, or
  opening one with `--title`, used to be undone: the name held until the next
  daemon restart, or until the agent CLI generated its own title for the
  conversation, and then the row quietly went back to something derived. If you
  number your sessions to keep track of them, the numbering evaporated at the
  worst moment — on the restart you were using it to survive. The row now
  records that a name was CHOSEN rather than derived, and a chosen name outranks
  every generated one, across restarts and daemon handovers. Nothing changes for
  a row you never named: it still picks up a generated title as before.

- **Agent sessions opened on another machine are kept alive like local ones.**
  `--kind claude-code` on a remote machine was born without the keep-alive that
  the same command gives a local session — so a session that should have
  outlived a restart did not, while the help text said otherwise. All lanes now
  follow the same rule. Plain shells are unchanged: they are still deliberately
  not kept alive unless you ask.

- **`--prompt-stdin` with nothing piped in now says so.** It used to open the
  session, report success, and leave it sitting there with no prompt — the row
  looked healthy and was doing nothing.

- **Opening an agent session from the command line can finally say which model,
  which permissions, and what to work on.** `server app terminal new --kind
  claude-code|codex` takes `--model`, `--permission-mode`
  (`default|plan|accept-edits|bypass`) and `--prompt`/`--prompt-stdin`. Before
  this, a session opened this way inherited whatever model was set as the
  default — including the most expensive one — and the only way to ask for
  skipped permission prompts was to edit the global setting that every other
  session reads. Both are per-launch now: the mode never touches that setting,
  and where the two disagree the one you typed wins. The opening prompt is
  delivered the way a person types it — the text, then Enter as a separate
  keystroke — because a newline sent along with the text lands in the composer
  as a paste and never submits.

  What you asked for is reported back from the row that was actually created,
  not echoed: the reply says which model and mode the session was born with,
  the real command behind it, and whether the prompt was submitted. A flag that
  cannot be honoured is refused by name — `--model` on a plain shell, a
  permission mode a CLI does not have, a remote codex session whose settings
  cannot cross the ssh boundary — rather than accepted and quietly ignored.

- **A live row can say whose plate it is and whether it is empty.** Agent rows
  accumulate on the Live Sessions table and clearing them by hand is only
  annoying because of the second question: is this one finished, or is an agent
  still working in it? Getting that wrong kills live work, so the safe move is
  to clear nothing. Every row now carries one verdict — the user's own row, an
  agent's row with something alive in it, an agent's row holding nothing but its
  own shell, or a row this machine cannot see into — served by
  `server terminal tenants`. Only the third is ever clearable, and a row whose
  idle age is unknown is not. The policy is `docs/agent-row-hygiene.md`; the
  verdict on the row itself, a bulk clear and the staged sweep are named there
  and not yet built.

- **Select-to-copy in an agent CLI works wherever the mouse comes up.** A
  selection drag that leaves the terminal — sweeping past the bottom edge to
  take the last line is the ordinary way to do it — releases on the document,
  not on the terminal. The copy gate reads "was there a user gesture on this
  terminal", it saw nothing, concluded the CLI was replaying an old clipboard
  write, and dropped the copy. Nothing said so, so the copy worked or vanished
  with no visible difference. The press now counts as much as the release, and a
  release anywhere is claimed by the terminal the drag started in.
- **A big block of output no longer swallows a copy made while it printed.** The
  write path suppressed clipboard writes carried by any payload with more lines
  than the grid is tall — which is not a property of replayed history, it is
  what an agent CLI printing a long tool result looks like. The copy rode in on
  the very payload that armed the suppression and cancelled itself, so whether
  it survived depended on how the daemon happened to chunk the output around it.
  Suppression is now armed for replayed history: a scrollback replay, or the
  catch-up burst that follows switching into a session.
- **One terminal's replay no longer eats another terminal's copy.** The three
  gates on the CLI clipboard path kept their state on the window, so a session
  catching up on its scrollback opened a suppression window that applied to
  every open terminal, and the duplicate check compared text between sessions
  that share nothing. All three are now keyed by the terminal they judge.
- **A refused clipboard write says why** (`selection_copy_suppressed`, beside
  the existing `selection_copy_accepted`, carrying the reason, the length and
  the gesture age it was judged on). Three gates could drop a copy in silence,
  which made a gate that fired indistinguishable from a CLI that never emitted —
  and "copying is inconsistent" impossible to answer.
- **One copy gesture writes the clipboard once.** The viewport Copy action was
  reaching the clipboard twice in the same millisecond with identical text, and
  each write re-offered the selection. On Wayland the clipboard is served on
  demand by whoever owns it, so a re-offer mid-handshake can be answered by the
  previous owner — a copy that reports success and pastes as the old content.
  Byte-identical writes from the same surface now coalesce, and the duplicate is
  traced rather than swallowed.

## 3.0.24

- **A contributed pane can be driven from the control plane**
  (`server app pane <pane-id> <action> [value]`). Every other surface in the app
  was already agent-drivable — a session opened, a terminal typed into, a web
  page clicked — and a contributed pane could only be *opened*: its rows and
  buttons were reachable by pointer alone, on a desktop where absolute pointer
  injection does not map to screen pixels. So the affordances an agent had just
  shipped were the ones it could not exercise. It routes through the same owner
  a click uses, and answers with what the pane became.

- **A wrapped line is no longer deleted from a screen replay.** The daemon's
  screen-width guard — written in July to drop ghost cells from a vt100 model
  that had drifted wider than its PTY — measured columns without knowing that a
  vt100 formatter emits a WRAPPED row as one continuous run with no break in it.
  So a 400-character line on a 170-column grid measured as "column 400", the
  guard fired, and the clip removed the line's second and third visual rows.
  Found in the trace, not in a report: 504 firings on the GUI host across two
  plain shells, all reporting the same impossible width forever.

  The walker now wraps at the width the text was formatted against, so the
  measurement means "which column of the grid" — and the check it was written
  for still works, because a stale wide model wraps at its own wider width and
  its ghosts still land past the PTY's edge.
- **The reconcile payload is clipped by the daemon, not by the GUI.** Only the
  daemon holds both widths (the model the text was formatted against, and the
  PTY the CLI was handed), and only their difference is a ghost. The client-side
  copy of that decision could never have been right: it has one number, and a
  wrapped line carries no break for it to find.
- The clip's trace event carries `screen_model_cols`, the field that separates
  its own two causes.
- **The completion chime obeys the sound setting.** A session finishing work
  chimed under `in_app_notifications && !notification_sound` — that is, precisely
  when the user had turned notification sound OFF. The setting is the authority
  now, and a test holds the chime to exactly one call site inside the
  notification fan-out.

## 3.0.23

- **A contributed pane's icons are the shell's own marks now, not emoji.** A
  `list-row`, a row verb and a footer button may name a mark with `icon:<name>`
  (`icon:copy`, `icon:eye`, `icon:archive`, …), which yggterm draws from the
  named stroked set the context menus already use — `ShellIcon`, renamed from
  `MenuIcon` because it is no longer only a menu's. ychrome's vault rail wore
  `⧉ ⏱ ✎ 👁 🗑` at 11px in whatever face the platform had; the user's report was
  that they "look illegible". A label the shell does not recognise is still
  drawn as the character the app sent.
- **Rows answer the pointer.** Every session-style row — the cwd tree, the
  WebTabs rail, every contributed pane — takes a hover tint from one rule, so a
  contributed list and the tree beside it cannot disagree about what hovering
  looks like. A row's trailing verbs are an 18px target with room between them,
  and light up in the accent under the pointer.
- **A pane's action bar can hold a destructive button and an icon-only one.**
  `danger` wears the product's one red; a button whose whole label is an icon
  token is drawn as a square and floats to the bar's trailing edge, which is how
  the vault's View pane gets Bitwarden's "Edit … archive delete" shape without a
  second alignment field to disagree with the labels.

## 3.0.22

- **Anything yggterm copies can now be pasted into other applications.** Every
  clipboard write called arboard's `exclude_from_history()`, which on Linux adds
  the MIME type `x-kde-passwordManagerHint: secret` — KDE's Klipper then refuses
  to record the entry, and arboard additionally *releases clipboard ownership*
  for data it believes sensitive, so the content is gone as soon as the write
  returns. Every write still reported success, so the app said "Message Copied"
  while the system clipboard kept whatever was there before.

  Sensitivity is now a decision per call site. Copies are `Shareable`; exactly
  one path is `Secret` — the vault TOTP code, where a credential sitting in
  Klipper's history outlives its usefulness by hours — and a test enforces that
  count.

  ⚠ Linux only. The non-Linux arms never carried the marker, so Windows and
  macOS were unaffected, and the mobile targets do not use this path.

## 3.0.21

- **The floating pill toolbar** (libyggterm v0.9.0) takes the place the scrapped
  header left: find in the centre, a `3/17` match stepper beside it, and the
  light/dark switch at the far right — floating over the page rather than taking
  a permanent strip off the top of it.
- **Find highlights without touching the DOM.** The obvious implementation wraps
  matches in `<mark>`, which mutates a tree Dioxus is diffing against its own
  copy — on a LIVE transcript that re-renders whenever the agent speaks, that
  drops the marks or panics. It uses the CSS Custom Highlight API instead, which
  paints ranges the DOM never learns about. A test names every mutating call and
  refuses them.
- The theme switch calls `set_ui_theme`, the same owner the settings rail and
  the KeyTip use — the toolbar holds no state of its own.

## 3.0.20

- **The blank page after "Load earlier turns" is gone, and the virtual window
  with it.** Virtualisation here was spacer-based: blocks outside the window
  became two divs sized by `estimate_preview_block_height`. An estimate is never
  the rendered height, the error accumulates over every block above the window,
  and past a few hundred blocks it exceeds a viewport — at which point the
  reader scrolls to a position where the real content is entirely off-screen and
  sees a blank page with a live scrollbar. Third bug from that estimator in a
  day. The threshold now renders everything; the cost that justified spacers is
  mostly gone anyway, because work runs collapse to one line.
  ⛔ Do not re-enable spacers without replacing the estimator with MEASURED
  heights — arithmetic that cannot be right will always drift into blankness.
- **A pasted screenshot path renders as the screenshot.** An agent writing
  `/home/user/.yggterm/clipboard/….png` in prose was showing a 90-character
  filename, which is the least useful representation of a picture available.
  Absolute image paths now draw inline with the path as a caption, and the
  sentence around them survives.

## 3.0.19

- **A long user turn gets a lid** (libyggterm v0.8.1). A Codex rollout's first
  "user message" is its entire instruction scaffold — hundreds of bullets — and
  wrapped in a chat card it filled the screen with grey. It was also impossible
  to read past: the virtual window is block-granular, so one enormous block
  cannot be scrolled in stages, and passing its top threw the reader over the
  whole thing to the first answer. Asks over 14 lines now clamp with a fade and
  a "Show more".

## 3.0.18

- **The user's chat bubble stops looking like a UI panel** (libyggterm v0.8.0).
  Drop shadow and border gone, the blue cast out of the fill, the card wider so
  a three-line question stops wrapping to five, and the timestamp moved outside
  it. Measured against t3code, which is the reference the user named.
- **A work run collapses to one line** — `Worked · N`, expandable — instead of
  laying six rows of machinery between every pair of paragraphs.

## 3.0.17

- **The Web View stops rendering two turns of a 298-turn conversation.** A
  remote row restored with `Preview Hydration: tail` but only the two-block
  scaffold never re-fetched, because two gates disagreed and the wrong one won:
  one knew the hydration marker was unbacked, the other saw readable
  `remote:scan` text and concluded the surface was fine. It was showing the
  SCAN — a one-line summary — in place of the conversation, permanently. An
  unbacked claim now outranks readable scan content.
  **Diagnosing a short or blank transcript starts at
  `dom.preview_visible_block_count`; a surface drawing exactly 2 is this bug and
  no layout work will move it.**

## 3.0.16

- **The Expand All / Collapse All / graph-view bar is GONE** (user directive).
  The timeline view supersedes the graph, and the bar was also what pushed every
  floating control out of the true top-right corner.
- **The D-pad holds the top-right corner and stops scrolling away.** It was
  anchored inside the scrolled column, so it drifted off-screen the moment the
  reader moved — a scroll control doing the one thing a scroll control must not.
  It now hangs off the SURFACE, beside the scrollbar, on every scrolling view.
- **Its reveal is driven by the live scroller**, the way the terminal's already
  is. A render-time computation could only read what the last scroll event left
  behind, which on a freshly opened transcript is nothing, and after a
  virtual-window re-estimate is a height the DOM never had.
- **The half-blank page is fixed.** The block-height estimator was written for a
  16px serif body; 3.0.13 moved the transcript to 14px and the estimator did
  not, so the virtual window believed it had filled the screen after a few turns
  and left the bottom half empty. Retuned to the chat scale, and the window now
  renders a guaranteed floor of blocks so a future drift costs extra rows rather
  than half a screen.
- Body copy gets **hinting and a hair more weight** (libyggterm v0.7.0); the
  pad's glass goes **90% transparent**.

## 3.0.15

- **The reading surface's D-pad moves to the top right and becomes a reveal**,
  which is where and how the terminal's already behaves — a control that changes
  corner between two surfaces of one app is a control the hand looks for twice.
  It appears once the reader is more than half a viewport (and at least 240px)
  from the END of the transcript, never on a surface already at its bottom.
  Measured from the end rather than from the top on purpose: a live transcript
  grows while it is being read, so "how far down am I" answers differently every
  few seconds while "how far from the end" is stable.
- **The chat face is Inter, not DM Sans** (libyggterm **v0.6.4**). 3.0.13 took
  t3code's face along with their scale, but the host had no DM Sans — so the
  face that actually rendered, and that read well, was our own Inter Variable
  fallback. Installing DM Sans changed the surface and the user rejected it on
  sight. The SCALE is what was worth taking and it is unchanged: 14px/1.625,
  weight-600 headings, the tighter block rhythm.

## 3.0.14

- **ONE D-pad, and it keeps the hole in the middle** (libyggterm **v0.6.2**,
  `yggui::dpad`). The terminal and the Web View each had their own four-way
  control in `shell.rs`, and only the terminal's was a D-pad: a 3×3 grid on a
  glass panel with the arrows where a thumb expects them. The reading surface's
  was a squashed 3×2 that put "go to bottom" in the hole where the centre
  belongs, which is why it read as four buttons in a box rather than as a pad.
  Both surfaces now mount the same component, so the gesture learned on one
  works on the other and looks the same doing it. The terminal keeps its own
  wrapper, because revealing the pad from the xterm buffer position is a
  condition only the terminal can evaluate.

## 3.0.13

- **The transcript stops being an article** (libyggterm **v0.6.0**). The Web
  View wore a serif at 16px with article headings — an h2 at 22.7px/780 with
  34px of air above it — and read as shouting beside t3code's chat surface. The
  user asked for that serif and withdrew it on seeing the two together: *"their
  design language of the chat interface is superior and I have changed my
  mind."* The conversation now takes t3code's measured scale: **14px/1.625 in
  DM Sans**, both sides at one size, headings at weight 600 with 20px above,
  blocks 10px apart, lists indented 20px. The document reader keeps the article
  scale it was given in July — only the transcript changed.
- **A transcript can be read past its fetch limit.** The Web View draws a
  bounded TAIL — 600 blocks for a remote row, 400 entries for a local one —
  and said nothing about the bound, so a 670-block conversation stranded its
  oldest ~70 turns with nothing on screen admitting they existed. The reader
  now reports whether it left anything behind, that answer travels with the
  blocks to every surface that draws them, and a **Load earlier turns** control
  appears at the top of a transcript that has more behind it.
- **The daemon owns how far back a reader has read.** Asking for more widens
  the daemon's own window and re-hydrates; the client receives the whole tail
  and never stitches a page onto a list it half-owns. There is no page cursor
  to drift out of step with what is on screen.
- **The reader keeps their place.** A page is prepended, so the scroll anchor
  is a distance from the BOTTOM of the document — invariant under a prepend,
  unlike `scrollTop` or a block index, and independent of the height estimate.
- A capped copy of a preview now admits its own clipping instead of inheriting
  a flag that would vouch for blocks it dropped.

## 3.0.11

- **One type system for every reading surface** (libyggterm **v0.5.0**,
  `yggui::prose`). `emd-renderer` says what a document IS; it has no opinion
  about how it reads, so each host invented one — and three of them had already
  drifted apart. The Web View drew code in `ui-monospace` while the token set in
  the same binary named JetBrains Mono. Now `ProseTokens` owns every face, size
  and rhythm, yggterm supplies only its brand colours, and a test holds the
  adapter to it: **no face, no size, no leading, no tracking may be spelled in
  yggterm again.**
- **The transcript's answers read at the leading they were designed for.** The
  Web View and the 300px rail pane shared one `compact` flag, so the reading
  surface inherited the rail's tighter leading: every answer drew at
  line-height 1.55 while the turn around it — and 3.0.9's type scale — said
  1.72. Three surfaces now name themselves (`document()`, `conversation()`,
  `rail()`) and none is inferred from a boolean.
- **Code in a document or a transcript wears JetBrains Mono**, the project
  monospace, instead of whatever the platform calls `ui-monospace`.

## 3.0.10

- **A light-mode text field is WHITE** (user call). Every field mixed 5% of the
  accent into a 72%-opaque white, which over the shell's tinted chrome reads as
  a grey box rather than a place to type. The hairline and the focus ring
  already carry the accent, so the fill does not have to: a field is white
  paper, and the ring is what says it is yours. Search, settings and vault
  fields all wear the one `data-yggui-field` skin, so this is a single value.

## 3.0.9

- **The reading surface gets the terminal's four-way pad.** ↑/↓ are the edges,
  ←/→ are pages — the same vocabulary as `TerminalScrollControlAction`, so the
  gesture learned in the terminal is the gesture that works in the transcript.
  A 596-block conversation is not navigable by wheel, and the keyboard route
  (PageUp/PageDown/Home/End) is invisible until told. A page keeps 48 px of
  overlap so the reader never loses their place.
- **The conversation type scale, measured against t3code** (libyggterm v0.4.3):
  the answer at 16px/1.72 with a hair of negative tracking; the ask at 15px
  rather than a full step below it, uniformly rounded; the footer at 11px with
  near-zero tracking, so a timestamp reads as a number.

## 3.0.8

- **libyggterm is pinned to a published tag again** (v0.4.2), so a clean clone
  builds what guihost runs. 3.0.6–3.0.7 were built against a local `[patch]` while
  `MdInline::Image` and the spine seam were still unreleased; that patch is
  gone.

## 3.0.7

**The Web View was unreadable and unscrollable, and both had the same shape.**

- **A blank line is SYNTAX, and the preview stripped every one.**
  `normalize_preview_text` did `.trim()` per line and dropped empties — harmless
  for a line-based mini-parser, fatal for a real markdown one. A blank line
  separates paragraphs and DELIMITS tables, lists and fenced code, and leading
  whitespace marks nesting. A table written under a paragraph came out as its
  cells stacked down the page with a rule between them. Structure is preserved
  now; runs of blanks still collapse to one.
- **The viewport was welded to the last 24 blocks.** An "open at the newest
  turn" pin selected a second window that hard-pins the tail and ignores scroll,
  so a 596-block transcript was a 24-block one. Three attempts to make the flag
  turn off each failed differently — `.is_some()` on a steady state, then a
  content-keyed latch that re-armed on every new turn, then a component-local
  latch that resets whenever the surface remounts. So the second window is GONE:
  the pin is a SCROLL POSITION, which is all it ever meant, and there is one
  window computed from where the reader actually is. Measured after: the scroll
  container spans 57,123 px of transcript instead of 2,231.
- **Virtualisation never engaged**, because its threshold (600) sat exactly at
  the new payload size. 120 — short sessions keep the simple path, long ones
  materialise as the reader travels.
- **A hydration marker can no longer vouch for content it did not carry.**
  `Preview Hydration = tail` over exactly `LIVE_SNAPSHOT_PREVIEW_BLOCK_LIMIT`
  blocks is the fingerprint of a capped payload, not a fetched transcript — and
  because `needs_refresh` believed the marker, a 670-block conversation was
  frozen at 2 blocks with no way to recover. Third instance today of metadata
  surviving a clip that content did not.
- **The work seam is a spine, not ninety-six cards** (libyggterm 47e30a9), and
  its label is legible.

## 3.0.3

**ONE MARKDOWN RENDERER, and the Web View finally uses it** (user directive).
The conversation surface carried a second parser of its own —
`preview_content_blocks` + `preview_inline_segments` — which knew headings,
bullets and inline code and had **no** Strong, Emphasis, Link, Table or
Strikethrough. So an agent writing `**emphasis**` reached the reader as literal
asterisks and a markdown table as a wall of pipes, while `emd-renderer` sat in
the same binary rendering the document surface correctly. Two parsers for one
grammar is the same defect class as two copies of a session record: the weaker
one wins wherever it happens to be wired. The second parser, its enums, its
component, its cache and its tests are deleted, and a test asserts the
constructs it could not produce so it cannot come back.

- **emd-renderer learned images** (`MdInline::Image { src, alt }`). It used to
  degrade an image to a 🖼 glyph plus a link, which would have made "one
  renderer" quietly cost the inline screenshots an agent transcript is full of.
  The node is typed and the HOST draws it, so the library stays platform-neutral
  and charts inherits the same capability.
- **The provider header is gone.** One line of chrome saying "Claude Code
  transcript · Claude conversation · dev · Read only" above every conversation,
  restating what the row already said.
- **A remote transcript fetch reaches 600 blocks, not 48.** `a033a728` parses to
  670; the reader was showing the last 7% with nothing to say the rest existed.
  Measured: the whole payload is 614 KB and parses in 90 ms. Still a bound —
  paging on scroll-up is filed.
- **The rail's conversation count is the transcript's, not the scan's guess.**
  It read `0 user · 0 assistant` beside 48 rendered turns, because the
  remote-payload path replaced `preview` wholesale while the rail reads
  `metadata`, and the remote scanner counts Codex-shaped records.

## 3.0.2

**The Web View held the whole transcript and drew two turns of it.** 3.0.1 got
the conversation as far as the GUI; this release is about what the GUI then did
with it.

- **The sidebar's cap became the reader's transcript.** One snapshot carries the
  active session TWICE — in full under `active_session`, and clipped to 2 preview
  blocks of 6 lines under `live_sessions[]`, because that list ships on every
  refresh. `apply_snapshot` applied the clipped list second, so it overwrote the
  full record microseconds after hydration wrote it, on every single refresh.
  The Web View therefore drew exactly `LIVE_SNAPSHOT_PREVIEW_BLOCK_LIMIT` turns
  of a 133-turn conversation while `Preview Hydration` went on truthfully
  reporting `tail` — metadata is not clipped, so only the content disappeared.
  The two copies are now MERGED under one rule: the live row owns identity and
  liveness, the active record owns content, and neither may discard content in
  favour of a smaller copy of the same session.
- **A remote Claude Code row could never refresh its own preview.** Five gates on
  the preview plane still asked `starts_with("remote-session://")`, so a
  `remote-cc://` row could not need a refresh, be marked dirty, be kicked, hide
  its launch scaffold, or pin to its newest turn — it just sat on two lines of
  launch boilerplate that no instrument called an error. They now go through
  `session_preview_syncs_from_remote`, guarded by a test that asserts the
  BEHAVIOUR of each gate rather than the spelling of one predicate. ⚠ Fourth
  recurrence of this omission.
- **A shadow view client may now read a transcript** (`RefreshPreview` moves to
  the role gate's allow set). Re-reading a transcript from its own file touches
  no PTY, no input, no lifecycle and no view; denying it made the Web View
  structurally unreachable from the agent's own surface, which is both the
  project's default test surface and the CONSTITUTION's co-browse case.
- **A readiness gate no longer invents what it could not see.** The DOM snapshot
  behind `app open --view preview` can time out, and `preview_scroll_count` was
  read through `unwrap_or(0)` — so a failed measurement became a confident
  "preview surface not mounted" about a surface that was mounted and painting.
  It now answers `preview readiness unmeasured (<why>)`.

## 3.0.1

⚠ **The version number is load-bearing here, not ceremonial.** The daemon
hot-swap handover is keyed on the server protocol version
(`SERVER_PROTOCOL_VERSION = env!("CARGO_PKG_VERSION")`), so a SAME-version
deploy has no mechanism to replace a running daemon: the on-disk binary is
adopted by nobody and `hot_update_pending` stays false forever. The
remote-preview fix below is daemon-side, so without this bump it would have sat
installed and inert.

- **Every remote Claude Code session's Web View was empty, and the transcript
  was there the whole time.** ✅ Live-proven on the GUI host: a remote Claude
  Code row now hydrates (`Preview Hydration = tail`, 48 blocks in the daemon's
  active-session payload) and the Web View draws real conversation instead of
  two launch-scaffold lines.

  ⚠ It took THREE fixes, not one, and the first two changed nothing visible
  because the third gate sat in front of them: the GUI's own preview-sync path
  also asked `starts_with("remote-session://")`, so `RefreshPreview` was never
  SENT for a `remote-cc://` row and the daemon's (now correct) hydration was
  never asked for. That gate is the third instance of this identical omission in
  `shell.rs`; the other two carry the same warning in their own doc comments.
  It now sits behind one named predicate, `session_preview_syncs_from_remote`.

  ⚠ A separate limit is filed and still open: the surface renders **2** of the
  48 entries it holds.

  The original defect: The daemon's preview lane gated its entire
  `LiveSsh` arm on a parser that strips `remote-session://` only, so a
  `remote-cc://` row resolved to nothing and the arm ran nothing — no cache
  refresh, no payload fetch. Every remote Claude Code row kept only the two
  launch-scaffold blocks, which renders as a tidy, correct, empty page.
  Underneath it, both refresh paths wrote their result to a rebuilt
  `remote-session://` key, so even a matching parse would have filed the
  fetched preview under a row that does not exist.

  One resolver now answers "which remote agent row is this" for both schemes,
  and the write takes the scanner's own `session_path` instead of guessing one.
  The `preview-tail` reader was always CLI-agnostic — measured returning 48
  real blocks off a Claude Code transcript — so this was addressing, not
  reading.

  ⚠ Residual: the remote SCAN's `recent_context` is still Codex-shaped, so a
  remote Claude Code row's *cached* sidebar preview and its message counts stay
  thin until the scanner learns the CC shape. The Web View itself is fed by the
  full payload.


- **The session Web View is a document now, and its design language is a
  shared component set.** The transcript surface was shell markup with its
  colours spelled at the call site — one header alone carried
  `rgba(255,255,255,0.72)` four times, which is a light-only design wearing a
  theme switch. It is now an adapter onto `yggui::conversation` (libyggterm
  `v0.4.0`), so the same design language covers this surface and every
  other Yggdrasil app that draws an agent timeline.

  What changed on screen: a person's ask is a bounded card set against the
  page; the machine's answer has no card at all and IS the page, in serif, one
  step up in size. Consecutive tool calls and thinking collect into ONE quiet
  monospace seam labelled with its own count, which hides its tail past six
  rows instead of burying the prose either side of it. Metadata drops to a
  single 10px wide-tracked level in tabular figures, and turn actions are
  hover-revealed in flow so revealing one never moves the turn. Both themes are
  derived from the app's own palette rather than spelled per component.

  ⛔ **And there is now ONE reader of "what did this session say".** The shell
  was ALSO parsing the session JSONL off disk itself and drawing a second chat
  under the first — same session, two renderers, two visual languages, and only
  one of them could see a remote agent. That second reader is deleted; the
  daemon's preview model owns the answer and this surface draws it. The summary
  strip is now a fallback for a session with no timeline rather than a
  companion printed above the conversation it summarises.

  All three libyggterm pins move to `v0.4.1`, which also carries the
  composer and the OTP entry — the other half of the same design language —
  and makes the library buildable for web and Android targets.


- **The titlebar search field joins the field skin.** It was the one text box
  still drawing its own flat inline fill (libyggterm `v0.3.1` makes the shell
  style box-only); it now wears `data-yggui-field` like every other field, and
  the field stylesheet gained a `:focus-within` arm so a container field rings
  when the input inside it takes focus. All three libyggterm pins move to
  `v0.3.1`.

- **The markdown document engine left this repository.** `emd-renderer` — the
  extended-markdown model and parser behind every document surface — now lives
  in [`yggdrasilhq/libyggterm`](https://github.com/yggdrasilhq/libyggterm), and
  yggterm consumes it as a git dependency pinned to `v0.3.1`, the same pin as
  `yggui` and `yggui-contract`.

  emd is a platform organ of the app pipeline — yedit and ztlkasten's document
  surfaces, breezed, charts-webapp all render the same typed block tree — not a
  part of the terminal that happened to be reusable. yggterm keeps the Dioxus
  render of those blocks. Its spec moved with the crate, so there is exactly
  one document describing how the engine behaves.

  Nothing user-visible changes: the same parser, the same round-trip locks, now
  resolved from a tag instead of a path.

- **Fixed on the way out: `yggterm-shell` declared `pulldown-cmark` and never
  used it.** It was left behind when the parser was extracted in July and no
  source file in the crate has named `pulldown_cmark` since — the same dead
  dependency class that made `yggui` unbuildable outside this workspace.

- **`getUserMedia()` can no longer hang forever.** A page that asked for a
  camera or a microphone on a web surface used to wait on a promise nobody would
  ever settle: no prompt, no error, no trace row. Measured cause — WebKitGTK
  **defers** a capture request indefinitely on a surface it has not presented,
  and raises no signal at all, so nothing on the engine side existed to time out.
  It cost a real eSign video KYC, which the user finished in another browser.

  Every surface now reports its own `getUserMedia()` calls, and a request the
  engine has not taken up within five seconds is rejected with a
  `NotAllowedError` naming the reason (`surface_not_presented`,
  `engine_did_not_ask`) — something a site can report, and retry, instead of a
  spinner that never stops. An ask the engine DID take up is left alone and
  keeps the full human decision window, so a prompt someone is reading is never
  cut off. `server app state` lists what is waiting, under
  `pending_capture_asks`.

  ⚠ Not a permission change: this can only REFUSE. A page still reaches a device
  only through a prompt a human (or `server app media answer`) approves.

- **A page waiting on the camera is now visible, and answerable, from outside
  the window.** `server app state` reports `pending_media_capture` — the
  camera/microphone prompt a page has raised and nobody has answered, with the
  origin, the devices asked for, and the `request_id` — and
  `server app media answer <allow|deny-once|block-site> [--request <id>]`
  answers it. Both binaries carry the verb.

  The answer goes through the dialog's own terminus, not around it: the same
  code path the Allow button runs, so the modal closes, the engine is released,
  and a remembered decision is written exactly as a click would write it. A
  quoted `--request` that no longer matches the pending prompt is REFUSED rather
  than applied to whichever prompt is up now, and every refusal is named
  (`unknown_answer`, `no_pending_request`, `request_mismatch`) with a non-zero
  exit, so a script cannot read one as a grant.

  Answering a camera prompt is a grant, so it is now audited: every answer —
  from the CLI, from the button, or from Escape — leaves one
  `web_surface/media_permission_answered` trace row naming its `source`.

## 3.0.0

- **libyggterm is now its own repository.** `yggui` and
  `yggui-contract` have left this tree for
  [`yggdrasilhq/libyggterm`](https://github.com/yggdrasilhq/libyggterm), and
  yggterm consumes them as a git dependency pinned to `v0.1.1`. This is the
  major version's reason for existing: the library boundary moved.

  The cut is deliberately narrow. Only what a third-party app must *link*
  moved: `emd-renderer` and `yggterm-platform` stay here. Under-cutting is
  reversible in a commit, over-cutting is not.

- **Fixed on the way out: `yggui` declared three dependencies it never used.**
  `dioxus-desktop`, `wry` and `webkit2gtk` appeared in its manifest with zero
  references in its source, carried over from the crate it was carved out of.
  Inside this workspace they resolved only because `[patch.crates-io]` redirects
  `wry` to a vendored 0.55 fork. Extracted, they were fatal — upstream
  `dioxus-desktop` 0.7.9 requires `wry ^0.53.5` and therefore `webkit2gtk
  =2.0.1`, against the `=2.0.2` that was pinned, and no resolution exists. The
  library could not have been built by anyone outside this repo. Removed.

- **Note for anyone building both:** the committed dependency is a pinned git
  tag so a clean clone always builds. To work on both trees at once, add a local
  `[patch]` to `.cargo/config.toml` (git-ignored) rather than committing a path
  dependency — a path dependency to a sibling checkout is how a repository stops
  building from a clone.

- **Windows and macOS are still not building.** 3.0.0 was once reserved for the
  platform builds; the licence separation took the major version instead. Those
  builds become 3.x milestones.

## 2.12.24

- **Fixed: browser keyboard shortcuts work without clicking the page first.**
  `Ctrl+T`, `Ctrl+R`, `F12` and the rest did nothing until you clicked into the
  viewport once. Revealing a web surface has three different doors, and only one
  of them handed the keyboard to the page — the one that almost never runs. The
  common door is the one that brings a backgrounded surface back, and it never
  gave the page the keys, so every shortcut was dead for the rest of that
  surface's life. One rule now decides who holds the keyboard, and every door
  spends it.

- **Fixed: `Ctrl+T` no longer loses the address bar a split second after opening
  the tab.** The new tab's page grabbed the keyboard as it was built, a moment
  after the address bar had been given it. The address bar now holds the keys
  until you press Enter or Escape, which is what every other browser does.

- **Fixed: right-click works on a sidebar you opened by hovering.** The context
  menu never appeared. The panel was not at fault: a hover-revealed panel floats
  over the terminal by design, and the terminal claims secondary clicks by
  screen position alone — so it swallowed the click before the row ever saw it.
  Both hover-revealed panels are now excluded from that claim, and an open menu
  holds either panel open while you use it.


- **Fixed: a web surface you switched away from comes back at the size the
  window is NOW.** Show the cwd tree again over a backgrounded page — a remote
  desktop, a browser tab — and the page kept the width it had while the tree was
  hidden: it sat shifted to the right with its far edge cut off, and switching
  sessions or hiding the tree again never healed it. A page is resized by giving
  its native view a new size, and a hidden view cannot take one: the reveal was
  placing the surface before showing it, so the new size was dropped and the old
  one stuck. The reveal now shows first and places after.

- **Fixed: a search box an app puts in the viewport now appears there.** A
  document surface rendered only some of the controls an app can declare — a
  search box, a number field and a toolbar were dropped without a trace, so the
  app looked like it had never asked for them. yRDP's machine chooser was the
  one that showed: it had a working filter in the rail and none in the viewport.

## 2.12.23

- **Fixed: the "Daemon updating" message that would not go away.** It could sit
  over a session while the pane beside it plainly showed the same version on
  both sides and a daemon that had been up for half an hour. It armed on
  "sessions are parked on an older daemon", which is a *state* — true for days
  at a time — rather than an *event*, so it was armed permanently; and it
  re-armed on every session switch, which is why it felt constant. It now waits
  for the daemon actually serving you to change.

- **Fixed: Claude Code no longer opens with a broken bottom, and switching into
  a session no longer garbles characters.** Both were the same message above.
  While it was showing, the terminal painted nothing at all, and when it
  finished it repainted only the rows that had changed since — so everything
  written meanwhile stayed invisible, and the character atlas was never healed.
  It now redraws the whole screen on the way out, which is what you were doing
  by hand with a refresh.

- **Fixed: selecting and copying no longer freezes the view.** Selecting text
  pins the terminal so streaming output cannot yank it away mid-drag — correct,
  but its only way back was "scroll to the bottom", and if you selected while
  already *at* the bottom there was nothing to scroll and the pin never lifted.
  You would see "N new messages" pile up until you switched sessions.

- **Fixed: the first tab in a browser session has a close button again**, and
  Duplicate works on it. That tab is the app's own, so it cannot be destroyed —
  its ✕ once quit the whole app, which is why it was taken away. Now, whenever
  it is showing a real page, its ✕ closes the *page* and returns the tab home.

- **New: middle-click back, forward, reload or history to do it in a new tab.**
  The same gesture you already use on a link, now on the buttons beside the
  address bar. Each new tab lands directly below the one you clicked from.

- **New: collections — browsing history you meant to keep**, and **import from
  the browsers you already use**. A collection is a Markdown file in the
  profile's own jar: frontmatter, your notes as prose, folders as headings,
  links as a list — readable, editable in yedit, and the same file is the
  export. `web-import` reads Chrome, Brave, Vivaldi, Chromium, Helium, Edge,
  Firefox, LibreWolf, Zen and Waterfox, history and bookmarks, from a copy of
  the profile so a running browser is never disturbed. Running it twice adds
  nothing twice. Snapshots that repeat themselves are not written, and a
  collection is never pruned by anything.

- **Fixed: yedit's line numbers drifted further down the file the longer it
  got.** The gutter measured a row height the browser reported but never used
  (20.92px against a real 20px), and spent that error on every line — 42 rows of
  drift on a 400-line wrapped document. It now measures each line as laid out,
  checks its own arithmetic, and if the check ever fails it stops drawing
  numbers rather than drawing wrong ones. The floating "Document | Terminal"
  pill that covered the text is gone; it lives in the titlebar now, and toasts
  no longer land on top of what you are reading.

- **Fixed: three ways a browser process was created for nothing.** Preparing a
  session built one process per tab even for tabs never shown — 13 tabs meant 13
  processes, now 1. Removing a session left a second viewer's processes running
  forever for a session that no longer existed. And every reload leaked a
  network process, five reloads costing five, because a destroy-and-recreate
  briefly looked like an abandonment. This is memory and fan noise you were
  paying for and could not see.

- **Fixed: removing a remote agent session said it worked when it did not.** The
  shutdown only ever spoke Codex's dialect, so for a Claude Code session on
  another machine the request never crossed the ssh hop at all — the local side
  tidied up, reported success, and the agent kept running. It now speaks both,
  checks the far side afterwards, and refuses by name rather than claiming
  success it cannot verify.

- **Fixed: re-pinning a remote session's terminal size reached the wrong
  daemon.** It asked whichever daemon matched the tool's own version instead of
  the one that actually owns the session, so on a machine where an older daemon
  still holds them the request failed five times and gave up.

- **Fixed: the shadow client would not start from inside an agent's session** —
  which mattered because that is the whole point of it. While it was broken,
  testing anything meant using your GUI.

- **New: `server app web profile`** — the profile picker's own actions (avatar,
  protect) are reachable from the command line, sharing one write path with the
  card so neither can drop a setting the other wrote.


- **New: middle-click back, forward, reload or history to do it in a new tab.**
  The same gesture you already use on a link, now on the buttons beside the
  address bar. Middle-click **back** and the previous page opens in its own tab
  while the page you were reading stays exactly where it is — no more
  duplicating a tab first so you can step the copy. **Forward** does the same
  the other way, **reload** opens this page again alongside itself, and
  **history** opens the history page without taking over the tab you were on.
  Each new tab lands directly below the one you clicked from and joins its
  group, so a second middle-click cascades after the first instead of pushing in
  between; and like a middle-clicked link, it opens in the background rather than
  yanking you to it.

- **New: collections — browsing history you meant to keep.** A collection is a
  Markdown file in the profile's own jar
  (`~/.yggterm/web-profiles/<profile>/collections/<id>.md`): frontmatter, your
  own notes as prose, folders as headings, links as a list. You can read it,
  edit it in yedit, or hand it to an agent — and the same file is the export,
  so there is nothing to convert. `yggterm collection --help` prints the whole
  set: `list`, `show`, `new`, `add`, `add-from-history`, `move`, `rename`,
  `tag`, `note`, `promote`, `open`, `export`, `prune`, plus `snapshot now`.
  `add-from-history` reads the very same `history.jsonl` the address bar
  suggests from, so what you file is what you actually visited, and running it
  twice adds nothing twice.

- **Snapshots cannot pile up, and a collection is never deleted.** A snapshot
  identical to the previous one is not written, so a browser left open all day
  leaves one snapshot rather than twenty-four — sameness is the set of pages,
  not the file, because two snapshots of the same tabs always differ in their
  timestamp. Snapshots age out (30 days, 200 per profile, both tunable); a
  collection is never pruned by anything, at any setting, and `prune` prints
  the collections it protected so you can see that rather than take it on
  trust. Promoting a snapshot you want to keep is one verb and changes one
  line in the file.
- **New: bring your history and bookmarks in from your other browsers.**
  `yggterm-headless web-import browsers` lists what is installed (Chrome, Brave,
  Vivaldi, Chromium, Helium, Edge, Firefox, LibreWolf, Zen, Waterfox), `…
  web-import profiles --browser <id>` lists that browser's profiles, and `…
  web-import run --browser <id>` imports one. History arrives as visits in your
  timeline, in the right place in it, so the history page still opens on what
  you did most recently. Bookmarks arrive as one collection with the folders you
  filed them into, still nested. Running it again is safe and is how you pick up
  what the browser has done since — nothing is doubled, and nothing you have
  edited in the collection is moved. `--dry-run` tells you what it would take
  without writing anything.

  The dates are the part worth trusting: Chromium counts from 1601 and Firefox
  from 1970, and getting that wrong would file a decade of browsing under the
  year 2390 while looking perfectly ordinary. Both are converted through one
  guarded path that refuses any date that could not be real. Your browser
  profile is never opened for writing and never even opened in place — the
  import reads a private copy and deletes it, so it works while that browser is
  running.

## 2.12.22

- **Fixed: video judder in the browser.** A YouTube video lurching and dropping
  frames turned out not to be compositing at all. WebKitGTK decodes through
  GStreamer, which loads both the hardware (VA) and software (ffmpeg) decoders
  and picks between them by **rank** — and nothing was ranking the hardware ones
  up. Measured on the live host with a video playing: both decoders mapped into
  the video process while it burned a steady 58–61% of one CPU core. The
  hardware decoders are now ranked first by default.

- **New: `Ctrl+Shift+C` copies the current page's address**, and says so. It
  copies the address of the page you are actually on — not whatever is typed in
  the address bar, which may be half-finished or a search you never ran. A
  clipboard write is invisible, so a silent copy is indistinguishable from a key
  that did nothing; you now get a notification naming the URL that was taken. In
  a terminal `Ctrl+Shift+C` still copies the selection, exactly as before: these
  browser keys only exist while a page has the keyboard.

- **Internal, but it protects you: yggterm now has one sanctioned set of display
  defaults per platform.** Which display backend, whether GL is real, whether
  frames reach the screen zero-copy, and how video is decoded are now a single
  table rather than a decision scattered across three functions that each
  deferred to whatever environment variable it happened to find. This is what
  stops a session from silently coming back as XWayland with software rendering
  after somebody tests something.


## 2.12.21

- **New: you can put the sidebars on the other side.** Settings → Window Chrome
  → **Mirror Chrome** flips the app's chrome about its vertical centre line: the
  cwd tree, the titlebar's two-phase toggle and the **+** button move right, and
  the right-hand rail and its trigger buttons move left. The search box does not
  move — it is the axis. Everything that has a direction flips with it: the
  panels' slide-in, their drop shadows, the resize grips (always on a panel's
  inner edge), the titlebar popovers' growth direction, the attached panel's
  square corner, and the page-edge reveal that lets you reach a panel over a
  full-bleed web page. The window's minimise/maximise/close buttons deliberately
  stay put — those belong to your desktop, not to yggterm. Some people read
  left-to-right chrome and some the other way; this is a preference, not a
  locale, so row indentation, disclosure chevrons and text alignment are
  unchanged.

- **Fixed: the close button no longer sits on an ugly white smudge.** The ✕ and
  the folder-row verbs used to float on a frosted chip so the title would never
  reflow, which meant the title ran *underneath* them and they read as a smear
  rather than as buttons — on the sidebar cwd tree, on ychrome's folder rows and
  in yedit, all from one rule. They are back in the row now: invisible and
  costing no width at all until you hover, select, or reach the row by keyboard,
  and then the title simply truncates to make room, the way every file tree
  does.

- **Fixed: your background browser tabs stop being thrown away while the machine
  has plenty of memory.** A backgrounded web surface was destroyed on a
  ten-minute clock that consulted no memory reading whatsoever. On the live host
  that clock accounted for **134 of 182 page teardowns, and you reopened 109 of
  them** — 49 within half an hour — each one paying a full rebuild plus its lost
  scroll position, form state and SPA route. Across 403 memory samples the
  machine was comfortable every single time. A page is now kept indefinitely
  while memory is comfortable, still parked on the old clock when memory is
  tight, and still dropped fast under real pressure. Backgrounded tabs stay
  throttled and paused as before, so this costs idle CPU nothing.

- **New: the browser keys a browser is expected to have.** `F5` and `Ctrl+R`
  reload, `Ctrl+Shift+R` reloads past the cache, `Ctrl+T` opens a tab with the
  cursor already in the address box, `Ctrl+L` selects the address, `Ctrl+W`
  closes the tab, and `F12` / `Ctrl+Shift+I` toggle developer tools. They exist
  only while a browser owns the keyboard, and by construction they cannot
  collide with the ALT/KeyTip layer — that layer is forbidden from claiming bare
  `Ctrl+<letter>` and bare function keys, which is exactly the shape these take.

- **New: screenshots of a web page are a first-class thing, from the menu and
  from the command line.** Right-click a page for **visible area**, **full
  page**, **this element** and **selected area**. The same four are scriptable
  for agents (`ychrome ctl shot … region=full|element|rect`), and full-page is a
  real single-shot render of the whole document rather than a stitched scroll,
  so there are no seams and no repeated sticky header. `prescroll=true` walks
  the page first for sites that only load content as it comes into view.

- **New: automations — run an agent session on a schedule and have it cleaned
  up.** Describe the job once (which CLI, which machine, which folder, what to
  say to it, and when), and yggterm writes both its own record and a real
  systemd timer, so `systemctl --user list-timers` shows it beside everything
  else on the machine. A run opens the session detached, delivers the prompt,
  and the session closes itself once it has been quiet for its idle budget. A
  run that is still going long past its budget is never killed — it raises a
  notice that survives restarts and reboots and clears only when you say so. A
  job missed because the machine was asleep runs late only if it can still start
  inside its grace window, so a 3 a.m. boot picks up the midnight job and a
  Wednesday afternoon boot does not ambush you with it. "Every two weeks on
  Sunday" is expressible and does not drift.

- **Fixed: `ychrome-vault totp` refuses instead of guessing when the clock is
  wrong.** A host 72 seconds out produced six well-formed digits that were
  always wrong, with no warning — and waiting never helped, because a constant
  skew never drifts into the right window. It now asks the kernel whether the
  clock is actually disciplined and says the clock is the problem. `ychrome-vault
  clock` reports what it sees; `--ignore-clock` overrides deliberately.

- **Fixed: ychrome kept two separate HTTP caches.** The agent engine wrote its
  cache one directory below the browser's, so the two never shared a byte and
  each profile paid every download twice.

- **Fixed: clicking an element by CSS could hit an invisible duplicate.** The
  matcher counted hidden elements as candidates, and its "is this really on top"
  check accepted `<body>` as the answer — which is true of every element on
  every page, so the check never refused anything.


- **New: the camera and the microphone work in the browser — and a page only
  gets them when you say so.** Until now a page that called `getUserMedia()` on
  a yggterm web surface simply **hung**: WebKitGTK raised its
  `permission-request` signal, nothing in yggterm was listening, and the page's
  promise was left neither granted nor refused, forever. Video calls, voice
  notes, camera-based sign-in and QR scanners could not work, and they failed by
  freezing rather than by saying no.
  A page now raises a **native prompt** naming the site and exactly which
  devices it asked for. **Allow**, **Not now** (this once), or **Block this
  site**. Escape, a click outside, a prompt nobody answers within two minutes,
  and closing the page all mean *no* — nothing but the Allow button hands over a
  device, and no keystroke can.
  Your answer is remembered **per site, per device, by ychrome** — the same
  place that holds ad blocking and per-site zoom — and every remembered decision
  is listed in the browser's Settings pane under **Camera & microphone**, naming
  the site and what it holds, with **Revoke** to take it back. A grant reaches
  that one site and no other: a sub-domain never inherits it. Device names stay
  hidden from a page that has not been allowed one, which is the standard
  privacy rule.

- **The session Web View shows the whole session now — including what the agent
  DID.** It used to show prose only, and for every Claude Code session it showed
  neither: the reader behind it called Codex's parser on whatever file it was
  handed, a CC transcript shares no record type with a Codex rollout, so it
  parsed to zero messages *silently* and the surface fell back to a hardcoded
  "Resume Codex session &lt;uuid&gt;." placeholder. That placeholder was the Web View
  for every CC session, on both machines. A live LOCAL agent session was worse
  still: its hydration path was an empty `{}`, so the toggle was there, it was
  clickable, and it opened onto nothing.
  Both are fixed, and the model underneath grew the axis it was missing. A
  transcript is now read as a **timeline**: prose, the agent's reasoning, and
  **tool calls as first-class collapsible rows** — `[mark] Tool — the command`
  on one line, folded, with `+N −M` when the call changed something and its
  changed files as chips when you open it. That is most of a session: roughly
  57% of a Codex rollout and 96% of a Claude Code transcript is the agent
  working, and all of it used to be dropped before it reached the screen.
  Every message also has a **Copy** button, and a long transcript loads from the
  tail rather than whole.

- **Fixed: the tab rail now LOOKS like the cwd tree, and every row list shares
  the tree's drag.** The rail had become a tree structurally but still read as
  something else: its folders drew a bare triangle where the cwd tree three
  pixels away draws a **folder icon — filled when open, outline when shut** —
  and its drag was missing most of what makes the tree's drag feel like
  yggterm's. Both are now single-owner components. A folder row wears the
  folder glyph in its leading slot and the disclosure chevron in a new
  always-visible trailing slot, exactly as the cwd tree does.
  **The whole drag experience is now ONE object** (`yggui::RowDragGesture`) that
  the rail, every contributed app pane, and anything added later all drive —
  because there is one pointer. That means, everywhere at once: a floating
  **drag ghost** that follows the pointer from the window root and names where
  the row will land; **spring-loaded folders** — rest a drag inside a shut
  folder and it opens under you, so filing something two levels down is one
  gesture instead of drop-open-drag-again per level; **Escape to abandon** a
  drag; and a drop that no longer also *clicks* the row it moved (dragging a
  tab used to switch you to it). Contributed panes — yedit's notes among them —
  inherit all of it with no app-side change: declaring `reorder_action` is the
  whole opt-in.
- **New: folders inside folders, in the tab rail.** A folder can hold folders,
  arbitrarily deep — drag one in, or use the new "New folder inside this
  folder" button on any folder row. Folders still sit above loose tabs at every
  level, the nesting survives a restart, and a folder can never be dropped into
  its own descendant. Deleting a folder now lifts its contents — sub-folders
  included — up one level instead of only rescuing its tabs.

- **Fixed: the vertical tab rail IS the cwd tree now.** It hand-rolled its own
  folder tree — a fourth tree in the product — and its drag could only ever
  re-parent a tab; dropping one beside another did nothing. Every rail row,
  folder and tab alike, is now the shared session-style row: one component, one
  disclosure chevron, one indent, and one reorder engine
  (`yggui::reorder_row_tree`, of which a flat list is the degenerate case — the
  separate flat helper is gone). What you get: **folders above tabs**, a folder's
  tabs indented under it, **drag that reorders as well as re-files** (in and out
  of a folder, and among siblings), **tab rows you can rename** in place by
  double-click or the row menu, and **"New folder" opening with its name already
  selected** so the first keystroke replaces it. Contributed sidebar panes
  inherit all of it: `list-row` gained `depth` / `expanded` / `expand_action`, so
  any app can declare a tree and a drop now reports the group it landed in.

- **Fixed: pasting an image into a web app now works.** Ctrl+V of a screenshot

- **Fixed: `server app web` now works on `yggterm-headless`, not just the GUI
  binary.** The entire web-surface verb plane — `eval`, `read`, `await`, `do`,
  `fill`, `wait`, `ensure`, `frames`, `batch`, `lease`, `totp`, `fill-vault`,
  `fill-card`, `screenshot`, `cookies`, `find`, `devtools`, `capture-element`,
  `reload`, `close` — was implemented inside the GUI binary only, so the
  headless CLI answered `unsupported app control command: web` for every one of
  them, and its `--help` did not list the plane either: the whole surface read
  as "not built" to anyone driving the headless binary. The plane now has one
  owner that both binaries call, so the verbs, their behaviour and their help
  text are the same on either, and a new verb lands on both at once. Ctrl+V of a screenshot
  into a chat composer (open-webui was the report) did nothing, while pasting
  text was fine. WebKitGTK hands the page an EMPTY `clipboardData` for an
  image-only clipboard — measured, and reproduced in a bare webkit2gtk window
  with no yggterm in the process, so the defect is the engine's: its paste
  DataTransfer never carries a file at all. The image IS reachable through
  `navigator.clipboard.read()`, which works because every surface is already
  built with the clipboard grant, so every page surface (and every popup one
  opens, every frame) now re-delivers the paste with the file the engine hid. A
  paste the engine got right is untouched, text pastes are untouched, and an
  image nobody claims still lands in the editor exactly where the engine would
  have put it.
- **Fixed: a Claude Code viewport no longer stays broken at the bottom until you
  type a slash.** The reveal screen-reconcile is what repairs a wrong frame, and
  it was gated on 1.2 s of output silence with a rearm that had no ceiling — so
  on a working agent, which never stops streaming, it could be deferred for the
  whole turn. Its only escape required the viewport to have already gone
  near-blank, which caught the catastrophic case and did nothing for the far more
  common partially-broken bottom. Measured on the live host: 198 deferrals
  against 32 completed reconciles in 83 minutes, in chains ~40 rearms deep
  spanning ~2 minutes. The quiet window is still preferred; after 12 s the repaint
  is forced regardless of output.
- **Fixed: dragging a selection over a streaming session no longer stalls the
  terminal.** The previous fix made per-event work O(1) but coalesced the
  expensive half to `requestAnimationFrame`, so the O(selected-cells) selection
  serialization still ran ~60x/second on the thread that also runs the xterm write
  pump. A live drag now schedules nothing — drag-end performs the single
  serialization anyone can observe, which every reader already flushed for.
- **Three viewport bug classes became measurable instead of arguable.** Reconcile
  deferrals report `defer_chain_depth`/`defer_chain_ms` (the trace rate-limiter was
  hiding 2.8x of them, so a line count was never a deferral count) and a forced
  repaint emits `screen_reconcile_forced_deadline`; a finished drag emits
  `drag_selection_complete` with its event count, duration and flush cost; and the
  cold-mount veil now reports every disposition including the host-torn-down path
  that previously ended silently, with `cold_mount_veil_count` and
  `cold_mount_veil_oldest_age_ms` exposed on `server app state` so a veil stuck
  over a terminal can be seen from outside the webview.
- **ALT+ KeyTips now reach every visible control — the §12.2 inversion, at the
  overlay boundary.** Opening the ALT layer derives a hotkey badge for every
  visible interactable that has no declared letter and no per-element excuse:
  one DOM walk collects them, the existing assignment ladder letters them
  (declared letters always win), the existing badge painter paints them, and
  pressing a derived letter clicks its control. Settings, the notifications
  panel, the Connect SSH form, the daemon control, and dialog buttons are all
  keyboard-reachable — a top modal confines the badges to itself, so
  chord-opened dialogs no longer dead-end at the mouse. Subtree
  `data-keytip-exempt` stamps are dissolved and forbidden; the few remaining
  exemptions are per-element, each with a named reason. New agent probes:
  `server app keytips audit [--json]` reports the corrected three numbers
  (reachable / excused / orphan, plus subtree-exemption violations), and
  `server app keytips show|hide` opens/dismisses the overlay through the same
  path as the clean ALT tap.
- **Fixed: passkeys now reach agent-created browser surfaces.** `web ensure`
  awaits the app's surface policy before building — a surface constructed
  while the policy was still in flight permanently lacked its userscripts and
  the signer bridge, so WebAuthn read as "not supported" on every surface an
  agent made (a human won that race by sitting still for a second; an agent
  never did). The wait is bounded: an exhausted policy fetch is re-armed and
  retried inside the same call, and a policy that never arrives is refused by
  name (`policy_gate_not_ready` + the gate state) instead of silently building
  an unprotected page. Every ensure response now reports which policy state
  the surface settled on. Human click-to-open behavior is unchanged.
- **Fixed: `YGGTERM_APP_CONTROL_PID` now works as the exported default it was
  documented to be.** Every `server app` verb used to clear the exported
  variable whenever the invocation carried no `--pid` flag — so the very
  setting the multi-client error message told you to use never survived to
  resolution, and whether a verb appeared to honour it depended on how many
  GUI clients were registered at that moment. Target resolution now goes
  through one owner for every verb: an explicit `--pid`/`--client` on the
  invocation wins, and with no flag the exported environment stands.

## 2.12.19

- **Fixed: keyboard scrolling works on app-shell sites, and page scrolling is
  smooth.** PageUp/PageDown/Home/End/Space did nothing on pages that pin the
  page itself and scroll an inner pane (most modern web apps): the engine only
  scrolls the focused element's ancestors, and the real scroller is not one of
  them. The browser surface now pages the pane you are reading — and stands
  down wherever the page, a text box (shadow-DOM text fields included), or a
  widget owns the key, so Space in a chat box or on a button behaves exactly
  as before. The engine's smooth scrolling is also on for browser pages, so
  wheel and key scrolls glide instead of jumping; the terminal deliberately
  keeps its own scrolling untouched.
- **Fixed: Alt+Left/Right navigate.** They traverse the engine's own history —
  the same history the toolbar back and forward buttons drive.
- **The mouse back/forward buttons (8/9) are wired to that same history**, and
  an engine bug that silently ate a press landing over empty space is fixed on
  the way. This half has no live proof yet — it still needs verification on a
  real desktop before it counts as fixed.
- **Fixed: coming back to a browser session no longer grows a duplicate of the
  first tab.** The saved tab list now remembers which row IS the browser's first
  tab, so a rebuilt session hands that page back to the first tab instead of
  reopening it beside a re-minted start page — the pairing that added one copy
  of your first tab every time yggterm re-attached a running browser. The
  copies this bug already left in a saved list are collapsed on the next
  restore (only exact same-page loose copies of that tab; anything filed in a
  folder or on a different page is untouched). Re-attaching a running browser
  also returns its first tab to the page you were on rather than the page the
  app was launched with, and saved tab lists written by older versions still
  load unchanged. The daemon closes the replay half of the same bug: attaching
  to a running app used to replay the app's original "open" announcement from
  retained scrollback as if it were happening now, which could re-mint the
  launch page over your tab — and, with tab restore off, delete your page's
  saved row. A consumed announcement now replays only as an inert "already
  seen" marker; live announcements, a just-launched app, and catch-up reads
  are untouched.
- **Fixed: dragging a mouse selection over a busy agent session no longer
  stalls the app.** While an agent CLI streams output, every twitch of a drag —
  and every streamed write underneath a live selection — re-serialized the
  entire selected text and re-ran bookkeeping on the same thread that paints
  the terminal, so the longer the selection grew, the worse the jank got. The
  per-event work is now constant: the viewport pin that stops streaming output
  from yanking your selection mid-drag stays immediate, and the selection
  recording is coalesced to the end of the frame and flushed the moment the
  drag ends — so a middle-click paste still always gets the final selection.

## 2.12.18

- **Security: a web page can no longer drive ychrome's settings or reach your
  vault.** ychrome's settings pane is served over a small local endpoint, and
  that endpoint was reachable from any page you visited — so a hostile site could
  have switched off ad blocking, deleted a userscript, changed the browser
  identity, or asked for a saved credential and been handed it, because a
  credential fill is delivered as a script into the page that asked. The
  endpoint now requires a per-session key that yggterm receives over the
  terminal stream, which is the one channel a page cannot read. Reads that
  contain no secret (the ad-blocking ruleset a page can already see, the zoom
  table, and a liveness check) stay open, so an older yggterm keeps its ad
  blocking while you upgrade.

- **Fixed: right-click menus now close the way you expect.** Clicking anywhere
  outside a menu closes it, Escape closes it, and a menu whose row disappeared
  closes itself — previously the only reliable way out was picking an item, and
  a menu opened at the wrong moment could sit on screen indefinitely.
- **Fixed: the tab rail's right-click menu stays inside the rail.** It used to
  extend over the page, where the page always paints on top — so most of the
  menu was invisible. The classic tab strip's dropdowns now briefly rest the
  page while they are open, for the same reason.
- **Fixed: "Continue tabs from last time" now actually continues the page you
  were on.** The page you browsed in the app's own tab was never saved, so a
  restart came back on the start page instead of your page. It is saved now,
  restored into the same tab — and a saved tab list can no longer be emptied
  by anything except you closing your tabs.

- **New: assistants can drive a headless web page from the command line.**
  `yggterm-headless server wpe <verb>` opens a page, navigates it, clicks,
  types, reads text back and saves a screenshot of it — without a window, a
  display, or a browser on your screen. It runs in its own process, so a page
  that crashes cannot take yggterm down with it, and a slow page cannot make
  yggterm stop answering everything else. `server wpe agent status` says
  whether that process is running and, if it stopped, why. On a machine that
  has not been set up for this, every command answers plainly that the piece is
  not installed and where to get it, rather than failing in a confusing way.

- **Fixed: a hundred browser tabs no longer means a hundred browser processes.**
  Tabs you were not looking at inside the session you *were* looking at used to
  keep their page alive for as long as the app ran, however long ago you had
  last opened them — so a heavy browsing day only ever added weight to the
  machine. A background tab now goes quiet like a background session does, and
  after ten minutes off screen it hands its memory back; clicking it brings the
  page straight back from the address it was on. Nothing that is on screen is
  touched: not the tab you are reading, not a tab you have pinned into a split
  pane, and not a tab playing audio — a playlist you started in another tab
  keeps playing. Tabs you have never opened still cost nothing at all, exactly
  as before. The ten minutes is yours to change:
  `~/.yggterm/web-surface.json`, `{"tab_background_hold_secs": 600}` (0 lets a
  tab go the moment you leave it). What a reclaimed tab does not keep is where
  you had scrolled to and anything half-typed into a form on it.
- **New: browser profiles have emoji avatars, and can be protected from
  deletion.** Every profile now shows an emoji instead of the first letter of
  its name, and where a named profile's pill appears above the page it carries
  that same emoji — so you can tell at a glance which identity a window is
  browsing as. (The default and temporary profiles show no pill, as before.) A
  profile you have not customised gets a distinctive emoji picked from its name,
  and it never changes on its own. Right-click a profile card to choose your
  own, or to mark the profile protected: a protected profile's delete button is
  gone, and the default profile can no longer be deleted at all. When a delete
  is refused you are now told why instead of the button quietly doing nothing.
  Right-clicking the avatar field itself still gives you the usual Copy/Paste
  menu, so pasting an emoji works without an emoji keyboard.
- **New: a session an assistant opens for itself now says so in its name.**
  Until now a scratch session an assistant created was named after the folder
  it opened in, which is exactly how your own terminal in that folder is named
  — so a leftover row was impossible to tell apart from one of yours by its
  name alone. Such a row is now called after the assistant that opened it and
  what it was opened for. A session you open yourself is unchanged, and an
  assistant that supplies its own name still gets that name.
- **Fixed: closing a session from the command line now checks that it really
  closed.** It used to answer "removed" as soon as the request went through,
  which was true of the request and not of the session — a row could still be
  in your sidebar, and a program the session had been running could still be
  running, hours later. The answer now reports whether the row is actually gone
  and whether everything the session was running has stopped, and when it has
  not, it says which programs are still alive and why it could not confirm.
  It reports them; it does not kill them for you.
- **New: you can ask what is running inside your terminal rows, and what it is
  costing.** A row keeps its terminal alive on purpose — that is the whole
  point of them — but until now nothing told you that something you started
  days ago was still in there burning the fan. `yggterm-headless server
  terminal tenants` now lists, for every row: the command in front, everything
  running underneath it, the processor time the row has used, and how long the
  oldest thing in there has been sitting. It answers only when you ask, so it
  costs nothing the rest of the time, and any row it cannot look inside says
  why instead of reporting a comfortable zero. A row whose terminal is held
  somewhere else is measured there and answered here, so the reading never asks
  you to go and look elsewhere.
- **New: rows made by a tool now say who made them, and can be told to clean
  themselves up.** A row created from the command line records the process that
  asked for it, this machine, and an optional note about what it was for, and
  that record survives a restart. A caller can additionally mark a row
  disposable at the moment it creates it, and it has to say WHICH rule it
  wants — closed once a process it names is gone, or after a chosen stretch of
  silence. Asking for disposal without naming one is refused rather than
  guessed at, because the obvious guess (the thing that launched the caller)
  is usually already gone a second later and the row would vanish under you.
  Rows you make yourself are never affected, rows created without that mark are
  never affected, and the close is an ordinary close: the row goes away
  properly rather than being yanked.
- **Fixed: a plain shell no longer disappears from the sidebar when yggterm
  updates itself.** An agent session survives a version change because the agent
  keeps its own transcript, so yggterm can re-open it. A plain shell has no such
  record, and until now its row vanished along with the old version's copy of
  the terminal — one was lost mid-session and the user had to notice it was gone.
  The row now stays exactly where it was, with its name and its folder, and
  clicking it opens a fresh shell in that same folder. The old terminal's
  scrollback is still lost; keeping that too needs the update to hand the live
  terminal across rather than let it go, which is not built yet.
  A shell you close yourself still goes away, as before.
- **Changed: when the background service updates itself, the terminal says so
  and stops drawing until it settles.** Swapping the service re-opens every
  running session, and the flood of redrawing that follows was the app's most
  expensive minute — spent painting frames that were half-finished anyway. The
  window now tells you what is happening, covers the viewport with a plain
  still panel, and puts the terminal down until the new service has picked your
  sessions up; nothing is lost, because the service keeps every byte and the
  terminal reads them back when it wakes. If the signal ever goes missing the
  app resumes drawing on its own rather than leaving you behind a cover.
- **Fixed: the sidebar keeps the order you put it in when the daemon is
  replaced.** The app has always written down the order of your session rows,
  and it kept writing it down faithfully — but nothing ever read it back. So
  after an update the rows came back in whatever order the rebuild happened to
  produce: rows recovered from disk first, rows picked up from the outgoing
  daemon appended after them, and the two sessions you were actually working in
  pushed from the top of the list down to sixth and seventh. Rebuilding a
  session list now ends by putting the rows back in your order. A row the app
  has never seen before keeps the place the rebuild gave it, and a row you
  closed cannot come back this way — the restore only rearranges rows that are
  already there.
- **New: a daemon replacement leaves a record of your row order beforehand.**
  It lands in `~/.yggterm/manual-snapshots/` as `pre-daemon-swap-<time>-<pid>.json`
  and holds the row order plus the whole order ledger, so a bad restart is
  recoverable by hand as well as automatically. The newest 32 are kept.
- **Fixed: `yggterm server reorder` now moves rows that have no running
  program, and says what it actually did.** It used to quietly ignore any row
  without a live session — nearly half a typical sidebar — while still
  reporting the full list back, which read exactly like success. It now reorders
  every row, reports `applied` and `skipped` lists, refuses to invent a row that
  does not exist, and exits non-zero when anything was skipped.
- **Fixed: a web page an agent is driving can no longer exist without a row you
  can see.** Closing a session left its web page alive, and an agent could then
  attach to that leftover and browse with your profile for an hour with nothing
  in Live Sessions to show for it — you could not see it, click into it, or take
  it back. Closing a session now ends its pages, and asking for a page under a
  session you closed is refused outright, with the reason and the remedy
  (the agent makes its own session, which gives you a row).
- **Fixed: yggterm stopped blaming you for touching a page you were never
  shown.** An agent's work was being cancelled with "the user took this surface"
  on pages that had never appeared on screen, and once it happened that page was
  unusable until it was rebuilt. Real input on an invisible page still stops the
  agent — that can genuinely happen and is worth stopping for — but it is
  reported as what it is, and nothing is held against you or against the agent's
  run.
- **Fixed: characters you typed while an agent was working sometimes went into
  the page and were counted as the agent's.** After the agent typed into a form,
  the next few keys you pressed were treated as part of its own typing, so they
  landed in the field with no warning and without handing control back to you.
  The agent's typing is now only ever credited for a quarter of a second, so
  anything you type after that is unmistakably yours and takes the page back.

## 2.12.14

- **Changed: yggterm asks the machine whether it has usable graphics hardware
  instead of assuming it does not.** The app had decided once and for all that
  this machine had no usable GPU — one failed check on the wrong device,
  generalised into "there is no GPU here" — so every character the terminal
  painted was drawn in software. It now probes at startup and believes the
  answer, and the graphics chip is verifiably doing the drawing again.
  ⚠ **How much processor this saves is not yet established.** The large
  improvement first reported was measured against a much busier period and does
  not survive a like-for-like comparison; at matched load the difference is
  around a tenth, with low confidence, and the window since has not been busy
  enough to settle it. It is not a regression, but do not expect the machine to
  feel different yet. If a machine's graphics really are broken, the old
  behaviour is one setting away (`YGGTERM_FORCE_SOFTWARE_GL=1`).
- **Fixed: the app stalling for seconds at a time while it scanned for
  sessions.** The background scan was copying its entire picture of a remote
  machine once for every session on that machine — hundreds of times per pass,
  megabytes each. The worst pause measured went from over thirty seconds to
  under a twentieth of a second.
- **Faster: saving state no longer rewrites the whole file when nothing
  changed**, and the screen a session hands out is remembered until something
  actually changes it.
- **New, for driving a browser from an agent:** cookies can be moved in and out
  of a page's session, one element can be photographed on its own (a captcha, a
  QR code) even when the browser is not on screen, a page's frames can be listed
  and addressed, buttons can be clicked by their visible text instead of a
  brittle internal name, waiting can key on the address bar rather than a page
  that is about to be replaced, a password can be typed straight from the vault
  without ever being printed, and a run of actions can be sent as one batch that
  a real click still interrupts.
- **Fixed: a browser tab that had died could not be revived** without destroying
  the whole session around it. Reviving now checks whether the page is actually
  alive, rebuilds it when it is not, and says which it did.
- **Fixed: several commands failed by going silent.** A command this version did
  not understand used to be deleted, leaving the caller waiting for an answer
  that was never coming; asking a dead page to run something reported the same
  error as asking it for an unsupported value; and a batch where every single
  action missed still reported success.

## 2.12.13

- **Fixed: a session made in a wider window no longer paints garbled text.** A
  busy agent session could show letters from two different frames merged into
  one line — `uof examrnmanipulation` where the agent had written `of exam
  manipulation` — and resizing the window sometimes cleared it and sometimes
  did not. Three sizes were in play and only two were ever compared: the
  session's own terminal, the window showing it, and yggterm's private copy of
  the screen, which kept painting to the width the window used to have. The
  private copy is now trimmed to the session's real width wherever the screen is
  handed out, a resize repairs it instead of skipping the work when the terminal
  size happens to match, and the window refuses to paint a screen wider than
  itself.
- **Fixed: the window comes back if it crashes.** If yggterm's window died on a
  crash, nothing brought it back and every session went invisible until you
  relaunched by hand. It now restarts itself after a crash — and only after a
  crash: quitting, a restart for an update, and closing the window all stay
  final. Rate-limited, so a window that cannot start does not spin.
- **Fixed: clicking a session on a remote machine no longer waits on a re-check
  you already passed.** Every ten minutes the first click on a remote machine
  paid for a fresh round trip to re-prove a program that had just worked; on a
  slow link that was the single biggest cause of the app stalling. The known-good
  answer is now used immediately and re-proven in the background. A changed
  program is still proven before use.
- **Fixed: a screenshot taken right after switching back to a session showed the
  session you left.** The picture was assembled oldest-last, and a session you
  return to is older than the one it replaced, so the stale one was drawn on top.
  The session you are looking at is now drawn last.

## 2.12.10

- **Fixed: an app's page can be brought back without putting it on your screen.**
  A program running in a session tells yggterm about its page over the terminal
  stream, and until now only the on-screen terminal was listening. So a page that
  had been put away (or one belonging to a session you had never opened) could
  not be brought back at all — the message that would have rebuilt it had been
  read by something that no longer existed. yggterm now also listens where the
  session actually lives, and keeps each app's latest message, so the page can be
  rebuilt on request. Nothing that needs your presence is kept or replayed.
- **Fixed: reading a session's screen no longer requires opening it.** Asking for
  the contents of a session you have never opened used to answer "no terminal",
  which is when you most want to look. It now answers from the session's own
  screen and says where the answer came from.
- **Fixed: yggterm re-announces itself if its registration goes missing.** The
  window registered itself once at startup; if that registration was lost, the
  window kept working while becoming invisible to everything that looks up "which
  window do I talk to". It now notices and re-registers.

## 2.12.9

- **Fixed: moving a Claude Code session with `/cd` now moves it in the cwd tree,
  on remote machines too.** Sessions on your own machine already followed a
  `/cd`; sessions on a remote machine kept sitting in the folder they were
  started in, forever. The remote scan read only the beginning of each
  transcript and took the first folder it saw there — but a `/cd` is recorded at
  the *end*, often megabytes later. It now reads both ends of the transcript and
  trusts where Claude Code itself filed the session.
- **Fixed: a renamed session on a remote machine kept showing its old name.**
  Same cause — a rename is appended at the end of the transcript, past the point
  the scan stopped reading. On one machine that was 130 of 175 sessions.
- **Fixed: you can type in a yedit editor again.** Clicking into the editor put
  the cursor there and then lost it again about a tenth of a second later, so
  writing anything meant clicking between every few keystrokes. A click anywhere
  in the window hands the keyboard back to the terminal, and that handler had
  never been told that an editor covering the terminal owns the keyboard — it
  already knew about web pages, just not documents.

## 2.12.4

- **Fixed: a live agent session would blink and stop taking keystrokes for a few
  seconds, over and over.** A background handoff meant for retiring an old
  background service was releasing this machine's *own* live sessions, because it
  treated any other service it could see as a newer replacement to hand them to.
  On a machine with leftover services from earlier updates that meant your oldest
  idle Codex/Claude Code session had its terminal torn down and re-resumed roughly
  once a minute — you saw a burst of flicker and a few seconds where typing did
  nothing. Only a genuinely newer service now counts as a replacement, and a
  session that comes straight back is no longer handed over again in a loop.
- **New Codex and Claude Code sessions now keep themselves alive by default.**
  They used to be created as "closes with the app" (the blue dot) while every
  other agent session in your list was green, so a session you had just started
  was the one most likely to be interrupted. Plain shell terminals are unchanged —
  they still keep alive only if you ask them to.
- **The terminal is better at taking your keystrokes back after you leave the
  window.** The safety net that re-arms the terminal when keyboard focus has
  drifted away used to switch itself off whenever the browser engine claimed the
  window was not focused — which on this desktop it wrongly does for a window you
  are looking straight at. It no longer asks that question.
- **The app now records why you can or cannot type.** `server app state` reports
  how long input has been dead and which gate is holding it, and the trace keeps a
  line for every window focus change and every input-policy decision. Diagnostics
  only.

## 2.12.3

- **Better self-diagnosis for two rendering/connection glitches.** Added telemetry
  so the app can now automatically flag (a) a viewport that starts repainting
  abnormally fast (the rare "blinking" corruption) and (b) a background service
  stuck retrying a remote session — states that previously looked "healthy" to the
  instruments. No behaviour change; these help catch the issues faster next time.

## 2.12.2

- **Fixed a terminal that could come up blank.** In a rare case a session's
  viewport painted nothing but its background — no text, no cursor — even though
  the session was alive and its output was intact underneath. It happened when the
  terminal's rendering surface got detached from its slot while an empty shell was
  left in its place, and the usual self-repair could not see the problem, so the
  blank persisted until you switched away and back. The app now notices when the
  live surface is missing and re-attaches it automatically, and it grew new
  health checks so this class of blank can never again be scored "healthy" while
  you are staring at an empty screen.

## 2.12.1

- **No more phantom "session finished working" pings.** An idle background agent
  session could briefly read as "working" for a single ~2.5s poll and then go
  idle again, and that false blip fired a "finished working" toast + chime even
  though the session never actually did anything. The notification now waits for a
  session to be genuinely working across a couple of polls before it can announce
  a completion, so a one-poll blip stays silent. The blinking activity dot is
  unchanged.
- **Your Live Sessions list no longer shrinks after an app update.** When yggterm
  swapped to a new build, a rare handoff between the old and new background
  services could leave some of your open sessions invisible — the sessions and
  their history were always intact, but the rows vanished from the list until you
  reconnected them by hand. The new service now adopts every session the previous
  one held — both the ones actively running and the dormant ones — before it takes
  over, and it loudly records any row it cannot account for. An update no longer
  costs you your working set.

## 2.11.6

- **The titlebar buttons close the right sidebar again.** Once an app's
  contributed pane (e.g. a vault pane) had held the rail and its app stopped
  offering it, the rail got stuck open: ⓘ, ⚙, the bell and Connect SSH each
  re-opened their panel instead of closing it, and clicking the same button twice
  never converged. The panel the buttons compared against was the internal one
  still pinned to the departed pane, not the one on screen; they now both read
  the same value. A pane whose app is gone for good also stops holding the rail
  slot, so the state cannot be entered in the first place.
- **Remote sessions no longer come back with a broken bottom after you switch
  away and back.** A session first shown in a tall window persisted an 81-row
  grid; a later, shorter (63-row) window never corrected it because the client
  only sends a resize when its size *changes* — so every re-open re-pinned the
  remote PTY to the stale 81 rows and the CLI painted 18 rows off the bottom of
  the viewport (blank void, collapsed composer). The forwarding daemon now
  records the attached client's viewport as the source of truth, so the persisted
  grid converges to the window you're actually looking at instead of a stale one.

## 2.11.5

- **Sessions you close stay closed across a GUI/daemon restart.** Two compounding
  defects let closed sessions resurrect and jam the Live pane after a restart:
  1. *Permanent persist-mute.* A daemon that armed an update-restart snapshot but
     whose handoff never converged (e.g. a same-version successor died on a socket
     collision) kept serving the GUI while permanently muting its own
     persistence — so every session you closed lived only in memory and the next
     cold-restore resurrected it from the frozen snapshot. The persist mute is now
     SOFT for the update-restart case: it self-heals after a 120s grace window
     (far longer than any real relaunch, and a genuine newer successor still holds
     the hard gate-#8 mute), so a stranded de-facto owner resumes writing its true
     state to disk. Client-close session-preservation behavior is unchanged.
  2. *Takeover re-merge.* When a new daemon took over a superseded one, it merged
     the union of the old daemon's live sessions — including stale metadata for
     sessions you had CLOSED on the authoritative daemon (a lingering old daemon
     never saw the closes). Takeover now rescues from a superseded daemon ONLY the
     sessions it still owns a live terminal runtime for (local PTYs, incl.
     non-keep-alive shells that would otherwise be lost); it never revives
     closed-and-forgotten metadata rows.

## 2.11.4

- **Two machines that each build their own yggterm stop re-provisioning each
  other's binaries** (the "ping-pong" that left a host's running daemons
  mismatched with its on-disk CLI and caused the stale-daemon verdict storm).
  Remote protocol compatibility is now VERSION-ordered, not binary-hash
  equality: a same-or-newer remote binary is served as-is — a peer's binary is
  never overwritten sideways or downgraded — and an older remote is upgraded,
  which is the only direction provisioning now moves. The invariant the old
  binary-hash gate protected (no wire change without a new version) moved into
  the repo: a protocol shape-stamp test fails any change to the daemon
  request/response enums until the version is bumped and the stamp re-taken in
  the same commit.

## 2.11.3

- **A session no longer goes permanently untypeable after a daemon handoff**
  ("the most helpless state": the viewport printed
  `Error: terminal session not found: …` on the input line and only a manual
  session restart recovered it). A keystroke whose runtime key no local PTY
  holds now recovers instead of erroring into the PTY: the daemon first ADOPTS
  the runtime if another reachable daemon actually owns it (the keystroke goes
  through, nothing lost), else it RELAUNCHES the session exactly like a
  user-initiated restart (that one keystroke is dropped — there was no PTY to
  receive it). Relaunches are rate-limited per session so a held key cannot
  storm the resume path.
- **Hollow preserved-owner registry entries are detected and dropped.** A
  predecessor daemon that merely re-preserves a runtime key toward an even
  older, dead daemon LISTS the key but cannot serve it; such entries pinned
  `hot_update_handoff_active` true for days (live-caught: 8 entries, 4 days),
  deferring hot updates and routing keystrokes into a dead chain. Preserved
  owners are now validated against what a daemon actually OWNS — on every
  proxied-request error, on adoption, and in a new periodic registry
  revalidation (5-minute cadence on the background chore thread).
- **Opening or working across machines no longer stalls minutes behind a slow
  host's first-time provisioning.** The remote-binary resolver took a
  per-target lock BEFORE consulting its cache, so during one slow bootstrap
  scp (live-measured: 263s to a slow host) every other resolve to that target
  — including pure cache hits — queued behind it, surfacing as multi-minute
  GUI startup syncs and daemon-request stalls (`terminal_ensure`, even
  `shutdown`). Fresh cache entries now resolve lock-free (double-checked
  locking); the perf span distinguishes `cache_hit` from
  `cache_hit_after_lock_wait` so the wait is measurable if it ever returns.
- **Resolving a remote binary no longer re-hashes the 17 MB local payload on
  every call.** The local build id is memoized by file identity (path, size,
  mtime); it re-reads only after a deploy actually changes the binary.

## 2.11.2

- **The titlebar reveals ON TOP of a web surface, the page runs flush to the
  viewport, and a browsing session's row blinks for the page — not the app.**
  A batch of user-reported defects in the browser surface (2026-07-13).

  The titlebar reveal used to move into FLOW over a web surface, so every hover
  re-laid-out the whole window. It is now the same floating overlay everywhere;
  what moves instead is the native webview: the surface reconciler clamps its
  rect below the titlebar's live bottom edge, so the collapsed 6px hover sensor
  is real DOM and a revealed titlebar sits on top of everything with only the
  page dipping under it.

  The web overlay no longer takes the terminal frame's 4px inset — that inset,
  painted in the chrome colour, WAS the "border around every page" (near-black
  on a dark chrome, a light band on a light one). A page runs edge-to-edge now.

  Ychrome's chrome (tab strip, address bar) borrowed the terminal's colour
  theme; the light/dark choice is now browsing config Ychrome owns and yggterm
  paints — a general default (ships LIGHT) presented as a Light ↔ Dark slider
  in Ychrome's settings pane, plus per-site overrides, riding a stat-only
  `appearance_version` exactly like per-site zoom.

  Closing the right panel in vertical-tabs mode is a VIEW gesture now: the rail
  hides, the vertical pref stays on, and the tab strip stays collapsed —
  chromeless browsing, instead of the strip springing back. The ⊟ button hides
  and re-raises the rail without touching the mode; leaving vertical mode lives
  where a mode change belongs, in the settings pane's toggle.

  The tab rail's tenancy is decided by surface LIVENESS, not map presence: a
  defunct app (exited; the event-driven sweep never fired again) used to pin
  its empty "Tabs" panel onto whatever session you switched to, hiding your own
  sidebar. And a pane-contributed toggle's switch no longer shears apart beside
  a long label (`flex:0 0 auto` on the track — the SponsorBlock / cookie-row
  "UI corruption").

  A session showing a web surface no longer blinks its working dot from launch
  to quit (the browser is a perpetually-running foreground process, so the
  shell "working" heuristic is meaningless there): the row's light is the
  PAGE's — blinking while the active tab loads, steady once loaded. A load that
  finishes while the session is backgrounded cannot strand the light ON (it is
  snuffed when the surface is stashed).

- **A web surface lives IN its viewport, and a popup is a real popup.** Six
  user-reported defects in the browser surface.

  The native webview was pasted OVER the viewport: a native GTK child paints
  above all DOM, and with the titlebar auto-hidden the titlebar is an overlay on
  the content, so the surface swallowed it whole along with the viewport's frame
  — and it could not even be hovered back, because the reveal sensor was under
  the webview too. The titlebar now stays a floating overlay and the surface
  reconciler clamps the native webview below its live rect (see the later
  entry), and the web overlay is a tenant of the viewport, which is what makes
  it survive a resize or a split.

  "Continue where you left off" restored the tab SET but not the PLACE: it
  stacked ychrome's start page on top of the session it had just restored. The
  tab store now records which tab was in front, and a launch that carries no URL
  of its own lands there instead. (A restored tab also opened BLANK when
  selected: egress belongs to a run, not to a saved tree, so a restored tab has
  no `effective_url` until it is asked for.)

  The tab rail's new-tab and folder buttons are icons on the Tabs heading, and a
  loading tab blinks green in both tab homes — the same traffic-signal vocabulary
  the live-session rows use, driven by the engine's own `is-loading`.

  And a popup was not a popup: the create handler denied the window and the shell
  reopened the URL in a fresh webview, so `window.opener` was `null` and
  `window.close()` had nothing to close. Every popup sign-in (claude.ai ->
  Google) hung exactly there — the user authenticated, the popup sat forever, and
  the page that started the flow never learned it had won. Popups are now built
  RELATED to their opener and adopted as tabs, sharing the opener's jar and
  tunnel. Two things WebKitGTK does not do, both proven rather than read: it
  never emits `close` for a `window.close()` (so the page reports it and the host
  decides — only a script-opened tab may be closed), and it hands a related view
  its OPENER's user-content manager (so the page has to name itself).

  An open app pane now follows the page, too: the vault pane was fetched only
  when opened, so after a Google popup took the front it went on offering
  claude.ai's logins on accounts.google.com.

- **`ALT, E` opens a row's right-click menu, and every item in it has a letter.**
  The sidebar's context menu had no keyboard path at all. Now `ALT, E` opens it on
  the row you are on — measured onto that row, exactly where a right-click would
  have put it — and descends into it: `ALT, E, T` is "Open Terminal Here",
  `ALT, E, K` is "Keep Alive", `ALT, E, X` closes the terminal. Apps get their
  letters here too, so an installed ychrome contributes "New Ychrome Here" with its
  own badge. The menu and the KeyTip layer are now built from ONE list, so a chord
  can never name an item the menu does not show.

- **The titlebar `+` now spawns where the row menu does: *here*, not at the top.**
  "New Terminal" from the `+` menu used to drop the session at the top of Live
  Sessions, while the identical action in the row menu landed it directly below the
  row you invoked it from. Every launch door — the `+` menu, `ALT, I`, the
  `Ctrl+Shift` accelerators, the start page, the row menu — now resolves "here" the
  same way and lands the new session in the same place: the focused row's cwd, in
  the slot directly below it.

- **`ALT, J` jumps between live sessions.** The overlay stays up over the Live list,
  ↑/↓ and PgUp/PgDn walk it (wrapping), Enter opens the highlighted session, Esc
  cancels. The breadcrumb reads `Live 3/12 <title>`, so it works with the sidebar
  closed. Bare `Alt+PgUp`/`Alt+PgDn` is deliberately NOT bound: that chord belongs
  to the PTY's Meta prefix (mc, weechat and irssi all read it), and the build fails
  if the shell tries to steal it. `Ctrl+Alt+PgDn` / `Ctrl+Alt+PgUp` remain the
  instant one-key switch.

## 2.11.0

- **The ALT+ layer is real: tap ALT, and every affordance shows you its key.**
  Tapping ALT paints a KeyTip on the chrome — its own little block floating beside
  each control, the way Excel's ribbon does it — and the letter runs the thing.
  `ALT, B` toggles the sidebar, `ALT, I` opens the New… menu and *descends into it*
  so `ALT, I, T` is a new terminal, `ALT, G, D` switches to the dark theme. The
  badges float in an overlay layer, so tapping ALT no longer shoves the titlebar
  around: nothing under them moves.

- **Fixed: a focused terminal used to eat the ALT tap.** With a terminal focused —
  which is most of the time — tapping ALT did nothing at all, because the trigger
  was a window-level key handler that never fires while the webview holds focus.
  The whole ALT interaction now lives below the webview, so it opens from any
  surface. A *held* `ALT+key` still passes through to the PTY untouched: readline,
  emacs, and helix keep their Meta prefix, which is not negotiable.

- **An installed app can now extend the keymap without yggterm knowing it exists.**
  An app's manifest (`~/.yggterm/apps/<name>.json`) can name the KeyTip letter it
  wants, and the shell resolves it into the New… menu alongside the built-ins —
  badge, chord, and launch. Two apps that want the same letter do not fight over
  it: the letter becomes a numbered picker, so a chord you have learned can never
  silently launch the wrong app; it only ever grows one disambiguation step. Those
  numbers are pinned, so installing or removing an app never moves them.

- **Direct accelerators, for the things you do constantly.** `Ctrl+Shift+T` for a
  new terminal, `Ctrl+Shift+N` for a session, `Ctrl+Shift+B` for the sidebar,
  `Ctrl+Alt+PageUp/PageDown` to walk live sessions, `F11` for fullscreen. They fire
  from a focused terminal too, and they are PTY-safe by construction: a shell
  accelerator may never be a bare `Ctrl+<letter>`, because those belong to the
  terminal forever (`Ctrl+T` is readline's transpose). The build fails if one ever
  sneaks in — even a hand-edited config cannot bind one.

- **The sidebar has real keyboard focus.** Arrow keys walk the rows, Home/End jump
  to the ends, and the focused row shows a focus ring. `ALT, B` opens the sidebar
  *and* focuses it, so the whole flow is keyboard-first. Everything that acts
  "here" — a new terminal, a launched app — now lands in the focused row's
  directory, so navigating the tree steers where the next thing opens.

- **Settings ▸ Keymaps shows both doors to every command.** One row per command
  with its ALT chord and its direct accelerator side by side, each rebindable and
  validated in place: a KeyTip letter is rejected if it collides or lands in the
  namespace reserved for apps, and an accelerator is rejected if it is not PTY-safe
  or duplicates another command's chord. `~/.yggterm/keymap.json` gains the letters,
  the pinned numbers, and the accelerators in one file; the old format still loads.

- **Under the hood: `server app keytips audit` counts the affordances the keyboard
  cannot reach, and it reads zero.** "Every affordance carries a char" is now a
  number that must stay at zero rather than a promise, across the chrome, the
  sidebar, and the Settings, Connect, and Notifications panels. Full spec:
  `docs/alt-keytips.md`.

## 2.10.16

- **Fixed: a remote Claude Code session could render a frame built for a screen
  that no longer existed.** The symptom was a terminal that would not settle —
  the composer and status line stranded in the MIDDLE of the viewport, a band of
  dead rows below them, content stopping short of the right margin, and the whole
  thing repainting in the wrong place on every spinner tick. It looked like a
  rendering bug, and nothing aimed at the renderer ever helped, because nothing
  was wrong with the renderer: Claude Code's PTY on the remote host was still the
  size it was born at (measured live: 147x50) while the viewport had moved on
  (167x63). CC was painting a *correct* frame for the screen it had been told it
  had, and yggterm was faithfully drawing it.

  A remote agent PTY's size has exactly one writer, and it turned out to be
  codex-only in two separate ways — it looked up its target with a parser that
  only understands codex session paths, and it addressed the remote runtime with
  a hardcoded codex key that does not exist for a Claude Code session (the remote
  daemon answered "terminal session not found", and the error was discarded). So
  a Claude Code session's PTY was sized once, at spawn, and never again. Only a
  session *born* at the wrong grid was affected, which is why it seemed to strike
  at random. The writer is now driven by the session kind, and a failure to resize
  a remote PTY is traced instead of swallowed.

- **The tab tree becomes a real sidebar, and web-surface settings actually
  persist.** Tabs now live in a proper side rail with virtual folders, and the
  app pane is a view over yggterm's own preferences. The settings serializer was
  hand-written and had silently never saved any `web_surface_*` field — including
  the zoom level, which had shipped as "persisted" for weeks — so those choices
  now survive a restart.

## 2.10.15

- **Middle-click a link in a web surface to open it in a new background tab.**
  A native web surface is a bare WebKit view with no browser chrome, so a
  middle-click, a ctrl/cmd-click, a `target="_blank"` link, or `window.open`
  used to silently do nothing — WebKit asked for a new window and yggterm never
  answered. Now those requests open a tab in the SAME surface's session instead:
  a middle-click or ctrl/cmd-click opens it in the background (the current tab
  keeps focus, matching Chrome), while `target="_blank"` and `window.open` bring
  the new tab to the front. The tab inherits the surface's profile and egress.
  (GUI-only change — it ships without a protocol bump so it can be deployed
  against a running same-version daemon without a changeover.)

- **The metadata rail now shows the GUI client version next to the daemon's.** They
  are separate programs that upgrade separately, and the whole stale-daemon trap is
  that they can silently disagree — so a new **Client** line sits directly above the
  **Daemon** group, and each side says plainly when it is older than the other.

- **A deferred hot-restart now names every session holding it open, not just one.**
  Previously the panel reported only the *first* blocker: you would clear that
  session, the restart would still defer, and the panel would name a session it had
  never mentioned — so a swap pinned by three agents read as an endless, unexplained
  wait. Expand the Daemon group to see the full list, what each session is doing
  (working now vs. active *n* ago), and the idle window they are measured against.

- **Deferrals are now recorded.** A daemon that refuses to restart writes a
  `daemon_cold_shutdown_deferred_idle_gate` trace event carrying every blocker and
  its own uptime, so "why is this daemon still on an old build?" is answerable after
  the fact instead of being invisible.

- **Metadata groups collapse.** Click any group heading (Session, Runtime, History,
  Client, Daemon) to fold it away; a folded group shows how many rows it is hiding.

- **The hot-restart button no longer clicks into silence.** It announces
  "Preparing hot-restart" *before* the handoff begins (it is a blocking round-trip
  that migrates every live PTY), and the rail's daemon version, PID and uptime now
  refresh the moment the swap lands instead of waiting for the next poll.

## 2.10.14

- **Fixed: "No conversation found with session ID …" when relaunching a Claude
  Code session from the start page.** The session was never lost — yggterm was
  looking in the wrong place. Claude Code derives its project directory from the
  process working directory, and while a session was BORN in its real cwd, every
  relaunch resumed it from `$HOME`. CC therefore searched the wrong project
  directory, found no transcript with that id, and correctly refused. The resume
  cwd is now read from the session's own transcript, which is the one thing that
  cannot be wrong about where the session ran.
- **New: a Daemon section in the metadata sidebar, with a manual hot-restart.**
  It shows the daemon's version, uptime, pid, and session counts — and, when a
  restart is being held off, **the daemon's own reason for deferring it** (for
  example, "session … is actively working"). yggterm's persistence runs through a
  daemon you never see; when an agent session pinned it, a daemon running an old
  build looked exactly like a healthy one. On guihost this let a 2.10.3 daemon run
  for 19h44m with 2.10.13 on disk — two shipped fixes compiled, deployed, and
  simply not running, with nothing on screen saying so. The section also flags
  when a newer build is waiting on disk, and the button requests a
  session-preserving handoff restart.

## 2.10.13

- **Fixed: garbled, interleaved terminal frames on busy sessions.** Live output
  reaching the terminal could have its **carriage returns stripped**, which left
  the cursor mid-row so the next line painted at the wrong column — you saw two
  frames woven together cell-by-cell, with colour blocks that never reset. The
  batch sanitizers were re-encoding real CLI output (`str::lines()` and a
  `\r\n`→`\n` rewrite) instead of passing it through. They now excise only the
  lines they are meant to excise and forward every other byte verbatim. The
  rewrite was triggered by *content* (internal transport phrases), which is why
  **local sessions — especially yggterm-dev ones — were hit hardest.**

- **Fixed: relaunching a never-used Claude Code session said "no conversation
  found".** A session quit before its first turn has no transcript on disk, so
  `claude --resume <id>` correctly refuses. yggterm now **re-births** such a row
  with its own id (`--session-id`) instead of trying to resume nothing.

- **Fixed: the agent-incident log counted conversations about errors as errors.**
  The scanner reads the PTY stream, which contains the agent's rendered chat, so
  prose merely *mentioning* "session already in use" was recorded as an incident.
  It now matches only terse CLI refusals.

- **New: the faithful-pipe invariant.** yggterm is a pipe, not a renderer. A test
  suite now asserts that real TUI output (CRLF frames, alt-screen, synchronized
  frames, spinners, wide unicode) reaches the terminal **byte-for-byte**, including
  across chunk splits — so no future fix can silently mutate live output again.

## 2.10.12

- **ALT+ KeyTips — an Excel-style keyboard accelerator layer.** Tap **ALT** (a
  clean press+release, no other key) and hint letters pop onto the chrome:
  **B** sidebar, **C** connect, **G** settings, **L** notifications, **D** session
  metadata, **V**/**T** the web/terminal view toggle, **I** the New… menu (then
  **S** new session, **T** new terminal). Press a letter to fire it or descend a
  level, Excel-style; a breadcrumb shows the chord so far; **Esc**, a click, or
  switching windows exits. Holding **ALT+<key>** inside a terminal still passes
  straight through to the shell as a Meta prefix (readline/emacs/helix are
  untouched) — only the clean tap opens the overlay.
  - **One command registry is the source of truth.** The KeyTips, the keymap
    file, the settings editor, and a new `server app command invoke <id>` probe
    are all views of the same table — so an agent (or you) can drive a shell
    command by id instead of hunting for its button, the keyboard analogue of the
    click grid. `server app command list` enumerates every id, title, and chord.
  - **Reserved-letters namespace.** Shell KeyTips draw only from letters Excel's
    ribbon does not use; Excel's own top-level letters (F, H, N, P, M, A, R, W, X,
    Y, Q) are held in reserve for future in-app keymaps (a focused spreadsheet can
    be 100% Excel-faithful while the shell chrome stays reachable).
  - **Live-session switching** moves to **Ctrl+Alt+PageUp/PageDown**, leaving the
    plain Ctrl+PageUp/PageDown pair for a focused app's own tab layer.
  - **Editable & resettable.** Settings ▸ **ALT+ Keys** opens a modal to explore
    every shortcut, rebind any letter (rejecting reserved letters and clashes), or
    reset to the Excel preset. Bindings persist to `~/.yggterm/keymap.json`, a
    small hand-editable diff over the default.

## 2.10.11

- **A page that redirects itself no longer loops on a remote (SOCKS) surface.**
  A site like chat.example.com redirects `/` to `/auth` when you are logged out. On a
  remote session the surface egresses through an `ssh -D` SOCKS tunnel, and the
  reconciler wrongly treated any tunnelled tab as "don't follow the page's real
  URL" — so it kept navigating the webview back to `/`, which redirected again,
  forever (the "unstable, refreshes every few seconds" report; a normal browser
  just follows the redirect once). A SOCKS tab reports the real URL, so it now
  follows it; only an `ssh -L` loopback rewrite stays pinned.
- **Omnibox history no longer mislabels a page** (e.g. a "Brave Search" title
  stuck on an chat.example.com row). A page's title lags a URL change, so recording
  them together paired the new URL with the previous page's title; history now
  records the title only once it belongs to that URL.

## 2.10.10

- **Modals now appear over a web surface.** A native web surface draws above all
  DOM, so a confirmation modal (closing a ychrome session, a passkey prompt, edit
  summary) was invisible behind the page — you saw only the dimmed backdrop.
  Hiding the surface with `visible=false` never cleared it (a WebKitGTK quirk), so
  the surface is now STASHED (detached) while any over-viewport modal is up and
  restored, page intact, when it closes.
- **The Web View ↔ Terminal toggle keeps its slot** when it does not apply
  (non-agent sessions): it is hidden but still occupies its space, so the rest of
  the titlebar no longer shifts position when you move between an agent and a
  shell/ychrome session.

## 2.10.9

- **A web surface no longer reverts to the app's start page (and drops your
  login) when you switch back to it.** Backgrounding pauses a session's reads, so
  its surface's liveness clock goes stale; on switch-back the app's buffered
  heartbeat arrived and the surface was swept as "stale" a moment before it could
  be revealed, then rebuilt at the app's LAUNCH url (ychrome's Brave start page)
  with a fresh network context — losing your navigation to the page you were on
  AND its cookies. The heartbeat now refreshes the surface's liveness BEFORE the
  stale-sweep runs, so switching back reveals the same page, cookies intact.
- **The Web View ↔ Terminal titlebar toggle only appears where it means
  something.** It is a libyggterm-spec affordance for sessions that truly have
  both surfaces — the agent CLIs (Codex, Claude Code) that render a transcript
  Web View over their PTY. A plain shell (terminal only) and a libyggterm app
  like ychrome (which owns its own surface) no longer show the toggle; an app can
  opt back in through the spec in a future release.

## 2.10.8

- **Split view.** Two sessions can now share the viewport as a single surface —
  side by side or stacked — and the sidebar row becomes a miniature map of that
  geometry. Select two live sessions and right-click → **Split side by side** or
  **Split stacked** (or drive it headlessly with `server app split create`). In
  Live Sessions the two rows collapse into one compound row: `PaneOne | PaneTwo`
  for a side-by-side split, two stacked lines for a stacked one. Click a cell to
  focus that pane; hover for the full title. There is deliberately **no ×** on the
  compound row — a built workspace is an intentional artifact, so every structural
  op (ungroup, close a pane, close all) lives behind the right-click menu. A
  dragged divider re-balances the panes and the ratio is remembered.
  - **Cross-host by design.** Each pane keeps its own daemon-owned PTY, so a split
    can span machines (a codex on one host beside a shell on another) — something
    tmux cannot structurally do. The split is a GUI-level composition; the daemons
    are untouched.
  - **Grouping keeps sessions alive.** Putting a session in a split marks it
    keep-alive (the compound row's dot is always green); ungrouping restores each
    member's prior setting, so a throwaway shell does not stay immortal after a
    brief split.
  - **Survives restart.** Split groups persist in GUI state and are restored on
    relaunch, with the focused pane remembered; the member sessions resume through
    the normal per-pane handoff.
  - **Both panes stay live.** A co-visible pane reads and recovers as a foreground
    surface (never a throttled background host), and the faithful screenshot now
    composites every visible pane — so `server app screenshot` shows the whole
    split, not just the focused pane. A one-shot heal after the split's reflow
    clears the stale-atlas garble the simultaneous half-width resize used to leave
    on the pane that is not the input target.

## 2.10.7

- **A web surface comes back after a GUI restart** instead of leaving the
  session showing a bare terminal. On re-attach the daemon replays the terminal
  screen but not the already-consumed OSC that opened the surface, and a plain
  heartbeat was barred from recreating one (so it couldn't resurrect a ghost
  overlay right after a close). That bar now applies ONLY inside a short grace
  window after a deliberate close; a restart forgets the record, so a live app's
  heartbeat rebuilds its surface.
- **Web surfaces stop churning on every navigation (the chat.example.com "login
  loop").** A remote session's surface egresses through an `ssh -D` SOCKS tunnel,
  and every address-bar navigation was opening a NEW tunnel — a changed proxy
  port forces the webview to be destroyed and recreated (the proxy is fixed per
  WebContext). That recreate dropped the WebContext mid-session, so a just-set
  login cookie never flushed to the persistent profile jar and the site bounced
  straight back to its login page. The tunnel is the session's egress, not a
  per-URL thing, so navigation now REUSES the live SOCKS tunnel: the page
  navigates in place, the cookie jar survives, and logins stick.
- **App launches from a live-session right-click land next to the row**, like
  "New Terminal/Codex/Claude Here" — not at the top of Live Sessions. Every
  launcher surface now places the new row consistently.
- **Omnibox feels like Chrome.** Focusing the address bar selects the whole URL
  so you type over it immediately, and typing now inline-completes from history
  (the matched tail is highlighted — press → or Enter to accept, keep typing to
  replace, Backspace to dismiss).

## 2.10.6

- **A backgrounded web surface survives.** Switching away from a ychrome session
  and back showed the bare terminal instead of the page, and the titlebar profile
  pill stopped tracking. Cause: the 15s "the app stopped heart-beating, drop its
  overlay" sweep is a *dead-app* detector, but a backgrounded session's terminal
  reads pause, so a perfectly live browser's heartbeats piled up unread and it
  looked dead — the surface was swept, and a heartbeat can never re-create a swept
  surface. The sweep now only judges the session you are actually looking at
  (whose reads are live); a backgrounded surface is stashed alive and governed by
  the background-hold timer, so switch-back is instant. The sidebar contribution
  gets the same fix, so the rail no longer flickers away on every background cycle.
- **"New Ychrome" from a live-session right-click.** The cwd-tree folder menu, the
  titlebar `+` and the start page all offered the installed apps, but the
  right-click menu on a *live session* row did not — so you could not open a
  browser rooted in a running session's own directory. It now lists the same app
  verbs ("New Ychrome Here", and any other installed app), launching in that
  session's cwd and host.

## 2.10.5

- **Passkeys work in web surfaces.** WebKitGTK has no WebAuthn, so a libyggterm
  browser (ychrome) answers `navigator.credentials` from its own vault. When a
  site asks for a passkey, yggterm shows a native presence dialog naming the site
  and account; approving it lets the app sign, declining refuses. When you have
  **several passkeys for a site** (two GitHub accounts, say), the dialog is a
  picker — it lists every account and you choose which to sign in as. The dialog
  is the ONLY way a ceremony is answered — a page can make the prompt appear but
  can never approve it (it never learns the request id, and the grant travels
  GUI→app over the app's `ssh -L` control channel, not the page's network). While
  it is up, the web surface is hidden so the prompt is actually visible (a native
  surface otherwise draws over the dialog). This is a new generic surface:
  yggterm carries the OSC `fido2 ; request` and renders the dialog; the app owns
  the crypto, the keys, and the consent type. No challenge and no key ever cross
  into yggterm. Proven end-to-end against webauthn.io: register, then sign in.
- **New `yggterm-appctl://` bridge.** WebKitGTK blocks an https page from
  fetching `http://127.0.0.1`, so an app's in-page shim could not reach its own
  control endpoint. yggterm now registers a secure custom scheme per surface and
  proxies it (asynchronously) to the app's control endpoint — the mechanism the
  passkey shim rides.

## 2.10.4

- **Attach no longer leaves a garbled viewport on busy Claude Code sessions.**
  Every GUI restart/remount seeded the client terminal with a budget-truncated
  raw chunk tail — a replay that starts mid-stream, so a TUI painting with
  relative cursor motion landed rows at wrong positions and left cells
  blank/stale, and its subsequent diff-only repaints preserved the garble
  (holes like `t ik` for `think`, merged rows, interleaved old/new frames).
  The initial seed now ends with a viewport-reconcile chunk: the daemon's
  authoritative vt100 screen + cursor, so live diffs anchor correctly while
  the tail still populates scrollback. Codex resume attaches are excluded
  (their runtime repaints in full and their restored screen can be staler
  than the tail).
- **Attach seed consistency race fixed.** The PTY reader now commits the vt100
  screen update, the sequence bump, and the ring append under one lock, so an
  attach snapshot can never include a chunk the cursor says is still pending
  (which double-applied a relative-cursor frame).
- **GUI no longer dies with `AlreadyBorrowed` on a view-mode click.** The
  focus-after-activation chain read shell state with a raw borrow inside an
  event handler; it now goes through the panic-suppressing funnel
  (panic.log 2026-06-22 / 2026-07-07).
- **Hot-update-pending trace flood throttled.** While a hot update is pending,
  every ~150 ms daemon poll logged `hot_update_pending_preserve_live_daemon`
  (433 events in 28 min on guihost); now at most one per 10 s.
- **New rendering-corruption probes.** `terminal_forward_divergence` traces
  whenever the GUI forwards fewer/different bytes to xterm than the daemon
  sent (batch sanitizers rewriting live frames); `terminal_write_send_failed`
  traces a failed webview write (previously silently discarded bytes). A
  client-buffer vs daemon-screen diff recipe is documented in the yggui
  skill.

## 2.10.3

- **yggterm now contains zero app-specific chrome.** `RightPanelMode::AppSidebar`
  is deleted, following `::Vault`. Ad blocking and userscripts belonged to
  ychrome all along: the GUI used to read `~/.yggterm/web-adblock/*` and
  `web-userscripts/*` off **its own** disk, which meant an ychrome running over
  ssh was editing files nothing ever read. The app now serves its effective
  policy from its control endpoint (`GET /policy`, refetched only when a
  stat-only `policy_version` stamp moves), and the GUI applies it. A surface's
  creation waits for that policy, because a userscript only injects at
  document-start. yggterm persists nothing but a content-addressed
  compiled-filter cache, which WebKit requires.
- **New: an action reply may ask for `reload_surface`.** A content filter and its
  userscripts bind to the webview at creation, so `location.reload()` cannot
  detach them — turning ad blocking off appeared to do nothing. The GUI now
  refetches the policy and recreates the surface.
- **The launcher menus are registry-driven.** The titlebar `+` menu, the cwd-tree
  context menu and the start page's "New …" buttons now read one registry:
  `~/.yggterm/apps/*.json`, written by each libyggterm app on its own host. The
  daemon scans it, checks each binary still resolves, and **prunes the manifests
  of apps that are gone** — so uninstalling an app removes it from every menu.
  Menus are therefore per-host: an app installed on `dev` but not `guihost` appears
  on `dev` viewports only. ychrome ships the first manifest ("New Ychrome", "New
  Ychrome (Incognito)").
- **Removed: the hardcoded "New Paper" entries** (titlebar, both context menus,
  the ALT+I,P KeyTip). Paper was never a libyggterm app; it was a stub the shell
  knew about. It returns as a registry entry when a Paper app ships one.

## 2.10.2

- **Fixed: the working dot no longer lags 10–45 s behind a finished agent.**
  While a focused terminal defers background refreshes (the normal state), the
  GUI's only source of `working` flags was the full snapshot apply — so a
  background agent finishing kept its sidebar dot blinking until the next
  deferred refresh. The GUI now polls a new lightweight `WorkingFlags` daemon
  request every 2.5 s (a handful of vt100 footer scrapes, tiny reply — exempt
  from the defer because it cannot cause jank) and patches only the `working`
  field in place; the finished-working notification rides the same edge. Every
  observed edge is traced (`working_edge` in ui-telemetry/event-trace with a
  `source` tag), so the daemon→GUI dot latency is finally measurable without
  the probe-refresh observer effect.
- **Fixed: a collapsed local machine row now blinks while a session inside is
  working.** Local AGENT sessions persist with the canonical loopback
  `ssh_target: "localhost"` (so restore works), but the local root's working
  aggregation only accepted `ssh_target: None` — so the collapsed local row
  never blinked for a working Codex/CC session (ssh machine rows were fine).
  Loopback targets now count as local via the server's `is_loopback_ssh_target`
  SSOT.
- **New telemetry: agent session resume errors are counted.** Claude Code and
  codex sporadically refuse to resume — "Session `<uuid>` is already in use",
  "No conversation found with session ID `<uuid>`", "session not found / does
  not exist" — and there was no record of how many or when. Every daemon PTY
  reader now scans its (control-stripped) output for these shapes and records
  a throttled `agent_session_error` trace event (pattern, uuid, sample line,
  session path) plus a durable row in `~/.yggterm/agent-incidents.jsonl`, a
  tiny stream that survives trace rotation for months. Observation only — no
  behavior change. Count them with:
  `jq -r 'select(.kind=="agent_session_error") | [.ts_ms, .pattern, .uuid] | @tsv' ~/.yggterm/agent-incidents.jsonl`
- **Diagnostics now cover up to 3 days instead of ~13 hours.** The noisy
  streams (`event-trace`, `ui-telemetry`, `perf-telemetry`) used to keep one
  8–16 MiB live file plus one `.previous` — busy days rotated history away in
  hours. A full live file is now renamed to a timestamped generation
  (`<stem>.g<epoch-ms>.jsonl`) and generations are pruned by age (anything
  older than 3 days is deleted — the window is a cap, not a floor) and by a
  per-stream byte budget (event-trace 256 MiB, perf 128 MiB, ui 96 MiB) so a
  flood cannot eat the disk. Per-event I/O is unchanged: one append; pruning
  runs only at rotation and once per process start. Legacy `.previous.jsonl`
  files drain out under the same rules. `scripts/render_fail_patterns.py` and
  the smoke suite read the generations automatically.

## 2.10.1

- **Fixed: a cwd-tree folder named with a nested path launches where it points.**
  A folder created in the tree and titled `gh/yggterm` under `/home/user` used to
  silently fall back to `/home/user` for its start page scope AND for every session
  launched from it — the title-to-directory recovery only accepted single-segment
  names. A relative multi-segment title now resolves under the nearest real
  ancestor (validated segments, no `..`, no absolute paths, directory must exist).
- **Fixed: bulk "Keep Alive (N sessions)" applies to every selected session.**
  The daemon refused keep-alive for any live session without a local terminal
  runtime (i.e. every selected row not opened this GUI run) — and refused it as a
  NON-error ack, so the batch silently skipped those rows and only the opened ones
  turned green. Keep-alive is now set as the session's persistence preference
  regardless of runtime attachment, and the client batch no longer aborts the
  remaining rows when one request fails.
- **New render fail pattern: `glyph_gap_rows`** — detects the partial variant of
  the blank-canvas jam: viewport rows whose buffer holds text but whose text-layer
  pixels hold no ink (blank band / heavy glyph dropping), then heals with a
  targeted atlas clear + row-range refresh, latched so it can never loop. One bulk
  canvas readback per scan, at most every 5s, active host only.
- **New render fail pattern: `app_render_storm`** — the unpinned high app-render
  rate (≥20 renders/s sustained over the probe window) implicated in CPU-spin
  incidents now surfaces through the same `render_fail_pattern` channel that
  `scripts/render_fail_patterns.py` summarizes.
- **Render-health recovery backs off when healing does not stick.** A canvas that
  keeps re-blanking used to be repainted (atlas clear + full refresh) on a fixed
  2s cadence indefinitely — the "CPU swings get angry" driver. The recovery
  cooldown now escalates 2s → 4s → … → 60s while episodes recur within 30s, and
  re-arms to 2s for a genuinely fresh episode.

## 2.10.0

**Daemons update themselves, and no session is lost doing it.** That is a spec
now, not an aspiration — `docs/daemon-handoff.md`.

- **Fixed: the hot update never converged.** guihost ran daemon 2.9.63 for a day
  with 2.9.66 on disk. The idle gate sat in front of BOTH the session-preserving
  handoff and the destructive cold shutdown, so ONE active agent session deferred
  the handoff of all seventeen. Worse, progressive migration — the mechanism that
  drains a handed-off daemon's sessions one at a time, "all but the busy few" —
  only starts *after* a handoff, so the machinery built to tolerate a few busy
  sessions could never start *because* a few sessions were busy. The gate now
  guards only the cold shutdown, which is the path that actually kills PTYs.
- **Progressive migration is on by default** (`YGGTERM_ENABLE_PROGRESSIVE_MIGRATION=0`
  to disable). A handed-off daemon no longer lingers forever as the preserved owner.
- **Handoff is protocol-aware.** Compatibility keys on the MAJOR version, not
  major+minor. A minor bump used to be treated as "incompatible", which stranded
  every session across it and then let the GUI spawn a rival daemon beside the one
  holding them. A client now NEVER spawns beside a daemon that owns terminal
  runtimes, whatever its version. A major bump owes a transition protocol; until
  one ships, we attach and preserve rather than strand.
- **Never close a session by typing into it.** `shutdown()` is now the single
  chokepoint and refuses to make a pre-2.9.66 daemon type `/exit\r` / `/quit\r` /
  `exit\r` into a live PTY — that text was appended to whatever the user had
  typed and submitted. Legacy daemons get `RetireDaemon` (which never touches
  terminals) and, if they linger, SIGTERM; closing the PTY master delivers SIGHUP
  to the children, the way a terminal emulator closes a window.
- **New: `yggterm-headless server update-daemons [--force]`.** Brings every
  reachable local daemon onto this binary's version via the preserving handoff.
  It never sends `Shutdown`.
- **Fixed: a booting daemon could resurrect closed sessions.** It cold-restored
  `server-state.json` unconditionally; beside a live predecessor that still owned
  the runtimes, that brought back sessions the user had deliberately closed (19 of
  them, 2026-07-09). It now refuses, unless it is the successor the predecessor
  explicitly handed off to.
- **The vault is native.** `shell.rs` no longer shells out to `rbw`: the sidebar,
  autofill, TOTP, add and generator all go through `ychrome-vault`, which speaks
  Bitwarden directly, caches its unlock in its own agent, reads each item's URIs,
  and can decrypt organization ciphers (59 of them were silently invisible before).
- **Fixed: the profile picker GET'd the wrong machine.** A control endpoint is
  fetched by the GUI itself over a plain socket, so it needs an `ssh -L` forward,
  not the webview's SOCKS proxy.

## 2.9.66

- **Fixed: navigating a ychrome tab from the address bar "did nothing".** The app's OSC heartbeat
  re-delivers its URL every ~4s, and the surface compared it against the app tab's *current* URL —
  which the user's navigation had just changed — so every heartbeat clobbered the navigation back
  to the start page within seconds. The comparison SSOT is now the last OSC-delivered URL
  (`osc_url`): heartbeats refresh liveness only; a genuinely new app URL still retargets the app
  tab. Heartbeats also can no longer *create* a surface (previously an in-flight heartbeat could
  resurrect a ghost overlay right after closing the app).
- **Address bar follows the page.** The native-surface reconciler now polls the engine's real page
  URI + title: in-page navigations (link clicks, redirects, search submits) update the address bar
  and the tab label (real page titles, not just host names), like a normal browser. `ssh -L`
  rewritten tabs are exempt (their engine URI is the local forward end).
- **Omnibox autocomplete.** Typing in the address bar shows a dropdown: a go/search action row plus
  matching browsing history (most recent first, per profile, matched over URL + title). ArrowUp/
  ArrowDown select (wrapping), Enter opens the selection, Escape dismisses. History is recorded
  per profile at `~/.yggterm/web-profiles/<profile>/history.jsonl` from engine-observed
  navigations; the ephemeral `temp` profile records nothing.
- **Tab strip icons aligned.** Tabs, per-tab ✕, "+" and the surface ✕ now share one vertical
  center line (the strip previously baseline-scattered them). The app-quit buttons (app tab +
  strip right) now wear ⏻ instead of ✕ — a ✕ there read as "close tab" and quit ychrome on a
  misclick.
- **Bitwarden/Vaultwarden autofill (slice 1).** `yggterm server app web fill` and an app-sidebar
  "Fill login from vault" button fill the visible login form from `rbw`, matched to the page's
  exact host as reported by the engine (https or loopback pages only). See
  the ychrome repo's docs/password-manager.md for setup and the security model.
- **Standard libyggterm app chrome: Zzz + ⏻.** The web-surface strip's right cluster now carries
  the standardized app-lifecycle buttons: **Zzz** suspends the app to its terminal (sends Ctrl+Z
  and closes the overlay immediately; `fg` brings the page back — ychrome ≥f3ad350 re-announces
  its surface on resume), **⏻** quits it (Ctrl+C). Tabs are back to plain ✕ (Chrome grammar);
  the app tab's ✕ still quits since the app tab IS the app. Future libyggterm apps inherit the
  convention; an app may opt out.
- **Vault pane: Fill / Add / Tools tabs (Bitwarden UX parity).** The pane now opens with a pilled
  tab selector. *Add*: new-login form (name pre-hinted with the current host, username, password,
  folder) with an rbw-backed password generator (length stepper, no-symbols toggle); saving uses
  `rbw add` with the password staged via a 0600 file + one-shot $VISUAL helper — never argv or
  env. *Tools*: a Watchtower scan for reused-password groups and weak passwords (passwords are
  read in memory for the scan and dropped; only entry names are reported). *Fill* is the existing
  browse/search/fill surface.
- **Vault sidebar pane — ychrome's shipped Bitwarden UX.** New 🔑 titlebar icon (visible while a
  web surface is live) opens a vault browser: search bar on top, entries applicable to the current
  site float into a "For <host>" section (exact host or base-domain match on entry names), and
  clicking ANY entry fills that specific login into the page — the multi-account override the
  auto-fill's first-match rule can't express. `server app web fill --entry <name> [--user <u>]`
  is the CLI/agent equivalent; `server app panel vault` opens the pane. Only entry metadata is
  listed; passwords are fetched per fill and never held in UI state.

## 2.9.65

- **Row-order ledger: rows remember their slot across liveness, per GUI.** The daemon now keeps a
  durable `row-order-ledger.json` recording the Live Sessions arrangement per client scope. When a
  session leaves the live set (runtime exit, restart demotion) and later comes back via open or
  `server connect`, it is placed back below its nearest remembered neighbor instead of landing at
  the top/end. Multiple GUIs attached to the same host daemon record under their own scopes
  (`gui:<host>`) — each client can keep its own arrangement, and a session can hold a slot in
  several client ledgers at once; lookups fall back to the daemon-native `shared` scope. New CLI:
  `yggterm server ledger [--scope <scope>]` to inspect, and `server reorder ... --scope <scope>` to
  record an order under a specific client scope.

## 2.9.64

- **Fixed: the active session's viewport suddenly going near-blank (sparse spinner + bottom line
  only) while an agent is working.** Root cause chain: a remote agent session's `launch_phase`
  could stick at `RemoteBootstrap` in daemon snapshots even though the daemon owned its live PTY,
  and the GUI's ownership manifest (`latest_runtime_status`) was fetched only once at GUI startup —
  so any session whose PTY the daemon acquired later read as "not owned". Together these made the
  post-snapshot recovery rearm treat a healthy, actively-viewed session as a pending launch and
  cold-remount its xterm (bootstrap reset + sparse re-seed) again and again. Two fixes: the daemon
  snapshot now promotes a stale pending phase to `Running` whenever runtime truth says the PTY is
  owned (the same manifest that already demotes phases when the PTY is gone), and the GUI refreshes
  its runtime-status manifest with every background snapshot instead of freezing it at startup.

## 2.9.63

- **Manually reconnect a stranded session from the CLI: `yggterm server connect`.** If a session
  exists but isn't showing in the GUI's Live Sessions (e.g. it was demoted by a restart and now
  lives only in the CWD tree), you can pull it back without touching the GUI:
  `yggterm server connect <session-path>` makes it live and attaches/resumes its terminal — the
  headless equivalent of clicking the row. It reuses the exact daemon requests the GUI issues
  (FocusLive for a session the daemon already tracks, OpenRemoteSession for a scan-only remote), so
  it works for Codex, Claude Code, and shells alike. `yggterm server connect --list` enumerates the
  connectable sessions (in the scan but not live), newest first, so you can find the one you want.
- **Set the Live Sessions row order from the CLI: `yggterm server reorder`.** `yggterm server
  reorder <path>...` (or `--stdin`, one path per line) promotes the rows you name to the top; every
  live row you don't name keeps its relative position after them, so a partial list is safe and
  never drops a row.
- **Back up and restore your row order: `yggterm server order`.** Prints the Live Sessions order,
  one path per line, and round-trips with `server reorder --stdin` — so an ordering you arranged can
  always be captured before a disruptive operation and put back afterwards:
  `yggterm server order > order.bak` … `yggterm server reorder --stdin < order.bak`.
- **`yggterm server connect` no longer scrambles your row order.** It used to prepend every
  newly-connected session, so reconnecting a batch buried the list you had arranged. Connect now
  preserves the existing order and places the new row **last** by default; `--after <path>` drops it
  under a specific row, and `--top` restores the old prepend. Combined with the persistence fix,
  your Live Sessions ordering now survives both restarts and reconnects.

## 2.9.62

- **Your sessions survive a restart, not just keep-alive ones.** After an agentic/update restart of
  yggterm (a daemon swap done from another session), non-keep-alive Codex and Claude Code sessions —
  including remote ones — were demoted out of **Live Sessions**. They were never killed (still alive
  on their hosts, revealable from the CWD tree), but they stopped being first-class. Root cause:
  keep-alive was being used as a persistence filter, so only *local* agent rows were carried across a
  restart. Now keep-alive is purely a user-close policy: every recoverable live session (remote agents
  AND plain shells) rides every persist and comes back after any restart. The only thing that drops a
  non-keep-alive session is you closing the yggterm GUI. Remote agent rows that are mid-reconnect show
  as reconnecting recovery targets instead of vanishing; a plain shell whose PTY did not survive the
  swap stays hidden rather than showing as a dead husk.

## 2.9.61

- **Web surfaces now remember you: persistent per-profile storage.** A surface's cookies, logins,
  and localStorage were previously ephemeral (thrown away when the surface closed). Each surface
  now loads under a named host-owned profile jar at `~/.yggterm/web-profiles/<profile>/`, so logins
  and sessions persist across opens, and two profiles on the same site stay isolated. ychrome
  passes the profile with `--profile <name>` (default `default`); every tab of one invocation
  shares it.
- **Web surface reload no longer paints white when other tabs are open.** Reloading a tab while
  another (hidden) tab existed left the page blank — WebKitGTK never blits a reloaded frame while a
  sibling webview shares the overlay, and no GTK-level nudge forces it (only destroying a webview
  does). Reload now rebuilds the tab's webview against the same on-disk profile jar: it repaints
  reliably AND keeps your cookies/session (the jar is on disk, not in the webview).
- **Local web surfaces no longer open pointless SSH tunnels.** A local session is modeled
  internally as a loopback ssh target, which made its web surfaces spawn an `ssh -D localhost`
  SOCKS tunnel — a leaked ssh process and a needless network hop. Loopback targets now egress
  directly, as they should; only real remote sessions tunnel.

## 2.9.60

- **Remote web surfaces now egress on the session's machine for ALL URLs.** Each tab of a
  remote session's web surface gets its own `ssh -D` SOCKS tunnel to the session host; the
  native webview's private web context proxies every request through it, so DNS resolution and
  every connection originate on the remote machine — loopback URLs reach the REMOTE loopback,
  internal hostnames resolve like they do on that host. This closes the egress gap where only
  the first loopback URL was forwarded (`ssh -L`) and everything else silently loaded from the
  GUI host's network. The `-L` rewrite remains only as a loopback fallback when the SOCKS
  tunnel cannot be established (traced as `egress_gap`).

## 2.9.59

- **Web surface pages are now real native webviews, not iframes.** Each browser tab in a web
  surface (ychrome et al.) renders in its own native child webview layered over the page area,
  with its own private web context — the substrate for per-surface cookies/storage and, next,
  per-surface SOCKS egress so a remote surface browses on the remote machine's network for ALL
  URLs. Immediate user-visible win: sites that refuse iframing (google.com, most login pages)
  now render normally in surface tabs, because each tab is a top-level browsing context. A
  single reconciler tracks the page rect live, so surfaces follow sidebar/window resizes and
  hide instantly on tab or session switches; page state survives tab switches. The blanket
  http(s) navigation gate the iframe renderer needed in the main webview is retired — the
  app's own frame no longer hosts or navigates to any surface content.

## 2.9.58

- **Sessions reconnect within seconds of laptop wake, not ~a minute.** 2.9.52 made dead ssh
  bridges self-detect via ServerAlive keepalive, but that detection alone takes ~45 seconds —
  plus reconnect time on top — so waking the laptop still meant staring at frozen sessions
  ("reconnecting after wake is not instant"). The daemon now watches for the suspend itself
  (CLOCK_BOOTTIME advances across a suspend while CLOCK_MONOTONIC does not — a jump in their
  difference is a precise, dependency-free wake signal) and the moment the machine wakes it
  kills and respawns every running ssh-carried bridge immediately: recovery now costs one ssh
  handshake instead of a keepalive timeout. Local sessions are untouched. The keepalive stays as
  the fallback detector for mid-session network drops.
- **Live Sessions keep their row order across daemon swaps.** Sessions without keep-alive are
  absent from the daemon's normal persisted state, so after a daemon handoff they were importable
  only from the superseded daemon's protected persist — and the import appended them at the END
  of the list, scattering rows to the bottom on every swap while keep-alive rows held position
  ("session rows in weird places"). The takeover import now walks the source daemon's order and
  inserts each imported session immediately after its source predecessor, so the whole column
  comes back in the order you left it.

## 2.9.57

- **`app screenshot --backend os`: compositor-grab backend that captures native web surfaces.**
  The default screenshot backends (xterm-canvas composite, WebKit DOM snapshot) are blind to
  native child webviews — the web-surface layer introduced in 2.9.56 — because a native GTK
  widget is in neither the DOM nor the canvas. The new flag forces an OS-compositor grab of the
  yggterm window (Spectacle on KDE Wayland, X11 window grab on X11), which sees everything:
  native surfaces, the accelerated xterm canvas, and the chrome. On Wayland the window is
  raised/focused first (KWin force-activate); if focus cannot be obtained the command returns an
  error instead of silently degrading to a DOM frame that would misrepresent what's on screen.
  Composes with `--region` / `--crop` / `--scale`. The yggui app-control skill doc gained a
  section on when to reach for it.
- **Fixed: KWin force-activate never actually ran.** The KWin activation script (used to raise
  the window before a Wayland compositor capture) deleted its script file right after
  `loadScript` — but current KWin opens the file at `Script.run` time, so every run failed with
  `org.kde.kwin.Scripting.FileError` and the error was swallowed. The window was therefore never
  raised, and the existing Spectacle capture path only ever worked when yggterm already happened
  to be focused. Script files are now removed after run/stop. The focus gate also consults KWin
  directly (nonce-tagged scripting probe read back from the user journal) instead of trusting
  only tao's `is_focused()`, which lags compositor reality on Wayland.

## 2.9.56

- **Internal: native web-surface substrate (foundation for per-surface egress).** Groundwork for
  honoring the web-surface egress rule inside the GUI — a surface should reach the network as the
  machine that launched it, for every URL, not just the first loopback one. The main webview is now
  wrapped in a `gtk::Overlay`, and a web surface can be rendered as a native child webview with its
  own web context (hence its own network egress / proxy) layered over the page area, instead of an
  iframe sharing the app's single shared web context. Not yet wired into the surface UI — today's
  surfaces still use the iframe renderer — this is the substrate the upcoming per-surface SOCKS
  egress and host-owned profiles build on.

## 2.9.55

- **ychrome tab bar polish.** The tab strip is now a translucent tint so the active tab (painted
  in the page background color) visibly stands out and merges into the nav bar, Chrome-style;
  tabs share width equally and shrink together when crowded instead of sizing to their labels;
  every tab carries a ✕ (on the app tab it ends the app with a real Ctrl+C, same as the overlay
  ✕); and `+` opens the new tab with the address bar focused and ready to type.
- **ychrome CLI hardening** (ychrome repo): running standalone on a machine with no display now
  prints a real error with the thin-client hint instead of aborting with GTK assertions, and
  yggterm detection falls back to `YGGTERM_TERM_PROGRAM=yggterm` when the host daemon predates
  the `YGGTERM_SESSION_ID` handshake (the GUI keys surfaces by the byte stream, so the missing
  id is harmless).

## 2.9.54

- **ychrome grows real browser chrome: a tab bar and an address bar.** The web-surface overlay now
  has a Chrome-style tab strip (the app's own page is the first tab; `+` opens user tabs, which
  survive the app navigating its tab) and a pill address bar with back/forward/reload. Typed
  addresses get a scheme automatically (http for loopback dev servers, https otherwise) and
  non-URL input goes to a web search; loopback addresses on a remote session resolve through the
  session machine's sshd, same egress rule as `ychrome <url>` itself. While a surface is live,
  link clicks and redirects inside it now stay in the surface instead of bouncing to the OS
  browser (the webview navigation policy opens a blanket http(s) gate for the sandboxed iframes;
  it closes with the last surface), and the terminal input policy hands the keyboard to the
  overlay so typing in the address bar never leaks into the PTY underneath. Tabs stay mounted
  when you switch, so pages keep their state.
- **"Terminal Zoom" is now "Viewport Zoom"** in the settings sidebar and zoom telemetry — the
  viewport can host non-terminal surfaces (web surfaces today, more libyggterm apps later), and
  the zoom control governs the viewport, whatever it shows.

## 2.9.53

- **libyggterm web surfaces (pilot): running `ychrome <url>` in any yggterm terminal turns that
  session's viewport into a web view of the URL — resolved from the machine the command runs on.**
  The daemon now exports `YGGTERM_SESSION_ID` / `YGGTERM_BIN` into every PTY it owns (the `$TMUX`
  pattern), and the GUI understands a new web-surface control sequence (OSC 7717) that travels the
  existing terminal byte relay — so the feature works identically for local and remote sessions,
  needs no new RPC channel, and is invisible in plain terminals. For remote sessions with loopback
  URLs the GUI opens an `ssh -L` forward whose remote end originates the connection **on the
  session's machine** (the egress rule: `http://localhost:8000` typed on dev means dev's localhost,
  always). The overlay carries a title bar with the requested URL and a close button that sends a
  real Ctrl+C to the app; surfaces expire automatically if the app stops heartbeating, so a killed
  ychrome never leaves a stuck overlay.

## 2.9.52

- **Sessions recover on their own after a laptop sleep/wake instead of hanging indeterminately.**
  Suspending the machine kills every SSH connection silently: the interactive session bridges
  (`ssh -tt … resume`) had no keepalive, so after wake they hung on the dead connection for up to
  15+ minutes (or forever while idle), the frozen sessions never exited, and the daemon's exit-driven
  re-resume never fired. The bridges now carry `ServerAliveInterval=15` / `ServerAliveCountMax=3`,
  so a dead bridge self-detects within ~45 seconds of wake and the session re-resumes automatically.
- **A broken machine turns green again without you opening a new session to "feed" it.** Background
  machine scans defer while you have a terminal focused (so they don't disturb interactive work) —
  but after a wake you are focused on a *broken* terminal whose attach never completes, which held
  the deferral gate for 18 minutes: no machine re-scanned, the machine indicator stayed grey, and
  only manually opening a fresh session unblocked everything. Machines that are not currently
  Healthy now bypass the deferral (the failure backoff still paces attempts), and a successful
  recovery scan applies immediately instead of being discarded while interactive work is pending.

## 2.9.51

- **A live agent session you launched but never prompted no longer reports itself "no longer available."**
  When you open an agent session (Codex or Claude Code) whose runtime is still alive on the machine but
  which has not written a saved transcript yet — e.g. a session launched with a pinned id that you never
  sent a first message to — resuming it wrongly failed with "saved session is no longer available on this
  machine, so this row cannot be restored." The resume path checked for the on-disk transcript *before*
  checking whether the machine's daemon already owns a live terminal for that session, so a live-but-not-
  yet-persisted session was declared dead even though its terminal was right there. Resume now binds to the
  live runtime first and only falls back to the transcript check for a genuine cold resume, so these
  sessions attach instead of false-dying.

## 2.9.50

- **A Claude Code row whose saved transcript is gone no longer calls itself a "Codex" session.** When
  a remote agent session's transcript has been removed from the machine, yggterm keeps the live row
  and explains why it cannot be resumed — but the wrapper hardcoded the word "Codex" in that message
  and in the follow-up toast, so a Claude Code session reported that its "saved Codex session is no
  longer available." The message now names the correct agent ("saved Claude Code session …"), and the
  dead-session detector keys on the agent-agnostic part of the wrapper output, so both Codex and
  Claude Code rows are classified the same and surface the same actionable Delete-to-clear toast
  (previously a mislabeled Claude Code message could have been misread as a generic transport error).

## 2.9.49

- **The cwd tree and start page can no longer freeze on days-stale session lists.** The background
  refresh that scans each remote machine's sessions had no durable driver: it re-armed itself only
  from the tail of a completed refresh, so a single deferred tick (which happens whenever a terminal
  is focused) silently killed the chain for the rest of the app's lifetime. Sessions started after
  that moment never appeared in the cwd tree or on the start page, and closed ones never disappeared,
  until an app restart or a lucky reconnect. The periodic scheduler now re-arms remote-machine
  refreshes on every tick, so the truth surfaces recover as soon as refreshes are allowed again.
- **A remote machine that fails five refreshes in a row is no longer frozen out forever.** The retry
  ladder used to end in a permanent stop; it now tops out at a repeating 15-minute retry, so a
  machine that was briefly unreachable (sleep/resume, network blip) re-enters the session scan on its
  own.

## 2.9.48

- **The local machine now shows a working indicator, just like remote machines.** Its row in the cwd
  tree blinks whenever any local session is working — including plain local shells, which previously
  never lit it up. This matches how a remote machine row surfaces "work happening inside" for any
  session on that host. (The local machine has no reachability dot — it is always reachable — so the
  blink is the only indicator.)
- **Fresh local Claude Code sessions get their title on the first turn.** A newly started local
  Claude Code session used to stay pinned to its generic "local claude-code" launch label because its
  on-disk transcript was named with an id that did not match the row, so yggterm could never pick up
  Claude Code's own title. New local Claude Code sessions are now started with their identity fixed up
  front, so the title Claude Code generates on the first turn is fetched and shown right away — the
  same way remote and Codex sessions already rename themselves.

## 2.9.47

- **The Session Metadata panel now shows useful, view-aware information** instead of a raw dump of
  internal fields. It surfaces what helps you re-enter work: the session type and machine, the working
  directory, a selectable **Connect** command to reattach the session's PTY from any shell, and a
  Runtime block (status, PTY size, process id, resume id) plus transcript and persistence details.
- **The interface/terminal zoom field hugs its value.** The number pill grows and shrinks to fit the
  digits you type or step to, instead of sitting in a fixed-width box.
- **The terminal-theme dropdown search no longer collapses.** The "Filter themes" box keeps its full
  height while the theme list is showing, rather than being squeezed to a sliver.
- **The auto-hide titlebar no longer paints a faint hairline along its bottom edge.** The revealed
  chrome is defined by a soft shadow alone, with no stray line where it overhangs the sidebar.
- **Agent screenshots capture the chrome and a faithful terminal in one frame.** In Terminal view with
  the WebGL renderer on, the in-app screenshot tool composites the GPU terminal canvas onto a
  full-window snapshot, so observability tooling no longer has to disable the renderer to see the side
  panels.

## 2.9.46

- **Working dots converge to the daemon that owns each session.** After an in-place update hands a
  daemon's terminals to its successor, the lingering owner now hands each session, one at a time, to
  the newest daemon as soon as that session is safe to move — so the "working" dots, titles, and
  finish notifications come back to life natively instead of staying dormant on a bridged session.
  A session is only moved when it is genuinely idle: no recent output, no foreground command running
  in its terminal (including silent ones like `sleep`), and crucially **no typed-but-unsent draft** on
  its input line (your drafted prompts live only in the running terminal, so they are protected from a
  move). Opt-in for now via `YGGTERM_ENABLE_PROGRESSIVE_MIGRATION=1` while it bakes.
- **A plain shell only shows the "working" dot when a command is actually running** in it, decided
  from the OS (the terminal's foreground process), not from scraped screen text.
- **Machine and folder rows in the sidebar now show an aggregate "working" status** when a session
  inside them is working — visible even while the row is collapsed. SSH machine rows adopt the same
  flat status-dot vocabulary as live sessions (the old haloed indicator is gone) and blink while a
  session hosted on that machine is working.

## 2.9.45

- **Sidebar "working" dots no longer get stuck blinking long after a session finished.** Whether an
  agent session is working is now decided by the daemon from each session's LIVE terminal screen at
  snapshot time, rather than by the GUI re-reading its last-captured frame. A session the daemon no
  longer holds a live screen for (e.g. one owned by another window) simply reads "not working" instead
  of blinking forever on a frozen "esc to interrupt" frame. The dot blinks only while the agent is
  genuinely working right now.
- **You now get a toast + chime when a background session finishes working.** When an agent session
  that is NOT the one you're currently watching transitions from working to done, yggterm raises a
  "Session finished" notification with a completion chime, so you can switch away and be told when it's
  ready for you — the core handoff workflow. (The session you're actively looking at doesn't ping you.)
- **The status dots are a cleaner design.** Plain flat color circles (green = keep-alive, blue = lives
  with the app) with no halo ring, and the working blink is now a hard on/off square wave instead of a
  soft fade.
- **The close (×) control on live-session rows is redesigned.** It is now a themed X icon that stays
  hidden until you hover the row or select it (instead of always showing), and it "burns" in with a
  soft red tint on hover to read as the destructive close it is.

## 2.9.44

- **The on-disk diagnostic trace no longer reopens its file on every event.** Each trace write used to
  create the directory, stat the file for rotation, open it, append, and close it again — a burst of
  syscalls paid per event, on the thread that emitted it. Under a high-volume path (the per-chunk
  terminal-forward loop, or a reveal storm) that per-call cost added up. The trace writer now keeps the
  file handle open and tracks size in memory, so each event is a single append; rotation at the size cap
  and immediate visibility to trace followers are unchanged. This is the global complement to the 2.9.43
  reveal-storm rate-limit, lowering tracing overhead everywhere rather than only on the reveal lane.

## 2.9.43

- **Active terminal sessions no longer periodically "blink"/re-seed while idle, and cold remote reveals
  stop glitching after a switch or two.** A first-class session whose runtime was not yet recognized as
  live used to cold-remount its terminal host on every periodic open re-assert (~once a minute, tied to
  the browser-tree refresh) — tearing the host down and re-seeding the viewport, which is the visible
  "blink". Two fixes land together: (1) a reveal of a session whose daemon already owns a live runtime
  now latches "ready" on its first real output even when the CLI's UI is not prompt-shaped (e.g. Claude
  Code), so switch-backs reveal the live host instead of cold-remounting it; and (2) a session that has
  cold-remounted repeatedly without ever settling now reuses its existing host instead of re-seeding
  forever, breaking the futile loop. Genuine first reveals and real fault recovery are unaffected.
- **The terminal no longer freezes for several seconds during a session reveal.** Revealing a session
  replays its screen, which can arrive as a storm of hundreds of small terminal data bursts; each one
  emitted an internal diagnostic that was written to the on-disk trace synchronously on the UI thread
  (open + append + close per event), and the volume blocked the UI for seconds. Those diagnostic writes
  are now rate-limited, so a reveal storm no longer stalls the interface.

## 2.9.42

- **Typing into the terminal no longer accumulates on desktops with an input method (ibus/fcitx).**
  On machines where an input method was active and `GTK_IM_MODULE` was unset (the default on
  many Debian/GNOME desktops), WebKitGTK routed keystrokes through the IME's commit path, which
  bypassed xterm.js's keydown handling — so xterm re-sent its *entire* accumulated input buffer
  on every keystroke (type `s` → `s`, type `t` → `sst`, and so on). Yggterm now forces GTK's
  simple input module by default (compose and dead keys still work); set `YGGTERM_ENABLE_NATIVE_IME=1`
  to keep a full IME engine (e.g. CJK). Applied both in the launcher and in-process, so update
  restarts and daemon-launched windows are covered too.
- **"Restart to Update" no longer fails at the session-protection step.** Writing the daemon's
  session snapshot before an update restart is best-effort; if it failed (e.g. a transient disk
  or permission issue) the whole restart was aborted with an "Update Restart Blocked" error,
  leaving you stranded on the old version. The snapshot write is now non-fatal — the restart
  proceeds, live sessions are still preserved, and the failure is recorded in the trace.

## 2.9.41

- **Paste into the terminal with `Ctrl+Shift+V` works again.** After the xterm.js 6
  upgrade, `Ctrl+Shift+V` into a terminal was a silent no-op: the keydown handler only
  routed plain `Ctrl+V`, and `Ctrl+Shift+V` relied on a native browser `paste` event
  that xterm 6 no longer fires. Both shortcuts now route straight to native clipboard
  paste.
- **WebGL "glitched glyphs" on window foreground / switch-in are fixed.** Bringing the
  window forward (or switching into a retained terminal) could briefly render the wrong
  characters — `b`→`⅔`, `w`→`<`, garbled box-drawing — self-healing after ~1s. Root
  cause: while the window is backgrounded WebKitGTK throttles WebGL's animation frames
  and the GPU glyph-atlas texture goes stale, so the first paint on foreground draws
  cells against the stale atlas. The atlas-clearing repaint now fires on a
  background→foreground transition too (previously only on a session switch), so the
  first foreground frame is clean.
- **Slow terminal reveals are now self-diagnosing (reveal telemetry).** A cold terminal
  reveal that drags on is almost always memory pressure (swap thrashing during the
  mount), not a yggterm render bug. yggterm now records each finished reveal — timing,
  hot/cold tier, and the swap snapshot taken at reveal start — into a reveal log
  (surfaced in app state and the event trace), and when a reveal takes ≥6s while swap is
  in use it tells you so directly ("…took Ns while swap was at M MB in use. Free RAM to
  speed up reveals."). No more chasing a phantom render bug when the real fix is closing
  a few memory-hungry apps.

## 2.9.40

- **CC viewport blink/freeze on long turns is fixed at the source: native xterm.js 6
  + WebGL.** On a long-running Claude Code turn the viewport blinked every ~10s and
  froze (couldn't type/scroll) for ~1s. Root cause: the vendored xterm.js did not
  implement synchronized output (DEC mode 2026), so a yggterm "write bridge" stood in
  for it — holding/guessing frame boundaries and coalescing ~500ms of frames into one
  giant write that blocked the main thread and could paint a torn frame. We upgraded
  the vendored bundle to **xterm.js 6.0.0**, which implements mode 2026 natively (it
  buffers each frame and paints atomically itself), and **retired the bridge's
  hold-and-guess** — it is now a pure IPC batcher. ghostty has none of this machinery,
  which is why it was smooth.
- **Renderer: DOM on WebKitGTK (WebGL was black).** xterm.js 6 removed the 2D canvas
  renderer that previously served Wayland, leaving only DOM or WebGL. WebGL does **not**
  composite to screen under WebKitGTK/Wayland — the terminal flashed its last frame then
  went to a black void — so on Linux we default to the DOM renderer (reliable, and it
  keeps webkit-snapshot screenshots faithful). WebGL stays available behind an explicit
  `YGGTERM_ENABLE_XTERM_CANVAS=1` override for hosts where it composites. (The mode-2026
  blink fix above is renderer-independent; it comes from xterm.js 6, not WebGL.) The
  dim-prompt-text readability fix is preserved.
  NOTE: an earlier cut of this release shipped WebGL on Wayland and *looked* fine to the
  in-process screenshot — that capture reads the GPU backing buffer via `toDataURL`
  (`preserveDrawingBuffer`), which holds a good image even when the on-screen compositor
  shows black. The DOM default removes the failure and restores honest screenshots.
- **Faithful in-process screenshot fixed for xterm 6 (when WebGL is opt-in enabled).**
  The canvas-composite capture sized its output from `.xterm-screen`, which under
  xterm 6 carries no explicit height (its canvas layers are `position:absolute`) and so
  reports a ~0 bounding rect — every composite read back a 1px-tall blank. It now falls
  back to the full-height `.xterm-viewport` rect when `.xterm-screen` is degenerate.
  (On the default DOM renderer the composite is skipped and capture uses the faithful
  webkit DOM snapshot.)

- **Scroll position tracking fixed for xterm 6 (scroll-up no longer no-ops / mis-detects).**
  yggterm read the viewport scroll position from `.xterm-viewport.scrollTop`, but
  xterm 6 moved scrolling to a VS Code-derived ScrollableElement and leaves
  `.xterm-viewport.scrollTop` pinned at 0. So `effectiveXtermViewportY` reported 0
  always — which (a) made `app terminal scroll` / scroll-to-line a no-op (the mover
  saw "already at target" and never called a scroll API) and (b) broke user-scroll-up
  detection, so a wheel scroll-up followed by streaming output would yank back to the
  bottom (the 2.9.32 anti-yank, re-broken by the renderer migration). Fix: when the
  ScrollableElement owns scrolling, trust the authoritative public `viewportY` (ydisp)
  instead of the decoupled DOM `scrollTop`. Also routed the out-of-closure app-control
  scroll through the intent SSOT (`setScrollbackIntent`) so the settle-follow watchdog
  no longer re-yanks an agent scroll-up. Live-verified on WebGL: wheel scroll-up holds
  through streamed output; `scroll --to top` reaches and holds the buffer top.

## 2.9.39

- **Typing into an active Claude Code session no longer batches into ~1s blocks.**
  Holding a key printed `gggg…` once a second and typing felt frozen. Cause: CC
  echoes each keystroke as a composer repaint (one synchronized mode-2026 frame),
  and the write bridge's frame budget relaxes to 250–1000ms once animation has
  been sustained/long — that animation throttle was wrongly applied to live
  keystroke echo, so the bridge held and flushed it once per budget interval. The
  budget is now capped to the responsive active cadence whenever input is hot (the
  user typed within the last couple of seconds), so echo flushes promptly while
  the spinner-coalescing throttle still applies when not typing.

## 2.9.38

- **Claude Code viewport blink / broken-bottom fixed (the rampant one on long
  turns).** Claude Code wraps every repaint in a synchronized-output frame
  (`\e[?2026h…\e[?2026l`); the vendored xterm.js doesn't implement mode 2026, so
  the write bridge enforces atomicity by never handing xterm a buffer that ends
  mid-frame. But on a long-running turn the animation frame budget relaxes to
  250–500ms, and with `frame_ms` past the 250ms sync-frame hold cap the pending
  buffer aged out and the bridge flushed a **torn partial frame** — the early rows
  cleared, the composer/bottom rows still pending — which xterm painted as a
  broken bottom until the next frame "blinked" it back. The bridge now flushes
  only the **complete-frame prefix** and retains the open tail, so complete frames
  keep flowing on the budget cadence while a still-open frame waits for its
  terminator. Verified by a falsified bridge unit test (torn frame without the
  fix, clean with it).

## 2.9.37

- **Typing latency: the whole shell no longer re-renders on every keystroke.**
  Holding a key was pinned (render-cause trace) to ~23 full re-renders/sec of the
  giant root component, pegging the GUI main thread at ~100% — the felt typing
  lag. Two per-keystroke triggers, both fixed: (1) the window key-event handler
  bumped a render epoch (`window_epoch`) on *every* key, even plain characters
  that xterm handles directly — now gated to keys that drive an actual app action
  (Alt overlay / Escape-cancel / Delete-from-tree); (2) marking input "hot" (to
  suppress background snapshots mid-type) mutated `ShellState` via `safe_shell_mut`
  every keystroke — the hot-until timestamp now lives in a non-reactive atomic, and
  the snapshot scheduler only takes the re-render path when reactive state actually
  changes (busy hint on submit, or arming a not-yet-scheduled snapshot). Plain
  character input mid-burst now touches zero reactive state.

## 2.9.36

- **Image paste (and other remote commands) no longer blocked by a version-string
  mismatch.** Remote clipboard-image staging, resume, and scans gated on the
  remote binary's release *version string* matching the local one
  (`SERVER_PROTOCOL_VERSION` = `CARGO_PKG_VERSION`). Because GUI-only deploys are
  normal, the checking process almost always ran a newer version string than the
  remote — so pasting a screenshot into a remote session failed with a
  self-defeating `remote yggterm protocol mismatch` notification even though the
  wire protocol was identical. The compatibility check now keys off `build_id`
  (a hash of the shipped binary, stable across release bumps that don't change
  the protocol) via a shared `remote_descriptor_is_protocol_compatible` helper.
  Only an actual protocol change (differing `build_id`) is treated as a mismatch.

## 2.9.35

- **Latency probe: terminal-forward rate instrumentation.** Diagnostic only. The
  GUI main thread runs ~30% CPU while `app()` renders only ~0.4/s, so the typing
  latency is not the Dioxus render path. Added a `terminal_forward_rate` trace
  event (mirrors the existing `app_render_rate` probe) that records forwards/sec
  and bytes/sec at the per-chunk `term.write` eval dispatch, so the forward
  path's share of the main-thread cost is measurable from `event-trace.jsonl`
  without a debugger. No behavior change.

## 2.9.34

- **Collapsed local machine tree stays collapsed (real fix).** Even with 2.9.31
  and 2.9.33 the local tree kept re-expanding on every restart — the collapse
  *was* persisted, but the ~8–15s daemon background refresh
  (`restore_browser_tree_preserving_sidebar_view`) rebuilds the sidebar from
  scratch via `SessionBrowserState::new`, which starts with an empty collapse
  mirror. The default level-one seeding then re-opened the user-collapsed root,
  and the collapse-subtraction was a no-op because the mirror was empty. All 11
  browser-rebuild sites now route through one `replace_browser_tree` helper that
  re-seeds the collapse mirror from the shell's source of truth, so a collapsed
  group survives every rebuild — not just the initial construction.

## 2.9.33

- **Sidebar collapse fix (2.9.31), corrected after live verification.** The
  2.9.31 fix recorded a collapse only for level-one *child* groups, but on a
  local-only machine the "local" tree row **is the tree root** itself
  (`root.path`), not a child — so collapsing it still wasn't persisted (verified
  live: the row collapsed but `collapsed_synthetic_paths` never recorded it). The
  record condition now matches the exact set the default seeding force-opens (the
  root *and* level-one groups), so collapsing the local machine tree finally
  sticks across restarts.

## 2.9.32

- **Selecting text on a working codex no longer yanks you to the bottom.**
  Scrolling up a little to select a word on an actively-working codex (or any
  mouse-reporting TUI) and then clicking/dragging snapped the viewport to the
  live bottom — repeatedly. Cause: a click/drag in a mouse-reporting TUI arrives
  as terminal *input* (mouse-report bytes), and the input handler's "reveal the
  prompt" snap only spared the user when they were scrolled **more than 5 rows**
  off the bottom; a small scroll-up failed that test, so the click force-followed
  to the bottom — and because a forced follow clears the scrollback lock, every
  subsequent action re-yanked. Mouse-report input (and any active selection) now
  skips the snap entirely; a genuine keystroke at the prompt still reveals it. A
  deterministic xterm-harness test confirms codex's working frames never move the
  viewport on their own — the yank was purely yggterm's follow wiring.

## 2.9.31

- **The local machine tree now remembers being collapsed across restarts.**
  Every other sidebar group (remote machines, Live Sessions) kept its
  collapsed state, but the local machine root sprang back open on every
  restart. Cause: the local root is a *level-one* group, and the sidebar's
  restore always re-seeds level-one groups as expanded by default — with no
  subtraction for an explicit collapse — so it overrode the saved state
  (synthetic groups escaped this only because they aren't level-one). The
  restore now subtracts the persisted user-collapse set from that default
  seeding, and collapsing the local root (or a top-level local folder) is
  recorded the same way a machine/Live-Sessions collapse already was. Collapse
  it once and it stays collapsed.

## 2.9.30

- **Keyboard-initiated copies (e.g. Claude Code's `c`-to-copy on the login
  screen) now work on the FIRST press.** The OSC 52 user-gesture gate — added to
  stop a session-switch from re-firing a buffered clipboard copy and clobbering
  what you just copied elsewhere — only recognized a recent **mouse-release** as a
  genuine copy gesture. A copy triggered by the **keyboard** (no pointer event)
  therefore looked like a re-emit and was silently suppressed: the first `c` set
  nothing on the clipboard (and showed no copy notification), so a paste elsewhere
  pasted stale content; only a second `c` — after you'd clicked back into the
  terminal, which stamped a pointer gesture — went through. The gate now also
  stamps the gesture on `keydown` (capture phase), so a keyboard copy fires on the
  first press. Switch-in re-emits are still suppressed — they carry neither a
  pointer nor a keystroke on the target terminal (you switched via the sidebar).

## 2.9.29

- **Sidebar render allocates far less per frame (guihost latency campaign).** The
  sidebar render loop deep-cloned the full `BrowserRow` (≈7 string allocations
  each) ~13 times per row — once per event-handler closure plus the row prop —
  on *every* render, across ~223 rows (~2,900 full-row clones / ~17k string
  allocations per render). Rows are now shared via `Rc`, so those per-render
  clones are refcount bumps; a real `BrowserRow` clone happens only when an event
  actually fires (and once for the row prop). No behavior change — same rows,
  icons, selection, drag/drop, and rename.

## 2.9.28

- **Closing a live session is now instant, silent, and doesn't bounce the view.**
  Closing the *active* session used to apply the daemon's post-close snapshot with
  `preserve_focus=false`, so a teardown race in that snapshot could re-assert the
  just-closed session as active — the view visibly switched **back** to the session
  being closed. The optimistic local close + redirect is now authoritative
  (`preserve_focus` follows the close), so the view moves once and stays. Also
  removed the success-path toasts for a live close — the "Closing Terminals"
  progress toast and the "Terminal Closed" success toast — since the row already
  vanishes optimistically; only a *failure* now raises a notification. Stored-item
  deletes keep their confirmation toast.

## 2.9.27

- **Sidebar render cost — the tree icon no longer re-diffs the whole row (guihost
  latency/"fan angry" campaign).** Each sidebar row's icon is a memoized component
  that previously took the entire `BrowserRow` as its prop, so its memo comparison
  was a full struct `memcmp` (over every label/title/path string) for all ~223 rows
  every render, and the icon was invalidated whenever any unrelated field changed —
  e.g. the per-turn title-regen churn re-rendered every icon. The icon decision is
  now collapsed once per row into a small `TreeIconSpec` enum (it only ever depended
  on six fields: kind, session kind, path, document kind, depth, expanded), so the
  memo compare is a trivial enum match and the icon only re-renders when the glyph
  itself actually changes. Also removes a full per-row clone of the row for the icon.
- **One sidebar snapshot per render, not two.** The main render body built the full
  ~223-row sidebar projection twice each render — once to compute a scroll-bounds
  cache key and again for the actual render. It is now built once and reused
  (behavior-equivalent: the render body never mutates state between the two points).

## 2.9.26

- **Stop the daemon-respawn CPU loop after a version deploy (guihost "fan angry").** When
  a daemon from a previous version is still alive owning live sessions (so it can't
  retire) and the GUI is a newer same-minor version, `ensure_daemon_running` kept
  trying to "recover" that daemon's version socket — but spawning the current binary
  binds a *different* version socket, so the endpoint never became "current" and every
  attempt re-spawned a duplicate daemon that immediately exited: a perpetual ~17s
  respawn loop burning CPU, on top of N daemons each running full poll/chore loops. The
  GUI now recognizes a reachable same-minor daemon that owns live sessions as a
  *preserved owner* and uses it as-is (it serves its sessions over the
  version-compatible protocol and self-retires once they drain) instead of futilely
  respawning. New trace: `preserved_stale_daemon_in_use_skip_spawn`.

## 2.9.25

- **Broken-bottom root cause (daemon side) — a deploy no longer re-resumes every
  agent.** When an update replaced a running daemon's on-disk binary, the daemon
  detected the replacement (`/proc/self/exe` → `" (deleted)"`) and, once its sessions
  went idle, **cold-exited** (`run_end hot_restart:false`). The next client connection
  then recovery-spawned a fresh daemon that re-resumed every agent on a new PTY — i.e.
  every session repainted its bottom from scratch (the "all my sessions broke at the
  bottom overnight" symptom: the idle gate deferred the retire all day, then fired once
  everything went idle). The cold path now hands off through the **same
  session-preserving hot-restart the explicit deploy path already uses**: on
  `disk_binary_replaced` with live owned PTYs, the daemon keeps itself alive as the
  preserved PTY owner and spawns the new-version successor to **adopt** the streams — no
  re-resume, no broken bottom. Falls back to the old cold shutdown on any handoff
  failure; `YGGTERM_DISABLE_SELF_RETIRE_HANDOFF=1` reverts to it with no redeploy. New
  traces: `daemon_self_retire_handoff_ok` / `_failed` / `_skipped`.

## 2.9.24

- **Latency/fan — stop rebuilding the sidebar search index on every render.** Live
  profiling of a pegged GUI main thread (eu-stack) caught it in `format!`/string
  building under `set_sidebar_search_context`, which rebuilt a per-session search blob
  for **every** session on every remote machine (hundreds) plus every live session —
  joins, a HashMap, a sort, and a clone — on **every** `ShellState::snapshot()`, i.e.
  every App re-render. Its inputs change far less often than the render rate, so it now
  memoizes on a cheap allocation-free fingerprint of those inputs and skips the entire
  rebuild when nothing changed (the common case). The search-context content hash that
  invalidates the search-results cache stays correct because the rebuild is skipped only
  when inputs are byte-identical. First step of the latency campaign; profiling
  continues on the remaining per-render costs (full-tree VDOM diff, snapshot row clone).
## 2.9.23

- **Broken-bottom "no trick fixes it" — re-sync the redraw from the daemon, and stop
  the resize from scooping content.** Two compounding causes behind a viewport whose
  bottom (and sometimes whole screen) goes stale — rendering the *content* of the live
  session but colorless/lifeless (the "shadow"), with no force-repaint helping:
  - **Redraw now re-fetches the daemon screen.** The right-click *Redraw Terminal*
    action previously only re-fit the renderer and `refresh()`ed the **existing** client
    buffer — so when that buffer was the stale shadow (a localStorage session snapshot
    painted in place of the live PTY content) or a scooped buffer, repainting it "did
    nothing." It now first reconciles from the daemon's authoritative vt100 screen
    (promoting the source back to live `daemon_pty`), then re-fits — an unconditional,
    user-initiated escape hatch that closes the shadow/broken-bottom.
  - **Resize no longer scoops the restored buffer.** On a re-mount the retained snapshot
    was written into a fresh 80×24 xterm and only *then* fit up to the real grid, so
    xterm.js's grow-reflow dropped trailing lines and collapsed scrollback (the
    `xterm_content_scoop_suspect` event). The term is now fit to its container **before**
    the restore writes, so content lands at the correct geometry and the later layout
    fit is a no-op instead of a scoop.
## 2.9.22

- **Perf incident capture — catch the random "fan gets angry" flares.** A daemon
  monitor checks the last 60s of perf telemetry every 30s and, when it looks like a
  load incident — the title/summary regeneration loop eating half the window, a single
  span monopolizing it, or a multi-second stall — appends a compact durable snapshot
  (the trigger + the top spans by total time + live-session counts) to
  `~/.yggterm/perf-incidents.jsonl`. Debounced to 5 min and kept for weeks, so when an
  intermittent fan flare is reported hours later the diagnostic snapshot is still there
  instead of having rotated out of the raw log. (Daemon-side, so it begins recording on
  the next daemon update; the detection policy is unit-tested.)
## 2.9.21

- **Intelligent telemetry retention (instead of just enlarging the log).** A few spans
  fired thousands of times an hour at ~0ms — a GUI→daemon `status` poll alone was ~70%
  of the perf log, with per-keystroke `terminal_read`/`terminal_write` and `ping` close
  behind — so at the 16 MiB cap the genuinely useful spans (`copy_scan`, the chores)
  rotated out within a few hours. `PerfSpan::finish` now keeps every *slow* outlier of
  a noisy span (a `status` poll that took 40ms is worth seeing) and 1:50-samples the
  rest (so the rate stays visible as count×50) at ~2% of the volume — shrinking the log
  ~10× so the same cap holds a day-plus of what matters, and `perf-summary` scans stay
  fast. Everything outside the noisy set is recorded exactly as before. The dominant
  (`status`) noise is daemon-emitted, so its reduction takes effect on the next daemon
  update.

- **OSC 52 clipboard: the real discriminator — a copy follows a user gesture.** The
  remaining "switching into a session clobbers the clipboard" case (e.g. copy in the
  shell `edit`, switch to a Claude Code session, and CC's re-emitted selection
  replaces it) survived the replay/bulk-catch-up suppression because the re-emit
  arrives as a *small live chunk*, indistinguishable from a genuine copy by payload
  shape. The handler now gates on a **user gesture**: a genuine select-copy emits its
  OSC 52 right after a mouse-release on that terminal, whereas a re-emit on switch-in
  (CC re-sending its active selection on focus, or the daemon replaying a buffered
  OSC 52) has none — the user switched via the sidebar, not the terminal. An OSC 52
  with no mouse-release on its host within 3s is treated as a re-emit and suppressed.
  Captured in the capture phase so it works even while the CLI holds mouse-reporting
  mode.

- **The OSC 52 "switching recopies" re-fire — actual fix.** 2.9.17 suppressed OSC 52
  copy side-effects during *client-side* buffer replays, but the real re-fire path is
  the **daemon re-streaming a session's buffered output when the viewer attaches on a
  switch** — that bulk catch-up carries any OSC 52 the CLI emitted earlier, and it
  arrives through the live daemon-PTY write path (not the client replay paths). The
  live write path now arms the OSC 52 suppression window when a **bulk
  retained/scrollback payload contains an OSC 52** — which is exactly the attach
  catch-up, and never a genuine copy (a real select-copy redraws at most a screen's
  worth of lines, below the bulk threshold, so it still chimes once and writes the
  clipboard normally).

- **A newer GUI no longer strands its sessions on an older daemon.** The daemon's
  IPC socket is version-named (`server-<version>.sock`) and it only back-aliases
  socket names for versions ≤ its own, so a GUI deployed *newer* than the running
  daemon found no socket at its own version and silently fell through to a dead
  endpoint — every reopened terminal host then froze on the stale client snapshot
  with the boring-reveal shadow stuck (and the app-control reconcile failed with
  `connecting to …/server-<newer>.sock`). The GUI now resolves its daemon endpoint
  with a fallback: if its own-version socket is unreachable, it discovers the
  highest *reachable* `server-*.sock` daemon and connects to that, and emits a loud
  `daemon_version_mismatch` startup trace ("deploy the matching daemon"). Same-
  version and no-daemon startups are unchanged — this only activates on the
  previously-broken newer-GUI/older-daemon configuration. This makes a GUI-only
  deploy safe again.

- **Fix the unusable cross-buffer copy/paste (double copy chime + clipboard clobber
  on switch-in).** Claude Code's select-copy (and tmux yank, etc.) emit an **OSC 52**
  clipboard escape that yggterm decodes and routes to the system clipboard. But every
  *parse* of that escape rang the copy chime + rewrote the clipboard, and switching
  *into* a session re-feeds its buffered scrollback (which may contain a prior OSC 52)
  through the **same** parser — so switching to a buffer you'd last copied in
  re-fired that copy, clobbering whatever you just copied in the other buffer. Net
  effect: a double chime and "impossible to copy buffer-to-buffer" (the KNotes-launder
  workaround). The OSC 52 handler now (1) **suppresses** clipboard side-effects while a
  replay/restore write is in flight (every buffer-restore/retained-replay write arms a
  short `window.__yggtermOsc52SuppressUntilMs` window first; the live-PTY write path is
  untouched, so real copies still work), and (2) **dedupes** the c+p double-emit (CC
  writes both the clipboard and primary selections) to one chime + one write. NOT yet
  live-verified (behavioral — needs a faithful repro on the KDE host: copy in CC →
  switch → paste; chime once, paste yields the CC copy). A separate KDE/Klipper suspect
  for stale-paste (`.exclude_from_history()`) is tracked for live falsification.

## 2.9.15

- **Fix the GUI render-loop CPU leak (fan/latency while typing).** The background
  live-session-snapshot gate ran every ~250ms inside `safe_shell_mut`
  (`state.with_mut`), which wakes the root Dioxus Signal and re-renders the root
  component every tick even when the gate decides to do nothing — measured live at
  ~188 root renders/min for ~3 real changes, pegging the GUI main process. The gate
  now decides via `state.peek()` (no Signal wake) and only takes a `with_mut` on the
  rare ticks that genuinely change state (a relaxed-interval retarget, or actually
  spawning the snapshot). Mirrors the sibling `maybe_spawn_background_copy_generation`
  gate. NOT yet live-verified (user was working; verify the root render-rate drop on
  next restart).

## 2.9.14

- **The actual fix for the title-regeneration LLM loop: exponential back-off on
  "no usable title."** 2.9.13 cooled down the *success* arm, but live verification
  showed the loop was the *failure* arm — `perf-summary` confirmed 4 sessions still
  re-generating every ~5 min after 2.9.13. Root cause (live-confirmed): those
  sessions have empty/scaffold context (`recent_context_len=0` — a codex with no
  real first turn yet), so generation returns *no usable title*, and the passive
  scan's `None` arm re-armed a **flat 5-minute retry with no escalation** — forever,
  against the rate-limited LLM. The `None` arm now backs off exponentially per
  session (5m → 10m → 20m → 40m → 80m cap), resetting to the fast cadence the moment
  the session produces a real title. The *active* session keeps its 15s retry, so a
  session you're looking at still gets titled promptly on its first real turn. This
  is ~16× less LLM churn for content-less sessions. (This is the no-title symptom of
  the broader new-codex identity-drift bug class; the identity-convergence and
  re-attach fixes for that class are a separate, live-pipeline change pending an
  offline-tested wave.)

## 2.9.13

- **Stop the title-regeneration LLM-waste loop** (found via `server perf-summary`).
  The passive background-copy scan was re-generating titles for the *same* sessions
  ~12×/hour — `perf-summary` showed 47 generations across only 4 distinct sessions in
  an hour, each `ok=true` (a title *was* produced). Root cause: a *successful* passive
  title generation **cleared** its retry cooldown instead of setting one, so when the
  fresh title got clobbered back to a cwd fallback by a snapshot/remote-scan refresh,
  the very next scan cycle re-generated it — against a rate-limited LLM endpoint. A
  successful generation now holds a 1-hour cooldown before the passive scan may
  re-select that session (force / user-initiated regeneration still runs immediately).
  This bounds the worst case from ~12 to ~1 LLM call/hour/session. (The deeper
  "generated title doesn't stick for some remote sessions" round-trip — the
  remote-scan/mirror-clobber class — remains a separate display follow-up.)

## 2.9.12

- **App profiling system, toggleable in Settings.** The existing `PerfSpan`
  timing infrastructure (which was always-on and only covered startup/remote/
  chore paths) is now a real, gateable profiling system. A new **Performance
  Profiling** toggle sits just below Terminal Telemetry in Settings; when on,
  timing spans on the interactive hot paths — every daemon request
  (`daemon_request`), the terminal-attach sub-phases (`attach/managed_cli_ensure`,
  `attach/request_terminal_launch`), `persist`, and `snapshot_response` — are
  written to `perf-telemetry.jsonl`. The spans are drop-based and gated by a
  process-global flag, so when profiling is off they cost only an atomic load.
- **`yggterm-headless server perf-summary`** aggregates the log into per-span
  count / p50 / p95 / p99 / max / total (ranked by total wall-clock), with
  `--category`, `--since-ms`, `--top`, and `--json`. This is how "where is time
  going?" gets answered without hand-parsing the raw log — the same workflow that
  surfaced the 2.9.11 attach stall, now a first-class tool.

## 2.9.11

- **Switching to a local Codex/Claude Code session is now blazing fast — the
  terminal-attach path never blocks on a `<cli> --version` subprocess or an npm
  install.** Live-measuring cold switches surfaced the real villain: the
  managed-CLI ensure on the attach path. The daemon process runs with a
  non-login `PATH` that often omits `~/.local/bin`, so it concluded a perfectly
  good system `codex`/`claude` was *absent* and fired `npm install -g …@latest`
  on *every* cold focus — a multi-second network stall (measured ~5.5s on the
  dev host), repeated because an unavailable result is never cached. The attach
  path now does a cheap, subprocess-free existence check that resolves binaries
  the same way the launched session will (the login-shell `PATH`, matching
  wrapper parity), returns immediately, and defers all probe/install work to a
  background thread. First-run provisioning still happens (a genuinely absent
  binary triggers a background install, off the switch path), and a
  Yggterm-managed binary still gets its periodic refresh — just never on the
  user's click. Live-measured on the dev host: the local Codex attach dropped
  from 5467ms to 4ms.

## 2.9.10

- **Focusing a remote Claude Code session no longer stalls on a pointless local
  `claude --version` probe.** The attach path exempted remote *codex*
  (`remote-session://`) from the local managed-CLI probe but not remote *Claude
  Code* (`remote-cc://`), so every focus of a remote CC session spawned a local
  `claude --version` on the GUI host — a ~85-910ms child process (live-measured)
  for a CLI that actually runs on the *remote* machine via the resume-cc lane.
  Remote CC sessions are exempt now, like remote codex. This is the dominant
  switch-latency win because remote CC is a common session kind.
- **Switching to a local Codex/Claude Code session is also faster — the daemon no
  longer re-runs the `<cli> --version` probe subprocess on every focus.** The
  managed-CLI ensure that runs on the terminal-attach path always spawned
  `claude --version` / `codex --version` before any freshness gate, so every
  local agent switch paid it on the daemon's reply path. The focus path now
  reuses a recent ensure result for a short window (60s), so a burst of switches
  pays the probe at most once. First-run install is unchanged (a cache miss still
  runs the full ensure and installs if needed), and a genuine uninstall
  self-heals within the window.
- These are the first steps of "the server attaches in a non-blocking IO
  manner"; the synchronous full-state persist on the same reply path is the
  next lever.

## 2.9.9

- **Claude Code session titles now actually update in the sidebar (Live
  Sessions and the cwd tree).** Four compounding bugs froze every CC title at
  its launch hint:
  - The daemon's background title-sync chore shipped behind an opt-in env var
    that nothing set, so the CC JSONL title sync never ran anywhere. The chore
    now always runs; only the LLM title/summary *generation* half remains
    env-gated (`YGGTERM_ENABLE_BACKGROUND_COPY_CHORE`).
  - The sync only covered `local://` rows. It now also covers `cc-runtime://`
    rows (host-daemon runtime lane), and live `remote-cc://` rows sync their
    title from the remote machine's CC JSONL over SSH — on working turns, plus
    one heal pass per daemon start for stale launch-hint titles.
  - The remote-session mirror cache could permanently clobber freshly scanned
    CC titles (and re-persist the stale value forever). For CC rows the fresh
    scan now wins; the mirror only fills in over weak generated fallbacks.
  - Late `/rename`s in large CC sessions were invisible to remote scans (the
    512 KB head cap missed records appended at the end of the JSONL); the new
    remote title reader also reads the file tail.
- `Remote Claude Code <id>` runtime placeholders and `yggterm claude-code` /
  `local claude code` launch titles are now recognized as generated fallbacks,
  so real titles can replace them.
- **Sidebar collapse state now survives restarts.** Collapsing a machine node
  (or remote folder / Live Sessions) is persisted in settings; on the next
  launch the group stays collapsed, and the active-session auto-reveal no
  longer re-expands groups the user explicitly collapsed. Previously the
  collapse memory was process-local, so every restart re-expanded all
  machines.
- Expanded-path settings no longer accumulate junk entries (`remote-cc:`,
  empty paths) from filesystem-ancestor expansion applied to URL-style
  session keys.
- **Rich vs broken terminal rendering no longer depends on how the GUI was
  launched.** GUIs spawned via the agent/companion lane (`server app launch`
  over ssh) inherited a renderer policy computed in a display-less
  environment and treated it as an explicit user override, locking the whole
  process to the slow DOM renderer — per-character broken box-drawing
  borders in vim/htop/CC, chopped progress bars, and missing highlights —
  while desktop launches got the GPU canvas renderer. An inherited policy
  pair is now recomputed against the desktop-hydrated environment; only a
  genuine user export of `YGGTERM_ENABLE_XTERM_CANVAS` is honored as-is.

## 2.9.8

- **The working timer / spinner line no longer comes back garbled (and turn
  content no longer goes missing) after backgrounding a working Codex or
  Claude Code session.** While the window was unfocused the active session's
  bridge reads paused entirely, so a working CLI overran the daemon's chunk
  ring; on refocus the stream resumed past the gap and the diff-rendering TUI
  never repainted the lost cells — a merged timer like `35s58s` and absent
  turn content until the turn ended. The active session now keeps the slow
  background trickle read (same lane as retained hosts) while unfocused, and a
  detected ring gap arms the scrollback-preserving screen reconcile instead of
  only tracing it.

## 2.9.7

- **Restored remote Claude Code sessions no longer come back as phantom local
  claudes.** A restored or takeover-imported `remote-cc://` row fell through to
  the generic local launch builder, spawning a fresh `claude` on the local
  machine while the row claimed to be remote — image pastes then staged on the
  remote machine and CC complained the files did not exist, and the conversation
  history was silently absent. Restored remote CC rows are now re-anchored as
  remote sessions on the resume-cc daemon lane.

## 2.9.6

- **The sidebar working dot no longer stays stuck blinking after a turn ends.**
  The background session refresh skipped "unchanged" snapshots by comparing only
  runtime fields (launch phase, foreground state) — a turn ending changes only
  the screen content, so the refresh never applied it and the working indicator
  kept reading a stale working frame indefinitely. The skip signature now
  includes the screen tail, so the indicator clears as soon as the agent goes
  idle. The app-state probe also gained per-session working-indicator
  diagnostics (`sidebar_sample_shows_working`, sample tail), and its sidebar
  `busy` field now reads the live working attribute instead of a retired icon.

## 2.9.5

- **Claude Code sessions now survive restarts, exactly like Codex.** Remote CC
  sessions previously launched as a raw `ssh … claude --resume`, so the claude
  process was a child of the local app's ssh transport — every local daemon or
  GUI restart killed it, and keep-alive could not help. CC now rides the same
  host-daemon runtime lane as codex (`yggterm server remote resume-cc` /
  `start-cc`): the remote machine's daemon owns the claude PTY and the local
  app merely re-attaches. Existing CC rows are healed onto the new lane by the
  periodic launch-command refresh. Configured Claude Code extra CLI args
  (e.g. `--dangerously-skip-permissions`) travel with the launch. Activates
  per machine once its `~/.yggterm/bin/yggterm` wrapper updates to 2.9.5.

## 2.9.4

- **Claude Code is now a managed CLI, like Codex.** yggterm self-installs
  `@anthropic-ai/claude-code` into its user-local managed npm prefix when the
  `claude` binary is missing, and keeps it fresh on the same 6-hour background
  refresh the codex CLIs get — on every machine the wrapper runs on. New CC
  sessions no longer fail with a missing/stale binary that needed a manual
  `npm up -g` to fix; opening a CC session is the recourse.

## 2.9.3

- **A working session's viewport can no longer be vacuumed by a mid-turn screen
  reconcile.** The reveal/resize screen reconcile decided "is the agent working?"
  from a single daemon-frame sample, which races the agent TUI's transient mid-turn
  clears — at the wrong instant it would paint a sparse mid-clear frame over the
  live screen. Reconciles now also require forwarded output to have been quiet for
  a beat before writing, so a streaming turn always defers.
- **A stale or vacuumed frame revealed during a working turn now self-corrects when
  the turn ends.** Previously a reconcile skipped over a working surface was dropped
  entirely, leaving the broken frame in place for the rest of the turn; it now
  re-arms and fires on the first quiet, idle tick.

## 2.9.2

- **The sidebar working dot no longer blinks on freshly attached idle sessions.** The
  working indicator's only source of truth is now the agent CLI's own working footer
  ("esc to interrupt"). Previously, output volume alone (the frame burst a hot attach
  replays), foreground-process state, and bootstrap launch phases each marked an agent
  session busy, so every recently attached session blinked "working" with no turn
  running. Locked by a mock-tui pipeline test: codex-style repaint churn with an idle
  composer must read as not-working.
- **Phantom "(title) session" spawns on sidebar switches are suppressed and traced.**
  A misdispatched click could fire a start-action handler right after a row open,
  silently starting a brand-new codex session named after the clicked row. Start
  actions now verify their surface is actually live (start page visible / titlebar
  menu open) and otherwise drop the event with a `phantom_start_suppressed` trace.
- **Codex prompt-bar color is now consistent across machines.** The SSH attach bridge
  forwards the GUI's terminal color profile to the host daemon before a resume, so the
  daemon answers codex's color queries with the real theme background instead of a
  hardcoded fallback — which had produced the mismatched darker composer bar on some
  sessions. Already-running sessions pick the fix up at their next resume.

## 2.8.26

- **Codex sessions no longer show a clipped/blank viewport after switching away and back.**
  On reveal, a cursor-addressed session (Codex/Claude Code) sometimes restored a stale,
  sparse client snapshot — leaving the middle/top of the screen blank while only the
  bottom rows painted — and never reconciled the daemon's authoritative current frame.
  The reveal now writes the daemon's screen frame before falling back to the client
  snapshot, so the full screen comes back.
- **A transient Codex viewport state no longer restarts a working session.** A brief
  "viewport beyond scrollback base" reading during a reseed was treated as a surface
  fault and could escalate into a remount/restart that interrupted in-flight work. For a
  Codex surface (which keeps its scrollback near the top) this transient is now observed
  but not escalated; a genuinely scrolled session with real scrollback still is.
- **yggterm's own connection/launch text no longer leaks into the terminal.** Before the
  PTY painted, the daemon's launch seed ("Launching live … session", "Terminal surface:
  embedded xterm.js", "Runtime owner: yggterm daemon", …) could be written into the
  terminal as prefill. That boilerplate is now kept out of the buffer.
- **Resumed Claude Code sessions settle cleanly instead of flickering.** The retained-
  replay readiness check only recognized Codex's prompt caret, so a correctly-replayed
  Claude buffer was judged "not visible" and the loop reset+rewrote it every 100ms until
  a timeout. It now recognizes Claude's caret and idle footer.

## 2.8.20

- **An update no longer interrupts a working agent.** The daemon retires itself when
  it detects its on-disk binary was replaced (an auto-update) so the new version can
  take over — but it did this even mid-job, which re-resumed the agent and dropped its
  in-flight turn ("Conversation interrupted"). The self-retire now defers while any
  session is actively working (or was active within the idle window) and only proceeds
  once idle, so an update waits for the agent to finish instead of breaking its work.

## 2.8.19

- **Codex composer no longer renders with a broken/split background after a resize.**
  A long-standing "codex bottom painting broken": after the terminal's column count
  changed (window/panel resize, or the squish auto-fix), xterm's reflow dropped the
  background color of existing cells, and Codex — which only repaints changed cells —
  never rewrote its composer text, leaving the input row split (text on the plain
  background, the rest on the composer's shade). After a column resize settles, the
  visible screen is now repainted from the daemon's authoritative terminal state
  (which has the correct per-cell colors), so the composer renders uniformly again.
  Terminal scrollback is preserved across the repaint.

## 2.8.18

- **cwd sidebar drag grabs the row you pressed on.** Dragging a sidebar row almost
  always picked a "random" neighbour instead of the row under the cursor. A mousedown
  armed the correct drag source, but mouse-move events fire on whichever row sits under
  the pointer — a different row the instant the pointer crosses a boundary before the
  drag threshold trips — and the code re-armed to that neighbour. Once a press has armed
  a drag, moves now begin the dragging of the pressed row, never re-arm to a crossed-over
  neighbour.

- **Codex no longer renders squished after a daemon restart / update.** When a daemon
  restart (e.g. an auto-update) re-resumed a Codex session, its terminal was re-created
  at the default 120×36 size and the client never re-sent its real grid (the grid hadn't
  changed, so no resize fired), leaving Codex wrapping narrow inside the full viewport.
  The client now detects the re-created session and re-sends its current grid so the
  terminal is resized to match.

## 2.8.17

- **Codex terminals are scrollable again.** A working Codex session could no longer
  be scrolled back, and its scrollback was wiped mid-turn (it scrolled fine in other
  terminals — a yggterm-only bug). Root cause: while Codex is working it replaces its
  input row with the "esc to interrupt" footer and transiently repaints; surface-health
  had no concept of a *working* Codex, so it misread that healthy busy state as a
  faulted surface and remounted the terminal mid-turn, reseeding it from a single-screen
  snapshot and discarding the accumulated scrollback. A working Codex surface is now
  recognized as healthy-busy and never triggers recovery. Scrollback survives turns and
  session switches, and scrolling up works.

- **Active viewport no longer goes blank on session switch.** Switching back to a
  retained remote session could show a blank terminal while the session was perfectly
  alive. The hot-reveal restored from a stale/near-blank in-memory snapshot that
  suppressed the daemon's authoritative content and then self-perpetuated. The client
  now refuses to cache or restore a collapsed frame for a session that had real content,
  so the daemon's content wins and the viewport stays populated.

- **Terminal re-fits to full width even when the window is unfocused.** On Wayland a
  visible-but-unfocused window reports `document.hasFocus() == false`, which froze the
  terminal grid at a stale width and made the Codex TUI wrap far short of the viewport
  ("squished viewport"). Grid re-fitting is now gated on host visibility, not OS focus.

- **Robust agent/automation prompt insertion.** Programmatic prompt submission now waits
  until the target session is at an idle interactive prompt and echo-verifies that the
  program is actually consuming input before submitting (and refuses, writing nothing, if
  the session never becomes ready). The Enter keypress is sent as its own keystroke so
  Codex submits the prompt instead of leaving it pasted in the composer.

- **Mid-stream terminal data-loss is detected and signalled** instead of silently
  delivering a discontiguous tail when the daemon's chunk ring trims while a client is
  behind.

- Agent observability/automation tooling (used by the desktop app-control surface):
  `server terminal screen [--history|--retained|--raw]` (daemon vt100 screen / clean
  scrollback dump), `server terminal resize`, `server app terminal scroll`,
  `server app terminal read-buffer`, and crop/zoom options on `server app screenshot`
  (`--region`, `--crop`, `--scale`). Screenshot responses now report capture faithfulness.

## 2.8.16

- Fixed a surface-health false positive that misread a healthy but **unfocused**
  terminal as broken and drove spurious fault-recovery. Root cause: prompt-readiness
  was gated on a focus/input-ownership signal, so a healthy unfocused codex prompt
  failed every branch and was classified as "only showing a plain shell prompt."
  Prompt-readiness is now also recognized from the content itself — a current codex
  input row (a "›" prompt followed by the model/status footer) — which is reliable
  regardless of focus. The fallback "couldn't observe" abstain is now confidence-gated
  (it triggers only when the readable content is genuinely too sparse to classify, not
  merely because the window is unfocused), so full surface-health detection is restored
  for the common unfocused-but-readable case while transient empty/blur reads still
  don't cause spurious recovery. See docs/xterm-bugs.md
  (surface-recovery-false-positive-on-transient → "second cause").

- Renamed the misleading app-control `input_enabled` field (it meant "this host holds
  input focus/stdin," not "the user can type"). It is now two accurately-named fields:
  per-host `terminal_hosts[].host_stdin_enabled` and the summary aggregate
  `active_terminal_surface.foreground_input_ready`; the snapshot reason
  `input_disabled` is now `focus_released`. `raw_input_enabled` /
  `effective_input_focus` are unchanged. Consumers of `server app state` / probe JSON
  should use the new keys.

- Test suite stabilized: cleared 11 long-red workspace tests (stale assertions
  trailing deliberate refactors + environment-fragile socket tests that exceeded
  SUN_LEN under a deep `$TMPDIR`), with no production-code changes. A green suite is a
  trustworthy regression gate again.

## 2.8.15

- Reverted 2.8.14's middle-output re-sync again. Under active work it fired during
  the session's recovery churn and made things worse: it cleared and only partially
  replayed scrollback (normal-buffer sessions lost most of their history) and
  amplified the re-seed loop that blanks/scroll-locks full-screen TUIs. The
  data-loss (clipped middle) is reopened; it can't ship until it coexists with a
  fix for recovery firing on actively-streaming sessions.

## 2.8.14

- Re-fixed the silent middle-output loss from 2.8.12, this time without breaking
  full-screen TUIs. When the server's output ring trims below a connected client's
  read position, it re-syncs the client from its scrollback ring — but now it's
  buffer-aware: a session in the alternate screen (codex and other full-screen
  TUIs) gets a screen-only re-sync (no scrollback replayed into the TUI, which was
  the 2.8.13 revert's cause), while a normal-buffer session gets its scrollback
  cleared and replayed cleanly. Unit-tested both paths.

## 2.8.13

- Reverted 2.8.12's middle-output re-sync: it replayed scrollback into full-screen
  TUIs (codex) on switch-back, corrupting the render and gating the session
  indefinitely. (Re-fixed correctly in 2.8.14.)

## 2.8.12

- Fixed silent loss of output in the middle of a session ("TUI content clipped,
  chunks in the middle missing"). The server keeps a bounded raw-output ring that
  trims oldest-first; if it trimmed below a connected client's read position
  (after switching away, idling, or reconnecting), the evicted chunks were
  silently skipped and the client rendered a stream that began mid-way →
  corrupted/missing content. The server now detects that gap and re-syncs the
  client from its full scrollback ring instead of handing back a partial tail.

## 2.8.11

- Fixed a "shadow" flash + multi-second re-gate that could hit a session both on
  cold attach and mid-session (e.g. scrolling up to select text would blank the
  surface and gate before you could paste). A full-screen TUI clears and redraws
  constantly, and the surface-health check could sample the buffer in the gap
  between the clear and the repaint — one blank frame — and mistake it for a
  broken empty surface, triggering recovery. The check now requires the surface
  to stay empty across a short settle window before recovering, so the TUI's
  normal redraw transient no longer trips it while a genuinely broken surface
  still self-heals.

## 2.8.10

- Reverted the 2.8.9 "empty-seed daemon-screen prefill." It wrote a clear-screen
  before repainting from the daemon buffer, which on a hot session *reveal* (where
  the surface already has content) blanked the surface for a frame — a visible
  "shadow" flash that then tripped empty-surface recovery and a multi-second
  re-gate. Reverting restores instant hot-session reveals. The cold-attach blank
  it originally targeted is being addressed a different way (without a clear).

## 2.8.9

- Returning to a session after a GUI restart no longer flickers between a saved
  scroll position and the live bottom. A stale scroll-restore was fighting the
  prompt-follow on every click and keystroke; the restore is now abandoned the
  moment you engage the prompt (type, paste, or scroll to the bottom) or live
  output arrives, so the view snaps to the bottom and stays. A session you return
  to passively still restores its scroll position.
- Fixed a leak that made the app gradually laggier: switching or restarting
  sessions left orphaned terminal instances behind (the cleanup was keyed to a
  mount id that changed on every remount), so they piled up and slowed selection,
  paste, and switching. Superseded instances for a session are now disposed on
  remount; the working set stays bounded.
- Switching to a remote session no longer briefly shows a blank/unstyled surface
  before the real content appears. When the remote snapshot used to seed the
  surface comes back empty, the surface is now prefilled instantly from the
  daemon's own screen buffer instead of painting blank until the live stream
  repaints.
- Reduced switch flicker: a session reveal/resize now performs a single settled
  scroll-to-prompt instead of several racing passes.
- Old background daemons from previous versions now retire themselves once a
  newer daemon is running and they own no sessions, instead of lingering
  indefinitely. The manual `retire-stale-daemons` command is now session-safe
  too (it skips any daemon still holding live sessions).
- The terminal now records which render pathway it uses (GPU canvas vs. DOM) and
  why, per platform, so the chosen renderer is verifiable from telemetry.

## 2.8.8

- Selecting text no longer makes the terminal viewport jump. While you have a
  selection, streaming output stops auto-scrolling to the bottom, so a drag
  selection stays put; typing at the prompt resumes following.
- Middle-click paste now pastes exactly once (it was double/triple-pasting):
  the click fired our paste on both mouse-down and release, plus a duplicate of
  the system clipboard. Now it pastes the selection once on mouse-down.
- Ctrl+Shift+V is reliable again (it could be swallowed right after a
  middle-click) and now scrolls to the prompt when you paste.

## 2.8.7

- Switching between recent live sessions is now tab-instant. Previously each
  switch tore down and rebuilt the terminal surface (a ~1–2s cold remount with
  a re-init + scrollback re-pull); now a switch back to a recently-used session
  reveals the already-mounted host (no remount). Root cause: the switch's own
  in-flight attach marker made the reveal path think the host wasn't reusable,
  and a hidden terminal momentarily reading "empty" tripped a fault-recovery
  remount. The working set of recent sessions is kept hot (default 8, tunable
  via `YGGTERM_HOT_PREMOUNT_CAP`).

## 2.8.6

- Session-preserving hot-update handoffs now work on managed (Direct) installs.
  Previously a handoff spawned the new-version daemon but it re-exec'd back to
  the *old* active version, so it bound the old socket and deferred to the live
  old daemon — the update silently didn't land. The handoff now promotes the
  managed install's active version to the update target before spawning, so the
  successor stays on the target version, binds its own socket, and adopts the
  preserved sessions. (The normal "check for updates" flow already did this; the
  gap was in direct/agent-triggered handoffs.)

- Sidebar rows now highlight the moment you press the mouse, instead of waiting
  for the release — clicking a session (especially the active/top Live Session)
  feels instant. The session still opens on release, and starting a multi-row
  drag keeps the existing selection.
- Hot updates now wait for agent CLI sessions to be idle before swapping the
  daemon, so an update never lands on top of a Codex/Claude Code turn in
  progress (and avoids throwing away a still-warm prompt cache). A session
  blocks the update while it shows `esc to interrupt` or produced output within
  the idle window (default 5 min, set `YGGTERM_HOT_UPDATE_IDLE_THRESHOLD_MS`;
  override entirely with `YGGTERM_HOT_UPDATE_IGNORE_IDLE_GATE=1`).
- Fix hot-update handoffs being reported as failed/deferred when they actually
  succeeded: with many live sessions the daemon took longer than the 10s client
  timeout to prepare the handoff, so the success response was missed and the
  update looked like a no-op. The handoff now uses the long request budget.

## 2.8.4

- Claude Code sessions now show the working/busy indicator in the sidebar
  while the agent is processing a turn (previously only Codex/shell sessions
  did — CC's live status was never sampled).
- Fix new Codex sessions failing to cold-attach after their first turn: the
  stored resume command kept the placeholder session id instead of the real
  one once known, so a cold resume could fail until the session was reopened.
- Rename a session straight from automation via
  `yggterm server app session rename <path> <title>` (drives the same rename
  pipeline as the sidebar).
- Right-click a live session → "Restart Session" to force a manual restart.

## 2.8.3

- Claude Code session titles are now integrated both ways. yggterm reads CC's
  own title (a `/rename` or resume-picker Ctrl+R inside Claude Code shows up in
  the sidebar), and renaming a session in yggterm writes that title back into
  Claude Code's session log — so the two stay in sync. Works for local and
  remote CC sessions. (Remote requires the updated yggterm binary on the remote
  machine.)

## 2.8.2

- Fix "new terminal here" on a local live session erroring out: the local
  launch path used the row's `local://<uuid>` identifier as the working
  directory instead of its real cwd (the remote path was already correct).
  Both paths now resolve the cwd the same way.
- Session switching is smoother: switching back to a recently-used session no
  longer triggers a repeated cold remount loop. The previously-rendered host
  is revealed instead of rebuilt, preserving its scrollback. (A brief one-time
  refresh can still occur on the first switch back; further work tracked.)

## 2.8.1

- Fix resumed Claude Code (`remote-cc`) sessions rendering blank / losing their
  prompt on mount and session-switch: the retained-replay readiness layer was
  Codex-only and never recognized Claude's prompt surface. Added a Claude
  prompt-surface recognizer so the retained snapshot replays correctly.
- Reduce xterm.js input/render latency toward native-terminal feel: cut the
  active write-frame budget from 160 ms to 16 ms, tightened the focused-session
  PTY read cadence (60 ms → 16 ms) and the post-keystroke echo poll (45 ms →
  8 ms).
- Enable the GPU canvas renderer by default on Wayland (the DOM renderer is
  xterm.js's slowest backend; the X11 idle-CPU regression that gated it off does
  not reproduce on Wayland). Fixed the render-health heuristic that falsely
  reported low contrast for canvas-rendered surfaces.
- Stop a false "needs your attention" notification when a foreground shell rings
  the terminal BEL in response to the user's own keystroke (e.g. bash readline
  tab-tab with no completion). Background/explicit OSC notifications are
  unaffected.

## 2.7.48

- Fix live-session snapshot projections so shallow Web View/sidebar previews
  summarize the latest transcript tail instead of exporting stale head blocks
  while claiming tail hydration.

## 2.7.47

- Fix remote Codex Web View opening on the wrong end of a hydrated transcript by
  materializing the latest transcript window for the first chat frame instead of
  depending on WebKit scroll timing.

## 2.7.46

- Fix remote Codex Web View latest-turn opening through a mounted latest
  transcript anchor instead of relying only on a global post-render scroll
  script.

## 2.7.45

- Fix remote Codex Web View latest-turn pinning for large transcripts by
  seeding the virtual reader at the estimated transcript tail and repeatedly
  pinning the DOM scroller until the reader settles on the latest hydrated
  block.

## 2.7.44

- Open remote Codex Web View chat readers at the latest hydrated transcript
  turn, so old transcript head blocks do not masquerade as the active
  conversation after switching from Terminal to Web View.

## 2.7.43

- Keep Web View on the hydrated recent transcript tail during remote preview
  refresh. Older head/scan projections from sidebar or daemon snapshots can no
  longer replace the active reader after a successful recent-tail hydration.

## 2.7.42

- Keep Terminal mode interactive when app-control samples a top xterm row that
  is intentionally clipped by the auto-hidden titlebar while the cursor/input
  row remains visible. This fixes Web View -> Terminal live-session cycling
  falsely gating readable daemon-owned PTYs as not paint-visible.

## 2.7.41

- Finish the daemon bind-before-reconcile fix by removing current-alias owner
  retarget scans from runtime load. Updated daemons now bind their current
  socket before any old-daemon inspection, so Web View and terminal restore do
  not wait forever on a missing post-update endpoint.

## 2.7.40

- Make remote Codex Web View hydration bounded and recent by default, so large
  transcripts render as chat blocks without pushing a 30 MB snapshot through
  daemon IPC.
- Add a `server remote preview-tail` helper and guard Web View refresh as a
  single-flight request per session, preventing overlapping preview retries,
  EAGAIN failures, and CPU-heavy loading gates.
- Bind the replacement daemon's current socket before deep preserved-owner
  reconciliation, so stale or busy old daemons cannot leave the updated GUI
  waiting on a missing endpoint during Web View or terminal restore.

## 2.7.38

- Keep preferred-executable handoff scoped to GUI entry launches. Server and
  app-control CLI commands now run from the executable the operator invoked, so
  a stale direct-install state cannot silently route probes or relaunches
  through an older GUI binary.

## 2.7.37

- Keep Web View on the fully hydrated active transcript when a matching live
  row only has shallow preview blocks. Terminal mode still prefers the live
  runtime projection for xterm attachment.
- Defer the remote-terminal fatal resume timeout when recent PTY output shows
  the attach path is still alive, avoiding false failure gates just before
  meaningful output arrives.

## 2.7.36

- Expose focus-capture hit-target and xterm selection-layer diagnostics in the
  basic app-control state snapshot, so selection regressions remain visible even
  when the full DOM snapshot is not used.

## 2.7.35

- Restore xterm-owned text selection on active terminals by making the
  focus-capture layer and context-menu backdrop non-hit-target observers.
- Tighten the selection smoke probe so it must drive xterm pointer gestures and
  observe real xterm selection-layer rectangles instead of passing through a
  synthetic DOM range.
- Let primary terminal clicks close a visible context menu without stealing the
  click from xterm, reducing delayed right-click/selection recovery paths.

## 2.7.34

- Preserve explicit terminal scrollback intent during restore/switch settle, so
  pending prompt-follow repairs cannot snap the viewport back after the user
  scrolls.
- Keep prompt-ready Codex surfaces interactive when a scroll probe/no-op finds
  no xterm scrollback, and accept visible current input rows even when the
  cursor-row sample is temporarily empty.

## 2.7.33

- Enforce KDE active-host terminal retention at the retention primitive, so
  late ready/focus callbacks from inactive sessions cannot re-add hidden xterm
  hosts after a switching sweep. This keeps daemon PTY restore durable while
  preventing WebKit CPU from growing with every visited live session.

## 2.7.32

- Limit KDE live-terminal xterm retention to the active viewport by default.
  Daemon PTYs and live rows remain preserved, but hidden full-size xterm hosts
  are unmounted so a switching sweep cannot leave WebKit repainting many stale
  terminal surfaces.

## 2.7.31

- Treat a clean retained prompt-follow xterm surface as visible even if a stale
  remote-terminal resume notification still exists. The notification is pruned
  as observer noise instead of holding the input gate closed.

## 2.7.30

- Suppress initial remote-terminal resume notices for retained sessions that
  already have ready history or meaningful visible output. Healthy retained
  switches stay visually quiet; slow/failure paths still surface notifications.

## 2.7.29

- Make remote Web View transcript hydration an explicit daemon IPC contract.
  Web View sync now requests a full remote payload, while legacy and cache-only
  refresh requests remain backward-compatible.

## 2.7.28

- Let the daemon perform the full remote transcript fetch only for the active
  Web View surface. Terminal-mode refresh remains cache-only, and stored remote
  sessions promoted back to Terminal are restored to the live-session order.

## 2.7.27

- Refresh the Web View full-hydration predicate so readable remote scan content
  still upgrades to the full saved transcript through live-session Storage
  metadata instead of staying at the initial scan excerpt.

## 2.7.26

- Render readable remote-scanned Web View conversations immediately, while
  using live-session `Storage` metadata to hydrate the full saved transcript in
  the background without touching the daemon-owned PTY.
- Treat terminal attach-in-flight as foreground controller state only. Switching
  away from a retained live session now prunes stale background attach gates
  without dropping the retained runtime.
- Stop blocking a readable, input-ready remote prompt behind a collapsed
  scrollback recovery gate. Suspicious scrollback remains observable through
  app-control/probes, and explicit scroll failures still fail, but prompt-ready
  restore is allowed to become interactive immediately.

## 2.7.25

- Clear Web View's toolbar loading state when saved transcript/context fallback
  is already readable and no preview request is in flight.

## 2.7.24

- Treat saved transcript/context fallback as real readable Web View content, so
  background hydration cannot show the large remote-session loading/failure
  gate over or under an already readable conversation.

## 2.7.23

- Allow live sessions to stay in Web View as read-only conversation surfaces
  without closing, detaching, restarting, or hiding the daemon-owned PTY.
- Tighten the xterm embed smoke so a live-session Web View request must settle
  in rendered mode while the same daemon runtime remains present, and switching
  back to Terminal must reattach to that runtime.
- Update app-control viewport readiness so live-session Web View is not reported
  as a terminal failure when the read-only conversation surface is mounted.
- Stop treating readable `remote:scan` transcript content as a blocking loading
  gate; Web View now renders scanned content immediately and auto-refreshes only
  true empty/loading placeholders.

## 2.7.22

- Reserved during live Web View handoff testing; superseded by 2.7.23 before
  publication.

## 2.7.21

- Make Web View a provider-backed conversation surface. Codex and terminal
  transcript providers remain read-only, and future OpenWebUI/SAMPLENOTES-style API
  chat providers must declare send capability explicitly before the UI can
  expose chat input.
- Add conversation-provider app-control attributes and contract tests so Web
  View presentation cannot become terminal/xterm truth.

## 2.7.20

- Restore preserved-owner scrollback before declaring a remote session
  interactive when a short live read wins the first paint race. A retained
  history seed may now run once for collapsed-scrollback recovery while input
  remains gated; it is still blocked after input is enabled or hot.
- Keep xterm-owned session snapshots labeled as `xterm_session_snapshot`
  observer cache instead of promoting them to `daemon_pty` truth.

## 2.7.19

- Treat versioned daemon socket aliases by their filesystem target, not their
  path string. If a legacy socket such as `server-2-1-0.sock` points at the
  current daemon, it can no longer masquerade as a preserved PTY owner; startup
  retargets those registry entries to a reachable real owner when one reports
  the runtime key.
- Capture terminal right-click before xterm.js/WebKit can prepare the helper
  textarea for native paste. Right-click now opens the Yggterm
  terminal/session context menu without sending clipboard bytes to the PTY;
  middle-click remains the primary-selection paste path.

## 2.7.18

- Treat live-connected remote xterm hosts as a hard stop for UI retained
  rehydrate as well as delayed daemon retained replay. A retained snapshot may
  seed an empty restore, but it is discarded once daemon PTY truth is live.

## 2.7.17

- Stop delayed retained replay from writing over a remote terminal after the
  live xterm bridge has accepted input, preventing settled Codex sessions from
  snapping back into old retained wall-text.
- Keep terminal-open attempts from carrying a previous session's active xterm
  host id into the newly selected session.
- Tighten hot-update duplicate-owner handling: current daemon runtime I/O may
  bypass a stale preserved-owner route, but the preserved-owner registry is
  removed only after targeted local-only duplicate runtime pruning succeeds.

## 2.7.16

- Treat terminal paint as observer-only for geometry. Paint events no longer
  resize daemon-owned PTYs, and unfocused ResizeObserver transients are skipped
  once a terminal already has a usable grid so app-control/screenshot/layout
  probes cannot bounce a live Codex TUI between stale terminal sizes.

## 2.7.15

- Reopen maximized windows as maximized by applying persisted window state at
  native window construction and syncing window-manager close state before the
  shell enters shutdown.
- Disable the remote prompt-gap PTY resize nudge. Retained restore must settle
  xterm viewport/render truth without resizing daemon-owned live PTYs behind
  Codex/TUI sessions.
- Stop visible-paint repair from refitting xterm or notifying the daemon PTY of
  a new grid, and prefer rendered xterm cell metrics over stale fallback CSS
  when explicit resize/refit paths compute terminal geometry.
- Tighten app-control geometry diagnostics so stale prompt-follow debug records
  cannot hide a cursor row that has drifted below the visible viewport.
- Add a smoke check for maximized close/relaunch persistence.

## 2.7.14

- Stop retained replay from continuing prompt-follow or repaint work after
  trusted live input promotes a terminal surface back to daemon-owned PTY
  truth. This prevents idle Codex terminals from snapping back into stale
  wall-text snapshots after typing stops.
- Keep the active terminal on the active input frame budget while typing is
  hot, even when Codex status animation bookkeeping is present.

## 2.7.13

- Repair prompt-follow terminal scroll truth when WebKit reports a DOM
  viewport beyond xterm's own scrollback base. Yggterm now clamps and resyncs
  that impossible DOM state instead of letting typing jump the active session
  high into scrollback.
- Reset retained-terminal recovery timing when a replacement xterm surface is
  mounted, so stale first-output timestamps from discarded empty surfaces do
  not make restore telemetry or watchdog decisions lie.
- Persist the actual window maximized state on app-control and graceful close,
  so a maximized Yggterm window reopens maximized after restart/handoff.
- Ignore late close-path window resize/decorator events when persisting window
  placement, preventing Linux detach cleanup from overwriting maximized state.

## 2.7.9

- Remove the stable theme alpha/transparency leak that kept the shell frame and
  gradient on translucent CSS material. Stable Yggterm now exports opaque shell
  chrome and single-layer opaque gradients, leaving blur/alpha/grain work on
  the experimental branch and reducing compositor/WebKit repaint cost on guihost.

## 2.7.8

- Protect the daemon named in the hot-update preserved-owner registry from
  Linux cleanup even when another daemon can describe the same runtime key.
  Session survival now wins over stale-daemon cleanup, preventing keep-alive
  Codex conversations from being killed and relaunched as interrupted sessions
  during update/restart handoff.

## 2.7.7

- Stop stale xterm viewport telemetry from classifying a prompt-follow terminal
  as cursor-clipped after a matched force-follow pass. The classifier now trusts
  the prompt-follow force result when row fit is clean, preventing retained
  terminal recovery from remounting a healthy viewport and burning CPU.

## 2.7.6

- Stop missing-saved-session remote Codex rows from auto-spawning doomed PTYs.
  Yggterm now keeps the live row and launch error visible, but the daemon gates
  restart/new-spawn paths once the saved transcript probe has failed so the GUI
  does not enter a retry/repaint loop.

## 2.7.5

- Preserve live remote Codex rows when their saved transcript metadata is
  missing. Running daemon PTY truth now wins over missing saved-session
  metadata, so clicking a live row records a launch error instead of deleting
  the row and spawning duplicate renamed copies.
- Scope sidebar selection and drag state to the visual live row when the same
  session also appears as a cwd projection. Cwd projections can still focus the
  session, but only the canonical `Live Sessions` row reorders the live group.
- Remember whether the app window was maximized and restore that state on the
  next launch.

## 2.7.4

- Stop active terminal write flushes while the Yggterm window is unfocused or
  app-control-backgrounded. This keeps daemon PTY truth intact while preventing
  WebKit/xterm repaint work from burning CPU in the background.
- Deduplicate terminal text paste gestures at the xterm bridge and expose
  clipboard paste/copy telemetry counters without logging clipboard contents.

## 2.7.3

- Fix fresh remote Codex onboarding when xterm's visible tail starts mid-menu.
  A truncated auth menu such as `tGPT ... Device Code ... API key ... Press
  enter to continue` is still interactive PTY truth, so Yggterm now clears the
  resume notification/input gate instead of repeatedly remounting the terminal.

## 2.7.2

- Let fresh remote Codex onboarding and sign-in menus accept input. These
  surfaces are interactive PTY truth even before Codex has emitted a normal
  prompt or transcript storage path, so Yggterm now clears the resume gate for
  them instead of leaving the viewport locked behind a recovery notification.
- Keep Startpage saved-session cards limited to durable saved sessions. Live
  terminal/runtime projections still appear in `Live Sessions` and their
  machine/cwd group, but a generic SSH terminal or pre-transcript Codex runtime
  no longer looks like a saved UUID-backed session on the Startpage.

## 2.7.1

- Prevent fresh remote Codex onboarding sessions from becoming phantom saved
  sessions. Remote Codex rows now enter machine/cwd saved-session truth only
  after Codex exposes a real transcript storage path, and restore filters old
  storage-less rows.
- Keep drag feedback row-local when a live remote terminal appears in both
  `Live Sessions` and its machine/cwd projection.

## 2.7.0

- Harden protected remote restores with a one-minute careful-restore boundary.
  Keep Alive and temporary update-restored runtimes get one non-destructive
  reattach/resize/refresh attempt after the timeout; Yggterm must not kill or
  duplicate a still-running runtime unless daemon truth says it is gone or the
  user/harness explicitly force-restarts it.
- Move terminal selection copy off WebKit's browser Clipboard API. `Ctrl+Shift+C`
  and `Ctrl+Shift+X` now bridge xterm selection text into a native clipboard
  owner thread, keeping app-control and the shell responsive when Remmina or the
  desktop clipboard stack stalls.
- Repair stale sidebar scroll offsets after launch, refresh, search, or tree
  shrink so top rows such as `Live Sessions` cannot remain clipped until another
  expansion forces a scrollbar.
- Update terminal and stability contracts for switch latency, protected restore,
  terminal selection-copy proof, and sidebar scroll-bounds smoke coverage.

## 2.6.83

- Harden hot-update session survival. Reachable old daemons that still report a
  live PTY now recover missing rows as temporary update-restore sessions instead
  of being treated as disposable stale state.
- Fix daemon hot-restart handoff so the replacement daemon is spawned only after
  the old daemon releases the current socket lock. This prevents live PTYs from
  staying alive behind a missing `server-<version>.sock`.
- Promote synthetic remote Codex runtime rows to the real Codex transcript id for
  normal Keep Alive persistence, not only update-restart persistence. Restores now
  resume the real saved session instead of replaying `start-codex` under the old
  synthetic key.
- Infer Codex SQLite `state_*.sqlite` files from the sibling `logs_*.sqlite` fd
  when Codex no longer holds the state DB open, so runtime identity can still be
  discovered from the live process tree.
- Keep terminal mode rendered while the GUI is closing instead of briefly swapping
  the viewport into Web View as part of the KDE close path.
- Block automatic remote-runtime restarts for still-running temporary
  update-restored sessions. Stale, blank, or spec-mismatched output now remains
  a visible recovery incident until the runtime exits or a user/harness action
  explicitly restarts it.
- Remove the broad preserved-owner cleanup fallback that could call
  `PrepareClientClose` on an old owner and kill unrelated running sessions.
- Detect active remote Codex scroll-lock incidents where wheel input reaches an
  xterm surface with `base_y=0`, and allow daemon-retained replay for reused
  `start-codex` runtimes so stale fresh-start metadata cannot suppress
  scrollback restoration.
- Keep daemon-retained replay from being clobbered by the blank-surface
  recovery watchdog. Once retained history has been staged into xterm, a late
  empty DOM sample no longer resets the terminal and overwrites scrollback with
  a short screen-only read.
- Stop treating a prompt-ready daemon-retained history snapshot as unsafe just
  because input is enabled. That false positive rearmed recovery and remounted
  the live terminal back to a short `daemon_terminal_read`.
- Tighten app-control terminal focus diagnostics so stale helper focus on a
  retained offscreen host no longer masquerades as an active-session mismatch,
  and pause hidden loading animations while the window is unfocused or
  app-control-backgrounded.

## 2.6.79

- Fix a guihost fan-budget regression in the desktop render path. Retained
  terminal canvases now receive a slim terminal-only snapshot instead of the
  full workspace snapshot, avoiding repeated Dioxus equality checks across the
  entire sidebar/session graph.
- Remove render-time title/summary database opens from the active session copy
  generation path while focus-time generation remains disabled. This stops the
  idle GUI from repeatedly touching `~/.yggterm/session-titles.db`.
- Add regression tests that block full `RenderSnapshot` terminal-canvas props
  and active render-path `SessionStore` opens from returning.

## 2.6.78

- Fix the left sidebar clipping upward after live-session/tree changes. The
  sidebar now has explicit stretch geometry, app-control exposes the scroller
  bounds, and the autoscroll repair targets the sidebar scroller directly
  instead of relying on generic `scrollIntoView`.
- Tighten the xterm/sidebar smoke contract so selected live rows and the `Live
  Sessions` group fail when they exist in app-control state but are clipped
  outside the visible shell frame.

## 2.6.77

- Restore the focused xterm block cursor fill on Codex prompt rows. Cursor
  blinking remains disabled for idle CPU, but the native block cursor now paints
  with the terminal cursor theme color instead of inheriting the styled prompt
  cell background and becoming invisible.

## 2.6.76

- Add a terminal-surface CSS backstop for xterm cursor blinking. Some retained
  DOM renderer paths still attach the `xterm-cursor-blink` class even when the
  xterm option is false; Yggterm now forces that cursor animation off without
  drawing an overlay or changing PTY bytes.
- Expose `xterm_cursor_blink` in app-control terminal host snapshots so cursor
  option truth can be checked alongside the CSS animation census.

## 2.6.75

- Disable xterm.js cursor CSS blinking in the desktop shell. The cursor remains
  a native xterm block cursor, but no longer keeps WebKit/GTK hot on idle
  Wayland sessions.
- Tighten the xterm smoke contract so cursor CSS animations are treated as an
  idle/fan-budget regression rather than a harmless visual detail.

## 2.6.74

- Fix the Codex prompt cursor on dim placeholder text: `.xterm-dim` on a cursor
  span is no longer treated as blink-off state, so the block cursor keeps
  blinking while the prompt placeholder remains dim.
- Tighten the cursor smoke contract to inspect the sampled cursor cell
  background for styled prompt rows instead of using `.xterm-dim` as a blink
  signal.

## 2.6.73

- Fix the xterm cursor blink-off contract: focused block cursors now let
  xterm's native dim/off state go transparent instead of painting a terminal
  background tile through styled Codex prompt rows.
- Keep dim-row contrast normalization away from `.xterm-cursor` so terminal
  text can be helped without taking over cursor rendering.

## 2.6.72

- Keep terminal input/cursor focus alive when the autohidden titlebar covers the
  first xterm row; a visible prompt/cursor now wins over the covered-row sample.
- Tighten the xterm smoke cursor check so a Codex prompt-row blink-off cursor
  cannot collapse to the terminal background.

## 2.6.71

- Keep the active terminal cursor visible through restore/focus drift by using
  xterm.js' native blinking block cursor and block inactive cursor instead of
  the low-contrast inactive outline.

## 2.6.70

- Drop all retained xterm render state for a live terminal as soon as a close
  starts, so a removed session cannot stay mounted as a zombie DOM surface.
- Give live terminal close/remove requests the long daemon response budget,
  preventing slow PTY teardown from succeeding underneath while the GUI reports
  `Delete Failed`.
- Expand daemon request warnings to include the full error chain for future
  response-timeout and serialization incidents.

## 2.6.69

- Restore lossless xterm writes for synchronized Codex/TUI repaint bursts. The
  write bridge may still pace large terminal frames, but it no longer deletes or
  rewrites PTY bytes before xterm.js applies them.
- Treat a blank active xterm surface as not launch-settled, and recover stale
  local hot-open leases without requiring a manual switching pass.
- Stop preview image rendering from probing session URI strings as filesystem
  image paths during Dioxus renders.

## 2.6.68

- Collapse repeated synchronized Codex repaint bursts to the latest xterm frame
  while preserving real scrollback/output, reducing WebKit/GUI CPU during active
  Working/status animations.
- Expose coalesced payload size in app-control snapshots and tighten the inline
  animation smoke budget so oversized repaint bursts are caught.

## 2.6.67

- Repair blank DOM xterm surfaces where the PTY/xterm buffer still has live text
  but WebKit has lost the `.xterm-rows` renderer layer, and make manual Redraw
  Terminal attempt a bounded xterm-native renderer-surface recovery.
- Tighten live-session close/delete preflight so a closing terminal cannot be
  relaunched by stale open-attempt state before the daemon remove completes.
- Add app-control and smoke coverage for missing DOM renderer text layers and
  stale PromptFollow visual scroll locks.

## 2.6.66

- Fix retained remote Codex prompt readiness so prompt-ready surfaces that pass
  every visual, geometry, runtime, and transcript gate actually clear the resume
  overlay instead of falling through to a false negative.

## 2.6.65

- Restore generic shell prompt replay for non-Codex remote terminals while
  keeping Codex resume replay gated to Codex prompt surfaces, fixing the CI
  regression that slipped into 2.6.64.
- Force one bounded xterm-native repaint when retained replay accepts already
  visible daemon-backed text, preventing a restore from settling with DOM/buffer
  text present but a blank WebKit paint.
- Keep app-control snapshots from becoming an alternate terminal source of
  truth: terminal text tails now prefer the xterm buffer over DOM renderer
  chrome, and unfocused read-only probes no longer trigger input-gated recovery.
- Cool long-running Codex inline status animation to a slower xterm write cadence
  after it has been visible for several seconds, reducing the active WebKit/GUI
  fan budget without slowing fresh typing or terminal echo.

## 2.6.64

- Recover active runtime-owned terminal rows when the current daemon has no
  live PTY for them during terminal reads. Internal bridge output such as
  `terminal session not found` is now treated as a failed attach path, not as
  valid terminal content that can keep a stale retained viewport alive.

## 2.6.63

- Recover from stale preserved-owner daemons that report a live runtime but fail
  terminal reads with `terminal session not found`. The current daemon now drops
  that stale owner and falls back to the saved Codex resume path instead of
  leaving the selected terminal blank and non-writable.

## 2.6.62

- Keep app-control-ready remote terminal sessions writable even when a stale
  attach-in-flight flag was left behind by recovery. A visible, ready xterm
  surface now reconciles the local input signals instead of requiring a manual
  focus nudge.
- Limit the "accepted input without daemon echo" health alarm to broken sparse
  prompt layouts, so normal current Codex prompt rows do not disable input after
  typing settles.
- Register preserved PTY owners for already-visible keep-alive/update-restore
  rows during hot-update recovery. A live row is no longer treated as proof that
  the new daemon owns the PTY.

## 2.6.60

- Ship the emergency hot-update/session-preservation patch tested live on guihost:
  stale-daemon cleanup now preserves directly-owned PTY runtimes, startup
  terminal prewarm is opt-in instead of bulk-resuming every remembered remote
  live session, and terminal readiness no longer gates input on a healthy xterm
  surface just because shell chrome overlays a top-edge sample.
- Keep the terminal readiness probe from rejecting a healthy xterm surface just
  because the auto-hidden titlebar/session chip overlays a top-edge row sample.

## 2.6.59

- Make startup terminal prewarm opt-in so update/restart cannot eagerly launch
  every remembered remote live session before the active terminal settles.

## 2.6.58

- Protect directly-owned PTY runtimes from Linux stale-daemon cleanup even when
  a separate preserved-owner registry exists, unless the current daemon already
  owns the exact same runtime key.
- Fix the terminal embed cursor-cell sampler by defining its transparent-color
  helper inside the xterm.js runtime script.

## 2.6.57

- Keep the xterm.js focused block cursor blink-off state on the prompt-row
  background by styling the native block-dim cursor from the sampled xterm cell.
- Refresh the cursor-cell background after restored terminal mount as well as
  render/write callbacks, with bounded retries while xterm finishes painting.

## 2.6.56

- Refresh the xterm cursor-cell background after xterm render/write events so
  the native cursor inherits settled prompt-row paint instead of an early
  transparent sample.

## 2.6.55

- Preserve Codex prompt-row background under xterm.js outline/off cursor states
  by sampling the cursor cell background from xterm buffer state instead of
  letting a transparent cursor reveal the terminal theme background.
- Expose the sampled cursor-cell background in app-control terminal snapshots
  so one-cell cursor paint regressions can be proved without overlays.
- Document the cursor-cell source-of-truth rule in `docs/xterm.md`.

## 2.6.54

- Persist explicit `Live Sessions` drag order through the daemon, and restore
  rows in the saved order instead of reversing them during restart recovery.
- Keep focusing/switching live sessions from silently promoting the focused row
  to the top, so user-arranged live rows stay stable across normal work.

## 2.6.53

- Put control-only synchronized terminal repaint bursts back under the xterm
  frame budget, including sub-256 byte Codex repaint chunks that previously
  bypassed batching and overheated the foreground GUI/WebKit render loop.
- Throttle per-render `main_surface` trace writes and repeated
  `forward_protocol_only_output` trace events so observability cannot become
  its own foreground CPU incident while a terminal is actively repainting.

## 2.6.52

- Promote pending sidebar drags from the global pointer stream, so dragging the
  first live-session row downward still starts even if the pointer leaves the
  source row before the row-local 6px threshold fires.

## 2.6.51

- Fix live-session sidebar dragging when the same session is visible in both
  Live Sessions and its CWD tree entry; duplicate drag sources are now collapsed
  before reorder planning.
- Reduce foreground CPU during sidebar dragging by ignoring unchanged hover
  targets instead of recording telemetry and refreshing tree debug state on
  every pointer tick.
- Allow dragging from the session title text itself, so the first live-session
  row can be moved down with the same hit target as lower rows.

## 2.6.50

- Suppress frontend xterm.js OSC color-query replies for palette/default-color
  probes so terminal protocol responses cannot echo into cooked shell prompts
  as visible `rgb:` text.
- Answer OSC 4 palette queries in the daemon protocol filter and keep palette
  set sequences intact for xterm.js, preventing split palette traffic from
  corrupting normal shell output.
- Strip legacy visible `rgb:` protocol-reply pollution from retained terminal
  replay payloads before writing them into xterm.js.
- Expose suppressed terminal-protocol response diagnostics in app-control timing
  snapshots.

## 2.6.49

- Keep active terminal input enabled when app-control detects a slow visible
  write budget; slow write cadence is now reported as `performance_problem`
  instead of being mixed into terminal geometry/liveness truth.
- Keep Codex live-session busy icons driven by mounted xterm activity even when
  hot TUI frames are intentionally not copied into sidebar summaries.
- Ignore stale prompt-follow scrollback locks when xterm's measured viewport is
  already at the live buffer bottom.

## 2.6.48

- Make remote-resume retained-history surfaces promote to `daemon_pty` only
  when Rust's terminal readiness policy explicitly opens input, preventing
  direct pointer/focus events from turning a replayed screen into a fake live
  terminal.
- Expose `rust_input_gate_open` and retained-replay promotion diagnostics in
  app-control terminal host snapshots.

## 2.6.47

- Allow Live Sessions rows to be reordered by drag/drop, with the daemon-side
  live-session order as the source of truth.
- Add a regression guard that rejects retained-history terminal replay when it
  is still input-enabled, so app-control gates input until the real PTY surface
  is current.
- Keep remote-resume xterm hosts visible during recovery and make app-control
  reject mounted terminal hosts that are transparent.
- Make direct-install state loading prefer the coherent newest executable when
  mixed old/new state fields are present, and keep exact `yggterm-headless
  --version` probes from re-execing into another version.

## 2.6.46

- Add modal-backed deletion to Startpage recent-session cards, including a bin
  icon next to summary edit and right-click context menu access from the card.
- Treat transparent terminal focus-capture layers as non-obstructing in
  app-control paint hit-tests, so healthy xterm DOM rows are not reported as
  invisible just because the click-capture layer is topmost.
- Make manual terminal redraw force prompt-follow recovery back to the cursor
  row, covering stale viewport states where the public xterm viewport and the
  visible DOM scroll position disagree.
- Stop rename-input focus retries from repeatedly reselecting the whole title
  after the user has moved the caret or started editing.
- Show a persistent "Closing Terminals" progress notification while bulk live
  closes are still running.

## 2.6.43

- Expose DOM row/cursor paint hit-test diagnostics in the default basic
  app-control snapshot, not only in the full DOM path, so live smoke tests can
  catch rows-present-but-not-painted failures without opting into expensive
  snapshots.

## 2.6.42

- Keep retained xterm hosts in the normal paint tree with light layout
  containment instead of strict/offscreen compositor isolation, so switching
  sessions cannot leave daemon-backed DOM rows mounted but visually blank.
- Add app-control DOM paint hit-test telemetry for xterm row and cursor samples,
  and reject terminal-ready states where buffered/DOM text exists but the row
  paint is not topmost at the visible text point.
- Update the Dioxus 0.7 lockline to 0.7.9 for the desktop shell stack.

## 2.6.41

- Make prompt-follow recovery use an effective xterm viewport that cross-checks
  the DOM viewport scroll position against xterm's public `viewportY`, avoiding
  false retained-fault remounts when WebKit leaves the public viewport counter
  stale while the DOM renderer is already scrolled to the prompt.
- Expose public, visual, effective, and source viewport diagnostics in
  app-control so future scrollback/prompt-follow splits are visible without a
  switching pass.

## 2.6.40

- Treat retained rehydrate daemon-readiness as a first-class terminal recovery
  gate, so the retained-fault watchdog defers instead of remounting while the
  current daemon socket is still becoming reachable after hot update or GUI
  restart.
- Add terminal telemetry for retained-fault watchdog deferrals caused by
  daemon-readiness waits, making startup socket races distinguishable from real
  blank xterm surfaces.

## 2.6.39

- Gate retained remote terminal rehydrate on the current daemon endpoint
  becoming reachable before replaying a preserved PTY snapshot. This removes
  the pre-ready path where initial retained reads failed, the 5-second watchdog
  remounted xterm, and the terminal only became correct after a delayed recovery
  pass.
- Add terminal telemetry for retained-rehydrate daemon readiness waits and
  failures so startup endpoint races are visible in
  `~/.yggterm/telemetry/terminal.sqlite3`.

## 2.6.38

- Stop retained-fault recovery from reopening a remote terminal immediately
  after host-health has already marked it ready. Transient blank/retained
  samples inside the settle grace are now telemetry, not another xterm remount,
  which removes the startup retry storm and the associated CPU spike.

## 2.6.37

- Add durable telemetry for renderer-health splits where xterm has buffered text
  but the mounted surface reports blank or low-contrast pixels, so future
  canvas/DOM visibility regressions leave a queryable incident instead of
  relying on screenshots alone.

## 2.6.36

- Disable xterm canvas as the default Wayland renderer. Canvas remains an
  explicit diagnostic opt-in, while release builds use DOM rows by default so
  screenshot proof and visible terminal text share the same path.
- Add app-control coverage for canvas terminals with buffered text and a
  low-contrast foreground/background contract.

## 2.6.35

- Stop retained-fault recovery from promoting non-prompt terminal snapshots to
  an interactive remote xterm. Those snapshots are now telemetry/debug evidence
  only; the live PTY stream must prove prompt-ready input before Yggterm clears
  recovery or enables typing.
- Add app-control and terminal telemetry coverage for session/host identity
  mismatches and retained-recovery watchdog remounts, so a selected session can
  no longer silently point at another xterm host.

## 2.6.34

- Stop retained-history replay from overwriting a freshly mounted remote xterm
  after the terminal has already staged scrollback. App-control now rejects an
  input-enabled remote terminal whose final content source is
  `daemon_retained_history_screen_snapshot`; retained history remains a
  scrollback seed, not the interactive terminal truth.

## 2.6.33

- Preserve reachable prior hot-update PTY owners during the next handoff even
  when the current daemon no longer has their live rows. Handoff now writes only
  runtimes the outgoing daemon directly owns, recovers kept/update-restored rows
  from reachable owner snapshots when a prior registry was truncated, and keeps
  terminal reads off the saved-session mismatch probe hot loop.

## 2.6.32

- Restore missing live-session rows from the hot-update preserved PTY owner
  before filtering runtime truth. A kept session that is still owned by an
  older daemon now remains a live terminal target after GUI/daemon replacement
  instead of degrading into a blank saved-session preview.

## 2.6.31

- Stop treating overlapping app-control xterm samples as one ordered transcript.
  A wrapped Codex prompt sampled through `text_tail` now keeps the remote
  terminal ready instead of re-entering recovery and resume-notification churn.
- Do not force xterm prompt-follow scrolling on each typed byte when the cursor
  is already visible. This removes the one-line flicker seen while typing into
  long wrapped Codex prompts.

## 2.6.30

- Keep legacy remote cwd bookmark labels aligned with the repaired cwd path.
  A stale generated bookmark renamed to `git/samplers` now projects as
  `/home/user/git/samplers` without duplicating the renamed path segments into
  a `git/git/samplers` row.

## 2.6.29

- Treat remote workspace folder renames as cwd bookmark moves. A folder created
  under `practice:/home/user` and renamed to `git/samplers` now resolves to
  `/home/user/git/samplers`, and Startpage `New Codex Session` / `New
  Terminal` launch from that selected remote cwd instead of falling back to the
  parent `/home/user`.

## 2.6.28

- Hide the synthetic `/__remote_folder__` storage root from the visible local
  sidebar while still using its saved rows as the remote cwd bookmark source.
  Remote `Add Folder` bookmarks now project only under their machine tree.

## 2.6.27

- Make saved remote cwd bookmarks a separate sidebar projection input instead
  of deriving them from currently expanded local rows. `Add Folder` on a remote
  folder such as `practice:/home/user` now makes the saved folder visible under
  that remote machine tree, including after restart, without leaking the
  synthetic `/__remote_folder__/...` storage path into the local tree.
- Add app-control coverage for the selected-row `folder` start action so the
  remote Add Folder path can be smoke-tested without desktop-wide pointer
  automation.

## 2.6.26

- Keep preserved terminal-owner entries during daemon startup even when the
  registry was written for the previous patch. The daemon now restores persisted
  live-session truth first, prunes only keys no longer represented by live
  metadata, then retargets the surviving registry to the current version. This
  prevents a fresh direct-install launch from wiping the handoff map and
  spawning duplicate `ssh ... codex resume` processes.
- Route `yggterm-headless server app launch` through the active GUI companion
  instead of failing after advertising the command in help, so live update
  harnesses can use the app-owned relaunch path rather than ad hoc shell
  backgrounding.

## 2.6.25

- Harden direct-install hot update against chained stale daemons: handoff now
  retargets every represented live runtime key to the current outgoing owner
  daemon, so the replacement daemon does not select an older sidecar directly
  and spawn duplicate remote Codex resumes.
- Treat temporary update-restored sessions as session-survival protected during
  preserved-owner validation. Saved-session mismatch heuristics can keep
  recovery visible, but they no longer remove the preserved owner or replace the
  PTY before handoff verification.

## 2.6.24

- Share the retained-scrollback replay selection rule between preserved-owner
  hot-update rehydrate and daemon-retained xterm replay, closing the split path
  that allowed short current-screen reads to collapse restored scrollback after
  a later startup pass.
- Document and expose the settled app-control `open` command as the required
  smoke-test path for switching live sessions without desktop pointer
  automation.
- Restore end-user close semantics for live terminals: clicking close
  terminates the selected runtime even when it is marked Keep Alive; Keep Alive
  is only the GUI-close/update preservation contract.
- Project saved remote cwd folders back into their owning machine tree, so
  `Add Folder` on a remote folder such as `practice:/home/user` creates a visible
  remote cwd bookmark instead of disappearing or leaking as a local synthetic
  row.

## 2.6.23

- Finish the retained scrollback repair for preserved-owner hot updates. The
  collapsed-scrollback rehydrate path now builds the same history-plus-current
  screen replay as the daemon-retained mount path, and short initial-read
  refreshes can no longer overwrite the restored scrollback immediately after
  replay.

## 2.6.22

- Preserve retained xterm scrollback when a cursor-addressed daemon snapshot
  needs a safer visible-screen replay. The GUI now seeds plain retained PTY
  history as scrollback, clears only the visible screen, then writes the current
  daemon screen snapshot instead of replacing all history with a 25-line screen.
- Allow active-terminal wheel scrolling while keyboard input remains gated, so
  a readable retained/recovering terminal can still move through existing
  scrollback without weakening paste or typed-input readiness.

## 2.6.21

- Make ordinary close/remove of an explicitly kept live session a viewport
  detach only. Kept sessions no longer call remote Codex shutdown, terminal
  runtime removal, preserved-owner removal, or live-row metadata removal through
  the normal close path.

## 2.6.20

- Repair the keep-alive hot-update adoption path that 2.6.19 still missed:
  before startup prewarm or focus can spawn a fresh remote resume command for a
  kept remote runtime, the daemon now scans reachable old owners, records the
  preserved owner, and routes terminal I/O there.
- Keep preserved keep-alive owners attached even when their early snapshot looks
  saved-session mismatched. That mismatch is recovery evidence, not permission
  to detach a still-running work session.

## 2.6.19

- Preserve explicit keep-alive remote runtimes when early resume output looks
  stale or mismatched. The daemon now treats that as a recovery/input-gating
  signal instead of permission to restart the transport under the same session
  label.
- Hide the mounted xterm host during remote-resume recovery until the surface is
  current or failed, preventing stale retained DOM/xterm text from flashing on
  startup while keeping the host mounted for layout and probes.

## 2.6.18

- Sort scoped local Startpage recent work by the source Codex JSONL mtime, not
  by sidebar/tree order. Local `/home/user` now surfaces guihost's actual latest
  local sessions while still excluding remote sessions from matching cwd text.

## 2.6.17

- Finish the local Startpage scope fix by using the full sidebar session tree
  for Startpage recent work. Collapsed local folders now still show their local
  sessions while continuing to exclude remote sessions with the same cwd.

## 2.6.16

- Keep local Startpage recent work scoped to local sessions. A selected local
  cwd no longer pulls in `dev`, `practice`, or other remote sessions just
  because they share the same cwd string.
- Treat daemon PTY output without a current prompt row as readable but not
  input-ready. App-control now rejects input-enabled remote surfaces when xterm
  only has retained/current output and no prompt-ready row.
- Refresh the local Yggterm-managed Codex CLI on explicit local session launch,
  so stale managed binaries do not surface Codex's own interactive update
  prompt inside the terminal.

## 2.6.15

- Tighten terminal scroll probe truth. `movement_expected` now reflects whether
  the mounted xterm viewport can actually move, and `scroll_probe_moved` only
  passes when `viewport_y` or DOM `viewport_scroll_top` changes. Wheel events,
  scroll event counters, and live output text churn remain diagnostic signals,
  not proof that scrollback moved.

## 2.6.14

- Make hot-restart fleet cleanup reject empty duplicate-runtime coverage. A
  stale daemon may only be retired as a duplicate when the current daemon
  explicitly owns every runtime key being guarded; an empty `covered_runtime_keys`
  set is not proof that session shutdown is safe.

## 2.6.13

- Treat wrapped Codex prompt input as a prompt-ready xterm surface. Long user
  prompts can wrap across continuation rows before the Codex footer; app-control
  now accepts that live PTY state instead of leaving resume notifications and
  input/scroll gates in a false recovering state.

## 2.6.12

- Recover retained remote sessions that mount as an empty xterm after a hot
  restart without waiting for incidental PTY output. Retained-fault bootstraps
  can now rehydrate from daemon-retained terminal truth even before the new GUI
  has rebuilt local ready-path history, and explicit empty-surface faults choose
  retained snapshot recovery.

## 2.6.11

- Prevent retained scrollback recovery from being overwritten by the blank-host
  current-screen fallback. Retained replay now marks the terminal surface as
  staged/connected and emits host-health so readiness can be verified through
  the normal xterm probe path.

## 2.6.10

- Restore retained remote scrollback after a ready-history remount collapses the
  active xterm buffer. Yggterm now treats prompt-only, empty, stale, or
  no-current-input-row retained surfaces as daemon-retained PTY replay recovery
  targets instead of letting stale ready history suppress recovery.
- Move retained replay decisions into `terminal_retained_replay_policy.rs` so
  shell orchestration executes one policy rather than growing separate replay
  gates.

## 2.6.9

- Restore strict PTY byte fidelity in the xterm write path. Rust and JavaScript
  write-frame helpers now batch only flush timing; they no longer collapse,
  trim, or rewrite synchronized Codex repaint frames that xterm.js must parse in
  order.
- Disable active recovery PTY snapshots as an authoritative terminal replay
  source. They remain observability evidence, not a replacement terminal truth.

## 2.6.8

- Preserve manually named session titles from generated-copy churn. Remote
  title upserts now keep existing `manual` titles unless the incoming update is
  also manual, and the fallback detector rejects low-signal generated titles
  such as `While Those Are Generating Can` and `Current Status Live ...`.

## 2.6.7

- Stop no-op ResizeObserver events from scheduling repeated prompt-follow
  scroll work. The xterm mount now follows the prompt only after an actual grid
  or row-fit change, and coalesces delayed follow-up callbacks so a quiet
  retained terminal cannot flicker or burn CPU from resize churn alone.

## 2.6.6

- Fix stale daemon cleanup during hot update. Duplicate old PTY owners are now
  pruned with a local-only runtime-drop request instead of the user-facing
  close-session path, so cleanup does not try to terminate the remote Codex
  session and leave stale daemons protected forever.
- Put a hard budget on retained terminal remount recovery. If a retained xterm
  surface stays blank after controlled remount attempts, Yggterm records an
  observable terminal failure instead of spinning the render loop and burning
  CPU.

## 2.6.5

- Keep daemon-owned remote Codex runtimes tied to the terminal appearance that
  requested them. Yggterm now refuses to bridge into an existing runtime whose
  launch command advertises the wrong dark/light terminal identity, so Codex
  prompt bands do not inherit a stale light theme inside a dark terminal.
- Stop remote scan previews from replacing an existing human/live session title
  with generated copy. Scanned titles may still fill empty or fallback labels,
  but they cannot rename keep-alive sessions such as `samplenotes` or `erome systemd`.

## 2.6.4

- Move the alpha/blur/grain theme experiment out of the stable release path and
  ship a high-opacity, brightness-only theme editor. Alpha, grain, and blur
  settings are pinned off in stable builds so focus changes, hover states, and
  compositor differences cannot make the shell material nondeterministic.
- Accept current daemon screen snapshots for quiet remote Codex restores without
  requiring a manual switch pass, while keeping strict stale-retained replay
  guards for old scrollback.
- Replay the current daemon vt screen on initial attach for full-screen live TUI
  surfaces when the retained raw tail only contains incremental cursor-addressed
  deltas, while preserving real scrollback.
- Batch xterm.js user input through the terminal bridge and expose batch
  telemetry so fast typing, pasted text, and space-at-line-end regressions have
  deterministic app-control evidence.
- Harden KDE desktop identity by setting GTK/GDK process identity before launch
  and making `server app desktop-identity` fail when a pinned live app lacks
  current or rotated app-id trace proof.
- Retire duplicate old daemon PTY owners one runtime key at a time when a mixed
  old daemon owns both duplicated and unique preserved PTYs, and make the
  23-smoke fail on direct multi-daemon runtime ownership.
- Exclude the current daemon socket and its legacy aliases from duplicate-owner
  pruning probes so hot-update cleanup cannot block the daemon on its own
  request loop.
- Rename the Startpage local terminal action to `New Terminal`.

## 2.5.0

- Let native compositor blur show through the transparent shell by lowering the
  full-window material tint and gradient alpha only when the compositor blur
  region is active. The fallback path stays high-alpha for readability on
  backends without live blur.
- Tighten the background-blur smoke so native compositor blur, CSS material
  blur, and high-alpha fallback paths are checked as separate contracts.

## 2.4.56

- Preserve whitespace-only PTY output batches so remote shell prompts advance
  correctly when a user types standalone spaces in the xterm.js viewport.

## 2.4.55

- Update the Dioxus desktop stack to 0.7.9 while preserving Yggterm's
  vendored WebView/runtime patches for protocol probes, early visibility,
  WebKit compatibility, and direct-install desktop behavior.

## 2.4.54

- Retire duplicate or preserved-only stale hot-update daemons without issuing
  session shutdown. The monitor now uses a daemon-retire protocol path, with a
  guarded Linux process fallback for old sidecars whose live runtime keys are
  already owned by the current daemon.

## 2.4.53

- Cool restored remote terminal polling after the resume overlay is dismissed
  and the Yggterm window is unfocused. Preserved hot-update PTY owners should
  no longer be polled on the 220ms interactive cadence while the GUI is in the
  background.

## 2.4.52

- Reject remote Codex daemon PTY output as interactive when it contains an old
  prompt followed by assistant output and the current xterm cursor row is blank.
  Busy daemon output may still render during recovery, but input cannot be
  enabled until the current prompt/input row is visible.

## 2.4.51

- Reject the remaining hot-update restore failure where a remote Codex terminal
  accepted a large daemon PTY scrollback frame as interactive even though the
  cursor/input row was blank. App-control now keeps that state failed instead
  of enabling input on stale retained history.

## 2.4.50

- Stop post-ready daemon retained-snapshot replay from overwriting remote Codex
  xterm surfaces. Remote Codex resume now waits for live PTY/current prompt
  truth instead of replaying cursor-addressed screen snapshots after the prompt
  was already visible.
- Tighten app-control terminal readiness so a remote Codex surface with input
  enabled but a non-prompt cursor row is reported as a problem instead of
  accepted as interactive.

## 2.4.49

- Stop stale retained-scrollback diagnostics from remounting an already clean
  interactive daemon PTY surface. App-control can now report the old diagnostic
  string without starting another retained-fault recovery when the active
  viewport is already ready and input-enabled.

## 2.4.48

- Make the remote-resume clean-ready input gate idempotent. A terminal surface
  that is already marked ready, has no resume notification, and has synced
  local readiness signals no longer re-sends input-enable/state mutations every
  host-health tick, preventing the blank/remount loop seen after hot update.

## 2.4.47

- Treat daemon screen snapshots as authoritative retained terminal state. A
  visible prompt or scrollback in a reused xterm host no longer lets stale rows
  survive below the current Codex TUI after switch-back or hot-update recovery.

## 2.4.46

- Reconcile render-local terminal readiness signals after app-control has
  already accepted a clean daemon PTY surface. This fixes the remaining
  hot-update case where the terminal was visible and clean but Dioxus kept the
  xterm input bridge disabled until another render-side event happened.

## 2.4.45

- Open the input gate immediately when app-control has observed a clean visible
  daemon PTY surface and xterm host-health proves a current prompt. This avoids
  the delayed hot-update recovery state where the terminal looked correct but
  stayed input-disabled until a later retained snapshot/read pass.

## 2.4.44

- Accept daemon PTY Codex scrollback that ends in a real current prompt during
  hot-update recovery even when the prompt is not in the bottom three rows.
  This breaks the input-disabled resume deadlock without accepting sparse
  prompt-only surfaces as ready.

## 2.4.43

- Remove the server-prompt snapshot fallback from the terminal-ready path so
  session metadata can no longer arm input or mask a missing daemon PTY/xterm
  surface during hot update.
- Tighten retained Codex replay recovery so a visible cursor on a blank row is
  not accepted as prompt-ready; Codex replays must prove the current prompt row
  before the surface can settle.

## 2.4.42

- Preserve the full debug form of xterm bootstrap eval failures in the
  terminal incident trace so Dioxus communication errors expose their embedded
  JavaScript parse/runtime reason.
- Add a local syntax gate for the generated xterm bootstrap script by parsing
  it as the same `AsyncFunction("dioxus", body)` shape used by Dioxus desktop.

## 2.4.41

- Keep retained-terminal xterm bootstrap evals alive while their Dioxus host
  node is missing or being replaced. The bridge now waits for the real host
  instead of returning early, so hot-update restores cannot lose their first
  xterm mount before Rust starts reading eval events.
- Trace unexpected JavaScript eval returns separately from channel receive
  closure, exposing real bootstrap syntax/runtime failures in the terminal
  incident trace instead of collapsing them into `EvalError::Finished`.

## 2.4.40

- Start the long-lived xterm.js eval bridge before the awaited daemon
  `ensure` step during remote retained-session recovery. This keeps the
  desktop document channel alive while the daemon prepares the PTY and prevents
  blank hosts that close with `EvalError::Finished` before xterm can mount.
- Harden the xterm bootstrap script against a missing `dioxus` channel global
  so a bootstrap can report a real mount/assets problem instead of aborting
  before telemetry is emitted.

## 2.4.39

- Stop hot-update retained remote terminals from blanking themselves during
  first bootstrap: daemon/server prompt replay and the fast empty-surface
  watchdog now require a recorded xterm surface mount before they can mark a
  recovery ready or remount again.
- Preserve the fast recovery path for genuinely mounted-but-empty retained
  surfaces while giving replacement bootstraps the full startup window, so a
  slow remote `ensure` cannot be interrupted before xterm.js finishes mounting.

## 2.4.38

- Recover blank retained remote terminals from the daemon's live snapshot when
  a hot-updated GUI mounts an empty xterm host but the daemon still owns real
  PTY output. Managed live-session metadata remains barred from replay; the
  recovery source must be a fresh daemon snapshot for the active remote
  runtime.

## 2.4.37

- Stop unsafe cursor-addressed retained Codex frames from silently passing as
  ready when the xterm body is blank: Yggterm now replays an xterm-owned
  switchback snapshot or the daemon's VT screen snapshot, and otherwise keeps
  the retained-scrollback fault visible to app-control instead of accepting a
  prompt-only surface.

## 2.4.36

- Stop retained remote Codex recovery from re-entering the empty-surface
  watchdog loop after xterm has mounted: a real xterm paint now clears the
  fast remount condition, and prompt-ready retained Codex snapshots may render
  after geometry is established even when the idle PTY has not emitted fresh
  post-resize bytes.

## 2.4.35

- Stop retained remote Codex recovery from remounting a live xterm after the
  prompt is already visible: a mounted, geometry-valid prompt row now clears
  the poisoned retry state before the later attach marker arrives, preventing
  duplicate prompt bands, resize churn, and manual switching-pass recovery.

## 2.4.34

- Stop remote Codex saved-session semantic checks from auto-restarting a live
  runtime: explicit failed-resume output can still recover, but missing
  transcript fragments are now an observability signal instead of a kill loop.
- Allow a prompt-ready first Codex frame to render when pre-resize filtering
  would otherwise leave a freshly restored xterm blank after hot update.

## 2.4.33

- Fix fresh live SSH terminals that had a daemon PTY but no mounted xterm
  surface: bootstrap lease replacement now covers `live::` remote terminals,
  app-control reports that absent surface as a terminal fault, and terminal
  open attempts are recorded to the local telemetry SQLite database when
  telemetry is enabled.

## 2.4.32

- Recover blank retained terminals without requiring a manual switching pass:
  empty xterm-surface faults now keep their fault reason on the recovery
  attempt, use a fast retained-surface watchdog, and trigger an immediate
  daemon ensure/read cycle when the runtime already has output but the viewport
  is blank.

## 2.4.31

- Reduce Codex terminal fan load and first-paint fragility: retained/live
  synchronized repaint bursts now collapse to the latest xterm frame while
  preserving real scrollback, long-running status animation cools after the
  initial smooth window, and frame-budgeted repaint output no longer wakes
  remote preview bookkeeping.

## 2.4.30

- Keep idle focused terminals compatible with the low-power write policy:
  app-control now requires a hot input/output/animation signal before flagging
  a visible terminal for using the background write budget.

## 2.4.29

- Keep app-control budget checks aligned with the low-power policy: focused
  active terminals must use the fast write budget, while unfocused visible
  terminals may cool down without being marked as broken.

## 2.4.28

- Treat an unfocused live SSH shell prompt as a healthy visible terminal in
  app-control instead of a retained-session recovery failure.

## 2.4.27

- Arm the stale retained-terminal recovery watchdog even when a prior bootstrap
  lease is still present, so a preserved live terminal cannot remount as a
  blank/new-looking session after GUI relaunch.

## 2.4.26

- Stop the Linux transparent-window blur/shape pass from reapplying on every
  root render; the compositor blur helper now redraws only when it creates or
  changes the blur region.
- Add a hard rearm path for stale retained-terminal recovery attempts so a
  kept live SSH/Codex terminal cannot stay forever in attach-in-flight with no
  mounted xterm after a GUI/server relaunch.

## 2.4.25

- Lower the CPU cost of the external Codex owner wait loop by filtering
  candidate `codex resume` processes before walking `/proc` ancestors and by
  polling at a slower safety interval.

## 2.4.24

- Guard daemon-owned Codex resume against an already-active external
  `codex resume <session>` process so Yggterm waits instead of starting a
  second writer for the same transcript.
- Treat the external-active wait notice as an intentional blocked terminal
  state, not a failed resume that should be restarted in a loop.
- Add regression coverage for external Codex owner detection, Yggterm-owned
  descendant exclusion, and the external-active terminal guard message.

## 2.4.23

- Distinguish saved daemon-owned Codex runtimes from true fresh starts when
  repairing `codex-runtime://<session-id>` launch commands, so a kept saved
  session resumes without turning every fresh daemon runtime into a resume.
- Reject a hot-update preserved owner when its visible PTY output is a fresh
  Codex surface for an existing saved session, then restart that runtime through
  the corrected `codex resume` path instead of preserving the wrong PTY.
- Extend saved-session output mismatch detection to `codex-runtime://...` keys,
  covering the dev-side daemon that owns guihost's remote Codex terminal stream.

## 2.4.22

- Repair restored daemon-owned remote Codex runtime rows so
  `codex-runtime://<session-id>` always relaunches with persistent
  `codex resume` semantics after keep-alive restore or hot update, even if
  stale metadata still says the original action was `start-codex`.
- Strip stale fresh-start metadata from restored Codex runtime rows before the
  daemon resolves the terminal spec, preventing a kept session from appearing
  as a brand-new Codex prompt until close/reopen.

## 2.4.21

- Restart a remote Codex bridge when a restored saved-session runtime has real
  output but that output does not match the requested Codex session after the
  attach grace window, so a keep-alive session cannot settle as a fresh-looking
  Codex prompt until close/reopen.
- Make no-op prompt-follow viewport repairs skip full xterm refresh when the
  terminal is already at the target scroll position, preventing click-to-focus
  from producing short scroll/flicker bursts.

## 2.4.20

- Reject startup hot-update handoff from a stale daemon that only represents a
  partial subset of persisted live sessions, preventing older preserved owners
  from overwriting `server-state.json` and dropping generic SSH terminals such
  as `practice ssh`.
- Treat generic `live::...` SSH sessions as remote runtimes for terminal
  recovery, so keep-alive SSH shells take the same remount/rearm path as
  `remote-session://...` rows instead of reusing stale drawing state.

## 2.4.19

- Re-arm the active xterm.js write budget from terminal input focus and
  input-hot state, fixing Wayland/app-control cases where a selected terminal
  kept the 4000ms background cadence and appeared to drop trailing spaces.
- Extend terminal input probes to treat whitespace-at-end as cursor advancement,
  not visible text, so the smoke harness catches end-of-line space regressions.

## 2.4.18

- Keep terminal paste single-owned by Yggterm's native clipboard bridge so text
  paste cannot be delivered once by xterm.js and again by the app-control paste
  path, while leaving image paste on the existing file-transfer path.
- Tighten active Codex inline-status frame budgets and app-control budget
  diagnostics so sustained "Working" animations remain responsive without
  turning focused terminals into high-latency repaint loops.
- Constrain the theme editor controls inside the modal surface and add smoke
  coverage for the brightness, alpha, and grain dials.

## 2.4.17

- Cool sustained Codex synchronized repaint animations onto the long-running
  animation frame budget, reducing guihost GUI/WebKit CPU while keeping prompt and
  TUI output on the native xterm.js path.

## 2.4.16

- Preserve durable SSH targets and remote machine stubs across update handoff
  snapshot syncs, so a successfully connected zero-session machine such as
  `practice` remains in the sidebar after restart instead of being treated as
  transient live-row state.

## 2.4.15

- Keep Codex synchronized-output row repaints on the frame-budgeted xterm.js
  path even when they contain cursor-addressed row clears, fixing the active
  typing latency/resource spike that still slipped through 2.4.14.

## 2.4.14

- Require SSH Connect to verify or bootstrap the remote Yggterm binary before
  creating/focusing a live terminal, so a missing `~/.yggterm/bin/yggterm` on
  targets such as `practice` reports a real connection failure instead of a
  false success plus disappearing sidebar entry.
- Keep bulk Codex repaint batches on the async xterm.js write path after
  coalescing, reducing focused GUI/WebKit latency spikes without adding a
  Yggterm-owned terminal overlay.

## 2.4.13

- Coalesce repeated Codex synchronized-output repaint frames before they reach
  xterm.js, and cool sustained inline-status animation budgets after the first
  few seconds so active “Working” prompts stay native but stop pegging guihost's
  GUI/WebKit CPU.

## 2.4.12

- Repair remote terminal geometry after update/restart by verifying the kernel
  PTY size before accepting same-size resize no-ops, and hold remote SSH resume
  launch until the xterm viewport resize has time to reach the PTY.

## 2.4.11

- Cool active terminal write/read budgets when the Yggterm window is unfocused,
  so Codex inline-status animations do not keep WebKit hot in the background
  while preserving the focused xterm-native animation path.

## 2.4.10

- Add KDE/KWin's Wayland `org_kde_kwin_blur_manager` fallback for native
  compositor blur on Plasma sessions that do not advertise the newer
  `ext-background-effect-v1` protocol.

## 2.4.9

- Add native KDE/Wayland `ext-background-effect-v1` blur regions for transparent shell windows, exposing compositor blur truth through app-control while keeping CSS material blur limited to in-window chrome.

## 2.4.8

- Split CSS material blur from actual compositor live blur in app-control truth, and use a no-filter material fallback for transparent Linux shells so KDE/Wayland cannot degrade into unstable alpha-only chrome or burn CPU on full-window CSS blur.

## 2.4.7

- Make active Codex inline-status reads obey the same xterm frame budget used for writes, reducing WebKit wakeups during long “Working” animations while keeping the terminal on the PTY/xterm path.

## 2.4.6

- Stop the terminal input-policy effect from rebuilding broad shell snapshots and rereading `session-titles.db` on every render tick, fixing the guihost 2.4.5 GUI main-thread CPU loop while preserving hot-update daemon PTYs.

## 2.4.5

- Lower the default active Codex inline-status animation cadence to a 10 FPS xterm-native budget, keeping the “Working” line responsive without driving WebKit CPU continuously during long tasks.

## 2.4.4

- Restore retained remote terminal readiness when a clean daemon PTY surface is visible but unfocused, preventing stale recovery state from remounting Codex sessions and collapsing the viewport during session switches.

## 2.4.3

- Make startup hot-update authorization prefer persisted live-session runtime keys over stale preserved-owner registry entries, so a stale handoff cache cannot cause the new daemon to re-resume and interrupt live Codex PTYs.


## 2.4.2

- Keep retained live xterm bridges mounted across session switches while pausing hidden reads, preventing switch-back from resetting xterm and collapsing scrollback.
- Strengthen the remote switch smoke so `base_y` and retained terminal text cannot collapse after switching away and back.

## 2.4.1

- Recover stale xterm canvas layers after active live-session switches with a bounded xterm-native activation repaint, and add smoke coverage for history-backed blank upper canvases.
- Add theme alpha as a first-class Yggui theme scalar, wire brightness/alpha/grain through app-control, and harden the theme editor smoke against no-op controls and bright modal wash.
- Make autohidden titlebar reveal use integrated translucent chrome with blur and no content shift, with smoke assertions for background, gradient, blur, and terminal-grid stability.
- Move Ghostty/backend and yggterm-headless panic-management notes into durable docs and remove the duplicate `agent_docs/` source.

## 2.4.0

- Blend the autohidden titlebar with the same shell chrome background/gradient as the visible titlebar while keeping hover reveal from resizing the terminal grid.
- Deduplicate live-session close confirmation rows when the same runtime is also projected under a cwd group.
- Harden Codex session title/summary generation so malformed labels such as quoted bad generated titles and tiny summary fragments are rejected before they reach the sidebar.
- Extend `yggterm-headless server sessions regenerate-copy` to refresh local plus app-discovered remote Codex session copy, support remote-only `--skip-local` release-gate runs, and reset remote summary timelines when requested.
- Keep remote `regenerate-copy` non-force retries cached so release smokes do not re-run every remote precis/summary generation job after a successful reset pass.
- Keep daemon-owned live runtimes durable while limiting fresh GUI xterm retention to the active terminal or already-mounted render state, fixing the 23-session restore case where daemon truth existed but the active xterm host was not mounted yet.
- Disable SSH ControlMaster multiplexing for new Yggterm remote PTYs so closing smoke/test sessions cannot interact with an unrelated user SSH master.
- Treat connected daemon-PTY output as a valid visible terminal surface even when Codex is busy and no prompt row is visible, preventing false resume overlays on readable retained sessions.
- Make the 23-smoke heavy-TUI detector accept real `codex-session-tui` Browser/Preview frames while rejecting command-echo-only false positives.
- Gate Linux-only Dioxus DMA-BUF workaround code and Unix process-extension imports behind the correct cfgs, and prevent the release workflow from publishing partial assets when any package leg fails.
- Document the 23-smoke release gate, including resource budgets, terminal quirks, restore checks, and title/summary quality checks.

## 2.2.66

- Treat a running same-version daemon whose Linux `/proc/<pid>/exe` target is reported as the active install path plus ` (deleted)` as current, preventing remote helper reinstall from spinning on false stale-daemon detection.
- Keep stale-daemon lifecycle detection in trace evidence instead of warning into terminal-attached helper commands.
- Add regression coverage for deleted-path same-version daemon detection in both app and daemon cleanup paths.
- Use the short UUID fallback, not a generic `Codex Session` label, when remote scanned sessions still have no meaningful generated copy.

## 2.2.65

- Derive remote stored-session sidebar labels from cached summaries or recent transcript context before falling back to a generic `Codex Session` label.
- Keep app-control synthesized remote rows on the same generated-title path as the visible sidebar rows.
- Add regression coverage for summary/recent-context title fallback after generic remote labels are rejected.

## 2.2.64

- Treat generic `Yggterm Codex` / `Yggterm Shell` sidebar labels as generated fallbacks, so generated remote titles from `session-titles.db` can replace them instead of being blocked as if they were user-authored names.
- Add regression coverage for replacing generic remote Codex rows with generated titles.

## 2.2.63

- Keep passive title/summary/precis generation bounded per session instead of globally suspending all background copy work after one no-context or failed transcript.
- Add regression coverage so passive copy failures stay on the per-session retry path and cannot disable the scheduler.

## 2.2.62

- Treat wrapped `Error: connecting to .../server-*.sock` output from stale remote Yggterm daemons as terminal transport failure, not meaningful Codex output.
- Extend remote Codex hot-update recovery so rejected preserved-owner surfaces, including stale socket errors and generic title-card output, cannot linger as progress and trigger one controlled force-remote restart after the hard-fail window.
- Add regression coverage for the guihost stale-socket Codex surface and rejected preserved-owner restart decision.

## 2.2.61

- Treat remote Codex prompt-only hot-update surfaces as recovery failures, not ready terminals, and perform one controlled force-remote restart after the hard-fail window instead of lingering on a sparse prompt.
- Keep full-screen cursor-home terminal frames on the frame-budgeted xterm path while preserving the faster Codex inline status animation path.
- Add regression coverage for prompt-only Codex handoffs, attach confirmation, hard-fail restart decisions, and full-screen frame budgeting.

## 2.2.60

- Make `server sessions ... --help` non-mutating for both the GUI launcher CLI and `yggterm-headless`, so asking for title/summary bookkeeping help cannot accidentally run a regeneration pass.
- Add CLI regression coverage for the sessions help path that slipped during guihost bookkeeping validation.

## 2.2.59

- Let the hot-restart monitor retire a stale duplicate daemon when an expected-version daemon already owns the same terminal runtime keys, preserving the sessions without keeping an obsolete sidecar alive forever.
- Report owned terminal runtime counts/keys in monitor JSON and add regression coverage for the duplicate-owner cleanup decision.

## 2.2.58

- Keep raw xterm protocol input separate from user-input readiness in app-control: a busy remote Codex PTY with visible daemon output but no focused prompt now settles as visible, not as an input-enabled terminal problem.
- Add regression coverage for the guihost post-update busy-output state where the raw xterm bridge is open while the user prompt is not ready.

## 2.2.57

- Route app-control session removal through the same live-session close fallback contract as the sidebar close affordance, so active close returns to validated viewport history and background close leaves the viewport unchanged under automation too.
- Add regression coverage for the app-control live-close path that the guihost proof harness uses.

## 2.2.56

- Accept current daemon-owned remote PTY output as a visible live terminal even when Codex is still busy and no prompt row is present yet, avoiding a false stale-retained recovery gate after hot update.
- Add a regression fixture for the guihost busy-Codex resume state: real daemon PTY bytes, input still gated, no current prompt row, and a stale resume notification.

## 2.2.55

- Define and enforce live-session close navigation: active close now falls back through validated viewport history, background close leaves the viewport alone, and closed paths are pruned so chained closes cannot return to dead sessions.
- Stop the daemon from choosing an arbitrary replacement active session after runtime removal; the GUI now makes any close-time focus choice explicitly from viewport history.
- Pump bounded passive title/summary generation from the GUI background loop so missing session copy can converge after startup/snapshots without a manual row click.
- Remove the `Connect SSH` action from Startpage and document Startpage as a recent/scoped local work surface.

## 2.2.54

- Settle focused restored xterm cursors through a throttled prompt-follow repaint even when the active input-policy update is otherwise unchanged, so the cursor does not stay on an old row until the first typed byte.
- Expose and smoke-check the input-policy no-op prompt-follow counter for Codex prompt layouts, making the cursor-settle path observable before publishing.
- Strip and classify internal stale-daemon startup warnings as terminal transport noise, preventing version-handoff diagnostics from appearing in the active PTY after update.
- Bound the no-op cursor-settle repair per mounted terminal and make the read-only latency smoke fail if it keeps repainting while no terminal writes are happening, preserving the fan/idle budget.

## 2.2.51

- Treat stale remote-runtime hot-update failures as preserved-owner fallback, so a retryable bridge/update error cannot stall the active Codex PTY before attachment.
- Classify leaked hot-update bridge errors as terminal transport output in app-control, making the 2.2.50 guihost failure release-blocking instead of passable as retained text.
- Reject same-version daemons that are running from deleted or non-current executables during mutating recovery, and keep CLI JSON output parseable by sending recovery logs to stderr.
- Add `docs/protocol.md` with the hot-update/session-preservation contract and mark active PTY loss during update as a protocol violation.

## 2.2.50

- Restore visible autohide titlebar chrome on hover while preserving the terminal grid height, so hovering the hidden titlebar no longer triggers terminal resize churn.
- Add the canonical session identity/title/summary contract in `docs/sessions.md`, including UUID fallback rules and timeline-style summary history.
- Persist summary timelines, expose a headless `server sessions regenerate-copy` pipeline, and enable budgeted passive copy generation by default so new Codex sessions converge away from generic or short-UUID titles.
- Show long UUIDs and pencil edit actions on Startpage session cards, and render titlebar summaries as a selectable timeline.
- Stop terminal pointer-release focus repair from forcing prompt-follow scroll, avoiding the click-induced viewport flicker seen on guihost.

## 2.2.49

- Treat app-control open as a foreground terminal intent after an app-control background/cooling pass, so switch-back smokes cannot leave the target terminal in a cooled blank state.
- Add regression coverage for the exact background-then-open path that hid a live htop TUI during guihost proof.

## 2.2.48

- Keep not-yet-measured and inactive alternate-screen TUI frames on the xterm.js path when the low-power TUI renderer is disabled, fixing blank htop/top startup and switch-back surfaces without adding an overlay renderer.
- Tighten the terminal bridge smoke assertion so disabled low-power TUI mode cannot still drop offscreen frame-like PTY bytes.

## 2.2.47

- Force one xterm renderer refresh when the first observed terminal visual state is an alternate-screen TUI or hidden-cursor TUI, preventing htop/top from existing in xterm's buffer while WebKit's canvas remains blank until a manual redraw.
- Add regression coverage for the first alternate-screen TUI paint path that slipped through the prior smoke pass.

## 2.2.46

- Keep xterm scroll anchoring and titlebar auto-hide on the xterm viewport contract, so titlebar reveal and small resizes no longer force terminal grid remounts or throw the viewport into stale scrollback.
- Preserve remote Codex session identity when daemon-owned live sessions close, promoting synthetic runtime paths back to real Codex transcript ids so sidebar rows, shutdown, rename, and summary truth stay durable.
- Replace short UUID-style sidebar fallbacks with cwd/kind-derived labels, and make manual title plus summary edits write through the same durable title store.
- Add startpage/titlebar/context actions for session title and summary edits, plus a startpage entry point for creating scoped folders.
- Add a YggUI scroll controller over xterm.js viewport APIs for page/top/bottom navigation while keeping terminal text, cursor, prompt, and redraw owned by xterm.js.
- Extend app-control and smoke coverage for retained replay, scroll controller state, prompt-ready unsafe-skip diagnostics, and manual copy-edit entry points.

## 2.2.45

- Treat prompt-ready retained xterm surfaces as live PTY truth when a large cursor-addressed snapshot is intentionally skipped after resize, so app-control does not gate input or trigger recovery on a usable Codex prompt.
- Expose retained-replay unsafe-skip diagnostics in app-control state for resize and scrollback smoke coverage.

## 2.2.44

- Keep background managed-Codex refresh probe-only by default, so live terminal recovery and remote scans cannot spawn `npm install @latest` and blow the fan/CPU budget. Unattended background installs now require `YGGTERM_MANAGED_CLI_BACKGROUND_INSTALL=1`.

## 2.2.43

- Sync daemon terminal identity from the effective xterm theme before warm-start and initial restore, so a light Yggterm shell using a dark terminal theme launches remote Codex with dark `YGGTERM_TERMINAL_APPEARANCE`/`COLORFGBG` instead of producing low-contrast prompt bands.
- Let app-control terminal focus use the active xterm write budget even when Wayland refuses native window focus, keeping terminal readiness smokes from conflating compositor focus with terminal interactivity.

## 2.2.42

- Require direct PTY ownership before retiring an older hot-update daemon; preserved/runtime-known keys no longer count as proof that the updated daemon has adopted the session.
- Tighten duplicate-owner tests so cleanup cannot kill a preserved owner while the current daemon only has metadata for that runtime.

## 2.2.41

- Retire stale hot-update daemons when the current daemon already owns the same live runtime keys, preventing duplicate daemons from re-registering themselves as preserved owners after `hot-restart --all`.
- Tighten cleanup coverage for preserved-owner registries so session survival does not become a second source of runtime truth once the updated daemon has taken over.

## 2.2.40

- Seed retained remote Codex scrollback for the restored active terminal during startup prewarm, while keeping background prewarm on the lighter latency path.
- Add prewarm coverage for the active-versus-background remote snapshot contract so a prompt-only restored viewport cannot be mistaken for a ready terminal after hot update.

## 2.2.39

- Cool active terminal read/write cadence when the Yggterm window is unfocused, while keeping remote resume on the fast path only until the restore surface is connected.
- Make xterm write-budget observability reflect document focus so an unfocused visible terminal no longer masquerades as an active 160 ms render budget.

## 2.2.38

- Treat terminal stream cursor rewind as a runtime restart boundary: the daemon replays initial chunks when a client cursor belongs to a previous runtime, and the GUI clears/remounts the stale xterm host instead of preserving old broken pixels after a forced restart.

## 2.2.37

- Keep remote Codex bridge PTYs in raw input mode while restoring `opost onlcr` output newline processing, so bare-LF Codex/TUI frames do not repaint as diagonal/right-shifted line stacks in xterm.js.
- Normalize captured terminal snapshot emission to CRLF before writing it back through a PTY, matching terminal line-discipline semantics without adding a renderer overlay.

## 2.2.36

- Tighten active-recovery snapshot replay for remote Codex/TUI sessions so compact cursor-addressed full-screen snapshots are rejected before they can repaint old-width line stacks.

## 2.2.35

- Stop the daemon from using its vt100 side-parser snapshot as the initial viewport replay for remote Codex/TUI sessions; xterm now receives retained raw PTY bytes only, and attach-ready is emitted only after the remote helper actually reports it.

## 2.2.34

- Stop titlebar auto-hide reveal from resizing the terminal canvas; the chrome now overlays the top edge instead of adding content padding.
- Disable the lossy low-power TUI overlay/frame-drop path so inactive htop-like TUIs keep flowing through xterm.js rather than returning to a stale screen.
- Reject cursor-addressed multi-row Codex recovery snapshots that can repaint old-width output over a good live xterm surface.

## 2.2.33

- Rearm active keep-alive remote terminals immediately when daemon snapshot truth says the runtime is in recovery/bootstrap, even if the retained xterm host still has an old ready ledger entry.
- Tighten the read-only latency smoke so an active remote terminal with no daemon runtime cannot pass as healthy while stale retained text remains visible.

## 2.2.32

- Mark keep-alive remote sessions whose daemon runtime is missing as recovery/bootstrap targets instead of `Running`, so hot-updated clients remount and recreate the PTY rather than reusing stale retained xterm content.
- Make the shell refuse retained-host reuse for active remote sessions in a recovery launch phase, closing the gap where app-control correctly reported `active_runtime_present=false` but the viewport stayed stuck on old scrollback.

## 2.2.31

- Treat `codex resume ...` continuation text in a remote Codex viewport as an exited runtime, not as an interactive terminal, and restart the daemon-owned PTY instead of accepting the stale surface.
- Stop advertising exited daemon PTYs as live runtime truth, so app-control, preserved-owner handoff, and smoke tests cannot pass while the active terminal process is already gone.
- Tighten the terminal status smoke to reject Codex resume-instruction surfaces and avoid using Ctrl+C as a prompt-clear shortcut on live Codex sessions.

## 2.2.30

- Start forced remote Codex restarts at the mounted xterm geometry and ignore same-size resize nudges, so the hot-update recovery path does not immediately mark fresh restart output as pre-resize.

## 2.2.29

- Recover blank hot-update remote Codex handoffs by treating filtered pre-resize output as non-progress and performing one controlled force-remote restart instead of spinning on an empty xterm.

## 2.2.28

- Stop treating hot-update remote Codex pre-resize PTY scrollback as current terminal truth during preserved-owner handoff, so old-width retained output cannot block the resize/recovery path.
- Make app-control and the read-only latency smoke reject gated remote Codex recovery tails with no current input row, even when user input is already disabled.

## 2.2.27

- Reject input-enabled remote Codex recovery surfaces when the visible tail contains an old prompt followed by assistant output instead of a current input row, and route that state through retained-surface recovery instead of accepting it as interactive.

## 2.2.26

- Treat retained active-recovery PTY prompt-follow snapshots as visible terminal truth after hot update, so stale resume notifications clear only when the mounted xterm surface contains real PTY output and never by blessing stale scrollback.

## 2.2.25

- Reject input-enabled remote Codex PTY scrollback when the cursor row is blank and the latest daemon frame is only terminal control traffic, and remount/recover that surface instead of treating stale scrollback as current prompt truth.

## 2.2.24

- Accept daemon-owned remote Codex PTY scrollback as prompt-ready when xterm exposes visible cursor geometry and real Codex output after a hot-update handoff, even if the cursor row text is empty after replay.

## 2.2.23

- Treat a hot-update retained PTY replay as terminal-ready when app-control proves prompt-followed real PTY output even if the cursor line text is empty after pre-resize replay, so preserved Codex sessions regain input after GUI replacement.

## 2.2.22

- Preserve hot-update Codex viewports when the session owner has not produced post-resize output yet by allowing retained pre-resize PTY bytes only for explicit preserved-owner handoff keys; ordinary resize recovery still waits for post-resize output.

## 2.2.21

- Remount a hot-updated remote terminal only when app-control proves the retained xterm host is mounted but empty, preserving the generic remote attach guard while recovering blank live Codex viewports after a session-preserving GUI/daemon update.

## 2.2.20

- Route terminal right-click through xterm.js into Yggterm's existing terminal context menu, and add app-control/smoke proof for right-click plus middle-click terminal shortcuts.
- Lower the active visible terminal write-frame budget to keep typing and Codex TUI animation responsive while preserving heavy coalescing for background terminals.

## 2.2.19

- Add xterm-owned primary-selection paste: selecting terminal text records a terminal-local primary selection, and middle-click pastes it through xterm.js without touching the clipboard.
- Keep PromptFollow terminals pinned to the live bottom across titlebar auto-hide hover/layout resizes, so chrome nudges cannot leave the viewport at the top of scrollback.

## 2.2.18

- Keep xterm scroll events caused by command output from being classified as user scrollback while input or write flushing is hot, so `/status`-style terminal output stays prompt-following after it renders.

## 2.2.17

- Fence remote Codex restore/replay on post-resize daemon PTY output, so old-width retained TUI separators do not settle as the current xterm screen after resize.

## 2.2.16

- Keep remote Codex visual-reveal recovery gated until post-attach output proves a Codex prompt-ready surface, preventing stale transcript/prose bytes from marking a restarted terminal interactive.

## 2.2.15

- Reject stale active-recovery Codex snapshots unless they prove a real Codex prompt-ready tail, so old transcript/prose text cannot be replayed into a restarted live terminal as if it were the current PTY screen.

## 2.2.14

- Treat daemon-retained replay as post-ready scrollback repair only: a remote session must have a clean observed interactive viewport before retained daemon scrollback can be replayed, preventing stale Codex transcript text from filling the terminal during restart/reconnect.

## 2.2.13

- Block daemon-retained replay while a remote resume notification is still active, preventing stale Codex transcript/prose from painting under the reconnect overlay before the live prompt-ready surface arrives.

## 2.2.12

- Add `LogLevel=ERROR` to Yggterm-owned remote SSH terminal launch commands so OpenSSH control-master close notices such as `Shared connection ... closed.` cannot leak into Codex xterm content when a remote bridge exits or is interrupted.

## 2.2.11

- Keep xterm host-health throttling from suppressing the all-empty retained remote surface sample, so the live mount can remount a blank retained Codex viewport before any app-control state probe observes it.

## 2.2.10

- Let the live terminal mount itself remount a previously-ready retained remote xterm when host-health sees an all-empty active surface, so recovery does not depend on an external app-control state probe.

## 2.2.9

- Remount retained remote xterm surfaces immediately when app-control observes an empty active xterm after update/restart, while keeping the two-sample guard for ambiguous scrollback checks.

## 2.2.8

- After a forced remote restart takes over preserved hot-update sessions, rerun Linux daemon cleanup so older duplicate daemons that only advertise already-owned terminal keys are retired instead of remaining as a second source of runtime truth.

## 2.2.7

- Make forced remote terminal restarts terminate plain `yggterm server remote resume-codex/start-codex <session>` bridge processes on the remote host, so halted keep-alive Codex sessions are actually recreated instead of reattaching to stale cached TUI state.

## 2.2.6

- Answer OSC 10/11 default foreground/background color queries in the daemon PTY path before GUI attach, and strip those terminal-emulator queries from retained output so Codex can render prompt backgrounds from real xterm cell attributes instead of shell overlays.

## 2.2.5

- Make remote bootstrap prefer the active direct-install headless binary from install metadata instead of the caller process's adjacent binary, preventing an older preserved daemon from reinstalling an old helper onto a remote machine during hot update.

## 2.2.4

- Let forced terminal restart recover a remote Codex session from the scanned remote-session row before terminating or recreating the runtime, so a partially migrated live membership does not make a known session unrestartable.

## 2.2.3

- Give forced remote terminal restarts the long daemon response budget so headless control does not time out while the server is safely terminating a remote Codex runtime before recreating it.

## 2.2.2

- Carry terminal appearance into remote-runtime daemon requests so a dark guihost xterm session does not ask a stale remote dev daemon to launch Codex with light `COLORFGBG`/terminal identity, and make remote Codex termination scan versioned daemons before a forced restart.

## 2.2.1

- Refresh daemon-owned remote Codex launch commands when the GUI syncs terminal identity, and add a headless `server terminal restart` path so halted kept sessions can be restarted with the current xterm identity instead of preserving stale `COLORFGBG`/terminal-appearance exports.

## 2.2.0

- Ship the terminal stabilization line: byte-exact app-control terminal sends, app-control-backgrounded low-power terminal budgets, stricter idle CPU/resource probes, and second-display proof for terminal readability, cursor visibility, input, scrollback, resize, and inline status animation smoothness.

## 2.1.250

- Let app-control terminal sends read multiline/control-byte payloads from stdin, and make the idle CPU smoke use that byte-exact path so terminal proof commands cannot be corrupted by shell-quoted carriage returns.
- Accept an app-control-backgrounded TUI sample with no new xterm frames only when the state proves input is disabled, active write budgets are off, xterm counters are flat, the PTY workload is still alive, and CPU is under budget.

## 2.1.249

- Slow the unfocused TUI drop-drain cadence and pause sidebar loading animations while app-control has backgrounded a proof window, keeping background resource samples quiet without changing active terminal behavior.

## 2.1.248

- Make app-control-backgrounded terminal hosts publish the inactive write-budget truth in app-control state, and make the idle CPU smoke fail if a lowered proof window still reports active terminal input or active write budgets.

## 2.1.247

- Treat app-control-backgrounded windows as inactive for terminal read/write budgets and input policy, and cap background multiline read bursts, so lowered smoke windows do not keep consuming active-terminal CPU after launching TUI probes.

## 2.1.246

- Wake the terminal read loop during app-control multiline sends and report write-chunk/read-nudge telemetry in the response, so background terminal probes can distinguish a missing PTY write from a stale mounted xterm surface.

## 2.1.245

- Make daemon terminal writes acknowledge only after the PTY writer thread flushes the bytes, so app-control multiline commands cannot report success while the heredoc terminator is still queued behind the daemon writer.

## 2.1.244

- Pace app-control multiline terminal sends as line writes, avoiding PTY echo backpressure that could leave background heredoc/TUI probes visibly stuck partway through a command despite the send being accepted.

## 2.1.243

- Keep the visible active terminal on active read cadence even when toolkit window-focus truth is stale, preventing selected terminals from degrading to background-FPS output after app-control focus/background transitions.

## 2.1.242

- Give app-control multiline terminal sends a longer bounded fast-read window, so background heredoc/TUI commands do not exhaust the short input-echo burst before real command output and frame-drop telemetry arrive.

## 2.1.241

- Normalize app-control terminal-send newlines to PTY Enter bytes before writing, so multiline heredoc/TUI probes execute after the terminator instead of visibly stopping at the secondary prompt.

## 2.1.240

- Preserve multiline app-control terminal sends as one PTY payload, splitting only around Ctrl-C, so long heredoc/TUI probes cannot report the whole command accepted while the background terminal only receives the first prompt line.

## 2.1.239

- Keep the terminal read loop on the fast input-echo cadence across the first non-empty command echo, so background app-control sends for multiline/TUI commands do not fall back to the slow unfocused poll before real output arrives.

## 2.1.238

- Acknowledge app-control terminal read nudges before reporting daemon-side input writes as complete, making background terminal sends wake the xterm read loop deterministically for resource and latency probes.
- Tighten the Linux idle CPU smoke's background TUI detector to compare low-power frame counters against a per-phase baseline instead of treating stale foreground counters as proof.

## 2.1.237

- Keep active inline terminal status animations on the low-latency read-poll cadence even when toolkit focus is stale, so Codex `Working`-style redraws keep producing smooth xterm flushes.

## 2.1.236

- Wake the mounted xterm read loop after app-control terminal sends, so daemon-side injected input paints promptly instead of waiting on the unfocused idle poll.

## 2.1.235

- Include terminal font family, weight, line-height, and contrast settings in terminal fallback app-control snapshots so readability smokes keep enforcing the viewport typography contract.

## 2.1.234

- Preserve live-session close/keep-alive affordance geometry in terminal fallback app-control snapshots, keeping sidebar contract probes strict even when terminal activity forces the lightweight DOM path.

## 2.1.233

- Keep sidebar row truth available in terminal-focused app-control fallback snapshots, so live-session tree smokes still prove the sidebar contract when full DOM probes time out during terminal activity.

## 2.1.232

- Keep viewport probe typing on the same terminal busy contract as real input, so a foreground command injected through app-control flips the live-session busy row and cannot be hidden by stale idle daemon snapshots.

## 2.1.231

- Tighten terminal typing observability so app-control only reports visible input when the marker is in the viewport or visible cursor line, rejects inactive hosts, and smoke-tests typing from scrollback back to the prompt.

## 2.1.230

- Carry the effective terminal palette identity through daemon terminal-start requests, so fresh local/remote Codex launches export dark `YGGTERM_TERMINAL_APPEARANCE`/`COLORFGBG` when the viewport is dark even if the outer shell is light.

## 2.1.229

- Match Codex launch identity to the effective terminal palette instead of the shell chrome theme, so dark terminal viewports advertise dark `COLORFGBG`/`YGGTERM_TERMINAL_APPEARANCE` even inside the light Yggterm shell.
- Add a canvas-rendered Codex input-line band plus app-control/smoke assertions for its visibility, catching missing prompt contrast before release.

## 2.1.228

- Clear stale remote resume notifications and attach gates once app-control sees clean daemon-owned PTY output, so a hot-updated terminal does not remain visible-but-input-disabled after the overlay disappears.

## 2.1.227

- Strip cursor-addressed internal terminal attach errors that are appended after xterm control sequences in retained daemon snapshots, preserving useful prompt/footer text while removing stale `terminal session not found` replay residue.

## 2.1.226

- Strip wrapped internal SSH attach footers such as bare `Shared connection to ...` fragments from retained/live terminal replay and classify them in app-control/smoke probes, so contaminated Codex surfaces cannot reopen with stale transport lines after hot update.

## 2.1.225

- Hard-clear the xterm screen and scrollback before sanitized retained/live replay when a visible internal transport leak is detected, avoiding stale painted attach errors that survive xterm reset.

## 2.1.224

- Reset a contaminated visible xterm buffer before applying clean live terminal writes, so stale internal attach failures from a prior hot update cannot remain painted after the daemon resumes streaming real output.

## 2.1.223

- Suppress remote resume transport-error batches even after the resume overlay has been dismissed, preventing the live read loop from writing internal attach failures into xterm while input remains gated.

## 2.1.222

- Strip internal retained-replay transport residue even when Codex/xterm rewrites place the error after a bare carriage return, closing the remaining hot-update leak that could keep `terminal session not found` visible and input-gated.

## 2.1.221

- Reject already-visible retained xterm buffers that contain internal attach/SSH transport residue, forcing sanitized daemon replay instead of letting a hot-update restore reopen on `terminal session not found` or `Shared connection ... closed` lines.
- Add CI-focused guards for the retained replay rejection path and KDE Wayland transparent corner profile so these regressions fail before release packaging.

## 2.1.220

- Treat orphaned line-shaped SSH close text as replay-only transport residue during retained daemon-terminal restore, so a previously contaminated hot-update replay cannot keep reopening to `Shared connection ... closed` as the active cursor line.

## 2.1.219

- Strip the paired `Shared connection to ... closed` line from contaminated retained terminal replay even when escape traffic or blank lines separate it from the internal attach error, while keeping ordinary user transcripts with SSH close text intact.

## 2.1.218

- Sanitize retained daemon-terminal replay before script-based restore and direct xterm snapshot writes, preventing hot-update rehydration from showing stale internal `terminal session not found` transport lines in live Codex terminals.

## 2.1.217

- Apply the internal terminal attach-error sanitizer to raw terminal-control payloads too, so retained Codex/xterm replay cannot leak `terminal session not found` lines through the control-forwarding path after hot update.

## 2.1.216

- Strip leaked internal terminal attach errors from live terminal replay, detect tail-position `terminal session not found` transport leaks in app-control/read-only smokes, and keep the surrounding user scrollback intact.
- Restore lightly rounded KDE Wayland window corners by using the transparent Wayland profile, and require final xterm smoke screenshots to run the corner proof.

## 2.1.215

- Retarget stale versioned socket symlink aliases without pinging their old target during daemon startup, preventing a failed update sidecar from slowing or blocking the next hot-update attempt.

## 2.1.214

- Avoid hot-update daemon startup deadlocks when old versioned socket aliases already point at the freshly bound daemon socket, so the updated daemon does not ping itself before its accept loop is running.

## 2.1.213

- Keep Codex inline `Working` animations on the low-latency terminal path across split/color-only rewrite frames, lower the active animation budget to 40ms, and add smoke coverage that fails when app-control sees a hot inline status animation using the slower TUI budget.

## 2.1.212

- Defer Linux legacy-daemon cleanup until after the new daemon has bound its current socket, preventing stale wedged sockets from blocking fresh daemon startup during hot update.

## 2.1.211

- Dispatch accepted Unix daemon clients off the accept loop and collect request outcomes asynchronously, so one partial or wedged GUI connection cannot block ping, status, hot-update, or terminal recovery requests.

## 2.1.210

- Bound partial Unix daemon requests after the readiness poll, so a client that sends incomplete JSON cannot wedge the synchronous accept loop during hot update or app startup recovery.

## 2.1.209

- Refuse stale hot-update handoff target regressions, so an older launcher cannot overwrite a newer session-survival owner registry after the current update has already prepared a newer daemon target.

## 2.1.208

- Treat a stale remote daemon that still owns a Codex runtime as a hot-update owner during remote stdio attach, preserving the PTY first and routing through the current daemon when the handoff becomes available instead of spawning a duplicate failed resume path.

## 2.1.207

- Clear stale remote-disconnect resume notifications when the daemon PTY is visibly showing a real Codex prompt with real scrollback after a retry, so hot-update recovery does not leave an interactive-looking terminal input-gated.

## 2.1.206

- Pause hidden loading-dot animations so retained invisible UI cannot keep WebKit's animation clock hot while the terminal is idle.
- Persist remote generated copy hints asynchronously so daemon status and runtime truth are not blocked by SSH copy-hint writes during hot update.

## 2.1.205

- Add an app-control CSS/Web animation census to state/read-only CPU probes so live fan spikes can distinguish terminal write/render work from compositor animation churn.

## 2.1.204

- Guard daemon Unix client reads with an explicit poll timeout before parsing requests, preventing a silent or half-open local client from monopolizing the daemon accept loop during hot update.

## 2.1.203

- Give visible Codex inline `Working` status animations a separate low-latency write budget and expose the animation-hot state in app-control/read-only probes, while keeping background and full-frame TUI throttling intact.

## 2.1.202

- Retire duplicate non-registry daemon owners once the registry's real PTY owner is clean, so older stale daemons cannot keep claiming the same live runtime keys after hot update.

## 2.1.201

- Short-circuit unchanged terminal input-policy syncs so idle active xterm views stop rescheduling focus, resize, and visible-paint work; read-only CPU smokes now expose input-policy apply/no-op churn.
- Retire preserved-only startup bridge sidecars once the registry's real PTY owner already cleanly matches the preserved runtime set, reducing stale daemon fan load without sacrificing hot-update session survival.

## 2.1.200

- Protect the daemon accept loop from silent local clients by timing out accepted request reads, preventing a stuck observability/status connection from wedging hot-update session recovery.

## 2.1.199

- Make `yggterm-headless server app ... --help` non-mutating, so live observability commands cannot accidentally execute screenshot or probe actions when the operator asks for command help.

## 2.1.198

- Start daemon-retained scrollback replay from the terminal loop's own visual-ready signal instead of waiting for an app-control state probe, so hot-updated remote sessions recover prompt-follow scrollback and manual viewport scrolling on their own.

## 2.1.197

- Split expandable sidebar row hit targets: clicking the visible row name selects the group and opens its scoped Startpage, while the icon, disclosure/count control, and trailing row surface toggle expansion. The same contract now applies to cwd folders, machine groups, and `Live Sessions`.

## 2.1.196

- Project remote live sessions with a known cwd under that cwd whether or not they are marked Keep Alive, so selecting a live session from its folder does not make the folder row vanish. Keep Alive now controls daemon retention only, not cwd findability.

## 2.1.195

- Keep hot update pointed at the stale daemon that explicitly owns a newly launched live PTY, even when an older owner allow-list would otherwise make a preserved-only sidecar look cleaner; this preserves sessions such as `muhurta` across direct-install replacement.

## 2.1.194

- Preserve manual Codex session titles when a live remote runtime is promoted from a synthetic Yggterm id to the real transcript id, and keep fallback hash titles from overwriting existing meaningful copy.
- Make sidebar rows for live remote sessions prefer daemon live-session title truth over stale scanned remote row titles, so renames such as `muhurta` remain visible after restore/reopen.

## 2.1.193

- Bound app-control DOM snapshot fallback latency during live terminal load, and carry retained replay prompt-follow diagnostics through the terminal fallback snapshot so read-only CPU/state smokes stay both fast and truthful.

## 2.1.192

- Fall back to the preserved owner daemon's client-close cleanup when direct ghost-runtime removal is blocked by already-gone remote Codex shutdown errors, but only when all owner-protected registry keys are explicitly keep-alive.

## 2.1.191

- Prune stale PTYs from hot-update owner daemons when their runtime keys are no longer represented by the current live-session graph, and route explicit live-session closes to the preserved owner so non-keep-alive sessions cannot survive as ghost sidecar truth.

## 2.1.190

- Force retained xterm replay to follow the live prompt after hot update, exposing viewport-force/replay-follow diagnostics and failing CPU/latency smoke tests when retained scrollback exists but the cursor is still below the visible viewport.

## 2.1.189

- Trim idle xterm canvas compositing on software WebKit by hiding non-text full-viewport canvas layers when selection/link/cursor overlays are inactive, replacing the cursor layer with a tiny Yggterm-owned overlay, and exposing the visible canvas-layer contract through app-control/read-only CPU smoke evidence.

## 2.1.188

- Honor Yggterm's selected Linux desktop backend inside the vendored Dioxus Wayland DMA-BUF workaround, so KDE Wayland launches can disable WebKit DMA-BUF without forcing the WebKit child back to X11 and recreating canvas idle CPU/fan burn.

## 2.1.187

- Force the native Wayland backend on KDE Wayland+Xwayland launches before choosing the xterm canvas renderer, preventing X11 WebKit canvas idle CPU/fan burn while preserving the low-CPU native Wayland path.

## 2.1.186

- Keep the newest clean preserved-owner sidecar alive during startup cleanup and reject legacy owners whose inferred runtime set contains unauthorized closed-session keys, so hot update can retarget without reserializing ghost sessions.

## 2.1.185

- Scope Linux daemon cleanup client checks to the candidate daemon's own client-instance directory, so a replacement GUI no longer protects every stale versioned sidecar from cleanup.

## 2.1.184

- Ignore unauthorized ghost-owned runtimes when selecting a startup hot-update handoff target, so stale daemons that only own closed sessions cannot outrank the clean preserved sidecar.

## 2.1.183

- Retire stale preserved-only Linux daemon sidecars during cleanup while keeping the actual hot-update PTY owner protected, reducing guihost fan load without sacrificing session survival.

## 2.1.182

- Treat preserved-only stale daemons as retarget/reconcile candidates during startup instead of skipping them and selecting older orphaned PTY owners, preventing old ghost daemons from repopulating closed sessions during direct-install replacement.

## 2.1.181

- Limit update-restart protection for unkept live rows to sessions that still have current daemon runtime truth, preventing stale in-memory live rows from being serialized back into the next daemon during direct-install replacement.
- Filter carried preserved-owner sidecar entries through the current runtime status before handoff or retarget, so hidden stale owner records cannot be reintroduced by the next patch-line update.

## 2.1.180

- Prune unrepresented hot-update preserved-owner entries from disk on daemon load and after live-session keep/close changes, so old non-keep-alive sessions cannot remain latent in `hot-update-terminal-owners.json`.
- Expose `live_keep_alive` in app-control sidebar row snapshots and keep the regression harness focused on the allowed duplicate shape: an explicitly kept remote live row in `Live Sessions` and its own cwd folder.
- Add a two-kept-session sidebar regression covering `dev:/home/user/git/samplenotes` and `dev:/home/user/git/samplescripts` so kept remote terminals cannot be projected under the wrong cwd folder.

## 2.1.179

- Keep hot-update preserved-owner runtime keys subordinate to current live-session metadata so sessions closed or no longer kept alive cannot resurrect after a restart.
- Allow Keep Alive toggles for live terminals whose PTY is still owned by a preserved hot-update daemon, preserving the session instead of rejecting the action because the new daemon does not own the PTY locally.
- Show explicitly kept remote live sessions under their remote cwd folder as well as under `Live Sessions`, so a kept `dev:/home/user/git/samplenotes` terminal remains findable from the `samplenotes` folder after restart.

## 2.1.178

- Default KDE sessions with native Wayland available to the Wayland backend, keeping `YGGTERM_FORCE_X11_BACKEND=1` as the explicit fallback for X11-only investigations.
- Gate xterm canvas off on X11 by default while keeping canvas active on Wayland and available through `YGGTERM_ENABLE_XTERM_CANVAS=1`, reducing idle WebKit/GUI CPU in visible terminal sessions.
- Stamp the resolved xterm canvas policy into the GUI process environment and expose `xterm_canvas_renderer_requested` through app-control/idle smokes, so Wayland fan-budget tests fail on requested-vs-mounted renderer mismatches instead of reporting ambiguous CPU truth.

## 2.1.177

- Make direct-install hot update choose the stale daemon behind the active GUI client instead of an older orphaned same-home daemon when multiple versioned sockets are alive.
- Scan all same-home client-instance scopes during replacement GUI startup so older versioned windows are retired only after their active terminal state has been captured for handoff.
- Keep daemon startup prewarm from changing the active terminal or live-session row order while it prepares background live terminals.

## 2.1.176

- Resolve suffixed packaged headless companions such as `yggterm-headless-linux-x86_64` so remote bootstrap and timeline cleanup use the exact matched release helper instead of falling back to an older installed remote binary.

## 2.1.175

- Slow the unfocused disposable TUI drain cadence to keep backgrounded terminal workloads under the guihost fan budget while still bounding PTY backlog growth.

## 2.1.174

- Preserve the outgoing GUI's active terminal during direct-install handoff by deferring superseded-client retirement to the shell path that captures app-control active state before terminating the old process.
- Prevent daemon retained scrollback replay from using stale ready history on a new unready terminal mount, avoiding transient visible retained snapshots before the current viewport is actually interactive.

## 2.1.173

- Suspend periodic browser-tree scans while a terminal is the active viewport, eliminating minute-bound saved-tree refresh wakeups from focused/background terminal CPU samples.

## 2.1.172

- Drain backgrounded disposable TUI output every 2s while xterm rendering is suppressed, preventing large PTY backlogs from intermittently spiking GUI/WebKit CPU and reducing prompt-restore lag after stopping the TUI.
- Add remote CPU sample timestamps to the Linux idle/fan smoke so CPU windows can be aligned with remote event and perf traces without guessing across machine clock skew.

## 2.1.171

- Slow the browser-tree refresh cadence while the shell is on the quiet Startpage with no live sessions, reducing empty-window launch-idle CPU and root-render churn before terminal work starts.

## 2.1.170

- Preserve the outgoing GUI's active live terminal during direct-install hot-update handoff by capturing the retiring client's app-control state before termination and seeding the replacement client and daemon with that live path.
- Prevent normal persistence from writing an active session path that points to a live runtime excluded from durable `live_sessions`, while keeping update-restart persistence protective for all live runtimes.

## 2.1.169

- Route Linux idle CPU smoke probes through the matched `yggterm-headless` sibling so fan-budget tests cannot launch extra GUI clients while measuring the target window.
- Retarget stale busy live-session snapshot timers after terminal output quiets, preventing a full background daemon snapshot from firing during the quiet CPU budget window.
- Allow idle CPU smoke runs to pass through render tracing so root-render evidence can be aligned with CPU phases when investigating fan spikes.
- Split Codex launch timeline CPU into pre-test baseline, live-profile, isolated test-profile, SSH, Codex, and WebKit categories so guihost fan spikes can be traced before and after each test phase.
- Make the Codex launch timeline smoke classify focus-gated rendered prompts separately from terminal input failures, report focus-command/state disagreement, and verify generated remote Codex worker processes are gone during cleanup.
- Prefer real X11 window activation for Linux app-control focus requests when `xdotool` is available, while still reporting the fallback backend and native window id in focus proof.
- Keep remote timeline smoke artifacts and temp profiles under `/home/user/.cache` by default, with storage preflight output in the report, to avoid `/tmp` pressure corrupting staged proof runs.
- Treat xterm focus-in/focus-out control bytes as terminal protocol traffic rather than user input, avoiding false "input accepted without echo" failures on healthy remote Codex prompts.
- Have the Codex launch timeline reclaim terminal focus through app-control before captures so screenshot evidence, active-host focus, and input-readiness probes can be compared directly.
- Expose `effective_input_focus` and the app-control terminal input override in state/smoke reports so X11/toolkit focus drift is distinguished from a genuinely unfocused xterm helper.
- Record a post-screenshot app-control state in Codex launch timeline captures so screenshot evidence is reconciled against the same settled viewport instead of the pre-screenshot probe response.

## 2.1.168

- Start Codex launch timeline resource logging before app launch or terminal creation, with phase-trace boundaries for baseline, launch, capture, and cleanup.
- Summarize Codex launch resource usage by phase in the smoke report so baseline, app launch, capture, and cleanup CPU spikes can be compared without hand-joining JSONL traces.
- Add pre-test host resource baselines and explicit phase events to the Linux idle CPU smoke so fan/CPU regressions have cause/effect evidence before the app mutates the target.
- Split daemon status into owned terminal runtimes and preserved terminal owners, and make hot restart preserve only daemons that actually own PTYs while retargeting the preserved-owner registry across safe sidecar restarts.
- Make app-control focus truth follow the native window focus result instead of marking the shell focused when the compositor refused focus.
- Route Codex launch timeline app-control probes through the matched `yggterm-headless` sibling so state, rows, and screenshot captures do not launch extra GUI clients or perturb focus.
- Forward xterm protocol replies through the raw terminal bridge even while user input is readiness-gated, preventing Codex startup handshakes from stalling behind an input-disabled viewport.
- Accept retained remote Codex scrollback only when real PTY bytes, meaningful output, and prompt-layout geometry agree, while preserving sparse prompt-only failure coverage.
- Tighten the Codex launch timeline smoke so a rendered prompt is not accepted until terminal input is ready, focus the owned proof window before captures, and separate sampler overhead from measured Yggterm CPU.
- Treat fresh `start-codex` remote attach markers as transport control just like `resume-codex`, preventing attach handshakes from leaking into terminal-output truth.

## 2.1.167

- Force WebKit DOM-rendered xterm rows to paint with `currentColor` text fill so hot-updated retained terminals cannot keep buffer text while the real viewport appears blank.
- Add app-control row text-fill diagnostics and mark DOM terminals unhealthy when retained buffer text is present but row text fill is transparent.
- Require hot-session switch smoke tests to prove prompt-region screenshot pixels after switching away and back, catching state-ready but visually blank retained surfaces.

## 2.1.166

- Add an isolated Codex launch timeline smoke that captures state, rows, screenshots, CPU, and cleanup truth at 0.5s through 60s for fresh local and remote Codex terminals.
- Keep terminal-emulator protocol handshakes, Codex welcome frames, prompt frames, and prompt-like setup frames out of the unfocused TUI drop path, preventing blank mounted xterm surfaces while Codex burns CPU.
- Retry transient app-control DOM eval-finished failures in basic/action snapshots and make the timeline smoke report DOM snapshot failures explicitly instead of misclassifying them as terminal-host loss.
- Gate app-control `input_enabled` behind actual surface readiness while exposing `raw_input_enabled` separately so protocol responses can keep flowing during startup without claiming user-input readiness.
- Restrict retained remote-surface recovery to actually retained or previously ready sessions, so fresh remote Codex launches are not remounted as stale retained failures.
- Back off active high-volume terminal frame writes to a 500ms default, keep chunked alt-screen output on the frame-budgeted read cadence, route bulk/frame-like xterm writes through the async parser path, and throttle frame-like render probes, perf events, buffer reads, and canvas health sampling so active TUI output cannot keep WebKit and the GUI pegged.
- Render active plain local full-screen TUI frames through a low-power text surface after the xterm control prefix is applied, while keeping Codex and remote sessions on the normal xterm path so saved-session and input semantics stay exact.
- Suppress sidebar/sample churn from hot frame-like host-health events, slow the idle app-control watchdog fallback, disarm terminal input when the desktop window is unfocused, and lengthen the local idle read backoff so refocus idle CPU settles instead of keeping guihost's fan hot.
- Keep background frame-budgeted local TUI streams on the unfocused 16s read cadence instead of accidentally clamping them back to the 3s local idle cap, reducing GUI/WebKit wakeups while the window is not focused.
- Add a post-state cooldown plus active/effective frame-budget fields to the remote Linux idle CPU smoke so app-control state probes do not contaminate the CPU sample they are meant to measure and the proof can show whether active TUI output is actually using the intended budget.
- Extend the remote Linux idle CPU smoke with per-thread CPU rows, render-counter deltas, low-power TUI overlay state, hot host-health suppression counters, background TUI frame-signal gating, and a post-interrupt drain before background-idle sampling.

## 2.1.165

- Treat sparse remote Codex prompt-only xterm surfaces as unhealthy when the `OpenAI Codex` welcome frame is missing and most rows below the prompt are blank, even if the PTY delivered real bytes.
- Extend read-only UI latency smoke output with root-render churn, browser rebuild churn, and top per-thread CPU deltas so GUI/WebKit spin can be diagnosed when terminal write/render counters stay idle.
- Make app-control wakeups worker-aware so requests targeted at a different live GUI PID do not keep unrelated clients scheduling root renders while the terminal itself is idle.
- Treat `server app <command> --help` as help instead of executing the app-control command, preventing accidental live GUI launches during diagnostics.

## 2.1.164

- Fail closed when an update-restored remote Codex session only has a synthetic `start-codex` launch marker: update restore now strips the fresh-start action and queues `resume-codex --require-existing` instead of silently starting a new Codex session.
- Add a regression test for the fatal update-restore class where a synthetic remote runtime key could reconnect as a generic fresh Codex surface rather than the saved transcript identity.

## 2.1.163

- Start daemon hot-update as a fault-tolerant handoff when live PTYs exist: the new daemon comes up on the updated socket while the old daemon remains the preserved terminal owner, and terminal read/write/resize calls route through that owner instead of killing the session.
- Expose active hot-update handoff through daemon status, app-control `daemon_update_state`, and `yggterm-headless server monitor --scenario hot-restart` with preserved owner/runtime keys, so release proof can distinguish real hot update from a fatal session restart.
- Defer update completion, not session ownership, when a live runtime cannot be handed off safely; app-control reports `hot_update_pending` instead of treating session-preserving deferral as a clean version match.
- Make `yggterm-headless server monitor --scenario hot-restart` refuse the destructive prepare/shutdown fallback when live runtimes are present; session survival takes priority over completing an update.
- Extend read-only UI latency smoke coverage with idle render/write churn and combined GUI/WebKit CPU sampling, so live sessions can fail deterministic proof when they are visually readable but burning CPU or rendering too slowly.
- Keep unfocused remote frame streams on the slow unfocused read cadence instead of clamping them back to the 3s local idle poll, reducing background xterm/WebKit churn while live sessions remain preserved.

## 2.1.162

- Preserve same-major/minor stale daemons that still own live terminal runtimes during update handoff, avoiding hot-restart drops of keep-alive PTYs while the new GUI reconnects.
- Gate daemon retained snapshot replay until the active terminal is already ready, and keep retained replay from enabling input or seeding fresh remote Codex starts before the real prompt-ready surface exists.
- Report `daemon ready` for xterm.js daemon-backed sessions independently of the legacy Ghostty bridge flag, so live terminal status reflects the active runtime contract.
- Make read-only terminal drawing smoke fail when retained daemon snapshots become visible before readiness settles.

## 2.1.161

- Keep the selected visible terminal on the fast active write-frame budget even when the desktop window is not focused, so watching an active Codex/TUI viewport cannot fall back to the 4s background cadence.
- Restore the VS Code-style focused titlebar search palette so real clicks elevate it into a usable command/search surface instead of leaving it clipped to the idle titlebar field.
- Keep focused search centered and wide through compact resize cycles while preserving the non-overlap contract for the idle titlebar search field.

## 2.1.160

- Give visible focused terminal TUI/Codex frames a separate fast write-frame budget while keeping the slow protective budget for hidden/background output.
- Expose active/effective terminal write-frame budgets through app-control timing so low-FPS terminal incidents are observable from state, telemetry, and smoke proofs.
- Make read-only terminal drawing smoke fail when an active frame-like terminal is still using the background write budget.

## 2.1.159

- Make manual terminal redraw restore prompt-follow scrollback before and after repaint, so a retained Codex/xterm buffer cannot stay blank or scrolled away from the prompt after a redraw.
- Treat `PromptFollow` terminals that remain scrollback-locked as app-control geometry failures while still allowing explicit user scrollback to inspect history.
- Tighten redraw smoke coverage to fail when redraw leaves the prompt cursor below the visible viewport.

## 2.1.158

- Keep the titlebar search centered after focus and resize cycles, with focused search resize coverage in the small-window chrome smoke.
- Make the read-only terminal drawing smoke wait for retained replay/render readiness while preserving the initial transient state in the proof report, so post-relaunch drawing latency is measured instead of misreported as a settled bad frame.

## 2.1.157

- Mirror app-control terminal host truth at both the viewport and compatibility state levels, and derive active input/runtime counters from the focused active xterm host so drawing probes no longer miss a visible terminal.
- Add prompt-band and redraw timing diagnostics for live xterm hosts, including manual redraw settle timing, render deltas, content-source truth, fit overflow, cursor geometry, and low-power overlay state.
- Add a read-only drawing mode to the UI latency smoke so live Codex sessions can be checked with state, rows, screenshot timing, and drawing diagnostics without typing into the active prompt.

## 2.1.156

- Stop replaying managed session/status metadata into xterm surfaces during remote live restore; terminal bytes now come from daemon PTY reads or retained PTY snapshots, not sidebar/server prompt summaries.
- Expose terminal content-source and retained-replay source through app-control, make manual redraw reject non-PTY server prompt snapshots, and teach terminal observability to flag that mismatch explicitly.
- Extend redraw and shell regression coverage so stale server prompt prose cannot be accepted as a repaired terminal frame.
- Tighten the Linux installed-profile smoke cleanup so it ignores daemon/SSH terminal transport children that inherit smoke env, avoiding accidental live-session disruption during harness proof.

## 2.1.155

- Make focusing a sidebar folder show the scoped start page instead of preserving or reactivating the previously focused terminal, so folder navigation has deterministic Startpage context and no hidden terminal input target.
- Split sidebar folder focus from expansion: clicking a folder opens the scoped Startpage, while the disclosure control and arrow keys expand or collapse the tree.
- Add app-control smoke coverage for the folder-focus Startpage contract, including active-session clearing, selected-folder truth, terminal input gating, and a successful `server app open <folder>` settle path.

## 2.1.154

- Preserve the real Codex saved-session id for app-created `local://...` live Codex runtimes during update restart restore, so the daemon keeps the terminal runtime key but launches `codex resume <saved-session>` instead of a fresh bare Codex process.

## 2.1.153

- Persist the real Codex saved-session id and transcript path for daemon-owned `codex-runtime://...` live sessions before update restarts, then restore them with `codex resume <saved-session>` while preserving the runtime key.
- Keep server restore and terminal-launch persistence on `codex-runtime://...` plus Terminal mode, avoiding restart states that revive a kept live session as Web View or as a fresh Codex process under an old row.

## 2.1.152

- Keep daemon-owned `codex-runtime://...` sessions visible under Live Sessions without rewriting them to `local://...`, so the sidebar, active terminal, app-control contract, and daemon runtime key stay on one identity.
- Make `server app launch --wait-settled` wait for initial daemon sync, clean session/view contract truth, and live runtime rows before returning harness success; Linux app-owned launches now detach the GUI process from the CLI session so the proof window remains inspectable after launch.

## 2.1.151

- Preserve daemon-owned Codex runtime keys as `codex-runtime://...` during update restore, and adopt any legacy `local://...` PTY under the canonical runtime key instead of spawning a second Codex process for the same session.

## 2.1.150

- Resolve daemon-owned Codex live sessions from the current Codex SQLite log/state files when no transcript JSONL fd is open yet, keeping saved-session identity deterministic for newer Codex CLIs without turning snapshots into full-table log scans.
- Cache resolved Codex process identities in the daemon and keep the app-owned terminal write path compatible with Codex carriage-return submission, so `/status`-class smoke proof uses the real PTY path.

## 2.1.149

- Serialize daemon socket ownership with a lifetime bind lock and existing-owner check, so update/hot-restart recovery cannot spawn multiple same-version daemons that all replay the same kept Codex sessions.
- Resolve daemon-owned Codex live sessions through the PTY process tree's real transcript JSONL, so freshly started sessions appear in remote scans/search by their saved Codex id and `resume-codex` reuses the existing runtime instead of opening a duplicate session.

## 2.1.148

- Flush input-hot prompt echoes through the xterm write bridge immediately even when a frame-like TUI payload is pending, so SSH/Codex terminals do not hold typed characters behind the high-volume frame timer.
- Resolve daemon-owned Codex live sessions through the PTY process tree's real transcript JSONL, so freshly started sessions appear in remote scans/search by their saved Codex id and `resume-codex` reuses the existing runtime instead of opening a duplicate session.

## 2.1.147

- Keep daemon-owned terminal runtimes from idling out when no GUI/client record is present, so preserved remote Codex sessions survive the bridge gap during GUI and daemon restarts.
- Report daemon-owned remote Codex runtimes as live in remote scans even when an older runtime exposed its terminal key as `local://...`, keeping Live Sessions and remote session refresh truth aligned.
- Tighten the live keep-alive recovery harness so an active kept Terminal must have a clean active terminal surface, not just a matching daemon runtime key.
- Reduce high-volume plain-terminal TUI repaint churn by lengthening the frame budget, preserving frame-mode coalescing across chunked alt-screen/cursor-hidden PTY rows, slowing unfocused output reads and active-terminal sidebar tree refreshes, suppressing stateful background TUI frames before they cross into WebView while the app does not own focus, avoiding full health probes for dropped background frames, keeping the visible low-power overlay off active terminals, and avoiding redundant full-canvas refreshes after frame-like writes.

## 2.1.146

- Restore remote Codex keep-alive sessions as live runtime targets even when their persisted storage path points at the remote `~/.codex/sessions` tree, so preserved GUI restarts keep the intended remote Terminal active instead of falling back to the local update-restart shell.

## 2.1.145

- Keep visible active Codex/TUI sessions on the xterm render path even while the Yggterm window is unfocused, preventing the low-power overlay from corrupting kept-alive terminal output.

## 2.1.144

- Accept live daemon runtime truth during implicit startup restore even when the shell first rendered the start page, so keep-alive sessions reactivate as Terminal instead of staying collapsed while `Live Sessions` shows the row.
- Keep foreground Codex/TUI terminals on the real xterm render path when the terminal host owns input focus, even if the WebView document focus signal is stale.
- Clear the low-power TUI overlay during manual redraws and make the live keep-alive harness reject foreground terminals that still expose that overlay.

## 2.1.143

- Persist restart-safe daemon state before closing a GUI with live-session preservation, so direct-install handoffs keep the intended keep-alive Terminal target instead of briefly restoring stale Web View state.
- Sanitize implicit startup snapshots so stored sessions are not auto-opened as Web View; startup now falls back to a matching live Terminal row or the start page unless the user explicitly opens a stored preview.

## 2.1.142

- Keep explicit live-session keep-alive rows in Terminal recovery mode across GUI/update restarts until their daemon runtime is recreated, avoiding nondeterministic Web View launches.
- Route Terminal view launches to the shell's selected session path instead of the daemon's stale active path, so recovery cannot unexpectedly switch into a different live shell.

## 2.1.141

- Throttle unfocused high-volume terminal output and route visible-but-unfocused TUI frames through the observable low-power surface instead of repainting xterm canvas at full rate.
- Extend the remote Linux idle CPU smoke with a background active-TUI phase and app-control counters for unfocused TUI frame drops.

## 2.1.140

- Keep newly requested start-page terminal sessions in daemon snapshots while their runtime is still mounting, so Agent and Terminal buttons no longer create a session and immediately hide it as stale.
- Reuse the selected remote folder or live-session cwd when starting terminal sessions from the start page, and let the harness pin start-page proof to a configured remote cwd.

## 2.1.139

- Scope start-page Recent Work to the selected remote folder and let remote scan metadata win over duplicate sidebar rows, so cwd-specific sessions are sorted by last-used time instead of stale sidebar order.
- Make the app-control start-page route immediately queue remote refresh work, giving the live harness a deterministic path to prove Recent Work against transcript mtimes.

## 2.1.138

- Drain remote Codex scan stdout/stderr while the SSH helper is still running, so large remote transcript histories refresh instead of timing out and falling back to stale cached sessions.
- Add an app-control start-page command and harness route so Recent Work truth checks and start-page action smokes can run against the live profile without desktop-wide input-device automation.

## 2.1.137

- Refresh healthy remote machines while the start page is visible instead of treating their cached Codex session list as permanently fresh, so newer cwd sessions appear without waiting for manual interaction.
- Sort start-page Recent Work from remote session `modified_epoch`/`started_at` metadata rather than sidebar traversal order, and add a harness truth check that can compare the daemon and UI against remote Codex transcript mtimes for a configured machine/cwd.

## 2.1.136

- Apply the compact focused-search width limit to the 520px breakpoint as well, preventing the active search shell from colliding with the right titlebar controls.

## 2.1.135

- Tighten the 620px titlebar search width so the focused search shell stays centered without overlapping the compact right controls.

## 2.1.134

- Keep the compact right settings rail below the revealed auto-hide titlebar, and make the compact chrome smoke assert terminal-theme controls only when the active surface is a terminal.

## 2.1.133

- Mirror right-panel scroll app-control in the headless companion so installed launchers can run compact titlebar harness checks through the same single-source control path.

## 2.1.132

- Preserve the full selected sidebar set when context-menu Delete is invoked from an already-selected folder or session, and expose pending delete paths/counts through app-control so the harness can prove the modal before canceling.
- Show local stored Codex transcript rows under their metadata cwd, including the home folder, without requiring the hidden `.codex` storage root to be expanded.
- Keep titlebar search centered against the full titlebar and shrink it responsively before it overlaps Connect SSH or the right titlebar controls.
- Add app-control `tree select` plus live harness checks for multi-select Delete and local stored-session visibility.
- Let the remote X11 harness keep an installed-profile smoke window open after a passing run, so the final proof can also leave the updated desktop app running.

## 2.1.131

- Search sidebar rows with the same local/remote session context used for previews and generated copy, so version strings and recent transcript text can find collapsed Codex sessions under their cwd folders.
- Add initial context-menu Delete and titlebar-search harness coverage; 2.1.132 completes the multi-selection and compact titlebar fixes.

## 2.1.130

- Mirror app-control `pointer`, `key`, and `start-action` commands in the headless companion so direct launchers can run live harness checks without desktop input-device automation.

## 2.1.129

- Add a Yggterm-owned `server app start-action` harness command for start-page Agent, Terminal, and SSH actions so live desktop proof does not require KDE input-device control.

## 2.1.128

- Render sidebar Session and Terminal marks as boxed SVG icons with `>_` and `$_` text, avoiding literal bracket characters inside the icon payload.

## 2.1.127

- Fix sidebar and start-page creation actions so Codex sessions and terminals launch through the selected local/remote context, keep live-session close in Terminal mode when another runtime remains, refresh stored Codex transcript rows deterministically, and use boxed greyscale `>_` / `$_` SVG sidebar marks.
- Add installed-profile X11 harness coverage for start-page action buttons so live desktop proof exercises the updated target profile instead of only an isolated temporary home.

## 2.1.126

- Fix sidebar and start-page creation actions so Codex sessions and terminals launch through the selected local/remote context, keep live-session close in Terminal mode when another runtime remains, refresh stored Codex transcript rows deterministically, and use boxed greyscale `>_` / `$_` SVG sidebar marks.

## 2.1.125

- Keep collapsed `.codex` storage roots authoritative in the merged sidebar, so stored transcript leaves no longer stay visible as project-cwd siblings after collapse or restart.
- Preserve the live-runtime identity contract while filtering stored transcript rows: live Codex terminals remain `local://<id>` rows with `Storage` metadata, without duplicating the stored transcript row.

## 2.1.122

- Fix a Dioxus nested-borrow crash when restoring or switching a live session between Web View and Terminal, so the GUI no longer aborts seconds after launch.
- Keep live runtime rows authoritative in Terminal mode even if a stale Web View request is replayed during startup or app-control open.
- Rename user-facing Preview mode copy to Web View while keeping legacy `preview` app-control and CLI aliases compatible.

## 2.1.121

- Make daemon terminal runtime identity deterministic: local shell and local Codex live sessions now use `local://<id>` runtime keys, while stored `.codex/sessions/*.jsonl` paths stay transcript metadata instead of becoming live PTY keys.
- Migrate legacy/raw Codex live runtime keys on restore and keep `Live Sessions` rows tied to daemon runtime truth, including keep-alive rows that must have a matching terminal runtime.
- Add manual terminal redraw through app-control and the live-terminal context menu, with xterm refit/row-guard/texture-refresh recovery for blank or stale canvases.
- Report render-health problems when app-control sees non-empty terminal buffer text but a blank or low-ink canvas, so stale-pixel failures are visible in state instead of only screenshots.
- Keep large stored `.codex` transcript trees collapsed unless the user explicitly expands them, even when a stored transcript is selected after restart.
- Extend focused Rust and smoke coverage for live-session identity, stored transcript promotion, keep-alive restore, tree-collapse persistence, redraw routing, and render-health classification.

## 2.1.120

- Make `Live Sessions` rows runtime-truth-only: daemon snapshots now filter live metadata against real terminal runtime keys, and restored remote metadata without a runtime downgrades to preview instead of a blank terminal shell.
- Make the shell stop reviving missing live rows from cached retained hosts, so explicit close and lost runtimes remove the live row instead of preserving stale UI state.
- Keep retained xterm hosts as visual caches only: inactive retained sessions now release their Rust bridge, and focus return bootstraps a fresh bridge so typed input cannot disappear into a stale DOM handler.
- Harden the terminal JS bridge against long-lived handler drift by capturing the Dioxus channel at mount time and ignoring stray app-control payloads instead of poisoning the terminal event loop.
- Flush locally toggled keep-alive state before client close so a kept session survives the close/reopen path instead of being reaped by stale daemon state.
- Reduce typing-time snapshot churn by replacing the immediate live-session snapshot nudge with an input-hot window, plus app-control counters for live-row/runtime counts, input-hot state, and forced refresh activity.
- Extend regression coverage for stale remote metadata overcounting, runtime-missing restore, cached live-row rejection, retained-host cleanup, and input-hot background snapshot scheduling.
- Extend terminal smoke coverage for close confirmation, keep-alive dot placement, stale retained bridge regressions, app-control payload isolation, and guihost debug-build input latency after live-session switching.

## 2.1.119

- Restore remote live-session scrollback from daemon-retained terminal history instead of relying on a small screen/status tail after a session is already marked ready.
- Make retained replay hydrate collapsed xterm buffers even when the prompt is visible, so “usable but unscrollable” sessions fail the smoke harness instead of passing as ready.
- Make GUI restarts preserve live sessions, and make superseded-client handoffs hard-kill only the old window process instead of letting older GUI signal handlers run daemon shutdown cleanup.
- Extend app-control and CI coverage for retained scrollback replay evidence.

## 2.1.118

- Stabilize terminal redraw after resize/session switching by forcing settled xterm geometry to converge with the PTY resize notification path.
- Reduce typing-time client churn by throttling input-hot terminal perf/health sampling and extending the latency smoke to measure render/write churn and process CPU.
- Move Live Sessions keep-alive markers into a fixed leading status rail so kept sessions do not show jagged title-width-dependent dots.

## 2.1.117

- Keep daemon control-plane requests responsive while remote session previews refresh: preview refresh now uses cached scan/session data instead of running SSH scan or preview fetches under the daemon lock.
- Add a regression test for remote live-session preview refresh against an invalid SSH target so CI fails if the preview path tries remote I/O again.
- Time-bound the Python remote-scan fallback helper so failed remote Yggterm scan fallback cannot run indefinitely.

## 2.1.116

- Keep user scrollback under user control: wheel/page scrolling now records explicit scrollback intent, passive terminal output no longer snaps the viewport back to the prompt, and the smoke harness fails if release causes a bottom snap after wheel release.
- Reduce live terminal typing latency by keeping small echo writes out of the full-canvas retained-session paint repair path and skipping expensive full refresh work while input is hot.
- Improve live-session lifecycle truth with terminal-specific close notifications and startup daemon hot-swap scaffolding for stale same-profile daemons.

## 2.1.115

- Force the active xterm viewport back to the live cursor when terminal input or focus occurs, so switching/typing into a live session cannot leave the prompt hidden in scrollback.
- Extend the latency smoke readiness gate to fail when the active terminal is scrollback-locked away from the prompt or reports the cursor outside the visible viewport.

## 2.1.114

- Classify the first post-open terminal latency token as warmup with its own budget, while keeping strict steady-state visible-echo max and p95 budgets.
- Add CI syntax coverage for the latency smoke script so harness regressions are caught before release.

## 2.1.113

- Remove artificial per-character settle sleeps from app-control keyboard latency probes so the live latency gate measures terminal echo instead of harness delay.
- Add CI coverage for the per-character probe path.

## 2.1.112

- Route remote live-session input through the already-running local SSH bridge/runtime before falling back to remote-direct writes, removing per-character remote command startup from the hot typing path.
- Add CI coverage for the remote live input write strategy so latency regressions cannot silently reintroduce remote-direct writes while a local runtime is hot.

## 2.1.111

- Treat focused Codex conversation-interrupted input surfaces as live interactive terminals even when Codex does not render the normal prompt glyph.
- Keep foreground terminal latency work gated while a live terminal is active, and keep the canvas-rendered dim prompt text readable.
- Add CI coverage for interrupted Codex input readiness, foreground refresh deferral, no-echo detection, and canvas dim prompt readability.

## 2.1.110

- Fixed canvas-rendered Codex prompt readability by keeping xterm.js dim text close to Ghostty-style terminal contrast instead of halving prompt opacity.
- Deferred remote-machine and managed-Codex background refresh work while a focused terminal is active, reducing latency spikes from SSH binary/version probes competing with interactive terminal input.
- Tightened app-control observability so a remote terminal that accepts input but does not receive a following daemon stream echo is reported as unhealthy instead of ready.
- Added focused CI regression gates for canvas dim prompt contrast, foreground terminal refresh deferral, and accepted-input-without-stream-echo detection.

## 2.1.109

- Enforced the terminal single-source contract: Terminal mode is backed by the daemon-owned PTY/runtime stream and no longer accepts generated Codex card/status-copy surfaces as prompt-ready terminal truth.
- Kept retained live remote terminal hosts attached while inactive, so switching away and back does not leave a visually cached xterm with a stopped read loop that accepts input but never receives stream output.
- Replaced brittle Codex `/status` card regression gates with deterministic daemon-stream marker proof and retained-session hot-switch coverage.
- Updated the YggUI app-control and changelog proof workflows so generic terminal input regressions are verified with deterministic marker echo/clear probes instead of Codex-specific output.

## 2.1.108

- Restored the intended live-session lifecycle split: normal final app close prunes and gracefully closes non-Keep-Alive live sessions with one-hour force cleanup, while update restart still temporarily protects every recoverable live session.
- Tightened terminal readiness so an interrupted Codex banner without a real prompt/status/setup surface cannot be accepted as an interactive retained terminal.
- Restored the native block cursor with Ghostty-style cursor fill/text theme handling, including cursor-text parsing from bundled Ghostty themes and prompt screenshot smoke coverage.
- Added focused CI gates for normal-close persistence, update-restart restore, interrupted-banner prompt readiness, and cursor theme contract regressions.

## 2.1.107

- Fixed live-session persistence so recoverable live terminals survive normal app restarts and are eligible for startup background prewarm even when the user has not explicitly toggled keep-alive. This closes the gap where restored sidebar sessions existed but no terminal runtimes loaded until the user selected them.

## 2.1.106

- Restored remote live-session startup prewarm as a background load path instead of skipping it entirely. Remote live sessions are eligible to attach before they are selected, while the startup path still refuses saved-transcript prefill so Codex TUI surfaces do not repaint `USER:`/`ASSISTANT:` artifacts.

## 2.1.105

- Kept startup live-session restore within the daemon latency budget by deferring remote live-session ensure work out of daemon startup prewarm. Restored remote terminal runtimes remain visible to the app, but `Status`, `server-list`, and latency checks are not blocked by slow remote terminal attach work.

## 2.1.104

- Fixed post-update daemon observability when legacy socket aliases point at the same current daemon socket: `server-list` and latency checks now dedupe symlink aliases before probing, preventing a hot-restart/install check from blocking on repeated aliases.

## 2.1.103

- Removed saved Codex JSONL transcript prefill from live remote terminal restore, so retained/live Codex sessions wait for or restart the real PTY instead of painting `USER:` / `ASSISTANT:` transcript artifacts into xterm.
- Treat transcript-browser and role-labeled transcript text as terminal-surface failures in app-control state, even when the xterm host is mounted, input-enabled, and has scrollback.
- Prewarm restored live terminal sessions by default on daemon startup, not only the active session, so Live Sessions stay attached in the background instead of repeatedly entering visible recovery when selected.
- Tightened the terminal smoke harness and focused CI gates to reject transcript artifacts during `/status`, retained session switching, and app-control readiness checks before accepting a terminal as interactive.

## 2.1.101

- Preserved rich TUI glyph rendering by decoding PTY output as a continuous UTF-8 stream instead of lossy-decoding each read chunk, preventing split box-drawing and progress glyphs from turning into replacement characters.
- Tightened the `/status` terminal smoke so it fails on duplicate visible Codex status panels, replacement characters, shell fallback, or pre-polluted retained user sessions before accepting a viewport as fixed.
- Added the regression-first workflow rule to `AGENTS.md` so future UI/runtime fixes update the harness or CI gate before the runtime patch.

## 2.1.100

- Fixed retained remote Codex restore/input after stale runtime reuse: `resume-codex --require-existing` now goes through the daemon ensure/restart checks before bridging, so shell-prompt or interrupted runtimes are restarted instead of being exposed as an input-enabled xterm.
- Tightened terminal readiness observability so a previously ready terminal open attempt is demoted when later app-control state reports a non-ready surface, and the smoke harness now fails that contradictory state.
- Kept terminal input proof on app-owned paths by default. The xterm probe uses `--ctrl-u`/`--enter`, saved transcript transport errors no longer mask visible-echo failures, and desktop-wide keyboard synthesis is blocked unless explicitly opted in for a local unsafe run.
- Prevented inactive retained xterm hosts from accepting hidden/collapsed fit geometry, preserving remote scrollback and avoiding remount-style recovery when switching away to a local session and back.
- Exposed skipped terminal fit decisions through app-control as `last_skipped_fit` and added `resize-window` to `yggterm-headless` so resize/viewport hang proofs can use the same app-owned control path as other terminal smokes.

## 2.1.99

- Fixed remote retained-session switching so xterm replays daemon-retained scrollback instead of remounting from a visible-only vt100 snapshot.
- Added app-control scrollback expectation fields and smoke assertions that fail when `probe-scroll` is merely accepted but the viewport does not move.
- Reduced repeated full-canvas repaint nudges during terminal resize/replay paths to keep viewport drag and session switching latency bounded.
- Seed remote retained Codex sessions from saved JSONL transcript prefill when the live multiplexer snapshot is empty, avoiding shallow prompt-only restores after clean daemon starts.
- Strip remote attach protocol markers such as `__YGGTERM_ATTACH_READY__` before vt100 parsing, retained replay, app-control text samples, and smoke assertions.
- Added `server terminal write <session>` as the app-owned terminal input path and disabled desktop-wide synthetic typing unless explicitly opted in, preventing guihost/KDE input from leaking into other apps.

## 2.1.98

- Restored native Codex TUI color richness by disabling xterm.js minimum-contrast palette rewriting for terminal surfaces.
- Switched the xterm font stack to installed monospace faces first so WebKit does not resolve a missing Iosevka family to a proportional fallback on guihost.

## 2.1.97

### Fixed

- fit xterm.js directly from the live terminal host geometry so Codex/TUI surfaces expand from the old 80x24 bootstrap canvas to the full viewport, restoring rich status panels and prompt layout on large Yggterm windows
- coalesce terminal resize observer events and rate-limit PTY resize notifications so dragging the terminal viewport no longer forces a daemon/TUI redraw for every intermediate DOM resize
- add a focused terminal viewport resize smoke that fails if the wrapper grows while the xterm canvas stays stale, covering compact and wide window sizes with app-control screenshots

## 2.1.96

### Fixed

- hydrate GUI relaunches from the active Linux desktop environment when they are started from SSH/app-control, so KDE Wayland restart handoffs pick the transparent Xwayland window profile instead of falling back to square opaque corners
- hide the transparent KDE/Xwayland window until its first configure/shape pass completes, preventing the launch-time square-corner flash before KWin settles the rounded frame
- expose hydrated desktop environment fields in app-control desktop identity output to make future KDE launch/corner regressions easier to diagnose

## 2.1.95

### Fixed

- keep KDE/X11 startup windows hidden through the WebKitGTK child-window bootstrap, preventing the transient square-corner flash before Yggterm applies its rounded native shape
- size xterm.js rows from fractional viewport geometry with a bottom guard, and report sub-pixel row-fit overflow through app-control so clipped prompt/footer rows fail smoke coverage

## 2.1.94

### Fixed

- treat an externally installed direct-update version as a pending GUI restart, so a running app can restart into the active `install-state.json` executable instead of trying to overwrite a running headless helper

## 2.1.93

### Fixed

- keep active Codex/TUI terminal output on the real xterm.js canvas instead of switching visible sessions to the lossy low-power text overlay, fixing corrupted repeated text such as incremental `Booting` fragments and false “input-enabled without a prompt-ready surface” readiness failures
- return a stable `session_path` from app-control terminal creation even while the server snapshot is still catching up, so Codex interaction and latency smokes can deterministically probe the newly created terminal
- keep managed Codex CLI refresh/check work out of the foreground terminal-launch path, so creating a Codex session uses the available binary immediately while release/update refreshes continue in the background
- hide transparent KDE/X11 windows until the first native rounded-corner shape pass succeeds, preventing the visible square-window startup flash before the retry shape timer settles

## 2.1.92

### Fixed

- fix remote Codex resume launch wrapping so the local tty-size settle prelude is not executed as a command name, preventing `exec: __yggterm_initial_tty_size=...: not found` from leaving restored sessions input-disabled
- show Linux desktop windows only after the first corner-shape preparation pass and retry the native shape faster during startup, reducing the transient square-corner artifact on KDE/X11
- make app-control terminal probes deterministic in background guihost smokes, including exact printable keyboard synthesis, a visible daemon-write fallback, and no low-power TUI overlay for ordinary prompt traffic

## 2.1.91

### Fixed

- render active high-volume alternate-screen TUI frames through the low-power terminal surface instead of repainting the xterm canvas on every frame, cutting guihost active-TUI CPU below the smoke budget while keeping input routed through the live terminal
- bound retained paint-repair refreshes for frame-like terminal output so TUI redraws do not multiply into repeated full-canvas refresh work

## 2.1.90

### Fixed

- recover remote terminal open attempts when the xterm surface becomes interactive after an earlier timeout, clearing stale “Remote Terminal Needs Attention” toasts instead of leaving input disabled
- stop a retained non-prompt host snapshot from re-poisoning a remote attach after an attach-ready marker has already been observed, preventing Codex sessions from getting stuck after delayed welcome-frame redraws
- drop offscreen protocol-only/TUI control chatter without forcing xterm render probes, reducing WebKit CPU and typing latency while inactive TUI sessions continue running
- let `probe-select` use xterm buffer text in the default canvas renderer, so xterm smoke latency/readability checks no longer misclassify canvas terminals as missing rows

## 2.1.89

### Fixed

- restore runtime-owned remote/Codex terminal attaches from the daemon current-screen snapshot instead of a partial retained xterm replay tail, preventing duplicate bare Codex prompt markers and stale prompt fragments when reopening live sessions
- extend the xterm embed smoke with an active-host Codex prompt layout check so restored/live sessions fail the gate when a retained prompt artifact reappears

## 2.1.88

### Fixed

- keep remote Codex resume bridges waiting when the daemon snapshot is only the bare Codex prompt/footer, so restored sessions repaint with the full Codex frame instead of getting stranded in a prompt-only failed state
- preserve fresh Codex welcome frames through xterm write coalescing while MCP/status lines stream in, and flag tall prompt-only Codex surfaces as app-control failures instead of treating them as ready

## 2.1.87

### Fixed

- retry the remote Codex bridge current-screen repaint after early control-only output, so fresh or resumed Codex TUIs do not get stranded in a sparse prompt-only redraw while the daemon already has the full screen
- stop fresh SSH-backed Codex terminals from writing the local Codex scaffold into the xterm host while the real remote bridge is still loading
- add bridge trace points for initial-screen snapshot readiness, success, and give-up paths to make future guihost redraw incidents diagnosable from telemetry
- seed requested SSH targets into temp-home Linux smoke runs so remote Codex timeline checks exercise the intended machine instead of depending on the user's live profile

## 2.1.86

### Fixed

- keep the compact titlebar usable in very small windows by moving crowded controls into the overflow menu and preserving the search field width
- keep the compact Settings rail opaque and inside the content area, with a shorter search placeholder that fits narrow titlebars
- restore the Linux always-on-top toggle by clearing keep-below before applying keep-above
- keep Settings terminal-theme dropdowns keyboard-filterable and scrolled into view when opened near the bottom of the rail
- replace Settings zoom steppers with numeric text inputs that reject non-digits and clamp values to supported zoom bounds
- synchronize daemon PTY resize requests with xterm fit geometry after compact window resizes, preventing stale row/column sizes from corrupting prompt rendering
- repaint resumed remote Codex sessions from the daemon current-screen snapshot before replaying retained bridge chunks, preventing sparse or scrollback-shaped TUI restores
- fill the thin edge fringe in the 512px app icon so the panel icon renders with a cleaner border
- extend the guihost/KDE smoke coverage for compact chrome and Settings controls

## 2.1.85

### Fixed

- recover local startup-restore terminal mounts that get stuck behind a stale same-session surface request, preventing blank selected terminals and high render churn after restart/handoff races
- make terminal ensure attempts bounded for local sessions so daemon IPC stalls clear attach state instead of leaving input disabled indefinitely
- strengthen the UI latency smoke with a readiness gate that rejects blank xterm hosts before measuring typing latency

## 2.1.84

### Fixed

- make `probe-type --per-char` dispatch character-level keyboard events without artificial per-character sleeps, so latency smoke reports the app/input path instead of its own pacing
- expose `server app update <check|restart>` through `yggterm-headless`, matching the direct launcher path used for server/app-control commands

## 2.1.83

### Added

- add a UI latency smoke that measures app-control state, sidebar rows, search, panel switching, and visible terminal typing latency
- extend `probe-type --per-char` so terminal typing proof reports xterm-buffer visible echo timing instead of trusting canvas-empty DOM text

## 2.1.82

### Fixed

- remove unkept update-restored remote sessions from `Live Sessions` after a fresh remote scan proves their runtime is no longer live
- trace stale temporary remote live-session pruning so panic reports can distinguish recoverable keep-alive rows from stale loading rows

## 2.1.81

### Fixed

- refuse to bridge remote Codex runtime stdio through stale-version daemons, preventing 2.1.80 clients from hanging on live sessions still owned by older 2.1.78 daemons
- make remote terminal resume timeouts clear attach/request state and latch the terminal-open failure instead of leaving sessions in an indefinite loading state
- stop persistent no-progress loading and attention toasts from running an infinite progress animation while a session is already stuck

## 2.1.80

### Fixed

- show live local Codex/LiteLLM sessions under `Live Sessions` even when their active runtime is backed by a stored `.codex` or `.codex-litellm` transcript path
- keep idle stored Codex transcript rows historical until explicitly opened, then move the resulting live runtime into `Live Sessions` without duplicating the row in the stored tree
- improve light-theme live-session close affordance contrast and extend the live-session tree smoke to reject duplicate live rows outside the live group

## 2.1.79

### Fixed

- stop fresh SSH-backed Codex sessions from seeding the terminal viewport with the local Codex scaffold before the real remote runtime produces output
- classify local Codex scaffold text as stale/non-meaningful terminal output, so app-control and the shell no longer treat it as a loaded or interactive session
- extend the remote Codex spawn timeline smoke to fail if scaffold text appears in any sampled host surface

## 2.1.78

### Fixed

- accept freshly spawned remote Codex welcome/prompt surfaces as live interactive terminals, so new SSH-backed Codex sessions stop falling into a false "Remote Terminal Needs Attention" timeout after the prompt appears
- add app-control and smoke coverage for `server app terminal new --machine-key <machine> --kind codex`, including sub-1s/1s/2s/5s/ready/post-timeout screenshots and state captures

## 2.1.77

### Fixed

- accept even more aggressively truncated Codex permission-selector tails that start inside the `auto-reviewer` line, using the stable `Full Access`/confirm/escape markers to clear remote startup resume without waiting for a timeout

## 2.1.76

### Fixed

- accept truncated lower-half Codex model-permission setup tails during remote resume, so retained startup surfaces that only expose `Full Access` plus the confirm/escape hint still clear the remote-attention gate and keep input enabled

## 2.1.75

### Fixed

- let retained, runtime-running Codex model-permission setup screens finish remote terminal resume without waiting for an attach-ready visual deadline, so the false "Remote Terminal Needs Attention" toast clears and input re-enables while the permissions selector is visible

## 2.1.74

### Fixed

- let Codex model-permission setup menus complete remote terminal resume even when the selector sits mid-screen with many blank rows below the hidden cursor, keeping input enabled without weakening stale transcript detection

## 2.1.73

### Fixed

- recognize Codex model-permission setup menus as interactive terminal surfaces, so new remote Codex sessions do not disable input or show a false "Remote Terminal Needs Attention" timeout while the permissions selector is visible

## 2.1.72

### Fixed

- classify split canvas transcript-browser surfaces as interactive when the header and footer land in different app-control text samples, so responsive remote Codex sessions are no longer reported as not prompt-ready

## 2.1.71

### Fixed

- accept retained Codex transcript-browser terminal surfaces as interactive when the remote runtime is running, so hot-restarted/restored sessions do not stay stuck behind a stale resume notification while the visible transcript UI is usable

## 2.1.70

### Fixed

- accept focused, input-enabled Codex transcript-browser surfaces in app-control readiness checks so Yggterm reports responsive remote resumes as interactive instead of flagging a false prompt-ready problem

## 2.1.69

### Fixed

- keep live Codex transcript-browser resumes interactive after acceptance by trusting explicit resume-ready paths, marking the terminal open attempt ready, and blocking stale slow/timeout notifications from re-poisoning input

## 2.1.68

### Fixed

- treat a live, runtime-running Codex transcript browser as an interactive terminal surface instead of a stale retained transcript, so remote resume clears the restoring notification and re-enables input

## 2.1.67

### Added

- replace the misleading stored-session preview on empty startup with a start page that offers recent sessions, a new Codex session, a local terminal, and SSH connect actions

### Fixed

- clear stored-only active-session snapshots during startup/background sync so launching with no live sessions does not show `xterm.js backend reserved` or a stale remote transcript as the active workspace
- expose start-page visibility and recent-session rows through app-control DOM state for deterministic smoke coverage

## 2.1.66

### Fixed

- clamp xterm canvas row fitting on WebKit/KDE so the restored Codex prompt row cannot fall below the visible terminal host after scroll/redraw
- schedule a bounded repaint repair for the first retained-session and bulk terminal writes, avoiding half-painted restored terminals until the user manually scrolls
- expand app-control terminal diagnostics with row/column, viewport/base, cursor overflow, canvas layer, fit-guard, and retained-paint-repair fields so redraw and prompt clipping incidents are directly observable

## 2.1.65

### Added

- add `yggterm-headless server app desktop-identity` as a read-only KDE/app-control incident report for pinned launcher ids, desktop file fields, live client app ids, and update-handoff environment flags

### Fixed

- keep direct-install KDE launches grouped under the pinned `dev.yggterm.Yggterm` launcher during update handoff instead of creating an isolated app id from `YGGTERM_ALLOW_MULTI_WINDOW`
- allow a runtime-running prompt-ready remote terminal surface to complete resume, clear the attention toast, and re-enable input instead of timing out while visible content is already loaded
- switch Linux desktop entries to the canonical theme icon name and refresh the icon edge pixels so the installed app icon no longer shows a pale jagged border
- add focused CI regression tests for KDE desktop identity and the remote-resume prompt readiness path

## 2.1.64

### Fixed

- keep active full-screen TUI terminals such as `htop` on the real xterm canvas instead of replacing them with the low-power text overlay, preventing garbled rows and needless redraw churn while the user is watching the terminal
- route direct-install `yggterm --version` through the active headless sibling so version probes do not touch the GUI binary or live desktop state
- fold the panic-management monitor scenarios into `yggterm-headless server monitor`, stop shipping the separate mock CLI binary, and expose `yggterm-headless` directly from direct installs and `.deb` packages

## 2.1.63

### Changed

- update the direct SHA-2 dependency to sha2 0.11.0 so the release carries the latest available hashing stack alongside the Dioxus 0.7.6 desktop runtime refresh

## 2.1.62

### Changed

- update the desktop runtime stack to Dioxus 0.7.6, Wry 0.55.0, Tao 0.35.0, WebKitGTK 2.0.2, reqwest 0.13.3, rusqlite 0.39.0, png 0.18, and refreshed transitive dependencies while preserving Yggterm's local Dioxus/Wry observability patches

## 2.1.61

### Added

- add daemon-backed `yggterm-mock-cli` control scenarios for panic reports, listing reachable versioned servers, hot-restarting daemons with a replacement headless binary, waiting for a session to load, probing daemon latency, repeated interval monitoring, and refreshing managed Codex CLI tools
- add a daemon `hot_restart` request that persists restart-safe state, acknowledges the client, exits the current listener, and spawns the requested replacement daemon

### Changed

- run a best-effort managed Codex CLI refresh/check during release packaging, with `YGGTERM_RELEASE_CODEX_REFRESH=0` as the opt-out

## 2.1.60

### Fixed

- prevent retained remote terminal text from being treated as an interactive prompt, so stale Codex output cannot clear the resume toast or re-enable input before a prompt-ready surface is visible
- add a remote-side non-blocking scan lock and keep “scan already in progress” out of the Python fallback path, preventing repeated remote refreshes from piling up SSH scan processes
- stop Linux legacy-daemon cleanup from treating a bare versioned socket as live runtime ownership while still preserving daemons with active bridges or terminal runtimes
- bound daemon request socket IO so status/runtime probes against stale daemons fail instead of blocking scan and cleanup paths indefinitely

## 2.1.59

### Fixed

- keep terminal input responsive when a child PTY stops accepting writes by moving blocking PTY writes off the daemon request thread and failing fast under sustained input backpressure
- keep daemon `ping`, `status`, and terminal writes responsive while remote machine refreshes run by queueing slow SSH scans outside the daemon runtime lock
- coalesce queued remote machine refreshes, time out hung remote scans, and cool down the shell retry loop so one offline or slow SSH target cannot spawn repeated background scans
- let fresh local shell terminals become interactive as soon as the real prompt is visible, instead of holding input disabled behind a prompt-only readiness loop
- keep the active terminal input-armed when passive side rails are open or the window-focus observer lags, while still avoiding forced autofocus unless the terminal actually owns focus
- scope document-level clipboard paste handling to the active terminal host so settings/sidebar paste events cannot leak large payloads into a running terminal
- keep the direct-install launcher path compatible with terminal focus/type/scroll/select app-control probes by exposing those actions through `yggterm-headless`

## 2.1.53

### Fixed

- stretch the approved Yggi mascot icon to fill the packaged 512px canvas with only a small safety margin, so KDE, Windows, and macOS launchers no longer render it as a tiny padded tile
- keep Settings text fields owned by the field being edited instead of re-focusing or leaking keystrokes into the active terminal, and expose right-rail field/menu geometry in app-control so this path is now smoke-tested
- make Interface/Terminal zoom numbers directly editable and replace the native terminal-theme select with an in-rail menu that stays inside the settings panel
- budget all high-volume full-screen/TUI terminal frames, including remote-resume frames before the overlay dismisses, so WebKit does not spin hot on guihost after `htop`/Codex-style output
- refine the terminal/settings smoke so it proves settings typing, viewport reclaim, blank-Enter spinner behavior, hidden-cursor TUI recovery, render budgets, and WebKit child RSS on KDE/X11
- document stale binary execution as destructive in `AGENTS.md`, requiring future version checks and live-install investigations to use canonical metadata or isolated homes instead of launching archived GUI artifacts

## 2.1.52

### Fixed

- prune stale direct-install version directories during install and desktop integration, preventing archived old GUI binaries from being accidentally executed and rewriting modern session state
- route `yggterm server ...` launcher invocations through the active `yggterm-headless` sibling, while keeping `server app launch` on the GUI path, so app-control/status probes cannot start an unintended desktop shell
- make stale versioned `yggterm-headless` binaries hand off to the active installed headless binary before opening the session store or daemon state
- write daemon state through a temporary file and preserve `server-state.previous.json` before overwrites, giving future live-session state regressions a recoverable last-good copy instead of a single point of failure
- prefer a live remote session over a stale stored preview when both share the same `remote-session://...` path in Terminal view, avoiding blank surfaces and session/view contract violations after partial state recovery

## 2.1.51

### Fixed

- throttle high-volume full-screen terminal output through a low-power TUI render path, keeping guihost/KDE idle and active TUI WebKit CPU within budget instead of leaving `WebKitWebProcess` hot after `htop`-class output
- restore xterm newline semantics with `convertEol: true` and add a sidebar-switch regression assertion for horizontal line drift, so spaces and table output keep their columns after switching sessions
- wait for a real Codex prompt before marking local agent terminals ready, preventing banner-only Codex surfaces from leaving stale resume notifications or half-mounted prompt regions
- keep remote Codex "New Session" actions on the daemon-owned `server remote start-codex` path and preserve that launch contract through restart/scan hydration instead of opening a plain SSH shell
- refresh the app icon assets around a centered friendly terminal prompt mark while keeping the design rule face-free for packaged KDE, Windows, and macOS assets

## 2.1.50

### Fixed

- prevent active stored remote-session rows from taking the local hot-terminal focus path, which could corrupt a restored SSH Codex session into `LiveLocal` and block app-control terminal open with a session/view contract violation
- promote stored remote previews through the remote `LiveSsh` resume path when Terminal view is requested, keeping the session in `Live Sessions` and preserving the remote runtime handoff
- repair legacy remote-session snapshots that already carry the impossible `LiveLocal` source, so v2.1.49-corrupted update state normalizes back to `LiveSsh` on the next launch
- skip redundant synchronous remote binary probing when a healthy cached remote launch expression is already present, avoiding unnecessary SSH work on terminal open
- retire superseded same-home GUI clients on the same display before the replacement desktop shell reaches GTK/Dioxus launch, so old v2.1.45-v2.1.49 windows cannot keep the canonical KDE app id and leave the updated client registered but invisible

## 2.1.49

### Fixed

- scan all reachable same-home versioned daemon sockets when detecting live remote Codex runtimes, so update handoff can see sessions still owned by an older daemon instead of reporting them dead
- bridge `server remote resume-codex --require-existing` directly to the older daemon that still owns `codex-runtime://<session-id>`, preventing duplicate Codex runtimes after a direct-install restart
- relax the app-control session/view contract so a restored `LiveSsh` terminal row is allowed to reconnect while the latest remote scan is temporarily stale
- add regression coverage for old-daemon remote-runtime bridging and stale remote-scan recovery during update handoff

## 2.1.48

### Fixed

- make `yggterm server status` read-only again, so status checks cannot spawn a replacement daemon, sweep older daemons, or rewrite live-session state while diagnosing an update
- stop daemon startup from immediately rewriting restored `server-state.json`, preserving recoverable live-session records until an explicit open/focus/update action owns the transition
- keep reachable older versioned daemon sockets alive during startup cleanup, so a freshly installed client no longer sends `shutdown` to the daemon still holding live terminal runtimes
- treat same-home terminal runtimes and `server remote resume-codex` bridge processes as active ownership in the Linux daemon sweep, preventing update probes from killing live Codex/SSH sessions
- prevent unknown/dev-channel launches from repairing the user direct launcher, while still detecting old launchers that fell back to a repo `target/debug/yggterm` binary
- add regression coverage for read-only status, reachable legacy sockets, remote-resume bridge detection, stale debug launcher detection, and old-daemon terminal-runtime preservation

## 2.1.47

### Fixed

- preserve remote live-session records across update restart even when the remote scan is late, so SSH Codex sessions stay in `Live Sessions` as resumable runtime sessions instead of disappearing after relaunch
- persist manual SSH session renames into the remote session metadata mirror, preventing restart-time title hydration from reverting renamed sessions back to generated or original labels
- keep KDE on the canonical `dev.yggterm.Yggterm` app id after update handoff and terminate superseded same-home GUI clients, so pinned task grouping does not split into a second Yggterm icon
- reclaim terminal focus after clicking a live/session row, including already-selected rows, so typing, spaces, Delete, paste, and scroll stay owned by the xterm viewport instead of the sidebar
- show the Live Sessions busy spinner for active Codex sessions whose terminal status line says `Working`, without reviving the stale blank-Enter/activity-spinner regression
- add a focused KDE/X11 smoke that switches sidebar sessions and proves terminal focus, literal spaces, Delete-key ownership, and scrollback after the switch
- center the app icon's warm `>_` prompt mark, regenerate the packaged PNG asset, and lock the prompt-first icon rule into `DESIGN.md`

## 2.1.46

### Fixed

- move terminal image-paste deduplication into the Rust shell path shared by browser paste events, shortcut fallback, and app-control paste requests, so a delayed duplicate event from one physical `Ctrl+V` cannot stage a second image or paste a second path
- extend the keyboard clipboard smoke to force the delayed duplicate paste path and reject any second `.png` prompt insertion or second `Image Staged` notification
- stop re-upserting the `Resuming Remote Terminal` toast once a terminal session already has a ready open attempt or completed visual resume, preventing live Codex surfaces from staying dimmed behind stale resume state
- isolate hidden retained terminal canvases with strict containment, z-order, and offscreen transforms so inactive live Codex hosts cannot visually bleed into the active terminal surface
- default the embedded xterm surface to the canvas renderer, with `YGGTERM_ENABLE_XTERM_CANVAS=0` retained as a field-test escape hatch, so fast terminal output does not burn the WebKit DOM renderer path
- refresh the vendored xterm fit/canvas assets as a matched set and load the canvas addon after opening the terminal, preserving readable WebKitGTK rows while keeping the canvas renderer active
- keep explicit terminal-focus reclaim active across transient KDE/Xwayland focus-observer false events while still clearing it on app-control background, so automation and viewport reclaim do not drop input before paste/typing

## 2.1.45

### Fixed

- make direct-install update restarts launch the replacement client as a waiter on the old GUI PID, so KDE can keep the canonical `dev.yggterm.Yggterm` app id and pinned task grouping instead of spawning a second Yggterm icon
- keep terminal `Delete` owned by the active xterm host/helper textarea, preventing stale sidebar focus state from opening a close/delete modal while the user is editing terminal input
- gate terminal `Ctrl+V`/`Cmd+V` so browser paste events and native clipboard fallback cannot both stage the same image from one physical paste
- preserve deliberate Codex/session titles against passive remote-preview and generated-cache hydration paths that were still promoting generated titles into user-visible row names
- replace the generic app icon with the warmer `Yggi` sprout-and-prompt mark, regenerate the canonical PNG asset, and document the brand/icon identity rules for KDE, Windows, and macOS packaging checks
- extend the local terminal UX checklist for duplicate paste, terminal Delete ownership, update-restart KDE grouping, and cross-platform icon identity proof

## 2.1.44

### Fixed

- launch the updated KDE/X11 desktop client with an isolated app id when an older live client from the same Yggterm home is still registered, avoiding hidden 10x10 activation windows after direct-install updates
- keep update-restart window close guarded by the force-exit watchdog so the old GUI cannot remain alive indefinitely while owning the canonical desktop app id
- stop stale-daemon version recovery from sending a daemon shutdown request; the new release now removes only the current-version socket alias and leaves the older daemon and its live PTYs alone
- require daemon socket alias reuse to match the current Yggterm version, preventing a newly installed client from binding itself to an older versioned daemon socket

## 2.1.43

### Fixed

- lock the stability-first GUI design rules into `DESIGN.md` and `docs/stability.md`, including the keyboard-proof contract for slash-command terminal regressions
- protect all recoverable live sessions during direct-install update restarts without mutating the user's explicit Keep Alive choices
- preserve deliberate session titles and summaries when passive preview/open hints arrive, so selecting a row no longer spends LLM budget or rewrites saved copy
- route native `Ctrl+V` / `Cmd+V` through the desktop clipboard path for text and image paste instead of browser clipboard fallbacks
- make context menus, Live Sessions close buttons, and keep-alive markers theme-aware and observable in app-control
- avoid synchronous settings writes on the titlebar auto-hide toggle and demote unfinished terminal-recipe drag persistence behind an explicit feature flag
- split app-control terminal input around `Ctrl+C` and require `/status` proof through real keyboard injection, avoiding the dropped-character path seen in Codex prompts
- expose `terminal_hosts[].text_tail` in full/basic app-control snapshots and update the terminal smokes so bottom-of-viewport `/status` panels are proven from state plus screenshot

## 2.1.42

### Fixed

- default KDE sessions with Wayland and Xwayland available to the X11 desktop backend unless explicitly overridden, avoiding the compositor/restart path that was still crashing Plasma after update restarts on guihost
- use a KDE/X11 transparent shell profile for direct launches so the rounded Yggterm frame no longer leaves small white square artifacts at the four window corners
- keep the direct-install desktop app id stable during update handoff, so KDE pinned icons and task grouping do not split into a second-class smoke/update icon
- make the Always on Top titlebar control set and clear KDE/X11 `_NET_WM_STATE_ABOVE` and `_NET_WM_STATE_STAYS_ON_TOP`, with app-control proof for both states
- close the Live Sessions Keep Alive context menu immediately after toggling and prove the keep marker changes without leaving the menu stuck open
- keep plain local-terminal input from showing an optimistic busy spinner after blank Enter while preserving real remote/activity indicators
- release terminal input focus when the app window is backgrounded/minimized, cutting idle terminal work on KDE while keeping refocus fast
- enforce xterm row whitespace and cursor contrast contracts so terminal spaces, TUIs, resize/redraw, and light-theme cursors stay readable in the embedded surface
- keep titlebar search typing literal slash characters while focused and keep inline rename ownership stable through slow real keyboard input
- preserve SSH machine labels separately from per-session titles so opening a session no longer mutates the machine name in the sidebar
- extend the KDE release gate with corner-pixel sampling, always-on-top X11 state proof, keep-alive menu proof, hidden-cursor TUI proof, slash search, rename, renderer whitespace, spinner, idle CPU, cleanup, and Plasma PID stability checks

## 2.1.41

### Fixed

- scope stale-daemon cleanup to the matching `YGGTERM_HOME` and skip live daemons with active clients, so old helper windows and smoke-owned clients cannot kill a newly updated KDE session daemon from another home
- trace spawned daemon child exits and cleanup decisions in the server/app-control event stream, making KDE restart and shutdown regressions diagnosable from proof bundles instead of process-list guesses
- keep `Live Sessions` as the top sidebar group while making fresh live terminals runtime-only by default; only explicitly kept sessions persist across cold starts, with a visible keep-alive marker and close confirmation
- preserve the user's sidebar visual bookmark during rename/title refresh churn, including kept-alive live-session labels after title enrichment
- reduce the terminal activity spinner and live-session snapshot nudge loop after Enter/input events, so blank Enter does not show a busy state and idle focused terminals settle quickly
- pin the Dioxus desktop dependency edge to the vendored 0.7.3 build used by the KDE desktop patches, avoiding accidental broad updates that bypass local desktop fixes
- extend the terminal UX smoke coverage for keep-alive toggles, Live Sessions close affordances, blank-Enter spinner behavior, terminal typing, and idle CPU proof

## 2.1.40

### Fixed

- keep stored local Codex transcript paths out of the promoted `Live Sessions` group, even after an explicit terminal open, so old `.codex/sessions` rows no longer turn into a wall of duplicate live terminals
- reject stored Codex transcript paths in the server/app-control live-session contract and extend the Linux/KDE smoke proof to require `stored_tree` placement, no hidden title/summary generation, and no live close affordance on stored rows
- repair Linux direct-install desktop metadata by making the canonical `dev.yggterm.Yggterm.desktop` entry visible and hiding the legacy `yggterm.desktop` entry, so KDE task grouping/pinning uses the same app id the running window reports
- harden the Linux X11 native-shape window profile so KDE keeps rounded shell corners without switching the normal path back to a higher-CPU transparent window
- defer startup background refreshes for managed CLI and remote metadata so launching Yggterm and opening a first local shell stay quiet instead of competing with terminal interaction
- disable the daemon-side passive background-copy chore by default, requiring `YGGTERM_ENABLE_BACKGROUND_COPY_CHORE=1` before it can spend CPU or generate hidden title/summary copy
- keep KDE close, terminal lifecycle, and idle-CPU proof in the release gate for this regression class, including Plasma PID stability and visible `×` affordance coverage

## 2.1.39

### Fixed

- stop the Linux direct-install integration path from forcing global Plasma shell/cache refreshes during self-update, and use the KDE-safe detach/hide close path when restarting into an installed update
- keep inline session rename commits from expanding hidden ancestors or autoscrolling to the duplicate `Live Sessions` row, preserving the user's sidebar visual bookmark
- restore the selected live-session close `×` contrast in light theme and expose its text/color in app-control so the smoke suite rejects blank close circles
- reject malformed title-generation fragments such as `How Use Skills Discovery The`, use the same low-signal gate for transcript and explicit context generation, and extend the regeneration smoke to fail low-quality title/summary output
- add focused KDE proof coverage for v2.1.38 field-test regressions: live-session tree/close affordance contrast, titlebar regeneration quality, titlebar rename, context-menu rename, and Plasma PID stability

## 2.1.38

### Fixed

- make inline session rename usable under KDE: the current title is selected once, typing overwrites instead of appending, Ctrl+A stays owned by the input, Enter commits, click-away commits, and row interaction no longer expands neighboring folders while renaming
- let the active titlebar session title and the title inside the title/summary popover enter inline rename directly, while keeping the popover chevron/action area available for title/summary details and explicit regeneration
- make explicit title/summary regeneration show immediate queued/completed feedback and prove it does not run hidden copy generation on passive row selection
- harden app-control snapshots and keyboard injection for rename, titlebar, and KDE degraded DOM paths so the smoke suite can prove selection ranges, click targets, Enter commits, corner rounding, and sidebar cursor state without guessing
- keep sidebar rows on a normal pointer cursor while idle, slightly reduce default sidebar label density, and preserve stored Codex row targeting so opening a row does not accidentally expand or activate a neighbor
- add release proof coverage for the v2.1.37 KDE notes: combined titlebar/context rename smoke, stored Codex/sidebar cursor smoke, terminal lifecycle smoke, idle CPU thresholds, rounded-corner pixel sampling, and a 180-second Plasma/kwin live watch

## 2.1.37

### Fixed

- stop cold-start sidebar selection from auto-opening the first stored Codex transcript, so a freshly updated KDE launch does not resume a session or spawn Codex before explicit user action
- open stored Codex transcript rows through the terminal path by default when they support a PTY, while keeping stale remote-scanned transcript rows out of the promoted Live Sessions group
- expose sidebar row cursor styles in app-control and use a normal pointer cursor for idle rows, so draggable sessions do not advertise drag as the primary click action
- add deterministic Linux/KDE smoke coverage for stored Codex session opening, no hidden copy generation, no startup auto-open, sidebar cursor contracts, and Plasma PID stability

## 2.1.36

### Fixed

- restore rounded KDE/X11 shell corners while keeping the Linux opaque window profile, eliminating the white corner artifacts seen after update restarts
- reduce idle CPU burn from the desktop shell by backing off app-control, live-session, background refresh, terminal-read, and WebKit memory polling loops when the app is idle
- make long `YGGTERM_HOME` paths work by moving overlong Linux daemon sockets to a short per-home runtime socket while keeping state in the real home directory
- add a Linux idle-CPU smoke and persist root-window corner pixel proof alongside screenshots, so KDE corner artifacts and fan-level idle regressions become release gates

## 2.1.35

### Fixed

- disable passive title/precis/summary generation by default and expose a copy-generation start counter in app-control, so selecting or opening sessions can be proven not to spend LLM budget unless the user explicitly regenerates copy
- add a focused Linux/KDE smoke check for the selection copy budget, alongside session/view contract proof, so future releases fail if a row selection starts hidden title or summary work
- preserve inline-rename and titlebar-search observability under KDE DOM snapshot timeouts by exposing the controlled rename value in app-control and adding a tiny action fallback for rename/menu/delete/search proofs

## 2.1.34

### Fixed

- clear copied-profile daemon socket symlink chains before shell startup pings or aliases any endpoint, so KDE/profile-copy launches stop reconnecting to the real-home daemon after updates
- keep stale remote-scanned Codex sessions out of `Live Sessions` unless the remote daemon proves an active runtime, opening old sessions as rendered previews instead of relaunching terminals or spending LLM budget
- preserve active folder/session rename inputs across background snapshots and commit inline renames only on Enter, stopping mid-typing selection resets and lost characters
- restore terminal focus/input after search, settings, titlebar, live-session close, and hot-session switching paths so local shell typing stays immediately interactive after UI navigation
- refresh stale or system-managed Codex CLI installs on local Codex launch/resume while suppressing npm update/audit/fund chatter in managed sessions
- expand the Linux/KDE smoke proof to cover titlebar search, active title/summary copy, live-session close confirmation, drag-to-folder persistence, folder rename/collapse, explicit title/summary regeneration, local runtime health, hot switching, real Codex `/status` typing, cleanup, and Plasma PID stability

## 2.1.33

### Fixed

- reject stale post-update daemons whose reported server version does not match the launched app, and stop old daemons from aliasing future versioned sockets back to themselves
- make Linux/KDE direct and smoke-owned multi-window launches use isolated GTK application ids so they do not collide with an already-running user Yggterm instance
- default Linux shells to opaque chrome and require explicit opt-in for live blur/transparency, preventing KDE/Wayland windows from bleeding through the Yggterm surface when compositor blur is unavailable
- harden the guihost X11 smoke launcher so it carries the real desktop session environment, records app-owned launch visibility honestly, and still proves terminal lifecycle behavior with Plasma PID stability

## 2.1.32

### Fixed

- harden KDE/Xwayland app-owned launches by making `server app launch --wait-visible` prove a visible app-control state instead of only client registration
- stop the KDE terminal close probe from leaving a half-closed Yggterm GUI alive, and fail the smoke if the probe panics, survives close, or forces a direct-shell fallback
- make the vendored Dioxus desktop init path tolerate duplicate init delivery, avoiding the `Virtualdom should be set before initialization` panic seen during KDE close-path proof

## 2.1.31

### Fixed

- keep live sessions promoted at the top of the sidebar with visible close affordances while avoiding duplicate local live rows in the stored local tree
- fix inline rename and titlebar search typing so focused inputs no longer reselect/collapse to the last typed character during real keyboard entry
- keep session titles and summaries stable on selection; automatic background generation is no longer triggered just by selecting a row, while explicit title/summary regeneration still works
- make folder-scoped new sessions and dragged live-session recipes persist under the chosen workspace folder instead of falling back to the root tree
- harden the Linux second-X11 smoke suite for live-session close, drag-to-folder persistence, titlebar search typing, hot local terminal switching, and real Codex `/status` typing with screenshot proof
- add a `Codex Extra Args` setting and apply it to Codex/Codex-LiteLLM launch commands, so direct installs can pass flags such as sandbox policy consistently
- write release checksum sidecars with portable artifact basenames instead of build-machine absolute paths, including native macOS and `.deb` packaging

## 2.1.30

### Fixed

- keep Windows direct-install desktop integration quiet and complete by passing normal `C:\...` paths, not `\\?\...` extended-length paths, to the Start Menu shortcut and GUI launcher creation code

## 2.1.29

### Fixed

- keep local terminal startup and typing off slow cleanup/background paths by fast-pinging the current daemon before legacy socket cleanup, removing GUI-startup cleanup work, and preserving background copy cooldowns instead of repeatedly scanning the same summary target
- stop stale PID-targeted app-control requests from being handled by a later GUI client, so remote smoke/watch cleanup requests no longer poison the next launch
- keep KDE live-session retention bounded on X11 and Wayland while preserving the promoted `Live Sessions` group and close affordances for active sessions
- make direct-install packaging more complete across platforms: Windows archives now include the mock CLI companion, Windows resource/icon generation fails soft when cross tools are missing, platform packaging prefers `cargo-zigbuild` when available, and the POSIX installer launchers avoid GNU-only `find -printf`/`sort -V`
- launch plain Windows local terminals into the real interactive `cmd.exe` prompt instead of a quoted-command error screen, and make the Windows install smoke reject that failure class from screenshot/app-control text
- harden Linux live-watch proof so a run with no successful app-control state sample is a failure instead of a false green

## 2.1.28

### Fixed

- stop manual live-session renames from being overwritten by the next background snapshot, so the sidebar title, active title, and persisted title/summary stay stable after rename and after switching away to another live session and back
- preserve multiple live shell sessions of the same kind during persisted-state restore instead of collapsing them by `(kind, host, prefix)`, so local and same-machine remote terminals stop disappearing out of the live tree during snapshot/restore churn
- keep synthetic live-session group expansion state intact across tree restores, so rename and snapshot updates stop collapsing the `Live Sessions` section while the sidebar is being refreshed

## 2.1.27

### Fixed

- reserve the titlebar lane while auto-hide is revealed, so the restored search, title/summary, session chip, and window controls push the viewport, sidebar, and right rail down together instead of floating over the content surface
- stop applying the Linux native rounded-window shape mask on Wayland, so KDE/Wayland close-path runs avoid the unstable X11-style shape/input path that could coincide with Plasma restarts and square-edge artifacts
- harden the Linux guihost proof runners with a real revealed-titlebar push assertion, targeted `--only-check` smoke runs that can skip unrelated session bootstrap, and plasmashell PID churn detection while avoiding the unstable remote-SSH `spectacle` path

## 2.1.26

### Fixed

- stop live restored remote sessions from reissuing background `server remote generation-context` SSH work on every active-session hydration tick, which was leaking file descriptors on KDE/Wayland until Yggterm died with `Too many open files` and could destabilize Plasma
- harden the Linux live desktop watcher with owned-client FD tracking, `generation-context` helper counts, and a `--reuse-existing-home` mode, so compositor-crash regressions now fail against the real restored-profile launcher path instead of only passing staged temp-home runs

## 2.1.25

### Fixed

- ship the macOS `Yggterm.app` bundle with the headless and mock-cli companions, and fail the shared bootstrap smoke unless the installed app can create a real local terminal, so release bundles stop opening into the `serializing daemon request` dead-end
- keep the wide titlebar utility actions inline on macOS and Windows instead of collapsing them into the overflow menu at ordinary laptop widths, with the shared cross-platform smoke now failing on that regression directly
- launch Windows direct installs and background helpers as real GUI/background processes instead of visible console-style helpers, so Start/search launches feel first-class and the smoke now rejects stray visible console windows after terminal creation
- harden the remote Windows and macOS runners around proxy-jump transport, multiline PowerShell execution, and real terminal-host readiness, so cross-machine proof exercises the same installed builds and workflows that manual testing uses

## 2.1.24

### Fixed

- restore the shared titlebar search shell to a real flexing field instead of a collapsed `26px` pill, so Windows and macOS fresh installs keep the same full-width idle chrome as Linux
- keep the focused search overlay and attached titlebar modal parity backed by the tightened shared smoke contract, so the broken active-search shape and `+` menu seam regressions stay caught before release

## 2.1.23

### Fixed

- force the shipped Windows `yggterm.exe` onto the GUI subsystem at link time and validate that in CI/release packaging, so Start Menu and search launches stop opening the old console-hosted second-class app path
- add an in-process macOS cached-display screenshot fallback ahead of `screencapture`, and reject blank PNGs from every macOS screenshot backend, so remote proof can capture the live app without collapsing on transparent zero-byte-equivalent window captures
- add explicit `--proxy-jump` and `--ssh-port` routing controls plus stale-asset version guards to the shared Linux, macOS, and Windows remote smoke runners, so cross-machine GUI proof no longer depends on brittle per-host `~/.ssh/config` aliases or silently re-tests old `dist/` builds
- tighten the shared titlebar search/modal smoke around focused-field geometry and attached overlay visibility, so the broken active-search pill shape and missing attached modal now fail deterministically instead of slipping through visual review

## 2.1.22

### Fixed

- reject macOS CoreGraphics window captures that silently decode to an all-zero PNG and fall back to the next capture backend, so remote proof stops accepting a black `Yggterm` window as if it were a valid screenshot
- harden the shared app-control bootstrap plus the remote macOS and Windows runners to fail on blank screenshot evidence instead of only checking that a file exists, which closes the false-green proof hole that was hiding macOS capture regressions

## 2.1.21

### Fixed

- keep an empty direct-install home visible as a real `local` root instead of rendering a zero-row sidebar, so fresh Windows and macOS installs no longer boot into a blank, unusable shell before any sessions exist
- refresh Windows direct installs with a stable `Yggterm.vbs` GUI launcher and point the Start Menu shortcut at it, so Start/search launches stop showing Yggterm as a console-hosted second-class app
- tune the shared native macOS window builder with a traffic-light inset and matching titlebar leading inset, so the unmaximized native controls sit cleanly inside the unified chrome instead of looking clipped or misaligned
- harden the remote Windows live-app and macOS smoke helpers around noisy SSH/PowerShell and attach-only control paths, so stale control transport bugs stop masking the real platform regressions

## 2.1.20

### Fixed

- replace the fragile macOS `screencapture -l` screenshot path with an app-owned CoreGraphics window capture first, while keeping `screencapture` only as a fallback, so remote app-control proof can capture the real native mac window without dying on host privacy/window-server edge cases
- expose the winning macOS screenshot backend through app-control, mirroring Windows backend reporting so cross-platform smoke runs can tell whether they captured the real native window or only fell back to a legacy path

## 2.1.19

### Fixed

- keep the empty `local` workspace root visible on fresh homes instead of collapsing the sidebar to zero rows on first launch, which was making Windows and macOS look blank and unusable before any sessions existed
- stop routing the local background managed-Codex refresh through the daemon transport during GUI startup, so first boot no longer surfaces spurious `Codex Tool Refresh Failed` notifications from fragile local socket handshakes
- promote Windows GUI launches to a first-class desktop app by setting an explicit AppUserModelID, hiding the inherited console on no-arg GUI entry, embedding a real executable icon resource, and wiring the taskbar icon from the shared shell window builder
- flush the shared macOS shell surface into the native transparent titlebar when the window is not maximized, which removes the extra inset/shadow treatment that was distorting the traffic-light area
- harden the shared bootstrap, remote Windows smoke, and remote macOS smoke so zero-row sidebars and refresh-failed startup notifications are treated as release blockers instead of slipping through as “launch succeeded”

## 2.1.18

### Fixed

- move macOS onto the shared transparent-window startup profile instead of the opaque `non_linux` path, so the next dev builds can exercise native blur/unified-chrome behavior instead of hardwiring an opaque shell
- ship the mac manual-download app bundle under a lowercase `yggterm-macos-*.app.zip` asset name so the release workflow actually uploads it alongside the other platform artifacts
- harden the remote macOS and Windows smoke runners around real release assets: suppress PowerShell progress noise for Windows zip extraction, clean stale harness-owned mac temp clients before launch, send desktop notifications around mac automation, prefer bundle-first mac launches, and prove owned clients are gone after close instead of leaking background daemons
- tighten the shared bootstrap blur gate so a platform now fails when it claims live blur support but still comes up non-transparent with no backdrop blur, and surface the real mac screenshot-capture failure instead of a misleading missing-file copy error

## 2.1.17

### Fixed

- add manual-download-friendly platform packages for the next dev releases: macOS now emits a real `Yggterm.app.zip`, while Windows now emits a `.zip` that keeps `WebView2Loader.dll` beside the shipped executables instead of relying on users to keep loose files together
- teach the remote macOS and Windows smoke runners to prefer those packaged artifacts, so cross-machine proof runs exercise the same bundle layouts users actually download instead of silently testing a nicer staging-only path

## 2.1.16

### Fixed

- harden remote Windows proof runs so startup system-error dialogs and fresh Application-log crashes are treated as release blockers instead of slipping through green screenshots
- stage macOS remote smoke launches as a real `Yggterm.app`, add native bundle icon generation for direct installs, and fail fast when the frontmost app name still leaks the raw artifact name instead of `Yggterm`
- stop cleaning up live macOS GUI clients as if they were stale Linux `/proc` entries, and move the native mac window onto a unified full-size transparent titlebar path in the shared shell layer

## 2.1.15

### Fixed

- restore local live sessions under both the local tree and `Live Sessions`, so prompt-ready local shells stop leaving an empty promoted group after restore
- keep the managed Codex tool refresh off the hot path after a successful install by persisting a refresh TTL and proving the skip path in perf telemetry
- tighten Linux WebKit memory pressure defaults so repeated same-client runs stay under the child RSS soak budget instead of drifting upward between smoke cycles
- harden the second-X11 smoke around context-menu delete recovery, maximized-start titlebar contracts, idle IO/render sampling, and X11 click-origin drift so the release gate catches real regressions without false reds

## 2.1.14

### Fixed

- add a real auto-hide titlebar contract on Linux, including hover-reveal, empty-lane drag, double-click maximize/restore, and matching right-rail motion so custom chrome behaves like a native workspace shell instead of a decorative header
- fix the `+` menu seam and adjacent title/summary chip styling so the active launcher popover keeps the same rounded visual contract as the rest of the chrome instead of collapsing into a hard edge
- harden Linux maximize/restore and rounded-corner shape handling so flush-shell chrome survives round-trips without GTK shape warnings or broken input regions
- cap repeated WebKitGTK memory growth with a document-viewer cache model plus memory-pressure settings, and block regressions with a same-client `WebKitWebProcess` RSS soak gate
- extend the second-X11 smoke bundle to prove titlebar hover behavior, sidebar entry/exit animation, modal parity, maximize layout truth, and renderer memory budgets before packaging

## 2.1.13

### Fixed

- stop restored stored terminals from re-scheduling duplicate startup bootstrap work while the retained host lease is still active
- keep titlebar search, settings fields, sidebar actions, and terminal reclaim from stealing focus from each other during live interaction, so click-drag selection and terminal refocus still work after opening settings
- restore the Linux flush-shell corner contract after maximize round-trips and lock the smoke to the real `10px` radius/root-window proof instead of a DOM-only check
- keep dark-theme terminal rows readable by overriding low-contrast inline row backgrounds in the xterm DOM theme bridge
- harden the codex smoke against screenshot/state prompt races and dispatch-coupled idle render samples while still blocking semantic churn, inactive-host input leaks, and excessive terminal I/O

## 2.1.12

### Fixed

- catch the white perimeter halo on the real root window by sampling outer edge bands, while treating XRDP-safe opaque shells as a distinct flush-window profile instead of a false transparent-window failure
- remove the Linux opaque-window halo by making the nontransparent shell frame sit flush to the window bounds instead of keeping transparent-mode inset, rounding, and shadow chrome
- recover stale local PTY runtimes for app-control send/paste flows and tighten the plain-shell smoke so a visible prompt is not considered healthy unless the runtime is still writable

## 2.1.11

### Fixed

- add a real live terminal-zoom smoke that proves zoom changes resize visible rows, preserve the retained xterm host, keep the session interactive, and restore cleanly back to 100%
- harden rounded-corner artifact detection with repeated root-window captures so transient startup flashes are recorded while persistent square-corner failures still block packaging
- apply a one-time Linux transparent-window reconfigure pulse after spawn so the fresh client comes up with stable rounded corners instead of needing a manual minimize/restore nudge

## 2.1.10

### Fixed

- catch flaky square-corner window artifact regressions from the real root window instead of letting them slip past cropped app screenshots
- harden the real `:10.0` terminal smoke so late-suite Codex TUI vitality checks use contrast-aware paintedness instead of brittle dark-pixel assumptions on the light theme
- keep the release gate honest with richer sidebar and terminal observability for focus ownership, shell-frame geometry, and renderer diagnostics while leaving the readable DOM terminal path as the default

## 2.1.9

### Fixed

- keep live-session titles and summaries consistent across the active surface, sidebar, and restored session memory instead of letting the same session render with conflicting metadata
- harden retained-terminal behavior across startup restore, hot-session switching, titlebar search/settings focus, and duplicate terminal bootstrap scheduling so live sessions stay responsive instead of drifting into reloads or launcher boilerplate
- restore native-feeling terminal chrome by fixing the `+` menu shell, block-cursor contrast/inversion behavior, and related xterm light-theme regressions that slipped through the previous dev builds
- strengthen the real `:10.0` smoke gate so it catches the repeated menu, cursor, metadata, hot-session, and bootstrap regressions before packaging while skipping external `codex-session-tui` config failures that are not Yggterm bugs

## 2.1.8

### Fixed

- make the theme editor apply changes live, remove the stale `Apply Theme` step, and preserve grain-driven shell chrome even when the theme has no custom color stops
- keep clipboard image paste failures out of the PTY surface, stage local clipboard images through the local path instead of a bogus localhost SSH upload, and strengthen the related smoke coverage
- harden the xterm embed smoke so theme-editor, clipboard-image, and Codex TUI vitality checks run together and fail on the exact regressions that slipped into the last dev build

## 2.1.7

### Fixed

- restore direct-install self-update on Linux by shipping `yggterm-mock-cli` in the GitHub release archives again, so curl-installed machines like `guihost` can actually advance to the latest published version instead of aborting during update extraction
- remove the unconditional Cairo dependency from non-Linux desktop targets and keep the CI release packager aligned with the direct installer payload, reducing cross-platform release drift and unblocking the follow-up packaging pass

## 2.1.6

### Fixed

- filter unrecoverable local/document pseudo-live sessions out of restore and persisted daemon state, so fresh debug launches stop reopening empty `Live Sessions` ghosts, blank terminal rows, and stale remote-failure toasts
- harden the embedded xterm selection contract by forcing non-selectable terminal rows/canvas on the live DOM nodes and proving `user-select: none` through app-control, so browser text-selection artifacts stop leaking into the terminal surface
- strengthen the fresh-local terminal smoke to fail on empty live-session groups, wrong sidebar placement, missing busy-spinner recovery, or browser DOM selection leaking into the mounted xterm host

## 2.1.5

### Fixed

- stop helper-style CLI commands like `server snapshot` and `--help` from accidentally falling through into desktop window launch, so debug and packaging runs do not leave stray Yggterm windows behind
- add a GUI-side daemon watchdog for long-running desktop clients, so older windows recover when their helper daemon disappears instead of silently losing terminal input later
- remove the synthetic cursor overlay and keep the native xterm cursor as the visible contract, fixing the light-theme cursor artifacts and the hidden-cursor/TUI corruption path
- harden the `/status` terminal smokes so they require a real live Codex runtime, reject shell fallbacks like `bash: /status`, and accept alternate-buffer hidden-cursor proof from restore counters when a transient frame is missed
- stop low-signal boilerplate from winning local live-shell title generation, and keep local live shells anchored under the local tree instead of drifting into a live-sessions-only state

### Added

- add an in-repo demo and changelog evidence structure under `docs/demos/`, `artifacts/demos/`, and `.agents/skills/` so preview fixes, automation work, and future `yggui` features can ship with proof bundles instead of hand-written release-note guesses

### Docs

- document the shared `yggui` changelog/demo pipeline direction, including proof bundle format, scene style, and release-page ingestion, so `yggterm` can act as the first reusable template for future YggdrasilHQ desktop apps

## 2.1.4

### Added

- add `scripts/live_mode_cycle_check.py`, an SSH-driven app-control harness that flips a live Yggterm window from terminal to preview and back again, captures screenshots at each step, and records the actual usable timings instead of relying on guesswork

### Fixed

- stop `SetViewMode(Rendered)` from forcing a synchronous remote preview refresh through the daemon, so preview switches stop turning into hidden SSH refresh work and become usable again in about half a second on guihost
- remove the remaining extra terminal wrapper styling and keep the terminal viewport as a single surface, so terminal mode matches preview mode instead of carrying a second shell frame
- disable blurred/translucent overlay effects for KDE Wayland safe mode across the shell, context menus, delete overlay, toasts, and drag ghost chrome, reducing the compositor pressure that was still destabilizing Plasma on launch
- keep startup background remote refreshes out of the visible preview/terminal mode cycle, so the release-candidate harness no longer reproduces the old notification cascade or 40-second terminal reattach path

## 2.1.3

### Fixed

- restore the titlebar session title and summary dropdown even when the active session metadata arrives ahead of the full active-session object, so the title/summary controls stop disappearing during live remote restores
- remove the extra VS Code Light+ terminal shell framing, including the blue-tinted outer border treatment, so the light xterm surface returns to a cleaner single-surface terminal view
- stop sending `exit` into restored remote Codex sessions during app shutdown, using `/quit` for `remote-session://...` terminals instead so repeated Yggterm test runs do not litter the active Codex transcript
- harden remote helper bootstrap and launch reuse so broken `~/.yggterm/bin/yggterm` installs recover automatically and startup no longer explodes into remote helper mismatch storms
- reuse per-machine remote launch metadata for sidebar/live restore flows instead of re-resolving the same SSH helper path over and over during startup and remote refreshes

## 2.1.2

### Fixed

- prioritize active remote terminal restore over background remote-machine and managed-Codex refresh work, so a relaunched live SSH/Codex session paints before sidebar and tool-update churn kicks in
- remove duplicate startup terminal remounts and hide the sidebar "Refreshing tree..." chip while terminal mode is already live, so relaunches stop bouncing the terminal surface and shoving the tree around for no user benefit
- trim the GNU Screen resume path for remote Codex sessions and keep terminal reads on the dedicated terminal worker path, reducing the visible lag between xterm bootstrap and first meaningful remote output
- cache remote `yggterm` binary resolution across startup bursts instead of re-probing the same host repeatedly, cutting needless SSH round-trips during startup and remote refreshes
- make perf, trace, and UI telemetry appends atomic so `perf-telemetry.jsonl`, `event-trace.jsonl`, and UI telemetry stay machine-readable under concurrent startup and background activity
- strengthen the built-in VS Code-style light terminal palette so Codex content reads with clearer separation instead of washing into a flat white terminal slab

## 2.1.0

### Added

- add `server app state`, `server app focus`, and `server app screenshot` as the first SSH-reachable YggUI app-control verbs, so a running desktop client can be inspected and driven through its own control plane instead of external desktop guesswork

### Fixed

- replace the Linux app screenshot path with a native WebKitGTK surface capture, so Yggterm can screenshot itself without depending on `spectacle`, `gnome-screenshot`, `import`, or DOM-to-canvas fallback code

## 2.0.29

### Fixed

- switch the light xterm theme to a VS Code-style light palette, so Codex terminal surfaces regain the expected input-region contrast instead of blending into a flat white canvas
- tighten sidebar row spacing and trim the adjacent tree icon size slightly, so dense remote/session trees read more like a workspace navigator and less like a roomy file browser

## 2.0.28

### Fixed

- stop biasing in-app toast notifications to the left when a right rail is open, so progress and clipboard notifications stay visually centered in the window
- collapse the preview header summary down to the stored precis once the preview body scrolls, so long summaries stop dominating the top of the session while reading deeper into the thread
- stop re-running sidebar active-row auto-scroll on every reactive update, which was forcing the tree back to the current session and causing the flicker/dancing bug while trying to browse elsewhere
- retune the light xterm palette toward a cleaner GitHub-style base so Codex composer surfaces regain visible contrast instead of blending into the terminal background

## 2.0.27

### Added

- add `server screenshot app [output_path]` so a live Yggterm window can capture itself on demand, letting remote debugging and support bundles include the actual in-app state instead of guessing from the desktop around it
- make the screenshot capture path cross-platform with Linux, macOS, and Windows native backends plus a frontend fallback, so the same tracing workflow can travel with Yggterm instead of depending on one host compositor setup

### Fixed

- centralize the shipped icon assets behind one canonical SVG-plus-generated-PNG workflow, so window chrome, desktop integration, and future `yggui` apps stop drifting onto different icon artwork again
- expose a reusable `yggui` window-icon loader from PNG bytes, so future apps using the shell layer can plug in their own icon without copying the decode boilerplate or falling back to stale raster assets

## 2.0.26

### Added

- add an always-on `event-trace.jsonl` probe stream under `~/.yggterm`, with timestamped GUI, daemon, remote-session, managed-cli, and UI-surface events that can be tailed live without attaching a debugger
- add `server trace tail`, `server trace follow`, and `server trace bundle --screenshot` commands so sluggish runs can be inspected remotely over SSH and bundled with recent perf telemetry, UI telemetry, daemon state, panic logs, and a best-effort screenshot
- mirror high-value UI telemetry events into the shared trace stream so slow tree, preview, and session-open flows can be correlated against the daemon-side work instead of guessing across separate logs

### Fixed

- rotate the event trace automatically once it grows past a safe size, so long-running dogfooding sessions keep probes enabled without the log itself becoming a new source of startup or IO drag

## 2.0.25

### Fixed

- scope remote Codex session discovery to the actual SSH login user's `~/.codex`, so a machine no longer advertises sessions from a different account that the selected SSH target cannot resume
- preserve `remote-session://...` restore identity for cached live remotes even when the scanned session has disappeared, so launch prep still takes the remote resume path instead of silently downgrading to the wrong attach flow
- fall back from `codex resume <id>` to the interactive `codex resume` picker when a saved remote session ID is gone, keeping the terminal alive instead of closing the SSH tab on a stale restore

## 2.0.24

### Fixed

- keep only `yggterm.desktop` visible in Linux menus while leaving `dev.yggterm.Yggterm.desktop` as a hidden compatibility entry, so KDE no longer has two equally named menu candidates fighting over icon resolution
- force KDE desktop caches harder during integration by clearing stale per-user sycoca/icon caches, rebuilding with `--noincremental`, and nudging Plasma to refresh the current shell after the desktop files change

## 2.0.23

### Fixed

- point both Linux desktop entries at the shipped SVG file directly instead of relying on icon-theme name lookup, so KDE panel and menu paths can render the same icon artwork that already shows up correctly in desktop grid views

## 2.0.22

### Fixed

- disable the crashing GTK accessibility bridge by default on Linux unless `YGGTERM_ENABLE_ACCESSIBILITY=1` is set, which keeps guihost-style KDE/Wayland launches from dying in `libatk-bridge` before the window appears
- add a `yggterm.desktop` compatibility entry alongside `dev.yggterm.Yggterm.desktop`, plus extra SVG icon copies, so KDE menu and launcher lookup has both the strict desktop-id path and the plain legacy name available
- make direct-install launchers and packaged wrappers carry the same Linux accessibility guard before GTK/WebKit boot, so launcher/menu starts behave like direct binary starts instead of crashing differently
- ship `yggterm-mock-cli` in release archives, direct installs, and the `.deb`, so native startup, daemon, and integration issues can be diagnosed with the same installed tool users have on their machines

## 2.0.21

### Fixed

- corrected the shipped PNG icon so the runtime window icon and KDE launcher icon finally match the canonical SVG artwork instead of showing the broken raster fallback
- aligned Linux desktop integration around the `dev.yggterm.Yggterm` desktop identity, including duplicate icon names for the desktop file and theme cache refreshes that KDE can actually resolve
- replaced the old hide-on-close desktop behavior with a real client shutdown path, so closing one live client no longer leaves a hidden stale process behind
- kept restart-into-update from tearing down the daemon in between client handoff, so a client restart does not unnecessarily kill running sessions
- added a lightweight `--version` / `-V` CLI path so launcher and diagnostic checks do not accidentally boot the full GUI

## 2.0.20

### Fixed

- replaced the direct-install Linux launcher with a stable wrapper that reads `install-state.json`, so stale symlinks can no longer leave the desktop entry or shell command pinned to an older broken binary after self-update
- made direct self-update hand desktop integration refresh to the freshly installed binary, instead of trusting the older running binary to rewrite launchers and icons correctly
- aligned the shipped PNG window/launcher icon asset with the canonical SVG source so the runtime icon and installed desktop icon stop drifting
- stopped remote scan helper commands from panicking on broken stdout pipes during startup and shutdown races

## 2.0.19

### Fixed

- normalize remote machine aliases during restore and connection so alternate host aliases map to canonical machine identities consistently, improving remote session continuity across reconnects.

## 2.0.18

### Fixed

- make Linux direct installs register the desktop launcher like a direct app instead of a distro package: stable `Exec` via `~/.local/bin/yggterm` and a stable absolute `Icon` path under `~/.local/share/yggterm/direct/`
- keep the theme/pixmaps icon copies as fallback, but stop relying on KDE theme-name resolution alone for the primary launcher icon
- publish release checksum sidecars consistently so direct self-update does not fail on missing `.sha256` assets
- only shut down Yggterm server sessions when the last live client closes, so closing one of multiple open windows no longer tears down the others
- treat Linux termination signals like a graceful close path too, so KDE panel/taskbar close does not bypass daemon shutdown semantics

## 2.0.17

### Fixed

- make remote Codex discovery resilient when an SSH target logs in as a different user than the one that owns the session archive, so default `~/.codex` scans still find machine-wide homes like `/home/user/.codex`
- keep `yggterm-headless` robust for root-login remotes by letting the remote scan path fall back to real machine user homes instead of reporting a misleading healthy `0 sessions`

## 2.0.16

### Fixed

- make stale `offline` SSH machines refresh again on startup instead of being treated as already-known forever
- add a cooldown to automatic remote machine refresh retries so a bad host does not spin forever
- refresh Linux desktop integration more aggressively for KDE by installing the themed icon into `pixmaps/` and forcing both icon and desktop menu cache updates
- keep direct self-update installing `yggterm-headless` alongside `yggterm`

### Docs

- added a standalone product thesis in `PRODUCT_THESIS.md`
- rewrote the README opening to better explain the core user, pain, and wedge
