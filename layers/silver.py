"""
layers/silver.py - SILVER: cleaned, validated, enriched data + intermediate analytics.

What happens here:
  1. Exact duplicate rows are removed.
  2. Text is tidied (extra spaces, "Radio" vs "radio" spelled differently).
  3. Missing values are filled (numbers -> median, true/false -> most common, text -> "Unknown").
  4. Basic validation: outliers are FLAGGED (not deleted), plus warnings about odd columns.
  5. If the data has a date column, year / month / quarter / weekday columns are added.
  6. Two analytics documents are produced: a data profile and a quality report.

Everything is detected from the data, so it works for any CSV.
"""
import logging
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from layers.common import classify_columns

logger = logging.getLogger(__name__)


@dataclass
class SilverResult:
    dataframe: pd.DataFrame
    analytics: list = field(default_factory=list)   # [(doc_type, key, payload), ...]
    meta: dict = field(default_factory=dict)        # passed on to Gold


def _unify_case_variants(s: pd.Series) -> pd.Series:
    """'radio', 'Radio', 'RADIO' -> whichever spelling is most common."""
    lowered = s.str.lower()
    best = s.groupby(lowered).agg(lambda x: x.value_counts().idxmax())
    return lowered.map(best).where(s.notna(), np.nan)


def _fill_missing(df: pd.DataFrame, kinds: dict) -> dict:
    filled = {}
    for col in df.columns:
        missing = int(df[col].isna().sum())
        if not missing:
            continue
        s = df[col]
        if col in kinds["numeric"] or col in kinds["id_like"]:
            median = s.median()
            if pd.api.types.is_integer_dtype(s):
                value = int(round(median))
                df[col] = s.fillna(value).astype("int64")
            else:
                value = float(median)
                df[col] = s.fillna(value)
            strategy = "median"
        elif col in kinds["boolean"]:
            value = bool(s.mode().iloc[0])
            df[col] = s.fillna(value).astype(bool)
            strategy = "most_common"
        elif col in kinds["datetime"]:
            filled[col] = {"missing": missing, "strategy": "left_empty (dates are not guessed)"}
            continue
        else:
            value, strategy = "Unknown", "constant"
            df[col] = s.fillna(value)
        filled[col] = {"missing": missing, "strategy": strategy, "value": value}
    return filled


def _add_date_parts(df: pd.DataFrame, kinds: dict):
    if not kinds["datetime"]:
        return None, []
    primary = max(kinds["datetime"], key=lambda c: df[c].notna().sum())
    d = df[primary]
    new_cols = {
        f"{primary}_year": d.dt.year.astype("Int64"),
        f"{primary}_month": d.dt.month.astype("Int64"),
        f"{primary}_quarter": d.dt.quarter.astype("Int64"),
        f"{primary}_day_of_week": d.dt.day_name(),
        f"{primary}_is_weekend": d.dt.dayofweek.ge(5),
    }
    for name, values in new_cols.items():
        df[name] = values
    return primary, list(new_cols)


def _flag_outliers(df: pd.DataFrame, numeric_cols: list):
    """IQR rule: a value is unusual if it is far outside the middle 50% of the data."""
    summary = {}
    any_outlier = pd.Series(False, index=df.index)
    for col in numeric_cols:
        s = df[col].astype(float)
        q1, q3 = s.quantile([0.25, 0.75])
        iqr = q3 - q1
        if iqr == 0:
            continue
        low, high = q1 - 1.5 * iqr, q3 + 1.5 * iqr
        mask = (s < low) | (s > high)
        if mask.any():
            summary[col] = {
                "lower_bound": low, "upper_bound": high,
                "outlier_count": int(mask.sum()),
                "outlier_pct": round(100 * mask.mean(), 2),
            }
        any_outlier |= mask
    return any_outlier, summary


