"""Deterministic minted-format and enrolled-config fixture identifiers for swarmharness tests."""

import hashlib
import uuid

from .auth_run_lease import compute_job_id

_FIXTURE_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_DNS, "swarmharness.test.fixture")

ENROLLED_POOL_IDS = ("pool-1", "pool-2", "pool-3", "pool-4")
ENROLLED_HOST_IDS = ("host-1", "host-2", "host-3", "host-4")
ENROLLED_SLOT_IDS = ("slot-1", "slot-2", "slot-3", "slot-4")
ENROLLED_BINDING_IDS = (
    "binding-0", "binding-1", "binding-2", "binding-3", "binding-4",
    "binding-m", "bind-1", "bind-2",
)


def fixture_attempt_id(label: str) -> str:
    """Return a deterministic canonical lowercase UUID for an attempt fixture."""
    return str(uuid.uuid5(_FIXTURE_NAMESPACE, f"attempt:{label}"))


def fixture_job_id(label: str) -> str:
    """Return a deterministic 64-char lowercase SHA-256 hex digest for a job fixture."""
    return hashlib.sha256(f"job:{label}".encode("utf-8")).hexdigest()


def fixture_reserve_job_id(args: dict) -> str:
    """Return the canonical authority-recomputed job_id for a reserve request dict."""
    return compute_job_id(args)


def mint_attempt_id(store) -> str:
    """Obtain an attempt id the way production does: minted by the lease authority
    (a local ``LeaseStore`` or a remote client). Tests never invent attempt ids that
    a reservation will be asked to accept."""
    return store.mint_attempt()


def fixture_review_job_id(label: str) -> str:
    """A deterministic review-job digest (the review job store's job id) for a fixture."""
    return hashlib.sha256(f"review-job:{label}".encode("utf-8")).hexdigest()


def fixture_binding(attempt_id: str, lease_job_id: str, review_job_id: str) -> dict:
    """The fields of a durable managed binding that a reservation is checked against."""
    return {"attempt_id": attempt_id, "lease_job_id": lease_job_id, "job_id": review_job_id}


def reserve_for_review(store, attempt_id: str, *, review_job_id: str, **fields):
    """Reserve a minted attempt under the canonical lease job id that binds
    ``review_job_id`` and every other reserve argument."""
    args = dict(fields, review_job_id=review_job_id)
    args.setdefault("producer_code", None)
    args.setdefault("producer_instance_id", None)
    job_id = compute_job_id({**args, "attempt_id": attempt_id})
    return store.reserve(attempt_id, job_id, **args)
