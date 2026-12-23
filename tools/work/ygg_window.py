#!/usr/bin/env python3
"""Make running Claude Code sessions compact early while an account's quota is nearly out.

A large session resumed after its cache has expired is read again in full, and that can take a
large share of a fresh quota window. Compacting it while the cache is warm avoids that.

What was measured on Claude Code 2.1.355 decides the method:

* `autoCompactWindow` is read when a session starts. A running session notices that the file
  changed and keeps the old window.
* The `env` block of settings.json is applied again whenever the file changes, and
  CLAUDE_CODE_AUTO_COMPACT_WINDOW there overrides the setting. So lowering that variable reaches
  running sessions, in the middle of a turn too.
* A session compacts at the window minus 33,000 tokens, before its next request.
* Deleting the variable does not unset it in a running session. A restore therefore writes the
  normal value first and removes the key later.
* An idle session makes no request, so it does not compact by itself. A Stop hook that runs in
  the background can wake it once, while its cache is still warm.

The queue copies this file to each host it manages and runs it there:
    ygg_window.py lower UNTIL   hold the low window until that time (seconds since the epoch)
    ygg_window.py restore       go back to the normal window
    ygg_window.py expire        restore, but only if the time has passed (run by a timer)
    ygg_window.py status
    ygg_window.py install | remove   the Stop hook that wakes idle sessions
    ygg_window.py wake          that hook
"""
import json, os, stat, subprocess, sys, time
from pathlib import Path

ENV = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
RESERVE = 33_000                  # a session compacts this far below its window
LARGE = 150_000                   # sessions holding this much are worth compacting
TIGHT = LARGE + RESERVE
NORMAL = 500_000
LINGER = 1800                     # how long the restored value stays in the file before the key goes
WARM = 55 * 60                    # the prompt cache lasts an hour; after that a wake saves nothing
HOOK = 'f="$HOME/.ygg/run/ygg_window.py"; [ ! -f "$f" ] || exec python3 "$f" wake'
MARK = "ygg_window.py"
MESSAGE = ("The account's quota is nearly used up, so this session is being compacted while its cache is warm. "
           "Reply with one short line and start no work.")


def run_dir():
    d = Path.home() / ".ygg/run"
    d.mkdir(parents=True, exist_ok=True)
    return d


def settings_path():
    home = os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    # A linked settings file is edited where it lives, so that the link survives.
    return Path(os.path.realpath(Path(home) / "settings.json"))


def write_atomic(path, text, mode=0o600):
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w") as f:
        os.fchmod(f.fileno(), mode)
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_settings():
    """(settings, the text they came from). An unreadable file raises: it is never overwritten."""
    path = settings_path()
    if not path.exists():
        return {}, None
    text = path.read_text()
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("env", {}), dict):
        raise ValueError(f"{path} does not have the expected shape")
    return data, text


def edit_settings(change):
    """Apply `change` to the settings and leave every other key as it was."""
    for _ in range(5):
        data, before = read_settings()
        new = json.loads(json.dumps(data))
        change(new)
        if new == data:
            return
        path = settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        mode = stat.S_IMODE(path.stat().st_mode) if before is not None else 0o600
        # Claude Code writes this file too. A change made since it was read is read again.
        if (path.read_text() if path.exists() else None) != before:
            continue
        write_atomic(path, json.dumps(new, indent=2) + "\n", mode)
        return
    raise OSError("settings.json kept changing")


def current():
    return read_settings()[0].get("env", {}).get(ENV)


def set_env(value):
    def change(d):
        if value is None:
            d.get("env", {}).pop(ENV, None)
            if d.get("env") == {}:
                del d["env"]
        else:
            d.setdefault("env", {})[ENV] = value
    edit_settings(change)


def load_state():
    try:
        return json.loads((run_dir() / "window.json").read_text())
    except (OSError, ValueError):
        return None


def save_state(state):
    path = run_dir() / "window.json"
    if state is None:
        path.unlink(missing_ok=True)
    else:
        write_atomic(path, json.dumps(state))


def note(text):
    with open(run_dir() / "window.log", "a") as f:
        f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {text}\n")


def number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def arm(until, now):
    """A timer on this host restores at `until`, in case the queue is not there to do it."""
    unit = "ygg-window-restore"
    try:
        subprocess.run(["systemctl", "--user", "stop", unit + ".timer"], capture_output=True, timeout=15)
        subprocess.run(["systemctl", "--user", "reset-failed", unit + ".service"], capture_output=True, timeout=15)
        r = subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--unit={unit}",
                            f"--on-active={max(60, int(until - now) + 60)}", sys.executable,
                            str(run_dir() / MARK), "expire"], capture_output=True, timeout=15)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def lower(until, now):
    data, _ = read_settings()
    state = load_state()
    if state is None:
        state = {"was": data.get("env", {}).get(ENV), "since": now}
    elif state.pop("restored", None):
        state["since"] = now
    # Never raise a window that somebody has already set lower.
    value = str(min(v for v in (TIGHT, number(state["was"]), number(data.get("autoCompactWindow"))) if v))
    before = data.get("env", {}).get(ENV)
    state.update(until=until, wrote=value)
    save_state(state)                       # written first, so that a stop here can still be undone
    set_env(value)
    if before != value:
        note(f"window {before} -> {value} until {int(until)}")
    # Armed again every time: the timer does not survive a restart of the host.
    return {"state": "lowered", "window": value, "timer": arm(until, now)}


