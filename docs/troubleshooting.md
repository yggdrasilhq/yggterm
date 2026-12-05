# Diagnosing a hung, slow or missing session

When a terminal stops responding, draws wrongly, takes seconds to react, or is missing after a
restart, you usually want facts before you restart anything. This page shows the commands that
gather those facts, including from another machine over SSH while the app is still running. After
reading it you will be able to produce an incident report, watch a session over time, read the
event trace, and capture what the app is showing.

## Start with yggterm-headless

`yggterm-headless` is installed beside the desktop app by the direct install. It is built for
emergencies: it checks whether the background service is reachable, whether a given session
exists, how long requests take, and what state any restart or update is in, without needing the
full desktop app to be working. That makes it the right tool to run over SSH when the app itself
is the thing in trouble.

For a one-shot report about a single session, written as JSON Lines you can attach to a bug:

```bash
yggterm-headless server monitor --scenario panic-report --expect-path "live::<session>" --jsonl-out ~/.yggterm/scratchpad/yggterm-incident.jsonl
```

To watch the same report every second for thirty seconds, which catches problems that come and
go:

```bash
yggterm-headless server monitor --scenario panic-report --iterations 30 --interval-ms 1000 --jsonl-out ~/.yggterm/scratchpad/yggterm-watch.jsonl
```

The other scenarios each answer one question:

| Scenario | What it tells you |
|---|---|
| `server-list` | Which background services are running. |
| `hot-restart --all --timeout-ms 30000` | Restarts the running background services in place and reports how each handover went. |
| `wait-session --expect-path "live::<session>" --timeout-ms 30000` | Waits until a session is loaded, or times out. |
| `latency-check --all` | How quickly each service answers. |
| `managed-cli-refresh --foreground` | Refreshes the agent command-line tools the service manages. |

Each is run as `yggterm-headless server monitor --scenario <name> ...`. A few scenarios also
accept an older name: `status-all`, `hot-update`, `wait-loaded`, `health-check`,
`incident-report` or `diagnose`, and `codex-refresh`.

## Reading the event trace

A slow session is often slow only now and then, so yggterm keeps an event trace switched on all
the time rather than asking you to reproduce the problem with logging enabled. It is written to
`~/.yggterm/event-trace.jsonl` and is rotated when it grows large, so leaving it on costs little.

```bash
yggterm-headless server trace tail 200                          # the last 200 events
yggterm-headless server trace follow 200 500                    # keep printing new events
yggterm-headless server trace bundle 200 --screenshot > yggterm-trace.json
```

`trace bundle --screenshot` packages recent events together with a snapshot of the app's live
state. When the app does not answer, it falls back to the desktop's own screenshot tools.

## Asking the running app what it shows

The running desktop app can be queried and driven from a terminal, including over SSH. This is
useful when the question is not "is the service alive" but "what does the window actually
display".

```bash
yggterm server app state --timeout-ms 5000
yggterm server app rows --timeout-ms 5000
yggterm server app focus --timeout-ms 5000
yggterm server app open "remote-session://buildbox/<session-id>" --view terminal --timeout-ms 8000
yggterm server app screenshot ~/.yggterm/scratchpad/yggterm-shot.png --timeout-ms 10000
yggterm server app screenrecord ~/.yggterm/scratchpad/yggterm-shot.mov --duration-sec 12 --timeout-ms 25000
```

- `state` returns a snapshot of the window and its current view.
- `rows` lists the sidebar tree exactly as the running app sees it.
- `open` opens one visible item, in preview or terminal view.
- `focus` brings the window to the front.
- `screenshot` asks the app to capture itself.
- `screenrecord` records the live window for the given number of seconds.

The app captures itself rather than relying on external tools, so the image matches what the app
drew. On Linux the capture comes from the embedded WebKitGTK view, not from `spectacle`, `import`
or a page-to-canvas copy. On macOS, screenshots and recordings use the system `screencapture`
path for the app's own window. The older spelling `yggterm server screenshot app <file>` still
works.

## Stopping and testing the background service

Two commands help when you suspect the background service itself:

```bash
yggterm server smoke      # start a throwaway service, open a shell, shut it down
yggterm server shutdown   # stop the running service
```

`server smoke` uses a temporary home directory, so it does not touch your real sessions. What the
background service does, and what stopping it means for your sessions, is in
[background-service.md](background-service.md).

## See also

- [getting-started.md](getting-started.md): installing yggterm and `yggterm-headless`.
- [background-service.md](background-service.md): what keeps sessions alive.
- [telemetry.md](telemetry.md) and [observability.md](observability.md): the deeper instruments.
