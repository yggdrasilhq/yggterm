#!/usr/bin/env python3
"""ygg-auth renewal: a writer can renew while it is being run over ssh from stdin, a native CLI
on the writer defers renewal without blocking a still-valid token, and capture elects one writer.

    python3 tests/test_ygg_auth_renewal.py [--script <path to ygg-auth.py>]

Every account is invented. The piped screens run the script for real: a stand-in `ssh` on PATH
runs the remote command line against a second temporary home, and a stand-in provider answers the
refresh grant through `sitecustomize`. Nothing leaves the temporary directory.
"""
import base64
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

SCRIPT = Path(__file__).resolve().parents[1] / "ygg-auth.py"
if "--script" in sys.argv:
    at = sys.argv.index("--script")
    SCRIPT = Path(sys.argv[at + 1]).resolve()
    del sys.argv[at:at + 2]

EMAIL = "team@example.test"
SLUG = "team_example.test"
ACCOUNT = "acct-test-0001"
HOUR = 3600

FAKE_SSH = """#!{python}
import json, os, subprocess, sys
args = sys.argv[1:]
while args and args[0] == "-o":
    args = args[2:]
dest, command = args[0], args[1]
hosts = json.load(open({hosts!r}))
if dest not in hosts:
    sys.exit(255)
sys.exit(subprocess.run(["/bin/sh", "-c", command], env=hosts[dest]).returncode)
"""

FAKE_PROVIDER = """
import io, json, os, urllib.request

def urlopen(request, *args, **kwargs):
    if not request.full_url.endswith("/oauth/token"):
        raise OSError("no network in this test")
    with open(os.environ["FAKE_PROVIDER_LOG"], "a") as log:
        log.write(os.environ["HOME"] + chr(10))
    with open(os.environ["FAKE_PROVIDER_REPLY"], "rb") as reply:
        return io.BytesIO(reply.read())

urllib.request.urlopen = urlopen
"""


def b64u(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def jwt(claims):
    return f"{b64u({'alg': 'none'})}.{b64u(claims)}.sig"


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def access_token(seconds_left):
    return jwt({"exp": int(time.time() + seconds_left),
                "https://api.openai.com/auth": {"chatgpt_account_id": ACCOUNT}})


def record(grant, seconds_left, refreshed_ago=7 * 86400):
    return {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
            "tokens": {"id_token": jwt({"email": EMAIL, "https://api.openai.com/auth": {
                           "chatgpt_account_id": ACCOUNT, "chatgpt_plan_type": "plus"}}),
                       "access_token": access_token(seconds_left),
                       "refresh_token": grant, "account_id": ACCOUNT},
            "last_refresh": iso(time.time() - refreshed_ago)}


def write_json(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc))
    path.chmod(0o600)


class PipedRenewalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ygg-renewal-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        hosts_file = self.root / "hosts.json"
        ssh = self.root / "bin/ssh"
        ssh.parent.mkdir()
        ssh.write_text(FAKE_SSH.format(python=sys.executable, hosts=str(hosts_file)))
        ssh.chmod(0o755)
        (self.root / "stub").mkdir()
        (self.root / "stub/sitecustomize.py").write_text(FAKE_PROVIDER)
        self.log = self.root / "provider.log"
        self.minted = access_token(10 * 86400)
        write_json(self.root / "reply.json", {"access_token": self.minted, "refresh_token": "grant-two"})
        self.env = {}
        for name in ("writer-host", "reader-host"):
            home = self.root / name
            (home / "store").mkdir(parents=True)
            (home / "codex").mkdir()
            (home / "store/.host-alias").write_text(name)
            (home / "store/.fleet-hosts").write_text("writer-host,reader-host")
            self.env[name] = {
                "HOME": str(home), "YGG_AUTH_HOME": str(home / "store"), "CODEX_HOME": str(home / "codex"),
                "PATH": f"{ssh.parent}:/usr/bin:/bin", "PYTHONPATH": str(self.root / "stub"),
                "FAKE_PROVIDER_LOG": str(self.log), "FAKE_PROVIDER_REPLY": str(self.root / "reply.json")}
        write_json(hosts_file, self.env)
        store = self.root / "writer-host/store"
        write_json(store / "codex" / f"{SLUG}.json", record("grant-one", 86400))
        write_json(store / "codex/.provenance.json", {SLUG: {"writer": "writer-host"}})

    def run_on(self, host, *argv):
        return subprocess.run([sys.executable, "-B", str(SCRIPT), "--harness", "codex", *argv],
                              env=self.env[host], capture_output=True, text=True, timeout=90)

    def stored(self, host):
        return json.loads((self.root / host / "store/codex" / f"{SLUG}.json").read_text())["tokens"]

    def assert_renewed_and_delivered(self):
        self.assertEqual(self.log.read_text().splitlines(), [self.env["writer-host"]["HOME"]],
                         "the writer, and only the writer, renews once")
        self.assertEqual(self.stored("writer-host")["refresh_token"], "grant-two")
        self.assertEqual(self.stored("reader-host")["access_token"], self.minted)
        self.assertEqual(self.stored("reader-host")["refresh_token"], "ygg-reader:writer-host")

    def test_fetch_when_the_writer_has_to_renew_first(self):
        out = self.run_on("reader-host", "fetch", "writer-host", SLUG, "--json")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assert_renewed_and_delivered()

    def test_a_piped_sync_can_send_itself_on(self):
        # what a fleet push does: the script arrives on the writer's stdin and runs `sync` there,
        # which has to ask the other hosts before it renews
        spec = importlib.util.spec_from_file_location("ygg_auth_sender", SCRIPT)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        path = os.environ.get("PATH", "")
        os.environ["PATH"] = self.env["reader-host"]["PATH"]
        self.addCleanup(os.environ.__setitem__, "PATH", path)
        proc = m.ssh_script("writer-host", ["sync", "--harness", "codex", "--now", "--json"],
                            SCRIPT.read_bytes(), timeout=90)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(b"writer_refreshed", proc.stdout)
        self.assertEqual(self.stored("writer-host")["refresh_token"], "grant-two")


