"""
ingestion.py - standalone script (no FastAPI). Reads a CSV from Blob Storage and
runs it through Bronze -> Silver -> Gold, saving each layer in Cosmos DB.

Examples
    python ingestion.py                      # newest CSV in the Blob container
    python ingestion.py --blob sales.csv     # a specific CSV
    python ingestion.py --all                # every CSV in the container
    python ingestion.py --list               # just show which CSVs are there
    python ingestion.py --target demand      # choose the main metric for Gold yourself
    python ingestion.py --clean              # delete this dataset's old documents first
"""
import argparse
import logging
import sys

import config
from azure_services import blob_crud, cosmos_crud
from layers import bronze, gold, silver
from layers.common import (build_analytics_documents, dataframe_to_documents,
                           make_dataset_id, read_csv_bytes)

logger = logging.getLogger("ingestion")


def process_blob(blob_name: str, target: str = None, clean: bool = False) -> dict:
    """Run the full pipeline for one CSV blob. Returns document counts per layer."""
    dataset_id = make_dataset_id(blob_name)
    logger.info("=== Dataset '%s' (blob: %s) ===", dataset_id, blob_name)

    # --- read from Blob Storage
    data = blob_crud.download_blob_bytes(blob_name)
    raw_df = read_csv_bytes(data)
    logger.info("Read %d rows x %d columns from Blob Storage", *raw_df.shape)

    # --- make sure Cosmos DB database + containers exist
    cosmos_crud.ensure_medallion_containers()
    if clean:
        for layer, container in config.COSMOS_CONTAINERS.items():
            cosmos_crud.delete_by_dataset(container, dataset_id)

    counts = {}

    # --- BRONZE
    bronze_df = bronze.run_bronze(raw_df)
    bronze_docs = dataframe_to_documents(bronze_df, dataset_id, "bronze", blob_name)
    counts["bronze"] = cosmos_crud.upsert_many(config.COSMOS_CONTAINERS["bronze"], bronze_docs)

    # --- SILVER
    silver_result = silver.run_silver(bronze_df)
    silver_docs = dataframe_to_documents(silver_result.dataframe, dataset_id, "silver", blob_name)
    silver_docs += build_analytics_documents(silver_result.analytics, dataset_id, "silver", blob_name)
    counts["silver"] = cosmos_crud.upsert_many(config.COSMOS_CONTAINERS["silver"], silver_docs)

    # --- GOLD
    gold_items = gold.run_gold(silver_result.dataframe, silver_result.meta, target)
    gold_docs = build_analytics_documents(gold_items, dataset_id, "gold", blob_name)
    counts["gold"] = cosmos_crud.upsert_many(config.COSMOS_CONTAINERS["gold"], gold_docs)

    # --- check what is really in Cosmos DB now
    for layer, container in config.COSMOS_CONTAINERS.items():
        stored = cosmos_crud.count_items(container, dataset_id)
        logger.info("Cosmos container '%s' now holds %d documents for '%s'", container, stored, dataset_id)
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description="Blob Storage CSV -> Bronze/Silver/Gold in Cosmos DB")
    parser.add_argument("--blob", help="Name of the CSV blob to process (default: newest CSV)")
    parser.add_argument("--all", action="store_true", help="Process every CSV in the container")
    parser.add_argument("--list", action="store_true", help="List the CSV blobs and exit")
    parser.add_argument("--target", help="Numeric column to use as the main metric in Gold")
    parser.add_argument("--clean", action="store_true", help="Delete this dataset's old documents first")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()
    config.setup_logging(args.log_level)

    try:
        blobs = blob_crud.list_blobs()
        if args.list:
            for b in blobs:
                print(f"{b['name']}  ({b['size_bytes']} bytes, {b['last_modified']:%Y-%m-%d %H:%M})")
            return 0
        if args.blob:
            names = [args.blob]
        elif not blobs:
            logger.error("No CSV files found in container '%s'. Upload one with /upload first.",
                         config.BLOB_CONTAINER_NAME)
            return 1
        elif args.all:
            names = [b["name"] for b in blobs]
        else:
            names = [blobs[0]["name"]]
            logger.info("No --blob given, using the newest CSV: %s", names[0])

        target = args.target.strip().lower().replace(" ", "_") if args.target else None
        for name in names:
            counts = process_blob(name, target=target, clean=args.clean)
            logger.info("Finished '%s': %s", name, counts)
        return 0

    except config.ConfigError as exc:
        logger.error("%s", exc)
    except FileNotFoundError as exc:
        logger.error("%s", exc)
    except ValueError as exc:
        logger.error("The CSV could not be processed: %s", exc)
    except Exception:  # noqa: BLE001 - last safety net so the user sees a clear log
        logger.exception("Ingestion failed")
    return 1


if __name__ == "__main__":
    sys.exit(main())
