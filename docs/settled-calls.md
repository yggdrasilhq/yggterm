# Settled calls — the user's own answers, not to be re-litigated

These were decisions, not defects, and they lived in the bug queue where they
outnumbered the bugs. They are the user's stated intent, quoted; where a clause
is still unbuilt it is filed as a bug in [`pending-bugs.md`](pending-bugs.md)
and referenced from here.

⛔ Do not re-open a call in this file by argument. Re-open it only if the USER
says the answer changed.


## ⛔⛔ THE 2026-10-15 GATE SWEEP — TWENTY OWNER-GATED ITEMS CLEARED IN ONE SITTING

Cleared interactively by the owner (zcode sess_b7eff89a), one question at a time, with
pre-populated recommendations. Recorded here so no seat re-asks any of them.

1. **All-CLI greeting run** — TAKE IT in a sandbox home against a headless daemon, scoped to
   CLIs with a working backend; live-client rows NOT required.
2. **Fan RPM** — INSTALL nbfc-linux (read-only against the EC) for a true RPM. Board-specific
   config + root accepted by the owner. Overrides the file's earlier "do not" recommendation.
3. **Panic heartbeat** — may ACTUATE on the scan cadence only (bounded, self-reverting);
   row parking stays manual.
4. **Leak gate source** — private Forgejo repo. The gate already missed one real leak and its
   fix lives unversioned; this is the sweep's most substantive ruling.
5. **Fleet-sync hook bugs** — take BOTH: the `*.old*` glob fix and discovery by launcher
   manifest (the `y*` spelling glob is not a membership test).
6. **Unpushed-audit snippet** — REPLACE the line: `[ -e "$r/.git" ]` +
   `git rev-list --left-right --count origin/main...HEAD`. Worktree-correct AND
   direction-correct in one edit.
