# What the ygg command line can and cannot do yet

During the move to yggterm 4.0, the `ygg` command line is published as Python components. This
page says what those components do today and where each one stops, so that you do not read more
into an installed command than it delivers. It is for anyone installing `ygg` from a checkout
(see [getting-started.md](getting-started.md)) or deciding whether to rely on a part of it.

Publishing these components is not a release of yggterm 4.0. It also does not prove that the
whole system for catching and correcting agents' mistakes across machines works end to end. The
native `ygg` installers and the optional desktop packages are judged separately.

## What is included

The published pieces are the Python `ygg` entry point, the shared catalog of its commands, local
tools for locating yggterm's files and for managing agent instructions, and a sign-in tool that
works on one machine at a time. Each is described below.

## The command catalog and local help

Every `ygg` command is described in one catalog, `tools/swarmharness/introspection/commands.json`.
The copy used by the installed tools is an alias of that same file in the source tree. When the
installer copies commands onto a machine it turns such aliases into ordinary standalone files and
checks that the catalog's bytes match exactly, so an installed machine never needs a checkout.

Help, examples and completion are read from the catalog and work even when nothing else does. That
has two consequences worth knowing. Command families that are planned but not built refuse to do
anything and say so. An inspection command whose data source is not yet connected reports its
coverage as unknown and exits with status 3, rather than pretending to have found nothing.

The readers that gather observations are now published separately in this repository and have been
tested through installed command entry points on POSIX systems. They report the records available
on the local machine; having them installed does not mean every machine has been observed.

## Inspecting agent work

These commands are the place to start:

```sh
ygg dream ls --all
ygg service ps --host all
ygg swarm heartbeat --layers
ygg swarm pressure --by plan --explain
ygg schedule ls
```

They print readable views by default; add `--json` for structured output. Read the coverage lines
alongside the results. A source that is unavailable, stale or unknown can make the command exit
with status 3 while still printing useful partial records. `--host all` covers the machines in the
snapshot that was read and does not prove every machine was enrolled or contacted.

Still unfinished: native planning units, calibration of how much usage capacity is left, plans
that run only when a condition is met, and attaching the desktop app to an exact live session.
`ygg dream open` prints a session identifier, and printing it does not prove that attaching to that
session works.

During this rollout an accepted package of observation readers is installed as a fixed, unchanging
version under yggterm's root directory and selected through `swarmkernel/swarmharness`. Older
loose files from earlier installs keep their existing owners. Installing the package only adds
files: it switches on no new configuration and does not repair the evidence collector (the
component that reads past agent runs for problems) if that is already running. Shipping these
readers in every fresh native install is still owed before release.

## Locating files: ygg fs

`ygg fs status`, `ygg fs init`, `ygg fs where` and `ygg fs gc plan` work with the agreed layout of
yggterm's local root directory. `init` supports the transition from the old root by creating
aliases first, so live state is never moved underneath a running program.

Clean-up is deliberately cautious. The collector keeps everything until the component that owns
a piece of data has confirmed that it can go and has made sure nothing is still using it.
`ygg fs gc apply`, which would actually delete, is held back. Moving the root physically,
converting each app's subdirectory, and clean-up across several machines are still open. The
design is in [spec-ygg-fs.md](spec-ygg-fs.md).

## Agent instructions: ygg steer

Agents read standing instruction files, which yggterm calls steering. `ygg steer init`, `plan`,
`check` and `stamp` create generic starting files on the local machine and show what would be
written, so a change can be reviewed before it is applied. `init` does not write any agent's
instruction files on its own.

Private instruction sets stay private; only the mechanism is public. The accepted compiler is
included as data. Importing older private instruction sources, switching every machine over to the
new source of truth, and deleting the old one are separate pieces of work that are not finished, so
do not retire an existing instruction source on the strength of this release. The design is in
[spec-ygg-steer.md](spec-ygg-steer.md).

## Provider sign-ins: ygg auth

`ygg auth` shows which AI provider accounts are signed in on this machine, in readable form or as
JSON when you ask for it. It can switch the active account when a local policy allows it, and run
a bounded check before launching an agent's own command-line tool. Policies are off by default.

Its limits are deliberate. A read-only check neither refreshes nor switches a stored sign-in, and a
sign-in that is well formed or stored in the right vault is not proof that the provider will accept
it. A recorded failure, a malformed policy or account history, or a sign-in that no longer works
after being moved all stop the launch. The tool never spends a saved usage-limit reset on your
behalf and never retries a failed request to a provider by itself. Wiring this into the Rust
background service, and testing it live against each provider, are separate tasks.

## Memory

The shared memory component keeps its own entry point as the authority. Installing the `ygg`
commands does not start autonomous agent work, change which accounts are signed in, restart
desktop sessions, or declare the machines healthy. The remaining steps are described in the
filesystem, steering, command-installation and session-ledger designs linked below.

## Reviewing agent work

The review components now include, on Linux, a memory check that runs before any model is started,
a bounded read-only look at the configured reviewer policy, and a local record that captures the
intent, the authorisation and the start of each run so none can be skipped. These are building
blocks for a controller. They do not yet intercept every launch from a queue or agent tool,
confine a worker to its allowed files, supervise the model while it runs, or apply results that a
review accepted. The exact boundaries, and the tests that would show them failing, are in
[spec-review-dispatch.md](spec-review-dispatch.md) and [spec-worker-entry.md](spec-worker-entry.md).

## See also

- [ygg-system.md](ygg-system.md): how the agent side is designed.
- [swarm-introspection.md](swarm-introspection.md): exploring the inspection commands.
- [spec-ygg-fs.md](spec-ygg-fs.md), [spec-ygg-steer.md](spec-ygg-steer.md),
  [spec-ygg-verb-dispersal.md](spec-ygg-verb-dispersal.md) and
  [spec-session-and-role-ledgers.md](spec-session-and-role-ledgers.md): the designs with their
  remaining gates.