class Base(unittest.TestCase):
    """The script loaded in-process against a temporary store, fleet and provider replaced."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ygg-renewal-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.update(HOME=str(root), YGG_AUTH_HOME=str(root / "store"), CODEX_HOME=str(root / "codex"))
        (root / "codex").mkdir()
        spec = importlib.util.spec_from_file_location("ygg_auth_under_test", SCRIPT)
        m = self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        m.HOSTNAME = "host-here"
        m.load_fleet_hosts = lambda: ["host-here", "host-there"]
        self.asked = []
        self.peer = {"kind": "absent"}
        m.fleet_evidence = lambda *a: (self.asked.append(a[:2]) or
                                       [{**m.local_evidence("codex", SLUG), "host": "host-here"},
                                        {**self.peer, "host": "host-there"}])

        def no_provider(_record):
            raise AssertionError("the refresh grant was presented")

        m.refresh_grant = no_provider
        self.live = root / "codex/auth.json"
        self.store = root / "store/codex" / f"{SLUG}.json"

    def writer_with_native_cli(self, seconds_left):
        rec = record("grant-one", seconds_left)
        write_json(self.live, rec)
        write_json(self.store, rec)
        self.m.stamp_provenance("codex", SLUG, record=rec, writer="host-here")

        def busy(_harness):
            raise self.m.AuthError(5, "a native codex CLI is running for this auth home (pid 0)",
                                   {"reason": "native_cli_running"})

        self.m.native_writer_hold = busy
        return rec

    def access(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = self.m.main(["--harness", "codex", "access", "--slug", SLUG, "--for-reader"])
        return rc, out.getvalue(), err.getvalue()


class HeldRenewalTests(Base):
    def test_unexpired_token_is_served_with_the_reason_while_a_native_cli_runs(self):
        rec = self.writer_with_native_cli(2 * 86400)
        rc, out, err = self.access()
        self.assertEqual(rc, 0, out + err)
        bundle = json.loads(out)
        self.assertEqual(bundle["access_token"], rec["tokens"]["access_token"])
        self.assertEqual(bundle["renewal_deferred"], "native_cli_running")
        self.assertIn("renewal deferred", err)
        self.assertNotIn("grant-one", out + err)
        self.assertEqual(json.loads(self.live.read_text()), rec, "the live file is the native CLI's")

    def test_a_sleeping_peer_has_no_say_in_serving_what_is_here(self):
        self.writer_with_native_cli(2 * 86400)
        self.peer = {"kind": "unreachable"}
        rc, out, err = self.access()
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.asked, [])

    def test_sync_reports_the_deferral_instead_of_an_error(self):
        self.writer_with_native_cli(2 * 86400)
        row = self.m.sync_lineage("codex", SLUG, b"")
        self.assertEqual(row["state"], "writer_deferred", row)
        self.assertIn("native codex CLI", row["note"])

    def test_a_token_about_to_expire_is_still_held(self):
        self.writer_with_native_cli(HOUR // 2)
        with self.assertRaises(self.m.AuthError) as ctx:
            self.m._writer_access("codex", SLUG)
        self.assertEqual(ctx.exception.details["reason"], "native_cli_running")


class CaptureElectionTests(Base):
    def capture(self):
        return self.m.cmd_capture(SimpleNamespace(harness="codex", name=None))

    def native_login(self, refreshed_ago=HOUR):
        rec = record("grant-here", 5 * 86400, refreshed_ago)
        write_json(self.live, rec)
        return rec

    def peer_writer(self, refreshed_ago):
        self.peer = {"kind": "writer", "last_refresh_epoch": time.time() - refreshed_ago}

    def assert_refused(self):
        with self.assertRaises(self.m.AuthError) as ctx:
            self.capture()
        self.assertEqual(ctx.exception.details["reason"], "writer_elsewhere")
        self.assertFalse(self.store.exists())
        self.assertIsNone(self.m.get_writer("codex", SLUG))

    def test_refused_while_a_peer_writes_a_newer_grant(self):
        self.native_login(refreshed_ago=2 * HOUR)
        self.peer_writer(refreshed_ago=HOUR)
        self.assert_refused()

    def test_refused_for_the_same_grant_already_written_elsewhere(self):
        rec = self.native_login()
        self.peer = {"kind": "writer", "last_refresh_epoch": self.m._native_epoch(rec)}
        self.assert_refused()

    def test_recapture_on_the_writer_of_record_is_allowed(self):
        rec = self.native_login()
        self.m.stamp_provenance("codex", SLUG, writer="host-here")
        self.peer = {"kind": "writer", "last_refresh_epoch": self.m._native_epoch(rec)}
        self.assertEqual(self.capture()["captured"], SLUG)

    def test_a_newer_login_here_wins(self):
        self.native_login(refreshed_ago=HOUR)
        self.peer_writer(refreshed_ago=2 * HOUR)
        self.assertEqual(self.capture()["captured"], SLUG)
        self.assertEqual(self.m.get_writer("codex", SLUG), "host-here")

    def test_an_unreachable_peer_does_not_block(self):
        self.native_login()
        self.peer = {"kind": "unreachable"}
        self.assertEqual(self.capture()["captured"], SLUG)

    def test_capturing_a_reader_copy_does_not_claim_the_writer(self):
        write_json(self.live, record("ygg-reader:host-there", 5 * 86400))
        self.capture()
        self.assertEqual(self.m.get_writer("codex", SLUG), "host-there")
        self.assertEqual(self.m.local_evidence("codex", SLUG)["kind"], "reader")


if __name__ == "__main__":
    unittest.main()
