#!/usr/bin/env python3
"""ygg-fleet — the fleet recon collapse (owner 2026-10-24: "all those recons
and checks throughout the fleet can be simplified to handful of tool calls").

  ygg agents ps [--json]        live agent sessions: row registry + /proc liveness
  ygg fleet pressure [--json]   one view: host load, zai plan quotas, queue depth, dream state
  ygg board scan [--json]       unrealized dreams on the msgGraph boards

Every subcommand degrades honestly per host: a dead peer is a line in the
output, never a crash — supervision must work from a partially alive fleet.
"""
import json, os, subprocess, sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

YGGBIN = Path(os.environ.get("YGG_BIN_DIR") or Path.home() / ".yggterm/bin/ygg")
FLEET_HOSTS_FILE = Path.home() / ".yggterm/auth/.fleet-hosts"


def run(cmd, timeout=30):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except FileNotFoundError as e:
        return 127, "", str(e)


def fleet_hosts():
    try:
        raw = FLEET_HOSTS_FILE.read_text().split()
        hosts = [x for h in raw if not h.startswith("#") for x in h.split(",") if x.strip()]
        return hosts or []
    except Exception:
        return []


def ssh(host, cmd, timeout=30):
    return run(["ssh", "-o", "ConnectTimeout=10", host, cmd], timeout)


def cmd_agents(as_json):
    """Render owner-host observations; local PID visibility says nothing remote."""
    rows, errors = [], []
    rc, out, err = run([str(YGGBIN / "ygg_row.py"), "list", "--all-hosts", "--json"], 30)
    if out.strip():
        try:
            rows = json.loads(out)
            if not isinstance(rows, list):
                errors.append("row registry returned an unknown inventory shape")
                rows = []
        except Exception:
            errors.append("row registry returned non-json")
    elif rc == 0:
        errors.append("row registry returned an empty response")
    if rc != 0:
        errors.append(f"row registry unavailable or incomplete (exit {rc})")
    if err.strip():
        errors.append("row registry reported incomplete coverage")
    live = []
    for record in rows:
        if not isinstance(record, dict):
            errors.append("row registry contained a malformed row")
            continue
        row = dict(record)
        observation = row.get("process_liveness")
        if (not isinstance(observation, dict)
                or observation.get("state") not in ("ALIVE", "DEAD", "REUSED", "UNKNOWN", "UNBOUND")
                or not isinstance(observation.get("reason"), str)
                or not observation["reason"].strip()):
            observation = {"state": "UNKNOWN", "reason": "owner_observation_unavailable"}
        row["process_liveness"] = dict(observation)
        # A legacy flag may be stale. Only the typed owner observation can
        # derive it; missing or unknown is never converted into either verdict.
        row.pop("dead", None)
        if observation["state"] in ("ALIVE", "DEAD"):
            row["dead"] = observation["state"] == "DEAD"
        live.append(row)
    status = 3 if errors or any(row["process_liveness"]["state"] in ("UNKNOWN", "REUSED") for row in live) else 0
    if as_json:
        print(json.dumps({"sessions": live, "errors": errors}, indent=1))
        return status
    def cell(value, width):
        text = str(value) if isinstance(value, (str, int)) else "?"
        text = "".join(" " if unicodedata.category(char).startswith("C") else char
                       for char in text)
        return text[:width]
    print(f"agents ps — {len(live)} registered rows; owner observation snapshot"
          + (f" ({len(errors)} registry errors)" if errors else ""))
    print(f"  {'ID':<10} {'HOST':<12} {'PID':<8} {'PROCESS':<8} {'HARNESS':<10} PURPOSE")
    for r in live:
        print(f"  {cell(r.get('row') or r.get('id'), 10):<10} "
              f"{cell(r.get('host'), 12):<12} {cell(r.get('pid'), 8):<8} "
              f"{r['process_liveness']['state']:<8} {cell(r.get('harness'), 10):<10} "
              f"{cell(r.get('purpose') or r.get('title') or r.get('claim'), 60)}")
    for e in errors:
        print(f"  ! {cell(e, 160)}")
    return status


def zai_plans_local():
    """zcode-tui plans --json from the local install (start plan + grants)."""
    rc, out, err = run(["zcode-tui", "plans", "--json"], 45)
    if rc != 0:
        # non-interactive PATHs often lack the ynpm bin dir — try the canonical paths
        for cand in (Path.home() / ".yggterm/ynpm/bin/zcode-tui",):
            if cand.exists():
                rc, out, err = run([str(cand), "plans", "--json"], 45)
                break
    if rc != 0:
        return None
    try:
        d = json.loads(out)
        return {"glm53_full_allowed": d.get("glm53_full_allowed"),
                "offpeak": d.get("offpeak"),
                "plans": [{"name": p.get("name"), "status": p.get("status"), "ends_at": p.get("ends_at")} for p in d.get("plans", [])]}
    except Exception:
        return None


