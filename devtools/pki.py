#!/usr/bin/env python3
# /// script
# requires-python = ">=3.14"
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
import base64
import datetime
import errno
import ipaddress
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

# RFC 5280 4.1.2.5: no well-defined expiration date.
NO_EXPIRY = datetime.datetime(9999, 12, 31, 23, 59, 59, tzinfo=datetime.UTC)
CLOCK_SKEW = datetime.timedelta(hours=1)
SERVER_DAYS = 3 * 365
SERVER_ROLES = ("leshan", "fw")

ROOT_CERT = "ca-root.pem"
ROOT_KEY = "ca-root.key"
INTERMEDIATE_CERT = "ca-intermediate.pem"
INTERMEDIATE_KEY = "ca-intermediate.key"
SERVER_DIR = "server"

ENDPOINT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]{0,63}$")
IMEI_ENDPOINT_RE = re.compile(r"^urn:imei:[0-9]{15}$")
PEM_CSR_RE = re.compile(
    rb"\s*-----BEGIN ((?:NEW )?CERTIFICATE REQUEST)-----\s(.*)\s-----END \1-----\s*", re.DOTALL
)

# DER AlgorithmIdentifier of ecdsa-with-SHA256, without and with a NULL parameter
ECDSA_SHA256 = bytes.fromhex("300a06082a8648ce3d040302")
ECDSA_SHA256_NULL = bytes.fromhex("300c06082a8648ce3d0403020500")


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


def create_intermediate_ca(name: str, root: Issuer) -> Issuer:
    # Non-expiring like device certificates: an expired Intermediate CA would
    # fail chain validation for the whole fleet.
    key = generate_key()
    cert = _build(
        _name(f"{name} Intermediate CA"),
        key.public_key(),
        root,
        root.key,
        NO_EXPIRY,
        ca=True,
        path_length=0,
    )
    return Issuer(cert, key)


HOST_LABEL_RE = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$")


def _san(value: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_address(value))
    except ValueError:
        pass
    labels = value.rstrip(".").split(".")
    if len(value) > 253 or not all(HOST_LABEL_RE.fullmatch(label) for label in labels):
        raise PkiError(f"invalid host {value!r}: expected an IP address or DNS name (A-labels)")
    return x509.DNSName(value.rstrip(".").lower())


def issue_server(
    issuer: Issuer, host: str, extra_sans: tuple[str, ...] | list[str] = (), days: int = SERVER_DAYS
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    sans = [_san(h) for h in dict.fromkeys([host, *extra_sans])]
    common_name = sans[0].value if isinstance(sans[0], x509.DNSName) else host
    key = generate_key()
    not_after = min(_now() + datetime.timedelta(days=days), issuer.cert.not_valid_after_utc)
    cert = _build(
        _name(common_name),
        key.public_key(),
        issuer,
        issuer.key,
        not_after,
        ca=False,
        eku=[ExtendedKeyUsageOID.SERVER_AUTH],
        sans=sans,
    )
    return key, cert


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch) * (2 if i % 2 else 1)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


