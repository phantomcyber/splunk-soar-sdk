__lazy_modules__ = {
    "abc",
    "datetime",
    "hashlib",
    "json",
    "pathlib",
    "random",
    "re",
    "secrets",
    "soar_sdk.abstract",
    "soar_sdk.apis.utils",
    "soar_sdk.exceptions",
    "soar_sdk.logging",
    "soar_sdk.models.vault_attachment",
    "tempfile",
    "typing",
}

from typing import TYPE_CHECKING, Any, Protocol, TypedDict, cast

if TYPE_CHECKING:
    from soar_sdk.abstract import SOARClient
from abc import abstractmethod
from datetime import UTC

from soar_sdk.exceptions import SoarAPIError

VaultAttachmentRecord = dict[str, Any]


class VaultResponse(TypedDict, total=False):
    failed: bool
    succeeded: bool
    message: str
    vault_id: str


VaultAddResult = tuple[bool, str, str | None]
VaultInfoResult = tuple[bool, str, list[VaultAttachmentRecord]]
VaultDeleteResult = tuple[bool, str, list[str]]


class VaultPlatformAPI(Protocol):
    def get_vault_tmp_dir(self) -> str: ...

    def create_attachment(
        self,
        file_content: str | bytes,
        container_id: int,
        file_name: str,
        metadata: dict[str, str] | None = None,
    ) -> VaultResponse: ...


class VaultAddCallable(Protocol):
    def __call__(
        self,
        container_id: int,
        file_location: str,
        file_name: str,
        metadata: dict[str, str] | None = None,
    ) -> VaultAddResult: ...


class VaultInfoCallable(Protocol):
    def __call__(
        self,
        vault_id: str | None = None,
        file_name: str | None = None,
        container_id: int | None = None,
        *,
        download_file: bool = True,
    ) -> VaultInfoResult: ...


class VaultDeleteCallable(Protocol):
    def __call__(
        self,
        *,
        vault_id: str | None = None,
        file_name: str | None = None,
        container_id: int | None = None,
        remove_all: bool = False,
    ) -> VaultDeleteResult: ...


def _get_vault_id(resp_json: VaultResponse, default_message: str) -> str:
    vault_id = resp_json.get("vault_id")
    if vault_id is None:
        raise SoarAPIError(resp_json.get("message") or default_message)
    return vault_id


class VaultBase:
    def __init__(self, soar_client: "SOARClient") -> None:
        self.soar_client: SOARClient = soar_client

    @abstractmethod
    def get_vault_tmp_dir(self) -> str:
        """Returns the vault tmp directory."""
        pass

    @abstractmethod
    def create_attachment(
        self,
        container_id: int,
        file_content: str | bytes,
        file_name: str,
        metadata: dict[str, str] | None = None,
    ) -> str:
        """Creates a vault attachment from file content. This differs from add_attachment because it doesn't require the file to exist locally."""
        pass

    @abstractmethod
    def add_attachment(
        self,
        container_id: int,
        file_location: str,
        file_name: str,
        metadata: dict[str, str] | None = None,
    ) -> str:
        """Add an attachment to vault. This requires the file to exist locally."""
        pass

    @abstractmethod
    def get_attachment(
        self,
        vault_id: str | None = None,
        file_name: str | None = None,
        container_id: int | None = None,
        download_file: bool = True,
    ) -> list[VaultAttachmentRecord]:
        """Returns vault attachments based on the provided query parameters."""
        pass

    @abstractmethod
    def delete_attachment(
        self,
        vault_id: str | None = None,
        file_name: str | None = None,
        container_id: int | None = None,
        remove_all: bool = False,
    ) -> list[str]:
        """Deletes vault attachments based on the provided query parameters."""
        pass


PhantomVault: type[VaultBase]

try:
    import phantom.vault as _phantom_vault

    Vault = cast(VaultPlatformAPI, _phantom_vault.Vault)
    vault_add = cast(VaultAddCallable, _phantom_vault.vault_add)
    vault_delete = cast(VaultDeleteCallable, _phantom_vault.vault_delete)
    vault_info = cast(VaultInfoCallable, _phantom_vault.vault_info)

    _soar_is_available = True
except ImportError:
    _soar_is_available = False


