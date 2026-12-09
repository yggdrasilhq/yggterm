<!-- SPDX-License-Identifier: CC-BY-SA-4.0 -->
# Exploring and reading the ygg inspection commands

When a dozen agents are working across several machines, the first question is always the same: what is actually running, and is it healthy? The `ygg` inspection commands answer it for agent work, background services, schedules and the machines themselves. The trap is missing data: a value nobody observed shows as `-` or `UNKNOWN`, never as a comforting zero, and the sections below show how to read the difference. `ygg` must be installed first ([getting-started.md](getting-started.md)).

## Discovering commands

`ygg`, `ygg dream`, `ygg service`, `ygg schedule` and `ygg swarm` each print the words that can
follow them, with examples. Typing a command family with nothing after it now shows help; for the
views those bare commands used to print, type `ygg dream status` or `ygg agents ps` explicitly.
(A search of the repository found no tools that relied on the old bare forms.)

Help is entirely local. Even `ygg dream topup --help` cannot call a backend, look for machines,
sign in anywhere or start work, so it is always safe to ask.

```sh
ygg dream
ygg dream ls --help
ygg help examples --search "unused quota"
ygg complete -- dream ls --state f
ygg completion bash
```

To turn on tab completion in Bash, source the output of `ygg completion bash`. Completion reads
the local command catalog and never contacts other machines.

## Reading the output

By default each command prints a readable view. Add `--json` for the exact result as JSON, which
is the format to use in scripts: it is printed directly from the query result, so changes to the
readable view never alter it.

The readable view is the same result laid out for scanning. Each logical row is on one line, so
`grep`, `awk` and `sed` keep working on it. Cells are fixed-width `key=value` pairs, with no colour
or decorative status text. The view follows a handful of rules that are there to stop you from
mistaking missing data for good news:

- **Coverage is shown for every source**, with how fresh it is. `verified` sources are printed
  quietly; `STALE`, `UNAVAILABLE`, `CONFLICTING` and `UNKNOWN` stand out. Each line gives the
  observed age (`age=`, measured by the source's own clock, or `never-observed` when the source
  gave no time), its time-to-live, and the exact reason it was marked down.
- **Freshness comes only from coverage.** A recorded value is shown as it was recorded, but if its
  source is not verified and fresh the view says so, for example
  `composer state=ok freshness=STALE age=9d00h` followed by a note that the last reported value
  does not show current health. A stale "ok" is never shown as healthy.
- **Missing is not zero.** A value that was never observed appears as `-` or as a word such as
  `not-collected`, `unreported` or `serve unobserved`, never as 0. If a capture failed safely, the
  view says so, and its rows are not observations.
- **Scope is stated.** A standing local collection is labelled as not a complete view of every
  machine. Queue counts carry a reminder that `running=0` does not mean there are no agents. An
  empty but verified scope is described as not proof that everything is idle, and `swarm check`
  prints a legend in which `unknown` never counts as a pass.
- **Units are kept, never invented.** Usage allowances and limit windows are shown with the
  provider's own fields and units (`grant_units=125000`); a missing unit stays `-`. Windows are
  printed field by field (`window[0] remaining=... usage=...`), and extra windows are summarised
  (`windows[4..] (N more; see --json)`).
- **Cells are safe to print.** Control characters, terminal escape codes and embedded newlines are
  removed, text that looks like a credential is redacted, and cut-off values end in `...` (the full
  value is in `--json`). The snapshot header shows a short ID and says that it is shortened.
- **Unfamiliar rows are flattened, not dumped.** Row shapes the view does not recognise get a
  bounded, predictable `key=value` layout instead of raw JSON, which stays available through
  `--json`.

A few limits are deliberate. Long values are cut and marked rather than wrapped. A flattened
unfamiliar row shows about twelve fields at most and declares the rest. Provider limit windows list
remaining, usage, number and next reset time first, then any other fields in alphabetical order.
Ages over a day are written as `NdHHh`, and `age=?` marks an observation whose time could not be
read or whose clock disagrees, rather than guessing.

