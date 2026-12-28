"""Make SOAR-managed roots available to TLS clients created during an SDK action."""

__lazy_modules__ = {
    "collections.abc",
    "contextlib",
    "os",
    "sys",
}

import os
from collections.abc import Iterator
from contextlib import contextmanager
from sys import platform


@contextmanager
def platform_ca_defaults(platform_bundle: str | None) -> Iterator[None]:
    """Use SOAR's CA bundle for the action when the client has no explicit CA setting."""
    previous = os.environ.get("SSL_CERT_FILE")
    if (
        not platform_bundle
        or previous
        or os.environ.get("SSL_CERT_DIR")
        or platform != "linux"
    ):
        yield
        return

    os.environ["SSL_CERT_FILE"] = platform_bundle
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("SSL_CERT_FILE", None)
        else:
            os.environ["SSL_CERT_FILE"] = previous
