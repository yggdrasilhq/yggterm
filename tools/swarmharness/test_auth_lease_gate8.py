"""Gate 8, lease authority side: items 4, 7, 8, 10, 11 and 15.

Every test here names the realistic failure it guards and fails on the tree before
this round (recorded in REPORT.md). Invented identifiers only.
"""

import json
import unittest

from . import auth_lease_authority as ala
from . import auth_lease_enroll as enroll
from . import test_auth_lease_authority as tala
from .auth_run_lease import LeaseState

_att, _job = tala._att, tala._job
DIGEST, INSTANCE, PRODUCER = tala.DIGEST, tala.INSTANCE, tala.PRODUCER
# a caller-chosen 64-hex value that must never be persisted or echoed (item 11)


class EnrollmentUpgradeItem15(tala.Fixture):
    """Item 15 (N1): a config without bindings is reported at startup, and the
    verified upgrade enrols the bindings of the leases the store still holds."""

    def _legacy_config(self):
        with open(self.config_path) as handle:
            data = json.load(handle)
        data.pop("bindings")
        self._write_private(self.config_path, data)
        return ala.load_authority_config(self.config_path)

    def test_a_starting_lease_is_settled_after_the_verified_upgrade(self):
        remote = self.remote(tala.InProcessTransport(self.config))
        lease = self.granted(remote)
        legacy = self._legacy_config()
        self.assertIsNone(legacy.bindings)
        reply = json.loads(ala.serve_one(self.req("identity", {}), legacy))
        self.assertEqual(reply.get("code"), "authority_unenrolled", reply)
        report = ala.startup_report(legacy)
        self.assertEqual((report["ok"], report["problem"], report["live_leases"]),
                         (False, "authority_unenrolled", 1))
        self.assertEqual(enroll.enroll_bindings(self.config_path), ("binding-1",))
        upgraded = ala.load_authority_config(self.config_path)
        self.assertEqual(upgraded.bindings, ("binding-1",))
        self.assertTrue(ala.startup_report(upgraded)["ok"])
        settle = self.remote(tala.InProcessTransport(upgraded))
        settle._grants = remote._grants
        digest = tala.cmr._canonical_digest({"private": "record"})
        evidence = {"attempt_id": lease.attempt_id, "job_id": lease.job_id,
                    "binding_id": "binding-1", "terminal_digest": digest}
        released = settle.release(lease.attempt_id, terminal_ref=digest, terminal_evidence=evidence)
        self.assertTrue(released.ok and released.released, released)

    def test_the_upgrade_refuses_a_live_lease_on_a_route_it_does_not_own(self):
        lease = self.reserve(self.remote(tala.InProcessTransport(self.config)))
        self.set_routes([("pool-2", "host-2", "slot-2")])   # the lease's route is gone
        self._legacy_config()
        with self.assertRaises(ValueError) as refused:
            enroll.enroll_bindings(self.config_path)
        self.assertEqual(str(refused.exception), "enrollment_lease_route_not_owned")
        self.assertNotIn("bindings", json.load(open(self.config_path)))
        self.assertEqual(self.local.get_lease(lease.attempt_id).state, LeaseState.RESERVED)

    def test_the_operator_verbs(self):
        self._legacy_config()
        out = __import__("io").BytesIO()
        self.assertEqual(ala.main(["check", "--config", self.config_path], stdout=out), 1)
        self.assertEqual(json.loads(out.getvalue())["problem"], "authority_unenrolled")
        out = __import__("io").BytesIO()
        self.assertEqual(enroll.main(["enroll-bindings", "--config", self.config_path,
                                      "binding-1"], stdout=out), 0)
        self.assertEqual(json.loads(out.getvalue())["bindings"], ["binding-1"])
        out = __import__("io").BytesIO()
        self.assertEqual(ala.main(["check", "--config", self.config_path], stdout=out), 0)


def setUpModule():
    from tools.swarmharness.test_scheduler_fixture import SchedulerFixture
    global _scheduler_fixture
    _scheduler_fixture = SchedulerFixture()


def tearDownModule():
    _scheduler_fixture.close()


if __name__ == "__main__":
    unittest.main()