if _soar_is_available:

    class PhantomVaultPlatform(VaultBase):
        def get_vault_tmp_dir(self) -> str:
            return Vault.get_vault_tmp_dir()

        def create_attachment(
            self,
            container_id: int,
            file_content: str | bytes,
            file_name: str,
            metadata: dict[str, str] | None = None,
        ) -> str:
            resp_json = Vault.create_attachment(
                file_content, container_id, file_name, metadata
            )
            if not resp_json.get("succeeded"):
                error_msg = resp_json.get("message", "Could not create attachment")
                raise SoarAPIError(error_msg)
            return _get_vault_id(resp_json, "Could not create attachment")

        def add_attachment(
            self,
            container_id: int,
            file_location: str,
            file_name: str,
            metadata: dict[str, str] | None = None,
        ) -> str:
            success, message, vault_id = vault_add(
                container_id, file_location, file_name, metadata
            )
            if not success:
                raise SoarAPIError(message or "Could not add attachment")
            if vault_id is None:
                raise SoarAPIError(message or "Could not add attachment")
            return vault_id

        def get_attachment(
            self,
            vault_id: str | None = None,
            file_name: str | None = None,
            container_id: int | None = None,
            download_file: bool = True,
        ) -> list[VaultAttachmentRecord]:
            success, _, attachment = vault_info(
                vault_id, file_name, container_id, download_file=download_file
            )
            if not success:
                raise SoarAPIError("Could not retrieve attachment information")
            return attachment

        def delete_attachment(
            self,
            vault_id: str | None = None,
            file_name: str | None = None,
            container_id: int | None = None,
            remove_all: bool = False,
        ) -> list[str]:
            success, message, deleted_file_names = vault_delete(
                vault_id=vault_id,
                file_name=file_name,
                container_id=container_id,
                remove_all=remove_all,
            )
            if not success:
                raise SoarAPIError(message)
            return deleted_file_names

    PhantomVault = PhantomVaultPlatform

