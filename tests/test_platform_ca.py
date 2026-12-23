import base64
import os
import ssl
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote_from_bytes

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pyasn1.codec.der.encoder import encode
from pyasn1.type.univ import Integer

from soar_sdk import _platform_ca
from soar_sdk._host_ca_policy import HostCAPolicy, _CertificateAux

_SERVER_AUTH = "1.3.6.1.5.5.7.3.1"
_EMAIL_PROTECTION = "1.3.6.1.5.5.7.3.4"


@pytest.fixture
def roots() -> tuple[x509.Certificate, x509.Certificate]:
    def root(common_name: str) -> x509.Certificate:
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, common_name)])
        now = datetime.now(UTC)
        return (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(
                x509.BasicConstraints(ca=True, path_length=None), critical=True
            )
            .sign(key, hashes.SHA256())
        )

    return root("System root"), root("Imported root")


@pytest.fixture
def ca_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, roots
) -> tuple[Path, Path]:
    host_root, imported_root = roots
    host_bundle = tmp_path / "host.pem"
    host_bundle.write_bytes(host_root.public_bytes(serialization.Encoding.PEM))
    platform_bundle = tmp_path / "platform.pem"
    platform_bundle.write_bytes(imported_root.public_bytes(serialization.Encoding.PEM))
    config = tmp_path / "ca-certificates.conf"
    config.write_text("# System store\nmozilla/host.crt\n")
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(_platform_ca, "platform", "linux")
    monkeypatch.setattr(_platform_ca, "_RHEL_CA_FILE", tmp_path / "rhel.pem")
    monkeypatch.setattr(_platform_ca, "_TRUST_TOOL", tmp_path / "trust")
    monkeypatch.setattr(_platform_ca, "_DEBIAN_CA_FILE", host_bundle)
    monkeypatch.setattr(_platform_ca, "_DEBIAN_CA_CONFIG", config)
    monkeypatch.setattr(_platform_ca, "_DEBIAN_CA_SOURCE", tmp_path)
    return host_bundle, platform_bundle


@pytest.mark.parametrize("previous", [None, ""])
def test_ca_defaults_use_both_stores_and_restore_environment(
    ca_files, previous, monkeypatch
):
    if previous is not None:
        monkeypatch.setenv("SSL_CERT_FILE", previous)
    host, platform = ca_files
    with _platform_ca.platform_ca_defaults(str(platform)):
        combined = Path(os.environ["SSL_CERT_FILE"])
        assert host.read_bytes() in combined.read_bytes()
        assert platform.read_bytes() in combined.read_bytes()
    assert os.environ.get("SSL_CERT_FILE") == previous
    assert not combined.exists()


def test_ca_defaults_restore_environment_after_action_error(ca_files):
    _, bundle = ca_files
    with (
        pytest.raises(RuntimeError, match="action error"),
        _platform_ca.platform_ca_defaults(str(bundle)),
    ):
        raise RuntimeError("action error")
    assert "SSL_CERT_FILE" not in os.environ


@pytest.mark.parametrize(
    ("name", "value"),
    [("SSL_CERT_FILE", "/explicit.pem"), ("SSL_CERT_DIR", "/explicit"), (None, "")],
)
def test_ca_defaults_preserve_explicit_settings(ca_files, name, value, monkeypatch):
    _, platform = ca_files
    if name is None:
        monkeypatch.setattr(_platform_ca, "platform", "darwin")
    else:
        monkeypatch.setenv(name, value)
    with _platform_ca.platform_ca_defaults(str(platform)):
        assert os.environ.get("SSL_CERT_FILE") == (
            value if name == "SSL_CERT_FILE" else None
        )


def test_ca_defaults_require_a_platform_bundle(ca_files):
    with _platform_ca.platform_ca_defaults(None):
        assert "SSL_CERT_FILE" not in os.environ


def test_unreadable_host_policy_keeps_client_defaults(ca_files, capsys):
    _, platform = ca_files
    _platform_ca._DEBIAN_CA_CONFIG.unlink()
    with _platform_ca.platform_ca_defaults(str(platform)):
        assert "SSL_CERT_FILE" not in os.environ
    assert "Could not apply the SOAR CA bundle" in capsys.readouterr().out


def test_debian_deselected_ca_cannot_be_restored_by_platform(ca_files, roots):
    host, platform = ca_files
    _platform_ca._DEBIAN_CA_CONFIG.write_text("!platform.pem\n")
    with _platform_ca.platform_ca_defaults(str(platform)):
        context = ssl.create_default_context()
        assert roots[0].public_bytes(
            serialization.Encoding.DER
        ) in context.get_ca_certs(binary_form=True)
        assert roots[1].public_bytes(
            serialization.Encoding.DER
        ) not in context.get_ca_certs(binary_form=True)
        assert host.read_bytes() in Path(os.environ["SSL_CERT_FILE"]).read_bytes()


def _distrust_by_issuer(cert: x509.Certificate) -> bytes:
    issuer = quote_from_bytes(cert.issuer.public_bytes(), safe="").encode()
    serial = quote_from_bytes(encode(Integer(cert.serial_number)), safe="").encode()
    return (
        b'[p11-kit-object-v1]\nx-distrusted: true\nissuer: "'
        + issuer
        + b'"\nserial-number: "'
        + serial
        + b'"\n'
    )


def _trusted_pem(cert: x509.Certificate, aux: bytes) -> bytes:
    body = base64.encodebytes(cert.public_bytes(serialization.Encoding.DER) + aux)
    return (
        b"-----BEGIN TRUSTED CERTIFICATE-----\n"
        + body
        + b"-----END TRUSTED CERTIFICATE-----\n"
    )


