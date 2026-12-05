# Installing and operating yggterm

This page holds the install, command-line and daemon-control material that used to live in the
README. Desktop usage is in [workspace-guide.md](workspace-guide.md); building and packaging
are in [building.md](building.md).

## Overview

yggterm is the operating layer for agent swarms across conventional operating
systems. `ygg` is its primary command-line porcelain. The yggterm desktop is
an optional client of that system, alongside other GUI, web and mobile clients.
The architecture separates durable state, supervised execution and policy from
the interface used to inspect them.

The 4.0 transition is in progress. The Python operator components and bounded
observation readers are published; the portable native CLI seed, complete
correction loop and Windows GUI have remaining qualification gates. Source
acceptance, installation and observed behavior are tracked separately. See
[the system boundary](ygg-system.md) and
[current component status](operating-python-status.md).

## Start with a sentence

```sh
ygg                         # next words and examples
ygg dream                   # dream inspection sentences
ygg help examples --search "unused quota"
ygg dream ls --all           # human-readable dream ledger
ygg service ps --host all
ygg swarm heartbeat --layers
ygg swarm pressure --by plan --explain
ygg schedule ls
```

Use `--json` for structured inspection output. Read source coverage alongside
the rows: exit 3 can retain useful partial records while reporting unavailable,
stale or unknown evidence. `--host all` selects hosts represented by the captured
frame; it does not certify complete fleet enrollment. Exact session attachment,
native quota calibration and conditional-plan execution have separate gates.
Owned compatibility commands retain their component's validation and format.

## Current source installation of the operator components

For a POSIX host with Python 3 and Git, from a checkout:

```sh
git clone https://github.com/yggdrasilhq/yggterm.git
cd yggterm
python3 .agents/skills/yggterm-agent-fleet/ygg-disperse.py install --local
export PATH="$HOME/.local/bin:$PATH"
ygg help examples --search "unused quota"
```

This installs the compatibility command payload. Memory initialization,
observation-kernel packaging and service onboarding have their own owners;
this step does not arm autonomous work or establish node readiness. A source
checkout can select its observation reader explicitly with
`YGG_KERNEL_DIR="$PWD/tools" ygg dream ls --all`. Read the
[onboarding skill](../.agents/skills/yggterm-onboarding/SKILL.md) for the installed
components and their configuration.

The native 4.0 release will make the CLI seed the curl/PowerShell install unit,
with the desktop installed separately through
`ygg ynpm install https://github.com/yggdrasilhq/yggterm`. That release path is
not yet qualified; it must not be inferred from the compatibility installer.

## Existing desktop bootstrap

The following existing bootstrap commands target desktop release artifacts.
They are separate from qualification of the native 4.0 CLI seed.