else:
    import hashlib
    import json
    import random
    import re
    import secrets
    import tempfile
    from datetime import datetime
    from pathlib import Path
    from typing import NamedTuple

    from soar_sdk.apis.utils import get_request_iter_pages, is_client_authenticated
    from soar_sdk.logging import getLogger
    from soar_sdk.models.vault_attachment import VaultAttachment

    VAULT_ENDPOINT = "rest/container_attachment"
    VAULT_ID_PATTERN = re.compile(r"[0-9a-f]{40}")
    logger = getLogger()

    class _LocalVaultEntry(NamedTuple):
        attachment: VaultAttachment
        directory: tempfile.TemporaryDirectory[str] | None = None

    class PhantomVaultFallback(VaultBase):
        def __init__(self, soar_client: "SOARClient") -> None:
            super().__init__(soar_client)
            self.__storage: dict[str, _LocalVaultEntry] = {}

        def get_vault_tmp_dir(self) -> str:
            return "/opt/phantom/vault/tmp"

        def create_attachment(
            self,
            container_id: int,
            file_content: str | bytes,
            file_name: str,
            metadata: dict[str, str] | None = None,
        ) -> str:
            if is_client_authenticated(self.soar_client.client):
                data = {
                    "container_id": container_id,
                    "file_content": file_content,
                    "file_name": file_name,
                    "metadata": metadata or {},
                }

                try:
                    response = self.soar_client.post(VAULT_ENDPOINT, json=data)
                    resp_json = cast(VaultResponse, response.json())
                except Exception as e:
                    error_msg = f"Failed to add attachment to the Vault: {e}"
                    raise SoarAPIError(error_msg) from e

                if resp_json.get("failed"):
                    reason = resp_json.get("message", "NONE_GIVEN")
                    error_msg = f"Failed to add attachment to the Vault: {reason}"
                    raise SoarAPIError(error_msg)

                vault_id = _get_vault_id(
                    resp_json,
                    "Failed to add attachment to the Vault: NONE_GIVEN",
                )
            else:
                vault_id = secrets.token_hex(20)
                content = (
                    file_content
                    if isinstance(file_content, bytes)
                    else file_content.encode("utf-8")
                )
                directory = tempfile.TemporaryDirectory()
                try:
                    file_path = Path(directory.name) / vault_id
                    file_path.write_bytes(content)
                    attachment = VaultAttachment(
                        id=random.randint(1, 1000000),  # noqa: S311, non-cryptographic record ID
                        name=file_name,
                        container_id=container_id,
                        container="test_container",
                        created_via="upload",
                        create_time=datetime.now(UTC).isoformat(),
                        user="Phantom User",
                        vault_document=random.randint(1, 1000000),  # noqa: S311, non-cryptographic record ID
                        vault_id=vault_id,
                        mime_type="text/plain",
                        hash=hashlib.sha256(content).hexdigest(),
                        size=len(content),
                        path=str(file_path),
                        metadata=metadata or {},
                    )
                except BaseException:
                    directory.cleanup()
                    raise
                self.__storage[vault_id] = _LocalVaultEntry(attachment, directory)

            return vault_id

        def add_attachment(
            self,
            container_id: int,
            file_location: str,
            file_name: str,
            metadata: dict[str, str] | None = None,
        ) -> str:
            metadata = metadata or {}

            if is_client_authenticated(self.soar_client.client):
                if not str(file_location).startswith(self.get_vault_tmp_dir()):
                    # We fail automatically when running through the cli if the file is not in the vault tmp directory
                    raise ValueError(
                        f"File location must be in {self.get_vault_tmp_dir()} directory: {file_location}"
                    )

                data = {
                    "container_id": container_id,
                    "local_path": file_location,
                    "file_name": file_name,
                    "metadata": metadata,
                }

                try:
                    response = self.soar_client.post(VAULT_ENDPOINT, json=data)
                    resp_json = cast(VaultResponse, response.json())
                except Exception as e:
                    error_msg = f"Failed to add attachment to the Vault: {e}"
                    raise SoarAPIError(error_msg) from e

                if resp_json.get("failed"):
                    reason = resp_json.get("message", "NONE_GIVEN")
                    error_msg = f"Failed to add attachment to the Vault: {reason}"
                    raise SoarAPIError(error_msg)
                vault_id = _get_vault_id(
                    resp_json,
                    "Failed to add attachment to the Vault: NONE_GIVEN",
                )
            else:
                db_id = random.randint(1, 1000000)  # noqa: S311, this number is not used in cryptographic operations
                doc_id = random.randint(1, 1000000)  # noqa: S311, this number is not used in cryptographic operations
                vault_id = secrets.token_hex(20)
                file_content = secrets.token_hex(32)
                attachment = VaultAttachment(
                    id=db_id,
                    name=file_name,
                    container_id=container_id,
                    container="test_container",
                    created_via="upload",
                    create_time=datetime.now(UTC).isoformat(),
                    user="Phantom User",
                    vault_document=doc_id,
                    vault_id=vault_id,
                    mime_type="text/plain",
                    es_attachment_id=None,
                    hash=hashlib.sha256(file_content.encode("utf-8")).hexdigest(),
                    size=len(file_content),
                    path=file_location,
                    metadata=metadata or {},
                    aka=[],
                    contains=[],
                )
                self.__storage[vault_id] = _LocalVaultEntry(attachment)

            return vault_id

        def get_attachment(
            self,
            vault_id: str | None = None,
            file_name: str | None = None,
            container_id: int | None = None,
            download_file: bool = True,
        ) -> list[VaultAttachmentRecord]:
            if not any([vault_id, file_name, container_id]):
                raise ValueError(
                    "Must provide either vault_id, file_name or container_id when getting a file from the Vault."
                )
            if vault_id:
                vault_id = vault_id.lower()
                if VAULT_ID_PATTERN.fullmatch(vault_id) is None:
                    return []

            results: list[VaultAttachmentRecord] = []
            if is_client_authenticated(self.soar_client.client):
                query_params: dict[str, str | int] = {"pretty": ""}
                if vault_id:
                    query_params["_filter_vault_document__hash"] = json.dumps(vault_id)
                if file_name:
                    query_params["_filter_name"] = json.dumps(
                        file_name, ensure_ascii=False
                    )
                if container_id:
                    query_params["_filter_container_id"] = container_id

                for page_data in get_request_iter_pages(
                    self.soar_client.client, VAULT_ENDPOINT, params=query_params
                ):
                    for res in page_data:
                        keys_to_filter = [
                            key for key in res if key.startswith("_pretty_")
                        ]
                        for key in keys_to_filter:
                            res[key[8:]] = res.pop(key)
                        results.append(res)
            else:
                for entry in self.__storage.copy().values():
                    attachment = entry.attachment
                    if vault_id and vault_id != attachment.vault_id:
                        continue
                    if file_name and file_name != attachment.name:
                        continue
                    if container_id and container_id != attachment.container_id:
                        continue
                    results.append(attachment.model_dump())

            return results

        def delete_attachment(
            self,
            vault_id: str | None = None,
            file_name: str | None = None,
            container_id: int | None = None,
            remove_all: bool = False,
        ) -> list[str]:
            vault_entries = self.get_attachment(vault_id, file_name, container_id)
            if len(vault_entries) > 1 and not remove_all:
                raise SoarAPIError(
                    "More than one document found with the information provided and remove_all is set to False, no vault items were deleted."
                )
            deleted_file_names = []
            is_authenticated = is_client_authenticated(self.soar_client.client)
            for attachment in vault_entries:
                attachment_id = attachment["vault_id"]
                attachment_name = attachment["name"]
                if is_authenticated:
                    endpoint = f"{VAULT_ENDPOINT}/{attachment_id}"
                    try:
                        response = self.soar_client.delete(endpoint)
                    except Exception as e:
                        error_msg = f"Failed to delete attachment from the Vault: {e}"
                        raise SoarAPIError(error_msg) from e

                    if response.status_code != 200:
                        error_msg = f"Failed to delete attachment from the Vault: {response.text}"
                        raise SoarAPIError(error_msg)
                else:
                    entry = self.__storage.get(attachment_id)
                    if entry is not None and entry.directory is not None:
                        entry.directory.cleanup()
                    if self.__storage.pop(attachment_id, None) is None:
                        continue

                deleted_file_names.append(attachment_name)

            return deleted_file_names

    PhantomVault = PhantomVaultFallback


__all__ = ["PhantomVault"]
