---
name: yggui-app-control
description: Drive end-to-end agent automation against the live yggterm desktop — screenshots, app state, telemetry streams, terminal spawn/send, kill+relaunch — so the agent can build, deploy, test, and reflect without the user touching the GUI.
---

# YggUI App Control

This skill is the agent's hands and eyes on the live yggterm desktop. Use it to:

1. **Observe**: screenshots, `app state`, `app rows`, `server snapshot`, `server trace tail` — anything the user could see by looking at the screen, you can see programmatically.
2. **Drive the app**: `app open <session>`, `app terminal new`, `app terminal send <session> --stdin`, `app maximize`, `app resize-window`, `app session remove` — anything the user could do with mouse/keyboard, you can do via these commands.
3. **Restart loop**: kill the GUI (SIGTERM), `app launch` a fresh one, screenshot, probe — the full build → deploy → restart → verify cycle without handing back to the user (see [`feedback-agent-restart-test-loop`] in memory).
4. **Reflect / test hypotheses**: spawn a fresh terminal, run a probe command (`codex resume <id>`, `for i in {1..500}; do echo line $i; done`, etc.), screenshot, query state — verify behavior on the live system rather than reasoning from code alone.
5. **Verify before claiming shipped**: per CLAUDE.md, "compiled binary on disk + passing unit tests" is not proof. Exercise the affordance live via this skill and quote the evidence (screenshot path, state field value, telemetry event) in the user-facing report.

This was the explicit design intent: yggterm is agent-first controllable for everything from a remote console.
The authenticated browser-polishing friction and desired platform primitive are
recorded in `docs/agent-browser-workflow-retrospective-2026-08-27.md`.

## ⛔ FIRST DECISION: read a background row without moving the user's viewport

Before the first `app open`, decide whose viewport the command targets.

- **Content-only inspection:** prefer session-addressed verbs; they do not
  select the row: `server app web read|eval|screenshot --session <path>` and
  `server app terminal read-buffer <path>`.
- **A viewport is genuinely required:** start a named shadow first, then pass
  `--client <shadow>` to every `open`, view switch, state probe, screenshot,
  search, or pointer action. The complete recipe and teardown duty are in
  "THE SHADOW-PROBE LAW" below.
- **Never run an untargeted `app open` as an inspection step.** It routes to the
  active client and visibly changes the user's selected row. This remains true
  when the target is an existing Ychrome row.
- **`--view preview` is the agent-transcript/document plane, not a Ychrome
  page.** A native libyggterm browser surface is composited over its shell row
  while that row remains in `Terminal`. Current builds safely adjust an
  impossible preview request back to `Terminal`; older builds expose a dead
  terminal-transcript placeholder, so omit `--view` when opening an app row.

Canonical quiet Ychrome read:

```bash
yggterm server app web read --as readable --session <ychrome-row>
yggterm server app web screenshot <scratch.png> --session <ychrome-row>
```

For repeatable authenticated browser QA—or when the prepared native surface is
`no_webview`, reclaimed, or cold—use Ychrome's agent engine instead of
foregrounding the row:

```bash
~/.local/bin/ychrome ctl open url=https://example.test profile=<prepared-profile>
~/.local/bin/ychrome ctl wait page_id=<id> 'until={"idle_ms":800}'
~/.local/bin/ychrome ctl eval page_id=<id> js='document.body.innerText'
~/.local/bin/ychrome ctl shot page_id=<id> --out <scratch.png>
~/.local/bin/ychrome ctl close page_id=<id>
```

The ctl page is **not the user's literal visible tab**. It is an offscreen peer
that reuses the same named profile, cookie jar, egress, blockers, and identity;
that is what makes it suitable for release proof without changing the user's
selected row or tab. Close the temporary page. On non-login SSH shells,
`ychrome` may not be on `PATH`; use the installed absolute path rather than
concluding the command is absent.

⛔ Do not blindly treat `web ensure` as a recovery primitive for a prepared
authenticated page. A cold post-restart surface can report `no_webview`, queue
a rebuild, and answer from `about:blank`. If preserving the exact visible tab
matters, stop and report that fact; if the task is browser QA, use the ctl
engine with the prepared profile.

⚠ `ychrome ctl shot region=full` captures the root document's scroll extent.
Apps with an inner scrollport can still return one viewport. Scroll the changed
heading into view (or target its element) before taking the proof screenshot.

## ⛔ BEFORE YOU RESTART THE GUI: the presentation policy binds you

This skill hands you `app launch` and the kill-and-relaunch loop. That power is
exactly how the user's GUI has repeatedly ended up running as something nobody
chose. **Read `docs/presentation-policy.md`.**

- **Never launch or relaunch the user's GUI with a `PRESENTATION_VARS` variable
  set** — `GDK_BACKEND`, `LIBGL_ALWAYS_SOFTWARE`, `GALLIUM_DRIVER`,
  `WEBKIT_DISABLE_DMABUF_RENDERER`, `WEBKIT_DISABLE_COMPOSITING_MODE`,
  `YGGTERM_WEB_SURFACE_UNDER_GLASS`, `GST_PLUGIN_FEATURE_RANK`,
  `YGGTERM_ENABLE_XTERM_CANVAS`. `app launch` with a clean environment is the
  only sanctioned way to bring their GUI back.
- **What you learned under Xvfb does not travel.** Headless sway and Xvfb are
  X11, so `GDK_BACKEND=x11` is correct there and WRONG on the user's Wayland
  desktop. Restarting their GUI with it has cost hours, more than once. To test
  an arm, use `scripts/underglass-sandbox.sh` — a throwaway GUI with its own env
  and its own daemon.
- **A relaunched GUI inherits the DAEMON's environment**, and the daemon can be
  days old with a frozen env. After any relaunch, confirm the arming from the
  `gui/startup/linux_desktop_backend_policy` trace event — NOT from
  `/proc/<pid>/environ`, which cannot see `set_var` after exec.
- **"Is it XWayland?"** is answered by counting X11 sockets in
  `/proc/<gui-pid>/fd` (must be 0) and finding the GUI on `wayland-0` in
  `ss -xp`. An empty `xwininfo` means the instrument failed, not that the answer
  is no.

## Scope — Dioxus DESKTOP surface only (observability + automation, by agents for agents)

This skill is an agent's "human eye + keyboard/mouse" for a **Dioxus desktop UX**: select an element (like a cwd-tree pick), navigate, screenshot the running app, measure animation/timing, iterate a feature — and when a flow repeats, write it as an **ad-hoc automation script, check it in, and rerun it** (a first-class record→replay "Macro" affordance is a future TODO, not built yet).

- **Two capture layers** (both faithful as of 2.8.0): **app-level** via `app screenshot` (the yggui/webview surface) and **OS-level** via the compositor (on KDE Wayland, Spectacle — see `finding-app-screenshot-unfaithful-on-wayland` in memory; the capture force-activates yggterm and refuses to capture any other window).
- **Web UX is OUT of scope.** Driving a web app (e.g. samplers / samplenotes-webapp running in Chrome) is the job of the **separate agent-browser CLI skill**, not this one. Clear lanes: this skill = Dioxus desktop; browser skill = web.

