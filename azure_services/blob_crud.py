"""
blob_crud.py - small helpers for Azure Blob Storage (Create, Read, List, Delete).

Both the FastAPI app (to upload) and ingestion.py (to download) use these
functions, so the Azure code lives in exactly one place.
"""
import logging
from typing import Optional

from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.storage.blob import BlobServiceClient, ContentSettings

import config

logger = logging.getLogger(__name__)

_service_client: Optional[BlobServiceClient] = None


def get_service_client() -> BlobServiceClient:
    """Create the Blob client once and reuse it."""
    global _service_client
    if _service_client is None:
        _service_client = BlobServiceClient.from_connection_string(
            config.blob_connection_string()
        )
    return _service_client


def ensure_container(container_name: Optional[str] = None):
    """Return the container client, creating the container if it is missing."""
    name = container_name or config.BLOB_CONTAINER_NAME
    container = get_service_client().get_container_client(name)
    try:
        container.create_container()
        logger.info("Created Blob container '%s'", name)
    except ResourceExistsError:
        logger.debug("Blob container '%s' already exists", name)
    return container


def upload_blob(
    blob_name: str,
    data: bytes,
    container_name: Optional[str] = None,
    overwrite: bool = True,
    content_type: str = "text/csv",
) -> dict:
    """Upload bytes as a blob, then check that Azure really stored it."""
    container = ensure_container(container_name)
    blob = container.get_blob_client(blob_name)
    blob.upload_blob(
        data,
        overwrite=overwrite,
        content_settings=ContentSettings(content_type=content_type),
    )
    stored_size = blob.get_blob_properties().size
    if stored_size != len(data):
        raise IOError(
            f"Upload check failed for '{blob_name}': sent {len(data)} bytes "
            f"but Azure reports {stored_size}."
        )
    logger.info("Uploaded '%s' (%d bytes) to '%s'", blob_name, stored_size, container.container_name)
    return {
        "container": container.container_name,
        "blob_name": blob_name,
        "size_bytes": stored_size,
    }


def download_blob_bytes(blob_name: str, container_name: Optional[str] = None) -> bytes:
    """Read a blob fully into memory."""
    name = container_name or config.BLOB_CONTAINER_NAME
    blob = get_service_client().get_blob_client(container=name, blob=blob_name)
    try:
        return blob.download_blob().readall()
    except ResourceNotFoundError as exc:
        raise FileNotFoundError(f"Blob '{blob_name}' not found in container '{name}'") from exc


def list_blobs(container_name: Optional[str] = None, suffix: str = ".csv") -> list:
    """List blobs (newest first). By default only CSV files."""
    name = container_name or config.BLOB_CONTAINER_NAME
    container = get_service_client().get_container_client(name)
    try:
        items = [
            {"name": b.name, "size_bytes": b.size, "last_modified": b.last_modified}
            for b in container.list_blobs()
            if b.name.lower().endswith(suffix.lower())
        ]
    except ResourceNotFoundError as exc:
        raise FileNotFoundError(f"Blob container '{name}' does not exist yet. Upload a CSV first.") from exc
    return sorted(items, key=lambda i: i["last_modified"], reverse=True)


def blob_exists(blob_name: str, container_name: Optional[str] = None) -> bool:
    name = container_name or config.BLOB_CONTAINER_NAME
    return get_service_client().get_blob_client(container=name, blob=blob_name).exists()


def delete_blob(blob_name: str, container_name: Optional[str] = None) -> None:
    name = container_name or config.BLOB_CONTAINER_NAME
    get_service_client().get_blob_client(container=name, blob=blob_name).delete_blob()
    logger.info("Deleted blob '%s'", blob_name)