def restore(now):
    state = load_state()
    if state is None:
        return {"state": "normal", "window": current()}
    data, _ = read_settings()
    normal = state["was"] if state["was"] is not None else str(number(data.get("autoCompactWindow")) or NORMAL)
    here = data.get("env", {}).get(ENV)
    if here not in (state["wrote"], normal):
        # Somebody else set or removed it since. It is theirs now.
        save_state(None)
        note(f"window left at {here}: changed by someone else")
        return {"state": "normal", "window": here}
    if not state.get("restored"):
        set_env(normal)
        note(f"window {here} -> {normal}")
        if state["was"] is not None:
            save_state(None)
            return {"state": "normal", "window": normal}
        state["restored"] = now
        save_state(state)
    elif now - state["restored"] >= LINGER:
        set_env(None)
        save_state(None)
        note("window key removed")
        return {"state": "normal", "window": None}
    return {"state": "restored", "window": normal}


def expire(now):
    state = load_state()
    if state and not state.get("restored") and state["until"] <= now:
        return restore(now)
    return {"state": "unchanged", "window": current()}


def install():
    def change(d):
        stops = d.setdefault("hooks", {}).setdefault("Stop", [])
        if not any(MARK in h.get("command", "") for group in stops for h in group.get("hooks", [])):
            stops.append({"hooks": [{"type": "command", "command": HOOK, "asyncRewake": True, "timeout": 3600}]})
    edit_settings(change)
    return {"hook": "installed"}


def remove():
    def change(d):
        stops = d.get("hooks", {}).get("Stop")
        if not stops:
            return
        for group in stops:
            group["hooks"] = [h for h in group.get("hooks", []) if MARK not in h.get("command", "")]
        d["hooks"]["Stop"] = [g for g in stops if g["hooks"]]
        if not d["hooks"]["Stop"]:
            del d["hooks"]["Stop"]
        if not d["hooks"]:
            del d["hooks"]
    edit_settings(change)
    return {"hook": "removed"}


# ---------------------------------------------------------------- waking idle sessions

def tail(path, size=2_000_000):
    """The last entries of a session transcript, newest first, side conversations left out."""
    with open(path, "rb") as f:
        f.seek(max(0, os.path.getsize(path) - size))
        lines = f.read().decode(errors="replace").splitlines()
    for line in reversed(lines):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and not d.get("isSidechain"):
            yield d


def held(path):
    """Tokens the session held at its last request, 0 just after a compaction, None when unknown."""
    for d in tail(path):
        if d.get("subtype") == "compact_boundary":
            return 0
        m = d.get("message") if isinstance(d.get("message"), dict) else {}
        u = m.get("usage")
        if d.get("type") == "assistant" and u and m.get("model") != "<synthetic>":
            return sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                               "cache_read_input_tokens", "output_tokens"))
    return None


def last_entry(path):
    return next((d.get("uuid") for d in tail(path) if d.get("type") in ("user", "assistant")), None)


def wake(hook, clock=time.time, sleep=time.sleep):
    """Wait, while this idle session's cache is warm, for the window to be lowered; then wake it.
    Exit code 2 wakes the session, and it compacts before it answers."""
    # A headless run waits for its hooks before it exits, so only an interactive session is watched.
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT") != "cli":
        return 0
    path, session = hook.get("transcript_path"), hook.get("session_id")
    if not path or not session or "/" in session or (held(path) or 0) < LARGE:
        return 0
    d = run_dir() / "wake"
    d.mkdir(exist_ok=True)
    claim, woken, me = d / session, d / (session + ".woken"), str(os.getpid())
    claim.write_text(me)
    deadline = clock() + WARM
    sleep(5)                                  # the turn's last entries reach the transcript after the hook starts
    mark = last_entry(path)
    while clock() < deadline:
        if claim.read_text() != me:
            return 0                          # a later turn has its own watcher
        s = load_state()
        if s and not s.get("restored") and s["until"] > clock() and (held(path) or 0) >= LARGE:
            if last_entry(path) != mark:
                return 0                      # busy again: it will compact on its own next request
            if woken.exists() and woken.read_text() == str(s["since"]):
                return 0                      # once for each time the window is lowered
            woken.write_text(str(s["since"]))
            print(MESSAGE, file=sys.stderr)
            return 2
        sleep(15)
    return 0


def main(argv):
    verb, now = (argv[0] if argv else "status"), time.time()
    if verb == "wake":
        try:
            return wake(json.load(sys.stdin))
        except Exception:
            return 0                          # a broken watcher must never wake or block a session
    if verb == "status":
        out = {"state": load_state(), "window": current()}
    elif verb == "lower":
        out = lower(float(argv[1]), now)
    else:
        out = {"restore": lambda: restore(now), "expire": lambda: expire(now),
               "install": install, "remove": remove}[verb]()
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
