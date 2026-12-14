#!/usr/bin/env python3
#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Vendor the browser libraries of the new frontend from the npm registry.

Each package in vendor_frontend.json is downloaded as an npm tarball, checked against the
pinned and the registry ``dist.integrity`` (sha512), and only the listed files
plus the license are written to ``server/django/staticfiles/vendor/<dir>/``.
A ``sprite`` entry merges the listed SVG icons into one sprite of ``<symbol id="tabler-<name>">``.
The vendor directory is rebuilt from scratch, so removed files disappear.
sourceMappingURL comments are stripped because the source maps are not vendored.

Usage: devtools/vendor_frontend.py [--outdated | --check]
"""

import argparse
import base64
import filecmp
import hashlib
import io
import json
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

REGISTRY = "https://registry.npmjs.org"
VENDOR_DIR = Path(__file__).resolve().parent.parent / "server/django/staticfiles/vendor"

MANIFEST = json.loads(Path(__file__).with_suffix(".json").read_text())
SOURCE_MAP_RE = re.compile(
    rb"^[ \t]*(?://[#@] sourceMappingURL=[^\r\n]*|/\*[#@] sourceMappingURL=[^*]*\*/)[ \t]*\r?\n?",
    re.MULTILINE,
)
SVG_RE = re.compile(r"<svg(?P<attrs>[^>]*)>(?P<body>.*)</svg>", re.DOTALL)
BOUNDING_PATH_RE = re.compile(r'<path stroke="none" d="M0 0h24v24H0z" fill="none"\s*/>')


def fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()


def registry_metadata(package: str, version: str = "") -> dict:
    path = urllib.parse.quote(package, safe="@")
    suffix = f"/{urllib.parse.quote(version)}" if version else ""
    return json.loads(fetch(f"{REGISTRY}/{path}{suffix}"))


def sha512_integrity(data: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def read_member(archive: tarfile.TarFile, name: str) -> bytes:
    member = archive.getmember(f"package/{name}")
    if not member.isfile():
        raise SystemExit(f"{name} is not a regular file in the tarball")
    return archive.extractfile(member).read()


def symbol(name: str, svg: str) -> str:
    """Turn a Tabler outline icon into a sprite symbol; the stroke width comes from CSS."""
    match = SVG_RE.fullmatch(svg.strip())
    if not match or 'viewBox="0 0 24 24"' not in match["attrs"]:
        raise SystemExit(f"icon {name}: unexpected SVG markup")
    body = re.sub(r">\s+<", "><", BOUNDING_PATH_RE.sub("", match["body"]).strip())
    return (
        f'<symbol id="tabler-{name}" viewBox="0 0 24 24"><g fill="none" stroke="currentColor" '
        f'stroke-linecap="round" stroke-linejoin="round">{body}</g></symbol>'
    )


def sprite(archive: tarfile.TarFile, entry: dict) -> bytes:
    spec = entry["sprite"]
    lines = [
        f"<!-- {entry['package']}@{entry['version']}, MIT, see LICENSE -->",
        '<svg xmlns="http://www.w3.org/2000/svg">',
        *(
            symbol(name, read_member(archive, spec["source"].format(name)).decode())
            for name in spec["icons"]
        ),
        "</svg>",
    ]
    return "\n".join(lines).encode() + b"\n"


def vendor(entry: dict, target: Path) -> None:
    name, version = entry["package"], entry["version"]
    meta = registry_metadata(name, version)
    if meta["dist"]["integrity"] != entry["integrity"]:
        raise SystemExit(
            f"{name}@{version}: registry integrity {meta['dist']['integrity']} "
            f"differs from the manifest {entry['integrity']}"
        )
    tarball = fetch(meta["dist"]["tarball"])
    if sha512_integrity(tarball) != entry["integrity"]:
        raise SystemExit(f"{name}@{version}: tarball does not match its integrity")

    names = [Path(path).name for path in entry["files"]]
    if "sprite" in entry:
        names.append(entry["sprite"]["output"])
    if len(set(names)) != len(names) or "LICENSE" in names or "VERSION" in names:
        raise SystemExit(f"{name}@{version}: two files map to the same target name")
    out = target / entry["dir"]
    out.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as archive:
        for path in entry["files"]:
            data = read_member(archive, path)
            if path.endswith((".js", ".css")):
                data = SOURCE_MAP_RE.sub(b"", data)
            (out / Path(path).name).write_bytes(data)
        if "sprite" in entry:
            (out / entry["sprite"]["output"]).write_bytes(sprite(archive, entry))
        if "license" in entry:
            (out / "LICENSE").write_bytes(read_member(archive, entry["license"]))
    if "license_url" in entry:
        text = fetch(entry["license_url"])
        if hashlib.sha256(text).hexdigest() != entry["license_sha256"]:
            raise SystemExit(f"{name}: license file does not match its sha256")
        (out / "LICENSE").write_bytes(text)
    (out / "VERSION").write_text(f"{name}@{version}\n")
    print(f"{name}@{version}: {', '.join(sorted(p.name for p in out.iterdir()))}")


def outdated() -> int:
    stale = 0
    for entry in MANIFEST:
        latest = registry_metadata(entry["package"])["dist-tags"]["latest"]
        mark = "" if latest == entry["version"] else "  (update available)"
        stale += bool(mark)
        print(f"{entry['package']}: {entry['version']} latest {latest}{mark}")
    return 1 if stale else 0


def differences(cmp: filecmp.dircmp, prefix: str = "") -> list[str]:
    found = [f"only in vendored tree: {prefix}{n}" for n in cmp.left_only]
    found += [f"missing from vendored tree: {prefix}{n}" for n in cmp.right_only]
    found += [f"differs: {prefix}{n}" for n in cmp.diff_files + cmp.funny_files]
    for name, sub in cmp.subdirs.items():
        found += differences(sub, f"{prefix}{name}/")
    return found


def check() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp) / "vendor"
        for entry in MANIFEST:
            vendor(entry, staging)
        filecmp.clear_cache()
        found = differences(filecmp.dircmp(VENDOR_DIR, staging, ignore=[], shallow=False))
    for line in found:
        print(line)
    print("vendored tree differs" if found else "vendored tree is up to date")
    return 1 if found else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--outdated", action="store_true", help="compare the manifest with npm latest"
    )
    mode.add_argument(
        "--check", action="store_true", help="rebuild in a temp dir and compare with the tree"
    )
    args = parser.parse_args()
    if args.outdated:
        return outdated()
    if args.check:
        return check()

    with tempfile.TemporaryDirectory(dir=VENDOR_DIR.parent) as tmp:
        staging = Path(tmp) / "vendor"
        for entry in MANIFEST:
            vendor(entry, staging)
        shutil.rmtree(VENDOR_DIR, ignore_errors=True)
        staging.rename(VENDOR_DIR)
    return 0


if __name__ == "__main__":
    sys.exit(main())
