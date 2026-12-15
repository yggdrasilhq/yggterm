# Release bundle: `ygg` on a server with no checkout

A server that runs agent sessions should not need a clone of this repository, a Rust toolchain or
the desktop app just to have `ygg`. The release bundle is one signed directory that puts the
command line, its Python modules and the two Rust binaries it calls into one user's home.

## Install it

You need three things, and only the first may come from a download mirror:

- the bundle directory;
- `scripts/ygg-bundle-install.py`, taken from this repository;
- the SHA-256 of the publisher's release key.

The script runs before anything has been checked, so a copy that travelled with the bundle would
prove nothing about it. Save it in a directory of its own and point it at the bundle:

```sh
python3 -I ygg-bundle-install.py --bundle /path/to/ygg-bundle --trust-key-sha256 <hex>
~/.local/bin/ygg init
```

Nothing from the archive runs until the key, the signature and the archive hash have been checked.
The release lands under `~/.ygg`, and `~/.local/bin/ygg` points at the active one. A newer bundle
installs the same way. An older `release_seq` is refused.

A `~/.local/bin/ygg` left by `ygg-disperse.py` is pointed at the release. Any other existing
`~/.local/bin/ygg`, and an existing `ynpm` or `yggterm-headless`, is left alone; the installer says
when `ygg` still runs its own copy.

## What the host needs

- Linux, for the architecture and the glibc version recorded in `bundle.json` inside the archive.
  The binaries need the glibc of the machine that built them or newer, so build on the oldest
  distribution you mean to support.
- Python 3.10 or newer. The standard library is enough; PyYAML is read, if present, by the swarm
  configuration commands.
- `bash`, `openssl`, `readlink` and `dirname`. `ygg init` also checks for `ssh` and `flock`.

## What to expect from a fresh host

`ygg whoami --json` answers once `ygg init` has run. A healthy `ygg status --local --json` exits 0:
the host is `live` once it has scanned its own agent sessions, and reports how many are in each
attention state, with no session ids, paths or text. `leases_active` stays `unknown`, since nothing
counts leases yet. If the scan cannot run, the counts read `unknown` with a reason and the command
exits 3. It also exits 3 when a host's `dispatch` reads `unknown`, for example because its user
systemd could not be asked. Commands that drive terminal rows need a running yggterm daemon.

## Name your hosts and checkouts

The shipped files carry no host names. Tools that act across machines read
`~/.ygg/config/site.json`; without it each one assumes this machine only.

```json
{"primary_host": "host-a",
 "fleet_hosts": ["host-a", "host-b"],
 "checkouts": ["~/src"]}
```

`primary_host` runs builds, holds the budget ledger and is assumed for a row that names no machine.
Budget admission defers until it is set, on a standalone host too (its own name, or `local`).
`checkouts` lists the directories that hold repository clones. `critical_namespaces` lists the
memory namespaces the session hook syncs before the current one.

## Build and publish one

Keep the signing key outside the repository. Create it once:

```sh
openssl genpkey -algorithm Ed25519 -out release.key
```

Then, on a machine of the target architecture:

```sh
cargo build --release -p yggterm --bin yggterm-headless -p ynpm --bin ynpm --no-default-features
scripts/package-ygg-bundle.py --release-seq <n> --key release.key
```

The result is in `dist/ygg-bundle/`, and the command prints the key hash to publish. Publish the
install script and that hash somewhere a mirror of the bundle cannot change. Raise
`--release-seq` for every published release. The build refuses binaries whose version differs from
the workspace version, which catches a stale `target/` directory.

To check a build before publishing it:

```sh
YGG_BUNDLE_BIN_DIR=$PWD/target/release \
  python3 -m pytest .agents/skills/yggterm-agent-fleet/tests/test_ygg_bundle.py
```

The test installs into an empty home with only the listed commands on `PATH`. Run it with a Python
3.10 first on `PATH` to hold the minimum version.

## Send it to another host

A host that installed a bundle holds the pinned key, so `ygg join` can hand a newer bundle to a
peer instead of you copying the directory over:

```sh
YGG_RELEASE_BUNDLE=/path/to/ygg-bundle ygg join <host> --install --trust-key-sha256 <hex>
```

The peer's SSH host key has to be pinned and its root initialised first, and both sides must run
the same command contract. The join fails if the peer's `ygg` is not one it may point at the new
release. A release that changes the contract is refused with
`contract_hash_mismatch`: install that one on the peer with the script instead.
