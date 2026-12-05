# Building and packaging yggterm

This page holds the build, release and repository layout notes that used to live in the README.

## Build from source

Requirements:

- Rust `1.94.0`
- Node is not required for the release/install path
- no Ghostty checkout is required for the default embedded terminal path

Build:

```bash
cargo +1.94.0 build
```

Run:

```bash
cargo +1.94.0 run
```

## Release artifacts

Release packaging is generated from this repository and written to `dist/`.

Build the portable Linux release artifacts:

```bash
./scripts/package-release.sh linux-x86_64
```

Build only the Debian package:

```bash
./scripts/package-deb.sh
```

Current GitHub release matrix:

- `linux-x86_64`
- `linux-aarch64`
- `macos-x86_64`
- `macos-aarch64`
- `windows-x86_64`
- `windows-aarch64`
- Debian `.deb`

Each release artifact should also ship with a checksum.

## Repository layout

- `apps/yggterm`: CLI entrypoint and desktop launcher
- `crates/yggterm-core`: settings, workspace store, title generation, install detection, and browser state
- `crates/yggterm-server`: daemon, IPC, PTY runtime, and session orchestration
- `crates/yggterm-shell`: the Dioxus shell and app interaction surface
- `crates/yggterm-platform`: platform detection helpers
- `crates/yggterm-ghostty-bridge`: optional legacy bridge code, not part of the default path
- `scripts/`: installers, packaging, and release helpers
- `debian/`: Debian package metadata

Not here, deliberately: `yggui`, `yggui-contract` and `emd-renderer` live in
[`yggdrasilhq/libyggterm`](https://github.com/yggdrasilhq/libyggterm) and are
consumed as a git dependency pinned to one tag.
