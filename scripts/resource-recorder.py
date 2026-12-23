#!/usr/bin/env python3
"""Continuous resource recorder — the black box for "why is this machine hot?".

⛔ WHY THIS IS AN EXTERNAL OBSERVER AND NOT MORE APP TELEMETRY.
`crates/yggterm-core/src/render_probe.rs` already samples every role every 60 s
and it faithfully recorded a 22-hour CPU regression that nobody noticed, because
nothing read the file and nothing alarmed on it. Building a second in-app
sampler would repeat that mistake. This process lives OUTSIDE the app, so it
keeps recording across GUI restarts, daemon swaps and crashes — which is
precisely when the interesting samples happen — and it writes to a queryable
store rather than an append-only log nobody opens.

WHAT IT RECORDS, and why each column is here rather than an easier one:

- **CPU as delta jiffies between consecutive samples, split user/kernel.**
  Never `ps %CPU`, which is an average over the process's whole LIFETIME and has
  misled this campaign more than once. The user/kernel split halves the search on
  sight: kernel-dominant means syscalls, user-dominant means compute.
- **`rss_kb` AND `swap_kb`.** RSS alone undercounts badly once the machine
  swaps; the number that has to fit in the machine is the sum.
- **`threads` and `fds`.** The idle-cost regression on this fleet is a
  population of *cheap* objects — the heap stops growing while CPU keeps
  climbing — so a count is the signal and bytes are not.
- **`webkit_datastore_threads` / `receive_queue_threads`.** The one confirmed
  instance of that shape: 11 and 13 on an aged GUI, 1 and 2 on a fresh one. This
  is the growth counter the campaign is actually hunting, recorded by name so a
  successor does not have to rediscover it.
- **`zombie_children`.** Dead children a process never waited for. They cost no
  CPU and next to no memory, so every other column here stays flat while one
  daemon collects tens of thousands of them and everything else that lists
  processes slows down.
- **Temperatures.** The owner's report is "the fan is running", and that is the
  symptom the whole mandate exists to answer. A CPU number that never touches
  heat cannot be checked against what he actually experiences.

RETENTION: a byte budget, not a time budget (default 10 GB). Time-based pruning
throws away the long baseline that makes a regression visible in the first
place; when the cap is hit this deletes the OLDEST samples and reclaims with an
incremental vacuum.

USAGE
  resource-recorder.py run [--interval 10] [--db PATH] [--max-gb 10]
  resource-recorder.py status [--db PATH]
  resource-recorder.py zombies          # who holds dead children, right now

Run it detached; it is a plain process with no service dependency:
  setsid nohup scripts/resource-recorder.py run >/dev/null 2>&1 &
"""

import argparse
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

DEFAULT_DB = Path.home() / ".yggterm" / "resource-metrics.db"
# Everything whose cost this campaign is accountable for, plus the desktop
# neighbours that share the CPU with it — a burner outside the list would
# otherwise read as "unexplained machine load".
TRACKED = re.compile(
    r"yggterm|WebKit|ychrome|helium|kwin|plasma|easyeffects|pulse|pipewire|tailscaled|Xwayland",
    re.I,
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
  ts_ms INTEGER NOT NULL,
  pid INTEGER NOT NULL,
  comm TEXT NOT NULL,
  role TEXT NOT NULL,
  age_s INTEGER,
  cpu_user_pct REAL,      -- % of ONE core over the interval, not a lifetime average
  cpu_kernel_pct REAL,
  rss_kb INTEGER,
  swap_kb INTEGER,
  threads INTEGER,
  fds INTEGER,
  webkit_datastore_threads INTEGER,
  receive_queue_threads INTEGER,
  zombie_children INTEGER   -- NULL in rows recorded before this was counted
);
CREATE INDEX IF NOT EXISTS samples_ts ON samples(ts_ms);
CREATE INDEX IF NOT EXISTS samples_role_ts ON samples(role, ts_ms);

