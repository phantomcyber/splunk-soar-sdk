"""Preserve the host's p11-kit distrust policy in the SDK's TLS CA bundle.

Authored with OpenAI Codex.
"""

__lazy_modules__ = {
    "base64",
    "collections.abc",
    "dataclasses",
    "os",
    "pathlib",
    "pyasn1.codec.der.decoder",
    "pyasn1.codec.der.encoder",
    "pyasn1.type",
    "pyasn1_modules",
    "subprocess",
    "tempfile",
    "urllib.parse",
}

import base64
import os
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote_to_bytes

from pyasn1.codec.der.decoder import decode
from pyasn1.codec.der.encoder import encode
from pyasn1.type import char, namedtype, tag, univ
from pyasn1_modules import rfc5280

_TRUSTED_CERTIFICATE = b"-----BEGIN TRUSTED CERTIFICATE-----"
_CERTIFICATE_ENDS = {
    b"-----BEGIN CERTIFICATE-----": b"-----END CERTIFICATE-----",
    b"-----BEGIN X509 CERTIFICATE-----": b"-----END X509 CERTIFICATE-----",
    _TRUSTED_CERTIFICATE: b"-----END TRUSTED CERTIFICATE-----",
}
_ANY_PURPOSE = "2.5.29.37.0"
_TLS_SERVER = "1.3.6.1.5.5.7.3.1"


@dataclass(frozen=True)
class _PemCertificate:
    start: int
    end: int
    body: bytes
    trusted: bool


def _pem_certificates(pem: bytes) -> Iterator[_PemCertificate]:
    """Read PEM boundaries without rewriting any of the original bytes."""
    offset = 0
    begin = None
    start = body_start = 0
    for line in pem.splitlines(keepends=True):
        line_start = offset
        offset += len(line)
        marker = line.rstrip()
        if marker in _CERTIFICATE_ENDS:
            if begin is not None:
                raise ValueError("Nested PEM certificate block")
            begin = marker
            start = line_start
            body_start = offset
        elif begin is not None and marker == _CERTIFICATE_ENDS[begin]:
            yield _PemCertificate(
                start,
                line_start + len(marker),
                pem[body_start:line_start],
                begin == _TRUSTED_CERTIFICATE,
            )
            begin = None

    if begin is not None:
        raise ValueError("Unterminated PEM certificate block")


class _CertificateAux(univ.Sequence):
    """The OpenSSL X509_CERT_AUX structure appended to a trusted PEM certificate."""

    componentType = namedtype.NamedTypes(
        namedtype.OptionalNamedType(
            "trust", univ.SequenceOf(componentType=univ.ObjectIdentifier())
        ),
        namedtype.OptionalNamedType(
            "reject",
            univ.SequenceOf(componentType=univ.ObjectIdentifier()).subtype(
                implicitTag=tag.Tag(tag.tagClassContext, tag.tagFormatConstructed, 0)
            ),
        ),
        namedtype.OptionalNamedType("alias", char.UTF8String()),
        namedtype.OptionalNamedType("keyid", univ.OctetString()),
        namedtype.OptionalNamedType(
            "other",
            univ.SequenceOf(componentType=rfc5280.AlgorithmIdentifier()).subtype(
                implicitTag=tag.Tag(tag.tagClassContext, tag.tagFormatConstructed, 1)
            ),
        ),
    )


