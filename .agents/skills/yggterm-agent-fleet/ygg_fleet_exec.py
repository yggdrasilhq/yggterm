"""Interactive fleet sentence forwarding over the enrolled SSH transport."""
import glob
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys

import ygg_v1 as v1
from ygg_command_tree import children

HARNESSES = ('claude', 'codex', 'agy', 'opencode', 'zcode', 'grok', 'gemini', 'muse')

# Only this fixed program is interpreted by the remote shell. All user data is
# positional, including the path and executable name.
REMOTE_SCRIPT = r'''requested=$1; kind=$2; shift 2
case "$requested" in
  '~') requested=$HOME ;;
  '~/'*) requested="$HOME/${requested#"~/"}" ;;
esac
if [ -n "$requested" ] && cd -- "$requested" 2>/dev/null; then
  printf 'ygg fleet: working directory: %s\n' "$PWD" >&2
else
  cd "$HOME" || exit 1
  printf 'ygg fleet: working directory: %s (requested directory unavailable)\n' "$PWD" >&2
fi
name=$1; shift
if command -v "$name" >/dev/null 2>&1; then
  executable=$(command -v "$name")
elif [ -x "$HOME/.ygg/ynpm/bin/$name" ]; then
  executable="$HOME/.ygg/ynpm/bin/$name"
elif [ -x "$HOME/.yggterm/ynpm/bin/$name" ]; then
  executable="$HOME/.yggterm/ynpm/bin/$name"
elif [ "$kind" = ygg ] && [ -x "$HOME/.local/bin/ygg" ]; then
  executable="$HOME/.local/bin/ygg"
else
  printf 'ygg fleet: %s not found on target\n' "$name" >&2
  exit 127
fi
if [ "$kind" = ygg ]; then export YGG_REMOTE_HOP=1; fi
exec "$executable" "$@"'''


def ssh_aliases(path=None, seen=None):
    """Discover literal aliases from OpenSSH config, including included files."""
    path = Path(path or Path.home() / '.ssh/config').expanduser()
    seen = seen if seen is not None else set()
    try:
        path = path.resolve()
        if path in seen:
            return set()
        seen.add(path)
        lines = path.read_text().splitlines()
    except OSError:
        return set()
    result = set()
    for line in lines:
        try:
            parts = shlex.split(line, comments=True)
        except ValueError:
            continue
        if not parts:
            continue
        key = parts[0].lower().rstrip('=')
        if key == 'host':
            result.update(p for p in parts[1:] if not any(c in p for c in '*?!'))
        elif key == 'include':
            for pattern in parts[1:]:
                pattern = os.path.expanduser(pattern)
                if not os.path.isabs(pattern):
                    pattern = str(path.parent / pattern)
                for child in glob.glob(pattern):
                    result.update(ssh_aliases(child, seen))
    return result


def hosts():
    root = v1.resolve_ygg_root()
    doc, _, _ = v1.read_fleet_views(root, read_only=True)
    return root, doc.get('hosts') or {}


def local_host_names():
    """Return lowercase verified host names that refer to the current machine."""
    names = set()
    host = socket.gethostname().strip().lower()
    if v1._is_re(host, v1.RE_ALIAS, 255):
        names.add(host)
    try:
        root = v1.resolve_ygg_root()
        if v1.fleet_paths(root)['hosts'].is_file():
            doc, _, _ = v1.read_fleet_views(root, read_only=True)
            self_entry = doc.get('self')
            self_n = (self_entry.get('name').strip().lower()
                      if isinstance(self_entry, dict) and isinstance(self_entry.get('name'), str)
                      else '')
            if v1._is_re(self_n, v1.RE_ALIAS, 64) and self_n != 'local-host':
                names.add(self_n)
    except (v1.V1Error, OSError, ValueError):
        pass
    return names


def _exit_status(code):
    """Map negative subprocess signal return codes to POSIX 128 + signal."""
    return 128 - code if code < 0 else code


def local_argv(cwd, sentence, is_ygg):
    words = ['sh', '-lc', REMOTE_SCRIPT, 'sh', cwd, 'ygg' if is_ygg else 'harness']
    words += (['ygg'] + sentence if is_ygg else sentence)
    return words


