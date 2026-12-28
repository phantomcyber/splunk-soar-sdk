import importlib
import sys
import tempfile
import types
from ast import literal_eval
from hashlib import sha256
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from httpx2 import RequestError
from httpx2_respx import MockResponse

from soar_sdk.apis.utils import get_request_iter_pages
from soar_sdk.app_client import BasicAuth
from soar_sdk.exceptions import SoarAPIError


@pytest.fixture
def platform_vault(monkeypatch):
    import soar_sdk.shims.phantom.vault as vault_shim

    phantom_module = types.ModuleType("phantom")
    phantom_vault_module = types.ModuleType("phantom.vault")

    fake_vault = MagicMock()
    fake_vault.get_vault_tmp_dir.return_value = "/opt/phantom/vault/tmp"
    fake_vault.create_attachment.return_value = {
        "succeeded": True,
        "message": "Attachment created",
        "vault_id": "created-vault-id",
    }
    vault_add = Mock(return_value=(True, "Attachment added", "vault-id"))
    vault_delete = Mock(return_value=(True, "Attachment deleted", ["test.txt"]))
    vault_info = Mock(return_value=(True, "", [{"vault_id": "vault-id"}]))
    phantom_vault_module.Vault = fake_vault
    phantom_vault_module.vault_add = vault_add
    phantom_vault_module.vault_delete = vault_delete
    phantom_vault_module.vault_info = vault_info
    phantom_module.vault = phantom_vault_module

    with monkeypatch.context() as mp:
        mp.setitem(sys.modules, "phantom", phantom_module)
        mp.setitem(sys.modules, "phantom.vault", phantom_vault_module)
        reloaded_vault_shim = importlib.reload(vault_shim)
        yield types.SimpleNamespace(
            vault_shim=reloaded_vault_shim,
            vault=fake_vault,
            vault_add=vault_add,
            vault_delete=vault_delete,
            vault_info=vault_info,
        )

    importlib.reload(vault_shim)


def test_vault_get_temp_dir(app_connector):
    assert app_connector.vault.get_vault_tmp_dir() == "/opt/phantom/vault/tmp"


def test_platform_vault_add_attachment_returns_vault_id(platform_vault):
    vault = platform_vault.vault_shim.PhantomVault(MagicMock())

    vault_id = vault.add_attachment(
        container_id=1,
        file_location="/opt/phantom/vault/tmp/test.txt",
        file_name="test.txt",
        metadata={"source": "test"},
    )

    assert vault_id == "vault-id"
    platform_vault.vault_add.assert_called_once_with(
        1,
        "/opt/phantom/vault/tmp/test.txt",
        "test.txt",
        {"source": "test"},
    )


def test_platform_vault_add_attachment_failed_tuple(platform_vault):
    platform_vault.vault_add.return_value = (False, "Vault upload failed", None)
    vault = platform_vault.vault_shim.PhantomVault(MagicMock())

    with pytest.raises(SoarAPIError, match="Vault upload failed"):
        vault.add_attachment(
            container_id=1,
            file_location="/opt/phantom/vault/tmp/test.txt",
            file_name="test.txt",
            metadata={},
        )


def test_platform_vault_add_attachment_missing_vault_id(platform_vault):
    platform_vault.vault_add.return_value = (True, "Vault ID missing", None)
    vault = platform_vault.vault_shim.PhantomVault(MagicMock())

    with pytest.raises(SoarAPIError, match="Vault ID missing"):
        vault.add_attachment(
            container_id=1,
            file_location="/opt/phantom/vault/tmp/test.txt",
            file_name="test.txt",
            metadata={},
        )


def test_platform_vault_create_attachment_returns_vault_id(platform_vault):
    vault = platform_vault.vault_shim.PhantomVault(MagicMock())

    vault_id = vault.create_attachment(
        container_id=1,
        file_content="test content",
        file_name="test.txt",
        metadata={"source": "test"},
    )

    assert vault_id == "created-vault-id"
    platform_vault.vault.create_attachment.assert_called_once_with(
        "test content",
        1,
        "test.txt",
        {"source": "test"},
    )


def test_platform_vault_create_attachment_failed_response(platform_vault):
    platform_vault.vault.create_attachment.return_value = {
        "succeeded": False,
        "message": "Vault create failed",
    }
    vault = platform_vault.vault_shim.PhantomVault(MagicMock())

    with pytest.raises(SoarAPIError, match="Vault create failed"):
        vault.create_attachment(
            container_id=1,
            file_content="test content",
            file_name="test.txt",
            metadata={},
        )


