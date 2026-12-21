#!/usr/bin/env python3
#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Regenerate the committed test-only PKI in this directory.

TEST ONLY: every private key here is public. Leshan unit tests, the E2E and
contract stacks, the image smoke test, the local compose stack, and the
native_sim client use these credentials. Never deploy them.

Run from the repository root: uv run --extra test python devtools/test-pki/generate.py
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from devtools import pki  # noqa: E402

HERE = Path(__file__).resolve().parent
LESHAN_HOSTS = ["localhost", "127.0.0.1", "::1", "leshan", "flownexus-leshan"]
FW_HOSTS = ["localhost", "127.0.0.1", "::1", "fw", "flownexus-fw"]
# Endpoint names of the native_sim DTLS devices; CN must equal ep.
DEVICES = ["e2e-dtls-1", "e2e-dtls-2"]


def _device(out: Path, issuer: pki.Issuer, root: pki.Issuer, endpoint: str, **kwargs) -> None:
    key = pki.generate_key()
    cert = pki.sign_device_public_key(issuer, endpoint, key.public_key(), **kwargs)
    out.mkdir(parents=True)
    pki.write_file(out / "device.key", pki.key_pem(key), private=False)
    pki.write_file(out / "device-chain.pem", pki.cert_pem(cert, issuer.cert), private=False)
    pki.write_file(out / "ca-root.pem", pki.cert_pem(root.cert), private=False)


def main() -> None:
    for sub in ("ca", "server", "devices"):
        shutil.rmtree(HERE / sub, ignore_errors=True)
    root = pki.create_root_ca("flownexus test")
    intermediate = pki.create_intermediate_ca("flownexus test", root)
    ca = HERE / "ca"
    ca.mkdir()
    for name, data in (
        (pki.ROOT_KEY, pki.key_pem(root.key)),
        (pki.ROOT_CERT, pki.cert_pem(root.cert)),
        (pki.INTERMEDIATE_KEY, pki.key_pem(intermediate.key)),
        (pki.INTERMEDIATE_CERT, pki.cert_pem(intermediate.cert)),
    ):
        pki.write_file(ca / name, data, private=False)

    server = HERE / "server"
    server.mkdir()
    pki.write_file(server / "ca-root.pem", pki.cert_pem(root.cert), private=False)
    for role, hosts in (("leshan", LESHAN_HOSTS), ("fw", FW_HOSTS)):
        key, cert = pki.issue_server(intermediate, hosts[0], hosts[1:], days=100 * 365)
        pki.write_file(server / f"{role}.key", pki.key_pem(key), private=False)
        pki.write_file(
            server / f"{role}-chain.pem", pki.cert_pem(cert, intermediate.cert), private=False
        )

    devices = HERE / "devices"
    for endpoint in DEVICES:
        _device(devices / endpoint, intermediate, root, endpoint)
    _device(devices / "no-client-auth", intermediate, root, DEVICES[0], eku=[])
    rogue_root = pki.create_root_ca("rogue")
    rogue = pki.create_intermediate_ca("rogue", rogue_root)
    _device(devices / "untrusted-ca", rogue, root, DEVICES[0])
    untrusted_server = devices / "untrusted-server"
    shutil.copytree(devices / DEVICES[0], untrusted_server)
    pki.write_file(
        untrusted_server / "ca-root.pem", pki.cert_pem(rogue_root.cert), private=False, force=True
    )


if __name__ == "__main__":
    main()
