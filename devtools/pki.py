#!/usr/bin/env python3
# /// script
# requires-python = ">=3.12"
# dependencies = ["cryptography>=44"]
# ///
#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Deployment PKI and key management for flownexus.

Creates the two-tier deployment PKI (Root CA, Intermediate CA with
``pathLen:0``), server certificates for Leshan and the firmware host, device
certificates from on-device CSRs, and MCUboot signing keys. All keys are
ECDSA P-256, stored as unencrypted PKCS#8 PEM with mode ``0600`` in
directories with mode ``0700``. See doc/source/security/device_security.rst.

Run standalone with ``uv run devtools/pki.py --help``.
"""

from __future__ import annotations

import argparse
import datetime
import ipaddress
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

# RFC 5280 4.1.2.5: no well-defined expiration date.
NO_EXPIRY = datetime.datetime(9999, 12, 31, 23, 59, 59, tzinfo=datetime.UTC)
CLOCK_SKEW = datetime.timedelta(hours=1)
INTERMEDIATE_DAYS = 15 * 365
SERVER_DAYS = 3 * 365
SERVER_ROLES = ("leshan", "fw")

ROOT_CERT = "ca-root.pem"
ROOT_KEY = "ca-root.key"
INTERMEDIATE_CERT = "ca-intermediate.pem"
INTERMEDIATE_KEY = "ca-intermediate.key"
SERVER_DIR = "server"

ENDPOINT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]{0,63}$")
IMEI_ENDPOINT_RE = re.compile(r"^urn:imei:[0-9]{15}$")


class PkiError(Exception):
    pass


@dataclass(frozen=True)
class Issuer:
    cert: x509.Certificate
    key: ec.EllipticCurvePrivateKey


def generate_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC).replace(microsecond=0)


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _key_usage(*, cert_sign: bool) -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=not cert_sign,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=cert_sign,
        crl_sign=cert_sign,
        encipher_only=False,
        decipher_only=False,
    )


def _build(
    subject: x509.Name,
    public_key: ec.EllipticCurvePublicKey,
    issuer: Issuer | None,
    signing_key: ec.EllipticCurvePrivateKey,
    not_after: datetime.datetime,
    *,
    ca: bool,
    path_length: int | None = None,
    eku: list[x509.ObjectIdentifier] | None = None,
    sans: list[x509.GeneralName] | None = None,
) -> x509.Certificate:
    now = _now()
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer.cert.subject if issuer else subject)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - CLOCK_SKEW)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=ca, path_length=path_length), critical=True)
        .add_extension(_key_usage(cert_sign=ca), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
    )
    if issuer:
        builder = builder.add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer.key.public_key()),
            critical=False,
        )
    if eku:
        builder = builder.add_extension(x509.ExtendedKeyUsage(eku), critical=False)
    if sans:
        builder = builder.add_extension(x509.SubjectAlternativeName(sans), critical=False)
    return builder.sign(signing_key, hashes.SHA256())


def create_root_ca(name: str) -> Issuer:
    key = generate_key()
    cert = _build(_name(f"{name} Root CA"), key.public_key(), None, key, NO_EXPIRY, ca=True)
    return Issuer(cert, key)


def create_intermediate_ca(name: str, root: Issuer, days: int = INTERMEDIATE_DAYS) -> Issuer:
    key = generate_key()
    cert = _build(
        _name(f"{name} Intermediate CA"),
        key.public_key(),
        root,
        root.key,
        _now() + datetime.timedelta(days=days),
        ca=True,
        path_length=0,
    )
    return Issuer(cert, key)


def _san(value: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_address(value))
    except ValueError:
        return x509.DNSName(value)


def issue_server(
    issuer: Issuer, host: str, extra_sans: tuple[str, ...] | list[str] = (), days: int = SERVER_DAYS
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = generate_key()
    sans = [_san(h) for h in dict.fromkeys([host, *extra_sans])]
    cert = _build(
        _name(host),
        key.public_key(),
        issuer,
        issuer.key,
        _now() + datetime.timedelta(days=days),
        ca=False,
        eku=[ExtendedKeyUsageOID.SERVER_AUTH],
        sans=sans,
    )
    return key, cert


def validate_endpoint(endpoint: str) -> None:
    if endpoint.startswith("urn:imei:"):
        if not IMEI_ENDPOINT_RE.fullmatch(endpoint):
            raise PkiError(f"invalid IMEI endpoint {endpoint!r}: expected urn:imei:<15 digits>")
    elif not ENDPOINT_RE.fullmatch(endpoint):
        raise PkiError(
            f"invalid endpoint {endpoint!r}: use 1-64 characters [A-Za-z0-9:._-], "
            "starting with a letter or digit"
        )


def sign_device_public_key(
    issuer: Issuer,
    endpoint: str,
    public_key: ec.EllipticCurvePublicKey,
    *,
    eku: list[x509.ObjectIdentifier] | None = None,
) -> x509.Certificate:
    """Sign a device client certificate; ``eku`` overrides only for negative tests."""
    validate_endpoint(endpoint)
    return _build(
        _name(endpoint),
        public_key,
        issuer,
        issuer.key,
        NO_EXPIRY,
        ca=False,
        eku=[ExtendedKeyUsageOID.CLIENT_AUTH] if eku is None else eku,
    )


def load_csr(data: bytes) -> x509.CertificateSigningRequest:
    try:
        if b"-----BEGIN" in data:
            return x509.load_pem_x509_csr(data)
        return x509.load_der_x509_csr(data)
    except ValueError as exc:
        raise PkiError(f"cannot parse CSR: {exc}") from exc


def csr_endpoint(csr: x509.CertificateSigningRequest, expect: str | None = None) -> str:
    """Validate a device CSR and return its endpoint name (the subject CN)."""
    if not csr.is_signature_valid:
        raise PkiError("CSR signature is invalid")
    key = csr.public_key()
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise PkiError("CSR key must be ECDSA P-256 (secp256r1)")
    attrs = list(csr.subject)
    if len(attrs) != 1 or attrs[0].oid != NameOID.COMMON_NAME:
        subject = csr.subject.rfc4514_string()
        raise PkiError(f"CSR subject must be exactly CN=<endpoint>, got {subject!r}")
    endpoint = attrs[0].value
    validate_endpoint(endpoint)
    if expect is not None and endpoint != expect:
        raise PkiError(f"CSR CN {endpoint!r} does not match expected endpoint {expect!r}")
    return endpoint


def sign_csr(
    issuer: Issuer, csr: x509.CertificateSigningRequest, expect: str | None = None
) -> x509.Certificate:
    endpoint = csr_endpoint(csr, expect)
    return sign_device_public_key(issuer, endpoint, csr.public_key())


# File helpers


def key_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def cert_pem(*certs: x509.Certificate) -> bytes:
    return b"".join(c.public_bytes(serialization.Encoding.PEM) for c in certs)


def make_private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def write_file(path: Path, data: bytes, *, private: bool, force: bool = False) -> Path:
    if path.exists() and not force:
        raise PkiError(f"{path} exists; refusing to overwrite (use --force)")
    mode = 0o600 if private else 0o644
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    path.chmod(mode)
    return path


def load_key(path: Path) -> ec.EllipticCurvePrivateKey:
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise PkiError(f"{path}: not an EC private key")
    return key


def load_cert(path: Path) -> x509.Certificate:
    return x509.load_pem_x509_certificate(path.read_bytes())


def load_intermediate(ca_dir: Path) -> Issuer:
    cert, key = ca_dir / INTERMEDIATE_CERT, ca_dir / INTERMEDIATE_KEY
    if not cert.exists() or not key.exists():
        raise PkiError(f"{ca_dir}: no Intermediate CA (run init-ca first)")
    return Issuer(load_cert(cert), load_key(key))


def write_ca(ca_dir: Path, name: str, force: bool = False) -> tuple[Issuer, Issuer]:
    make_private_dir(ca_dir)
    root = create_root_ca(name)
    intermediate = create_intermediate_ca(name, root)
    write_file(ca_dir / ROOT_KEY, key_pem(root.key), private=True, force=force)
    write_file(ca_dir / ROOT_CERT, cert_pem(root.cert), private=False, force=force)
    write_file(ca_dir / INTERMEDIATE_KEY, key_pem(intermediate.key), private=True, force=force)
    write_file(ca_dir / INTERMEDIATE_CERT, cert_pem(intermediate.cert), private=False, force=force)
    return root, intermediate


def write_server(
    ca_dir: Path, role: str, host: str, sans: tuple[str, ...] | list[str] = (), force: bool = False
) -> Path:
    if role not in SERVER_ROLES:
        raise PkiError(f"unknown server role {role!r}")
    issuer = load_intermediate(ca_dir)
    key, cert = issue_server(issuer, host, sans)
    out = make_private_dir(ca_dir / SERVER_DIR)
    write_file(out / f"{role}.key", key_pem(key), private=True, force=force)
    write_file(out / f"{role}-chain.pem", cert_pem(cert, issuer.cert), private=False, force=force)
    return out


def write_device(ca_dir: Path, endpoint: str, out_dir: Path, force: bool = False) -> Path:
    issuer = load_intermediate(ca_dir)
    key = generate_key()
    cert = sign_device_public_key(issuer, endpoint, key.public_key())
    make_private_dir(out_dir)
    write_file(out_dir / "device.key", key_pem(key), private=True, force=force)
    write_file(out_dir / "device.pem", cert_pem(cert), private=False, force=force)
    write_file(
        out_dir / "device-chain.pem", cert_pem(cert, issuer.cert), private=False, force=force
    )
    shutil.copyfile(ca_dir / ROOT_CERT, out_dir / ROOT_CERT)
    return out_dir


def export_server_bundle(ca_dir: Path, out_dir: Path, force: bool = False) -> list[Path]:
    """Copy only public Root CA and server credentials, never CA private keys."""
    names = [ROOT_CERT]
    server = ca_dir / SERVER_DIR
    for role in SERVER_ROLES:
        if (server / f"{role}.key").exists():
            names += [f"{SERVER_DIR}/{role}.key", f"{SERVER_DIR}/{role}-chain.pem"]
    if len(names) == 1:
        raise PkiError(f"{server}: no server credentials (run issue-server first)")
    make_private_dir(out_dir)
    written = []
    for name in names:
        src = ca_dir / name
        written.append(
            write_file(out_dir / Path(name).name, src.read_bytes(), private=True, force=force)
        )
    return written


# CLI


def _cmd_init_ca(args: argparse.Namespace) -> None:
    write_ca(args.dir, args.name, args.force)
    print(f"Root CA and Intermediate CA written to {args.dir}")
    print(f"Move {args.dir / ROOT_KEY} to offline storage after issuing the Intermediate CA.")


def _cmd_issue_server(args: argparse.Namespace) -> None:
    out = write_server(args.dir, args.role, args.host, args.san, args.force)
    print(f"{args.role}.key and {args.role}-chain.pem written to {out}")


def _cmd_sign_csr(args: argparse.Namespace) -> None:
    issuer = load_intermediate(args.dir)
    cert = sign_csr(issuer, load_csr(args.csr.read_bytes()), args.endpoint)
    write_file(args.out, cert_pem(cert), private=False, force=args.force)
    if args.chain_out:
        write_file(args.chain_out, cert_pem(cert, issuer.cert), private=False, force=args.force)
    print(f"Signed device certificate for {cert.subject.rfc4514_string()} written to {args.out}")


def _cmd_issue_device(args: argparse.Namespace) -> None:
    out = write_device(args.dir, args.endpoint, args.out_dir, args.force)
    print(f"Device credentials for {args.endpoint} written to {out}")


def _cmd_init_mcuboot_key(args: argparse.Namespace) -> None:
    make_private_dir(args.out.parent)
    write_file(args.out, key_pem(generate_key()), private=True, force=args.force)
    print(f"MCUboot ECDSA P-256 signing key written to {args.out}")


def _cmd_export_server_bundle(args: argparse.Namespace) -> None:
    for path in export_server_bundle(args.dir, args.out, args.force):
        print(path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func, help: str, ca_dir: bool = True) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help)
        p.set_defaults(func=func)
        if ca_dir:
            p.add_argument("--dir", type=Path, required=True, help="CA directory")
        p.add_argument("--force", action="store_true", help="overwrite existing files")
        return p

    p = add("init-ca", _cmd_init_ca, "create Root CA and Intermediate CA")
    p.add_argument("--name", required=True, help="deployment name used in CA subjects")

    p = add("issue-server", _cmd_issue_server, "issue a Leshan or firmware-host server cert")
    p.add_argument("--role", choices=SERVER_ROLES, required=True)
    p.add_argument("--host", required=True, help="FQDN (CN and first SAN)")
    p.add_argument("--san", action="append", default=[], help="extra DNS or IP SAN")

    p = add("sign-csr", _cmd_sign_csr, "sign a device CSR (PEM or DER)")
    p.add_argument("--csr", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True, help="device certificate PEM")
    p.add_argument("--chain-out", type=Path, help="device certificate + Intermediate CA PEM")
    p.add_argument("--endpoint", help="require this exact CN (e.g. urn:imei:<IMEI>)")

    p = add("issue-device", _cmd_issue_device, "create dev/test device key and certificate")
    p.add_argument("--endpoint", required=True)
    p.add_argument("--out-dir", type=Path, required=True)

    p = add(
        "init-mcuboot-key", _cmd_init_mcuboot_key, "create an MCUboot signing key", ca_dir=False
    )
    p.add_argument("--out", type=Path, required=True)

    p = add("export-server-bundle", _cmd_export_server_bundle, "copy the production host bundle")
    p.add_argument("--out", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except PkiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