## When a command reports unknown

The command structure was built first and the data sources are being connected one by one. Until a
source is connected, a query exits with status 3 and reports `adapter_not_implemented` with
unknown coverage. An empty list with unavailable coverage is not proof that there are no dreams
(agent tasks) or that services are healthy. Nothing in these commands authorises spending money,
running repairs, resuming work or carrying out schedules.

## How it relates to the older tools

The existing commands keep their own handlers and arguments: `dream status`, `dream topup` and
`dream supervise`, `fleet pressure`, `agents ps`, `memory`, `auth`, `ci`, `init`, `doctor`, and
the tools that manage terminal rows. Help for all of them is answered locally. The direct script
names they used to be called by still work, but an arbitrary file path is not accepted as a
command.

The new inspection commands reject unknown or abbreviated options before reading any source, and
older tools keep their own validation. The earlier ad hoc dream and fleet tools understood only
`--json` and silently ignored everything else; both the `ygg` spelling and the direct script
spelling now refuse unsupported arguments. That tightening is on purpose, so a mistyped preview
flag cannot end up running a real operation.

The board commands reach topic boards (shared message boards between agents):
`ygg board read`, `list`, `summary`, `post`, `answer` and `graduate` pass through to `msgboard`
with that tool's arguments. `read` prints JSON Lines and has no `--json` option.
`ygg board scan --json` lists open feature ideas by following answer links, and reports unknown
coverage for records it could not read or skipped. `ygg board rows` opens the existing row-board
tool, and its old form `ygg board --json` still works. Commands that write to a board keep their
usual permission and privacy obligations.

## Where the code lives and how it is packaged

`tools/swarmharness/introspection/commands.py` owns argument parsing, local help, task examples and
completion for the inspection commands. The copy at
`.agents/skills/yggterm-agent-fleet/ygg_command_tree.py` is an alias of it in the source tree. The
installer writes standalone regular files, so a target machine needs no checkout, and the
`tier_data` part of the install carries modules that other code imports without adding misleading
executables to `PATH`.

## How it is tested

`.agents/skills/yggterm-agent-fleet/tests/test_introspection_cli.py` runs the shipped command
router against isolated recording backends. It exercises help at every prefix in the catalog,
checks invalid operands and flags, parses the examples, tests completion, confirms that
compatibility routes pass their arguments through unchanged, and extracts a standalone install. The
help test fails against the previous router, which called backends for help or could not find the
command groups. The existing installer tests check manifests, drift, `PATH` links and that files
owned by other components are left alone.

`tools/swarmharness/introspection/test_human_output.py` tests the readable view. It drives the real
formatter with typed examples (a stale "ok", missing units, nested windows, unfamiliar rows, Unicode
and control characters, and zero, empty and partial coverage), captures the output, checks that
parsing and help do no input or output, and compares the `--json` bytes against an untouched copy
of the module. Python tests use disk-backed scratch space through `TMPDIR`.

Passing these tests shows that the commands behave as specified locally. Coverage of real data
sources and attaching to the session the operator sees need their own adapter tests, so these do
not amount to a complete inspection release.

## See also

- [getting-started.md](getting-started.md): installing `ygg` and first commands.
- [operating-python-status.md](operating-python-status.md): what is finished.
- [ygg-system.md](ygg-system.md): the words these commands use.
- [spec-ygg-verb-dispersal.md](spec-ygg-verb-dispersal.md): how commands are installed.

### Running a sentence on a host

`ygg fleet buildbox dream ls` runs the target's ygg command; `ygg fleet
laptop claude -p 'summarise README.md'` runs a supported harness. Options such
as `--cwd DIR`, `--json`, and `--dry-run` precede the host. Arguments after
the host pass through to the target. If the requested working directory is
absent, the command runs from the target's home and reports the choice on
stderr.
