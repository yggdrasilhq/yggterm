# Installing and updating yggterm

This page covers getting yggterm onto a machine and keeping it current. yggterm comes in two
parts that install separately: the desktop app, which most people want first, and `ygg`, the
command line for running and watching AI coding agents. After reading it you will be able to
install either one, know how updates reach you, and run your first `ygg` commands. Using the
desktop app is covered in [workspace-guide.md](workspace-guide.md), and building from source in
[building.md](building.md).

## Installing the desktop app

The install scripts download the latest release from GitHub for your operating system and
processor, check it against its published checksum, and install it in your home directory. No
administrator rights are needed, and nothing is written outside your user account.

On Linux and macOS:

```bash
curl -fsSL https://raw.githubusercontent.com/yggdrasilhq/yggterm/main/scripts/install.sh | sh
```

On Windows, in PowerShell:

```powershell
irm https://raw.githubusercontent.com/yggdrasilhq/yggterm/main/scripts/install.ps1 | iex
```

The Linux and macOS script supports x86-64 and ARM64. It installs each version into its own
folder under a managed install root, `~/.local/share/yggterm/direct` on Linux and
`~/Library/Application Support/yggterm/direct` on macOS, and puts launchers in `~/.local/bin`.
The Windows script installs into `%LOCALAPPDATA%\Yggterm`. On every platform, set
`YGGTERM_INSTALL_ROOT` before running the script to choose a different root. The script also sets
up desktop integration (menu entry and icon) and refreshes it when those assets change.

Four programs arrive together:

- `yggterm`, the desktop app and its command line.
- `yggterm-headless`, a command for diagnosing sessions over SSH, described in
  [troubleshooting.md](troubleshooting.md).
- `ynpm` and `ynpx`, the package tool that installs updates. They are one program under two
  names.

## How updates reach you

The install script is only used once. Running it again on a machine that already has yggterm
simply hands over to `ynpm self-update`, because after the first install `ynpm` owns every
update and keeps the history needed to roll one back.

`ynpm self-update` checks for a newer release and installs `yggterm`, `yggterm-headless`, `ynpm`
and `ynpx` together as one unit, so you never end up with a mix of versions. When the app starts
it asks `ynpm` to do the same check, then shows a notification and restarts the background
service without dropping your sessions.

That last promise matters more than the version number. An update is meant to keep every
running terminal alive; when the new background service cannot safely take over the sessions of
the old one, the update waits rather than closing them. Losing a session counts as a failed
update. How the handover works is explained in [background-service.md](background-service.md).

Developer builds can be installed with `ynpm dev` and copied to other machines. A release build
replaces a developer build only when it is newer, or the same version with release polish.

### Installs made by a package manager

If yggterm came from a `.deb`, Homebrew, Winget, Scoop, Flatpak or Snap, it detects that and
switches to notify-only mode. It tells you an update exists and asks you to install it with the
same package manager, rather than changing files that the package manager owns. The direct
install moves fast; a packaged install stays under the platform's own control.

## A note for Linux desktops

On Linux, yggterm sets `NO_AT_BRIDGE=1` unless you set `YGGTERM_ENABLE_ACCESSIBILITY=1`. Some KDE
and Wayland setups crash inside the accessibility bridge (`libatk-bridge`) used by WebKitGTK
before the window appears, and turning the bridge off avoids that. If you rely on a screen reader
and your desktop does not have the problem, set `YGGTERM_ENABLE_ACCESSIBILITY=1` to turn it back
on.

## Installing the ygg command line

`ygg` is how you inspect and run AI agents spread across several machines. In the 4.0 series it
is published as Python components and is installed from a checkout of this repository, not by the
desktop install script. You need Python 3 and Git on a Linux or macOS machine.

```sh
git clone https://github.com/yggdrasilhq/yggterm.git
cd yggterm
python3 .agents/skills/yggterm-agent-fleet/ygg-disperse.py install --local
export PATH="$HOME/.local/bin:$PATH"
ygg help examples --search "unused quota"
```

This installs the commands and nothing more. It does not start any agent work, set up shared
memory, package the observation readers, register background services, or declare the machine
ready to take work; each of those has its own setup step. The onboarding guide at
[.agents/skills/yggterm-onboarding/SKILL.md](../.agents/skills/yggterm-onboarding/SKILL.md) lists
the installed components and how to configure them.

When you run from a source checkout, you can point `ygg` at the observation readers in that
checkout explicitly:

```sh
YGG_KERNEL_DIR="$PWD/tools" ygg dream ls --all
```

## Your first ygg commands

`ygg` teaches itself. Typing a word with nothing after it prints the words that can follow, with
examples, and help never contacts another machine.

```sh
ygg                                      # the next words, with examples
ygg dream                                # commands for inspecting agent work
ygg help examples --search "unused quota"
ygg dream ls --all                       # every piece of agent work, readable
ygg service ps --host all
ygg swarm heartbeat --layers
ygg swarm pressure --by plan --explain
ygg schedule ls
```

In `ygg`, a *dream* is a piece of work an AI agent carries out on its own, and the *swarm* is
the set of agents and machines doing that work. Add `--json` to any inspection command for
output a script can read.

Two habits will save you from misreading the output. First, read the coverage lines next to the
results: a command can exit with status 3 when a source was unavailable, stale or unknown, and
still print useful partial records. An empty list with unknown coverage does not mean there is
nothing there. Second, `--host all` means every machine present in the snapshot that was read; it
does not prove that every machine you own was reached. Attaching to an exact live session,
calibrating usage limits, and running conditional plans are still being qualified. Commands that
wrap older tools keep those tools' own validation and output format.

The full tour is in [swarm-introspection.md](swarm-introspection.md), and what is finished and
what is not is in [operating-python-status.md](operating-python-status.md).

## What changes with the native 4.0 release

The plan for 4.0 is a native `ygg` installed by the same one-line curl or PowerShell command, with
the desktop app then added through `ygg` itself:

```sh
ygg ynpm install https://github.com/yggdrasilhq/yggterm
```

That path is not released or qualified yet, so do not assume it from the Python installer above.
Until then, desktop-only installs keep `ynpm` and `ynpx` as their update commands. Once `ygg` is
installed you can also drive updates through it: `ygg ynpm self-update` updates this machine, and
`ygg ynpm sync-fleet --hosts machine-a,machine-b --integrated` copies verified versions to other
machines.

## See also

- [workspace-guide.md](workspace-guide.md): using the desktop app.
- [troubleshooting.md](troubleshooting.md): diagnosing a hung, slow or missing session.
- [background-service.md](background-service.md): how sessions survive closing views and updates.
- [ynpm.md](ynpm.md): the package tool in full.
- [ygg-system.md](ygg-system.md): how the agent side is designed.