CREATE TABLE IF NOT EXISTS system (
  ts_ms INTEGER PRIMARY KEY,
  load1 REAL,
  mem_used_mb INTEGER,
  mem_total_mb INTEGER,
  swap_used_mb INTEGER,
  temp_max_c REAL,
  temp_alarm INTEGER
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""
# The columns are named so that a column added later does not stop a recorder
# that is already running: a bare VALUES list has to match the table exactly.
INSERT_SAMPLE = """INSERT INTO samples (
  ts_ms, pid, comm, role, age_s, cpu_user_pct, cpu_kernel_pct, rss_kb, swap_kb,
  threads, fds, webkit_datastore_threads, receive_queue_threads, zombie_children
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""


def classify(comm, cmdline):
    """Role, not just comm. `comm` truncates at 15 chars and several distinct
    processes collapse onto the same string there, which is how a daemon and a
    GUI end up looking like one population.

    ⛔ AND THE TRUNCATION MUST BE MATCHED EXPLICITLY, not just tolerated.
    `/proc/<pid>/cmdline` reads back EMPTY whenever the process is mid-exec or
    being reaped, and under load that happens often enough to matter. When it
    does, the only evidence left is `comm` — which the kernel has already cut to
    "WebKitWebProces" (no trailing 's'). Matching the full spelling then falls
    through to the generic branch and invents a SECOND role for the same
    process. Caught live: `web_content` at 20.5% sitting beside a phantom
    `webkitwebproces` at 14.3%, i.e. a third of the web process's cost filed
    under a name nobody would think to add up.
    """
    # ⛔ KEY ON `comm`, WHICH IS THE EXECUTABLE, NOT ON THE COMMAND LINE.
    # Every agent row is launched by an `ssh … $HOME/.yggterm/bin/yggterm server
    # remote resume-cc …` wrapper, so a dozen ssh and bash processes carry the
    # GUI's path in their cmdline. Matching that filed them all as "gui": 71
    # samples across 30 rounds for a role with exactly one process, the extras
    # being near-idle wrappers that dragged the GUI's mean DOWN. An instrument
    # that understates the thing it was built to watch is worse than none.
    # `comm` is the kernel's name for what is actually executing; it cannot be
    # spoofed by an argument. It is truncated to 15 chars, hence the short
    # spellings.
    if comm.startswith("WebKitWebProces"):
        return "web_content"
    if comm.startswith("WebKitNetworkPr"):
        return "web_network"
    if comm.startswith("yggterm-headles"):
        return "daemon"
    if comm == "yggterm":
        return "gui"
    if comm.startswith("ychrome"):
        return "ychrome"
    return comm.lower()


def parse_stat(line):
    """(comm, the fields after it) from one /proc/<pid>/stat line.

    comm can contain spaces and parens; everything after the LAST ')' is
    positional. Splitting on whitespace from the left gets this wrong for any
    process whose name has a space in it. Field N of proc(5) is index N-3 here.
    """
    rparen = line.rindex(")")
    return line[line.index("(") + 1 : rparen], line[rparen + 2 :].split()


def process_table(proc="/proc"):
    """{pid: (comm, fields)} from ONE read per process.

    Every question about the table is asked of the same walk. On a host with
    tens of thousands of entries the walk is the cost, and that is exactly the
    host this recorder has to keep running on.
    """
    table = {}
    for entry in os.scandir(proc):
        if not entry.name.isdigit():
            continue
        try:
            with open(f"{proc}/{entry.name}/stat") as f:
                table[int(entry.name)] = parse_stat(f.read())
        except (OSError, ValueError):
            continue  # it exited mid-walk
    return table


def is_uncollected_corpse(fields):
    """Whether this is a dead process that nobody has waited for.

    `Z` alone does not say so: a process whose first thread has exited while the
    others run on reads `Z` too, and it is alive. Its thread count tells the two
    apart.
    """
    return fields[0] == "Z" and int(fields[17]) <= 1


def zombie_census(table):
    """{parent pid: dead children it never waited for}. A parent that holds
    none is absent."""
    held = {}
    for _comm, fields in table.values():
        if is_uncollected_corpse(fields):
            held[int(fields[1])] = held.get(int(fields[1]), 0) + 1
    return held


def read_mem(pid):
    rss = swap = 0
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    rss = int(line.split()[1])
                elif line.startswith("VmSwap:"):
                    swap = int(line.split()[1])
    except Exception:
        pass
    return rss, swap


def thread_census(pid):
    """Total threads plus the two named populations that grow per EVENT — the
    shape this campaign established is the leak (an idle app grows neither)."""
    total = ds = rq = 0
    try:
        tasks = os.listdir(f"/proc/{pid}/task")
    except Exception:
        return 0, 0, 0
    total = len(tasks)
    for t in tasks:
        try:
            with open(f"/proc/{pid}/task/{t}/comm") as f:
                name = f.read().strip()
        except Exception:
            continue
        # The thread name is truncated to 15 chars by the kernel, so
        # "WebsiteDataStore" arrives as "ebsiteDataStore" — matching the full
        # spelling silently counts zero forever.
        if "ebsiteDataStore" in name:
            ds += 1
        elif "ReceiveQueue" in name:
            rq += 1
    return total, ds, rq


def fd_count(pid):
    try:
        return len(os.listdir(f"/proc/{pid}/fd"))
    except Exception:
        return 0


def cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\0", b" ").decode("utf8", "replace")[:400]
    except Exception:
        return ""


def temps():
    hi, alarm = 0.0, 0
    base = Path("/sys/class/hwmon")
    if not base.exists():
        return hi, alarm
    for hw in base.glob("hwmon*"):
        for inp in hw.glob("temp*_input"):
            try:
                v = int(inp.read_text().strip()) / 1000.0
            except Exception:
                continue
            hi = max(hi, v)
            crit = inp.with_name(inp.name.replace("_input", "_max"))
            try:
                if crit.exists() and v >= int(crit.read_text().strip()) / 1000.0:
                    alarm = 1
            except Exception:
                pass
    return hi, alarm


def sysinfo():
    load1 = float(open("/proc/loadavg").read().split()[0])
    mem = {}
    for line in open("/proc/meminfo"):
        k, v = line.split(":", 1)
        mem[k] = int(v.split()[0])
    used = (mem["MemTotal"] - mem["MemAvailable"]) // 1024
    swap_used = (mem.get("SwapTotal", 0) - mem.get("SwapFree", 0)) // 1024
    t, alarm = temps()
    return load1, used, mem["MemTotal"] // 1024, swap_used, t, alarm


def sample_columns(db):
    return {row[1] for row in db.execute("PRAGMA table_info(samples)")}


def open_db(path):
    """The recorder's own handle: creates the store, or brings an older one up
    to date. ⛔ Only `run` may call this. A recorder from before
    `zombie_children` inserts without naming its columns, so adding one under
    it ends it at its next sample, and its stderr usually goes nowhere."""
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path))
    db.executescript(SCHEMA)
    # A store from before a column existed keeps its old shape through
    # CREATE TABLE IF NOT EXISTS, and its history is the point of keeping it.
    if "zombie_children" not in sample_columns(db):
        db.execute("ALTER TABLE samples ADD COLUMN zombie_children INTEGER")
    # WAL so a reader (a successor asking "what is burning?") never blocks the
    # recorder, and the recorder never blocks the reader.
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA auto_vacuum=INCREMENTAL")
    db.commit()
    return db


def open_db_to_read(path):
    """A handle that cannot change the store, for looking at one that somebody
    else, possibly an older version of this file, is still writing."""
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def prune(db, path, max_bytes):
    """Byte-budget retention. Deleting rows alone does not shrink the file, so
    the incremental vacuum is not optional here — without it the cap is
    enforced against a number that never falls."""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return
    if size < max_bytes:
        return
    row = db.execute("SELECT MIN(ts_ms), MAX(ts_ms) FROM samples").fetchone()
    if not row or row[0] is None:
        return
    cut = row[0] + (row[1] - row[0]) // 5  # drop the oldest fifth
    db.execute("DELETE FROM samples WHERE ts_ms < ?", (cut,))
    db.execute("DELETE FROM system WHERE ts_ms < ?", (cut,))
    db.commit()
    db.execute("PRAGMA incremental_vacuum")
    db.commit()


def run(args):
    db = open_db(args.db)
    db.execute(
        "INSERT OR REPLACE INTO meta(k,v) VALUES('recorder_started_ms',?)",
        (str(int(time.time() * 1000)),),
    )
    db.commit()
    prev = {}
    clk = os.sysconf("SC_CLK_TCK")
    while True:
        t0 = time.time()
        # ONE timestamp per round, taken before the walk. Stamping each process
        # as it is read makes every row's ts unique, so "group by round" — the
        # natural way to ask what the machine was doing at an instant — silently
        # returns one row per process instead.
        now_ms = int(t0 * 1000)
        rows = []
        table = process_table()
        held = zombie_census(table)
        for pid, (comm, fields) in table.items():
            if is_uncollected_corpse(fields):
                continue  # it has no cost of its own; its parent carries the count
            cl = cmdline(pid)
            if not TRACKED.search(cl + " " + comm):
                continue
            utime, stime, starttime = int(fields[11]), int(fields[12]), int(fields[19])
            key = (pid, starttime)  # pid alone is reused; starttime disambiguates
            if key in prev:
                pu, ps_, pt = prev[key]
                dt = (now_ms - pt) / 1000.0
                if dt > 0:
                    upct = (utime - pu) / clk / dt * 100
                    kpct = (stime - ps_) / clk / dt * 100
                    rss, swap = read_mem(pid)
                    threads, ds, rq = thread_census(pid)
                    try:
                        age = int(t0 - (os.stat(f"/proc/{pid}").st_ctime))
                    except Exception:
                        age = None
                    rows.append(
                        (now_ms, pid, comm, classify(comm, cl), age, upct, kpct,
                         rss, swap, threads, fd_count(pid), ds, rq, held.get(pid, 0))
                    )
            prev[key] = (utime, stime, now_ms)
        if rows:
            db.executemany(INSERT_SAMPLE, rows)
        l1, mu, mt, su, tc, al = sysinfo()
        db.execute(
            "INSERT OR REPLACE INTO system VALUES (?,?,?,?,?,?,?)",
            (int(time.time() * 1000), l1, mu, mt, su, tc, al),
        )
        db.commit()
        prune(db, args.db, int(args.max_gb * 1024**3))
        time.sleep(max(1.0, args.interval - (time.time() - t0)))


def status(args):
    if not args.db.exists():
        print(f"no db at {args.db}")
        return 1
    db = open_db_to_read(args.db)
    columns = sample_columns(db)
    if not columns:
        print(f"no samples recorded in {args.db}")
        return 0
    # An older recorder's store has no count to show, which is not a count of 0.
    zombie_max = "MAX(zombie_children)" if "zombie_children" in columns else "NULL"
    size_mb = args.db.stat().st_size / 1024**2
    n, lo, hi = db.execute("SELECT COUNT(*), MIN(ts_ms), MAX(ts_ms) FROM samples").fetchone()
    print(f"db={args.db}  {size_mb:.1f} MB  samples={n}")
    if not n:
        return 0
    print(f"span={(hi-lo)/3600000:.1f} h  last={time.strftime('%H:%M:%S', time.localtime(hi/1000))}")
    # ⛔ `n` IS NOT DECORATION. A mean hides how many samples it stands on, so a
    # single stale or misclassified row renders as a full-blown role: one
    # leftover sample showed up here as a 14.3%-of-a-core "webkitwebproces"
    # sitting next to a 102-sample web_content, and read as a third of the cost
    # hiding under a second name. It was one row. Print the count next to every
    # mean, and distrust any role whose n is far below its neighbours'.
    rounds = db.execute(
        "SELECT COUNT(DISTINCT ts_ms) FROM samples WHERE ts_ms > ?", (hi - 300000,)
    ).fetchone()[0]
    print(f"\nlast 5 min ({rounds} rounds), by role — % of ONE core (mean over n samples):")
    for r in db.execute(
        f"""SELECT role, ROUND(AVG(cpu_user_pct),1), ROUND(AVG(cpu_kernel_pct),1),
                  ROUND(AVG(cpu_user_pct+cpu_kernel_pct),1),
                  ROUND(AVG(rss_kb)/1024.0), MAX(threads),
                  MAX(webkit_datastore_threads), MAX(receive_queue_threads),
                  COUNT(*), {zombie_max}
           FROM samples WHERE ts_ms > ? GROUP BY role
           ORDER BY 4 DESC LIMIT 10""",
        (hi - 300000,),
    ):
        flag = "  ⚠thin" if rounds and r[8] < rounds * 0.5 else ""
        print(f"  {r[0]:14s} total={r[3]:6}%  user={r[1]:6}  kern={r[2]:6}  "
              f"rss={r[4] or 0:6.0f}MB  thr={r[5]}  wds={r[6]} rq={r[7]}  "
              f"zombies={'?' if r[9] is None else r[9]}  n={r[8]}{flag}")
    s = db.execute("SELECT load1, mem_used_mb, swap_used_mb, temp_max_c, temp_alarm "
                   "FROM system ORDER BY ts_ms DESC LIMIT 1").fetchone()
    if s:
        print(f"\nsystem: load={s[0]}  mem={s[1]}MB  swap={s[2]}MB  "
              f"temp_max={s[3]}C{'  ⚠ALARM' if s[4] else ''}")
    return 0


def zombies(_args):
    """The census on its own, now, without a recorder running. Every parent is
    listed, by pid and command line: a daemon does not have to be named like
    one, and a leak in somebody else's program slows this machine just as much."""
    held = zombie_census(process_table())
    print(f"zombies={sum(held.values())}  parents={len(held)}")
    for pid, count in sorted(held.items(), key=lambda item: (-item[1], item[0])):
        print(f"  {count:7d}  pid={pid}  {cmdline(pid).strip()[:120] or '(no command line)'}")
    return 0


def self_test(_args):
    """Offline checks, plus one real corpse so the field positions are the
    kernel's and not this file's opinion."""
    import contextlib
    import io
    import subprocess
    import tempfile

    def line(pid, state, ppid, threads, comm="ssh"):
        return parse_stat(f"{pid} ({comm}) {state} {ppid} 1 1 0 -1 0 0 0 0 0 "
                          f"3 4 0 0 20 0 {threads} 0 900 0 0")

    table = {
        10: line(10, "S", 1, 8, "a (b) c"),
        11: line(11, "Z", 10, 1),
        12: line(12, "Z", 10, 1),
        13: line(13, "S", 10, 1),
        14: line(14, "Z", 10, 5),  # its first thread exited, the rest run on
    }
    assert table[10][0] == "a (b) c"
    assert zombie_census(table) == {10: 2}

    child = subprocess.Popen(["true"])
    deadline = time.time() + 10
    while zombie_census(process_table()).get(os.getpid()) != 1:
        assert time.time() < deadline, "a real uncollected child was not counted"
        time.sleep(0.05)
    child.wait()
    assert os.getpid() not in zombie_census(process_table())

    # A store from before the column, with the recorder that made it still
    # writing. Its insert names no columns, so the shape has to stay put.
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "old.db"

        def shown():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                assert status(argparse.Namespace(db=path)) == 0
            return out.getvalue()

        old = sqlite3.connect(str(path))
        assert "no samples" in shown()
        old.executescript(SCHEMA.replace(
            "receive_queue_threads INTEGER,", "receive_queue_threads INTEGER"
        ).replace("  zombie_children INTEGER   -- NULL in rows recorded before this was counted\n", ""))
        old.execute("PRAGMA journal_mode=WAL")
        old_insert = "INSERT INTO samples VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
        old_row = (1, 2, "c", "r", 0, 1.0, 1.0, 1, 0, 1, 1, 0, 0)
        old.execute(old_insert, old_row)
        old.commit()
        assert "zombies=?" in shown()
        old.execute(old_insert, old_row)  # looking at the store did not end it
        old.commit()
        old.close()

        # Starting the replacement keeps the old rows and gains the column, and
        # opening it again is not a second migration.
        for _ in range(2):
            db = open_db(path)
            assert db.execute("SELECT pid, zombie_children FROM samples").fetchall() == [(2, None)] * 2
            db.close()
        db = open_db(path)
        db.execute(INSERT_SAMPLE, old_row + (7,))
        db.commit()
        assert "zombies=7" in shown()
        # The next column somebody adds does not end this recorder either.
        db.execute("ALTER TABLE samples ADD COLUMN later INTEGER")
        db.execute(INSERT_SAMPLE, old_row + (8,))
        db.commit()
        db.close()
        assert "zombies=8" in shown()
    print("resource-recorder self-test: ok")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=["run", "status", "zombies", "self-test"])
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--interval", type=float, default=10.0)
    ap.add_argument("--max-gb", type=float, default=10.0)
    a = ap.parse_args()
    return {"run": run, "status": status, "zombies": zombies, "self-test": self_test}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main() or 0)