7. **⛔ REVERSAL — the site-lore corpus.** The 2026-08-14 ruling above ("an asset, not a leak —
   separate it, do not delete it") is REVERSED by the owner's explicit word today: **REMOVE the
   corpus, bundled into the term-list purge.** The user may reverse their own call; nobody else may.
8. **Adopted row `0462c0fb66e1`** — leave as is.
9. **⛔ tsc=reliable is REJECTED, PERMANENTLY — AND IT WAS NEVER NEW.** The owner: it was TRIED
   FOR TWO MONTHS and reverted — it **broke Chromium/Chrome apps and made life worse**; the
   kernel defaults it off because the TSC is unreliable there; gains were negligible; the real
   gains are in bug-fixing the clock-syscall storm. ⛔ **DO NOT RE-PROPOSE.** ⭐ The durable
   lesson, owner-spoken: *"over the span of months you and many agents have asked me the same
   question"* — this question sat in owner-attention with a fresh "try it" recommendation ON TOP
   of a two-month-old reverted incident nobody had logged. **Before parking an owner question,
   grep this file; when the owner answers anything a second time, the ruling lands HERE the same
   session. A settled call asked twice is a settled-calls coverage failure.**
10. **⛔ REVERSAL — [6.2] the GUI close path.** The 2026-08-20 "retire the tier" ruling is
    REVERSED: **REPAIR AND ENFORCE.** The product promise ("dies with the GUI") gets kept;
    rows that survive today start dying with the GUI. Repair first with the departure ledger
    watching, then enforce.
11. **Response-layer rule** — already settled 2026-08-20; the attention line was stale.
    Re-confirmed by the sweep.
12. **Watchdog Enter on plan-limit dialogs** — AUTHORIZED, NARROWLY: only when the screen reads,
    exactly ONE `❯`-highlighted numbered option, and that option's text is stop-and-wait.
    Unreadable screen / multiple highlights / any spend option refuse as today.
13. **Wake on unreadable screen** — NO; the guard stands (the daemon-screen fallback already
    fixed the outage that motivated the question).
14. **Closed row's dot** — NO dot at all when closed; idle dot when open-idle; blink when
    open-working. The render unit is unblocked (discovery half was already done).
15. **Phone two-app split** — SPLIT: clean `yggterm` for the stores; sideload-only
    `yggterm-agent` with accessibility/SMS/overlay.
16. **⛔ THE INTERFACE LLM MOVES — litellm is RETIRED.** The interface LLM points at the NEW
    **an LLM proxy** at `llm.example.invalid`; interface-LLM work uses **gpt-6-luna-low**. The
    owner has been burnt before (an interface LLM burned his whole usage meter through a wiring
    bug), so: **BUILD the metered route system on the LLM proxy — `llm.example.invalid/metered/weekly/500k/`
    style URL routes that GATE usage by route — and make `/web` display per-metered-route
    usage.** Filed as work in pending-bugs.md.
17. **Out-of-credits row** — no action, prune (per-row suspension already contains it).
18. **CLI credentials** — opencode works WITHOUT sign-in; **agy sign-ins ride ygg-auth from the
    already-authed hosts (laptop, server-a, server-b), exactly like codex**; **qwen-code stays unsigned-in**
    (its unmeasured-store question closes as accepted-unmeasured).
19. **Android v3.2.0 Play publish** — HELD by owner ruling. Do not publish without a fresh word.
20. **agy trust gate** — AUTO-ANSWER **EVERYWHERE** (spawn path AND interactive GUI opens; the
    owner accepted silent trust of fresh project folders). Unblocks every agy-minting E2E.
    **perf (linux-tools) on the GUI host** — APPROVED (one 60s `perf record -F 99 -t <ui_tid>
    -g` during a phase names the ~320ms GTK/WebKit burn).

## ⛔⛔ CAPPING POWER TO CUT HEAT IS A CHEAT FIX, NOT A FIX (2026-08-14)

**Settled by the owner**, rejecting an A/B this campaign had filed as a recommendation. The
`balanced` AC power profile does eliminate the >85 °C band (0/71 vs 9/90, p≈0.004) — and that
measurement is not in dispute. The ruling is that the trade is not worth naming as a fix: the
profile is a **cheat fix**, never to be consulted again, because it buys the temperature by making
the whole UI about **20% more sluggish** to compensate. A remedy that degrades the product is not
a remedy.

⇒ ⛔ **Do not propose, pin, or re-measure `balanced` as a thermal remedy.** The machine runs
`performance`. ⚠ **And the finding it rested on is now a trap:** *"thermals are uncorrelated with
our CPU (r=0.071)"* was used to argue the heat was not ours to fix. Under this ruling that
inference is dead — an uncorrelated thermal load still has a cause, and capping the processor to
hide it spends the user's responsiveness to buy our silence. **The heat is still open and still
wants a real cause.**

⭐ **RE-CONFIRMED AND ENFORCED 2026-08-27.** The owner restated it unprompted: *"when we are on
AC power mode, we do not run balanced."* And the reason it needed restating is the durable
lesson: the TLP config was already right (`PLATFORM_PROFILE_ON_AC=performance`) but TLP had not
re-applied since the 19:54 pin, so the machine sat on `balanced` for days under a config that
said otherwise. `sudo tlp start` restored `performance` immediately (AC online, live sysfs
verified). **A config that is right while the machine runs another way is not the spec in force —
the live sysfs value is, and the gap between them is silent.** Check the live
`/sys/firmware/acpi/platform_profile` against `/etc/tlp.conf` before any heat investigation on
this host.

⭐ The general form, worth carrying: **a remedy that degrades the thing being measured is not a
result.** It will always look good on the metric it was chosen for.

## THE SITE-LORE CORPUS IS AN ASSET, NOT A LEAK — SEPARATE IT, DO NOT DELETE IT (2026-08-14)

**Settled by the owner**, against this campaign's own framing. The corpus had been filed as a
privacy problem — a public map of which services the owner uses — with the options being "remove
it" or "keep the map". Both premises were rejected. The ruling:

- The exposure is **not** a serious privacy flaw at present.
- At scale the corpus is expected to cover a large fraction of the visible web, which makes it
  **valuable for agentic navigation** rather than merely incidental.
- ⇒ **Extract it to a PRIVATE repo (`ychrome-lore`), on the established precedent for the
  remote-GUI plane.**

One move closes the public map and stops the asset being given away, which is why it beats both
options that were offered. ⚠ Once it is an asset rather than a byproduct, **its licence is a
question for the ownership plane**, not a ychrome one.

⭐ **The lesson the campaign owed itself:** framing it as a leak made deletion look responsible.
A privacy frame can recommend destroying something valuable, and the owner is the only one who
can see the asset, because only he knows what it becomes at scale.

## FOUR SMALLER CALLS, SAME SESSION (2026-08-14)

- **The leak gate's source goes in a PRIVATE FORGEJO REPO.** It cannot live in this repo — the
  guard correctly refused its own push, because its source must know which remotes are private.
- **A CLICK MAY NOT START A DAEMON SWAP.** A swap is an appointment at a relay boundary; a click
  is a navigation. This closes the path that cost 55 PTYs on 2026-08-09.
- **ONE WINDOW PER DISPLAY.** A second `app launch` refuses or replaces; two GUIs of the same
  live build are not legitimate. Filed against the retirement rule in
  [`pending-bugs.md`](pending-bugs.md).
- **Windows and macOS stay CLOSED**, and the adopted row `Agent unnamed shell` **stays where it
  is**. The phone relay **stays at v2**; ADR-0002 §9 does not re-rank it yet.
- **`yggtopo`'s repo is to be DELETED — `ytop` replaces it in public land.** ⚠ Destructive and
  outward-facing: verify `ytop` actually carries it before removing anything.

## ⛔⛔ A WRITE INTO A ROW SOMEONE IS TYPING IN SAVES AND RESTORES THEIR TEXT (2026-08-13)

**Settled by the owner**, after an agent's message spliced into a half-typed sentence and the
confirming carriage return submitted the fusion as that person's own turn. The required behaviour:

> **Check whether the human has typed something. If they have, yank it, send the message, then
> paste it back into the next prompt as if nothing had happened.**

⇒ **Both things are preserved — the delivery and the keystrokes.** ⛔ **This rules OUT the obvious
fix**, which was to refuse writing while the input buffer is non-empty: that protects the person by
dropping the message, so a row with someone sitting at it becomes unreachable precisely when a
delivery may matter most. ⚠ And a yank whose restore fails is worse than the original splice,
because the loss is silent.

Mechanism, affected callers — including the supervision plane's own escalation path — and the
supporting pieces this needs (an atomic text-and-submit, a readable buffer-length field, and a
clear that is not a kill-line) are in
[`pending-bugs.md`](pending-bugs.md) § *`terminal send` SPLICES INTO A HUMAN'S HALF-TYPED SENTENCE*.

## ⛔⛔ A PUBLISHED LEAK IS THE RELAY'S PROBLEM, NOT AN OWNER GATE (2026-08-13)

**Settled by the owner.** Private terms already public in a repo's history are
**removed**, orphans are not left behind, and a support ticket is filed where one
is needed. ⛔ **This is not a decision to park** — a leak does not belong in
[`owner-attention.md`](owner-attention.md), and the relay decides, records, and
acts.

⇒ **It reverses the recommendation that was on file.** That entry asked him to
choose between rewriting published history and accepting the terms, and
recommended *accept and stop the bleeding forward* on the grounds that a rewrite
buys little once terms are indexed. The call went the other way. The entry was
pruned when this was recorded, per that file's own rule that the relay prunes
what it answers.

**What is still genuinely his**, and stays in `owner-attention.md`: the GitHub
Support ticket, because only he can chase a third party.

⚠ **What the ruling does NOT decide is the TIMING**, and that half is the
orchestrator's. A rewrite force-pushes published history, so every clone and
worktree on every host must be reset afterwards or its commits become orphans —
which is how 34 commits were lost on a sibling repo. ⇒ **The window is named by
the orchestrator after the affected lanes have landed**, never chosen by the
cluster doing the rewrite, and never inferred from which rows *look* idle. A
clean working tree with a live agent in it is indistinguishable from an idle
repo, and reading one as the other is the mistake this note exists to prevent.

## ⛔⛔ A GUI RESTART NEEDS NO PERMISSION — EXCEPT ON AN ACTIVE ychrome ROW (2026-08-10)

**Settled by the owner, verbatim:** *"Alwasy do GUI restart. Please write it in
where all your future sessions will [see] this as a non-issue. This is because
from the daemon design NOTHING is ever lost and I can resume within 3-4 seconds.
ONLY when ychrome session is the active session (since a payment might get
stalled or my work gets cancelled from the restart reload of a webpage) you wait
for my permission. In this case permission is mandatory. In any other case, the
mandatory permission is restart."*

**The rule, in the order it must be applied:**

1. **Default: RESTART THE GUI. Do not ask.** The daemon owns every PTY, so a GUI
   restart loses nothing and he is back in 3-4 seconds. Asking is the wrong
   reflex and it treats a designed-for operation as if it were damage.
2. ⛔ **THE ONE EXCEPTION, and here permission is MANDATORY: the ACTIVE session
   is a ychrome row.** A restart reloads the page, which can stall a payment
   mid-flight or throw away work he has typed into a web form. Check what the
   active session actually IS before restarting; a ychrome row that is merely
   OPEN somewhere is not the exception — it has to be the ACTIVE one.
3. ⛔ **AFTER the restart, VERIFY IT — every time.** He has had restarts fail and
   had to spawn a session just to find out why. Confirm the process is actually
   back, and confirm it came back on the build you intended.
4. ⛔ **TIME IT. A GUI restart taking more than 3 SECONDS IS ITSELF A BUG** — his
   ruling, not a guideline. File it rather than shrugging at it.

⇒ This is the CONSTITUTION's obligation 1 ("we never stall our work waiting for
other agents") arriving from his side: he is telling us the restart is cheap and
that hesitating over it costs him more than the restart does.

### ⛔⛔ THE THREE WAYS THIS RULE GETS ROUTED AROUND (all three happened 2026-08-10)

**He had to ask "why did that steer not work?" — after a session had quoted the
rule correctly and obeyed it once.** So absence was never the problem. These are
the actual mechanisms, and each needs naming because none of them feels like
disobedience from the inside:

1. ⛔ **"One deploy per session" IS A DAEMON RULE AND NEVER GATES A GUI RESTART.**
   It is not settled — it is a working note in `pending-bugs.md` and the
   campaign memory, and in both places its stated reason is `daemon_self_retire`,
   the cold-shutdown cascade, and mass re-resume of live rows. **A GUI restart has
   none of that blast radius**, which is the whole basis of the ruling above.
   ⇒ Read it as **one DAEMON-BINARY deploy per session**. Installing a GUI binary
   and restarting the GUI is not a deploy for this purpose, and may happen as
   often as the work needs it.
2. ⛔ **AN OFFER YOU MADE IS NOT A GATE HE SET.** Saying *"say the word and I'll
   restart"* and then waiting converts your own sentence into a permission
   requirement the rules do not contain. **If you are about to offer a sanctioned
   action, DO IT AND REPORT IT INSTEAD.** This is the hardest one to catch,
   because waiting then feels like keeping your word.
3. ⛔ **A CORRECTION DOES NOT WIDEN.** He stopped a session for re-issuing a
   *failed verb* without diagnosing it. That session generalised the lesson into
   "be more hesitant about acting", and stopped restarting. ⇒ **A correction
   applies to the shape it was given about.** Caution earned in one place is not
   caution owed everywhere, and treating it as such costs him the thing he
   explicitly bought with this ruling.

⚖ **The test to run on yourself before waiting for him:** *is this action on the
mandatory-permission list — i.e. an ACTIVE ychrome row?* If no, act. Any other
reason to wait is one of the three above wearing a justification.

## ★★ MUSE'S FIRST-RUN QUESTION IS MUSE, NOT US — IT IS ACCOUNT SETUP (2026-08-09)

**Settled by the owner, verbatim:** *"Muse starts for the first time asking
question but that is normal. That is normal. After account setup the CLI
launches normally."*

**The question it answered:** `muse` was filed as a yggterm bug — it opens with
18 OSC colour queries plus the Kitty keyboard handshake and exits 0 within
seconds, and the entry's theory was that a row's PTY has no renderer attached
yet, so nobody answers and muse leaves. ⇒ **No. That is muse's own first-run
account-setup prompt**, and once the account is set up it starts like every
other CLI. No code change; the `pending-bugs.md` entry is deleted rather than
implemented.

⚠ **What the investigation got wrong, because it is the reusable part.** It
checked that `~/.config/muse/{auth.json,settings.json,trust.json}` were present
and current, and read that as *"account setup is done, therefore this is not a
setup prompt"*. Config files existing is not the same as an account being set
up — **the presence of a config is not the completion of the thing it configures.**
The owner, who has actually completed the flow, could settle in one sentence
what a byte-level pty capture could not.

⇒ ⛔ Do not re-open this from the capture. If muse ever exits with **no visible
question**, that is a different observation and needs its own entry.

## ★★★ QUIET BY DEFAULT — THE CHIME LADDER IS THE ONLY UNQUIET CHANNEL (2026-08-08)

**Settled by the owner, verbatim:** *"Quietly. The only unquiet part is
notifications with the triple beeps."*

**The question it answered:** a session whose recorded cwd no longer exists
already resumes in the nearest surviving ancestor
(`best_effort_cwd_shell_prefix`, `codex_cli.rs`). Should it SAY so? **No. It
stays quiet.** ⇒ No code change; the behaviour already matches, and the
`pending-bugs.md` entry asking the question is deleted rather than implemented.

⚖ **Read it as the general law, because that is how he phrased it.** The product
is quiet by default, and **the notification system is the ONE sanctioned loud
channel.** His *"triple beeps"* is `ChimeTone::Error` — the top of the ladder in
`yggterm-core/src/notification_audio.rs`:

| tone | pattern |
|---|---|
| `Info` | one chime |
| `Success` | one chime — deliberately identical to `Info`; the cabin vocabulary has a single *"something wants you"* and splitting it would make neither recognisable |
| `Warning` | the hi-lo pair |
| **`Error`** | **the hi-lo pair three times over** |

⚠ The patterns are borrowed from aircraft cabin calls (passenger call ·
crew interphone · emergency) and that lineage is in the module comment, but
**yggterm's own names are Info/Success/Warning/Error** — describe a level by the
product's word, not by the aviation one it was modelled on. Note also that
*warning* is the DOUBLE; only `Error` is the triple.

**What this forbids:** inventing a second attention-demanding surface for a
condition that is merely unusual. A best-effort fallback, a substituted path, a
degraded-but-working state — these are handled quietly, and if one genuinely
needs the user, it goes through the notification channel that already exists
rather than growing a new badge, banner, or row decoration beside it.

⇒ Consistent with the sweep policy's §7 silence rule, which was settled the same
day on the same instinct: routine work is silent, and only a state that would
make silence a *false report of health* is allowed to speak.

## ⚖⚖ THE HOT-RESTART GATE IS RELAY-AWARE, DEADLINED, AND REPAIRS WHAT IT BREAKS (2026-08-08)

**Settled by the owner, and it unblocks the CONSTITUTION's unmet guarantee.**
Full design: [`spec-hot-restart-relay-gate.md`](spec-hot-restart-relay-gate.md).
His ruling, in his own structure:

1. **A relay must force or await the swap BEFORE handing off**, so no successor
   is born onto a stale daemon. *"The mechanism should not stale the daemons."*
2. **Queue and wait** when sessions are running, whether in relay mode or
   standalone.
3. **After 30 minutes, force the swap**, stalling the working sessions, **and
   then inject `continue` into their prompts.**
4. **A session stalled at a question is NOT working** and is freely restarted.
5. **A session running sub-agents is waited for, without deadline** — *"the 30
   min rule does not apply here."*

⛔ **This SUPERSEDES the standing prohibition in the campaign memory** against
putting a deadline on the idle gate. That review failed a design that was a bare
timeout on an absence-gate. This one carries the two things that review was
missing: a **positive** definition of "working" (not inferred from silence) and a
**repair** for what it interrupts — plus a refusal to interrupt the one class
where repair is impossible. Do not re-litigate it by citing the old ⛔.

**Live evidence at the time of the ruling:** GUI 3.0.67, daemon 3.0.65,
`hot_restart_pending: true` with `hot_restart_blockers: []` and
`block_reason: null` — the gate reporting that nothing blocks it while not
firing, **241 minutes after the last successful swap**.

## ★★★ NOISE DELETION IS QUARANTINE-FIRST (2026-08-20)

**Owner-answered** in the wave Q/A and relayed to this lane by the orchestrator,
which confirmed the provenance when asked. It refines, and does not overturn, the
2026-08-08 ruling below: noise still goes, and it still never goes by `unlink`.

Fleet-wide, a noise session is **renamed into a `.noise/` sidecar beside its own
store** (⛔ never a temp directory — `/tmp` is a tmpfs on at least one host, so
"quarantine" there is deletion that also spends RAM), swept after **7 days**,
with a **ytrace incident per action carrying the path and the reason**. Direct
`rm` returns only when quarantine has earned trust.

Mechanism and the reason the sidecar beats a suffix:
[`spec-sweep-policy.md`](spec-sweep-policy.md) §9.2a.

⚠ **This is not a change to scanning.** `is_noise_session_file` classifies and
never removes — both callers `continue`, and a test pins it. There was no `rm`
in the scan to convert.


## ★★★ A LOST SESSION SHOWS; A NOISE SESSION IS DELETED (2026-08-08)

**Two rulings, minutes apart, on what the sweep surfaced.** Verbatim: *"They
should show."* and *"Noise sessions should be deleted."*

**What they were about.** 125 `.bak.` copies on the GUI host had no live rollout
at all — **67 distinct sessions that the 2026-03-14 codex migration LOST**: it
wrote the backup and never produced the replacement. None has a row in codex's
own `threads` table, so codex did not know about them either, and yggterm hid
them because `store_excluded_name_fragments` rejects any name containing
`.bak.`. Among them were two sessions of **11,006 records / 181 user turns**.

**What the two rulings mean together, and it is a design principle, not a
chore:** *visibility* and *retention* are different questions and were being
answered by one mechanism — the filename. Hiding a session by name meant "we do
not show backups" was silently also deciding "and you may never see this
session again". The two now have two answers, both keyed on SUBSTANCE:

- **Lost sessions are RESTORED** to their canonical `<base>.jsonl` name. This
  was chosen over teaching the index to display `.bak.` files, because a rename
  mints no second kind of session file: the orphan becomes an ordinary session,
  visible to yggterm's existing scanner *and* to codex's own walk, with no code
  change. Reversible, moves no bytes, manifest at
  `~/.yggterm/bak-restore-manifest.jsonl`.
- **Noise is DELETED** — but by the spec's own §9.2 deferred destroy (trash hop
  with a `.trashed-<ms>` suffix), never `unlink`, because for these the copy was
  the only one.

