#!/usr/bin/env bash
# SessionStart: copy hand-authored Claude skills that a fleet host is missing.
#
# Sibling of fleet-memory-sync.sh, same mesh: snapshot, pull from every peer,
# then push to every peer. Two passes means a skill that exists only on one
# host reaches the others via this host in one run.
#
# WHY: skills are shared fleet knowledge exactly like memory (data-fabric,
# an evidentiary-graph skill), and they were drifting silently — that skill
# lived on two hosts but never reached the third, so a session there ran the
# campaign without its own doctrine.
#
# IT ONLY ADDS. A file that already exists on the receiving host is never
# replaced, and nothing is deleted. Files that differ between hosts are named in
# the report for a person or an agent to reconcile. Newest-mtime-wins was
# rejected: skill files are edited independently on several hosts (an
# append-only log above all), and the copy with the latest mtime can be the one
# missing the most lines.
#
# WHAT IS NOT SYNCED, on any host:
#   - anything another installer owns: the gstack checkout and the skill dirs it
#     names, and every entry that is a symlink (or has a symlinked SKILL.md) on
#     any reachable host. `gstack-upgrade` and the package manager are those
#     paths. Skill text is versioned with its install; copying it onto a host
#     with other binaries yields a skill naming flags that host does not have.
#   - dot entries (trash) and `synced/`, which the harness manages per account.
# The list is DERIVED, never hardcoded, so new hand-written skills propagate on
# their own. A peer whose list cannot be read is skipped.
#
# This hook must never fail a session: it always exits 0.

set -uo pipefail

# ⛔ THE FLEET ROSTER IS CONFIGURATION, NOT A CONSTANT (the ygg-memory law):
# $YGG_FLEET_MESH (comma list) > ~/.yggterm/auth/.fleet-hosts > none (skip
# loudly). Never hardcode the fleet's private host names in a public repo.
MESH=()
if [ -n "${YGG_FLEET_MESH:-}" ]; then
  IFS=, read -r -a MESH <<< "$YGG_FLEET_MESH"
elif [ -f "$HOME/.yggterm/auth/.fleet-hosts" ]; then
  # `|| [ -n "$line" ]`: read fails on a last line with no newline, and a
  # one-line roster written that way would otherwise read as empty.
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%%#*}"; line="${line//,/ }"; line="$(echo $line)"
    [ -z "$line" ] && continue
    for entry in $line; do MESH+=("$entry"); done
  done < "$HOME/.yggterm/auth/.fleet-hosts"
fi
if [ "${#MESH[@]}" -eq 0 ]; then
  report() { printf '%s\n' "$*"; }
  report "fleet-skill-sync: no fleet roster (env or ~/.yggterm/auth/.fleet-hosts); skipped."
  exit 0
fi
SKILLS="$HOME/.claude/skills"
GSTACK="$SKILLS/gstack"
BACKUP_ROOT="$HOME/.claude/skill-backups"
KEEP_BACKUPS=10
LOCK="$HOME/.yggterm/fleet-skill-sync.lock"
SSH_OPTS="ssh -o BatchMode=yes -o ConnectTimeout=8 -o LogLevel=ERROR"
STAMP=$(date +%Y%m%d-%H%M%S)

report() { printf '%s\n' "$*"; }

# SELF is derived, not mapped: every roster entry is a peer, and add-only copies
# against this host's own alias are a natural no-op, so an alias/hostname
# mismatch can never silently exclude the local host.
SELF="$(hostname)"
PEERS=("${MESH[@]}")

# Serialize concurrent session starts so two rsyncs never interleave.
if command -v flock >/dev/null 2>&1; then
  exec 9>"$LOCK"
  flock -w 30 9 || { report "fleet-skill-sync: another session holds the lock; skipped."; exit 0; }
fi

mkdir -p "$SKILLS"

