"""Operator-only upgrade for a lease authority whose config predates enrolled
bindings (gate 8, item 15). Never staged to controllers and never reachable
through the authority's forced command (``serve-one``): run on the authority host

    python3 -m tools.swarmharness.auth_lease_enroll enroll-bindings --config PATH [binding ...]

``auth_lease_authority check --config PATH`` reports whether it is needed.
"""

from __future__ import annotations

import sys

from . import auth_lease_authority as ala
from . import durable_fs


def enroll_bindings(config_path: str, extra: tuple[str, ...] = ()) -> tuple[str, ...]:
    """The verified upgrade for a config written before bindings were enrolled
    (gate 8, item 15). The store's incarnation is verified first; every LIVE lease
    (reserved or starting) must sit on a route this authority owns, and its binding
    id must qualify; those bindings (plus any the operator names) are enrolled by
    rewriting the config atomically. A starting lease is then released by the
    controller's ordinary terminal settlement. Returns the enrolled set."""
    data = ala._load_trusted_json(config_path, ala.MAX_CONFIG_BYTES, "authority_config")
    config = ala.load_authority_config(config_path)
    if config.routing_path is not None:
        ala.verify_exclusive_routes(config, ala.RoutingTable.load(config.routing_path))
    server = ala.LeaseAuthorityServer(config)
    try:
        with server._incarnation_verified():
            live = server._store.active_leases()
    except ala._Uninitialized:
        raise ValueError("authority_uninitialized") from None
    except ala._LedgerMismatch:
        raise ValueError("authority_ledger_mismatch") from None
    owned = frozenset(config.routes)
    found = set()
    for lease in live:
        if (lease.pool_id, lease.host_id, lease.slot_id) not in owned:
            raise ValueError("enrollment_lease_route_not_owned")
        found.add(ala.qualify_binding_id(lease.binding_id))
    enrolled = tuple(sorted(set(config.bindings or ()) | found
                            | {ala.qualify_binding_id(b) for b in extra}))
    if not enrolled:
        raise ValueError("enrollment_empty")
    # temp file, fsync, atomic replace, directory fsync: the one durable publisher
    durable_fs.publish_atomic(config_path, ala._dumps(dict(data, bindings=list(enrolled))),
                              mode=0o600)
    if ala.load_authority_config(config_path).bindings != enrolled:
        raise ValueError("enrollment_not_durable")
    return enrolled


def main(argv: list[str] | None = None, stdout=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    stdout = sys.stdout.buffer if stdout is None else stdout
    if len(args) < 3 or args[0] != "enroll-bindings" or args[1] != "--config":
        sys.stderr.write("usage: auth_lease_enroll enroll-bindings --config PATH [binding ...]\n")
        return 2
    try:
        out = {"ok": True, "bindings": list(enroll_bindings(args[2], tuple(args[3:])))}
    except ValueError as refused:
        out = {"ok": False, "problem": str(refused) if str(refused) in ala._OPERATOR_PROBLEMS
               else "authority_misconfigured"}
    except OSError:
        out = {"ok": False, "problem": "authority_misconfigured"}
    stdout.write(ala._dumps(out) + b"\n")
    stdout.flush()
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