**Executed on the GUI host 2026-08-08:** 5 sessions restored (623 live, up from
618), 118 noise copies trashed, 0 orphans left, 787 KB recoverable.

⛔ **The floor is RECORDS, not user turns**, and this corrected an error in
`spec-sweep-policy.md` §4 — see that section.

## ★★★ THE SWEEP SYSTEM — INVISIBLE BY DEFAULT, AND IT MAY REWRITE A TRANSCRIPT (2026-08-08)

**Settled by the owner, verbatim on the shape:** *"I mostly want the processes
to be automatically taken care of without me being ever informed. But I can
manually request too."*

Design and thresholds: [`spec-sweep-policy.md`](spec-sweep-policy.md). Three
clauses were the owner's own calls and are not to be re-litigated:

1. **Compaction may rewrite an agent CLI's transcript, because yggterm restores
   it before handing off.** Offered as three options (never touch a transcript /
   one-way strip to a placeholder / externalize with rehydration on resume) and
   he chose **rehydration**, accepting that the failure mode lands on the resume
   path in exchange for being lossless. ⛔ Conditional on the spec's §5 law: no
   original is released until a rehydrated copy has been read back and matched
   against its pre-strip digest.
2. **Build budgets:** `incremental/` swept **daily**, `target/debug` capped at
   **40 GB** with oldest-first eviction past the cap. Chosen over the
   conservative arm (incremental only) and the aggressive one (purge any debug
   tree idle 30 days), on the integrator host that regenerates ~13 GB/day.
