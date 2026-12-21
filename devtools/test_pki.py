#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Unit tests for devtools/pki.py."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from devtools import pki


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _csr(
    cn: str | None = "urn:imei:352656101080664", key=None, extra=()
) -> x509.CertificateSigningRequest:
    key = key or pki.generate_key()
    attrs = [x509.NameAttribute(NameOID.COMMON_NAME, cn)] if cn else []
    attrs += list(extra)
    return x509.CertificateSigningRequestBuilder(x509.Name(attrs)).sign(key, hashes.SHA256())


def _verify(cert: x509.Certificate, issuer: x509.Certificate) -> None:
    cert.verify_directly_issued_by(issuer)


@pytest.fixture(scope="module")
def ca() -> tuple[pki.Issuer, pki.Issuer]:
    root = pki.create_root_ca("test")
    return root, pki.create_intermediate_ca("test", root)


def test_ca_profiles(ca):
    root, intermediate = ca
    _verify(root.cert, root.cert)
    _verify(intermediate.cert, root.cert)
    for issuer in ca:
        assert isinstance(issuer.key.curve, ec.SECP256R1)
        bc = issuer.cert.extensions.get_extension_for_class(x509.BasicConstraints)
        assert bc.critical and bc.value.ca
        ku = issuer.cert.extensions.get_extension_for_class(x509.KeyUsage).value
        assert ku.key_cert_sign and not ku.digital_signature
    assert root.cert.subject.rfc4514_string() == "CN=test Root CA"
    assert (
        root.cert.extensions.get_extension_for_class(x509.BasicConstraints).value.path_length
        is None
    )
    inter_bc = intermediate.cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    assert inter_bc.path_length == 0
    assert intermediate.cert.not_valid_after_utc < pki.NO_EXPIRY


def test_server_profile(ca):
    _, intermediate = ca
    key, cert = pki.issue_server(intermediate, "lwm2m.example.org", ["127.0.0.1", "leshan"])
    _verify(cert, intermediate.cert)
    assert isinstance(key.curve, ec.SECP256R1)
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(eku) == [ExtendedKeyUsageOID.SERVER_AUTH]
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.DNSName) == ["lwm2m.example.org", "leshan"]
    assert [str(ip) for ip in san.get_values_for_type(x509.IPAddress)] == ["127.0.0.1"]
    assert not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca


def test_sign_csr_device_profile(ca):
    _, intermediate = ca
    csr = _csr()
    cert = pki.sign_csr(intermediate, csr, expect="urn:imei:352656101080664")
    _verify(cert, intermediate.cert)
    assert cert.subject.rfc4514_string() == "CN=urn:imei:352656101080664"
    assert cert.public_key() == csr.public_key()
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(eku) == [ExtendedKeyUsageOID.CLIENT_AUTH]
    assert cert.not_valid_after_utc == pki.NO_EXPIRY
    der = cert.tbs_certificate_bytes
    assert b"99991231235959Z" in der


@pytest.mark.parametrize(
    ("cn", "expect", "message"),
    [
        ("urn:imei:12345", None, "invalid IMEI endpoint"),
        ("bad endpoint", None, "invalid endpoint"),
        ("-leading", None, "invalid endpoint"),
        ("urn:imei:352656101080664", "urn:imei:352656101080665", "does not match"),
        (None, None, "exactly CN"),
    ],
)
def test_sign_csr_rejects(ca, cn, expect, message):
    with pytest.raises(pki.PkiError, match=message):
        pki.sign_csr(ca[1], _csr(cn), expect=expect)


def test_sign_csr_rejects_extra_subject_and_wrong_curve(ca):
    extra = [x509.NameAttribute(NameOID.ORGANIZATION_NAME, "x")]
    with pytest.raises(pki.PkiError, match="exactly CN"):
        pki.sign_csr(ca[1], _csr(extra=extra))
    with pytest.raises(pki.PkiError, match="P-256"):
        pki.sign_csr(ca[1], _csr(key=ec.generate_private_key(ec.SECP384R1())))


