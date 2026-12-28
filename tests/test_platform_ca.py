import os

import pytest

from soar_sdk import _platform_ca


@pytest.fixture
def platform_bundle(tmp_path, monkeypatch):
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(_platform_ca, "platform", "linux")
    return str(tmp_path / "cacerts.pem")


@pytest.mark.parametrize("previous", [None, ""])
def test_ca_defaults_use_soar_bundle_and_restore_environment(
    platform_bundle, previous, monkeypatch
):
    if previous is not None:
        monkeypatch.setenv("SSL_CERT_FILE", previous)
    with _platform_ca.platform_ca_defaults(platform_bundle):
        assert os.environ["SSL_CERT_FILE"] == platform_bundle
    assert os.environ.get("SSL_CERT_FILE") == previous


def test_ca_defaults_restore_environment_after_action_error(platform_bundle):
    with (
        pytest.raises(RuntimeError, match="action error"),
        _platform_ca.platform_ca_defaults(platform_bundle),
    ):
        raise RuntimeError("action error")
    assert "SSL_CERT_FILE" not in os.environ


@pytest.mark.parametrize("name", ["SSL_CERT_FILE", "SSL_CERT_DIR"])
def test_ca_defaults_preserve_explicit_settings(platform_bundle, name, monkeypatch):
    monkeypatch.setenv(name, "/custom-trust")
    with _platform_ca.platform_ca_defaults(platform_bundle):
        assert os.environ[name] == "/custom-trust"
        if name == "SSL_CERT_DIR":
            assert "SSL_CERT_FILE" not in os.environ


def test_ca_defaults_require_a_platform_bundle(platform_bundle):
    with _platform_ca.platform_ca_defaults(None):
        assert "SSL_CERT_FILE" not in os.environ


def test_ca_defaults_only_apply_on_linux(platform_bundle, monkeypatch):
    monkeypatch.setattr(_platform_ca, "platform", "darwin")
    with _platform_ca.platform_ca_defaults(platform_bundle):
        assert "SSL_CERT_FILE" not in os.environ