3. **The `emd-renderer` low-resolution webview cache stays infinite and is never
   swept.** The requirement: *"I think it should stay this way."* ⚠ The cache does not
   exist yet; the exemption is recorded ahead of it on purpose, so that whoever
   builds it does not find it swept by an engine that shipped first.

**The silence rule is part of the ruling, not a default.** C0/C1/C2 never speak;
C3 writes one trace line; only `degraded` reaches him, because a sweep that
could not verify what it was deleting is the one state where silence is a false
report of health.

## ⛔⛔ yggterm AUTO-INSTALLS AND AUTO-UPDATES **EVERY** CLI, ON EVERY CONNECTED SYSTEM INCLUDING LOCALHOST (2026-08-08)

**Settled by the owner, verbatim:** *"Trying to launch Muse CLI shows
notification to install it. yggterm should auto install, update ALL clis in all
connected systems including localhost."*

**This overrides two standing design decisions, both of which must now change:**

1. **`CliInstall::VendorScript` no longer means "record the URL and refuse".**
   Its doc comment says *"yggterm records it so the provisioner can name what is
   missing, and does NOT run it unattended"* — that clause is superseded. Muse
   (`https://dev.meta.ai/install.sh`), and every other vendor-script CLI,
   is to be installed automatically.
2. **Muse is NO LONGER AN OWNER GATE.** `owner-attention.md` parked it as
   needing his login first; he has now ruled that the INSTALL must happen
   unattended. (A LOGIN may still be his — installing a CLI and authenticating
   it are different acts — but the install must not wait on him.)

**"update" is half the ruling and is the half with no code at all today.** The
provisioner installs on demand at launch; nothing keeps an already-installed CLI
current, on any host. Both verbs are owed, on **all connected systems including
localhost** — localhost named explicitly because the fleet paths and the local
path are different code today.

⚠ **Stated once, not as an objection:** this makes yggterm pipe a vendor's
`install.sh` from the internet, unattended, on every machine it touches. That is
his call to make on his own fleet and it is made; the implementation should still
prefer the CLI's own updater where one exists, keep every install USER-LOCAL (the
existing `⛔ never sudo` rule is untouched), and record what it ran.

Build state: [`pending-bugs.md`](pending-bugs.md) ▸ *AUTO-PROVISIONING…*.


## ★★ `codex-anything` IS NOT A CLI — IT IS A CODEX SESSION'S FLIP SWITCH (2026-08-08)

**Settled by the user, verbatim:** *"we should not have codex-litellm as another
CLI. It is a special codex session flip switch to codex-litellm (which I will
later rename to codex-anything). It is a codex ONLY sessions superpower."*

⛔ **THE NAME IS LOCKED — same day, second directive:** *"Everywhere start
referencing codex-litellm as codex-anything from now on. The name is locked but
the repo and binary is still called codex-litellm."*
⇒ **`codex-anything` is the name in every surface a human reads** — UI labels,
docs, specs, commit messages, this file. **`codex-litellm` survives only as an
identifier**: the repo, the binary at `~/.yggterm/ynpm/bin/codex-litellm`, the
provider key in `~/.codex/config.toml` (`[model_providers.litellm]`), and any
path or package name. ⛔ Do not rename the binary to chase the label, and do not
let the label leak back into an identifier — that is how one thing becomes two.

⇒ It is **not** a first-class agent CLI, it gets **no** row in the
`Open Session Here ▸` submenu, **no** icon of its own, and **no** row in the
extra-args modal (`spec-agent-cli-extra-args-modal.md`). It is a *mode a codex
session can be flipped into*, and the flip belongs to the codex session's own
surface.

⚠ It is a `--kind` value today (`codex, codex-litellm, claude-code, pi,
opencode, qwen-code, kimi, muse, antigravity`) and has its own provisioned
binary at `~/.yggterm/ynpm/bin/codex-litellm` on every host. Removing it from the
kind list without removing the capability is the work; it is filed in
[`pending-bugs.md`](pending-bugs.md).

⚖ The flip belongs to the codex session's own surface: a **codex ↔ Anything**
slider in settings (`spec-settings-model-providers.md`), never a separate row in
the session menu.

## ★★★ A RUNNING SESSION KEEPS ITS START-PAGE CARD (2026-08-06) — REVERSES A 2026-05-26 CALL

