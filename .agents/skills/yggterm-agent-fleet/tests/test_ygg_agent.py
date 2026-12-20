#!/usr/bin/env python3
"""`ygg agent ls|inspect|resume`.

Native stores live in throwaway HOMEs, processes in a stand-in process table
(`YGG_PROC_ROOT`), and `claude`/`codex` are scripts that record how they were
run. Two enrolled hosts are reached through the loopback ssh stand-in.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from v1_fixtures import V1Base, ygg_v1  # noqa: E402

import ygg_agent  # noqa: E402

S1 = "0190aaaa-1111-4000-8000-000000000001"
S2 = "0190aaaa-2222-4000-8000-000000000002"
S3 = "0191bbbb-3333-4000-8000-000000000003"

FAKE_CLI = r'''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
home = Path(os.environ["HOME"])
keys = ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "YGG_REMOTE_HOP")
with open(home / "cli.jsonl", "a") as fh:
    fh.write(json.dumps({"argv": [os.path.basename(sys.argv[0]), *sys.argv[1:]], "cwd": os.getcwd(),
                         "env": [k for k in keys if k in os.environ]}) + "\n")
while (home / "cli.hold").exists():
    time.sleep(0.05)
sys.exit(7 if (home / "cli.fail").exists() else 0)
'''


def stamp(age: float = 0.0) -> str:
    return ygg_v1.utc_now_iso(time.time() - age)


def user(text="go", **extra):
    return {"type": "user", "message": {"role": "user", "content": text}, **extra}


def tool_use(call="t1"):
    return {"type": "assistant", "message": {"role": "assistant", "stop_reason": "tool_use",
                                             "content": [{"type": "tool_use", "id": call, "name": "Bash"}]}}


def tool_result(call="t1"):
    return user([{"type": "tool_result", "tool_use_id": call}])


def said(text="done"):
    return {"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn",
                                             "content": [{"type": "text", "text": text}]}}


def event(name, **payload):
    return {"type": "event_msg", "payload": {"type": name, **payload}}


def item(name, **payload):
    return {"type": "response_item", "payload": {"type": name, **payload}}


class AgentBase(V1Base):
    PEERS = ()

    def setUp(self):
        self.proc = {}  # peers are built inside the base setUp
        super().setUp()
        self.proc["local"] = self.base / "proc-local"
        self.proc["local"].mkdir()
        os.environ["YGG_PROC_ROOT"] = str(self.proc["local"])
        for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
            os.environ.pop(name, None)
        self.install_clis(self.bin)

    def write_launcher(self, pbin: Path):
        proc = pbin.parent / "proc"
        proc.mkdir(exist_ok=True)
        (pbin / "ygg").write_text(f'#!/bin/sh\nYGG_PROC_ROOT="{proc}" exec /usr/bin/python3 -B '
                                  f'"{self.entry_script}" "$@"\n')
        (pbin / "ygg").chmod(0o755)

    def add_peer(self, alias, host=None):
        peer = super().add_peer(alias, host)
        self.proc[alias] = peer["home"] / "proc"
        self.install_clis(peer["bin"])
        return peer

    def install_clis(self, directory: Path):
        for name in ("claude", "codex"):
            (directory / name).write_text(FAKE_CLI)
            (directory / name).chmod(0o755)

    def home_of(self, host="local") -> Path:
        return self.home if host == "local" else self.peers[host]["home"]

    def work(self, name="project", host="local") -> Path:
        path = self.home_of(host) / "work" / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def claude(self, session_id, *records, host="local", cwd=None, age=0.0, filed_under=None) -> Path:
        cwd = cwd or self.work(host=host)
        project = "".join(c if c.isalnum() and c.isascii() else "-" for c in str(filed_under or cwd))
        path = self.home_of(host) / ".claude" / "projects" / project / f"{session_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [{"sessionId": session_id, "cwd": str(cwd), "timestamp": stamp(age), **r}
                 for r in (records or (user(), said()))]
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        return path

    def codex(self, session_id, *records, host="local", cwd=None, age=0.0) -> Path:
        cwd = cwd or self.work(host=host)
        path = (self.home_of(host) / ".codex" / "sessions" / "2026" / "01" / "02"
                / f"rollout-2026-01-02T03-04-05-{session_id}.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        meta = {"type": "session_meta", "payload": {"id": session_id, "cwd": str(cwd), "timestamp": stamp(age)}}
        path.write_text("".join(json.dumps(dict(r, timestamp=stamp(age))) + "\n" for r in (meta, *records)))
        return path

    def process(self, pid, argv, host="local", start="555", opens=None):
        directory = self.proc[host] / str(pid)
        (directory / "fd").mkdir(parents=True)
        (directory / "cmdline").write_bytes(b"".join(a.encode() + b"\0" for a in argv))
        fields = ["S"] + ["0"] * 18 + [start, "0"]
        (directory / "stat").write_text(f"{pid} (name with ) paren) " + " ".join(fields) + "\n")
        if opens:
            (directory / "fd" / "9").symlink_to(opens)

    def register(self, pid, session_id, host="local", start="555", status=None):
        path = self.home_of(host) / ".claude" / "sessions" / f"{pid}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        doc = {"pid": pid, "sessionId": session_id, "procStart": start}
        if status:
            doc.update(status=status, statusUpdatedAt=int(time.time() * 1000))
        path.write_text(json.dumps(doc))

    def run_json(self, *args, code=0, env=None):
        result = self.ygg(*args, "--json", env=env)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def states(self, *args) -> dict:
        doc = self.run_json("agent", "ls", *args)
        return {r["session_id"]: (r["attention"], r["evidence"]) for r in doc["data"]["sessions"]}

    def ran(self, host="local") -> list:
        path = self.home_of(host) / "cli.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def codes(self, doc) -> list:
        return [e["error_code"] for e in doc["errors"]]


class LocalEvidenceTests(AgentBase):
    def test_pid_reuse_is_not_a_live_session(self):
        self.claude(S1)
        self.claude(S2)
        self.process(101, ["claude"], start="555")
        self.process(102, ["unrelated-program"], start="999")  # pid handed to something else
        self.register(101, S1, status="busy")
        self.register(102, S2, start="555", status="busy")
        states = self.states()
        self.assertEqual(states[S1], ("running", ["process_registry", "native_status_busy"]))
        self.assertEqual(states[S2], ("exited", ["pid_reused"]))

    def test_a_dead_pid_and_no_process_read_exited(self):
        self.claude(S1, user(), tool_use())
        self.claude(S2)
        self.register(103, S1, status="busy")
        states = self.states()
        self.assertEqual(states[S1], ("exited", ["process_dead"]))
        self.assertEqual(states[S2], ("exited", ["no_process"]))

    def test_claude_states_come_from_structure_not_from_text(self):
        cases = {
            # a call with no result, harness not busy with it
            S1: ((user(), tool_use()), None, "needs_attention"),
            # the same call while the harness says it is running it
            S2: ((user(), tool_use()), "busy", "running"),
            # prompt-looking words are not a pending approval
            S3: ((user("Do you want to proceed? [y/N]"), said("Approve? (y/n)")), "idle", "waiting_for_input"),
            "0192cccc-4444-4000-8000-000000000004": ((user(), tool_use(), tool_result()), "waiting", "needs_attention"),
            "0192cccc-5555-4000-8000-000000000005": ((user(), tool_use(), user("never mind"), said()), None,
                                                     "waiting_for_input"),
        }
        for pid, (session_id, (records, status, _)) in enumerate(cases.items(), start=200):
            self.claude(session_id, *records)
            self.process(pid, ["claude"])
            self.register(pid, session_id, status=status)
        states = self.states()
        for session_id, (_, _, expected) in cases.items():
            self.assertEqual(states[session_id][0], expected, session_id)

    def test_a_quiet_prompt_reads_idle(self):
        self.claude(S1, age=3600)
        self.process(101, ["claude"])
        self.register(101, S1)
        self.assertEqual(self.states()[S1], ("idle", ["process_registry", "turn_closed"]))

    def test_foreign_transcript_in_the_same_directory_is_ignored(self):
        path = self.claude(S1, user(), said())
        self.claude(S2, user(), tool_use())  # same project directory, open call
        with open(path, "a") as fh:  # and a stray line naming another session inside S1's own file
            fh.write(json.dumps(dict(tool_use("x"), sessionId=S2, cwd="/elsewhere", timestamp=stamp())) + "\n")
        self.process(101, ["claude"])
        self.register(101, S1)
        self.assertEqual(self.states()[S1], ("waiting_for_input", ["process_registry", "turn_closed"]))

    def test_a_file_that_is_not_its_own_session_is_not_listed(self):
        path = self.claude(S1)
        (path.parent / f"{S2}.jsonl").write_text(json.dumps({"sessionId": S1, "cwd": "/x"}) + "\n")
        rollout = self.codex(S3)
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": S1, "cwd": "/x"}}) + "\n")
        self.assertEqual(set(self.states()), {S1})

    def test_codex_binding_and_turns(self):
        waiting = self.codex(S1, event("task_started"), item("function_call", call_id="c1"))
        self.codex(S2, event("task_started"), item("function_call", call_id="c2"),
                   item("function_call_output", call_id="c2"), event("task_complete"))
        self.codex(S3, event("task_started"))
        working = self.home / ".codex" / "sessions" / "2026" / "01" / "02" / f"rollout-2026-01-02T03-04-05-{S3}.jsonl"
        self.process(300, ["codex"], opens=waiting)
        self.process(301, ["/opt/example/bin/codex"], opens=working)
        self.process(302, ["codex", "app-server", "proxy"])  # hosts no session
        states = self.states()
        self.assertEqual(states[S1], ("needs_attention", ["process_open_file", "tool_call_pending"]))
        self.assertEqual(states[S2], ("exited", ["no_process"]))
        self.assertEqual(states[S3], ("running", ["process_open_file", "turn_open"]))

    def test_a_codex_home_behind_a_symlink_still_binds_its_process(self):
        elsewhere = self.base / "codex-store"
        elsewhere.mkdir()
        (self.home / ".codex").symlink_to(elsewhere)
        rollout = self.codex(S1, event("task_started"))
        self.process(300, ["codex"], opens=rollout.resolve())  # the kernel names the resolved path
        self.assertEqual(self.states()[S1], ("running", ["process_open_file", "turn_open"]))
        self.assertEqual(self.codes(self.run_json("agent", "resume", S1, code=3)), ["session_already_live"])

    def test_an_unbound_codex_process_makes_exit_unprovable(self):
        self.codex(S1, event("task_started"), event("task_complete"))
        self.process(300, ["codex"])
        self.assertEqual(self.states()[S1], ("unknown", ["harness_process_unbound"]))

    def test_a_command_line_id_is_not_current_evidence(self):
        for make, harness in ((self.codex, "codex"), (self.claude, "claude-code")):
            session_id = S1 if harness == "codex" else S2
            make(session_id)
        self.codex(S3)
        self.process(300, ["codex", "resume", S1])  # may have switched since
        self.process(301, ["claude", "--resume", S2])
        states = self.states()
        self.assertEqual(states[S1], ("unknown", ["process_argv"]))
        self.assertEqual(states[S2], ("unknown", ["process_argv"]))
        self.assertEqual(states[S3], ("unknown", ["harness_process_unbound"]))  # it may have switched to this
        self.assertEqual(self.ygg("agent", "resume", S1).returncode, 0)
        self.assertEqual(self.ran()[0]["argv"], ["codex", "resume", S1])

    def test_a_process_holding_another_rollout_does_not_hold_the_named_one(self):
        self.codex(S1)
        other = self.codex(S2)
        self.process(300, ["codex", "resume", S1], opens=other)  # switched from S1 to S2
        states = self.states()
        self.assertEqual(states[S1], ("exited", ["no_process"]))
        self.assertEqual(states[S2][1][0], "process_open_file")

    def test_a_launcher_that_hosts_no_session_leaves_exit_provable(self):
        self.claude(S1)
        self.process(300, ["claude", "--dangerously-skip-permissions", "remote-control"])
        self.assertEqual(self.states()[S1], ("exited", ["no_process"]))

    def test_no_process_table_reads_unknown(self):
        self.claude(S1)
        os.environ["YGG_PROC_ROOT"] = str(self.base / "absent")
        self.assertEqual(self.states()[S1], ("unknown", ["process_table_unavailable"]))

    def test_no_part_of_a_path_leaves_the_host(self):
        secret = self.work("client-acme-merger")
        self.claude(S1, cwd=secret)
        self.claude(S2, cwd=self.home)
        self.codex(S3, cwd=str(secret) + "/")  # the same directory, spelled differently
        result = self.ygg("agent", "ls", "--json")
        rows = {r["session_id"]: r for r in json.loads(result.stdout)["data"]["sessions"]}
        for row in rows.values():
            self.assertRegex(row["workspace"], r"^ws-[0-9a-f]{12}$")
        self.assertEqual(rows[S1]["workspace"], rows[S3]["workspace"])
        self.assertNotEqual(rows[S1]["workspace"], rows[S2]["workspace"])
        text = self.ygg("agent", "ls").stdout + self.ygg("agent", "inspect", S1).stdout
        text += self.ygg("agent", "resume", S1, "--dry-run").stdout
        cache = ygg_agent.facts_path(self.root).read_text()
        for sink in (result.stdout, text, cache):
            self.assertNotIn("client-acme", sink)
            self.assertNotIn(str(self.base), sink)
        self.assertIn(rows[S1]["workspace"], text)  # one representation, on the wire and on screen

    def test_a_label_is_only_the_hash_form(self):
        self.assertEqual(ygg_agent.workspace_label(None), "unknown")
        self.assertEqual(ygg_agent.workspace_label("/home/user/a/../b"), ygg_agent.workspace_label("/home/user/b"))
        row = {"host": "host-a", "harness": "codex", "session_id": S1, "handle": "ygg_" + "0" * 16,
               "started_at": None, "last_activity_at": None, "attention": "exited", "evidence": []}
        for bad in ("client-site", "~", "ws-0123", "ws-0123456789AB", "ws-0123456789abc"):
            with self.assertRaises(ValueError, msg=bad):
                ygg_agent.validate_data({"sessions": [dict(row, workspace=bad)]})
        ygg_agent.validate_data({"sessions": [dict(row, workspace="ws-0123456789ab")]})

    def test_inspect_by_prefix_handle_and_typed_reference(self):
        self.claude(S1)
        row = self.run_json("agent", "inspect", S1[:13])["data"]["sessions"][0]
        for ref in (row["handle"], f"session:claude-code:{S1}", S1):
            self.assertEqual(self.run_json("agent", "inspect", ref)["data"]["sessions"][0]["session_id"], S1)
        self.assertEqual(self.codes(self.run_json("agent", "inspect", f"session:codex:{S1}", code=3)),
                         ["not_found"])
        self.assertEqual(self.ygg("agent", "inspect", "0190").returncode, 2)
        text = self.ygg("agent", "inspect", S1)
        self.assertIn("evidence: no_process", text.stdout)

    def test_an_unreadable_store_is_not_an_empty_one(self):
        projects = self.claude(S1).parent.parent
        projects.chmod(0)
        self.addCleanup(projects.chmod, 0o700)
        doc = self.run_json("agent", "ls", code=3)
        self.assertEqual(self.codes(doc), ["store_unreadable"])
        self.assertNotEqual(doc["coverage"][0]["quality"], "live")


class FactsCacheTests(AgentBase):
    """What a transcript said is kept between scans; the file's identity decides
    whether it is still true."""

    def scan(self, harnesses=ygg_agent.HARNESSES, **kwargs) -> tuple[dict, int]:
        """-> ({session id: row}, number of transcripts whose bytes were read)."""
        with mock.patch.object(ygg_agent, "read_ends", wraps=ygg_agent.read_ends) as reads:
            rows, _, _ = ygg_agent.scan_host(self.root, "host-a", "host-id-a", harnesses, **kwargs)
        return {r["session_id"]: r for r in rows}, reads.call_count

    def cached(self) -> dict:
        return json.loads(ygg_agent.facts_path(self.root).read_text())["sessions"]

    def test_an_unchanged_store_is_not_read_again(self):
        self.claude(S1)
        self.codex(S3, event("task_started"))
        empty = self.claude(S2)
        empty.write_text("")  # not a session; that answer is kept too
        first, reads = self.scan()
        self.assertEqual((sorted(first), reads), ([S1, S3], 3))
        self.assertEqual(self.scan(), (first, 0))
        path = ygg_agent.facts_path(self.root)
        self.assertEqual((path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777), (0o600, 0o700))

    def test_each_part_of_the_validator_invalidates_the_entry(self):
        self.claude(S1)
        self.claude(S2)
        self.scan()
        for index, field in enumerate(("st_dev", "st_ino", "st_size", "st_mtime_ns")):
            doc = json.loads(ygg_agent.facts_path(self.root).read_text())
            doc["sessions"][f"claude-code:{S1}"][0][index] += 1
            ygg_agent.facts_path(self.root).write_text(json.dumps(doc))
            self.assertEqual(self.scan()[1], 1, field)
            self.assertEqual(self.scan()[1], 0, field)

    def test_a_grown_or_replaced_transcript_is_read_again(self):
        path = self.claude(S1, user())
        self.assertEqual(self.scan()[0][S1]["attention"], "exited")
        self.process(101, ["claude"])
        self.register(101, S1)
        self.assertEqual(self.scan()[0][S1]["attention"], "running")
        with open(path, "a") as fh:
            fh.write(json.dumps(dict(said(), sessionId=S1, timestamp=stamp())) + "\n")
        rows, reads = self.scan()
        self.assertEqual((rows[S1]["attention"], reads), ("waiting_for_input", 1))
        before = path.stat()
        other = path.with_suffix(".new")
        other.write_bytes(path.read_bytes())
        os.utime(other, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(other, path)  # same size and time, another file
        self.assertEqual(self.scan()[1], 1)

    def test_liveness_is_observed_on_every_scan(self):
        self.claude(S1, user(), tool_use())
        self.assertEqual(self.scan()[0][S1]["attention"], "exited")
        self.process(101, ["claude"])
        self.register(101, S1, status="busy")
        rows, reads = self.scan()
        self.assertEqual((rows[S1]["attention"], reads), ("running", 0))
        (self.proc["local"] / "101" / "stat").unlink()
        rows, reads = self.scan()
        self.assertEqual((rows[S1]["attention"], rows[S1]["evidence"], reads), ("exited", ["process_dead"], 0))

    def test_a_deleted_transcript_leaves_the_listing_and_the_cache(self):
        path = self.claude(S1)
        self.claude(S2)
        self.scan()
        path.unlink()
        rows, reads = self.scan()
        self.assertEqual((list(rows), reads), ([S2], 0))
        self.assertEqual(list(self.cached()), [f"claude-code:{S2}"])

    def test_a_narrower_scan_keeps_what_it_did_not_ask_for(self):
        self.claude(S1)
        self.claude(S2)
        self.codex(S3)
        self.scan()
        self.assertEqual(self.scan(match=S1)[1], 0)
        self.assertEqual(self.scan(harnesses=("codex",))[1], 0)
        self.assertEqual(self.scan(limit=1, after=("claude-code", S1))[1], 0)
        self.assertEqual(len(self.cached()), 3)

    def test_a_cache_that_cannot_be_trusted_is_rebuilt(self):
        self.claude(S1)
        first, _ = self.scan()
        path = ygg_agent.facts_path(self.root)
        good = path.read_text()
        key = f"claude-code:{S1}"
        valid = json.loads(good)["sessions"][key][0]
        for bad in ("", "{", "[]", "null", "\udcff", "[" * 100000, good[:-9],
                    json.dumps({"schema": 0, "sessions": json.loads(good)["sessions"]}),
                    json.dumps({"schema": ygg_agent.FACTS_SCHEMA, "sessions": []}),
                    json.dumps({"schema": ygg_agent.FACTS_SCHEMA, "sessions": {key: [valid, {"cwd": 1}]}}),
                    json.dumps({"schema": ygg_agent.FACTS_SCHEMA, "sessions": {key: [valid, dict(
                        json.loads(good)["sessions"][key][1], workspace="client-site")]}}),
                    json.dumps({"schema": ygg_agent.FACTS_SCHEMA, "sessions": {key: valid}})):
            path.write_bytes(bad.encode("utf-8", "surrogateescape"))
            self.assertEqual(self.scan(), (first, 1), bad[:80])
            self.assertEqual(path.read_text(), good, bad[:80])
        with mock.patch.object(os, "getuid", return_value=os.getuid() + 1):
            self.assertEqual(ygg_agent.load_facts(self.root), {})

    def test_a_cache_that_cannot_be_written_does_not_fail_the_scan(self):
        self.claude(S1)
        ygg_agent.facts_path(self.root).mkdir(parents=True)
        for _ in range(2):
            rows, reads = self.scan()
            self.assertEqual((list(rows), reads), ([S1], 1))

    def test_a_scan_cut_short_keeps_what_it_had_read(self):
        for session_id in (S1, S2, S3):
            self.claude(session_id)
        real = ygg_agent.read_ends

        def cut_off(path):
            if path.stem == S3:
                raise KeyboardInterrupt
            return real(path)

        with mock.patch.object(ygg_agent, "CHECKPOINT_SECONDS", 0), \
                mock.patch.object(ygg_agent, "read_ends", cut_off), self.assertRaises(KeyboardInterrupt):
            ygg_agent.scan_host(self.root, "host-a", "host-id-a", ygg_agent.HARNESSES)
        self.assertEqual(self.scan()[1], 1)

    def test_listing_does_not_create_a_root(self):
        self.claude(S1)
        absent = self.base / "no-root"
        rows, _, _ = ygg_agent.scan_host(absent, "host-a", "local", ygg_agent.HARNESSES)
        self.assertEqual([r["session_id"] for r in rows], [S1])
        self.assertFalse(absent.exists())

    def test_thousands_of_quiet_transcripts_are_read_once(self):
        ids = [f"0192cccc-0000-4000-8000-{n:012x}" for n in range(3000)]
        for session_id in ids:
            self.codex(session_id, event("task_started"), event("task_complete"))
        first, reads = self.scan()
        self.assertEqual((len(first), reads), (3000, 3000))
        self.assertEqual(self.scan(), (first, 0))


class LocalResumeTests(AgentBase):
    def test_resume_runs_exactly_the_selected_session_in_its_directory(self):
        wanted, other = self.work("wanted"), self.work("other")
        self.claude(S1, cwd=wanted)
        self.claude(S2, cwd=other)
        env = {"CLAUDE_CONFIG_DIR": "/tmp/elsewhere", "CODEX_HOME": "/tmp/elsewhere", "YGG_REMOTE_HOP": "1"}
        result = self.ygg("agent", "resume", S1[:13], env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.ran(), [{"argv": ["claude", "--resume", S1], "cwd": str(wanted), "env": []}])

    def test_codex_resume_and_the_clis_exit_code(self):
        self.codex(S3, cwd=self.work("tool"))
        (self.home / "cli.fail").touch()
        self.assertEqual(self.ygg("agent", "resume", S3).returncode, 7)
        self.assertEqual(self.ran()[0]["argv"], ["codex", "resume", S3])

    def test_a_moved_session_resumes_from_the_directory_it_is_filed_under(self):
        first, second = self.work("first"), self.work("second")
        path = self.claude(S1, cwd=first, filed_under=second)
        with open(path, "a") as fh:
            fh.write(json.dumps(dict(said(), sessionId=S1, cwd=str(second), timestamp=stamp())) + "\n")
        self.assertEqual(self.ygg("agent", "resume", S1).returncode, 0)
        self.assertEqual(self.ran()[0]["cwd"], str(second))

    def test_concurrent_resume_is_refused_and_the_lock_ends_with_the_cli(self):
        self.claude(S1)
        hold = self.home / "cli.hold"
        hold.touch()
        first = subprocess.Popen([sys.executable, "-B", str(self.entry_script), "agent", "resume", S1],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (hold.unlink(missing_ok=True), first.wait(timeout=30)))
        deadline = time.time() + 30
        while not self.ran() and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.codes(self.run_json("agent", "resume", S1, code=3)), ["resume_locked"])
        self.assertEqual(len(self.ran()), 1)
        hold.unlink()
        self.assertEqual(first.wait(timeout=30), 0)
        self.assertEqual(self.ygg("agent", "resume", S1).returncode, 0)

    def test_a_session_with_a_live_process_is_not_opened_twice(self):
        self.claude(S1)
        self.process(101, ["claude"])
        self.register(101, S1)
        self.assertEqual(self.codes(self.run_json("agent", "resume", S1, code=3)), ["session_already_live"])
        self.assertEqual(self.ran(), [])

    def test_an_unreadable_codex_descriptor_refuses_instead_of_opening_twice(self):
        self.codex(S3, cwd=self.work("tool"))
        self.process(103, ["codex"])
        (self.proc["local"] / "103" / "fd" / "8").write_text("")  # readlink fails with EINVAL
        self.assertEqual(self.codes(self.run_json("agent", "resume", S3, code=3)),
                         ["session_liveness_unresolved"])
        self.assertEqual(self.ran(), [])

    def test_an_unreadable_command_line_refuses_instead_of_opening_twice(self):
        self.codex(S3, cwd=self.work("tool"))
        self.process(103, ["codex"])
        (self.proc["local"] / "103" / "cmdline").unlink()
        (self.proc["local"] / "103" / "cmdline").mkdir()  # reading it fails with EISDIR, not absence
        self.assertEqual(self.codes(self.run_json("agent", "resume", S3, code=3)),
                         ["session_liveness_unresolved"])
        self.assertEqual(self.ran(), [])

    def test_a_vanished_directory_refuses(self):
        self.claude(S1, cwd=self.home / "work" / "gone")
        self.assertEqual(self.codes(self.run_json("agent", "resume", S1, code=3)), ["session_cwd_missing"])
        self.assertEqual(self.ran(), [])

    def test_the_owning_half_has_no_dry_run(self):
        self.claude(S1)
        result = self.ygg("agent", "resume", f"session:claude-code:{S1}", "--local", "--dry-run", "--json")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        json.loads(result.stdout)
        self.assertFalse((self.root / "run" / "locks").exists())

    def test_a_session_that_cannot_be_examined_blocks_a_unique_match(self):
        self.claude(S1, cwd=self.work("readable"))
        hidden = self.claude(S2, cwd=self.work("hidden")).parent
        hidden.chmod(0o400)  # names can be listed, the file cannot be stat'ed
        self.addCleanup(hidden.chmod, 0o700)
        doc = self.run_json("agent", "resume", "0190aaaa", code=3)
        self.assertEqual(self.codes(doc), ["incomplete_coverage_cannot_prove_uniqueness", "store_unreadable"])
        self.assertEqual(self.ran(), [])

    def test_dry_run_runs_nothing(self):
        self.claude(S1)
        plan = self.run_json("agent", "resume", S1, "--dry-run")["data"]["plan"]
        self.assertEqual((plan["via"], plan["argv"]), ("local", ["claude", "--resume", S1]))
        self.assertIn("would run", self.ygg("agent", "resume", S1, "--dry-run").stdout)
        self.assertEqual(self.ran(), [])

    def test_the_owning_half_refuses_the_wrong_host(self):
        self.claude(S1)
        doc = self.run_json("agent", "resume", f"session:claude-code:{S1}", "--local",
                            "--expect-host-id", "some-other-id", code=3)
        self.assertEqual(self.codes(doc), ["host_id_mismatch"])
        self.assertEqual(self.ran(), [])


S4 = "0191bbbb-4444-4000-8000-000000000004"


class LivenessCoverageTests(AgentBase):
    """Every read the liveness scan makes, failed one at a time. A failure that
    is not absence makes that harness's coverage unavailable: its sessions
    read unknown, resume refuses, status reports the host unobserved. Absence
    is skipped. Nothing latches into the next scan."""

    BOTH = ("claude-code", "codex")
    # site -> (path the fault hits, harnesses an I/O error must blind)
    SITES = {
        "proc_listing": ("proc", BOTH),
        "registry_listing": ("home/.claude/sessions", ("claude-code",)),
        "registry_file": ("home/.claude/sessions/101.json", ("claude-code",)),
        "registry_pid_stat": ("proc/101/stat", ("claude-code",)),
        "pid_status": ("proc/300", BOTH),
        "cmdline": ("proc/300/cmdline", BOTH),
        "codex_fd_listing": ("proc/300/fd", ("codex",)),
        "codex_fd_link": ("proc/300/fd/9", ("codex",)),
    }

    def setUp(self):
        super().setUp()
        self.claude(S1)                       # live, registered
        self.claude(S2)                       # not running
        held = self.codex(S3, event("task_started"))  # live, rollout held open
        self.codex(S4)                        # not running
        self.process(101, ["claude"])
        self.register(101, S1, status="busy")
        self.process(300, ["codex"], opens=held)
        self.where = {"proc": self.proc["local"], "home": self.home}

    def target(self, site) -> str:
        head, _, rest = self.SITES[site][0].partition("/")
        return str(self.where[head] / rest) if rest else str(self.where[head])

    def inject(self, site, exc):
        """Raise `exc` from whichever primitive the scan uses on that path."""
        target, real = self.target(site), {}

        def failing(name, original):
            real[name] = original

            def call(path, *args, **kwargs):
                if str(path) == target:
                    raise exc
                return original(path, *args, **kwargs)
            return call

        return [mock.patch.object(os, "listdir", failing("listdir", os.listdir)),
                mock.patch.object(os, "readlink", failing("readlink", os.readlink)),
                mock.patch.object(os, "stat", failing("stat", os.stat)),
                mock.patch.object(Path, "read_bytes", failing("read_bytes", Path.read_bytes)),
                mock.patch.object(Path, "stat", failing("pstat", Path.stat))]

    def observe(self, site, exc):
        patches = self.inject(site, exc)
        for patch in patches:
            patch.start()
        try:
            seen = ygg_agent.observe_processes(self.home)
            rows, _, blind = ygg_agent.scan_host(self.root, "host-a", "host-id-a", ygg_agent.HARNESSES)
            status = ygg_v1._local_row(self.root, "host-a", "n-1", time.time())
            resumed = {}
            for harness, session_id in (("claude-code", S2), ("codex", S4)):
                with mock.patch.object(ygg_agent, "_run_foreground", return_value=0) as run:
                    try:
                        ygg_agent._resume_here(self.root, {"ref": f"session:{harness}:{session_id}"})
                        resumed[harness] = "launched" if run.called else "no-launch"
                    except ygg_v1.V1Error as error:
                        resumed[harness] = error.error_code
        finally:
            for patch in patches:
                patch.stop()
        return seen, {r["session_id"]: (r["attention"], r["evidence"]) for r in rows}, blind, status, resumed

    def assert_complete_again(self):
        seen = ygg_agent.observe_processes(self.home)
        self.assertTrue(all(seen[h] is not None for h in ygg_agent.HARNESSES))
        self.assertEqual(self.states()[S1][0], "running")
        self.assertEqual(self.states()[S3][0], "running")

    def test_an_io_error_at_any_read_makes_that_harness_unavailable(self):
        owner = {S1: "claude-code", S2: "claude-code", S3: "codex", S4: "codex"}
        for site, (_, harnesses) in self.SITES.items():
            with self.subTest(site=site):
                seen, states, blind, (row, cov, errors), resumed = self.observe(site, OSError(5, "I/O error"))
                self.assertEqual(blind, harnesses)
                for harness in ygg_agent.HARNESSES:
                    self.assertEqual(seen[harness] is None, harness in harnesses)
                    expected = "session_liveness_unresolved" if harness in harnesses else "launched"
                    self.assertEqual(resumed[harness], expected)
                for session_id, harness in owner.items():
                    if harness in harnesses:
                        self.assertEqual(states[session_id], ("unknown", ["process_table_unavailable"]))
                    else:
                        self.assertNotIn("process_table_unavailable", states[session_id][1])
                self.assertEqual((row["error_code"], row["sessions_summary"], cov["quality"]),
                                 ("session_liveness_unresolved", "unknown", "unknown"))
                self.assertEqual([e["error_code"] for e in errors], ["session_liveness_unresolved"])
                self.assert_complete_again()

    def test_absence_at_any_read_is_skipped(self):
        for site in self.SITES:
            for exc in (FileNotFoundError(2, "gone"), ProcessLookupError(3, "gone")):
                with self.subTest(site=site, exc=type(exc).__name__):
                    seen, states, blind, (row, cov, errors), resumed = self.observe(site, exc)
                    if site == "proc_listing":  # a missing process table is not an empty one
                        self.assertEqual(blind, self.BOTH)
                        continue
                    self.assertEqual((blind, errors, cov["quality"]), ((), [], "live"))
                    self.assertEqual(resumed, {"claude-code": "launched", "codex": "launched"})
                    self.assertIsNone(row["error_code"])

    def test_a_half_written_registry_entry_blinds_only_while_its_pid_lives(self):
        (self.home / ".claude" / "sessions" / "101.json").write_text('{"pid": 101, "sessionId"')
        seen = ygg_agent.observe_processes(self.home)
        self.assertIsNone(seen["claude-code"])
        self.assertIsNotNone(seen["codex"])
        self.assertEqual(self.states()[S2], ("unknown", ["process_table_unavailable"]))
        self.assertEqual(self.codes(self.run_json("agent", "resume", S2, code=3)), ["session_liveness_unresolved"])
        self.assertEqual(self.run_json("status", code=3)["errors"][0]["error_code"], "session_liveness_unresolved")
        self.assertEqual(self.ran(), [])
        for path in (self.proc["local"] / "101").rglob("*"):
            path.unlink() if not path.is_dir() else None
        for path in sorted((self.proc["local"] / "101").rglob("*"), reverse=True):
            path.rmdir()
        (self.proc["local"] / "101").rmdir()  # its pid is gone: the leftover is passed over
        self.assertIsNotNone(ygg_agent.observe_processes(self.home)["claude-code"])
        self.assertEqual(self.ygg("agent", "resume", S2).returncode, 0)

    def test_a_missing_process_table_refuses_resume(self):
        os.environ["YGG_PROC_ROOT"] = str(self.base / "absent")
        self.assertEqual(self.codes(self.run_json("agent", "resume", S2, code=3)), ["session_liveness_unresolved"])
        self.assertEqual(self.codes(self.run_json("agent", "resume", S4, code=3)), ["session_liveness_unresolved"])
        self.assertEqual(self.ran(), [])


class FleetTests(AgentBase):
    PEERS = ("host-b", "host-c")

    def setUp(self):
        super().setUp()
        for alias in self.PEERS:
            self.enroll(alias)

    def test_a_peer_that_cannot_observe_liveness_is_not_counted(self):
        self.codex(S2, host="host-b")
        self.proc["host-b"].rmdir()  # the peer's process table cannot be listed
        doc = self.run_json("status", code=3)
        rows = {h["name"]: h for h in doc["data"]["hosts"]}
        self.assertEqual((rows["host-b"]["error_code"], rows["host-b"]["sessions_summary"]),
                         ("session_liveness_unresolved", "unknown"))
        self.assertIn(("host-b", "session_liveness_unresolved"),
                      {(e["source"], e["error_code"]) for e in doc["errors"]})
        listed = {r["session_id"]: r for r in self.run_json("agent", "ls")["data"]["sessions"]}
        self.assertEqual(listed[S2]["attention"], "unknown")
        refused = self.ygg("agent", "resume", S2)  # the owning host's half refuses over the terminal
        self.assertEqual(refused.returncode, 3, refused.stdout + refused.stderr)
        self.assertIn(ygg_v1.ERROR_CATALOG["session_liveness_unresolved"], refused.stderr)
        self.assertEqual(self.ran("host-b"), [])

    def test_ls_lists_every_host(self):
        self.claude(S1)
        self.codex(S2, host="host-b")
        self.claude(S3, host="host-c")
        doc = self.run_json("agent", "ls")
        self.assertEqual({(r["host"], r["session_id"]) for r in doc["data"]["sessions"]},
                         {(ygg_v1.default_self_name(), S1), ("host-b", S2), ("host-c", S3)})
        self.assertEqual(sorted(r["session_id"] for r in doc["data"]["sessions"]), [S1, S2, S3])
        self.assertEqual({c["quality"] for c in doc["coverage"]}, {"live"})
        only = self.run_json("agent", "ls", "--host", "host-b", "--harness", "codex")["data"]["sessions"]
        self.assertEqual([(r["host"], r["session_id"]) for r in only], [("host-b", S2)])

    def test_a_listing_longer_than_one_page_is_complete(self):
        total = ygg_agent.PAGE_ROWS + 5
        cwd = self.work(host="host-b")
        ids = ["0193dddd-0000-4000-8000-%012d" % n for n in range(total)]
        for session_id in ids:
            self.claude(session_id, host="host-b", cwd=cwd)
        self.codex(S1, host="host-b")  # sorts after every page of claude-code
        doc = self.run_json("agent", "ls", "--host", "host-b")
        self.assertEqual(sorted(r["session_id"] for r in doc["data"]["sessions"]), sorted(ids + [S1]))
        self.assertEqual(sum("--after" in c["command"] for c in self.ssh_calls()), 2)

    def test_ambiguous_prefix_refuses(self):
        self.claude(S1)
        self.claude(S2, host="host-b")
        doc = self.run_json("agent", "resume", "0190aaaa", code=3)
        self.assertEqual(self.codes(doc), ["ambiguous_reference"])
        self.assertEqual(sorted(r["session_id"] for r in doc["data"]["sessions"]), [S1, S2])
        self.assertEqual(self.ran() + self.ran("host-b"), [])

    def test_unreachable_host_refuses_even_with_one_match(self):
        self.claude(S1)
        self.peer_state("host-c")["down"] = True
        self.save()
        for verb in ("resume", "inspect"):
            doc = self.run_json("agent", verb, S1, code=3)
            self.assertEqual(self.codes(doc),
                             ["incomplete_coverage_cannot_prove_uniqueness", "host_unreachable"])
        self.assertEqual(self.ran(), [])
        listing = self.run_json("agent", "ls", code=3)
        self.assertEqual({c["source"]: c["quality"] for c in listing["coverage"]}["host-c"], "unreachable")
        self.assertIn("coverage incomplete", self.ygg("agent", "ls").stderr)
        # pinning the host that does answer removes the doubt
        self.assertEqual(self.ygg("agent", "resume", S1, "--host", "host-b").returncode, 3)
        self.run_json("agent", "inspect", S1, "--host", ygg_v1.default_self_name())

    def test_remote_resume_runs_on_the_owning_host(self):
        remote = self.work("remote-project", host="host-b")
        self.claude(S1, host="host-b", cwd=remote)
        # the stand-in ssh forwards stdin to its end, so give it one
        result = self.ygg("agent", "resume", S1[:13], env={"CLAUDE_CONFIG_DIR": "/tmp/elsewhere"}, input="")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.ran("host-b"), [{"argv": ["claude", "--resume", S1], "cwd": str(remote), "env": []}])
        self.assertEqual(self.ran() + self.ran("host-c"), [])
        last = self.ssh_calls()[-1]
        self.assertIn("-t", last["argv"])
        self.assertIn("--expect-host-id host-id-host-b", last["command"])
        self.assertNotIn(str(remote), last["command"])

    def test_a_peer_without_the_verb_is_incomplete_coverage(self):
        self.claude(S1)
        self.peer_state("host-c").update(override_stdout="", override_rc=3)
        self.save()
        doc = self.run_json("agent", "ls", code=3)
        self.assertEqual(self.codes(doc), ["contract_hash_mismatch"])
        self.assertEqual([r["session_id"] for r in doc["data"]["sessions"]], [S1])


class StatusCountTests(AgentBase):
    PEERS = ("host-b",)

    def setUp(self):
        super().setUp()
        self.enroll("host-b")

    def counts(self, **nonzero) -> dict:
        return dict(ygg_v1.empty_sessions_summary(), **nonzero)

    def rows(self, doc) -> dict:
        return {("peer" if h["name"] == "host-b" else "local"): h for h in doc["data"]["hosts"]}

    def test_status_counts_each_hosts_own_scan_and_a_healthy_fleet_exits_0(self):
        self.claude(S1)                                        # no process: exited
        self.claude(S2, user(), tool_use())
        self.process(101, ["claude"])
        self.register(101, S2)                                 # an unanswered call: needs a person
        self.claude(S3, host="host-b")
        for _ in range(2):  # the second ask must not fall back to a cache that cannot say `live`
            result = self.ygg("status", "--json")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            doc = json.loads(result.stdout)
            self.assertEqual({c["quality"] for c in doc["coverage"]}, {"live"})
            self.assertEqual(self.rows(doc)["local"]["sessions_summary"], self.counts(exited=1, needs_attention=1))
            self.assertEqual(self.rows(doc)["peer"]["sessions_summary"], self.counts(exited=1))
            self.assertEqual(doc["data"]["totals"]["sessions_summary"], self.counts(exited=2, needs_attention=1))
            self.assertEqual(doc["data"]["totals"]["leases_active"], "unknown")
            for private in (S1, S2, S3, "project", str(self.home), str(self.home_of("host-b"))):
                self.assertNotIn(private, result.stdout)
        self.assertIn("dispatch=off sessions=needs_attention:1,exited:1", self.ygg("status").stdout)

    def test_a_scan_that_cannot_run_reads_unknown_never_zero(self):
        for host in ("local", "host-b"):
            self.claude(S1, host=host)
        for broken, other in (("local", "peer"), ("peer", "local")):
            projects = self.home_of("local" if broken == "local" else "host-b") / ".claude" / "projects"
            projects.chmod(0)
            self.addCleanup(projects.chmod, 0o700)
            doc = self.run_json("status", "--refresh", code=3)
            rows = self.rows(doc)
            self.assertEqual((rows[broken]["sessions_summary"], rows[broken]["error_code"]),
                             ("unknown", "store_unreadable"), broken)
            self.assertEqual(self.codes(doc), ["store_unreadable"])
            self.assertEqual(sorted((c["quality"], c["reason"]) for c in doc["coverage"]),
                             [("live", "ok"), ("unknown", "store_unreadable")])
            self.assertEqual(rows[other]["sessions_summary"], self.counts(exited=1))
            self.assertEqual(doc["data"]["totals"]["sessions_summary"], self.counts(exited=1))
            projects.chmod(0o700)
        for host in ("local", "host-b"):
            projects = self.home_of(host) / ".claude" / "projects"
            projects.chmod(0)
            self.addCleanup(projects.chmod, 0o700)
        doc = self.run_json("status", "--refresh", code=3)
        self.assertEqual(doc["data"]["totals"]["sessions_summary"], "unknown")

if __name__ == "__main__":
    unittest.main()