def test_platform_vault_create_attachment_missing_vault_id(platform_vault):
    platform_vault.vault.create_attachment.return_value = {
        "succeeded": True,
        "message": "Vault ID missing",
    }
    vault = platform_vault.vault_shim.PhantomVault(MagicMock())

    with pytest.raises(SoarAPIError, match="Vault ID missing"):
        vault.create_attachment(
            container_id=1,
            file_content="test content",
            file_name="test.txt",
            metadata={},
        )


def test_platform_vault_get_attachment_returns_attachments(platform_vault):
    vault = platform_vault.vault_shim.PhantomVault(MagicMock())

    attachments = vault.get_attachment(
        vault_id="vault-id",
        file_name="test.txt",
        container_id=1,
        download_file=False,
    )

    assert attachments == [{"vault_id": "vault-id"}]
    platform_vault.vault_info.assert_called_once_with(
        "vault-id",
        "test.txt",
        1,
        download_file=False,
    )


def test_platform_vault_get_attachment_failed_tuple(platform_vault):
    platform_vault.vault_info.return_value = (False, "Lookup failed", [])
    vault = platform_vault.vault_shim.PhantomVault(MagicMock())

    with pytest.raises(SoarAPIError, match="Could not retrieve attachment"):
        vault.get_attachment(vault_id="vault-id")


def test_platform_vault_delete_attachment_returns_file_names(platform_vault):
    vault = platform_vault.vault_shim.PhantomVault(MagicMock())

    deleted_file_names = vault.delete_attachment(vault_id="vault-id")

    assert deleted_file_names == ["test.txt"]
    platform_vault.vault_delete.assert_called_once_with(
        vault_id="vault-id",
        file_name=None,
        container_id=None,
        remove_all=False,
    )


def test_platform_vault_delete_attachment_failed_tuple(platform_vault):
    platform_vault.vault_delete.return_value = (False, "Delete failed", [])
    vault = platform_vault.vault_shim.PhantomVault(MagicMock())

    with pytest.raises(SoarAPIError, match="Delete failed"):
        vault.delete_attachment(vault_id="vault-id")


def test_vault_create_attachment(app_connector, mock_post_vault):
    app_connector.vault.create_attachment(
        container_id=1,
        file_content="test content",
        file_name="test.txt",
        metadata={},
    )

    assert mock_post_vault.called


def test_vault_create_attachment_exception(app_connector, mock_post_vault):
    mock_post_vault.side_effect = RequestError("Failed to create container")
    with pytest.raises(SoarAPIError):
        app_connector.vault.create_attachment(
            container_id=1,
            file_content="test content",
            file_name="test.txt",
            metadata={},
        )


def test_vault_create_attachment_failed(app_connector, mock_post_vault):
    mock_post_vault.return_value = MockResponse(
        500, json={"failed": "something went wrong"}
    )
    with pytest.raises(SoarAPIError):
        app_connector.vault.create_attachment(
            container_id=1,
            file_content="test content",
            file_name="test.txt",
            metadata={},
        )


def test_vault_create_attachment_unath_client(app_connector):
    app_connector.client.headers.pop("X-CSRFToken")

    vault_id = app_connector.vault.create_attachment(
        container_id=1,
        file_content="test content",
        file_name="test.txt",
        metadata={},
    )
    vault_entry = app_connector.vault.get_attachment(vault_id=vault_id)
    assert vault_entry[0].vault_id == vault_id
    assert vault_entry[0].name == "test.txt"
    assert vault_entry[0].container_id == 1


def test_vault_add_attachment(app_connector, mock_post_vault):
    app_connector.vault.add_attachment(
        container_id=1,
        file_location="/opt/phantom/vault/tmp/test.txt",
        file_name="test.txt",
        metadata={},
    )

    assert mock_post_vault.called


def test_vault_add_attachment_unath_client(app_connector):
    app_connector.client.headers.pop("X-CSRFToken")

    vault_id = app_connector.vault.add_attachment(
        container_id=1,
        file_location="/opt/phantom/vault/tmp/test.txt",
        file_name="test.txt",
        metadata={},
    )
    vault_entry = app_connector.vault.get_attachment(vault_id=vault_id)
    assert vault_entry[0].vault_id == vault_id
    assert vault_entry[0].name == "test.txt"
    assert vault_entry[0].container_id == 1
    assert vault_entry[0].path == "/opt/phantom/vault/tmp/test.txt"