def ssh_argv(alias, command, enrolled, tty):
    if enrolled is None:
        argv = ['ssh']
        if tty:
            argv.append('-t')
        return argv + ['--', alias, command]
    argv = v1.build_pinned_ssh_argv(v1.verify_ssh_config(enrolled.root), enrolled.login,
        v1.fleet_paths(enrolled.root)['known_hosts'] / (enrolled.alias + '.pub'),
        enrolled.pin['algorithm'], enrolled.host, command)
    batch = argv.index('BatchMode=yes')
    del argv[batch - 1:batch + 1]
    if tty:
        argv.insert(1, '-t')
    return argv


def remote_command(cwd, sentence, is_ygg):
    return shlex.join(local_argv(cwd, sentence, is_ygg))


def main(rest):
    cwd = os.getcwd()
    dry = False
    as_json = False
    while rest and rest[0].startswith('-'):
        flag, *rest = rest
        if flag == '--cwd' and rest:
            cwd, *rest = rest
        elif flag == '--dry-run':
            dry = True
        elif flag == '--json':
            as_json = True
        else:
            print('ygg fleet: expected --cwd DIR, --json, --dry-run, HOST and sentence', file=sys.stderr)
            return 2
    if len(rest) < 2:
        print('ygg fleet: usage: ygg fleet [--cwd DIR] [--json] [--dry-run] HOST WORD [ARGS...]', file=sys.stderr)
        return 2
    alias, *sentence = rest
    reserved = children(('fleet',))
    if alias in reserved:
        print('ygg fleet: host name collides with reserved fleet word: ' + alias, file=sys.stderr)
        return 2
    verbs = children(())
    is_ygg = sentence[0] in verbs
    if not is_ygg and sentence[0] not in HARNESSES:
        print('ygg fleet: unknown sentence; ygg verbs: ' + ', '.join(verbs) + '; harnesses: ' + ', '.join(HARNESSES), file=sys.stderr)
        return 2
    if os.environ.get('YGG_REMOTE_HOP'):
        print('ygg fleet: nested remote invocation blocked', file=sys.stderr)
        return 3
    try:
        root, entries = hosts()
        if alias in entries:
            enrolled = v1.Enrollment(root, alias, entries[alias])
            if enrolled.transport == "tailscale_ssh":
                v1.verify_tailscale_enrollment(enrolled)
        elif alias in ssh_aliases() and v1._is_re(alias, v1.RE_ALIAS, 64):
            enrolled = None
            print('ygg fleet: using SSH config alias ' + alias, file=sys.stderr)
        elif alias.lower() in local_host_names():
            argv = local_argv(cwd, sentence, is_ygg)
            if dry:
                print(json.dumps(argv) if as_json else shlex.join(argv))
                return 0
            return _exit_status(subprocess.call(argv))
        else:
            print('ygg fleet: unknown host; enrolled hosts: ' + (', '.join(sorted(entries)) or '(none)'), file=sys.stderr)
            return 2
        tty = sys.stdin.isatty() and sys.stdout.isatty()
        command = remote_command(cwd, sentence, is_ygg)
        argv = ssh_argv(alias, command, enrolled, tty)
        if dry:
            print(json.dumps(argv) if as_json else shlex.join(argv))
            return 0
        if is_ygg:
            probe = shlex.join(["sh", "-lc", 'command -v ygg >/dev/null 2>&1 || [ -x "$HOME/.local/bin/ygg" ] || [ -x "$HOME/.ygg/ynpm/bin/ygg" ] || [ -x "$HOME/.yggterm/ynpm/bin/ygg" ] || exit 127'])
            result = subprocess.run(ssh_argv(alias, probe, enrolled, False), stdin=subprocess.DEVNULL)
            if result.returncode == 127:
                if enrolled is not None:
                    v1.bootstrap_remote_ygg(enrolled)
                else:
                    installer = [sys.executable, "-B", v1.dispersal_installer(), "install", "--remote", "--hosts", alias, "--json"]
                    if subprocess.run(installer, stdin=subprocess.DEVNULL).returncode:
                        print("ygg fleet: could not install ygg on target", file=sys.stderr)
                        return 3
            elif result.returncode:
                return _exit_status(result.returncode)
        return _exit_status(subprocess.call(argv))
    except (v1.V1Error, OSError, ValueError) as exc:
        print('ygg fleet: ' + str(exc), file=sys.stderr)
        return 3
