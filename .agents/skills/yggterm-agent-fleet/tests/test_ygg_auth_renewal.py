#!/usr/bin/env python3
"""ygg-auth renewal: a writer can renew while it is being run over ssh from stdin, a native CLI
on the writer defers renewal without blocking a still-valid token, capture elects one writer and
`sync` keeps to that election, and the composer feed skips its tick while a renewal has to wait.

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
FEED = Path(__file__).resolve().parents[4] / "tools/swarmharness/composer_reader_feed.py"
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

    def test_a_refusal_reaches_the_reader_with_its_reason(self):
        (self.root / "writer-host/store/codex" / f"{SLUG}.json").unlink()
        out = self.run_on("reader-host", "fetch", "writer-host", SLUG, "--json")
        error = json.loads(out.stdout)["error"]
        self.assertEqual(error["writer_reason"], "no_lineage", out.stdout + out.stderr)

    def test_a_fetch_from_a_host_the_election_refused_does_not_make_a_second_writer(self):
        # writer-host and reader-host hold the same grant; reader-host's capture was refused,
        # which leaves it a full copy that names writer-host. A third host then fetches from it.
        hosts = json.loads((self.root / "hosts.json").read_text())
        home = self.root / "third-host"
        (home / "store").mkdir(parents=True)
        (home / "codex").mkdir()
        (home / "store/.host-alias").write_text("third-host")
        self.env["third-host"] = hosts["third-host"] = {
            **hosts["reader-host"], "HOME": str(home), "YGG_AUTH_HOME": str(home / "store"),
            "CODEX_HOME": str(home / "codex")}
        write_json(self.root / "hosts.json", hosts)
        for name in hosts:
            (self.root / name / "store/.fleet-hosts").write_text("writer-host,reader-host,third-host")
        shared = record("grant-one", 5 * 86400)          # one grant: the same refresh stamp on both
        write_json(self.root / "writer-host/store/codex" / f"{SLUG}.json", shared)
        refused = self.root / "reader-host/store/codex"
        write_json(refused / f"{SLUG}.json", shared)
        write_json(refused / ".provenance.json", {SLUG: {"writer": "writer-host"}})

        out = self.run_on("third-host", "fetch", "reader-host", SLUG, "--json")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(self.stored("third-host")["refresh_token"], "ygg-reader:writer-host")
        for name, writer in (("reader-host", "writer-host"), ("third-host", "writer-host")):
            prov = json.loads((self.root / name / "store/codex/.provenance.json").read_text())
            self.assertEqual(prov[SLUG]["writer"], writer, name)

        asked = self.run_on("reader-host", "access", "--slug", SLUG, "--for-reader", "--json")
        self.assertEqual(json.loads(asked.stdout)["error"]["reason"], "not_writer", asked.stdout)
        synced = self.run_on("reader-host", "sync", "--json")
        self.assertIn('"reader_pulled"', synced.stdout)
        self.assertNotIn("writer_fresh", synced.stdout)
        self.assertFalse(self.log.exists(), "nothing was due, so nobody renews")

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
        self.peer = {"kind": "writer", "of_record": "host-there",
                     "last_refresh_epoch": time.time() - refreshed_ago}

    def peer_claims(self, rec):
        self.peer = {"kind": "writer", "of_record": "host-there",
                     "last_refresh_epoch": self.m._native_epoch(rec)}

    def pulls(self, rec):
        """The peer answers a pull with its access to the grant in `rec`."""
        asked = []
        self.m.pull_access = lambda _h, _s, writer, _b: (asked.append(writer) or self.m.access_bundle(rec))
        return asked

    def sync(self):
        return self.m.sync_lineage("codex", SLUG, b"")

    def assert_yielded(self, row):
        self.assertEqual(row["state"], "superseded_moved", row)
        self.assertEqual(self.stored_refresh(), "ygg-reader:host-there")
        self.assertEqual(json.loads(self.live.read_text())["tokens"]["refresh_token"],
                         "ygg-reader:host-there")
        self.assertEqual(self.m.get_writer("codex", SLUG), "host-there")

    def stored_refresh(self):
        return json.loads(self.store.read_text())["tokens"]["refresh_token"]

    def assert_refused(self):
        with self.assertRaises(self.m.AuthError) as ctx:
            self.capture()
        self.assertEqual(ctx.exception.details["reason"], "writer_elsewhere")
        self.assertFalse(self.store.exists())
        self.assertEqual(self.m.get_writer("codex", SLUG), "host-there")

    def test_refused_while_a_peer_writes_a_newer_grant(self):
        self.native_login(refreshed_ago=2 * HOUR)
        self.peer_writer(refreshed_ago=HOUR)
        self.assert_refused()

    def test_refused_for_the_same_grant_already_written_elsewhere(self):
        self.peer_claims(self.native_login())
        self.assert_refused()

    def test_sync_after_an_equal_grant_refusal_holds_a_reader_copy(self):
        rec = self.native_login()
        self.peer_claims(rec)
        self.assert_refused()
        asked = self.pulls(rec)
        row = self.m.sync_lineage("codex", SLUG, b"")
        self.assertEqual(asked, ["host-there"])
        self.assertEqual(row["state"], "reader_pulled", row)
        self.assertEqual(self.stored_refresh(), "ygg-reader:host-there")
        self.assertEqual(self.m.get_writer("codex", SLUG), "host-there")

    def test_sync_after_a_refusal_does_not_claim_while_the_writer_sleeps(self):
        self.peer_claims(self.native_login())
        self.assert_refused()
        self.peer = {"kind": "unreachable"}

        def asleep(*_a):
            raise self.m.AuthError(5, "could not pull", {"reason": "pull_failed"})

        self.m.pull_access = asleep
        row = self.sync()
        self.assertEqual(row["state"], "orphan_unresolved", row)
        self.assertEqual(self.m.get_writer("codex", SLUG), "host-there")
        self.assertFalse(self.store.exists())

    def test_a_stored_copy_newer_than_the_peers_keeps_its_stamp(self):
        stored = record("grant-newer", 5 * 86400, refreshed_ago=60)
        write_json(self.store, stored)
        self.m.stamp_provenance("codex", SLUG, record=stored, writer="host-here")
        self.native_login(refreshed_ago=2 * HOUR)
        self.peer_writer(refreshed_ago=HOUR)
        with self.assertRaises(self.m.AuthError):
            self.capture()
        self.assertEqual(self.m.get_writer("codex", SLUG), "host-here")

    def test_sync_yields_a_never_claimed_login_to_the_writer_of_record(self):
        rec = self.native_login()
        self.peer_claims(rec)
        self.pulls(rec)
        self.assert_yielded(self.sync())

    def test_the_same_grant_claimed_by_nobody_is_not_taken_from_this_host(self):
        rec = self.native_login()
        self.peer = {"kind": "writer", "of_record": None, "last_refresh_epoch": self.m._native_epoch(rec)}
        asked = self.pulls(rec)
        self.assertEqual(self.capture()["captured"], SLUG)
        self.assertEqual(self.sync()["state"], "writer_fresh")
        self.assertEqual(asked, [])

    def test_recapture_on_the_writer_of_record_is_allowed(self):
        rec = self.native_login()
        self.m.stamp_provenance("codex", SLUG, writer="host-here")
        self.peer_claims(rec)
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

    def refused(self):
        rec = self.native_login()
        self.peer_claims(rec)
        self.assert_refused()
        return rec

    def test_access_does_not_serve_or_reclaim_a_declined_grant(self):
        rec = self.refused()
        write_json(self.store, rec)
        with self.assertRaises(self.m.AuthError) as ctx:
            self.m._writer_access("codex", SLUG)
        self.assertEqual(ctx.exception.details, {"reason": "not_writer", "writer": "host-there"})
        self.assertEqual(self.m.get_writer("codex", SLUG), "host-there")

    def test_capture_on_leave_does_not_reclaim_a_declined_grant(self):
        rec = self.refused()
        ident = self.m.identity_of(rec)
        with self.m.fleet_lock():
            self.m._capture_locked("codex", rec, SLUG, str(self.store), ident)
        self.assertEqual(self.m.get_writer("codex", SLUG), "host-there")
        self.assertEqual(self.stored_refresh(), "grant-here")

    def test_capture_of_a_newer_login_than_the_declined_one_claims(self):
        self.refused()
        rec = self.native_login(refreshed_ago=60)
        with self.m.fleet_lock():
            self.m._capture_locked("codex", rec, SLUG, str(self.store), self.m.identity_of(rec))
        self.assertEqual(self.m.get_writer("codex", SLUG), "host-here")

    def test_a_reader_follows_a_writer_that_handed_the_account_on(self):
        rec = record("ygg-reader:host-there", 30 * 60)
        write_json(self.store, rec)
        self.m.stamp_provenance("codex", SLUG, record=rec, writer="host-there")
        fresh = record("grant-third", 5 * 86400, refreshed_ago=60)

        def pull(_h, _s, writer, _b):
            if writer == "host-there":
                raise self.m.AuthError(5, "could not pull", {
                    "reason": "pull_failed", "writer_reason": "not_writer", "named_writer": "host-third"})
            return self.m.access_bundle(fresh)

        self.m.pull_access = pull
        row = self.sync()
        self.assertEqual((row["state"], row["writer"]), ("reader_pulled", "host-third"), row)
        self.assertEqual(self.stored_refresh(), "ygg-reader:host-third")

    def test_a_held_live_file_is_not_reported_as_a_refused_grant(self):
        """The pull fails, recovery finds another writer, and only the local CLI is in the way."""
        rec = record("ygg-reader:host-there", 30 * 60)
        write_json(self.store, rec)
        write_json(self.live, rec)
        self.m.stamp_provenance("codex", SLUG, record=rec, writer="host-there")
        self.peer = {"kind": "writer", "of_record": "host-third", "host": "host-third",
                     "last_refresh_epoch": time.time() - 60}
        fresh = record("grant-third", 5 * 86400, refreshed_ago=60)

        def pull(_h, _s, writer, _b):
            if writer == "host-there":
                raise self.m.AuthError(5, "could not pull",
                                       {"reason": "pull_failed", "writer_reason": "refresh_invalid"})
            return self.m.access_bundle(fresh)

        def held(reason):
            def hold(_harness):
                raise self.m.AuthError(5, "live auth not replaced", {"reason": reason})
            return hold

        self.m.pull_access = pull
        self.m.fleet_evidence = lambda *_a: [dict(self.peer)]
        self.m.native_writer_hold = held("native_cli_running")
        self.assertEqual(self.sync()["state"], "local_deferred")
        self.m.native_writer_hold = held("native_cli_unverifiable")
        with self.assertRaises(self.m.AuthError) as ctx:
            self.sync()
        self.assertEqual(ctx.exception.details["reason"], "native_cli_unverifiable")
        self.assertEqual(self.stored_refresh(), "ygg-reader:host-there")

    def test_a_busy_writer_is_not_reported_as_a_refused_grant(self):
        rec = record("ygg-reader:host-there", 5 * 86400)
        write_json(self.store, rec)
        self.m.stamp_provenance("codex", SLUG, record=rec, writer="host-there")

        def busy(*_a):
            raise self.m.AuthError(5, "could not pull",
                                   {"reason": "pull_failed", "writer_reason": "native_cli_running"})

        self.m.pull_access = busy
        self.assertEqual(self.sync()["state"], "writer_deferred")


# The installed auth script, with the machine around it replaced: who holds the sign-in file,
# which peers answer, and no provider.
SCENE_AUTH = """
import importlib.util, json, os, subprocess, sys
spec = importlib.util.spec_from_file_location("ygg_auth_scene", {script!r})
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
scene = json.load(open(os.path.join(os.environ["HOME"], "scene.json")))
if scene["busy"]:
    def busy(_harness):
        raise m.AuthError(5, "a native codex CLI is running for this auth home (pid 0)",
                          {{"reason": "native_cli_running"}})
    m.native_writer_hold = busy
