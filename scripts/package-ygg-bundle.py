#!/usr/bin/env python3
"""Assemble and sign the per-user Linux release bundle of `ygg`.

    scripts/package-ygg-bundle.py --release-seq N --key KEY.pem [--bin-dir DIR] [--out DIR]

The output directory is what `ygg join --install` reads (manifest.json, its
signature and the archive), plus the public key. The first-install script,
scripts/ygg-bundle-install.py, is deliberately not in it: publish it by a
channel the bundle's mirror does not control.
The key is a PEM Ed25519 private key, given by --key or $YGG_RELEASE_SIGNING_KEY.
Nothing is compiled here: the binaries must already be built, on the
architecture the bundle is for.
"""
import argparse
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / ".agents" / "skills" / "yggterm-agent-fleet"
sys.path.insert(0, str(SKILL))
import ygg_v1  # noqa: E402  (the consumer of what is built here)

BINARIES = ("yggterm-headless", "ynpm")  # row/daemon verbs; `ygg ynpm` and `ygg skills`
PYTHON_MINIMUM = "3.10"  # the floor `ygg join` already probes peers for
# PyYAML is read only by the swarm configuration loader, which degrades without it.
OPTIONAL_MODULES = ["yaml"]
COMMANDS = ["bash", "python3", "openssl", "readlink", "dirname"]
OPTIONAL_COMMANDS = ["flock", "git", "rsync", "ssh", "systemctl", "tailscale"]


def kernel_files() -> list:
    """The tracked kernel modules, without its tests, fixtures and design notes.
    Tracked only, so a stray local file never enters a signed release."""
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z", "tools/swarmharness"],
                         capture_output=True, check=True).stdout.decode()
    keep = []
    for rel in filter(None, out.split("\0")):
        path = Path(rel).relative_to("tools/swarmharness")
        if path.suffix in (".py", ".json") and not path.name.startswith("test_") \
                and path.parts[0] not in ("fixtures", "config", "control"):
            keep.append(("swarmharness/" + path.as_posix(), (ROOT / rel).read_bytes(), 0o644))
    return keep


def porcelain_files() -> list:
    """Exactly the dispersal shipment, so there is one list of ygg verbs."""
    spec = json.loads((SKILL / "ygg-verbs.json").read_text())
    names = spec["tier_base"] + spec["owner_managed"] + spec["tier_gui"] + spec["tier_data"] + ["ygg-verbs.json"]
    # read_bytes follows the repository's kernel aliases: the bundle holds real files
    return [(n, (SKILL / n).read_bytes(), 0o755 if n in spec["executable"] else 0o644)
            for n in dict.fromkeys(names)]


def binary_files(bin_dir: Path, version: str) -> list:
    out = []
    with tempfile.TemporaryDirectory(prefix="ygg-bundle-home-") as home:  # --version writes state
        for name in BINARIES:
            path = bin_dir / name
            try:
                said = subprocess.run([str(path.resolve()), "--version"], capture_output=True, text=True,
                                      timeout=30, env={"HOME": home, "PATH": os.environ.get("PATH", "")}).stdout
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise SystemExit(f"package-ygg-bundle: cannot run {name} from {bin_dir}: {exc}")
            if version not in said.split():
                raise SystemExit(f"package-ygg-bundle: {name} reports {said.strip()!r}, the workspace is {version}; "
                                 "rebuild the binaries")
            out.append((name, path.read_bytes(), 0o755))
    return out


def glibc_floor(binaries: list):
    """The newest glibc symbol version the binaries name, or None."""
    found = [tuple(map(int, m)) for _, data, _ in binaries for m in re.findall(rb"GLIBC_(\d+)\.(\d+)", data)]
    return "%d.%d" % max(found) if found else None


def archive_bytes(files: list) -> bytes:
    """Same inputs, same bytes: an exact reinstall is accepted, a changed one is not."""
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=0) as gz, \
            tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
        for name, data, mode in sorted(files):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), mode
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def openssl(*args) -> bytes:
    res = subprocess.run(["openssl", *args], capture_output=True)
    if res.returncode != 0:
        raise SystemExit(f"package-ygg-bundle: openssl {args[0]} failed: {res.stderr.decode(errors='replace')[:300]}")
    return res.stdout


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--release-seq", type=int, required=True,
                    help="rises with every published release; hosts refuse a lower one")
    ap.add_argument("--key", default=os.environ.get("YGG_RELEASE_SIGNING_KEY"))
    ap.add_argument("--bin-dir", type=Path, default=ROOT / "target" / "release")
    ap.add_argument("--out", type=Path, default=ROOT / "dist" / "ygg-bundle")
    args = ap.parse_args(argv)
    if not args.key or not Path(args.key).is_file():
        ap.error("a signing key is required: --key or $YGG_RELEASE_SIGNING_KEY")
    if not 0 < args.release_seq <= 1 << 40:  # a fresh host's floor is 0, which only an identical release meets
        ap.error("--release-seq must be a positive integer up to 2**40")

    version = tomllib.loads((ROOT / "Cargo.toml").read_text())["workspace"]["package"]["version"]
    arch = ygg_v1.local_arch()
    binaries = binary_files(args.bin_dir, version)
    files = porcelain_files() + kernel_files() + binaries
    inventory = {
        "schema_version": 1, "version": version, "arch": arch,
        "requirements": {
            "os": "linux", "glibc": glibc_floor(binaries),
            "python": {"minimum": PYTHON_MINIMUM, "modules": [], "optional_modules": OPTIONAL_MODULES},
            "commands": COMMANDS, "optional_commands": OPTIONAL_COMMANDS,
        },
        "files": [{"path": n, "sha256": hashlib.sha256(d).hexdigest(), "mode": "%o" % m} for n, d, m in sorted(files)],
    }
    files.append(("bundle.json", (json.dumps(inventory, indent=2) + "\n").encode(), 0o644))
    archive = archive_bytes(files)
    if len(archive) > ygg_v1.MAX_RELEASE_STREAM_BYTES - (1 << 20):
        raise SystemExit("package-ygg-bundle: the archive is too large to transfer to a peer; "
                         "package release binaries, not debug ones")
    # The installer accepts exactly these keys; everything else about the
    # release is in bundle.json, covered by the archive hash signed here.
    manifest = json.dumps({"schema_version": 1, "version": version, "arch": arch, "release_seq": args.release_seq,
                           "sha256": hashlib.sha256(archive).hexdigest()}).encode()

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "manifest.json").write_bytes(manifest)
    openssl("pkeyutl", "-sign", "-inkey", args.key, "-rawin", "-in", str(args.out / "manifest.json"),
            "-out", str(args.out / "manifest.json.sig"))
    pub = openssl("pkey", "-in", args.key, "-pubout")
    (args.out / "release-signing.pub").write_bytes(pub)
    (args.out / f"ygg-{version}-{arch}.tar.gz").write_bytes(archive)

    print(f"bundle: {args.out}  version {version} {arch} release_seq {args.release_seq}")
    print(f"trust key sha256: {hashlib.sha256(pub).hexdigest()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