def cmd_pressure(as_json):
    out = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "hosts": {}, "zai_plans": None, "queue": None, "dream": None}
    # local host
    rc, up, _ = run(["uptime"], 10)
    out["hosts"][os.uname().nodename] = {"uptime": up.strip() or "n/a"}
    # peers
    for h in fleet_hosts():
        rc, up, err = ssh(h, "uptime", 20)
        out["hosts"][h] = {"uptime": up.strip() if rc == 0 else f"UNREACHABLE: {(err or up).strip()[:60]}"}
    # zai plan quotas (local credentials)
    out["zai_plans"] = zai_plans_local()
    # executor queue depth, from the dream config — honest line if unreachable
    try:
        queue = json.loads((Path.home() / ".yggterm/config/dream/floors.json").read_text())["queue"]
        host, repo, cli = queue["host"], queue["repo"], queue["cli"]
    except (OSError, ValueError, KeyError, TypeError):
        out["queue"] = "not configured"
    else:
        rc, q, err = ssh(host, f"cd {repo} && {cli} status 2>/dev/null | head -10", 40)
        out["queue"] = q.strip() if rc == 0 else f"unreachable: {(err or q).strip()[:80]}"
    # dream orchestrator state (local)
    rc, d, _ = run(["python3", str(YGGBIN / "ygg-dream-orchestrator.py"), "status", "--json"], 60)
    if rc == 0:
        try:
            out["dream"] = json.loads(d)
        except Exception:
            out["dream"] = None
    if as_json:
        print(json.dumps(out, indent=1))
        return
    print("fleet pressure @", out["generated_at"])
    for h, v in out["hosts"].items():
        print(f"  {h:8} {v['uptime'][:90]}")
    if out["zai_plans"]:
        p = out["zai_plans"]
        print(f"  zai plans: glm53_full={'ALLOWED' if p.get('glm53_full_allowed') else 'blocked'} offpeak={'ok' if (p.get('offpeak') or {}).get('can_take') else 'gated'}")
    if out["queue"]:
        print("  queue:")
        for line in str(out["queue"]).splitlines():
            print("   ", line)
    if out["dream"]:
        d = out["dream"]
        print(f"  dream: staged={d['today']['staged']} backlog={d['queue']['backlog']} running={d['queue']['running']} armed={d['armed']}")


def cmd_board_scan(as_json):
    rc, out, err = run(["msgboard", "read", "dreams/features"], 30)
    if rc != 0:
        msg = f"board read failed: {(err or out).strip()[:100]}"
        print(json.dumps({"error": msg, "quality": "unavailable"}) if as_json else msg)
        return 3
    posts, skipped = [], 0
    for line in out.splitlines():
        if not line.strip():
            continue
        try:
            p = json.loads(line)
            if (not isinstance(p, dict) or not isinstance(p.get("ack_token"), str)
                    or not p.get("ack_token") or not isinstance(p.get("kind"), str)
                    or not isinstance(p.get("refs", []), list)
                    or not all(isinstance(ref, str) for ref in p.get("refs", []))):
                raise ValueError("invalid board record")
            posts.append(p)
        except (ValueError, TypeError):
            skipped += 1
    answered = {ref for p in posts if p.get("kind") == "answer"
                for ref in p.get("refs", []) if isinstance(ref, str)}
    open_dreams = [p for p in posts if p.get("kind") != "answer"
                   and not p.get("graduated_to") and p.get("ack_token") not in answered]
    # The source verb warns about skipped malformed records on stderr.
    # Successfully reading the surviving rows does not make coverage whole.
    quality = "unknown" if skipped or err.strip() else "verified"
    if as_json:
        print(json.dumps({"open_dreams": open_dreams, "total": len(posts), "quality": quality, "skipped": skipped}, indent=1))
        return 0 if quality == "verified" else 3
    print(f"board scan dreams/features — {len(open_dreams)} open of {len(posts)}; coverage {quality}")
    for p in open_dreams[:15]:
        print(f"  {str(p.get('ack_token') or '?')[:18]} {str(p.get('body') or '')[:90]}")
    return 0 if quality == "verified" else 3


def main():
    args = [a for a in sys.argv[1:] if a != "--json"]
    as_json = "--json" in sys.argv
    verb = args[0] if args else ""
    if verb == "agents":
        sys.exit(cmd_agents(as_json))
    elif verb in ("fleet", "pressure"):
        cmd_pressure(as_json)
    elif verb == "board":
        sys.exit(cmd_board_scan(as_json))
    else:
        print("usage: ygg-fleet.py <agents|fleet|board> [--json]")
        sys.exit(2)


if __name__ == "__main__":
    main()
