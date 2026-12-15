#!/usr/bin/env python3
"""Run isolated, importable mutations against selected v1 regression tests.

Each mutant is one exact text replacement in a throwaway copy of the skill
directory. It counts as CAUGHT only when the named tests pass on the
unmutated copy AND fail by assertion (not by crashing at import) on the
mutated one. A replacement that no longer matches exactly once is reported as
INVALID and fails the run, so a refactor cannot silently retire a mutant.

Mutation evidence covers code that exists in this lane. The resume/attention
evidence (transcript binding, stale PTY, PID reuse) belongs to the resume and
attention verb and its mutants live with it; they are listed as MOVED and are
neither run nor counted here.
"""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

SKILL = Path(__file__).resolve().parents[1]
T = "test_v1_join_status."

# (name, file, before, after, tests)
MUTANTS = (
    ("installed launcher missing from PATH", "ygg_v1.py",
     'PATH="$PATH:$HOME/.local/bin"; export PATH; exec "$@"',
     'exec "$@"',
     (T + "JoinInstallTests.test_installed_launcher_is_found_outside_noninteractive_path",)),
    ("poisoned global trust enabled", "ygg_v1.py",
     '        "-o", "GlobalKnownHostsFile=/dev/null",',
     '        "-o", "GlobalKnownHostsFile=/etc/ssh/ssh_known_hosts",',
     (T + "PinningTests.test_row4_isolated_trust_flags_defeat_poisoned_user_and_global_trust",)),
    ("fleet writer lock released", "ygg_v1.py",
     '    try:\n        fcntl.flock(lock_fd, fcntl.LOCK_EX)\n        try:\n            _recover_journal_locked(paths)',
     '    try:\n        fcntl.flock(lock_fd, fcntl.LOCK_EX)\n        fcntl.flock(lock_fd, fcntl.LOCK_UN)\n        try:\n            _recover_journal_locked(paths)',
     (T + "JoinOrderAndDurabilityTests.test_row5_two_writers_forced_to_overlap_serialize",)),
    ("writer exclusion", "ygg_v1.py",
     "fcntl.flock(self.fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if self.non_blocking else 0))",
     "fcntl.flock(self.fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if self.non_blocking else 0)); fcntl.flock(self.fd, fcntl.LOCK_UN)",
     (T + "InstallerTests.test_row6_competing_installers_serialize_on_install_lock",)),
    ("stderr suppression", "ygg_v1.py",
     "    return rc, out\n\n\ndef _peer_envelope",
     "    sys.stderr.buffer.write(err)\n    return rc, out\n\n\ndef _peer_envelope",
     (T + "RemoteExecutionTests.test_finding6_peer_output_is_validated_and_reserialized",)),
    ("competing-sequence race (stale floor)", "ygg_v1.py",
     '        state = load_release_state(tpaths["state"])\n        floor = state["min_release_seq"]',
     '        state = dict(install_release.__dict__.setdefault("_stale", dict(load_release_state(tpaths["state"]))))\n'
     '        floor = state["min_release_seq"]',
     (T + "InstallerTests.test_row6_a_lower_sequence_waiting_behind_a_higher_one_is_rejected_under_the_lock",)),
    ("cache leakage (peer stderr kept)", "ygg_v1.py",
     "    if rc == 255:\n        raise V1Error(classify_ssh_failure(err)",
     '    (fleet_paths(enrollment.root)["known_hosts"].parent / "last-peer-stderr").write_bytes(err)\n'
     "    if rc == 255:\n        raise V1Error(classify_ssh_failure(err)",
     (T + "RemoteExecutionTests.test_finding28_no_peer_text_reaches_anything_the_local_root_keeps",)),
    ("walkthrough join --install (bootstrap skipped)", "ygg_v1.py",
     "            bootstrap_remote_ygg(enr)\n",
     "            pass\n",
     (T + "InitAndWalkthroughTests.test_row13_clean_host_walkthrough_refusal_first_then_remediation",)),
    ("private-denylist scan (term in a doc)", "SKILL.md",
     "# You are running inside yggterm. Here is what that gives you.\n",
     "# You are running inside yggterm. Here is what that gives you.\n\n<!-- see zz-lab-gateway -->\n",
     (T + "PrivateDenylistScanTests.test_spec_and_docs_name_nothing_on_the_denylist",)),
    ("private-denylist scan (pattern in shipped text)", "ygg_v1.py",
     '"ledger_unavailable": "Authoritative dispatch ledger missing or unreadable on target."',
     '"ledger_unavailable": "Authoritative dispatch ledger missing or unreadable on zz-edge-host-9."',
     (T + "PrivateDenylistScanTests.test_spec_and_docs_name_nothing_on_the_denylist",)),
    ("unreadable dispatch evidence read as absent", "ygg_v1.py",
     '    except Exception:  # noqa: BLE001 - a status read never fails the verb\n        return "unknown"',
     '    except Exception:  # noqa: BLE001 - a status read never fails the verb\n        return "off"',
     (T + "DispatchStateTests.test_what_cannot_be_read_is_unknown_never_off",)),
    ("failed systemctl exit accepted", "ygg_v1.py",
     "    if proc.returncode != 0:  # whatever",
     "    if False:  # whatever",
     (T + "DispatchStateTests.test_an_answer_with_a_failed_exit_is_not_an_answer",)),
    ("cached peer live replayed", "ygg_v1.py",
     'h["services"]["dispatch"] == "live"',
     'h["services"]["dispatch"] == "never"',
     (T + "DispatchStateTests.test_a_cached_snapshot_does_not_replay_a_peers_live",)),
    ("cached local dispatch replayed", "ygg_v1.py",
     'row["services"] = dict(row["services"], dispatch=dispatch_state())',
     "pass",
     (T + "DispatchStateTests.test_a_cached_snapshot_does_not_replay_a_stopped_local_timer",)),
    ("not-ok peer exit read as a broken peer", "ygg_v1.py",
     "    if rc not in (0, 3):",
     "    if rc != 0:",
     (T + "DispatchStateTests.test_a_peers_dispatch_state_crosses_the_wire_with_its_leases_unknown",)),
    ("peer dispatch observation discarded", "ygg_v1.py",
     '''shown = {"version": ch["ygg_version"], "services": ch["services"],\n                 "sessions": "unknown"''',
     '''shown = {"version": ch["ygg_version"], "services": {"daemon": "unknown", "dispatch": "unknown"},\n                 "sessions": "unknown"''',
     (T + "DispatchStateTests.test_a_peers_dispatch_state_crosses_the_wire_with_its_leases_unknown",)),
    ("tailnet owner check removed", "ygg_v1.py",
     '        if ts_peer["login"] != ts_peer["self_login"]:',
     "        if False:",
     (T + "TailnetOwnerTests.test_a_peer_under_another_tailnet_account_is_refused_showing_domains_only",)),
    ("tailnet owner shown in full", "ygg_v1.py",
     "    return domain if _is_re(domain, RE_HOSTPART, 128) else \"(no domain)\"",
     "    return login",
     (T + "TailnetOwnerTests.test_domain_helper_never_returns_the_local_part",)),
    ("installer runs on --check-only", "ygg_v1.py",
     'if exc.error_code != "remote_path_missing" or not install or check_only:',
     'if exc.error_code != "remote_path_missing" or not install:',
     (T + "JoinInstallTests.test_check_only_never_installs",)),
    ("installer runs without --install", "ygg_v1.py",
     'if exc.error_code != "remote_path_missing" or not install or check_only:',
     'if exc.error_code != "remote_path_missing" or check_only:',
     (T + "JoinInstallTests.test_without_install_a_missing_ygg_is_refused_and_nothing_is_run",)),
    ("installer keeps secret environment", "ygg_v1.py",
     "timeout=DISPERSE_TIMEOUT_SECONDS,\n                             env=sanitized_ssh_env())",
     "timeout=DISPERSE_TIMEOUT_SECONDS,\n                             env=dict(os.environ))",
     (T + "JoinInstallTests.test_the_installer_does_not_receive_secret_environment",)),
)
MOVED = ("transcript binding", "stale PTY evidence", "PID reuse")