**Settled by the user, verbatim:** *"when I launch a session that entry drops
from the startpage. This is buggy behavior. If the session is open it should
switch to that not LIE about sessions present."*

This **reverses** the 2026-05-26 call that live sessions are deliberately absent
from start-page recents. That call is not being re-litigated by argument — the
user changed the answer, which is the only thing that may reopen one.

Worth recording *why* the old call stopped holding, because the reasoning was
sound when it was made. Its stated premise was that live sessions are "already
surfaced in the Live Sessions sidebar group", so the start page did not need to
be a third presence. On 2026-08-06 a daemon-reachability bug emptied that
sidebar group, and the strip turned one broken surface into total invisibility:
the sessions were running, and no surface in the product admitted they existed.
A rule that is only correct while another surface is healthy is a rule with a
hidden dependency.

- **A live session keeps its start-page card**, and it sorts ABOVE stored ones —
  running-now outranks a file mtime, and live rows frequently carry no mtime.
- **Opening that card SWITCHES to the running session**; it never starts a
  second copy.
- **One session, one card.** A live row and its stored transcript row collapse,
  deduped on session id rather than path, because no path normalization relates
  `local://<id>` to `~/.codex/sessions/<id>.jsonl`.
- Unchanged: the 2026-05-25 dual-presence claim (Live Sessions group + cwd tree)
  and start-page recency ordering below the live block.

## ★★★ 3.0.0 IS THE libyggterm SEPARATION RELEASE (2026-08-02)

**Settled by the user, verbatim:** *"I previously reserved v3 for all platform
builds but the libyggterm separation is the major change in our repos."*

This **redefines** 3.0.0. It was scoped as the Windows/macOS platform-builds
release; it is now the release that separates `libyggterm` from yggterm. Do
not re-open it by pointing at the old scope.

- **3.0.0 gates on:** the rewire building, suites green, install path verified
  on the release lane. Linux.
- **3.0.0 does NOT gate on:** Windows or macOS building — those become 3.x
  milestones; nor on eMudhra/TM-A, which gates Substack posts naming yggterm
  and never gates a release.
- **Releases are load-bearing** (yggclient pins fetch them): additive only,
  never delete or replace an old release.

The cut is `yggui` + `yggui-contract` **only**. `emd-renderer` and
`yggterm-platform` stay here. Under-cutting is reversible in one commit;
over-cutting is a one-way door.

⚠ **The `emd-renderer` half of that sentence was superseded by the user the
same day — see the next entry.** It is left standing rather than edited,
because this file records what he settled and when; what it must not do is
answer the licence question twice. For `emd-renderer`, the next entry is the
answer. `yggterm-platform` still stands exactly as written.

## ★★★ `emd-renderer` IS A PLATFORM LIB — IN libyggterm (2026-08-02)

**Settled by the user, later the same day, and it OVERRIDES the entry above
where that entry says `emd-renderer` stays.** emd is a **platform organ of the
app pipeline**, and its intended consumers are every pipeline app — yedit and
ztlkasten's document surfaces, breezed, charts-webapp. It is not a part of the
terminal that happened to be reused.

Executed 2026-08-02: the crate and its spec moved to
`yggdrasilhq/libyggterm` (tag `v0.3.0`) and yggterm consumes it as a pinned
git dependency like the rest of libyggterm. `yggterm-platform` is untouched
by this call.

⛔ Do not read the two entries as a contradiction to be resolved by argument.
The first is the narrow-cut *rule*; this is the user applying that rule to one
crate whose role he restated. Only the user moves another crate.

## ★★★ USER-SETTLED CALLS + FEATURE REQUESTS

