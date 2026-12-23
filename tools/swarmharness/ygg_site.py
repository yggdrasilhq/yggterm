"""Deployment values this repository does not carry.

Read from $YGG_SITE_CONFIG, else ~/.ygg/config/site.json:

    {"primary_host": "host-a",
     "fleet_hosts": ["host-a", "host-b"],
     "checkouts": ["~/src"],
     "critical_namespaces": []}

`primary_host` runs builds, holds the budget ledger (admission defers while it
is unset) and is assumed for a row that names no machine. `checkouts` are the directories holding repository
checkouts. Everything is optional; unset means this machine only.
"""
import json
import os
from pathlib import Path
import socket

DEFAULT_CHECKOUTS = ["~/src"]


def load() -> dict:
    path = os.environ.get("YGG_SITE_CONFIG") or "~/.ygg/config/site.json"
    try:
        doc = json.loads(Path(path).expanduser().read_text())
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def this_host() -> str:
    return socket.gethostname().split(".")[0]


def primary_host_strict() -> str:
    """Like primary_host, but a site file that exists and cannot be read is an
    error rather than "unset": a caller that persists the answer (the CI host)
    must not record this machine because of one failed read."""
    path = Path(os.environ.get("YGG_SITE_CONFIG") or "~/.ygg/config/site.json").expanduser()
    if os.environ.get("YGG_PRIMARY_HOST"):
        return os.environ["YGG_PRIMARY_HOST"]
    try:
        doc = json.loads(path.read_text())
    except FileNotFoundError:
        return this_host()
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"site configuration unreadable: {path.name}") from exc
    return (doc.get("primary_host") if isinstance(doc, dict) else None) or this_host()


def configured_primary():
    """The configured primary host, or None."""
    return os.environ.get("YGG_PRIMARY_HOST") or load().get("primary_host") or None


def primary_host() -> str:
    return configured_primary() or this_host()


def fleet_hosts() -> list:
    listed = load().get("fleet_hosts")
    if not listed:
        try:  # the list the dispersal already reads
            text = (Path.home() / ".yggterm/auth/.fleet-hosts").read_text()
            listed = [h.strip() for line in text.splitlines() for h in line.split("#", 1)[0].split(",")]
        except OSError:
            listed = []
    return [h for h in listed if h] or [this_host()]


def checkouts() -> list:
    """Checkout directories as written, so `~` still means the remote home."""
    return [str(d).rstrip("/") for d in load().get("checkouts") or DEFAULT_CHECKOUTS]


def checkout(name: str) -> str:
    """The first configured checkout of `name` that exists here, else where the
    first directory would put it. Unexpanded."""
    found = [f"{d}/{name}" for d in checkouts()]
    return next((p for p in found if os.path.isdir(os.path.expanduser(p))), found[0])