> **⚠ 2026-10-07 server-a OOM tragedy — read before agent-browser.** Leaked
> agent-browser chromium trees (~1.1GB each, never terminated) exhausted
> server-a's 512GB RAM; the kernel OOM-killed the host and the fleet lost SSH
> (dev/practice/oc down at the banner). **Prefer ychrome** for web automation.
> If agent-browser is actually required: the session is not done until
> the browser is DEAD and VERIFIED — terminate, then `pgrep -c chromium` on
> the host must return to its pre-session baseline. Full story: the msggraph
> `infra/meta` incident post about the browser leak (title redacted; 2026-10-07); also recorded in the data-fabric skill.
- **Today this drives yggterm.** It generalizes to any Dioxus desktop app only once app-control is extracted into a reusable crate (`finding-yggui-app-control-not-reusable` in memory) — relevant when samplers / samplenotes-webapp ship desktop builds, not now (they're webapp + Android in the current prototyping phase).

## Notifications and audio alerts — `server app notify` (WIRED 2026-08-03 · `--session` + honest bars 2026-08-06)

**The one door anything uses to reach the human.** An agent, a `/loop` waking up, a
cron job, a delegate session, or any libyggterm app raises a notification the same way,
so a toast from a background agent and one from the app itself are the same object and
the human cannot be made to care which sent it.

### ⛔⛔ FIRST: an untargeted notify lands on the USER'S SCREEN (burned 2026-08-06)

`notify` is a **mutating** verb, and the router's rule for mutating verbs with several
live workers is *prefer the ACTIVE-role client* — which is his GUI. That preference is
deliberate (`choose_app_control_pid`: shadows exist so agent probes stay off his seat,
and the symmetric guarantee is that his own untargeted verbs keep reaching his own
screen). The consequence for us is blunt: **an agent testing notifications without a
target is not testing anything, it is posting to the seat the human is sitting at.**
That happened today and left stray cards on his panel for him to dismiss by hand.

```bash
# ⛔ WRONG — this is a toast on his desktop, not a test
yggterm-headless server app notify "probe" "does the bar draw?"
# ✅ RIGHT — your own shadow, his screen untouched
yggterm-headless server app notify "probe" "does the bar draw?" --client agent-1
```

**Rule: every notify you raise to verify your own work carries `--client <shadow>` or
`--pid <shadow-pid>`. Only a notification genuinely FOR him goes untargeted.** And if
the shadow is the only registered client, an untargeted notify routes there instead —
so "it worked once without a flag" proves nothing about the next run. Name the target.

### The flags

```bash
yggterm-headless server app notify "<title>" "<message>"
    [--tone info|success|warning|error]  # unknown word REFUSED, never defaulted
    [--session <session-path>]           # clicking the card body goes THERE
    [--job <key>] [--progress 0..100]    # upserts ONE row instead of stacking N toasts
    [--persistent]                       # stays until dismissed
    [--silent]                           # suppress the chime for this one
    [--in 90s|10m|2h] | [--at 07:30]     # the alarm clock
    [--client <name> | --pid <pid>]      # WHOSE screen. Read the trap above
```

- Title and message are positional as shown, or `--title`/`--message`; the positional
  form wins when both are given. **An empty title is refused** (`empty_title`) — a toast
  with no title is a rectangle that says nothing.
- `--tone warn` is accepted as an alias for `warning`; no tone at all means `info`.
- **`--in` beats `--at`** when both are passed. A bare `--in 90` is **seconds**;
  `--at 07:30` is local-clock and resolves to the NEXT occurrence, so 07:30 typed at
  23:00 means tomorrow morning.
- Both binaries (`yggterm` and `yggterm-headless`) parse this with the same reader and
  route through one owner, so the two cannot grow two spellings of "warning".

It fans out three ways at once, each gated by the user's own setting: an in-app toast,
a real desktop notification, and a synthesized chime. **⛔ `--silent` may only SUPPRESS.
There is deliberately no way to force sound on for a user who turned it off.**

**Refusals are named and exit non-zero** (`unknown_tone`, `empty_title`), because a
notification verb that silently does nothing is indistinguishable from a human who
missed the toast. An unknown tone is refused rather than defaulted: a typo that quietly
downgraded an `error` to `info` would make the one notification that mattered look like
the ones that did not. ⚠ Tone is checked BEFORE the title, so a call that is wrong in
both ways reports `unknown_tone` and you fix the title on the second run.

### Recipe 1 — "I finished, here is the result", pointing at your own row

⛔ **A notification with no `--session` is a dead end for the reader.** On a 42-row
sidebar, "the crawl finished" without a pointer is a report about a place he then has
to go and find, which is most of what the message costs him. Clicking the card body
opens the row (routed through the same pair a sidebar click uses); the X dismisses and
never navigates; a card with no source stays inert and shows no pointer rather than
promising a journey it cannot make.

⚠ **`$YGGTERM_SESSION_ID` is NOT the row path — do not paste it.** Inside a row the
daemon exports its OWN key (`cc-runtime://8ae74690-…`), while the GUI on another
machine knows that same session as `remote-cc://dev/8ae74690-…`. Same UUID, different
scheme, plus a machine segment. Resolve it against the rows the GUI actually has:

```bash
UUID=${YGGTERM_SESSION_ID##*/}                      # works for cc-runtime:// and local://
ROW=$(ssh "$LIVE_HOST" '~/.local/bin/yggterm server app rows' \
      | python3 -c "import json,sys;print(next(r['full_path'] for r in
          json.load(sys.stdin)['data']['rows'] if r['full_path'].endswith('$UUID')))")
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app notify 'Crawl finished' \
    '412 rows, 3 refused — details in this session' --tone success --session '$ROW'"
```

A session spawned by `terminal new` hands you the right string directly: use the
response's `data.session_path`, which is the row path by construction.

### ⭐ SEAT THE ROW AT CREATION — never create-then-reorder (3.0.45)

The owner's standing requirement, after he dragged a mis-seated row into place by
hand: *"From now on, we need to spawn session at the exact row we want."*

```bash
# The DURABLE form: a number stored on the row. Survives a restart and every
# re-title, and later spawns seat themselves relative to it.
yggterm-headless server app terminal new --kind claude-code --outline 6.1 \
    --purpose "…" --no-activate --title "6.1 yggterm: probe"

# The POSITIONAL form: land directly below this row, no claim about tomorrow.
yggterm-headless server app terminal new --kind shell --insert-after "$ROW"
```

⛔ **Read `data.seat.honoured` in the reply.** It is RE-READ from the order the
GUI holds, not echoed from your request, so `false` means the row is not where
you asked — check `seat.live_index` and `seat.seated_after`.

⛔ **`--outline` and `--insert-after` together are refused BY NAME**, before the
row is created, and so is a prefix the sort cannot read (`--outline lobe-2`).
Nothing is ever half-placed.

**Numbering a row that already exists**, and re-sorting when reality drifted:

```bash
yggterm-headless server app session outline "$ROW" 6.1   # empty prefix clears it
yggterm-headless server app sessions sort --dry-run      # show the order it would apply
yggterm-headless server app sessions sort                # apply it
```

The sort compares dotted segments as **integers** (`1 · 1.1 · 2 · 10`, never
`10 < 2`), places unnumbered rows last and stably, and is idempotent — sorting a
sorted list reports `changed: false`, which is a success, not a no-op to chase.

### Recipe 2 — a long job reporting progress through ONE row

`--job <key>` UPSERTS: call it as often as you like and the same card is rewritten
instead of N cards stacking up and burying everything else.

```bash
for pct in 0 25 50 75; do
  yggterm-headless server app notify "Reindexing cogs" "$pct% — labs shard" \
      --job cogs-reindex --progress "$pct" --session "$ROW"
  ... work ...
done
yggterm-headless server app notify "Reindexing cogs" "done — 8,412 docs" \
    --job cogs-reindex --progress 100 --tone success --session "$ROW"
```

What the code does that the flags do not say:

- **A `--job` card is ALWAYS persistent**, whether or not you pass `--persistent`. It
  stays until dismissed, which is what a progress row has to do.
- **A `--job` card never chimes**, and it raises a system notification only on the
  FIRST tick. So `--silent` is redundant here — a job is already quiet by construction.
- **`--session` on a job never clears.** Omit it on a later tick and the card keeps the
  session it learned earlier; pass it once you know it and the card becomes clickable
  from then on.
- **Finish the job** with a last call at `--progress 100` (and `--tone success`), or the
  card sits at whatever fraction it last saw and reads as wedged.

### Recipe 3 — `--progress` is now the ONLY thing that draws a bar

Fixed 2026-08-06 (`174f404b`). The bar used to be drawn for `persistent ||
progress.is_some()`, and with no value the component rendered a **static 44% fill** —
so nearly every bar the user had ever seen in yggterm was that fake one, frozen just
short of half and indistinguishable from a stuck job. The component now takes an `f32`,
"no value" is not a state it can be asked to draw, and **a bar means what it says**.

⇒ **`--progress` without `--job` is silently dropped** — it is only read on the job
path, so a one-shot with a percentage neither coalesces nor draws a bar. If you want a
bar, you want a `--job`.

### Recipe 4 — `--silent`, and when it earns its place

`--silent` suppresses the chime for one notification and cannot ever force one on. Use
it for **frequent or low-value** traffic that should be visible but not audible: a
`/loop` posting "woke, nothing changed", per-file results in a batch, a heartbeat you
want on screen for later reading. Anything he must act on keeps its chime.

### Recipe 5 — the alarm clock, and its honest limit

```bash
yggterm-headless server app notify "Stand up" "" --in 45m
yggterm-headless server app notify "Call the bank" "before they close" --at 15:30
```

⚠ **The timer lives in the running GUI process, so a GUI restart forgets it.** The
reply says so itself (`scheduled:true` + a `note` field, and `delivered:false` — a
scheduled call is not a delivered one, so do not assert on `delivered`). Anything that
must survive a restart belongs in a cron entry that calls this verb, not in a long
`--in`.

### Use it for / not for

**For:** a long job that needs his attention, a `/loop` reporting that it woke and found
something, a delegate session that hit a question, a finished piece of work with a
pointer to its row, an alarm. **Not for** chatter: every notification spends his
attention, which is the scarcest input on this fleet.

⚠ It is a NOTIFICATION, not a dialog: it informs and cannot ask. Anything needing an
answer belongs in a modal the shell owns.


## Live Host

**`scripts/ygg-live-host.sh` is the one answer to "which host is the live GUI on?"**
Every recipe below opens with it, and nothing else may answer that question. It
resolves in order: `$YGG_GUI_HOST` → a GUI on this machine → the cached alias
*verified by one probe* → parallel discovery over ssh/daemon candidates → the
cached alias unverified (the GUI is down, and that name is still how you reach
the host to start it). It exits non-zero naming the sources it tried rather than
printing an empty string, because an empty `$LIVE_HOST` makes
`ssh "$LIVE_HOST" cmd` run cmd **locally** — hence the `|| exit 1`.

⛔ **Do NOT `cat .agents/config/live-host`.** That path is gitignored, so it
exists only on the machine whose name it holds — which is the one machine that
never has to be told. Every headless checkout died on the recipe's first line
with `No such file or directory`, and sessions run headless. The file is the
resolver's **cache**, not the source of truth.

The yggterm binary on that host is `~/.local/bin/yggterm`.

```bash
LIVE_HOST=$(scripts/ygg-live-host.sh) || exit 1
```

## ★★★★ WHY THE SHADOW SESSION EXISTS — it is a DEVELOPMENT SURFACE, not just a probe

**User-stated intent, 2026-08-04, written down because an agent kept missing it:**

> *"terminal shadow/cobrowse sessions (attached/detached from GUI sessions) were made [so] you
> agents [can] co-develop TUI/terminal UX with agents having a first class human life surface
> control idea and can automatically iterate without the human interfering."*

The shadow client is usually reached for as a **read** instrument — take a screenshot, check a row,
confirm a session is alive. That is the smallest thing it does. Its actual purpose is to give an
agent **the same surface a human sits in front of**, so the agent can develop *against the human
experience* instead of against an API, and **iterate to a fix without the human in the loop**.

**Three distinct uses. Reach for all three, not just the first:**

| use | what it means | why an API can't do it |
|---|---|---|
| **Observe** | screenshot, `app state`, row order | (the familiar one) |
| **★ Co-develop TUI/terminal UX** | change a keybinding, a status line, a paint path — then *sit in the surface* and use it as a human would, at human cadence, and iterate | Terminal UX is emergent: cursor placement, repaint flicker, what the eye lands on. No state dump tells you a layout is unpleasant to use |
| **★ Drive a third-party TUI to extract what it knows** | launch someone else's full-screen CLI in a PTY, type into it, read its screen | The tool has no API. **The screen IS the API** |

**The third use solved a real problem the same day this was written.** Every agy quota claim in the
spindles campaign had been *inferred* from where runs stopped — a mysterious "5.79-day wall"
nobody could predict. agy publishes the numbers itself behind an interactive `/usage` screen, and
nothing was reading them because nothing thought to **drive the TUI**. One PTY + `/usage` +
read-the-buffer immediately overturned two standing beliefs (there are TWO limits, weekly and
5-hourly; a whole model pool sat 100% unused). ⇒ **When a CLI "won't tell you" something, ask
whether it tells a human. If it does, drive it.** (`~/data/spindles/bin/cg_agy_usage.py` is the
worked pattern: `pty.fork()` + `TERM` + `TIOCSWINSZ` + inject + strip ANSI + parse, raw kept.)

★★ **THIS INCLUDES CLAUDE CODE ITSELF — an agent CAN read its own account's quota.** The reflex
is to say *"`/usage` is a client-side command inside my own process, so I can't call it; ask the
human."* **That reasoning is wrong and was corrected by the user within minutes of being written
here.** You do not drive *your own* process — you **spawn a second one**: PTY a fresh `claude` in
a scratch dir, inject `/usage`, read the status line, exit. Same recipe as any other TUI.

    You've used 95% of your weekly limit · resets Aug 6, 10:30am (Asia/Kolkata)

The same read also yields the CLI version, the active model, the effort level, the plan, and the
org — none of which the agent's own context reliably carries. ⚠ It costs no model call (a slash
command is local), so the "don't burn quota to measure quota" worry is unfounded.
⇒ **THE GENERAL LESSON, worth more than the recipe: "I am inside it, therefore I cannot observe
it" is a false constraint.** A second instance is an outside vantage point. Before declaring any
surface unreachable, ask whether a *fresh* instance of it would answer.

★ **DREAM AND IMPLEMENT AS YOU GO (user directive, 2026-08-04).** The same standing instruction
that governs ychrome applies here: while working a task on this surface, **propose and build the
verb you wished existed** rather than routing around its absence. Most of the verbs that make this
skill useful were added exactly that way, mid-task. A missing affordance is a work item, not an
excuse to hand the task back.

## ★★★ TUI UX development loop — pixels, PTY frame, and control together

For a full-screen TUI, the terminal is the product surface. Use yggterm's
three witnesses as one loop: the **faithful screenshot** answers what a human
sees, the **daemon PTY frame** answers what the TUI actually painted, and the
**control verb** exercises the same input path a human uses. This is the
OpenCode/zcode-tui development recipe (added 2026-09-08 after the zcode-tui
polish pass):

1. Create or reuse a named shadow and put all captures in disk-backed scratch:

   ```bash
   LIVE_HOST=$(scripts/ygg-live-host.sh) || exit 1
   RUN="$HOME/.yggterm/scratchpad/tui-ux/<run-name>"
   ssh "$LIVE_HOST" "mkdir -p '$RUN'"
   ssh "$LIVE_HOST" 'cd ~/gh/yggterm && ./scripts/shadow-client.sh start --name tui-ux'
   ```

2. Spawn the TUI in a background row with `--no-activate`, then open that row
   on the named shadow. Use the user worker (`--pid` or `--client`) for the
   create/send action when the shadow role refuses ownership; never foreground
   a reference or work row on the user's GUI.

3. Capture both sides at each checkpoint. `server snapshot` is the daemon's
   authoritative `live_sessions[].terminal_lines`/`pty_cols`/`pty_rows`
   witness; `server app screenshot … --pid <shadow-pid>` is the pixel witness.
   Read the screenshot response's `capture_faithful` and `paint_frame` fields.
   A raw `script` capture is a frame-diff stream, not a layout image.

   ```bash
   ssh "$LIVE_HOST" 'yggterm-headless server snapshot' > "$RUN/pty.json"
   ssh "$LIVE_HOST" "yggterm-headless server app screenshot '$RUN/frame.png' --pid <shadow-pid>"
   ```

4. Drive the TUI only after reading its current PTY frame. For a state-
   controlled OpenTUI composer, text plus Enter may arrive before React commits
   the draft; exercise both the realistic two-write path and the fast burst
   path when that is part of the bug:

   ```bash
   printf '/sessions' | ssh "$LIVE_HOST" \
     'yggterm-headless server app terminal send <row-path> --pid <action-pid> --stdin'
   sleep 1
   printf '\r' | ssh "$LIVE_HOST" \
     'yggterm-headless server app terminal send <row-path> --pid <action-pid> --stdin'
   ```

   Re-read `server snapshot` and take another faithful screenshot after every
   transition. `accepted:true` proves only that bytes were written; the frame
   and pixels prove that the TUI consumed them.

