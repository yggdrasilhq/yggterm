#!/usr/bin/env python3
"""composer-tick — thin deterministic runner for the composer kernel.

Loads the owner-approved enrollment manifest (default-deny), runs ONE
bounded kernel tick, appends the report to ~/.yggterm/log/composer-tick.jsonl.
No kernel logic lives here — this file only wires manifest -> tick().
"""
import json
import sys

# Timer logs and review diagnostics use UTF-8 independently of the service's
# locale. Even a review failure must remain visible under ASCII Python I/O.
for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass
import time
from pathlib import Path

KERNEL_DIR = Path.home() / ".yggterm/swarm/composer/kernel"
MANIFEST = Path.home() / ".yggterm/config/swarm/composer-sources.json"
STATE = Path.home() / ".yggterm/swarm/composer"
LOG = Path.home() / ".yggterm/log/composer-tick.jsonl"
OUTBOX_LOCK_PROTOCOL = 1

sys.path.insert(0, str(KERNEL_DIR))
try:
    from . import durable_fs  # noqa: E402
except ImportError:
    import durable_fs  # noqa: E402  - installed beside the kernel
import composer  # noqa: E402
# Install-order dependency (review B-04): this import is UNCONDITIONAL —
# composer_discovery.py must be installed BEFORE this wrapper goes live,
# and rollback means restoring the PREVIOUS wrapper, not deleting the
# sibling (see docs/composer-directory-discovery.md Adoption).
import composer_discovery  # noqa: E402  — sibling adapter, this directory


def enrolled_sources(sources):
    """Timer enrollments are append streams unless explicitly closed.

    Legacy plain paths in the operational manifest name live corpora, not
    immutable snapshots. Preserve the kernel's historical plain-path API
    for offline callers while making this operational boundary explicit.
    """
    return {kind: [({"path": str(item), "closed": False}
                    if isinstance(item, (str, Path)) else item)
                   for item in entries]
            for kind, entries in (sources or {}).items()}


def main():
    import fcntl
    import os

    durable_fs.mkdir_entry_durable(STATE, parents=True, exist_ok=True)
    gen_lock_fd = durable_fs.open_fd_lock(
        STATE / "miner-generation.lock",
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
        0o600,
    )
    try:
        fcntl.flock(gen_lock_fd, fcntl.LOCK_SH)
        os.pwrite(gen_lock_fd, f"{OUTBOX_LOCK_PROTOCOL}\n".encode("ascii"), 0)
        return _run_miner_tick(fcntl, os)
    finally:
        os.close(gen_lock_fd)


def _run_miner_tick(fcntl, os):
    m = json.loads(MANIFEST.read_text())
    bounds = m.get("bounds", {})
    # Directory discovery adapter (observed-bug repair proposal): fulfill
    # the manifest's directory enrollments as bounded fair cohorts of
    # regular .jsonl files BEFORE the kernel sees the sources. The kernel
    # keeps its strict regular-file census; it never sees a directory.
    expanded, discovery = composer_discovery.expand_enrollments(
        m.get("sources"), state_dir=str(STATE), bounds=bounds)
    # The kernel appends proposals to the outbox; it runs under the outbox-writer
    # lock the composer review holds from its final basis check until its acceptance
    # commits, so no proposal lands between them (gate 6, item 3). The kernel file
    # itself stays byte-identical; the lock lives at this wrapper boundary.
    outbox_lock = durable_fs.open_fd_lock(STATE / "outbox.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(outbox_lock, fcntl.LOCK_EX)
        rep = composer.tick(
            enrolled_sources(expanded), state_dir=str(STATE),
            max_bytes_per_source=bounds.get("max_bytes_per_source", 262144),
            claim_cap=bounds.get("claim_cap", 5),
            max_pages=bounds.get("max_pages", 10),
            max_outbox=bounds.get("max_outbox", 200))
    finally:
        os.close(outbox_lock)
    rep["discovery"] = discovery
    rep["enrolled_by"] = "owner directive 2026-10-26"
    durable_fs.mkdir_entry_durable(LOG.parent, parents=True, exist_ok=True)
    with durable_fs.open_nondurable(LOG, "a") as f:
        f.write(json.dumps(rep) + "\n")
    print(json.dumps({k: rep.get(k) for k in
                      ("census_sources", "gaps", "pages_read", "observations",
                       "patterns", "proposals", "scanned_lineages",
                       "enrolled_lineages", "backlog_remaining")}))
    d = discovery
    print("  discovery: files_known={files_known_total} "
          "enrolled={files_enrolled_total} newly={newly_discovered_total} "
          "coverage={coverage}".format(**d))
    for r in d.get("roots", [])[:4]:
        print(f"  root[{r['kind']}] {r['status']}: known={r['files_known']} "
              f"enrolled={r['files_enrolled']} sweep_done={r['walk_complete']}")
    for n in rep.get("notes", [])[:5]:
        print("  note:", n)
    # loop-closure trigger: if the outbox gained new proposals, the
    # brain-pair review runs automatically (idempotent per batch). Its
    # failure is review DEBT — reported distinctly, mining stays success.
    # rc=3 means another dispatch holds the review lock: serialization,
    # not debt.
    review_rc = 0
    try:
        import composer_review
        review_rc = composer_review.main()  # prints its own noop/review line
    except Exception as e:  # a broken review module never breaks mining
        review_rc = 2
        print("  review-step error:", e)
    if review_rc == 3:
        print("  review-busy: another dispatch holds the review lock — "
              "serialization working, not debt")
    elif review_rc:
        print(f"  review-debt: proposal review did NOT complete "
              f"(exit {review_rc}) — debt retained, mining unaffected")
    return 0


if __name__ == "__main__":
    sys.exit(main())
