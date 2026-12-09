# Building, packaging and finding your way around the source

This page is for people who want to build yggterm themselves, produce release packages, or find
where a piece of the code lives. It covers the toolchain, the build commands, the release
artifacts, how the repository is laid out, and the evidence pipeline that ties release notes to
recorded proof. Installing a released build is covered in [getting-started.md](getting-started.md).

## Building from source

yggterm is pinned to Rust 1.94.0 in `rust-toolchain.toml`, so rustup picks the right compiler
automatically; the `+1.94.0` below just makes that explicit. You do not need Node to build or
install it, and the default embedded terminal does not need a Ghostty checkout.

```bash
cargo +1.94.0 build
```

To build and start the app in one step:

```bash
cargo +1.94.0 run
```

## Release packages

Release packaging runs from this repository and writes its output to `dist/`. Each artifact gets a
SHA-256 checksum file beside it, and the install scripts check that checksum before installing.

To build the portable Linux release for x86-64:

```bash
./scripts/package-release.sh linux-x86_64
```

To build only the Debian package:

```bash
./scripts/package-deb.sh
```

GitHub releases are built for these targets:

- `linux-x86_64`
- `linux-aarch64`
- `macos-x86_64`
- `macos-aarch64`
- `windows-x86_64`
- `windows-aarch64`
- a Debian `.deb`

## The app icon

Keep one SVG icon in the repository and generate the PNG from it, rather than editing two image
files by hand and letting them drift apart. The window icon, the desktop entry for direct installs
and the packaged integrations then all show the same artwork. Regenerating needs `rsvg-convert`:

```bash
./scripts/render-icon-assets.sh
```

By default it reads `assets/brand/yggterm-icon.svg` and writes `assets/brand/yggterm-icon-512.png`
at 512 pixels. You can pass a different source, output and size as the three arguments. The same
practice applies to any app built on the shared `yggui` interface components.

## How the repository is laid out

- `apps/yggterm`: the command-line entry point and desktop launcher, which builds both `yggterm`
  and `yggterm-headless`.
- `crates/yggterm-core`: settings, the workspace store, title generation, install detection and
  browser state.
- `crates/yggterm-server`: the background service, its communication with the app, the terminal
  runtime and session handling.
- `crates/yggterm-shell`: the Dioxus desktop app and everything you interact with in the window.
- `crates/yggterm-platform`: helpers for detecting and working with each operating system.
- `crates/ynpm`: `ynpm` and `ynpx`, the package and update tool.
- `crates/yggterm-webprobe`: a tool for measuring where the time goes when a web view starts.
- `crates/yggterm-gtk-glue`: a Linux-only placeholder reserved for future Ghostty embedding work.
- `crates/yggterm-ghostty-bridge`: optional older bridge code, not used by default.
- `crates/yggterm-wpe`: a headless WPE WebKit engine for web views driven by agents. It is kept
  outside the main workspace build.
- `scripts/`: the installers, packaging and release helpers.
- `debian/`: Debian package metadata.
- `tools/`: Python components for the `ygg` command line and test harnesses.

Some pieces live elsewhere on purpose. `yggui`, `yggui-contract` and `emd-renderer` are in
[`yggdrasilhq/libyggterm`](https://github.com/yggdrasilhq/libyggterm) and are used as a git
dependency pinned to one tag, so a fresh clone of yggterm always builds.

## Release notes backed by evidence

yggterm is the first user of a pipeline meant for every desktop app built on `yggui`. Instead of
treating release notes, testing evidence and demo recordings as three separate chores, the same
material feeds all three:

- repeatable scripts that drive the app;
- interface and service traces that are always switched on;
- proof bundles holding screenshots, recordings and state dumps;
- changelog entries that point at those proof bundles;
- release pages and promotional material generated from the same evidence.

Later `yggui` apps should be able to reuse the same manifest format, scripts, proof bundle layout
and release-page generation. The details are here:

- [demos/ARCHITECTURE.md](demos/ARCHITECTURE.md): how the pipeline fits together.
- [demos/FORMAT.md](demos/FORMAT.md): the proof bundle format.
- [demos/STYLE.md](demos/STYLE.md): how demos should look and read.
- [artifacts/demos/unreleased/README.md](../artifacts/demos/unreleased/README.md): bundles for
  changes not yet released.
- [.agents/skills/yggui-changelog-demo/SKILL.md](../.agents/skills/yggui-changelog-demo/SKILL.md):
  the procedure for capturing a bundle.

## See also

- [getting-started.md](getting-started.md): installing a released build.
- [integration-testing.md](integration-testing.md): the end-to-end test harness.
- [vendor-upgrade-path.md](vendor-upgrade-path.md): moving the vendored crates forward.
- [DEPENDENCY-LICENCES.md](DEPENDENCY-LICENCES.md): the licences of every dependency.
- [CONTRIBUTING.md](../CONTRIBUTING.md): how to contribute.
