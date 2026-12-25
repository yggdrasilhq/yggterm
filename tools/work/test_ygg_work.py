import json, os, socket, subprocess, sys, tempfile, threading, time, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ygg_work as w
from test_ygg_reset import FULL, Screen as FakeScreen, quick

DAY = 86400
DONE = "Report.\nSUBJECT: a /x c1c1c1c\nRESULT: DONE"


def usage(short, week, week_left_days, short_left_h=2):
    now = time.time()
    return {"primary": {"used_percent": short, "window_minutes": 300, "reset_at": now + short_left_h * 3600},
            "secondary": {"used_percent": week, "window_minutes": 10080, "reset_at": now + week_left_days * DAY}}


def pool(harness, host, account=None, cap=4, **kw):
    models = {c: ["m-" + harness, "high"] for c in w.CLASSES}
    return {"harness": harness, "host": host, "account": account, "cap": cap, "bin": harness, "models": models, **kw}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(w, "ROOT", Path(self.tmp.name))
        p.start(); self.addCleanup(p.stop)
        self.con = w.db()
        self.addCleanup(self.con.close)
        self.cfg = {"local": "a", "path": "/bin", "usage_cmd": [], "pools": {
            "claude@a": pool("claude", "a", "one"), "claude@b": pool("claude", "b", "two"),
            "codex@a": pool("codex", "a", "one"), "agy@b": pool("agy", "b", cap=2)}}
        self.usage = {"claude": {"one": usage(10, 10, 3), "two": usage(10, 10, 3)},
                      "codex": {"one": usage(10, 10, 3)}}
        acc = lambda x: {"units": [], "others": {}, "accounts": {"claude": x, "codex": "one"}}
        self.hosts = {"a": acc("one"), "b": acc("two")}
        self.spawned, self.reset_calls = [], []

    def add(self, title="t", cls="chore", priority=5, **kw):
        now = time.time()
        return self.con.execute(
            "insert into jobs(key,title,class,priority,brief,cwd,pools,hosts,state,timeout_min,created,updated)"
            " values(?,?,?,?,?,?,?,?,?,?,?,?)",
            (kw.get("key"), title, cls, priority, "do it", "/", json.dumps(kw.get("pools", [])),
             json.dumps(kw.get("hosts", [])), "queued", 60, now, now)).lastrowid

    def tick(self):
        return w.tick(self.con, self.cfg, self.usage, self.spawn, self.hosts,
                      lambda rid, name: self.reset_calls.append(name))[0]

    def spawn(self, aid, unit):
        self.spawned.append(aid)

    def job(self, i):
        return self.con.execute("select * from jobs where id=?", (i,)).fetchone()

    def finish(self, text, rc=0, session="s1"):
        a = self.con.execute("select * from attempts where state!='settled' order by id desc").fetchone()
        (w.ROOT / "logs" / (a["unit"] + ".log")).write_text(
            json.dumps({"type": "result", "result": text, "session_id": session, "usage": {"input_tokens": 5}}))
        self.con.execute("update attempts set state='exited',rc=?,ended=? where id=?", (rc, time.time(), a["id"]))
        return a


class OddLogs(Base):
    def test_a_refused_command_in_the_log_does_not_hide_the_context_size(self):
        turn = {"type": "assistant", "message": {"model": "m", "usage": {"input_tokens": 7}}}
        (w.ROOT / "logs" / "u.log").write_text("\n".join(map(json.dumps, (
            turn, {"type": "system", "subtype": "permission_denied", "message": "Refused: that would delete too much"}))))
        self.assertEqual(w.context_size("u"), 7)
        w.recall("u")

    def test_one_attempt_that_cannot_be_settled_does_not_stop_the_queue(self):
        bad = self.add("bad"); self.tick()
        self.finish(DONE)
        good = self.add("good")
        with mock.patch.object(w, "settle", side_effect=AttributeError("odd")):
            self.assertIn(good, [s[0] for s in self.tick()])
        self.assertIn("odd", self.con.execute("select detail from decisions where kind='error' and job=?", (bad,)).fetchone()[0])


