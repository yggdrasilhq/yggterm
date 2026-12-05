# Using the yggterm desktop workspace

This page is a guide to the desktop app: what it is for, the kinds of items it holds, and how to
work with the sidebar tree, SSH connections, agent sessions and papers. Read it after installing
([getting-started.md](getting-started.md)) when you want to know what you can do in the window.
The service that keeps your terminals running behind the window has its own page,
[background-service.md](background-service.md).

## What the workspace is for

yggterm (Yggdrasil Terminal) is a terminal workspace written in Rust in which the terminal is the
centre and everything else helps you find, restore, explain and organise terminal work. It is not
an editor with a terminal panel. The shortest description is a Zen Browser for AI terminal work,
with sessions kept alive by a background service.

Terminal work tends to be scattered across shell history, tmux panes, GNU Screen sessions,
half-remembered commands, AI transcripts, scratch files and SSH tabs. Losing a process is bad;
losing the map in your head is worse: what is running, on which machine, for which project, why
the session exists, and what its last meaningful conclusion was. The workspace keeps those things
close together: the live terminal, a preview of a recovered Codex or other agent session, papers,
and the metadata and restore state for each session. The sidebar tree is the workspace's memory,
not only a launcher. Browsers like Zen and Arc made a hundred and twenty open tabs manageable, and
yggterm aims to do the same for a hundred and twenty terminal contexts. The longer argument is in
[PRODUCT_THESIS.md](../PRODUCT_THESIS.md).

The app's mark is Yggi, a small Yggdrasil sprout growing out of a warm prompt.

## The kinds of items in the tree

The tree describes work, not folders on disk. Each item is one of a small set of kinds:

- **Session**: an AI agent conversation. Today that usually means Codex, where Codex and Codex
  LiteLLM are two modes of the same session.
- **Terminal**: a plain shell or other process run by the background service. Plain shells, SSH
  terminals and simple automation live here.
- **Paper**: a writing surface for planning and notes that sits next to the terminals it explains.
- **Folder**: a virtual grouping in the tree, often tied to a project or working directory.
- **Separator**: a visual divider for splitting the tree into sections.

An item can also stand for an SSH machine. Keeping the list of kinds small is deliberate: the aim
is a calm place where sessions, terminals, papers and folders stay near each other and stay
understandable, not a collection of documents, recipes and tabs.

Folders, separators, papers and generated labels are stored in `~/.yggterm/workspace.db`, so the
tree loads quickly and does not depend on scanning a large folder on disk before the window is
usable.

## Working in the sidebar tree

The sidebar is meant to be worked in, so that organising the tree also creates the right place to
do the next piece of work. The **New Session** and **New Terminal** buttons in the title bar create
items directly. Right-clicking gives you more:

- On a folder: **Add Folder**, **New Terminal** (started in that folder), **Open Session** (pick
  which agent tool to start there), **Open App** when apps are available, and **Add Separator**.
- On a session: **Regenerate Titles**, **Regenerate Summaries** and **Edit Summary**; on a live
  one also **Keep Alive**, **Restart Session** and **Redraw Terminal**.

A terminal created from a folder starts in that folder's directory and appears under Live
Sessions. It does not become a permanent part of the workspace. If you want it back after closing
and reopening the app, mark it **Keep Alive**; otherwise it is closed when the last window
closes, as described in [background-service.md](background-service.md). Stored transcripts and
workspace items stay unless you choose a hard delete.

Two live terminals can share the view side by side or stacked; see [split-view.md](split-view.md).

## Connecting over SSH

The SSH connect field is guided on purpose, so you do not have to remember a command line:

- Type `user@ip`, `user@host`, or a host alias from your `~/.ssh/config`, such as `buildbox`.
- Optionally add a remote prefix if the session should start inside `machinectl`, `tmux` or
  another wrapper on the remote side.
- Connecting to a target you already have open focuses that live session instead of opening a
  duplicate.

## Switching an agent session's mode

The mode of an agent session is switched from the terminal header, not from global settings. A
live Codex session can be switched into Codex LiteLLM mode in place: yggterm asks the background
service to stop that session cleanly and relaunch it in the new mode. If the terminal still looks
busy, the switch is refused and you get a notification, because switching mid-output could leave
the session corrupted.

## Papers, and writing them from the command line

Papers open in preview view for editing. You can also create and read them from a shell, which is
handy for scripts and for notes written on another machine:

```bash
yggterm doc list
```

```bash
printf 'check deploy order\ncapture rollback notes\n' | \
  yggterm doc write /home/user/gh/yggterm/notes/release-plan "Release Plan"
```

```bash
yggterm doc cat /home/user/gh/yggterm/notes/release-plan
```

The path is virtual. It decides where the paper appears in the tree; no file is created at that
location on disk.

Papers can also hold runnable command recipes, an early step toward making terminal automation
feel natural rather than something you manage as scripts:

- **Run Here** saves the recipe and runs it in the current terminal view that belongs to the
  paper.
- **Run In New Session** saves it and starts a fresh shell in the background service, using the
  saved working directory and commands.

The plan is for papers to grow into a richer canvas, with modes such as kanban, calendar and
spreadsheet, and with paper tools in a ribbon beneath the title bar, closer to an office suite
than a Markdown toolbar. Today they are plain text with the recipe layer on top.

## What runs underneath

The window is a Dioxus desktop app. Terminal views use xterm.js embedded in the main area. The
background service, `yggterm-server`, owns the terminals. Local metadata such as papers, folders,
separators and generated labels lives in SQLite. Generated session titles come from a
LiteLLM endpoint that you configure.

With that, the app today supports a terminal view in the main area, a rendered preview of stored
sessions and documents, live sessions that survive switching between items, local shells, SSH
sessions and Codex-style agent sessions, the in-terminal Codex and Codex LiteLLM switch with
safety checks in the service, papers, terminal recipes, generated titles, direct installs that
update themselves through `ynpm` (and only notify when a package manager installed them), and
remote commands over SSH for listing sessions, saving generated text and staging clipboard images.

## Surfaces developed in their own repositories

Some workspace surfaces are meant to grow in their own repositories and still appear inside
yggterm as first-class items in the tree:

- **ztlkasten**, a note-linking tool in the style of Roam or Obsidian, which took over the
  knowledge-organising role first sketched for papers.
- **cellulose**, a planned AI-first spreadsheet and analysis workspace. The name is reserved; the
  repository does not exist yet.
- **Excalidraw** drawing, probably kept as a fork or patch set over the Obsidian Excalidraw plugin
  rather than written from scratch.

Each of these should work as an app on its own, appear in the yggterm tree, and share the same
automation, tracing and changelog tooling as yggterm.

## See also

- [getting-started.md](getting-started.md): installing and updating.
- [background-service.md](background-service.md): what keeps sessions running.
- [split-view.md](split-view.md): two sessions in one view.
- [alt-keytips.md](alt-keytips.md): keyboard shortcuts shown when you hold Alt.
- [troubleshooting.md](troubleshooting.md): when a session misbehaves.
