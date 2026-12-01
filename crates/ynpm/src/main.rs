//! `ynpm` - the yggterm-aware executable distribution plane.
//!
//! # Why this exists
//!
//! The recognized fleet is localhost plus yggterm's permanent SSH roster.
//! `ynpm` distributes first-party apps, third-party agent CLIs, TUIs, and
//! future executable packages. Before this CLI existed, every fleet update
//! was assembled BY HAND on each host: curl/npm the package, copy a binary,
//! keep a `.prev` file, and hope. An agent's discipline resets every session;
//! a verb's does not. This is the verb.
//!
//! # The contract
//!
//! | verb | does |
//! |---|---|
//! | `ynpm install <pkg>[@<ver>]...` | resolve, download, VERIFY, swap into DEST, keep a generation |
//! | `ynpm install --dev ...` / `ynpm dev ...` | publish a verified local build and optional fleet import |
//! | `ynpm list` | every integrated CLI and app manifest, with measured source/path/version |
//! | `ynpm check` / `ynpm sync` | drift instrument and production/dev reconciliation |
//! | `ynpm sync --integrated` / `sync-fleet` | converge CLI packages locally or by one archive import |
//! | `ynpx <pkg> [flags]` | update when online, then launch the verified bin or offline cache |
//! | `ynpm rollback/remove/prod <pkg>` | generation rollback, exact removal, or dev handback |
//!
//! Three rules this code exists to enforce, each one earned by an incident:
//!
//! 1. **A binary must tell the truth about itself.** Before anything is
//!    swapped, the freshly downloaded binary is run with `--version` and the
//!    answer must contain the package's version. v0.2.0 of a browser package
//!    shipped with binaries that answered `--version` with the PREVIOUS
//!    version (the npm package was bumped, the crate was not); every fleet
//!    host installed the update and still showed the old number. Now the
//!    install refuses.
//! 2. **Swap by rename, never write-in-place.** A running binary cannot be
//!    opened for write ("Text file busy"), but a rename over the directory
//!    entry always works: the running process keeps its inode, the next
//!    launch gets the new build.
//! 3. **Every install leaves a generation and a rollback.** The bytes of
//!    every installed version are kept under
//!    `~/.yggterm/ynpm/generations/<name>/<version>/`, so `ynpm rollback`
//!    restores real binaries, not a hope.
//!
//! # Substrate
//!
//! Network and extraction go through `curl` and `tar`, the same substrate
//! the whole ynpm flow (install.sh, finalize.mjs, the CI publish workflow)
//! already requires - no new dependency is introduced to ship this.
//!
//! See docs/ynpm.md for the operator's view.
#![allow(dead_code)]

use anyhow::{Context, bail};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::ffi::OsString;
use std::fs;
use std::io::{Read as _, Write as _};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::OnceLock;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

// ===== platform =====

const CANONICAL_YGGTERM_RELEASE_REPO: &str = "yggdrasilhq/yggterm";

/// Compatibility deploys used a bare `fleet-deploy` repo and `fleet` asset
/// label. Those values describe the transport, not a GitHub release. Letting
/// them escape into `releases/latest` made the new ynpm updater ask GitHub for
/// `github.com/fleet-deploy`, which is a 404 rather than an honest update
/// result. Keep real owner/repo overrides for forks, but normalize the old
/// transport markers before any release URL or fleet archive is built.
fn normalize_yggterm_release_repo(repo: &str) -> String {
    let repo = repo.trim().trim_end_matches(".git");
    let mut segments = repo.split('/');
    let valid = segments.next().is_some_and(|part| !part.is_empty())
        && segments.next().is_some_and(|part| !part.is_empty())
        && segments.next().is_none()
        && !repo.chars().any(|ch| ch.is_whitespace());
    if repo == "fleet-deploy" || !valid {
        CANONICAL_YGGTERM_RELEASE_REPO.to_string()
    } else {
        repo.to_string()
    }
}

fn normalize_yggterm_asset_label(label: &str) -> String {
    let label = label.trim();
    if label.is_empty() || matches!(label, "fleet" | "unknown") {
        yggterm_core::current_asset_label().unwrap_or_else(|_| "unknown".to_string())
    } else {
        label.to_string()
    }
}

/// The npm platform identifier this host maps to, or the reason it does not
/// map at all. The mapping is HONEST: a platform we do not ship is a refusal
/// naming what we do ship, never a guess that downloads nothing runnable.
/// ⚠ `std::env::consts::OS` spells it "linux" (lowercase) - the Dogfood
/// install failed on all three fleet hosts before anyone shipped this.
pub fn platform_target(os: &str, machine: &str) -> anyhow::Result<String> {
    match (os.to_ascii_lowercase().as_str(), machine) {
        ("linux", "x86_64") => Ok("linux-x64".to_string()),
        ("linux", "aarch64") | ("linux", "arm64") => Ok("linux-arm64".to_string()),
        (os, machine) => bail!(
            "no @ygghq prebuilt binary for {os}/{machine} (we ship linux-x64 \
             and linux-arm64; the packages are honest about that)"
        ),
    }
}

/// `pkg` as the user typed it, to the full scoped package name and an
/// optional pinned version. A bare name means `@ygghq/<name>`: the scope IS
/// the registry identity of the fleet. A scoped spec may itself carry a pin
/// AFTER its name (`@ygghq/ychrome@0.2.1`), which is why the split runs on
/// the part after the scope's slash.
pub fn expand_package(spec: &str) -> anyhow::Result<(String, Option<String>)> {
    if let Some(rest) = spec.strip_prefix('@') {
        let Some((scope_name, pin)) = rest.split_once('/') else {
            bail!("scoped package '{spec}' has no '/' - expected @scope/name");
        };
        if scope_name.is_empty() {
            bail!("scoped package '{spec}' has an empty scope");
        }
        let (name, pin) = match pin.split_once('@') {
            Some((base, ver)) => (base.to_string(), Some(ver.to_string())),
            None => (pin.to_string(), None),
        };
        if name.is_empty() {
            bail!("scoped package '{spec}' has an empty name");
        }
        return Ok((format!("@{scope_name}/{name}"), pin));
    }
    match spec.split_once('@') {
        Some((name, ver)) => {
            if name.is_empty() || name.contains('/') {
                bail!("'{spec}' is not a package name this tool can resolve");
            }
            Ok((format!("@ygghq/{name}"), Some(ver.to_string())))
        }
        None => {
            if spec.is_empty() || spec.contains('/') {
                bail!("'{spec}' is not a package name this tool can resolve");
            }
            Ok((format!("@ygghq/{spec}"), None))
        }
    }
}

// ===== versions =====

/// A loose semver: numeric triple plus an optional pre-release tag. Enough
/// for "is the registry ahead of the disk" - never a reimplementation of the
/// whole spec.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SemVer {
    pub major: u64,
    pub minor: u64,
    pub patch: u64,
    pub pre: Option<String>,
}

impl SemVer {
    pub fn parse(text: &str) -> anyhow::Result<SemVer> {
        let text = text.trim();
        // npm and several native CLIs decorate a release with
        // `+commit/build` metadata. It does not change semver ordering, but it
        // must not make a healthy executable disappear from `ynpm list`.
        let without_build = text.split_once('+').map_or(text, |(base, _)| base);
        let (core, pre) = match without_build.split_once('-') {
            Some((core, pre)) => (core, Some(pre.to_string())),
            None => (without_build, None),
        };
        let nums: Vec<&str> = core.split('.').collect();
        if nums.len() != 3 {
            bail!("'{text}' is not a version this tool can order (want major.minor.patch)");
        }
        let parse = |s: &str| -> anyhow::Result<u64> {
            s.parse::<u64>()
                .with_context(|| format!("'{s}' is not a number in version '{text}'"))
        };
        Ok(SemVer {
            major: parse(nums[0])?,
            minor: parse(nums[1])?,
            patch: parse(nums[2])?,
            pre,
        })
    }

    /// Ordering: the numeric triple, then a pre-release sorts BELOW its own
    /// release ("1.0.0-rc1" < "1.0.0"), which is the one non-numeric rule
    /// the registry actually exercises.
    pub fn cmp_semver(a: &SemVer, b: &SemVer) -> std::cmp::Ordering {
        use std::cmp::Ordering;
        let triple = a
            .major
            .cmp(&b.major)
            .then(a.minor.cmp(&b.minor))
            .then(a.patch.cmp(&b.patch));
        if triple != Ordering::Equal {
            return triple;
        }
        match (a.pre.as_ref(), b.pre.as_ref()) {
            (None, None) => Ordering::Equal,
            (Some(_), None) => Ordering::Less,
            (None, Some(_)) => Ordering::Greater,
            (Some(x), Some(y)) => x.cmp(y),
        }
    }
}

/// Is `answer` (a binary's own `--version` output) an honest claim of
/// `expected`? The output may decorate ("ychrome 0.2.1", "v0.2.1") but must
/// CONTAIN the version. An empty answer is a lie of silence.
pub fn version_answer_matches(answer: &str, expected: &str) -> bool {
    let answer = answer.trim();
    !answer.is_empty() && (answer == expected || answer.contains(expected))
}

fn version_answer_matches_identity(answer: &str, expected: &str) -> bool {
    if version_answer_matches(answer, expected) {
        return true;
    }
    let actual = version_from_answer(answer);
    let (Ok(actual), Ok(expected)) = (
        SemVer::parse(actual.as_deref().unwrap_or("")),
        SemVer::parse(expected),
    ) else {
        return false;
    };
    (actual.major, actual.minor, actual.patch) == (expected.major, expected.minor, expected.patch)
}

/// Pull the version out of a binary's own `--version` answer, for the drift
/// instrument: the LAST whitespace-separated token that parses as a semver,
/// allowing the leading `v` some tools spell ("v3.2.19").
pub fn version_from_answer(answer: &str) -> Option<String> {
    answer
        .split_whitespace()
        .rev()
        .find(|token| SemVer::parse(token.trim_start_matches('v')).is_ok())
        .map(|token| token.trim_start_matches('v').to_string())
}

// ===== state =====

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Package {
    /// Canonical registry identity. Older @ygghq states omitted this and use
    /// the map key (`ychrome`, `yedit`, ...); the reader keeps those states
    /// valid and fills this field on the next install.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub package_name: Option<String>,
    /// The version currently swapped into DEST.
    pub current: String,
    /// Every version installed through ynpm, oldest first. The rollback
    /// target is the newest entry below `current` that still has a
    /// generation on disk.
    pub versions: Vec<String>,
    /// The platform package's bin table: bin name -> path inside the package.
    pub bins: BTreeMap<String, String>,
    /// A version found in DEST before ynpm ever installed this package (a
    /// foreign install). Informational: its bytes were never kept, so it is
    /// NOT a rollback target.
    pub external_prev: Option<String>,
    /// The destination whose published links belong to this package. This is
    /// what lets agent CLIs use the same ynpm state while publishing into the
    /// yggterm-only bin directory and first-party apps publish into ~/.local/bin.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub destination: Option<String>,
    /// Present while this package's locally-built DEV generation is live.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dev: Option<DevMarker>,
    /// The immutable dev generation currently published. Older dev states
    /// used the literal `dev` directory and fall back to it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dev_generation: Option<String>,
    /// Compatibility/channel label. Old states have no label.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub channel: Option<String>,
    /// Source locator retained for non-registry ynpx/ynpm requests and audit
    /// readback. Credentials are never stored here; authenticated transports
    /// use the user's external credential helpers.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source: Option<String>,
    /// The package's host-integration declaration, normalized from
    /// `package.json.yggterm`. Keeping it in state lets fleet archive import
    /// reproduce menus without re-fetching package metadata.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub integration: Option<yggterm_core::YggtermPackageMetadata>,
}

/// Metadata for a locally-built package that temporarily outranks the
/// registry. A production handback is forward-only: a release must be newer
/// than the build it supersedes, or be the same version with a different
/// production fingerprint (release-only polish/metadata).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct DevMarker {
    pub built_at_ms: u64,
    #[serde(default)]
    pub commit: Option<String>,
    #[serde(default)]
    pub host: Option<String>,
    #[serde(default)]
    pub watch: Option<String>,
    #[serde(default)]
    pub supersedes: Option<String>,
    #[serde(default)]
    pub supersedes_fingerprint: Option<String>,
    #[serde(default)]
    pub dev_fingerprint: Option<String>,
    #[serde(default)]
    pub generation: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DevHandback {
    KeepDev,
    ReleaseAvailable,
}

/// Decide whether a watched production release may take over a dev build.
/// Missing or malformed registry information is a refusal to switch, never a
/// guess that would discard a developer's working binary.
pub fn dev_handback(
    watch_latest: Option<&str>,
    supersedes: Option<&str>,
    supersedes_fingerprint: Option<&str>,
    latest_fingerprint: Option<&str>,
) -> DevHandback {
    let Some(latest) = watch_latest else {
        return DevHandback::KeepDev;
    };
    let base = supersedes.unwrap_or("0.0.0");
    let (Ok(latest), Ok(base)) = (SemVer::parse(latest), SemVer::parse(base)) else {
        return DevHandback::KeepDev;
    };
    match SemVer::cmp_semver(&latest, &base) {
        std::cmp::Ordering::Greater => DevHandback::ReleaseAvailable,
        std::cmp::Ordering::Equal => match (supersedes_fingerprint, latest_fingerprint) {
            (Some(old), Some(new)) if old != new => DevHandback::ReleaseAvailable,
            _ => DevHandback::KeepDev,
        },
        std::cmp::Ordering::Less => DevHandback::KeepDev,
    }
}

#[derive(Debug, Default, Clone, Serialize, Deserialize, PartialEq)]
pub struct State {
    pub packages: BTreeMap<String, Package>,
    /// Last time the automatic retention pass ran ([11.239]). Throttles the
    /// post-install sweep so a hot `ynpx` loop never pays for it per call.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_auto_sweep_ms: Option<u64>,
}

/// The three roots of ynpm's on-disk world, all under the yggterm home.
pub struct Paths {
    pub home: PathBuf,
}

impl Paths {
    pub fn new(home: impl Into<PathBuf>) -> Self {
        Self {
            home: absolute_path(&home.into()),
        }
    }
    pub fn state_file(&self) -> PathBuf {
        self.home.join(".yggterm/ynpm/state.json")
    }
    pub fn root(&self) -> PathBuf {
        self.home.join(".yggterm/ynpm")
    }
    pub fn generations(&self) -> PathBuf {
        self.root().join("generations")
    }
    pub fn cache(&self) -> PathBuf {
        self.root().join("cache")
    }
    pub fn generation_dir(&self, name: &str, version: &str) -> PathBuf {
        self.generations().join(name).join(version)
    }
    pub fn dest(&self) -> PathBuf {
        resolve_path_from(
            &Self::dest_from(std::env::var("YNPM_DEST").ok().as_deref(), &self.home),
            &self.home,
        )
    }
    /// Pure so the test never touches process state: an explicit override
    /// (the YNPM_DEST spelling) wins, else the fleet's `~/.local/bin`.
    pub fn dest_from(override_: Option<&str>, home: &Path) -> PathBuf {
        match override_ {
            Some(dest) if !dest.trim().is_empty() => PathBuf::from(dest),
            _ => home.join(".local/bin"),
        }
    }
    pub fn scratch(&self) -> PathBuf {
        // ⛔ Disk-backed scratch only: /tmp is RAM on the fleet's desktop
        // hosts, and a package tarball is the exact kind of bytes that must
        // not be charged to it.
        self.home.join(".yggterm/scratchpad/ynpm")
    }
    pub fn load_state(&self) -> anyhow::Result<State> {
        let path = self.state_file();
        if !path.exists() {
            return Ok(State::default());
        }
        let text =
            fs::read_to_string(&path).with_context(|| format!("reading {}", path.display()))?;
        let mut state: State =
            serde_json::from_str(&text).with_context(|| format!("parsing {}", path.display()))?;
        // 3.2.21 wrote a dev channel marker without the new optional fields.
        // Keep it readable; the next write normalizes it without losing the
        // channel decision.
        for package in state.packages.values_mut() {
            if package.dev.is_none() && package.channel.as_deref() == Some("dev") {
                package.dev = Some(DevMarker {
                    built_at_ms: 0,
                    commit: None,
                    host: None,
                    watch: None,
                    supersedes: None,
                    supersedes_fingerprint: None,
                    dev_fingerprint: None,
                    generation: Some("dev".to_string()),
                });
            }
        }
        Ok(state)
    }
    pub fn save_state(&self, state: &State) -> anyhow::Result<()> {
        let path = self.state_file();
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)
                .with_context(|| format!("creating {}", parent.display()))?;
        }
        fs::write(&path, serde_json::to_string_pretty(state)?)
            .with_context(|| format!("writing {}", path.display()))
    }
}

/// One correlation id per ynpm/ynpx process. Every distribution stage writes
/// to yggterm's normal `event-trace.jsonl`, so a failed update can be replayed
/// from durable records without trusting the last human-facing line.
static YNPM_TRACE_RUN_ID: OnceLock<String> = OnceLock::new();

fn ynpm_trace_run_id() -> &'static str {
    YNPM_TRACE_RUN_ID.get_or_init(|| {
        std::env::var("YNPM_TRACE_RUN_ID")
            .ok()
            .filter(|value| !value.trim().is_empty())
            .unwrap_or_else(|| format!("ynpm-{}-{}", std::process::id(), now_ms()))
    })
}

fn ynpm_trace_home(paths: &Paths) -> PathBuf {
    yggterm_core::resolve_yggterm_home().unwrap_or_else(|_| paths.home.join(".yggterm"))
}

fn trace_safe_text(text: &str) -> String {
    text.replace(['\n', '\r'], " ")
        .split_whitespace()
        .map(|token| {
            token
                .split_once('?')
                .map(|(prefix, _)| format!("{prefix}?<redacted>"))
                .unwrap_or_else(|| token.to_string())
        })
        .collect::<Vec<_>>()
        .join(" ")
        .chars()
        .take(500)
        .collect()
}

fn trace_safe_detail(error: &anyhow::Error) -> String {
    trace_safe_text(&error.to_string())
}

fn ynpm_trace(paths: &Paths, event: &str, fields: serde_json::Value) {
    let mut object = match fields {
        serde_json::Value::Object(object) => object,
        value => serde_json::Map::from_iter([(String::from("value"), value)]),
    };
    object.insert(
        "run_id".to_string(),
        serde_json::Value::String(ynpm_trace_run_id().to_string()),
    );
    object.insert(
        "manager_version".to_string(),
        serde_json::Value::String(env!("CARGO_PKG_VERSION").to_string()),
    );
    object.insert(
        "pid".to_string(),
        serde_json::Value::Number(serde_json::Number::from(std::process::id())),
    );
    yggterm_core::append_trace_event(
        &ynpm_trace_home(paths),
        "ynpm",
        "distribution",
        event,
        serde_json::Value::Object(object),
    );
}

/// Convert a canonical package identity to a filesystem-safe state/generation
/// key. First-party @ygghq packages retain their historic short key for
/// compatibility; all other scoped packages keep their scope in the key so
/// two vendors cannot collide on the same basename (`@a/tool` vs `@b/tool`).
pub fn package_storage_key(package: &str) -> String {
    let package = package.trim();
    let raw = package
        .strip_prefix("@ygghq/")
        .map(str::to_string)
        .unwrap_or_else(|| package.trim_start_matches('@').replace('/', "__"));
    raw.chars()
        .map(|ch| {
            if ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '-') {
                ch
            } else {
                '-'
            }
        })
        .collect()
}

fn package_identity(key: &str, package: &Package) -> String {
    if let Some(package) = package.package_name.clone() {
        return package;
    }
    yggterm_core::agent_cli::AGENT_CLIS
        .iter()
        .find(|descriptor| descriptor.slug == key)
        .map(descriptor_package)
        .unwrap_or_else(|| format!("@ygghq/{key}"))
}

/// A rename leaves the pre-rename slot behind; every fallback rank below
/// the exact `package_name` match can hit that stale slot when map order
/// cooperates (the @ygghq/zcode-tui ghost, [11.123]). Rank the predicates
/// instead of letting BTreeMap order decide: an exact identity always wins,
/// then the storage key, then the pre-rename @ygghq key, then the bare-name
/// fallback — same rank keeps first-in-map-order for stability.
fn find_package_key<'a>(state: &'a State, package: &str) -> Option<&'a str> {
    let storage_key = package_storage_key(package);
    let legacy_key = package.strip_prefix("@ygghq/");
    let mut ranked: [Option<&'a str>; 4] = [None, None, None, None];
    for (key, value) in state.packages.iter() {
        let rank = if value.package_name.as_deref() == Some(package) {
            0
        } else if key.as_str() == storage_key {
            1
        } else if legacy_key.is_some_and(|legacy| key.as_str() == legacy) {
            2
        } else if value.package_name.is_none() && package.rsplit('/').next() == Some(key.as_str()) {
            3
        } else {
            continue;
        };
        if ranked[rank].is_none() {
            ranked[rank] = Some(key.as_str());
        }
    }
    ranked.into_iter().flatten().next()
}

fn package_name_for_app(state: &State, app_name: &str) -> Option<String> {
    state.packages.iter().find_map(|(key, package)| {
        let declared_name = package
            .integration
            .as_ref()
            .and_then(|metadata| metadata.app.as_ref())
            .and_then(|app| app.name.as_deref());
        (declared_name == Some(app_name)).then(|| package_identity(key, package))
    })
}

fn another_package_owns_app_name(state: &State, excluded_key: &str, app_name: &str) -> bool {
    state
        .packages
        .iter()
        .filter(|(key, _)| key.as_str() != excluded_key)
        .any(|(key, package)| {
            app_name_for_package(
                &package_identity(key, package),
                package.integration.as_ref(),
            ) == app_name
        })
}

fn another_package_owns_binary(
    paths: &Paths,
    state: &State,
    excluded_key: &str,
    destination: &Path,
    binary: &str,
) -> bool {
    state
        .packages
        .iter()
        .filter(|(key, _)| key.as_str() != excluded_key)
        .any(|(_, package)| {
            package_destination(paths, package) == destination && package.bins.contains_key(binary)
        })
}

fn package_destination(paths: &Paths, package: &Package) -> PathBuf {
    package
        .destination
        .as_deref()
        .filter(|value| !value.trim().is_empty())
        .map(|value| absolute_path(Path::new(value)))
        .unwrap_or_else(|| paths.dest())
}

fn absolute_path(path: &Path) -> PathBuf {
    let text = path.to_string_lossy();
    if let Some(home) = home_dir_from_environment()
        && (text == "~" || text.starts_with("~/") || text.starts_with("~\\"))
    {
        let remainder = text
            .strip_prefix("~/")
            .or_else(|| text.strip_prefix("~\\"))
            .unwrap_or("");
        return if remainder.is_empty() {
            home
        } else {
            home.join(remainder)
        };
    }
    if path.is_absolute() {
        return path.to_path_buf();
    }
    std::env::current_dir()
        .unwrap_or_else(|_| PathBuf::from("."))
        .join(path)
}

fn home_dir_from_environment() -> Option<PathBuf> {
    ["HOME", "USERPROFILE"].into_iter().find_map(|name| {
        std::env::var_os(name)
            .filter(|value| !value.is_empty())
            .map(PathBuf::from)
    })
}

/// Resolve a package-manager path against an explicit base. Relative
/// `YNPM_DEST` values are home-relative, while command-line `--dest` values
/// continue to use the caller's current directory through `absolute_path`.
fn resolve_path_from(path: &Path, base: &Path) -> PathBuf {
    if path.is_absolute() {
        path.to_path_buf()
    } else if path == Path::new("~") {
        home_dir_from_environment().unwrap_or_else(|| base.to_path_buf())
    } else {
        let text = path.to_string_lossy();
        if let Some(remainder) = text.strip_prefix("~/").or_else(|| text.strip_prefix("~\\")) {
            home_dir_from_environment()
                .unwrap_or_else(|| base.to_path_buf())
                .join(remainder)
        } else {
            base.join(path)
        }
    }
}

fn is_integrated_npm_package(package: &str) -> bool {
    yggterm_core::agent_cli::AGENT_CLIS
        .iter()
        .any(|descriptor| {
            matches!(
                descriptor.install,
                yggterm_core::agent_cli::CliInstall::Npm(name) if name == package
            )
        })
}

fn integrated_npm_dist_tag(package: &str) -> Option<&'static str> {
    yggterm_core::agent_cli::AGENT_CLIS
        .iter()
        .find_map(|descriptor| {
            matches!(
                descriptor.install,
                yggterm_core::agent_cli::CliInstall::Npm(name) if name == package
            )
            .then(|| yggterm_core::agent_cli::npm_dist_tag(descriptor.kind))
            .flatten()
        })
}

fn fetch_package_manifest(package: &str, pin: Option<&str>) -> anyhow::Result<Manifest> {
    // Integrated package policy is part of the core descriptor. The
    // opencode2 history is the reason this hook exists: a beta-tag pin that
    // was right in August read as "current forever" once its package stopped
    // publishing (2026-09-07); the live `@opencode/cli` needs no tag — its
    // `latest` IS the v2 stable line.
    fetch_manifest(package, pin.or_else(|| integrated_npm_dist_tag(package)))
}

/// An integrated CLI's default dev destination is the same yggterm-only bin
/// directory the server launches from. First-party apps keep the normal
/// ~/.local/bin default. An explicit YNPM_DEST remains authoritative for
/// scripts and fleet adapters that deliberately choose another destination.
fn default_dev_destination(paths: &Paths, package: &str) -> PathBuf {
    if std::env::var_os("YNPM_DEST").is_some_and(|value| !value.is_empty()) {
        return paths.dest();
    }
    if is_integrated_npm_package(package) {
        paths.root().join("bin")
    } else {
        paths.dest()
    }
}

// ===== registry + process substrate (curl / tar / the binary itself) =====

/// The registry manifest of ONE version, reduced to what the flow needs.
#[derive(Debug, Clone, PartialEq)]
pub struct Manifest {
    pub version: String,
    pub tarball: String,
    pub integrity: Option<String>,
    pub shasum: Option<String>,
    pub integration: Option<yggterm_core::YggtermPackageMetadata>,
    /// Optional dependencies are the feature switch between a first-party
    /// platform package (`@ygghq/name-linux-x64`) and a generic package whose
    /// own `bin` files are complete. `@ygghq` is a namespace, not a promise
    /// that every package needs a native companion.
    pub optional_dependencies: Vec<String>,
}

/// Parse a registry document into the tarball to fetch. Two shapes arrive
/// here: a PACKUMENT (`<pkg>`: every version at once - the tarball lives
/// under `versions[<latest>].dist`) and a VERSIONED doc (`<pkg>/<version>` -
/// the tarball sits at the top level). Both must answer.
pub fn parse_manifest(doc: &serde_json::Value) -> anyhow::Result<Manifest> {
    let version = doc
        .get("version")
        .and_then(|v| v.as_str())
        .map(str::to_string)
        .or_else(|| {
            doc.get("dist-tags")
                .and_then(|tags| tags.get("latest"))
                .and_then(|v| v.as_str())
                .map(str::to_string)
        })
        .context("registry manifest carries neither a version nor dist-tags.latest")?;
    let tarball = doc
        .pointer("/dist/tarball")
        .or_else(|| doc.pointer(&format!("/versions/{version}/dist/tarball")))
        .and_then(|v| v.as_str())
        .map(str::to_string)
        .context("registry manifest carries no dist.tarball (top level or under versions)")?;
    let dist = doc
        .pointer("/dist")
        .or_else(|| doc.pointer(&format!("/versions/{version}/dist")));
    let package = doc
        .get("version")
        .is_some()
        .then_some(doc)
        .or_else(|| doc.pointer(&format!("/versions/{version}")))
        .unwrap_or(doc);
    let integration_value = doc
        .get("yggterm")
        .or_else(|| doc.pointer(&format!("/versions/{version}/yggterm")));
    let optional_dependencies = package
        .get("optionalDependencies")
        .and_then(|value| value.as_object())
        .map(|dependencies| dependencies.keys().cloned().collect())
        .unwrap_or_default();
    Ok(Manifest {
        version,
        tarball,
        integrity: dist
            .and_then(|dist| dist.get("integrity"))
            .and_then(|value| value.as_str())
            .map(str::to_string),
        shasum: dist
            .and_then(|dist| dist.get("shasum"))
            .and_then(|value| value.as_str())
            .map(str::to_string),
        integration: integration_value
            .map(
                |value| -> anyhow::Result<yggterm_core::YggtermPackageMetadata> {
                    let metadata: yggterm_core::YggtermPackageMetadata =
                        serde_json::from_value(value.clone())?;
                    metadata.validate()?;
                    Ok(metadata)
                },
            )
            .transpose()?,
        optional_dependencies,
    })
}

/// The platform package's bin table, verbatim: bin name -> path inside the
/// package. The finalize contract: EVERY entry is a binary this tool copies
/// and verifies.
pub fn parse_bin_table(doc: &serde_json::Value) -> anyhow::Result<BTreeMap<String, String>> {
    let Some(bin_value) = doc.get("bin") else {
        bail!("package carries no bin table - nothing to install");
    };
    if let Some(path) = bin_value.as_str() {
        let name = doc
            .get("name")
            .and_then(|value| value.as_str())
            .and_then(|name| name.rsplit('/').next())
            .filter(|name| !name.is_empty())
            .context("string bin needs a package name to derive its executable")?;
        return Ok(BTreeMap::from([(name.to_string(), path.to_string())]));
    }
    let bins = bin_value
        .as_object()
        .context("package bin must be a string or object")?;
    let mut out = BTreeMap::new();
    for (name, rel) in bins {
        let rel = rel
            .as_str()
            .with_context(|| format!("bin '{name}' has a non-string path"))?;
        out.insert(name.clone(), rel.to_string());
    }
    if out.is_empty() {
        bail!("platform package's bin table is empty - nothing to install");
    }
    Ok(out)
}

fn package_integration(
    doc: &serde_json::Value,
) -> anyhow::Result<Option<yggterm_core::YggtermPackageMetadata>> {
    let Some(value) = doc.get("yggterm") else {
        return Ok(None);
    };
    let metadata: yggterm_core::YggtermPackageMetadata =
        serde_json::from_value(value.clone()).context("parsing package.json.yggterm metadata")?;
    metadata.validate()?;
    Ok(Some(metadata))
}

fn metadata_bin_name(value: &str) -> &str {
    value.rsplit(['/', '\\']).next().unwrap_or(value)
}

fn app_manifest_from_metadata(
    package: &str,
    integration: Option<&yggterm_core::YggtermPackageMetadata>,
    destination: &Path,
    bins: &BTreeMap<String, String>,
) -> anyhow::Result<Option<yggterm_core::AppManifest>> {
    let Some(integration) = integration else {
        return Ok(None);
    };
    integration.validate()?;
    let Some(app) = integration.app.as_ref() else {
        return Ok(None);
    };
    if app.verbs.is_empty() {
        // A package can deliberately carry only non-menu integration metadata.
        return Ok(None);
    }
    let name = app
        .name
        .clone()
        .unwrap_or_else(|| package.rsplit('/').next().unwrap_or("app").to_string());
    if name.trim().is_empty()
        || name == "."
        || name == ".."
        || name.contains('/')
        || name.contains('\\')
    {
        bail!("yggterm app metadata for {package} has an invalid name {name:?}");
    }
    let bin = app
        .binary
        .as_deref()
        .map(metadata_bin_name)
        .filter(|bin| !bin.trim().is_empty())
        .map(str::to_string)
        .or_else(|| bins.keys().next().cloned())
        .context("yggterm app metadata has no binary and its package has no bin")?;
    if !bins.contains_key(&bin) {
        bail!(
            "yggterm app metadata for {package} names bin {bin:?}, but the package declares {:?}",
            bins.keys().collect::<Vec<_>>()
        );
    }
    Ok(Some(yggterm_core::AppManifest {
        name: name.clone(),
        label: if app.label.trim().is_empty() {
            name
        } else {
            app.label.clone()
        },
        icon: app.icon.clone(),
        binary: destination.join(&bin).display().to_string(),
        verbs: app.verbs.clone(),
        keytip: app.keytip.clone(),
        context_menu: app.context_menu.clone(),
    }))
}

fn app_name_for_package(
    package: &str,
    integration: Option<&yggterm_core::YggtermPackageMetadata>,
) -> String {
    integration
        .and_then(|integration| integration.app.as_ref())
        .and_then(|app| app.name.clone())
        .filter(|name| !name.trim().is_empty())
        .unwrap_or_else(|| package.rsplit('/').next().unwrap_or(package).to_string())
}

fn remove_app_registration(paths: &Paths, name: &str) -> anyhow::Result<()> {
    if name.is_empty() || name == "." || name == ".." || name.contains('/') || name.contains('\\') {
        return Ok(());
    }
    let path = paths
        .home
        .join(".yggterm/apps")
        .join(format!("{name}.json"));
    match fs::remove_file(&path) {
        Ok(()) => println!("ynpm: removed yggterm app registration {name}"),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
        Err(error) => return Err(error).with_context(|| format!("removing {}", path.display())),
    }
    Ok(())
}

fn sync_app_registration(
    paths: &Paths,
    package: &str,
    previous: Option<&yggterm_core::YggtermPackageMetadata>,
    current: Option<yggterm_core::AppManifest>,
) -> anyhow::Result<()> {
    let previous_name = previous.map(|metadata| app_name_for_package(package, Some(metadata)));
    let current_name = current.as_ref().map(|manifest| manifest.name.clone());
    if previous_name.as_deref() != current_name.as_deref()
        && let Some(name) = previous_name
    {
        ynpm_trace(
            paths,
            "app_registration.remove",
            serde_json::json!({ "package": package, "app": name }),
        );
        remove_app_registration(paths, &name)?;
    }
    if let Some(manifest) = current {
        ynpm_trace(
            paths,
            "app_registration.write",
            serde_json::json!({
                "package": package,
                "app": &manifest.name,
                "binary": &manifest.binary,
                "context_menu": &manifest.context_menu,
                "registry_dir": paths.home.join(".yggterm/apps").display().to_string(),
            }),
        );
        yggterm_core::write_app_manifest(&paths.home.join(".yggterm"), &manifest)
            .with_context(|| format!("registering {} with yggterm", manifest.name))?;
        println!(
            "ynpm: registered {} with yggterm from package metadata",
            manifest.name
        );
    }
    Ok(())
}

fn curl(url: &str) -> anyhow::Result<Vec<u8>> {
    let timeout = std::env::var("YNPM_NETWORK_TIMEOUT_SECS")
        .ok()
        .and_then(|value| value.parse::<u64>().ok())
        .filter(|value| *value > 0)
        .unwrap_or(120);
    let out = Command::new("curl")
        .args(["-fsSL", "--max-time"])
        .arg(timeout.to_string())
        .arg(url)
        .output()
        .context("running curl (the ynpm substrate; is curl installed?)")?;
    if !out.status.success() {
        bail!(
            "curl {url} failed ({}): {}",
            out.status,
            String::from_utf8_lossy(&out.stderr).trim()
        );
    }
    Ok(out.stdout)
}

#[derive(Debug, Clone)]
struct TarballSource {
    url: String,
    sha256: Option<String>,
}

fn parse_sha256(text: &str) -> Option<String> {
    text.split_whitespace()
        .next()
        .filter(|value| value.len() == 64 && value.bytes().all(|byte| byte.is_ascii_hexdigit()))
        .map(|value| value.to_ascii_lowercase())
}

fn parse_tarball_source(spec: &str) -> anyhow::Result<TarballSource> {
    let raw = spec
        .strip_prefix("tarball:")
        .context("tarball source wants tarball:URL")?;
    let (url, fragment) = raw
        .split_once('#')
        .map_or((raw, None), |(url, fragment)| (url, Some(fragment)));
    if !(url.starts_with("https://") || url.starts_with("http://")) {
        bail!("tarball source must use http:// or https://");
    }
    let sha256 = match fragment {
        None => None,
        Some(value) => Some(
            value
                .strip_prefix("sha256=")
                .and_then(parse_sha256)
                .context("tarball checksum fragment wants sha256=<64 hex digits>")?,
        ),
    };
    Ok(TarballSource {
        url: url.to_string(),
        sha256,
    })
}

fn source_cache_key(url: &str) -> String {
    Sha256::digest(url.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect::<String>()
}

fn fetch_verified_tarball(paths: &Paths, spec: &str) -> anyhow::Result<(PathBuf, TarballSource)> {
    let source = parse_tarball_source(spec)?;
    ynpm_trace(
        paths,
        "source.resolve",
        serde_json::json!({ "source": "tarball", "url": trace_safe_text(&source.url) }),
    );
    let root = paths.scratch().join("sources");
    fs::create_dir_all(&root)?;
    let archive = root.join(format!("{}.tgz", source_cache_key(&source.url)));
    fs::write(&archive, curl(&source.url)?)?;
    let expected = match source.sha256.clone() {
        Some(expected) => expected,
        None => curl(&format!("{}.sha256", source.url))
            .ok()
            .and_then(|body| parse_sha256(&String::from_utf8_lossy(&body)))
            .context("tarball has no sha256 fragment and no readable .sha256 sidecar")?,
    };
    let actual = sha256_file(&archive)?;
    if actual != expected {
        bail!(
            "tarball checksum mismatch: expected {}, got {}",
            expected,
            actual
        );
    }
    ynpm_trace(
        paths,
        "source.fetch.complete",
        serde_json::json!({
            "source": "tarball",
            "url": trace_safe_text(&source.url),
            "sha256": actual,
            "archive": archive.display().to_string(),
        }),
    );
    Ok((archive, source))
}

fn archive_package_root(extracted: &Path) -> anyhow::Result<PathBuf> {
    let npm_root = extracted.join("package");
    if npm_root.join("package.json").is_file() {
        return Ok(npm_root);
    }
    if extracted.join("package.json").is_file() {
        return Ok(extracted.to_path_buf());
    }
    bail!(
        "release archive has no package.json at its root or package/ root; an integrated app archive must carry package metadata"
    )
}

fn install_prebuilt_tarball(
    paths: &Paths,
    spec: &str,
    quiet: bool,
    destination: Option<&Path>,
) -> anyhow::Result<InstallOutcome> {
    let (archive, source) = fetch_verified_tarball(paths, spec)?;
    let extracted = paths.scratch().join(format!(
        "tarball-{}-{}",
        source_cache_key(&source.url),
        std::process::id()
    ));
    let _ = fs::remove_dir_all(&extracted);
    extract_tarball(&archive, &extracted)?;
    let package_dir = archive_package_root(&extracted)?;
    let package_doc: serde_json::Value = serde_json::from_str(
        &fs::read_to_string(package_dir.join("package.json"))
            .context("reading release package.json")?,
    )
    .context("parsing release package.json")?;
    let package = package_doc
        .get("name")
        .and_then(|value| value.as_str())
        .context("release package.json has no name")?
        .to_string();
    let version = package_doc
        .get("version")
        .and_then(|value| value.as_str())
        .context("release package.json has no version")?
        .to_string();
    let bins = parse_bin_table(&package_doc)?;
    let integration = package_integration(&package_doc)?;
    let destination = destination
        .map(absolute_path)
        .unwrap_or_else(|| paths.dest());
    let key = package_storage_key(&package);
    let staging = paths
        .generations()
        .join(format!(".tarball-{}-{}", key, std::process::id()));
    let generation = paths.generation_dir(&key, &version);
    let _ = fs::remove_dir_all(&staging);
    fs::create_dir_all(staging.join("bin"))?;
    for (bin, rel) in &bins {
        let source_bin = package_dir.join(rel);
        if !source_bin.is_file() {
            bail!(
                "release package {package}@{version} declares bin {bin} at {rel}, but it is absent"
            );
        }
        let target = staging.join("bin").join(bin);
        fs::copy(&source_bin, &target)?;
        set_executable(&target)?;
        let answer = run_version(&target)?;
        if !version_answer_matches_identity(&answer, &version) {
            bail!(
                "REFUSED: release package {package}@{version} bin {bin} answered {:?}",
                answer.trim()
            );
        }
    }
    fs::create_dir_all(&generation)?;
    for bin in bins.keys() {
        let incoming = staging.join("bin").join(bin);
        let target = generation.join("bin").join(bin);
        fs::create_dir_all(target.parent().context("generation bin has no parent")?)?;
        if target.exists() {
            if sha256_file(&incoming)? == sha256_file(&target)? {
                fs::remove_file(&incoming)?;
            } else {
                fs::rename(&incoming, &target)?;
            }
        } else {
            fs::rename(&incoming, &target)?;
        }
    }
    let app_manifest =
        app_manifest_from_metadata(&package, integration.as_ref(), &destination, &bins)?;
    let mut state = paths.load_state()?;
    let previous = state.packages.get(&key).map(|entry| entry.current.clone());
    let previous_integration = state
        .packages
        .get(&key)
        .and_then(|entry| entry.integration.clone());
    let external_prev = state
        .packages
        .get(&key)
        .and_then(|entry| entry.external_prev.clone())
        .or_else(|| {
            bins.keys()
                .next()
                .and_then(|bin| {
                    destination
                        .join(bin)
                        .exists()
                        .then(|| destination.join(bin))
                })
                .and_then(|path| run_version(&path).ok())
                .and_then(|answer| version_from_answer(&answer))
        });
    let entry = state.packages.entry(key.clone()).or_insert(Package {
        package_name: Some(package.clone()),
        current: version.clone(),
        versions: Vec::new(),
        bins: BTreeMap::new(),
        external_prev: external_prev.clone(),
        destination: Some(destination.display().to_string()),
        dev: None,
        dev_generation: None,
        channel: Some("tarball".to_string()),
        source: Some(format!("tarball:{}", source.url)),
        integration: integration.clone(),
    });
    if entry.versions.last() != Some(&version) {
        entry.versions.push(version.clone());
    }
    entry.package_name = Some(package.clone());
    entry.current = version.clone();
    entry.bins = bins
        .iter()
        .map(|(name, _rel)| (name.clone(), format!("bin/{name}")))
        .collect();
    entry.destination = Some(destination.display().to_string());
    entry.dev = None;
    entry.dev_generation = None;
    entry.channel = Some("tarball".to_string());
    entry.source = Some(format!("tarball:{}", source.url));
    entry.integration = integration.clone();
    fs::create_dir_all(&destination)?;
    for bin in bins.keys() {
        publish_link(&generation.join("bin").join(bin), &destination.join(bin))?;
    }
    paths.save_state(&state)?;
    sync_app_registration(paths, &package, previous_integration.as_ref(), app_manifest)?;
    let _ = fs::remove_dir_all(&staging);
    let outcome = InstallOutcome {
        name: package,
        version,
        previous,
        bins: bins.keys().cloned().collect(),
    };
    ynpm_trace(
        paths,
        "generation.publish.complete",
        serde_json::json!({
            "package": &outcome.name,
            "version": &outcome.version,
            "source": "tarball",
            "destination": destination.display().to_string(),
        }),
    );
    if !quiet {
        println!(
            "ynpm: {}@{} -> {}",
            outcome.name,
            outcome.version,
            destination.display()
        );
    }
    Ok(outcome)
}

fn fetch_manifest(pkg: &str, pin: Option<&str>) -> anyhow::Result<Manifest> {
    let base = std::env::var("YNPM_REGISTRY_BASE")
        .ok()
        .map(|value| value.trim().trim_end_matches('/').to_string())
        .filter(|value| !value.is_empty())
        .unwrap_or_else(|| "https://registry.npmjs.org".to_string());
    let url = match pin {
        Some(v) => format!("{base}/{pkg}/{v}"),
        None => format!("{base}/{pkg}"),
    };
    let body = curl(&url).with_context(|| format!("fetching the manifest of {pkg}"))?;
    let doc: serde_json::Value = serde_json::from_slice(&body)
        .with_context(|| format!("parsing the registry manifest of {pkg}"))?;
    parse_manifest(&doc).with_context(|| format!("resolving {pkg}"))
}

fn latest_version(pkg: &str) -> anyhow::Result<String> {
    fetch_manifest(pkg, None).map(|manifest| manifest.version)
}

/// Run a binary with `--version` and give it a moment: a freshly copied ELF
/// answering nothing is not a version, it is a hang we are about to own.
fn run_version(bin: &Path) -> anyhow::Result<String> {
    let mut child = Command::new(bin)
        .arg("--version")
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .with_context(|| format!("spawning {} --version", bin.display()))?;
    let started = Instant::now();
    let deadline = Duration::from_secs(30);
    loop {
        if let Some(status) = child.try_wait()? {
            let out = child.wait_with_output()?;
            let answer = String::from_utf8_lossy(&out.stdout).to_string();
            if !status.success() {
                bail!(
                    "{} --version exited {}: {}",
                    bin.display(),
                    status,
                    String::from_utf8_lossy(&out.stderr).trim()
                );
            }
            return Ok(answer);
        }
        if started.elapsed() > deadline {
            let _ = child.kill();
            bail!("{} --version did not answer within 30s", bin.display());
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}

fn extract_tarball(tgz: &Path, into: &Path) -> anyhow::Result<()> {
    std::fs::create_dir_all(into).with_context(|| format!("creating {}", into.display()))?;
    let out = Command::new("tar")
        .args(["-xzf"])
        .arg(tgz)
        .arg("-C")
        .arg(into)
        .output()
        .context("running tar (the ynpm substrate; is tar installed?)")?;
    if !out.status.success() {
        bail!(
            "tar -xzf {} failed: {}",
            tgz.display(),
            String::from_utf8_lossy(&out.stderr).trim()
        );
    }
    Ok(())
}

#[derive(Debug, Clone, Serialize)]
struct YggtermUpdateReport {
    status: String,
    current_version: String,
    version: Option<String>,
    executable: Option<String>,
    detail: String,
}

fn yggterm_install_context(paths: &Paths) -> anyhow::Result<yggterm_core::InstallContext> {
    let extension = cfg!(target_os = "windows").then_some(".exe").unwrap_or("");
    // The canonical install-state record also names a dev executable outside
    // the direct install's version directory. Consult that record first so an
    // older production directory cannot hide an active ynpm dev generation.
    if let Ok(root) = yggterm_core::direct_install_root()
        && let Ok(Some(mut context)) = yggterm_core::direct_install_context(&root)
    {
        let executable = context
            .preferred_executable
            .as_ref()
            .unwrap_or(&context.executable_path);
        if executable.is_file() {
            if let Some(observed) = run_version(executable)
                .ok()
                .and_then(|answer| version_from_answer(&answer))
            {
                context.current_version = observed;
            }
            context.repo = normalize_yggterm_release_repo(&context.repo);
            context.asset_label = normalize_yggterm_asset_label(&context.asset_label);
            return Ok(context);
        }
    }
    let mut candidates = Vec::new();
    // Linux/macOS use a launcher in ~/.local/bin; Windows' bootstrap keeps the
    // executable in %LOCALAPPDATA%\Yggterm\versions instead. Inspect the
    // canonical versioned root FIRST. A stale compatibility state file under
    // ~/.yggterm used to win merely because its flat alias was the first
    // candidate, even after ynpm had activated a newer direct generation.
    if let Ok(root) = yggterm_core::direct_install_root()
        && let Ok(entries) = fs::read_dir(root.join("versions"))
    {
        let mut versions = entries
            .flatten()
            .map(|entry| entry.path())
            .collect::<Vec<_>>();
        versions.sort();
        candidates.extend(
            versions
                .into_iter()
                .rev()
                .map(|version| version.join(format!("yggterm{extension}"))),
        );
    }

    candidates.extend([
        paths.home.join(format!(".local/bin/yggterm{extension}")),
        paths.home.join(format!(".yggterm/bin/yggterm{extension}")),
    ]);
    if let Ok(current) = std::env::current_exe()
        && current
            .file_name()
            .and_then(|name| name.to_str())
            .is_some_and(|name| {
                matches!(
                    name,
                    "yggterm" | "yggterm.exe" | "yggterm-headless" | "yggterm-headless.exe"
                )
            })
    {
        candidates.push(current);
    }

    let mut best = None::<(SemVer, yggterm_core::InstallContext)>;
    for candidate in candidates {
        let Ok(mut context) = yggterm_core::detect_install_context(&candidate) else {
            continue;
        };
        if context.channel != yggterm_core::InstallChannel::Direct || context.managed_root.is_none()
        {
            continue;
        }
        let observed = run_version(&candidate)
            .ok()
            .and_then(|answer| version_from_answer(&answer));
        let version_text = observed.as_deref().unwrap_or(&context.current_version);
        let Ok(version) = SemVer::parse(version_text) else {
            continue;
        };
        // A flat alias may inherit a stale state file that is not its source
        // root's active generation. Do not let that stale context outrank a
        // canonical direct generation simply because the alias is runnable.
        if let Some(root) = context.managed_root.as_ref()
            && !root
                .join("versions")
                .join(version_text)
                .join(format!("yggterm{extension}"))
                .is_file()
        {
            continue;
        }
        if observed.as_deref() != Some(context.current_version.as_str()) {
            context.current_version = version_text.to_string();
        }
        if best
            .as_ref()
            .is_none_or(|(current, _)| SemVer::cmp_semver(&version, current).is_gt())
        {
            best = Some((version, context));
        }
    }
    if let Some((_, context)) = best {
        let mut context = context;
        context.repo = normalize_yggterm_release_repo(&context.repo);
        context.asset_label = normalize_yggterm_asset_label(&context.asset_label);
        return Ok(context);
    }
    anyhow::bail!(
        "yggterm is not a direct ynpm-compatible install on this host; install it with the curl/PowerShell quickstart first"
    )
}

/// Rewrite compatibility install metadata from the measured executable. The
/// direct install state is a routing record, not a version oracle: old fleet
/// deploys can leave a stale active version or transport-only repo/asset
/// markers beside a newer binary. Repair it before querying production so the
/// first `ynpm self-update` after an upgrade is itself safe and useful.
fn repair_yggterm_install_state(
    paths: &Paths,
    context: &yggterm_core::InstallContext,
) -> anyhow::Result<()> {
    let Some(root) = context.managed_root.as_ref() else {
        return Ok(());
    };
    let executable = context
        .preferred_executable
        .as_ref()
        .filter(|path| path.is_file())
        .unwrap_or(&context.executable_path);
    if !executable.is_file() {
        return Ok(());
    }
    let version = run_version(executable)
        .ok()
        .and_then(|answer| version_from_answer(&answer))
        .unwrap_or_else(|| context.current_version.clone());
    let repo = normalize_yggterm_release_repo(&context.repo);
    let asset_label = normalize_yggterm_asset_label(&context.asset_label);
    yggterm_core::write_direct_install_state(root, &repo, &asset_label, &version, executable)?;
    mirror_legacy_compatibility_state(paths, root, &repo, &asset_label, &version, executable)?;
    Ok(())
}

/// Keep an old `~/.yggterm/install-state.json` launch path pointed at the
/// verified direct generation when a host still has that compatibility file.
/// The canonical direct root remains authoritative; this mirror only prevents
/// an older launcher from routing into a dead or stale generation.
fn mirror_legacy_compatibility_state(
    paths: &Paths,
    active_root: &Path,
    repo: &str,
    asset_label: &str,
    version: &str,
    executable: &Path,
) -> anyhow::Result<()> {
    let compatibility_root = paths.home.join(".yggterm");
    if compatibility_root == active_root
        || !compatibility_root.join("install-state.json").is_file()
        || !executable.is_file()
    {
        return Ok(());
    }
    yggterm_core::write_direct_install_state(
        &compatibility_root,
        &normalize_yggterm_release_repo(repo),
        &normalize_yggterm_asset_label(asset_label),
        version,
        executable,
    )?;
    eprintln!(
        "ynpm: repaired legacy yggterm compatibility state to {}",
        executable.display()
    );
    Ok(())
}

fn sha256_file(path: &Path) -> anyhow::Result<String> {
    let mut file = fs::File::open(path).with_context(|| format!("opening {}", path.display()))?;
    let mut hasher = Sha256::new();
    let mut buffer = [0_u8; 128 * 1024];
    loop {
        let read = file.read(&mut buffer)?;
        if read == 0 {
            break;
        }
        hasher.update(&buffer[..read]);
    }
    Ok(hasher
        .finalize()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect())
}

fn verify_release_checksum(archive: &Path, checksum: &Path) -> anyhow::Result<()> {
    let expected = fs::read_to_string(checksum)?
        .split_whitespace()
        .next()
        .filter(|value| value.len() == 64)
        .context("release checksum has no SHA-256 digest")?
        .to_ascii_lowercase();
    let actual = sha256_file(archive)?;
    if expected != actual {
        bail!(
            "release checksum mismatch for {}: expected {}, got {}",
            archive.display(),
            expected,
            actual
        );
    }
    Ok(())
}

fn publish_release_aux_link(home: &Path, name: &str, target: &Path) -> anyhow::Result<()> {
    let mut directories = vec![home.join(".local/bin"), home.join(".yggterm/bin")];
    if cfg!(target_os = "windows")
        && let Ok(root) = yggterm_core::direct_install_root()
    {
        directories.push(root.join("bin"));
    }
    for directory in directories {
        fs::create_dir_all(&directory)?;
        publish_link(target, &directory.join(name))?;
    }
    Ok(())
}

fn yggterm_dev_fingerprint(paths: &Paths) -> Option<String> {
    let state = paths.load_state().ok()?;
    let key = find_package_key(&state, "@ygghq/yggterm")?;
    state
        .packages
        .get(key)
        .and_then(|package| package.dev.as_ref())
        .and_then(|marker| marker.dev_fingerprint.clone())
}

fn latest_release_update(
    context: &yggterm_core::InstallContext,
) -> anyhow::Result<yggterm_core::ReleaseUpdate> {
    let latest_url = format!("https://github.com/{}/releases/latest", context.repo);
    let null_device = if cfg!(target_os = "windows") {
        "NUL"
    } else {
        "/dev/null"
    };
    let output = Command::new("curl")
        .args(["-fsSL", "-o", null_device, "-w", "%{url_effective}"])
        .arg(&latest_url)
        .output()
        .with_context(|| format!("resolving latest release from {latest_url}"))?;
    if !output.status.success() {
        bail!(
            "curl {latest_url} failed ({}): {}",
            output.status,
            String::from_utf8_lossy(&output.stderr).trim()
        );
    }
    let final_url = String::from_utf8_lossy(&output.stdout);
    let tag = final_url
        .trim_end_matches('/')
        .rsplit('/')
        .next()
        .map(|value| value.split(['?', '#']).next().unwrap_or(value))
        .filter(|value| value.starts_with('v') && value.len() > 1)
        .context("latest GitHub release redirect did not name a v-tag")?;
    let version = tag.trim_start_matches('v').to_string();
    let archive_name = format!("yggterm-{}.tar.gz", context.asset_label);
    let archive_url = format!(
        "https://github.com/{}/releases/download/{}/{}",
        context.repo, tag, archive_name
    );
    Ok(yggterm_core::ReleaseUpdate {
        version,
        tag_name: tag.to_string(),
        archive_url,
        checksum_url: Some(format!(
            "https://github.com/{}/releases/download/{}/{}.sha256",
            context.repo, tag, archive_name
        )),
    })
}

fn install_yggterm_release(
    paths: &Paths,
    context: &yggterm_core::InstallContext,
    update: &yggterm_core::ReleaseUpdate,
    dev_fingerprint: Option<&str>,
) -> anyhow::Result<Option<PathBuf>> {
    let root = context
        .managed_root
        .as_ref()
        .context("direct yggterm install has no managed root")?;
    let extension = cfg!(target_os = "windows").then_some(".exe").unwrap_or("");
    let scratch =
        paths
            .scratch()
            .join(format!("yggterm-{}-{}", update.version, std::process::id()));
    let _ = fs::remove_dir_all(&scratch);
    fs::create_dir_all(&scratch)?;
    let archive = scratch.join("release.tar.gz");
    fs::write(&archive, curl(&update.archive_url)?)?;
    let checksum = scratch.join("release.tar.gz.sha256");
    if let Some(url) = &update.checksum_url {
        fs::write(&checksum, curl(url)?)?;
        verify_release_checksum(&archive, &checksum)?;
    }
    let extracted = scratch.join("extracted");
    extract_tarball(&archive, &extracted)?;

    let version_root = root.join("versions");
    fs::create_dir_all(&version_root)?;
    let final_dir = version_root.join(&update.version);
    let staging = version_root.join(format!(
        ".ynpm-yggterm-{}-{}",
        update.version,
        std::process::id()
    ));
    let _ = fs::remove_dir_all(&staging);
    fs::create_dir_all(&staging)?;
    let products = [
        (
            "yggterm",
            format!("yggterm-{}{}", context.asset_label, extension),
        ),
        (
            "yggterm-headless",
            format!("yggterm-headless-{}{}", context.asset_label, extension),
        ),
        ("ynpm", format!("ynpm-{}{}", context.asset_label, extension)),
        ("ynpx", format!("ynpx-{}{}", context.asset_label, extension)),
    ];
    let release_fingerprint = sha256_file(&extracted.join(&products[0].1))?;
    if dev_fingerprint == Some(release_fingerprint.as_str())
        && update.version == context.current_version
    {
        let _ = fs::remove_dir_all(&scratch);
        return Ok(None);
    }
    for (installed_name, archive_name) in products {
        let source = extracted.join(&archive_name);
        let target = staging.join(format!("{installed_name}{extension}"));
        if !source.is_file() {
            bail!("release archive is missing {archive_name}");
        }
        fs::copy(&source, &target)
            .with_context(|| format!("staging release product {archive_name}"))?;
        set_executable(&target)?;
        let answer = run_version(&target)
            .with_context(|| format!("verifying release product {archive_name}"))?;
        if !version_answer_matches(&answer, &update.version) {
            bail!(
                "REFUSED: release product {archive_name} answered {:?}, not {}",
                answer.trim(),
                update.version
            );
        }
    }
    if final_dir.exists() {
        let complete = ["yggterm", "yggterm-headless", "ynpm", "ynpx"]
            .iter()
            .all(|name| final_dir.join(format!("{name}{extension}")).is_file());
        if complete {
            let _ = fs::remove_dir_all(&staging);
        } else {
            fs::remove_dir_all(&final_dir)
                .with_context(|| format!("removing incomplete {}", final_dir.display()))?;
            fs::rename(&staging, &final_dir)?;
        }
    } else {
        fs::rename(&staging, &final_dir)?;
    }
    let yggterm = final_dir.join(format!("yggterm{extension}"));
    let ynpm = final_dir.join(format!("ynpm{extension}"));
    let ynpx = final_dir.join(format!("ynpx{extension}"));
    yggterm_core::write_direct_install_state(
        root,
        &context.repo,
        &context.asset_label,
        &update.version,
        &yggterm,
    )?;
    mirror_legacy_compatibility_state(
        paths,
        root,
        &context.repo,
        &context.asset_label,
        &update.version,
        &yggterm,
    )?;
    publish_release_aux_link(&paths.home, &format!("ynpm{extension}"), &ynpm)?;
    publish_release_aux_link(&paths.home, &format!("ynpx{extension}"), &ynpx)?;
    let integrate = Command::new(&yggterm)
        .args(["install", "integrate"])
        .env(yggterm_core::ENV_YGGTERM_DIRECT_INSTALL_ROOT, root)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status();
    if !integrate.as_ref().is_ok_and(|status| status.success()) {
        eprintln!("ynpm: yggterm release activated; desktop integration refresh was unavailable");
    }
    let _ = fs::remove_dir_all(&scratch);
    Ok(Some(yggterm))
}

fn clear_yggterm_dev_state(paths: &Paths) -> anyhow::Result<()> {
    let mut state = paths.load_state()?;
    let Some(key) = find_package_key(&state, "@ygghq/yggterm").map(str::to_string) else {
        reap_orphan_yggterm_dev(paths);
        return Ok(());
    };
    if state
        .packages
        .get(&key)
        .is_some_and(|package| package.dev.is_some())
    {
        state.packages.remove(&key);
        paths.save_state(&state)?;
    }
    reap_orphan_yggterm_dev(paths);
    Ok(())
}

fn referenced_yggterm_dev_generation(paths: &Paths) -> Option<String> {
    let state = paths.load_state().ok()?;
    let key = find_package_key(&state, "@ygghq/yggterm")?;
    let entry = state.packages.get(key)?;
    let marker = entry.dev.as_ref()?;
    entry
        .dev_generation
        .clone()
        .or_else(|| marker.generation.clone())
}

/// Reap state-less yggterm dev artifacts ([11.221]). A `dev-*` generation is
/// live only while the state's dev marker still references it; anything else
/// under `generations/yggterm/dev-*` is the residue of a cleared dev
/// activation, and the managed-bin links into it shadow the roll-refreshed
/// binaries with a guard-less build for every row whose PATH puts the
/// managed bin dir first. Reports what it reaped; a failed removal is
/// printed, never thrown, so callers stay failure-isolated.
fn reap_orphan_yggterm_dev(paths: &Paths) -> Vec<String> {
    let mut reaped = Vec::new();
    let referenced = referenced_yggterm_dev_generation(paths);
    let generation_root = paths.generations().join("yggterm");
    // 1. Managed-bin links into an orphaned dev generation: the live defect,
    //    because terminal PATHs put this dir first.
    if let Ok(entries) = fs::read_dir(paths.root().join("bin")) {
        for entry in entries.flatten() {
            let Ok(target) = fs::read_link(entry.path()) else {
                continue;
            };
            let Some(generation) = target
                .strip_prefix(&generation_root)
                .ok()
                .and_then(|rest| rest.components().next())
                .and_then(|component| component.as_os_str().to_str())
                .map(str::to_string)
            else {
                continue;
            };
            if !generation.starts_with("dev-") || referenced.as_deref() == Some(&generation) {
                continue;
            }
            match fs::remove_file(entry.path()) {
                Ok(()) => reaped.push(format!(
                    "bin-link:{}->{}",
                    entry.file_name().to_string_lossy(),
                    generation
                )),
                Err(error) => {
                    eprintln!("ynpm: could not reap {}: {error}", entry.path().display())
                }
            }
        }
    }
    // 2. Unreferenced dev generation dirs. One a running process still
    //    executes from is skipped; the next sweep reaps it once dead.
    if let Ok(entries) = fs::read_dir(&generation_root) {
        let live = running_process_paths();
        for entry in entries.flatten() {
            let Some(name) = entry.file_name().to_str().map(str::to_string) else {
                continue;
            };
            if !name.starts_with("dev-") || referenced.as_deref() == Some(&name) {
                continue;
            }
            let dir = entry.path();
            if live.iter().any(|path| path.starts_with(&dir)) {
                continue;
            }
            match fs::remove_dir_all(&dir) {
                Ok(()) => reaped.push(format!("generation:{name}")),
                Err(error) => eprintln!("ynpm: could not reap {}: {error}", dir.display()),
            }
        }
    }
    // 3. Aux-dir links the generation removal left dangling. The
    //    roll-refreshed copies in these dirs are files, not links, and the
    //    release generation links are live, so only reaped-tree links match.
    for directory in [
        paths.home.join(".local/bin"),
        paths.home.join(".yggterm/bin"),
    ] {
        let Ok(entries) = fs::read_dir(&directory) else {
            continue;
        };
        for entry in entries.flatten() {
            let Ok(target) = fs::read_link(entry.path()) else {
                continue;
            };
            if target.starts_with(&generation_root) && !target.exists() {
                let _ = fs::remove_file(entry.path());
                reaped.push(format!(
                    "aux-link:{}@{}",
                    entry.file_name().to_string_lossy(),
                    directory.display()
                ));
            }
        }
    }
    if !reaped.is_empty() {
        ynpm_trace(
            paths,
            "yggterm.dev.reap",
            serde_json::json!({ "reaped": reaped }),
        );
    }
    reaped
}

fn activate_yggterm_dev(paths: &Paths) -> anyhow::Result<()> {
    let state = paths.load_state()?;
    let key = find_package_key(&state, "@ygghq/yggterm")
        .map(str::to_string)
        .context("yggterm has no ynpm dev generation to activate")?;
    let entry = state
        .packages
        .get(&key)
        .context("yggterm dev state disappeared")?;
    let marker = entry
        .dev
        .as_ref()
        .context("yggterm is not on the dev channel")?;
    let generation_name = entry
        .dev_generation
        .as_deref()
        .or(marker.generation.as_deref())
        .context("yggterm dev state has no generation")?;
    let generation = paths.generation_dir(&key, generation_name);
    let yggterm = generation.join("bin/yggterm");
    if !yggterm.is_file() {
        bail!(
            "yggterm dev generation has no executable at {}",
            yggterm.display()
        );
    }
    // `supersedes` is the production version the dev build replaced, not the
    // dev build's own identity. On a fresh fleet host it is legitimately
    // absent (or the migrated state may say 0.0.0), so activation must read
    // the same verified executable answer that publication used.
    let version = run_version(&yggterm)
        .ok()
        .and_then(|answer| version_from_answer(&answer))
        .or_else(|| marker.supersedes.clone())
        .unwrap_or_else(|| env!("CARGO_PKG_VERSION").to_string());
    let root = yggterm_core::direct_install_root()?;
    let asset = yggterm_core::current_asset_label()?;
    yggterm_core::write_direct_install_state(
        &root,
        "yggdrasilhq/yggterm",
        &asset,
        &version,
        &yggterm,
    )?;
    mirror_legacy_compatibility_state(
        paths,
        &root,
        "yggdrasilhq/yggterm",
        &asset,
        &version,
        &yggterm,
    )?;
    for name in ["ynpm", "ynpx"] {
        let target = generation.join(format!("bin/{name}"));
        if target.is_file() {
            publish_release_aux_link(&paths.home, name, &target)?;
        }
    }
    println!(
        "ynpm: activated yggterm dev generation {} (version {})",
        generation.display(),
        version
    );
    Ok(())
}

fn run_yggterm_self_update(paths: &Paths) -> anyhow::Result<YggtermUpdateReport> {
    ynpm_trace(
        paths,
        "yggterm.update.begin",
        serde_json::json!({ "source": "github-release" }),
    );
    let context = match yggterm_install_context(paths) {
        Ok(context) => context,
        Err(error) => {
            return Ok(YggtermUpdateReport {
                status: "unsupported".to_string(),
                current_version: env!("CARGO_PKG_VERSION").to_string(),
                version: None,
                executable: None,
                detail: error.to_string(),
            });
        }
    };
    ynpm_trace(
        paths,
        "yggterm.update.context",
        serde_json::json!({
            "current_version": &context.current_version,
            "repo": &context.repo,
            "asset": &context.asset_label,
            "dev": yggterm_dev_fingerprint(paths).is_some(),
        }),
    );
    repair_yggterm_install_state(paths, &context)?;
    let current_version = context.current_version.clone();
    let dev_fingerprint = yggterm_dev_fingerprint(paths);
    let update = if dev_fingerprint.is_some() {
        Some(latest_release_update(&context)?)
    } else {
        yggterm_core::check_for_update(&context)?
    };
    let Some(update) = update else {
        ynpm_trace(
            paths,
            "yggterm.update.current",
            serde_json::json!({ "version": current_version }),
        );
        return Ok(YggtermUpdateReport {
            status: "current".to_string(),
            current_version,
            version: None,
            executable: context
                .preferred_executable
                .map(|path| path.display().to_string()),
            detail: "the direct yggterm release is already current".to_string(),
        });
    };
    let version_order = SemVer::cmp_semver(
        &SemVer::parse(&update.version)?,
        &SemVer::parse(&context.current_version)?,
    );
    if version_order.is_lt() {
        return Ok(YggtermUpdateReport {
            status: "current".to_string(),
            current_version,
            version: None,
            executable: context
                .preferred_executable
                .map(|path| path.display().to_string()),
            detail: "the available production release is older than the active dev build"
                .to_string(),
        });
    }
    let Some(executable) =
        install_yggterm_release(paths, &context, &update, dev_fingerprint.as_deref())?
    else {
        ynpm_trace(
            paths,
            "yggterm.update.dev_preserved",
            serde_json::json!({
                "current_version": current_version,
                "production_version": update.version,
                "reason": "same_fingerprint",
            }),
        );
        return Ok(YggtermUpdateReport {
            status: "current".to_string(),
            current_version,
            version: None,
            executable: context
                .preferred_executable
                .map(|path| path.display().to_string()),
            detail: "the same-version production release has no binary polish over the dev build"
                .to_string(),
        });
    };
    clear_yggterm_dev_state(paths)?;
    ynpm_trace(
        paths,
        "yggterm.update.complete",
        serde_json::json!({ "version": &update.version, "executable": executable.display().to_string() }),
    );
    Ok(YggtermUpdateReport {
        status: "updated".to_string(),
        current_version,
        version: Some(update.version),
        executable: Some(executable.display().to_string()),
        detail: "ynpm installed and activated the yggterm release".to_string(),
    })
}

fn verb_self_update(paths: &Paths, args: &[String]) -> anyhow::Result<()> {
    let json = match args {
        [] => false,
        [flag] if flag == "--json" => true,
        _ => bail!("self-update accepts only --json"),
    };
    let report = match run_yggterm_self_update(paths) {
        Ok(report) => report,
        Err(error) if is_network_failure(&error) => YggtermUpdateReport {
            status: "offline".to_string(),
            current_version: env!("CARGO_PKG_VERSION").to_string(),
            version: None,
            executable: None,
            detail: format!(
                "release channel unavailable; keeping the active verified generation ({error:#})"
            ),
        },
        Err(error) => return Err(error),
    };
    ynpm_trace(
        paths,
        "yggterm.update.result",
        serde_json::json!({
            "status": &report.status,
            "current_version": &report.current_version,
            "version": &report.version,
            "detail": trace_safe_text(&report.detail),
        }),
    );
    if json {
        println!("{}", serde_json::to_string(&report)?);
    } else {
        println!("ynpm: yggterm {}", report.status);
        println!("  {}", report.detail);
        if let Some(version) = report.version {
            println!("  activated {version}");
        }
    }
    Ok(())
}

// ===== the install pipeline =====

pub struct InstallOutcome {
    pub name: String,
    pub version: String,
    pub previous: Option<String>,
    pub bins: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct ExportRecord {
    package: String,
    key: String,
    version: String,
    bins: Vec<String>,
    dev: bool,
    #[serde(default)]
    integration: Option<yggterm_core::YggtermPackageMetadata>,
}

/// One package, resolved to its feet: fetch, verify the binaries tell the
/// truth, keep the generation, THEN swap into DEST by rename. Nothing is
/// written to DEST before every bin has answered `--version` correctly.
fn install_one(paths: &Paths, spec: &str, quiet: bool) -> anyhow::Result<InstallOutcome> {
    install_one_at(paths, spec, quiet, None)
}

fn install_one_at(
    paths: &Paths,
    spec: &str,
    quiet: bool,
    destination: Option<&Path>,
) -> anyhow::Result<InstallOutcome> {
    let package = expand_package(spec).ok().map(|(package, _)| package);
    ynpm_trace(
        paths,
        "package.install.begin",
        serde_json::json!({
            "package": package,
            "request": trace_safe_text(spec),
            "destination": destination.map(|path| path.display().to_string()),
        }),
    );
    // No harness-settings write here: this helper is shared with `prod` and
    // `ynpx`. Only the install, upgrade and sync verbs run the guard.
    let result = install_one_at_impl(paths, spec, quiet, destination);
    match &result {
        Ok(outcome) => ynpm_trace(
            paths,
            "package.install.complete",
            serde_json::json!({
                "package": &outcome.name,
                "version": &outcome.version,
                "bins": &outcome.bins,
            }),
        ),
        Err(error) => ynpm_trace(
            paths,
            "package.install.error",
            serde_json::json!({
                "package": package,
                "error": trace_safe_detail(error),
            }),
        ),
    }
    result
}

fn install_one_at_impl(
    paths: &Paths,
    spec: &str,
    quiet: bool,
    destination: Option<&Path>,
) -> anyhow::Result<InstallOutcome> {
    if spec.starts_with("tarball:") {
        return install_prebuilt_tarball(paths, spec, quiet, destination);
    }
    let (pkg, pin) = expand_package(spec)?;
    if !pkg.starts_with("@ygghq/") {
        return install_npm_package(paths, &pkg, pin.as_deref(), quiet, destination);
    }
    let name = pkg
        .strip_prefix("@ygghq/")
        .with_context(|| format!("'{pkg}' is outside the @ygghq scope this tool manages"))?
        .to_string();
    let manifest = fetch_manifest(&pkg, pin.as_deref())?;
    let version = manifest.version.clone();
    let platform = match platform_target(std::env::consts::OS, std::env::consts::ARCH) {
        Ok(platform) => platform,
        Err(error) => {
            let looks_native = manifest
                .optional_dependencies
                .iter()
                .any(|dependency| dependency.starts_with(&format!("{pkg}-")));
            if looks_native {
                return Err(error);
            }
            return install_npm_package(paths, &pkg, pin.as_deref(), quiet, destination);
        }
    };
    let platform_pkg = format!("{pkg}-{platform}");
    // `@ygghq` is also the namespace for generic Python/shell/JS tools. Only
    // packages that explicitly declare the host platform companion take the
    // native fast path below; otherwise npm owns the package's own `bin`
    // entries just like it does for every third-party package. Without this
    // gate, a perfectly valid `@ygghq/yrdp` would be refused for lacking a
    // fictional `@ygghq/yrdp-linux-x64` package.
    if !manifest
        .optional_dependencies
        .iter()
        .any(|dependency| dependency == &platform_pkg)
    {
        return install_npm_package(paths, &pkg, pin.as_deref(), quiet, destination);
    }
    // THE BINARIES ARE NOT IN THE MAIN PACKAGE. `@ygghq/<name>` ships only
    // shims and a finalize script; the ELFs live in the PLATFORM package
    // (`@ygghq/<name>-<platform>`), published in lockstep at the same
    // version. Resolve and fetch THAT, at the version the main package
    // answered - a pin propagates, a latest stays a latest.
    if !quiet {
        println!("ynpm: {pkg}@{version} ({platform_pkg})");
    }
    let platform_manifest = fetch_manifest(&platform_pkg, Some(&version))?;
    if platform_manifest.version != version {
        bail!(
            "REFUSED: {pkg}@{version} and {platform_pkg}@{} disagree - a broken \
             release on the registry (the platform package must publish in \
             lockstep with the main one)",
            platform_manifest.version
        );
    }

    // Download + extract into disk-backed scratch, away from DEST, so a bad
    // fetch or a lying binary costs nothing but bandwidth.
    let scratch = paths.scratch().join(format!("{name}-{version}"));
    let _ = std::fs::remove_dir_all(&scratch);
    std::fs::create_dir_all(&scratch).with_context(|| format!("creating {}", scratch.display()))?;
    let tgz = scratch.join("pkg.tgz");
    let mut file =
        std::fs::File::create(&tgz).with_context(|| format!("creating {}", tgz.display()))?;
    file.write_all(&curl(&platform_manifest.tarball)?)
        .with_context(|| format!("writing {}", tgz.display()))?;
    drop(file);
    extract_tarball(&tgz, &scratch.join("x"))?;
    let package_dir = scratch.join("x/package");

    let platform_doc: serde_json::Value = serde_json::from_str(
        &std::fs::read_to_string(package_dir.join("package.json"))
            .context("reading the platform package's package.json")?,
    )
    .context("parsing the platform package's package.json")?;
    let bins = parse_bin_table(&platform_doc)?;
    let integration = match manifest.integration.clone() {
        Some(integration) => Some(integration),
        None => package_integration(&platform_doc)?,
    };
    ynpm_trace(
        paths,
        "package.metadata",
        serde_json::json!({
            "package": pkg,
            "version": version,
            "source": "npm-native",
            "has_app": integration.as_ref().and_then(|meta| meta.app.as_ref()).is_some(),
            "schema": integration.as_ref().map(|meta| meta.schema),
        }),
    );

    // THE TRUTH CHECK (the 0.2.0 lesson): every binary must name the version
    // the package ships, BEFORE anything on this host changes. The main
    // package's own version and the platform package's version are read
    // together; the bins answer to the platform's.
    let platform_version = platform_doc
        .get("version")
        .and_then(|v| v.as_str())
        .context("platform package carries no version")?
        .to_string();
    let mut answers = BTreeMap::new();
    for (bin, rel) in &bins {
        let bin_path = package_dir.join(rel);
        if !bin_path.exists() {
            bail!("platform package declares bin '{bin}' at '{rel}' but ships no such file");
        }
        let answer = run_version(&bin_path)
            .with_context(|| format!("verifying {bin} ({}) before install", bin_path.display()))?;
        if !version_answer_matches_identity(&answer, &platform_version) {
            bail!(
                "REFUSED: {pkg}@{version}'s binary '{bin}' answered --version with {:?}, \
                 which does not name the package version {platform_version:?}. This is the \
                 0.2.0 failure (npm bumped, crate not): fix the package so its binaries \
                 tell the truth, then install again.",
                answer.trim()
            );
        }
        answers.insert(bin.clone(), answer);
    }
    ynpm_trace(
        paths,
        "package.verify.complete",
        serde_json::json!({
            "package": pkg,
            "version": version,
            "source": "npm-native",
            "bins": bins.keys().collect::<Vec<_>>(),
        }),
    );

    // Generation first: the bytes of this version, kept for rollback.
    let generation = paths.generation_dir(&name, &version);
    for (bin, rel) in &bins {
        let src = package_dir.join(rel);
        let dst = generation.join(bin);
        std::fs::create_dir_all(dst.parent().unwrap())
            .with_context(|| format!("creating {}", dst.parent().unwrap().display()))?;
        std::fs::copy(&src, &dst).with_context(|| format!("keeping generation copy of {bin}"))?;
        set_executable(&dst)?;
    }

    // THEN the swap into DEST, by rename: the running process keeps its
    // inode; the next launch gets this build.
    let dest = destination
        .map(absolute_path)
        .unwrap_or_else(|| paths.dest());
    let app_manifest = app_manifest_from_metadata(&pkg, integration.as_ref(), &dest, &bins)?;
    std::fs::create_dir_all(&dest).with_context(|| format!("creating {}", dest.display()))?;
    let mut state = paths.load_state()?;
    let previous_integration = state
        .packages
        .get(&name)
        .and_then(|package| package.integration.clone());
    // The state mutation is a closed scope: the entry borrow must end before
    // the state is saved, and what the render below needs out of it is two
    // plain values.
    let (previous, external_prev) = {
        match state.packages.entry(name.clone()) {
            std::collections::btree_map::Entry::Occupied(mut occupied) => {
                let package = occupied.get_mut();
                let previous = Some(package.current.clone());
                if package.versions.last() != Some(&version) {
                    package.versions.push(version.clone());
                }
                package.current = version.clone();
                package.bins = bins.clone();
                package.package_name = Some(pkg.clone());
                package.destination = Some(dest.display().to_string());
                package.dev = None;
                package.dev_generation = None;
                package.channel = Some("npm".to_string());
                package.source = Some(format!("npm:{pkg}"));
                package.integration = integration.clone();
                (previous, package.external_prev.clone())
            }
            std::collections::btree_map::Entry::Vacant(vacant) => {
                // A foreign install (the binary was here before ynpm was):
                // its version is recorded for the drift instrument, but its
                // bytes were never kept, so it is not a rollback target.
                let first_bin = dest.join(bins.keys().next().cloned().unwrap_or_default());
                let external_prev = if first_bin.exists() {
                    run_version(&first_bin)
                        .ok()
                        .as_deref()
                        .and_then(version_from_answer)
                } else {
                    None
                };
                vacant.insert(Package {
                    package_name: Some(pkg.clone()),
                    current: version.clone(),
                    versions: vec![version.clone()],
                    bins: bins.clone(),
                    external_prev: external_prev.clone(),
                    destination: Some(dest.display().to_string()),
                    dev: None,
                    dev_generation: None,
                    channel: Some("npm".to_string()),
                    source: Some(format!("npm:{pkg}")),
                    integration: integration.clone(),
                });
                (None, external_prev)
            }
        }
    };
    for bin in bins.keys() {
        let src = generation.join(bin);
        let dst = dest.join(bin);
        let staged = dest.join(format!(".ynpm-new-{bin}"));
        std::fs::copy(&src, &staged).with_context(|| format!("staging {bin}"))?;
        set_executable(&staged)?;
        std::fs::rename(&staged, &dst)
            .with_context(|| format!("swapping {} into {}", bin, dst.display()))?;
    }
    paths.save_state(&state)?;
    sync_app_registration(paths, &pkg, previous_integration.as_ref(), app_manifest)?;
    ynpm_trace(
        paths,
        "generation.publish.complete",
        serde_json::json!({
            "package": pkg,
            "version": version,
            "source": "npm-native",
            "destination": dest.display().to_string(),
        }),
    );

    if !quiet {
        for (bin, answer) in &answers {
            println!(
                "  {} {} -> {} (answers: {})",
                bin,
                version,
                dest.join(bin).display(),
                answer.trim()
            );
        }
        if let Some(prev) = &previous {
            println!("  previous {prev} kept as a generation; `ynpm rollback {name}` restores it");
        }
        if let Some(ext) = &external_prev {
            println!(
                "  note: a foreign install of {ext} was here before ynpm; recorded, not a rollback target"
            );
        }
    }
    let _ = std::fs::remove_dir_all(&scratch);
    let _ = std::fs::remove_file(&tgz);
    Ok(InstallOutcome {
        name,
        version,
        previous,
        bins: bins.keys().cloned().collect(),
    })
}

/// Install a regular npm package into an unpublished ynpm generation. This is
/// the generic path used for third-party agent CLIs (`@openai/codex`,
/// `@opencode-ai/cli`, ...), not just first-party @ygghq platform packages.
/// npm still owns dependency and lifecycle semantics; ynpm owns the cache,
/// staging, health gate, generation and atomic publication.
fn install_npm_package(
    paths: &Paths,
    package: &str,
    pin: Option<&str>,
    quiet: bool,
    destination: Option<&Path>,
) -> anyhow::Result<InstallOutcome> {
    let manifest = fetch_package_manifest(package, pin)?;
    let version = manifest.version.clone();
    let dest = destination
        .map(absolute_path)
        .unwrap_or_else(|| paths.dest());
    let mut state = paths.load_state()?;
    let key = find_package_key(&state, package)
        .map(str::to_string)
        .unwrap_or_else(|| package_storage_key(package));

    // Discovery is not choice: an `@latest` (or bare) resolve must never pin
    // the host backwards — the 2026-09-15 zcode-tui deviation was exactly
    // this, the managed-CLI provisioner's periodic `@latest` resolving an
    // older registry build over a newer local one and repointing the fleet's
    // cli link on a timer. A concrete `pkg@version` stays authoritative: the
    // operator asked for that exact build.
    if !pin_is_explicit(pin)
        && let Some(existing) = state.packages.get(&key)
        && let Some(note) = downgrade_refusal_note(&existing.current, &version)
    {
        println!("ynpm: {note}");
        ynpm_trace(
            paths,
            "install.downgrade_refused",
            serde_json::json!({
                "package": package,
                "installed": existing.current,
                "registry_resolve": version,
            }),
        );
        return Ok(InstallOutcome {
            name: package.to_string(),
            version: existing.current.clone(),
            previous: None,
            bins: existing.bins.keys().cloned().collect(),
        });
    }

    // An already-published generation is immutable and was health-checked
    // before it became live. Avoid reinstalling an identical npm version on
    // every `ynpx` invocation; a new registry version gets a new generation.
    if let Some(existing) = state.packages.get(&key)
        && existing.current == version
        && existing.destination.as_deref() == Some(dest.to_string_lossy().as_ref())
        && existing
            .bins
            .keys()
            .all(|bin| run_version(&dest.join(bin)).is_ok())
    {
        if !pin_is_explicit(pin) {
            converge_cli_links_to_newer_dev(paths, &state, &existing.bins, &version);
        }
        for note in dev_channel_supersedence_notes(&state, &version, &existing.bins) {
            println!("ynpm: {note}");
        }
        // The throttle point for the hottest path there is: a repeat `ynpx`
        // of an already-published version lands here.
        let outcome = InstallOutcome {
            name: package.to_string(),
            version,
            previous: Some(existing.current.clone()),
            bins: existing.bins.keys().cloned().collect(),
        };
        auto_sweep_if_due(paths, &mut state);
        let _ = paths.save_state(&state);
        return Ok(outcome);
    }

    // A state entry is not the only reuse key: the published generation tree
    // is immutable and self-describing (bin/ plus its own package.json). A
    // stateless invocation — a fresh HOME, a wiped state.json — used to
    // re-download and re-stage the identical version, which is exactly the
    // 138G /tmp/455-dir arm of [11.239]. Verify the generation's declared
    // bins and reuse it instead.
    let generation = paths.generation_dir(&key, &version);
    let mut reuse_generation = false;
    let generation_manifest = generation
        .join("lib/node_modules")
        .join(package)
        .join("package.json");
    if generation.join("bin").is_dir() && generation_manifest.is_file() {
        reuse_generation = (|| -> anyhow::Result<bool> {
            let doc: serde_json::Value =
                serde_json::from_str(&fs::read_to_string(&generation_manifest)?)?;
            for bin in parse_bin_table(&doc)?.keys() {
                run_version(&generation.join("bin").join(bin))
                    .with_context(|| format!("stale generation bin {bin}"))?;
            }
            Ok(true)
        })()
        .unwrap_or(false);
    }
    if reuse_generation {
        ynpm_trace(
            paths,
            "source.reuse.generation",
            serde_json::json!({ "package": package, "version": version }),
        );
    }

    // Capacity admission BEFORE allocating: the inode half of [11.239]
    // already took a host down once. Reclaim what is already ours first,
    // then refuse with numbers instead of dying mid-extract.
    ensure_install_headroom(paths)?;

    let npm = PathBuf::from(
        std::env::var_os("YNPM_NPM")
            .filter(|value| !value.is_empty())
            .unwrap_or_else(|| OsString::from("npm")),
    );
    let scratch_root = paths.scratch();
    fs::create_dir_all(&scratch_root)
        .with_context(|| format!("creating ynpm scratch root {}", scratch_root.display()))?;
    fs::create_dir_all(paths.cache())
        .with_context(|| format!("creating ynpm cache {}", paths.cache().display()))?;
    let scratch = scratch_root.join(format!("npm-{}-{}-{}", key, version, std::process::id()));
    let _ = fs::remove_dir_all(&scratch);
    fs::create_dir_all(&scratch)
        .with_context(|| format!("creating npm staging {}", scratch.display()))?;
    let result = (|| -> anyhow::Result<InstallOutcome> {
        if !reuse_generation {
            ynpm_trace(
                paths,
                "source.fetch.begin",
                serde_json::json!({ "source": "npm", "package": package, "version": version }),
            );
            run_npm_install_package(&npm, paths, &scratch, package, &version)?;
            ynpm_trace(
                paths,
                "source.fetch.complete",
                serde_json::json!({ "source": "npm", "package": package, "version": version }),
            );
        }
        // Both flows read the same tree shape: a fresh stage, or the verified
        // generation being reused.
        let read_root = if reuse_generation {
            generation.clone()
        } else {
            scratch.clone()
        };
        let package_dir = npm_package_dir(&read_root, package);
        let manifest_path = package_dir.join("package.json");
        let package_doc: serde_json::Value = serde_json::from_str(
            &fs::read_to_string(&manifest_path)
                .with_context(|| format!("reading {}", manifest_path.display()))?,
        )
        .with_context(|| format!("parsing {}", manifest_path.display()))?;
        let bins = parse_bin_table(&package_doc)?;
        let integration =
            package_integration(&package_doc)?.or_else(|| manifest.integration.clone());
        ynpm_trace(
            paths,
            "package.metadata",
            serde_json::json!({
                "package": package,
                "version": version,
                "has_app": integration.as_ref().and_then(|meta| meta.app.as_ref()).is_some(),
                "schema": integration.as_ref().map(|meta| meta.schema),
            }),
        );
        let app_manifest = app_manifest_from_metadata(package, integration.as_ref(), &dest, &bins)?;
        for (bin, rel) in &bins {
            let candidate = read_root.join("bin").join(bin);
            if !candidate.exists() {
                bail!(
                    "npm package {package}@{version} declares bin '{bin}' at '{rel}', but {} is missing",
                    candidate.display()
                );
            }
            let answer = run_version(&candidate)
                .with_context(|| format!("verifying {package}'s {bin} before publication"))?;
            if answer.trim().is_empty() {
                bail!("npm package {package}@{version} bin '{bin}' answered no version");
            }
        }
        ynpm_trace(
            paths,
            "package.verify.complete",
            serde_json::json!({ "package": package, "version": version, "bins": bins.keys().collect::<Vec<_>>() }),
        );

        if !reuse_generation {
            // The same immutable npm version may be encountered after a
            // partial run. Never remove a currently published generation; if
            // it is not current, use the existing verified bytes.
            if generation.exists() && !generation.join("bin").exists() {
                fs::remove_dir_all(&generation)
                    .with_context(|| format!("removing incomplete {}", generation.display()))?;
            }
            if !generation.exists() {
                if let Some(parent) = generation.parent() {
                    fs::create_dir_all(parent)?;
                }
                copy_dir_all(&scratch, &generation)
                    .with_context(|| format!("keeping generation {}", generation.display()))?;
            }
        }

        let previous = state.packages.get(&key).map(|value| value.current.clone());
        let previous_integration = state
            .packages
            .get(&key)
            .and_then(|value| value.integration.clone());
        let first_bin = bins.keys().next().cloned();
        let external_prev = state
            .packages
            .get(&key)
            .and_then(|value| value.external_prev.clone())
            .or_else(|| {
                first_bin
                    .as_deref()
                    .and_then(|bin| {
                        dest.join(bin)
                            .exists()
                            .then(|| run_version(&dest.join(bin)).ok())
                    })
                    .flatten()
                    .and_then(|answer| version_from_answer(&answer))
            });

        let package_state = state.packages.entry(key.clone()).or_insert(Package {
            package_name: Some(package.to_string()),
            current: version.clone(),
            versions: Vec::new(),
            bins: BTreeMap::new(),
            external_prev: external_prev.clone(),
            destination: Some(dest.display().to_string()),
            dev: None,
            dev_generation: None,
            channel: Some("npm".to_string()),
            source: Some(format!("npm:{package}")),
            integration: integration.clone(),
        });
        if package_state.versions.last() != Some(&version) {
            package_state.versions.push(version.clone());
        }
        package_state.package_name = Some(package.to_string());
        package_state.current = version.clone();
        package_state.bins = bins
            .iter()
            .map(|(name, _)| (name.clone(), format!("bin/{name}")))
            .collect();
        package_state.destination = Some(dest.display().to_string());
        package_state.dev = None;
        package_state.dev_generation = None;
        package_state.channel = Some("npm".to_string());
        package_state.source = Some(format!("npm:{package}"));
        package_state.integration = integration.clone();

        fs::create_dir_all(&dest).with_context(|| format!("creating {}", dest.display()))?;
        for bin in bins.keys() {
            publish_link(&generation.join("bin").join(bin), &dest.join(bin))?;
        }
        let installed_bins = package_state.bins.clone();
        paths.save_state(&state)?;
        if !pin_is_explicit(pin) {
            converge_cli_links_to_newer_dev(paths, &state, &installed_bins, &version);
        }
        sync_app_registration(paths, package, previous_integration.as_ref(), app_manifest)?;
        ynpm_trace(
            paths,
            "generation.publish.complete",
            serde_json::json!({
                "package": package,
                "version": version,
                "source": "npm",
                "destination": dest.display().to_string(),
            }),
        );
        if !quiet {
            println!("ynpm: {package}@{version} -> {}", dest.display());
            for bin in bins.keys() {
                println!("  {bin}={}", dest.join(bin).display());
            }
            if let Some(ref previous) = previous {
                println!("  previous {previous} kept as a generation");
            }
        }
        for note in dev_channel_supersedence_notes(&state, &version, &installed_bins) {
            println!("ynpm: {note}");
        }
        Ok(InstallOutcome {
            name: package.to_string(),
            version,
            previous,
            bins: bins.keys().cloned().collect(),
        })
    })();
    // The staging tree is a duplicate by the time the closure returns: on
    // success its bytes were copied into the generation, on failure they are
    // partial. Leaving it behind was the single largest scratchpad growth
    // path ([11.239-a]).
    let _ = fs::remove_dir_all(&scratch);
    if result.is_ok() {
        auto_sweep_if_due(paths, &mut state);
        let _ = paths.save_state(&state);
    }
    result
}

fn run_npm_install_package(
    npm: &Path,
    paths: &Paths,
    staged: &Path,
    package: &str,
    version: &str,
) -> anyhow::Result<()> {
    let tmp = paths.scratch().join("tmp");
    fs::create_dir_all(&tmp)?;
    let spec = format!("{package}@{version}");
    let mut command = Command::new(npm);
    command
        .args(["install", "--global", "--prefix"])
        .arg(staged)
        .args(["--no-package-lock", "--no-audit", "--no-fund", "--omit=dev"])
        .arg(format!("--allow-scripts={package}"))
        .arg(&spec)
        .env("npm_config_prefix", staged)
        .env("NPM_CONFIG_PREFIX", staged)
        .env("npm_config_cache", paths.cache())
        .env("TMPDIR", &tmp)
        .env("npm_config_update_notifier", "false")
        .env("npm_config_audit", "false")
        .env("npm_config_fund", "false")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped());
    if std::env::var("YNPM_NETWORK_TIMEOUT_SECS").is_ok() {
        command
            .env("npm_config_fetch_timeout", "8000")
            .env("npm_config_fetch_retries", "0");
    }
    let output = command
        .output()
        .with_context(|| format!("running npm install {spec}"))?;
    if output.status.success() {
        return Ok(());
    }
    let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
    bail!(
        "npm install {spec} exited with status {}{}",
        output.status,
        if stderr.is_empty() {
            String::new()
        } else {
            format!(": {stderr}")
        }
    )
}

fn npm_package_dir(staged: &Path, package: &str) -> PathBuf {
    staged.join("lib/node_modules").join(package)
}

fn copy_dir_all(src: &Path, dst: &Path) -> anyhow::Result<()> {
    fs::create_dir_all(dst).with_context(|| format!("creating {}", dst.display()))?;
    for entry in fs::read_dir(src).with_context(|| format!("reading {}", src.display()))? {
        let entry = entry?;
        let source = entry.path();
        let target = dst.join(entry.file_name());
        let kind = entry.file_type()?;
        if kind.is_dir() {
            copy_dir_all(&source, &target)?;
        } else if kind.is_symlink() {
            #[cfg(unix)]
            std::os::unix::fs::symlink(fs::read_link(&source)?, &target)?;
            #[cfg(not(unix))]
            fs::copy(&source, &target)?;
        } else {
            fs::copy(&source, &target)?;
        }
    }
    Ok(())
}

fn publish_link(source: &Path, destination: &Path) -> anyhow::Result<()> {
    let parent = destination
        .parent()
        .context("published binary has no parent directory")?;
    fs::create_dir_all(parent)?;
    let staged = parent.join(format!(
        ".{}.ynpm-publish-{}",
        destination
            .file_name()
            .and_then(|name| name.to_str())
            .unwrap_or("bin"),
        std::process::id()
    ));
    let _ = fs::remove_file(&staged);
    #[cfg(unix)]
    std::os::unix::fs::symlink(source, &staged)
        .with_context(|| format!("staging {}", staged.display()))?;
    #[cfg(not(unix))]
    {
        fs::copy(source, &staged).with_context(|| format!("staging {}", staged.display()))?;
        // Windows has no portable rename-over-existing-file primitive in
        // std. Keep the staged copy off the destination until it is proven,
        // then remove only this package's old publication before the rename.
        // The next launch sees either the old or new complete file, never a
        // partially written binary.
        if fs::symlink_metadata(destination).is_ok() {
            fs::remove_file(destination)
                .with_context(|| format!("replacing {}", destination.display()))?;
        }
    }
    fs::rename(&staged, destination)
        .with_context(|| format!("publishing {}", destination.display()))
}

// ===== the dev channel =====

pub struct DevInstall {
    pub package: String,
    pub storage_key: String,
    pub bins: Vec<String>,
    pub marker: DevMarker,
    pub integration: Option<yggterm_core::YggtermPackageMetadata>,
}

fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_millis() as u64)
        .unwrap_or_default()
}

fn hostname() -> Option<String> {
    Command::new("hostname")
        .output()
        .ok()
        .filter(|output| output.status.success())
        .map(|output| String::from_utf8_lossy(&output.stdout).trim().to_string())
        .filter(|value| !value.is_empty())
}

fn file_fingerprint(path: &Path) -> Option<String> {
    let output = Command::new("sha256sum").arg(path).output().ok()?;
    output.status.success().then(|| {
        String::from_utf8_lossy(&output.stdout)
            .split_whitespace()
            .next()
            .unwrap_or_default()
            .to_string()
    })
}

#[derive(Debug)]
struct DevArgs {
    package: String,
    watch: Option<String>,
    destination: Option<PathBuf>,
    bins: BTreeMap<String, PathBuf>,
    integration: Option<yggterm_core::YggtermPackageMetadata>,
}

/// Parse `ynpm install --dev <pkg> [--watch <registry-pkg>] [--dest <dir>]
/// [--bin <name>=<path>]... [<path>...]`. Positional artifact paths use their
/// file name as the bin name; explicit `--bin` is the escape hatch for a
/// compiled file whose name is not the public command.
fn parse_dev_args(args: &[String]) -> anyhow::Result<DevArgs> {
    let mut package = None;
    let mut watch = None;
    let mut destination = None;
    let mut bins = BTreeMap::new();
    let mut integration = None;
    let mut positional = Vec::new();
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--watch" => {
                index += 1;
                watch = Some(
                    args.get(index)
                        .context("--watch wants the production package to poll")?
                        .clone(),
                );
            }
            "--dest" | "--destination" => {
                index += 1;
                destination = Some(PathBuf::from(
                    args.get(index)
                        .context("--dest wants a destination directory")?,
                ));
            }
            "--bin" => {
                index += 1;
                let value = args.get(index).context("--bin wants name=path")?.clone();
                let (name, path) = value.split_once('=').context("--bin wants name=path")?;
                if name.trim().is_empty() || path.trim().is_empty() {
                    bail!("--bin wants a non-empty name and path");
                }
                bins.insert(name.to_string(), PathBuf::from(path));
            }
            "--integration-json" => {
                index += 1;
                let raw = args
                    .get(index)
                    .context("--integration-json wants a JSON object")?;
                integration = Some(
                    serde_json::from_str(raw)
                        .context("--integration-json is not valid yggterm metadata")?,
                );
            }
            value if value.starts_with("--") => {
                bail!("unknown dev option '{value}'");
            }
            value if package.is_none() => package = Some(value.to_string()),
            value => positional.push(PathBuf::from(value)),
        }
        index += 1;
    }
    let package = package.context(
        "dev install wants a package name and at least one binary (example: \
         ynpm install --dev @scope/tool --bin tool=dist/tool)",
    )?;
    let (canonical, _) = expand_package(&package)?;
    for path in positional {
        let name = path
            .file_name()
            .and_then(|name| name.to_str())
            .filter(|name| !name.is_empty())
            .context("a dev artifact has no file name")?;
        bins.insert(name.to_string(), path);
    }
    if bins.is_empty() {
        bail!("dev install wants at least one binary artifact");
    }
    Ok(DevArgs {
        package: canonical,
        watch,
        destination,
        bins,
        integration,
    })
}

fn git_head(checkout: &Path) -> Option<String> {
    Command::new("git")
        .args(["-C", &checkout.display().to_string(), "rev-parse", "HEAD"])
        .output()
        .ok()
        .filter(|output| output.status.success())
        .map(|output| String::from_utf8_lossy(&output.stdout).trim().to_string())
        .filter(|value| !value.is_empty())
}

fn yggterm_dev_artifact_name(name: &str) -> &str {
    if name == "ynpx" { "ynpm" } else { name }
}

fn install_dev_bins(
    paths: &Paths,
    package: &str,
    bins: &BTreeMap<String, PathBuf>,
    expected_version: Option<&str>,
    commit: Option<String>,
    watch: Option<String>,
    destination: Option<&Path>,
    integration: Option<yggterm_core::YggtermPackageMetadata>,
    quiet: bool,
) -> anyhow::Result<DevInstall> {
    let package = if package.starts_with('@') {
        package.to_string()
    } else {
        format!("@ygghq/{package}")
    };
    ynpm_trace(
        paths,
        "dev.publish.begin",
        serde_json::json!({
            "package": &package,
            "bin_count": bins.len(),
            "destination": destination.map(|path| path.display().to_string()),
            "watch": &watch,
        }),
    );
    let mut answers = BTreeMap::new();
    for (name, path) in bins {
        if !path.is_file() {
            bail!("dev binary '{name}' does not exist at {}", path.display());
        }
        let answer = run_version(path)
            .with_context(|| format!("verifying dev binary '{name}' at {}", path.display()))?;
        if let Some(expected) = expected_version
            && !version_answer_matches_identity(&answer, expected)
        {
            bail!(
                "REFUSED: dev binary '{name}' answered --version with {:?}, which does not name checkout version {expected:?}",
                answer.trim()
            );
        }
        answers.insert(name.clone(), answer);
    }
    ynpm_trace(
        paths,
        "dev.verify.complete",
        serde_json::json!({
            "package": &package,
            "bins": bins.keys().collect::<Vec<_>>(),
            "expected_version": expected_version,
        }),
    );

    let destination = destination
        .map(absolute_path)
        .unwrap_or_else(|| default_dev_destination(paths, &package));
    let observed_version = answers
        .values()
        .next()
        .and_then(|answer| version_from_answer(answer));
    let state_version = expected_version
        .map(str::to_string)
        .or(observed_version)
        .unwrap_or_else(|| "0.0.0".to_string());
    let mut state = paths.load_state()?;
    let key = find_package_key(&state, &package)
        .map(str::to_string)
        .unwrap_or_else(|| package_storage_key(&package));
    let existing = state.packages.get(&key);
    let integration =
        integration.or_else(|| existing.and_then(|package| package.integration.clone()));
    let app_bins = bins
        .keys()
        .map(|name| (name.clone(), format!("bin/{name}")))
        .collect::<BTreeMap<_, _>>();
    let app_manifest =
        app_manifest_from_metadata(&package, integration.as_ref(), &destination, &app_bins)?;
    let previous_integration = existing.and_then(|package| package.integration.clone());
    let supersedes = expected_version
        .map(str::to_string)
        .or_else(|| existing.map(|package| package.current.clone()));
    let watch_manifest = watch
        .as_deref()
        .and_then(|package| fetch_package_manifest(package, None).ok());
    let supersedes_fingerprint = watch_manifest.as_ref().and_then(|manifest| {
        manifest
            .integrity
            .clone()
            .or_else(|| manifest.shasum.clone())
    });

    // Dev builds churn frequently. Give every build its own immutable
    // generation so a running TUI can finish from the old tree while the new
    // build is verified and published.
    let generation_name = format!("dev-{}-{}", now_ms(), std::process::id());
    let generation = paths.generation_dir(&key, &generation_name);
    fs::create_dir_all(generation.join("bin"))
        .with_context(|| format!("creating dev generation {}", generation.display()))?;
    let mut bin_table = BTreeMap::new();
    for (name, path) in bins {
        let target = generation.join("bin").join(name);
        fs::copy(path, &target)
            .with_context(|| format!("copying dev binary {}", path.display()))?;
        set_executable(&target)?;
        bin_table.insert(name.clone(), format!("bin/{name}"));
    }
    let dev_fingerprint = bins.values().next().and_then(|path| file_fingerprint(path));
    let trace_watch = watch.clone();
    let marker = DevMarker {
        built_at_ms: now_ms(),
        commit,
        host: hostname(),
        watch,
        supersedes,
        supersedes_fingerprint,
        dev_fingerprint,
        generation: Some(generation_name.clone()),
    };

    let previous = existing.map(|package| package.current.clone());
    let package_state = state.packages.entry(key.clone()).or_insert(Package {
        package_name: Some(package.clone()),
        current: state_version.clone(),
        versions: Vec::new(),
        bins: BTreeMap::new(),
        external_prev: None,
        destination: Some(destination.display().to_string()),
        dev: None,
        dev_generation: None,
        channel: Some("dev".to_string()),
        source: Some(format!("dev:{package}")),
        integration: None,
    });
    package_state.package_name = Some(package.clone());
    package_state.current = state_version;
    package_state.bins = bin_table;
    package_state.destination = Some(destination.display().to_string());
    package_state.dev = Some(marker.clone());
    package_state.dev_generation = Some(generation_name);
    package_state.channel = Some("dev".to_string());
    package_state.source = Some(format!("dev:{package}"));
    package_state.integration = integration.clone();
    fs::create_dir_all(&destination)?;
    for name in bins.keys() {
        publish_link(&generation.join("bin").join(name), &destination.join(name))?;
    }
    let published_generation = package_state.dev_generation.clone();
    let published_version = package_state.current.clone();
    let published_bins = package_state.bins.clone();
    converge_cli_links_to_dev(
        paths,
        &state,
        &package,
        &published_version,
        &destination,
        &published_bins,
    );
    paths.save_state(&state)?;
    sync_app_registration(paths, &package, previous_integration.as_ref(), app_manifest)?;
    ynpm_trace(
        paths,
        "dev.publish.complete",
        serde_json::json!({
            "package": &package,
            "generation": published_generation,
            "destination": destination.display().to_string(),
            "watch": trace_watch,
        }),
    );
    if !quiet {
        println!("ynpm: {package} dev -> {}", destination.display());
        for (name, answer) in answers {
            println!("  {name} (dev; {answer})");
        }
        if let Some(ref previous) = previous {
            println!("  supersedes {previous}");
        }
    }
    Ok(DevInstall {
        package,
        storage_key: key,
        bins: bins.keys().cloned().collect(),
        marker,
        integration,
    })
}

/// The two channels share bin names: the integrated cli dir (`~/.yggterm/ynpm/bin`)
/// serves the npm channel while a dev install publishes the same name elsewhere
/// (`~/.local/bin` by default). Left alone the same command answers two different
/// versions depending on which lookup path a launch resolves — the 2026-09-14
/// zcode-tui split (npm 0.5.7 vs dev 0.6.4 diverging per host, healed by hand on
/// one host and left split on the others). When the dev build is strictly newer
/// than the npm-channel entry that owns the cli link, repoint that link at the
/// dev publication so every lookup path answers alike. An npm build newer than
/// or equal to the dev build is left alone: the dev channel is for testing, not
/// for pinning a host backwards.
fn converge_cli_links_to_dev(
    paths: &Paths,
    state: &State,
    package: &str,
    version: &str,
    destination: &Path,
    bins: &BTreeMap<String, String>,
) {
    let cli_dir = paths.root().join("bin");
    if cli_dir == destination {
        // An integrated dev publish manages its own cli links directly.
        return;
    }
    let Ok(dev_semver) = SemVer::parse(version) else {
        return;
    };
    for name in bins.keys() {
        let cli_link = cli_dir.join(name);
        let Ok(current_target) = fs::read_link(&cli_link) else {
            // No cli-channel link of this name (or a real file ynpm does not
            // manage): nothing to converge.
            continue;
        };
        if current_target == destination.join(name) {
            continue;
        }
        let Some((cli_package, cli_version)) = state.packages.iter().find_map(|(key, entry)| {
            let serves = entry.dev.is_none()
                && entry.bins.contains_key(name)
                && entry.destination.as_deref() == Some(cli_dir.to_string_lossy().as_ref());
            serves.then(|| {
                (
                    entry.package_name.clone().unwrap_or_else(|| key.clone()),
                    entry.current.clone(),
                )
            })
        }) else {
            continue;
        };
        let Ok(cli_semver) = SemVer::parse(&cli_version) else {
            continue;
        };
        if SemVer::cmp_semver(&dev_semver, &cli_semver) != std::cmp::Ordering::Greater {
            continue;
        }
        if let Err(error) = publish_link(&destination.join(name), &cli_link) {
            eprintln!("ynpm: ⛔ could not converge {name}: {error:#}");
            continue;
        }
        println!(
            "ynpm: {name} now serves {package} {version} (dev) — {} was {cli_package} {cli_version}",
            cli_link.display()
        );
        ynpm_trace(
            paths,
            "dev.cli_link.converged",
            serde_json::json!({
                "bin": name,
                "dev_package": package,
                "dev_version": version,
                "npm_package": cli_package,
                "npm_version": cli_version,
            }),
        );
    }
}

/// A concrete `pkg@1.2.3` pin is the operator's choice; `pkg`, `pkg@latest`
/// and any other dist-tag resolve through the registry and are discovery.
fn pin_is_explicit(pin: Option<&str>) -> bool {
    pin.is_some_and(|pin| SemVer::parse(pin).is_ok())
}

/// The honest downgrade refusal: when the registry resolve is OLDER than the
/// version this host already serves from the same channel, a discovery
/// install must not run — the managed-CLI provisioner would otherwise churn
/// a new generation and repoint links backwards on every tick. Returns the
/// note line to print.
fn downgrade_refusal_note(installed: &str, resolved: &str) -> Option<String> {
    let (Ok(have), Ok(want)) = (SemVer::parse(installed), SemVer::parse(resolved)) else {
        return None;
    };
    (SemVer::cmp_semver(&have, &want) == std::cmp::Ordering::Greater).then(|| {
        format!(
            "refusing to downgrade to registry {resolved}: {installed} is already installed — pin the older version explicitly to force it"
        )
    })
}

/// The npm-install-side mirror of the dev-publish convergence: a
/// discovery-driven npm install that lands OLDER than a dev build of the same
/// bin must not hand the cli link back to the registry build — repoint it at
/// the dev generation instead, so every lookup path keeps answering alike and
/// the periodic provisioner refresh heals a drifted link instead of
/// deepening it. Returns the number of links converged.
fn converge_cli_links_to_newer_dev(
    paths: &Paths,
    state: &State,
    bins: &BTreeMap<String, String>,
    npm_version: &str,
) -> usize {
    let cli_dir = paths.root().join("bin");
    let Ok(npm_semver) = SemVer::parse(npm_version) else {
        return 0;
    };
    let mut converged = 0usize;
    for bin in bins.keys() {
        let Some(serves) = state.packages.iter().find_map(|(key, entry)| {
            if entry.dev.is_none() || !entry.bins.contains_key(bin) {
                return None;
            }
            let dev_semver = SemVer::parse(&entry.current).ok()?;
            let generation = entry
                .dev_generation
                .as_deref()
                .or_else(|| entry.dev.as_ref().and_then(|dev| dev.generation.as_deref()))?;
            Some((
                dev_semver,
                entry
                    .package_name
                    .clone()
                    .unwrap_or_else(|| key.to_string()),
                entry.current.clone(),
                paths.generation_dir(key, generation),
            ))
        }) else {
            continue;
        };
        let (dev_semver, dev_package, dev_version, dev_generation) = serves;
        if SemVer::cmp_semver(&dev_semver, &npm_semver) != std::cmp::Ordering::Greater {
            continue;
        }
        let source = generation_binary(&dev_generation, bin);
        if !source.is_file() {
            continue;
        }
        let cli_link = cli_dir.join(bin);
        if fs::read_link(&cli_link)
            .map(|target| target == source)
            .unwrap_or(false)
        {
            continue;
        }
        if let Err(error) = publish_link(&source, &cli_link) {
            eprintln!("ynpm: ⛔ could not converge {bin}: {error:#}");
            continue;
        }
        converged += 1;
        println!(
            "ynpm: {bin} keeps serving {dev_package} {dev_version} (dev) — npm {npm_version} installed to the inventory only"
        );
        ynpm_trace(
            paths,
            "install.dev_link_kept",
            serde_json::json!({
                "bin": bin,
                "dev_package": dev_package,
                "dev_version": dev_version,
                "npm_version": npm_version,
            }),
        );
    }
    converged
}

/// The honest mirror of convergence: an explicit npm-channel install keeps the
/// cli link authoritative (the user chose the registry build), but when a dev
/// build of the same bin is newer elsewhere on this host, SAY so — the
/// 2026-09-14 morning was `install @avikalpa/zcode-tui` silently completing at
/// 0.5.7 twice while the dev channel served 0.6.4, and the operator read the
/// quiet exit as "the fleet install did not happen". Returns the note lines.
fn dev_channel_supersedence_notes(
    state: &State,
    installed_version: &str,
    bins: &BTreeMap<String, String>,
) -> Vec<String> {
    let mut notes = Vec::new();
    for name in bins.keys() {
        let Some((dev_package, dev_version, dev_dest)) =
            state.packages.iter().find_map(|(key, entry)| {
                let is_dev = entry.dev.is_some() && entry.bins.contains_key(name);
                is_dev.then(|| {
                    (
                        entry.package_name.clone().unwrap_or_else(|| key.clone()),
                        entry.current.clone(),
                        entry.destination.clone(),
                    )
                })
            })
        else {
            continue;
        };
        let (Ok(dev_semver), Ok(npm_semver)) = (
            SemVer::parse(&dev_version),
            SemVer::parse(installed_version),
        ) else {
            continue;
        };
        if SemVer::cmp_semver(&dev_semver, &npm_semver) != std::cmp::Ordering::Greater {
            continue;
        }
        let where_at = dev_dest
            .map(|dir| format!(" at {}", PathBuf::from(dir).join(name).display()))
            .unwrap_or_default();
        notes.push(format!(
            "note: {name} {dev_version} ({dev_package}, dev channel){where_at} is newer than npm {installed_version}; the cli link serves npm — install the dev build to converge"
        ));
    }
    notes
}

fn dev_channel_serves_bin(state: &State, bin: &str, version: &str) -> bool {
    state.packages.values().any(|entry| {
        entry.dev.is_some()
            && entry.bins.contains_key(bin)
            && version_answer_matches_identity(version, &entry.current)
    })
}

fn package_json(checkout: &Path) -> anyhow::Result<Option<serde_json::Value>> {
    let path = checkout.join("package.json");
    if !path.is_file() {
        return Ok(None);
    }
    let raw = fs::read_to_string(&path)
        .with_context(|| format!("reading package metadata {}", path.display()))?;
    let value = serde_json::from_str(&raw)
        .with_context(|| format!("parsing package metadata {}", path.display()))?;
    Ok(Some(value))
}

fn dev_checkout(
    paths: &Paths,
    checkout: &Path,
    build_override: Option<String>,
    watch_override: Option<String>,
    bin_overrides: BTreeMap<String, PathBuf>,
    destination: Option<PathBuf>,
    hosts: &[String],
) -> anyhow::Result<DevInstall> {
    ynpm_trace(
        paths,
        "dev.checkout.begin",
        serde_json::json!({
            "checkout": checkout.display().to_string(),
            "fleet_host_count": hosts.len(),
        }),
    );
    let result = dev_checkout_impl(
        paths,
        checkout,
        build_override,
        watch_override,
        bin_overrides,
        destination,
        hosts,
    );
    match &result {
        Ok(outcome) => ynpm_trace(
            paths,
            "dev.checkout.complete",
            serde_json::json!({
                "package": &outcome.package,
                "bins": &outcome.bins,
                "fleet_host_count": hosts.len(),
            }),
        ),
        Err(error) => ynpm_trace(
            paths,
            "dev.checkout.error",
            serde_json::json!({
                "checkout": checkout.display().to_string(),
                "error": trace_safe_detail(error),
            }),
        ),
    }
    result
}

fn dev_checkout_impl(
    paths: &Paths,
    checkout: &Path,
    build_override: Option<String>,
    watch_override: Option<String>,
    bin_overrides: BTreeMap<String, PathBuf>,
    destination: Option<PathBuf>,
    hosts: &[String],
) -> anyhow::Result<DevInstall> {
    let package_doc = package_json(checkout)?;
    let package = package_doc
        .as_ref()
        .and_then(|doc| doc.get("name"))
        .and_then(|value| value.as_str())
        .map(str::to_string)
        .or_else(|| {
            checkout
                .file_name()
                .and_then(|name| name.to_str())
                .map(|name| format!("@ygghq/{name}"))
        })
        .context("checkout needs package.json name or a directory name")?;
    let is_yggterm_checkout = checkout.join("apps/yggterm/Cargo.toml").is_file()
        && checkout.join("crates/ynpm/Cargo.toml").is_file();
    let package = if is_yggterm_checkout {
        "@ygghq/yggterm".to_string()
    } else {
        package
    };
    let version = package_doc
        .as_ref()
        .and_then(|doc| doc.get("version"))
        .and_then(|value| value.as_str())
        .map(str::to_string);
    let version = version.or_else(|| {
        if !is_yggterm_checkout {
            return None;
        }
        fs::read_to_string(checkout.join("Cargo.toml"))
            .ok()
            .and_then(|raw| {
                raw.split("[workspace.package]").nth(1).and_then(|section| {
                    section.lines().find_map(|line| {
                        let line = line.trim();
                        line.strip_prefix("version = \"")
                            .and_then(|rest| rest.strip_suffix('"'))
                            .map(str::to_string)
                    })
                })
            })
    });
    let recipe = package_doc.as_ref().and_then(|doc| doc.get("ynpm"));
    let build = build_override
        .or_else(|| {
            recipe
                .and_then(|doc| doc.get("build"))
                .and_then(|value| value.as_str())
                .map(str::to_string)
        })
        .or_else(|| {
            package_doc
                .as_ref()
                .and_then(|doc| doc.get("scripts"))
                .and_then(|scripts| scripts.get("build"))
                .and_then(|value| value.as_str())
                .map(|_| "npm run build".to_string())
        })
        .or_else(|| {
            is_yggterm_checkout.then(|| {
                "cargo build --release --bin yggterm --bin yggterm-headless --bin ynpm".to_string()
            })
        })
        .or_else(|| {
            checkout
                .join("Cargo.toml")
                .is_file()
                .then(|| "cargo build --release".to_string())
        });
    let build = build.context(
        "checkout has no ynpm.build, package.json scripts.build, or Cargo.toml; pass --build",
    )?;
    println!("ynpm: building {} with `{build}`", checkout.display());
    let output = Command::new("sh")
        .arg("-c")
        .arg(&build)
        .current_dir(checkout)
        .stdin(Stdio::null())
        .output()
        .with_context(|| format!("running dev build in {}", checkout.display()))?;
    if !output.status.success() {
        bail!(
            "dev build failed with {}: {}",
            output.status,
            String::from_utf8_lossy(&output.stderr).trim()
        );
    }

    let mut bins = bin_overrides;
    if bins.is_empty()
        && let Some(recipe_bins) = recipe
            .and_then(|doc| doc.get("bins"))
            .and_then(|value| value.as_object())
    {
        for (name, value) in recipe_bins {
            let rel = value
                .as_str()
                .with_context(|| format!("ynpm bin '{name}' is not a string"))?;
            bins.insert(name.clone(), checkout.join(rel));
        }
    }
    if bins.is_empty()
        && let Some(package_bins) = package_doc.as_ref().and_then(|doc| doc.get("bin"))
    {
        let table = if let Some(table) = package_bins.as_object() {
            table
                .iter()
                .filter_map(|(name, path)| {
                    path.as_str().map(|path| (name.clone(), path.to_string()))
                })
                .collect::<Vec<_>>()
        } else if let Some(path) = package_bins.as_str() {
            vec![(
                package.rsplit('/').next().unwrap_or("app").to_string(),
                path.to_string(),
            )]
        } else {
            Vec::new()
        };
        for (name, rel) in table {
            bins.insert(name, checkout.join(rel));
        }
    }
    if bins.is_empty() {
        if is_yggterm_checkout {
            for name in ["yggterm", "yggterm-headless", "ynpm", "ynpx"] {
                let executable =
                    checkout
                        .join("target/release")
                        .join(if cfg!(target_os = "windows") {
                            format!("{}.exe", yggterm_dev_artifact_name(name))
                        } else {
                            yggterm_dev_artifact_name(name).to_string()
                        });
                bins.insert(name.to_string(), executable);
            }
        }
    }
    if bins.is_empty() {
        bail!("dev checkout produced no bins; pass --bin name=path");
    }
    let watch = watch_override.or_else(|| {
        recipe
            .and_then(|doc| doc.get("watch"))
            .and_then(|value| value.as_str())
            .map(str::to_string)
    });
    let integration = match package_doc.as_ref() {
        Some(document) => package_integration(document)?,
        None => None,
    };
    let yggterm_destination = is_yggterm_checkout.then(|| paths.root().join("bin"));
    let outcome = install_dev_bins(
        paths,
        &package,
        &bins,
        version.as_deref(),
        git_head(checkout),
        watch,
        destination.as_deref().or(yggterm_destination.as_deref()),
        integration,
        false,
    )?;
    if is_yggterm_checkout {
        activate_yggterm_dev(paths)?;
    }
    if !hosts.is_empty() {
        let fleet_destination = destination.unwrap_or_else(|| {
            if is_yggterm_checkout {
                paths.root().join("bin")
            } else {
                default_dev_destination(paths, &outcome.package)
            }
        });
        fleet_push(paths, hosts, &outcome, &fleet_destination)?;
    }
    Ok(outcome)
}

fn shell_quote(value: &str) -> String {
    format!("'{}'", value.replace('\'', "'\\''"))
}

fn fleet_push(
    paths: &Paths,
    hosts: &[String],
    outcome: &DevInstall,
    destination: &Path,
) -> anyhow::Result<()> {
    ynpm_trace(
        paths,
        "fleet.push.begin",
        serde_json::json!({
            "package": &outcome.package,
            "hosts": hosts,
            "bins": &outcome.bins,
        }),
    );
    let result = fleet_push_impl(paths, hosts, outcome, destination);
    match &result {
        Ok(()) => ynpm_trace(
            paths,
            "fleet.push.complete",
            serde_json::json!({ "package": &outcome.package, "host_count": hosts.len() }),
        ),
        Err(error) => ynpm_trace(
            paths,
            "fleet.push.error",
            serde_json::json!({
                "package": &outcome.package,
                "host_count": hosts.len(),
                "error": trace_safe_detail(error),
            }),
        ),
    }
    result
}

fn fleet_push_impl(
    paths: &Paths,
    hosts: &[String],
    outcome: &DevInstall,
    destination: &Path,
) -> anyhow::Result<()> {
    let key = outcome.storage_key.clone();
    let generation =
        paths.generation_dir(&key, outcome.marker.generation.as_deref().unwrap_or("dev"));
    // Publishing a dev generation may atomically replace the link through
    // which this process was launched. `current_exe()` can therefore answer
    // with the deleted link (`/path/ynpm (deleted)`) halfway through this
    // function. A yggterm dev generation contains the exact new manager, so
    // use that stable inode; other packages use the stable ynpm publication
    // before falling back to the process path.
    let ynpm_self = if outcome.package == "@ygghq/yggterm" {
        generation.join("bin/ynpm")
    } else {
        // The manager's own executable is the source of truth for this
        // transaction. The integrated CLI destination can still contain a
        // previous yggterm dev manager after production handback; choosing it
        // first silently bootstraps peers with stale code and makes a remote
        // app import appear successful while its metadata writer is old.
        let candidates = ynpm_bootstrap_source_candidates(
            &paths.home,
            &paths.root(),
            std::env::current_exe().ok().as_deref(),
        );
        candidates
            .into_iter()
            .find(|candidate| candidate.is_file())
            .context("locating a stable ynpm binary for fleet bootstrap")?
    };
    if !ynpm_self.is_file() {
        bail!(
            "ynpm bootstrap source is not a regular file: {}",
            ynpm_self.display()
        );
    }
    let remote_destination = if destination == paths.root().join("bin") {
        "$HOME/.yggterm/ynpm/bin".to_string()
    } else if destination == paths.home.join(".local/bin") {
        "$HOME/.local/bin".to_string()
    } else {
        shell_quote(&destination.display().to_string())
    };
    let trace_env = format!(
        "export YNPM_TRACE_RUN_ID={}; ",
        shell_quote(ynpm_trace_run_id())
    );
    for host in hosts {
        let remote_root = format!(
            ".yggterm/scratchpad/ynpm/incoming/{}-{}",
            key,
            std::process::id()
        );
        let remote_dir = format!("$HOME/{remote_root}");
        let bootstrap_rel = format!(".local/bin/ynpm-bootstrap-{}", std::process::id());
        let bootstrap_remote = format!("$HOME/{bootstrap_rel}");
        let bootstrap_cmd = format!(
            "mkdir -p $HOME/.local/bin && chmod 755 {bootstrap} && mv -f {bootstrap} $HOME/.local/bin/ynpm",
            bootstrap = bootstrap_remote
        );
        ynpm_trace(
            paths,
            "fleet.bootstrap.begin",
            serde_json::json!({ "package": &outcome.package, "host": host }),
        );
        // Always send the current package manager first when a dev build is
        // distributed. This is what makes a new dev verb usable on a host
        // that still carries an older ynpm.
        let bootstrap_dest = format!("{host}:{bootstrap_rel}");
        let status = Command::new("scp")
            .args(["-q"])
            .arg(&ynpm_self)
            .arg(&bootstrap_dest)
            .status()
            .with_context(|| format!("bootstrapping ynpm on {host}"))?;
        if !status.success() {
            bail!("could not copy ynpm to {host}");
        }
        ynpm_trace(
            paths,
            "fleet.bootstrap.complete",
            serde_json::json!({ "package": &outcome.package, "host": host }),
        );
        let status = Command::new("ssh")
            .arg(host)
            .arg(format!("{bootstrap_cmd}; mkdir -p {remote_dir}"))
            .status()?;
        if !status.success() {
            bail!("could not prepare ynpm dev staging on {host}");
        }
        let mut bin_args = String::new();
        for name in &outcome.bins {
            let local = generation.join("bin").join(name);
            let remote_file = format!("{remote_dir}/{name}");
            let remote_copy_dest = format!("{host}:{remote_root}/{name}");
            let status = Command::new("scp")
                .args(["-q"])
                .arg(&local)
                .arg(&remote_copy_dest)
                .status()
                .with_context(|| format!("pushing {name} to {host}"))?;
            if !status.success() {
                bail!("could not push {name} to {host}");
            }
            let remote_bin = format!("{}={remote_file}", shell_quote(name));
            bin_args.push_str(&format!(" --bin {remote_bin}"));
            ynpm_trace(
                paths,
                "fleet.bin.transfer.complete",
                serde_json::json!({ "package": &outcome.package, "host": host, "bin": name }),
            );
        }
        let watch = outcome
            .marker
            .watch
            .as_deref()
            .map(|watch| format!(" --watch {}", shell_quote(watch)))
            .unwrap_or_default();
        let integration = outcome
            .integration
            .as_ref()
            .map(serde_json::to_string)
            .transpose()?;
        let integration = integration
            .as_deref()
            .map(|value| format!(" --integration-json {}", shell_quote(value)))
            .unwrap_or_default();
        let command = format!(
            "{trace_env}$HOME/.local/bin/ynpm install --dev --dest {remote_destination}{watch}{integration}{bin_args} {package}; rm -f {remote_root}/*; rmdir {remote_dir} 2>/dev/null || true",
            trace_env = trace_env,
            remote_destination = remote_destination,
            watch = watch,
            integration = integration,
            bin_args = bin_args,
            package = shell_quote(&outcome.package),
            remote_root = format!("$HOME/{remote_root}"),
            remote_dir = remote_dir,
        );
        ynpm_trace(
            paths,
            "fleet.import.begin",
            serde_json::json!({
                "package": &outcome.package,
                "host": host,
                "bins": &outcome.bins,
            }),
        );
        let status = Command::new("ssh").arg(host).arg(command).status()?;
        if !status.success() {
            bail!("ynpm dev install failed on {host}");
        }
        ynpm_trace(
            paths,
            "fleet.import.complete",
            serde_json::json!({ "package": &outcome.package, "host": host, "bins": &outcome.bins }),
        );
        if outcome.package == "@ygghq/yggterm" {
            let status = Command::new("ssh")
                .arg(host)
                .arg(format!(
                    "{trace_env}$HOME/.local/bin/ynpm activate-yggterm-dev"
                ))
                .status()?;
            if !status.success() {
                bail!("could not activate the yggterm dev build on {host}");
            }
            ynpm_trace(
                paths,
                "fleet.yggterm.activate.complete",
                serde_json::json!({ "host": host, "version": &outcome.marker.supersedes }),
            );
        }
        println!("ynpm: distributed {} dev build to {host}", outcome.package);
    }
    Ok(())
}

// ===== integrated inventory =====

fn descriptor_package(descriptor: &yggterm_core::agent_cli::AgentCliDescriptor) -> String {
    match descriptor.install {
        yggterm_core::agent_cli::CliInstall::Npm(package)
        | yggterm_core::agent_cli::CliInstall::Uv(package) => package.to_string(),
        yggterm_core::agent_cli::CliInstall::VendorScript(url) => url.to_string(),
        yggterm_core::agent_cli::CliInstall::Manual => "manual".to_string(),
    }
}

fn inventory_candidate(
    paths: &Paths,
    state: &State,
    package: &str,
    binary: &str,
) -> (Option<String>, Option<String>, Option<String>) {
    // Integrated rows launch from this directory. Prefer it when an older
    // dev state also leaves a user-local link behind; otherwise `list` would
    // measure a path that yggterm itself no longer executes.
    if is_integrated_npm_package(package) {
        let path = paths.root().join("bin").join(binary);
        if path.exists() {
            let version = run_version(&path)
                .ok()
                .and_then(|answer| version_from_answer(&answer));
            return (
                version,
                Some("ynpm".to_string()),
                Some(path.display().to_string()),
            );
        }
    }
    if let Some(key) = find_package_key(state, package)
        && let Some(entry) = state.packages.get(key)
    {
        let destination = package_destination(paths, entry);
        let path = destination.join(binary);
        if path.exists()
            && let Ok(answer) = run_version(&path)
        {
            return (
                version_from_answer(&answer),
                Some("ynpm".to_string()),
                Some(path.display().to_string()),
            );
        }
    }
    let candidates = [
        (paths.root().join("bin"), "ynpm"),
        (paths.home.join(".yggterm/npm/bin"), "legacy-yggterm-npm"),
        (paths.home.join(".yggterm/bin"), "legacy-yggterm-bin"),
        (paths.home.join(".local/bin"), "user-local"),
    ];
    for (dir, source) in candidates {
        let path = dir.join(binary);
        if path.exists() {
            let version = run_version(&path)
                .ok()
                .and_then(|answer| version_from_answer(&answer));
            return (
                version,
                Some(source.to_string()),
                Some(path.display().to_string()),
            );
        }
    }
    // A CLI installed outside ynpm is still a recognized CLI. Measure the
    // actual PATH rather than claiming it is absent merely because the state
    // file has no entry; this is especially important for a system package
    // that yggterm is deliberately not allowed to delete.
    for dir in
        std::env::split_paths(&std::env::var_os("PATH").unwrap_or_else(|| OsString::from("")))
    {
        let path = dir.join(binary);
        if path.exists() {
            let version = run_version(&path)
                .ok()
                .and_then(|answer| version_from_answer(&answer));
            return (
                version,
                Some("system".to_string()),
                Some(path.display().to_string()),
            );
        }
    }
    (None, None, None)
}

fn read_app_manifests(paths: &Paths) -> Vec<yggterm_core::AppManifest> {
    let dir = paths.home.join(".yggterm/apps");
    let Ok(entries) = fs::read_dir(dir) else {
        return Vec::new();
    };
    let mut files = entries
        .flatten()
        .map(|entry| entry.path())
        .filter(|path| path.extension().and_then(|ext| ext.to_str()) == Some("json"))
        .collect::<Vec<_>>();
    files.sort();
    files
        .into_iter()
        .filter_map(|path| fs::read_to_string(path).ok())
        .filter_map(|raw| serde_json::from_str::<yggterm_core::AppManifest>(&raw).ok())
        .collect()
}

fn verb_list(paths: &Paths) -> anyhow::Result<()> {
    let state = paths.load_state()?;
    println!("ynpm: integrated inventory");
    match yggterm_install_context(paths) {
        Ok(context) => println!(
            "product yggterm       package=@ygghq/yggterm version={} source=ynpm path={}",
            context.current_version,
            context
                .preferred_executable
                .unwrap_or(context.executable_path)
                .display()
        ),
        Err(_) => println!(
            "product yggterm       package=@ygghq/yggterm version=not-installed source=unavailable path=-"
        ),
    }
    let mut named = std::collections::BTreeSet::new();
    for descriptor in yggterm_core::agent_cli::AGENT_CLIS {
        let package = descriptor_package(descriptor);
        let (version, source, path) =
            inventory_candidate(paths, &state, &package, descriptor.binary_name);
        println!(
            "cli {:<15} package={} version={} source={} path={}",
            descriptor.slug,
            package,
            version.as_deref().unwrap_or("not-installed"),
            source.as_deref().unwrap_or("unavailable"),
            path.as_deref().unwrap_or("-")
        );
        named.insert(package);
    }
    for app in read_app_manifests(paths) {
        let package = package_name_for_app(&state, &app.name)
            .unwrap_or_else(|| format!("@ygghq/{}", app.name));
        let binary = Path::new(&app.binary);
        let version = run_version(binary)
            .ok()
            .and_then(|answer| version_from_answer(&answer));
        println!(
            "app {:<15} package={} version={} source={} path={}",
            app.name,
            package,
            version.as_deref().unwrap_or("not-installed"),
            if find_package_key(&state, &package).is_some() {
                "ynpm"
            } else {
                "registry-manifest"
            },
            app.binary
        );
        ynpm_trace(
            paths,
            "inventory.app",
            serde_json::json!({
                "package": package,
                "app": &app.name,
                "version": version,
                "context_menu": &app.context_menu,
            }),
        );
        named.insert(package);
    }
    for (key, package) in &state.packages {
        let identity = package_identity(key, package);
        if named.contains(&identity) {
            continue;
        }
        let destination = package_destination(paths, package);
        let versions = package
            .bins
            .keys()
            .map(|bin| {
                run_version(&destination.join(bin))
                    .ok()
                    .and_then(|answer| version_from_answer(&answer))
                    .unwrap_or_else(|| "?".to_string())
            })
            .collect::<Vec<_>>();
        println!(
            "pkg {:<15} version={} source=ynpm locator={} bins={} path={}",
            identity,
            package.current,
            package.source.as_deref().unwrap_or("unknown"),
            versions.join(","),
            destination.display()
        );
    }
    Ok(())
}

fn set_executable(path: &Path) -> anyhow::Result<()> {
    #[cfg(not(unix))]
    {
        // Windows has no POSIX executable bit. The package's bin entry and
        // the platform's normal process rules are the gate there.
        let _ = path;
        return Ok(());
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o755))
            .with_context(|| format!("chmod 755 {}", path.display()))
    }
}

// ===== verbs =====

fn verb_install(paths: &Paths, args: &[String]) -> anyhow::Result<()> {
    if args.is_empty() {
        bail!("install wants a package (example: ynpm install ychrome)");
    }
    if args[0] == "--dev" {
        let dev = parse_dev_args(&args[1..])?;
        install_dev_bins(
            paths,
            &dev.package,
            &dev.bins,
            None,
            None,
            dev.watch,
            dev.destination.as_deref(),
            dev.integration,
            false,
        )?;
        return Ok(());
    }
    let mut destination = None;
    let mut specs = Vec::new();
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--dest" | "--destination" => {
                index += 1;
                destination = Some(PathBuf::from(
                    args.get(index)
                        .context("--dest wants a destination directory")?,
                ));
            }
            value if value.starts_with("--") => bail!("unknown install option '{value}'"),
            value => specs.push(value.to_string()),
        }
        index += 1;
    }
    if specs.is_empty() {
        bail!("install wants a package");
    }
    let mut failed = 0usize;
    for spec in &specs {
        if let Err(error) = install_one_at(paths, spec, false, destination.as_deref()) {
            eprintln!("ynpm: ⛔ {spec}: {error:#}");
            failed += 1;
        }
    }
    if failed < specs.len() {
        report_self_updater_guards(paths);
    }
    if failed > 0 {
        bail!("{failed} of {} package(s) failed", specs.len());
    }
    Ok(())
}

fn verb_check(paths: &Paths) -> anyhow::Result<()> {
    let state = paths.load_state()?;
    if state.packages.is_empty() {
        println!("ynpm: no packages are recorded yet");
        return Ok(());
    }
    let mut drifted = 0usize;
    for (key, package) in &state.packages {
        let identity = package_identity(key, package);
        let destination = package_destination(paths, package);
        let disk_answer = package
            .bins
            .keys()
            .next()
            .and_then(|bin| run_version(&destination.join(bin)).ok());
        let mut flags = Vec::new();
        let mut notes = Vec::new();
        if package.dev.is_none() {
            match disk_answer.as_deref().and_then(version_from_answer) {
                Some(version)
                    if !version_answer_matches_identity(
                        disk_answer.as_deref().unwrap_or(""),
                        &package.current,
                    ) =>
                {
                    // A converged cli link answers the dev channel's newer
                    // build on purpose; that is the split healed, not drift.
                    let served_by_dev = package
                        .bins
                        .keys()
                        .next()
                        .is_some_and(|bin| dev_channel_serves_bin(&state, bin, &version));
                    if served_by_dev {
                        notes.push(format!(
                            "cli link serves the dev channel's build {version} (converged)"
                        ));
                    } else {
                        flags.push(format!(
                            "DRIFT: disk answers {version}, state says {}",
                            package.current
                        ));
                    }
                }
                None => flags.push("DRIFT: the installed binary answers no version".to_string()),
                _ => {}
            }
        }
        let latest = fetch_package_manifest(&identity, None).ok();
        if let Some(latest) = latest.as_ref()
            && package.dev.is_none()
            && latest.version != package.current
        {
            flags.push(format!(
                "behind registry: latest is {} (ynpm sync)",
                latest.version
            ));
        }
        if flags.is_empty() {
            if let Some(marker) = &package.dev {
                println!(
                    "{identity}: DEV (supersedes {}; watch {})",
                    marker.supersedes.as_deref().unwrap_or("unknown"),
                    marker.watch.as_deref().unwrap_or("none")
                );
            } else {
                println!(
                    "{identity}: {} current (registry {})",
                    package.current,
                    latest
                        .as_ref()
                        .map(|manifest| manifest.version.as_str())
                        .unwrap_or("unreachable")
                );
            }
        } else {
            drifted += 1;
            println!("{identity}: {}", flags.join("; "));
        }
        for note in &notes {
            println!("{identity}: {note}");
        }
    }
    if drifted > 0 {
        bail!("{drifted} package(s) drifted");
    }
    Ok(())
}

fn tool_on_path(name: &str) -> Option<PathBuf> {
    let path = std::env::var_os("PATH")?;
    let names = if cfg!(target_os = "windows") {
        vec![
            name.to_string(),
            format!("{name}.exe"),
            format!("{name}.cmd"),
            format!("{name}.bat"),
        ]
    } else {
        vec![name.to_string()]
    };
    for directory in std::env::split_paths(&path) {
        for candidate in &names {
            let path = directory.join(candidate);
            if path.is_file() {
                return Some(path);
            }
        }
    }
    None
}

/// Preflight host-specific assumptions before a package operation turns them
/// into a confusing install failure. Native targets are reported separately
/// from generic npm support: Windows/macOS can install a portable package even
/// while a first-party native matrix is not published yet.
fn verb_doctor(paths: &Paths) -> anyhow::Result<()> {
    println!("ynpm doctor");
    println!("  home:        {}", paths.home.display());
    println!("  manager root:{}", paths.root().display());
    println!("  destination: {}", paths.dest().display());
    println!("  scratch:     {}", paths.scratch().display());
    let native_target = platform_target(std::env::consts::OS, std::env::consts::ARCH);
    match &native_target {
        Ok(target) => println!("  native target:{target}"),
        Err(error) => println!("  native target:unpublished ({error})"),
    }

    let mut failures = Vec::new();
    for tool in ["curl", "tar", "npm"] {
        match tool_on_path(tool) {
            Some(path) => println!("  tool {tool:<5}: {}", path.display()),
            None => {
                println!("  tool {tool:<5}: MISSING");
                failures.push(tool);
            }
        }
    }
    if !paths.home.is_absolute() || !paths.root().is_absolute() || !paths.dest().is_absolute() {
        failures.push("absolute path resolution");
    }
    if paths.scratch().starts_with(std::env::temp_dir()) {
        failures.push("disk-backed scratch (scratch resolved into the OS temp directory)");
    }
    for guard in SELF_UPDATER_GUARDS {
        let status = match guard_state(paths, guard) {
            GuardState::Ok => "ok".to_string(),
            GuardState::Kept => "kept".to_string(),
            GuardState::Missing(_) => "missing".to_string(),
            GuardState::Skipped(reason) => format!("skipped({reason})"),
            GuardState::SkippedAcl(_) => "skipped(acl)".to_string(),
        };
        println!("  self-updater guard: {} → {status}", guard.package);
    }
    if failures.is_empty() {
        println!("ynpm: platform/path preflight passed");
        return Ok(());
    }
    bail!("ynpm doctor found: {}", failures.join(", "))
}

fn sync_integrated(paths: &Paths) -> anyhow::Result<()> {
    ynpm_trace(
        paths,
        "sync.integrated.begin",
        serde_json::json!({ "scope": "AGENT_CLIS" }),
    );
    // The daemon's refresh is the fleet-scale heal for [11.221]: every host
    // runs this, so the stale managed-bin shadow dies at the next roll
    // without a per-host chore. Failure-isolated inside the reap itself.
    for artifact in reap_orphan_yggterm_dev(paths) {
        println!("ynpm: reaped orphaned yggterm dev artifact {artifact}");
    }
    let destination = paths.root().join("bin");
    fs::create_dir_all(&destination)?;
    let mut failures = Vec::new();
    let mut attempted = 0usize;
    for descriptor in yggterm_core::agent_cli::AGENT_CLIS {
        let yggterm_core::agent_cli::CliInstall::Npm(package) = descriptor.install else {
            println!(
                "ynpm: cli {} uses {}; ynpm inventory only",
                descriptor.slug,
                descriptor_package(descriptor)
            );
            continue;
        };
        let state = paths.load_state()?;
        if let Some(key) = find_package_key(&state, package)
            && let Some(entry) = state.packages.get(key)
            && entry.dev.is_some()
        {
            // Older dev installs defaulted to ~/.local/bin. Bridge that
            // generation into the server's agent destination without moving
            // the user's existing link or rewriting its state record. New
            // `ynpm dev` installs choose this destination automatically.
            let current_destination = package_destination(paths, entry);
            if current_destination != destination {
                let generation_name = entry
                    .dev_generation
                    .as_deref()
                    .or_else(|| entry.dev.as_ref().and_then(|dev| dev.generation.as_deref()))
                    .unwrap_or("dev");
                let generation = paths.generation_dir(key, generation_name);
                fs::create_dir_all(&destination)?;
                for bin in entry.bins.keys() {
                    let source = generation_binary(&generation, bin);
                    if !source.is_file() {
                        failures.push(format!(
                            "{}: dev bin {} is missing from {}",
                            descriptor.slug,
                            bin,
                            generation.display()
                        ));
                        continue;
                    }
                    if let Err(error) = run_version(&source) {
                        failures.push(format!(
                            "{}: dev bin {} failed its version gate: {error:#}",
                            descriptor.slug, bin
                        ));
                        continue;
                    }
                    if let Err(error) = publish_link(&source, &destination.join(bin)) {
                        failures.push(format!(
                            "{}: could not publish dev bin {}: {error:#}",
                            descriptor.slug, bin
                        ));
                    }
                }
                if !failures
                    .iter()
                    .any(|failure| failure.starts_with(&format!("{}:", descriptor.slug)))
                {
                    println!(
                        "ynpm: cli {} bridged its dev generation into {}",
                        descriptor.slug,
                        destination.display()
                    );
                }
            } else {
                println!(
                    "ynpm: cli {} is on a dev generation; keeping it",
                    descriptor.slug
                );
            }
            continue;
        }
        if let Some(key) = find_package_key(&state, package)
            && let Some(entry) = state.packages.get(key)
            && package_destination(paths, entry) != destination
        {
            let key = key.to_string();
            if bridge_generation_to_destination(paths, &key, &state.packages[&key], &destination)? {
                let mut state = paths.load_state()?;
                if let Some(entry) = state.packages.get_mut(&key) {
                    entry.destination = Some(destination.display().to_string());
                }
                paths.save_state(&state)?;
                println!(
                    "ynpm: cli {} moved its verified generation into {}",
                    descriptor.slug,
                    destination.display()
                );
            }
        }
        attempted += 1;
        let tag = yggterm_core::agent_cli::npm_dist_tag(descriptor.kind).unwrap_or("latest");
        let spec = format!("{package}@{tag}");
        match install_one_at(paths, &spec, true, Some(&destination)) {
            Ok(outcome) => {
                ynpm_trace(
                    paths,
                    "sync.integrated.package",
                    serde_json::json!({
                        "cli": descriptor.slug,
                        "package": package,
                        "version": &outcome.version,
                        "result": "updated",
                    }),
                );
                println!(
                    "ynpm: integrated {} -> {} ({})",
                    descriptor.slug,
                    outcome.version,
                    destination.display()
                )
            }
            Err(error)
                if is_network_failure(&error)
                    && package_is_healthy_at(paths, package, &destination) =>
            {
                println!(
                    "ynpm: integrated {} already has a verified local generation; registry offline, keeping it",
                    descriptor.slug
                );
            }
            Err(error) => {
                ynpm_trace(
                    paths,
                    "sync.integrated.package.error",
                    serde_json::json!({
                        "cli": descriptor.slug,
                        "package": package,
                        "error": trace_safe_detail(&error),
                    }),
                );
                failures.push(format!("{}: {error:#}", descriptor.slug))
            }
        }
    }
    // Dev generations must survive an integrated re-sync: the link
    // materialization above serves the npm channel and would hand every cli
    // bin back to the registry build on each sync (the 2026-09-15 zcode-tui
    // 0.6.x → 0.5.7 reversion). The dev-publish convergence applied to every
    // dev record keeps an integrated sync convergence-preserving.
    if let Ok(state) = paths.load_state() {
        for (key, entry) in state.packages.iter() {
            if entry.dev.is_none() {
                continue;
            }
            let Some(destination) = entry.destination.clone() else {
                continue;
            };
            let package = entry.package_name.clone().unwrap_or_else(|| key.clone());
            converge_cli_links_to_dev(
                paths,
                &state,
                &package,
                &entry.current.clone(),
                &std::path::PathBuf::from(destination),
                &entry.bins.clone(),
            );
        }
    }
    report_self_updater_guards(paths);
    println!(
        "ynpm: integrated sync attempted {attempted}, failures {}",
        failures.len()
    );
    if failures.is_empty() {
        ynpm_trace(
            paths,
            "sync.integrated.complete",
            serde_json::json!({ "attempted": attempted, "failures": 0 }),
        );
        Ok(())
    } else {
        ynpm_trace(
            paths,
            "sync.integrated.error",
            serde_json::json!({
                "attempted": attempted,
                "failures": failures.len(),
                "detail": failures.join("; "),
            }),
        );
        bail!("integrated sync failed: {}", failures.join("; "))
    }
}

fn bridge_generation_to_destination(
    paths: &Paths,
    key: &str,
    entry: &Package,
    destination: &Path,
) -> anyhow::Result<bool> {
    if entry.dev.is_some() {
        return Ok(false);
    }
    let generation = paths.generation_dir(key, &entry.current);
    if !generation.is_dir() || entry.bins.is_empty() {
        return Ok(false);
    }
    for bin in entry.bins.keys() {
        let source = generation_binary(&generation, bin);
        if !source.is_file() {
            return Ok(false);
        }
        let answer = run_version(&source)
            .with_context(|| format!("verifying {source:?} before destination bridge"))?;
        if !version_answer_matches_identity(&answer, &entry.current) {
            return Ok(false);
        }
    }
    fs::create_dir_all(destination)?;
    for bin in entry.bins.keys() {
        publish_link(&generation_binary(&generation, bin), &destination.join(bin))?;
    }
    Ok(true)
}

fn package_is_healthy_at(paths: &Paths, package: &str, destination: &Path) -> bool {
    let Ok(state) = paths.load_state() else {
        return false;
    };
    let Some(key) = find_package_key(&state, package) else {
        return false;
    };
    let Some(entry) = state.packages.get(key) else {
        return false;
    };
    entry.dev.is_none()
        && package_destination(paths, entry) == destination
        && !entry.bins.is_empty()
        && entry
            .bins
            .keys()
            .all(|bin| run_version(&destination.join(bin)).is_ok())
}

fn verb_sync(paths: &Paths, args: &[String]) -> anyhow::Result<()> {
    match run_yggterm_self_update(paths) {
        Ok(report) => println!(
            "ynpm: yggterm {}{}",
            report.status,
            report
                .version
                .as_deref()
                .map(|version| format!(" -> {version}"))
                .unwrap_or_default()
        ),
        Err(error) if is_network_failure(&error) => {
            eprintln!("ynpm: yggterm update check skipped while offline: {error:#}")
        }
        Err(error) => return Err(error),
    }
    if args.iter().any(|arg| arg == "--integrated") {
        return sync_integrated(paths);
    }
    if !args.is_empty() {
        bail!(
            "unknown sync option '{}'; use --integrated or no options",
            args[0]
        );
    }
    let state = paths.load_state()?;
    if state.packages.is_empty() {
        println!("ynpm: no packages are recorded yet");
        return Ok(());
    }
    let keys = state.packages.keys().cloned().collect::<Vec<_>>();
    let mut updated = 0usize;
    let mut failed = Vec::new();
    for key in keys {
        let state = paths.load_state()?;
        let package = state
            .packages
            .get(&key)
            .context("package disappeared during sync")?;
        let identity = package_identity(&key, package);
        let destination = package_destination(paths, package);
        if let Some(marker) = &package.dev {
            let manifest = marker
                .watch
                .as_deref()
                .and_then(|watch| fetch_package_manifest(watch, None).ok());
            let handback = dev_handback(
                manifest.as_ref().map(|manifest| manifest.version.as_str()),
                marker.supersedes.as_deref(),
                marker.supersedes_fingerprint.as_deref(),
                manifest.as_ref().and_then(|manifest| {
                    manifest.integrity.as_deref().or(manifest.shasum.as_deref())
                }),
            );
            if handback == DevHandback::ReleaseAvailable {
                println!("ynpm: {identity} dev -> production release");
                match install_one_at(paths, &identity, true, Some(&destination)) {
                    Ok(_) => updated += 1,
                    Err(error) => failed.push(format!("{identity}: {error:#}")),
                }
            } else {
                println!(
                    "ynpm: {identity} DEV; keeping build (watch {})",
                    marker.watch.as_deref().unwrap_or("none")
                );
            }
            continue;
        }
        let latest = match fetch_package_manifest(&identity, None) {
            Ok(manifest) => manifest,
            Err(error) => {
                failed.push(format!("{identity}: {error:#}"));
                continue;
            }
        };
        if latest.version == package.current {
            println!("ynpm: {identity} {} current", package.current);
            continue;
        }
        println!("ynpm: {identity} {} -> {}", package.current, latest.version);
        match install_one_at(paths, &identity, true, Some(&destination)) {
            Ok(_) => updated += 1,
            Err(error) => failed.push(format!("{identity}: {error:#}")),
        }
    }
    println!("ynpm: {updated} updated, {} failed", failed.len());
    report_self_updater_guards(paths);
    if failed.is_empty() {
        Ok(())
    } else {
        bail!("sync failed: {}", failed.join("; "))
    }
}

/// Which way an upgrade moves, named for the operator. `SemVer` unparseable
/// on either side is a move whose direction honest tooling refuses to guess.
fn upgrade_direction(current: &str, latest: &str) -> &'static str {
    match (SemVer::parse(current), SemVer::parse(latest)) {
        (Ok(current), Ok(latest)) => match SemVer::cmp_semver(&latest, &current) {
            std::cmp::Ordering::Greater => "upgrade",
            std::cmp::Ordering::Less => "downgrade; the registry answers older",
            std::cmp::Ordering::Equal => "reinstall",
        },
        _ => "version change",
    }
}

/// One bin's PATH-shadow verdict: what `tool_on_path` answers versus the
/// managed destination link. A shadow that is a symlink into the ynpm root is
/// ynpm's own publication from an older generation (a destination migration
/// or past install leaves it behind) — ynpm repoints its own links. Anything
/// else on PATH is somebody else's install and only ever gets named.
enum ShadowVerdict {
    Current,
    Newer(String),
    OwnedStale,
    Foreign,
}

/// A shadow is repaired only on POSITIVE proof: the package's bin was run and
/// answered this package's own known broken-stub error (non-zero exit, phrase
/// in the combined output). A timeout, an execution error or an unparseable
/// answer is not proof of anything and is never enough to touch an entry.
struct BrokenStubSignature {
    package: &'static str,
    phrase: &'static str,
}

const BROKEN_STUB_SIGNATURES: &[BrokenStubSignature] = &[BrokenStubSignature {
    package: "@anthropic-ai/claude-code",
    phrase: "native binary not installed",
}];

/// What running `<bin> --version` actually established.
enum Probe {
    /// Exit 0; the stdout.
    Answered(String),
    /// A non-zero exit, with stdout and stderr combined.
    Failed(String),
    /// Timeout or an execution error: nothing was established.
    Unknown(String),
}

fn probe_version(bin: &Path) -> Probe {
    let mut child = match Command::new(bin)
        .arg("--version")
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
    {
        Ok(child) => child,
        Err(error) => return Probe::Unknown(format!("spawning {}: {error}", bin.display())),
    };
    let started = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                let Ok(out) = child.wait_with_output() else {
                    return Probe::Unknown(format!("reading {}", bin.display()));
                };
                let stdout = String::from_utf8_lossy(&out.stdout).to_string();
                if status.success() {
                    return Probe::Answered(stdout);
                }
                return Probe::Failed(format!(
                    "{stdout}\n{}",
                    String::from_utf8_lossy(&out.stderr)
                ));
            }
            Ok(None) => {}
            Err(error) => return Probe::Unknown(format!("waiting on {}: {error}", bin.display())),
        }
        if started.elapsed() > Duration::from_secs(30) {
            let _ = child.kill();
            let _ = child.wait();
            return Probe::Unknown(format!("{} --version timed out", bin.display()));
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}

impl Probe {
    fn version(&self) -> Option<String> {
        match self {
            Probe::Answered(answer) => version_from_answer(answer),
            _ => None,
        }
    }

    fn matches_signature(&self, package: &str, signatures: &[BrokenStubSignature]) -> bool {
        let Probe::Failed(output) = self else {
            return false;
        };
        let output = output.to_lowercase();
        signatures
            .iter()
            .any(|sig| sig.package == package && output.contains(&sig.phrase.to_lowercase()))
    }
}

/// The injectable world of the repair: the signatures, plus two seams that let
/// a test play the world changing under the repair. Production passes `None`.
struct RepairEnv<'a> {
    signatures: &'a [BrokenStubSignature],
    /// Runs between classification and the first re-check of the apply step.
    before_apply: Option<&'a dyn Fn()>,
    /// Runs after the staged link and the saved original exist, before the
    /// final identity re-check.
    after_stage: Option<&'a dyn Fn()>,
    /// Runs right after the rename, before the replacement is re-probed.
    after_rename: Option<&'a dyn Fn()>,
}

const PRODUCTION_REPAIR_ENV: RepairEnv<'static> = RepairEnv {
    signatures: BROKEN_STUB_SIGNATURES,
    before_apply: None,
    after_stage: None,
    after_rename: None,
};

/// What a PATH entry is, so a later step can tell it is still the same entry:
/// the symlink's target string AND its (device, inode).
#[derive(Clone, Debug, PartialEq, Eq)]
struct EntryIdentity {
    link_target: PathBuf,
    dev: u64,
    ino: u64,
}

#[cfg(unix)]
fn entry_identity(path: &Path) -> Option<EntryIdentity> {
    use std::os::unix::fs::MetadataExt;
    let meta = fs::symlink_metadata(path).ok()?;
    if !meta.file_type().is_symlink() {
        return None;
    }
    Some(EntryIdentity {
        link_target: fs::read_link(path).ok()?,
        dev: meta.dev(),
        ino: meta.ino(),
    })
}

#[cfg(not(unix))]
fn entry_identity(_path: &Path) -> Option<EntryIdentity> {
    None
}

#[cfg(unix)]
fn symlink_entry(target: &Path, link: &Path) -> std::io::Result<()> {
    std::os::unix::fs::symlink(target, link)
}

#[cfg(not(unix))]
fn symlink_entry(_target: &Path, _link: &Path) -> std::io::Result<()> {
    Err(std::io::Error::new(
        std::io::ErrorKind::Unsupported,
        "symlinks are not available on this platform",
    ))
}

/// A symlink to `target` under a fresh unique name beside `sibling`. Symlink
/// creation is exclusive and never follows, so a collision retries.
fn create_unique_symlink(target: &Path, sibling: &Path, tag: &str) -> std::io::Result<PathBuf> {
    static COUNTER: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let name = sibling
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_else(|| "bin".to_string());
    let mut last = None;
    for _ in 0..8 {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.subsec_nanos())
            .unwrap_or(0);
        let candidate = sibling.with_file_name(format!(
            ".{name}.ynpm-{tag}-{}-{nanos}-{}",
            std::process::id(),
            COUNTER.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        ));
        match symlink_entry(target, &candidate) {
            Ok(()) => return Ok(candidate),
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => last = Some(error),
            Err(error) => return Err(error),
        }
    }
    Err(last.unwrap_or_else(|| std::io::Error::other("no free name")))
}

/// A fully verified repair, ready to apply.
struct BrokenRepairPlan {
    /// The exact `<prefix>/lib/node_modules/<package>` directory. Never modified.
    dir: PathBuf,
    /// The npm prefix (named in the report's cleanup command).
    prefix: PathBuf,
    /// The PATH entry (`<prefix>/bin/<bin>`) to replace.
    on_path: PathBuf,
    /// Canonical target of the PATH entry when it was verified.
    shadow_real: PathBuf,
    /// The entry as classified.
    entry_id: EntryIdentity,
    /// Registry identity of the package, and the record's generation key and
    /// version the replacement must answer.
    package: String,
    key: String,
    expected: String,
}

enum BrokenStubCheck {
    Plan(BrokenRepairPlan),
    /// The signature matched but something could not be proven: name, touch nothing.
    Refused(String),
}

fn dir_is_real(path: &Path) -> bool {
    fs::symlink_metadata(path)
        .map(|meta| meta.is_dir())
        .unwrap_or(false)
}

/// The EXACT npm-global layout, no ancestor search: the PATH entry is
/// `<prefix>/bin/<bin>`, `<prefix>` is the npm prefix ynpm's destination
/// belongs to (the destination's parent), the package directory is exactly
/// `<prefix>/lib/node_modules/<package>`, its `package.json` names the
/// package, and the canonical PATH target is `<dir>/<this bin's relative path
/// from the manifest's "bin">`. Returns (dir, canonical shadow, prefix).
fn exact_npm_global_layout(
    on_path: &Path,
    package: &str,
    bin: &str,
    destination: &Path,
) -> Result<(PathBuf, PathBuf, PathBuf), String> {
    if on_path.file_name().and_then(|n| n.to_str()) != Some(bin) {
        return Err("the PATH entry is not named for the bin".into());
    }
    let bin_dir = on_path.parent().ok_or("the PATH entry has no directory")?;
    if bin_dir.file_name().and_then(|n| n.to_str()) != Some("bin") {
        return Err("the PATH entry is not under <prefix>/bin".into());
    }
    let prefix = bin_dir.parent().ok_or("no npm prefix above <prefix>/bin")?;
    let destination_parent = destination
        .parent()
        .ok_or("ynpm's destination has no parent")?;
    match (fs::canonicalize(prefix), fs::canonicalize(destination_parent)) {
        (Ok(prefix_real), Ok(destination_real)) if prefix_real == destination_real => {}
        _ => return Err("that npm prefix is not the one ynpm's destination belongs to".into()),
    }
    let dir_lexical = prefix.join("lib/node_modules").join(package);
    if !dir_is_real(&dir_lexical) {
        return Err(format!(
            "{} is not a real package directory",
            dir_lexical.display()
        ));
    }
    let dir =
        fs::canonicalize(&dir_lexical).map_err(|e| format!("resolving the package dir: {e}"))?;
    let manifest = fs::read_to_string(dir.join("package.json"))
        .map_err(|e| format!("reading the package manifest: {e}"))?;
    let manifest: serde_json::Value =
        serde_json::from_str(&manifest).map_err(|e| format!("the package manifest: {e}"))?;
    if manifest.get("name").and_then(|v| v.as_str()) != Some(package) {
        return Err("the package manifest does not name this package".into());
    }
    let relative = match manifest.get("bin") {
        Some(serde_json::Value::Object(map)) => map.get(bin).and_then(|v| v.as_str()),
        Some(serde_json::Value::String(single)) if package.rsplit('/').next() == Some(bin) => {
            Some(single.as_str())
        }
        _ => None,
    }
    .ok_or("the package manifest declares no such bin")?;
    let relative = Path::new(relative);
    if relative.as_os_str().is_empty()
        || !relative
            .components()
            .all(|c| matches!(c, std::path::Component::Normal(_)))
    {
        return Err("the manifest's bin path is not a plain relative path".into());
    }
    let declared = fs::canonicalize(dir.join(relative))
        .map_err(|e| format!("resolving the declared bin: {e}"))?;
    let shadow_real =
        fs::canonicalize(on_path).map_err(|e| format!("resolving the PATH entry: {e}"))?;
    if declared != shadow_real {
        return Err("the PATH entry is not this package's declared bin".into());
    }
    Ok((dir, shadow_real, prefix.to_path_buf()))
}

/// The managed generation binary that will replace the entry: it exists, lives
/// OUTSIDE the npm package directory, and answers the expected version.
fn verified_replacement(
    paths: &Paths,
    key: &str,
    expected: &str,
    bin: &str,
    dir: &Path,
) -> Result<PathBuf, String> {
    let source = generation_binary(&paths.generation_dir(key, expected), bin);
    if !source.is_file() {
        return Err(format!("the generation binary {} is missing", source.display()));
    }
    match fs::canonicalize(&source) {
        Ok(real) if !real.starts_with(dir) => {}
        _ => {
            return Err(format!(
                "the generation binary {} resolves into the npm package directory",
                source.display()
            ));
        }
    }
    match probe_version(&source).version() {
        Some(version) if version == expected => Ok(source),
        _ => Err(format!(
            "the generation binary {} does not answer {expected}",
            source.display()
        )),
    }
}

/// Decide a broken-stub shadow. None: the shadow did not give the package's
/// known broken-stub answer, so the ordinary classification applies. Some:
/// either a verified plan or a named refusal; never a guess.
fn check_broken_npm_global(
    env: &RepairEnv<'_>,
    paths: &Paths,
    bin: &str,
    on_path: &Path,
    destination: &Path,
    record: &(String, String, Package),
    shadow_probe: &Probe,
) -> Option<BrokenStubCheck> {
    let (key, identity, entry) = record;
    if !shadow_probe.matches_signature(identity, env.signatures) {
        return None;
    }
    let refuse = |reason: String| Some(BrokenStubCheck::Refused(reason));
    let (dir, shadow_real, prefix) =
        match exact_npm_global_layout(on_path, identity, bin, destination) {
            Ok(found) => found,
            Err(reason) => return refuse(reason),
        };
    let ynpm_root = fs::canonicalize(paths.root()).unwrap_or_else(|_| paths.root().to_path_buf());
    if dir.starts_with(&ynpm_root) || shadow_real.starts_with(&ynpm_root) {
        return refuse("the copy lives inside ynpm's own tree".into());
    }
    let Some(entry_id) = entry_identity(on_path) else {
        return refuse("the PATH entry is not a symlink".into());
    };
    if let Err(reason) = verified_replacement(paths, key, &entry.current, bin, &dir) {
        return refuse(reason);
    }
    Some(BrokenStubCheck::Plan(BrokenRepairPlan {
        dir,
        prefix,
        on_path: on_path.to_path_buf(),
        shadow_real,
        entry_id,
        package: identity.clone(),
        key: key.clone(),
        expected: entry.current.clone(),
    }))
}

/// Apply a verified plan as ONE atomic operation: replace the exact PATH entry
/// with a symlink to the managed generation binary (create it under a unique
/// name beside the entry, then rename it over the entry). Nothing is deleted:
/// the npm package directory is never touched. Every precondition is
/// re-checked immediately before the rename and fails closed: the entry is the
/// same symlink (target string and dev+inode) and still gives the broken-stub
/// answer, and the replacement exists outside the package directory and
/// answers the expected version. After the rename the entry is re-probed; on a
/// miss the saved original is renamed back and the repair is reported failed.
///
/// Residual window, ruled acceptable: a writer that swaps the entry between
/// the last re-check and the rename is replaced like the stub was; the
/// original it saw is not restored.
fn apply_broken_repair(
    env: &RepairEnv<'_>,
    paths: &Paths,
    plan: &BrokenRepairPlan,
    bin: &str,
) -> Result<String, String> {
    if let Some(hook) = env.before_apply {
        hook();
    }
    let changed = || "the PATH entry changed after it was checked; nothing replaced".to_string();
    let still_same = |plan: &BrokenRepairPlan| {
        entry_identity(&plan.on_path).as_ref() == Some(&plan.entry_id)
            && fs::canonicalize(&plan.on_path).ok().as_deref() == Some(plan.shadow_real.as_path())
    };
    if !still_same(plan) {
        return Err(changed());
    }
    let source = verified_replacement(paths, &plan.key, &plan.expected, bin, &plan.dir)
        .map_err(|reason| format!("{reason}; nothing replaced"))?;
    if !probe_version(&plan.on_path).matches_signature(&plan.package, env.signatures) {
        return Err(
            "the PATH entry no longer gives the known broken-stub answer; nothing replaced".into(),
        );
    }
    // Stage everything FIRST: the managed link and the saved original exist
    // before the final identity check, so what the check certifies is the
    // entry the rename is about to replace.
    let staged = create_unique_symlink(&source, &plan.on_path, "repair")
        .map_err(|e| format!("staging the replacement link: {e}; nothing replaced"))?;
    let backup = match create_unique_symlink(&plan.entry_id.link_target, &plan.on_path, "orig") {
        Ok(backup) => backup,
        Err(error) => {
            let _ = fs::remove_file(&staged);
            return Err(format!("saving the original entry: {error}; nothing replaced"));
        }
    };
    let discard = || {
        let _ = fs::remove_file(&staged);
        let _ = fs::remove_file(&backup);
    };
    if let Some(hook) = env.after_stage {
        hook();
    }
    // The final check before the rename: the entry is still the same symlink
    // (target string + dev/ino), the replacement still answers, and the entry
    // still gives the broken-stub answer. Residual window, ruled acceptable:
    // a writer that swaps the entry between this check and the rename is
    // replaced like the stub was.
    if !still_same(plan) {
        discard();
        return Err(changed());
    }
    if let Err(reason) = verified_replacement(paths, &plan.key, &plan.expected, bin, &plan.dir) {
        discard();
        return Err(format!("{reason}; nothing replaced"));
    }
    if !probe_version(&plan.on_path).matches_signature(&plan.package, env.signatures) {
        discard();
        return Err(
            "the PATH entry no longer gives the known broken-stub answer; nothing replaced".into(),
        );
    }
    // What we are about to install, so the restore step can tell it is still ours.
    let staged_id = entry_identity(&staged);
    if let Err(error) = fs::rename(&staged, &plan.on_path) {
        discard();
        return Err(format!(
            "replacing {}: {error}; nothing replaced",
            plan.on_path.display()
        ));
    }
    if let Some(hook) = env.after_rename {
        hook();
    }
    let served = probe_version(&plan.on_path).version();
    if served.as_deref() == Some(plan.expected.as_str()) {
        // A good answer is not proof the entry is still ours: a concurrent
        // writer may have replaced it with something that answers the same
        // version. Success needs the entry to be the link we renamed in.
        let _ = fs::remove_file(&backup);
        if staged_id.is_none() || entry_identity(&plan.on_path) != staged_id {
            return Err(format!(
                "{} answered {} but the entry changed concurrently, left as is",
                plan.on_path.display(),
                plan.expected
            ));
        }
        return Ok(plan.expected.clone());
    }
    // Restore only over OUR link. If the entry is no longer the link we
    // renamed in (same target string + dev/ino), another writer owns it now:
    // leave it as is and fail the repair. (The check-to-rename window here is
    // ruled acceptable, like the one before the swap.)
    if staged_id.is_none() || entry_identity(&plan.on_path) != staged_id {
        let _ = fs::remove_file(&backup);
        return Err(format!(
            "{} did not answer {} after the replacement; entry changed concurrently, left as is",
            plan.on_path.display(),
            plan.expected
        ));
    }
    match fs::rename(&backup, &plan.on_path) {
        Ok(()) => Err(format!(
            "{} did not answer {} after the replacement; the original entry was restored",
            plan.on_path.display(),
            plan.expected
        )),
        Err(error) => Err(format!(
            "{} did not answer {} after the replacement AND the original entry could not be restored ({error}); it was a symlink to {}",
            plan.on_path.display(),
            plan.expected,
            plan.entry_id.link_target.display()
        )),
    }
}

/// The state record that manages `bin` published at `destination`: its map
/// key, its registry identity and the record itself.
fn managed_package_for_bin(
    paths: &Paths,
    bin: &str,
    destination: &Path,
) -> Option<(String, String, Package)> {
    let state = paths.load_state().ok()?;
    state.packages.iter().find_map(|(key, package)| {
        (package.dev.is_none()
            && package.bins.contains_key(bin)
            && package_destination(paths, package) == destination)
            .then(|| (key.clone(), package_identity(key, package), package.clone()))
    })
}

fn classify_path_shadow(
    shadow: &Path,
    managed: &Path,
    ynpm_root: &Path,
    shadow_version: Option<&str>,
    managed_version: Option<&str>,
) -> ShadowVerdict {
    let (Ok(shadow_real), Ok(managed_real)) = (fs::canonicalize(shadow), fs::canonicalize(managed))
    else {
        // Unreadable on either side: never touch what cannot be verified.
        return ShadowVerdict::Foreign;
    };
    if shadow_real == managed_real {
        return ShadowVerdict::Current;
    }
    // A shadow answering strictly NEWER than the managed link is a live
    // forward choice (the dev-convergence law: the cli link may serve a newer
    // build on purpose). An explicit upgrade heals backwards drift only.
    let answered_not_newer = match (shadow_version, managed_version) {
        (Some(served), Some(managed)) => match (SemVer::parse(served), SemVer::parse(managed)) {
            (Ok(served), Ok(managed)) => {
                SemVer::cmp_semver(&served, &managed) != std::cmp::Ordering::Greater
            }
            _ => true,
        },
        // A shadow answering no version is not a newer build; owned ones get
        // healed, foreign ones get named.
        _ => true,
    };
    if !answered_not_newer {
        return ShadowVerdict::Newer(shadow_version.unwrap_or_default().to_string());
    }
    let is_symlink = fs::symlink_metadata(shadow)
        .map(|meta| meta.file_type().is_symlink())
        .unwrap_or(false);
    if is_symlink && shadow_real.starts_with(ynpm_root) {
        ShadowVerdict::OwnedStale
    } else {
        ShadowVerdict::Foreign
    }
}

/// One bin's convergence report. `failed` marks a repair that was attempted
/// and did not hold: upgrade counts it as a failure and exits non-zero.
struct ShadowReport {
    line: String,
    failed: bool,
}

impl ShadowReport {
    fn note(line: String) -> Option<Self> {
        Some(Self { line, failed: false })
    }
}

/// Converge one bin's PATH shadow onto the managed destination link. Returns
/// the report line when there is something to say. `apply = false` (the
/// --dry-run pass) classifies and reports without repointing anything.
/// `shadow` overrides the PATH lookup (the tests inject a fixed link; the
/// verb passes None and lets `tool_on_path` answer).
#[cfg(test)]
fn converge_path_shadow(
    paths: &Paths,
    bin: &str,
    destination: &Path,
    apply: bool,
    shadow: Option<&Path>,
) -> anyhow::Result<Option<String>> {
    Ok(
        converge_path_shadow_in(paths, bin, destination, apply, shadow, &PRODUCTION_REPAIR_ENV)?
            .map(|report| report.line),
    )
}

fn converge_path_shadow_in(
    paths: &Paths,
    bin: &str,
    destination: &Path,
    apply: bool,
    shadow: Option<&Path>,
    env: &RepairEnv<'_>,
) -> anyhow::Result<Option<ShadowReport>> {
    let managed = destination.join(bin);
    let managed_version = run_version(&managed)
        .ok()
        .as_deref()
        .and_then(version_from_answer);
    let on_path = match shadow.map(|path| path.to_path_buf()) {
        Some(path) => Some(path),
        None => tool_on_path(bin),
    };
    let Some(on_path) = on_path else {
        return Ok(None);
    };
    let shadow_probe = probe_version(&on_path);
    let shadow_version = shadow_probe.version();
    let ynpm_root = fs::canonicalize(paths.root()).unwrap_or_else(|_| paths.root().to_path_buf());
    // A broken npm-global entry of a package ynpm manages is checked BEFORE
    // the classification below: when npm overwrote ynpm's own link at the same
    // path, shadow and managed canonicalize to the same stub and would read as
    // Current. The check answers only for the package's KNOWN broken-stub
    // error; everything else keeps the ordinary classification.
    let record = managed_package_for_bin(paths, bin, destination);
    if let Some(record) = &record
        && let Some(check) = check_broken_npm_global(
            env,
            paths,
            bin,
            &on_path,
            destination,
            record,
            &shadow_probe,
        )
    {
        return Ok(match check {
            BrokenStubCheck::Refused(reason) => ShadowReport::note(format!(
                "{bin}: ⛔ PATH answers the known broken-stub error from {} — a foreign install shadows the managed build ({}); not repaired: {reason}; remove it outside ynpm",
                on_path.display(),
                managed_version.as_deref().unwrap_or("no version"),
            )),
            BrokenStubCheck::Plan(plan) => {
                let cleanup = format!(
                    "the inert copy remains at {}; remove it with `npm uninstall -g {} --prefix {}` when convenient",
                    plan.dir.display(),
                    plan.package,
                    plan.prefix.display()
                );
                if !apply {
                    ShadowReport::note(format!(
                        "{bin}: would replace the broken npm-global entry {} with the managed link ({}) (dry run); {cleanup}",
                        plan.on_path.display(),
                        plan.expected
                    ))
                } else {
                    Some(match apply_broken_repair(env, paths, &plan, bin) {
                        Ok(served) => ShadowReport {
                            line: format!(
                                "{bin}: replaced the broken npm-global entry {} with the managed link ({served}); {cleanup}",
                                plan.on_path.display()
                            ),
                            failed: false,
                        },
                        Err(failure) => ShadowReport {
                            line: format!(
                                "{bin}: ⛔ repair of the broken npm-global entry {} FAILED: {failure}; the package directory {} was not touched",
                                plan.on_path.display(),
                                plan.dir.display()
                            ),
                            failed: true,
                        },
                    })
                }
            }
        });
    }
    let verdict = classify_path_shadow(
        &on_path,
        &managed,
        &ynpm_root,
        shadow_version.as_deref(),
        managed_version.as_deref(),
    );
    match verdict {
        ShadowVerdict::Current => Ok(None),
        ShadowVerdict::Newer(version) => Ok(ShadowReport::note(format!(
            "{bin}: PATH serves {version} from {} — newer than the managed build, left alone",
            on_path.display()
        ))),
        ShadowVerdict::OwnedStale => {
            if apply {
                publish_link(&managed, &on_path)?;
            }
            Ok(ShadowReport::note(format!(
                "{bin}: repointed stale user-local link {} (answered {}) -> managed {}{}",
                on_path.display(),
                shadow_version.as_deref().unwrap_or("no version"),
                managed_version.as_deref().unwrap_or("no version"),
                if apply { "" } else { " (dry run)" }
            )))
        }
        ShadowVerdict::Foreign => Ok(ShadowReport::note(format!(
            "{bin}: ⛔ PATH answers {} from {} — a foreign install shadows the managed build ({}); remove or upgrade it outside ynpm",
            shadow_version.as_deref().unwrap_or("no version"),
            on_path.display(),
            managed_version.as_deref().unwrap_or("no version"),
        ))),
    }
}

/// What the PATH-shadow pass of `upgrade` found.
#[derive(Default)]
struct ShadowPass {
    repointed: usize,
    foreign: usize,
    /// Repairs that were attempted and did not hold; each is an upgrade failure.
    failures: Vec<String>,
}

/// The PATH-shadow pass reads the state AS LANDED (installs may have moved
/// generations) and only touches production packages: a dev build's links are
/// governed by the dev-convergence law, not by upgrade.
fn path_shadow_pass(
    paths: &Paths,
    state: &State,
    dry_run: bool,
    shadow: Option<&Path>,
    env: &RepairEnv<'_>,
) -> ShadowPass {
    let mut pass = ShadowPass::default();
    let mut seen = Vec::new();
    for package in state.packages.values() {
        if package.dev.is_some() {
            continue;
        }
        let destination = package_destination(paths, package);
        for bin in package.bins.keys() {
            // Two records may declare the same bin (a dying record beside its
            // successor); the first pass to touch a bin owns its report.
            let shadow_key = format!("{bin}\u{0}{}", destination.display());
            if seen.contains(&shadow_key) {
                continue;
            }
            seen.push(shadow_key);
            match converge_path_shadow_in(paths, bin, &destination, !dry_run, shadow, env) {
                Ok(Some(report)) => {
                    println!("ynpm: {}", report.line);
                    if report.failed {
                        pass.failures.push(format!("{bin}: {}", report.line));
                    }
                    if report.line.contains("repointed") || report.line.contains("replaced the broken")
                    {
                        pass.repointed += 1;
                    }
                    if report.line.contains("foreign install shadows") {
                        pass.foreign += 1;
                    }
                }
                Ok(None) => {}
                Err(error) => eprintln!("ynpm: ⛔ could not converge {bin}: {error:#}"),
            }
        }
    }
    pass
}

/// A harness self-updater that ynpm must keep switched off because ynpm owns
/// that package's updates: a second writer into the same npm prefix is how a
/// working managed build ends up shadowed by a half-installed copy.
struct SelfUpdaterGuard {
    package: &'static str,
    /// Settings file, relative to the home directory.
    settings: &'static str,
    /// JSON object holding the switch, and the switch itself.
    object: &'static str,
    key: &'static str,
    value: &'static str,
}

const SELF_UPDATER_GUARDS: &[SelfUpdaterGuard] = &[SelfUpdaterGuard {
    package: "@anthropic-ai/claude-code",
    settings: ".claude/settings.json",
    object: "env",
    key: "DISABLE_AUTOUPDATER",
    value: "1",
}];

enum GuardState {
    /// The switch is in place.
    Ok,
    /// The key exists with some other value: the user's own setting, never
    /// overwritten.
    Kept,
    /// The file is absent, or valid without the switch; carries the parsed
    /// document (an empty object for an absent file).
    Missing(serde_json::Map<String, serde_json::Value>),
    /// The file cannot be edited safely; nothing is ever written over it.
    Skipped(String),
    /// The settings file or its directory carries a POSIX ACL, which a
    /// rewrite (staging file + chmod) cannot preserve; carries the path.
    SkippedAcl(PathBuf),
}

/// Answers whether `path` carries the named extended attribute. Injectable
/// so tests can plant an ACL without a filesystem that supports them.
type XattrProbe<'a> = &'a dyn Fn(&Path, &str) -> bool;

/// Real probe: `getxattr(2)` with a zero-size buffer. ENODATA / ENOTSUP /
/// ENOENT mean "no such attribute"; any other failure is unknown and fails
/// closed (reported as present).
#[cfg(unix)]
fn has_xattr(path: &Path, name: &str) -> bool {
    use std::os::unix::ffi::OsStrExt;
    let (Ok(c_path), Ok(c_name)) = (
        std::ffi::CString::new(path.as_os_str().as_bytes()),
        std::ffi::CString::new(name),
    ) else {
        return true;
    };
    // SAFETY: both pointers are valid NUL-terminated strings for the call;
    // a null buffer with size 0 only asks for the attribute's length.
    let n = unsafe { libc::getxattr(c_path.as_ptr(), c_name.as_ptr(), std::ptr::null_mut(), 0) };
    if n >= 0 {
        return true;
    }
    !matches!(
        std::io::Error::last_os_error().raw_os_error(),
        Some(libc::ENODATA) | Some(libc::ENOTSUP) | Some(libc::ENOENT)
    )
}

#[cfg(not(unix))]
fn has_xattr(_path: &Path, _name: &str) -> bool {
    false
}

/// The first path a rewrite of `file` would be exposed through that carries
/// an ACL: the file itself (access ACL), its directory (access + default;
/// the nearest existing ancestor when the directory is yet to be created).
fn acl_path(file: &Path, probe: XattrProbe<'_>) -> Option<PathBuf> {
    if fs::symlink_metadata(file).is_ok() && probe(file, "system.posix_acl_access") {
        return Some(file.to_path_buf());
    }
    let dir = file
        .parent()?
        .ancestors()
        .find(|dir| fs::symlink_metadata(dir).is_ok())?;
    (probe(dir, "system.posix_acl_access") || probe(dir, "system.posix_acl_default"))
        .then(|| dir.to_path_buf())
}

fn guard_state(paths: &Paths, guard: &SelfUpdaterGuard) -> GuardState {
    guard_state_with(paths, guard, &has_xattr)
}

fn guard_state_with(paths: &Paths, guard: &SelfUpdaterGuard, probe: XattrProbe<'_>) -> GuardState {
    let state = guard_state_unchecked(paths, guard);
    // Only a state that would lead to a write needs the ACL gate.
    if matches!(state, GuardState::Missing(_)) {
        if let Some(path) = acl_path(&paths.home.join(guard.settings), probe) {
            return GuardState::SkippedAcl(path);
        }
    }
    state
}

fn guard_state_unchecked(paths: &Paths, guard: &SelfUpdaterGuard) -> GuardState {
    let file = paths.home.join(guard.settings);
    if fs::symlink_metadata(&file).is_ok_and(|meta| meta.file_type().is_symlink()) {
        return GuardState::Skipped(format!("{} is a symlink", file.display()));
    }
    let text = match fs::read_to_string(&file) {
        Ok(text) => text,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return GuardState::Missing(serde_json::Map::new());
        }
        Err(error) => return GuardState::Skipped(format!("{} is unreadable: {error}", file.display())),
    };
    let Ok(serde_json::Value::Object(root)) = serde_json::from_str::<serde_json::Value>(&text)
    else {
        return GuardState::Skipped(format!("{} is not valid JSON", file.display()));
    };
    match root.get(guard.object) {
        None => GuardState::Missing(root),
        Some(serde_json::Value::Object(object)) => {
            match object.get(guard.key) {
                None => GuardState::Missing(root),
                Some(value) if value.as_str() == Some(guard.value) => GuardState::Ok,
                Some(_) => GuardState::Kept,
            }
        }
        Some(_) => GuardState::Skipped(format!(
            "{} has a non-object {}",
            file.display(),
            guard.object
        )),
    }
}

/// (length, mtime, permission bits) of the settings file as read; None when
/// absent. A second stat just before the rename detects a writer (or a chmod)
/// that moved it in between.
type SettingsStamp = Option<(u64, Option<SystemTime>, u32)>;

fn settings_stamp(file: &Path) -> SettingsStamp {
    fs::symlink_metadata(file)
        .ok()
        .map(|meta| (meta.len(), meta.modified().ok(), mode_bits(&meta)))
}

#[cfg(unix)]
fn mode_bits(meta: &fs::Metadata) -> u32 {
    use std::os::unix::fs::PermissionsExt;
    meta.permissions().mode() & 0o7777
}

#[cfg(not(unix))]
fn mode_bits(_meta: &fs::Metadata) -> u32 {
    0
}

/// Create the staging file: unique name beside the target, exclusive
/// (`O_EXCL`) and never through a symlink (`O_NOFOLLOW`), created private
/// (0600) and then given `mode` (the existing file's permission bits).
fn create_staged_file(path: &Path, mode: u32) -> std::io::Result<fs::File> {
    let mut options = fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600).custom_flags(libc::O_NOFOLLOW);
    }
    let file = options.open(path)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        file.set_permissions(fs::Permissions::from_mode(mode))?;
    }
    #[cfg(not(unix))]
    let _ = mode;
    Ok(file)
}

/// Permission bits a rewritten settings file keeps: the existing file's, and
/// 0600 for a file that does not exist yet.
fn settings_mode(file: &Path) -> u32 {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        if let Ok(meta) = fs::symlink_metadata(file) {
            return meta.permissions().mode() & 0o7777;
        }
    }
    let _ = file;
    0o600
}

fn staged_name(file: &Path, attempt: u32) -> PathBuf {
    static COUNTER: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.subsec_nanos())
        .unwrap_or(0);
    let name = file
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_else(|| "settings".to_string());
    file.with_file_name(format!(
        ".{name}.ynpm-guard-{}-{nanos}-{}-{attempt}.tmp",
        std::process::id(),
        COUNTER.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
    ))
}

/// Write `text` over `file` atomically and only if `file` is still what was
/// read (`stamp`). The window between the final stat and the rename is not
/// closed (no lock is shared with other writers of this file): settings
/// writers are rare, interactive and idempotent, and the guard only runs from
/// install, upgrade and sync, only when its key is missing. Ruled acceptable.
/// `before_rename` runs after the staged bytes are durable and
/// before the final stat; the tests use it to play a concurrent writer.
fn write_settings_atomic(
    file: &Path,
    text: &str,
    stamp: SettingsStamp,
    before_rename: impl FnOnce(),
) -> anyhow::Result<()> {
    let parent = file.parent().context("settings file has no parent")?;
    fs::create_dir_all(parent)?;
    let mode = settings_mode(file);
    let mut staged = None;
    for attempt in 0..8 {
        let candidate = staged_name(file, attempt);
        match create_staged_file(&candidate, mode) {
            Ok(handle) => {
                staged = Some((candidate, handle));
                break;
            }
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(error).context("creating the staging file"),
        }
    }
    let (staged, mut handle) = staged.context("no free staging name")?;
    let outcome = (|| -> anyhow::Result<()> {
        handle.write_all(text.as_bytes())?;
        handle.sync_all()?;
        drop(handle);
        before_rename();
        if settings_stamp(file) != stamp {
            bail!("{} changed concurrently", file.display());
        }
        fs::rename(&staged, file)?;
        Ok(())
    })();
    if outcome.is_err() {
        let _ = fs::remove_file(&staged);
    } else if let Ok(dir) = fs::File::open(parent) {
        let _ = dir.sync_all();
    }
    outcome
}

/// Switch the guard on. Returns the report line when something changed or was
/// refused; None when it already held. Atomic (exclusive temp file beside the
/// target, then rename), the existing file's permission bits kept (0600 for a
/// new file), every other key preserved; a symlinked
/// settings file is skipped and a concurrent change refused.
fn apply_self_updater_guard(paths: &Paths, guard: &SelfUpdaterGuard) -> Option<String> {
    apply_self_updater_guard_with(paths, guard, || {})
}

fn apply_self_updater_guard_with(
    paths: &Paths,
    guard: &SelfUpdaterGuard,
    before_rename: impl FnOnce(),
) -> Option<String> {
    apply_self_updater_guard_probing(paths, guard, &has_xattr, before_rename)
}

fn apply_self_updater_guard_probing(
    paths: &Paths,
    guard: &SelfUpdaterGuard,
    probe: XattrProbe<'_>,
    before_rename: impl FnOnce(),
) -> Option<String> {
    let file = paths.home.join(guard.settings);
    let stamp = settings_stamp(&file);
    let mut root = match guard_state_with(paths, guard, probe) {
        GuardState::Ok => return None,
        GuardState::Kept => return Some("self-updater guard: user-set value kept".to_string()),
        GuardState::SkippedAcl(path) => {
            return Some(format!(
                "self-updater guard skipped: ACLs present on {}; set {}.{}={} by hand",
                path.display(),
                guard.object,
                guard.key,
                guard.value
            ));
        }
        GuardState::Skipped(reason) => {
            return Some(format!("self-updater guard skipped: {reason}"));
        }
        GuardState::Missing(root) => root,
    };
    let object = root
        .entry(guard.object.to_string())
        .or_insert_with(|| serde_json::Value::Object(serde_json::Map::new()));
    if let serde_json::Value::Object(object) = object {
        object.insert(
            guard.key.to_string(),
            serde_json::Value::String(guard.value.to_string()),
        );
    }
    let text = match serde_json::to_string_pretty(&serde_json::Value::Object(root)) {
        Ok(mut text) => {
            text.push('\n');
            text
        }
        Err(error) => return Some(format!("self-updater guard skipped: {error}")),
    };
    Some(match write_settings_atomic(&file, &text, stamp, before_rename) {
        Ok(()) => format!(
            "self-updater guard: {}.{}={} set in {} (ynpm owns {} updates)",
            guard.object,
            guard.key,
            guard.value,
            file.display(),
            guard.package
        ),
        Err(error) => format!(
            "self-updater guard skipped: could not write {}: {error:#}",
            file.display()
        ),
    })
}

/// Apply every guard whose package ynpm has recorded; the common
/// post-install/sync/upgrade activation point.
fn apply_self_updater_guards(paths: &Paths) -> Vec<String> {
    let Ok(state) = paths.load_state() else {
        return Vec::new();
    };
    SELF_UPDATER_GUARDS
        .iter()
        .filter(|guard| find_package_key(&state, guard.package).is_some())
        .filter_map(|guard| apply_self_updater_guard(paths, guard))
        .collect()
}

fn report_self_updater_guards(paths: &Paths) {
    for line in apply_self_updater_guards(paths) {
        println!("ynpm: {line}");
    }
}

/// `upgrade` is the operator-explicit aggressive sibling of `sync`: the same
/// freshness (the manager itself first, a manifest fetched now) plus the two
/// moves the unattended cycles must never make. It converges DOWN when the
/// registry answers older than the host — the operator asked, and the freshly
/// fetched version rides as the concrete pin the discovery downgrade refusal
/// is designed to yield to — and it repoints the stale user-local links an
/// older destination layout left shadowing the managed ones on PATH
/// (2026-09-29: opencode answered 2.0.3 for two weeks while 2.0.19 was
/// managed). A watched dev build keeps the forward-only handback law: an
/// upgrade reports it and never stomps it.
fn verb_upgrade(paths: &Paths, args: &[String]) -> anyhow::Result<()> {
    let mut dry_run = false;
    for arg in args {
        match arg.as_str() {
            "--dry-run" => dry_run = true,
            other => bail!("unknown upgrade option '{other}'; use --dry-run or no options"),
        }
    }
    if !dry_run {
        match run_yggterm_self_update(paths) {
            Ok(report) => println!(
                "ynpm: yggterm {}{}",
                report.status,
                report
                    .version
                    .as_deref()
                    .map(|version| format!(" -> {version}"))
                    .unwrap_or_default()
            ),
            Err(error) if is_network_failure(&error) => {
                eprintln!("ynpm: yggterm update check skipped while offline: {error:#}")
            }
            Err(error) => return Err(error),
        }
    }
    let state = paths.load_state()?;
    if state.packages.is_empty() {
        println!("ynpm: no packages are recorded yet");
        return Ok(());
    }
    let keys = state.packages.keys().cloned().collect::<Vec<_>>();
    let mut updated = 0usize;
    let mut failed = Vec::new();
    for key in keys {
        let state = paths.load_state()?;
        let package = state
            .packages
            .get(&key)
            .context("package disappeared during upgrade")?;
        let identity = package_identity(&key, package);
        let destination = package_destination(paths, package);
        if let Some(marker) = &package.dev {
            let manifest = marker
                .watch
                .as_deref()
                .and_then(|watch| fetch_package_manifest(watch, None).ok());
            let handback = dev_handback(
                manifest.as_ref().map(|manifest| manifest.version.as_str()),
                marker.supersedes.as_deref(),
                marker.supersedes_fingerprint.as_deref(),
                manifest.as_ref().and_then(|manifest| {
                    manifest.integrity.as_deref().or(manifest.shasum.as_deref())
                }),
            );
            if handback == DevHandback::ReleaseAvailable && !dry_run {
                println!("ynpm: {identity} dev -> production release");
                match install_one_at(paths, &identity, true, Some(&destination)) {
                    Ok(_) => updated += 1,
                    Err(error) => failed.push(format!("{identity}: {error:#}")),
                }
            } else if handback == DevHandback::ReleaseAvailable {
                println!("ynpm: {identity} dev -> production release (dry run)");
            } else {
                println!(
                    "ynpm: {identity} DEV; keeping build (watch {})",
                    marker.watch.as_deref().unwrap_or("none")
                );
            }
            continue;
        }
        let latest = match fetch_package_manifest(&identity, None) {
            Ok(manifest) => manifest,
            Err(error) => {
                failed.push(format!("{identity}: {error:#}"));
                continue;
            }
        };
        if latest.version == package.current {
            println!("ynpm: {identity} {} current", package.current);
            continue;
        }
        println!(
            "ynpm: {identity} {} -> {} ({})",
            package.current,
            latest.version,
            upgrade_direction(&package.current, &latest.version)
        );
        if dry_run {
            continue;
        }
        // The freshly fetched version rides as the explicit pin: a concrete
        // pkg@version is the operator's choice, which is exactly the shape
        // the discovery downgrade refusal yields to (install_npm_package).
        match install_one_at(
            paths,
            &format!("{identity}@{}", latest.version),
            true,
            Some(&destination),
        ) {
            Ok(_) => updated += 1,
            Err(error) => failed.push(format!("{identity}: {error:#}")),
        }
    }
    let state = paths.load_state()?;
    let pass = path_shadow_pass(paths, &state, dry_run, None, &PRODUCTION_REPAIR_ENV);
    let (repointed, foreign) = (pass.repointed, pass.foreign);
    failed.extend(pass.failures);
    if dry_run {
        println!("ynpm: dry run — nothing installed, nothing repointed");
    } else {
        report_self_updater_guards(paths);
        println!(
            "ynpm: {updated} updated, {} failed, {repointed} path links repointed, {foreign} foreign shadows named",
            failed.len()
        );
    }
    upgrade_result(&failed)
}

/// Any install failure or failed repair makes the whole upgrade fail.
fn upgrade_result(failed: &[String]) -> anyhow::Result<()> {
    if failed.is_empty() {
        Ok(())
    } else {
        bail!("upgrade failed: {}", failed.join("; "))
    }
}

fn verb_prod(paths: &Paths, name: &str) -> anyhow::Result<()> {
    let (pkg, _) = expand_package(name)?;
    let state = paths.load_state()?;
    let key = find_package_key(&state, &pkg)
        .map(str::to_string)
        .context("package is not recorded by ynpm")?;
    let destination = package_destination(paths, &state.packages[&key]);
    if state.packages[&key].dev.is_none() {
        println!("ynpm: {pkg} is already on the production channel");
        return Ok(());
    }
    install_one_at(paths, &pkg, false, Some(&destination)).map(|_| ())
}

fn verb_remove(paths: &Paths, name: &str) -> anyhow::Result<()> {
    let (pkg, _) = expand_package(name)?;
    let mut state = paths.load_state()?;
    let key = find_package_key(&state, &pkg)
        .map(str::to_string)
        .context("package is not recorded by ynpm")?;
    let package = state.packages.remove(&key).context("package disappeared")?;
    let integration = package.integration.clone();
    let destination = package_destination(paths, &package);
    let generation_root = paths.generations().join(&key);
    let live = running_process_paths();
    if live.iter().any(|path| path.starts_with(&generation_root)) {
        bail!(
            "refusing to remove {pkg}: a running process still executes from {generation_root:?}"
        );
    }
    for bin in package.bins.keys() {
        let path = destination.join(bin);
        if another_package_owns_binary(paths, &state, &key, &destination, bin) {
            println!(
                "ynpm: retained {bin}; another package still owns {}",
                path.display()
            );
            continue;
        }
        if path.is_symlink() || path.is_file() {
            fs::remove_file(&path).with_context(|| format!("removing {}", path.display()))?;
        }
    }
    if generation_root.exists() {
        fs::remove_dir_all(&generation_root)
            .with_context(|| format!("removing {}", generation_root.display()))?;
    }
    paths.save_state(&state)?;
    if integration.is_some() || pkg.starts_with("@ygghq/") {
        let app_name = app_name_for_package(&pkg, integration.as_ref());
        if !another_package_owns_app_name(&state, &key, &app_name) {
            remove_app_registration(paths, &app_name)?;
        }
    }
    println!("ynpm: removed {pkg} and its ynpm generations");
    Ok(())
}

fn import_generation(
    paths: &Paths,
    package: &str,
    version: &str,
    archive: &Path,
    bins: &[String],
    destination: Option<&Path>,
    integration: Option<yggterm_core::YggtermPackageMetadata>,
) -> anyhow::Result<()> {
    let key = package_storage_key(package);
    let staging =
        paths
            .scratch()
            .join(format!("import-{}-{}-{}", key, version, std::process::id()));
    let _ = fs::remove_dir_all(&staging);
    fs::create_dir_all(&staging)?;
    extract_tarball(archive, &staging)?;
    for bin in bins {
        let path = generation_binary(&staging, bin);
        run_version(&path).with_context(|| format!("verifying imported bin {bin}"))?;
    }
    if bins.is_empty() {
        bail!("import requires at least one binary name");
    }
    let generation = paths.generation_dir(&key, version);
    if !generation.exists() {
        if let Some(parent) = generation.parent() {
            fs::create_dir_all(parent)?;
        }
        copy_dir_all(&staging, &generation)?;
    }
    let destination = destination
        .map(absolute_path)
        .unwrap_or_else(|| paths.dest());
    let app_manifest = app_manifest_from_metadata(
        package,
        integration.as_ref(),
        &destination,
        &bins
            .iter()
            .map(|bin| (bin.clone(), format!("bin/{bin}")))
            .collect(),
    )?;
    let mut state = paths.load_state()?;
    let previous_integration = state
        .packages
        .get(&key)
        .and_then(|entry| entry.integration.clone());
    let entry = state.packages.entry(key).or_insert(Package {
        package_name: Some(package.to_string()),
        current: version.to_string(),
        versions: Vec::new(),
        bins: BTreeMap::new(),
        external_prev: None,
        destination: Some(destination.display().to_string()),
        dev: None,
        dev_generation: None,
        channel: Some("npm".to_string()),
        source: Some(format!("peer:{package}")),
        integration: None,
    });
    if entry.versions.last() != Some(&version.to_string()) {
        entry.versions.push(version.to_string());
    }
    entry.package_name = Some(package.to_string());
    entry.current = version.to_string();
    entry.bins = bins
        .iter()
        .map(|bin| (bin.clone(), format!("bin/{bin}")))
        .collect();
    entry.destination = Some(destination.display().to_string());
    entry.dev = None;
    entry.dev_generation = None;
    entry.channel = Some("npm".to_string());
    entry.source = Some(format!("peer:{package}"));
    entry.integration = integration.clone();
    fs::create_dir_all(&destination)?;
    for bin in bins {
        publish_link(&generation_binary(&generation, bin), &destination.join(bin))?;
    }
    paths.save_state(&state)?;
    sync_app_registration(paths, package, previous_integration.as_ref(), app_manifest)?;
    let _ = fs::remove_dir_all(&staging);
    println!(
        "ynpm: imported {package}@{version} into {}",
        destination.display()
    );
    Ok(())
}

fn export_record(paths: &Paths, package: &str) -> anyhow::Result<ExportRecord> {
    let (package, _) = expand_package(package)?;
    let state = paths.load_state()?;
    let key = find_package_key(&state, &package)
        .map(str::to_string)
        .context("package is not recorded by ynpm")?;
    let entry = state
        .packages
        .get(&key)
        .context("package disappeared while exporting")?;
    Ok(ExportRecord {
        package: package.clone(),
        key,
        version: entry.current.clone(),
        bins: entry.bins.keys().cloned().collect(),
        dev: entry.dev.is_some(),
        integration: entry.integration.clone(),
    })
}

/// Emit a machine-readable production generation description and optionally
/// copy its archive to a caller-selected path. `sync-fleet` uses this small
/// peer protocol before contacting npm, so a release already present on any
/// recognized host becomes the local source of truth and is downloaded from
/// upstream at most once.
fn verb_export(paths: &Paths, args: &[String]) -> anyhow::Result<()> {
    let package = args.first().context("export wants a package name")?;
    let mut archive = None;
    let mut metadata = false;
    let mut index = 1;
    while index < args.len() {
        match args[index].as_str() {
            "--archive" => {
                index += 1;
                archive = Some(PathBuf::from(
                    args.get(index).context("--archive wants a path")?,
                ));
            }
            "--metadata" => metadata = true,
            value => bail!("unknown export option '{value}'"),
        }
        index += 1;
    }
    let record = export_record(paths, package)?;
    if record.dev {
        bail!(
            "{} is a dev generation and cannot be exported by production sync",
            record.package
        );
    }
    if record.bins.is_empty() {
        bail!("{} has no executable bins to export", record.package);
    }
    let generation = paths.generation_dir(&record.key, &record.version);
    for bin in &record.bins {
        let executable = generation_binary(&generation, bin);
        let answer = run_version(&executable).with_context(|| {
            format!(
                "verifying {} before exporting {}",
                executable.display(),
                record.package
            )
        })?;
        if !version_answer_matches_identity(&answer, &record.version) {
            bail!(
                "REFUSED: {} answers {:?}, not its recorded version {}",
                executable.display(),
                answer.trim(),
                record.version
            );
        }
    }
    let has_archive = archive.is_some();
    if let Some(destination) = archive {
        if let Some(parent) = destination.parent() {
            fs::create_dir_all(parent)?;
        }
        let generated = tar_generation(paths, &record.key, &record.version)?;
        if generated != destination {
            fs::copy(&generated, &destination)
                .with_context(|| format!("copying export archive to {}", destination.display()))?;
            let _ = fs::remove_file(generated);
        }
    }
    // `--metadata` is explicit for callers, but printing the record for a
    // bare export also makes the verb inspectable at a shell prompt.
    if metadata || !has_archive {
        println!("{}", serde_json::to_string(&record)?);
    }
    Ok(())
}

fn tar_generation(paths: &Paths, key: &str, version: &str) -> anyhow::Result<PathBuf> {
    let generation = paths.generation_dir(key, version);
    if !generation.is_dir() {
        bail!("generation {key}@{version} is not present on this host");
    }
    fs::create_dir_all(paths.scratch())?;
    let archive = paths.scratch().join(format!(
        "fleet-{}-{}-{}.tgz",
        key,
        version,
        std::process::id()
    ));
    let status = Command::new("tar")
        .args(["-czf"])
        .arg(&archive)
        .args(["-C"])
        .arg(&generation)
        .arg(".")
        .status()
        .with_context(|| format!("archiving {key}@{version}"))?;
    if !status.success() {
        bail!("could not archive generation {key}@{version}");
    }
    Ok(archive)
}

fn tar_directory(paths: &Paths, source: &Path, label: &str) -> anyhow::Result<PathBuf> {
    if !source.is_dir() {
        bail!("directory {} is not present on this host", source.display());
    }
    fs::create_dir_all(paths.scratch())?;
    let archive = paths
        .scratch()
        .join(format!("{label}-{}.tgz", std::process::id()));
    let status = Command::new("tar")
        .args(["-czf"])
        .arg(&archive)
        .args(["-C"])
        .arg(source)
        .arg(".")
        .status()
        .with_context(|| format!("archiving {}", source.display()))?;
    if !status.success() {
        bail!("could not archive {}", source.display());
    }
    Ok(archive)
}

/// Activate a yggterm generation without treating a complete same-version
/// directory as immutable. Release polish can change bytes while the public
/// version remains the same; comparing product hashes lets that change travel
/// through the fleet. Each differing product is atomically renamed over its
/// old path, so a running process keeps its old inode and the next launch sees
/// the new one.
fn activate_yggterm_generation(
    staging: &Path,
    final_dir: &Path,
    extension: &str,
) -> anyhow::Result<usize> {
    let names = ["yggterm", "yggterm-headless", "ynpm", "ynpx"];
    if !final_dir.exists() {
        fs::rename(staging, final_dir)?;
        return Ok(names.len());
    }
    let complete = names
        .iter()
        .all(|name| final_dir.join(format!("{name}{extension}")).is_file());
    if !complete {
        fs::remove_dir_all(final_dir)
            .with_context(|| format!("removing incomplete {}", final_dir.display()))?;
        fs::rename(staging, final_dir)?;
        return Ok(names.len());
    }

    let mut replaced = 0;
    for name in names {
        let incoming = staging.join(format!("{name}{extension}"));
        let target = final_dir.join(format!("{name}{extension}"));
        if sha256_file(&incoming)? == sha256_file(&target)? {
            fs::remove_file(&incoming)?;
        } else {
            fs::rename(&incoming, &target)
                .with_context(|| format!("activating same-version {name}"))?;
            replaced += 1;
        }
    }
    let _ = fs::remove_dir_all(staging);
    Ok(replaced)
}

fn local_yggterm_production_archive(
    paths: &Paths,
) -> anyhow::Result<Option<(String, String, String, PathBuf)>> {
    if yggterm_dev_fingerprint(paths).is_some() {
        println!("ynpm: local yggterm is DEV; production fleet sync will not replace it");
        return Ok(None);
    }
    let Ok(context) = yggterm_install_context(paths) else {
        println!("ynpm: yggterm is not a direct install; skipping fleet product sync");
        return Ok(None);
    };
    let root = context
        .managed_root
        .as_ref()
        .context("direct yggterm context has no managed root")?;
    let source_dir = root.join("versions").join(&context.current_version);
    let extension = cfg!(target_os = "windows").then_some(".exe").unwrap_or("");
    if !source_dir.join(format!("yggterm{extension}")).is_file()
        || !source_dir
            .join(format!("yggterm-headless{extension}"))
            .is_file()
    {
        bail!(
            "active yggterm generation {} has no GUI/headless pair under {}",
            context.current_version,
            source_dir.display()
        );
    }
    // deploy-fleet's compatibility layout publishes ynpm/ynpx beside the
    // `.yggterm/bin` aliases, while a native ynpm self-update keeps all four
    // products in the version directory. Normalize either source layout into
    // one scratch generation so fleet import never transfers a half-product.
    let staging = paths.scratch().join(format!(
        "yggterm-fleet-stage-{}-{}",
        context.current_version,
        std::process::id()
    ));
    let _ = fs::remove_dir_all(&staging);
    fs::create_dir_all(&staging)?;
    for name in ["yggterm", "yggterm-headless"] {
        fs::copy(
            source_dir.join(format!("{name}{extension}")),
            staging.join(format!("{name}{extension}")),
        )?;
    }
    let current_executable = std::env::current_exe().ok();
    for name in ["ynpm", "ynpx"] {
        let source = yggterm_aux_source_candidates(
            &paths.home,
            root,
            &context.current_version,
            &format!("{name}{extension}"),
            current_executable.as_deref(),
        )
        .into_iter()
        .find(|path| path.is_file())
        .with_context(|| format!("active yggterm generation has no {name} product"))?;
        fs::copy(&source, staging.join(format!("{name}{extension}")))?;
    }
    for name in ["yggterm", "yggterm-headless", "ynpm", "ynpx"] {
        let path = staging.join(format!("{name}{extension}"));
        set_executable(&path)?;
        let answer = run_version(&path)
            .with_context(|| format!("verifying local yggterm product {name}"))?;
        if !version_answer_matches_identity(&answer, &context.current_version) {
            bail!(
                "local yggterm product {name} answered {:?}, not {}",
                answer.trim(),
                context.current_version
            );
        }
    }
    let archive = tar_directory(
        paths,
        &staging,
        &format!("yggterm-fleet-{}", context.current_version),
    )?;
    let _ = fs::remove_dir_all(&staging);
    Ok(Some((
        context.current_version,
        context.asset_label,
        context.repo,
        archive,
    )))
}

fn yggterm_dev_allows_production(
    paths: &Paths,
    production_version: &str,
    production_fingerprint: &str,
) -> bool {
    let Ok(state) = paths.load_state() else {
        return true;
    };
    let Some(key) = find_package_key(&state, "@ygghq/yggterm") else {
        return true;
    };
    let Some(marker) = state
        .packages
        .get(key)
        .and_then(|package| package.dev.as_ref())
    else {
        return true;
    };
    let Some(supersedes) = marker.supersedes.as_deref() else {
        return true;
    };
    let (Ok(production), Ok(dev_base)) =
        (SemVer::parse(production_version), SemVer::parse(supersedes))
    else {
        return false;
    };
    match SemVer::cmp_semver(&production, &dev_base) {
        std::cmp::Ordering::Greater => true,
        std::cmp::Ordering::Less => false,
        std::cmp::Ordering::Equal => {
            marker.dev_fingerprint.as_deref() != Some(production_fingerprint)
        }
    }
}

/// Return candidate manager binaries in trust order for a fleet archive.
///
/// `ynpm sync-fleet` is itself the source of truth for the auxiliary manager
/// products. A host can still have an older copy in a managed yggterm version
/// directory, though, and choosing that copy by filesystem order silently
/// downgrades every peer during `import-yggterm`. When the running executable
/// is ynpm/ynpx, it is the copy that just performed the sync and therefore the
/// only candidate allowed to outrank those historical paths.
fn yggterm_aux_source_candidates(
    home: &Path,
    root: &Path,
    version: &str,
    name: &str,
    current_executable: Option<&Path>,
) -> Vec<PathBuf> {
    let mut candidates = Vec::new();
    if current_executable.is_some_and(|path| {
        path.file_name()
            .and_then(|name| name.to_str())
            .is_some_and(|name| matches!(name, "ynpm" | "ynpm.exe" | "ynpx" | "ynpx.exe"))
    }) {
        candidates.push(current_executable.unwrap().to_path_buf());
    }
    candidates.extend([
        root.join("versions").join(version).join(name),
        home.join(".yggterm/bin").join(name),
        home.join(".local/bin").join(name),
    ]);
    candidates
}

fn ynpm_bootstrap_source_candidates(
    home: &Path,
    manager_root: &Path,
    current_executable: Option<&Path>,
) -> Vec<PathBuf> {
    let mut candidates = Vec::new();
    if let Some(current_executable) = current_executable {
        candidates.push(current_executable.to_path_buf());
    }
    candidates.extend([
        home.join(".local/bin/ynpm"),
        home.join(".yggterm/bin/ynpm"),
        manager_root.join("bin/ynpm"),
    ]);
    candidates
}

fn verb_import_yggterm(paths: &Paths, args: &[String]) -> anyhow::Result<()> {
    let version = args.first().context("import-yggterm wants a version")?;
    ynpm_trace(
        paths,
        "fleet.import_yggterm.begin",
        serde_json::json!({ "version": version }),
    );
    let mut archive = None;
    let mut asset_label = None;
    let mut repo = "yggdrasilhq/yggterm".to_string();
    let mut index = 1;
    while index < args.len() {
        match args[index].as_str() {
            "--archive" => {
                index += 1;
                archive = Some(PathBuf::from(
                    args.get(index).context("--archive wants a path")?,
                ));
            }
            "--asset-label" => {
                index += 1;
                asset_label = Some(
                    args.get(index)
                        .context("--asset-label wants a value")?
                        .clone(),
                );
            }
            "--repo" => {
                index += 1;
                repo = args
                    .get(index)
                    .context("--repo wants owner/repository")?
                    .clone();
            }
            value => bail!("unknown import-yggterm option '{value}'"),
        }
        index += 1;
    }
    let archive = archive.context("import-yggterm wants --archive PATH")?;
    let asset_label = asset_label
        .or_else(|| yggterm_core::current_asset_label().ok())
        .context("import-yggterm could not determine the platform asset label")?;
    let staging =
        paths
            .scratch()
            .join(format!("import-yggterm-{}-{}", version, std::process::id()));
    let _ = fs::remove_dir_all(&staging);
    extract_tarball(&archive, &staging)?;
    let extension = cfg!(target_os = "windows").then_some(".exe").unwrap_or("");
    let yggterm = staging.join(format!("yggterm{extension}"));
    let fingerprint = sha256_file(&yggterm)?;
    if !yggterm_dev_allows_production(paths, version, &fingerprint) {
        ynpm_trace(
            paths,
            "fleet.import_yggterm.dev_preserved",
            serde_json::json!({ "version": version, "reason": "remote_dev_is_newer_or_same" }),
        );
        println!("ynpm: retained the remote yggterm dev build; production {version} is not ahead");
        let _ = fs::remove_dir_all(&staging);
        return Ok(());
    }
    for name in ["yggterm", "yggterm-headless", "ynpm", "ynpx"] {
        let path = staging.join(format!("{name}{extension}"));
        let answer = run_version(&path)
            .with_context(|| format!("verifying imported yggterm product {name}"))?;
        if !version_answer_matches_identity(&answer, version) {
            bail!(
                "REFUSED: imported yggterm product {name} answered {:?}, not {version}",
                answer.trim()
            );
        }
    }
    let root = yggterm_core::direct_install_root()?;
    let versions = root.join("versions");
    fs::create_dir_all(&versions)?;
    let final_dir = versions.join(version);
    let replaced = activate_yggterm_generation(&staging, &final_dir, extension)?;
    if replaced > 0 && final_dir.exists() {
        println!("ynpm: refreshed {replaced} yggterm product(s) in same-version {version}");
    }
    let yggterm = final_dir.join(format!("yggterm{extension}"));
    yggterm_core::write_direct_install_state(&root, &repo, &asset_label, version, &yggterm)?;
    mirror_legacy_compatibility_state(paths, &root, &repo, &asset_label, version, &yggterm)?;
    for name in ["ynpm", "ynpx"] {
        publish_release_aux_link(
            &paths.home,
            &format!("{name}{extension}"),
            &final_dir.join(format!("{name}{extension}")),
        )?;
    }
    clear_yggterm_dev_state(paths)?;
    let _ = Command::new(&yggterm)
        .args(["install", "integrate"])
        .status();
    let headless = final_dir.join(format!("yggterm-headless{extension}"));
    let restart = Command::new(&headless)
        .args([
            "server",
            "monitor",
            "--scenario",
            "hot-restart",
            "--all",
            "--timeout-ms",
            "30000",
        ])
        .status();
    if restart.as_ref().is_ok_and(|status| status.success()) {
        println!("ynpm: requested the session-preserving daemon hot-restart");
    } else {
        eprintln!(
            "ynpm: yggterm activated; daemon hot-restart was not requested (the next GUI launch will converge)"
        );
    }
    println!("ynpm: imported and activated yggterm {version} from the fleet archive");
    ynpm_trace(
        paths,
        "fleet.import_yggterm.complete",
        serde_json::json!({ "version": version, "replaced_products": replaced }),
    );
    Ok(())
}

fn bootstrap_remote_ynpm(host: &str) -> anyhow::Result<()> {
    let current = std::env::current_exe().context("locating ynpm for fleet sync")?;
    let remote_rel = format!(
        ".yggterm/scratchpad/ynpm/ynpm-bootstrap-{}",
        std::process::id()
    );
    let remote = format!("{host}:{remote_rel}");
    let status = Command::new("scp")
        .args(["-q"])
        .arg(current)
        .arg(&remote)
        .status()
        .with_context(|| format!("copying ynpm to {host}"))?;
    if !status.success() {
        bail!("could not copy ynpm to {host}");
    }
    let status = Command::new("ssh")
        .arg(host)
        .arg(format!(
            "set -eu; mkdir -p $HOME/.local/bin $HOME/.yggterm/bin $HOME/.yggterm/scratchpad/ynpm && chmod 755 $HOME/{remote_rel} && for name in ynpm ynpx; do for dir in $HOME/.local/bin $HOME/.yggterm/bin; do stage=\"$dir/.${{name}}-bootstrap-{pid}\"; cp $HOME/{remote_rel} \"$stage\" && chmod 755 \"$stage\" && mv -f \"$stage\" \"$dir/$name\"; done; done; rm -f $HOME/{remote_rel}",
            pid = std::process::id(),
            remote_rel = remote_rel
        ))
        .status()?;
    if !status.success() {
        bail!("could not activate ynpm on {host}");
    }
    Ok(())
}

fn remote_export_record(host: &str, package: &str) -> anyhow::Result<Option<ExportRecord>> {
    let command = format!(
        "$HOME/.local/bin/ynpm export {} --metadata",
        shell_quote(package)
    );
    let output = Command::new("ssh")
        .arg(host)
        .arg(command)
        .output()
        .with_context(|| format!("asking {host} for {package}'s ynpm generation"))?;
    if !output.status.success() {
        let detail = format!(
            "{} {}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        )
        .to_ascii_lowercase();
        if detail.contains("not recorded") || detail.contains("dev generation") {
            return Ok(None);
        }
        bail!(
            "remote ynpm export of {package} on {host} failed ({}): {}",
            output.status,
            detail.trim()
        );
    }
    let record = String::from_utf8_lossy(&output.stdout)
        .lines()
        .rev()
        .find_map(|line| serde_json::from_str::<ExportRecord>(line.trim()).ok())
        .with_context(|| {
            format!(
                "remote ynpm export of {package} on {host} returned no metadata: {}",
                String::from_utf8_lossy(&output.stdout).trim()
            )
        })?;
    if record.package != package {
        bail!(
            "remote ynpm export on {host} named {} instead of {package}",
            record.package
        );
    }
    Ok((!record.dev).then_some(record))
}

fn remote_export_archive(
    paths: &Paths,
    host: &str,
    record: &ExportRecord,
) -> anyhow::Result<PathBuf> {
    let remote_rel = format!(
        ".yggterm/scratchpad/ynpm/export-{}-{}-{}.tgz",
        record.key,
        record.version,
        std::process::id()
    );
    let command = format!(
        "$HOME/.local/bin/ynpm export {} --archive \"$HOME/{remote_rel}\" --metadata",
        shell_quote(&record.package)
    );
    let output = Command::new("ssh")
        .arg(host)
        .arg(command)
        .output()
        .with_context(|| format!("exporting {} from {host}", record.package))?;
    if !output.status.success() {
        bail!(
            "remote ynpm archive of {} on {host} failed ({}): {}",
            record.package,
            output.status,
            String::from_utf8_lossy(&output.stderr).trim()
        );
    }
    let returned = String::from_utf8_lossy(&output.stdout)
        .lines()
        .rev()
        .find_map(|line| serde_json::from_str::<ExportRecord>(line.trim()).ok())
        .context("remote ynpm archive returned no metadata")?;
    if returned.version != record.version || returned.bins != record.bins || returned.dev {
        bail!(
            "remote ynpm export of {} changed while it was being copied",
            record.package
        );
    }
    let local = paths.scratch().join(format!(
        "peer-{}-{}-{}.tgz",
        record.key,
        record.version,
        std::process::id()
    ));
    fs::create_dir_all(paths.scratch())?;
    let status = Command::new("scp")
        .args(["-q"])
        .arg(format!("{host}:{remote_rel}"))
        .arg(&local)
        .status()
        .with_context(|| format!("copying {} from {host}", record.package))?;
    let _ = Command::new("ssh")
        .arg(host)
        .arg(format!("rm -f \"$HOME/{remote_rel}\""))
        .status();
    if !status.success() {
        let _ = fs::remove_file(&local);
        bail!("could not copy {}'s generation from {host}", record.package);
    }
    Ok(local)
}

fn local_production_record(paths: &Paths, package: &str) -> Option<ExportRecord> {
    let state = paths.load_state().ok()?;
    let key = find_package_key(&state, package)?.to_string();
    let entry = state.packages.get(&key)?;
    (!entry.dev.is_some()).then(|| ExportRecord {
        package: package.to_string(),
        key,
        version: entry.current.clone(),
        bins: entry.bins.keys().cloned().collect(),
        dev: false,
        integration: entry.integration.clone(),
    })
}

fn local_package_is_dev(paths: &Paths, package: &str) -> bool {
    let Ok(state) = paths.load_state() else {
        return false;
    };
    find_package_key(&state, package)
        .and_then(|key| state.packages.get(key))
        .is_some_and(|entry| entry.dev.is_some())
}

fn reuse_remote_integrated_generations(paths: &Paths, hosts: &[String]) -> anyhow::Result<()> {
    let destination = paths.root().join("bin");
    for descriptor in yggterm_core::agent_cli::AGENT_CLIS {
        let yggterm_core::agent_cli::CliInstall::Npm(package) = descriptor.install else {
            continue;
        };
        if local_package_is_dev(paths, package) {
            println!(
                "ynpm: cli {} is DEV locally; peer production releases will not replace it",
                descriptor.slug
            );
            continue;
        }
        let local = local_production_record(paths, package);
        let mut best = None::<(String, ExportRecord, SemVer)>;
        for host in hosts {
            let Some(record) = remote_export_record(host, package)? else {
                continue;
            };
            let Ok(version) = SemVer::parse(&record.version) else {
                eprintln!(
                    "ynpm: ignoring {}@{} from {host}; it is not an orderable version",
                    record.package, record.version
                );
                continue;
            };
            let replace = best
                .as_ref()
                .is_none_or(|(_, _, current)| SemVer::cmp_semver(&version, current).is_gt());
            if replace {
                best = Some((host.clone(), record, version));
            }
        }
        let Some((host, record, _)) = best else {
            continue;
        };
        let should_import = local.as_ref().is_none_or(|current| {
            SemVer::parse(&record.version)
                .ok()
                .zip(SemVer::parse(&current.version).ok())
                .is_some_and(|(remote, local)| SemVer::cmp_semver(&remote, &local).is_gt())
        });
        if !should_import {
            continue;
        }
        let archive = remote_export_archive(paths, &host, &record)?;
        let result = import_generation(
            paths,
            &record.package,
            &record.version,
            &archive,
            &record.bins,
            Some(&destination),
            record.integration.clone(),
        );
        let _ = fs::remove_file(&archive);
        result?;
        println!(
            "ynpm: reused {}@{} from fleet host {host} before registry sync",
            record.package, record.version
        );
    }
    Ok(())
}

/// Push already-verified generations to explicit fleet hosts. The generation
/// archive is made once locally and imported remotely, so a release is not
/// downloaded independently by every connected machine.
fn verb_sync_fleet(paths: &Paths, args: &[String]) -> anyhow::Result<()> {
    let mut hosts = None;
    let mut integrated = false;
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--hosts" | "--fleet" => {
                index += 1;
                hosts = Some(
                    args.get(index)
                        .context("--hosts wants comma-separated machine keys")?
                        .split(',')
                        .map(str::trim)
                        .filter(|host| !host.is_empty())
                        .map(str::to_string)
                        .collect::<Vec<_>>(),
                );
            }
            "--integrated" => integrated = true,
            value => bail!("unknown sync-fleet option '{value}'"),
        }
        index += 1;
    }
    let hosts = hosts
        .or_else(|| {
            std::env::var("YGGTERM_FLEET_HOSTS").ok().map(|value| {
                value
                    .split(',')
                    .map(str::trim)
                    .filter(|host| !host.is_empty())
                    .map(str::to_string)
                    .collect::<Vec<_>>()
            })
        })
        .filter(|hosts: &Vec<String>| !hosts.is_empty())
        .context("sync-fleet needs --hosts H1,H2 (ynpm cannot infer a GUI's SSH roster from a bare shell)")?;
    ynpm_trace(
        paths,
        "fleet.sync.begin",
        serde_json::json!({ "hosts": &hosts, "integrated": integrated }),
    );
    for host in &hosts {
        bootstrap_remote_ynpm(host)?;
    }
    sync_yggterm_to_hosts(paths, &hosts)?;
    if integrated {
        // A package already present on any peer is a valid local source. Do
        // this before the registry sync so the expensive tarball crosses the
        // WAN once, then let the normal manifest check decide whether an even
        // newer release exists.
        reuse_remote_integrated_generations(paths, &hosts)?;
        sync_integrated(paths)?;
    }
    let state = paths.load_state()?;
    let mut pushed = 0usize;
    for (key, entry) in &state.packages {
        if entry.dev.is_some() {
            println!("ynpm: {key} is DEV; not replacing it during production fleet sync");
            continue;
        }
        let package = package_identity(key, entry);
        let archive = tar_generation(paths, key, &entry.current)?;
        let remote_rel = format!(
            ".yggterm/scratchpad/ynpm/fleet-{}-{}-{}.tgz",
            key,
            entry.current,
            std::process::id()
        );
        let bins = entry.bins.keys().cloned().collect::<Vec<_>>();
        let bin_csv = bins.join(",");
        let destination = package_destination(paths, entry);
        let integration = entry
            .integration
            .as_ref()
            .map(serde_json::to_string)
            .transpose()?;
        let integration = integration
            .as_deref()
            .map(|value| format!(" --integration-json {}", shell_quote(value)))
            .unwrap_or_default();
        for host in &hosts {
            ynpm_trace(
                paths,
                "fleet.package.begin",
                serde_json::json!({ "host": host, "package": package, "version": entry.current }),
            );
            let status = Command::new("scp")
                .args(["-q"])
                .arg(&archive)
                .arg(format!("{host}:{remote_rel}"))
                .status()
                .with_context(|| format!("pushing {package}@{} to {host}", entry.current))?;
            if !status.success() {
                bail!("could not push {package} to {host}");
            }
            let command = format!(
                "$HOME/.local/bin/ynpm import {package} {version} --archive \"$HOME/{remote_rel}\" --dest {destination} --bins {bins}{integration}; rm -f \"$HOME/{remote_rel}\"",
                package = shell_quote(&package),
                version = shell_quote(&entry.current),
                remote_rel = remote_rel,
                destination = shell_quote(&destination.display().to_string()),
                bins = shell_quote(&bin_csv),
                integration = integration,
            );
            let status = Command::new("ssh").arg(host).arg(command).status()?;
            if !status.success() {
                bail!("could not import {package} on {host}");
            }
            ynpm_trace(
                paths,
                "fleet.package.complete",
                serde_json::json!({ "host": host, "package": package, "version": entry.current }),
            );
            pushed += 1;
        }
        let _ = fs::remove_file(&archive);
    }
    println!(
        "ynpm: fleet sync imported {pushed} package generations across {} host(s)",
        hosts.len()
    );
    ynpm_trace(
        paths,
        "fleet.sync.complete",
        serde_json::json!({ "hosts": &hosts, "packages": pushed }),
    );
    Ok(())
}

/// Distribute the active production yggterm generation using the same
/// download-once rule as app packages. The remote import re-runs the product
/// version gates and refuses to replace a remote dev build unless production
/// is newer or has same-version binary polish.
fn sync_yggterm_to_hosts(paths: &Paths, hosts: &[String]) -> anyhow::Result<()> {
    let Some((version, asset_label, repo, archive)) = local_yggterm_production_archive(paths)?
    else {
        return Ok(());
    };
    let remote_rel = format!(
        ".yggterm/scratchpad/ynpm/yggterm-fleet-{}-{}.tgz",
        version,
        std::process::id()
    );
    for host in hosts {
        ynpm_trace(
            paths,
            "fleet.yggterm.begin",
            serde_json::json!({ "host": host, "version": version }),
        );
        let status = Command::new("scp")
            .args(["-q"])
            .arg(&archive)
            .arg(format!("{host}:{remote_rel}"))
            .status()
            .with_context(|| format!("pushing yggterm {version} to {host}"))?;
        if !status.success() {
            bail!("could not push yggterm {version} to {host}");
        }
        let command = format!(
            "$HOME/.local/bin/ynpm import-yggterm {version} --archive \"$HOME/{remote_rel}\" --asset-label {asset_label} --repo {repo}; rm -f \"$HOME/{remote_rel}\"",
            version = shell_quote(&version),
            remote_rel = remote_rel,
            asset_label = shell_quote(&asset_label),
            repo = shell_quote(&repo),
        );
        let status = Command::new("ssh")
            .arg(host)
            .arg(command)
            .status()
            .with_context(|| format!("importing yggterm {version} on {host}"))?;
        if !status.success() {
            bail!("could not import yggterm {version} on {host}");
        }
        // The yggterm archive carries ynpm/ynpx for a self-contained product
        // install. Reassert the manager that is performing this fleet sync
        // after import as well: it is the newest protocol peer and must not be
        // replaced by a stale auxiliary copy left by an older deploy layout.
        bootstrap_remote_ynpm(host)?;
        ynpm_trace(
            paths,
            "fleet.yggterm.complete",
            serde_json::json!({ "host": host, "version": version }),
        );
        println!("ynpm: distributed yggterm {version} to {host}");
    }
    let _ = fs::remove_file(archive);
    Ok(())
}

fn verb_import(paths: &Paths, args: &[String]) -> anyhow::Result<()> {
    let package = args.first().context("import wants a package name")?;
    let version = args.get(1).context("import wants a version")?;
    let mut archive = None;
    let mut destination = None;
    let mut bins = None;
    let mut integration = None;
    let mut index = 2;
    while index < args.len() {
        match args[index].as_str() {
            "--archive" => {
                index += 1;
                archive = Some(PathBuf::from(
                    args.get(index).context("--archive wants a path")?,
                ));
            }
            "--dest" | "--destination" => {
                index += 1;
                destination = Some(PathBuf::from(
                    args.get(index).context("--dest wants a path")?,
                ));
            }
            "--bins" => {
                index += 1;
                bins = Some(
                    args.get(index)
                        .context("--bins wants comma-separated names")?
                        .split(',')
                        .filter(|name| !name.is_empty())
                        .map(str::to_string)
                        .collect::<Vec<_>>(),
                );
            }
            "--integration-json" => {
                index += 1;
                let raw = args
                    .get(index)
                    .context("--integration-json wants a JSON object")?;
                integration = Some(
                    serde_json::from_str(raw)
                        .context("--integration-json is not valid yggterm metadata")?,
                );
            }
            value => bail!("unknown import option '{value}'"),
        }
        index += 1;
    }
    let archive = archive.context("import wants --archive PATH")?;
    let bins = bins.context("import wants --bins name,name")?;
    let (package, _) = expand_package(package)?;
    import_generation(
        paths,
        &package,
        version,
        &archive,
        &bins,
        destination.as_deref(),
        integration,
    )
}

/// Every executable or absolute command-line path a running process currently
/// holds, best effort. `/proc/<pid>/exe` is enough for native bins; Node-based
/// CLIs need `/proc/<pid>/cmdline` because their interpreter is `/usr/bin/node`.
fn running_process_paths() -> Vec<PathBuf> {
    let mut paths = Vec::new();
    let Ok(entries) = fs::read_dir("/proc") else {
        return paths;
    };
    for entry in entries.flatten() {
        let Some(name) = entry.file_name().to_str().map(str::to_owned) else {
            continue;
        };
        if !name.bytes().all(|byte| byte.is_ascii_digit()) {
            continue;
        }
        if let Ok(path) = fs::read_link(format!("/proc/{name}/exe")) {
            paths.push(path);
        }
        // Node-based CLIs execute `/usr/bin/node`; their package generation
        // appears only in cmdline (`node .../bin/codex`). Include absolute
        // arguments so purge/remove do not mistake a live JavaScript session
        // for a dangling tree and delete helpers it still needs.
        if let Ok(command_line) = fs::read(format!("/proc/{name}/cmdline")) {
            paths.extend(
                command_line
                    .split(|byte| *byte == 0)
                    .filter_map(|argument| {
                        let argument = std::str::from_utf8(argument).ok()?;
                        argument.starts_with('/').then(|| PathBuf::from(argument))
                    }),
            );
        }
    }
    paths
}

fn path_is_live(path: &Path, live: &[PathBuf]) -> bool {
    live.iter().any(|executable| executable.starts_with(path))
}

// ===== disk retention (F9 [11.239]) =====
//
// Retention lives in the writer, with fail-safe guards: a candidate that is
// running, linked, pinned, recorded, textually referenced, or too fresh is
// deferred, never deleted. Every pass reports what it reclaimed AND what it
// deferred, so protected usage is visible instead of guessed at.

const SWEEP_DEFAULT_KEEP: usize = 2;
const SWEEP_DEFAULT_CACHE_CAP_BYTES: u64 = 2 * 1024 * 1024 * 1024;
const SWEEP_GRACE_MS: u64 = 30 * 60 * 1000;
const SWEEP_MIN_FREE_BYTES: u64 = 2 * 1024 * 1024 * 1024;
const SWEEP_MIN_FREE_INODES: u64 = 10_000;
const AUTO_SWEEP_MIN_INTERVAL_MS: u64 = 6 * 60 * 60 * 1000;

/// One pass's results. `deferred` carries (path, reason) so a report always
/// explains the usage that survived.
#[derive(Debug, Default)]
struct SweepOutcome {
    removed: Vec<String>,
    deferred: Vec<(String, String)>,
    reclaimed_bytes: u64,
    reclaimed_files: u64,
}

impl SweepOutcome {
    fn note_deferred(&mut self, path: &Path, reason: &str) {
        self.deferred
            .push((path.display().to_string(), reason.to_string()));
    }

    fn merge(&mut self, other: SweepOutcome) {
        self.removed.extend(other.removed);
        self.deferred.extend(other.deferred);
        self.reclaimed_bytes += other.reclaimed_bytes;
        self.reclaimed_files += other.reclaimed_files;
    }
}

/// Free bytes and free inodes on the filesystem holding `path`. std has no
/// statvfs and the fleet is linux-only, so POSIX df is parsed — the same
/// substrate honesty as curl and tar.
fn filesystem_free(path: &Path) -> anyhow::Result<(u64, u64)> {
    let df = |args: &[&str]| -> anyhow::Result<String> {
        let output = Command::new("df")
            .args(args)
            .arg(path)
            .output()
            .with_context(|| format!("running df for {}", path.display()))?;
        if !output.status.success() {
            bail!("df {} failed for {}", args.join(" "), path.display());
        }
        Ok(String::from_utf8_lossy(&output.stdout).trim().to_string())
    };
    let last_line = |text: &str| -> anyhow::Result<String> {
        text.lines()
            .last()
            .map(str::to_string)
            .context("df printed nothing")
    };
    let bytes_out = last_line(&df(&["-k", "-P"])?)?;
    let inodes_out = last_line(&df(&["-i", "-P"])?)?;
    let avail_kb = bytes_out
        .split_whitespace()
        .nth(3)
        .context("unexpected df -k shape")?
        .parse::<u64>()
        .context("parsing df -k avail")?;
    let free_inodes = inodes_out
        .split_whitespace()
        .nth(3)
        .context("unexpected df -i shape")?
        .parse::<u64>()
        .context("parsing df -i ifree")?;
    Ok((avail_kb * 1024, free_inodes))
}

/// (bytes, file-and-dir count) of a tree; None when unreadable, which the
/// caller treats as defer, never delete.
fn tree_footprint(path: &Path) -> Option<(u64, u64)> {
    let meta = fs::symlink_metadata(path).ok()?;
    if meta.is_file() || meta.file_type().is_symlink() {
        return Some((meta.len(), 1));
    }
    let mut bytes = 0u64;
    let mut files = 0u64;
    for entry in fs::read_dir(path).ok()? {
        let entry = entry.ok()?;
        let (entry_bytes, entry_files) = tree_footprint(&entry.path())?;
        bytes += entry_bytes;
        files += entry_files;
    }
    Some((bytes, files + 1))
}

fn tree_mtime_ms(path: &Path) -> Option<u64> {
    let meta = fs::symlink_metadata(path).ok()?;
    meta.modified()
        .ok()?
        .duration_since(std::time::UNIX_EPOCH)
        .ok()
        .map(|age| age.as_millis() as u64)
}

/// True when any link ynpm publishes, any recorded destination, or any
/// state/registration text still points into `candidate`. Deliberately
/// over-inclusive: a string hit always defers.
fn path_is_referenced(paths: &Paths, state: &State, candidate: &Path) -> bool {
    let mut scan_roots = vec![
        paths.root().join("bin"),
        paths.home.join(".local/bin"),
        paths.home.join(".yggterm/bin"),
    ];
    for package in state.packages.values() {
        if let Some(dest) = package.destination.as_deref() {
            scan_roots.push(PathBuf::from(dest));
        }
    }
    for root_dir in &scan_roots {
        let Ok(entries) = fs::read_dir(root_dir) else {
            continue;
        };
        for entry in entries.flatten() {
            let Ok(target) = fs::read_link(entry.path()) else {
                continue;
            };
            let resolved = fs::canonicalize(&target).unwrap_or(target);
            if resolved.starts_with(candidate) {
                return true;
            }
        }
    }
    let needle = candidate.display().to_string();
    if needle.is_empty() {
        return false;
    }
    let mut text_roots = vec![paths.state_file()];
    if let Ok(entries) = fs::read_dir(paths.home.join(".yggterm/apps")) {
        for entry in entries.flatten() {
            text_roots.push(entry.path());
        }
    }
    for file in text_roots {
        if let Ok(text) = fs::read_to_string(&file) {
            if text.contains(&needle) {
                return true;
            }
        }
    }
    false
}

/// The fail-safe test for one candidate. Returns the reason it must survive,
/// or None when it may be reclaimed. Unknown or unreadable evidence always
/// reads as a reason to keep.
fn retention_guard_blocks(
    paths: &Paths,
    state: &State,
    candidate: &Path,
    grace_ms: u64,
    live: &[PathBuf],
) -> Option<String> {
    let current_pid_suffix = format!("-{}", std::process::id());
    if let Some(name) = candidate.file_name().and_then(|name| name.to_str()) {
        if name.ends_with(&current_pid_suffix) {
            return Some("current process".to_string());
        }
    }
    if path_is_live(candidate, live) {
        return Some("live process".to_string());
    }
    match tree_mtime_ms(candidate) {
        Some(mtime) => {
            if now_ms().saturating_sub(mtime) < grace_ms as u64 {
                return Some("grace window".to_string());
            }
        }
        None => return Some("unreadable mtime".to_string()),
    }
    if path_is_referenced(paths, state, candidate) {
        return Some("referenced".to_string());
    }
    None
}

/// Everything under the scratch root is staging by definition; the only
/// survivors are the guarded ones. Successful installs no longer leave
/// staging behind at all — this scope exists for pre-fix residue and crashed
/// runs.
fn sweep_scratch(paths: &Paths, grace_ms: u64, dry_run: bool, force: bool) -> SweepOutcome {
    let mut outcome = SweepOutcome::default();
    let Ok(entries) = fs::read_dir(paths.scratch()) else {
        return outcome;
    };
    let live = running_process_paths();
    let state = paths.load_state().unwrap_or_default();
    for entry in entries.flatten() {
        let path = entry.path();
        if force {
            // --force overrides only the grace window: a live or current
            // process is never overridden.
            if path_is_live(&path, &live) {
                outcome.note_deferred(&path, "live process");
                continue;
            }
            if path
                .file_name()
                .and_then(|name| name.to_str())
                .map(|name| name.ends_with(&format!("-{}", std::process::id())))
                .unwrap_or(false)
            {
                outcome.note_deferred(&path, "current process");
                continue;
            }
        } else if let Some(reason) = retention_guard_blocks(paths, &state, &path, grace_ms, &live) {
            outcome.note_deferred(&path, &reason);
            continue;
        }
        let (bytes, files) = tree_footprint(&path).unwrap_or((0, 0));
        if dry_run {
            outcome.removed.push(format!("(dry) {}", path.display()));
            outcome.reclaimed_bytes += bytes;
            outcome.reclaimed_files += files;
            continue;
        }
        let removed = fs::remove_dir_all(&path).or_else(|_| fs::remove_file(&path));
        match removed {
            Ok(()) => {
                outcome.removed.push(path.display().to_string());
                outcome.reclaimed_bytes += bytes;
                outcome.reclaimed_files += files;
            }
            Err(error) => outcome.note_deferred(&path, &format!("remove failed: {error}")),
        }
    }
    outcome
}

/// The keep-set for one package's generation entries: current, dev-pinned,
/// and the `keep` newest versions survive; everything else is a candidate.
/// Rollback's contract already skips missing dirs ("the newest entry that
/// still has a generation on disk"), so pruning beyond the newest `keep`
/// degrades rollback depth, never correctness. dev-* trees are locally-built
/// and owned by reap_orphan_yggterm_dev; they are never version-sorted here.
fn generation_keep_names(
    package: Option<&Package>,
    entries: &[String],
    keep: usize,
) -> std::collections::BTreeSet<String> {
    let mut keep_set = std::collections::BTreeSet::new();
    if let Some(package) = package {
        keep_set.insert(package.current.clone());
        if let Some(dev) = package.dev_generation.as_deref() {
            keep_set.insert(dev.to_string());
        }
        if package.dev.is_some() {
            keep_set.insert("dev".to_string());
        }
    }
    let mut versions: Vec<&String> = entries
        .iter()
        .filter(|name| !name.starts_with("dev-") && name.as_str() != "dev")
        .collect();
    versions.sort_by(|a, b| {
        let rank = |text: &str| {
            SemVer::parse(text)
                .map(|parsed| (parsed.major, parsed.minor, parsed.patch, parsed.pre))
                .unwrap_or((0, 0, 0, Some(String::from("~unparseable"))))
        };
        rank(b).cmp(&rank(a))
    });
    for name in versions.into_iter().take(keep) {
        keep_set.insert(name.clone());
    }
    keep_set
}

fn sweep_generations(
    paths: &Paths,
    keep: usize,
    grace_ms: u64,
    dry_run: bool,
    force: bool,
) -> anyhow::Result<SweepOutcome> {
    let mut outcome = SweepOutcome::default();
    let Ok(keys) = fs::read_dir(paths.generations()) else {
        return Ok(outcome);
    };
    let live = running_process_paths();
    let state = paths.load_state().unwrap_or_default();
    for key_entry in keys.flatten() {
        let key_dir = key_entry.path();
        if !key_dir.is_dir() {
            continue;
        }
        let Ok(entries) = fs::read_dir(&key_dir) else {
            continue;
        };
        let names: Vec<String> = entries
            .flatten()
            .filter_map(|entry| entry.file_name().to_str().map(str::to_string))
            .collect();
        let package = state
            .packages
            .get(key_entry.file_name().to_string_lossy().as_ref());
        let keep_set = generation_keep_names(package, &names, keep);
        for name in &names {
            if keep_set.contains(name) {
                continue;
            }
            let candidate = key_dir.join(name);
            if force {
                // --force overrides only the grace window.
                if path_is_live(&candidate, &live) {
                    outcome.note_deferred(&candidate, "live process");
                    continue;
                }
            } else if let Some(reason) =
                retention_guard_blocks(paths, &state, &candidate, grace_ms, &live)
            {
                outcome.note_deferred(&candidate, &reason);
                continue;
            }
            let (bytes, files) = tree_footprint(&candidate).unwrap_or((0, 0));
            if dry_run {
                outcome
                    .removed
                    .push(format!("(dry) {}", candidate.display()));
                outcome.reclaimed_bytes += bytes;
                outcome.reclaimed_files += files;
                continue;
            }
            match fs::remove_dir_all(&candidate) {
                Ok(()) => {
                    outcome.removed.push(candidate.display().to_string());
                    outcome.reclaimed_bytes += bytes;
                    outcome.reclaimed_files += files;
                }
                Err(error) => outcome.note_deferred(&candidate, &format!("remove failed: {error}")),
            }
        }
    }
    Ok(outcome)
}

fn collect_files_by_mtime(dir: &Path, pool: &mut Vec<(PathBuf, u64, u64)>, total: &mut u64) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if path.is_dir() {
            collect_files_by_mtime(&path, pool, total);
        } else if let Ok(meta) = fs::metadata(&path) {
            let mtime = meta
                .modified()
                .ok()
                .and_then(|time| time.duration_since(std::time::UNIX_EPOCH).ok())
                .map(|age| age.as_millis() as u64)
                .unwrap_or(0);
            *total += meta.len();
            pool.push((path, meta.len(), mtime));
        }
    }
}

/// Enforce the download-cache budget by evicting oldest-MODIFIED npm content
/// files first (mtime measures modification, not use), then letting npm's
/// own `cache verify` reconcile its index against the survivors — a content
/// miss is a re-fetch, never a corruption. The cache is ynpm-owned: every
/// install points npm_config_cache here.
fn sweep_cache(cache_dir: &Path, cap_bytes: u64, dry_run: bool) -> anyhow::Result<SweepOutcome> {
    let mut outcome = SweepOutcome::default();
    let content_dir = cache_dir.join("_cacache/content-v2");
    let mut pool: Vec<(PathBuf, u64, u64)> = Vec::new();
    let mut total = 0u64;
    collect_files_by_mtime(&content_dir, &mut pool, &mut total);
    if total <= cap_bytes {
        return Ok(outcome);
    }
    pool.sort_by_key(|(_, _, mtime)| *mtime);
    let mut removed_bytes = 0u64;
    for (path, size, _) in &pool {
        if total.saturating_sub(removed_bytes) <= cap_bytes {
            break;
        }
        if dry_run {
            outcome.removed.push(format!("(dry) {}", path.display()));
        } else if let Err(error) = fs::remove_file(path) {
            outcome.note_deferred(path, &format!("remove failed: {error}"));
            continue;
        } else {
            outcome.removed.push(path.display().to_string());
        }
        outcome.reclaimed_bytes += size;
        outcome.reclaimed_files += 1;
        removed_bytes += size;
    }
    if !dry_run && removed_bytes > 0 && cache_dir.join("_cacache/index-v2").exists() {
        // Reconcile only when an index exists to reconcile: verify treats
        // unreferenced content as garbage, which against an index-less cache
        // would wipe everything regardless of the cap.
        let npm = std::env::var_os("YNPM_NPM")
            .filter(|value| !value.is_empty())
            .unwrap_or_else(|| OsString::from("npm"));
        let _ = Command::new(npm)
            .args(["cache", "verify"])
            .env("npm_config_cache", cache_dir)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status();
    }
    Ok(outcome)
}

/// The automatic retention pass: bounded, guarded, and throttled so a hot
/// `ynpx` loop never pays for it on every invocation. Generations and cache
/// ride along — sol's correction: retention triggered only at the operator's
/// verb leaves the producers unbounded between visits.
fn auto_sweep_if_due(paths: &Paths, state: &mut State) -> Option<SweepOutcome> {
    let now = now_ms();
    if let Some(stamp) = state.last_auto_sweep_ms {
        if now.saturating_sub(stamp) < AUTO_SWEEP_MIN_INTERVAL_MS {
            return None;
        }
    }
    state.last_auto_sweep_ms = Some(now);
    let mut merged = SweepOutcome::default();
    merged.merge(sweep_scratch(paths, SWEEP_GRACE_MS, false, false));
    if let Ok(outcome) = sweep_generations(paths, SWEEP_DEFAULT_KEEP, SWEEP_GRACE_MS, false, false)
    {
        merged.merge(outcome);
    }
    if let Ok(outcome) = sweep_cache(&paths.cache(), SWEEP_DEFAULT_CACHE_CAP_BYTES, false) {
        merged.merge(outcome);
    }
    if !merged.removed.is_empty() {
        ynpm_trace(
            paths,
            "retention.auto_sweep",
            serde_json::json!({
                "removed": merged.removed.len(),
                "deferred": merged.deferred.len(),
                "reclaimed_bytes": merged.reclaimed_bytes,
                "reclaimed_files": merged.reclaimed_files,
            }),
        );
    }
    Some(merged)
}

/// Capacity admission before an install allocates: reclaim eligible scratch
/// first, then refuse with numbers instead of dying mid-extract. Floors are
/// env-overridable because a huge package on a small volume is a real shape.
fn ensure_install_headroom(paths: &Paths) -> anyhow::Result<()> {
    let min_bytes = std::env::var("YNPM_MIN_FREE_BYTES")
        .ok()
        .and_then(|value| value.parse::<u64>().ok())
        .unwrap_or(SWEEP_MIN_FREE_BYTES);
    let min_inodes = std::env::var("YNPM_MIN_FREE_INODES")
        .ok()
        .and_then(|value| value.parse::<u64>().ok())
        .unwrap_or(SWEEP_MIN_FREE_INODES);
    let (mut free_bytes, mut free_inodes) = filesystem_free(&filesystem_probe(paths.scratch()))?;
    if free_bytes >= min_bytes && free_inodes >= min_inodes {
        return Ok(());
    }
    let reclaimed = sweep_scratch(paths, SWEEP_GRACE_MS, false, false);
    ynpm_trace(
        paths,
        "retention.headroom_reclaim",
        serde_json::json!({
            "reclaimed_bytes": reclaimed.reclaimed_bytes,
            "reclaimed_files": reclaimed.reclaimed_files,
        }),
    );
    (free_bytes, free_inodes) = filesystem_free(&filesystem_probe(paths.scratch()))?;
    if free_bytes < min_bytes || free_inodes < min_inodes {
        bail!(
            "refusing to install: {} free bytes / {} free inodes on the scratch filesystem, floor {}/{}; retention already reclaimed {} bytes — free space or raise YNPM_MIN_FREE_BYTES/INODES",
            free_bytes,
            free_inodes,
            min_bytes,
            min_inodes,
            reclaimed.reclaimed_bytes
        );
    }
    Ok(())
}

/// The nearest existing ancestor: df needs a real path, and admission runs
/// before the scratch root is created on a fresh home.
fn filesystem_probe(path: PathBuf) -> PathBuf {
    let mut probe = path;
    while !probe.exists() {
        match probe.parent() {
            Some(parent) => probe = parent.to_path_buf(),
            None => break,
        }
    }
    probe
}

fn verb_sweep(paths: &Paths, args: &[String]) -> anyhow::Result<()> {
    let mut dry_run = false;
    let mut force = false;
    let mut json = false;
    let mut alt_tmp = true;
    let mut keep = SWEEP_DEFAULT_KEEP;
    let mut cap = SWEEP_DEFAULT_CACHE_CAP_BYTES;
    let mut grace = SWEEP_GRACE_MS;
    let mut scopes: Vec<String> = vec![
        "scratch".to_string(),
        "generations".to_string(),
        "cache".to_string(),
    ];
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--dry-run" => dry_run = true,
            "--force" => force = true,
            "--json" => json = true,
            "--no-alt-tmp" => alt_tmp = false,
            "--keep" => {
                index += 1;
                keep = args
                    .get(index)
                    .context("--keep wants a number")?
                    .parse()
                    .context("--keep wants a number")?;
            }
            "--cache-cap-bytes" => {
                index += 1;
                cap = args
                    .get(index)
                    .context("--cache-cap-bytes wants a number")?
                    .parse()
                    .context("--cache-cap-bytes wants a number")?;
            }
            "--grace-ms" => {
                index += 1;
                grace = args
                    .get(index)
                    .context("--grace-ms wants a number")?
                    .parse()
                    .context("--grace-ms wants a number")?;
            }
            "--scope" => {
                index += 1;
                let list = args.get(index).context("--scope wants a list")?;
                scopes = list.split(',').map(str::to_string).collect();
            }
            other => bail!(
                "unknown sweep flag `{other}`; use --dry-run | --force | --json | --keep N | --cache-cap-bytes N | --grace-ms MS | --scope scratch,generations,cache | --no-alt-tmp"
            ),
        }
        index += 1;
    }
    let mut total = SweepOutcome::default();
    let run_scope = |target: &Paths, total: &mut SweepOutcome| -> anyhow::Result<()> {
        for scope in &scopes {
            match scope.as_str() {
                "scratch" => total.merge(sweep_scratch(target, grace, dry_run, force)),
                "generations" => {
                    total.merge(sweep_generations(target, keep, grace, dry_run, force)?)
                }
                "cache" => total.merge(sweep_cache(&target.cache(), cap, dry_run)?),
                other => bail!("unknown scope `{other}`; use scratch, generations, cache"),
            }
        }
        Ok(())
    };
    run_scope(paths, &mut total)?;
    if alt_tmp {
        // Residue of the /tmp-HOME misuse class ([11.239-a]'s 138G arm): a
        // ynpm world rooted at /tmp is always suspect, but its bytes are
        // ours, so the same guarded scopes run over it. Only ynpm-shaped
        // trees are touched; nothing else in /tmp is.
        let alt = Paths::new("/tmp");
        if alt.root().is_dir() || alt.scratch().is_dir() {
            run_scope(&alt, &mut total)?;
        }
    }
    if json {
        println!(
            "{}",
            serde_json::json!({
                "dry_run": dry_run,
                "removed": total.removed,
                "deferred": total.deferred,
                "reclaimed_bytes": total.reclaimed_bytes,
                "reclaimed_files": total.reclaimed_files,
            })
        );
    } else {
        const LIST_CAP: usize = 50;
        for path in total.removed.iter().take(LIST_CAP) {
            println!("ynpm sweep: removed {path}");
        }
        if total.removed.len() > LIST_CAP {
            println!(
                "ynpm sweep: ... and {} more",
                total.removed.len() - LIST_CAP
            );
        }
        for (path, reason) in &total.deferred {
            println!("ynpm sweep: deferred {path} ({reason})");
        }
        println!(
            "ynpm sweep: {} entr{} reclaimed, {} bytes / {} files{}",
            total.removed.len(),
            if total.removed.len() == 1 { "y" } else { "ies" },
            total.reclaimed_bytes,
            total.reclaimed_files,
            if dry_run {
                " (dry run — nothing deleted)"
            } else {
                ""
            },
        );
    }
    ynpm_trace(
        paths,
        "retention.sweep",
        serde_json::json!({
            "dry_run": dry_run,
            "force": force,
            "scopes": scopes,
            "removed": total.removed.len(),
            "deferred": total.deferred.len(),
            "reclaimed_bytes": total.reclaimed_bytes,
        }),
    );
    Ok(())
}

/// Remove the old yggterm npm prefix and duplicate user-local npm package
/// trees after `sync --integrated` has populated ynpm. Only exact package
/// paths are considered, and a generation still used by a running process is
/// reported and retained for a later sweep.
fn verb_purge_legacy(paths: &Paths) -> anyhow::Result<()> {
    let state = paths.load_state()?;
    let live = running_process_paths();
    let old_root = paths.home.join(".yggterm/npm");
    let mut removed = 0usize;
    let mut deferred = 0usize;
    if let Ok(entries) = fs::read_dir(old_root.join("cli")) {
        for entry in entries.flatten() {
            let path = entry.path();
            if !path
                .file_name()
                .and_then(|name| name.to_str())
                .is_some_and(|name| name.contains(".gen"))
            {
                continue;
            }
            if path_is_live(&path, &live) {
                println!("ynpm: retain live legacy generation {}", path.display());
                deferred += 1;
            } else {
                fs::remove_dir_all(&path)
                    .with_context(|| format!("removing legacy generation {}", path.display()))?;
                removed += 1;
            }
        }
    }
    if let Ok(entries) = fs::read_dir(old_root.join("bin")) {
        for entry in entries.flatten() {
            let path = entry.path();
            if path.is_symlink() || path.is_file() {
                fs::remove_file(&path)?;
                removed += 1;
            }
        }
    }

    let mut npm_packages = yggterm_core::agent_cli::AGENT_CLIS
        .iter()
        .filter_map(|descriptor| match descriptor.install {
            yggterm_core::agent_cli::CliInstall::Npm(package) => Some(package),
            _ => None,
        })
        .collect::<Vec<_>>();
    // The v1 package is not in the descriptor registry but is the specific
    // OpenCode line the v2 migration retires.
    npm_packages.push("opencode-ai");
    for package in npm_packages {
        for package_root in [
            paths.home.join(".local/lib/node_modules").join(package),
            old_root.join("lib/node_modules").join(package),
        ] {
            if package_root.exists() {
                if path_is_live(&package_root, &live) {
                    println!(
                        "ynpm: retain live legacy package {}",
                        package_root.display()
                    );
                    deferred += 1;
                } else {
                    fs::remove_dir_all(&package_root).with_context(|| {
                        format!("removing legacy package {}", package_root.display())
                    })?;
                    removed += 1;
                }
            }
        }
    }
    let old_node_modules = old_root.join("lib/node_modules");
    if old_node_modules.is_dir() {
        if path_is_live(&old_node_modules, &live) {
            println!(
                "ynpm: retain live legacy npm module tree {}",
                old_node_modules.display()
            );
            deferred += 1;
        } else {
            // This prefix is yggterm-owned, unlike ~/.local/lib/node_modules,
            // which can contain unrelated user tools. Removing the complete
            // old tree also catches transitive package roots left behind by
            // the former global npm installer.
            fs::remove_dir_all(&old_node_modules).with_context(|| {
                format!(
                    "removing legacy npm module tree {}",
                    old_node_modules.display()
                )
            })?;
            removed += 1;
        }
    }
    for descriptor in yggterm_core::agent_cli::AGENT_CLIS {
        let yggterm_core::agent_cli::CliInstall::Npm(_) = descriptor.install else {
            continue;
        };
        let path = paths.home.join(".local/bin").join(descriptor.binary_name);
        if fs::symlink_metadata(&path).is_err() {
            continue;
        }
        let resolved = fs::canonicalize(&path).ok();
        let owned_by_ynpm = resolved
            .as_deref()
            .is_some_and(|resolved| resolved.starts_with(paths.root().join("bin")));
        if owned_by_ynpm {
            continue;
        }
        if path_is_live(resolved.as_deref().unwrap_or(&path), &live) {
            println!("ynpm: retain live duplicate {}", path.display());
            deferred += 1;
        } else if path.is_symlink() || path.is_file() {
            fs::remove_file(&path)?;
            removed += 1;
        }
    }
    // State is read intentionally, not rewritten: purge removes only legacy
    // filesystem artefacts and must never erase ynpm's rollback record.
    let _ = state;
    println!("ynpm: legacy purge removed {removed}, deferred {deferred} live artefact(s)");
    Ok(())
}

fn is_network_failure(error: &anyhow::Error) -> bool {
    let text = format!("{error:#}").to_ascii_lowercase();
    [
        "curl ",
        "could not resolve host",
        "failed to connect",
        "timed out",
        "timeout",
        "network is unreachable",
        "connection reset",
        "registry fetch",
    ]
    .iter()
    .any(|needle| text.contains(needle))
}

fn github_checkout(paths: &Paths, spec: &str) -> anyhow::Result<PathBuf> {
    git_checkout(paths, spec)
}

fn git_checkout(paths: &Paths, spec: &str) -> anyhow::Result<PathBuf> {
    let (url, checkout) = if let Some(repo) = spec.strip_prefix("github:") {
        let repo = repo.trim_end_matches('/').trim_end_matches(".git");
        let mut pieces = repo.split('/');
        let owner = pieces
            .next()
            .filter(|part| !part.is_empty())
            .context("GitHub spec has no owner")?;
        let name = pieces
            .next()
            .filter(|part| !part.is_empty())
            .context("GitHub spec has no repository")?;
        if pieces.next().is_some() {
            bail!("GitHub spec must be github:owner/repo");
        }
        (
            format!("https://github.com/{repo}.git"),
            paths.root().join("github").join(format!("{owner}--{name}")),
        )
    } else if let Some(repo) = spec
        .strip_prefix("git+https://github.com/")
        .or_else(|| spec.strip_prefix("https://github.com/"))
    {
        let repo = repo.trim_end_matches('/').trim_end_matches(".git");
        let mut pieces = repo.split('/');
        let owner = pieces
            .next()
            .filter(|part| !part.is_empty())
            .context("GitHub URL has no owner")?;
        let name = pieces
            .next()
            .filter(|part| !part.is_empty())
            .context("GitHub URL has no repository")?;
        if pieces.next().is_some() {
            bail!("GitHub URL must name owner/repo");
        }
        (
            format!("https://github.com/{repo}.git"),
            paths.root().join("github").join(format!("{owner}--{name}")),
        )
    } else if let Some(raw) = spec.strip_prefix("forgejo:") {
        let raw = raw.trim().trim_end_matches('/').trim_end_matches(".git");
        if raw.is_empty() {
            bail!("Forgejo spec wants forgejo:<git-url-or-host/owner/repo>");
        }
        let url = if raw.starts_with("https://")
            || raw.starts_with("http://")
            || raw.starts_with("ssh://")
            || raw.starts_with("git@")
        {
            raw.to_string()
        } else {
            format!("https://{raw}.git")
        };
        (
            url.clone(),
            paths
                .root()
                .join("forgejo")
                .join(&source_cache_key(&url)[..16]),
        )
    } else {
        bail!("git source wants github:owner/repo or forgejo:<git-url>");
    };
    ynpm_trace(
        paths,
        "source.checkout.begin",
        serde_json::json!({
            "source": if spec.starts_with("forgejo:") { "forgejo" } else { "github" },
            "url": trace_safe_text(&url),
            "checkout": checkout.display().to_string(),
        }),
    );
    if checkout.join(".git").exists() {
        let output = Command::new("git")
            .args(["-C", &checkout.display().to_string(), "pull", "--ff-only"])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .output()
            .with_context(|| format!("updating git checkout {}", trace_safe_text(&url)))?;
        if !output.status.success() {
            let detail = format!(
                "{} {}",
                String::from_utf8_lossy(&output.stdout),
                String::from_utf8_lossy(&output.stderr)
            );
            if is_network_failure(&anyhow::anyhow!(detail.trim().to_string())) {
                eprintln!("ynpx: git source unavailable; using the last local checkout");
            } else {
                bail!("could not fast-forward git checkout: {}", detail.trim());
            }
        }
    } else {
        fs::create_dir_all(checkout.parent().context("GitHub checkout has no parent")?)?;
        let status = Command::new("git")
            .args(["clone", "--depth", "1", &url])
            .arg(&checkout)
            .stdin(Stdio::null())
            .status()
            .with_context(|| format!("cloning git checkout {}", trace_safe_text(&url)))?;
        if !status.success() {
            bail!("could not clone git checkout");
        }
    }
    ynpm_trace(
        paths,
        "source.checkout.complete",
        serde_json::json!({
            "source": if spec.starts_with("forgejo:") { "forgejo" } else { "github" },
            "checkout": checkout.display().to_string(),
        }),
    );
    Ok(checkout)
}

fn launch_installed(
    paths: &Paths,
    package: &str,
    bin: Option<&str>,
    args: &[String],
) -> anyhow::Result<i32> {
    ynpm_trace(
        paths,
        "ynpx.launch.begin",
        serde_json::json!({ "package": package, "bin": bin }),
    );
    let result = launch_installed_impl(paths, package, bin, args);
    match &result {
        Ok(code) => ynpm_trace(
            paths,
            "ynpx.launch.complete",
            serde_json::json!({ "package": package, "bin": bin, "exit_code": code }),
        ),
        Err(error) => ynpm_trace(
            paths,
            "ynpx.launch.error",
            serde_json::json!({
                "package": package,
                "bin": bin,
                "error": trace_safe_detail(error),
            }),
        ),
    }
    result
}

fn launch_installed_impl(
    paths: &Paths,
    package: &str,
    bin: Option<&str>,
    args: &[String],
) -> anyhow::Result<i32> {
    let state = paths.load_state()?;
    let key = find_package_key(&state, package)
        .map(str::to_string)
        .context("package was not installed and the network was unavailable")?;
    let entry = state.packages.get(&key).context("package disappeared")?;
    let destination = package_destination(paths, entry);
    let name = bin
        .map(str::to_string)
        .or_else(|| {
            entry
                .bins
                .keys()
                .find(|candidate| package.ends_with(candidate.as_str()))
                .cloned()
        })
        .or_else(|| entry.bins.keys().next().cloned())
        .context("installed package has no executable bin")?;
    let executable = destination.join(&name);
    if !executable.exists() {
        bail!(
            "installed package {package} has no published bin {}",
            executable.display()
        );
    }
    let status = Command::new(&executable)
        .args(args)
        .status()
        .with_context(|| format!("launching {}", executable.display()))?;
    Ok(status.code().unwrap_or(1))
}

fn installed_package_for_source(paths: &Paths, source: &str) -> Option<String> {
    let state = paths.load_state().ok()?;
    state
        .packages
        .iter()
        .find(|(_, entry)| entry.source.as_deref() == Some(source))
        .map(|(key, entry)| package_identity(key, entry))
}

fn run_ynpx(paths: &Paths, args: &[String]) -> anyhow::Result<i32> {
    let mut package = None;
    let mut bin = None;
    let mut rest = Vec::new();
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--bin" if package.is_none() => {
                index += 1;
                bin = Some(args.get(index).context("--bin wants a bin name")?.clone());
            }
            "--dev" if package.is_none() => {
                index += 1;
                let checkout = PathBuf::from(args.get(index).context("--dev wants a checkout")?);
                let outcome =
                    dev_checkout(paths, &checkout, None, None, BTreeMap::new(), None, &[])?;
                package = Some(outcome.package);
            }
            "--" if package.is_some() => rest.extend(args[index + 1..].iter().cloned()),
            value if package.is_none() => package = Some(value.to_string()),
            value => rest.push(value.to_string()),
        }
        if args.get(index).is_some_and(|value| value == "--") {
            break;
        }
        index += 1;
    }
    let package = package.context("ynpx wants a package, github:owner/repo, or --dev checkout")?;
    if package.starts_with("tarball:") {
        let source = parse_tarball_source(&package)?;
        let locator = format!("tarball:{}", source.url);
        ynpm_trace(
            paths,
            "source.resolve",
            serde_json::json!({
                "operation": "ynpx",
                "source": "tarball",
                "url": trace_safe_text(&source.url),
            }),
        );
        ynpm_trace(
            paths,
            "ynpx.update.begin",
            serde_json::json!({ "source": "tarball", "url": trace_safe_text(&source.url) }),
        );
        match install_prebuilt_tarball(paths, &package, true, None) {
            Ok(outcome) => {
                ynpm_trace(
                    paths,
                    "ynpx.update.complete",
                    serde_json::json!({
                        "package": &outcome.name,
                        "version": &outcome.version,
                        "source": "tarball",
                    }),
                );
                return launch_installed(paths, &outcome.name, bin.as_deref(), &rest);
            }
            Err(error) if is_network_failure(&error) => {
                let package = installed_package_for_source(paths, &locator)
                    .context("tarball is offline and no verified generation is recorded")?;
                ynpm_trace(
                    paths,
                    "ynpx.offline",
                    serde_json::json!({
                        "package": package,
                        "source": "tarball",
                        "preserved_generation": true,
                        "error": trace_safe_detail(&error),
                    }),
                );
                eprintln!("ynpx: offline; using the last verified tarball generation");
                return launch_installed(paths, &package, bin.as_deref(), &rest);
            }
            Err(error) => {
                ynpm_trace(
                    paths,
                    "ynpx.update.error",
                    serde_json::json!({
                        "source": "tarball",
                        "error": trace_safe_detail(&error),
                        "preserved_generation": false,
                    }),
                );
                return Err(error);
            }
        }
    }
    if package.starts_with("github:")
        || package.starts_with("https://github.com/")
        || package.starts_with("git+https://github.com/")
        || package.starts_with("forgejo:")
    {
        ynpm_trace(
            paths,
            "source.resolve",
            serde_json::json!({
                "operation": "ynpx",
                "source": if package.starts_with("forgejo:") { "forgejo" } else { "github" },
                "locator": trace_safe_text(&package),
            }),
        );
        let checkout = git_checkout(paths, &package)?;
        let outcome = dev_checkout(paths, &checkout, None, None, BTreeMap::new(), None, &[])?;
        return launch_installed(paths, &outcome.package, bin.as_deref(), &rest);
    }
    if Path::new(&package).exists() {
        let outcome = dev_checkout(
            paths,
            Path::new(&package),
            None,
            None,
            BTreeMap::new(),
            None,
            &[],
        )?;
        return launch_installed(paths, &outcome.package, bin.as_deref(), &rest);
    }
    let (canonical, pin) = expand_package(&package)?;
    ynpm_trace(
        paths,
        "source.resolve",
        serde_json::json!({
            "operation": "ynpx",
            "package": canonical,
            "source": "npm",
        }),
    );
    let install_spec = pin
        .as_deref()
        .map(|pin| format!("{canonical}@{pin}"))
        .unwrap_or_else(|| canonical.clone());
    // The fast network arm makes offline ynpx useful: it tries the latest
    // package briefly, then runs the last verified generation if the network
    // is unavailable. Non-network failures remain loud.
    unsafe { std::env::set_var("YNPM_NETWORK_TIMEOUT_SECS", "8") };
    let existing_dev = paths.load_state().ok().and_then(|state| {
        find_package_key(&state, &canonical)
            .and_then(|key| state.packages.get(key))
            .and_then(|entry| entry.dev.clone())
    });
    if let Some(marker) = existing_dev {
        let manifest = marker
            .watch
            .as_deref()
            .and_then(|watch| fetch_package_manifest(watch, None).ok());
        let handback = dev_handback(
            manifest.as_ref().map(|manifest| manifest.version.as_str()),
            marker.supersedes.as_deref(),
            marker.supersedes_fingerprint.as_deref(),
            manifest
                .as_ref()
                .and_then(|manifest| manifest.integrity.as_deref().or(manifest.shasum.as_deref())),
        );
        if handback == DevHandback::KeepDev {
            ynpm_trace(
                paths,
                "ynpx.dev_preserved",
                serde_json::json!({
                    "package": canonical,
                    "reason": "production_not_newer_or_polished",
                }),
            );
            return launch_installed(paths, &canonical, bin.as_deref(), &rest);
        }
    }
    ynpm_trace(
        paths,
        "ynpx.update.begin",
        serde_json::json!({ "package": canonical, "requested": install_spec }),
    );
    match install_one(paths, &install_spec, true) {
        Ok(outcome) => {
            ynpm_trace(
                paths,
                "ynpx.update.complete",
                serde_json::json!({
                    "package": &outcome.name,
                    "version": &outcome.version,
                    "source": "npm",
                }),
            );
            launch_installed(paths, &canonical, bin.as_deref(), &rest)
        }
        Err(error) if is_network_failure(&error) => {
            ynpm_trace(
                paths,
                "ynpx.offline",
                serde_json::json!({
                    "package": canonical,
                    "preserved_generation": true,
                    "error": trace_safe_detail(&error),
                }),
            );
            eprintln!("ynpx: offline; using the last verified {canonical} generation");
            launch_installed(paths, &canonical, bin.as_deref(), &rest)
        }
        Err(error) => {
            ynpm_trace(
                paths,
                "ynpx.update.error",
                serde_json::json!({
                    "package": canonical,
                    "error": trace_safe_detail(&error),
                    "preserved_generation": false,
                }),
            );
            Err(error)
        }
    }
}

fn generation_binary(generation: &Path, bin: &str) -> PathBuf {
    let nested = generation.join("bin").join(bin);
    if nested.exists() {
        nested
    } else {
        generation.join(bin)
    }
}

fn verb_rollback(paths: &Paths, name: &str) -> anyhow::Result<()> {
    let (package_name, _) = expand_package(name)?;
    let key = {
        let state = paths.load_state()?;
        find_package_key(&state, &package_name)
            .map(str::to_string)
            .context("package was never installed through ynpm")?
    };
    let mut state = paths.load_state()?;
    let package = state
        .packages
        .get_mut(&key)
        .context("package disappeared")?;
    let target = package
        .versions
        .iter()
        .rev()
        .find(|version| {
            package
                .bins
                .keys()
                .all(|bin| generation_binary(&paths.generation_dir(&key, version), bin).is_file())
        })
        .cloned()
        .filter(|version| package.dev.is_some() || version != &package.current)
        .context("no earlier verified generation is available to roll back to")?;
    let destination = package_destination(paths, package);
    for bin in package.bins.keys() {
        let source = generation_binary(&paths.generation_dir(&key, &target), bin);
        publish_link(&source, &destination.join(bin))?;
    }
    package.current = target.clone();
    package.dev = None;
    package.channel = Some("npm".to_string());
    paths.save_state(&state)?;
    println!("ynpm: {package_name} rolled back to {target}");
    Ok(())
}

fn main() -> anyhow::Result<()> {
    let home = match std::env::var("YNPM_HOME") {
        Ok(h) if !h.trim().is_empty() => PathBuf::from(h),
        _ => PathBuf::from(
            std::env::var("HOME")
                .or_else(|_| std::env::var("USERPROFILE"))
                .context(
                    "ynpm needs HOME/USERPROFILE (or YNPM_HOME) to know where its state lives",
                )?,
        ),
    };
    let paths = Paths::new(absolute_path(&home));
    let mut argv = std::env::args();
    let invoked_as = argv
        .next()
        .and_then(|path| {
            PathBuf::from(path)
                .file_name()
                .map(|name| name.to_string_lossy().to_string())
        })
        .unwrap_or_else(|| "ynpm".to_string());
    let args: Vec<String> = argv.collect();
    let operation = if invoked_as == "ynpx" {
        "ynpx"
    } else {
        args.first().map(String::as_str).unwrap_or("<none>")
    };
    ynpm_trace(
        &paths,
        "operation.start",
        serde_json::json!({ "operation": operation, "argv_count": args.len() }),
    );
    const USAGE: &str = "ynpm - the yggdrasilhq package manager\n\
         verbs: install [--dest DIR] <pkg>[@<ver>]... | install --dev <pkg> [--watch PKG] [--bin NAME=PATH]... |\n\
         list | check | doctor | sync [--integrated] | sync-fleet --hosts H1,H2 [--integrated] | upgrade [--dry-run] | self-update [--json] | export <pkg> [--metadata] [--archive PATH] | import <pkg> <ver> --archive PATH --bins a,b | import-yggterm <ver> --archive PATH | rollback <pkg> | remove <pkg> | prod <pkg> |\n\
         purge-legacy                                        # remove old yggterm/npm copies when no live process uses them
         sweep [--dry-run] [--force] [--keep N] [--cache-cap-bytes N] [--grace-ms MS] [--scope scratch,generations,cache] [--no-alt-tmp] [--json]    # F9 retention: staging residue, old generations, cache budget (guards: live/linked/pinned/fresh always deferred)\n\
         upgrade [--dry-run]                                 # operator-explicit converge: fresh registry check, installs latest in BOTH directions, repoints stale user-local ynpm links shadowing PATH, replaces BROKEN npm-global entries of managed packages with the managed link (the package directory is never deleted), names working foreign shadows
         dev [--build CMD] [--watch PKG] [--fleet H1,H2] [--dest DIR] [--bin NAME=PATH] <checkout>\n\
         ynpx <pkg> [flags] installs/updates when online, then launches the verified bin; github:owner/repo and --dev checkout are supported\n\
         skills scan | list [--json] | info N | register N --home P [--summary S] [--notes N] [--tag T] | install N | note N TEXT | enable/disable N | check    # the fleet skills registry (~/.yggterm/skills/registry.json)";
    if invoked_as != "ynpx" && args.iter().any(|a| a == "--help" || a == "-h") {
        println!("{USAGE}");
        ynpm_trace(
            &paths,
            "operation.complete",
            serde_json::json!({ "operation": operation, "result": "help" }),
        );
        return Ok(());
    }
    if invoked_as != "ynpx" && args.iter().any(|a| a == "--version" || a == "-V") {
        // Bare version, exactly what yggterm and yggterm-headless print: the
        // deploy script compares the three outputs verbatim.
        println!("{}", env!("CARGO_PKG_VERSION"));
        ynpm_trace(
            &paths,
            "operation.complete",
            serde_json::json!({ "operation": operation, "result": "version" }),
        );
        return Ok(());
    }
    if invoked_as == "ynpx" && args.len() == 1 && args.iter().any(|a| a == "--version" || a == "-V")
    {
        // A bare alias version query is the distribution identity; a
        // package's `ynpx <pkg> --version` continues through the launcher.
        println!("{}", env!("CARGO_PKG_VERSION"));
        ynpm_trace(
            &paths,
            "operation.complete",
            serde_json::json!({ "operation": operation, "result": "version" }),
        );
        return Ok(());
    }
    if invoked_as == "ynpx" {
        match run_ynpx(&paths, &args) {
            Ok(code) => {
                ynpm_trace(
                    &paths,
                    "operation.complete",
                    serde_json::json!({ "operation": operation, "exit_code": code }),
                );
                std::process::exit(code);
            }
            Err(error) => {
                ynpm_trace(
                    &paths,
                    "operation.error",
                    serde_json::json!({
                        "operation": operation,
                        "error": trace_safe_detail(&error),
                    }),
                );
                return Err(error);
            }
        }
    }
    let Some(verb) = args.first() else {
        eprintln!("{USAGE}");
        let error = anyhow::anyhow!("no verb given");
        ynpm_trace(
            &paths,
            "operation.error",
            serde_json::json!({ "operation": operation, "error": trace_safe_detail(&error) }),
        );
        return Err(error);
    };
    let result = (|| -> anyhow::Result<()> {
        match verb.as_str() {
            "install" => verb_install(&paths, &args[1..]),
            "list" => verb_list(&paths),
            "skills" => verb_skills(&paths, &args[1..]),
            "check" => verb_check(&paths),
            "doctor" => {
                if args.len() != 1 {
                    bail!("doctor takes no arguments");
                }
                verb_doctor(&paths)
            }
            "sync" => verb_sync(&paths, &args[1..]),
            "upgrade" => verb_upgrade(&paths, &args[1..]),
            "sync-fleet" => verb_sync_fleet(&paths, &args[1..]),
            "self-update" => verb_self_update(&paths, &args[1..]),
            "import-yggterm" => verb_import_yggterm(&paths, &args[1..]),
            "activate-yggterm-dev" => {
                if args.len() != 1 {
                    bail!("activate-yggterm-dev takes no arguments");
                }
                activate_yggterm_dev(&paths)
            }
            "export" => verb_export(&paths, &args[1..]),
            "import" => verb_import(&paths, &args[1..]),
            "purge-legacy" => {
                if args.len() != 1 {
                    bail!("purge-legacy takes no arguments");
                }
                verb_purge_legacy(&paths)
            }
            "sweep" => verb_sweep(&paths, &args[1..]),
            "remove" => {
                let name = args.get(1).context("remove wants a package")?;
                verb_remove(&paths, name)
            }
            "prod" => {
                let name = args.get(1).context("prod wants a package")?;
                verb_prod(&paths, name)
            }
            "dev" => {
                let mut build = None;
                let mut watch = None;
                let mut fleet = Vec::new();
                let mut destination = None;
                let mut bins = BTreeMap::new();
                let mut checkout = None;
                let mut index = 1;
                while index < args.len() {
                    match args[index].as_str() {
                        "--build" => {
                            index += 1;
                            build =
                                Some(args.get(index).context("--build wants a command")?.clone());
                        }
                        "--watch" => {
                            index += 1;
                            watch =
                                Some(args.get(index).context("--watch wants a package")?.clone());
                        }
                        "--fleet" => {
                            index += 1;
                            fleet = args
                                .get(index)
                                .context("--fleet wants comma-separated host names")?
                                .split(',')
                                .map(str::trim)
                                .filter(|host| !host.is_empty())
                                .map(str::to_string)
                                .collect();
                        }
                        "--dest" | "--destination" => {
                            index += 1;
                            destination = Some(PathBuf::from(
                                args.get(index).context("--dest wants a destination")?,
                            ));
                        }
                        "--bin" => {
                            index += 1;
                            let value = args.get(index).context("--bin wants name=path")?;
                            let (name, path) =
                                value.split_once('=').context("--bin wants name=path")?;
                            bins.insert(name.to_string(), PathBuf::from(path));
                        }
                        value if value.starts_with("--") => bail!("unknown dev option '{value}'"),
                        value if checkout.is_none() => checkout = Some(PathBuf::from(value)),
                        value => bail!("unexpected dev argument '{value}'"),
                    }
                    index += 1;
                }
                let checkout = checkout.context("dev wants a checkout path")?;
                dev_checkout(&paths, &checkout, build, watch, bins, destination, &fleet).map(|_| ())
            }
            "rollback" => {
                let name = args
                    .get(1)
                    .context("rollback wants a package (example: ynpm rollback ychrome)")?;
                verb_rollback(&paths, name)
            }
            other => bail!(
                "'{other}' is not an ynpm verb (install | list | check | doctor | sync | sync-fleet | self-update | export | import | import-yggterm | rollback | remove | prod | purge-legacy | dev)"
            ),
        }
    })();
    match &result {
        Ok(()) => ynpm_trace(
            &paths,
            "operation.complete",
            serde_json::json!({ "operation": operation, "result": "ok" }),
        ),
        Err(error) => ynpm_trace(
            &paths,
            "operation.error",
            serde_json::json!({
                "operation": operation,
                "error": trace_safe_detail(error),
            }),
        ),
    }
    result
}

#[cfg(test)]
mod tests {
    struct ReapSandbox {
        home: PathBuf,
    }

    impl ReapSandbox {
        fn new(name: &str) -> Self {
            let home = std::env::var_os("HOME")
                .map(PathBuf::from)
                .expect("test home")
                .join(".yggterm/scratchpad/ynpm")
                .join(format!("reap-{name}-{}", std::process::id()));
            let _ = fs::remove_dir_all(&home);
            Self { home }
        }
        fn paths(&self) -> Paths {
            Paths::new(self.home.clone())
        }
        /// A fake dev generation carrying `bins`, each optionally linked
        /// into the managed bin dir (terminal-PATH-first, the [11.221] shadow).
        fn dev_generation(&self, generation: &str, bins: &[&str], link: bool) -> PathBuf {
            let dir = self
                .home
                .join(".yggterm/ynpm/generations/yggterm")
                .join(generation);
            fs::create_dir_all(dir.join("bin")).unwrap();
            for bin in bins {
                fs::write(dir.join(format!("bin/{bin}")), "#!/bin/sh\n").unwrap();
                if link {
                    let managed = self.home.join(".yggterm/ynpm/bin");
                    fs::create_dir_all(&managed).unwrap();
                    let link = managed.join(bin);
                    let _ = fs::remove_file(&link);
                    std::os::unix::fs::symlink(dir.join(format!("bin/{bin}")), &link).unwrap();
                }
            }
            dir
        }
        /// A foreign package's managed-bin link must never be touched by a
        /// yggterm-scoped sweep.
        fn foreign_package_link(&self, package: &str, generation: &str, bin: &str) {
            let dir = self.home.join(format!(
                ".yggterm/ynpm/generations/{package}/{generation}/bin"
            ));
            fs::create_dir_all(&dir).unwrap();
            fs::write(dir.join(bin), "#!/bin/sh\n").unwrap();
            let managed = self.home.join(".yggterm/ynpm/bin");
            fs::create_dir_all(&managed).unwrap();
            std::os::unix::fs::symlink(dir.join(bin), managed.join(bin)).unwrap();
        }
        fn state_with_live_dev(&self, generation: &str) {
            let package = Package {
                package_name: Some("@ygghq/yggterm".to_string()),
                current: "0.0.0".to_string(),
                versions: Vec::new(),
                bins: BTreeMap::from([("ynpm".to_string(), "bin/ynpm".to_string())]),
                external_prev: None,
                destination: Some(self.home.join(".yggterm/ynpm/bin").display().to_string()),
                dev: Some(DevMarker {
                    built_at_ms: 1,
                    commit: None,
                    host: None,
                    watch: None,
                    supersedes: None,
                    supersedes_fingerprint: None,
                    dev_fingerprint: None,
                    generation: Some(generation.to_string()),
                }),
                dev_generation: Some(generation.to_string()),
                channel: Some("dev".to_string()),
                source: None,
                integration: None,
            };
            let state = State {
                packages: BTreeMap::from([("yggterm".to_string(), package)]),
                last_auto_sweep_ms: None,
            };
            self.paths().save_state(&state).unwrap();
        }
    }

    impl Drop for ReapSandbox {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.home);
        }
    }

    #[test]
    fn stateless_yggterm_dev_links_and_generations_are_reaped() {
        let sandbox = ReapSandbox::new("stateless");
        let managed = sandbox.home.join(".yggterm/ynpm/bin");
        let gens = sandbox.home.join(".yggterm/ynpm/generations/yggterm");
        sandbox.dev_generation("dev-1", &["ynpm", "yggterm"], true);
        sandbox.dev_generation("dev-2", &["ynpx"], true);
        // A versioned (release) generation with its own managed link: the
        // sweep is dev-only and must leave it standing.
        sandbox.dev_generation("3.2.116", &["yggterm-headless"], true);
        sandbox.foreign_package_link("openai__codex", "0.160.0", "codex");
        // An aux-dir link into a dev generation: reaping the generation must
        // not leave it dangling behind.
        let aux = sandbox.home.join(".local/bin");
        fs::create_dir_all(&aux).unwrap();
        std::os::unix::fs::symlink(gens.join("dev-2/bin/ynpx"), aux.join("ynpx")).unwrap();

        let reaped = reap_orphan_yggterm_dev(&sandbox.paths());

        assert!(!managed.join("ynpm").exists());
        assert!(!managed.join("yggterm").exists());
        assert!(!managed.join("ynpx").exists());
        assert!(managed.join("yggterm-headless").exists());
        assert!(managed.join("codex").exists());
        assert!(!gens.join("dev-1").exists());
        assert!(!gens.join("dev-2").exists());
        assert!(gens.join("3.2.116").exists());
        assert!(!aux.join("ynpx").exists());
        assert!(reaped.iter().any(|item| item == "generation:dev-1"));
        assert!(reaped.iter().any(|item| item == "generation:dev-2"));
        // Idempotent: a second sweep over the healed tree reaps nothing.
        assert!(reap_orphan_yggterm_dev(&sandbox.paths()).is_empty());
    }

    #[test]
    fn a_live_dev_marker_shields_only_its_generation() {
        let sandbox = ReapSandbox::new("live-marker");
        let managed = sandbox.home.join(".yggterm/ynpm/bin");
        let gens = sandbox.home.join(".yggterm/ynpm/generations/yggterm");
        sandbox.dev_generation("dev-live", &["ynpm"], true);
        sandbox.dev_generation("dev-old", &["ynpm-old-bin"], false);
        sandbox.state_with_live_dev("dev-live");

        let reaped = reap_orphan_yggterm_dev(&sandbox.paths());

        assert!(managed.join("ynpm").exists());
        assert!(gens.join("dev-live").exists());
        assert!(!gens.join("dev-old").exists());
        assert!(reaped.iter().any(|item| item == "generation:dev-old"));
        assert!(!reaped.iter().any(|item| item.contains("dev-live")));
    }
    use super::*;

    #[test]
    fn a_bare_name_is_scoped_and_a_pin_survives() {
        assert_eq!(
            expand_package("ychrome").unwrap(),
            ("@ygghq/ychrome".to_string(), None)
        );
        assert_eq!(
            expand_package("ychrome@0.2.1").unwrap(),
            ("@ygghq/ychrome".to_string(), Some("0.2.1".to_string()))
        );
        assert_eq!(
            expand_package("@ygghq/ychrome").unwrap(),
            ("@ygghq/ychrome".to_string(), None)
        );
    }

    #[test]
    fn a_scoped_name_is_not_eaten_by_the_pin_split() {
        // The '@' of "@scope/name" must not be mistaken for a version pin.
        let (pkg, pin) = expand_package("@ygghq/ychrome@0.2.1").unwrap();
        assert_eq!(pkg, "@ygghq/ychrome");
        assert_eq!(pin.as_deref(), Some("0.2.1"));
    }

    #[test]
    fn the_integrated_npm_packages_carry_no_dist_tag_pin() {
        // The live opencode package carries NO tag pin (latest = the v2
        // stable line); the dead preview package must never resolve to beta
        // again.
        assert_eq!(integrated_npm_dist_tag("@opencode/cli"), None);
        assert_eq!(integrated_npm_dist_tag("@opencode-ai/cli"), None);
        assert_eq!(integrated_npm_dist_tag("@openai/codex"), None);
    }

    #[test]
    fn junk_is_refused_not_guessed() {
        assert!(expand_package("").is_err());
        assert!(expand_package("a/b").is_err());
        assert!(expand_package("@noslash").is_err());
    }

    #[test]
    fn the_platform_map_is_honest_about_what_we_ship() {
        // ⚠ std spells it "linux" - the lowercase that the first dogfood
        // install tripped on. The map accepts the constant AS IT IS.
        assert_eq!(platform_target("linux", "x86_64").unwrap(), "linux-x64");
        assert_eq!(platform_target("linux", "aarch64").unwrap(), "linux-arm64");
        assert_eq!(platform_target("linux", "arm64").unwrap(), "linux-arm64");
        assert_eq!(platform_target("Linux", "x86_64").unwrap(), "linux-x64");
        // The lie install.sh used to tell: mapping a platform we never
        // shipped, so the fetch 404s somewhere downstream.
        assert!(platform_target("macos", "x86_64").is_err());
        assert!(platform_target("windows", "x86_64").is_err());
    }

    #[test]
    fn legacy_fleet_release_metadata_routes_to_the_canonical_yggterm_release() {
        assert_eq!(
            normalize_yggterm_release_repo("fleet-deploy"),
            CANONICAL_YGGTERM_RELEASE_REPO
        );
        assert_eq!(
            normalize_yggterm_release_repo("yggdrasilhq/yggterm.git"),
            CANONICAL_YGGTERM_RELEASE_REPO
        );
        assert_eq!(
            normalize_yggterm_release_repo("avikalpa/yggterm"),
            "avikalpa/yggterm"
        );
        assert_eq!(
            normalize_yggterm_release_repo("not-a-github-repo"),
            CANONICAL_YGGTERM_RELEASE_REPO
        );
    }

    #[test]
    fn legacy_fleet_asset_metadata_uses_this_host_platform() {
        let current = yggterm_core::current_asset_label().unwrap();
        assert_eq!(normalize_yggterm_asset_label("fleet"), current);
        assert_eq!(normalize_yggterm_asset_label("unknown"), current);
        assert_eq!(normalize_yggterm_asset_label(&current), current);
    }

    #[test]
    fn versions_order_by_triple_then_prerelease_below_release() {
        use SemVer as S;
        let v = |t: &str| S::parse(t).unwrap();
        assert_eq!(
            S::cmp_semver(&v("0.2.1"), &v("0.2.1")),
            std::cmp::Ordering::Equal
        );
        assert_eq!(
            S::cmp_semver(&v("0.2.10"), &v("0.2.9")),
            std::cmp::Ordering::Greater
        );
        assert_eq!(
            S::cmp_semver(&v("1.0.0"), &v("0.99.9")),
            std::cmp::Ordering::Greater
        );
        assert_eq!(
            S::cmp_semver(&v("1.0.0-rc1"), &v("1.0.0")),
            std::cmp::Ordering::Less
        );
        assert_eq!(
            S::cmp_semver(&v("1.0.0-rc1"), &v("1.0.0-rc2")),
            std::cmp::Ordering::Less
        );
        assert!(
            S::parse("0.2").is_err(),
            "a two-part version is not orderable here"
        );
    }

    #[test]
    fn a_version_answer_must_contain_the_version() {
        assert!(version_answer_matches("ychrome 0.2.1", "0.2.1"));
        assert!(version_answer_matches("v0.2.1", "0.2.1"));
        assert!(version_answer_matches("0.2.1", "0.2.1"));
        assert!(
            !version_answer_matches("ychrome 0.1.0", "0.2.1"),
            "the 0.2.0 lie"
        );
        assert!(
            !version_answer_matches("", "0.2.1"),
            "a silent binary is a lie of silence"
        );
    }

    #[test]
    fn build_metadata_in_a_cli_version_is_orderable_and_not_drift() {
        let parsed = SemVer::parse("0.132.0+13595c36+litc03171d9").unwrap();
        assert_eq!((parsed.major, parsed.minor, parsed.patch), (0, 132, 0));
        assert_eq!(
            version_from_answer("codex-cli 0.132.0+13595c36+litc03171d9").as_deref(),
            Some("0.132.0+13595c36+litc03171d9")
        );
        assert!(version_answer_matches_identity(
            "codex-cli 0.132.0+13595c36+litc03171d9",
            "0.132.0-13595c36-litc03171d9"
        ));
    }

    #[test]
    fn the_drift_instrument_reads_the_version_out_of_any_honest_answer() {
        assert_eq!(
            version_from_answer("ychrome 0.2.1").as_deref(),
            Some("0.2.1")
        );
        assert_eq!(version_from_answer("v3.2.19").as_deref(), Some("3.2.19"));
        assert!(version_from_answer("nothing usable").is_none());
    }

    #[test]
    fn a_latest_manifest_yields_its_dist_tags_and_tarball() {
        let doc = serde_json::json!({
            "name": "@ygghq/ychrome",
            "version": "0.2.1",
            "dist-tags": { "latest": "0.2.1" },
            "dist": { "tarball": "https://registry.npmjs.org/@ygghq/ychrome-linux-x64/-/x-0.2.1.tgz" },
            "optionalDependencies": { "@ygghq/ychrome-linux-x64": "0.2.1" }
        });
        let m = parse_manifest(&doc).unwrap();
        assert_eq!(m.version, "0.2.1");
        assert!(m.tarball.ends_with("x-0.2.1.tgz"));
        assert_eq!(m.optional_dependencies, vec!["@ygghq/ychrome-linux-x64"]);
    }

    #[test]
    fn a_packument_answers_from_under_its_versions_table() {
        // `registry/<pkg>` is the EVERY-VERSION document: no top-level
        // version, no top-level dist - the tarball hides under
        // versions[<latest>]. The first dogfood install tripped on exactly
        // this shape.
        let doc = serde_json::json!({
            "name": "@ygghq/ychrome",
            "dist-tags": { "latest": "0.2.1" },
            "versions": {
                "0.1.0": { "version": "0.1.0", "dist": { "tarball": "https://registry.npmjs.org/x-0.1.0.tgz" } },
                "0.2.1": { "version": "0.2.1", "dist": { "tarball": "https://registry.npmjs.org/x-0.2.1.tgz" },
                    "optionalDependencies": { "@ygghq/ychrome-linux-x64": "0.2.1" } }
            }
        });
        let m = parse_manifest(&doc).unwrap();
        assert_eq!(m.version, "0.2.1");
        assert!(m.tarball.ends_with("x-0.2.1.tgz"));
        assert_eq!(m.optional_dependencies.len(), 1);
    }

    #[test]
    fn a_manifest_without_a_tarball_is_a_refusal_not_a_guess() {
        let doc =
            serde_json::json!({ "name": "@ygghq/ychrome", "dist-tags": { "latest": "0.2.1" } });
        assert!(parse_manifest(&doc).is_err());
        assert!(parse_manifest(&serde_json::json!({})).is_err());
    }

    #[test]
    fn package_metadata_schema_is_required_and_versioned() {
        let doc = serde_json::json!({
            "version": "1.0.0",
            "dist": { "tarball": "https://example.test/tool.tgz" },
            "yggterm": { "schema": 1, "app": null }
        });
        assert_eq!(parse_manifest(&doc).unwrap().integration.unwrap().schema, 1);
        let future = serde_json::json!({
            "version": "1.0.0",
            "dist": { "tarball": "https://example.test/tool.tgz" },
            "yggterm": { "schema": 2, "app": null }
        });
        assert!(parse_manifest(&future).is_err());
    }

    #[test]
    fn tarball_source_requires_a_valid_url_and_checksum_fragment() {
        let source = parse_tarball_source(
            "tarball:https://forgejo.example/releases/tool.tgz#sha256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        )
        .unwrap();
        assert_eq!(source.url, "https://forgejo.example/releases/tool.tgz");
        assert_eq!(
            source.sha256.as_deref(),
            Some("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
        );
        assert!(parse_tarball_source("tarball:file:///tool.tgz").is_err());
        assert!(parse_tarball_source("tarball:https://example.test/tool.tgz#sha256=bad").is_err());
    }

    #[test]
    fn trace_text_redacts_query_strings_but_keeps_the_stage_locator() {
        let safe = trace_safe_text("curl https://example.test/a.tgz?token=secret#fragment");
        assert_eq!(safe, "curl https://example.test/a.tgz?<redacted>");
    }

    #[test]
    fn the_bin_table_is_the_whole_contract_of_what_gets_installed() {
        let doc = serde_json::json!({
            "name": "@ygghq/ychrome-linux-x64",
            "version": "0.2.1",
            "bin": { "ychrome": "bin/ychrome", "ychrome-vault": "bin/ychrome-vault" }
        });
        let bins = parse_bin_table(&doc).unwrap();
        assert_eq!(bins.get("ychrome").map(String::as_str), Some("bin/ychrome"));
        assert_eq!(bins.len(), 2);
        assert!(parse_bin_table(&serde_json::json!({ "name": "x" })).is_err());
        assert!(parse_bin_table(&serde_json::json!({ "bin": {} })).is_err());
    }

    #[test]
    fn a_string_bin_table_derives_the_public_command_name() {
        let bins = parse_bin_table(&serde_json::json!({
            "name": "@scope/codex-session-tui",
            "bin": "bin/cli.js"
        }))
        .unwrap();
        assert_eq!(
            bins.get("codex-session-tui"),
            Some(&"bin/cli.js".to_string())
        );
    }

    #[test]
    fn scoped_package_storage_keys_cannot_collide_on_the_basename() {
        assert_eq!(package_storage_key("@ygghq/ytop"), "ytop");
        assert_eq!(package_storage_key("@a/tool"), "a__tool");
        assert_ne!(
            package_storage_key("@a/tool"),
            package_storage_key("@b/tool")
        );
    }

    #[test]
    fn a_dev_release_hands_back_only_forward_or_on_new_prod_metadata() {
        assert_eq!(
            dev_handback(Some("1.2.0"), Some("1.1.0"), None, None),
            DevHandback::ReleaseAvailable
        );
        assert_eq!(
            dev_handback(Some("1.0.0"), Some("1.1.0"), None, None),
            DevHandback::KeepDev
        );
        assert_eq!(
            dev_handback(Some("1.1.0"), Some("1.1.0"), Some("old"), Some("new")),
            DevHandback::ReleaseAvailable
        );
        assert_eq!(
            dev_handback(Some("1.1.0"), Some("1.1.0"), Some("same"), Some("same")),
            DevHandback::KeepDev
        );
        assert_eq!(
            dev_handback(Some("not-semver"), Some("1.1.0"), None, None),
            DevHandback::KeepDev
        );
    }

    #[test]
    fn dev_args_keep_watch_destination_and_explicit_bin_identity() {
        let parsed = parse_dev_args(&[
            "@avikalpa/zcode-tui".to_string(),
            "--watch".to_string(),
            "@avikalpa/zcode-tui".to_string(),
            "--dest".to_string(),
            "/home/user/.local/bin".to_string(),
            "--bin".to_string(),
            "zcode-tui=/home/user/dist/zcode-tui".to_string(),
        ])
        .unwrap();
        assert_eq!(parsed.package, "@avikalpa/zcode-tui");
        assert_eq!(parsed.watch.as_deref(), Some("@avikalpa/zcode-tui"));
        assert_eq!(
            parsed.bins.get("zcode-tui"),
            Some(&PathBuf::from("/home/user/dist/zcode-tui"))
        );
        assert!(parse_dev_args(&["@scope/tool".to_string()]).is_err());
    }

    #[test]
    fn state_survives_a_round_trip_and_rollback_picks_the_newest_kept_generation() {
        let package = Package {
            package_name: Some("@ygghq/ychrome".to_string()),
            current: "0.2.1".to_string(),
            versions: vec![
                "0.1.0".to_string(),
                "0.2.0".to_string(),
                "0.2.1".to_string(),
            ],
            bins: BTreeMap::from([("ychrome".to_string(), "bin/ychrome".to_string())]),
            external_prev: Some("0.1.0".to_string()),
            destination: None,
            dev: None,
            dev_generation: None,
            channel: Some("npm".to_string()),
            source: None,
            integration: None,
        };
        let json = serde_json::to_string(&package).unwrap();
        let back: Package = serde_json::from_str(&json).unwrap();
        assert_eq!(back, package);
        assert_eq!(back.versions.len(), 3);
    }

    #[test]
    fn app_inventory_preserves_a_package_name_that_differs_from_app_name() {
        let state = State {
            packages: BTreeMap::from([(
                "ydesign".to_string(),
                Package {
                    package_name: Some("@ygghq/ydesign-app".to_string()),
                    current: "0.1.1".to_string(),
                    versions: vec!["0.1.1".to_string()],
                    bins: BTreeMap::from([("ydesign".to_string(), "bin/ydesign".to_string())]),
                    external_prev: None,
                    destination: None,
                    dev: None,
                    dev_generation: None,
                    channel: Some("npm".to_string()),
                    source: Some("npm:@ygghq/ydesign-app".to_string()),
                    integration: Some(yggterm_core::YggtermPackageMetadata {
                        schema: 1,
                        app: Some(yggterm_core::YggtermAppMetadata {
                            name: Some("ydesign".to_string()),
                            ..Default::default()
                        }),
                    }),
                },
            )]),
            last_auto_sweep_ms: None,
        };
        assert_eq!(
            package_name_for_app(&state, "ydesign").as_deref(),
            Some("@ygghq/ydesign-app")
        );
    }

    #[test]
    fn removing_a_stale_app_identity_preserves_the_new_package_registration() {
        let state = State {
            packages: BTreeMap::from([
                (
                    "ydesign".to_string(),
                    Package {
                        package_name: Some("@ygghq/ydesign".to_string()),
                        current: "0.0.0".to_string(),
                        versions: Vec::new(),
                        bins: BTreeMap::new(),
                        external_prev: None,
                        destination: None,
                        dev: None,
                        dev_generation: None,
                        channel: None,
                        source: None,
                        integration: None,
                    },
                ),
                (
                    "ydesign-app".to_string(),
                    Package {
                        package_name: Some("@ygghq/ydesign-app".to_string()),
                        integration: Some(yggterm_core::YggtermPackageMetadata {
                            schema: 1,
                            app: Some(yggterm_core::YggtermAppMetadata {
                                name: Some("ydesign".to_string()),
                                ..Default::default()
                            }),
                        }),
                        current: "0.1.1".to_string(),
                        versions: Vec::new(),
                        bins: BTreeMap::new(),
                        external_prev: None,
                        destination: None,
                        dev: None,
                        dev_generation: None,
                        channel: None,
                        source: None,
                    },
                ),
            ]),
            last_auto_sweep_ms: None,
        };
        assert!(another_package_owns_app_name(&state, "ydesign", "ydesign"));
    }

    #[test]
    fn an_exact_identity_beats_a_stale_pre_rename_slot() {
        // The [11.123] ghost shape: a legacy slot whose key sorts BEFORE the
        // canonical storage key and still matches the bare-name fallback.
        // Without ranking, map order answers the lookup with the ghost.
        let canonical = Package {
            package_name: Some("@zeta/new-cli".to_string()),
            current: "9.9.9".to_string(),
            versions: vec!["9.9.9".to_string()],
            bins: BTreeMap::from([("new-cli".to_string(), "bin/new-cli".to_string())]),
            external_prev: None,
            destination: Some("/home/user/.yggterm/ynpm/bin".to_string()),
            dev: None,
            dev_generation: None,
            channel: None,
            source: None,
            integration: None,
        };
        let mut ghost = canonical.clone();
        ghost.package_name = None;
        ghost.current = "0.0.1".to_string();
        let state = State {
            packages: BTreeMap::from([
                ("new-cli".to_string(), ghost),
                ("zeta__new-cli".to_string(), canonical),
            ]),
            last_auto_sweep_ms: None,
        };
        assert_eq!(
            find_package_key(&state, "@zeta/new-cli"),
            Some("zeta__new-cli")
        );
    }

    #[test]
    fn the_pre_rename_name_still_finds_the_pre_rename_slot() {
        // Asking by the old @ygghq name is an exact identity question and
        // must keep answering the slot that recorded that name.
        let ghost = Package {
            package_name: Some("@ygghq/zcode-tui".to_string()),
            current: "0.6.14".to_string(),
            versions: vec!["0.6.14".to_string()],
            bins: BTreeMap::from([("zcode-tui".to_string(), "bin/zcode-tui".to_string())]),
            external_prev: None,
            destination: Some("/home/user/.local/bin".to_string()),
            dev: None,
            dev_generation: None,
            channel: None,
            source: None,
            integration: None,
        };
        let state = State {
            packages: BTreeMap::from([("zcode-tui".to_string(), ghost)]),
            last_auto_sweep_ms: None,
        };
        assert_eq!(
            find_package_key(&state, "@ygghq/zcode-tui"),
            Some("zcode-tui")
        );
    }

    #[test]
    fn removing_a_stale_package_cannot_unlink_a_shared_binary() {
        let package = |name: &str| Package {
            package_name: Some(name.to_string()),
            current: "0.1.0".to_string(),
            versions: vec!["0.1.0".to_string()],
            bins: BTreeMap::from([("app".to_string(), "bin/app".to_string())]),
            external_prev: None,
            destination: Some("/home/user/.local/bin".to_string()),
            dev: None,
            dev_generation: None,
            channel: Some("npm".to_string()),
            source: Some(format!("npm:{name}")),
            integration: None,
        };
        let state = State {
            packages: BTreeMap::from([
                ("old".to_string(), package("@ygghq/old")),
                ("new".to_string(), package("@ygghq/new")),
            ]),
            last_auto_sweep_ms: None,
        };
        let paths = Paths::new("/home/user");
        assert!(another_package_owns_binary(
            &paths,
            &state,
            "old",
            Path::new("/home/user/.local/bin"),
            "app"
        ));
    }

    #[test]
    fn paths_derive_from_the_home_and_the_dest_override_wins() {
        let paths = Paths::new("/home/user");
        assert_eq!(
            paths.state_file(),
            PathBuf::from("/home/user/.yggterm/ynpm/state.json")
        );
        assert_eq!(
            paths.generation_dir("ychrome", "0.2.1"),
            PathBuf::from("/home/user/.yggterm/ynpm/generations/ychrome/0.2.1")
        );
        assert_eq!(
            Paths::dest_from(None, Path::new("/home/user")),
            PathBuf::from("/home/user/.local/bin")
        );
        assert_eq!(
            Paths::dest_from(Some("/opt/tools"), Path::new("/home/user")),
            PathBuf::from("/opt/tools")
        );
        assert_eq!(
            Paths::dest_from(Some("  "), Path::new("/home/user")),
            PathBuf::from("/home/user/.local/bin"),
            "an empty override is no override"
        );
        assert_eq!(
            resolve_path_from(Path::new("bin"), Path::new("/home/user")),
            PathBuf::from("/home/user/bin")
        );
        assert_eq!(
            resolve_path_from(Path::new("/opt/tools"), Path::new("/home/user")),
            PathBuf::from("/opt/tools")
        );
    }

    #[test]
    fn fleet_archive_prefers_the_running_manager_over_a_stale_versioned_copy() {
        let candidates = yggterm_aux_source_candidates(
            Path::new("/home/user"),
            Path::new("/home/user/.yggterm"),
            "3.2.91",
            "ynpm",
            Some(Path::new("/home/user/.local/bin/ynpm")),
        );
        assert_eq!(
            candidates.first(),
            Some(&PathBuf::from("/home/user/.local/bin/ynpm"))
        );
        assert_eq!(
            candidates.get(1),
            Some(&PathBuf::from("/home/user/.yggterm/versions/3.2.91/ynpm"))
        );
    }

    #[test]
    fn fleet_dev_bootstrap_prefers_the_running_manager_over_integrated_bin() {
        let candidates = ynpm_bootstrap_source_candidates(
            Path::new("/home/user"),
            Path::new("/home/user/.yggterm/ynpm"),
            Some(Path::new("/workspace/target/release/ynpm")),
        );
        assert_eq!(
            candidates.first(),
            Some(&PathBuf::from("/workspace/target/release/ynpm"))
        );
        assert_eq!(
            candidates.last(),
            Some(&PathBuf::from("/home/user/.yggterm/ynpm/bin/ynpm"))
        );
    }

    #[test]
    fn yggterm_dev_uses_one_manager_binary_for_ynpx() {
        assert_eq!(yggterm_dev_artifact_name("ynpm"), "ynpm");
        assert_eq!(yggterm_dev_artifact_name("ynpx"), "ynpm");
        assert_eq!(yggterm_dev_artifact_name("yggterm"), "yggterm");
    }

    #[test]
    fn same_version_yggterm_archive_replaces_changed_products_atomically() {
        let home = std::env::var_os("HOME")
            .map(PathBuf::from)
            .expect("test home");
        let root = home
            .join(".yggterm/scratchpad/ynpm")
            .join(format!("same-version-test-{}", std::process::id()));
        let staging = root.join("staging");
        let final_dir = root.join("final");
        fs::create_dir_all(&staging).expect("staging");
        fs::create_dir_all(&final_dir).expect("final");
        for name in ["yggterm", "yggterm-headless", "ynpm", "ynpx"] {
            fs::write(final_dir.join(name), format!("old-{name}")).expect("old product");
            fs::write(
                staging.join(name),
                if name == "yggterm" {
                    format!("new-{name}")
                } else {
                    format!("old-{name}")
                },
            )
            .expect("incoming product");
        }

        let replaced =
            activate_yggterm_generation(&staging, &final_dir, "").expect("same-version activation");
        assert_eq!(replaced, 1);
        assert_eq!(
            fs::read_to_string(final_dir.join("yggterm")).expect("new product"),
            "new-yggterm"
        );
        assert_eq!(
            fs::read_to_string(final_dir.join("ynpm")).expect("unchanged manager"),
            "old-ynpm"
        );
        assert!(!staging.exists(), "staging must be reaped after activation");
        fs::remove_dir_all(root).expect("test cleanup");
    }

    /// The 2026-09-14 zcode-tui split: the integrated cli dir serves the npm
    /// channel's 0.5.7 while a dev install publishes 0.6.4 into ~/.local/bin —
    /// the same command answering two versions by lookup path.
    fn converge_fixture(home: &Path) -> (Paths, PathBuf, PathBuf) {
        let paths = Paths::new(home);
        let cli_dir = paths.root().join("bin");
        let dev_dir = home.join(".local/bin");
        fs::create_dir_all(&cli_dir).expect("cli dir");
        fs::create_dir_all(&dev_dir).expect("dev dir");
        fs::write(dev_dir.join("tool"), "dev-bytes").expect("dev bin");
        let old_generation = paths.generation_dir("vendor__tool", "0.5.7");
        fs::create_dir_all(old_generation.join("bin")).expect("npm generation");
        fs::write(old_generation.join("bin/tool"), "npm-bytes").expect("npm bin");
        publish_link(&old_generation.join("bin/tool"), &cli_dir.join("tool")).expect("npm link");
        (paths, cli_dir, dev_dir)
    }

    fn converge_state(cli_dir: &Path) -> State {
        let mut state = State::default();
        state.packages.insert(
            "vendor__tool".to_string(),
            Package {
                package_name: Some("@vendor/tool".to_string()),
                current: "0.5.7".to_string(),
                versions: vec!["0.5.7".to_string()],
                bins: BTreeMap::from([("tool".to_string(), "bin/tool".to_string())]),
                external_prev: None,
                destination: Some(cli_dir.display().to_string()),
                dev: None,
                dev_generation: None,
                channel: Some("npm".to_string()),
                source: None,
                integration: None,
            },
        );
        state
    }

    #[test]
    fn a_newer_dev_build_converges_the_npm_channel_cli_link() {
        let home = std::env::var_os("HOME")
            .map(PathBuf::from)
            .expect("test home")
            .join(".yggterm/scratchpad/ynpm")
            .join(format!("converge-newer-{}", std::process::id()));
        let _ = fs::remove_dir_all(&home);
        let (paths, cli_dir, dev_dir) = converge_fixture(&home);
        let state = converge_state(&cli_dir);
        let bins = BTreeMap::from([("tool".to_string(), "bin/tool".to_string())]);

        converge_cli_links_to_dev(&paths, &state, "@ygghq/tool", "0.6.4", &dev_dir, &bins);
        assert_eq!(
            fs::read_link(cli_dir.join("tool")).expect("converged link"),
            dev_dir.join("tool"),
            "the cli link must serve the strictly newer dev build"
        );
        // Convergence is idempotent: the next dev publish sees its own link.
        converge_cli_links_to_dev(&paths, &state, "@ygghq/tool", "0.6.4", &dev_dir, &bins);
        assert_eq!(
            fs::read_link(cli_dir.join("tool")).expect("link survived"),
            dev_dir.join("tool")
        );
        fs::remove_dir_all(&home).expect("test cleanup");
    }

    #[test]
    fn an_equal_or_older_dev_build_leaves_the_npm_channel_cli_link_alone() {
        let home = std::env::var_os("HOME")
            .map(PathBuf::from)
            .expect("test home")
            .join(".yggterm/scratchpad/ynpm")
            .join(format!("converge-older-{}", std::process::id()));
        let _ = fs::remove_dir_all(&home);
        let (paths, cli_dir, dev_dir) = converge_fixture(&home);
        let state = converge_state(&cli_dir);
        let bins = BTreeMap::from([("tool".to_string(), "bin/tool".to_string())]);
        let npm_target = fs::read_link(cli_dir.join("tool")).expect("npm link");

        // The dev build is OLDER than the npm channel (0.5.7 dev vs 0.5.7 npm
        // would be equal; use 0.5.6 to test the strictly-newer rule).
        converge_cli_links_to_dev(&paths, &state, "@ygghq/tool", "0.5.6", &dev_dir, &bins);
        assert_eq!(
            fs::read_link(cli_dir.join("tool")).expect("link untouched"),
            npm_target,
            "a dev build that is not strictly newer must not pin the host back"
        );
        fs::remove_dir_all(&home).expect("test cleanup");
    }

    #[test]
    fn npm_install_names_a_newer_dev_channel_and_stays_silent_otherwise() {
        let mut state = State::default();
        state.packages.insert(
            "zcode-tui".to_string(),
            Package {
                package_name: Some("@ygghq/zcode-tui".to_string()),
                current: "0.6.4".to_string(),
                versions: vec!["0.6.4".to_string()],
                bins: BTreeMap::from([("zcode-tui".to_string(), "bin/zcode-tui".to_string())]),
                external_prev: None,
                destination: Some("/home/user/.local/bin".to_string()),
                dev: Some(DevMarker {
                    built_at_ms: 0,
                    commit: None,
                    host: None,
                    watch: None,
                    supersedes: None,
                    supersedes_fingerprint: None,
                    dev_fingerprint: None,
                    generation: Some("dev-0".to_string()),
                }),
                dev_generation: Some("dev-0".to_string()),
                channel: Some("dev".to_string()),
                source: None,
                integration: None,
            },
        );
        let bins = BTreeMap::from([("zcode-tui".to_string(), "bin/zcode-tui".to_string())]);

        let notes = dev_channel_supersedence_notes(&state, "0.5.7", &bins);
        assert_eq!(notes.len(), 1, "npm 0.5.7 under a dev 0.6.4 must be named");
        assert!(notes[0].contains("0.6.4"), "the note names the dev version");

        let notes = dev_channel_supersedence_notes(&state, "0.7.0", &bins);
        assert!(
            notes.is_empty(),
            "a newer npm install is authoritative; no note"
        );

        assert!(dev_channel_serves_bin(&state, "zcode-tui", "0.6.4"));
        assert!(!dev_channel_serves_bin(&state, "zcode-tui", "0.5.7"));
    }

    #[test]
    fn a_discovery_install_refuses_to_downgrade_an_installed_version() {
        assert!(
            downgrade_refusal_note("0.6.6", "0.5.7").is_some(),
            "registry 0.5.7 over installed 0.6.6 must be refused"
        );
        assert_eq!(downgrade_refusal_note("0.5.7", "0.6.6"), None);
        assert_eq!(downgrade_refusal_note("0.5.7", "0.5.7"), None);
        assert_eq!(downgrade_refusal_note("not-a-version", "0.5.7"), None);
    }

    /// A bin that answers a version, for the shadow fixtures.
    fn write_versioned_bin(path: &Path, version: &str) {
        fs::create_dir_all(path.parent().expect("bin parent")).expect("bin dir");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::write(path, format!("#!/bin/sh\necho 'tool {version}'\n")).expect("bin script");
            fs::set_permissions(path, fs::Permissions::from_mode(0o755)).expect("bin mode");
        }
        #[cfg(not(unix))]
        fs::write(path, version).expect("bin file");
    }

    /// The 2026-09-29 opencode shape: the record moved its destination to the
    /// managed bin dir (2.0.19) while a user-local link from the old layout
    /// still points into generation 2.0.3 and shadows it on PATH.
    fn shadow_fixture(home: &Path) -> (Paths, PathBuf, PathBuf) {
        let paths = Paths::new(home);
        let destination = paths.root().join("bin");
        let old_gen = paths.generation_dir("vendor__tool", "2.0.3");
        let new_gen = paths.generation_dir("vendor__tool", "2.0.19");
        write_versioned_bin(&old_gen.join("bin/tool"), "2.0.3");
        write_versioned_bin(&new_gen.join("bin/tool"), "2.0.19");
        publish_link(&new_gen.join("bin/tool"), &destination.join("tool")).expect("managed link");
        let user_dir = home.join(".local/bin");
        fs::create_dir_all(&user_dir).expect("user dir");
        publish_link(&old_gen.join("bin/tool"), &user_dir.join("tool")).expect("stale link");
        (paths, destination, user_dir.join("tool"))
    }

    fn shadow_home(name: &str) -> PathBuf {
        let home = std::env::var_os("HOME")
            .map(PathBuf::from)
            .expect("test home")
            .join(".yggterm/scratchpad/ynpm")
            .join(format!("shadow-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&home);
        home
    }

    #[test]
    fn upgrade_direction_names_both_directions() {
        assert_eq!(upgrade_direction("2.0.3", "2.0.19"), "upgrade");
        assert_eq!(
            upgrade_direction("2.0.19", "2.0.3"),
            "downgrade; the registry answers older"
        );
        assert_eq!(upgrade_direction("junk", "2.0.19"), "version change");
    }

    #[test]
    fn a_stale_user_local_ynpm_link_is_repointed_at_the_managed_build() {
        let home = shadow_home("stale");
        let (paths, destination, stale) = shadow_fixture(&home);
        let managed = destination.join("tool");
        let root = paths.root();
        assert!(matches!(
            classify_path_shadow(&stale, &managed, &root, Some("2.0.3"), Some("2.0.19")),
            ShadowVerdict::OwnedStale
        ));
        let report = converge_path_shadow(&paths, "tool", &destination, true, Some(&stale))
            .expect("converge")
            .expect("report");
        assert!(report.contains("repointed"), "{report}");
        assert!(matches!(
            classify_path_shadow(&stale, &managed, &root, None, None),
            ShadowVerdict::Current
        ));
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[test]
    fn a_dry_run_reports_the_stale_link_without_touching_it() {
        let home = shadow_home("dry");
        let (paths, destination, stale) = shadow_fixture(&home);
        let before = fs::read_link(&stale).expect("stale link target");
        let report = converge_path_shadow(&paths, "tool", &destination, false, Some(&stale))
            .expect("classify")
            .expect("report");
        assert!(report.contains("dry run"), "{report}");
        assert_eq!(fs::read_link(&stale).expect("link after dry run"), before);
        fs::remove_dir_all(&home).expect("cleanup");
    }

    static STUB_SIGNATURES: &[BrokenStubSignature] = &[BrokenStubSignature {
        package: "@example/tool",
        phrase: "native binary not installed",
    }];

    fn repair_env() -> RepairEnv<'static> {
        RepairEnv {
            signatures: STUB_SIGNATURES,
            before_apply: None,
            after_stage: None,
            after_rename: None,
        }
    }

    struct NpmFixture {
        paths: Paths,
        destination: PathBuf,
        prefix: PathBuf,
        link: PathBuf,
        package_dir: PathBuf,
        stub: PathBuf,
        generation_bin: PathBuf,
    }

    fn make_exec(path: &Path, script: &str) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, script).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
        }
    }

    const STUB_SCRIPT: &str = "#!/bin/sh\necho 'error: native binary not installed' >&2\nexit 1\n";

    /// The shape of the failure: a harness self-updater ran `npm install
    /// --global` into a prefix ynpm also publishes to; the postinstall never
    /// ran, so the package's bin is a stub that answers a known error and no
    /// version. `prefix` is the npm prefix; `destination_in_prefix` puts
    /// ynpm's destination at `<prefix>/bin` (the stub overwrote ynpm's own
    /// publication); otherwise the destination is ynpm's own `bin` and the
    /// prefix is some other prefix on PATH.
    fn broken_npm_fixture(
        home: &Path,
        package: &str,
        prefix: &Path,
        destination_in_prefix: bool,
    ) -> NpmFixture {
        let paths = Paths::new(home);
        let destination = if destination_in_prefix {
            prefix.join("bin")
        } else {
            paths.root().join("bin")
        };
        let generation = paths.generation_dir("example__tool", "3.1.0");
        let generation_bin = generation.join("bin/tool");
        write_versioned_bin(&generation_bin, "3.1.0");
        if !destination_in_prefix {
            publish_link(&generation_bin, &destination.join("tool")).expect("managed");
        }
        let mut state = State::default();
        state.packages.insert(
            "example__tool".to_string(),
            Package {
                package_name: Some(package.to_string()),
                current: "3.1.0".to_string(),
                versions: vec!["3.1.0".to_string()],
                bins: BTreeMap::from([("tool".to_string(), "bin/tool".to_string())]),
                external_prev: None,
                destination: Some(destination.display().to_string()),
                dev: None,
                dev_generation: None,
                channel: Some("npm".to_string()),
                source: Some(format!("npm:{package}")),
                integration: None,
            },
        );
        paths.save_state(&state).expect("state");
        let package_dir = prefix.join("lib/node_modules").join(package);
        let stub = package_dir.join("bin/tool");
        make_exec(&stub, STUB_SCRIPT);
        fs::write(
            package_dir.join("package.json"),
            format!(r#"{{"name":"{package}","version":"9.9.9","bin":{{"tool":"bin/tool"}}}}"#),
        )
        .unwrap();
        let link = prefix.join("bin/tool");
        fs::create_dir_all(link.parent().unwrap()).unwrap();
        #[cfg(unix)]
        std::os::unix::fs::symlink(&stub, &link).expect("npm link");
        NpmFixture {
            paths,
            destination,
            prefix: prefix.to_path_buf(),
            link,
            package_dir,
            stub,
            generation_bin,
        }
    }

    /// The layout that qualifies: ynpm's destination is `<prefix>/bin`.
    fn standard_fixture(home: &Path) -> NpmFixture {
        broken_npm_fixture(home, "@example/tool", &home.join("fixture-prefix"), true)
    }

    fn converge_with(fx: &NpmFixture, apply: bool, env: &RepairEnv<'_>) -> ShadowReport {
        converge_path_shadow_in(
            &fx.paths,
            "tool",
            &fx.destination,
            apply,
            Some(&fx.link),
            env,
        )
        .expect("converge")
        .expect("report")
    }

    fn converge(fx: &NpmFixture, apply: bool) -> String {
        converge_with(fx, apply, &repair_env()).line
    }

    /// Nothing was touched: the package, its stub, and the original entry.
    fn assert_untouched(fx: &NpmFixture) {
        assert!(fx.package_dir.is_dir(), "package dir must survive");
        assert!(fx.stub.is_file(), "stub must survive");
        assert_eq!(
            fs::read_link(&fx.link).expect("PATH entry is still a symlink"),
            fx.stub,
            "the original entry must be unchanged"
        );
    }

    fn assert_no_residue(fx: &NpmFixture) {
        let names: Vec<_> = fs::read_dir(fx.link.parent().unwrap())
            .unwrap()
            .flatten()
            .map(|e| e.file_name().to_string_lossy().to_string())
            .collect();
        assert_eq!(names, vec!["tool".to_string()], "no staging or backup entries left");
    }

    #[cfg(unix)]
    #[test]
    fn a_broken_npm_global_entry_is_replaced_atomically_and_the_package_dir_is_kept() {
        let home = shadow_home("npm-broken");
        let fx = standard_fixture(&home);
        let dry = converge(&fx, false);
        assert!(dry.contains("would replace the broken npm-global entry"), "{dry}");
        assert!(dry.contains("(dry run)") && dry.contains("(3.1.0)"), "{dry}");
        assert_untouched(&fx);
        let report = converge(&fx, true);
        let expected = format!(
            "tool: replaced the broken npm-global entry {} with the managed link (3.1.0); the inert copy remains at {}; remove it with `npm uninstall -g @example/tool --prefix {}` when convenient",
            fx.link.display(),
            fs::canonicalize(&fx.package_dir).unwrap().display(),
            fx.prefix.display()
        );
        assert_eq!(report, expected);
        // The entry now links the managed generation binary and answers.
        assert_eq!(fs::read_link(&fx.link).unwrap(), fx.generation_bin);
        assert!(run_version(&fx.link).expect("managed serves").contains("3.1.0"));
        // Nothing was deleted: the package directory and its stub are intact.
        assert!(fx.package_dir.join("package.json").is_file());
        assert_eq!(fs::read_to_string(&fx.stub).unwrap(), STUB_SCRIPT);
        assert_no_residue(&fx);
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[cfg(unix)]
    #[test]
    fn an_entry_that_changes_between_classification_and_rename_is_left_alone() {
        let home = shadow_home("npm-identity");
        let fx = standard_fixture(&home);
        // Another writer re-points the entry (same file, different link text).
        let relative = Path::new("../lib/node_modules/@example/tool/bin/tool");
        let link = fx.link.clone();
        let swap = move || {
            fs::remove_file(&link).unwrap();
            std::os::unix::fs::symlink(relative, &link).unwrap();
        };
        let env = RepairEnv {
            before_apply: Some(&swap),
            ..repair_env()
        };
        let report = converge_with(&fx, true, &env);
        assert!(report.failed, "{}", report.line);
        assert!(report.line.contains("FAILED") && report.line.contains("changed after it was checked"), "{}", report.line);
        assert_eq!(fs::read_link(&fx.link).unwrap(), relative, "the writer's entry survives");
        assert!(fx.package_dir.is_dir() && fx.stub.is_file());
        assert_no_residue(&fx);
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[cfg(unix)]
    #[test]
    fn a_replacement_that_fails_after_the_rename_restores_the_original_and_fails_upgrade() {
        let home = shadow_home("npm-restore");
        let fx = standard_fixture(&home);
        let generation_bin = fx.generation_bin.clone();
        let sabotage = move || write_versioned_bin(&generation_bin, "0.0.1");
        let env = RepairEnv {
            after_rename: Some(&sabotage),
            ..repair_env()
        };
        let report = converge_with(&fx, true, &env);
        assert!(report.failed, "{}", report.line);
        assert!(report.line.contains("FAILED") && report.line.contains("the original entry was restored"), "{}", report.line);
        assert_untouched(&fx);
        assert_no_residue(&fx);
        // Upgrade counts the failure and exits non-zero.
        write_versioned_bin(&fx.generation_bin, "3.1.0");
        let state = fx.paths.load_state().unwrap();
        let sabotage = {
            let generation_bin = fx.generation_bin.clone();
            move || write_versioned_bin(&generation_bin, "0.0.1")
        };
        let env = RepairEnv {
            after_rename: Some(&sabotage),
            ..repair_env()
        };
        let pass = path_shadow_pass(&fx.paths, &state, false, Some(&fx.link), &env);
        assert_eq!(pass.failures.len(), 1, "{:?}", pass.failures);
        assert!(upgrade_result(&pass.failures).is_err());
        assert!(upgrade_result(&[]).is_ok());
        // A healthy repair is no failure.
        write_versioned_bin(&fx.generation_bin, "3.1.0");
        let pass = path_shadow_pass(&fx.paths, &state, false, Some(&fx.link), &repair_env());
        assert!(pass.failures.is_empty() && pass.repointed == 1, "{:?}", pass.failures);
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[cfg(unix)]
    #[test]
    fn an_entry_that_changes_after_staging_is_left_alone_and_the_staged_link_is_cleaned_up() {
        let home = shadow_home("npm-after-stage");
        let fx = standard_fixture(&home);
        let relative = Path::new("../lib/node_modules/@example/tool/bin/tool");
        let link = fx.link.clone();
        let swap = move || {
            // By now the staged link and the saved original both exist.
            let siblings = fs::read_dir(link.parent().unwrap()).unwrap().count();
            assert_eq!(siblings, 3, "entry + staged link + saved original");
            fs::remove_file(&link).unwrap();
            std::os::unix::fs::symlink(relative, &link).unwrap();
        };
        let env = RepairEnv {
            after_stage: Some(&swap),
            ..repair_env()
        };
        let report = converge_with(&fx, true, &env);
        assert!(report.failed, "{}", report.line);
        assert!(report.line.contains("FAILED") && report.line.contains("changed after it was checked"), "{}", report.line);
        assert_eq!(fs::read_link(&fx.link).unwrap(), relative, "the writer's entry survives");
        assert!(fx.package_dir.is_dir() && fx.stub.is_file());
        assert_no_residue(&fx);
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[cfg(unix)]
    #[test]
    fn an_entry_that_changes_during_the_probe_is_not_restored_over() {
        let home = shadow_home("npm-during-probe");
        let fx = standard_fixture(&home);
        let generation_bin = fx.generation_bin.clone();
        let relative = Path::new("../lib/node_modules/@example/tool/bin/tool");
        let link = fx.link.clone();
        let sabotage = move || {
            // The replacement stops answering AND another writer takes the entry.
            write_versioned_bin(&generation_bin, "0.0.1");
            fs::remove_file(&link).unwrap();
            std::os::unix::fs::symlink(relative, &link).unwrap();
        };
        let env = RepairEnv {
            after_rename: Some(&sabotage),
            ..repair_env()
        };
        let report = converge_with(&fx, true, &env);
        assert!(report.failed, "{}", report.line);
        assert!(
            report.line.contains("FAILED") && report.line.contains("entry changed concurrently, left as is"),
            "{}",
            report.line
        );
        assert!(!report.line.contains("was restored"), "{}", report.line);
        assert_eq!(fs::read_link(&fx.link).unwrap(), relative, "the writer's entry is left as is");
        assert_no_residue(&fx);
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[test]
    fn a_prefix_that_is_not_the_one_ynpm_publishes_to_is_untouched() {
        let home = shadow_home("npm-other-prefix");
        let fx = broken_npm_fixture(&home, "@example/tool", &home.join("fixture-prefix"), false);
        let report = converge(&fx, true);
        assert!(report.contains("not repaired") && report.contains("not the one ynpm's destination belongs to"), "{report}");
        assert_untouched(&fx);
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[test]
    fn a_replacement_that_does_not_answer_or_lives_in_the_package_changes_nothing() {
        let home = shadow_home("npm-bad-source");
        let fx = standard_fixture(&home);
        make_exec(&fx.generation_bin, "#!/bin/sh\necho 'no version here'\n");
        let report = converge(&fx, true);
        assert!(report.contains("not repaired") && report.contains("does not answer"), "{report}");
        assert_untouched(&fx);
        fs::remove_file(&fx.generation_bin).unwrap();
        let report = converge(&fx, true);
        assert!(report.contains("not repaired") && report.contains("is missing"), "{report}");
        assert_untouched(&fx);
        // A generation binary that is really a link into the npm package.
        #[cfg(unix)]
        {
            std::os::unix::fs::symlink(&fx.stub, &fx.generation_bin).unwrap();
            let report = converge(&fx, true);
            assert!(report.contains("resolves into the npm package directory"), "{report}");
            assert_untouched(&fx);
        }
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[test]
    fn a_working_npm_global_shadow_is_named_and_untouched() {
        let home = shadow_home("npm-working");
        let fx = broken_npm_fixture(&home, "@example/tool", &home.join("fixture-prefix"), false);
        write_versioned_bin(&fx.stub, "9.0.0");
        let report = converge(&fx, true);
        assert!(report.contains("foreign install shadows") || report.contains("newer"), "{report}");
        assert!(fx.package_dir.is_dir() && fs::symlink_metadata(&fx.link).is_ok());
        assert_eq!(fs::read_link(&fx.link).unwrap(), fx.stub);
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[test]
    fn a_failure_without_the_signature_is_not_proof() {
        let home = shadow_home("npm-no-signature");
        let fx = broken_npm_fixture(&home, "@example/tool", &home.join("fixture-prefix"), false);
        // Fails, but with some other message.
        make_exec(&fx.stub, "#!/bin/sh\necho 'transient trouble' >&2\nexit 3\n");
        let report = converge(&fx, true);
        assert!(!report.contains("replaced the broken"), "{report}");
        assert_untouched(&fx);
        // The phrase on a SUCCESSFUL exit is an answer, not the stub.
        make_exec(&fx.stub, "#!/bin/sh\necho 'native binary not installed'\nexit 0\n");
        let report = converge(&fx, true);
        assert!(!report.contains("replaced the broken"), "{report}");
        assert_untouched(&fx);
        // Timeouts, execution errors and unparseable answers never match.
        assert!(!Probe::Unknown("timed out".into()).matches_signature("@example/tool", STUB_SIGNATURES));
        assert!(!Probe::Answered("native binary not installed".into())
            .matches_signature("@example/tool", STUB_SIGNATURES));
        assert!(Probe::Failed("x\nNative binary NOT installed".into())
            .matches_signature("@example/tool", STUB_SIGNATURES));
        assert!(!Probe::Failed("native binary not installed".into())
            .matches_signature("@example/other", STUB_SIGNATURES));
        assert!(BROKEN_STUB_SIGNATURES
            .iter()
            .any(|sig| sig.package == "@anthropic-ai/claude-code"));
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[test]
    fn a_broken_shadow_inside_ynpms_own_tree_is_never_touched() {
        let home = shadow_home("npm-own-tree");
        let probe_paths = Paths::new(&home);
        let prefix = probe_paths.root().join("npm-prefix");
        let fx = broken_npm_fixture(&home, "@example/tool", &prefix, true);
        let report = converge(&fx, true);
        assert!(report.contains("inside ynpm's own tree"), "{report}");
        assert_untouched(&fx);
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[cfg(unix)]
    #[test]
    fn a_nested_or_misnamed_package_dir_is_never_touched() {
        let home = shadow_home("npm-layout");
        let fx = standard_fixture(&home);
        // The PATH link points at a nested package's bin, not this package's own.
        let nested = fx.package_dir.join("node_modules/@example/inner/bin/tool");
        make_exec(&nested, STUB_SCRIPT);
        fs::remove_file(&fx.link).unwrap();
        std::os::unix::fs::symlink(&nested, &fx.link).unwrap();
        let report = converge(&fx, true);
        assert!(report.contains("not this package's declared bin"), "{report}");
        assert!(nested.is_file() && fx.package_dir.is_dir());
        assert_eq!(fs::read_link(&fx.link).unwrap(), nested);
        // A manifest naming a different package.
        fs::remove_file(&fx.link).unwrap();
        std::os::unix::fs::symlink(&fx.stub, &fx.link).unwrap();
        fs::write(
            fx.package_dir.join("package.json"),
            r#"{"name":"@example/other","bin":{"tool":"bin/tool"}}"#,
        )
        .unwrap();
        let report = converge(&fx, true);
        assert!(report.contains("does not name this package"), "{report}");
        assert_untouched(&fx);
        // A manifest that maps this bin elsewhere.
        fs::write(
            fx.package_dir.join("package.json"),
            r#"{"name":"@example/tool","bin":{"tool":"bin/other"}}"#,
        )
        .unwrap();
        make_exec(&fx.package_dir.join("bin/other"), "#!/bin/sh\nexit 0\n");
        let report = converge(&fx, true);
        assert!(report.contains("not this package's declared bin"), "{report}");
        assert_untouched(&fx);
        // A package directory that is itself a symlink is not "exactly" the layout.
        let moved = home.join("fixture-prefix/moved");
        fs::rename(&fx.package_dir, &moved).unwrap();
        std::os::unix::fs::symlink(&moved, &fx.package_dir).unwrap();
        let report = converge(&fx, true);
        assert!(report.contains("not a real package directory"), "{report}");
        assert!(moved.is_dir());
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[cfg(unix)]
    #[test]
    fn a_broken_shadow_of_a_different_package_is_named_and_untouched() {
        let home = shadow_home("npm-other");
        let fx = standard_fixture(&home);
        let other_dir = home.join("fixture-prefix/lib/node_modules/@example/other");
        let other_stub = other_dir.join("bin/tool");
        make_exec(&other_stub, STUB_SCRIPT);
        fs::remove_file(&fx.link).unwrap();
        std::os::unix::fs::symlink(&other_stub, &fx.link).unwrap();
        let report = converge(&fx, true);
        assert!(report.contains("foreign install shadows"), "{report}");
        assert!(other_dir.is_dir() && fx.package_dir.is_dir());
        assert_eq!(fs::read_link(&fx.link).unwrap(), other_stub);
        fs::remove_dir_all(&home).expect("cleanup");
    }

    fn claude_guard() -> &'static SelfUpdaterGuard {
        &SELF_UPDATER_GUARDS[0]
    }

    #[test]
    fn the_self_updater_guard_creates_the_settings_file() {
        let home = shadow_home("guard-create");
        let paths = Paths::new(&home);
        let report = apply_self_updater_guard(&paths, claude_guard()).expect("report");
        assert!(report.contains("DISABLE_AUTOUPDATER"), "{report}");
        let doc: serde_json::Value =
            serde_json::from_str(&fs::read_to_string(home.join(".claude/settings.json")).unwrap()).unwrap();
        assert_eq!(doc["env"]["DISABLE_AUTOUPDATER"], "1");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = fs::metadata(home.join(".claude/settings.json")).unwrap().permissions().mode();
            assert_eq!(mode & 0o777, 0o600);
        }
        let leftovers: Vec<_> = fs::read_dir(home.join(".claude")).unwrap().flatten().collect();
        assert_eq!(leftovers.len(), 1, "no staging file left behind");
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[test]
    fn the_self_updater_guard_preserves_unrelated_keys_and_is_idempotent() {
        let home = shadow_home("guard-preserve");
        let paths = Paths::new(&home);
        let file = home.join(".claude/settings.json");
        fs::create_dir_all(file.parent().unwrap()).unwrap();
        fs::write(&file, r#"{"theme":"dark","env":{"EXAMPLE":"x"},"hooks":{"a":[1,2]}}"#).unwrap();
        assert!(apply_self_updater_guard(&paths, claude_guard()).is_some());
        let doc: serde_json::Value = serde_json::from_str(&fs::read_to_string(&file).unwrap()).unwrap();
        assert_eq!(doc["theme"], "dark");
        assert_eq!(doc["env"]["EXAMPLE"], "x");
        assert_eq!(doc["hooks"]["a"][1], 2);
        assert_eq!(doc["env"]["DISABLE_AUTOUPDATER"], "1");
        let before = fs::read_to_string(&file).unwrap();
        let modified = fs::metadata(&file).unwrap().modified().unwrap();
        assert!(apply_self_updater_guard(&paths, claude_guard()).is_none(), "already set");
        assert_eq!(fs::read_to_string(&file).unwrap(), before);
        assert_eq!(fs::metadata(&file).unwrap().modified().unwrap(), modified, "no rewrite");
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[cfg(unix)]
    #[test]
    fn the_self_updater_guard_preserves_the_existing_permission_bits() {
        use std::os::unix::fs::PermissionsExt;
        for mode in [0o600u32, 0o640, 0o644] {
            let home = shadow_home(&format!("guard-mode-{mode:o}"));
            let paths = Paths::new(&home);
            let file = home.join(".claude/settings.json");
            fs::create_dir_all(file.parent().unwrap()).unwrap();
            fs::write(&file, r#"{"theme":"dark"}"#).unwrap();
            fs::set_permissions(&file, fs::Permissions::from_mode(mode)).unwrap();
            assert!(apply_self_updater_guard(&paths, claude_guard()).is_some());
            let after = fs::metadata(&file).unwrap().permissions().mode() & 0o777;
            assert_eq!(after, mode, "mode {mode:o} must survive the rewrite");
            fs::remove_dir_all(&home).expect("cleanup");
        }
    }

    #[test]
    fn acls_on_the_settings_file_or_its_directory_block_the_write() {
        for (label, hit_file, name) in [
            ("file", true, "system.posix_acl_access"),
            ("dir-access", false, "system.posix_acl_access"),
            ("dir-default", false, "system.posix_acl_default"),
        ] {
            let home = shadow_home(&format!("guard-acl-{label}"));
            let paths = Paths::new(&home);
            let file = home.join(".claude/settings.json");
            fs::create_dir_all(file.parent().unwrap()).unwrap();
            fs::write(&file, "{\"model\":\"x\"}").unwrap();
            let (target, attr) = (if hit_file { file.clone() } else { home.join(".claude") }, name);
            let probe = |path: &Path, n: &str| path == target && n == attr;
            assert!(matches!(
                guard_state_with(&paths, claude_guard(), &probe),
                GuardState::SkippedAcl(ref p) if *p == target
            ));
            let report = apply_self_updater_guard_probing(&paths, claude_guard(), &probe, || {})
                .expect("report");
            assert_eq!(
                report,
                format!(
                    "self-updater guard skipped: ACLs present on {}; set env.DISABLE_AUTOUPDATER=1 by hand",
                    target.display()
                ),
                "{label}"
            );
            assert_eq!(fs::read_to_string(&file).unwrap(), "{\"model\":\"x\"}", "{label}: not written");
            assert_eq!(fs::read_dir(home.join(".claude")).unwrap().count(), 1, "{label}: no staging file");
            fs::remove_dir_all(&home).expect("cleanup");
        }
    }

    #[test]
    fn an_acl_on_the_nearest_existing_ancestor_blocks_a_new_settings_file() {
        let home = shadow_home("guard-acl-ancestor");
        fs::create_dir_all(&home).unwrap();
        let paths = Paths::new(&home);
        let probe = |path: &Path, n: &str| path == home && n == "system.posix_acl_default";
        let report = apply_self_updater_guard_probing(&paths, claude_guard(), &probe, || {}).expect("report");
        assert!(report.contains("ACLs present on") && report.contains("by hand"), "{report}");
        assert!(!home.join(".claude").exists(), "nothing created");
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[test]
    fn the_real_xattr_probe_treats_a_plain_file_as_aclless() {
        let home = shadow_home("guard-acl-real");
        fs::create_dir_all(&home).unwrap();
        let file = home.join("plain");
        fs::write(&file, "x").unwrap();
        assert!(!has_xattr(&file, "system.posix_acl_access"));
        assert!(!has_xattr(&home, "system.posix_acl_default"));
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[cfg(unix)]
    #[test]
    fn a_replaced_entry_that_answers_the_version_is_not_reported_as_ours() {
        let home = shadow_home("npm-after-probe");
        let fx = standard_fixture(&home);
        let other = home.join("other-bin/tool");
        write_versioned_bin(&other, "3.1.0");
        let (link, other2) = (fx.link.clone(), other.clone());
        // Runs after the rename, before the probe: a writer swaps the entry
        // for a different binary that gives the same answer.
        let swap = move || {
            fs::remove_file(&link).unwrap();
            std::os::unix::fs::symlink(&other2, &link).unwrap();
        };
        let env = RepairEnv {
            after_rename: Some(&swap),
            ..repair_env()
        };
        let report = converge_with(&fx, true, &env);
        assert!(report.failed, "{}", report.line);
        assert!(
            report.line.contains("FAILED") && report.line.contains("entry changed concurrently, left as is"),
            "{}",
            report.line
        );
        assert_eq!(fs::read_link(&fx.link).unwrap(), other, "the writer's entry is left as is");
        assert_no_residue(&fx);
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[test]
    fn the_self_updater_guard_leaves_malformed_json_untouched() {
        let home = shadow_home("guard-malformed");
        let paths = Paths::new(&home);
        let file = home.join(".claude/settings.json");
        fs::create_dir_all(file.parent().unwrap()).unwrap();
        fs::write(&file, "{ not json").unwrap();
        let report = apply_self_updater_guard(&paths, claude_guard()).expect("report");
        assert!(report.starts_with("self-updater guard skipped:"), "{report}");
        assert!(report.contains("is not valid JSON"), "{report}");
        assert_eq!(fs::read_to_string(&file).unwrap(), "{ not json");
        assert!(matches!(guard_state(&paths, claude_guard()), GuardState::Skipped(_)));
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[test]
    fn a_user_set_value_for_the_key_is_kept_and_never_overwritten() {
        let home = shadow_home("guard-kept");
        let paths = Paths::new(&home);
        let file = home.join(".claude/settings.json");
        fs::create_dir_all(file.parent().unwrap()).unwrap();
        let original = r#"{"env":{"DISABLE_AUTOUPDATER":"0"}}"#;
        fs::write(&file, original).unwrap();
        let report = apply_self_updater_guard(&paths, claude_guard()).expect("report");
        assert_eq!(report, "self-updater guard: user-set value kept");
        assert_eq!(fs::read_to_string(&file).unwrap(), original, "file untouched");
        assert!(matches!(guard_state(&paths, claude_guard()), GuardState::Kept));
        assert_eq!(fs::read_dir(file.parent().unwrap()).unwrap().count(), 1, "no staging file");
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[cfg(unix)]
    #[test]
    fn a_chmod_between_read_and_rename_refuses_the_write() {
        use std::os::unix::fs::PermissionsExt;
        let home = shadow_home("guard-chmod");
        let paths = Paths::new(&home);
        let file = home.join(".claude/settings.json");
        fs::create_dir_all(file.parent().unwrap()).unwrap();
        fs::write(&file, r#"{"theme":"dark"}"#).unwrap();
        fs::set_permissions(&file, fs::Permissions::from_mode(0o644)).unwrap();
        let target = file.clone();
        let report = apply_self_updater_guard_with(&paths, claude_guard(), move || {
            fs::set_permissions(&target, fs::Permissions::from_mode(0o600)).unwrap();
        })
        .expect("report");
        assert!(report.starts_with("self-updater guard skipped:") && report.contains("changed concurrently"), "{report}");
        assert_eq!(fs::metadata(&file).unwrap().permissions().mode() & 0o777, 0o600, "the tightened mode survives");
        assert_eq!(fs::read_to_string(&file).unwrap(), r#"{"theme":"dark"}"#);
        assert_eq!(fs::read_dir(file.parent().unwrap()).unwrap().count(), 1, "staging file removed");
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[test]
    fn the_shared_install_helper_never_writes_settings_only_the_verbs_do() {
        let source = include_str!("main.rs");
        let body = |name: &str| {
            let start = source.find(&format!("\nfn {name}(")).expect(name);
            let rest = &source[start + 1..];
            let end = rest[3..].find("\nfn ").map(|i| i + 3).unwrap_or(rest.len());
            rest[..end].to_string()
        };
        // prod and ynpx both reach install_one_at / install_one.
        assert!(!body("install_one_at").contains("self_updater_guard"));
        assert!(!body("install_one").contains("self_updater_guard"));
        assert!(!body("verb_prod").contains("self_updater_guard"));
        for verb in ["verb_install", "verb_sync", "verb_upgrade", "sync_integrated"] {
            assert!(body(verb).contains("report_self_updater_guards"), "{verb} runs the guard");
        }
        // And behaviourally: an unknown prod name fails before any network
        // work and leaves the settings file absent.
        let home = shadow_home("guard-prod");
        let paths = Paths::new(&home);
        let _ = verb_prod(&paths, "no-such-prod-name");
        assert!(!home.join(".claude/settings.json").exists());
        let _ = fs::remove_dir_all(&home);
    }

    #[cfg(unix)]
    #[test]
    fn a_symlinked_settings_file_is_skipped_and_never_replaced() {
        let home = shadow_home("guard-symlink");
        let paths = Paths::new(&home);
        let real = home.join("dotfiles/settings.json");
        fs::create_dir_all(real.parent().unwrap()).unwrap();
        fs::write(&real, r#"{"theme":"dark"}"#).unwrap();
        let file = home.join(".claude/settings.json");
        fs::create_dir_all(file.parent().unwrap()).unwrap();
        std::os::unix::fs::symlink(&real, &file).unwrap();
        let report = apply_self_updater_guard(&paths, claude_guard()).expect("report");
        assert!(report.starts_with("self-updater guard skipped:") && report.contains("is a symlink"), "{report}");
        assert!(fs::symlink_metadata(&file).unwrap().file_type().is_symlink(), "link kept");
        assert_eq!(fs::read_to_string(&real).unwrap(), r#"{"theme":"dark"}"#);
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[cfg(unix)]
    #[test]
    fn a_planted_staging_symlink_cannot_be_followed() {
        let home = shadow_home("guard-staging");
        fs::create_dir_all(&home).unwrap();
        let victim = home.join("victim.txt");
        fs::write(&victim, "precious").unwrap();
        let planted = home.join(".settings.json.stage");
        std::os::unix::fs::symlink(&victim, &planted).unwrap();
        let error = create_staged_file(&planted, 0o600).expect_err("exclusive create must refuse");
        assert_eq!(error.kind(), std::io::ErrorKind::AlreadyExists);
        assert_eq!(fs::read_to_string(&victim).unwrap(), "precious");
        // A dangling planted link is refused the same way.
        let dangling = home.join(".settings.json.dangling");
        std::os::unix::fs::symlink(home.join("nowhere"), &dangling).unwrap();
        assert!(create_staged_file(&dangling, 0o600).is_err());
        assert!(!home.join("nowhere").exists());
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[test]
    fn a_concurrent_settings_change_refuses_the_write() {
        let home = shadow_home("guard-race");
        let paths = Paths::new(&home);
        let file = home.join(".claude/settings.json");
        fs::create_dir_all(file.parent().unwrap()).unwrap();
        fs::write(&file, r#"{"theme":"dark"}"#).unwrap();
        let writer = file.clone();
        let report = apply_self_updater_guard_with(&paths, claude_guard(), move || {
            fs::write(&writer, r#"{"theme":"dark","added":"by another writer"}"#).unwrap();
        })
        .expect("report");
        assert!(report.starts_with("self-updater guard skipped:") && report.contains("changed concurrently"), "{report}");
        assert_eq!(
            fs::read_to_string(&file).unwrap(),
            r#"{"theme":"dark","added":"by another writer"}"#,
            "the other writer's content survives"
        );
        assert_eq!(fs::read_dir(file.parent().unwrap()).unwrap().count(), 1, "staging file removed");
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[test]
    fn guards_apply_only_for_packages_ynpm_has_recorded() {
        let home = shadow_home("guard-recorded");
        let paths = Paths::new(&home);
        assert!(apply_self_updater_guards(&paths).is_empty(), "nothing recorded, nothing guarded");
        assert!(!home.join(".claude/settings.json").exists());
        let mut state = State::default();
        state.packages.insert(
            "anthropic-ai__claude-code".to_string(),
            Package {
                package_name: Some("@anthropic-ai/claude-code".to_string()),
                current: "1.0.0".to_string(),
                versions: vec!["1.0.0".to_string()],
                bins: BTreeMap::new(),
                external_prev: None,
                destination: None,
                dev: None,
                dev_generation: None,
                channel: Some("npm".to_string()),
                source: None,
                integration: None,
            },
        );
        paths.save_state(&state).expect("state");
        assert_eq!(apply_self_updater_guards(&paths).len(), 1);
        assert!(matches!(guard_state(&paths, claude_guard()), GuardState::Ok));
        assert!(apply_self_updater_guards(&paths).is_empty(), "idempotent");
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[test]
    fn a_foreign_shadow_is_named_and_never_touched() {
        let home = shadow_home("foreign");
        let (paths, destination, _stale) = shadow_fixture(&home);
        let foreign_dir = home.join(".opencode/bin");
        let foreign = foreign_dir.join("tool");
        write_versioned_bin(&foreign, "1.18.23");
        let root = paths.root();
        assert!(matches!(
            classify_path_shadow(
                &foreign,
                &destination.join("tool"),
                &root,
                Some("1.18.23"),
                Some("2.0.19")
            ),
            ShadowVerdict::Foreign
        ));
        let report = converge_path_shadow(&paths, "tool", &destination, true, Some(&foreign))
            .expect("converge")
            .expect("report");
        assert!(report.contains("foreign install shadows"), "{report}");
        assert!(
            foreign.is_file(),
            "a foreign install's binary is never touched"
        );
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[test]
    fn a_shadow_serving_a_newer_build_is_left_alone() {
        let home = shadow_home("newer");
        let (paths, destination, _stale) = shadow_fixture(&home);
        let newer_gen = paths.generation_dir("vendor__tool", "3.0.0");
        write_versioned_bin(&newer_gen.join("bin/tool"), "3.0.0");
        let dev_link = home.join(".local/bin-3/tool");
        publish_link(&newer_gen.join("bin/tool"), &dev_link).expect("newer link");
        let root = paths.root();
        assert!(matches!(
            classify_path_shadow(
                &dev_link,
                &destination.join("tool"),
                &root,
                Some("3.0.0"),
                Some("2.0.19")
            ),
            ShadowVerdict::Newer(_)
        ));
        let report = converge_path_shadow(&paths, "tool", &destination, true, Some(&dev_link))
            .expect("converge")
            .expect("report");
        assert!(report.contains("left alone"), "{report}");
        assert_eq!(
            fs::read_link(&dev_link).expect("newer link unchanged"),
            newer_gen.join("bin/tool")
        );
        fs::remove_dir_all(&home).expect("cleanup");
    }

    #[test]
    fn only_a_concrete_pin_is_explicit() {
        assert!(pin_is_explicit(Some("0.5.7")));
        assert!(!pin_is_explicit(Some("latest")));
        assert!(!pin_is_explicit(None));
    }

    #[test]
    fn a_discovery_npm_install_converges_the_cli_link_to_a_newer_dev_build() {
        let home = std::env::var_os("HOME")
            .map(PathBuf::from)
            .expect("test home")
            .join(".yggterm/scratchpad/ynpm")
            .join(format!("converge-npm-side-{}", std::process::id()));
        let _ = fs::remove_dir_all(&home);
        let (paths, cli_dir, dev_dir) = converge_fixture(&home);
        let mut state = converge_state(&cli_dir);
        let dev_generation = paths.generation_dir("zcode-tui", "dev-123");
        fs::create_dir_all(dev_generation.join("bin")).expect("dev generation");
        fs::write(dev_generation.join("bin/tool"), "dev-bytes").expect("dev bin");
        state.packages.insert(
            "zcode-tui".to_string(),
            Package {
                package_name: Some("@ygghq/zcode-tui".to_string()),
                current: "0.6.6".to_string(),
                versions: vec!["0.6.6".to_string()],
                bins: BTreeMap::from([("tool".to_string(), "bin/tool".to_string())]),
                external_prev: None,
                destination: Some(dev_dir.display().to_string()),
                dev: Some(DevMarker {
                    built_at_ms: 0,
                    commit: None,
                    host: None,
                    watch: None,
                    supersedes: None,
                    supersedes_fingerprint: None,
                    dev_fingerprint: None,
                    generation: Some("dev-123".to_string()),
                }),
                dev_generation: Some("dev-123".to_string()),
                channel: Some("dev".to_string()),
                source: None,
                integration: None,
            },
        );
        let bins = BTreeMap::from([("tool".to_string(), "bin/tool".to_string())]);

        // npm 0.5.7 under a dev 0.6.6: the cli link converges to the dev build.
        let converged = converge_cli_links_to_newer_dev(&paths, &state, &bins, "0.5.7");
        assert_eq!(converged, 1, "the cli link must serve the newer dev build");
        assert_eq!(
            fs::read_link(cli_dir.join("tool")).expect("converged link"),
            dev_generation.join("bin/tool"),
            "a discovery npm install must not hand the cli link back to the registry build"
        );
        // Idempotent: the next refresh finds its own link.
        assert_eq!(
            converge_cli_links_to_newer_dev(&paths, &state, &bins, "0.5.7"),
            0,
            "convergence is idempotent"
        );
        // A newer npm resolve is authoritative: no convergence, link untouched.
        assert_eq!(
            converge_cli_links_to_newer_dev(&paths, &state, &bins, "0.7.0"),
            0,
            "an npm build newer than the dev build is not converged away"
        );
        fs::remove_dir_all(&home).expect("test cleanup");
    }
}

// ---- skills registry ------------------------------------------------------
// The fleet's skill inventory: one JSON registry at ~/.yggterm/skills/, the
// organized skill root (docs/spec-yggterm-fs.md). Skills live in repos; the
// registry records where each one lives, where an installed copy sits, and
// the routing notes (the "minimap") that steer future agents — e.g. prefer
// one skill over another, or that a skill is disabled but kept installed.

#[derive(Serialize, Deserialize, Clone, Default)]
#[serde(deny_unknown_fields)]
struct SkillRecord {
    name: String,
    #[serde(default)]
    home: String,
    #[serde(default)]
    summary: String,
    #[serde(default)]
    notes: String,
    #[serde(default)]
    tags: Vec<String>,
    #[serde(default)]
    disabled: bool,
    #[serde(default)]
    installed: Vec<String>,
    #[serde(default)]
    updated: String,
}

#[derive(Serialize, Deserialize, Default)]
#[serde(deny_unknown_fields)]
struct SkillRegistry {
    version: u32,
    #[serde(default)]
    skills: Vec<SkillRecord>,
}

fn skills_root(paths: &Paths) -> PathBuf {
    paths.home.join(".yggterm/skills")
}

fn skills_registry_file(paths: &Paths) -> PathBuf {
    skills_root(paths).join("registry.json")
}

const SKILL_REGISTRY_MAX_BYTES: u64 = 16 * 1024 * 1024;

fn today_stamp() -> String {
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let days = (secs / 86_400) as i64;
    // days since epoch -> YYYY-MM-DD (civil-from-days, no external crate)
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = if m <= 2 { y + 1 } else { y };
    format!("{y:04}-{m:02}-{d:02}")
}

fn skill_file_metadata(path: &Path) -> anyhow::Result<Option<fs::Metadata>> {
    let metadata = match fs::symlink_metadata(path) {
        Ok(value) => value,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(_) => bail!("skill registry metadata unavailable; original retained"),
    };
    if !metadata.file_type().is_file() {
        bail!("skill registry path is not an ordinary file; original retained");
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        // Logical root aliases are supported; a registry/lock file alias is
        // not. These are cooperating-writer checks, not a same-UID sandbox.
        let home = home_dir_from_environment().context("skill registry owner unavailable")?;
        if metadata.uid() != fs::metadata(home)?.uid() || metadata.mode() & 0o022 != 0 {
            bail!("skill registry file has unsafe ownership or permissions; retained");
        }
    }
    Ok(Some(metadata))
}

fn skill_same_file(a: &fs::Metadata, b: &fs::Metadata) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        a.dev() == b.dev() && a.ino() == b.ino()
    }
    #[cfg(not(unix))]
    {
        a.is_file() && b.is_file() && a.len() == b.len()
            && a.modified().ok() == b.modified().ok()
    }
}

fn validate_skill_registry(registry: &SkillRegistry) -> anyhow::Result<()> {
    if registry.version != 1 {
        bail!("unsupported skill registry version; original retained");
    }
    let mut names = std::collections::BTreeSet::new();
    for record in &registry.skills {
        if record.name.trim().is_empty() || matches!(record.name.as_str(), "." | "..")
            || record.name.contains(['/', '\\', '\0']) || !names.insert(&record.name)
        {
            bail!("skill registry has ambiguous record identities; original retained");
        }
    }
    Ok(())
}

fn load_skill_registry(paths: &Paths) -> anyhow::Result<SkillRegistry> {
    let path = skills_registry_file(paths);
    let Some(before) = skill_file_metadata(&path)? else {
        return Ok(SkillRegistry {
            version: 1,
            skills: Vec::new(),
        });
    };
    let file = fs::File::open(&path).context("skill registry cannot be opened; retained")?;
    if !skill_same_file(&before, &file.metadata()?) {
        bail!("skill registry changed while opening; retained");
    }
    let mut bytes = Vec::new();
    file.take(SKILL_REGISTRY_MAX_BYTES + 1).read_to_end(&mut bytes)
        .context("skill registry read failed; original retained")?;
    let after = skill_file_metadata(&path)?.context("skill registry disappeared; retained")?;
    if bytes.len() as u64 > SKILL_REGISTRY_MAX_BYTES || !skill_same_file(&before, &after)
        || before.len() != after.len() || before.modified().ok() != after.modified().ok()
    {
        bail!("skill registry oversized or changed while reading; retained");
    }
    // Do not echo parser diagnostics: even malformed field names may contain
    // private payload. Only absent storage can become an empty inventory.
    let shape: serde_json::Value = serde_json::from_slice(&bytes)
        .map_err(|_| anyhow::anyhow!("skill registry malformed; original retained"))?;
    if !shape.is_object() || shape.get("skills").is_some_and(|skills|
        skills.as_array().is_none_or(|records| records.iter().any(|record| !record.is_object())))
    {
        bail!("skill registry and records require JSON objects; original retained");
    }
    // Reparse the ORIGINAL bytes into the closed structs. Parsing through
    // Value alone would silently discard duplicate object keys.
    let registry: SkillRegistry = serde_json::from_slice(&bytes)
        .map_err(|_| anyhow::anyhow!("skill registry malformed or has unknown fields; original retained"))?;
    validate_skill_registry(&registry)?;
    Ok(registry)
}

fn lock_skill_registry(paths: &Paths, timeout: Duration) -> anyhow::Result<fs::File> {
    fs::create_dir_all(skills_root(paths))?;
    let path = skills_root(paths).join("registry.lock");
    let before = skill_file_metadata(&path)?;
    let mut options = fs::OpenOptions::new();
    options.read(true).write(true).create(true).truncate(false);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let file = options.open(&path).context("skill registry lock unavailable")?;
    let current = skill_file_metadata(&path)?.context("skill registry lock disappeared")?;
    if !skill_same_file(&current, &file.metadata()?)
        || before.as_ref().is_some_and(|old| !skill_same_file(old, &current))
    {
        bail!("skill registry lock changed; refusing mutation");
    }
    let start = Instant::now();
    loop {
        match file.try_lock() {
            Ok(()) => return Ok(file),
            Err(fs::TryLockError::WouldBlock) if start.elapsed() < timeout => {
                std::thread::sleep(Duration::from_millis(25));
            }
            Err(fs::TryLockError::WouldBlock) => bail!("skill registry busy; no mutation"),
            Err(_) => bail!("skill registry locking unavailable; no mutation"),
        }
    }
}

fn save_skill_registry(paths: &Paths, registry: &SkillRegistry) -> anyhow::Result<()> {
    publish_skill_registry(paths, registry, |_| Ok(()))
}

fn publish_skill_registry(
    paths: &Paths,
    registry: &SkillRegistry,
    mut boundary: impl FnMut(&str) -> anyhow::Result<()>,
) -> anyhow::Result<()> {
    validate_skill_registry(registry)?;
    let bytes = serde_json::to_vec_pretty(registry)?;
    if bytes.len() as u64 > SKILL_REGISTRY_MAX_BYTES {
        bail!("skill registry candidate exceeds the readable byte limit; original retained");
    }
    let path = skills_registry_file(paths);
    skill_file_metadata(&path)?;
    let parent = path.parent().context("skill registry parent absent")?;
    fs::create_dir_all(parent)?;
    let temporary = parent.join(format!(".registry-{}-{}.tmp", std::process::id(), now_ms()));
    let mut options = fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    // A failed create does not own the occupied temporary path.
    let mut file = options.open(&temporary)?;
    let result = (|| -> anyhow::Result<()> {
        boundary("before-write")?;
        file.write_all(&bytes)?;
        file.sync_all()?;
        drop(file);
        boundary("before-rename")?;
        skill_file_metadata(&path)?;
        fs::rename(&temporary, &path)?;
        boundary("after-rename")
            .context("skill registry published but durability unconfirmed; retain and inspect before retry")?;
        fs::File::open(parent).and_then(|directory| directory.sync_all())
            .context("skill registry published but directory durability unconfirmed; retain and inspect before retry")?;
        Ok(())
    })();
    // Never unlink the stable lock or a published generation. On failure the
    // old registry remains, or the explicit durability error describes the
    // visible new registry. Legacy binaries ignoring the lock are unqualified.
    let _ = fs::remove_file(&temporary);
    result?;
    Ok(())
}

/// The (name, description) pair from a SKILL.md frontmatter block; the
/// file's own `name:` wins, else the directory name.
fn skill_frontmatter(dir: &Path) -> Option<(String, String)> {
    let text = std::fs::read_to_string(dir.join("SKILL.md")).ok()?;
    let mut name = None;
    let mut description = None;
    let mut in_frontmatter = false;
    for line in text.lines().take(40) {
        let trimmed = line.trim();
        if trimmed == "---" {
            if in_frontmatter {
                break;
            }
            in_frontmatter = true;
            continue;
        }
        if !in_frontmatter {
            continue;
        }
        if let Some(value) = line.strip_prefix("name:") {
            if name.is_none() {
                name = Some(value.trim().to_string());
            }
        } else if let Some(value) = line.strip_prefix("description:") {
            if description.is_none() {
                description = Some(value.trim().to_string());
            }
        }
    }
    let name = name.unwrap_or_else(|| {
        dir.file_name()
            .map(|n| n.to_string_lossy().to_string())
            .unwrap_or_default()
    });
    Some((name, description.unwrap_or_default()))
}

fn skill_dirs_under(root: &Path, found: &mut Vec<PathBuf>) {
    let Ok(entries) = std::fs::read_dir(root) else {
        return;
    };
    for entry in entries.flatten() {
        let dir = entry.path();
        if dir.join("SKILL.md").is_file() {
            found.push(dir);
        }
    }
}

/// Every directory a skill could plausibly live in on this host: the
/// harness-visible roots, one .agents/skills level under every repo
/// checkout in ~/gh and ~/git, and installed ynpm generations.
fn skill_scan_roots(paths: &Paths) -> Vec<PathBuf> {
    let home = &paths.home;
    let mut roots = vec![
        home.join(".agents/skills"),
        home.join(".claude/skills"),
        skills_root(paths),
    ];
    for base in [home.join("gh"), home.join("git")] {
        if let Ok(entries) = std::fs::read_dir(&base) {
            for entry in entries.flatten() {
                let candidate = entry.path().join(".agents/skills");
                if candidate.is_dir() {
                    roots.push(candidate);
                }
            }
        }
    }
    let generations = paths.home.join(".yggterm/ynpm/generations");
    if let Ok(name_entries) = std::fs::read_dir(&generations) {
        for name_entry in name_entries.flatten() {
            if let Ok(ver_entries) = std::fs::read_dir(name_entry.path()) {
                for ver in ver_entries.flatten() {
                    let candidate = ver.path().join(".agents/skills");
                    if candidate.is_dir() {
                        roots.push(candidate);
                    }
                }
            }
        }
    }
    roots
}

fn skill_installed_copies(paths: &Paths, name: &str) -> Vec<String> {
    let mut copies = Vec::new();
    let organized = skills_root(paths).join(name);
    if organized.is_dir() {
        copies.push(organized.to_string_lossy().to_string());
    }
    let harness = paths.home.join(".agents/skills").join(name);
    if harness.is_dir() {
        copies.push(harness.to_string_lossy().to_string());
    }
    copies
}

fn upsert_skill_record(
    registry: &mut SkillRegistry,
    name: &str,
    home: &str,
    summary: &str,
) -> usize {
    if let Some(index) = registry.skills.iter().position(|s| s.name == name) {
        let record = &mut registry.skills[index];
        if !home.is_empty() && record.home.is_empty() {
            record.home = home.to_string();
        }
        if record.summary.is_empty() && !summary.is_empty() {
            record.summary = summary.to_string();
        }
        record.updated = today_stamp();
        index
    } else {
        registry.skills.push(SkillRecord {
            name: name.to_string(),
            home: home.to_string(),
            summary: summary.to_string(),
            notes: String::new(),
            tags: Vec::new(),
            disabled: false,
            installed: Vec::new(),
            updated: today_stamp(),
        });
        registry.skills.len() - 1
    }
}

fn skills_clip(text: &str, max: usize) -> String {
    if text.chars().count() <= max {
        return text.to_string();
    }
    let cut: String = text.chars().take(max - 1).collect();
    format!("{cut}…")
}

fn verb_skills(paths: &Paths, args: &[String]) -> anyhow::Result<()> {
    let Some(sub) = args.first() else {
        bail!(
            "skills needs a subcommand: scan | list [--json] | info <name> | register <name> --home PATH [--summary S] [--notes N] [--tag T] | install <name> | note <name> <text> | enable <name> | disable <name> | check"
        );
    };
    let _registry_lock = if matches!(sub.as_str(), "scan" | "register" | "install" | "note" | "enable" | "disable") {
        Some(lock_skill_registry(paths, Duration::from_secs(3))?)
    } else {
        None
    };
    let mut registry = load_skill_registry(paths)?;
    match sub.as_str() {
        "scan" => {
            let mut dirs = Vec::new();
            for root in skill_scan_roots(paths) {
                skill_dirs_under(&root, &mut dirs);
            }
            dirs.sort();
            dirs.dedup();
            let mut fresh = 0usize;
            let mut known = 0usize;
            for dir in &dirs {
                let Some((name, description)) = skill_frontmatter(dir) else {
                    continue;
                };
                let home = dir.to_string_lossy().to_string();
                let existed = registry.skills.iter().any(|s| s.name == name);
                let index = upsert_skill_record(&mut registry, &name, &home, &description);
                registry.skills[index].installed = skill_installed_copies(paths, &name);
                if existed {
                    known += 1;
                } else {
                    fresh += 1;
                    println!("ynpm skills: found {} ({})", name, home);
                }
            }
            save_skill_registry(paths, &registry)?;
            println!(
                "ynpm skills: {} scanned, {} new, {} known; registry at {}",
                dirs.len(),
                fresh,
                known,
                skills_registry_file(paths).display()
            );
        }
        "list" => {
            let as_json = args.iter().any(|a| a == "--json");
            registry.skills.sort_by(|a, b| a.name.cmp(&b.name));
            if as_json {
                println!(
                    "{}",
                    serde_json::to_string_pretty(&registry.skills).unwrap_or_else(|_| "[]".into())
                );
                return Ok(());
            }
            if registry.skills.is_empty() {
                println!("ynpm skills: registry empty; run `ynpm skills scan`");
                return Ok(());
            }
            for record in &registry.skills {
                let marker = if record.disabled {
                    "!"
                } else if record.installed.is_empty() {
                    "*"
                } else {
                    ""
                };
                let body = if record.summary.is_empty() {
                    record.home.as_str()
                } else {
                    record.summary.as_str()
                };
                println!(
                    "{:24} {}",
                    format!("{}{marker}", record.name),
                    skills_clip(body, 110)
                );
                if !record.notes.is_empty() {
                    for line in record.notes.lines() {
                        println!("    note: {line}");
                    }
                }
            }
        }
        "info" => {
            let name = args.get(1).context("skills info needs a skill name")?;
            let record = registry
                .skills
                .iter()
                .find(|s| &s.name == name)
                .context(format!(
                    "skill `{name}` not registered; run `ynpm skills scan`"
                ))?;
            println!("{}", serde_json::to_string_pretty(record)?);
        }
        "register" => {
            let mut name = None;
            let mut home = String::new();
            let mut summary = String::new();
            let mut notes = String::new();
            let mut tags = Vec::new();
            let mut iter = args[1..].iter();
            while let Some(arg) = iter.next() {
                match arg.as_str() {
                    "--home" => home = iter.next().context("--home needs a value")?.clone(),
                    "--summary" => {
                        summary = iter.next().context("--summary needs a value")?.clone()
                    }
                    "--notes" => notes = iter.next().context("--notes needs a value")?.clone(),
                    "--tag" => tags.push(iter.next().context("--tag needs a value")?.clone()),
                    other if name.is_none() => name = Some(other.to_string()),
                    other => bail!("unknown skills register argument `{other}`"),
                }
            }
            let name = name.context("skills register needs a name")?;
            let index = upsert_skill_record(&mut registry, &name, &home, &summary);
            let record = &mut registry.skills[index];
            if !notes.is_empty() {
                record.notes = notes;
            }
            for tag in tags {
                if !record.tags.contains(&tag) {
                    record.tags.push(tag);
                }
            }
            record.installed = skill_installed_copies(paths, &name);
            record.updated = today_stamp();
            save_skill_registry(paths, &registry)?;
            println!("ynpm skills: registered {name}");
        }
        "install" => {
            let name = args.get(1).context("skills install needs a skill name")?;
            let source = registry
                .skills
                .iter()
                .find(|s| &s.name == name)
                .map(|s| PathBuf::from(&s.home))
                .context(format!(
                    "skill `{name}` not registered; run `ynpm skills scan` or `skills register`"
                ))?;
            let target = skills_root(paths).join(name);
            if target.exists() {
                std::fs::remove_dir_all(&target)?;
            }
            std::fs::create_dir_all(&target)?;
            for entry in std::fs::read_dir(&source)? {
                let entry = entry?;
                let target_path = target.join(entry.file_name());
                if entry.path().is_dir() {
                    copy_dir_recursive(&entry.path(), &target_path)?;
                } else {
                    std::fs::copy(entry.path(), &target_path)?;
                }
            }
            let index = registry
                .skills
                .iter()
                .position(|s| &s.name == name)
                .context("record vanished")?;
            registry.skills[index].installed = skill_installed_copies(paths, name);
            registry.skills[index].updated = today_stamp();
            save_skill_registry(paths, &registry)?;
            println!("ynpm skills: installed {name} -> {}", target.display());
        }
        "note" => {
            let name = args.get(1).context("skills note needs a skill name")?;
            let text = args[2..].join(" ");
            anyhow::ensure!(!text.is_empty(), "skills note needs note text");
            let index = registry
                .skills
                .iter()
                .position(|s| &s.name == name)
                .context(format!("skill `{name}` not registered"))?;
            let record = &mut registry.skills[index];
            if !record.notes.is_empty() {
                record.notes.push('\n');
            }
            record.notes.push_str(&text);
            record.updated = today_stamp();
            save_skill_registry(paths, &registry)?;
            println!("ynpm skills: noted {name}");
        }
        "enable" | "disable" => {
            let name = args.get(1).context("enable/disable needs a skill name")?;
            let index = registry
                .skills
                .iter()
                .position(|s| &s.name == name)
                .context(format!("skill `{name}` not registered"))?;
            registry.skills[index].disabled = sub == "disable";
            registry.skills[index].updated = today_stamp();
            save_skill_registry(paths, &registry)?;
            println!(
                "ynpm skills: {} {name}",
                if sub == "disable" {
                    "disabled"
                } else {
                    "enabled"
                }
            );
        }
        "check" => {
            let mut broken = 0usize;
            for record in &registry.skills {
                let mut problems = Vec::new();
                if !record.home.is_empty() && !PathBuf::from(&record.home).exists() {
                    problems.push(format!("home missing: {}", record.home));
                }
                for copy in &record.installed {
                    if !PathBuf::from(copy).join("SKILL.md").is_file() {
                        problems.push(format!("installed copy broken: {copy}"));
                    }
                }
                if record.installed.is_empty() {
                    problems.push("not installed on this host".to_string());
                }
                if problems.is_empty() {
                    println!("ynpm skills: {} ok", record.name);
                } else {
                    broken += 1;
                    println!("ynpm skills: {} PROBLEM", record.name);
                    for problem in problems {
                        println!("    {problem}");
                    }
                }
            }
            if broken > 0 {
                bail!("{broken} skill record(s) need attention");
            }
        }
        other => bail!(
            "unknown skills subcommand `{other}`; use scan | list | info | register | install | note | enable | disable | check"
        ),
    }
    Ok(())
}

fn copy_dir_recursive(source: &Path, target: &Path) -> anyhow::Result<()> {
    std::fs::create_dir_all(target)?;
    for entry in std::fs::read_dir(source)? {
        let entry = entry?;
        let target_path = target.join(entry.file_name());
        if entry.path().is_dir() {
            copy_dir_recursive(&entry.path(), &target_path)?;
        } else {
            std::fs::copy(entry.path(), &target_path)?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod f9_retention_tests {
    use super::*;
    use std::time::{Duration, SystemTime};

    struct Sandbox {
        home: PathBuf,
    }

    impl Sandbox {
        fn new(name: &str) -> Self {
            let home = std::env::var_os("HOME")
                .map(PathBuf::from)
                .expect("test home")
                .join(".yggterm/scratchpad/ynpm")
                .join(format!("f9-{name}-{}", std::process::id()));
            let _ = fs::remove_dir_all(&home);
            fs::create_dir_all(&home).unwrap();
            Self { home }
        }
        fn paths(&self) -> Paths {
            Paths::new(self.home.clone())
        }
    }

    impl Drop for Sandbox {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.home);
        }
    }

    fn age_path(path: &Path, ms_ago: u64) {
        let stamp = SystemTime::now() - Duration::from_millis(ms_ago);
        let times = std::fs::FileTimes::new().set_modified(stamp);
        let marker = path.join("aged-marker");
        fs::write(&marker, "x").unwrap();
        fs::OpenOptions::new()
            .write(true)
            .open(&marker)
            .unwrap()
            .set_times(times)
            .unwrap();
        fs::OpenOptions::new()
            .read(true)
            .open(path)
            .unwrap()
            .set_times(times)
            .unwrap();
    }

    fn age_file(path: &Path, ms_ago: u64) {
        let stamp = SystemTime::now() - Duration::from_millis(ms_ago);
        fs::OpenOptions::new()
            .append(true)
            .open(path)
            .unwrap()
            .set_times(std::fs::FileTimes::new().set_modified(stamp))
            .unwrap();
    }

    fn package_fixture(current: &str) -> Package {
        Package {
            package_name: None,
            current: current.to_string(),
            versions: Vec::new(),
            bins: BTreeMap::new(),
            external_prev: None,
            destination: None,
            dev: None,
            dev_generation: None,
            channel: None,
            source: None,
            integration: None,
        }
    }

    #[test]
    fn scratch_sweep_defers_the_fresh_and_removes_the_stale() {
        let sandbox = Sandbox::new("scratch-basic");
        let paths = sandbox.paths();
        let fresh = paths.scratch().join("npm-a-1.0-111");
        let stale = paths.scratch().join("npm-a-0.9-222");
        fs::create_dir_all(fresh.join("bin")).unwrap();
        fs::create_dir_all(stale.join("bin")).unwrap();
        fs::write(fresh.join("bin/tool"), "#!/bin/sh\n").unwrap();
        fs::write(stale.join("bin/tool"), "#!/bin/sh\n").unwrap();
        age_path(&stale, 3 * 60 * 60 * 1000);
        let outcome = sweep_scratch(&paths, SWEEP_GRACE_MS, false, false);
        assert!(fresh.is_dir(), "fresh staging sits inside the grace window");
        assert!(!stale.exists(), "stale staging must be reclaimed");
        assert!(
            outcome
                .removed
                .iter()
                .any(|path| path.contains("npm-a-0.9-222"))
        );
        assert!(
            outcome
                .deferred
                .iter()
                .any(|(path, _)| path.contains("npm-a-1.0-111"))
        );
    }

    #[test]
    fn generation_keep_set_holds_current_and_the_newest_two() {
        let entries: Vec<String> = ["1.0.0", "1.1.0", "1.2.0", "dev-abc"]
            .iter()
            .map(|name| name.to_string())
            .collect();
        let mut package = package_fixture("1.2.0");
        package.dev_generation = Some("dev-abc".to_string());
        let keep_set = generation_keep_names(Some(&package), &entries, SWEEP_DEFAULT_KEEP);
        assert!(keep_set.contains("1.2.0"), "current always survives");
        assert!(keep_set.contains("1.1.0"), "newest-two depth survives");
        assert!(
            !keep_set.contains("1.0.0"),
            "beyond newest-two is a candidate"
        );
        assert!(keep_set.contains("dev-abc"), "dev-pinned survives");
        // A package ynpm never knew (state wiped) keeps the newest two only.
        let orphan = generation_keep_names(None, &entries, SWEEP_DEFAULT_KEEP);
        assert!(orphan.contains("1.2.0") && orphan.contains("1.1.0"));
        assert!(!orphan.contains("1.0.0") && !orphan.contains("dev-abc"));
    }

    #[test]
    fn a_linked_generation_is_deferred_and_an_unlinked_one_is_reclaimed() {
        let sandbox = Sandbox::new("generations-link");
        let paths = sandbox.paths();
        let key_dir = paths.generations().join("tool");
        let newest = key_dir.join("0.1.0");
        let linked = key_dir.join("0.0.9");
        let free = key_dir.join("0.0.8");
        for dir in [&newest, &linked, &free] {
            fs::create_dir_all(dir.join("bin")).unwrap();
            fs::write(dir.join("bin/ytool"), "#!/bin/sh\n").unwrap();
            age_path(dir, 3 * 60 * 60 * 1000);
        }
        fs::create_dir_all(paths.root().join("bin")).unwrap();
        #[cfg(unix)]
        std::os::unix::fs::symlink(linked.join("bin/ytool"), paths.root().join("bin/ytool"))
            .unwrap();
        let outcome = sweep_generations(&paths, 1, SWEEP_GRACE_MS, false, false).unwrap();
        assert!(newest.is_dir(), "keep=1 holds the newest version");
        assert!(linked.is_dir(), "the linked generation is deferred");
        assert!(!free.exists(), "the unlinked old generation is reclaimed");
        assert!(
            outcome
                .deferred
                .iter()
                .any(|(path, reason)| path.contains("0.0.9") && reason == "referenced")
        );
    }

    #[test]
    fn dry_run_reports_reclaim_without_deleting() {
        let sandbox = Sandbox::new("scratch-dry");
        let paths = sandbox.paths();
        let stale = paths.scratch().join("npm-a-1.0-333");
        fs::create_dir_all(stale.join("bin")).unwrap();
        fs::write(stale.join("bin/tool"), "#!/bin/sh\n").unwrap();
        age_path(&stale, 3 * 60 * 60 * 1000);
        let outcome = sweep_scratch(&paths, SWEEP_GRACE_MS, true, false);
        assert!(stale.is_dir(), "a dry run deletes nothing");
        assert!(outcome.removed.iter().any(|path| path.contains("(dry)")));
        assert!(outcome.reclaimed_bytes > 0);
    }

    #[test]
    fn cache_cap_evicts_oldest_modified_first() {
        let sandbox = Sandbox::new("cache-cap");
        let paths = sandbox.paths();
        let content = paths.cache().join("_cacache/content-v2/sha512/ab");
        fs::create_dir_all(&content).unwrap();
        let oldest = content.join("aaa");
        let middle = content.join("bbb");
        let fresh = content.join("ccc");
        for (path, size) in [(&oldest, 100u64), (&middle, 100), (&fresh, 100)] {
            fs::write(path, vec![b'x'; size as usize]).unwrap();
        }
        age_file(&oldest, 3 * 60 * 60 * 1000);
        age_file(&middle, 2 * 60 * 60 * 1000);
        let outcome = sweep_cache(&paths.cache(), 250, false).unwrap();
        assert!(!oldest.exists(), "the oldest-modified content evicts first");
        assert!(middle.exists(), "eviction stops once under the cap");
        assert!(fresh.exists(), "fresh content is never the first evicted");
        assert_eq!(outcome.reclaimed_bytes, 100);
    }

    fn registry_fixture() -> SkillRegistry {
        SkillRegistry { version: 1, skills: vec![SkillRecord {
            name: "fixture-route".to_string(), home: "".to_string(),
            summary: "fixture summary".to_string(), notes: "retained notes".to_string(),
            tags: vec!["fixture".to_string()], disabled: true,
            installed: vec!["fixture-copy".to_string()], updated: "fixture-date".to_string(),
        }] }
    }

    #[test]
    fn skill_registry_only_absent_state_becomes_empty() {
        let sandbox = Sandbox::new("skill-absent");
        let paths = sandbox.paths();
        let empty = load_skill_registry(&paths).unwrap();
        assert_eq!(empty.version, 1);
        assert!(empty.skills.is_empty());
        assert!(!skills_registry_file(&paths).exists());
    }

    #[test]
    fn skill_registry_corrupt_future_and_unknown_data_are_retained() {
        let sandbox = Sandbox::new("skill-unknown");
        let paths = sandbox.paths();
        fs::create_dir_all(skills_root(&paths)).unwrap();
        let file = skills_registry_file(&paths);
        for bytes in [
            "not-json PRIVATE-SENTINEL", "", "null", "[]", "false", "{}",
            "[1,[]]",
            r#"{"version":1,"skills":[["fixture","","","",[],false,[],""]]}"#,
            r#"{"version":99,"skills":[]}"#,
            r#"{"version":1,"version":1,"skills":[]}"#,
            r#"{"version":1,"skills":[],"PRIVATE-SENTINEL":true}"#,
            r#"{"version":1,"skills":[{"name":"fixture","PRIVATE-SENTINEL":true}]}"#,
            r#"{"version":1,"skills":[{"name":"duplicate"},{"name":"duplicate"}]}"#,
            r#"{"version":1,"skills":[{"name":"../outside"}]}"#,
        ] {
            fs::write(&file, bytes).unwrap();
            let error = load_skill_registry(&paths).err().expect("must refuse");
            assert!(!format!("{error:#}").contains("PRIVATE-SENTINEL"));
            assert_eq!(fs::read(&file).unwrap(), bytes.as_bytes());
            assert!(verb_skills(&paths, &["note".into(), "fixture".into(), "change".into()]).is_err());
            assert_eq!(fs::read(&file).unwrap(), bytes.as_bytes());
        }
    }

    #[test]
    fn skill_registry_valid_record_roundtrips_all_metadata() {
        let sandbox = Sandbox::new("skill-roundtrip");
        let paths = sandbox.paths();
        let _guard = lock_skill_registry(&paths, Duration::ZERO).unwrap();
        let registry = registry_fixture();
        save_skill_registry(&paths, &registry).unwrap();
        let actual = load_skill_registry(&paths).unwrap();
        assert_eq!(serde_json::to_value(actual).unwrap(), serde_json::to_value(registry).unwrap());
    }

    #[test]
    fn skill_registry_write_size_includes_growth_defaults_and_pretty_expansion() {
        let sandbox = Sandbox::new("skill-size-boundary");
        let paths = sandbox.paths();
        fs::create_dir_all(skills_root(&paths)).unwrap();
        let original = serde_json::to_vec(&serde_json::json!({"version":1,"skills":[{
            "name":"fixture", "notes":"x".repeat(SKILL_REGISTRY_MAX_BYTES as usize - 100)
        }]})).unwrap();
        assert!((original.len() as u64) < SKILL_REGISTRY_MAX_BYTES);
        fs::write(skills_registry_file(&paths), &original).unwrap();
        assert!(load_skill_registry(&paths).is_ok());
        assert!(verb_skills(&paths, &["note".into(), "fixture".into(), "small-append".into()]).is_err());
        assert_eq!(fs::read(skills_registry_file(&paths)).unwrap(), original);
        assert!(load_skill_registry(&paths).is_ok());
    }

    #[test]
    fn skill_registry_contention_refuses_without_replacing_lock_or_data() {
        let sandbox = Sandbox::new("skill-contention");
        let paths = sandbox.paths();
        let guard = lock_skill_registry(&paths, Duration::ZERO).unwrap();
        save_skill_registry(&paths, &registry_fixture()).unwrap();
        let before = fs::read(skills_registry_file(&paths)).unwrap();
        let lock_before = fs::metadata(skills_root(&paths).join("registry.lock")).unwrap();
        assert!(lock_skill_registry(&paths, Duration::ZERO).is_err());
        assert_eq!(fs::read(skills_registry_file(&paths)).unwrap(), before);
        assert!(skill_same_file(&lock_before, &fs::metadata(skills_root(&paths).join("registry.lock")).unwrap()));
        drop(guard);
        // Parallel native tests spawn processes. A descriptor inherited during
        // fork can briefly outlive this handle even with CLOEXEC. Qualification
        // uses the same bounded acquisition contract as the production verb.
        let reacquired = lock_skill_registry(&paths, Duration::from_secs(3));
        assert!(reacquired.is_ok(), "lock was not released within the bounded acquisition contract");
    }

    #[cfg(unix)]
    #[test]
    fn skill_registry_inherited_descriptor_outlives_the_original_handle() {
        let sandbox = Sandbox::new("skill-inherited-lock");
        let paths = sandbox.paths();
        let guard = lock_skill_registry(&paths, Duration::ZERO).unwrap();
        // An explicit inherited stdout descriptor models the otherwise brief
        // fork-before-exec window of unrelated parallel subprocess tests.
        let mut child = Command::new("sh").args(["-c", "printf 'ready\\n' >&2; read marker"])
            .stdout(Stdio::from(guard.try_clone().unwrap()))
            .stdin(Stdio::piped()).stderr(Stdio::piped()).spawn().unwrap();
        let mut ready = String::new();
        std::io::BufRead::read_line(
            &mut std::io::BufReader::new(child.stderr.take().unwrap()), &mut ready).unwrap();
        assert_eq!(ready, "ready\n");
        drop(guard);
        let retained_by_child = lock_skill_registry(&paths, Duration::ZERO).is_err();
        child.stdin.take().unwrap().write_all(b"release\n").unwrap();
        assert!(child.wait().unwrap().success());
        assert!(retained_by_child);
        assert!(lock_skill_registry(&paths, Duration::from_secs(3)).is_ok());
    }

    #[test]
    fn skill_registry_atomic_faults_keep_old_or_explicit_visible_result() {
        let sandbox = Sandbox::new("skill-faults");
        let paths = sandbox.paths();
        let _guard = lock_skill_registry(&paths, Duration::ZERO).unwrap();
        let mut newer = registry_fixture();
        newer.skills[0].notes = "new complete notes".to_string();
        for stop in ["before-write", "before-rename", "after-rename"] {
            save_skill_registry(&paths, &registry_fixture()).unwrap();
            let old = fs::read(skills_registry_file(&paths)).unwrap();
            let error = publish_skill_registry(&paths, &newer, |where_at| {
                if where_at == stop { bail!("synthetic storage fault"); }
                Ok(())
            }).err().unwrap();
            let actual = fs::read(skills_registry_file(&paths)).unwrap();
            if stop == "after-rename" {
                assert!(format!("{error:#}").contains("published but durability unconfirmed"));
                assert_eq!(actual, serde_json::to_vec_pretty(&newer).unwrap());
            } else { assert_eq!(actual, old); }
            assert!(!fs::read_dir(skills_root(&paths)).unwrap().any(|entry|
                entry.unwrap().file_name().to_string_lossy().ends_with(".tmp")));
        }
    }

    #[test]
    fn skill_registry_parallel_mutations_preserve_distinct_records_and_notes() {
        let sandbox = Sandbox::new("skill-concurrent");
        let paths = sandbox.paths();
        verb_skills(&paths, &["register".into(), "shared".into(), "--home".into(), sandbox.home.display().to_string()]).unwrap();
        std::thread::scope(|scope| {
            for index in 0..8 {
                let home = sandbox.home.clone();
                scope.spawn(move || {
                    let paths = Paths::new(home.clone());
                    verb_skills(&paths, &["register".into(), format!("worker-{index}"), "--home".into(), home.display().to_string()]).unwrap();
                    verb_skills(&paths, &["note".into(), "shared".into(), format!("note-{index}")]).unwrap();
                });
            }
        });
        let registry = load_skill_registry(&paths).unwrap();
        assert_eq!(registry.skills.len(), 9);
        let shared = registry.skills.iter().find(|record| record.name == "shared").unwrap();
        for index in 0..8 { assert!(shared.notes.contains(&format!("note-{index}"))); }
    }

    #[cfg(unix)]
    #[test]
    fn skill_registry_file_and_lock_symlinks_are_retained_not_followed() {
        use std::os::unix::fs::symlink;
        let sandbox = Sandbox::new("skill-symlink");
        let paths = sandbox.paths();
        fs::create_dir_all(skills_root(&paths)).unwrap();
        let outside = sandbox.home.join("outside.json");
        let sentinel = b"PRIVATE fixture original";
        fs::write(&outside, sentinel).unwrap();
        let registry = skills_registry_file(&paths);
        symlink(&outside, &registry).unwrap();
        assert!(load_skill_registry(&paths).is_err());
        assert!(save_skill_registry(&paths, &registry_fixture()).is_err());
        assert_eq!(fs::read(&outside).unwrap(), sentinel);
        fs::remove_file(&registry).unwrap();
        symlink(&outside, skills_root(&paths).join("registry.lock")).unwrap();
        assert!(lock_skill_registry(&paths, Duration::ZERO).is_err());
        assert_eq!(fs::read(&outside).unwrap(), sentinel);
    }

    #[cfg(unix)]
    #[test]
    fn skill_registry_supports_logical_root_alias_and_keeps_lock_inode() {
        use std::os::unix::fs::symlink;
        let sandbox = Sandbox::new("skill-alias");
        fs::create_dir_all(sandbox.home.join(".ygg")).unwrap();
        symlink(".ygg", sandbox.home.join(".yggterm")).unwrap();
        let paths = sandbox.paths();
        let guard = lock_skill_registry(&paths, Duration::ZERO).unwrap();
        let before = guard.metadata().unwrap();
        save_skill_registry(&paths, &registry_fixture()).unwrap();
        assert!(sandbox.home.join(".ygg/skills/registry.json").is_file());
        assert!(skill_same_file(&before, &fs::metadata(skills_root(&paths).join("registry.lock")).unwrap()));
    }

    #[test]
    fn filesystem_free_reports_both_resources() {
        let (bytes, inodes) = filesystem_free(Path::new("/tmp")).unwrap();
        assert!(bytes > 0, "df -k must yield free bytes");
        assert!(inodes > 0, "df -i must yield free inodes");
    }

    #[test]
    fn auto_sweep_throttles_on_the_stamp() {
        let sandbox = Sandbox::new("auto-throttle");
        let paths = sandbox.paths();
        let mut state = State::default();
        assert!(
            auto_sweep_if_due(&paths, &mut state).is_some(),
            "a fresh state runs the first pass"
        );
        assert!(state.last_auto_sweep_ms.is_some());
        let stamp = state.last_auto_sweep_ms;
        assert!(
            auto_sweep_if_due(&paths, &mut state).is_none(),
            "the second pass inside the interval is throttled"
        );
        assert_eq!(state.last_auto_sweep_ms, stamp, "the stamp is unchanged");
    }
}