class Allowance(unittest.TestCase):
    def test_width_follows_allowance_left_over_time_left(self):
        now = time.time()
        for (used, days), want in {(0, 7): (4, 9), (50, 3.5): (4, 9), (0, .7): (8, 9), (92, .1): (8, 9),
                                   (65, 3): (3, 5), (80, 3): (2, 2), (95, 5): (1, 2)}.items():
            self.assertEqual(w.allowance(4, usage(10, used, days), now, burst=8)[:2], want, (used, days))
        self.assertEqual(w.allowance(4, usage(10, 0, .7), now)[0], 4)       # no burst set: never past the cap

    def test_the_last_percents_are_used_when_the_reset_is_near(self):
        now = time.time()
        self.assertEqual(w.allowance(4, usage(10, 98, .05), now)[0], 4)
        self.assertEqual(w.allowance(4, usage(95, 10, .5), now)[0], 4)
        self.assertEqual(w.allowance(4, usage(98, 10, .5), now)[0], 0)

    def test_work_prefers_the_account_that_would_lose_more(self):
        now = time.time()
        rooms = [w.room(usage(10, *u), now) for u in ((0, .7), (30, 4), (50, 3.5), (90, 5))]
        self.assertEqual(rooms, sorted(rooms, reverse=True))
        self.assertEqual((rooms[0], rooms[-1], w.room({}, now), w.room(None, now)), (1.0, -1.0, 0.0, 0.5))

    def test_health_says_where_work_should_go(self):
        now = time.time()
        cfg = {"pools": {"a": pool("claude", "h", "near"), "b": pool("claude", "h", "low"), "c": pool("claude", "h", "gone"),
                         "d": pool("claude", "h", "unread"), "e": pool("codex", "h", "near", short_max=45), "f": pool("board", None)}}
        got = w.health(None, cfg, {"claude": {"near": usage(0, 0, .7), "low": usage(0, 90, 5), "gone": usage(0, 100, 1)},
                                   "codex": {"near": usage(0, 50, 3.5)}}, now)
        self.assertEqual([got[k]["advice"].split(":")[0] for k in ("claude near", "claude low", "claude gone", "claude unread")],
                         ["much more", "much less", "empty", "unread"])
        self.assertIn("stop at 45% of 5h", got["codex near"]["advice"])
        self.assertEqual(len(got), 5)
        cfg["pools"] = {"a": pool("claude", "h", "short")}
        got = w.health(None, cfg, {"claude": {"short": usage(100, 8, 3) | {"limit_reached": True}}}, now)
        self.assertEqual(got["claude short"]["advice"], "5h spent: back in 2.0h")

    def test_spent_or_unread_quota_takes_nothing(self):
        now = time.time()
        for u in (None, {}, {"error": "HTTP 401"}, usage(95, 60, 3), usage(10, 98, 3)):
            self.assertEqual(w.allowance(4, u, now)[0], 0, u)

    def test_a_reset_that_nobody_has_read_yet_opens_one_slot(self):
        self.assertEqual(w.allowance(4, usage(99, 10, 3, short_left_h=-1), time.time())[0], 1)


class SharedWithOwner(Base):
    def slots(self, short, age=0, **kw):
        now = time.time()
        self.cfg["pools"]["codex@a"].update({"short_max": 45, **kw})
        u = {"codex": {"one": usage(short, 10, 3) | {"read_at": now - age}}}
        c = w.capacity(self.con, self.cfg, u, now)["codex@a"]
        return c["slots"], c["why"]

    def test_work_stops_at_the_share_left_for_the_owner(self):
        self.assertEqual(self.slots(44, cap=1)[0], 1)
        got = self.slots(45, cap=1)
        self.assertEqual(got[0], 0)
        self.assertIn("work stops at 45%", got[1])

    def test_the_last_part_of_the_week_is_kept(self):
        self.cfg["pools"]["codex@a"]["week_keep"] = 20
        now = time.time()
        def got(used, days, age=0, short=5):
            u = {"codex": {"one": usage(short, used, days) | {"read_at": now - age}}}
            return w.capacity(self.con, self.cfg, u, now)["codex@a"], w.health(self.con, self.cfg, u, now)["codex one"]["advice"]
        for used, days in ((80, 3), (81, 3), (80, .05), (99, .05)):      # a near reset does not free it
            c, advice = got(used, days)
            self.assertEqual(c["slots"], 0, (used, days))
            self.assertIn("none: ", advice)
        self.assertIn("the last 20% is kept", got(80, 3)[0]["why"])
        self.assertGreater(got(79, .5)[0]["slots"], 0)
        self.assertEqual(got(60, 3.5)[0]["slots"], 2)                    # a quarter of the usable 80% left at half time
        self.assertEqual(got(5, 6, age=1300)[0]["slots"], 0)
        self.cfg["pools"]["codex@a"]["short_max"] = 45                   # both rules hold together
        self.assertEqual((got(10, 3, short=45)[0]["slots"], got(80, 3, short=5)[0]["slots"]), (0, 0))

    def test_no_start_on_an_old_or_missing_reading(self):
        self.assertEqual(self.slots(5, age=1300)[0], 0)
        self.assertEqual(self.slots(None)[0], 0)

    def test_a_stored_reading_carries_its_age(self):
        now = time.time()
        w.store_meter(self.con, "codex", "one", now - 50, usage(5, 5, 3))
        self.assertEqual(w.stored_usage(self.con, now)["codex"]["one"]["read_at"], now - 50)


class Meters(Base):
    def test_a_refused_meter_read_keeps_the_last_good_reading(self):
        now, good = time.time(), usage(10, 10, 3)
        w.metered(self.con, self.cfg, now - 1000, read=lambda c: {"claude": {"one": good}})
        for refused in ({"error": "HTTP 429", "ok": False}, None):
            got = w.metered(self.con, self.cfg, now, read=lambda c: {"claude": {"one": refused}})
            self.assertEqual(got["claude"]["one"], good | {"read_at": now - 1000})

    def test_an_old_reading_is_not_trusted_and_reads_are_spaced(self):
        now, reads = time.time(), []
        def read(cfg):
            reads.append(1); return {"claude": {"one": usage(10, 10, 3)}}
        w.metered(self.con, self.cfg, now, read=read); w.metered(self.con, self.cfg, now + 60, read=read)
        self.assertEqual(len(reads), 1)
        self.assertEqual(w.metered(self.con, self.cfg, now + 9000, read=lambda c: {}), {})


