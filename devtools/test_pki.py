#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Unit tests for devtools/pki.py."""

from __future__ import annotations

import base64
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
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
    assert intermediate.cert.not_valid_after_utc == pki.NO_EXPIRY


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
        ("urn:imei:352656101080665", None, "invalid IMEI endpoint"),
        ("URN:IMEI:1", None, "invalid IMEI endpoint"),
        ("urn:uuid:1234", None, "invalid endpoint"),
        ("bad endpoint", None, "invalid endpoint"),
        ("-leading", None, "invalid endpoint"),
        ("urn:imei:352656101080664", "urn:imei:490154203237518", "does not match"),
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
    csr = _csr()
    for enc in (serialization.Encoding.PEM, serialization.Encoding.DER):
        assert pki.load_csr(csr.public_bytes(enc)).subject == csr.subject
    with pytest.raises(pki.PkiError, match="cannot parse"):
        pki.load_csr(b"garbage")


def test_csr_with_null_signature_parameter(ca):
    """The nRF9160 encodes ecdsa-with-SHA256 with a NULL, which cryptography >= 49 rejects."""
    csr = _csr()
    der = csr.public_bytes(serialization.Encoding.DER)
    assert der[1] < 0x80 or der[1] == 0x81
    body = der[2 if der[1] < 0x80 else 3 :].replace(pki.ECDSA_SHA256, pki.ECDSA_SHA256_NULL)
    modem = b"\x30\x81" + bytes([len(body)]) + body
    pem = b"-----BEGIN CERTIFICATE REQUEST-----\n" + base64.encodebytes(modem)
    pem += b"-----END CERTIFICATE REQUEST-----\n"
    for data in (modem, pem):
        cert = pki.sign_csr(ca[1], pki.load_csr(data))
        assert cert.public_key() == csr.public_key()

    for data in (
        b"\x31" + modem[1:],
        b"\x30\x80" + body,
        modem + b"\x00",
        pem.replace(b"END CERTIFICATE REQUEST", b"END PRIVATE KEY"),
        pem.replace(b"\n", b"\n!", 1),
        b"junk" + pem,
    ):
        with pytest.raises(pki.PkiError, match="cannot parse"):
            pki.load_csr(data)


def test_null_parameter_bytes_in_an_extension_stay():
    extension = x509.UnrecognizedExtension(x509.ObjectIdentifier("1.2.3"), pki.ECDSA_SHA256_NULL)
    csr = (
        x509.CertificateSigningRequestBuilder(x509.Name([]))
        .add_extension(extension, critical=False)
        .sign(pki.generate_key(), hashes.SHA256())
    )
    assert pki.load_csr(csr.public_bytes(serialization.Encoding.DER)) == csr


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


def _openssl_verify(tmp_path, root, intermediate, leaf, purpose, *, ok):
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("openssl not installed")
    files = {}
    for name, cert in (("root", root.cert), ("inter", intermediate.cert), ("leaf", leaf)):
        files[name] = tmp_path / f"{name}.pem"
        files[name].write_bytes(pki.cert_pem(cert))
    cmd = [openssl, "verify", "-CAfile", files["root"], "-untrusted", files["inter"]]
    res = subprocess.run([*cmd, "-purpose", purpose, files["leaf"]], capture_output=True)
    assert (res.returncode == 0) is ok, res.stdout + res.stderr


def test_chains_pass_path_validation(ca, tmp_path):
    from cryptography.x509.verification import PolicyBuilder, Store

    root, intermediate = ca
    store = Store([root.cert])
    _, server = pki.issue_server(intermediate, "lwm2m.example.org")
    PolicyBuilder().store(store).build_server_verifier(x509.DNSName("lwm2m.example.org")).verify(
        server, [intermediate.cert]
    )
    device = pki.sign_csr(intermediate, _csr())
    _openssl_verify(tmp_path, root, intermediate, device, "sslclient", ok=True)
    _openssl_verify(tmp_path, root, intermediate, device, "sslserver", ok=False)
    _openssl_verify(tmp_path, root, intermediate, server, "sslserver", ok=True)
    no_eku = pki.sign_device_public_key(
        intermediate, "e2e-no-eku", pki.generate_key().public_key(), eku=[]
    )
    assert not no_eku.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign
    with pytest.raises(x509.ExtensionNotFound):
        no_eku.extensions.get_extension_for_class(x509.ExtendedKeyUsage)


def test_server_validity_capped_and_hosts_validated(ca):
    _, intermediate = ca
    _, cert = pki.issue_server(intermediate, "10.0.0.1", days=10**6)
    assert cert.not_valid_after_utc <= intermediate.cert.not_valid_after_utc
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert [str(ip) for ip in san.get_values_for_type(x509.IPAddress)] == ["10.0.0.1"]
    for host in ("bad host!", "*.example.org", "a..b", "-x.example.org", "ümlaut.de"):
        with pytest.raises(pki.PkiError, match="invalid host"):
            pki.issue_server(intermediate, host)


def test_init_ca_refuses_partial_state(tmp_path):
    ca_dir = tmp_path / "ca"
    pki.write_ca(ca_dir, "x")
    (ca_dir / pki.ROOT_KEY).unlink()
    root_cert = (ca_dir / pki.ROOT_CERT).read_bytes()
    assert pki.main(["init-ca", "--dir", str(ca_dir), "--name", "x"]) == 1
    assert not (ca_dir / pki.ROOT_KEY).exists()
    assert (ca_dir / pki.ROOT_CERT).read_bytes() == root_cert


