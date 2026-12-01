"""
layers/gold.py - GOLD: advanced analytics, ready for reports and dashboards.

Gold looks at the cleaned Silver data and produces these document types:
  kpi_summary      - headline numbers for every numeric column
  group_breakdown  - one document per category (e.g. per product / region): totals, averages, lift vs overall
  trend_point      - one document per time period (month / week / day), with growth and anomaly flag
  trend_summary    - is the main metric going up, down or flat? best and worst periods
  seasonality      - average by calendar month and by day of week
  drivers          - what is most related to the main metric (correlations, regression, category effect)

The "main metric" (target) is picked automatically: a numeric column whose name looks like
demand / sales / revenue / ... otherwise the last numeric column. You can override it with
`python ingestion.py --target <column>`.
"""
import logging
from typing import Optional

import numpy as np
import pandas as pd

from layers.common import classify_columns

logger = logging.getLogger(__name__)

TARGET_HINTS = ("demand", "sales", "revenue", "profit", "amount", "quantity",
                "units", "orders", "total", "target", "cost", "value")
MAX_DIMENSIONS = 6
MAX_CATEGORIES = 50


def choose_target(numeric_cols: list, override: Optional[str] = None) -> Optional[str]:
    if override:
        if override in numeric_cols:
            return override
        logger.warning("Requested target '%s' is not a numeric column; choosing automatically", override)
    for hint in TARGET_HINTS:
        for col in numeric_cols:
            if hint in col:
                return col
    return numeric_cols[-1] if numeric_cols else None


# ----------------------------------------------------------------------- KPIs
def _kpi_summary(df, date_col, numeric_cols, target):
    metrics = {}
    for col in numeric_cols:
        s = df[col].astype(float)
        mean = s.mean()
        metrics[col] = {
            "sum": s.sum(), "mean": mean, "median": s.median(), "std": s.std(),
            "min": s.min(), "max": s.max(), "p90": s.quantile(0.9),
            "coefficient_of_variation": (s.std() / mean) if mean else None,
        }
    payload = {"row_count": len(df), "column_count": df.shape[1],
               "target": target, "metrics": metrics}
    if date_col:
        d = df[date_col].dropna()
        payload["date_range"] = {"column": date_col, "min": d.min(), "max": d.max()}
    if target:
        t = df[target].astype(float)
        z = (t - t.mean()) / t.std() if t.std() else t * 0
        payload["target_extreme_rows_z_gt_3"] = int((z.abs() > 3).sum())
    return [("kpi_summary", "kpi_summary", payload)]


# ------------------------------------------------------------ group breakdown
def _group_breakdowns(df, dimension_cols, numeric_cols, target):
    items = []
    others = [c for c in numeric_cols if c != target][:8]
    total_rows = len(df)
    overall_mean = df[target].mean() if target else None
    overall_sum = df[target].sum() if target else None

    for dim in dimension_cols:
        keys = df[dim].astype(str)
        if target:
            agg = df.groupby(keys)[target].agg(["count", "sum", "mean", "median", "std"])
            agg = agg.sort_values("mean", ascending=False)
            other_means = df.groupby(keys)[others].mean() if others else None
        else:
            agg = df.groupby(keys).size().rename("count").to_frame().sort_values("count", ascending=False)
            other_means = None

        for rank, (category, row) in enumerate(agg.iterrows(), start=1):
            payload = {
                "dimension": dim, "category": category, "rank": rank,
                "row_count": int(row["count"]),
                "share_of_rows_pct": 100 * row["count"] / total_rows,
            }
            if target:
                payload.update({
                    "target": target,
                    "target_sum": row["sum"], "target_mean": row["mean"],
                    "target_median": row["median"], "target_std": row["std"],
                    "share_of_target_total_pct": 100 * row["sum"] / overall_sum if overall_sum else None,
                    "lift_vs_overall_pct": 100 * (row["mean"] - overall_mean) / overall_mean if overall_mean else None,
                })
                if other_means is not None:
                    payload["other_metric_means"] = other_means.loc[category].to_dict()
            items.append(("group_breakdown", f"{dim}__{rank:03d}__{category}", payload))
    return items


# --------------------------------------------------------------------- trends
def _trends(df, date_col, target):
    d = df[[date_col, target]].dropna()
    if len(d) < 3:
        return []
    span_days = (d[date_col].max() - d[date_col].min()).days
    freq, label = ("M", "monthly") if span_days >= 365 else ("W", "weekly") if span_days >= 60 else ("D", "daily")
    grouped = d.groupby(d[date_col].dt.to_period(freq))[target].agg(["count", "sum", "mean"]).sort_index()
    if len(grouped) < 3:
        return []

    avg = grouped["mean"]
    growth = avg.pct_change() * 100
    rolling = avg.rolling(3, min_periods=1).mean()
    z = (avg - avg.mean()) / avg.std() if avg.std() else avg * 0

    items = []
    for period in grouped.index:
        items.append(("trend_point", str(period), {
            "period": str(period), "frequency": label, "target": target,
            "record_count": int(grouped.loc[period, "count"]),
            "total": grouped.loc[period, "sum"], "average": avg.loc[period],
            "growth_pct_vs_previous": growth.loc[period],
            "rolling_3_period_average": rolling.loc[period],
            "z_score": z.loc[period], "is_anomaly": bool(abs(z.loc[period]) > 2),
        }))

    x = np.arange(len(avg), dtype=float)
    slope, intercept = np.polyfit(x, avg.values.astype(float), 1)
    r2 = float(np.corrcoef(x, avg.values.astype(float))[0, 1] ** 2) if avg.std() else 0.0
    slope_pct = 100 * slope / avg.mean() if avg.mean() else 0.0
    direction = "no clear trend" if r2 < 0.1 else ("increasing" if slope > 0 else "decreasing")
    items.append(("trend_summary", "trend_summary", {
        "target": target, "frequency": label, "periods": len(avg),
        "trend_direction": direction, "slope_per_period": slope,
        "slope_pct_of_mean_per_period": slope_pct, "r_squared": r2,
        "first_period_average": avg.iloc[0], "last_period_average": avg.iloc[-1],
        "overall_change_pct": 100 * (avg.iloc[-1] - avg.iloc[0]) / avg.iloc[0] if avg.iloc[0] else None,
        "best_period": {"period": str(avg.idxmax()), "average": avg.max()},
        "worst_period": {"period": str(avg.idxmin()), "average": avg.min()},
        "volatility_std_of_growth_pct": growth.std(),
        "anomaly_periods": [str(p) for p in avg.index if abs(z.loc[p]) > 2],
    }))
    return items