class UnusedWindow(Base):
    """An account nobody used for five hours reports 0% and no reset time."""
    def idle(self, week):
        return usage(0, week, 3) | {"primary": {"used_percent": 0.0, "window_minutes": 300, "reset_at": None}}

    def test_an_unused_window_has_room(self):
        slots, floor, why = w.allowance(4, self.idle(10), time.time())
        self.assertEqual((slots, floor), (4, 9), why)

    def test_a_spent_week_behind_an_unused_window_is_spent_not_unread(self):
        now = time.time()
        spent = self.idle(100)
        self.assertIn("spent", w.allowance(4, spent, now)[2])
        self.assertIn("one", w.metered(self.con, self.cfg, now, read=lambda c: {"claude": {"one": spent}})["claude"])
        self.assertIsNotNone(w.reset_wanted(self.con, "x", "one", {"claude": {"one": spent}}, now)[2])

    def test_use_without_a_reset_time_stays_unread(self):
        self.assertIsNone(w.window({"used_percent": 40.0, "window_minutes": 300, "reset_at": None}, time.time()))


class Placement(Base):
    def test_spreads_over_accounts_and_harnesses(self):
        even = usage(10, 39.4, 3)
        self.usage = {"claude": {"one": even, "two": even}, "codex": {"one": even}}
        for _ in range(4):
            self.add()
        self.assertEqual({n for _, n, _ in self.tick()}, set(self.cfg["pools"]))

    def test_every_slot_fills_and_no_more(self):
        for _ in range(30):
            self.add()
        self.assertEqual(len(self.tick()), 14)
        self.assertEqual(len(self.tick()), 0)

    def test_priority_first_and_low_priority_waits_when_tight(self):
        self.usage = {"claude": {"one": usage(10, 90, 3), "two": None}, "codex": {}}
        self.cfg["pools"]["agy@b"]["off"] = "test"
        low, high = self.add(priority=6), self.add(priority=1)
        self.assertEqual([j for j, _, _ in self.tick()], [high])
        self.assertEqual(self.job(low)["state"], "queued")

    def test_model_ceiling_per_account(self):
        self.cfg["pools"] = {"claude@a": pool("claude", "a", "one", model_caps={"m-claude": 1})}
        self.add(); self.add()
        self.assertEqual(len(self.tick()), 1)

    def test_host_and_pool_limits(self):
        i = self.add(hosts=["b"], pools=["claude"])
        self.assertEqual(self.tick(), [(i, "claude@b", "m-claude")])


    def test_a_failed_launch_still_holds_its_slot(self):
        self.cfg["pools"] = {"claude@a": pool("claude", "a", "one", cap=1)}
        self.add(); self.add()
        def slow(aid, unit):
            self.spawned.append(aid); raise OSError("timed out")
        self.spawn = slow
        self.tick()
        self.assertEqual(len(self.spawned), 1)

    def test_wrong_sign_in_or_silent_host_gets_nothing(self):
        self.add(pools=["claude"])
        self.hosts["a"]["accounts"]["claude"] = "someone-else"; self.hosts["b"] = None
        self.assertEqual(self.tick(), [])

    def test_sessions_outside_the_queue_use_up_width_and_the_model_ceiling(self):
        self.cfg["pools"] = {"claude@a": pool("claude", "a", "one", model_caps={"m-claude": 2})}
        self.hosts["a"]["others"] = {"claude": 1}
        self.add(); self.add()
        self.assertEqual(len(self.tick()), 1)

    def test_the_first_job_after_a_reset_runs_beside_an_outside_session(self):
        self.hosts["a"]["others"] = {"claude": 1}
        self.usage["claude"]["one"] = usage(100, 30, 3, short_left_h=-.1)
        self.assertEqual(w.capacity(self.con, self.cfg, self.usage, time.time(), self.hosts)["claude@a"]["slots"], 1)

    def test_a_spent_model_is_skipped_while_the_account_has_room(self):
        self.cfg["pools"] = {"claude@a": pool("claude", "a", "one")}
        self.cfg["pools"]["claude@a"]["models"]["hard"] = ["x-opus", "high"]
        self.usage["claude"]["one"]["seven_day_opus"] = usage(0, 99, 3)["secondary"]
        self.add(cls="hard"); i = self.add()
        self.assertEqual([j for j, _, _ in self.tick()], [i])

    def test_a_sealed_pool_takes_only_jobs_that_name_it(self):
        self.cfg["pools"] = {"opencode@b": pool("opencode", "b")}
        unnamed, named = self.add("unnamed"), self.add("named", pools=["opencode"])
        self.assertEqual([j for j, _, _ in self.tick()], [named])
        self.cfg["pools"]["opencode@b"]["open"] = True
        self.assertIn(unnamed, [j for j, _, _ in self.tick()])

    def test_a_sealed_worker_is_sent_only_its_own_brief(self):
        self.cfg["pools"] = {"opencode@b": pool("opencode", "b")}
        (w.ROOT / "COMMON.md").write_text("ZZ-SHARED-RULES")
        i = self.add(pools=["opencode"])
        self.con.execute("update jobs set findings='ZZ-REVIEWER-WORDS' where id=?", (i,))
        self.con.execute("insert into attempts(job,pool,host,model,unit,state,started,result) "
                         "values(?,?,?,?,?,?,?,?)", (i, "claude@a", "a", "m", "earlier", "settled", time.time(),
                                                     "ZZ-EARLIER-REPORT\nRESULT: PARTIAL"))
        self.tick()
        sent = max((w.ROOT / "logs").glob("*.prompt"), key=os.path.getmtime).read_text()
        self.assertIn("do it", sent)
        self.assertIn("RESULT: DONE", sent)
        self.assertNotIn("ZZ-", sent)

    def test_a_sealed_worker_gets_no_directory_and_no_network_of_the_host(self):
        script = w.command(pool("opencode", "b"), "m", "high", None)
        for wanted in ("--unshare-all", "--clearenv", "--tmpfs /home/user", "--chdir /home/user/work"):
            self.assertIn(wanted, script)
        self.assertNotIn("--share-net", script)
        self.assertNotIn(str(Path.home()), script.replace(w.GATE, ""))
        self.assertNotIn(" --bind ", script.replace(w.GATE, ""))

    def test_the_gate_opens_only_to_what_the_pool_may_reach(self):
        allowed, other = socket.create_server(("127.0.0.1", 0)), socket.create_server(("127.0.0.1", 0))
        self.addCleanup(allowed.close); self.addCleanup(other.close)

        def answer():
            client = allowed.accept()[0]
            client.recv(65536)
            client.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\nConnection: close\r\n\r\nyes")
            client.close()
        threading.Thread(target=answer, daemon=True).start()
        # The command behind both ends of the gate asks for each server through the proxy it was handed.
        ask = ("import os,socket,sys\n"
               "host, port = os.environ['HTTP_PROXY'][7:].split(':')\n"
               "for target in sys.argv[1:]:\n"
               "    s = socket.create_connection((host, int(port)), 5)\n"
               "    s.sendall(('GET http://%s/ HTTP/1.1\\r\\nHost: x\\r\\n\\r\\n' % target).encode())\n"
               "    got = b''\n"
               "    while (data := s.recv(65536)): got += data\n"
               "    print(got.split()[1].decode(), flush=True)\n")
        targets = ["127.0.0.1:%d" % s.getsockname()[1] for s in (allowed, other)]
        door = str(w.ROOT / "door")
        gate = [sys.executable, "-I", "-c", w.GATE, door]
        ran = subprocess.run(gate + [targets[0]] + gate + ["-", sys.executable, "-c", ask] + targets,
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(ran.stdout.split(), ["200", "403"], ran.stderr)
        self.assertIn("gate: refused " + targets[1], ran.stderr)

    def test_briefs_never_reach_the_argument_list(self):
        for h in ("agy", "opencode"):
            self.assertNotIn("$(cat)", w.command(pool(h, "b"), "m", "high", None))


class Crash(Base):
    """What the queue does after the machine under it went down."""
    TURN = {"type": "assistant", "session_id": "s9", "message": {"model": "m", "usage": {"input_tokens": 7},
            "content": [{"type": "tool_use", "name": "Edit", "input": {"file_path": "/w/x.py"}}]}}

    def cut(self, *lines, quiet=600):
        """The machine goes down: both units vanish, the log stops and nothing records an exit."""
        a = self.con.execute("select * from attempts where state='running'").fetchone()
        log = w.ROOT / "logs" / (a["unit"] + ".log")
        log.write_text("\n".join(map(json.dumps, lines)))
        self.con.execute("update attempts set started=? where id=?", (time.time() - 9000, a["id"]))
        os.utime(log, (time.time() - quiet,) * 2)
        return a

    def test_a_job_cut_off_with_its_machine_resumes_at_once_where_its_work_is(self):
        self.cfg["pools"] = {"claude@b": self.cfg["pools"]["claude@b"]}
        i = self.add(); self.tick(); a = self.cut(self.TURN, quiet=3600)
        self.assertEqual([s[0] for s in self.tick()], [i])
        self.assertEqual((self.job(i)["resume_session"], self.job(i)["resume_pool"]), ("s9", "claude@b"))
        self.assertEqual(self.con.execute("select host from homes where job=?", (i,)).fetchone()[0], "b")
        ended = self.con.execute("select ended from attempts where id=?", (a["id"],)).fetchone()[0]
        self.assertAlmostEqual(time.time() - ended, 3600, delta=60)
        self.assertIn("stopped before finishing", (w.ROOT / "logs" / f"ygg-work-{i}-2.prompt").read_text())

    def test_a_large_session_is_replaced_not_resumed(self):
        i = self.add(pools=["claude"]); self.tick()
        big = json.loads(json.dumps(self.TURN)); big["message"]["usage"]["input_tokens"] = w.HANDOFF + 1
        self.cut(big); self.tick()
        self.assertIsNone(self.job(i)["resume_session"])

    def test_crashes_do_not_use_up_a_job_but_one_that_always_vanishes_stops(self):
        i = self.add(pools=["claude"])
        for n in range(w.MAX_ATTEMPTS + w.CUT_FREE):
            self.assertEqual(self.job(i)["state"], "queued" if not n else "running", n)
            if not n:
                self.tick()
            self.cut(self.TURN)
            self.assertEqual(w.tries(self.con, i), max(1, n + 1 - w.CUT_FREE) if n < w.CUT_FREE else n + 1 - w.CUT_FREE)
            self.tick()
        self.assertEqual(self.job(i)["state"], "blocked")

    def test_a_report_finished_just_before_the_crash_still_counts(self):
        i = self.add(); self.tick()
        self.cut({"type": "result", "result": "RESULT: DONE", "session_id": "s"}); self.tick()
        self.assertEqual(self.job(i)["state"], "done")

    def test_a_resume_that_does_nothing_is_not_tried_again(self):
        i = self.add(pools=["claude"]); self.tick(); self.cut(self.TURN); self.tick()
        a = self.con.execute("select * from attempts where state='running'").fetchone()
        (w.ROOT / "logs" / (a["unit"] + ".log")).write_text("No conversation found with session ID: s9")
        self.con.execute("update attempts set state='exited',rc=1,ended=? where id=?", (time.time(), a["id"]))
        self.tick()
        self.assertEqual((self.job(i)["state"], self.job(i)["resume_session"]), ("queued", None))

    def test_nothing_new_starts_on_a_host_whose_disks_are_stalled(self):
        self.hosts["a"]["stall"], self.hosts["b"]["stall"] = 68.0, 3.0
        self.add(hosts=["a"]); j = self.add(hosts=["b"])
        self.assertEqual([s[0] for s in self.tick()], [j])
        self.assertIn("disks are stalled", w.capacity(self.con, self.cfg, self.usage, time.time(), self.hosts)["claude@a"]["why"])
        self.hosts["a"]["stall"] = None
        self.assertEqual(len(self.tick()), 1)

    def test_an_outage_is_recorded_once_with_the_jobs_it_cut(self):
        i = self.add(); self.tick()
        self.assertEqual(self.con.execute("select count(*) from decisions where kind='outage'").fetchone()[0], 0)
        self.con.execute("update attempts set started=?", (time.time() - 9000,))
        self.con.execute("update decisions set at=? where kind='tick'", (time.time() - 7200,))
        self.tick(); self.tick()
        rows = self.con.execute("select detail from decisions where kind='outage'").fetchall()
        self.assertEqual([(json.loads(r[0])["minutes"], json.loads(r[0])["jobs"]) for r in rows], [(120, [i])])


class Settling(Base):
    def test_simple_job_finishes(self):
        i = self.add(); self.tick(); self.finish("RESULT: DONE"); self.tick()
        self.assertEqual(self.job(i)["state"], "done")

    def test_code_needs_a_review_from_another_harness(self):
        i = self.add(cls="code", pools=["claude"])
        self.tick(); self.finish(DONE); self.tick()
        self.assertEqual(self.job(i)["state"], "review")
        r = self.con.execute("select * from attempts order by id desc").fetchone()
        self.assertNotIn("claude", r["pool"])
        self.finish("VERDICT: REVISE\n"); self.tick()
        self.assertEqual((self.job(i)["state"], self.job(i)["round"]), ("running", 1))
        self.finish(DONE); self.tick(); self.finish("REVIEWED: a /x c1c1c1c\nVERDICT: ACCEPT\nRESULT: DONE"); self.tick()
        self.assertEqual(self.job(i)["state"], "done")

    def author_done(self, report=None):
        i = self.add(cls="code", pools=["claude"])
        self.tick(); self.finish(report or DONE); self.tick()
        return i

    def later(self):
        self.con.execute("update jobs set not_before=0"); self.tick()

    def test_a_reviewer_that_dies_is_retried_and_release_brings_back_the_reviewer(self):
        i = self.author_done()
        for _ in range(3):
            self.assertEqual(self.job(i)["state"], "review")
            self.finish("", rc=1); self.tick(); self.later()
        self.assertEqual(self.job(i)["state"], "blocked")
        w.cmd_set(self.con, mock.Mock(verb="release", id=i))
        self.assertEqual(self.job(i)["state"], "review")
        self.tick(); self.finish("REVIEWED: a /x c1c1c1c\nVERDICT: ACCEPT\nRESULT: DONE"); self.tick()
        self.assertEqual(self.job(i)["state"], "done")
        self.assertEqual(self.con.execute("select count(*) from attempts where job=?", (i,)).fetchone()[0], 1)

    def test_an_approval_of_something_else_is_void(self):
        i = self.author_done("SUBJECT: a /repo abc1234\nRESULT: DONE")
        self.finish("REVIEWED: a /repo fff9999\nVERDICT: ACCEPT\nRESULT: DONE"); self.tick()
        self.assertEqual(self.job(i)["state"], "review")
        self.later(); self.finish("REVIEWED: `a /repo abc1234`".replace("`", "") + "\nVERDICT: ACCEPT\nRESULT: DONE"); self.tick()
        self.assertEqual(self.job(i)["state"], "done")

    def test_a_finished_report_about_limits_is_finished(self):
        i = self.add(); self.tick()
        self.finish("Handled RESOURCE_EXHAUSTED and usage limit reached.\nRESULT: DONE"); self.tick()
        self.assertEqual(self.job(i)["state"], "done")

    def test_a_clean_exit_without_the_closing_line_is_unfinished(self):
        i = self.add(); self.tick(); self.finish("Part one is done."); self.tick()
        self.assertEqual(self.job(i)["state"], "queued")

    def test_code_exit_zero_without_a_result_line_is_not_done(self):
        i = self.add(cls="code"); self.tick(); self.finish("I think it works"); self.tick()
        self.assertEqual(self.job(i)["state"], "queued")

    def test_a_limit_cools_the_pool_and_keeps_the_session(self):
        self.cfg["pools"] = {"claude@a": self.cfg["pools"]["claude@a"]}
        i = self.add(); self.tick()
        self.finish("You've hit your 5-hour limit · resets 6:20pm", rc=1); self.assertEqual(self.tick(), [])
        j = self.job(i)
        self.assertEqual((j["state"], j["resume_pool"], j["resume_session"]), ("queued", "claude@a", "s1"))

    def test_an_unreachable_host_never_gets_a_second_copy(self):
        i = self.add(hosts=["b"], pools=["claude"]); self.tick()
        self.con.execute("update attempts set state='unknown',started=0")
        self.hosts["b"] = None
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.job(i)["state"], "running")
        self.hosts["b"] = {"units": ["ygg-work-%d-1" % i], "others": {}, "accounts": {"claude": "two"}}
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.job(i)["state"], "running")

    def test_a_cancelled_review_target_is_left_alone(self):
        i = self.add(cls="code"); self.tick(); self.finish(DONE); self.tick()
        self.con.execute("update jobs set state='cancelled' where id=?", (i,))
        self.finish("VERDICT: REVISE"); self.tick()
        self.assertEqual(self.job(i)["state"], "cancelled")


    def test_code_that_names_no_subject_is_asked_for_it_in_the_same_session(self):
        i = self.author_done("All good.\nRESULT: DONE")
        self.assertEqual((self.job(i)["state"], self.job(i)["resume_session"]), ("running", "s1"))
        self.assertIn("SUBJECT", self.job(i)["findings"])

    def test_quoted_subjects_and_fenced_endings_do_not_count(self):
        self.assertEqual(w.marked("> SUBJECT: a /x abc1234\n```\nSUBJECT: a /y abc1234\n```\n- SUBJECT: a /z abc1234", "SUBJECT"), ["a /z abc1234"])
        self.assertEqual(w.closing("Example:\n```\nRESULT: DONE\n```"), (None, None))
        self.assertEqual(w.closing("VERDICT: ACCEPT\nREVIEWED: a /x abc1234\nRESULT: DONE"), ("DONE", "ACCEPT"))

    def test_releasing_a_job_stopped_by_findings_opens_a_new_round(self):
        i = self.author_done()
        self.con.execute("update jobs set state='blocked',findings='x' where id=?", (i,))
        self.con.execute("update jobs set state='done' where parent=?", (i,))
        self.con.execute("update attempts set state='settled'")
        w.cmd_set(self.con, mock.Mock(verb="release", id=i))
        self.assertEqual((self.job(i)["state"], self.job(i)["round"]), ("queued", 1))

    def test_the_same_partial_answer_twice_stops_the_repeats(self):
        i = self.add(); self.tick(); self.finish("RESULT: PARTIAL"); self.tick()
        self.assertEqual(self.job(i)["state"], "queued")
        self.later(); self.finish("RESULT: PARTIAL"); self.tick()
        self.assertEqual(self.job(i)["state"], "blocked")

    def test_a_session_on_a_closed_pool_does_not_hold_the_job(self):
        i = self.add(pools=["claude"]); self.con.execute("update jobs set resume_pool='claude@a',resume_session='s' where id=?", (i,))
        self.cfg["pools"]["claude@a"]["off"] = "x"
        self.assertEqual(self.tick()[0][1], "claude@b")

    def test_a_quoted_marker_or_a_partial_review_closes_nothing(self):
        self.assertEqual(w.closing("RESULT: DONE\nThe final step is still pending."), (None, None))
        self.assertEqual(w.closing("x\n**VERDICT: ACCEPT**\n\nRESULT: DONE\n"), ("DONE", "ACCEPT"))
        i = self.author_done()
        self.finish("REVIEWED: a /x c1c1c1c\nVERDICT: ACCEPT\nRESULT: PARTIAL"); self.tick()
        self.assertEqual(self.job(i)["state"], "review")

    def test_releasing_the_dead_reviewer_restores_the_pair(self):
        i = self.author_done()
        c = self.con.execute("select id from jobs where parent=?", (i,)).fetchone()["id"]
        self.con.execute("update jobs set state='blocked' where id in (?,?)", (i, c))
        w.cmd_set(self.con, mock.Mock(verb="release", id=c))
        self.assertEqual((self.job(i)["state"], self.job(c)["state"]), ("review", "queued"))


