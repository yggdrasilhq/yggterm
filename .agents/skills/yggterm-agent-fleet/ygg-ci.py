#!/usr/bin/env python3
"""ygg-ci — the fleet's single build plane.

Like booter/monitor, this is a DETACHED watcher that owns the one daemon slot.

DEFECT THIS EXISTS FOR:
  N lanes × N cores × N worktrees each doing `cargo build && deploy` over the
  same 6 binary paths on 3 hosts. Two interleaving deploys write a fleet no
  tree ever held (deploy-fleet lease exists for this), per-worktree `target/`
  burns disk and collides, and a build in lane A replaces the daemon lane B is
  testing. Measured: a lane deploying from a stale checkout wrote 3.1.60 over
  3.1.61 fleet-wide, and the census named a version that was a mixture.

SHAPE:
  N lanes SUBSCRIBE a branch -> ONE watcher on the ci host wakes on a timer (not a
  burn), merges main + subs into an ephemeral integration worktree under
  ~/.yggterm/scratchpad/ci, builds ONCE, deploys via the project's own deploy
  script (yggterm: scripts/deploy-fleet.sh) which already proves identity and
  converges the fleet. Many agents test the same artefact.

  Host: the configured primary host runs all ci builds. The watcher only builds there;
  any agent on any fleet host subscribes by ssh-ing to it.

  Project recipe: any gitcoding project defines how it builds. The ci.json in
  the ci state (and optionally .ygg-ci.json in the repo) carries build/deploy
  commands. When the service is present other agents can subscribe to it.

  Timer: watch sleeps interval (default 300s, tunable per project). A tick that
  finds nothing dirty does ~fetch + json stat and returns 0 — same shape as
  booter/monitor, no core burn.

Usage:
  ygg-ci.py subscribe --lane lane/foo --project yggterm [--repo ~/src/yggterm]
  ygg-ci.py unsubscribe --lane lane/foo --project yggterm
  ygg-ci.py list [--project yggterm] [--json]
  ygg-ci.py status [--json]
  ygg-ci.py tick [--project yggterm] [--dry-run]
  ygg-ci.py watch [--interval 300] [--project yggterm]
  ygg-ci.py tune --project yggterm --interval 300 --build "cargo build --release" --deploy "scripts/deploy-fleet.sh" --repo ~/src/yggterm [--host host-a]
  ygg-ci.py config [--project yggterm] [--json]
  ygg-ci.py disarm [--hours 4|--forever] [--note why]
  ygg-ci.py arm
  ygg-ci.py hold [--until 2h|--forever|--clear] [--reason why]  # red main / toolchain hold
"""
import argparse
import fcntl
import json
import os
import pathlib
import re
import shlex
import signal
import subprocess
import sys
import threading
import uuid
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ygg_appctl  # noqa: E402
import ygg_site  # noqa: E402

# ─── state ───────────────────────────────────────────────────────────────────
HOME_PLANE_STATE = Path(ygg_appctl.relay_dir())
CI_STATE = HOME_PLANE_STATE / "ci"
SUBS = CI_STATE / "subs"
BUILDS = CI_STATE / "builds"
CONFIG_PATH = CI_STATE / "ci.json"
PIDFILE = CI_STATE / "ci.pid"
HEARTBEAT = CI_STATE / "ci.heartbeat"
LOGPATH = CI_STATE / "ci.log"
DISARMFILE = CI_STATE / "ci.disarmed"
HOLDFILE = CI_STATE / "ci.hold"

try:  # auto host for all ci builds; persisted by subscribe, so never guessed
    CI_HOST = ygg_site.primary_host_strict()
except RuntimeError as exc:
    sys.exit(f"ygg-ci: {exc}; refusing to guess the CI host")
DEFAULT_INTERVAL = 300
DISARM_HOURS = 4.0
DEFAULT_BUILD_TIMEOUT_SECS = 3600
DEFAULT_GATE_TIMEOUT_SECS = 900
DEFAULT_DEPLOY_TIMEOUT_SECS = 3600
DEFAULT_STEP_HEARTBEAT_SECS = 120

# in-process heartbeat bookkeeping (watcher only)
_LAST_LOG_WRITE_TS = 0.0
_WATCH_STARTED_TS = 0.0
_STDOUT_IS_LOG = None
# Diagnostics stream for log(): stdout for humans and the ci.log; stderr when
# a verb runs under --json so the machine plane stays the only thing on stdout.
_LOG_STREAM = None

def _ci_default_config():
    return {
        "projects": {
            "yggterm": {
                "repo": os.path.expanduser(ygg_site.checkout("yggterm")),
                "remote": "origin",
                "main_branch": "main",
                "integration_branch": "integration",
                "build": "cargo build --release --bin yggterm --bin yggterm-headless --bin ynpm",
                "deploy": "scripts/deploy-fleet.sh",
                "host": CI_HOST,
                "interval": DEFAULT_INTERVAL,
            }
        }
    }

def _load_config():
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text())
            # ensure shape
            if "projects" not in cfg:
                cfg = _ci_default_config()
            return cfg
        except Exception:
            pass
    cfg = _ci_default_config()
    # also honour repo-local .ygg-ci.json if present and richer
    # (repo file wins for build/deploy fields, not for host/interval fleet tuning)
    try:
        # try yggterm repo's .ygg-ci.json or ci.json
        own = Path(ygg_site.checkout("yggterm")).expanduser()
        for p in [own / ".ygg-ci.json", own / ".yggterm-ci.json"]:
            if p.exists():
                d = json.loads(p.read_text())
                if isinstance(d, dict) and "projects" in d:
                    # merge
                    for k, v in d["projects"].items():
                        cfg["projects"][k] = {**cfg["projects"].get(k, {}), **v}
    except Exception:
        pass
    return cfg

def _save_config(cfg):
    CI_STATE.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2))

def _project_cfg(project):
    cfg = _load_config()
    pcfg = cfg.get("projects", {}).get(project)
    if not pcfg:
        # lazy create generic entry: repo <checkouts>/<project>
        pcfg = {
            "repo": os.path.expanduser(ygg_site.checkout(project)),
            "remote": "origin",
            "main_branch": "main",
            "integration_branch": "integration",
            "build": "cargo build --release" if project == "yggterm" else "make -j4 || cargo build --release || npm run build",
            "deploy": "scripts/deploy-fleet.sh" if project == "yggterm" else "",
            "host": CI_HOST,
            "interval": DEFAULT_INTERVAL,
        }
        cfg["projects"][project] = pcfg
        _save_config(cfg)
    # expand ~ in repo
    pcfg["repo"] = str(Path(pcfg["repo"]).expanduser())
    return pcfg

def this_host():
    return os.uname().nodename.split(".")[0]

def _stdout_is_the_log():
    try:
        s = os.fstat(sys.stdout.fileno())
        t = LOGPATH.stat()
        return (s.st_dev, s.st_ino) == (t.st_dev, t.st_ino)
    except Exception:
        return False

def log(m):
    global _LAST_LOG_WRITE_TS, _STDOUT_IS_LOG
    line = f"{time.strftime('%H:%M:%S')} ygg-ci {m}"
    print(line, flush=True, file=_LOG_STREAM or sys.stdout)
    if _STDOUT_IS_LOG is None:
        _STDOUT_IS_LOG = _stdout_is_the_log()
    if _STDOUT_IS_LOG:
        _LAST_LOG_WRITE_TS = time.time()
        return
    try:
        CI_STATE.mkdir(parents=True, exist_ok=True)
        with open(LOGPATH, "a") as f:
            f.write(line + "\n")
        _LAST_LOG_WRITE_TS = time.time()
    except Exception:
        pass

def _sanitize_lane(lane):
    # filesystem-safe: lane/foo/bar -> lane--foo--bar
    s = re.sub(r"[^A-Za-z0-9._-]", "--", lane.strip())
    s = re.sub(r"-{2,}", "--", s)
    return s[:120] or "lane"

def _sub_path(project, lane):
    return SUBS / f"{project}--{_sanitize_lane(lane)}.json"

def _reap_bounded(pid, secs=2.0):
    """WNOHANG reap loop, bounded. True if the child is gone.

    ⛔ NEVER block past `secs` here: a child wedged in uninterruptible sleep
    (measured 2026-09-12: the docs-ssot gate's grep in zfs dbuf_find during the
    host IO stall) ignores even SIGKILL, and waiting for it to die is the exact
    wedge the step watchdog exists to prevent. The caller hands an un-reaped
    pid to a daemon thread and moves on."""
    end = time.time() + secs
    while time.time() < end:
        try:
            wpid, _ = os.waitpid(pid, os.WNOHANG)
            if wpid == pid:
                return True
        except ChildProcessError:
            return True
        time.sleep(0.05)
    return False

def _heartbeat_loop(label, pid, started, interval, stop):
    """ci.log heartbeat while one step runs, so a long build is visible as
    silence-WITH-heartbeat and a wedged step is diagnosable from the log
    alone (`grep heartbeat ~/.yggterm/relay/ci/ci.log`)."""
    while not stop.wait(interval):
        log(f"  ⏱ step heartbeat: {label} pid={pid} elapsed={int(time.time() - started)}s")

def _run(cmd, cwd=None, timeout=120, shell=False, label=None, heartbeat_secs=0):
    """Run one step under the step watchdog.

    The old shape was subprocess.run(timeout=…) — whose timeout path kills the
    child and then WAITS FOR ITS PIPES TO CLOSE. A D-state child never closes
    them, so a gate wedged on a stalled disk hung the whole watcher inside its
    own 900 s timeout (measured 2026-09-12, ci.log frozen on one gate line for
    70+ minutes while the watcher sat in cv_wait_common). This shape:

      - starts the child in its own session (start_new_session) so the whole
        process tree dies together — a `shell=True` step's grandchildren hold
        the pipes even after the shell itself is killed;
      - on overrun: killpg(SIGKILL), close OUR pipe ends (the output of a
        wedged step is worthless), reap with a BOUNDED loop, hand any
        un-reapable pid to a daemon thread, and return rc=124 immediately;
      - never blocks on child exit after the kill — the guarantee is by
        construction, not by the child's good behavior;
      - with a `label` + `heartbeat_secs`, logs a start slot (pid + budget)
        and a periodic heartbeat so long steps are visible in ci.log live.

    Callers that care read `r.overrun` (a dict {pid, budget}) to name the
    event; rc=124 means the watchdog fired."""
    started = time.time()
    try:
        # start_new_session: the child leads its own process group, so the
        # watchdog can killpg the whole tree in one signal.
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", errors="replace",
                             cwd=cwd, shell=shell, start_new_session=True)
    except Exception as e:
        return subprocess.CompletedProcess(cmd, 127, "", f"{type(e).__name__}: {e}")
    shown = label or (cmd if isinstance(cmd, str) else " ".join(map(str, cmd)))
    if len(shown) > 80:
        shown = shown[:80] + "…"
    if label:
        log(f"  step start: {label} pid={p.pid} budget={timeout}s")
    stop = None
    if label and heartbeat_secs and heartbeat_secs > 0:
        stop = threading.Event()
        threading.Thread(target=_heartbeat_loop,
                         args=(label, p.pid, started, heartbeat_secs, stop),
                         daemon=True).start()
    timed_out = False
    try:
        out, err = p.communicate(timeout=timeout)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        for f in (p.stdout, p.stderr):
            try:
                f.close()
            except Exception:
                pass
        if not _reap_bounded(p.pid):
            # the pid is unkillable (D-state) — a daemon thread inherits the
            # wait so the watcher never does; init reaps when the watcher exits
            threading.Thread(target=p.wait, daemon=True).start()
        rc, out, err = 124, "", f"step overrun: killed after {timeout}s (pid {p.pid})"
    finally:
        if stop is not None:
            stop.set()
    if timed_out:
        log(f"  ⛔ step overrun: {shown} pid={p.pid} killed after {timeout}s")
    r = subprocess.CompletedProcess(cmd, rc, out, err)
    if timed_out:
        r.overrun = {"pid": p.pid, "budget": timeout}
    return r


# ─── compile-cache telemetry (docs/spec-ygg-ci.md §4) ────────────────────────
# sccache fails SILENTLY into un-cached builds, and some drivers (dx's RUSTC
# shim) bypass the wrapper by design. Every build therefore carries a delta
# verdict; a cache that stopped serving is loud (cache_stale event), never a
# guess. Deltas are read from `--show-stats` snapshots — never --zero-stats,
# which would stomp parallel seats sharing the host cache.

# ⛔ The GUI host is RESOLVED, NEVER SPELLED — its alias is private
# infrastructure and this repo is public (scripts/ygg-live-host.sh law,
# the one deploy-fleet.sh obeys). $YGG_GUI_HOST wins; otherwise the repo's
# resolver is asked when this copy lives inside a checkout. Unresolved, the
# cache sweep says so loudly rather than silently skipping a fleet host.
def _gui_host():
    env = os.environ.get("YGG_GUI_HOST", "").strip()
    if env:
        return env
    for base in Path(__file__).resolve().parents[:4]:
        cand = base / "scripts" / "ygg-live-host.sh"
        if cand.is_file():
            try:
                out = subprocess.run(
                    ["bash", str(cand), "--quiet"],
                    capture_output=True, text=True, timeout=120,
                ).stdout.strip()
                if out:
                    return out.splitlines()[-1].strip()
            except Exception:
                pass
    return ""