def _seasonality(df, date_col, target):
    d = df[[date_col, target]].dropna()
    overall = d[target].mean()
    if d.empty or not overall:
        return []
    payload = {"target": target}
    by_month = d.groupby(d[date_col].dt.month)[target].mean()
    if by_month.size >= 2:
        payload["by_month_of_year"] = {
            str(m): {"average": v, "seasonal_index": v / overall} for m, v in by_month.items()}
        payload["peak_month"] = int(by_month.idxmax())
        payload["lowest_month"] = int(by_month.idxmin())
    by_day = d.groupby(d[date_col].dt.day_name())[target].mean()
    if by_day.size >= 2:
        payload["by_day_of_week"] = {
            k: {"average": v, "seasonal_index": v / overall} for k, v in by_day.items()}
        payload["peak_day"] = by_day.idxmax()
        payload["lowest_day"] = by_day.idxmin()
    return [("seasonality", "seasonality", payload)] if len(payload) > 1 else []


# -------------------------------------------------------------------- drivers
def _drivers(df, numeric_cols, dimension_cols, target):
    features = [c for c in numeric_cols if c != target and df[c].astype(float).std() > 0]
    payload = {"target": target}
    y = df[target].astype(float)

    if features:
        pearson = df[features].astype(float).corrwith(y)
        spearman = df[features].astype(float).rank().corrwith(y.rank())
        payload["numeric_correlations"] = sorted(
            [{"feature": f, "pearson": pearson[f], "spearman": spearman[f]} for f in features],
            key=lambda r: -abs(r["pearson"]) if pd.notna(r["pearson"]) else 0)

        # Simple linear regression on standardised numbers: coefficients are comparable.
        X = df[features].astype(float)
        X = (X - X.mean()) / X.std()
        if y.std() > 0 and len(df) > len(features) + 1:
            ys = (y - y.mean()) / y.std()
            coef, *_ = np.linalg.lstsq(np.c_[np.ones(len(X)), X.values], ys.values, rcond=None)
            predicted = np.c_[np.ones(len(X)), X.values] @ coef
            ss_res = float(((ys.values - predicted) ** 2).sum())
            ss_tot = float(((ys.values - ys.mean()) ** 2).sum())
            payload["linear_regression"] = {
                "r_squared": 1 - ss_res / ss_tot if ss_tot else None,
                "standardised_coefficients": sorted(
                    [{"feature": f, "coefficient": float(c)} for f, c in zip(features, coef[1:])],
                    key=lambda r: -abs(r["coefficient"])),
            }

    # How much of the target's variation does each category column explain? (eta squared)
    effects = []
    ss_total = float(((y - y.mean()) ** 2).sum())
    for dim in dimension_cols:
        if ss_total == 0:
            break
        groups = df.groupby(df[dim].astype(str))[target]
        ss_between = float((groups.count() * (groups.mean() - y.mean()) ** 2).sum())
        effects.append({"dimension": dim, "variance_explained": ss_between / ss_total})
    if effects:
        payload["category_effects"] = sorted(effects, key=lambda r: -r["variance_explained"])

    return [("drivers", "drivers", payload)] if len(payload) > 1 else []


# ---------------------------------------------------------------- entry point
def run_gold(df: pd.DataFrame, meta: dict, target_override: Optional[str] = None) -> list:
    """Returns [(doc_type, key, payload), ...]. Takes the Silver DataFrame and its meta."""
    kinds = classify_columns(df, exclude=set(meta.get("derived_cols", [])))
    numeric_cols = kinds["numeric"]
    date_col = meta.get("date_col")
    target = choose_target(numeric_cols, target_override)
    logger.info("Gold: main metric = %s | date column = %s", target, date_col)

    dimensions = [c for c in kinds["categorical"] + kinds["boolean"]
                  if 2 <= df[c].nunique() <= MAX_CATEGORIES]
    dimensions = sorted(dimensions, key=lambda c: df[c].nunique())[:MAX_DIMENSIONS]

    items = _kpi_summary(df, date_col, numeric_cols, target)
    items += _group_breakdowns(df, dimensions, numeric_cols, target)
    if target and date_col:
        items += _trends(df, date_col, target)
        items += _seasonality(df, date_col, target)
    if target:
        items += _drivers(df, numeric_cols, dimensions, target)
    elif not numeric_cols:
        logger.warning("Gold: no numeric columns found, only counts per category were produced")

    logger.info("Gold finished: %d analytics documents", len(items))
    return items