class Offers(Base):
    def offer(self, hours):
        (w.ROOT / "offers.json").write_text(json.dumps([{"id": "gift", "harness": "claude", "kind": "full-reset",
            "until": time.time() + hours * 3600, "accounts": "all", "source": "t", "note": ""}]))

    def test_an_expiring_reset_opens_an_account_that_is_ahead_of_the_clock(self):
        self.usage["claude"]["one"] = usage(93, 90, 3)
        slots = lambda: w.capacity(self.con, self.cfg, self.usage, time.time(), self.hosts)["claude@a"]["slots"]
        self.assertEqual(slots(), 0)
        self.offer(40)
        self.assertEqual(slots(), 4)

    def test_reset_only_when_empty_and_only_once(self):
        self.offer(40); self.tick()
        self.assertEqual(self.reset_calls, [])
        self.usage["claude"]["one"] = usage(50, 100, 3); self.tick(); self.tick()
        self.assertEqual(self.reset_calls, ["claude@a"])
        self.con.execute("update resets set at=0,outcome='unsure'"); self.tick()
        self.assertEqual(self.reset_calls, ["claude@a"])

    def test_nothing_is_reset_on_an_old_reading_or_the_wrong_sign_in(self):
        self.offer(40)
        self.usage["claude"]["one"] = usage(100, 100, -1)
        self.usage["claude"]["two"] = usage(50, 100, 3); self.hosts["b"]["accounts"]["claude"] = "other"
        self.tick()
        self.assertEqual(self.reset_calls, [])

    def seed(self, kind, outcome, ago, n=1):
        for i in range(n):
            self.con.execute("insert into resets(at,harness,account,offer,kind,outcome) values(?,?,?,?,?,?)",
                             (time.time() - ago - i * 60, "claude", "one", "x", kind, outcome))

    def test_refusals_of_the_short_reset_do_not_delay_the_expiring_full_one(self):
        self.offer(1); self.seed("short", "later", 65 * 60, 7)
        self.usage["claude"]["one"] = usage(100, 100, 3); self.tick()
        self.assertEqual(self.reset_calls, ["claude@a"])

    def test_the_wait_after_try_again_never_passes_an_hour(self):
        self.offer(40); self.usage["claude"]["one"] = usage(50, 100, 3)
        self.seed("full", "later", 59 * 60, 4); self.seed("full", "later", 70 * 60, 3); self.tick()
        self.assertEqual(self.reset_calls, [])
        self.con.execute("update resets set at=at-120"); self.tick()
        self.assertEqual(self.reset_calls, ["claude@a"])

    def test_one_reset_at_a_time_and_an_hour_after_any_other_answer(self):
        self.offer(40); self.usage["claude"]["one"] = usage(50, 100, 3)
        for outcome in ("running", "declined", "failed"):
            self.con.execute("delete from resets"); self.seed("short", outcome, 600); self.tick()
            self.assertEqual(self.reset_calls, [], outcome)

    def test_work_moves_from_a_tight_provider_to_a_roomy_one(self):
        self.cfg["pools"] = {"claude@a": pool("claude", "a", "one", rank={"easy": 2}),
                             "codex@a": pool("codex", "a", "one", rank={"easy": 3})}
        self.add(cls="easy"); self.usage = {"claude": {"one": usage(10, 65, 3)}, "codex": {"one": usage(10, 20, 3)}}
        self.assertEqual(self.tick()[0][1], "codex@a")

    def test_an_unread_short_window_never_opens_a_spent_week(self):
        self.assertEqual(w.allowance(4, usage(99, 99, 3, short_left_h=-1), time.time())[0], 0)

    def test_a_limit_flag_from_before_the_reset_is_over(self):
        self.assertEqual(w.allowance(4, dict(usage(100, 30, 3, short_left_h=-.1), limit_reached=True), time.time())[0], 1)
        self.assertEqual(w.allowance(4, dict(usage(100, 30, 3), limit_reached=True), time.time())[0], 0)

    def test_running_jobs_supply_the_meter(self):
        i = self.add(pools=["claude"], hosts=["a"]); self.tick()
        now = time.time()
        (w.ROOT / "logs" / f"ygg-work-{i}-1.log").write_text(json.dumps({"type": "rate_limit_event",
            "written_at": w.datetime.fromtimestamp(now).astimezone().isoformat(), "rate_limit_info": {"unifiedWindows": {
                "five_hour": {"utilization": .84, "resetsAt": now + 99}, "seven_day": {"utilization": .26, "resetsAt": now + 999}}}}))
        got = w.metered(self.con, self.cfg, now + 1, read=lambda c: {})
        self.assertAlmostEqual(got["claude"]["one"]["five_hour"]["used_percent"], 84)


