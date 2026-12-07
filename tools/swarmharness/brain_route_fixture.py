"""Shared brain-route fixture for the composer test suites (not a test module).

The fixture is the public design candidate, whose hosts and accounts are
invented placeholders (host-a .. host-d, *-account-a style names). Nothing in
this file names a real host, account, credential or path. Tests add their own
fleet claims at run time.
"""
import json
import uuid
from pathlib import Path

try:
    from . import durable_fs, swarmconfig as sc
except ImportError:  # flat import
    import durable_fs, swarmconfig as sc

CANDIDATE = Path(__file__).resolve().parent / "config" / "design" / "pressure-v3-adoption-candidate.yaml"
GENESIS = "0" * 64


def fixture_config():
    """A fresh schema-3 config, ready for swarmconfig.accept() on an empty state."""
    cfg, fault = sc.parse_yaml_bytes(CANDIDATE.read_bytes())
    assert fault is None, fault
    ident = cfg["identity"]
    ident["parent_hash"] = GENESIS
    ident["revision"] = 1
    ident["authority_epoch"] = 1
    return cfg


def seed_native_evidence(projects_dir, model="claude-opus-5-5", effort="high"):
    """One api-request record, as an earlier native claude run would have left."""
    d = Path(projects_dir) / "seed-project"
    durable_fs.make_dirs_cache(d)
    f = d / f"{uuid.uuid4()}.jsonl"
    durable_fs.write_cache(f, json.dumps({"type": "api-request", "params": {
        "model": model, "output_config": {"effort": effort}}}) + "\n")
    return f


def seed_codex_rollout(sessions_dir, session_id, turn_id, *, model="gpt-6.2-sol",
                       effort="high", workspace="/seed/workspace", extra_lines=()):
    """One codex rollout as the native CLI writes it under a sessions
    directory: a session_meta first record (id + cwd) followed by one
    turn_context carrying only the three metadata fields (model, effort,
    turn_id). Date, path and workspace are invented placeholders; nothing
    here names a real host, account or session. extra_lines lets a test
    append further synthetic records after the turn_context."""
    d = Path(sessions_dir) / "2026" / "11" / "18"
    durable_fs.make_dirs_cache(d)
    f = d / f"rollout-2026-11-18T19-35-53-{session_id}.jsonl"
    lines = [
        json.dumps({"timestamp": "2026-11-18T19:35:53.000Z", "type": "session_meta",
                    "payload": {"id": session_id, "cwd": workspace}}),
        json.dumps({"timestamp": "2026-11-18T19:35:54.000Z", "type": "turn_context",
                    "payload": {"model": model, "effort": effort,
                                "turn_id": turn_id}}),
    ]
    lines.extend(extra_lines)
    durable_fs.write_cache(f, "\n".join(lines) + "\n")
    return f