def _default_fleet_hosts():
    hosts = ygg_site.fleet_hosts()
    gui = _gui_host()
    if gui and gui not in hosts:
        hosts.append(gui)
    elif not gui:
        print("ygg-ci: GUI host unresolved (set $YGG_GUI_HOST or run from a repo "
              "checkout) — cache sweep covers the configured fleet hosts only",
              file=sys.stderr)
    return hosts

_SCCACHE_TRIES = ["sccache", "/usr/local/bin/sccache", str(Path.home() / ".local" / "bin" / "sccache")]

def _sccache_cmd(host=None):
    script = " || ".join(f"{s} --show-stats 2>/dev/null" for s in _SCCACHE_TRIES)
    if not host or host == this_host():
        return ["bash", "-c", script]
    return ["ssh", host, script]

def _sccache_stats(host=None):
    """Snapshot sccache counters; None when sccache is absent or unreachable.

    Keys are anchored with \\s{2,} so sub-lines ("Cache misses (Rust)") and the
    "Cache hits rate" line can never satisfy a plain-key grab."""
    try:
        r = subprocess.run(_sccache_cmd(host), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=45)
    except Exception:
        return None
    out = r.stdout or ""
    if "Compile requests" not in out:
        return None

    def grab(*names):
        for n in names:
            m = re.search(rf"^\s*{re.escape(n)}\s{{2,}}(\S.*?)\s*$", out, re.M)
            if m:
                return m.group(1).strip()
        return None

    def num(*names):
        v = grab(*names)
        try:
            return int(str(v).replace(",", ""))
        except (TypeError, ValueError):
            return None

    return {
        "requests_executed": num("Compile requests executed"),
        "hits": num("Cache hits"),
        "misses": num("Cache misses"),
        "hit_rate": grab("Cache hits rate"),
        "location": grab("Cache location"),
        "max_size": grab("Max cache size"),
    }

def _cache_verdict(pre, post, build_out):
    """Delta verdict across one build — spec-ygg-ci.md §4.

    idle: nothing compiled (docs-only tick) · ok: the cache served the
    compiles · bypassed: rustc compiled with the wrapper/binary wire
    absent · non-cacheable: compiles ran but every call was one sccache
    refuses (crate-type, incremental — the ledger counts those as
    non-cacheable CALLS, never requests) · absent: no readable sccache
    on the host. [11.240]: the old single-cause STALE claimed a broken
    wire for BOTH shapes; the no-request compile is usually the cache
    refusing the call shape, not a broken wire."""
    if pre is None or post is None:
        return {"verdict": "absent"}
    d_req = (post.get("requests_executed") or 0) - (pre.get("requests_executed") or 0)
    d_hit = (post.get("hits") or 0) - (pre.get("hits") or 0)
    d_miss = (post.get("misses") or 0) - (pre.get("misses") or 0)
    v = {"requests": d_req, "hits": d_hit, "misses": d_miss,
         "hit_rate": round(100.0 * d_hit / d_req, 1) if d_req else None}
    if d_req > 0:
        v["verdict"] = "ok"
    elif "Compiling " in (build_out or ""):
        wire = _cache_wire_probe()
        v["wire"] = wire
        if wire.get("wrapper") and wire.get("binary"):
            v["verdict"] = "non-cacheable"
        else:
            v["verdict"] = "bypassed"
    else:
        v["verdict"] = "idle"
    return v

def _cache_wire_probe(host=None):
    """Is the spec §2.1 wire present on host? {binary, wrapper} bools; None on probe failure."""
    script = ('grep -sq rustc-wrapper ~/.cargo/config.toml && echo W=1 || echo W=0; '
              '{ command -v sccache >/dev/null 2>&1 || [ -x /usr/local/bin/sccache ] '
              '|| [ -x "$HOME/.local/bin/sccache" ]; } && echo B=1 || echo B=0')
    cmd = ["bash", "-c", script] if not host or host == this_host() else ["ssh", host, script]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=45)
    except Exception:
        return {"binary": None, "wrapper": None}
    o = r.stdout or ""
    return {"wrapper": "W=1" in o, "binary": "B=1" in o}

def _is_docs_scope(paths):
    """Legacy filename classifier, not permission to skip validation.

    Markdown can be embedded payload or executable policy. Historical
    records may use this label; configured checks must still run.
    """
    paths = [p.strip() for p in paths if p and p.strip()]
    return bool(paths) and all(p.endswith(".md") for p in paths)


_CACHE_VERDICT_ICON = {"ok": "⭐", "idle": "◦", "bypassed": "⚠",
                       "non-cacheable": "⚠", "absent": "⛔"}

def _render_cache_human(report, tail):
    hosts = report.get("hosts", {})
    print(f"compile-cache health — {len(hosts)} host(s); per-build deltas are "
          f"the truth, cumulative counters reset when the idle server restarts")
    for h, st in hosts.items():
        if st.get("verdict") == "absent" and "requests_executed" not in st:
            print(f"  {h:<12} ⛔ sccache unreachable — wire it per docs/spec-ygg-ci.md §2.1")
            continue
        print(f"  {h:<12} requests={st.get('requests_executed')} hits={st.get('hits')} "
              f"misses={st.get('misses')} rate={st.get('hit_rate')} "
              f"size={st.get('max_size')} ({st.get('location')})")
    recs = report.get("recent_builds") or []
    print(f"recent build verdicts — last {tail}")
    if not recs:
        print("  none yet — a verdict lands with every build record (spec-ygg-ci.md §4)")
    for b in recs:
        c = b.get("sccache") or {}
        v = c.get("verdict") or "?"
        rate = c.get("hit_rate")
        ratebit = f" rate={rate}%" if isinstance(rate, (int, float)) else ""
        print(f"  {_CACHE_VERDICT_ICON.get(v, '·')} {b.get('id')}  {v} "
              f"req={c.get('requests')}{ratebit}".rstrip())
    print("next: ygg ci cache --host <host> --tail 20 to zoom one host · "
          "verdict meanings in docs/spec-ygg-ci.md §4")

def cmd_cache(a):
    """Per-host compile-cache health + the verdict digest of recent builds (§4)."""
    hosts = [h.strip() for h in (a.host.split(",") if a.host else _default_fleet_hosts())]
    report = {"hosts": {}, "recent_builds": []}
    for h in hosts:
        st = _sccache_stats(h)
        report["hosts"][h] = st if st is not None else {"verdict": "absent"}
    recs = sorted(BUILDS.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:max(0, a.tail)]
    for p in recs:
        try:
            rec = json.loads(p.read_text())
        except Exception:
            continue
        cc = rec.get("sccache")
        if cc:
            report["recent_builds"].append({"id": rec.get("id"), "sccache": cc})
    if a.json:
        print(json.dumps(report, indent=2))
        return 0
    _render_cache_human(report, a.tail)
    return 0

def _repo_for(project, explicit=None):
    cfg = _project_cfg(project)
    p = Path(explicit or cfg["repo"]).expanduser()
    return p, cfg

def load_subs(project=None):
    if not SUBS.exists():
        return []
    out = []
    for p in sorted(SUBS.glob("*.json")):
        try:
            d = json.loads(p.read_text())
            if project and d.get("project") != project:
                continue
            out.append(d)
        except Exception:
            continue
    return out

def own_uuid():
    return (os.environ.get("YGGTERM_SESSION_ID") or "").rstrip("/").split("/")[-1]

# ─── heartbeat / pid / alive ─────────────────────────────────────────────────

def _write_heartbeat():
    CI_STATE.mkdir(parents=True, exist_ok=True)
    rec = {
        "ts": time.time(),
        "pid": os.getpid(),
        "host": this_host(),
        "last_log_write_ts": _LAST_LOG_WRITE_TS,
        "started_ts": _WATCH_STARTED_TS,
    }
    HEARTBEAT.write_text(json.dumps(rec))

def _is_watcher_argv(argv):
    if len(argv) < 3 or not re.fullmatch(r"(?:python|pypy)(?:\d+(?:\.\d+)*)?", Path(argv[0]).name):
        return False
    index = 1
    while index < len(argv) and argv[index] in ("-u", "-B", "-E", "-I", "-O", "-OO"):
        index += 1
    return (index + 1 < len(argv) and Path(argv[index]).name == "ygg-ci.py"
            and argv[index + 1] == "watch")