5. Compare the work against the reference in the same PTY geometry and the
   same task path: launch/home, `/sessions` picker, selected session, composer,
   theme dialog, and any transient state. Record the build/commit, PTY size,
   theme, input sequence, daemon frame, and screenshot path. `captureCharFrame`
   from `@opentui/react/test-utils` belongs in deterministic tests; yggterm
   screenshots and PTY frames belong in live acceptance. Neither replaces the
   other.

Stop the shadow and leave the work row only if it is intentionally part of the
user's workflow. For a proof row, remove it and verify both the row and its
process are gone; a successful removal response alone is not proof.

## ⛔ THE SHADOW-PROBE LAW (user-directed 2026-07-23) — probe through the shadow client, never the user's GUI

Any probe that changes what the viewport shows — `app open`, view switches,
search, session inspection — MUST run against a **shadow view client**, not the
user's GUI. The user reported the foreground-driving probes directly ("can't
you use the agent control client mode — we built it for exactly this") and the
answer is yes, it works end-to-end.

**The shadow is a FIRST-CLASS tool (user ruling 2026-07-23):**
pixels-of-a-non-active-view is the most load-bearing bug-bash instrument that
does not disturb the user — don't treat it as a last resort. ⚠ Platform note
(same ruling): the `--client`/role model is platform-neutral; sway+grim is
only the LINUX backend of the shadow-view concept. yggterm is heading to
Windows/macOS (and Android/iOS in a private repo), so never let core-plane
code grow a compositor dependency — new shadow work goes behind a
per-platform backend seam.

```bash
# One-time per work session (idempotent; reuses a running shadow):
ssh "$LIVE_HOST" 'cd ~/gh/yggterm && ./scripts/shadow-client.sh start --name agent-1'

# Then aim every viewport-changing verb at it:
ssh "$LIVE_HOST" '~/.local/bin/yggterm server app open <session-path> --client agent-1'
ssh "$LIVE_HOST" '~/.local/bin/yggterm server app state --client agent-1'
ssh "$LIVE_HOST" 'cd ~/gh/yggterm && ./scripts/shadow-client.sh capture /tmp/shadow.png --name agent-1'

# Tear down at session end (the ritual's dangling-process duty):
ssh "$LIVE_HOST" 'cd ~/gh/yggterm && ./scripts/shadow-client.sh stop --name agent-1'
```