def validate_endpoint(endpoint: str) -> None:
    """Accept urn:imei:<15-digit IMEI with Luhn check digit> or a plain endpoint name."""
    if endpoint[:9].lower() == "urn:imei:":
        if not IMEI_ENDPOINT_RE.fullmatch(endpoint) or not _luhn_ok(endpoint[9:]):
            raise PkiError(f"invalid IMEI endpoint {endpoint!r}: expected urn:imei:<15-digit IMEI>")
    elif endpoint[:4].lower() == "urn:" or not ENDPOINT_RE.fullmatch(endpoint):
        raise PkiError(
            f"invalid endpoint {endpoint!r}: use urn:imei:<IMEI> or 1-64 characters "
            "[A-Za-z0-9:._-] starting with a letter or digit"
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


def _der_header(tag: int, length: int) -> bytes:
    if length < 0x80:
        return bytes([tag, length])
    size = length.to_bytes((length.bit_length() + 7) // 8)
    return bytes([tag, 0x80 | len(size)]) + size


def _der_element(der: bytes, pos: int, tag: int) -> tuple[int, int]:
    """Return the content start and the end of the DER element at pos."""
    first = der[pos + 1]
    start = pos + 2 + (first & 0x7F if first & 0x80 else 0)
    length = int.from_bytes(der[pos + 2 : start]) if first & 0x80 else first
    if der[pos:start] != _der_header(tag, length) or start + length > len(der):
        raise ValueError("not a DER element")
    return start, start + length


def _drop_null_parameter(der: bytes) -> bytes:
    """Remove the NULL that the nRF9160 adds to ecdsa-with-SHA256.

    RFC 5758 forbids it and cryptography >= 49 rejects it. The field is outside
    the signed part of the CSR, so the signature stays valid. Any other structure
    is returned unchanged.
    """
    try:
        start, end = _der_element(der, 0, 0x30)
        _, algorithm = _der_element(der, start, 0x30)
        _, signature = _der_element(der, algorithm, 0x30)
        _, last = _der_element(der, signature, 0x03)
    except IndexError, ValueError:
        return der
    if der[algorithm:signature] != ECDSA_SHA256_NULL or not last == end == len(der):
        return der
    body = der[start:algorithm] + ECDSA_SHA256 + der[signature:]
    return _der_header(0x30, len(body)) + body


def load_csr(data: bytes) -> x509.CertificateSigningRequest:
    try:
        if pem := PEM_CSR_RE.fullmatch(data):
            data = base64.b64decode(b"".join(pem[2].split()), validate=True)
        return x509.load_der_x509_csr(_drop_null_parameter(data))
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
    """Create a directory with mode 0700; leave the mode of an existing one alone."""
    if not path.is_dir():
        path.mkdir(mode=0o700, parents=True)
        _set_mode(path, 0o700)
    return path


def _set_mode(target: Path | int, mode: int) -> None:
    """Set the mode; vfat/exfat refuse this, so warn if others can access the result."""
    try:
        os.chmod(target, mode)
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.ENOTSUP):
            raise
        actual = stat.S_IMODE(os.stat(target).st_mode)
        if actual & 0o077 & ~mode:
            print(
                f"warning: the file system does not support mode {mode:04o}; "
                f"the result is accessible with mode {actual:04o}",
                file=sys.stderr,
            )


def _check_writable(paths: list[Path], force: bool) -> None:
    if force:
        return
    existing = [str(p) for p in paths if p.exists() or p.is_symlink()]
    if existing:
        raise PkiError(f"refusing to overwrite {', '.join(existing)} (use --force)")


def write_file(path: Path, data: bytes, *, private: bool, force: bool = False) -> Path:
    """Write atomically with the final mode set before any data is written."""
    _check_writable([path], force)
    mode = 0o600 if private else 0o644
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            _set_mode(fd, mode)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if not force:
            # Without --force, never replace a file created meanwhile.
            try:
                os.link(tmp, path)
            except OSError as exc:
                if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EXDEV):
                    raise
                _copy_exclusive(tmp, path, mode)  # vfat/exfat: no hard links
            tmp.unlink()
        else:
            os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return path


def _copy_exclusive(src: Path, dst: Path, mode: int) -> None:
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(src.read_bytes())
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        dst.unlink(missing_ok=True)
        raise


def load_key(path: Path) -> ec.EllipticCurvePrivateKey:
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except TypeError as exc:
        raise PkiError(f"{path}: encrypted keys are not supported") from exc
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise PkiError(f"{path}: not an EC private key")
    return key


def load_cert(path: Path) -> x509.Certificate:
    return x509.load_pem_x509_certificate(path.read_bytes())