else:
    m.native_writer_hold = lambda _harness: None
m.load_fleet_hosts = lambda: ["host-here", "host-there"]
m.fleet_evidence = lambda h, s, _b: [{{**m.local_evidence(h, s), "host": "host-here"}},
                                     {{"host": "host-there", "kind": scene["peer"]}}]
def no_provider(_record):
    raise AssertionError("the refresh grant was presented")
m.refresh_grant = no_provider
answer = scene["answer"]                                  # no ssh leaves the test
def peer(*_a, **_k):
    if answer == "renewed":
        with open(os.path.join(os.environ["HOME"], "bundle.json"), "rb") as f:
            return subprocess.CompletedProcess([], 0, f.read(), b"")
    if answer == "asleep":
        return None
    if answer in ("off", "rejected"):
        said = b"ssh: connect to host: No route" if answer == "off" else b"Permission denied (publickey)."
        return subprocess.CompletedProcess([], 255, b"", said)
    reason = {{"busy": {{"reason": "native_cli_running"}},
              "waiting": {{"reason": "held_unproven", "waiting_on_peer": True}},
              "refused": {{"reason": "refresh_invalid"}}}}[answer]
    error = {{"error": {{"code": 5, "message": answer, **reason}}}}
    return subprocess.CompletedProcess([], 5, json.dumps(error).encode(), b"")
