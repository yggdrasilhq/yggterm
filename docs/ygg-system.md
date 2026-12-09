# How the agent coordination side of yggterm is designed

Besides the desktop terminal, yggterm includes a system for running many AI coding agents across
several ordinary computers, with `ygg` as its command line. This page explains how that system is
divided up, defines the words its commands and documents use, and says where its state lives. It
is for readers who want to understand the design before using `ygg` or reading the detailed
specifications. What is finished today is listed separately in
[operating-python-status.md](operating-python-status.md).

## The system owns the state; interfaces only show it

`ygg` is the main way in. The desktop app, a web client and a mobile client are all just ways of
looking at the same system, and none of them owns anything. Durable state, policy, which process
is running which work, and the identity of each piece of work all belong to the system itself.
This separation is what lets you close an interface, or use a different one, without losing track
of work. While native packaging is still being qualified, the older single-purpose tools keep
working underneath `ygg`, which routes each command to the right one.

The project also has a rule about evidence. Research hypotheses, the mathematical assumptions, and
tests designed to show a claim false come before an engineering claim is made. The architecture
is defined in a separate design called swarmharness2; this repository implements its contracts and
tests them. A design paper, a source change or a release label on its own never proves that the
running system behaves as described.

## The words the system uses

These terms appear throughout the `ygg` commands and the specifications.

| Term | What it means |
|---|---|
| Dream, or AgentWorker | An agent assigned to a bounded piece of admitted work. Its attempts are kept, and its result must still pass an independent review. |
| Group of affairs | A set of related work and the agents doing it. It does not depend on how a desktop window happens to arrange them. |
| Work, or task | An obligation owned by its source, or an admitted unit of execution, with its own acceptance criteria. It is separate from any single try at it and from where it appears in an interface. |
| Execution attempt | One actual try at a piece of work, with its own dispatch identity, route, observations and outcome. A retry may reuse a number without being the same attempt. |
| Execution row | An addressable place where work runs, or a terminal address owned by the background service. A row in the desktop sidebar is a view of that address, not the agent tool's own conversation ID. |
| Native harness session | The agent tool's own conversation: its identity, context and history. It is joined to rows and attempts explicitly, using the machine and the tool's identity. |
| Dream orchestrator, or sub-orchestrator | The part that coordinates, admits, allocates and supervises work within a stated policy and scope. |
| Handoff | Handing the same work and its history on to a new agent context, so the work continues where it left off. An ordinary retry is a different thing. |
| Composer | The part that mines past runs for evidence, edits candidate improvements, tests them, combines the useful ones and turns them into reusable experience. |
| Independent acceptance reviewer | A separate check, configured outside the worker, of the exact current result against the criteria. The deployed configuration still calls this role `roles.editor`. |
| Experience library | Versioned procedures and their variants, tied to the evidence for them and to how they turned out later. A memory summary alone does not count as a proven improvement. |

## Why finished-looking things are not yet accepted

Several states in the system look like success and are not. The automatic observation collector is
only one part of the Composer; the fact that its timer runs does not show that repairs are carried
out, that the affected code paths are verified, or that learned variants work. Queue states such as
`review_pending`, `retained_partial` and `submitted` keep an unfinished obligation on record. A
process exiting, or a ticket raised somewhere else, is not acceptance of the work. The independent
reviewer stays separate from the worker and from the Composer's own functions, so a worker cannot
approve itself.

Rows and conversations are not one to one either. Several addresses can show the same
conversation, and a run can reconnect to an existing conversation or start a new one. A handoff
continues the context while keeping the work's history; an ordinary retry does not imply that. These
are rules about identity in the architecture; the ledgers that implement them are being qualified
separately.

## Where state lives

The logical root directory is `~/.ygg`. Ownership of its parts is versioned, and compatibility
aliases cover older locations, as described in the filesystem design. The public mechanisms for
agent instructions, and cleaned-up starting files, live in this repository; any real private
policy belongs in the operator's own state, never in the repository. An older source of authority
is retired only after a tested migration and a check that every machine reads the new one.

Copying a directory is not how state moves between machines. Important information and useful
application caches need a synchronisation adapter written by the component that owns them. Live
databases, lock files, credentials and per-process resources must never be copied as a plain
directory tree. ychrome, a browser built on libyggterm with WebKitGTK, follows its own owners'
rules for its state, not a recipe written for Chromium profiles.

## See also

- [spec-ygg-fs.md](spec-ygg-fs.md): file locations, compatibility and retention.
- [spec-ygg-steer.md](spec-ygg-steer.md): agent instruction files.
- [spec-ygg-sync.md](spec-ygg-sync.md): sharing information between machines.
- [swarm-introspection.md](swarm-introspection.md): the inspection commands.
- [spec-session-and-role-ledgers.md](spec-session-and-role-ledgers.md): session inventory and role
  ledgers.
- [operating-python-status.md](operating-python-status.md): what is installed and qualified today.
