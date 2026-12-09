# Showing two sessions side by side with split view

Split view puts two live sessions in the main area at once, either side by side or one above the
other, and shows the pair as a single compound row in the sidebar that mirrors the layout. The two
sessions can even run on different machines, which tmux cannot do. The first half of this page
explains how to use it; the second half describes how it is built, for people working on the
code. Split view shipped in version 2.10.7.

## Creating a split

Select two live terminal rows in the sidebar, right-click, and choose **Split side by side** or
**Split stacked**. Grouping sessions marks every member Keep Alive, because a layout you built on
purpose should survive closing the app; yggterm remembers each member's previous Keep Alive setting
so it can restore it later.

## Working in a split

Click a pane in the main area, or a cell in the compound sidebar row, to focus it. Both panes are
already loaded, so switching focus is instant. The focused pane receives your typing and shows a
focus ring; the other has a thin border.

Drag the divider between the panes to change their sizes. The split ratio is limited to between
0.15 and 0.85 and is saved.

In the sidebar, the group appears under Live Sessions as one compound row. Side-by-side panes are
shown as cells separated by `|`, and stacked panes as two lines. Hovering a cell shows the full
title. The row's status dot is always green, since grouping means Keep Alive. The row has no close
button: all structural actions are in its right-click menu, so a workspace you have built is hard
to lose by accident. In the tree of working directories, the member sessions still appear as
ordinary rows.

## Undoing a split

From the compound row's right-click menu:

- **Ungroup** turns the group back into separate rows and restores each member's earlier Keep Alive
  setting.
- **Close pane** closes one session, and **Close all panes** closes all of them.

A group with fewer than two members present in Live Sessions is shown as plain rows again.

Splits are saved in the settings file and restored when the app starts, so a workspace reopens the
way you arranged it.

## Driving a split from the command line

Split view can be driven and checked without touching the window:

- `server app split create [--axis side-by-side|stacked] <path> <path>`
- `server app split focus <session_path>`
- `server app split ratio <group_id> <0.15..0.85>`
- `server app split ungroup <group_id>`
- `server app state` reports the current splits under `data.split_view` as
  `{active_group_id, groups[]}`.

`server app screenshot` captures every visible pane, so a screenshot shows the whole split rather
than only the focused pane.

## Not included yet

A 2 by 2 grid made by dropping a session onto a cell, nesting more than one split, layout handled
by the background service, and any change to how agent transcripts are handed over were all left
out of this first version on purpose.

## How it is built

A split is an object in the desktop app, not in the background service. It is described by
`yggterm_core::SplitGroup`:

```rust
SplitGroup { group_id, axis: SplitAxis, ratio: f32, members: Vec<String>,
             active_pane: usize, prior_keep_alive: BTreeMap<String, bool> }
```

`ShellState::split_groups: Vec<SplitGroup>` is the single source of truth. The compound sidebar
row, the pane layout, Keep Alive and saving are all derived from it, and there is no per-session
split flag anywhere. Each member keeps its own terminal in the background service, possibly on a
different machine; only the app composes them. Groups are saved in `AppSettings::split_groups`.
`active_pane` remembers which pane had focus; it tracks `active_session_path` while the group is on
screen and only differs from it while the group is in the background.

### Keeping the meaning of the active session

`active_session_path` still names exactly one focused pane, the one that receives input, so all
the delicate rendering logic built around a single active session stays as it was. A group only
declares which other sessions are visible with it. Two checks are widened to include those
siblings, and nothing else changes:

- `terminal_active_visible_for_session` is true for the focused pane or any member of the active
  split group. It decides reads, recovery and reveal, so a visible pane is treated as a foreground
  surface, never as a background one. Treating it as background would bring back a known blinking
  bug, so every visible pane counts as foreground for painting.
- The terminal layer of the main area (`MainSurface`) lays each member into its own rectangle
  (`split_pane_rect_css`) when `active_split_group` is set, and shows them all. Other retained
  terminals stay hidden as before.

Each pane's `ResizeObserver` fires on its half-width or half-height rectangle, so the background
service reflows each terminal (roughly half the columns side by side, half the rows stacked)
without any new resize code.

### The compound row

`collapse_live_sessions_into_split_rows` merges a group's member rows into one row, limited to the
Live Sessions region, and `SplitGroupRow` draws it. Member rows in the working-directory tree are
left alone and are meant to carry a split badge.

### Dragging the divider and cleaning up

The divider is dragged in JavaScript for smooth visuals, and the ratio is sent to Rust once when
you let go, so there is no re-render or disk write per frame. After a session is closed,
`prune_split_groups_against_live` reconciles the groups on the next snapshot from the background
service. It counts a session as known if it is live, retained, cached or active, so a brief gap in
a snapshot never removes a live member by mistake.

### Faithful screenshots

`eval_active_terminal_canvas_composite` draws every visible terminal pane over the
`[data-yggterm-main-surface-body]` frame. Before split view, the composite captured only the active
terminal.

### Repairing garbled panes after a resize

Splitting resizes both members at once. The pane that is not the active render target can redraw
its characters from an out-of-date GPU glyph cache and come back garbled or staircased (see
[xterm-bugs.md](xterm-bugs.md), which records the xterm.js rendering workarounds). `spawn_heal_split_panes` sends a
`redrawTerminal` (clear the glyph cache, refit, refresh) to every member over a short widening
window after a split is created, restored or resized. Focusing a pane always redraws it cleanly as
well.

## See also

- [workspace-guide.md](workspace-guide.md): the sidebar and Keep Alive.
- [xterm.md](xterm.md): how the terminal view is built.