class Confirming(Base):
    """The reset attempt itself, against a simulated terminal."""

    def setUp(self):
        super().setUp()
        self.cfg["pools"] = {"claude@a": pool("claude", "a", "one_example.test")}
        self.write_cfg()
        (w.ROOT / "offers.json").write_text(json.dumps([{"id": "gift", "harness": "claude", "kind": "full-reset",
            "until": time.time() + 40 * 3600, "accounts": "all"}]))
        self.meter(usage(50, 100, 3))
        self.facts = {"a": {"units": [], "others": {}, "accounts": {"claude": "one_example.test"}}}
        self.rid = self.con.execute("insert into resets(at,harness,account,offer,kind,outcome) values(?,?,?,?,?,?)",
                                    (time.time(), "claude", "one_example.test", "gift", "full", "running")).lastrowid

    def write_cfg(self):
        (w.ROOT / "pools.json").write_text(json.dumps(self.cfg))

    def meter(self, u):
        self.con.execute("delete from meters")
        w.store_meter(self.con, "claude", "one_example.test", time.time(), u)

    def run_reset(self, screen, probe=None):
        screen.close = lambda: None
        redeem = w.ygg_reset.redeem
        with mock.patch.object(w, "probe_hosts", probe or (lambda cfg: self.facts)), \
             mock.patch.object(w.ygg_reset, "Terminal", lambda *a: screen), \
             mock.patch.object(w.ygg_reset, "redeem", lambda *a, **k: quick(redeem, *a, **k)):
            w.run_reset(self.rid, "claude@a")
        return tuple(self.con.execute("select kind,offer,outcome from resets where id=?", (self.rid,)).fetchone())

    def test_the_attempts_own_row_does_not_hide_the_offer_from_the_second_look(self):
        s = FakeScreen(FULL)
        self.assertEqual(self.run_reset(s), ("full", "gift", "done"))
        self.assertEqual(s.sent, ["/limit-reset", "Enter", "Down", "Enter"])

    def test_a_window_that_turned_while_the_dialog_was_open_is_not_reset(self):
        s, calls = FakeScreen(FULL), []
        def probe(cfg):
            calls.append(1)
            if len(calls) == 3:                      # the look just before confirming
                self.meter(usage(0, 0, 7))
            return self.facts
        self.assertEqual(self.run_reset(s, probe)[2], "declined")
        self.assertEqual(s.sent, ["/limit-reset", "Enter", "Down", "Escape"])

    def test_a_pool_moved_to_another_account_is_not_confirmed(self):
        s, calls = FakeScreen(FULL), []
        def probe(cfg):
            calls.append(1)
            if len(calls) == 2:
                self.cfg["pools"]["claude@a"]["account"] = "two_example.test"; self.write_cfg()
            return self.facts
        self.assertEqual(self.run_reset(s, probe)[2], "declined")
        self.assertEqual(s.sent.count("Enter"), 1)

    def test_a_five_hour_reset_taken_by_the_command_leaves_the_full_one_open(self):
        s = FakeScreen("  ⎿  5-hour limit reset · next reset available Sun · your weekly limit still applies")
        self.assertEqual(self.run_reset(s), ("short", "weekly-short", "done"))
        self.assertIsNotNone(w.pending_reset(self.con, "claude", "one_example.test", time.time()))

    def ask_page(self, cli, answer="done", probe=None, kind="full"):
        """The outcome on record, and how often the usage page was asked, after the client said `cli`."""
        self.con.execute("update resets set outcome='running',kind=?,offer=?", (kind, "gift" if kind == "full" else "weekly-short"))
        self.meter(usage(50, 100, 3) if kind == "full" else usage(100, 60, 3))
        calls = []
        def run(account, spend, still_ours):
            calls.append((account, spend))
            if isinstance(answer, Exception):
                raise answer
            return (answer if still_ours() else "unread"), "why", None, Path("page.txt")
        with mock.patch.object(w.web_reset, "run", run):
            outcome = self.run_reset(FakeScreen(cli), probe)[2]
        self.assertIn(calls, ([], [("one_example.test", True)]))
        return outcome, len(calls)

    NONE = "  ⎿  No reset to use right now"
    LATER = "  ⎿  Couldn't reset your session limit right now. Please try again later."

    def test_the_usage_page_is_asked_when_the_client_offers_no_full_reset(self):
        for cli in (self.NONE, self.LATER):
            self.assertEqual(self.ask_page(cli), ("done", 1))

    def test_the_usage_page_is_asked_for_nothing_else(self):
        for cli, want in ((FULL, "done"), ("  ⎿  something new", "unknown"),
                          ("  ⎿  5-hour limit reset · next reset available Sun · your weekly limit still applies", "done")):
            self.assertEqual(self.ask_page(cli), (want, 0))
        self.assertEqual(self.ask_page(self.NONE, kind="short"), ("none", 0))

    def test_each_answer_of_the_usage_page(self):
        for answer, want in (("not-offered", "none"), ("not-at-limit", "later"), ("unread", "failed"), ("unsure", "unsure"),
                             ("a new word", "unsure"), (OSError("disk"), "unsure")):
            self.assertEqual(self.ask_page(self.NONE, answer), (want, 1))

    def test_a_window_that_turned_before_the_page_was_pressed_is_not_reset(self):
        calls = []
        def probe(cfg):
            calls.append(1)
            if len(calls) == 4:                      # terminal, command, opening the page, the press
                self.meter(usage(0, 0, 7))
            return self.facts
        self.assertEqual(self.ask_page(self.NONE, probe=probe), ("failed", 1))

    def test_a_window_that_turned_before_the_page_was_opened_leaves_it_shut(self):
        calls = []
        def probe(cfg):
            calls.append(1)
            if len(calls) == 3:
                self.meter(usage(0, 0, 7))
            return self.facts
        self.assertEqual(self.ask_page(self.NONE, probe=probe), ("none", 0))

    def test_a_press_that_may_have_worked_closes_the_offer(self):
        self.ask_page(self.NONE, "unsure")
        self.assertIsNone(w.pending_reset(self.con, "claude", "one_example.test", time.time()))

    def test_an_unexpected_error_never_leaves_the_attempt_running(self):
        def probe(cfg):
            raise KeyError("facts")
        self.assertEqual(self.run_reset(FakeScreen(FULL), probe)[2], "failed")


class Hosts(unittest.TestCase):
    def test_a_remote_host_uses_its_own_user_id(self):
        self.assertIn("$(id -u)", w.on_host("b", ["systemctl"], "a")[-1])
        self.assertIn(str(os.getuid()), w.on_host("a", ["systemctl"], "a")[1])


class Digest(Base):
    def read(self, text):
        f = w.ROOT / "x"; f.write_text(text); return w.digest(f)

    def test_codex_stream(self):
        f = self.read('{"type":"thread.started","thread_id":"t1"}\n{"type":"item.completed","item":{"type":'
                      '"agent_message","text":"VERDICT: ACCEPT"}}\n{"type":"turn.completed","usage":'
                      '{"input_tokens":3,"output_tokens":4}}')
        self.assertEqual(f[:3], ("VERDICT: ACCEPT", "t1", 7))

    def test_talking_about_limits_early_is_not_a_limit(self):
        self.assertFalse(self.read("quota exceeded handling added\n" + "x" * 2000 + "\nRESULT: DONE")[4])
        self.assertTrue(self.read("error: RESOURCE_EXHAUSTED")[4])


if __name__ == "__main__":
    unittest.main()