def test_existing_directory_mode_untouched(tmp_path):
    out = tmp_path / "shared"
    out.mkdir(mode=0o755)
    out.chmod(0o755)
    assert pki.main(["init-mcuboot-key", "--out", str(out / "k.pem")]) == 0
    assert _mode(out) == 0o755
    assert _mode(out / "k.pem") == 0o600


def test_force_replaces_with_private_mode_and_no_symlink_follow(tmp_path):
    target = tmp_path / "victim"
    target.write_text("keep")
    link = tmp_path / "k.pem"
    link.symlink_to(target)
    assert pki.main(["init-mcuboot-key", "--out", str(link)]) == 1
    assert target.read_text() == "keep"
    loose = tmp_path / "loose.pem"
    loose.write_text("old")
    loose.chmod(0o644)
    assert pki.main(["init-mcuboot-key", "--out", str(loose), "--force"]) == 0
    assert _mode(loose) == 0o600
    assert not list(tmp_path.glob(".*.tmp"))


def test_issue_intermediate_and_key_mismatch(tmp_path):
    ca_dir = tmp_path / "ca"
    root, old = pki.write_ca(ca_dir, "x")
    assert pki.main(["issue-intermediate", "--dir", str(ca_dir), "--name", "x"]) == 1
    args = ["issue-intermediate", "--dir", str(ca_dir), "--name", "x", "--force"]
    assert pki.main(args) == 0
    new = pki.load_intermediate(ca_dir)
    assert new.cert.serial_number != old.cert.serial_number
    new.cert.verify_directly_issued_by(root.cert)
    (ca_dir / pki.ROOT_KEY).unlink()
    assert pki.main(args) == 1
    pki.write_file(ca_dir / pki.INTERMEDIATE_KEY, pki.key_pem(old.key), private=True, force=True)
    with pytest.raises(pki.PkiError, match="does not match"):
        pki.load_intermediate(ca_dir)


def test_cli_reports_os_errors(tmp_path, capsys):
    pki.write_ca(tmp_path / "ca", "x")
    args = ["sign-csr", "--dir", str(tmp_path / "ca"), "--csr", str(tmp_path / "missing.csr")]
    assert pki.main([*args, "--out", str(tmp_path / "o.pem")]) == 1
    assert "error:" in capsys.readouterr().err


def test_write_without_hard_links(tmp_path, monkeypatch):
    import errno
    import os

    def no_link(*_):
        raise OSError(errno.EPERM, "no hard links")

    monkeypatch.setattr(os, "link", no_link)
    out = pki.write_file(tmp_path / "k.pem", b"data", private=True)
    assert out.read_bytes() == b"data" and _mode(out) == 0o600
    assert not list(tmp_path.glob(".*.tmp"))
    with pytest.raises(pki.PkiError, match="refusing"):
        pki.write_file(out, b"x", private=True)


def test_write_without_modes(tmp_path, monkeypatch, capsys):
    """vfat/exfat: neither hard links nor chmod."""
    import errno
    import os

    def refuse(*_):
        raise OSError(errno.EPERM, "not supported")

    monkeypatch.setattr(os, "link", refuse)
    monkeypatch.setattr(os, "chmod", refuse)
    monkeypatch.setattr(os, "stat", lambda *_: type("St", (), {"st_mode": 0o100755})())
    pki._set_mode(tmp_path, 0o700)
    assert "accessible with mode 0755" in capsys.readouterr().err
    monkeypatch.undo()

    monkeypatch.setattr(os, "link", refuse)
    monkeypatch.setattr(os, "chmod", refuse)
    out = pki.write_file(pki.make_private_dir(tmp_path / "usb") / "k.pem", b"data", private=True)
    assert out.read_bytes() == b"data"


def test_failed_copy_leaves_no_partial_file(tmp_path, monkeypatch):
    import os

    src, dst = tmp_path / "src", tmp_path / "dst"
    src.write_bytes(b"data")

    def fail(_):
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError, match="disk full"):
        pki._copy_exclusive(src, dst, 0o600)
    assert not dst.exists()


def test_export_rejects_inconsistent_credentials(tmp_path):
    ca_dir, out = tmp_path / "ca", tmp_path / "out"
    pki.write_ca(ca_dir, "x")
    server = pki.write_server(ca_dir, "leshan", "lwm2m.example.org")
    with pytest.raises(pki.PkiError, match="missing server credentials for fw"):
        pki.export_server_bundle(ca_dir, out)
    key = (server / "leshan.key").read_bytes()
    pki.write_file(server / "leshan.key", pki.key_pem(pki.generate_key()), private=True, force=True)
    with pytest.raises(pki.PkiError, match="does not match"):
        pki.export_server_bundle(ca_dir, out, allow_partial=True)
    pki.write_file(server / "leshan.key", key, private=True, force=True)
    pki.write_ca(ca_dir, "x", force=True)
    with pytest.raises(pki.PkiError, match="does not chain"):
        pki.export_server_bundle(ca_dir, out, allow_partial=True)
    assert not out.exists()


def test_generate_test_pki(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path

    path = Path(pki.__file__).parent / "test-pki/generate.py"
    spec = importlib.util.spec_from_file_location("generate_test_pki", path)
    generate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generate)
    monkeypatch.setattr(generate, "HERE", tmp_path)
    generate.main()
    generate.main()
    root = (tmp_path / "server/ca-root.pem").read_bytes()
    assert (tmp_path / "devices/e2e-dtls-1/ca-root.pem").read_bytes() == root
    assert (tmp_path / "devices/untrusted-server/ca-root.pem").read_bytes() != root