Linux and macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/yggdrasilhq/yggterm/main/scripts/install.sh | sh
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/yggdrasilhq/yggterm/main/scripts/install.ps1 | iex
```

Yggterm installs into a managed user-space location, wires up desktop
integration, and ships `ynpm`/`ynpx` beside the GUI. `ynpm` owns release
updates, package generations, and fleet distribution.

With the operator CLI installed, run `ygg ynpm self-update` for an explicit
package update, or `ygg ynpm sync-fleet --hosts machine-a,machine-b --integrated`
to distribute verified generations. Desktop-only installations retain the
`ynpm` and `ynpx` plumbing entrypoints during the transition.

Hot update is a session-preservation contract. When an updated client finds a running daemon that still owns live PTYs, the new daemon should come up without killing those runtimes; the old daemon remains a preserved terminal owner and the updated daemon routes terminal I/O through it until the session naturally ends or can be moved safely. If that fault-tolerant handoff cannot be proven, update completion is deferred. Losing the PTY session is a failed update, not a hot update.

Direct installs also expose `yggterm-headless`, the panic-management CLI for terminal incidents. Use it from SSH when a session is hung, slow, missing after restore, drawing incorrectly, or connected to a stale daemon; it gathers a structured picture of daemon reachability, session presence, latency, and restart/update state without depending on the full desktop shell.

Useful daemon-control scenarios:

```bash
yggterm-headless server monitor --scenario panic-report --expect-path "live::<session>" --jsonl-out ~/.yggterm/scratchpad/yggterm-incident.jsonl
yggterm-headless server monitor --scenario panic-report --iterations 30 --interval-ms 1000 --jsonl-out ~/.yggterm/scratchpad/yggterm-watch.jsonl
yggterm-headless server monitor --scenario server-list
yggterm-headless server monitor --scenario hot-restart --all --timeout-ms 30000
yggterm-headless server monitor --scenario wait-session --expect-path "live::<session>" --timeout-ms 30000
yggterm-headless server monitor --scenario latency-check --all
yggterm-headless server monitor --scenario managed-cli-refresh --foreground
```

Yggterm also ships an always-on event trace so sluggish sessions can be debugged after the fact or while the app is still running:

```bash
yggterm server app state --timeout-ms 5000
yggterm server app rows --timeout-ms 5000
yggterm server app focus --timeout-ms 5000
yggterm server app open "remote-session://buildbox/<session-id>" --view terminal --timeout-ms 8000
yggterm server app screenshot ~/.yggterm/scratchpad/yggterm-shot.png --timeout-ms 10000
yggterm server app screenrecord ~/.yggterm/scratchpad/yggterm-shot.mov --duration-sec 12 --timeout-ms 25000
yggterm server screenshot app ~/.yggterm/scratchpad/yggterm-shot.png
yggterm-headless server trace tail 200
yggterm-headless server trace follow 200 500
yggterm-headless server trace bundle 200 --screenshot > yggterm-trace.json
```

`server app ...` is the SSH-reachable YggUI control plane. `state` returns the live shell/window snapshot, `rows` dumps the merged visible sidebar tree exactly as the running app sees it, `open` queues a specific visible row into preview or terminal mode, `focus` raises the running window, `screenshot` asks the app to capture itself, and `screenrecord` captures a timed recording of the live app window through the native app backend. On Linux, app screenshots come from the embedded WebKitGTK surface instead of `spectacle`, `import`, or DOM-to-canvas hacks. On macOS, app screenshots and recordings are routed through the native `screencapture` window path tied to the live NSWindow. `server screenshot app ...` remains as a compatibility alias, and `trace bundle --screenshot` now includes the live app-state snapshot before falling back to external desktop tools when there is no app response. The trace lives at `~/.yggterm/event-trace.jsonl` and is designed to stay on during dogfooding, with lightweight rotation once it gets large.

## Demo And Release Evidence

Yggterm is also the first consumer of a broader `yggui` product pipeline for AI-first desktop apps:

- deterministic app-control macros
- always-on UI and daemon traces
- proof bundles with screenshots, recordings, and state dumps
- curated changelog entries backed by those proof bundles
- release pages and marketing material generated from the same evidence

The in-repo structure for that work lives here:

- [docs/demos/ARCHITECTURE.md](demos/ARCHITECTURE.md)
- [docs/demos/FORMAT.md](demos/FORMAT.md)
- [docs/demos/STYLE.md](demos/STYLE.md)
- [artifacts/demos/unreleased/README.md](../artifacts/demos/unreleased/README.md)
- [.agents/skills/yggui-changelog-demo/SKILL.md](../.agents/skills/yggui-changelog-demo/SKILL.md)

The intent is to keep release notes, QA evidence, and demo capture as one pipeline rather than three disconnected chores. `yggterm` is the first proving ground; later `yggui` apps should be able to reuse the same manifest format, macros, proof bundle structure, and release-page generation flow.

For apps built on `yggui`, keep one canonical SVG icon in-repo and regenerate the runtime PNG from it instead of hand-editing both assets. This repo uses:

```bash
./scripts/render-icon-assets.sh
```

That keeps the window icon, direct-install desktop assets, and packaged integrations on the same artwork.