# Names another installer owns, as seen on one host.
managed_names() {
  cd "$HOME/.claude/skills" 2>/dev/null || return 0
  ls -1 gstack 2>/dev/null
  local d
  for d in *; do
    if [ -L "$d" ] || [ -L "$d/SKILL.md" ]; then printf '%s\n' "$d"; fi
  done
  return 0
}

LIVE=()
owned="$(managed_names)"
for peer in "${PEERS[@]}"; do
  if names=$($SSH_OPTS "$peer" "$(declare -f managed_names); managed_names" 2>/dev/null); then
    LIVE+=("$peer")
    owned="$owned"$'\n'"$names"
  else
    report "fleet-skill-sync: peer '$peer' unreachable — skipping it this run."
  fi
done

if [ ${#LIVE[@]} -eq 0 ]; then
  report "fleet-skill-sync: no peers reachable from $SELF — working from local skills only."
  exit 0
fi

# No trailing slash: a symlink is not a directory to rsync's pattern matcher.
EXCL=('--exclude=/.*' --exclude=/synced --exclude=/gstack
      --exclude=.git --exclude=node_modules --exclude=__pycache__)
while IFS= read -r name; do
  [ -n "$name" ] || continue
  EXCL+=("--exclude=/$name")
done < <(printf '%s\n' "$owned" | sed 's#/$##' | sort -u)

backup="$BACKUP_ROOT/$STAMP"
mkdir -p "$backup"
rsync -a "${EXCL[@]}" "$SKILLS/" "$backup/" 2>/dev/null

# copy_missing SRC DST: add what DST lacks, never replace. Adds to $copied.
copy_missing() {
  local out rc
  out=$(rsync -az -K --ignore-existing --itemize-changes "${EXCL[@]}" -e "$SSH_OPTS" \
    "$1" "$2" 2>/dev/null)
  rc=$?
  [ "$rc" -eq 0 ] || report "fleet-skill-sync: copy $1 -> $2 FAILED (rsync exit $rc)."
  copied=$((copied + $(printf '%s\n' "$out" | grep -c '^[<>]')))
}

# Pass 1: collect the union from every peer. The remote path is relative so it
# resolves in the remote user's own home.
copied=0
for peer in "${LIVE[@]}"; do
  $SSH_OPTS "$peer" 'mkdir -p ~/.claude/skills' 2>/dev/null
  copy_missing "$peer:.claude/skills/" "$SKILLS/"
done
pulled=$copied

# Pass 2: hand the union back out.
copied=0
for peer in "${LIVE[@]}"; do
  copy_missing "$SKILLS/" "$peer:.claude/skills/"
done
pushed=$copied

# What is left differing was edited on some host. Name it, do not choose.
differing=$(
  for peer in "${LIVE[@]}"; do
    rsync -rl --dry-run --checksum --existing --out-format='%n' "${EXCL[@]}" -e "$SSH_OPTS" \
      "$SKILLS/" "$peer:.claude/skills/" 2>/dev/null
  done | grep -v '/$' | sort -u
)
ndiff=$(printf '%s' "$differing" | grep -c .)

synced=$(find "$SKILLS" -maxdepth 2 -name SKILL.md 2>/dev/null | while read -r f; do
  d=$(basename "$(dirname "$f")")
  printf '%s\n' "$owned" | grep -qx "$d" || { [ "$d" = gstack ] || echo "$d"; }
done | wc -l)

report "fleet-skill-sync: ${pulled} in, ${pushed} out, ${synced} skills (peers: ${LIVE[*]})"
if [ "$ndiff" -gt 0 ]; then
  report "fleet-skill-sync: ${ndiff} file(s) differ between hosts and were left as they are: $(printf '%s\n' "$differing" | head -8 | tr '\n' ' ')"
elif [ $((pulled + pushed)) -eq 0 ]; then
  report "fleet-skill-sync: already converged."
fi

if [ -d "$BACKUP_ROOT" ]; then
  ls -1d "$BACKUP_ROOT"/*/ 2>/dev/null | sort -r | tail -n +$((KEEP_BACKUPS + 1)) \
    | while read -r old; do rm -rf "$old"; done
fi

exit 0
