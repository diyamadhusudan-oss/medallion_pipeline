"""
layers/bronze.py - BRONZE: minimal cleaning, keep the original information.

What happens here:
  1. Column names are standardised (lower_snake_case, unique).
  2. Whitespace is trimmed and "empty" markers (blank, N/A, null ...) become real missing values.
  3. Columns and rows that are completely empty are removed.
  4. Basic data types are detected from the data itself (numbers, true/false, dates).

Nothing is imputed, deduplicated or removed beyond empty rows/columns - that is Silver's job.
Note: the word "None" is kept as a real value (it is often a genuine category such as
"no campaign"), so it is NOT treated as missing.
"""
import logging
import re

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

MISSING_TOKENS = {"", "na", "n/a", "#n/a", "nan", "null", "nil", "<na>", "-", "--", "?"}
_BOOL_PAIRS = [{"true", "false"}, {"yes", "no"}, {"y", "n"}, {"t", "f"}]
_BOOL_TRUE = {"true", "yes", "y", "t"}
_DATE_SHAPE = re.compile(
    r"^\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}([ T]\d{1,2}:\d{2}(:\d{2}(\.\d+)?)?)?\s*(Z|[+-]\d{2}:?\d{2})?$"
)


def standardise_column_names(columns) -> list:
    """' Unit Price ($)' -> 'unit_price'. Duplicates get _2, _3 ... Empty names get column_N."""
    seen, result = {}, []
    for position, col in enumerate(columns, start=1):
        name = re.sub(r"[^0-9a-zA-Z]+", "_", str(col).strip()).strip("_").lower()
        if not name:
            name = f"column_{position}"
        if name[0].isdigit():
            name = f"col_{name}"
        seen[name] = seen.get(name, 0) + 1
        result.append(name if seen[name] == 1 else f"{name}_{seen[name]}")
    return result


def _clean_text_column(series: pd.Series) -> pd.Series:
    s = series.astype(object).str.strip()
    return s.mask(s.str.lower().isin(MISSING_TOKENS), np.nan)


def _try_numeric(s: pd.Series):
    non_null = s.dropna().astype(str)
    if non_null.empty or non_null.str.match(r"^-?0\d").any():
        return None  # leading zeros (e.g. 00123) mean it is an identifier, keep as text
    numbers = pd.to_numeric(s, errors="coerce")
    if numbers.notna().sum() != s.notna().sum():
        return None
    whole = (numbers.dropna() % 1 == 0).all() and not non_null.str.contains(r"[.eE]").any()
    if whole:
        return numbers.astype("Int64") if numbers.isna().any() else numbers.astype("int64")
    return numbers.astype("float64")


def _try_boolean(s: pd.Series):
    values = set(s.dropna().astype(str).str.lower().unique())
    if values and any(values <= pair for pair in _BOOL_PAIRS):
        mapped = s.map(lambda v: np.nan if pd.isna(v) else str(v).lower() in _BOOL_TRUE)
        return mapped.astype("boolean") if s.isna().any() else mapped.astype(bool)
    return None


def _try_datetime(s: pd.Series):
    non_null = s.dropna().astype(str)
    if non_null.empty or non_null.head(500).str.match(_DATE_SHAPE).mean() < 0.95:
        return None
    for fmt in ("ISO8601", "mixed"):
        try:
            parsed = pd.to_datetime(s, errors="coerce", format=fmt)
        except (ValueError, TypeError):
            continue
        if parsed.notna().sum() >= 0.95 * s.notna().sum():
            if getattr(parsed.dt, "tz", None) is not None:
                parsed = parsed.dt.tz_convert("UTC").dt.tz_localize(None)
            return parsed
    return None


def infer_types(df: pd.DataFrame) -> pd.DataFrame:
    """Turn text columns into numbers / booleans / dates when ALL their values fit."""
    out = df.copy()
    for col in out.columns:
        s = out[col]
        for attempt in (_try_boolean, _try_numeric, _try_datetime):
            converted = attempt(s)
            if converted is not None:
                out[col] = converted
                logger.info("  column '%s' -> %s", col, converted.dtype)
                break
    return out


def run_bronze(raw_df: pd.DataFrame) -> pd.DataFrame:
    """Entry point. Takes the all-text DataFrame from read_csv_bytes()."""
    df = raw_df.copy()
    rows_in = len(df)
    df.columns = standardise_column_names(df.columns)

    for col in df.columns:
        df[col] = _clean_text_column(df[col])

    empty_cols = [c for c in df.columns if df[c].isna().all()]
    if empty_cols:
        logger.info("Bronze: dropping %d completely empty column(s): %s", len(empty_cols), empty_cols)
        df = df.drop(columns=empty_cols)

    df = df.dropna(how="all").reset_index(drop=True)
    logger.info("Bronze: removed %d completely empty row(s)", rows_in - len(df))

    df = infer_types(df)
    logger.info("Bronze finished: %d rows x %d columns", *df.shape)
    return df