def test_load_csr_pem_and_der():
    from cryptography.hazmat.primitives import serialization

    csr = _csr()
    for enc in (serialization.Encoding.PEM, serialization.Encoding.DER):
        assert pki.load_csr(csr.public_bytes(enc)).subject == csr.subject
    with pytest.raises(pki.PkiError, match="cannot parse"):
        pki.load_csr(b"garbage")


def test_cli_end_to_end(tmp_path):
    ca_dir = tmp_path / "ca"
    assert pki.main(["init-ca", "--dir", str(ca_dir), "--name", "demo"]) == 0
    assert _mode(ca_dir) == 0o700
    assert _mode(ca_dir / pki.ROOT_KEY) == 0o600
    assert _mode(ca_dir / pki.INTERMEDIATE_KEY) == 0o600
    assert pki.main(["init-ca", "--dir", str(ca_dir), "--name", "demo"]) == 1

    for role, host in (("leshan", "lwm2m.example.org"), ("fw", "fw.example.org")):
        args = ["issue-server", "--dir", str(ca_dir), "--role", role, "--host", host]
        assert pki.main(args) == 0
    server = ca_dir / pki.SERVER_DIR
    chain = x509.load_pem_x509_certificates((server / "leshan-chain.pem").read_bytes())
    assert [c.subject.rfc4514_string() for c in chain] == [
        "CN=lwm2m.example.org",
        "CN=demo Intermediate CA",
    ]
    assert _mode(server / "fw.key") == 0o600

    csr_path = tmp_path / "dev.csr"
    from cryptography.hazmat.primitives import serialization

    csr_path.write_bytes(_csr().public_bytes(serialization.Encoding.DER))
    out, chain_out = tmp_path / "dev.pem", tmp_path / "dev-chain.pem"
    args = ["sign-csr", "--dir", str(ca_dir), "--csr", str(csr_path), "--out", str(out)]
    assert pki.main([*args, "--chain-out", str(chain_out)]) == 0
    assert len(x509.load_pem_x509_certificates(chain_out.read_bytes())) == 2
    assert pki.main([*args, "--force", "--endpoint", "urn:imei:000000000000000"]) == 1

    dev_dir = tmp_path / "device"
    args = ["issue-device", "--dir", str(ca_dir), "--endpoint", "e2e-1", "--out-dir", str(dev_dir)]
    assert pki.main(args) == 0
    assert _mode(dev_dir / "device.key") == 0o600
    assert {p.name for p in dev_dir.iterdir()} == {
        "device.key",
        "device.pem",
        "device-chain.pem",
        "ca-root.pem",
    }

    bundle = tmp_path / "bundle"
    assert pki.main(["export-server-bundle", "--dir", str(ca_dir), "--out", str(bundle)]) == 0
    assert {p.name for p in bundle.iterdir()} == {
        "ca-root.pem",
        "leshan.key",
        "leshan-chain.pem",
        "fw.key",
        "fw-chain.pem",
    }
    assert _mode(bundle) == 0o700
    assert all(_mode(p) == 0o600 for p in bundle.iterdir())

    mcuboot = tmp_path / "mcuboot" / "key.pem"
    assert pki.main(["init-mcuboot-key", "--out", str(mcuboot)]) == 0
    assert _mode(mcuboot) == 0o600
    assert isinstance(pki.load_key(mcuboot).curve, ec.SECP256R1)
    assert b"BEGIN PRIVATE KEY" in mcuboot.read_bytes()


def test_export_without_server_credentials_fails(tmp_path):
    pki.write_ca(tmp_path / "ca", "x")
    with pytest.raises(pki.PkiError, match="no server credentials"):
        pki.export_server_bundle(tmp_path / "ca", tmp_path / "out")
