"""
config.py - one place for every setting in the project.

Nothing secret is written in the code. Secrets (connection strings, keys) are
read from environment variables, which you can keep in a local `.env` file
(copy `.env.example` to `.env` and fill it in).
"""
import logging
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


class ConfigError(RuntimeError):
    """Raised when a required setting is missing."""


def _required(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise ConfigError(
            f"Missing required setting '{name}'. Add it to your .env file "
            f"(see .env.example)."
        )
    return value


# --- Local development defaults (Azurite + Cosmos DB emulator) ---
# These are the public, well-known emulator values from the training setup.
# They are NOT real Azure secrets. Set environment variables / .env to override.
AZURITE_CONNECTION_STRING = (
    "DefaultEndpointsProtocol=http;"
    "AccountName=devstoreaccount1;"
    "AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;"
    "BlobEndpoint=http://127.0.0.1:10000/devstoreaccount1;"
)
EMULATOR_COSMOS_ENDPOINT = "http://localhost:8081"
EMULATOR_COSMOS_KEY = (
    "C2y6yDjf5/R+ob0N8A7Cgv30VRDJIWEHLM+4QDU5DE2nQ9nDuVTqobD4b8mGGyPMbIZnqyMsEcaGQy67XIw/Jw=="
)


def blob_connection_string() -> str:
    return os.getenv("AZURE_STORAGE_CONNECTION_STRING", AZURITE_CONNECTION_STRING)


def cosmos_settings() -> dict:
    return {
        "endpoint": os.getenv("COSMOS_ENDPOINT", EMULATOR_COSMOS_ENDPOINT),
        "key": os.getenv("COSMOS_KEY", EMULATOR_COSMOS_KEY),
        # Only needed if your emulator uses https with a self-signed certificate.
        "verify_ssl": os.getenv("COSMOS_VERIFY_SSL", "true").lower() != "false",
    }


# --- Blob Storage ---
BLOB_CONTAINER_NAME = os.getenv("BLOB_CONTAINER_NAME", "raw-csv")
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "100"))

# --- Cosmos DB ---
COSMOS_DATABASE = os.getenv("COSMOS_DATABASE", "medallion_db")
COSMOS_CONTAINERS = {
    "bronze": os.getenv("COSMOS_BRONZE_CONTAINER", "bronze"),
    "silver": os.getenv("COSMOS_SILVER_CONTAINER", "silver"),
    "gold": os.getenv("COSMOS_GOLD_CONTAINER", "gold"),
}
# Every document carries a "dataset_id" field (the CSV name). We use it as the
# partition key, so each uploaded dataset lives in its own logical partition.
PARTITION_KEY_PATH = "/dataset_id"

# Optional: shared database throughput in RU/s. Leave empty for serverless accounts.
COSMOS_THROUGHPUT = int(os.getenv("COSMOS_THROUGHPUT", "0")) or None
# How many parallel writers to use when saving documents.
COSMOS_WORKERS = int(os.getenv("COSMOS_WORKERS", "8"))


# --- JWT login (RBAC) ---
# Change JWT_SECRET_KEY in .env for anything beyond local practice.
JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "dev-only-secret-change-me")
JWT_EXPIRE_MINUTES = int(os.getenv("JWT_EXPIRE_MINUTES", "30"))


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    )
    # The Azure SDKs log every HTTP call at INFO level - too noisy for us.
    logging.getLogger("azure").setLevel(logging.WARNING)
