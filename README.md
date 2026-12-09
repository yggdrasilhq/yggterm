# yggterm

Browsers like Zen and Arc made a hundred and twenty open tabs livable. Terminals never got that
upgrade.

When you run shells on three machines and a dozen AI coding agents at once, losing a process is
annoying. Losing the map in your head (what was running where, and why) is the real disaster.
yggterm is a Zen Browser for terminal and agent work: a Rust workspace whose sessions live in a
background service on each machine, so they outlast a closed window, a dropped SSH link and an
update. A sidebar tree holds them all, with generated titles and summaries so you can still tell
them apart next week. `ygg`, its command line, runs and watches fleets of coding agents spread
over several computers.

<!-- TODO: screenshot of the sidebar tree beside a live terminal and a ychrome viewport -->

## Why it is built this way

The window is the least durable thing on your desk. Laptops sleep, compositors crash, apps update.
So yggterm never lets the window own a terminal: `yggterm server daemon` owns the
pseudo-terminals, the restore state and each session's lifetime, and the window is just a view
onto it. Switching views kills nothing. Sessions marked **Keep Alive** survive closing the app and
return when it restarts. An update that cannot hand its sessions over safely is postponed rather
than allowed to drop them.

The terminal is the centre and everything else helps you find, restore, explain and organise
terminal work. It is not an editor with a terminal panel. Programs built on
[libyggterm](https://github.com/yggdrasilhq/libyggterm), like
[ychrome](https://github.com/yggdrasilhq/ychrome), can take over the viewport and sidebars when you
run them, locally or over SSH.

## Start using it

Linux or macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/yggdrasilhq/yggterm/main/scripts/install.sh | sh
```

Windows, in PowerShell:

```powershell
irm https://raw.githubusercontent.com/yggdrasilhq/yggterm/main/scripts/install.ps1 | iex
```

From source, with Rust 1.94.0:

```bash
cargo +1.94.0 run
```

The `ygg` command line installs separately from a checkout; the steps are in
[docs/getting-started.md](docs/getting-started.md).

## What works today

- **Sessions that outlive the window.** Local shells, SSH sessions and agent sessions (Codex and
  other agent CLIs) run in the background service. Closing the last window asks unkept sessions to
  end, force-closes them after an hour, and keeps their transcripts.
- **One tree for everything.** Sessions, terminals, notes and folders, with generated titles.
  Two sessions can share a split view even when they run on different machines.
- **Updates that keep your work.** Running sessions are handed to the new service, or the update
  waits.
- **A way in when it hangs.** `yggterm-headless` diagnoses a hung or slow session over SSH without
  needing the desktop app to work.
- **Everywhere.** Release builds for Linux, macOS and Windows on x86-64 and ARM64, plus a Debian
  package.

Sharp edges:

- Version 4.0 is under way. Its `ygg` command line ships as Python components; the native
  installer and the 4.0 Windows desktop are not finished. Status:
  [docs/operating-python-status.md](docs/operating-python-status.md).
- Installs made through a system package manager are told about updates but do not apply them.

## Where to go next

- **Install and update:** [docs/getting-started.md](docs/getting-started.md)
- **Use the workspace:** [docs/workspace-guide.md](docs/workspace-guide.md),
  [docs/split-view.md](docs/split-view.md)
- **Why sessions survive (and when they do not):** [docs/background-service.md](docs/background-service.md)
- **When something hangs:** [docs/troubleshooting.md](docs/troubleshooting.md)
- **The agent side:** [docs/ygg-system.md](docs/ygg-system.md)
- **The long argument for all of this:** [PRODUCT_THESIS.md](PRODUCT_THESIS.md)
- **Building it:** [docs/building.md](docs/building.md). Every other page, including design specs
  and working notes, is indexed in [docs/README.md](docs/README.md).

[CHANGELOG.md](CHANGELOG.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md)

## License

GPL-3.0-or-later. Documentation is CC BY-SA 4.0; names and logos are covered by
[TRADEMARKS.md](TRADEMARKS.md). Vendored third-party code keeps its own licences (that is what
`LICENSE-APACHE` is for); see `NOTICE`. Copyright 2026 Avikalpa Kundu.
