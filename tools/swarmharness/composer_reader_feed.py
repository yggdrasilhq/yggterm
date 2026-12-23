#!/usr/bin/python3 -I
"""Feed the managed composer's Codex home, then run the tick.

    composer_reader_feed.py [--home DIR] -- TICK [ARG ...]

Puts a READER copy (access and id token, a sentinel in place of the refresh grant) of the placed
account into the managed CODEX_HOME, then replaces itself with the tick. The account is named in
`codex-account` beside this file; the managed home is `../dispatch/codex-home` from here. The copy
comes from the auth pool's own verbs: `access --for-reader` where this host is the lineage writer,
`sync` (a pull from the writer) otherwise. It never writes the pool, never holds or presents a
refresh grant and never runs the Codex CLI.

A renewal can be due while it has to wait: a native CLI holds the sign-in here or on the writer,
or the writer or one of its peers is asleep. That is not a fault. The tick then runs on the copy
already placed if it has more than an hour left, and is otherwise skipped with exit 0 and the
reason. Every other refusal exits 1 without running the tick, however good the cached copy still is.

It wraps the tick, instead of running before it, because only a wrapper can skip the tick without
failing the unit.
"""
import base64
import json
import os
import pwd
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PLACE = os.path.join(HERE, "codex-account")
DEST = os.path.join(os.path.dirname(HERE), "dispatch", "codex-home", "auth.json")
SENTINEL = "ygg-reader:"
PULLED = ("reader_pulled", "superseded_moved", "lineage_moved", "writer_fresh", "writer_refreshed")
FLOOR_S = 3600      # a tick is not started on a token with less left than this


def refuse(why):
    sys.exit(f"feed refused: {why}")


def exp_of(token):
    try:
        body = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["exp"]
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return 0


def load(path):
    try:
        with open(path, "rb") as f:
            return json.loads(f.read())
    except (OSError, ValueError):
        return {}


def tokens(record):
    return record.get("tokens") or {}


def first_json(text):
    try:
        return json.JSONDecoder().raw_decode(text.lstrip())[0]
    except ValueError:
        return {}


def auth(home, *args):
    env = {"HOME": home, "PATH": f"/usr/bin:/bin:{home}/.local/bin", "LANG": "C.UTF-8"}
    script = os.path.join(home, ".ygg", "bin", "ygg", "ygg-auth.py")
    return subprocess.run([sys.executable, "-B", script, "--harness", "codex", *args, "--json"],
                          env=env, capture_output=True, text=True, timeout=120)


def host_name(home):
    try:
        with open(os.path.join(home, ".ygg", "auth", ".host-alias")) as f:
            return f.read().strip() or socket.gethostname()
    except OSError:
        return socket.gethostname()


def run(tick):
    sys.stdout.flush()
    sys.stderr.flush()
    os.execvp(tick[0], tick)


def pull(home, slug):
    """`sync` pulls from the writer. Returns why it has to wait, or None once the pull went
    through. Anything else is a fault and fails the unit."""
    out = auth(home, "sync", "--slug", slug)
    doc = first_json(out.stdout)
    row = next((r for r in doc.get("lineages") or [] if r.get("slug") == slug), {})
    state = row.get("state")
    if state == "local_deferred":
        return "a native codex CLI is running for this auth home"
    if state == "writer_deferred":
        return "the writer is holding its renewal or cannot be reached"
    if row.get("writer_unreachable"):
        return "the writer cannot be reached"
    if out.returncode == 0 and state in PULLED:
        return None
    why = row.get("message") or row.get("note") or (doc.get("error") or {}).get("message") or out.stderr or state
    refuse(f"pull from the writer failed ({str(why).strip()[-200:]})")


def held(why, account_id, tick):
    """A renewal is waiting. Run on the copy already placed while it is good, else skip."""
    placed = tokens(load(DEST))
    left = exp_of(placed.get("access_token")) - time.time()
    if (left > FLOOR_S and placed.get("account_id") == account_id
            and str(placed.get("refresh_token", "")).startswith(SENTINEL)):
        print(f"feed: renewal waits ({why}); running on the copy already placed, {left / 3600:.1f}h left")
        run(tick)
    print(f"feed: tick skipped, no token with more than an hour left while renewal waits ({why})")
    sys.exit(0)


def main(argv):
    home = pwd.getpwuid(os.getuid()).pw_dir      # the unit's HOME is the service home, not this
    if argv[:1] == ["--home"] and len(argv) > 1:
        home, argv = argv[1], argv[2:]
    if argv[:1] != ["--"] or len(argv) < 2:
        print("usage: composer_reader_feed.py [--home DIR] -- TICK [ARG ...]", file=sys.stderr)
        sys.exit(2)
    tick = argv[1:]
    try:
        with open(PLACE) as f:
            slug = f.read().strip()
    except OSError:
        refuse("no account is placed (codex-account beside this script)")
    pool = os.path.join(home, ".ygg", "auth", "codex", slug + ".json")
    store = load(pool)
    if not store:
        refuse(f"no {slug} lineage in the pool")
    account_id = tokens(store).get("account_id")
    waiting, rec = None, None
    if not str(tokens(store).get("refresh_token", "")).startswith(SENTINEL):
        out = auth(home, "access", "--slug", slug, "--for-reader")
        doc = first_json(out.stdout)
        if out.returncode != 0 and (doc.get("error") or {}).get("reason") == "not_writer":
            pass          # another host writes this account: pull from it, like any reader
        elif out.returncode != 0:
            error = doc.get("error") or {}
            if error.get("reason") == "native_cli_running":
                held("a native codex CLI is running for this auth home", account_id, tick)
            if error.get("reason") == "held_unproven" and error.get("waiting_on_peer"):
                held("a peer that may hold a newer grant is unreachable", account_id, tick)
            refuse(f"writer access failed ({str(error.get('message') or out.stderr).strip()[-200:]})")
        if out.returncode == 0:
            if doc.get("renewal_deferred"):
                waiting = str(doc["renewal_deferred"])
                print(out.stderr.strip())
            rec = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
                   "tokens": {"id_token": doc.get("id_token"), "access_token": doc.get("access_token"),
                              "refresh_token": SENTINEL + host_name(home), "account_id": doc.get("account_id")},
                   "last_refresh": doc.get("last_refresh")}
    if rec is None:
        waiting = pull(home, slug)                        # a pull from the writer, only when due
        rec = load(pool)
    tok = tokens(rec)
    reader_copy = str(tok.get("refresh_token", "")).startswith(SENTINEL)
    short = exp_of(tok.get("access_token")) < time.time() + FLOOR_S
    if waiting and (short or not reader_copy):
        held(waiting, account_id, tick)
    if not reader_copy:
        refuse("would write a refresh grant")
    if short:
        refuse(f"{slug} access token expires within an hour")
    cur = tokens(load(DEST))
    if cur.get("access_token") == tok["access_token"] and str(cur.get("refresh_token", "")).startswith(SENTINEL):
        print(f"feed: current ({slug})")
    else:
        d = os.path.dirname(DEST)
        tmp = os.path.join(d, ".feed.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        os.write(fd, json.dumps(rec, indent=2).encode())
        os.fsync(fd)
        os.close(fd)
        os.replace(tmp, DEST)
        dfd = os.open(d, os.O_RDONLY)
        os.fsync(dfd)
        os.close(dfd)
        print("feed: placed reader copy of %s, access h left %.1f"
              % (slug, (exp_of(tok["access_token"]) - time.time()) / 3600))
    run(tick)


if __name__ == "__main__":
    main(sys.argv[1:])
