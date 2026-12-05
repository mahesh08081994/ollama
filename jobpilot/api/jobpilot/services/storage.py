"""Blob storage with a local fallback.

Local disk in dev, Azure Blob Storage in Azure (via managed identity, so no
connection string is ever stored). Callers only deal in storage keys.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

from ..config import get_settings

log = logging.getLogger(__name__)

_SAFE_KEY = re.compile(r"[^A-Za-z0-9._/\-]")


def safe_key(*parts: str) -> str:
    """Build a storage key that cannot escape its prefix."""
    cleaned: list[str] = []
    for part in parts:
        piece = _SAFE_KEY.sub("_", part.strip().strip("/"))
        piece = piece.replace("..", "_")
        if piece:
            cleaned.append(piece)
    return "/".join(cleaned)


class Storage:
    async def put(self, key: str, data: bytes, content_type: str = "") -> str:
        raise NotImplementedError

    async def get(self, key: str) -> bytes:
        raise NotImplementedError

    async def delete(self, key: str) -> None:
        raise NotImplementedError


class LocalStorage(Storage):
    def __init__(self, root: str) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        path = (self.root / safe_key(key)).resolve()
        root = self.root.resolve()
        if not str(path).startswith(str(root)):
            raise ValueError(f"storage key escapes root: {key!r}")
        return path

    async def put(self, key: str, data: bytes, content_type: str = "") -> str:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(path.write_bytes, data)
        return key

    async def get(self, key: str) -> bytes:
        return await asyncio.to_thread(self._path(key).read_bytes)

    async def delete(self, key: str) -> None:
        path = self._path(key)
        if path.exists():
            await asyncio.to_thread(path.unlink)


class AzureBlobStorage(Storage):
    def __init__(self, account_url: str, container: str) -> None:
        from azure.identity.aio import DefaultAzureCredential
        from azure.storage.blob.aio import BlobServiceClient

        self._credential = DefaultAzureCredential()
        self._service = BlobServiceClient(account_url, credential=self._credential)
        self._container = container

    def _blob(self, key: str):
        return self._service.get_blob_client(self._container, safe_key(key))

    async def put(self, key: str, data: bytes, content_type: str = "") -> str:
        from azure.storage.blob import ContentSettings

        settings = ContentSettings(content_type=content_type) if content_type else None
        await self._blob(key).upload_blob(
            data, overwrite=True, content_settings=settings
        )
        return key

    async def get(self, key: str) -> bytes:
        stream = await self._blob(key).download_blob()
        return await stream.readall()

    async def delete(self, key: str) -> None:
        from azure.core.exceptions import ResourceNotFoundError

        try:
            await self._blob(key).delete_blob()
        except ResourceNotFoundError:
            pass


_storage: Storage | None = None


def get_storage() -> Storage:
    global _storage
    if _storage is None:
        settings = get_settings()
        if settings.storage_backend == "azure":
            if not settings.storage_account_url:
                raise RuntimeError("STORAGE_ACCOUNT_URL is required for azure storage")
            _storage = AzureBlobStorage(
                settings.storage_account_url, settings.storage_container
            )
            log.info("storage backend=azure container=%s", settings.storage_container)
        else:
            _storage = LocalStorage(settings.storage_local_dir)
            log.info("storage backend=local dir=%s", settings.storage_local_dir)
    return _storage


def reset_storage() -> None:
    """Test hook."""
    global _storage
    _storage = None