def test_offline_vault_delete_keeps_registered_source_file(app_connector, tmp_path):
    app_connector.client.headers.pop("X-CSRFToken")
    source = tmp_path / "source.txt"
    source.write_text("retain this file")
    vault = app_connector.vault
    vault_id = vault.add_attachment(1, str(source), "report.txt")

    assert vault.delete_attachment(vault_id=vault_id) == ["report.txt"]
    assert vault.get_attachment(vault_id=vault_id) == []
    assert source.read_text() == "retain this file"


def test_vault_add_attachment_exception(app_connector, mock_post_vault):
    mock_post_vault.side_effect = RequestError("Failed to create container")
    with pytest.raises(SoarAPIError):
        app_connector.vault.add_attachment(
            container_id=1,
            file_location="/opt/phantom/vault/tmp/test.txt",
            file_name="test.txt",
            metadata={},
        )


def test_vault_add_attachment_failed(app_connector, mock_post_vault):
    mock_post_vault.return_value = MockResponse(
        500, json={"failed": "something went wrong"}
    )
    with pytest.raises(SoarAPIError):
        app_connector.vault.add_attachment(
            container_id=1,
            file_location="/opt/phantom/vault/tmp/test.txt",
            file_name="test.txt",
            metadata={},
        )


def test_vault_lookup_encodes_exact_rest_filters(app_connector, mock_get_vault):
    filename = 'archive "December" \\ notes 📎.txt'
    vault_id = "f1245088566efd873af926569ab5788a8ae280d0"

    app_connector.vault.get_attachment(
        vault_id=vault_id.upper(), file_name=filename, container_id=1
    )

    params = mock_get_vault.calls.last.request.url.params
    assert literal_eval(params["_filter_name"]) == filename
    assert literal_eval(params["_filter_vault_document__hash"]) == vault_id
    assert params["_filter_container_id"] == "1"


def test_vault_lookup_with_malformed_id_makes_no_request(app_connector, respx_mock):
    assert (
        app_connector.vault.get_attachment(
            vault_id="not-a-vault-id", file_name="report.txt", container_id=1
        )
        == []
    )
    assert not respx_mock.calls


def test_offline_vault_lookup_matches_all_supplied_criteria(app_connector):
    app_connector.client.headers.pop("X-CSRFToken")
    vault = app_connector.vault
    vault_id = vault.add_attachment(1, "/tmp/source.txt", "report.txt")
    archive_id = vault.add_attachment(1, "/tmp/report.txt", "archive-report.txt")
    other_container_id = vault.add_attachment(2, "/tmp/source.txt", "report.txt")

    assert {item.vault_id for item in vault.get_attachment(file_name="report.txt")} == {
        vault_id,
        other_container_id,
    }
    assert vault.get_attachment(file_name="Report.txt") == []
    assert [
        item.vault_id
        for item in vault.get_attachment(
            vault_id=vault_id.upper(), file_name="report.txt", container_id=1
        )
    ] == [vault_id]
    assert vault.get_attachment(vault_id=archive_id, file_name="report.txt") == []
    assert vault.get_attachment(vault_id=vault_id, container_id=2) == []


def test_vault_delete_attachment(app_connector):
    app_connector.client.headers.pop("X-CSRFToken")
    vault_id = app_connector.vault.create_attachment(
        container_id=1,
        file_content="test content",
        file_name="test.txt",
        metadata={},
    )
    attachment = app_connector.vault.get_attachment(vault_id=vault_id)[0]
    storage_path = Path(attachment.path)
    assert storage_path.is_file()
    deleted_files = app_connector.vault.delete_attachment(
        vault_id=vault_id,
    )
    assert deleted_files == ["test.txt"]
    assert not storage_path.parent.exists()
    assert app_connector.vault.get_attachment(vault_id=vault_id) == []


def test_offline_vault_delete_with_stale_lookup(app_connector, monkeypatch):
    app_connector.client.headers.pop("X-CSRFToken")
    vault = app_connector.vault
    vault_id = vault.create_attachment(1, "content", "report.txt")
    shim = vault.phantom_vault
    records = shim.get_attachment(vault_id=vault_id)
    assert vault.delete_attachment(vault_id=vault_id) == ["report.txt"]

    monkeypatch.setattr(shim, "get_attachment", Mock(return_value=records))
    assert vault.delete_attachment(vault_id=vault_id) == []