def run(cmd, cwd, env):
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    lines = ["mutation | result", "--- | ---"]
    caught = True
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    with tempfile.TemporaryDirectory(prefix="ygg-v1-mutation-") as tmp:
        copy = Path(tmp) / "skill"
        shutil.copytree(SKILL, copy, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for name, rel, before, after, tests in MUTANTS:
            target = copy / rel
            original = target.read_text()
            if original.count(before) != 1:
                lines.append(f"{name} | INVALID replacement")
                caught = False
                continue
            cmd = ["/usr/bin/python3", "-B", "-m", "unittest", "-v", *tests]
            try:
                target.write_text(original)
                baseline = run(cmd, copy / "tests", env)
                target.write_text(original.replace(before, after, 1))
                mutant = run(cmd, copy / "tests", env)
            finally:
                target.write_text(original)
            ok = (baseline.returncode == 0 and mutant.returncode != 0 and "FAIL:" in mutant.stderr
                  and "ERROR:" not in mutant.stderr and "SyntaxError" not in mutant.stderr)
            caught &= ok
            lines.append(f"{name} | {'CAUGHT' if ok else 'INVALID OR SURVIVED'}")
    lines.extend(f"{name} | MOVED to resume/attention (D15), not run here" for name in MOVED)
    output = "\n".join(lines) + "\n"
    print(output, end="")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(output)
    return 0 if caught else 1


if __name__ == "__main__":
    raise SystemExit(main())