def _load_issuer(ca_dir: Path, cert_name: str, key_name: str, hint: str) -> Issuer:
    cert_path, key_path = ca_dir / cert_name, ca_dir / key_name
    if not cert_path.exists() or not key_path.exists():
        raise PkiError(f"{ca_dir}: {cert_name} or {key_name} missing ({hint})")
    issuer = Issuer(load_cert(cert_path), load_key(key_path))
    if issuer.cert.public_key() != issuer.key.public_key():
        raise PkiError(f"{key_path} does not match {cert_path}")
    return issuer


def load_root(ca_dir: Path) -> Issuer:
    return _load_issuer(ca_dir, ROOT_CERT, ROOT_KEY, "Root CA key must be online for this step")


def load_intermediate(ca_dir: Path) -> Issuer:
    return _load_issuer(ca_dir, INTERMEDIATE_CERT, INTERMEDIATE_KEY, "run init-ca first")


def write_ca(ca_dir: Path, name: str, force: bool = False) -> tuple[Issuer, Issuer]:
    paths = [ca_dir / n for n in (ROOT_KEY, ROOT_CERT, INTERMEDIATE_KEY, INTERMEDIATE_CERT)]
    _check_writable(paths, force)
    make_private_dir(ca_dir)
    root = create_root_ca(name)
    intermediate = create_intermediate_ca(name, root)
    write_file(ca_dir / ROOT_KEY, key_pem(root.key), private=True, force=force)
    write_file(ca_dir / ROOT_CERT, cert_pem(root.cert), private=False, force=force)
    write_intermediate(ca_dir, intermediate, force)
    return root, intermediate


def write_intermediate(ca_dir: Path, intermediate: Issuer, force: bool = False) -> None:
    _check_writable([ca_dir / INTERMEDIATE_KEY, ca_dir / INTERMEDIATE_CERT], force)
    write_file(ca_dir / INTERMEDIATE_KEY, key_pem(intermediate.key), private=True, force=force)
    write_file(ca_dir / INTERMEDIATE_CERT, cert_pem(intermediate.cert), private=False, force=force)


def rotate_intermediate(ca_dir: Path, name: str, force: bool = False) -> Issuer:
    """Issue a new Intermediate CA from the (temporarily online) Root CA key.

    For planned rollover only: the old Intermediate CA stays trusted because
    there is no revocation. A compromised Intermediate CA needs a new Root CA
    and reprovisioning of the fleet.
    """
    intermediate = create_intermediate_ca(name, load_root(ca_dir))
    write_intermediate(ca_dir, intermediate, force)
    return intermediate


def write_server(
    ca_dir: Path, role: str, host: str, sans: tuple[str, ...] | list[str] = (), force: bool = False
) -> Path:
    if role not in SERVER_ROLES:
        raise PkiError(f"unknown server role {role!r}")
    out = ca_dir / SERVER_DIR
    _check_writable([out / f"{role}.key", out / f"{role}-chain.pem"], force)
    issuer = load_intermediate(ca_dir)
    key, cert = issue_server(issuer, host, sans)
    make_private_dir(out)
    write_file(out / f"{role}.key", key_pem(key), private=True, force=force)
    write_file(out / f"{role}-chain.pem", cert_pem(cert, issuer.cert), private=False, force=force)
    return out


def write_device(ca_dir: Path, endpoint: str, out_dir: Path, force: bool = False) -> Path:
    names = ("device.key", "device.pem", "device-chain.pem", ROOT_CERT)
    _check_writable([out_dir / n for n in names], force)
    issuer = load_intermediate(ca_dir)
    key = generate_key()
    cert = sign_device_public_key(issuer, endpoint, key.public_key())
    make_private_dir(out_dir)
    write_file(out_dir / "device.key", key_pem(key), private=True, force=force)
    write_file(out_dir / "device.pem", cert_pem(cert), private=False, force=force)
    write_file(
        out_dir / "device-chain.pem", cert_pem(cert, issuer.cert), private=False, force=force
    )
    write_file(out_dir / ROOT_CERT, (ca_dir / ROOT_CERT).read_bytes(), private=False, force=force)
    return out_dir


