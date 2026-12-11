#!/usr/bin/env python3
"""First install of a signed `ygg` bundle on a host that has no `ygg` yet.

    python3 -I ygg-bundle-install.py --trust-key-sha256 HEX

Run it from the bundle directory. HEX is the hash of the release key, obtained
from the publisher by a route other than the bundle itself. The signature and
the archive hash are checked before anything from the archive runs; the install
is then the one `ygg release install` performs. Needs python3 and openssl.
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile


def refuse(why: str):
    raise SystemExit("ygg-bundle-install: " + why)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--trust-key-sha256", required=True)
    ap.add_argument("--bundle", type=Path, default=Path(__file__).resolve().parent)
    args = ap.parse_args()
    pin = args.trust_key_sha256.lower()
    try:
        manifest = (args.bundle / "manifest.json").read_bytes()
        sig = (args.bundle / "manifest.json.sig").read_bytes()
        pub = (args.bundle / "release-signing.pub").read_bytes()
        if hashlib.sha256(pub).hexdigest() != pin:
            refuse("the bundle's key is not the pinned release key")
        with tempfile.TemporaryDirectory(prefix="ygg-install-") as tmp:
            copies = {}
            for name, data in (("manifest", manifest), ("sig", sig), ("pub", pub)):
                copies[name] = os.path.join(tmp, name)
                Path(copies[name]).write_bytes(data)
            if subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", copies["pub"], "-rawin",
                               "-in", copies["manifest"], "-sigfile", copies["sig"]],
                              capture_output=True).returncode != 0:
                refuse("manifest signature verification failed")
            doc = json.loads(manifest)
            archive = (args.bundle / f"ygg-{doc['version']}-{doc['arch']}.tar.gz").read_bytes()
            if hashlib.sha256(archive).hexdigest() != doc["sha256"]:
                refuse("the archive does not match the signed manifest")
            code = os.path.join(tmp, "code")
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tf:
                for member in tf.getmembers():  # the signed installer's own modules
                    if member.isreg() and "/" not in member.name and member.name.endswith((".py", ".json")):
                        Path(code).mkdir(exist_ok=True)
                        Path(code, member.name).write_bytes(tf.extractfile(member).read())
            sys.dont_write_bytecode = True
            sys.path.insert(0, code)
            import ygg_v1
            root = ygg_v1.resolve_ygg_root()
            try:
                ygg_v1.install_release(root, manifest, sig, archive, shipped_pub=pub, trust_key_sha256=pin)
            except ygg_v1.V1Error as exc:
                refuse(ygg_v1.ERROR_CATALOG[exc.error_code])
    except (OSError, ValueError, KeyError, tarfile.TarError) as exc:
        refuse(f"cannot install this bundle ({type(exc).__name__}: {exc})")

    active = Path(root) / "bin" / "ygg"
    print(f"installed ygg {doc['version']}: {active}")
    local = Path.home() / ".local" / "bin"
    local.mkdir(parents=True, exist_ok=True)
    # ~/.local/bin is where fleet peers look for `ygg`. Existing files are left
    # alone; the wrappers follow `active` across upgrades.
    link = local / "ygg"
    if not os.path.lexists(link):
        link.symlink_to(active)
    elif link.resolve() != active.resolve():
        print(f"note: {link} already exists and still runs its own copy")
    for name in ("yggterm-headless", "ynpm"):
        wrapper = local / name
        if not os.path.lexists(wrapper):
            wrapper.write_text('#!/bin/sh\n# runs the binary of the active ygg release\n'
                               f'exec "$(dirname -- "$(readlink -f -- "{active}")")/{name}" "$@"\n')
            wrapper.chmod(0o755)
    print("next: ~/.local/bin/ygg init")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
