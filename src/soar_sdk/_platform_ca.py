"""Make SOAR-managed roots available to TLS clients created during an SDK action."""

__lazy_modules__ = {
    "collections.abc",
    "contextlib",
    "os",
    "pathlib",
    "pyasn1.error",
    "soar_sdk._host_ca_policy",
    "soar_sdk.logging",
    "ssl",
    "subprocess",
    "sys",
    "tempfile",
}

import os
import ssl
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from sys import platform
from tempfile import TemporaryDirectory

from pyasn1.error import PyAsn1Error

from soar_sdk._host_ca_policy import HostCAPolicy
from soar_sdk.logging import getLogger

_RHEL_CA_FILE = Path("/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem")
_TRUST_TOOL = Path("/usr/bin/trust")
_DEBIAN_CA_FILE = Path("/etc/ssl/certs/ca-certificates.crt")
_DEBIAN_CA_CONFIG = Path("/etc/ca-certificates.conf")
_DEBIAN_CA_SOURCE = Path("/usr/share/ca-certificates")
logger = getLogger()


def _build_bundle(platform_bundle: Path) -> bytes:
    platform_pem = platform_bundle.read_bytes()
    if _RHEL_CA_FILE.is_file():
        host_bundle = _RHEL_CA_FILE
        # The plain TLS export omits distrust objects, including issuer/serial rules.
        policy = HostCAPolicy.load(_TRUST_TOOL)
    else:
        host_bundle = _DEBIAN_CA_FILE
        policy = (
            HostCAPolicy.load(_TRUST_TOOL) if _TRUST_TOOL.is_file() else HostCAPolicy()
        )
        for line in _DEBIAN_CA_CONFIG.read_text().splitlines():
            if line.startswith("!"):
                policy.block_pem((_DEBIAN_CA_SOURCE / line[1:]).read_bytes())

    return b"\n".join(
        [
            policy.restricted_pem,
            policy.filter_pem(host_bundle.read_bytes()),
            policy.filter_pem(platform_pem),
        ]
    )


@contextmanager
def platform_ca_defaults(platform_bundle: str | None) -> Iterator[None]:
    """Scope the fallback to an SDK action and honor explicit CA file and directory settings."""
    previous = os.environ.get("SSL_CERT_FILE")
    if (
        not platform_bundle
        or previous
        or os.environ.get("SSL_CERT_DIR")
        or platform != "linux"
    ):
        yield
        return

    with TemporaryDirectory(prefix="soar-sdk-ca-") as directory:
        bundle = Path(directory, "cacerts.pem")
        try:
            bundle.write_bytes(_build_bundle(Path(platform_bundle)))
            ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cafile=bundle)
        except (OSError, subprocess.SubprocessError, ValueError, PyAsn1Error) as error:
            # Retain the client's normal certificate verification when trust cannot be read.
            logger.warning(
                "Could not apply the SOAR CA bundle to SDK clients: %s", error
            )
            yield
            return

        os.environ["SSL_CERT_FILE"] = str(bundle)
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop("SSL_CERT_FILE", None)
            else:
                os.environ["SSL_CERT_FILE"] = previous