**★★★ USER-SETTLED CALLS + FEATURE REQUESTS (2026-07-26, verbatim intent).**
These answer questions an agent asked; do NOT re-litigate them.
1. **PLAIN SHELLS ARE FIRST-CLASS AND MUST SURVIVE A DAEMON BUMP.** Settled by
   the user. The 2.12.15 bump lost `local://b7ccbab4` ("ychrome HTTP Fixture
   Support") because a plain shell cannot migrate — no `SCM_RIGHTS` fd passing
   exists anywhere in the tree, so the only way to move a PTY is
   kill-and-re-resume, and a shell is not re-resumable. **That is now a BUG,
   not a documented limitation.** Two levels of fix, both wanted: (a) the ROW
   must survive even when the PTY cannot, so the user can restart it with a
   click; (b) properly, lossless fd handoff so the PTY survives too.

   **LEVEL (a) IS BUILT — ⚠ NOT LIVE-VERIFIED (the deploy happens after the
   lane that wrote it, so this entry STAYS until a real bump proves it).**
   What the cause chain actually was, and where each half is fixed:
   - The predecessor advertises its ROUTINE persist as `live_terminal_sessions`,
     and a routine persist synthesizes no `restore_reason` — so the successor
     adopted the shell (correctly: the peer still owned its PTY, which is the
     `peer_live_row_is_adoptable` rescue arm) but the adopted row carried no
     record of WHY it was there. Fixed by `peer_live_rows_marked_as_rescued`
     in `adopt_missing_live_session_rows_from_reachable_daemons`: rows the
     peer still owns are stamped with the handover restore reason before
     admission. The ownerless-agent arm is deliberately NOT stamped.
   - Then, the moment the predecessor retired and the PTY died,
     `apply_terminal_runtime_truth_to_snapshot` erased the row: a shell has no
     agent-store arm to fall back on. Fixed by
     `snapshot_session_is_handover_orphaned_row` — a row that crossed a daemon
     handover survives its runtime as a RUNTIME-LESS row
     (`TerminalLaunchPhase::RemoteBootstrap`, the same shape agent rows
     already use), and the click resolves through the ordinary
     `terminal_spec` → shell launch command at the recorded `Cwd`. Scrollback
     is lost at this level; the row, title, cwd and POSITION are not.
   - The discriminator is deliberately narrow: **a shell whose own PTY exited
     (the user typed `exit`) is still a husk and still disappears.** That is
     the same class `peer_live_row_is_adoptable` refuses, and widening the
     arm to "any Shell" would put guihost's three ownerless loopback shells
     (`local://3803a7ed`, `local://5220ce5d`, `local://a689ee28`) back on
     screen. It also does NOT weaken keep-alive: `PrepareClientClose` still
     removes a non-keep-alive shell from the live order outright, so a GUI
     close never reaches this filter.
   - **Known residual, level (a):** the mark is only re-applied on an
     update-restart persist and on a rescue adoption. A daemon killed WITHOUT
     a handoff (`kill -TERM`, a crash) writes only routine persists, so a
     shell row cold-restored from that file has no mark and is still hidden.
     Closing that means letting the routine persist carry the row's existing
     `Runtime Restore Reason` metadata instead of re-deriving it — cheap, but
     it also widens `live_session_restart_protected`, so it was left out
     rather than guessed at.
   - **Second residual:** nothing CLEARS the mark once the successor spawns
     its own PTY for the row, so a rescued shell the user later exits keeps a
     runtime-less row instead of becoming a husk. That reads as correct under
     call #4 ("no runtime is none of our business") and as a husk under
     requirement 3 below — which is exactly the question requirement 3 says to
     ask the user rather than guess. Clearing it at the `ensure_session`
     chokepoint is the obvious fix once that answer exists.

   **LEVEL (b) — LOSSLESS `SCM_RIGHTS` FD HANDOFF: where it would slot in.**
   ⏳ **INCREMENT 1 IS MERGED (2.12.17); INCREMENT 2 IS NOT BUILT.** Nothing
   is wired into the handoff yet, so level (b) changes no behaviour today —
   no PTY has ever moved. The map below is unchanged and is still the sizing
   document.
   - **Increment 1, merged — the child handle learns Owned vs Adopted.**
     `PtyChildHandle` is `Owned(Box<dyn Child>)` vs
     `Adopted { pid, start_time }`, and every call site is taught which it
     holds: `is_running()` replaces `try_wait().is_none()` everywhere, because
     the old shape forced every caller to think in exit statuses, which an
     adopted child can never supply. Three rules are enforced rather than
     described — an Adopted child NEVER reports an exit status (fabricating a
     success would be worse than returning nothing); killing it is explicit,
     since dropping the master only SIGHUPs the foreground group; and identity
     is **(pid, start_time)**, never the pid alone, gating SIGNALLING as well
     as reporting, which is the assertion that actually prevents killing a
     stranger after PID reuse. Found while building, not in the spike: an
     adopted child has a ZOMBIE WINDOW nothing reaps on our behalf, so `/proc`
     state `'Z'` must read as dead or every shutdown path waits out its full
     timeout on an already-dead process. `ReceivedMasterPty` — the master type
     `portable_pty` cannot build (`UnixMasterPty` and `PtyFd` are private and
     `openpty()` always creates a NEW pair) — is in-tree and under test but
     deliberately unused: `F_DUPFD_CLOEXEC` never plain `dup` (a plain `dup`
     leaks the master past exec, the slave's hangup never arrives and the
     shell never sees EOF), `EIO` mapped to EOF exactly as `PtyFd` does, and
     dropping the writer sends newline + the termios `VEOF` byte so the
     trait's documented EOF contract still holds. The adoption machinery is
     Linux-gated **at the variant**, so the module compiles on every target
     rather than only the one it was written on.
   - ✅ **Increment 2 — the `sendmsg` wiring — IS BUILT AND RUNNING.** *(This
     clause said "integrator-gated and NOT built" until 2026-08-22. It is
     `pty_handoff_wire.rs` (the fd), `pty_handoff.rs` (the protocol) and the
     daemon's handoff listener; measured on the build host in one night, 135
     adoptions and four sweeps reporting `AllMoved`. The stale line was cited
     as evidence that a new daemon has no way to take over a PTY, which sent
     readers looking for a mechanism that already existed.)* Both settled
     decisions hold exactly as written and were not re-litigated: the
     transcript payload travels BEFORE the fd, and **`sendmsg` success is the
     commit point** — after it the fd belongs to the successor, so nothing
     downstream may be recovered by re-sending.
   - ⭐ **A REFUSAL IS ANSWERED BEFORE THE COMMIT POINT, NOT AFTER IT.** The
     successor's seat check (*is a DIFFERENT live child already under this
     key?*) used to run only once the descriptor had crossed, so a refusal
     booked a failed handoff and the predecessor could never reach the
     `AllMoved` that lets it retire — a daemon pinned for life holding every
     session it owns. The metadata line already carries the whole input to
     that decision, so the successor now answers a **verdict line** before the
     `sendmsg`. This does not move the commit point and does not change the
     refusal POLICY; it changes only WHEN the policy is applied.
     ⛔ It is deliberately NOT a wire-version bump: a bump makes every older
     successor refuse the whole handoff, and version coexistence is the
     constitution's promise. The step is additive and asked-for — the
     predecessor sets `precommit_verdict` in the metadata, an older successor
     ignores an unknown field, and the successor answers only when asked, so
     an older predecessor never sees a line where it expects its ack.
   - **Who owns the fd.** `PtySessionRuntime` in
     `crates/yggterm-server/src/terminal.rs` holds
     `master: Arc<Mutex<Box<dyn MasterPty + Send>>>`, and
     `TerminalManager { sessions: HashMap<String, PtySessionRuntime> }` is the
     map keyed by runtime key. The raw fd is already reachable —
     `master.as_raw_fd()` is what `foreground_process_group_leader` uses for
     `tcgetpgrp` — so the SEND side needs no new plumbing into the pty layer.
   - **Who owns the child.** `PtySessionRuntime.child:
     Arc<Mutex<Box<dyn Child + Send + Sync>>>`. This is the part that does not
     travel: a `Child` handle cannot cross a process boundary, and the shell
     is the predecessor's direct child. After the fd moves, the successor can
     drive the PTY but cannot `waitpid` it; the predecessor must either stay
     alive as a reaper until it exits (defeats the point) or the child must be
     re-parented to init and the successor must fall back to
     `kill(pid, 0)` / `/proc` liveness. **Decide this before writing any
     `sendmsg`** — it is the actual design question, not the ancillary data.
     ✅ **DECIDED and built in increment 1:** re-parent to init, no lingering
     reaper, `/proc` liveness keyed on (pid, start_time).
   - **Who owns the scrollback.** The reader thread plus `chunks`,
     `seq`, `retained_bytes` and `spawn_id` on the same struct. The fd alone
     hands over a live terminal with an empty transcript, so the ring has to
     travel beside it (the existing `terminal_snapshot` payload is the obvious
     carrier) or the user gets a working shell with no history — barely better
     than level (a).
   - **Where `sendmsg` would live.** The wire is one JSON line per request over
     a `UnixStream` (`read_request` / `write_response` in `daemon.rs`), which
     has no room for ancillary data — `SCM_RIGHTS` needs a real `sendmsg`
     on the same socket, so this must be an out-of-band step on the handoff
     connection, not a new `ServerRequest` field. The natural site is the
     `ServerRequest::HotRestart` preserving-handoff branch in `daemon.rs`,
     immediately where it calls `PreservedTerminalOwnerRegistry::write_handoff`
     — that registry (`hot-update-terminal-owners.json`, runtime key → owner
     socket + pid) is already exactly the list of fds that would be sent, and
     `attempt_self_retire_preserving_handoff` is the caller that reaches it on
     a `disk_binary_replaced` retire.
   - **The receive side is the expensive half.** `portable_pty`'s `MasterPty`
     is a trait object with no `from_raw_fd` constructor, so the successor
     cannot rebuild a `PtySessionRuntime` from a received fd without either a
     local Unix master type implementing the trait or a fork of the pty layer.
     Budget the work there, not in the socket call.
   - **What it would retire.** `session_kind_is_migratable_agent` could then
     admit `Shell`, and `progressive_migration_session_released` would stop
     being kill-and-re-resume for every kind — which is also what unpins the
     supernumerary daemons that one idle `bash -i` keeps alive forever.
