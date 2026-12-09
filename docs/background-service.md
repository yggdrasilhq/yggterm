# How sessions stay alive: the background service

Close the yggterm window and your terminals keep running. That is not a trick of the window: every terminal you open actually lives in a background service, and the window is only a view onto it. What follows is what that service owns, what happens to your sessions when you switch views, close the app or update it, and how the same arrangement stretches over SSH to remote machines. It is the page to read when a session survived and you want to know why, or when one did not.

## What the service owns

The desktop app talks to a long-running service started as `yggterm server daemon`. The service
owns the pseudo-terminals (the operating-system objects a shell runs in), the state needed to
restore sessions, the lifecycle of each live session, which window a terminal is attached to, and
how sessions shut down.

The reason is simple: a terminal should not vanish because the window changed what it was showing.
Because the service holds the terminal, the window can switch between items, show a stored
transcript, or be closed and reopened while the shell or agent keeps running. Local shells, agent
sessions and SSH terminals all run under this one model.

## Switching views

A live terminal stays running while you move between items or between preview and terminal view.
Preview and terminal are two ways of looking at the same item; neither starts or stops the
process.

## Closing the app

Live terminals are attachments to the running app, not permanent parts of your workspace. When the
last window closes normally, the app asks the service to end every live session that is not
marked Keep Alive.

The service ends a session the way a terminal emulator does when its window closes: it sends the
program a hang-up signal (`SIGHUP`) and then a termination signal (`SIGTERM`). Shells and agent
command-line tools both handle these and save their state. Earlier versions typed `/quit` or
`exit` into the terminal instead; that stopped in 2.9.66, because typed text is added to whatever
you had already written at the prompt and could submit a half-finished command. The service
forces a session closed only when the polite route fails, and any session still running an hour
after the last window closed is cleaned up by force.

Sessions marked Keep Alive are left running and come back when you start the app again. Stored
transcripts and workspace items are kept in every case unless you choose a hard delete.

## Updates that keep sessions running

An update replaces the program, but it is meant to leave every running terminal alone. When an
updated app finds an older service that still owns live terminals, the new service starts beside
it without killing them. The old service keeps owning those terminals, and the new one routes
their input and output through it until each session ends on its own or can be moved safely. If
that handover cannot be shown to be safe, the update is not completed and waits. Losing a
terminal session counts as a failed update, not as a successful hot update.

The detailed design is in [daemon-handoff.md](daemon-handoff.md) and
[spec-hot-restart-relay-gate.md](spec-hot-restart-relay-gate.md).

## Where local state lives

yggterm keeps its local state under `YGGTERM_HOME`, which defaults to `~/.yggterm`. Workspace
items such as papers, folders, separators and generated labels live in a SQLite database there,
`~/.yggterm/workspace.db`, so the app can start quickly without walking a large folder tree on
disk. The layout of the rest of that directory is described in
[spec-yggterm-fs.md](spec-yggterm-fs.md).

## Working with remote machines

For SSH machines, yggterm uses its own remote commands instead of one-off helper scripts. Through
them the desktop app can ask a remote machine to:

- report which version of the yggterm remote protocol it speaks;
- list the Codex sessions stored there;
- save generated titles and summaries;
- receive a pasted clipboard image into that machine's `~/.yggterm/clipboard/`.

If the remote machine has no compatible `yggterm` on its `PATH`, the app copies a matching binary
to `~/.yggterm/bin/yggterm` on that machine and reuses it for later commands. This is the base for
a fuller remote-server model, similar to the one VS Code uses.

## Testing and stopping the service

`yggterm server smoke` starts a temporary service with its own throwaway home directory, opens a
local shell in it, and shuts it down cleanly. It is a quick check that the service works on this
machine. `yggterm server shutdown` stops the running service. For diagnosing a live problem, see
[troubleshooting.md](troubleshooting.md).

## See also

- [workspace-guide.md](workspace-guide.md): Keep Alive and the sidebar tree.
- [sessions.md](sessions.md): how session identity is defined.
- [shell-persistence-host-daemon.md](shell-persistence-host-daemon.md): keeping plain shells
  alive without tmux.
- [protocol.md](protocol.md): the runtime protocol behind all of this.
