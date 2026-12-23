import json, os, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ygg_window as win
import ygg_work as w
from test_ygg_work import Base, usage

KEPT = {"autoCompactWindow": 500000, "modelSettings": {"m-one": {"autoCompactWindow": 500000}},
        "env": {"INVENTED": "1"}, "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "true"}]}]}}


class Home(unittest.TestCase):
    """A throwaway home directory for the program that runs on a managed host."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / ".claude").mkdir()
        self.settings = self.home / ".claude/settings.json"
        self.write(KEPT)
        env = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        env.start(); self.addCleanup(env.stop)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        armed = mock.patch.object(win, "arm", side_effect=lambda until, now: self.armed.append(until) or True)
        armed.start(); self.addCleanup(armed.stop)
        self.armed = []

    def write(self, data):
        self.settings.write_text(json.dumps(data))

    def read(self):
        return json.loads(self.settings.read_text())


class Host(Home):
    def test_lowering_and_restoring_keep_every_other_setting(self):
        self.settings.chmod(0o640)
        self.assertEqual(win.lower(5000, 1000)["window"], "183000")
        low = self.read()
        self.assertEqual(low["env"].pop(win.ENV), "183000")
        self.assertEqual(low, KEPT)
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o640)
        self.assertEqual(win.restore(6000)["state"], "restored")
        self.assertEqual(win.current(), "500000")          # written, because removal alone unsets nothing
        self.assertEqual(win.restore(6000 + win.LINGER - 1)["state"], "restored")
        self.assertEqual(win.restore(6000 + win.LINGER)["state"], "normal")
        self.assertEqual(self.read(), KEPT)
        self.assertIsNone(win.load_state())

    def test_every_lowering_arms_the_timer_again(self):
        win.lower(5000, 1000); win.lower(5000, 1100); win.lower(9000, 1200)
        self.assertEqual(self.armed, [5000, 5000, 9000])

    def test_a_window_already_set_lower_is_never_raised_and_comes_back(self):
        self.write({"env": {win.ENV: "120000"}})
        self.assertEqual(win.lower(5000, 1000)["window"], "120000")
        self.assertEqual(win.restore(6000)["state"], "normal")
        self.assertEqual(self.read(), {"env": {win.ENV: "120000"}})

    def test_a_value_somebody_else_set_meanwhile_is_left_alone(self):
        win.lower(5000, 1000)
        data = self.read(); data["env"][win.ENV] = "900000"; self.write(data)
        self.assertEqual(win.restore(6000), {"state": "normal", "window": "900000"})
        self.assertEqual(win.current(), "900000")

    def test_a_stop_between_the_record_and_the_change_is_recovered(self):
        with mock.patch.object(win, "set_env", side_effect=OSError("stopped here")):
            self.assertRaises(OSError, win.lower, 5000, 1000)
        self.assertIsNone(win.current())
        self.assertEqual(win.restore(6000)["state"], "normal")
        self.assertEqual(self.read(), KEPT)
        win.lower(9000, 7000)
        with mock.patch.object(win, "save_state", side_effect=OSError("stopped here")):
            self.assertRaises(OSError, win.restore, 9500)
        self.assertEqual(win.restore(9600)["state"], "restored")

    def test_the_timer_restores_only_once_the_time_has_passed(self):
        win.lower(5000, 1000)
        self.assertEqual(win.expire(4999)["state"], "unchanged")
        self.assertEqual(win.expire(5000)["state"], "restored")
        self.assertEqual(win.current(), "500000")

    def test_unreadable_settings_are_never_overwritten(self):
        self.settings.write_text("{ not json")
        self.assertRaises(ValueError, win.lower, 5000, 1000)
        self.assertEqual(self.settings.read_text(), "{ not json")

    def test_a_linked_settings_file_stays_a_link(self):
        real = self.home / "shared.json"
        real.write_text(json.dumps(KEPT))
        self.settings.unlink(); self.settings.symlink_to(real)
        win.lower(5000, 1000)
        self.assertTrue(self.settings.is_symlink())
        self.assertEqual(json.loads(real.read_text())["env"][win.ENV], "183000")

    def test_the_hook_is_added_once_beside_others_and_removed_again(self):
        win.install(); win.install()
        stops = self.read()["hooks"]["Stop"]
        self.assertEqual(len(stops), 2)
        self.assertTrue(stops[1]["hooks"][0]["asyncRewake"])
        win.remove()
        self.assertEqual(self.read(), KEPT)

    def test_a_missing_program_does_not_wake_anything(self):
        # Python exits 2 for a missing file, which is the code that wakes a session.
        r = subprocess.run(["sh", "-c", win.HOOK], env={"HOME": str(self.home), "PATH": os.environ["PATH"]},
                           capture_output=True, input="{}", text=True)
        self.assertEqual((r.returncode, r.stderr), (0, ""))


class Wake(Home):
    def transcript(self, tokens, extra=()):
        rows = [{"type": "user", "uuid": "u1"},
                {"type": "assistant", "uuid": "a1", "message": {"model": "m", "usage": {"cache_read_input_tokens": tokens}}},
                {"type": "assistant", "uuid": "side", "isSidechain": True, "message": {"model": "m", "usage": {"input_tokens": 5}}},
                *extra]
        path = self.home / "t.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return str(path)

    def wake(self, path, lower_after=None, entry="cli", on_sleep=None):
        clock = [1000.0]

        def sleep(seconds):
            clock[0] += seconds
            if lower_after is not None and clock[0] - 1000 >= lower_after and not win.load_state():
                win.save_state({"until": clock[0] + 9000, "since": 1, "wrote": "183000", "was": None})
            if on_sleep:
                on_sleep()
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_ENTRYPOINT": entry}):
            return win.wake({"transcript_path": path, "session_id": "s1"}, lambda: clock[0], sleep), clock[0] - 1000

    def test_an_idle_large_session_is_woken_once_when_the_window_is_lowered(self):
        path = self.transcript(400_000)
        with mock.patch("sys.stderr"):
            self.assertEqual(self.wake(path, lower_after=60)[0], 2)
        self.assertEqual(self.wake(path)[0], 0)            # the same lowering does not wake it again

    def test_nothing_waits_for_a_headless_run_a_small_session_or_a_compacted_one(self):
        self.assertEqual(self.wake(self.transcript(400_000), entry="sdk-cli"), (0, 0))
        self.assertEqual(self.wake(self.transcript(90_000)), (0, 0))
        self.assertEqual(self.wake(self.transcript(400_000, [{"type": "system", "subtype": "compact_boundary"}])), (0, 0))

    def test_it_gives_up_when_the_cache_has_gone_cold(self):
        code, waited = self.wake(self.transcript(400_000))
        self.assertEqual(code, 0)
        self.assertAlmostEqual(waited, win.WARM, delta=20)

    def test_a_session_that_has_started_working_again_is_left_alone(self):
        path = self.transcript(400_000)

        def busy():
            with open(path, "a") as f:
                f.write(json.dumps({"type": "user", "uuid": "u2"}) + "\n")
        calls = [0]

        def later():
            calls[0] += 1
            if calls[0] == 3:
                busy()
        self.assertEqual(self.wake(path, lower_after=60, on_sleep=later)[0], 0)


class Sending(Home):
    """The queue copies the program over and runs it, through a real shell."""

    def test_round_trip_on_the_local_host(self):
        fake = self.home / "bin"
        fake.mkdir()
        for name in ("systemctl", "systemd-run"):
            (fake / name).write_text(f'#!/bin/sh\necho "{name} $*" >> "$HOME/calls"\n')
            (fake / name).chmod(0o755)
        cfg = {"local": "here", "pools": {}}
        with mock.patch.dict(os.environ, {"PATH": f"{fake}:{os.environ['PATH']}"}):
            out = w.send_window(cfg, "here", ["lower", str(int(time.time()) + 600)])
            self.assertEqual((out["state"], out["window"], out["timer"]), ("lowered", "183000", True))
            self.assertIn("ygg_window.py expire", (self.home / "calls").read_text())
            self.assertEqual(w.send_window(cfg, "here", ["restore"])["state"], "restored")
            self.assertEqual(w.send_window(cfg, "here", ["status"])["window"], "500000")


class Tick(Base):
    def setUp(self):
        super().setUp()
        self.cfg["compact"] = {}
        self.sent, self.says = [], {"lower": "lowered", "restore": "normal"}
        self.fail = False

    def send(self, cfg, host, args):
        self.sent.append((host, args[0]))
        if self.fail:
            raise OSError("no answer")
        return {"state": self.says[args[0]]}

    def tick(self):
        return w.tick(self.con, self.cfg, self.usage, self.spawn, self.hosts, lambda *a: None, self.send)[0]

    def windows(self):
        return {r["host"]: r["state"] for r in self.con.execute("select * from windows")}

    def test_only_hosts_on_a_nearly_spent_account_are_lowered_and_then_restored(self):
        self.usage["claude"]["one"] = usage(89, 10, 3)
        self.tick()
        self.assertEqual(self.sent, [("a", "lower")])
        self.assertEqual(self.windows(), {"a": "lowered"})
        self.usage["claude"]["one"] = usage(2, 10, 3)
        self.says["restore"] = "restored"
        self.tick(); self.says["restore"] = "normal"; self.tick(); self.tick()
        self.assertEqual(self.sent[1:], [("a", "restore"), ("a", "restore")])
        self.assertEqual(self.windows(), {})
        said = [json.loads(d[0])["state"] for d in self.con.execute("select detail from decisions where kind='window'")]
        self.assertEqual(said, ["lowered", "restored", "normal"])

    def test_the_two_lines(self):
        now = time.time()
        self.assertEqual(w.tight_until(usage(87.9, 94.9, 3), now), 0)
        self.assertGreater(w.tight_until(usage(88, 10, 3), now), now)
        self.assertAlmostEqual(w.tight_until(usage(90, 95, 3), now), now + 3 * 86400, delta=5)
        self.assertEqual(w.tight_until(usage(99, 10, 3, short_left_h=-1), now), 0)
        self.assertIsNone(w.tight_until(None, now))

    def test_without_a_reading_the_window_stays_until_its_time_has_passed(self):
        self.usage["claude"]["one"] = usage(99, 10, 3)
        self.tick()
        del self.usage["claude"]["one"]
        self.tick()
        self.assertEqual([v for _, v in self.sent], ["lower"])
        self.con.execute("update windows set until=?", (time.time() - 1,))
        self.tick()
        self.assertEqual([v for _, v in self.sent], ["lower", "restore"])

    def test_a_lowering_that_was_never_confirmed_is_still_restored(self):
        self.usage["claude"]["one"] = usage(99, 10, 3)
        self.fail = True
        self.tick()
        self.assertEqual(self.windows(), {"a": "sent"})
        self.fail, self.usage["claude"]["one"] = False, usage(2, 10, 3)
        self.tick()
        self.assertEqual(self.sent[-1], ("a", "restore"))
        self.assertEqual(self.windows(), {})

    def test_off_restores_and_an_unconfigured_queue_touches_nothing(self):
        self.usage["claude"]["one"] = usage(99, 10, 3)
        self.tick()
        self.cfg["compact"] = {"off": True}
        self.tick()
        self.assertEqual([v for _, v in self.sent], ["lower", "restore"])
        del self.cfg["compact"]
        self.tick()
        self.assertEqual(len(self.sent), 2)

    def test_a_fault_in_window_handling_does_not_stop_the_queue(self):
        self.usage["claude"]["one"] = usage(89, 10, 3)
        i = self.add(pools=["codex"])

        def broken(*a):
            raise RuntimeError("invented fault")
        started = w.tick(self.con, self.cfg, self.usage, self.spawn, self.hosts, lambda *a: None, broken)[0]
        self.assertEqual([j for j, _, _ in started], [i])


class Handoff(Base):
    def log(self, attempt, size, *blocks, extra=()):
        rows = [{"type": "assistant", "session_id": "s1", "message": {
            "model": "m", "content": list(blocks), "usage": {"cache_read_input_tokens": size}}}, *extra]
        (w.ROOT / "logs" / (attempt["unit"] + ".log")).write_text("".join(json.dumps(r) + "\n" for r in rows))

    def wall(self, size, *blocks):
        a = self.con.execute("select * from attempts where state!='settled' order by id desc").fetchone()
        limit = "You've hit your 5-hour limit · resets 6:20pm"
        self.log(a, size, *blocks, extra=[{"type": "result", "result": limit, "session_id": "s1"}])
        self.con.execute("update attempts set state='exited',rc=1,ended=? where id=?", (time.time(), a["id"]))
        self.tick()

    WORK = ({"type": "text", "text": "Half of it is in place."},
            {"type": "tool_use", "name": "Bash", "input": {"command": "cd /src && git worktree add -b lane/x /src/repo--x origin/main"}},
            {"type": "tool_use", "name": "Edit", "input": {"file_path": "/src/repo--x/a.py"}})

    def prompt(self):
        a = self.con.execute("select unit from attempts order by id desc").fetchone()
        return (w.ROOT / "logs" / (a["unit"] + ".prompt")).read_text()

    def test_a_large_stopped_session_is_replaced_and_told_where_it_was(self):
        i = self.add(pools=["claude"]); self.tick()
        first = self.con.execute("select * from attempts").fetchone()
        self.wall(400_000, *self.WORK)
        j = self.job(i)
        self.assertEqual((j["resume_session"], j["resume_pool"], j["not_before"]), (None, None, 0))
        # It starts at once on the other account of the same host's work, never on another host.
        self.assertEqual(self.job(i)["state"], "queued")
        self.assertEqual(self.con.execute("select host from homes").fetchone()[0], first["host"])
        self.con.execute("delete from cooling"); self.tick()
        second = self.con.execute("select * from attempts order by id desc").fetchone()
        self.assertEqual(second["host"], first["host"])
        for said in ("do it", "You are starting fresh", "/src/repo--x", "/src/repo--x/a.py", "Half of it is in place."):
            self.assertIn(said, self.prompt())

    def test_a_small_stopped_session_is_still_resumed(self):
        i = self.add(pools=["claude"]); self.tick()
        self.wall(90_000, *self.WORK)
        self.assertEqual(self.job(i)["resume_session"], "s1")
        self.con.execute("update jobs set not_before=0"); self.con.execute("delete from cooling"); self.tick()
        self.assertNotIn("You are starting fresh", self.prompt())

    def test_a_resume_that_walls_before_any_call_is_judged_by_the_session(self):
        i = self.add(pools=["claude"]); self.tick()
        self.wall(90_000, *self.WORK)
        self.con.execute("update attempts set session='s1'")
        self.con.execute("update jobs set not_before=0"); self.con.execute("delete from cooling"); self.tick()
        first = self.con.execute("select unit from attempts order by id").fetchone()
        self.log(first, 400_000, *self.WORK)                 # the session grew before it stopped
        a = self.con.execute("select * from attempts where state!='settled'").fetchone()
        (w.ROOT / "logs" / (a["unit"] + ".log")).write_text(json.dumps(
            {"type": "result", "result": "usage limit reached", "session_id": "s1"}))
        self.con.execute("update attempts set state='exited',rc=1,ended=? where id=?", (time.time(), a["id"]))
        self.tick()
        self.assertIsNone(self.job(i)["resume_session"])

    def test_the_pin_follows_the_work_when_it_has_to_move(self):
        i = self.add(pools=["claude"]); self.tick()
        self.wall(400_000, *self.WORK)
        old = self.con.execute("select host from homes").fetchone()[0]
        for p in self.cfg["pools"].values():
            if p["host"] == old:
                p["off"] = "closed"
        self.con.execute("delete from cooling"); self.tick()
        self.assertNotEqual(self.con.execute("select host from homes").fetchone()[0], old)

    def test_work_is_not_held_to_a_host_with_no_usable_pool(self):
        i = self.add(pools=["claude"]); self.tick()
        self.wall(400_000, *self.WORK)
        host = self.con.execute("select host from homes").fetchone()[0]
        self.assertEqual(w.home_of(self.con, self.cfg, self.job(i)), host)
        for p in self.cfg["pools"].values():
            if p["host"] == host:
                p["off"] = "closed"
        self.assertIsNone(w.home_of(self.con, self.cfg, self.job(i)))


if __name__ == "__main__":
    unittest.main()