2. **THE ROW-ORDER LEDGER WAS WRITE-ONLY ON RESTORE. ✅ FIXED AND PROVEN LIVE
   ACROSS THE 2.12.16 DAEMON BUMP — 22 rows before, 22 after, ORDER IDENTICAL,
   and the pre-swap receipt was written.** That was the maiden constitution
   deploy and it is the proof this clause asked for; the mechanism below is
   kept as the record of WHY it holds. Every future bump re-proves it silently
   through the J-battery, so a bump that scrambles the order is a REGRESSION,
   not a fresh discovery.
   The original defect, for the record: verified across the 2.12.15 bump, the
   ledger was byte-identical before and after (143 entries, the user's curated
   order intact) and *nothing read it back*. Restored rows land first, adopted
   live rows are appended after, so the user's two live sessions moved from
   positions 1-2 to 6-7 and they had to re-curate by hand for the third time
   in a day.
   What now exists (`crates/yggterm-server/src/row_order_ledger.rs`):
   - **The restore.** `reconcile_order_with_remembered` is the one owner of
     the rule — rows the ledger knows take the ledger's relative order; rows
     it has never seen keep the slot the anchored import walk
     (`import_peer_live_rows_in_order`) gave them, still under the same
     neighbour. Both handover rebuild passes
     (`run_deferred_preserved_owner_deep_reconcile` and
     `takeover_superseded_daemon_state`) end by applying it, **before** their
     own persist — `persist()` records the live order INTO the ledger, so
     persisting the freshly-imported scramble first would erase the very
     arrangement the restore reads. It reconciles against
     `DaemonRuntime::booted_with_row_order`, the ledger as this daemon booted,
     for the same reason.
   - **It cannot resurrect.** The reconcile is a permutation of the rows the
     daemon already holds, and `replace_live_session_order` separately refuses
     any path that is not already a row — two independent refusals, each
     locked by its own test, so a tombstoned row in the ledger stays out.
   - **The reorder verb exists and is fixed** (it had been added since this
     entry was written; the defect was that it ignored dormant rows and
     reported success anyway — field guide §4.5). It now moves dormant rows
     and answers with `applied` / `skipped` lists.
   - **The pre-swap receipt** lands at
     `~/.yggterm/manual-snapshots/pre-daemon-swap-<unix-secs>-<pid>.json`,
     written by the outgoing daemon on `PrepareUpdateRestart` and by the
     incoming daemon before it imports a row.
   **How it was closed, and how every bump re-checks it:** capture
   `server app rows` before and after the swap, confirm the order is
   unchanged, and confirm a `pre-daemon-swap-*` file appeared. Never on unit
   tests. (What this entry still does NOT cover: a plain shell's row surviving
   a bump — that is level (a) above, and it has not been exercised by a real
   swap yet.)
3. ✅ **RESURRECTION IS FIXED, PROVEN ACROSS A REAL VERSION BUMP.** 8 closed
   rows, 8 tombstones kept, **0 resurrected**, 0 orphaned processes, and the
   daemon self-retired gracefully in 40 s. Keep this result; it is the
   baseline any future change to the import path must not regress.
4. **A ROW WITH NO RUNTIME IS CORRECT AND DESIRABLE.** User's words: *"No
   runtime is none of our business. The user can click to start it."* The
   model is explicitly GTA 5 vs Crysis — an asset that is not rendered but
   looks rendered. Do NOT reap runtime-less rows; freeing the runtime while
   keeping the row IS the feature.
5. **yedit AND ychrome CLOSE ON EVERY RESTART AND MUST NOT.** They should stay
   up and stay on their **libyggterm surface**, not fall back to the terminal
   surface.
   **CAUSE (found, and it is not what the symptom says): the apps never
   closed.** They run in daemon-owned PTYs and survive the GUI fine. What dies
   is the CLIENT's memory of their surfaces — both `web_surfaces` and
   `sidebar_contributions` are built by an OSC 7717 parser that only exists
   while a terminal host is MOUNTED. After a relaunch the tables are empty,
   so every session paints the terminal surface. The OSC heartbeat cannot
   repair it: it reaches only a session whose host is mounted (so never a
   background row), and a two-tier app like yedit declares exactly ONCE and
   exits, so there is no heartbeat to catch at all. Both daemon-replay rebuild
   paths already existed — they were just wired to agent verbs only
   (`right-panel pane:<id>`, `web ensure --session`) and to nothing that runs
   on its own.
   **FIX (GUI-side, no daemon change, no version bump): `restore_app_surfaces_tick`**
   on the 2.5s working-flags poll tick drives those SAME two rebuild paths.
   Endpoint-probed liveness, never declare age (the rail half already gets
   this right — see "liveness is the ENDPOINT" below); a dead endpoint or an
   unanswerable preserved owner degrades to the terminal view with
   `daemon_declare_endpoint_dead` / `daemon_declare_unavailable` /
   `daemon_declare_absent` in the trace, never a blank surface. One ask per
   (session, `terminal_process_id`), so a handover that re-resumes a PTY
   re-arms it and nothing else becomes a per-tick daemon poll; 3 sessions per
   tick; active row first. It never activates a session, moves focus, or opens
   a rail — it restores surface STATE, which the user sees when they visit.
   ⚠ **NOT yet verified live on guihost.** Unit-locked only (4 decision locks +
   a wiring scan). The live proof owed: restart the GUI with a yedit and an
   ychrome session running, then confirm both come back on their own surface
   without a manual reopen, and that `app_surface_restore` appears in the
   trace.
6. **★★★ AGENTS MUST DRIVE SHADOW SURFACES EVEN WHILE THE USER'S GUI IS
   CLOSED.** Felt concretely: two background filing agents each drove a ychrome
   session row and the GUI host burned. This is the same requirement as
   server-side rendering — agent browsing should never have been on the GUI
   host (docs/optimization-pass.md WS2, `ychrome/docs/agent-engine.md`).
   Wanted as a real feature, not a workaround.
