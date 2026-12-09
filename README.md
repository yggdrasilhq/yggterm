# yggterm

yggterm is a terminal app that keeps your work sessions alive across machines, with a
command-line tool, `ygg`, for running and watching many AI coding agents at once.

Terminal work is rarely one shell doing one thing. It is many long-running sessions on several
machines, SSH connections that drop, AI agent conversations, and half-finished threads of
thought. When a laptop sleeps or a window closes, you lose not only the processes but the map
in your head of what was running where, and why. I built yggterm so that a background service
on each machine owns the sessions. They survive switching views, and the ones you mark Keep
Alive survive closing the app. A sidebar tree organizes them and can show generated titles
and summaries. The same pieces now coordinate AI coding agents spread over several computers,
and `ygg` is the command line for that side.

## Try it

Install the desktop app on Linux or macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/yggdrasilhq/yggterm/main/scripts/install.sh | sh
```

On Windows, in PowerShell:

```powershell
irm https://raw.githubusercontent.com/yggdrasilhq/yggterm/main/scripts/install.ps1 | iex
```

To build from source you need Rust 1.94.0:

```bash
cargo +1.94.0 run
```

The `ygg` command line is installed separately from a checkout; the steps are in
[docs/getting-started.md](docs/getting-started.md).

## What works today

- Local shells, SSH sessions and agent sessions (Codex and other agent command-line tools)
  run in a background service, so switching views does not kill them.
- Sessions you mark Keep Alive survive closing the app and come back when it restarts.
  Closing the last window asks the other live sessions to end and force-closes them after an
  hour. Their saved transcripts stay.
- A sidebar tree of sessions, terminals, notes and folders, with generated titles.
- Updates are built to keep running sessions alive. An update that cannot hand them over
  safely is postponed.
- `yggterm-headless`, a command you can run over SSH to diagnose a hung or slow session.
- Release builds for Linux, macOS and Windows on x86-64 and ARM64, plus a Debian package.

Still in progress:

- Version 4.0 is under way. Its `ygg` command line is published as Python components; the
  native installer and the Windows desktop for 4.0 are not finished. Current status is in
  [docs/operating-python-status.md](docs/operating-python-status.md).
- Installs made through a system package manager are told about updates but do not update
  themselves.

## More

- [docs/getting-started.md](docs/getting-started.md): installing `ygg`, updates, and the
  diagnostic and tracing commands.
- [docs/workspace-guide.md](docs/workspace-guide.md): the desktop app, the sidebar tree,
  notes, SSH sessions and the background service.
- [docs/building.md](docs/building.md): building, release packaging and the source layout.
- [PRODUCT_THESIS.md](PRODUCT_THESIS.md): the longer argument for why this exists.
- [docs/ygg-system.md](docs/ygg-system.md): how the agent coordination side is designed.
- [CHANGELOG.md](CHANGELOG.md), [CONTRIBUTING.md](CONTRIBUTING.md),
  [SECURITY.md](SECURITY.md)

The shared interface components live in
[libyggterm](https://github.com/yggdrasilhq/libyggterm).

## License

- source code: **GPL-3.0-or-later**, full text in `LICENSE`
- repository documentation (`*.md`): **CC BY-SA 4.0**, see `LICENSE-CC-BY-SA-4.0`
- names and logos: neither licence covers them — see `TRADEMARKS.md`

Copyright 2026 Avikalpa Kundu <avi@gour.top>.

`LICENSE-APACHE` is still here, and it is not a second licence for yggterm. It is
the licence text for the third-party code vendored under `vendor/` and
`third_party/`, which keeps its own terms. `THIRD-PARTY-NOTICES.md` and
`docs/DEPENDENCY-LICENCES.md` say what that is and what it obliges.
