#!/bin/bash
# composer_deploy — install the fleet lesson miner on THIS host. It must
# run on any fleet host; $HOME-relative.
#
# Usage: composer_deploy.sh [--repo PATH] [--ref GIT_REF] [--arm-timer]
#   --repo      yggterm checkout to copy from (default ~/gh/yggterm)
#   --ref       git ref to read the kernel from when the checkout lacks it
#               (default origin/lane/composer)
#   --arm-timer install + enable the hourly tick timer (arming is EXPLICIT:
#               one host, owner-directed — steer onboarding law)
#
# Enrollment is NEVER auto-enabled: the manifest template lands disabled
# (empty sources) at ~/.yggterm/config/swarm/composer-sources.json unless
# one already exists. Sources are owner-gated (default-deny).
set -eu
REPO="$HOME/gh/yggterm"; REF="origin/lane/composer"; ARM=0
while [ $# -gt 0 ]; do case "$1" in
  --repo) REPO="$2"; shift 2;; --ref) REF="$2"; shift 2;; --arm-timer) ARM=1; shift;;
  *) echo "unknown arg $1" >&2; exit 2;; esac; done
K="$HOME/.yggterm/swarm/composer/kernel"
mkdir -p "$K" "$HOME/.local/bin" "$HOME/.yggterm/config/swarm" "$HOME/.yggterm/log"
SRC="$REPO/tools/swarmharness"
# The whole kernel module SET installs or none of it does (repair R3-4):
# every module is staged into one directory and compile-checked BEFORE any
# installed module is replaced, so a failure on the last file cannot leave a
# half-new kernel beside old modules. composer_discovery.py joins the set at
# integration: until that module exists in the source checkout or the ref,
# a deploy from such a source refuses loudly (fail-closed — an operator who
# believes the set complete must never silently deploy it short).
MODULES="composer.py swarmconfig.py durable_fs.py session_review.py brain_route.py brain_observations.py composer_discovery.py"
STAGE="$K/.stage.$$"
mkdir -p "$STAGE"
trap 'rm -rf "$STAGE"' EXIT
for f in $MODULES; do
  # A missing ref, an empty git-show or a non-compiling module keeps every
  # installed module in place. compile() never writes bytecode, so staging
  # leaves no __pycache__ stragglers (py_compile did).
  if [ -f "$SRC/$f" ]; then
    cp "$SRC/$f" "$STAGE/$f"
  else
    if ! git -C "$REPO" show "$REF:tools/swarmharness/$f" > "$STAGE/$f"; then
      echo "git show failed for $f (ref $REF); keeping installed modules" >&2
      exit 1
    fi
  fi
  if [ ! -s "$STAGE/$f" ]; then
    echo "refusing empty kernel module $f (ref $REF); keeping installed modules" >&2
    exit 1
  fi
  if ! python3 -I -c "compile(open('$STAGE/$f','rb').read(),'$f','exec')"; then
    echo "kernel module $f does not compile; keeping installed modules" >&2
    exit 1
  fi
done
# every staged module compiled: replace the installed set, atomically per file
for f in $MODULES; do
  mv "$STAGE/$f" "$K/$f"
done
SELF="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$SELF/composer-tick.py" ] && [ "$SELF" != "$HOME/.local/bin" ]; then
  # Same tmp+mv atomicity for the bin copies: never truncate a live script.
  for b in composer-tick.py composer_review.py; do
    if [ -f "$SELF/$b" ]; then
      TMPB="$HOME/.local/bin/$b.tmp.$$"
      cp "$SELF/$b" "$TMPB"
      mv "$TMPB" "$HOME/.local/bin/$b"
    fi
  done
fi
chmod +x "$HOME/.local/bin"/composer-tick.py "$HOME/.local/bin"/composer_review.py 2>/dev/null || true
M="$HOME/.yggterm/config/swarm/composer-sources.json"
if [ ! -f "$M" ]; then
  cat > "$M" <<'JSON'
{
  "owner_directive": "TEMPLATE - NOT ARMED. Sources stay EMPTY until the owner approves this host's enrollment (default-deny: anything unlisted is NOT enrolled).",
  "privacy_law": "fingerprints/counts/byte-spans only; never message bodies; zero model calls",
  "excluded_explicitly": ["~/.ssh", "~/.gnupg", "vaults", "credential stores", "auth.json", "~/.yggterm/auth"],
  "sources": {}, "bounds": {"max_bytes_per_source": 262144, "claim_cap": 5, "max_pages": 10, "max_outbox": 200}
}
JSON
  echo "manifest: TEMPLATE written (disarmed)"
else
  echo "manifest: existing enrollment preserved"
fi
if [ "$ARM" = "1" ]; then
  mkdir -p ~/.config/systemd/user
  cat > ~/.config/systemd/user/composer-tick.service <<UNIT
[Unit]
Description=composer tick - fleet lesson miner
[Service]
Type=oneshot
ExecStart=%h/.local/bin/composer-tick.py
TimeoutStartSec=600
UNIT
  cat > ~/.config/systemd/user/composer-tick.timer <<UNIT
[Unit]
Description=run composer tick hourly
[Timer]
OnCalendar=*:45
Persistent=true
[Install]
WantedBy=timers.target
UNIT
  systemctl --user daemon-reload && systemctl --user enable --now composer-tick.timer
  echo "timer: ARMED (hourly :45)"
fi
python3 -I -B -c "import sys, pathlib; sys.path.insert(0, str(pathlib.Path.home()/'.yggterm/swarm/composer/kernel')); import composer; print('kernel import ok')" 2>/dev/null || { echo "KERNEL IMPORT FAILED" >&2; exit 1; }
echo "composer deployed on $(hostname -s)"