m.peer_script = peer
sys.exit(m.main())
"""


class ComposerFeedTests(unittest.TestCase):
    """The feed as the unit runs it, wrapping a stand-in tick."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ygg-feed-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.home = root / "home"
        managed = root / "managed"
        (managed / "bin").mkdir(parents=True)
        (managed / "dispatch/codex-home").mkdir(parents=True)
        self.feed = managed / "bin/feed.py"
        self.feed.write_bytes(FEED.read_bytes())
        (managed / "bin/codex-account").write_text(SLUG + "\n")
        self.placed = managed / "dispatch/codex-home/auth.json"
        self.ran = root / "tick-ran"
        auth = self.home / ".ygg/bin/ygg/ygg-auth.py"
        auth.parent.mkdir(parents=True)
        auth.write_text(SCENE_AUTH.format(script=str(SCRIPT)))
        (self.home / ".codex").mkdir()
        (self.home / ".ygg/auth").mkdir()
        (self.home / ".ygg/auth/.host-alias").write_text("host-here")
        self.scene(busy=True)

    def scene(self, busy, peer="absent", answer="busy"):
        write_json(self.home / "scene.json", {"busy": busy, "peer": peer, "answer": answer})

    def reader(self, seconds_left):
        write_json(self.home / ".ygg/auth/codex" / f"{SLUG}.json", record("ygg-reader:host-there", seconds_left))
        write_json(self.home / ".ygg/auth/codex/.provenance.json", {SLUG: {"writer": "host-there"}})

    def writer(self, seconds_left):
        rec = record("grant-one", seconds_left)
        write_json(self.home / ".codex/auth.json", rec)
        write_json(self.home / ".ygg/auth/codex" / f"{SLUG}.json", rec)
        write_json(self.home / ".ygg/auth/codex/.provenance.json", {SLUG: {"writer": "host-here"}})
        return rec

    def run_feed(self):
        tick = [sys.executable, "-c", f"open({str(self.ran)!r}, 'w').close(); print('tick ran')"]
        out = subprocess.run([sys.executable, "-I", "-B", str(self.feed), "--home", str(self.home), "--", *tick],
                             capture_output=True, text=True, timeout=90)
        self.assertNotIn("grant-one", out.stdout + out.stderr)
        return out

    def assert_tick(self, ran, *said):
        out = self.run_feed()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(self.ran.exists(), ran, out.stdout + out.stderr)
        for text in said:
            self.assertIn(text, out.stdout)

    def test_a_busy_cli_with_time_left_feeds_the_tick_and_says_why_it_did_not_renew(self):
        rec = self.writer(90 * 60)
        self.assert_tick(True, "renewal deferred", "placed reader copy")
        placed = json.loads(self.placed.read_text())["tokens"]
        self.assertEqual(placed["access_token"], rec["tokens"]["access_token"])
        self.assertEqual(placed["refresh_token"], "ygg-reader:host-here")

    def test_a_busy_cli_with_under_an_hour_left_skips_the_tick_and_does_not_fail(self):
        self.writer(30 * 60)
        self.assert_tick(False, "tick skipped", "native codex CLI")
        self.assertFalse(self.placed.exists())

    def test_an_expired_token_behind_a_busy_cli_skips_too(self):
        self.writer(-60)
        self.assert_tick(False, "tick skipped")

    def test_an_asleep_peer_holding_the_renewal_reuses_the_copy_already_placed(self):
        rec = self.writer(30 * 60)
        self.scene(busy=False, peer="unreachable")
        good = record("ygg-reader:host-here", 5 * HOUR)
        write_json(self.placed, good)
        self.assert_tick(True, "running on the copy already placed", "unreachable")
        self.assertEqual(json.loads(self.placed.read_text()), good)
        self.assertEqual(json.loads((self.home / ".codex/auth.json").read_text()), rec)

    def test_an_asleep_peer_with_nothing_placed_skips(self):
        self.writer(30 * 60)
        self.scene(busy=False, peer="unreachable")
        self.assert_tick(False, "tick skipped")

    def test_a_refused_grant_still_fails_the_unit(self):
        self.writer(30 * 60)
        self.scene(busy=False)
        out = self.run_feed()
        self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
        self.assertIn("feed refused", out.stderr)
        self.assertFalse(self.ran.exists())

    def test_a_reader_host_skips_while_its_writer_holds_the_renewal(self):
        self.reader(30 * 60)
        self.assert_tick(False, "tick skipped", "the writer is holding its renewal")

    def test_a_reader_host_skips_while_its_writer_waits_on_a_peer(self):
        self.reader(30 * 60)
        self.scene(busy=False, answer="waiting")
        self.assert_tick(False, "tick skipped", "the writer is holding its renewal")

    def test_a_reader_host_skips_while_its_writer_cannot_be_reached(self):
        self.reader(30 * 60)
        for answer in ("asleep", "off"):
            with self.subTest(answer):
                self.scene(busy=False, answer=answer)
                self.assert_tick(False, "tick skipped", "cannot be reached")

    def test_a_reader_host_still_fails_on_a_refusal_or_a_rejected_key(self):
        self.reader(30 * 60)
        for answer in ("refused", "rejected"):
            with self.subTest(answer):
                self.scene(busy=False, answer=answer)
                out = self.run_feed()
                self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
                self.assertFalse(self.ran.exists())

    def reader_with_busy_cli(self, seconds_left):
        """A reader whose own CLI holds the live file while the writer has a fresh bundle."""
        self.reader(seconds_left)
        pool = self.home / ".ygg/auth/codex" / f"{SLUG}.json"
        write_json(self.home / ".codex/auth.json", json.loads(pool.read_text()))
        fresh = record("grant-one", 5 * 86400, refreshed_ago=60)
        tok = fresh["tokens"]
        write_json(self.home / "bundle.json", {
            "access_token": tok["access_token"], "id_token": tok["id_token"],
            "account_id": ACCOUNT, "last_refresh": fresh["last_refresh"]})
        self.scene(busy=True, answer="renewed")
        return pool.read_bytes(), (self.home / ".codex/auth.json").read_bytes()

    def assert_not_written(self, before):
        pool = self.home / ".ygg/auth/codex" / f"{SLUG}.json"
        self.assertEqual((pool.read_bytes(), (self.home / ".codex/auth.json").read_bytes()), before)

    def test_a_reader_with_a_busy_cli_skips_when_nothing_good_is_placed(self):
        before = self.reader_with_busy_cli(30 * 60)
        self.assert_tick(False, "tick skipped", "a native codex CLI is running")
        self.assertFalse(self.placed.exists())
        self.assert_not_written(before)

    def test_a_reader_with_a_busy_cli_reuses_the_copy_already_placed(self):
        before = self.reader_with_busy_cli(30 * 60)
        good = record("ygg-reader:host-there", 90 * 60)
        write_json(self.placed, good)
        self.assert_tick(True, "running on the copy already placed", "a native codex CLI is running")
        self.assertEqual(json.loads(self.placed.read_text()), good)
        self.assert_not_written(before)

    def test_a_reader_with_a_busy_cli_and_a_good_pool_copy_runs_the_tick(self):
        before = self.reader_with_busy_cli(90 * 60)
        self.assert_tick(True, "placed reader copy")
        self.assert_not_written(before)

    def test_a_hard_writer_failure_fails_the_unit_while_the_cached_copy_is_good(self):
        self.reader(90 * 60)
        write_json(self.placed, record("ygg-reader:host-there", 90 * 60))
        for answer in ("refused", "rejected"):
            with self.subTest(answer):
                self.scene(busy=False, answer=answer)
                out = self.run_feed()
                self.assertEqual(out.returncode, 1, out.stdout + out.stderr)
                self.assertIn("feed refused: pull from the writer failed", out.stderr)
                self.assertFalse(self.ran.exists())

    def test_a_sleeping_writer_with_a_good_cached_copy_still_runs_the_tick(self):
        self.reader(90 * 60)
        self.scene(busy=False, answer="off")
        self.assert_tick(True, "placed reader copy")

    def test_a_host_the_election_refused_feeds_the_tick_from_the_writer(self):
        self.writer(30 * 60)
        write_json(self.home / ".ygg/auth/codex/.provenance.json", {SLUG: {"writer": "host-there"}})
        self.scene(busy=False, answer="asleep")
        self.assert_tick(False, "tick skipped", "cannot be reached")
        self.assertFalse(self.placed.exists())

    def test_it_refuses_to_run_without_the_tick_it_has_to_gate(self):
        out = subprocess.run([sys.executable, "-I", "-B", str(self.feed)], capture_output=True, text=True)
        self.assertEqual(out.returncode, 2)


if __name__ == "__main__":
    unittest.main()