def test_vault_delete_attachment_authenticated_client(
    app_connector, mock_get_vault, mock_delete_vault
):
    app_connector._AppClient__basic_auth = BasicAuth(
        username="username", password="password"
    )
    deleted_files = app_connector.vault.delete_attachment(
        vault_id="f1245088566efd873af926569ab5788a8ae280d0",
    )

    assert deleted_files == ["test.txt"]
    assert mock_get_vault.called
    assert mock_delete_vault.called
    app_connector._AppClient__basic_auth = None


def test_vault_delete_attachment_authenticated_client_error(
    app_connector, mock_get_vault, mock_delete_vault
):
    mock_delete_vault.side_effect = RequestError("Authentication error")
    with pytest.raises(SoarAPIError):
        app_connector.vault.delete_attachment(
            vault_id="f1245088566efd873af926569ab5788a8ae280d0",
        )

    assert mock_get_vault.called


def test_vault_delete_attachment_authenticated_client_failed(
    app_connector, mock_get_vault, mock_delete_vault
):
    mock_delete_vault.return_value = MockResponse(
        401, json={"failed": "something went wrong", "message": "Authentication error"}
    )
    with pytest.raises(SoarAPIError):
        app_connector.vault.delete_attachment(
            vault_id="f1245088566efd873af926569ab5788a8ae280d0",
        )

    assert mock_get_vault.called


def test_vault_multiple_attachments_to_delete(app_connector):
    app_connector.client.headers.pop("X-CSRFToken")
    app_connector.vault.create_attachment(
        container_id=1,
        file_content="test content",
        file_name="test.txt",
        metadata={},
    )
    app_connector.vault.create_attachment(
        container_id=1,
        file_content="test content",
        file_name="test2.txt",
        metadata={},
    )
    items = app_connector.vault.get_attachment(container_id=1)
    assert len(items) == 2
    with pytest.raises(
        SoarAPIError,
        match="More than one document found with the information provided and remove_all is set to False, no vault items were deleted.",
    ):
        app_connector.vault.delete_attachment(
            container_id=1,
        )


def test_get_iter_pages(app_connector, mock_get_vault):
    for res in get_request_iter_pages(
        app_connector.client, "rest/container_attachment", params={"container_id": 1}
    ):
        assert res[0]["container_id"] == 1
        assert res[0]["id"] == 1
        assert res[0]["name"] == "test.txt"

    assert mock_get_vault.called


def test_open_vault_attachment(app_connector):
    app_connector.client.headers.pop("X-CSRFToken")

    vault_id = app_connector.vault.create_attachment(
        container_id=1,
        file_content="test content",
        file_name="test.txt",
        metadata={},
    )
    vault_entry = app_connector.vault.get_attachment(vault_id=vault_id)
    with vault_entry[0].open() as attachment:
        assert attachment.read() == "test content"


def test_offline_vault_uses_generated_paths_and_preserves_bytes(
    app_connector, tmp_path, monkeypatch
):
    app_connector.client.headers.pop("X-CSRFToken")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    vault = app_connector.vault
    file_name = "reports/December 📎.bin"
    content = b"\x00\xff\r\n"
    first_id = vault.create_attachment(1, content, file_name, {"source": "test"})
    second_id = vault.create_attachment(1, "café", file_name)
    entries = {
        entry.vault_id: entry for entry in vault.get_attachment(file_name=file_name)
    }
    first = entries[first_id]
    second = entries[second_id]
    paths = [Path(first.path), Path(second.path)]

    assert paths[0] != paths[1]
    for path, vault_id in zip(paths, (first_id, second_id), strict=True):
        assert path.parent.parent == tmp_path
        assert path.name == vault_id
    assert first.name == second.name == file_name
    assert first.metadata == {"source": "test"}
    assert first.size == len(content)
    assert first.hash == sha256(content).hexdigest()
    with first.open("rb") as stream:
        assert stream.read() == content
    assert second.size == len("café".encode())
    assert paths[1].read_bytes() == "café".encode()

    assert vault.delete_attachment(vault_id=first_id) == [file_name]
    assert not paths[0].exists()
    assert paths[1].is_file()
    assert vault.delete_attachment(vault_id=second_id) == [file_name]
    assert list(tmp_path.iterdir()) == []


def test_offline_vault_discards_failed_write(app_connector, tmp_path, monkeypatch):
    app_connector.client.headers.pop("X-CSRFToken")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(Path, "write_bytes", Mock(side_effect=OSError("write failed")))
    vault = app_connector.vault

    with pytest.raises(OSError, match="write failed"):
        vault.create_attachment(1, "test content", "report.txt")

    assert vault.get_attachment(container_id=1) == []
    assert list(tmp_path.iterdir()) == []