def _watcher_argv(pid):
    return [x.decode("utf-8", "replace") for x in
            pathlib.Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0") if x]


def _pid_is_ygg_ci_watcher(pid):
    # [11.227] pid-recycle guard: the pid must BE a ygg-ci watch process.
    try:
        return _is_watcher_argv(_watcher_argv(pid))
    except FileNotFoundError:
        return False
    except OSError:
        return None  # A live PID alone does not identify its program.


def _watcher_scope(pid):
    try:
        argv = _watcher_argv(pid)
        if not _is_watcher_argv(argv):
            return {"kind": "unknown"}
        args = argv[argv.index("watch") + 1:]
        for index, value in enumerate(args):
            if value == "--project":
                return {"kind": "project", "project": args[index + 1]} if index + 1 < len(args) else {"kind": "unknown"}
            if value.startswith("--project="):
                return {"kind": "project", "project": value.split("=", 1)[1]}
        return {"kind": "global"}
    except OSError:
        return {"kind": "unknown"}


def _watcher_covers(pid, project):
    scope = _watcher_scope(pid)
    return scope["kind"] == "global" or (project is not None and scope.get("project") == project)


def _current_watcher_scope():
    try:
        return _watcher_scope(int(PIDFILE.read_text().split()[0]))
    except (OSError, ValueError, IndexError):
        return {"kind": "unknown"}

def watcher_alive():
    # [11.227] THE LIVE-PID LAW: a live pid is ALIVE regardless of heartbeat
    # age. The old heartbeat-staleness clause (stale > 700s => dead) made
    # every watcher mid-long-gate (the docs gate runs 5-30 min and cannot
    # heartbeat) read as dead — subscribe then spawned a SECOND watcher and
    # the two raced main (measured 2026-10-03 23:30-23:55: one pushed its
    # merge, the other reset main to its older base; deployed bits with no
    # origin ref). Heartbeat age stays observability only.
    if not PIDFILE.exists():
        return False
    try:
        pid = int(PIDFILE.read_text().strip().split()[0])
        os.kill(pid, 0)
        return _pid_is_ygg_ci_watcher(pid)
    except PermissionError:
        return None
    except Exception:
        return False

def any_watcher_process_live():
    # [11.227] belt for pidfile-less rogues (a watcher spawned when another
    # held the pidfile, a crash that never wrote one): scan /proc for ANY
    # live ygg-ci watch process that is not THIS process.
    me = os.getpid()
    for proc in pathlib.Path("/proc").iterdir():
        if not proc.name.isdigit() or int(proc.name) == me:
            continue
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            argv = _watcher_argv(int(proc.name))
        except Exception:
            continue
        if _is_watcher_argv(argv):
            return int(proc.name)
    return None

def ensure_watcher(interval=DEFAULT_INTERVAL, project=None):
    # [11.241] the spawn guard: the alive check and the spawn are ONE
    # critical section under an flock. Two concurrent subscribes both saw
    # "no watcher" and both spawned (the 2026-10-05 rogue-watcher incident
    # was born exactly this way — the /proc belt only saves the NEXT
    # adopter, it cannot unspawn a twin). The lock holder spawns; a loser
    # re-checks inside the lock and adopts whatever now exists.
    CI_STATE.mkdir(parents=True, exist_ok=True)
    lockf = open(CI_STATE / "spawn.lock", "w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        return _ensure_watcher_locked(interval, project)
    finally:
        lockf.close()


def _ensure_watcher_locked(interval=DEFAULT_INTERVAL, project=None):
    alive = watcher_alive()
    if alive is None:
        log("watcher identity UNKNOWN — subscription retained; no duplicate spawned")
        return False
    if alive:
        scope = _current_watcher_scope()
        if not (scope["kind"] == "global" or (project is not None and scope.get("project") == project)):
            log("watcher scope does not cover this request — subscription retained for owner handover")
            return False
        return True
    # [11.227] the belt: a live watcher WITHOUT the pidfile (rogue born
    # beside a pidfile holder) is still a live watcher — adopt it, never
    # spawn a second.
    try:
        rogue = any_watcher_process_live()
    except OSError:
        log("watcher census unavailable — automatic spawning held")
        return False
    if rogue:
        log(f"watcher pidfile stale but live watcher pid {rogue} exists — adopting, not spawning")
        try:
            PIDFILE.write_text(str(rogue))
        except Exception:
            pass
        return _watcher_covers(rogue, project)
    # spawn detached watcher
    logf = open(LOGPATH, "a")
    cmd = [sys.executable, str(HERE / "ygg-ci.py"), "watch", "--interval", str(interval)]
    if project:
        cmd += ["--project", project]
    # detach: setsid, redirect
    try:
        subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, preexec_fn=os.setsid, stdin=subprocess.DEVNULL, cwd=str(HERE))
        # give it a moment to write pidfile
        for _ in range(10):
            time.sleep(0.2)
            if watcher_alive():
                log(f"watcher spawned (interval {interval}s)")
                return True
        log("watcher spawn requested — pidfile not yet visible")
        return False
    except Exception as e:
        log(f"spawn failed: {e}")
        return False

# ─── disarm / hold ───────────────────────────────────────────────────────────

def disarm_state():
    try:
        d = json.loads(DISARMFILE.read_text())
    except Exception:
        return None
    until = d.get("until") or 0
    if until and time.time() >= until:
        DISARMFILE.unlink(missing_ok=True)
        log(f"⭐ disarm EXPIRED ({d.get('note') or 'no reason given'}) — ci is ARMED again")
        return None
    return d

def hold_state():
    try:
        d = json.loads(HOLDFILE.read_text())
    except Exception:
        return None
    if d.get("indefinite"):
        return d
    until = d.get("until") or 0
    if time.time() >= until:
        HOLDFILE.unlink(missing_ok=True)
        return None
    return d

def hold_remaining(h):
    if h.get("indefinite"):
        return "INDEFINITE"
    left = (h.get("until") or 0) - time.time()
    return f"{left/60:.0f}m left" if left < 5400 else f"{left/3600:.1f}h left"

# ─── human-output rendering ──────────────────────────────────────────────────
# Default output is for the operator's eyes: short headings, aligned rows,
# statuses, ages, and the next useful verb. --json is the machine plane and
# must be the only place structured data reaches stdout. ⛔ No dict or JSON
# dumps in human output — every state renders as words; a failure stays loud.

_BAD_STATUSES = ("build-failed", "push-failed", "deploy-failed")
_GOOD_STATUSES = ("pushed", "deployed")

def _age(secs):
    """Compact human duration: 45s · 12m · 3.2h · 5d; None reads as '?', never 0."""
    if secs is None:
        return "?"
    secs = max(0, int(secs))
    if secs < 90:
        return f"{secs}s"
    if secs < 5400:
        return f"{secs // 60}m"
    if secs < 172800:
        return f"{secs / 3600:.1f}h"
    return f"{secs / 86400:.1f}d"

def _age_of(ts, now=None):
    if not ts:
        return "?"
    delta = (now if now is not None else time.time()) - ts
    if delta < -2:
        return f"clock ahead {_age(-delta)}"
    return _age(delta)

def _time_ago(ts, now=None):
    age = _age_of(ts, now)
    return age if age == "?" or age.startswith("clock ahead") else age + " ago"

def _clip(s, n=80):
    s = str(s or "").replace("\n", " ").strip()
    return s if len(s) <= n else s[: max(1, n - 1)] + "…"

def _status_icon(status):
    if status in _BAD_STATUSES or status in ("blocked", "no-main", "no-repo",
                                             "refused-diverged", "ff-failed"):
        return "⛔"
    if status in _GOOD_STATUSES:
        return "⭐"
    if status in ("held", "disarmed"):
        return "⏸"
    return "·"

def _lane_names(items, cap=6):
    names = [str(m.get("lane") if isinstance(m, dict) else m) or "?"
             for m in (items or [])]
    if not names:
        return ""
    shown = ", ".join(names[:cap])
    return shown + (f" (+{len(names) - cap} more)" if len(names) > cap else "")

def _quarantine_lines(qmap, now=None):
    """Readable per-lane quarantine lines; qmap is the project's raw
    quarantine dict (legacy plain-tip entries normalized in)."""
    now = now if now is not None else time.time()
    lines = []
    for lane in sorted(qmap):
        e = _quarantine_entry(qmap[lane], now, DEFAULT_QUARANTINE_TTL_SECS)
        tip = (e.get("tip") or "?")[:12]
        exp = float(e.get("expires") or 0)
        if exp and exp >= now:
            when = time.strftime("%H:%M", time.localtime(exp))
            lines.append(f"  ⏳ {lane} — tip {tip} failed a build; quarantined "
                         f"until {when} ({_age(exp - now)} left). A new tip or "
                         f"the expiry re-arms it.")
        else:
            lines.append(f"  ⏳ {lane} — tip {tip} failed a build; quarantine "
                         f"EXPIRED — probes on a coming tick (one expiry probe "
                         f"per tick).")
    return lines

def _conflict_lines(conflicts):
    lines = []
    for c in conflicts or []:
        lane = c.get("lane") or "?"
        tip = (c.get("tip") or "")
        tipbit = f" tip {tip[:12]}" if tip else ""
        line = f"  ⛔ {lane}{tipbit} — {_clip(c.get('reason') or 'merge conflict', 60)}"
        if c.get("stderr"):
            line += f" ({_clip(c['stderr'], 110)})"
        lines.append(line)
    return lines

def _build_line(rec, now=None):
    """One build record as one readable line — never a raw dump."""
    if not rec:
        return "none yet — the first tick with dirty subs lands one"
    st = rec.get("status") or "?"
    bits = [f"{_status_icon(st)} {st}", _time_ago(rec.get("at"), now),
            rec.get("id") or "record without id"]
    lanes = rec.get("lanes") or []
    bits.append(f"{len(lanes)} lane(s)" if lanes else "no lanes merged")
    if rec.get("conflicts"):
        bits.append(f"{len(rec['conflicts'])} conflict(s)")
    if rec.get("pushed") is False:
        bits.append("push FAILED")
    if rec.get("deploy_ok") is False:
        bits.append("deploy FAILED")
    if rec.get("build_skipped") == "docs-scope":
        bits.append("docs-only — build skipped")
    return " · ".join(bits)

_EVENT_WORDS = {
    "merge_refused": "merge refused",
    "build_failed": "build FAILED",
    "gate_failed": "gate FAILED",
    "lane_quarantined": "lane quarantined",
    "ci_blocked_dirty_main": "blocked — main checkout dirty",
    "ci_refused_diverged": "refused — local main diverged from upstream",
    "ci_refused_not_main": "refused — checkout is not main",
    "push_failed": "push FAILED",
    "deploy_failed": "deploy FAILED",
    "built_and_pushed": "built and pushed",
    "sub_expired_abandoned": "subscription expired (abandoned lane)",
    "cache_bypassed": "sccache BYPASSED — wire absent",
    "cache_noncacheable": "sccache non-cacheable calls",
    "ci_restored_build_dirt": "restored build-induced dirt",
    "build_step_overrun": "build step overrun (watchdog killed)",
    "gate_step_overrun": "gate step overrun (watchdog killed)",
    "deploy_step_overrun": "deploy step overrun (watchdog killed)",
}

def _event_line(e):
    """One event as one readable line — the kind in words, key fields in
    words, at most one clipped free-text fragment (the full record stays in
    events.jsonl and --json)."""
    t = time.strftime("%m-%d %H:%M", time.localtime(e.get("at", 0)))
    kind = e.get("kind") or "?"
    words = _EVENT_WORDS.get(kind, kind.replace("_", " "))
    mark = ("⛔" if kind in BOARD_FAILURE_KINDS
            else "⭐" if kind == "built_and_pushed" else "·")
    detail = []
    if e.get("lane"):
        detail.append(f"lane {e['lane']}")
    if e.get("lanes"):
        detail.append(f"lanes {_lane_names(e['lanes'])}")
    if e.get("sha"):
        detail.append(f"sha {str(e['sha'])[:12]}")
    if e.get("reset_to"):
        detail.append(f"reset target {str(e['reset_to'])[:12]}; outcome unverified")
    if e.get("budget_secs"):
        detail.append(f"budget was {e['budget_secs']}s")
    if e.get("deploy_ok") is True:
        detail.append("deployed")
    elif e.get("deploy_ok") is False:
        detail.append("deploy FAILED")
    if e.get("dirty"):
        detail.append("dirty: " + _lane_names(e["dirty"], cap=4))
    for k in ("detail", "stderr", "log_tail"):
        if e.get(k):
            detail.append(_clip(e[k], 120))
            break
    return (f"{t}  [{e.get('project') or '?'}] {mark} {words}"
            + (f" — {'; '.join(detail)}" if detail else ""))

# ─── git helpers ─────────────────────────────────────────────────────────────

def git_fetch(repo_path, remote="origin"):
    return _run(["git", "fetch", "--prune", remote], cwd=str(repo_path), timeout=120)

def git_rev(repo_path, rev):
    r = _run(["git", "rev-parse", rev], cwd=str(repo_path), timeout=30)
    if r.returncode == 0:
        return r.stdout.strip()
    return None

def git_branch_exists(repo_path, remote_branch):
    # remote_branch like origin/lane/foo
    r = _run(["git", "rev-parse", "--verify", remote_branch], cwd=str(repo_path), timeout=30)
    return r.returncode == 0

def git_is_ancestor(repo_path, a, b):
    r = _run(["git", "merge-base", "--is-ancestor", a, b], cwd=str(repo_path), timeout=30)
    return r.returncode == 0


def _drop_sub_file(project, lane):
    """Remove one subscription file if it exists; absent is fine."""
    pth = _sub_path(project, lane)
    if pth.exists():
        pth.unlink(missing_ok=True)


def _sweep_branch_deleted_subs(project, pcfg, subs, repo, local_main):
    """[11.230] consume subs whose lane branch is gone from origin — the
    worktree law's post-merge cleanup deletes merged branches, and a deleted
    branch is not a retryable merge, so no shape of it may sit as a conflict
    forever. An enlist tip that IS in main is a consumed lane (merged,
    possibly under a rebase); anything else — a tip that never landed, or no
    tip recorded at all — is an EXPIRED sub with a visible notice. Returns
    the sweep's dispositions for the tick record."""
    swept = []
    for s in list(subs):
        lane = s["lane"]
        remote_ref = f"{pcfg.get('remote','origin')}/{lane}"
        if git_rev(repo, remote_ref):
            continue
        enlist = (s.get("tip_at_enlist") or "").strip()
        if enlist and git_is_ancestor(repo, enlist, local_main):
            log(f"  sweep {lane}: branch deleted, enlist tip {enlist[:12]} in main — consuming the sub")
            swept.append({"lane": lane, "disposition": "consumed-merged"})
        else:
            why = ("enlist tip NOT in main" if enlist else "no enlist tip recorded")
            log(f"  sweep {lane}: branch deleted, {why} — EXPIRED sub consumed (an abandoned lane is not a retryable merge)")
            _emit_event(project, "sub_expired_abandoned", lane=lane,
                        tip=enlist[:12] if enlist else None)
            swept.append({"lane": lane, "disposition": "expired-abandoned"})
        _drop_sub_file(project, lane)
        subs.remove(s)
    return swept


def _consume_expired_conflicts(project, conflicts):
    """[11.230] a conflict carrying drop_sub=True declares its sub EXPIRED
    (an abandoned lane): unlink the sub so the next tick does not re-report
    the same lane forever. The conflict stays in this tick's record."""
    for c in [c for c in conflicts if c.get("drop_sub")]:
        _drop_sub_file(project, c["lane"])
        log(f"  dropped sub {c['lane']} (EXPIRED: {c.get('reason')})")

# ─── subscribe / unsubscribe ─────────────────────────────────────────────────

def cmd_subscribe(a):
    project = a.project or "yggterm"
    lane = (a.lane or "").strip()
    if not lane:
        print("subscribe: need --lane lane/<topic>", file=sys.stderr)
        return 2
    repo_path, pcfg = _repo_for(project, a.repo)
    # CI_HOST forwarding (2026-10-27, graveyard fix): subscribing from a
    # non-CI host used to store the sub LOCALLY with only a stderr warning —
    # and the local store is a graveyard the watcher never reads (16
    # stranded subs found on one host, some back to September; every seat's
    # tail -1 ate the warning). FORWARD to the CI host; local storage is
    # the fallback only when ssh fails.
    ci_host = pcfg.get("host", CI_HOST)
    # An unconfigured primary host must not look like "this is the ci host".
    if this_host() != ci_host and this_host() != ygg_site.configured_primary():
        remote_cli = "~/.yggterm/bin/ygg/ygg-ci.py"
        fwd = ["ssh", ci_host, sys.executable, remote_cli,
               "subscribe", "--lane", lane, "--project", project]
        if a.want:
            fwd += ["--want", a.want]
        fr = _run(fwd, timeout=60)
        if fr.returncode == 0 and "subscribed" in (fr.stdout or ""):
            log(f"subscribe forwarded to {ci_host}: {lane}")
            print((fr.stdout or "").strip().splitlines()[-1])
            return 0
        log(f"⚠ forward to ci host {ci_host} FAILED (rc={fr.returncode}) "
            f"— storing LOCALLY; the watcher will NOT see it. "
            f"Forward manually: ssh {ci_host} ygg-ci.py subscribe "
            f"--lane {lane} --project {project}")
    SUBS.mkdir(parents=True, exist_ok=True)
    # resolve tip if branch exists remotely (best effort)
    tip = None
    if repo_path.exists() and (repo_path / ".git").exists() or (repo_path / ".git").is_file():
        # file .git for worktrees
        git_fetch(repo_path, pcfg.get("remote", "origin"))
        remote_ref = f"{pcfg.get('remote','origin')}/{lane}"
        tip = git_rev(repo_path, remote_ref)
    rec = {
        "lane": lane,
        "project": project,
        "repo": str(repo_path),
        "tip_at_enlist": tip,
        "enlisted_at": int(time.time()),
        "by": own_uuid() or a.by or "shell",
        "want": a.want or "next",
    }
    p = _sub_path(project, lane)
    p.write_text(json.dumps(rec, indent=2))
    log(f"subscribed {project}:{lane} tip={tip[:12] if tip else 'unknown'} want={rec['want']}")
    # arm watcher
    # One shared PID/state namespace must supervise all subscribed projects.
    # A first subscription must not strand later projects behind its scope.
    if ensure_watcher(interval=DEFAULT_INTERVAL, project=None) is False:
        return 3
    # readback
    if not p.exists():
        log("⛔ subscribe did not persist")
        return 1
    # fail-loud readback (2026-10-27): the first-wake race has been observed
    # to consume a fresh sub WITHOUT integrating or logging a disposition
    # (lane/composer 2026-10-26 23:10, lane/audit-sticky-unknown 23:57 —
    # both fixed only by re-subscribing). Verify the sub survives until the
    # woken watcher's first pass; if it vanished with no disposition line,
    # say so loudly instead of leaving the seat assuming integration.
    first_tick_deadline = time.time() + 15
    while time.time() < first_tick_deadline:
        if not p.exists():
            break  # consumed — disposition expected in the log
        time.sleep(3)
    if p.exists():
        return 0  # still enlisted; the next interval tick owns it
    try:
        recent = CI_LOG.read_text(errors="ignore").splitlines()[-40:]
        disposition = [l for l in recent if lane in l]
    except Exception:
        disposition = []
    if disposition:
        log(f"subscribe readback: {lane} consumed by first wake "
            f"({disposition[-1][:120]})")
    else:
        log(f"⛔ subscribe readback: {lane} sub vanished from {SUBS} with NO "
            f"disposition in the log — the first-wake race ate it. "
            f"RE-SUBSCRIBE now (observed to always work on the second try).")
    return 0

def cmd_unsubscribe(a):
    project = a.project or "yggterm"
    lane = (a.lane or "").strip()
    if not lane:
        print("unsubscribe: need --lane", file=sys.stderr)
        return 2
    p = _sub_path(project, lane)
    if not p.exists():
        # try any matching project prefix
        matches = list(SUBS.glob(f"*--{_sanitize_lane(lane)}.json"))
        if len(matches) == 1:
            p = matches[0]
        elif len(matches) > 1:
            print(f"ambiguous lane {lane} across projects: {', '.join(x.name for x in matches)} — pass --project", file=sys.stderr)
            return 2
        else:
            log(f"not subscribed: {project}:{lane}")
            return 0
    p.unlink(missing_ok=True)
    log(f"unsubscribed {project}:{lane}")
    return 0

def cmd_list(a):
    subs = load_subs(project=a.project)
    if a.json:
        print(json.dumps({"subs": subs}, indent=2))
        return 0
    scope = f" for {a.project}" if a.project else ""
    if not subs:
        print(f"no ci subscriptions{scope}")
        print("next: ygg ci subscribe --lane lane/<topic> [--project <name>] — the watcher builds what is subscribed")
        return 0
    print(f"ci subscriptions{scope} — {len(subs)}")
    for s in subs:
        tip = (s.get("tip_at_enlist") or "?")[:12]
        print(f"  {(s.get('project') or '?'):<12} {(s.get('lane') or '?'):<36} "
              f"tip {tip:<12} enlisted {_time_ago(s.get('enlisted_at'))}  "
              f"by {(s.get('by') or '?')[:8]:<8} want={s.get('want')}")
    print("next: ygg ci tick --dry-run to rehearse · ygg ci unsubscribe when the lane has landed")
    return 0

def cmd_config(a):
    if a.project:
        pcfg = _project_cfg(a.project)
        if a.json:
            print(json.dumps({a.project: pcfg}, indent=2))
            return 0
        print(f"project {a.project} — build recipe")
        print(f"  repo: {pcfg.get('repo')}")
        print(f"  host: {pcfg.get('host')} · interval: {pcfg.get('interval')}s · "
              f"remote: {pcfg.get('remote', 'origin')} · "
              f"push: {'true' if pcfg.get('push', True) else 'false'}"
              + (f" → {pcfg.get('push_remote')}" if pcfg.get("push_remote") else ""))
        print(f"  build: {pcfg.get('build') or '(none — ticks treat builds as ok)'}")
        print(f"  deploy: {pcfg.get('deploy') or '(none — build-and-gate only)'}")
        gates = [g for g in (pcfg.get("gates") or "").split() if g]
        print(f"  gates: {', '.join(gates) if gates else '(none set)'}")
        tos = [(label, pcfg[k]) for k, label in
               (("build_timeout_secs", "build"), ("gate_timeout_secs", "gate"),
                ("deploy_timeout_secs", "deploy"), ("step_heartbeat_secs", "step-heartbeat"))
               if pcfg.get(k) is not None]
        if tos:
            print(f"  step budgets: {', '.join(f'{label} {v}s' for label, v in tos)}")
        print("next: ygg ci tune --project <name> --build/--deploy/--gates to change it")
        return 0
    cfg = _load_config()
    if a.json:
        print(json.dumps(cfg, indent=2))
        return 0
    projects = cfg.get("projects", {})
    if not projects:
        print("no ci projects configured")
        print("next: ygg ci tune --project <name> --build ... --repo ... to add one")
        return 0
    print(f"ci config — {len(projects)} project(s)")
    for proj, pcfg in projects.items():
        print(f"  {proj:<12} {pcfg.get('host')} · {pcfg.get('interval')}s · "
              f"build: {_clip(pcfg.get('build') or '(none)', 56)} · "
              f"deploy: {_clip(pcfg.get('deploy') or '(none)', 40)}")
    print("next: ygg ci config --project <name> for the full recipe")
    return 0

def cmd_tune(a):
    project = a.project or "yggterm"
    cfg = _load_config()
    pcfg = cfg.get("projects", {}).get(project) or _project_cfg(project)
    # ensure in cfg
    cfg.setdefault("projects", {})[project] = pcfg
    changed = []
    if a.repo:
        pcfg["repo"] = str(Path(a.repo).expanduser())
        changed.append(f"repo={pcfg['repo']}")
    if a.build is not None:
        pcfg["build"] = a.build
        changed.append(f"build={a.build[:50]}")
    if a.deploy is not None:
        pcfg["deploy"] = a.deploy
        changed.append(f"deploy={a.deploy[:50]}")
    if a.interval is not None:
        pcfg["interval"] = int(a.interval)
        changed.append(f"interval={pcfg['interval']}")
    if a.host:
        pcfg["host"] = a.host
        changed.append(f"host={a.host}")
    if a.remote:
        pcfg["remote"] = a.remote
        changed.append(f"remote={a.remote}")
    if a.gates is not None:
        pcfg["gates"] = a.gates
        changed.append(f"gates={a.gates}")
    if a.push is not None:
        pcfg["push"] = (a.push == "true")
        changed.append(f"push={pcfg['push']}")
    if a.push_remote:
        pcfg["push_remote"] = a.push_remote
        changed.append(f"push_remote={a.push_remote}")
    if a.build_timeout is not None:
        pcfg["build_timeout_secs"] = int(a.build_timeout)
        changed.append(f"build_timeout_secs={pcfg['build_timeout_secs']}")
    if a.gate_timeout is not None:
        pcfg["gate_timeout_secs"] = int(a.gate_timeout)
        changed.append(f"gate_timeout_secs={pcfg['gate_timeout_secs']}")
    if a.deploy_timeout is not None:
        pcfg["deploy_timeout_secs"] = int(a.deploy_timeout)
        changed.append(f"deploy_timeout_secs={pcfg['deploy_timeout_secs']}")
    if a.step_heartbeat is not None:
        pcfg["step_heartbeat_secs"] = int(a.step_heartbeat)
        changed.append(f"step_heartbeat_secs={pcfg['step_heartbeat_secs']}")
    _save_config(cfg)
    log(f"tuned {project}: {', '.join(changed) or 'no change'}")
    # verify
    cfg2 = _load_config()
    if cfg2.get("projects", {}).get(project) != pcfg:
        log("⛔ tune did not read back")
        return 1
    wire = _cache_wire_probe(pcfg.get("host") or CI_HOST)
    if wire.get("wrapper") is False or wire.get("binary") is False:
        log(f"⚠ compile-cache wire incomplete on host '{pcfg.get('host') or CI_HOST}' "
            f"(wrapper={wire.get('wrapper')}, binary={wire.get('binary')}) — builds there run uncached, "
            f"or fail hard under drivers that need the wrapper; wire per docs/spec-ygg-ci.md §2.1")
    return 0

# ─── status ──────────────────────────────────────────────────────────────────

def cmd_status(a):
    global _LOG_STREAM
    # --json keeps stdout for the machine plane: disarm_state()'s expiry log
    # (and any other diagnostic) rides stderr, never before the JSON. (F2)
    _LOG_STREAM = sys.stderr if a.json else None
    subs = load_subs(project=a.project)
    alive = watcher_alive()
    dis = disarm_state()
    hold = hold_state()
    hb = None
    if HEARTBEAT.exists():
        try:
            hb = json.loads(HEARTBEAT.read_text())
        except Exception:
            hb = None
    # last build
    last = None
    if BUILDS.exists():
        candidates = sorted(BUILDS.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for p in candidates[:5]:
            if a.project and a.project not in p.name:
                continue
            try:
                last = json.loads(p.read_text())
                break
            except Exception:
                continue
    info = {
        "host": this_host(),
        "ci_host": CI_HOST,
        "watcher_alive": alive,
        "watcher_scope": _current_watcher_scope() if alive is True else {"kind": "unknown" if alive is None else "absent"},
        "heartbeat": hb,
        "subscribed": len(subs),
        "disarmed": dis,
        "hold": hold,
        "last_build": last,
        "pidfile": str(PIDFILE) if PIDFILE.exists() else None,
        "log": str(LOGPATH),
    }
    if a.json:
        print(json.dumps(info, indent=2))
        return 0
    print("ygg-ci — fleet single build plane")
    print(f"  host: {this_host()} (this seat) · ci host: {CI_HOST}")
    if alive is None:
        print("  watcher: identity UNKNOWN — automatic spawning is held")
    elif alive:
        up = _age_of((hb or {}).get("started_ts"))
        pid = (hb or {}).get("pid") or "?"
        print(f"  watcher: alive (pid {pid}" + (f", up {up}" if up != "?" else "") + ")")
        scope = info["watcher_scope"]
        print("  watcher scope: " + ("all subscribed projects" if scope["kind"] == "global"
                                      else "project " + str(scope.get("project")) if scope["kind"] == "project" else "UNKNOWN"))
    else:
        print("  watcher: not running — spawned again on the next subscribe/tick")
    if hb:
        print(f"  heartbeat: {_time_ago(hb.get('ts'))} · log quiet "
              f"{_age_of(hb.get('last_log_write_ts'))}")
    print(f"  subscriptions: {len(subs)}" + (f" (filtered to {a.project})" if a.project else ""))
    if dis:
        print(f"  ⛔ DISARMED — {hold_remaining(dis)}"
              + (f" — {dis.get('note')}" if dis.get("note") else ""))
    if hold:
        reason = hold.get("reason") or hold.get("note")
        print(f"  ⏸ HOLD — {hold_remaining(hold)}" + (f" — {reason}" if reason else ""))
    quar_shown = False
    for proj, qmap in sorted(_quarantine_load().items()):
        if a.project and proj != a.project:
            continue
        for ln in _quarantine_lines(qmap):
            if not quar_shown:
                print("  quarantined lanes:")
                quar_shown = True
            print(f"  [{proj}] {ln[2:].lstrip()}")
    if last:
        print(f"  last build: {_build_line(last)}")
        for ln in _conflict_lines(last.get("conflicts")):
            print(ln)
    else:
        print("  last build: none yet — the first tick with dirty subs lands one")
    print(f"  log: {LOGPATH}")
    hints = []
    if dis:
        hints.append("ygg ci arm to re-arm")
    if hold:
        hints.append("ygg ci hold --clear to resume")
    if not alive:
        hints.append("ygg ci subscribe --lane lane/<topic> to spawn the watcher")
    if last and last.get("status") in _BAD_STATUSES:
        hints.append("ygg ci why — triage the failing build")
    if not hints:
        hints.append("ygg ci events --since 1h · ygg ci tick --dry-run")
    print("  next: " + " · ".join(hints))
    return 0

# ─── disarm / arm / hold ─────────────────────────────────────────────────────

def cmd_disarm(a):
    hours = None if a.forever else float(a.hours or DISARM_HOURS)
    rec = {
        "since": time.time(),
        "until": 0 if hours is None else time.time() + hours * 3600,
        "hours": hours,
        "note": a.note,
        "by": own_uuid() or "shell",
        "host": this_host(),
    }
    DISARMFILE.parent.mkdir(parents=True, exist_ok=True)
    DISARMFILE.write_text(json.dumps(rec, indent=1))
    back = disarm_state()
    span = "until re-armed by hand" if hours is None else f"for {hours:g}h"
    log(f"⛔ ci DISARMED {span} on {this_host()} — nobody will be built. Reason: {a.note or 'none'}")
    return 0 if back else 1

def cmd_arm(a):
    d = disarm_state()
    if not d:
        log(f"ci already armed on {this_host()}")
        return 0
    DISARMFILE.unlink(missing_ok=True)
    log(f"⭐ ci ARMED on {this_host()} — was disarmed ({d.get('note') or 'no reason'})")
    return 0 if not disarm_state() else 1

def _parse_until(spec, now):
    spec = spec.strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([dhm])", spec, re.I)
    if m:
        n, unit = float(m.group(1)), m.group(2).lower()
        return now + n * {"d":86400,"h":3600,"m":60}[unit]
    for fmt in ("%Y-%m-%dT%H:%M","%Y-%m-%d %H:%M","%Y-%m-%dT%H:%M:%S"):
        try:
            return time.mktime(time.strptime(spec, fmt))
        except ValueError:
            pass
    raise ValueError(f"cannot read --until {spec!r}: use 5d / 36h / 90m or 2026-08-19T09:00")

def cmd_hold(a):
    now = time.time()
    cur = hold_state()
    if a.clear:
        if not cur:
            log("no hold in force")
            return 0
        HOLDFILE.unlink(missing_ok=True)
        log("⭐ hold CLEARED — builds resume next tick")
        return 0
    if a.forever:
        rec = {"since": (cur or {}).get("since", now), "until": now+10*365*86400, "indefinite": True, "reason": a.reason or a.note or "hold indefinite", "by": own_uuid() or this_host()}
        HOLDFILE.parent.mkdir(parents=True, exist_ok=True)
        HOLDFILE.write_text(json.dumps(rec, indent=1))
        log(f"⏸ HOLD ARMED — INDEFINITE reason: {rec['reason']}")
        return 0
    if not a.until:
        if not cur:
            log("no hold in force — ci is free to build")
            return 0
        print(f"⏸ hold {hold_remaining(cur)} reason={cur.get('reason')}")
        return 0
    until = _parse_until(a.until, now)
    if until <= now:
        log(f"⛔ refusing: {a.until} is in the past")
        return 2
    rec = {"since": (cur or {}).get("since", now), "until": until, "reason": a.reason or a.note or "hold by hand", "by": own_uuid() or this_host()}
    HOLDFILE.parent.mkdir(parents=True, exist_ok=True)
    HOLDFILE.write_text(json.dumps(rec, indent=1))
    log(f"⏸ HOLD ARMED until {time.strftime('%Y-%m-%d %H:%M', time.localtime(until))} reason: {rec['reason']}")
    return 0

# ─── tick — one integration build per project ────────────────────────────────

def _scratch_dir(project, ts):
    # ⛔ OBSOLETE IN V2: the CI integrates IN the main checkout — no worktrees
    # of any project (owner directive 2026-09-03). Kept only so old build
    # records still resolve; the v2 tick never calls this.
    base = Path.home() / ".yggterm/scratchpad/ci" / project
    base.mkdir(parents=True, exist_ok=True)
    return base / f"integ-{ts}"

# ─── v2: talking events, quarantine, build-in-main ──────────────────────────

EVENTS = CI_STATE / "events.jsonl"
QUARANTINE = CI_STATE / "quarantine.json"
# ⛔ A quarantined tip used to be stuck until a NEW tip replaced it: an
# innocent lane that rode a failed set (the gate failed on a SIBLING lane's
# content) was quarantined at its tip AND recorded in the failure's `lanes`,
# so it was never dirty again — the train silently lost it and origin/main
# went green without it (measured 2026-09-10 22:33, lane/integration/agy;
# recovery was a hand-made empty commit). The fix is two-sided: quarantine
# entries EXPIRE (bounded self-probe — a guilty lane re-fails alone and
# re-quarantines, an innocent lane lands on its first expired probe), and
# `_dirty_subs` baselines on the last CONSUMED record (a failed tick consumed
# nothing). Verdicts (gemini-3.8-flash HIGH via agy, 2026-09-10): fail fast
# at K=1 for multi-lane sets — never repeat a doomed union on a timer faster
# than this; text-scraped gate attribution rejected (a merge commit carries
# every prior lane — blame by diff is false blame).
DEFAULT_QUARANTINE_TTL_SECS = 900
NON_CONSUMED_STATUSES = {"build-failed", "push-failed"}
BOARD_THROTTLE = CI_STATE / "board-throttle.json"
BOARD = "infra/ci"

# Event kinds that are always worth a board post (agents mine failures);
# success kinds are throttled to one digest per hour per project.
BOARD_FAILURE_KINDS = {
    "merge_refused", "build_failed", "gate_failed", "lane_quarantined",
    "ci_blocked_dirty_main", "ci_refused_diverged", "push_failed",
    "deploy_failed", "ci_refused_not_main",
}

def _emit_event(project, kind, dry=False, **fields):
    """THE TALKING PLANE: every state transition lands here.

    Appends to events.jsonl (machine plane — read with `ygg-ci events`) and,
    for kinds an agent must notice, posts to the msgGraph board so a row that
    never polls still sees the CI's state (the msgGraph door is always open;
    failures are exactly what another campaign's decisions depend on).
    """
    event_id = "ci-" + uuid.uuid4().hex[:12]
    rec = {
        "event_id": event_id,
        "at": int(time.time()),
        "project": project,
        "kind": kind,
        "host": this_host(),
    }
    rec.update(fields)
    try:
        CI_STATE.mkdir(parents=True, exist_ok=True)
        with EVENTS.open("a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except Exception as e:
        log(f"⚠ event write failed: {e}")
    if dry:
        return event_id
    if kind in BOARD_FAILURE_KINDS:
        _board_post(project, kind, rec)
    return event_id

def _board_post(project, kind, rec):
    try:
        thr = {}
        if BOARD_THROTTLE.exists():
            thr = json.loads(BOARD_THROTTLE.read_text())
        now = time.time()
        # failure dedupe: identical kind+project re-posts at most hourly so a
        # persistently red lane does not flood the board.
        key = f"{project}:{kind}:{rec.get('lane') or rec.get('sha') or ''}"
        if now - thr.get(key, 0) < 3600:
            return
        thr[key] = now
        # hourly digest cap on success kinds (built_and_pushed)
        if kind == "built_and_pushed":
            skey = f"{project}:built_and_pushed"
            if now - thr.get(skey, 0) < 3600:
                return
            thr[skey] = now
        BOARD_THROTTLE.write_text(json.dumps(thr))
        body = json.dumps({k: v for k, v in rec.items() if k not in ("event_id", "at", "host")},
                          default=str)[:900]
        _run(["msgboard", "post", BOARD, "--kind", "note", "--harness", "opencode",
              "--from-row", "ygg-ci", "--ttl-days", "14",
              "--body", f"[{kind}] {body}"], timeout=30)
    except Exception as e:
        log(f"⚠ board post failed: {e}")

def _quarantine_entry(entry, now, ttl_secs):
    """Normalize a quarantine entry to {tip, expires}; legacy values are plain
    tip strings and inherit a fresh TTL (they are exactly the stuck ones)."""
    if isinstance(entry, dict):
        return {"tip": entry.get("tip"), "expires": float(entry.get("expires") or 0)}
    return {"tip": entry, "expires": now + ttl_secs}


def _quarantine_expiry_verdict(lane, qentry, tip, now, probes_left):
    """[11.97] residual — the expiry probe is LANE-shaped, ONE per tick.

    Measured live 2026-10-03 14:17 (the [11.97] live-proof experiment): when a
    guilty and an innocent lane were quarantined by the SAME failed union and
    both TTLs popped in the same tick, both re-merged into the SAME union, the
    gate failed identically, and both were re-quarantined — an unchanged
    innocent lane could never land while its unchanged co-failer stayed
    subscribed: the TTL had turned the old permanent bystander deadlock into a
    900 s retry loop of the same doomed union. The fix is the named direction:
    at most ONE expired quarantine re-enters a tick's merge union, so an
    innocent lands SOLO and a guilty re-quarantines ALONE. Deferred lanes keep
    their (past) expiry — the next tick admits the next one in the loop's
    FIFO-by-tip order, and a guilty re-quarantine's fresh TTL sends it to the
    back naturally. No cursor to persist, no lane to starve.

    Returns (verdict, reason): verdict is "rearm" (new tip), "hold"
    (unexpired), "defer" (expired but this tick's one probe is spent), or
    "probe" (expired and admitted — the caller must decrement its budget)."""
    if qentry.get("tip") != tip:
        return "rearm", None
    if qentry.get("expires", 0) >= now:
        return "hold", None
    if probes_left <= 0:
        return "defer", "quarantine_expiry_deferred"
    return "probe", None


def _quarantine_load():
    try:
        return json.loads(QUARANTINE.read_text())
    except Exception:
        return {}

def _quarantine_save(q):
    CI_STATE.mkdir(parents=True, exist_ok=True)
    QUARANTINE.write_text(json.dumps(q))

def _hygiene_gate(project, pcfg, repo, main_branch):
    """THE MAIN-CHECKOUT IS THE BUILD FLOOR — it must be integration-ready.

    Blocks on anything that a merge/build would trip over (staged, modified,
    unmerged, deleted files) and on a checkout that is not the main branch.
    Untracked files (??) are tolerated: scratch and logs live in trees git
    ignores, and an untracked file cannot conflict with a merge.
    """
    st = _run(["git", "status", "--porcelain"], cwd=str(repo), timeout=30)
    if st.returncode != 0:
        _emit_event(project, "ci_blocked_dirty_main", detail=f"git status failed: {st.stderr[:300]}")
        return {"blocked": True, "why": "git status failed"}
    hard = [l for l in st.stdout.splitlines() if l.strip() and not l.startswith("??")]
    if hard:
        _emit_event(project, "ci_blocked_dirty_main", dirty=hard[:12])
        return {"blocked": True,
                "why": f"main checkout has {len(hard)} non-untracked change(s): {hard[0][:80]}"}
    br = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(repo), timeout=30)
    branch = (br.stdout or "").strip()
    if branch != main_branch:
        _emit_event(project, "ci_refused_not_main", branch=branch)
        return {"blocked": True, "why": f"checked out branch is {branch!r}, not {main_branch!r}"}
    return {"blocked": False}

def _with_project_lease(project, operation, dry=False):
    pcfg = dict(_project_cfg(project))
    repo = Path(pcfg["repo"]).expanduser().resolve()
    if not repo.is_dir():
        return {"status": "no-repo", "why": "configured integration repository unavailable"}
    common = _run(["git", "rev-parse", "--git-common-dir"], cwd=str(repo), timeout=30)
    if common.returncode or not common.stdout.strip():
        return {"status": "blocked", "why": "Git integration lease identity unavailable"}
    directory = Path(common.stdout.strip())
    if not directory.is_absolute():
        directory = repo / directory
    lock_path = directory.resolve() / "ygg-ci-integration.lock"
    # The repository, rather than the project label, owns the lease. A manual
    # tick and the watcher (or two project aliases) must never merge/reset
    # the same Git state while another pass is still building it.
    try:
        descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        return {"status": "blocked", "why": "integration lease unavailable: " + type(exc).__name__}
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "busy", "why": "another integration owns this Git repository"}
        pcfg["repo"] = str(repo)
        return operation(project, dry=dry, pcfg=pcfg)
    finally:
        os.close(descriptor)


def _do_tick_project(project, dry=False):
    return _with_project_lease(project, _do_tick_project_locked, dry=dry)


def _verify_project_locked(project, dry=False, *, pcfg):
    repo = Path(pcfg["repo"])
    if this_host() != pcfg.get("host", CI_HOST):
        return {"status": "blocked", "why": "verification requires the configured CI host"}
    hygiene = _hygiene_gate(project, pcfg, repo, pcfg.get("main_branch", "main"))
    if hygiene.get("blocked"):
        return {"status": "blocked", "why": hygiene["why"]}
    source = git_rev(repo, "HEAD")
    checks = []
    build = (pcfg.get("build") or "").strip()
    commands = ([("build", build)] if build else []) + [
        ("gate:" + Path(g).name, g) for g in (pcfg.get("gates") or "").split()]
    if not commands:
        return {"status": "unconfigured", "why": "no verification recipe configured"}
    for name, command in commands:
        result = _run(command, cwd=str(repo), shell=True,
                      timeout=int(pcfg.get("build_timeout_secs" if name == "build" else "gate_timeout_secs",
                                           DEFAULT_BUILD_TIMEOUT_SECS if name == "build" else DEFAULT_GATE_TIMEOUT_SECS)),
                      label=f"verify {project} {name}",
                      heartbeat_secs=int(pcfg.get("step_heartbeat_secs", DEFAULT_STEP_HEARTBEAT_SECS)))
        checks.append({"name": name, "exit": result.returncode})
        if result.returncode:
            break
    current = git_rev(repo, "HEAD")
    state = _run(["git", "status", "--porcelain"], cwd=str(repo), timeout=30)
    tracked_dirt = any(line.strip() and not line.startswith("??") for line in (state.stdout or "").splitlines())
    stable = bool(source) and current == source and state.returncode == 0 and not tracked_dirt
    report = {"schema_version": 1, "kind": "verification", "project": project,
              "sha": source, "at": int(time.time()), "checks": checks,
              "status": "verified" if stable and all(c["exit"] == 0 for c in checks) else "verification-failed",
              "subject_stable": stable, "pushed": False, "deploy_attempted": False}
    directory = CI_STATE / "verifications"
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {**report, "status": "verification-held",
                "why": "receipt directory unavailable: " + type(exc).__name__,
                "receipt_publication": "not-created"}
    safe_project = re.sub(r"[^A-Za-z0-9_.-]", "_", project)
    receipt = directory / f"{safe_project}--{ts_stamp()}--{source[:12] if source else 'unknown'}--{uuid.uuid4().hex}.json"
    report["receipt"] = str(receipt)
    try:
        with receipt.open("x") as handle:
            json.dump(report, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError as exc:
        return {**report, "status": "verification-held",
                "why": "receipt durability unconfirmed: " + type(exc).__name__,
                "receipt_publication": "may-exist"}
    _emit_event(project, "verification_passed" if report["status"] == "verified" else "verification_failed",
                sha=source, receipt=str(receipt))
    return report


def cmd_verify(a):
    global _LOG_STREAM
    _LOG_STREAM = sys.stderr if a.json else None
    result = {"schema_version": 1, "kind": "verification",
              **_with_project_lease(a.project, _verify_project_locked)}
    if a.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"verification {a.project}: {result['status']}")
        if result.get("sha"):
            print("  source: " + result["sha"])
        for check in result.get("checks", []):
            print(f"  {check['name']}: exit {check['exit']}")
        print("  " + result.get("receipt", result.get("why", "")))
    return 0 if result["status"] == "verified" else 3 if result["status"] in ("busy", "blocked", "no-repo", "unconfigured", "verification-held") else 1


def _do_tick_project_locked(project, dry=False, *, pcfg):
    repo = Path(pcfg["repo"]).expanduser()
    upstream = pcfg.get("push_remote", pcfg.get("remote", "origin"))
    main_branch = pcfg.get("main_branch", "main")
    build_cmd = (pcfg.get("build", "") or "").strip()
    deploy_cmd = (pcfg.get("deploy", "") or "").strip()
    gates = [g for g in (pcfg.get("gates", "") or "").split() if g]
    do_push = pcfg.get("push", True)

    # host gate (warning only — the fleet may move the ci host deliberately)
    if this_host() != pcfg.get("host", CI_HOST):
        log(f"⚠ tick {project} on {this_host()} but ci host is {pcfg.get('host', CI_HOST)} — building anyway (tune --host)")

    dis = disarm_state()
    if dis:
        log(f"⏸ tick {project}: DISARMED — skipping")
        return {"status": "disarmed"}
    hold = hold_state()
    if hold:
        log(f"⏸ tick {project}: HELD — skipping ({hold.get('reason')})")
        return {"status": "held", "hold": hold}
    subs = load_subs(project=project)
    if not subs:
        log(f"tick {project}: no subscriptions — nothing to do")
        return {"status": "no-subs"}
    if not repo.exists() or not ((repo / ".git").exists() or (repo / ".git").is_file()):
        _emit_event(project, "ci_blocked_dirty_main", dry=dry, detail=f"repo {repo} missing or not git")
        return {"status": "no-repo"}

    # ⛔ THE MAIN-CHECKOUT HYGIENE GATE. The CI integrates IN main — a dirty
    # floor (a crashed merge, staged files, a foreign branch checked out)
    # would corrupt the integration. Loud event; an agent clears it.
    hy = _hygiene_gate(project, pcfg, repo, main_branch)
    if hy.get("blocked"):
        log(f"⛔ tick {project}: BLOCKED — {hy['why']}")
        return {"status": "blocked", "why": hy["why"]}

    git_fetch(repo, upstream)
    upstream_main = git_rev(repo, f"{upstream}/{main_branch}")
    local_main = git_rev(repo, "HEAD")
    if not upstream_main:
        _emit_event(project, "push_failed", dry=dry, detail=f"cannot resolve {upstream}/{main_branch}")
        return {"status": "no-main"}

    # ALIGN: local behind → fast-forward; diverged → refuse (a human call).
    if upstream_main != local_main:
        if git_is_ancestor(repo, local_main, upstream_main):
            r = _run(["git", "merge", "--ff-only", f"{upstream}/{main_branch}"], cwd=str(repo), timeout=120)
            if r.returncode != 0:
                _emit_event(project, "ci_refused_diverged", dry=dry, detail=r.stderr[:400])
                return {"status": "ff-failed", "stderr": r.stderr[:400]}
            local_main = git_rev(repo, "HEAD")
            log(f"  fast-forwarded local {main_branch} to {upstream_main[:12]}")
        elif not git_is_ancestor(repo, upstream_main, local_main):
            _emit_event(project, "ci_refused_diverged", local=local_main, upstream=upstream_main)
            log(f"⛔ tick {project}: local {main_branch} DIVERGED from upstream — refusing (local {local_main[:12]} vs upstream {upstream_main[:12]})")
            return {"status": "refused-diverged"}

    # ── MAIN-MOVED TRIGGER (dream ACK-180c05f734; measured 2026-09-13): an
    # external main push (a seat landing directly, a hotfix, a human) moves
    # HEAD without any sub going dirty, and the ticks answered "nothing new"
    # forever — the commit sat unbuilt and undeployed until it was hand-built.
    # The baseline is the last ATTEMPT, failed ones included: a sha already
    # tried must not rebuild-loop a red main, while a failed sub-integration
    # resetting to bare main re-arms the bare-main build (build-the-REST).
    # A project with no subscriptions is still not under the plane's watch.
    last_attempt = _last_build(project, consumed_only=False)
    main_moved = bool(last_attempt and last_attempt.get("sha"))         and local_main != last_attempt["sha"]
    # [11.230] SWEEP: consume subs whose lane branch is gone from origin and
    # whose enlist tip is already in main — BEFORE the dirty check. The
    # clean-skip path ("subs but none dirty — skipping") never reaches the
    # merge loop where the same arm lives, so without this sweep a
    # branch-deleted sub sits unconsumed forever while every tick reports
    # "none dirty" (measured live 2026-10-05 13:03-13:08 after the arm above
    # landed — the sub survived its own fix's first ticks).
    swept = _sweep_branch_deleted_subs(project, pcfg, subs, repo, local_main)
    if not subs:
        log(f"tick {project}: all subs consumed by the [11.230] sweep — nothing to do")
        return {"status": "clean", "swept": swept, "last": (last_attempt or {}).get("id")}
    dirty, last = _dirty_subs(project, pcfg, subs)
    if not dirty and last and upstream_main == local_main and not main_moved:
        log(f"tick {project}: {len(subs)} subs but none dirty since {last.get('id')} — skipping")
        return {"status": "clean", "last": last.get("id")}
    if dry:
        for s in subs:
            mark = "dirty" if s in dirty else "clean"
            tip = git_rev(repo, f"{upstream}/{s['lane']}") or s.get("tip_at_enlist") or "?"
            log(f"  DRY {s['lane']} [{mark}] tip={tip[:12]}")
        return {"status": "dry", "subs": len(subs), "dirty": len(dirty)}

    pre_tick = local_main
    merged, conflicts = [], []
    quar = _quarantine_load().get(project, {})
    quar_changed = False

    # FIFO by push time, not subscription-file order: alphabetical order let
    # lane a/ always merge (and win conflicts) ahead of lane z/ regardless of
    # who actually moved first (consult 2026-09-10 D4).
    def _tip_ts(s):
        r = _run(["git", "log", "-1", "--format=%ct", f"{pcfg.get('remote', 'origin')}/{s['lane']}"],
                 cwd=str(repo), timeout=30)
        try:
            return int((r.stdout or "0").strip() or 0)
        except ValueError:
            return 0
    subs = sorted(subs, key=_tip_ts)
    ttl_secs = int(pcfg.get("quarantine_ttl_secs", DEFAULT_QUARANTINE_TTL_SECS))
    now = time.time()
    quar = {lane: _quarantine_entry(e, now, ttl_secs) for lane, e in quar.items()}
    # [11.97] residual: at most ONE expired quarantine probes per tick.
    expired_probes_left = 1
    for s in subs:
        lane = s["lane"]
        remote_ref = f"{pcfg.get('remote','origin')}/{lane}"
        tip = git_rev(repo, remote_ref)
        if not tip:
            # [11.230] A sub whose lane branch was DELETED (the worktree law's
            # post-merge cleanup) is not a merge conflict — it is a consumed
            # or abandoned lane. The old arm booked "no-remote-branch" as a
            # conflict forever: every tick reported merged=0 conflicts=N while
            # real lanes sat behind the wedge (measured 2026-10-05, five stale
            # subs, 25 min). Fall back to the enlist tip's ancestry.
            enlist_tip = (s.get("tip_at_enlist") or "").strip()
            if enlist_tip and git_is_ancestor(repo, enlist_tip, local_main):
                log(f"  skip {lane}: branch deleted, enlist tip {enlist_tip[:12]} IS in main — consumed (merged, possibly under a rebase)")
                merged.append({"lane": lane, "tip": enlist_tip, "already_in_main": True, "branch_deleted": True})
                continue
            if enlist_tip:
                log(f"  ⛔ drop sub {lane}: branch deleted AND enlist tip {enlist_tip[:12]} NOT in main — an abandoned lane, not a retryable merge")
                conflicts.append({"lane": lane, "tip": enlist_tip, "reason": "branch-deleted-abandoned", "drop_sub": True})
                continue
            conflicts.append({"lane": lane, "reason": "no-remote-branch"})
            continue
        if git_is_ancestor(repo, tip, local_main):
            log(f"  skip {lane}: already in main ({tip[:12]})")
            merged.append({"lane": lane, "tip": tip, "already_in_main": True})
            continue
        qentry = quar.get(lane)
        if qentry is not None:
            verdict, reason = _quarantine_expiry_verdict(lane, qentry, tip, time.time(), expired_probes_left)
            if verdict == "rearm":
                # a new tip re-arms the lane (the standing rule)
                quar.pop(lane, None)
                quar_changed = True
            elif verdict == "probe":
                # the quarantine expired: probe this tip again. A guilty lane
                # re-fails and re-quarantines with a fresh TTL; an innocent
                # bystander lands here without a hand-made commit. ONE expiry
                # probe per tick ([11.97] residual — see the helper): a
                # co-expired sibling is deferred, never re-unioned.
                expired_probes_left -= 1
                quar.pop(lane, None)
                quar_changed = True
                log(f"  ⏳ quarantine expired for {lane} ({tip[:12]}) — probing again (solo this tick)")
            elif verdict == "defer":
                log(f"  ⏳ defer {lane}: quarantine is expired but this tick's one expiry probe is spent — its solo turn comes on a later tick")
                conflicts.append({"lane": lane, "tip": tip, "reason": reason})
                continue
            else:
                log(f"  ⏳ skip {lane}: quarantined until {time.strftime('%H:%M:%S', time.localtime(qentry['expires']))} (this tip failed a build) — new tip or expiry re-arms it")
                conflicts.append({"lane": lane, "tip": tip, "reason": "quarantined"})
                continue
        r = _run(["git", "merge", "--no-ff", "--no-edit", remote_ref], cwd=str(repo), timeout=120)
        if r.returncode == 0:
            log(f"  merged {lane} {tip[:12]}")
            merged.append({"lane": lane, "tip": tip})
            if lane in quar:
                quar.pop(lane, None); quar_changed = True
        else:
            _run(["git", "merge", "--abort"], cwd=str(repo), timeout=30)
            log(f"  ⛔ conflict merging {lane} — excluded: {r.stderr[:400]}")
            conflicts.append({"lane": lane, "tip": tip, "reason": "conflict", "stderr": r.stderr[:600]})
            _emit_event(project, "merge_refused", lane=lane, tip=tip, stderr=r.stderr[:500])
    _consume_expired_conflicts(project, conflicts)

    if quar_changed:
        q = _quarantine_load(); q[project] = quar; _quarantine_save(q)

    viable = [m for m in merged if not m.get("already_in_main")]
    integrated_local = local_main != upstream_main  # local validation is not publication
    if not viable and not integrated_local and not main_moved and not (conflicts and last is None):
        log(f"tick {project}: nothing new to integrate (merged={len(merged)} conflicts={len(conflicts)})")
        return {"status": "clean", "merged": len(merged), "conflicts": len(conflicts)}

    # ── BUILD, IN MAIN. This is the owner's ordering: the build gates the push. ──
    integ_sha = git_rev(repo, "HEAD")
    build_ok = True
    build_log = ""
    # Always run the configured checks. A docs-only follow-up must not reuse a
    # failed attempt as its "built" baseline; Markdown may also be runtime data.
    docs_scope = False
    hb_secs = int(pcfg.get("step_heartbeat_secs", DEFAULT_STEP_HEARTBEAT_SECS))
    build_to = int(pcfg.get("build_timeout_secs", DEFAULT_BUILD_TIMEOUT_SECS))
    gate_to = int(pcfg.get("gate_timeout_secs", DEFAULT_GATE_TIMEOUT_SECS))
    cc = None
    if build_cmd:
        log(f"  building {project} IN {repo} ({main_branch}@{integ_sha[:12]}, budget {build_to}s): {build_cmd}")
        cc_pre = _sccache_stats()
        r = _run(build_cmd, cwd=str(repo), timeout=build_to, shell=True, label=f"build {project}", heartbeat_secs=hb_secs)
        cc = _cache_verdict(cc_pre, _sccache_stats(), (r.stdout or "") + (r.stderr or ""))
        if cc.get("verdict") == "bypassed":
            _emit_event(project, "cache_bypassed", sha=integ_sha,
                        requests=cc.get("requests"), hits=cc.get("hits"), misses=cc.get("misses"),
                        wire=cc.get("wire"))
            log("  ⚠ sccache BYPASSED — rustc compiled with the wrapper/binary wire absent (docs/spec-ygg-ci.md §4; [11.240])")
        elif cc.get("verdict") == "non-cacheable":
            _emit_event(project, "cache_noncacheable", sha=integ_sha,
                        requests=cc.get("requests"), hits=cc.get("hits"), misses=cc.get("misses"))
            log("  ◦ sccache non-cacheable — compiles ran but none were cacheable calls (crate-type/incremental ledger; docs/spec-ygg-ci.md §4; [11.240])")
        if getattr(r, "overrun", None):
            _emit_event(project, "build_step_overrun", sha=integ_sha, budget_secs=r.overrun["budget"], pid=r.overrun["pid"])
        build_log = (r.stdout or "")[-4000:] + (r.stderr or "")[-4000:]
        build_ok = (r.returncode == 0)
        log("  build ok" if build_ok else f"  ⛔ build FAILED: {build_log[-1200:]}")
    else:
        log("  no build command — treating as ok")

    gate_ok = build_ok
    for g in gates:
        if not build_ok:
            break
        r = _run(g, cwd=str(repo), timeout=gate_to, shell=True, label=f"gate {Path(g).name}", heartbeat_secs=hb_secs)
        if getattr(r, "overrun", None):
            _emit_event(project, "gate_step_overrun", gate=g, budget_secs=r.overrun["budget"], pid=r.overrun["pid"])
        if r.returncode != 0:
            gate_ok = False
            build_log = (r.stdout or "")[-2000:] + (r.stderr or "")[-2000:]
            log(f"  ⛔ gate FAILED: {g}: {build_log[-800:]}")

    pushed = False
    push_err = ""
    if build_ok and gate_ok:
        if do_push:
            log(f"  pushing {main_branch} → {upstream} ({integ_sha[:12]})")
            r = _run(["git", "push", upstream, main_branch], cwd=str(repo), timeout=600)
            pushed = (r.returncode == 0)
            push_err = (r.stderr or "")[-1200:]
            if pushed:
                # [11.227] PUSH READ-BACK: rc=0 is a CLAIM, not a landing
                # (measured 2026-10-03: "pushed=True" logged while origin
                # never received the merge and the fleet ran the built bits).
                # ls-remote must answer the pushed sha or this is a failure.
                rr = _run(["git", "ls-remote", upstream, main_branch], cwd=str(repo), timeout=120)
                remote_tip = (rr.stdout or "").split()[0] if (rr.returncode == 0 and (rr.stdout or "").strip()) else None
                if remote_tip != integ_sha:
                    pushed = False
                    push_err = f"push read-back mismatch: ls-remote says {remote_tip}, pushed {integ_sha}"
                    log(f"  ⛔ {push_err}")
            if not pushed:
                log(f"  ⛔ push FAILED: {push_err}")
                # ⛔ A FAILED PUSH MEANS UPSTREAM MOVED DURING OUR BUILD. The
                # local merge commit can never fast-forward (it is not an
                # ancestor of the new upstream tip), so leaving it in place
                # wedges every future tick behind `refused-diverged` —
                # measured 2026-09-04 00:50. Reset to the pre-tick state: the
                # lanes stay subscribed and re-merge onto the NEWER upstream
                # on the next tick. This arm must never fire for a
                # privacy-guard refusal (those fail closed and repeat, which
                # is correct — the guard's message rides the event).
                # [11.227] MONOTONIC MAIN: a reset may never move main
                # backward past what origin holds (a second watcher's push
                # included) — if origin moved beyond our pre_tick knowledge,
                # skip the reset and let the next tick re-derive from origin.
                git_fetch(repo, upstream)
                rr2 = _run(["git", "ls-remote", upstream, main_branch], cwd=str(repo), timeout=120)
                origin_tip = (rr2.stdout or "").split()[0] if (rr2.returncode == 0 and (rr2.stdout or "").strip()) else pre_tick
                if origin_tip != pre_tick and not git_is_ancestor(repo, origin_tip, pre_tick):
                    log(f"  ⛔ monotonic-main: origin moved to {origin_tip[:12]} — reset to {pre_tick[:12]} SKIPPED")
                    reset = type("R", (), {"returncode": 1})()
                else:
                    reset = _run(["git", "reset", "--hard", pre_tick], cwd=str(repo), timeout=120)
                _emit_event(project, "push_failed", sha=integ_sha, upstream=upstream,
                            reset_to=pre_tick if reset.returncode == 0 else None,
                            stderr=push_err[-500:])
        else:
            pushed = None  # push disabled for this repo
    else:
        # ⛔ BUILD/GATE FAILED: main goes back to exactly what upstream (and the
        # fleet) had. The failing lanes are quarantined at this tip so the next
        # tick builds the REST instead of looping red; a new tip re-arms them.
        r = _run(["git", "reset", "--hard", pre_tick], cwd=str(repo), timeout=120)
        log(f"  ⛔ integration failed — main reset to {pre_tick[:12]} ({r.returncode})")
        q = _quarantine_load(); qp = q.setdefault(project, {})
        failed_lanes = [m["lane"] for m in viable]
        expires = time.time() + ttl_secs
        for lane in failed_lanes:
            tip = next((m["tip"] for m in viable if m["lane"] == lane), None)
            if tip: qp[lane] = {"tip": tip, "expires": expires}
        q[project] = qp; _quarantine_save(q)
        kind = "build_failed" if not build_ok else "gate_failed"
        _emit_event(project, kind, lanes=failed_lanes, reset_to=pre_tick,
                    log_tail=build_log[-900:])
        # A failed validation consumes no queued obligation. "Already in
        # local main" can be an unpublished or previously failed integration.
        rec = {
            "id": f"{project}--{ts_stamp()}--{integ_sha[:12] if integ_sha else 'no-sha'}--failed",
            "project": project, "at": int(time.time()), "host": this_host(),
            "main": pre_tick, "sha": integ_sha, "lanes": merged, "conflicts": conflicts,
            "build": build_cmd, "build_ok": build_ok,
        "build_skipped": ("docs-scope" if docs_scope else None),
        "docs_scope_paths": scope_paths[:24] if docs_scope else [], "status": "build-failed",
            "reset_to": pre_tick, "quarantined": failed_lanes, "sccache": cc,
        }
        BUILDS.mkdir(parents=True, exist_ok=True)
        (BUILDS / f"{rec['id']}.json").write_text(json.dumps(rec, indent=2))
        return rec

    # ── DEPLOY — only after the push landed upstream (hosts must never run
    # commits that upstream does not have; that split is what the downgrade
    # guard spent 3.2.4x fighting). ──
    deploy_ok = None
    if pushed is not False:
        if deploy_cmd:
            log(f"  deploying {project}: {deploy_cmd}")
            r = _run(deploy_cmd, cwd=str(repo),
                     timeout=int(pcfg.get("deploy_timeout_secs", DEFAULT_DEPLOY_TIMEOUT_SECS)),
                     shell=True, label=f"deploy {project}", heartbeat_secs=hb_secs)
            if getattr(r, "overrun", None):
                _emit_event(project, "deploy_step_overrun", sha=integ_sha, budget_secs=r.overrun["budget"], pid=r.overrun["pid"])
            deploy_ok = (r.returncode == 0)
            if not deploy_ok:
                log(f"  ⛔ deploy FAILED: {(r.stderr or r.stdout or '')[-1200:]}")
                _emit_event(project, "deploy_failed", sha=integ_sha,
                            log_tail=((r.stderr or "") + (r.stdout or ""))[-600:])
        if pushed:
            _emit_event(project, "built_and_pushed", sha=integ_sha, upstream=upstream,
                        lanes=[m["lane"] for m in viable], deploy_ok=deploy_ok)
    status = "built" if build_ok else "build-failed"
    if pushed is True: status = "pushed"
    elif pushed is False: status = "push-failed"
    if deploy_ok is True: status = "deployed"
    elif deploy_ok is False: status = "deploy-failed"
    for m in merged:
        if m.get("already_in_main"):
            p = _sub_path(project, m["lane"])
            if p.exists(): p.unlink(missing_ok=True)
            log(f"  auto-unsubscribed {m['lane']} (already in main)")
    # ── RESTORE BUILD-INDUCED DIRT (the Cargo.lock loop, dream
    # ACK-3b75d1a48f). A build or deploy that rewrites tracked files
    # (Cargo.lock via a drifted adjacent path dep) must not leave the
    # integration floor dirty, or the hygiene gate blocks EVERY later tick
    # behind "non-untracked change(s)" — measured 2026-09-12: one repository
    # built+pushed green, then every following tick sat BLOCKED on
    # ` M Cargo.lock` until an agent hand-restored it. The failed paths
    # already reset --hard to pre_tick; the success path leaked. This must
    # run AFTER the deploy (a deploy that builds in this tree can re-dirty
    # it) and is the last thing that touches the tree before the record.
    # The work is safely upstream by now — restore tracked churn to HEAD.
    st = _run(["git", "status", "--porcelain"], cwd=str(repo), timeout=30)
    dirt = [l[3:] for l in (st.stdout or "").splitlines()
            if l.strip() and not l.startswith(("??", "R", "!")) and len(l) > 3]
    if dirt:
        _run(["git", "checkout", "--"] + dirt, cwd=str(repo), timeout=60)
        log(f"  restored build dirt in {repo}: {', '.join(dirt[:8])}"
            + ("…" if len(dirt) > 8 else ""))
        _emit_event(project, "ci_restored_build_dirt", files=dirt[:12])

    rec = {
        "id": f"{project}--{ts_stamp()}--{integ_sha[:12] if integ_sha else 'no-sha'}",
        "project": project, "at": int(time.time()), "host": this_host(),
        "main": pre_tick, "sha": integ_sha, "lanes": merged, "conflicts": conflicts, "swept": swept,
        "subs": len(subs), "build": build_cmd, "build_ok": build_ok,
        "build_ran": bool(build_cmd), "gates_ok": gate_ok,
        "gates": gates, "deploy": deploy_cmd, "deploy_ok": deploy_ok,
        "pushed": pushed, "upstream": upstream, "status": status, "sccache": cc,
    }
    BUILDS.mkdir(parents=True, exist_ok=True)
    (BUILDS / f"{rec['id']}.json").write_text(json.dumps(rec, indent=2))
    log(f"tick {project} -> {status} sha={integ_sha[:12]} merged={len(merged)} conflicts={len(conflicts)} pushed={pushed}")
    return rec

def ts_stamp():
    return time.strftime("%Y%m%d-%H%M%S")

def _last_build(project, consumed_only=False):
    if not BUILDS.exists():
        return None
    cands = sorted(BUILDS.glob(f"{project}--*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in cands:
        try:
            rec = json.loads(p.read_text())
        except Exception:
            continue
        # A failed tick consumed nothing: its lanes must not baseline the
        # dirty check, or an unchanged lane that rode a failed set is never
        # dirty again (the silent lane-drop of 2026-09-10 22:33).
        if consumed_only and rec.get("status") in NON_CONSUMED_STATUSES:
            continue
        return rec
    return None

def _dirty_subs(project, pcfg, subs):
    """which subs have moved since the last CONSUMED build, or are new.
    Returns dirty list. A failed tick (build-failed/push-failed) consumed
    nothing, so its lanes stay dirty and re-integrate on the next tick."""
    repo = Path(pcfg["repo"]).expanduser()
    last = _last_build(project, consumed_only=True)
    last_map = {}
    if last and last.get("lanes"):
        for l in last["lanes"]:
            last_map[l["lane"]] = l.get("tip")
    dirty = []
    if repo.exists():
        git_fetch(repo, pcfg.get("remote","origin"))
    for s in subs:
        lane = s["lane"]
        remote_ref = f"{pcfg.get('remote','origin')}/{lane}"
        cur_tip = git_rev(repo, remote_ref) if repo.exists() else s.get("tip_at_enlist")
        if cur_tip is None and s.get("tip_at_enlist") is None:
            dirty.append(s)
            continue
        if lane not in last_map:
            dirty.append(s)
        elif cur_tip and last_map[lane] != cur_tip:
            dirty.append(s)
    return dirty, last

def _tick_human_summary(project, r):
    """Operator-facing summary under the tick's own log lines — statuses in
    words, lanes named, next verb offered. Skipped when stdout IS the log
    (the watcher) so ci.log does not fill with rendering chrome."""
    if _stdout_is_the_log():
        return
    r = r or {}
    st = r.get("status") or "?"
    print(f"──── tick {project} → {_status_icon(st)} {st} "
          + "─" * max(2, 44 - len(project) - len(st)))
    if st == "busy":
        print("  another integration owns this Git repository; no build attempted")
        print(f"  next: retry ygg ci tick --project {project} after the current pass")
        return
    swept = r.get("swept") or []
    if swept:
        bits = ", ".join(f"{s.get('lane')} ({(s.get('disposition') or '?').replace('-', ' ')})"
                         for s in swept[:6])
        print(f"  swept from subscriptions: {bits}")
    if st == "dry":
        print(f"  rehearsal only — {r.get('subs', 0)} sub(s), "
              f"{r.get('dirty', 0)} dirty; per-lane marks above; nothing was "
              f"merged, built or pushed")
        print(f"  next: ygg ci tick --project {project} to run the real integration")
        return
    if st in ("disarmed", "held"):
        print("  nothing integrated — the build plane is standing down")
        print("  next: " + ("ygg ci arm" if st == "disarmed" else "ygg ci hold --clear"))
        return
    if st == "no-subs":
        print(f"  next: ygg ci subscribe --lane lane/<topic> --project {project}")
        return
    if st == "no-repo":
        print(f"  next: ygg ci tune --project {project} --repo <path>")
        return
    if st in ("blocked", "no-main", "refused-diverged", "ff-failed"):
        if r.get("why"):
            print(f"  {_clip(r['why'], 140)}")
        print("  next: ygg ci why — clear the main checkout / divergence by hand")
        return
    if st == "build-failed":
        lanes = r.get("quarantined") or []
        if lanes:
            print(f"  quarantined: {', '.join(lanes)} (fresh TTL — the next tick builds the rest)")
        if r.get("reset_to"):
            print(f"  reset target {str(r['reset_to'])[:12]} — inspect events and current main for the reset result")
        print("  next: ygg ci why — triage the failing lanes")
        return
    lanes = r.get("lanes") or []
    fresh = [m for m in lanes if not m.get("already_in_main")]
    if fresh:
        print(f"  merged: {_lane_names(fresh)}")
    elif lanes:
        print("  no new tips — every lane is already in main")
    # the clean early-return carries conflicts as a COUNT, the full record as
    # a LIST — only a list renders as lines (F1: int is not iterable).
    conflicts = r.get("conflicts")
    if isinstance(conflicts, list):
        for ln in _conflict_lines(conflicts):
            print(ln)
    if r.get("sha"):
        print(f"  integrated sha {str(r['sha'])[:12]}")
    pushed = r.get("pushed")
    if pushed is True:
        print(f"  pushed to {r.get('upstream') or 'upstream'}")
    elif pushed is False:
        print("  ⛔ push FAILED — inspect current main and events for the reset result")
    elif "pushed" in r and pushed is None:
        print("  push disabled for this project (tune --push true to enable)")
    dep = r.get("deploy_ok")
    if dep is True:
        print("  deploy recipe passed — verify target state")
    elif dep is False:
        print("  ⛔ deploy FAILED — fleet state unverified; inspect the deployment log")
    if st == "clean":
        print(f"  nothing new to integrate (merged {r.get('merged', 0)}, "
              f"conflicts {r.get('conflicts', 0)})")
    print("  next: ygg ci events --since 1h to watch outcomes")

def cmd_tick(a):
    global _LOG_STREAM
    # --json keeps stdout for the machine plane; the tick's own log lines are
    # diagnostics and ride stderr (they would otherwise precede the JSON and
    # break every parser).
    _LOG_STREAM = sys.stderr if a.json else None
    bad = {"build-failed","push-failed","deploy-failed","no-main","no-repo","blocked","refused-diverged"}
    if not a.project:
        # tick all projects that have subs
        projects = set(s["project"] for s in load_subs())
        if not projects:
            projects = {"yggterm"}
        results = {}
        for proj in sorted(projects):
            r = _do_tick_project(proj, dry=bool(a.dry_run))
            results[proj] = r
            # after each project, heartbeat
            try:
                _write_heartbeat()
            except Exception:
                pass
        if a.json:
            print(json.dumps(results, indent=2))
        else:
            for proj in sorted(results):
                _tick_human_summary(proj, results[proj])
        if any(v.get("status") in bad for v in results.values()):
            return 1
        return 3 if any(v.get("status") == "busy" for v in results.values()) else 0
    else:
        r = _do_tick_project(a.project, dry=bool(a.dry_run))
        if a.json:
            print(json.dumps(r, indent=2))
        else:
            _tick_human_summary(a.project, r)
        return 1 if r.get("status") in bad else 3 if r.get("status") == "busy" else 0

def cmd_events(a):
    """Read the CI's talking plane: every state transition, newest last."""
    since = None
    if a.since:
        import re as _re
        m = _re.match(r"^(\d+)([smh])$", a.since.strip())
        secs = {"s": 1, "m": 60, "h": 3600}[m.group(2)] * int(m.group(1)) if m else 1800
        since = time.time() - secs
    matched = []
    if EVENTS.exists():
        for line in EVENTS.read_text().splitlines():
            try:
                e = json.loads(line)
            except Exception:
                continue
            if a.project and e.get("project") != a.project:
                continue
            if a.kind and e.get("kind") != a.kind:
                continue
            if since and e.get("at", 0) < since:
                continue
            matched.append(e)
    if a.json:
        print(json.dumps(matched[-a.tail:], indent=2))
        return 0
    if not EVENTS.exists():
        print("no events yet — the watcher emits on its first transition")
        print("next: ygg ci tick --dry-run to inspect the current state")
        return 0
    shown = matched[-a.tail:]
    if not shown:
        filters = ", ".join(x for x in (f"project={a.project}" if a.project else "",
                                        f"kind={a.kind}" if a.kind else "",
                                        f"window {a.since}" if a.since else "") if x)
        print(f"no events match the filters ({filters or 'none'})")
        print("next: widen with --since 24h, or drop --project/--kind")
        return 0
    print(f"ci events — showing {len(shown)} of {len(matched)} matching"
          + (f", {a.since} window" if a.since else "") + " (newest last)")
    for e in shown:
        print(f"  {_event_line(e)}")
    print(f"— full records in events.jsonl; failures also post to msgboard {BOARD}")
    print("next: ygg ci why to triage the latest failure · ygg ci events --json for machine output")
    return 0

def cmd_why(a):
    """Plain-language state + the next action. The LLM-facing status."""
    project = a.project or "yggterm"
    pcfg = _project_cfg(project)
    repo = Path(pcfg["repo"]).expanduser()
    alive = watcher_alive()
    print(f"project {project}")
    print(f"  repo: {repo}")
    print(f"  ci host: {pcfg.get('host')} · watcher: "
          f"{'UNKNOWN' if alive is None else 'ALIVE' if alive else 'DOWN (ensure_watcher spawns on next subscribe/tick)'}")
    dis = disarm_state(); hold = hold_state()
    if dis:
        print(f"  ⛔ DISARMED — {hold_remaining(dis)}"
              + (f" — {dis.get('note')}" if dis.get("note") else ""))
        print("     next: ygg ci arm to re-arm builds")
    if hold:
        reason = hold.get("reason") or hold.get("note")
        print(f"  ⏸ HELD — {hold_remaining(hold)}" + (f" — {reason}" if reason else ""))
        print("     next: ygg ci hold --clear to resume builds")
    if not repo.exists():
        print(f"  next: fix the repo path (tune --repo)")
        return 2
    st = _run(["git", "status", "--porcelain"], cwd=str(repo), timeout=30)
    hard = [l for l in (st.stdout or "").splitlines() if l.strip() and not l.startswith("??")]
    if hard:
        print(f"  ⛔ main checkout DIRTY ({len(hard)}): {hard[0][:100]}")
        print("     next: resolve or stash in the main checkout — the CI refuses to integrate on a dirty floor")
        return 2
    br = (_run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(repo), timeout=30).stdout or "").strip()
    print(f"  main checkout: branch {br}, clean")
    quar = _quarantine_load().get(project, {})
    if quar:
        print(f"  quarantined ({len(quar)}) — a failed tip waits here; a new tip or the expiry re-arms it:")
        for ln in _quarantine_lines(quar):
            print(ln)
    last = _last_build(project)
    if last:
        print(f"  last build: {_build_line(last)}")
        for ln in _conflict_lines(last.get("conflicts")):
            print(ln)
        if last.get("status") in ("build-failed",):
            print("     next: the failing lanes are quarantined; fix their build or land a corrected tip")
    if EVENTS.exists():
        recent = [l for l in EVENTS.read_text().splitlines()[-40:]]
        fails = [l for l in recent if '"kind":' in l and any(k in l for k in BOARD_FAILURE_KINDS)]
        if fails:
            try:
                lastf = json.loads(fails[-1])
            except Exception:
                lastf = None
            if lastf:
                print(f"  last failure: {_event_line(lastf)}")
    print("  verbs: events (history) · tick --dry-run (rehearse) · tune --gates/--push (config)")
    return 0

def cmd_watch(a):
    project = a.project  # None = all
    interval = int(a.interval or DEFAULT_INTERVAL)
    # respect project tune interval if single project
    if project:
        pcfg = _project_cfg(project)
        interval = int(a.interval or pcfg.get("interval", DEFAULT_INTERVAL))
    global _WATCH_STARTED_TS
    _WATCH_STARTED_TS = time.time()
    CI_STATE.mkdir(parents=True, exist_ok=True)
    # pidfile
    PIDFILE.write_text(f"{os.getpid()} {time.time()}\n")
    # handle TERM
    def _term(signum, frame):
        log(f"watch received {signum} — exiting, removing pidfile")
        try:
            PIDFILE.unlink(missing_ok=True)
        except Exception:
            pass
        sys.exit(0)
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    log(f"⭐ ci watcher started on {this_host()} interval={interval}s project={project or 'all'} pid={os.getpid()}")
    try:
        while True:
            _write_heartbeat()
            try:
                cmd_tick(argparse.Namespace(project=project, dry_run=False, json=False))
            except Exception as e:
                log(f"tick error: {e}")
            _write_heartbeat()
            # sleep interval (not burning)
            for _ in range(interval):
                time.sleep(1)
                # allow interval retune without restart: re-read config
                if project:
                    try:
                        pcfg = _project_cfg(project)
                        new_interval = int(pcfg.get("interval", interval))
                        if new_interval != interval:
                            log(f"interval retuned {interval}s -> {new_interval}s (project {project})")
                            interval = new_interval
                            break
                    except Exception:
                        pass
    finally:
        try:
            PIDFILE.unlink(missing_ok=True)
        except Exception:
            pass

# ─── main ────────────────────────────────────────────────────────────────────

def main():
    p = argparse.ArgumentParser(prog="ygg-ci.py", description="fleet single-build plane — subscribe lanes, one build, one deploy")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("subscribe", help="enroll a lane branch in the next build")
    s.add_argument("--lane", required=True, help="branch name, e.g. lane/foo/bar")
    s.add_argument("--project", default="yggterm", help="project name (default yggterm)")
    s.add_argument("--repo", help="repo path override")
    s.add_argument("--want", default="next", choices=["next","always"], help="want next build or always")
    s.add_argument("--by", help="who (uuid)")

    s = sub.add_parser("unsubscribe", help="remove a lane from the build")
    s.add_argument("--lane", required=True)
    s.add_argument("--project", default="yggterm")

    s = sub.add_parser("list", help="list subscriptions")
    s.add_argument("--project", help="filter project")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("config", help="show project config")
    s.add_argument("--project", help="project")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("tune", help="tune how a project builds")
    s.add_argument("--project", default="yggterm")
    s.add_argument("--repo", help="repo path")
    s.add_argument("--build", help="build command (shell)")
    s.add_argument("--deploy", help="deploy command (shell, empty to disable)")
    s.add_argument("--interval", type=int, help="watch interval seconds")
    s.add_argument("--host", help="ci host (default: the configured primary host)")
    s.add_argument("--remote", help="git remote name")
    s.add_argument("--gates", help="space-separated gate scripts run after the build, before the push (e.g. 'scripts/check-privacy.sh')")
    s.add_argument("--push", choices=["true", "false"], help="push main to the upstream after a green build (default true)")
    s.add_argument("--push-remote", help="remote to push the integration to (default: the fetch remote)")
    s.add_argument("--build-timeout", type=int, help="step watchdog budget for the build step, seconds (default 3600)")
    s.add_argument("--gate-timeout", type=int, help="step watchdog budget per gate, seconds (default 900)")
    s.add_argument("--deploy-timeout", type=int, help="step watchdog budget for the deploy step, seconds (default 3600)")
    s.add_argument("--step-heartbeat", type=int, help="ci.log heartbeat interval while a named step runs, seconds (default 120, 0 disables)")

    s = sub.add_parser("cache", help="per-host compile-cache health + recent build verdicts (spec-ygg-ci.md §4)")
    s.add_argument("--host", help="comma-separated hosts (default: every fleet host)")
    s.add_argument("--tail", type=int, default=10, help="last N build records to digest (default 10)")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("status", help="is watcher alive, subs, last build")
    s.add_argument("--json", action="store_true")
    s.add_argument("--project", help="filter project for subs/last build")

    s = sub.add_parser("events", help="the CI's talking plane — every state transition (merge refused, build done, pushed…)")
    s.add_argument("--project", help="filter project")
    s.add_argument("--kind", help="filter event kind")
    s.add_argument("--since", help="30m / 2h / 1d window (default 30m)")
    s.add_argument("--tail", type=int, default=40, help="last N events to print (default 40)")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("why", help="plain-language current state + the next action (agent-facing)")
    s.add_argument("--project", help="project")

    s = sub.add_parser("tick", help="one integration pass over all subs")
    s.add_argument("--project", help="single project or all if omitted")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("watch", help="the loop — let subscribe spawn it")
    s.add_argument("--interval", type=int, default=None)
    s.add_argument("--project", help="watch single project")

    s = sub.add_parser("verify", help="rerun configured checks on current clean main without merging, pushing or deploying")
    s.add_argument("--project", required=True, help="configured project to verify")
    s.add_argument("--json", action="store_true")

    s = sub.add_parser("disarm", help="stand ci down without dismantling it")
    s.add_argument("--hours", type=float, help="hours to stay down (default 4)")
    s.add_argument("--forever", action="store_true")
    s.add_argument("--note", help="why")

    s = sub.add_parser("arm", help="re-arm after disarm")

    s = sub.add_parser("hold", help="fleet-wide build hold (red main)")
    s.add_argument("--until", help="2h / 30m / 2026-08-30T10:00 or --forever")
    s.add_argument("--forever", action="store_true")
    s.add_argument("--clear", action="store_true")
    s.add_argument("--reason", help="why")
    s.add_argument("--note", help="alias for --reason")

    a = p.parse_args()
    # route
    if a.cmd == "subscribe":
        sys.exit(cmd_subscribe(a))
    elif a.cmd == "unsubscribe":
        sys.exit(cmd_unsubscribe(a))
    elif a.cmd == "list":
        sys.exit(cmd_list(a))
    elif a.cmd == "config":
        sys.exit(cmd_config(a))
    elif a.cmd == "tune":
        sys.exit(cmd_tune(a))
    elif a.cmd == "cache":
        sys.exit(cmd_cache(a))
    elif a.cmd == "status":
        sys.exit(cmd_status(a))
    elif a.cmd == "tick":
        sys.exit(cmd_tick(a))
    elif a.cmd == "verify":
        sys.exit(cmd_verify(a))
    elif a.cmd == "events":
        sys.exit(cmd_events(a))
    elif a.cmd == "why":
        sys.exit(cmd_why(a))
    elif a.cmd == "watch":
        sys.exit(cmd_watch(a))
    elif a.cmd == "disarm":
        sys.exit(cmd_disarm(a))
    elif a.cmd == "arm":
        sys.exit(cmd_arm(a))
    elif a.cmd == "hold":
        sys.exit(cmd_hold(a))
    else:
        p.print_help()
        sys.exit(2)

if __name__ == "__main__":
    main()
