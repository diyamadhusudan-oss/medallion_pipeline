"""
layers/common.py - helpers shared by Bronze, Silver, Gold and the app.

  * read_csv_bytes        - safely turn CSV bytes into a DataFrame
  * classify_columns      - work out which columns are numbers / dates / categories ...
  * dataframe_to_documents / build_analytics_documents - turn results into
    JSON documents with unique ids and a partition key, ready for Cosmos DB
"""
import io
import json
import math
import os
import re
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd

# Field names Cosmos DB (or this project) uses itself. If a CSV has a column
# with one of these names we rename it, so it can never overwrite our fields.
RESERVED_FIELDS = {
    "id", "_rid", "_self", "_etag", "_attachments", "_ts",
    "dataset_id", "layer", "doc_type", "source_blob", "row_number", "ingested_at",
}

_ENCODINGS = ("utf-8-sig", "cp1252", "latin-1")


# ----------------------------------------------------------------- reading
def read_csv_bytes(data: bytes, nrows: int = None) -> pd.DataFrame:
    """
    Read CSV bytes into a DataFrame where EVERYTHING is text (nothing guessed yet).
    Bronze decides the real data types later, so no information is lost here.
    Raises ValueError with a friendly message if the file is not a usable CSV.
    """
    if not data or not data.strip():
        raise ValueError("The CSV file is empty.")

    for encoding in _ENCODINGS:
        kwargs = dict(dtype=str, keep_default_na=False, encoding=encoding, nrows=nrows)
        try:
            try:
                df = pd.read_csv(io.BytesIO(data), **kwargs)
            except pd.errors.ParserError:
                # Probably not comma separated - let pandas sniff ; | or tab.
                df = pd.read_csv(io.BytesIO(data), sep=None, engine="python", **kwargs)
            if df.shape[1] == 1 and re.search(r"[;\t|]", str(df.columns[0])):
                # Everything landed in ONE column: the file uses ; tab or | as separator.
                df = pd.read_csv(io.BytesIO(data), sep=None, engine="python", **kwargs)
        except UnicodeDecodeError:
            continue  # try the next encoding
        except pd.errors.EmptyDataError as exc:
            raise ValueError("The CSV file has no columns.") from exc
        except pd.errors.ParserError as exc:
            raise ValueError(f"The file could not be parsed as CSV: {exc}") from exc
        if df.shape[1] == 0:
            raise ValueError("The CSV file has no columns.")
        return df
    raise ValueError("Could not decode the file with a supported text encoding.")


# ------------------------------------------------------- column detection
def classify_columns(df: pd.DataFrame, exclude=()) -> dict:
    """
    Sort columns into kinds, using only the data (no column names).
    Kinds: datetime, numeric, boolean, categorical, text, id_like.
    """
    n = len(df)
    kinds = {k: [] for k in ("datetime", "numeric", "boolean", "categorical", "text", "id_like")}
    for col in df.columns:
        if col in exclude:
            continue
        s = df[col]
        if pd.api.types.is_bool_dtype(s):
            kinds["boolean"].append(col)
        elif pd.api.types.is_datetime64_any_dtype(s):
            kinds["datetime"].append(col)
        elif pd.api.types.is_numeric_dtype(s):
            # A whole-number column that is unique and sorted is a row counter / id.
            if (pd.api.types.is_integer_dtype(s) and n > 1 and s.nunique() == n
                    and (s.is_monotonic_increasing or s.is_monotonic_decreasing)):
                kinds["id_like"].append(col)
            else:
                kinds["numeric"].append(col)
        else:
            unique = s.nunique(dropna=True)
            if unique <= 50 and unique <= max(2, n * 0.5):
                kinds["categorical"].append(col)
            else:
                kinds["text"].append(col)
    return kinds


# ------------------------------------------------------------- naming
def make_dataset_id(blob_name: str) -> str:
    """'Sales Data (2024).csv' -> 'sales_data_2024'. Used as id prefix + partition key."""
    stem = os.path.splitext(os.path.basename(blob_name))[0]
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_").lower()
    return cleaned or "dataset"


def safe_key(text, max_len: int = 80) -> str:
    """Make any text safe to use inside a Cosmos id (no / \\ ? # spaces)."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(text)).strip("_")[:max_len] or "x"


# ---------------------------------------------------------- JSON safety
def make_json_safe(value):
    """Convert numpy / pandas values to plain Python so Cosmos can store them."""
    if isinstance(value, dict):
        return {str(k): make_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [make_json_safe(v) for v in value]
    if value is None or value is pd.NaT:
        return None
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        f = float(value)
        return round(f, 6) if math.isfinite(f) else None
    if isinstance(value, (pd.Timestamp, datetime, date)):
        return value.isoformat()
    if isinstance(value, pd.Period):
        return str(value)
    if value is pd.NA:
        return None
    return value


def _datetimes_to_strings(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    for col in out.columns:
        if pd.api.types.is_datetime64_any_dtype(out[col]):
            s = out[col]
            midnight = s.dropna().eq(s.dropna().dt.normalize()).all()
            out[col] = s.dt.strftime("%Y-%m-%d" if midnight else "%Y-%m-%dT%H:%M:%S")
    return out


# --------------------------------------------------------- documents
def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def dataframe_to_documents(df: pd.DataFrame, dataset_id: str, layer: str,
                           source_blob: str, doc_type: str = "record") -> list:
    """One DataFrame row -> one JSON document with a unique id and partition key."""
    out = df.rename(columns={c: f"data_{c}" for c in df.columns if c in RESERVED_FIELDS})
    out = _datetimes_to_strings(out)
    records = json.loads(out.to_json(orient="records", double_precision=15))
    now = _timestamp()
    for number, record in enumerate(records, start=1):
        record.update({
            "id": f"{dataset_id}__{layer}__{number:08d}",
            "dataset_id": dataset_id,        # <- partition key
            "layer": layer,
            "doc_type": doc_type,
            "source_blob": source_blob,
            "row_number": number,
            "ingested_at": now,
        })
    return records


def build_analytics_documents(items: list, dataset_id: str, layer: str, source_blob: str) -> list:
    """items = [(doc_type, key, payload_dict), ...] -> list of Cosmos documents."""
    now = _timestamp()
    docs = []
    for doc_type, key, payload in items:
        body = make_json_safe(payload)
        body.update({
            "id": f"{dataset_id}__{layer}__{doc_type}__{safe_key(key)}",
            "dataset_id": dataset_id,
            "layer": layer,
            "doc_type": doc_type,
            "source_blob": source_blob,
            "ingested_at": now,
        })
        docs.append(body)
    return docs