def _check_server_credentials(ca_dir: Path, role: str) -> None:
    server = ca_dir / SERVER_DIR
    chain_path = server / f"{role}-chain.pem"
    chain = x509.load_pem_x509_certificates(chain_path.read_bytes())
    if load_key(server / f"{role}.key").public_key() != chain[0].public_key():
        raise PkiError(f"{role}.key does not match {chain_path}")
    issuers = [*chain[1:], load_cert(ca_dir / ROOT_CERT)]
    try:
        for cert, issuer in zip(chain, issuers, strict=True):
            cert.verify_directly_issued_by(issuer)
    except (InvalidSignature, TypeError, ValueError) as exc:
        raise PkiError(
            f"{chain_path} does not chain to {ROOT_CERT} (run issue-server again)"
        ) from exc


def export_server_bundle(
    ca_dir: Path, out_dir: Path, force: bool = False, allow_partial: bool = False
) -> list[Path]:
    """Copy the Root CA certificate and server credentials, never CA private keys."""
    names = [ROOT_CERT]
    server = ca_dir / SERVER_DIR
    roles = [r for r in SERVER_ROLES if (server / f"{r}.key").exists()]
    if not roles:
        raise PkiError(f"{server}: no server credentials (run issue-server first)")
    missing = [r for r in SERVER_ROLES if r not in roles]
    if missing and not allow_partial:
        raise PkiError(
            f"{server}: missing server credentials for {', '.join(missing)} "
            "(run issue-server or pass --allow-partial)"
        )
    for role in roles:
        _check_server_credentials(ca_dir, role)
        names += [f"{SERVER_DIR}/{role}.key", f"{SERVER_DIR}/{role}-chain.pem"]
    _check_writable([out_dir / Path(n).name for n in names], force)
    make_private_dir(out_dir)
    if stat.S_IMODE(out_dir.stat().st_mode) & 0o077:
        print(
            f"warning: {out_dir} is accessible by group or others; use mode 0700", file=sys.stderr
        )
    return [
        write_file(
            out_dir / Path(name).name, (ca_dir / name).read_bytes(), private=True, force=force
        )
        for name in names
    ]


# CLI


def _cmd_init_ca(args: argparse.Namespace) -> None:
    write_ca(args.dir, args.name, args.force)
    print(f"Root CA and Intermediate CA written to {args.dir}")
    print(f"Move {args.dir / ROOT_KEY} to offline storage now.")


def _cmd_issue_intermediate(args: argparse.Namespace) -> None:
    rotate_intermediate(args.dir, args.name, args.force)
    print(f"New Intermediate CA written to {args.dir}.")
    print("The old Intermediate CA stays trusted (planned rollover only). After a compromise,")
    print("create a new Root CA with init-ca and reprovision every device.")


def _cmd_issue_server(args: argparse.Namespace) -> None:
    try:
        ipaddress.ip_address(args.host)
    except ValueError:
        pass
    else:
        print(
            f"warning: {args.host} is an IP address; Zephyr DTLS clients verify DNS hostnames only",
            file=sys.stderr,
        )
    out = write_server(args.dir, args.role, args.host, args.san, args.force)
    print(f"{args.role}.key and {args.role}-chain.pem written to {out}")


def _cmd_sign_csr(args: argparse.Namespace) -> None:
    _check_writable([p for p in (args.out, args.chain_out) if p], args.force)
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
    for path in export_server_bundle(args.dir, args.out, args.force, args.allow_partial):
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

    p = add(
        "issue-intermediate",
        _cmd_issue_intermediate,
        "planned Intermediate CA rollover (needs the Root CA key online)",
    )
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
    p.add_argument(
        "--allow-partial",
        action="store_true",
        help="export even if only one of leshan/fw has been issued",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except (PkiError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