7. **DAEMON HANDOVER MUST TELL THE USER AND STOP DRAWING.** On a daemon
   version change the GUI host burns. Spawn a notification ("daemon is
   changing, please wait"), **stop drawing the terminal for the duration**, and
   entertain the user. The render cost during handover is the thing being
   avoided, so the fix is to stop painting, not to paint a spinner harder.

   ⏳ **BUILT, NOT YET LIVE-VERIFIED (GUI-side, no daemon change — it deploys
   without a version bump).** `crates/yggterm-shell/src/handover_gate.rs` is
   the one owner of the predicate, derived from the DAEMON'S OWN report
   (`preserved_terminal_owner_keys` — the keys it serves but a predecessor
   still owns), scoped to the runtime keys this client has mounted, and
   resolved when the successor adopts them. On the ON edge: a coalescing
   "Daemon updating" job notification, a static veil over the viewport, and
   the terminal read/write path stops — no daemon read, no `term.write`, no
   render-health sampling (so no recovery `redrawTerminal`), no visible-paint
   scheduling. Resume is the NORMAL read from the unchanged cursor, never a
   daemon-screen replay. Three fail-safes: the first observation is a baseline
   (a GUI starting beside a lingering preserved owner never opens veiled), an
   unreadable status resumes paint, and a 90 s ceiling ends any suspension and
   latches that handover so it cannot re-arm. Probe it at
   `server app state` → `handover_paint`; trace events
   `handover_paint_suspended` / `handover_paint_resumed` (component
   `daemon_handover`).
   **Still open:** (a) live proof on guihost across a real daemon bump — nobody
   has watched this fire yet; (b) detection latency is bounded by the
   runtime-status poll (10 s busy / 60 s idle), so the notification can land
   several seconds into the handover — a cheaper immediate trigger (e.g. an
   out-of-band status refresh on the read loop's cursor-rewind tell) is the
   obvious follow-up; (c) suspending reads for a long handover can overrun the
   daemon's 512-chunk ring, which lands on the existing `resync_required`
   path (scrollback-preserving screen reconcile), unchanged by this lane.
8. ✅ **AUDIO NOTIFICATIONS NEED A PRE-ROLL — CLOSED 2026-08-02, CONFIRMED BY
   THE USER BY EAR.** The premise the first implementation was built on was
   wrong (the webview never made a sound at all), so the shipped path is native
   Rust and the numbers are the measured ones: **pre-roll 0.70 s**, flush tail
   **1.10 s**, TPDF dither at ~-57 dBFS **spanning the whole render, not just
   the front** — the tune is mostly silence by duration, so a front-only
   pre-roll left every later note exposed to a sink that had gone back to
   sleep, which was the reported ending-clip. The context is long-lived rather
   than opened per chime, the adaptive skip is real
   (`NOTIFICATION_PREROLL_LINK_AWAKE_WINDOW_MS`, 10 s, traced as
   `notification_sound_preroll`), and `yggterm_core::notification_audio` owns
   pre-roll, tail and dither for BOTH players so the native CLI and the webview
   script cannot drift into two different chimes.


## ★★★ USER REQUIREMENTS FOR THE SESSION-ROW LIFECYCLE (stated 2026-07-26, after

**★★★ USER REQUIREMENTS FOR THE SESSION-ROW LIFECYCLE (stated 2026-07-26, after
curating the list by hand TWICE).** The user's words: *"A daemon bump and
restart should not destroy the row order and number of sessions. If destroyed
this order is supposed to be snapshotted properly. And lastly all the rows not
connected should die (gracefully is recommended)."*
1. **A daemon bump must preserve row ORDER and COUNT.** ✅ Verified for a
   GUI-only restart 2026-07-26 (21 rows, byte-identical order across the swap,
   snapshot at `~/.yggterm/manual-snapshots/pre-gui-restart-*`) and ✅ **PROVEN
   ACROSS A REAL DAEMON BUMP on 2.12.16** — the case that actually breaks it,
   where rows are re-imported from peer daemons: **22 rows before, 22 after,
   ORDER IDENTICAL**. The anchored-placement fix
   (`import_peer_live_rows_in_order`) has now been exercised by a real daemon
   swap. Every later bump re-proves this silently through the J-battery, so a
   scramble is a regression to bisect, not a new finding.
   ⚠ **What is still NOT exercised: a plain shell's row surviving a bump**
   (level (a) in standing-traps item 1). The 2.12.16 proof says nothing about
   that half.
2. **If order is destroyed it must be recoverable from a snapshot.**
   ✅ **BUILT AND PROVEN LIVE across the 2.12.16 bump** (order identical, and
   the pre-swap receipt was written).
   `~/.yggterm/row-order-ledger.json` records order+membership and
   `removed-rows.json` records closes; the original defect was that nothing
   RESTORED from them automatically, and an agent had to reconstruct by hand.
   Both halves now exist and both ran — the automatic restore on every handover
   rebuild pass, and the pre-swap receipt at
   `~/.yggterm/manual-snapshots/pre-daemon-swap-<unix-secs>-<pid>.json`.
   See standing-traps item 2 above for the mechanism.
3. ✅ **"All rows not connected should die" — DECIDED by the user
   (2026-07-26, asked directly): "not connected" means rows that were
   explicitly CLOSED — by the user or by an agent.** It does NOT mean
   runtime-less rows (call #4 stands: never reap those). That is exactly the
   tombstone plane: both the GUI close and an agent's session-remove flow
   through the same daemon handler (`tombstone_live_row` before
   `remove_live_session`), so the requirement is implemented and was proven
   across the 2.12.15 bump (8 closed, 8 tombstones kept, 0 resurrected).
   One recorded nuance, deliberate: the `PrepareClientClose` non-keep-alive
   reap does NOT tombstone — that is contract death (second-class shells die
   with their GUI), not an explicit close; the import admission predicate's
   owns-runtime refusal is what keeps those husks from coming back.

## ★★★ USABILITY OUTRANKS THE RESOURCE GOALS (owner-settled 2026-08-20)

Stated while locked out of typing to every session on the desktop GUI, via a temporary session
spawned just to say it: the optimization wave's aims (cooler machine, lower RAM) are understood
and wanted — **but yggterm has to stay usable too.** The ordering is a LAW for every optimization
and deploy decision: a change that trades interactivity for watts is the wrong trade. The
canonical case (that day): a total input lockout on the desktop host whose cause the instruments
could not even SEE — keystroke→PTY delivery measured ~1:1 through the lockout window — because
the input chain proves DELIVERY to the pseudo-terminal and never CONSUMPTION by the program
behind it. The owner's eyes outranked every probe, per the standing rule; the half-applied
deploy prolonged the diagnostic fog by leaving newer instruments dead on disk.

⇒ Concretely: deploy verification is against the RUNNING process; input-path regressions are
release-blocking; and any watch/optimization that could degrade interactivity must prove it did
not (the ui/block + input latency instruments are the proof surface).

## THE GUI IS A VIEWER, NEVER A LIFELINE — the row system runs without it (2026-08-22)

Settled while **nothing could attach to the GUI at all**, relayed from a terminal the owner had
to open outside yggterm to say it:

> *"In spite of no yggterm GUI our row system MUST run. In case of my laptop shutdown I don't
> want long agents or N.x.y orchestration systems to crash themselves. In fact, quite the
> opposite. If a GUI is needed then they should spawn a yggterm client in any host and continue
> work. When I spawn my client, I see everything as if nothing has been the issue."*

He named it a SPEC UPDATE of the orchestration system, and it resolves into five clauses:

1. **NO GUI IS NOT A STOP CONDITION.** A long-running agent or an `N.x.y` lane must never
   self-terminate, stall, or abandon work because the GUI died, the laptop shut down, or its row
   stopped rendering. **GUI absence is weather, not a signal about the work.**
2. **ROW LIVENESS IS NOT ATTACHABILITY.** The two are conflated today and that conflation *is*
   the defect below. A session is live because its process is live and its transcript is intact,
   never because something can currently draw it.
3. **A LANE THAT NEEDS A GUI SPAWNS ONE — on ANY host.** It does not wait for his laptop and it
   does not hand the task back to him.
4. **RE-ATTACH IS SEAMLESS ON HIS SIDE.** When he starts his client, everything is simply there —
   same rows, same order, same scrollback — with no evidence anything went wrong. **A viewer
   connecting to work that never stopped, not a recovery flow he has to drive.**
5. **HIS LAPTOP SHUTTING DOWN IS A NORMAL EVENT**, not an incident. Nothing may crash itself
   because of it.

⚖ This is the CONSTITUTION's existing guarantee — *"other agents' sessions survive our restarts"*,
*"the user must never have to know which daemon owns what"* — failing in the direction that hurts
most: **the work survived perfectly and became invisible and undrivable anyway.**

⇒ ⛔ **The constitution text in `CLAUDE.md` is HIS to amend, not a relay's.** This entry records
the settled call; folding it into the constitution proper is an owner action.