- ✅ **IT WORKS FROM INSIDE A YGGTERM SESSION AGAIN (fixed 2026-08-01).** The
  launcher used to default through `YGGTERM_BIN`, which the daemon exports into
  every PTY it owns as ITS OWN executable — so in any agent's row it launched
  `yggterm-headless` and died with "only supports server subcommands" (or, on a
  hot-restarted daemon, chased a `… (deleted)` path and reported "yggterm binary
  not found"). Every in-session agent hit this, and the only alternative left
  was the user's live GUI — the exact thing this law forbids. Resolution now has
  one owner, `scripts/lib/gui-binary.sh`: it probes each candidate's own
  `--help` for a GUI-only command and refuses a headless build by name.
  **Override with `YGGTERM_GUI_BIN=<path>`, never `YGGTERM_BIN`.**
- The shadow has its OWN active session and viewport — live-proven 2026-07-23:
  `open --client agent-1` switched the shadow while the user's worker stayed on
  their session (verify with pid-targeted `state --pid <user-gui-pid>`).
- **Untargeted verbs route to the ACTIVE client** (the user's GUI) even while
  shadows run — never rely on "newest wins," and never read the user's state
  through an untargeted verb *assuming* it's theirs on an older build: on
  pre-fix builds an untargeted read answers from the newest worker (the
  shadow), which looks exactly like the shadow yanking the user's session
  (instrument-lie, live-caught 2026-07-23).
  - ⛔⛔ **THIS INCLUDES `server app notify`, and it is the one that BITES**,
    because a mis-aimed screenshot only wastes your time while a mis-aimed
    toast lands on his desktop, chimes, and waits for him to dismiss it. It
    happened 2026-08-06 and left stray cards on his panel. **Every test
    notification carries `--client <shadow>` / `--pid <shadow-pid>`.** See
    §Notifications above for the full verb.
- A Shadow is read-only for geometry/ownership by daemon role gate: it cannot
  `terminal new`/resize/focus. For SPAWNING probe sessions, use the user's
  worker with `terminal new --no-activate` (their view never moves), then
  `app open <session> --client <shadow>` to look at it.
- The shadow's screenshots come from `shadow-client.sh capture` (grim on its
  own compositor) or `app screenshot --client agent-1`.
- ✅ **THE SHADOW'S TERMINAL VIEWPORT PAINTS (fixed 2026-07-25).** It used to
  render blank, and the old note here blamed "the role gate denies it the PTY
  attach." That was the right observation with the wrong owner: the gate was
  correct, the CLIENT was wrong to ask. A shadow now takes the **read-only**
  path — it never sends `terminal_ensure`/`terminal_resize`/`focus_live`, and
  paints from the read stream, which the gate already allowed. `app open
  <session> --client <shadow>` switches its viewport and shows real scrollback
  while the user's GUI does not move.
  - **Its xterm pins to the daemon's PTY grid**, because a shadow may not
    resize the PTY (D8) and a differently-sized viewer would wrap the frame
    wrongly. So `session_view_contract_violations` stays `[]` and the frame is
    faithful — a shadow screenshot is now valid pixel proof for a terminal bug.
  - ⚠ Start it big: `--size 2560x1440` (now the default). A window SMALLER
    than the pinned grid clips rows out of every capture, silently.
  - A session with no live runtime still shows nothing on a shadow — it may
    not start one. That is the honest limit, not a bug.
  - `terminal read-buffer <session>` and `server snapshot` remain the cheapest
    way to read CONTENT (safe untargeted; they never move the user's view).

### Background work WITHOUT the shadow (the verbs plane — prefer these for ACTION)

The settled model ([[spec-agent-shadow-client-control]]): agents ACT on the
user's own GUI against backgrounded sessions; the user can switch in anytime
and watch (agent-presence cursor). The enabling verbs:

```bash
# Spawn a session WITHOUT switching the user's view (agent probe/work spawns).
# ALWAYS pass --purpose (and --agent): with no --title the row is named
# "Agent <identity> <kind>: <purpose>" instead of inheriting the cwd-shaped
# default, which renders identically to a human's shell in the same directory
# and makes your row unfindable by any title probe.
#
# ⚠ --agent is a TRAILING flag on the subcommand, NOT a global prefix.
# `yggterm --agent <id> server app terminal new ...` produces EMPTY OUTPUT
# (corrected 2026-07-28 — the global form was documented here and is wrong).
yggterm server app terminal new --kind shell --no-activate \
  --purpose "what this session is for" --agent <id>

# ⚠ Sleep ~3s before the first `terminal send`. Sending into a session whose
# shell has not finished starting is SILENTLY SWALLOWED: the send still answers
# accepted:true with a byte count, no process appears, and the failure surfaces
# far away as `web ensure` reporting "the daemon has no web-surface declare
# (a plain shell, or the app already closed its surface)".
# Materialize a BACKGROUNDED session's declared web surfaces into the soft
# stash (created + demoted + leased, never revealed) so web do/read/wait
# verbs can drive them immediately. Ensure AWAITS the app's surface policy
# (userscripts + the yggterm-appctl:// signer bridge — the passkey plane)
# before building, bounded at 8s; on timeout it refuses with
# `reason: policy_gate_not_ready` + the gate state instead of silently
# building an unprotected surface — just retry once the app's control
# endpoint serves /policy. Every response reports `policy_gate:
# ready|absent|pending|abandoned`; "ready" is the one that has WebAuthn.
yggterm server app web ensure --session <path> [--ttl <secs>]
# Then automate invisibly:
yggterm server app web do click --selector "#submit" --session <path>
yggterm server app web read --as readable --session <path>
yggterm server app web wait --until load:finished --session <path>
```

Tear the session down with `app session remove <path>` and **read the verdict,
not `accepted` alone**: the response carries `verified`, and when it is false a
named `verified_refusal` (`row_still_listed`, `processes_survived`,
`runtime_pid_unobservable`) plus `live_processes` (pid + command) for anything
that outlived the teardown. The removal signals only the PTY child, so an app
you started under that shell can and does survive — `verified:false` with pids
is the truth, and reporting "session removed" off a `verified:false` response
is exactly the lie this contract exists to make impossible. The verb REPORTS
survivors; it does not kill them, so reap them yourself and re-verify.

Recipe for invisible ychrome automation on a live session: `terminal new
--no-activate --purpose ...` (or target an existing session) → `terminal send
<session>` to run `ychrome <url>` there → `web ensure --session <session>` →
`do/read/wait`. Pass `--agent <id>` so the user sees your cursor if they
switch in. ✅ **The Dream §2 seam is CLOSED at 2.12.10: no reveal is needed,
ever.** The daemon now reads the OSC declare off the PTY itself and keeps the
app's latest payload, so `web ensure` materializes a NEVER-revealed session's
surface — and rebuilds one the reaper collected — with the user's view
untouched (`rebuilt_from_daemon_declare: true` in the response says that is
what happened). It only rebuilds on an explicit `ensure`: a heartbeat must
never resurrect a surface the app or the user closed.

### The rest of the `web` plane (2026-07-25)

⚠ **Either binary runs it, and they cannot diverge (fixed 2026-07-31).** The
whole `web` plane used to live in the GUI binary's `main.rs` only, so
`yggterm-headless server app web <anything>` — the binary CLAUDE.md and these
skills point agents at — answered `unsupported app control command: web`, which
reads as "this build does not have the feature". The plane now has ONE owner,
`crates/yggterm-server/src/app_control_web_cli.rs`; both binaries route their
`"web"` arm straight to it and render the same generated usage block under
their own name. Every example below works verbatim with `yggterm-headless` in
place of `yggterm`. A test (`both_binaries_route_the_web_plane_to_its_one_owner`
in `apps/yggterm/src/main.rs`) fails the build if either binary grows a verb
dispatch of its own again.

`yggterm server app web --help` is generated from the dispatcher's own verb
list, so it cannot go stale — **never conclude "not deployed" from a usage
string**, but do trust this one. Full reference:
`docs/web-surfaces.md#the-server-app-web-verb-plane-2026-07-25`. The parts that
change how you work:

```bash
# Address an element the way a HUMAN would, resolved at click time. Gateway and
# bank UIs have no stable ids.
yggterm server app web do click --text "Proceed to Pay" --exact --session <path>
yggterm server app web do click --role button --label "Continue" --session <path>

# N verbs behind ONE gate. The human still wins — at the batch's START as well
# as mid-run: a click waiting when the batch opens refuses it (`preempted`),
# and real seat input mid-run aborts the remainder with `remaining: n`. That
# refusal consumes the count, so simply re-issuing the batch opens it.
#   ⚠ READ THE ENVELOPE, not just `accepted`: `{requested, attempted,
#   succeeded, failed}`. `accepted` is TRUE only when the batch ran to the end
#   AND every action succeeded — a 31-field fill where every selector missed is
#   `accepted:false, succeeded:0, failed:31`, never "the form filled".
yggterm server app web batch --script fill-form.txt --session <path>

# Split the flow: script it on curl, hand the session over, hand it back.
yggterm server app web cookies --import login.jar --session <path>
#   ⚠ the jar is per-PROFILE; an unqualified surface is `default`, the USER'S
#   OWN browsing jar. Check the `profile` field in the response.
#   An EXPORTED jar is written 0600 — it is a live credential, not a report.

# Pixels of ONE element, in-page — works on a surface nobody has ever seen.
yggterm server app web capture-element --selector img#captcha out.png --split 6

# See into iframes. `read` with NO --frame searches every reachable frame.
#   `result` is still the TOP DOCUMENT's answer (the old shape, unchanged);
#   `frames[]` is added beside it. Nothing that read `.result` broke.
yggterm server app web frames --session <path>
yggterm server app web read --as forms --frame paygate --session <path>

# Wait THROUGH a redirect chain (read from the engine, not the page).
yggterm server app web wait --until url:matches:'^https://auth\.' --session <path>
yggterm server app web wait --until settled:800 --session <path>

# The one async bridge — `eval` cannot return a Promise.
yggterm server app web await --script fetch-status.js --session <path>

# A credential without ever seeing it: the CLI names the item and field.
yggterm server app web fill-vault --item sbi --field password \
  --role textbox --label "Password" --session <path>

# A payment card, same rule. Four boxes, four calls; each one reads the vault
# AGENT SOCKET (`card-secret`) — there is no CLI verb that prints a PAN and
# there never will be, which is why aiming this at the CLI once answered
# `vault_cli_no_card_op` at a live gateway.
yggterm server app web fill-card --item 'HDFC Regalia' --field number  --selector '#pan'    --session <path>
yggterm server app web fill-card --item 'HDFC Regalia' --field expiry  --selector '#exp'    --session <path>   # MM/YY
yggterm server app web fill-card --item 'HDFC Regalia' --field code    --selector '#cvv2'   --session <path>
yggterm server app web fill-card --item 'HDFC Regalia' --field holder  --selector '#name'   --session <path>
# also: --field exp-month (MM) / exp-year (as stored, usually YYYY) for split forms

# The profile PICKER CARD's row menu, addressable (added 2026-08-01). Those
# verbs used to exist ONLY on a card an agent had no way to raise, so the
# avatar sidecar's persistence contract could not be verified at all.
yggterm server app web profile list
yggterm server app web profile show work
yggterm server app web profile avatar work --emoji 🚀      # "Change avatar…"
yggterm server app web profile avatar work --default       # "Use the default avatar"
yggterm server app web profile protect work                # "Protect profile"
yggterm server app web profile unprotect work
```

**`profile` reads and writes host state on disk, not a GUI round trip** — the
card re-reads `~/.yggterm/web-profiles/<name>/profile.json` on every render, so
the verb works with no GUI running and the card shows the change on its next
render. Both go through ONE core function
(`yggterm_core::web_profile::update_profile_meta_in`), which is what keeps
`agent_drive` — a key ychrome owns and yggterm has no field for — alive across
a write. **`list`/`show` report `unknown_keys`, and that field IS the
persistence proof**; a write that empties it is the regression. Refusals match
the card exactly: `protect default` answers *"default is always protected"*, the
same sentence the card's disabled entry shows, and an avatar the picker's own
field would reject is refused here too. Flags go AFTER the name.

**`fill-card`'s only gate is the vault UNLOCK.** Every Bitwarden client can read
a card cipher and `ychrome-vault` is one, so there is no grant and no per-use
consent (the user's ruling, 2026-07-26 — do not re-propose one). A locked vault
answers `vault_locked` naming `ychrome-vault unlock`; a ychrome-vault too old to
report its socket answers `vault_agent_socket_unknown`, and the remedy is to
install the new one and `ychrome-vault handover` (which keeps the unlock). The
answer is `{item, field, chars, matched}` — a name and a length, never the
value — and every release leaves one line in `~/.yggterm/vault/audit.log`
naming FIELDS, never values. Contract: `ychrome/docs/vault.md`.

**Which tabs actually hold a web process — `server app state` →
`web_surface_tabs`.** Every DESIRED tab joined against the realized webview
registry, so "a hundred tabs, how many web processes?" is answerable instead of
guessed:

```bash
yggterm server app state | jq '.web_surface_tabs
  | {tabs, views, tabs_without_webview, contexts, per_tab_rss}'
yggterm server app state | jq '.web_surface_tabs.rows[]
  | select(.state != "no_webview")'
```

Per row: `state` (`visible` / `stashed` / `live` / `no_webview`), `webview`,
`native_id`, `generation`, `ever_revealed`, `stashed_for_ms` (how long it has
been off screen — the age the reclaim hold is read against), `reaps_in_window`,
`active_tab`, `split_pinned`, `leased`. Background tabs of the session the user
is looking at are reclaimed on their own hold now
(`~/.yggterm/web-surface.json` `tab_background_hold_secs`, default 600 s), and a
reclaimed tab comes back through the ordinary lazy-create path when it is
selected — see `docs/web-surfaces.md`.

⚠ **`no_webview` does NOT distinguish "never visited" from "reclaimed"** — after
the destroy they are the same object with the same cost. `reaps_in_window` is
the only hint and it forgets after the thrash window.

⚠ **There is no per-tab RSS and you must not synthesize one.** WebKitGTK pools
web processes per `WebContext`, so bytes are not attributable to a tab; the
payload says so in `per_tab_rss`. Read (`views`, `contexts`) against the render
probe's process RSS instead.

**Recovering a dead tab without destroying the session.** `web ensure` probes
LIVENESS (it round-trips an eval through the content process, because tabs /
handles / engine flags all stay true over a corpse). Compare
`generation_before` with `generation_after` — `healed: true` means a NEW page,
not the same one. `web reload --session` and `web close --session` reach the
same recovery directly. Refusals now name the fact that failed (`no_declare`,
`declare_stale` = the app EXITED, relaunch it; `declare_url_scheme_refused`;
`daemon_declare_unavailable` = the fetch failed, which is NOT an absent
declare; `session_closed` = see below).

⛔ **`session_closed` — do not retry, and do not tear your session down.**
`ensure` refuses a session whose runtime is gone AND whose row the user closed.
Reviving one gives you a live page with NO row: the user cannot see it, cannot
click into it, and cannot take it back. That is not hypothetical — an agent
drove a real page for an hour that way. The remedy is your own session:

```bash
yggterm server app terminal new          # your own row, visible to the user
```

**Create ONE session per run and LEAVE IT UP.** Tearing your session down as a
courtesy at the end of a run is what left the next run with nothing to attach to
but an orphan. Visibility beats tidiness: a row the user can see and co-browse
is the point. Closing a session now also ends its web surfaces, so a torn-down
run leaves nothing behind to attach to.

**`seat_input_on_unrevealed_surface`.** Input was observed on a surface no
client has ever shown. Your verb is refused, but you are NOT preempted and your
batch is not cancelled — the user cannot have taken a page they have never seen,
and the old code said they did, which locked the lane until a new incarnation.
Reveal the session (open its row) and re-run.

**Before deploying, check whether someone is driving:**

```bash
yggterm server app state | jq .agent_leases
# `server app update restart` REFUSES with agent_lease_active while a lease is
# live; --force overrides. (It cannot stop `pkill yggterm`.)
```

**Reading a refusal.** `js_result_unsupported` = your script returned a Promise
or a DOM object; the page is FINE. `webview_unreachable` = nobody answered;
run `web ensure`. Those two used to share one string and the ambiguity cost a
field run ten minutes.

⚠ **Before reading any refusal, check a webview exists.**
`server app state | jq .web_surface_tabs` — `views: 0` / `contexts: 0` means
no content process anywhere, so every verb fails and its error string is noise.
Note `web ensure` can answer `healed: true` about the declare/tab while no
view is realized; that pair misleads badly. Probe with `eval '1+1'`: if a
trivial script is refused, go look at `web_surface_tabs` rather than at your
script.

**Version mismatch is now honest.** App-control is a filesystem dropbox, so CLI
and GUI must be swapped together; a verb this GUI does not implement answers
`unsupported_command_kind` instead of timing out. And a `--frame` request to a
GUI that predates frames HARD-FAILS on the missing `frame_resolved` echo rather
than silently querying the top document.

## Screenshot

```bash
LIVE_HOST=$(scripts/ygg-live-host.sh) || exit 1
SHOT=/tmp/yggui-shot-$(date +%s).png
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app screenshot /tmp/yggui-shot.png" \
  && scp "$LIVE_HOST:/tmp/yggui-shot.png" "$SHOT" \
  && echo "$SHOT"
```

Then read the file with the Read tool to display it visually.

### Crop + zoom for legibility (USE THIS — don't avoid the tool)

A full 1920px frame renders illegibly small when you read it back (159×63 glyphs
scaled to fit). That is NOT a reason to distrust or skip the screenshot — it's a
reason to crop/zoom. The capture is faithful (DOM renderer → WebKit snapshot is
accurate; on KDE/Wayland Spectacle is correctly *skipped* when the window is
unfocused, per the privacy gate, and the WebKit-DOM fallback is faithful). Use the
post-process flags to get a legible view of the region you care about:

```bash
# Just the terminal viewport, doubled — best default for reading terminal content
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app screenshot /tmp/term.png --region terminal --scale 2"
# A specific strip (e.g. the bottom rows / composer) at 3x — pixel crop x,y,w,h
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app screenshot /tmp/strip.png --crop 277,930,1335,230 --scale 3"
```

- `--region terminal` auto-crops to the active terminal viewport (rect from app state).
- `--crop x,y,w,h` is an explicit pixel crop in screenshot coordinates (the same
  coordinates as `active_terminal_hosts[0].rows_rect` in `app state`).
- `--scale n` nearest-neighbour upscales after cropping (2–3 is usually right).
- The response records what it did under `data.post_process`.

### Aiming a click: `--grid` (agent-only, the user never sees it)

Don't guess pixel coordinates off a screenshot. Ask for a labelled grid:

```bash
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app screenshot /tmp/g.png --grid"
# then, to zoom in on one cell:
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app screenshot /tmp/g.png --grid --grid-refine C4"
```

- The grid is composited into the **returned PNG only** — the live page is never
  touched, so this is safe to run while the user is working, and a screenshot
  they take at the same moment is grid-free. (This is the difference from
  `server app grid show`, which paints into the real page until its TTL.)
- Read the cell manifest from `data.post_process.grid`. Each cell carries
  `capture` coords (**click these**) and `image` coords (what you see).
  `capture_size` should equal `window.inner_size` from `app state` — when it
  does, capture pixels are CSS pixels and `capture.cx/cy` go straight to a click.
- Composes with `--crop`/`--region`/`--scale`; the grid spans the cropped area.
- Full contract: `docs/yggui-click-grid.md`.

### Say who you are: `--agent <id>` (agent presence, cursor v1)

Pass `--agent <id>` on any app-control command **after** the subcommand
(`server app pointer move --x 760 --y 430 --agent codex-alpha`), or export
`YGGTERM_AGENT`. A leading `--agent` is rejected by the subcommand classifier.

The window then shows your pointer as a coloured `agent-N` arrow while the user
is viewing the session you are working — so a human watching the screen can see
that something else is driving, and which one. Presence is readable at
`app state` → `agent_presence`:

- `visible` — pointers the user can see right now (agents on the viewed session)
- `live` — every agent inside the TTL, whatever the user is looking at
- pointers expire after `ttl_ms` (8 s)

⚠️ **Confirming a cursor visually requires `--backend os`.** The default backend
pastes the xterm canvas over a DOM snapshot, so a cursor sitting over the
terminal viewport is absent from the frame **even though the user sees it**.
Either grab with `--backend os`, or place the probe cursor over the sidebar.
A frame that seems to show "no agent cursor" is not evidence unless it came
from the compositor backend.

### Native web surfaces need `--backend os` (v2.9.57+)

The default capture backends are **blind to native child webviews** — the
web-surface webviews layered over the page area (2.9.56 substrate). The
xterm-canvas composite pastes canvas over a DOM snapshot, and a native GTK
widget is in NEITHER layer, so a web surface simply does not appear in a
default `app screenshot` frame. When verifying anything about a web surface,
pass `--backend os`:

```bash
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app screenshot /tmp/surface.png --backend os"
```

**The capture now tells you when it is blind** (2026-07-10). If a native surface
is visible and you did not pass `--backend os`, the response carries
`capture_native_web_surface_visible: true` and `capture_faithful: false`, with a
reason saying so. **Read those fields before reasoning from the pixels.**

⚠️ **`capture_faithful: true` was never a claim about native surfaces.** It means
"the xterm canvas in this frame is real". An agent once cropped the right rail
from a default-backend frame, saw a perfect vault pane, and called the feature
live-verified — while the native page was in fact painted straight across that
rail (a native child draws above ALL DOM). The crop was faithful; the screen was
broken. If a web surface is on screen, `--backend os` is the ONLY honest eye.

- Forces an OS-compositor grab of the yggterm window (Spectacle on KDE Wayland,
  X11 window grab on X11) — native surfaces AND the accelerated xterm canvas are
  both in the frame; `capture_faithful` is true by construction.
- On Wayland this RAISES/FOCUSES the yggterm window first (KWin force-activate)
  because Spectacle grabs the active window. Brief focus steal from the user is
  the cost of a faithful native pixel.
- **No silent fallback**: if the window cannot be focused (privacy gate — never
  capture another app's window), the command returns an ERROR instead of quietly
  handing back a DOM frame that would lie about the surface. Handle the error;
  don't retry in a tight loop while the user is actively refusing focus.
- `--region` / `--crop` / `--scale` compose with it as usual.
- A non-visual cross-check that a surface webview exists at all: each live
  surface adds a `WebKitWebProcess`+`WebKitNetworkProcess` pair under the GUI pid
  (`pgrep -a -P <guipid> -f WebKitWebProcess`).

If a future need isn't covered (e.g. annotate, side-by-side), EXTEND the tool —
that's the point of agent-first observability — don't fall back to "the screenshot
is too small to use."

## App State

```bash
LIVE_HOST=$(scripts/ygg-live-host.sh) || exit 1
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app state" | python3 -m json.tool 2>/dev/null || true
```

### `handover_paint` — is the terminal deliberately not drawing? (2026-07-26)

A daemon handover re-resumes every session on a fresh PTY, and that repaint
storm is the GUI host's most expensive minute. The client now DETECTS the
handover from the daemon's own report and stops painting for its duration, so a
frozen-looking viewport during a swap may be correct behaviour rather than a
bug. Check before investigating:

```json
"handover_paint": { "paint_suspended": true, "suspended_for_ms": 4200,
                    "suspend_ceiling_ms": 90000, "handoff_in_flight": true,
                    "client_sessions_awaiting_adoption": true,
                    "fingerprint": "pid=…:2.12.17|local://…",
                    "suspend_count": 1, "last_transition": "suspended" }
```

- `paint_suspended: true` ⇒ **no PTY read, no `term.write`, no render-health
  sampling, no visible paint**, and a static veil over the viewport. A
  screenshot taken now shows the veil, not the terminal — it is not a capture
  failure and not a blank-frame bug.
- The predicate is the DAEMON'S own `preserved_terminal_owner_keys` intersected
  with the runtime keys this client has mounted. Another agent's session
  migrating on a lingering older daemon reads `handoff_in_flight: true` with
  `client_sessions_awaiting_adoption: false` and veils nothing.
- It resumes when the successor adopts our keys, when the status goes
  unreadable, or at `suspend_ceiling_ms`. A suspension that hit the ceiling
  latches its `fingerprint` into `resolved_fingerprint` and cannot re-arm.
- Trace: component `daemon_handover`, events `handover_paint_suspended` /
  `handover_paint_resumed` (one pair from `ShellState`, one per mounted bridge).

### `document_wrap_gutters` — the yedit line-number gutter grades its own homework

A wrapped document's gutter cannot be checked by reading it: it desyncs slowly,
by fractions of a pixel per line, and the number beside line 40 still looks
right. So the gutter measures every logical line, emits one block at that
line's measured height, and then **compares the total against the textarea's own
content height** before drawing anything.

```json
"document_wrap_gutters": [
  { "widget_id": "body", "status": "ok", "entry_count": 412,
    "detail": { "lines": 412, "sum": 8621.1, "scroll_height": 8675,
                "client_height": 640, "padding": 54, "delta": 0.1,
                "measured": true } }
]
```

- `status: "ok"` — the sum agrees with the textarea, which was scrolling and
  could therefore be asked. This is the only status that means *verified*.
- `status: "unverified"` — the document fits its box, so `scrollHeight` is
  clamped to the padding box and cannot confirm a total. Numbers ARE drawn;
  nothing contradicts them. Expected on a short document.
- `status: "drift"` — the totals disagree. **The gutter deliberately draws no
  numbers**, because wrong numbers are worse than none. An empty gutter column
  beside a wrapped document is this, and `detail.delta` is how far off it was.
- `measured: false` — over 6000 lines, so each line was assumed to be one visual
  row rather than measured. Combined with `status: "drift"` that means the
  document wraps and the fallback cannot serve it.

`entry_count` is one per LOGICAL line, not per visual row — a file of 412 lines
reads 412 however many of them wrap.

### `pending_media_capture` — a page is waiting on the CAMERA, and you can answer it

```bash
LIVE_HOST=$(scripts/ygg-live-host.sh) || exit 1
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app state" | jq .pending_media_capture
# null, or:
# { "request_id": 1, "native_id": 3, "session_path": "local://…",
#   "origin": "https://emudhradigital.com", "display": "https://emudhradigital.com",
#   "audio": false, "video": true }

# Answer it. The three words are the dialog's own three; `deny` and `block` are
# accepted short forms. `--request <id>` is optional and, when given, REFUSES on
# a mismatch rather than answering whatever prompt is up now.
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app media answer allow --request 1"
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app media answer deny-once"
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app media answer block-site"
```

- A non-null value means a page's `getUserMedia()` promise is **blocked** on this
  prompt. Until it is answered the site sees nothing — no stream, no error.
- **Read `answered`, not the exit alone** — the verb exits non-zero on a refusal
  and names it: `unknown_answer`, `no_pending_request` (already answered, or
  retired by the engine's 120 s deadline), `request_mismatch`.
- `allow` also asks the owning app (ychrome) to REMEMBER the origin, exactly as
  the human's Allow button does; `deny-once` remembers nothing; `block-site`
  remembers a refusal. One terminus, so the CLI and the button cannot diverge.
- Every answer — yours and the human's — writes a
  `web_surface/media_permission_answered` trace row carrying `source`
  (`app_control` · `dialog_click` · `keyboard_dismiss`). That row is the proof
  your answer landed.

⛔ **A prompt only exists for a surface WebKit has PRESENTED.** On a stashed or
never-revealed surface the engine raises no `permission-request` at all, so
`pending_media_capture` stays `null` while the page hangs — measured on a GUI host
2026-08-02, both arms on one GUI build. `document.visibilityState` does not tell
you which arm you are on. See the top entry of `docs/pending-bugs.md`.

### Drag gestures — TWO independent ones, and they read differently

The cwd tree and the contributed app rail (yedit's file list, ychrome's tabs)
run separate gesture machines, so a stuck drag shows up in a different field
depending on which surface it started on:

- **cwd tree** — `drag_paths` (empty ⇒ no drag), `drag_hover_target`,
  `drag_pointer`.
- **contributed rail** — `app_pane_row_drag` (2026-07-26; before that the rail
  gesture was invisible here) and `app_pane_row_drop_target`:

```json
"app_pane_row_drag": { "pane": "notes", "row": "7f3a…",
                       "armed": false, "dragging": true }
```

`armed: true` = the button is down but the pointer has not travelled the 6px
threshold, so this is still a CLICK: it paints no dim and accepts no drop
target. `dragging: true` = the live gesture, and it is exactly the flag that
draws the row's dim. **A non-null `app_pane_row_drag` with no mouse button held
is a bug** — the gesture must not outlive the button. That was the "rail rows
look lighter for no reason, and then reorder themselves" report: nothing ended
a drag released outside a row, so the row stayed dimmed and the next pointer
move re-armed a drop target.

### ★★★ Testing a drag WITHOUT touching the screen — `server app drag` / `pointer` / `grid` (AGENT-ONLY, never hand-moused)

**Do not use `xdotool`/`wtype`/`ydotool` on Wayland — and do not hand-edit
`~/.yggterm/settings.json` to fake a drag.** The live gesture has a synthetic
twin the agent must use, which is exactly what a hand does (same hit-test bands,
same membership rules) but without stealing focus or needing a display server.

```bash
LIVE_HOST=$(scripts/ygg-live-host.sh) || exit 1

# 1. See the order before (the truth, not a screenshot):
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app rows" | python3 -m json.tool | head -n 120
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app state" | jq .drag_paths,.drag_hover_target

# 2. Arm the drag on the ROW YOU WANT TO MOVE (any depth — depth-2 members are
#    draggable since 3.1.4; before that they answered `row_not_draggable`):
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app drag begin <row-path>"        # e.g. cc-runtime://c5a19103-...

# 3. Hover the DROP TARGET with a precise placement:
#    before = land immediately before that row inside its set
#    after  = land immediately after it
#    into   = become first child of that row (the centred ring)
#    The three are the 12px / 24px bands `drag_drop_placement_from_pointer`
#    hit-tests for a real pointer.
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app drag hover <target-path> --placement before"
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app drag hover <target-path> --placement into"
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app drag hover <target-path> --placement after"

# 4. Commit or abort:
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app drag drop"   # commits — moves membership + position
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app drag clear"  # aborts — `drag clear` is `cancel`

# 5. Verify (read back, not just `accepted`):
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app rows" | python3 -c "import json,sys; ..."
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app state" | jq .drag_paths  # should be null after drop
# Telemetry: `row_set_arranged` in `~/.yggterm/event-trace.jsonl` for Into/Before/After.

# Row-SET shortcut vs. drag twin:
# `server app row-set <row> --into <head>` is the SAME membership change as
# dragging Into, but it ALWAYS appends. For a precise reorder inside a set use
# the drag verb with `before`/`after` — or `row-set` will put the row at the bottom
# and the last set will look un-reorderable.
```

**Why `server app drag` was invisible until 2026-08-18** — the two-layer hide:
1. `crates/yggterm-server/src/app_control_cli.rs::server_app_usage_block` (the
   single `server app --help` string both binaries print) never listed `drag`,
   `pointer` or `grid` — the dispatcher handled them but the help did not name
   them, so `server app --help | grep drag` was empty and even `head -n 100`
   sampling missed them.
2. This skill never mentioned them either — the only drag steering was a one-liner
   `pointer move --x` for agent presence; the sidebar's `drag_paths` fields were
   described as diagnostics, not as the readback for a gesture you SHOULD drive.

⚠ **`server app drag` is the ONLY faithful replay of a hand drag for row-sets.**
`server app row-set --into` is not: it appends by design, so a Before/After test
using it will always land at the tail and mask the placement bug (exactly the
failure that made `Rice cooker` at the bottom appear stuck). Prefer the drag verb;
fall back to `row-set` only for a one-shot Into-at-tail.

Fallback instruments you still have:
- `server app pointer move --x <px> --y <px>` / `drag --start-x ... --end-x ...`
  — synthetic pointer for pixel work on Wayland where `xdotool` fails.
- `server app grid show` + `screenshot --grid` — labelled overlay composited into
  the RETURNED PNG only.

## Session recovery — reconnect stranded sessions, fix row order (v2.9.63+)

These are **daemon-direct** commands (`server …`, not `server app …`): they need no
GUI and no click. A session that exists but is not in **Live Sessions** — alive on
its host, reachable only from the CWD tree — is *stranded* ("in the void").

```bash
LIVE_HOST=$(scripts/ygg-live-host.sh) || exit 1

# What exists but is NOT live? (remote scans minus the live set, NEWEST FIRST)
ssh "$LIVE_HOST" "~/.local/bin/yggterm server connect --list"
# -> {connectable_count, live_session_count, connectable:[{path,title,cwd,modified_epoch,live_runtime}]}
# A busy host has HUNDREDS of scanned sessions; recency ordering surfaces what the
# user was just working on. Do NOT bulk-connect the whole list.

# Pull one back into Live Sessions and attach/resume its terminal.
# ORDER-PRESERVING by default: existing rows keep their exact positions and the
# connected row lands LAST. --after <path> places it under an anchor; --top
# restores the daemon-native prepend.
ssh "$LIVE_HOST" "~/.local/bin/yggterm server connect 'remote-cc://dev/<uuid>'"
# -> {connected:true, row_placement:"end", order_preserved:true, active_session_path, ...}
ssh "$LIVE_HOST" "~/.local/bin/yggterm server connect '<path>' --after '<anchor-path>'"
ssh "$LIVE_HOST" "~/.local/bin/yggterm server connect '<path>' --view preview"  # don't launch a terminal

# Capture / restore the Live Sessions row order (these round-trip)
ssh "$LIVE_HOST" "~/.local/bin/yggterm server order" > /tmp/order.bak      # one path per line
ssh "$LIVE_HOST" "~/.local/bin/yggterm server reorder --stdin" < /tmp/order.bak
ssh "$LIVE_HOST" "~/.local/bin/yggterm server reorder '<path1>' '<path2>'" # listed rows -> TOP
# -> {requested:[...], applied:[...], skipped:[{path,reason}], live_session_count,
#     changed, order:[...], message}
# NON-ZERO EXIT when `skipped` is non-empty. On a daemon older than the honest-
# response fix the report carries applied:null + applied_unreported_by_daemon:true
# — that build silently ignored rows with no runtime, so verify with `server order`.

# Resolve <redacted> using the GUI host reported by the local session inventory.
# Inspect the durable row-order LEDGER (v2.9.64+): per-client-scope memory of
# row slots, including rows that are NOT currently live.
ssh "$LIVE_HOST" "~/.local/bin/yggterm server ledger"                      # all scopes
ssh "$LIVE_HOST" "~/.local/bin/yggterm server ledger --scope 'gui:<redacted>'"     # one GUI's ledger
ssh "$LIVE_HOST" "~/.local/bin/yggterm server reorder --stdin --scope 'gui:<redacted>'" < /tmp/order.bak
```

**Row order is durable AND remembered across liveness (v2.9.64+).** Since 2.9.62 the
daemon persists non-keep-alive rows in order, so ordering survives a restart. Since
2.9.64 the daemon additionally keeps a **row-order ledger** (`row-order-ledger.json`):
every order change is recorded per client scope (the GUI records under `gui:<host>`,
CLI/daemon-native under `shared`), and a row that LEAVES the live set keeps its
remembered slot — when it is reconnected/opened again it is placed back below its
nearest remembered live neighbor instead of landing at a native position. A row the
ledger has never seen keeps the old behavior. Multiple GUIs attached to the same
daemon each get their own ledger scope (a session can hold a slot in several scopes
at once); placement falls back to the `shared` scope when the client's own scope
doesn't know the row. `server order` + `server reorder --stdin` still round-trip —
**take a backup before any batch operation.**

**The ledger now RESTORES, and a daemon bump leaves a receipt (in-tree 2026-07-26,
not yet live-proven).** Each handover rebuild pass ends by reconciling the assembled
row list against the ledger as the daemon booted with it: rows the ledger remembers
take the ledger's order, rows it has never seen keep the slot the anchored import
walk gave them, and the result is a permutation — so nothing tombstoned in
`removed-rows.json` can come back through it. Every bump also writes
`~/.yggterm/manual-snapshots/pre-daemon-swap-<unix-secs>-<pid>.json` (live order +
the whole ledger), from the outgoing daemon on `PrepareUpdateRestart` and from the
incoming daemon before it imports a row; newest 32 kept, hand-made
`pre-gui-restart-*` snapshots in that directory are never swept.

**What `connect` does** — the headless twin of clicking a row, issuing the SAME
daemon requests as the GUI (one source of truth):
- a session the daemon already tracks → `FocusLive` (kind-agnostic; also un-hides a
  row the snapshot runtime-truth filter was suppressing, because it launches the runtime);
- a scan-only **Codex** row (`remote-session://`) → `OpenRemoteSession`;
- everything else, notably a **Claude Code** row (`remote-cc://`) → `OpenStoredSession`
  carrying kind + id + **cwd** + title.

**Traps (all live-caught):**
- `OpenRemoteSession` is **Codex-only**. Sending a `remote-cc://` uuid through it
  fails (`saved Codex session … no longer available`) *and leaves an orphan
  `remote-session://` row*. `connect` handles the branch for you — don't hand-roll it.
- Always let `connect` pass the scanned **cwd**: the resume runs `claude -r` /
  `codex resume` inside the session's directory.
- `connect` is order-preserving since 2.9.63; with `--top` (or on any older build) it
  **prepends** and buries the user's ordering. Capture `server order` before a batch.
- `reorder` never drops a row: listed paths go first, every unlisted live row is
  appended after, so a partial list is safe. It also never ADDS one — a path that
  is not already a Live Sessions row is refused (`skipped`), not created. Dormant
  rows (no runtime) reorder like any other row since the honest-response fix;
  before it they were silently ignored while the response echoed success.
- Verify a reconnect with the session's `status_line`/`last_launch_error` from
  `server snapshot`, not `app terminal read-buffer` — the GUI may not have mounted
  the xterm yet even though the resume is healthy. Since 2.12.10 `read-buffer`
  answers from the DAEMON screen in that case (`source: "daemon_screen"`,
  `client_host: "missing"`) instead of refusing, so a `--no-activate` work
  session can be read without revealing it; `--mode cells` still needs a real
  client host (attributes live only in xterm's buffer).

## Click Grid (agent pointer targeting — main webview AND ychrome pages)

Full spec: `docs/yggui-click-grid.md`. Labeled grid overlay for the vision loop:
show → screenshot → read the cell label next to the target → click the cell.
The GUI resolves cells to coordinates server-side; never read pixel coordinates
off a screenshot yourself.

```bash
LIVE_HOST=$(scripts/ygg-live-host.sh) || exit 1
# 1. Draw the grid (default 12×8, auto-targets ychrome page if one is live)
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app grid show --cols 12 --rows 8"
# 2. Screenshot to choose (grid over a ychrome page needs --backend os)
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app screenshot /tmp/grid.png --backend os"
# 3. Click a cell — or refine first for small targets
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app grid click B7 --refine"   # subdivides B7 into 1-9
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app grid click B7.5"          # clicks the middle ninth
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app grid hover C3 --keep"
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app grid hide"
```

- `--target main|surface|auto` — `surface` injects the grid INSIDE the active
  session's native child webview (ychrome page, canvas/3D) in page coordinates;
  a window-level synthetic click can never reach a native child widget.
  `--region terminal` (main target) restricts the grid to the viewport.
- Click/hover responses include the hit element (`tag`, `id`, `cls`, `text`) —
  ALWAYS check it to verify you hit what you aimed at.
- A click hides the grid unless `--keep`; TTL auto-hides after 120 s.
- **When to use which targeting tool:** semantic first — `app dom-eval`
  (main webview) or `app web eval` (ychrome page DOM) with querySelector →
  rect is more precise and self-verifying. The grid is for surfaces without
  usable semantics (canvas, 3D, unfamiliar pages) and quick vision-loop work.
- **Trust caveat (applies to ALL synthetic pointer/key paths):** dispatched
  events are untrusted — listeners fire but WebKit withholds native default
  actions, notably FOCUS on inputs. To focus + type: `grid click` (or
  `pointer click`) the input, then `app dom-eval "…querySelector(…).focus()"`
  (or `app web eval` in a page), then `app key type`. Note `app key type`
  into Dioxus controlled inputs must go through the prototype value setter +
  InputEvent (dom-eval), or the signal never updates and a re-render wipes
  the text.

## Client-buffer read + daemon diff (rendering-corruption probe, 2026-07-10)

THE instrument for the client-buffer garble class (holes, merged rows,
interleaved frames): the daemon vt100 screen is clean while the CLIENT xterm
buffer is corrupt, so a daemon-only probe proves nothing (CLAUDE.md misstep
#3). `window.__yggtermXtermHosts[hostId].term` is exposed — read the client
viewport rows directly via dom-eval, focus-independent:

```bash
LIVE_HOST=$(scripts/ygg-live-host.sh) || exit 1
# 1. Client xterm viewport rows (the ACTIVE host), via translateToString
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app dom-eval '
  const hosts = window.__yggtermXtermHosts || {};
  const path = String(window.__yggtermActiveTerminalSessionPath || \"\");
  const entry = Object.values(hosts).find(e => e && e.sessionPath === path && e.term);
  if (!entry) return { error: \"no active host entry\", path };
  const buf = entry.term.buffer.active;
  const rows = [];
  for (let i = 0; i < entry.term.rows; i++) {
    const ln = buf.getLine(Number(buf.viewportY || 0) + i);
    rows.push(ln && ln.translateToString ? ln.translateToString(true) : \"\");
  }
  return { path, rows };'"
# 2. Daemon truth for the same session
ssh "$LIVE_HOST" "~/.local/bin/yggterm-headless server snapshot" # -> active_session.terminal_lines
# 3. Diff row-by-row. Client rows with single-cell holes / merged content that
#    the daemon does NOT have = client write-path corruption, NOT a PTY bug.
```

Companion trace events (mine `~/.yggterm/event-trace.jsonl`):
- `terminal_forward_divergence` — the GUI forwarded FEWER/DIFFERENT bytes to
  xterm than the daemon sent (batch sanitizers rewrote or dropped a live
  chunk). `dropped_entirely: true` = a whole batch vanished.
- `terminal_write_send_failed` — an `eval.send(Write)` failed; those bytes are
  permanently lost to the client buffer (cursor already advanced).
- `terminal_render_health_unhealthy` — canvas/paint layer only; its
  `cursor_line_text` IS a client-buffer read (translateToString), so holes in
  it are buffer corruption evidence, not just paint.

## DOM Eval (main-webview JS probe)

```bash
# Evaluate JS in the MAIN webview (Dioxus chrome); script body must `return`
# a JSON-serializable value. The missing eye that `app web eval` (child
# webviews) cannot provide: focus state, rects, attributes of GUI elements.
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app dom-eval 'return {active: String(document.activeElement.tagName)}'"
```

### ⛔ The `return` trap — a missing `return` is indistinguishable from "absent"

The script is spliced into an **async function body**, not evaluated as an
expression:

```js
result = await (async () => { <YOUR SCRIPT> })();
dioxus.send(result === undefined ? null : result);
```

So an expression-style probe yields `{"result": null}` — **the exact same
response as a property that does not exist.** This burned a real investigation:
probing a freshly deployed telemetry field returned `null`, which read as "the
probe did not ship", and the next move was nearly to re-deploy a working binary.

**Always put a `sanity` term in the probe.** If `sanity` comes back, `null` means
absent; if `sanity` is missing too, your script never returned:

```bash
# WRONG — silently null, proves nothing
... dom-eval 'Object.keys(window.__yggtermXtermHosts)'
# RIGHT — self-validating
... dom-eval 'return JSON.stringify({sanity: 1+1, hosts: Object.keys(window.__yggtermXtermHosts||{})})'
```

### Multi-line probes: send a FILE, not a quoted string

Nested quoting through `ssh` + shell + JSON mangles anything non-trivial. Write
the probe locally, `scp` it, and expand it on the remote side:

```bash
cat > /tmp/probe.js <<'EOF'
var h = window.__yggtermXtermHosts || {};
return JSON.stringify({
  sanity: 1 + 1,
  entries: Object.keys(h).map(function (k) {
    return {host: k, paintRatePerSec: h[k].paintRatePerSec, repaintStormMs: h[k].repaintStormMs};
  })
});
EOF
scp -q /tmp/probe.js "$LIVE_HOST":/tmp/probe.js
ssh -n "$LIVE_HOST" '~/.local/bin/yggterm-headless server app dom-eval "$(cat /tmp/probe.js)"'
```

### Reading the terminal render probes (what proves the GUI is the NEW build)

`window.__yggtermXtermHosts[<hostId>]` carries the live per-host render
telemetry. `paintRatePerSec` / `repaintStormMs` (the ~50 Hz repaint-storm probe)
only appear **after a paint window elapses**, so an idle terminal legitimately
has no values yet — `('paintRatePerSec' in v)` is the field-exists check, and it
is the cheapest proof that a GUI-side probe actually shipped:

```json
{"host": "yggterm-terminal-remote-cc---dev-1c2de8c",
 "hasPaintRateField": true, "paintRatePerSec": 1, "repaintStormMs": 0}
```

`hasPaintRateField: true` ⇒ the new eval script is running. `repaintStormMs > 0`
⇒ a sustained ≥30 paints/s storm is happening RIGHT NOW — the garbled-blink
pathology that plain paint-count health scores "healthy".

The daemon-side twin is `server status → remote_yggterm_retry_total`: **present
but 0** proves the probe shipped; *climbing fast between polls* is the wedged
remote-command spin. Since it is `#[serde(default)]`, a pre-probe daemon also
reports `0` — distinguish them by asking whether the key exists at all, not by
its value.

## Split groups (viewport panes — terminal, document, pinned web tab)

```bash
LIVE_HOST=$(scripts/ygg-live-host.sh) || exit 1
# Group two sessions into co-visible panes (forces keep-alive on members)
ssh "$LIVE_HOST" "~/.local/bin/yggterm-headless server app split create [--axis side-by-side|stacked] <path> <path>"
# SPLIT-TABS (2.11.4+, libyggterm Phase 3): pin ONE web tab of a session's
# surface into its own pane — pane 0 keeps the surface chrome + active tab,
# pane 1 is the pinned tab, pure page. Tab ids from the surface's tab strip
# (app tab = 0, user tabs count up).
ssh "$LIVE_HOST" "~/.local/bin/yggterm-headless server app split web-tab <session_path> <tab_id> [--axis ...]"
# Focus a pane. The PANE INDEX form is the ONLY way to focus a pinned web
# pane (its native webview swallows pointer events). The response's
# `focused_web_host` field is the focus-tenancy probe: which page the
# chrome/page-context owner now answers with for that session.
ssh "$LIVE_HOST" "~/.local/bin/yggterm-headless server app split focus <session_path> [pane_index]"
ssh "$LIVE_HOST" "~/.local/bin/yggterm-headless server app split ratio <group_id> <0.0..1.0>"
ssh "$LIVE_HOST" "~/.local/bin/yggterm-headless server app split ungroup <group_id>"
# State: `server app state` → data.split_view (members are bare paths for
# terminal panes, {session, view:{web:{tab}}} objects for pinned panes).
```

⚠ These verbs exist ONLY in the `yggterm-headless` CLI (the GUI binary's
`server app` parser lacks `split`). ⚠ Split/document verification needs
`--backend os` — the composite screenshot paints the active canvas
full-bleed and is blind to both panes (trap 11) and to native webviews
(trap 2). Pinned-pane geometry probe without pixels: dom-eval the
`[data-ws-pinned-session]`/`[data-ws-pinned-tab]` placeholder rect against
`[data-ws-page]`.

## ★★★ Launching a DELEGATE session (integrated kinds — 3.0.39+)

**⛔ Use the INTEGRATED kind, never `--kind shell` + a printf'd `claude …`**
(owner directive 2026-08-06). `--kind claude-code`/`codex` rows carry the
metadata that makes a row usable — title, purpose, machine, PID, session id,
working state, resume — and are **born keep-alive**. The shell workaround throws
all of that away, and every reason it used to exist is now closed:

```bash
LIVE_HOST=$(scripts/ygg-live-host.sh) || exit 1
ssh "$LIVE_HOST" "~/.local/bin/yggterm-headless server app terminal new \
  --kind claude-code --cwd /home/user/gh/yggterm --no-activate \
  --purpose 'what this row is for' --title 'delegate-<job>' \
  --model claude-opus-5 --permission-mode bypass \
  --prompt-stdin < brief.md" 
```

| Flag | What it does |
|---|---|
| `--model <id>` | Pins THIS launch's model instead of inheriting the user's default. **REFUSED by name on `--kind shell`** and on an empty value. |
| `--permission-mode` | `default\|plan\|accept-edits\|bypass`. Per-launch ONLY — never reads or writes the global `claude_code_extra_args`, and WINS over it. codex has no plan/accept-edits and says so rather than approximating. |
| `--prompt` / `--prompt-stdin` | The opening prompt. Delivered once the CLI **echo-confirms** it is consuming input, as two writes (text, then a discrete Enter) — a single write with a trailing newline is paste-buffered by the CC TUI and never submits. |

**Read the reply, do not assume.** `data.launch` reports `model`,
`permission_mode`, `applied` and the real `launch_command`, **read back off the
created row** — so a create that landed on an older daemon reads
`applied:false` rather than lying. `prompt.delivered` says whether the prompt
actually submitted; `submitted:false` is a real answer (the row exists, the CLI
never became ready), not an error.

- **No `--keep-alive` flag exists and none is needed** — agent CLI kinds are
  born keep-alive. Verify on the row with `Runtime Persistence: keep-alive`.
- **Remote works for claude-code** (`--machine-key <host>`; the options ride the
  `YGGTERM_CC_EXTRA_ARGS` export). **Remote codex REFUSES** the options by
  name — that lane has no forwarding, so it says so instead of dropping them.
- Still declare tenancy for a probe row: `--ephemeral --ephemeral-idle-ttl-secs
  <n>`, and `server app session remove <path>` when done (`docs/agent-row-hygiene.md`).

## Terminal Probe (type text into live terminal)

```bash
LIVE_HOST=$(scripts/ygg-live-host.sh) || exit 1
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app terminal probe-type --mode xterm --data '__PROBE__'"
```

## Driving + monitoring user-granted sessions (end-user testing)

The user may explicitly **grant** specific live sessions for the agent to drive and
monitor as a production end-user test (e.g. "I give you access to my erome systemd
and samplenotes sessions"). Only drive sessions the user has explicitly granted in the
current conversation.

### ⭐ TYPING INTO THE SHELL'S OWN CHROME — `server app chrome type` (3.0.116)

**None of the typing verbs above can reach a field the SHELL renders.**
`terminal probe-type` and `terminal send` target a PTY, `web`/`wpe` drive a
CONTRIBUTED app's page, and `pointer`/`click` reach a coordinate. So a chrome
affordance — the start page search box, a rename field — could be proven to
RENDER and never proven to WORK, which is the state the start page's search box
shipped in.

```bash
LIVE_HOST=$(scripts/ygg-live-host.sh) || exit 1
GUI=$(ssh "$LIVE_HOST" 'pgrep -x yggterm | head -1')
ssh "$LIVE_HOST" "~/.local/bin/yggterm-headless server app chrome type \
  '[data-yggterm-start-page-search]' --data 'cooker' --clear \
  --assert '[data-yggterm-start-page-recent-count]'@data-yggterm-start-page-recent-count \
  --pid $GUI"
```

- Name the field **by its stamp**, not by tag or position.
- `--clear` replaces the contents; without it the text is appended.
- `--assert <selector>@<attribute>` reads the attribute **before** the keystroke
  and again after the render settles, **in the same evaluation**, and reports
  `assert_before`, `assert_after`, `assert_changed`, `settle_frames`. ⚠ Two
  reads taken at two different MOMENTS cannot prove a field drove a re-render —
  the difference between them may be time rather than the typing. That is the
  same trap that once made a row `label` look like it lied about the sidebar.
- ⛔ **`accepted:true` is not the result.** Read `value_before` / `value_after`:
  a field that took the write but did not change is a field that REFUSED the
  input. And `assert_changed:false` with `settle_frames:90` means it gave up
  waiting, not that the value is stable.
- The write goes through the **native value setter** plus a bubbling `input`
  event, because a framework-controlled input can swallow a plain
  `el.value = …` before any listener hears it.
- There is deliberately **no synthetic-keyboard fallback**: a real key press
  goes wherever focus is, which on this surface is usually the terminal, and a
  probe that types into a different widget than the one it names is worse than
  no probe.

**Use `terminal send`, NOT `terminal probe-type`, to drive a session.** They are
different tools:
- **`server app terminal send <S> --data 'X'`** (or `--stdin`) is the DRIVER. It writes
  the bytes straight to the daemon → remote PTY (`AppControlCommand::SendTerminalInput`
  → `terminal_write_app_control_input_async`). Returns `{accepted:true, bytes:N}` when
  the bytes were written. This is what reaches codex/CC's stdin.
- **`server app terminal probe-type <S> --data 'X'`** is a DIAGNOSTIC ONLY. It simulates
  a keypress *inside the webview* (xterm `triggerDataEvent` / DOM KeyboardEvents) and
  reports whether the input gate + echo accepted it. It does NOT reliably reach the
  remote PTY — the JS-simulated `onData` queues locally but the synthetic dispatch
  doesn't drive the real transport the way a hardware keypress does. **A
  `visible_echo_missing` from probe-type does NOT mean input can't be sent** — it means
  the JS simulation didn't echo. Don't conclude "input is broken" from probe-type; use
  `send` to actually drive, then read state to confirm.

```bash
LIVE_HOST=$(scripts/ygg-live-host.sh) || exit 1
S="remote-session://dev/<uuid>"   # a granted session
# PREFERRED for prompt insertion: `terminal submit` is readiness-gated — it WAITS
# until the session is at an idle interactive codex prompt, then sends; it refuses
# (writes nothing) if the session never becomes ready within --ready-timeout-ms.
# This is the SAFE insertion path. A raw `send` of "...\r" into a session that is
# mid-task, at a menu, or showing a pending update prompt fires Enter into the wrong
# thing (observed live: `/permissions\r` confirmed a pending codex self-update).
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app terminal submit '$S' --data 'What is the status now?' --ready-timeout-ms 30000"
# -> {submitted:true, waited_ms} OR {submitted:false, reason:"...did not reach an idle interactive prompt..."}

# Raw `send` (NO readiness gate) — only when you KNOW the session is at its composer
# (you just confirmed it, or you're answering a menu you can see). Enter is part of
# the data — append \r, or codex won't submit.
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app terminal focus '$S'"
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app terminal send '$S' --data \$'continue\r'"
```

⛔ **`send` REFUSES a multi-line payload into an agent CLI row**, by name:
`{accepted:false, reason:"multiline_send_into_agent_cli"}`. An agent composer
reads every `\r` as Enter, so a three-line brief submitted line 1 alone and left
lines 2-3 as "Press up to edit queued messages" — measured live 2026-08-07 — while
the old reply still said `accepted:true`. **Use `terminal submit` for anything with
newlines**: it wraps the block in bracketed paste and submits it as ONE message.
`--allow-multiline` restores the old N-separate-submits behaviour when that is
genuinely what you want. A SHELL row is unaffected: there N lines are N commands.

### Arrow keys / menu navigation
`send --data` is raw PTY bytes, so send escape sequences directly with bash `$'...'`.
Down-arrow is `\x1b[B` (normal cursor mode) or `\x1bOB` (application cursor mode — check
`app state` → `xterm_application_cursor_keys_mode`):

```bash
# codex "full access" via /permissions: open menu, Down twice, Enter
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app terminal send '$S' --data \$'/permissions\r'"
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app terminal send '$S' --data \$'\x1b[B\x1b[B\r'"
```
**Confirm the menu opened BEFORE sending arrows+Enter** — blind arrow+Enter into a
non-menu risks selecting the wrong permission level. (Codex full-access selector =
Down ×2 from the top, per the user.) BUT see the observability caveat below: on
KDE/Wayland the screenshot and per-call buffer reads can be stale/inconsistent for a
retained remote session, so "confirm visually" may not be reliable — when in doubt,
don't navigate a destructive menu blind.

### Forcing a repaint
`server app terminal redraw <S>` forces a client repaint/re-read (the programmatic
equivalent of the user pressing `<Esc>` to un-stick a "muffled"/half-painted remote
TUI). Use it after `send` if the viewport looks stale.

### Observability caveat (KDE/Wayland, retained remote sessions) — IMPORTANT
For a remote session that is in a retained/hot-but-not-live-attached state, the
observability surface is currently UNRELIABLE and the readings contradict each other:
- `server app screenshot` can return a STALE frame (Wayland snapshot fallback) that
  doesn't reflect the latest paint.
- `probe-scroll` `visible_text` reads **inconsistently call-to-call** — sometimes the
  live composer text, sometimes empty (`xterm_session_snapshot_reason: focus_released`).
- `redraw`'s own embedded snapshot may show live content while the next probe-scroll
  shows empty.
This inconsistency is itself a tracked bug (see the convergent root cause:
client viewport not reliably live-attached/repainting for retained remote sessions —
the same root as the user-visible "muffled rendering until I press Esc"). Until it's
fixed, cross-check at least two surfaces and treat a single read as low-confidence.

### Rapid-frame capture of loading artifacting
Loading/switch artifacting is transient and inconsistent — hard to describe in words.
Capture a burst of frames right after sending a prompt:

```bash
# ~10 frames, ~1s apart, then pull a strategic subset to inspect
ssh "$LIVE_HOST" 'for i in $(seq 1 10); do ~/.local/bin/yggterm server app screenshot /tmp/load-$i.png >/dev/null 2>&1; sleep 0.6; done'
for i in 1 3 5 7 9; do scp -q "$LIVE_HOST:/tmp/load-$i.png" /tmp/load-$i.png; done
```
Then Read the frames and compare adjacent ones for the artifact (squished width, blank
flash, scroll jump, broken prompt region). Cross-check with `probe-scroll`'s
`dom_census` + buffer state — screenshots can be fuzzy/stale; the xterm buffer text and
counters are the ground truth.

## Panel Navigation

```bash
# Show settings panel
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app panel settings"
# Theme switch
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app theme light"
ssh "$LIVE_HOST" "~/.local/bin/yggterm server app theme dark"
```

## Force Hot-Restart (dev / agent deploys)

When deploying a same-version build (the version_string didn't bump but
the binary did), the daemon's auto-restart never fires — see the
`bug-class-auto-hot-restart-version-gated` memory. To force a hot-restart
that preserves live sessions through a same-version handoff:

```bash
LIVE_HOST=$(scripts/ygg-live-host.sh) || exit 1
ssh "$LIVE_HOST" "~/.local/bin/yggterm-headless server monitor \
    --scenario hot-restart \
    --daemon-exe /home/user/.local/share/yggterm/direct/versions/<VERSION>/yggterm-headless \
    --expected-version <VERSION> \
    --expected-build-id <NEW_BUILD_ID> \
    --force \
    --reason 'agent deploy <commit-sha>'"
```

What `--force` does (added 2026-05-26):
- Tells the daemon to bypass the "same-version handoff not allowed when
  live runtimes are present" refusal.
- Sessions still preserved via the normal hot-update handoff (new daemon
  takes over PTY ownership before the old daemon exits).

**Bootstrap caveat**: `--force` is honored only when the RUNNING daemon
is the new build. If you're invoking this with the OLD daemon still
running and same version, it refuses (the old daemon doesn't know about
the `force` field — `#[serde(default)]` falls back to false). For
first-time bootstrap of this feature you'll need a natural daemon
restart or a one-time version-patch bump.

### PREFER a plain GUI restart over manual `hot-restart --all` (2026-07-09 lesson)

For a dev/agent deploy (new version on disk), the SIMPLE and correct path is:
**deploy the binaries, then restart the GUI** (SIGTERM the GUI pid, relaunch
`~/.local/bin/yggterm` with the desktop env — `DISPLAY`/`WAYLAND_DISPLAY`/
`XDG_RUNTIME_DIR`/`DBUS_SESSION_BUS_ADDRESS`/`XAUTHORITY` from `/proc/<gui>/environ`,
detached via `setsid nohup … </dev/null &`).

> ⛔ **COPY THE WHOLE ENV, NOT THE FIVE VARIABLES NAMED ABOVE.** The `YGGTERM_`
> prefix carries this host's policy flags, and hand-listing variables silently
> drops whichever one you did not think of.
>
> ⚠ **The under-glass example here has INVERTED — read this before acting on
> older notes.** This warning used to say the GUI host runs with
> `YGGTERM_WEB_SURFACE_UNDER_GLASS=0` and that dropping it re-arms the F.0
> incident. **As of 2026-07-31 under-glass is armed BY DEFAULT** (user directive:
> a web surface that needs an extra flag to sit flush is wrong by default — see
> `under_glass_default_armed` in `apps/yggterm/src/main.rs`). So an unset variable
> now means ARMED, which is the correct path, and the drop-the-variable trap
> points the other way: a host deliberately running `=0` loses its opt-out if you
> hand-list. The rule is unchanged and now matters in both directions — **copy
> the whole `YGGTERM_` set and do not reason about which flags matter.**
>
> Do this instead of hand-listing variables:
> ```bash
> GUI=$(pgrep -x yggterm | head -1)
> tr '\0' '\n' < /proc/$GUI/environ | grep -E '^(DISPLAY|WAYLAND_DISPLAY|XDG_RUNTIME_DIR|DBUS_SESSION_BUS_ADDRESS|XAUTHORITY|XDG_SESSION_TYPE|HOME|PATH|YGGTERM_)' > /tmp/gui-env
> # …SIGTERM, swap the binary, then:
> ( set -a; while IFS= read -r l; do export "$l"; done < /tmp/gui-env; set +a
>   setsid nohup ~/.local/bin/yggterm >/tmp/yggterm-gui.log 2>&1 </dev/null & )
> ```
> The `YGGTERM_` prefix match is the point — it carries whatever policy flags this
> host needs without you having to know their names.

> ⚠ **ANOTHER AGENT CAN DEPLOY OVER YOU, AND IT LOOKS LIKE YOUR FIX NEVER LANDED.**
> On 2026-07-31 a GUI deploy was verified live (a new `app state` field went from
> `null` to a value), and ~6 minutes later both binaries were replaced by a second
> agent's paired deploy — reverting it, with no error anywhere. **`app state`
> agreeing once is not durable proof.** Before reporting a fix as live, confirm the
> RUNNING binary is yours:
> `strings ~/.local/bin/yggterm | grep -c <a string only your change introduces>`
> (plain `grep -c` on a binary returns 0 — it prints "Binary file matches" instead
> of counting, so it will lie to you). Then `git fetch` and rebase before
> redeploying, or you revert their work exactly as they reverted yours. A newer GUI whose own-version socket
is absent falls back to the running older daemon via `resolve_client_daemon_endpoint`
(logs `gui/startup/daemon_version_mismatch`), serves every session the older daemon
owns with **no re-resume**, and drives that daemon's cooperative hot-update *when the
fleet next idles*. There is NO breaking protocol change between adjacent patch
versions (new request fields are `#[serde(default)]`; new request variants the GUI
never sends unprompted), so a 2.9.x GUI talks to a 2.9.(x-x) daemon fine.

**Do NOT run `server monitor --scenario hot-restart --all` to "land" a deploy while
a busy daemon owns the active fleet.** The idle gate correctly DEFERS the busy
daemon's handoff (any owned agent session active within `HOT_UPDATE_IDLE_THRESHOLD_MS`
= 300s blocks it, and you cannot set `YGGTERM_HOT_UPDATE_IGNORE_IDLE_GATE` on an
already-running daemon — it reads its own env live), but a LESS-busy older daemon's
handoff can still succeed, spawning a standalone newer daemon that owns **0** of the
active PTYs. That orphan then binds `server-<newver>.sock`, so a restarted GUI picks
the EMPTY newer daemon over the full older one — sessions show as recovery targets and
`remote-cc://` rows (no cross-daemon proxy; that only covers `remote-session://`
keep-alive) get re-resumed on open. Recovery if you hit this: SIGTERM the orphan
(verify `owned_terminal_session_count == 0` first — safe, it owns no PTYs), `rm` its
stale `.sock`, then restart the GUI so it falls back to the daemon that owns the
sessions. Note the headless CLI's `status`/`snapshot`/`terminal screen` pin to their
OWN-version socket (no fallback like the GUI), so after removing a newer orphan those
probes go blind — verify via the file-based `~/.yggterm/event-trace.jsonl` and
`server app …` (PID-routed app-control, no daemon spawn) instead.

## When to use

- After any UI change: take a before screenshot, apply the fix, take an after screenshot.
- Before reporting a UI change as done: verify visually with a live screenshot.
- When diagnosing a discrepancy between sidebar and start page: take a screenshot and read app state together.
- When debugging session layout, icons, or colors: always verify in the live app, not just from code review.

---

## ★★★ ORCHESTRATION LESSONS — six failures, one shape (2026-08-07)

An orchestrator drove a fleet of delegate rows for a full day through these verbs. Everything
below is a **measured** failure with the fix that survived it. They are listed together because
they share one root, which is the most useful thing in this section.

### ⛔ THE ONE-SHAPE LAW: *asked about one thing, answered about another*
Every instrument failure that day had this shape — a probe that answers a question **adjacent** to
the one you asked, and is therefore right often enough to be trusted.

| probe | you asked | it actually answers |
|---|---|---|
| `pgrep -cf -- "--session-id <uuid>"` | is this agent alive? | does **any** process — *including the shell running this grep* — mention that uuid? |
| transcript file **mtime** | is it progressing? | has the file been **touched**? (tooling may touch transcripts on a timer) |
| **first observation** of a counter | did it change? | is this the **first time I looked**? |
| a daemon of a **different version** | is this session running? | do **I** know this session? (a miss answered `running:false`) |

**THE TEST, before trusting any probe:** write down the question you asked and the question the
instrument answers. **If they differ by one word, it will lie to you eventually.**
**THE FIXES, all one shape:** *identify, don't count* (read `/proc/<pid>/cmdline` and require the
expected executable) · *seed, don't fire* (a first observation is not an event) · *read the effect,
not the request* · **and a lookup that MISSES must say "I don't own that", never "it isn't running".**

### ⛔ A MUTATING VERB'S SUCCESS FIELD IS NOT THE EFFECT
Several verbs report that the **request** was understood, not that the **work** happened. Treat
`accepted`/`error:null`/an echoed payload as "the message parsed" and **always read the state back**.
- `terminal send` can return `error:null` for a message that never arrives.
- **`terminal submit` is the reference implementation**: it echo-confirms and answers
  `submitted:true|false` with a **named reason**, and it distinguishes *unanswerable* from *false*
  rather than guessing. **Prefer it for every agent-CLI row.** That refusal string is also a
  diagnostic: *"never echo-confirmed it was consuming input"* ≠ *"no composer row appeared"*.
- For anything visual, verify with a **faithful screenshot**; a row table and the pixels can disagree.

### ⛔ THREE DISTINCT "THE ROW WON'T TALK" FAILURES — tell them apart before acting
| agent process | daemon screen | remedy |
|---|---|---|
| **absent** | — | **remove + re-spawn**; a terminal restart will not revive it |
| alive, PTY attached | present | **`server terminal restart`** — clears a *wedged* row (alive, turn ended, not reading input) |
| alive, on a real PTY | `running:false`, empty buffer | **`server terminal restart`** — re-attaches to the **existing** pty; the daemon had lost the runtime |

### ⚠ SPAWNING AND NAMING
- An agent CLI **composes its own title** when its first turn ends, clobbering a title set earlier —
  **and it has no deadline**, so a fixed re-assert window is not enough. Set the title **after** the
  first turn ends, verify by reading the row table back, and hold it for the row's life.
- A newly created row may land at the **head** of the order rather than at its intended position.
  Seat it as part of creation; a create-then-reorder sequence shows the wrong order in between.
- **Prove a launch prompt arrived by reading the session transcript**, never by the launch reply.
- **An interrupted spawn may already have created the row.** Check before retrying, or you get two
  agents in one working tree — which happened, and one had to stand down.

### ⚖ WATCHING DELEGATES
- **A delegate's dominant failure is STOPPING, not crashing.** A watcher that only reports deaths
  and errors stays silent through the state that matters. Make *turn ended + no new transcript rows
  past a threshold* the primary signal, edge-triggered.
- **Only alert where a decision is live.** A finished row going quiet is correct behaviour; alerting
  on it teaches the reader to skim, which is how the one real alert gets missed.
- **A watcher must not report its own bookkeeping as events**, and **a dry run must never share the
  live watcher's state directory** — clearing test markers once produced a fleet-wide false signal.
