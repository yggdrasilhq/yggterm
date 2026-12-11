# Release bundle: `ygg` on a server with no checkout

A server that runs agent sessions should not need a clone of this repository, a Rust toolchain or
the desktop app just to have `ygg`. The release bundle is one signed directory that puts the
command line, its Python modules and the two Rust binaries it calls into one user's home.

## Install it

You need the bundle directory and the SHA-256 of the publisher's release key. Get the hash by a
different route from the bundle: a key that travels with the files it signs proves nothing alone.

```sh
cd ygg-bundle
python3 -I ygg-bundle-install.py --trust-key-sha256 <hex>
~/.local/bin/ygg init
```

Nothing from the archive runs until the key, the signature and the archive hash have been checked.
The release lands under `~/.ygg`, and `~/.local/bin/ygg` points at the active one. A newer bundle
installs the same way. An older `release_seq` is refused.

An existing `~/.local/bin/ygg`, `ynpm` or `yggterm-headless` is left alone. If `ygg` was already
there, it keeps running its own copy and the installer says so.

## What the host needs

- Linux, for the architecture and the glibc version recorded in `bundle.json` inside the archive.
  The binaries need the glibc of the machine that built them or newer, so build on the oldest
  distribution you mean to support.
- Python 3.10 or newer. The standard library is enough; PyYAML is read, if present, by the swarm
  configuration commands.
- `bash`, `openssl`, `readlink` and `dirname`. `ygg init` also checks for `ssh` and `flock`.

## What to expect from a fresh host

`ygg whoami --json` answers once `ygg init` has run. `ygg status --local --json` exits 3 with
`ledger_unavailable`: nothing counts sessions or leases yet, so no host is reported as live.
Commands that drive terminal rows need a running yggterm daemon.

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

The result is in `dist/ygg-bundle/`, and the command prints the key hash to publish. Raise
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
the same command contract. A release that changes the contract is refused with
`contract_hash_mismatch`: install that one on the peer with the script instead.