@pytest.mark.parametrize("rhel", [True, False])
def test_host_policy_uses_fixed_system_commands(ca_files, roots, rhel, monkeypatch):
    host, platform = ca_files
    host_root, imported_root = roots
    if rhel:
        _platform_ca._RHEL_CA_FILE.write_bytes(host.read_bytes())
    _platform_ca._TRUST_TOOL.touch()
    commands = []

    def run(argv, **kwargs):
        commands.append(argv[1])
        assert argv[0] == str(_platform_ca._TRUST_TOOL)
        assert kwargs["env"]["P11_KIT_NO_USER_CONFIG"] == "1"
        if argv[1] == "dump":
            return subprocess.CompletedProcess(
                argv, 0, stdout=_distrust_by_issuer(imported_root)
            )
        Path(argv[-1]).write_bytes(_trusted_pem(host_root, b""))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", run)
    with _platform_ca.platform_ca_defaults(str(platform)):
        content = Path(os.environ["SSL_CERT_FILE"]).read_bytes()
        assert host.read_bytes() in content
        assert platform.read_bytes() not in content
    assert commands == ["dump", "extract"]


def test_p11_kit_distrust_by_certificate_and_key(roots):
    host, imported = roots
    spki = imported.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    objects = (
        b"[p11-kit-object-v1]\nx-distrusted: false\n"
        b"[p11-kit-object-v1]\nx-distrusted: true\n"
        + host.public_bytes(serialization.Encoding.PEM)
        + b'[p11-kit-object-v1]\nx-distrusted: true\npublic-key-info: "'
        + quote_from_bytes(spki, safe="").encode()
        + b'"\n'
    )
    policy = HostCAPolicy.from_p11_kit(objects, b"")
    both = b"".join(root.public_bytes(serialization.Encoding.PEM) for root in roots)
    assert policy.filter_pem(both) == b"\n\n"
    assert HostCAPolicy().filter_pem(both) == both


@pytest.mark.parametrize(
    ("purpose", "reject", "blocked", "removed", "retained"),
    [
        (_SERVER_AUTH, False, False, False, False),
        (_EMAIL_PROTECTION, False, False, True, False),
        (None, True, False, True, True),
        (_SERVER_AUTH, True, True, True, False),
        (None, False, False, False, False),
    ],
)
def test_native_openssl_purpose_restrictions(
    roots, purpose, reject, blocked, removed, retained
):
    _, cert = roots
    aux = _CertificateAux()
    if purpose is not None:
        aux["trust"].append(purpose)
    if reject:
        aux["reject"].append(_SERVER_AUTH)
    trusted = _trusted_pem(cert, encode(aux))
    policy = HostCAPolicy.from_p11_kit(
        _distrust_by_issuer(cert) if blocked else b"", trusted
    )
    pem = cert.public_bytes(serialization.Encoding.PEM)
    assert policy.filter_pem(pem) == (b"\n" if removed else pem)
    assert policy.restricted_pem == (trusted.rstrip() if retained else b"")


@pytest.mark.parametrize(
    ("objects", "export", "message"),
    [
        (b"malformed", b"", "Unexpected p11-kit"),
        (b"", b"malformed", "Unexpected OpenSSL"),
        (b"[p11-kit-object-v1]\nx-distrusted: true\n", b"", "Unrecognized p11-kit"),
    ],
)
def test_malformed_host_policy_is_rejected(objects, export, message):
    with pytest.raises(ValueError, match=message):
        HostCAPolicy.from_p11_kit(objects, export)


def test_rejects_trailing_openssl_trust_data(roots):
    with pytest.raises(ValueError, match="Unexpected data"):
        HostCAPolicy.from_p11_kit(
            b"", _trusted_pem(roots[0], encode(_CertificateAux()) + b"extra")
        )


def test_filter_preserves_comments_and_unblocked_pem_bytes(roots):
    allowed, blocked = roots
    allowed_pem = allowed.public_bytes(serialization.Encoding.PEM)
    blocked_pem = blocked.public_bytes(serialization.Encoding.PEM)
    blocked_legacy = blocked_pem.replace(
        b" CERTIFICATE-----", b" X509 CERTIFICATE-----"
    )
    blocked_trusted = _trusted_pem(blocked, b"").replace(b"\n", b"\r\n")
    policy = HostCAPolicy.from_p11_kit(
        _distrust_by_issuer(blocked), allowed_pem + _trusted_pem(allowed, b"")
    )

    assert (
        policy.filter_pem(
            b"# first\n"
            + blocked_trusted
            + b"# second\r\n"
            + allowed_pem
            + blocked_legacy
        )
        == b"# first\n\r\n# second\r\n" + allowed_pem + b"\n"
    )


@pytest.mark.parametrize(
    ("pem", "message"),
    [
        (b"-----BEGIN CERTIFICATE-----\n", "Unterminated PEM certificate block"),
        (
            b"-----BEGIN CERTIFICATE-----\n-----BEGIN TRUSTED CERTIFICATE-----\n",
            "Nested PEM certificate block",
        ),
        (
            b"-----BEGIN CERTIFICATE-----\nAAAA!\n-----END CERTIFICATE-----",
            "Only base64 data is allowed",
        ),
    ],
)
def test_rejects_malformed_pem_blocks(pem, message):
    with pytest.raises(ValueError, match=message):
        HostCAPolicy().block_pem(pem)
