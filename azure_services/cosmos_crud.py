"""
cosmos_crud.py - small helpers for Azure Cosmos DB (Create, Read, Update, Delete).

It also creates the database and the three Medallion containers automatically.
"""
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import Iterable, Optional

from azure.cosmos import CosmosClient, PartitionKey, exceptions

import config

logger = logging.getLogger(__name__)

_client: Optional[CosmosClient] = None
_database = None
_containers: dict = {}


# ---------------------------------------------------------------- connection
def get_client() -> CosmosClient:
    global _client
    if _client is None:
        settings = config.cosmos_settings()
        _client = CosmosClient(
            settings["endpoint"],
            credential=settings["key"],
            enable_endpoint_discovery=False,          # required for the local emulator
            connection_verify=settings["verify_ssl"],
        )
    return _client


def ensure_database():
    """Return the database, creating it if needed."""
    global _database
    if _database is None:
        _database = get_client().create_database_if_not_exists(
            id=config.COSMOS_DATABASE,
            offer_throughput=config.COSMOS_THROUGHPUT,  # None = serverless / account default
        )
        logger.info("Cosmos database '%s' is ready", config.COSMOS_DATABASE)
    return _database


def ensure_container(container_name: str):
    """Return a container, creating it if needed (partition key: /dataset_id)."""
    if container_name not in _containers:
        _containers[container_name] = ensure_database().create_container_if_not_exists(
            id=container_name,
            partition_key=PartitionKey(path=config.PARTITION_KEY_PATH),
        )
        logger.info("Cosmos container '%s' is ready", container_name)
    return _containers[container_name]


def ensure_medallion_containers() -> dict:
    """Create bronze / silver / gold containers. Returns {layer: container}."""
    return {layer: ensure_container(name) for layer, name in config.COSMOS_CONTAINERS.items()}


# ---------------------------------------------------------------------- CRUD
def create_item(container_name: str, doc: dict) -> dict:
    """Insert a NEW document (fails if the id already exists in that partition)."""
    return ensure_container(container_name).create_item(body=doc)


def upsert_item(container_name: str, doc: dict) -> dict:
    """Insert, or replace if the id already exists. Safe to re-run."""
    return ensure_container(container_name).upsert_item(body=doc)


def replace_item(container_name: str, doc: dict) -> dict:
    """Replace an EXISTING document (same id)."""
    return ensure_container(container_name).replace_item(item=doc["id"], body=doc)


def read_item(container_name: str, item_id: str, dataset_id: str) -> Optional[dict]:
    try:
        return ensure_container(container_name).read_item(item=item_id, partition_key=dataset_id)
    except exceptions.CosmosResourceNotFoundError:
        return None


def query_items(container_name: str, query: str, parameters: Optional[list] = None,
                dataset_id: Optional[str] = None) -> list:
    """Run a SQL query. Pass dataset_id to stay inside one partition (cheaper)."""
    container = ensure_container(container_name)
    kwargs = {"query": query, "parameters": parameters or []}
    if dataset_id is not None:
        kwargs["partition_key"] = dataset_id
    else:
        kwargs["enable_cross_partition_query"] = True
    return list(container.query_items(**kwargs))


def delete_item(container_name: str, item_id: str, dataset_id: str) -> None:
    ensure_container(container_name).delete_item(item=item_id, partition_key=dataset_id)


def count_items(container_name: str, dataset_id: str) -> int:
    try:
        result = query_items(container_name, "SELECT VALUE COUNT(1) FROM c", dataset_id=dataset_id)
        return int(result[0]) if result else 0
    except exceptions.CosmosHttpResponseError:
        # Some emulator versions do not support aggregates: count the ids instead.
        return len(query_items(container_name, "SELECT c.id FROM c", dataset_id=dataset_id))


# ---------------------------------------------------------------------- bulk
def upsert_many(container_name: str, docs: Iterable[dict], max_workers: Optional[int] = None) -> int:
    """
    Save many documents using several threads. Returns how many were written.
    Cosmos DB answers "429 too many requests" if you exceed your RU/s; the SDK
    retries those automatically, so a small database just takes longer.
    """
    docs = list(docs)
    container = ensure_container(container_name)
    workers = max_workers or config.COSMOS_WORKERS
    failures = []
    done = 0

    def _write(doc: dict):
        try:
            container.upsert_item(body=doc)
            return None
        except exceptions.CosmosHttpResponseError as exc:
            return (doc.get("id"), str(exc.message)[:200])

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for result in pool.map(_write, docs):
            done += 1
            if result:
                failures.append(result)
            if done % 5000 == 0:
                logger.info("  %s: %d / %d documents processed", container_name, done, len(docs))

    if failures:
        logger.error("%d documents failed in '%s'. First error: %s", len(failures), container_name, failures[0])
        raise RuntimeError(f"{len(failures)} of {len(docs)} documents failed to save in '{container_name}'")
    logger.info("Saved %d documents to '%s'", len(docs), container_name)
    return len(docs)


def delete_by_dataset(container_name: str, dataset_id: str, max_workers: Optional[int] = None) -> int:
    """Remove every document of one dataset from a container (used by --clean)."""
    container = ensure_container(container_name)
    ids = [r["id"] for r in container.query_items(
        query="SELECT c.id FROM c", partition_key=dataset_id)]
    with ThreadPoolExecutor(max_workers=max_workers or config.COSMOS_WORKERS) as pool:
        list(pool.map(lambda i: container.delete_item(item=i, partition_key=dataset_id), ids))
    logger.info("Deleted %d old documents of '%s' from '%s'", len(ids), dataset_id, container_name)
    return len(ids)
