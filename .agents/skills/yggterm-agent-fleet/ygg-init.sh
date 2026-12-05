#!/usr/bin/env bash
# ygg init / ygg doctor — the deterministic onboarding engine.
#
# The yggterm-onboarding SKILL explains; this script DOES. Tiers:
#   0  node sanity            python3, bun, flock, ssh, rsync, git — fix hints, no changes
#   1  verbs + memory hub     dispersal present, hub reachable, sync works
#   2  observability          row registry present, agent shims healthy
#   3  swarm services (OPT-IN) dream orchestrator config + units (spawner timer);
#                             runs only for `--tier 3` or `--arm`, never by default
#
# usage: ygg init [--tier N] [--arm] [--fix]
#        ygg doctor [--fix]          (same engine, tiers 0-2 only)
set -uo pipefail
YGGBIN="${YGG_BIN_DIR:-$HOME/.yggterm/bin/ygg}"
TIER=2 ARM=0 FIX=0
MODE="${1:-init}"
shift || true
while [ $# -gt 0 ]; do
  case "$1" in
    --tier) TIER="$2"; shift 2 ;;
    --arm) ARM=1; TIER=3; shift ;;
    --fix) FIX=1; shift ;;
    *) shift ;;
  esac
done
[ "$MODE" = "doctor" ] && TIER=2

pass=0; fail=0
ok()   { echo "  ok   $1"; pass=$((pass+1)); }
bad()  { echo "  FAIL $1"; fail=$((fail+1)); }
fix()  { [ "$FIX" = 1 ] && shift 0; }

echo "ygg $MODE — tier $TIER $( [ "$FIX" = 1 ] && echo '(fix mode)')"

# ---- tier 0: node sanity ----------------------------------------------------
echo "tier 0 — node sanity"
for bin in python3 ssh flock; do
  command -v "$bin" >/dev/null 2>&1 && ok "$bin" || bad "$bin missing — install the required executable using the system package manager"
done
for bin in git rsync; do
  command -v "$bin" >/dev/null 2>&1 && ok "$bin" || echo "  warn $bin missing (optional)"
done
if command -v bun >/dev/null 2>&1 || [ -x "$HOME/.bun/bin/bun" ]; then ok bun; else echo "  warn bun missing (optional)"; fi

if [ "$MODE" = "init" ] && [ -f "$YGGBIN/ygg-fs.py" ]; then
  FS_ERR="$(python3 -B "$YGGBIN/ygg-fs.py" init 2>&1 >/dev/null)" && FS_RC=0 || FS_RC=$?
  if [ "$FS_RC" = 0 ]; then
    ok "root identity initialized (~/.ygg/root.json)"
  else
    # The reason is the whole value of this line: a bare failure sends the
    # reader to re-run the initializer by hand to learn what it said.
    bad "root identity initialization failed (exit $FS_RC): $(printf '%s' "$FS_ERR" | tail -n 3 | tr '\n' ' ' | cut -c1-300)"
  fi
fi
if [ "$MODE" = "init" ] && [ -f "$YGGBIN/ygg_v1.py" ] && [ -f "$YGGBIN/ygg_command_tree.py" ]; then
  if python3 -B -c "import sys; sys.path.insert(0, '$YGGBIN'); import ygg_v1; ygg_v1.ensure_ssh_config(ygg_v1.resolve_ygg_root())" >/dev/null 2>&1; then
    ok "fleet ssh_config generated"
  else
    bad "fleet ssh_config generation failed"
  fi
fi

# ---- tier 1: verbs + memory hub --------------------------------------------
echo "tier 1 — verbs + memory hub"
if [ -d "$YGGBIN" ] && [ -f "$YGGBIN/ygg-disperse.py" ]; then
  ok "dispersal tree at $YGGBIN"
else
  echo "  warn dispersal tree missing"
fi
if [ -x "$HOME/.local/bin/ygg-memory" ] || [ -x "$YGGBIN/ygg-memory" ]; then
  ok "ygg-memory runner present"
  if python3 "$HOME/.local/bin/ygg-memory.py" now >/dev/null 2>&1 || python3 "$YGGBIN/ygg-memory.py" now >/dev/null 2>&1; then
    ok "memory hub answers (now)"
  else
    echo "  warn memory hub not answering"
  fi
else
  echo "  warn ygg-memory runner missing (optional)"
fi

# Portable private steering is seeded only in explicit fix mode. This does
# not stamp a harness, arm automation or import a legacy private repository.
if [ "$FIX" = 1 ] && [ -f "$YGGBIN/ygg-fs.py" ] && [ -f "$YGGBIN/ygg-steer.py" ]; then
  if python3 "$YGGBIN/ygg-fs.py" init && python3 "$YGGBIN/ygg-steer.py" init; then
    ok "portable steering organization initialized; inspect with ygg steer plan"
  else
    bad "portable steering held; inspect ygg fs status and ygg steer init"
  fi
fi

# ---- tier 2: observability --------------------------------------------------
echo "tier 2 — observability"
# The row registry belongs to the GUI tier; a CLI-only host legitimately lacks it.
[ -f "$YGGBIN/ygg_row.py" ] && ok "row registry shipped" || echo "  warn row registry not shipped (GUI tier; not needed on a CLI-only host)"
if [ "$(systemctl --user is-active yggterm-dream-spawner.timer 2>/dev/null || true)" = "active" ] && [ ! -e "$HOME/.yggterm/config/dream/enabled" ]; then
  bad "spawner timer active but NOT armed — harmless (passes no-op) but confusing; arm or disable"
fi

# ---- tier 3: swarm services (opt-in) ----------------------------------------
if [ "$TIER" -ge 3 ]; then
  echo "tier 3 — swarm services (opt-in; nothing arms without --arm or manual touch)"
  CFG="$HOME/.yggterm/config/dream/floors.json"
  if [ -f "$CFG" ]; then ok "dream config exists ($CFG)"; else
    if [ "$FIX" = 1 ]; then python3 "$YGGBIN/ygg-dream-orchestrator.py" status >/dev/null 2>&1 && ok "dream config generated" || bad "dream config generation failed"
    else bad "dream config missing — generated on first orchestrator run or --fix"; fi
  fi
  for u in yggterm-dream-spawner.service yggterm-dream-spawner.timer; do
    if [ -f "$HOME/.config/systemd/user/$u" ]; then ok "$u installed"
    elif [ "$FIX" = 1 ] && [ -f "$YGGBIN/systemd/$u" ]; then
      mkdir -p "$HOME/.config/systemd/user"
      sed "s|%h|$HOME|g" "$YGGBIN/systemd/$u" > "$HOME/.config/systemd/user/$u"
      systemctl --user daemon-reload && ok "$u installed + daemon-reloaded"
    else bad "$u not installed — --fix installs it (systemd hosts)"
    fi
  done
  if [ "$ARM" = 1 ]; then
    mkdir -p "$HOME/.yggterm/config/dream" && touch "$HOME/.yggterm/config/dream/enabled"
    ok "DREAMING ARMED on this host (single-host law: arm exactly ONE host)"
  fi
fi

echo "ygg $MODE: $pass ok, $fail fail"
[ "$fail" -gt 0 ] && exit 1
exit 0