@dataclass
class HostCAPolicy:
    """Track host distrust and OpenSSL purpose restrictions for CA certificates."""

    blocked_ids: set[tuple[bytes, bytes]] = field(default_factory=set)
    blocked_keys: set[bytes] = field(default_factory=set)
    restricted_keys: set[bytes] = field(default_factory=set)
    restricted_pem: bytes = b""

    @classmethod
    def load(cls, trust_tool: Path) -> "HostCAPolicy":
        """Use the system trust module and keep its native purpose restrictions."""
        env = {**os.environ, "P11_KIT_NO_USER_CONFIG": "1"}
        # The SDK supplies the fixed system executable and all arguments.
        objects = subprocess.run(  # noqa: S603
            [str(trust_tool), "dump"],
            capture_output=True,
            check=True,
            timeout=30,
            env=env,
        ).stdout
        with tempfile.TemporaryDirectory() as directory:
            export = Path(directory, "trust.pem")
            subprocess.run(  # noqa: S603
                [
                    str(trust_tool),
                    "extract",
                    "--filter=trust-policy",
                    "--format=openssl-bundle",
                    str(export),
                ],
                capture_output=True,
                check=True,
                timeout=30,
                env=env,
            )
            return cls.from_p11_kit(objects, export.read_bytes())

    @classmethod
    def from_p11_kit(cls, objects: bytes, openssl_bundle: bytes) -> "HostCAPolicy":
        """Read negative trust rules from the native p11-kit exports."""
        policy = cls()
        sections = objects.split(b"[p11-kit-object-v1]")
        if objects.strip() and len(sections) == 1:
            raise ValueError("Unexpected p11-kit trust object format")
        for section in sections[1:]:
            if b"x-distrusted: true" not in section.splitlines():
                continue
            attrs = dict(
                line.split(b": ", 1) for line in section.splitlines() if b": " in line
            )
            issuer = unquote_to_bytes(attrs.get(b"issuer", b"").strip(b'"'))
            serial = unquote_to_bytes(attrs.get(b"serial-number", b"").strip(b'"'))
            if issuer and serial:
                policy.blocked_ids.add((issuer, serial))

            public_key = unquote_to_bytes(
                attrs.get(b"public-key-info", b"").strip(b'"')
            )
            cert = next(_pem_certificates(section), None)
            if cert is not None:
                identity, public_key, _ = _certificate_fields(cert.body)
                policy.blocked_ids.add(identity)
            if public_key:
                policy.blocked_keys.add(public_key)
            elif not (issuer and serial):
                raise ValueError("Unrecognized p11-kit distrust object")

        entries = [cert for cert in _pem_certificates(openssl_bundle) if cert.trusted]
        if openssl_bundle.strip() and not entries:
            raise ValueError("Unexpected OpenSSL trust export format")
        restricted = []
        for cert in entries:
            identity, public_key, aux_der = _certificate_fields(cert.body)
            if not aux_der:
                continue
            aux, trailing = decode(aux_der, asn1Spec=_CertificateAux())
            if trailing:
                raise ValueError(
                    "Unexpected data after OpenSSL certificate trust settings"
                )
            trust = {str(oid) for oid in aux["trust"]}
            reject = {str(oid) for oid in aux["reject"]}
            if not reject and (
                not aux["trust"].isValue or trust & {_ANY_PURPOSE, _TLS_SERVER}
            ):
                continue
            policy.restricted_keys.add(public_key)
            if not reject or (policy._is_blocked(identity, public_key) and trust):
                # Keep the bundle scoped to TLS roots and native negative trust records.
                continue
            restricted.append(openssl_bundle[cert.start : cert.end])

        policy.restricted_pem = b"\n".join(restricted)
        return policy

    def block_pem(self, pem: bytes) -> None:
        """Record the identities and public keys in a deselected certificate file."""
        for cert in _pem_certificates(pem):
            identity, public_key, _ = _certificate_fields(cert.body)
            self.blocked_ids.add(identity)
            self.blocked_keys.add(public_key)

    def filter_pem(self, pem: bytes) -> bytes:
        """Remove certificates the host distrusts or restricts to another purpose."""
        if not (self.blocked_ids or self.blocked_keys or self.restricted_keys):
            return pem

        preserved = []
        offset = 0
        for cert in _pem_certificates(pem):
            identity, public_key, _ = _certificate_fields(cert.body)
            if (
                self._is_blocked(identity, public_key)
                or public_key in self.restricted_keys
            ):
                preserved.append(pem[offset : cert.start])
                offset = cert.end

        preserved.append(pem[offset:])
        return b"".join(preserved)

    def _is_blocked(self, identity: tuple[bytes, bytes], public_key: bytes) -> bool:
        return identity in self.blocked_ids or public_key in self.blocked_keys


def _certificate_fields(pem_body: bytes) -> tuple[tuple[bytes, bytes], bytes, bytes]:
    # Decode the identifiers without changing the PEM or rejecting historical CA serial numbers.
    der = base64.b64decode(b"".join(pem_body.split()), validate=True)
    cert, remainder = decode(der, asn1Spec=rfc5280.Certificate())
    tbs = cert["tbsCertificate"]
    identity = (encode(tbs["issuer"]), encode(tbs["serialNumber"]))
    return identity, encode(tbs["subjectPublicKeyInfo"]), remainder