def _profile(df: pd.DataFrame, kinds: dict, date_col) -> dict:
    profile = {
        "row_count": len(df),
        "column_count": df.shape[1],
        "columns": [
            {"name": c, "dtype": str(df[c].dtype), "unique_values": int(df[c].nunique())}
            for c in df.columns
        ],
        "column_kinds": {k: v for k, v in kinds.items() if v},
    }
    numeric = kinds["numeric"]
    if numeric:
        stats = {}
        for col in numeric:
            s = df[col].astype(float)
            stats[col] = {
                "mean": s.mean(), "std": s.std(), "min": s.min(),
                "p25": s.quantile(0.25), "median": s.median(),
                "p75": s.quantile(0.75), "max": s.max(), "skew": s.skew(),
            }
        profile["numeric_summary"] = stats
        if 2 <= len(numeric) <= 60:
            corr = df[numeric].astype(float).corr()
            pairs = [
                {"column_a": a, "column_b": b, "pearson": corr.loc[a, b]}
                for i, a in enumerate(numeric) for b in numeric[i + 1:]
                if pd.notna(corr.loc[a, b])
            ]
            profile["top_correlations"] = sorted(pairs, key=lambda p: -abs(p["pearson"]))[:10]
    profile["categorical_summary"] = {
        col: [
            {"value": str(v), "count": int(c), "pct": round(100 * c / len(df), 2)}
            for v, c in df[col].value_counts().head(10).items()
        ]
        for col in kinds["categorical"] + kinds["boolean"]
    }
    if date_col:
        d = df[date_col].dropna()
        profile["date_range"] = {
            "column": date_col, "min": d.min(), "max": d.max(),
            "span_days": int((d.max() - d.min()).days),
        }
    return profile


def run_silver(bronze_df: pd.DataFrame) -> SilverResult:
    """Entry point. Takes the Bronze DataFrame."""
    df = bronze_df.copy()
    quality = {"rows_in": len(df), "columns_in": df.shape[1]}

    # 1. duplicates
    duplicates = df.duplicated(keep="first")
    quality["duplicate_rows_removed"] = int(duplicates.sum())
    df = df.loc[~duplicates].reset_index(drop=True)

    # 2. tidy text
    kinds = classify_columns(df)
    for col in kinds["categorical"] + kinds["text"]:
        s = df[col].astype(object).str.replace(r"\s+", " ", regex=True).str.strip()
        df[col] = _unify_case_variants(s) if col in kinds["categorical"] else s

    # 3. missing values
    quality["missing_values_filled"] = _fill_missing(df, kinds)

    # 4. validation
    kinds = classify_columns(df)
    has_outlier, outliers = _flag_outliers(df, kinds["numeric"])
    df["has_outlier"] = has_outlier
    warnings = []
    for col, info in quality["missing_values_filled"].items():
        if info["missing"] / quality["rows_in"] > 0.5:
            warnings.append(f"'{col}' was more than 50% missing before filling")
    for col in df.columns:
        if df[col].nunique() <= 1:
            warnings.append(f"'{col}' has only one distinct value")
    for col in kinds["numeric"]:
        negatives = int((df[col] < 0).sum())
        if negatives:
            warnings.append(f"'{col}' has {negatives} negative value(s)")
    quality["outliers_flagged"] = outliers
    quality["rows_with_any_outlier"] = int(has_outlier.sum())
    quality["warnings"] = warnings

    # 5. date parts
    date_col, date_parts = _add_date_parts(df, kinds)

    quality["rows_out"] = len(df)
    quality["columns_out"] = df.shape[1]

    analytics = [
        ("profile", "profile", _profile(df, kinds, date_col)),
        ("quality_report", "quality_report", quality),
    ]
    meta = {"date_col": date_col, "derived_cols": date_parts + ["has_outlier"]}
    logger.info(
        "Silver finished: %d rows x %d columns (%d duplicates removed, %d rows flagged as outliers)",
        len(df), df.shape[1], quality["duplicate_rows_removed"], quality["rows_with_any_outlier"],
    )
    return SilverResult(df, analytics, meta)
