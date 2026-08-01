"""
core/profiler.py
----------------
Deterministic dataset profiling. No LLM involved.

Produces the schema dictionary that every other module depends on:

    {"sales": {"revenue": {"dtype": "numeric", "min": 0, ...}, ...}}

dtype is always one of: numeric, date, bool, categorical, text
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd

import config
from core.ingest import load_table

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------
# semantic typing
# --------------------------------------------------------------------------

def infer_dtype(series: pd.Series) -> str:
    non_null = series.dropna()
    if non_null.empty:
        return "text"

    if pd.api.types.is_bool_dtype(series):
        return "bool"
    if pd.api.types.is_datetime64_any_dtype(series):
        return "date"
    if pd.api.types.is_numeric_dtype(series):
        # integer columns with 2 distinct values are really flags
        if non_null.nunique() == 2 and set(non_null.unique()) <= {0, 1}:
            return "bool"
        return "numeric"

    # object column: could be a date string, a number stored as text,
    # a category, or free text
    sample = non_null.astype(str).head(500)

    parsed = pd.to_datetime(sample, errors="coerce", format="mixed")
    if parsed.notna().mean() > 0.9:
        return "date"

    numeric = pd.to_numeric(sample.str.replace(",", "", regex=False), errors="coerce")
    if numeric.notna().mean() > 0.9:
        return "numeric"

    nunique = non_null.nunique()
    ratio = nunique / max(len(non_null), 1)
    if nunique <= config.CATEGORICAL_MAX_UNIQUE or ratio < config.CATEGORICAL_MAX_RATIO:
        return "categorical"
    return "text"


def suggest_role(col: str, dtype: str, nunique: int, rows: int) -> str:
    """dimension, measure, identifier, or timestamp."""
    lowered = col.lower()
    if dtype == "date":
        return "timestamp"
    if lowered.endswith("_id") or lowered in {"id", "uuid", "key"} or nunique == rows:
        return "identifier"
    if dtype == "numeric":
        return "measure"
    return "dimension"


# --------------------------------------------------------------------------
# column profile
# --------------------------------------------------------------------------

def profile_column(series: pd.Series, name: str, rows: int) -> Dict[str, Any]:
    dtype = infer_dtype(series)
    non_null = series.dropna()
    nunique = int(non_null.nunique()) if not non_null.empty else 0

    info: Dict[str, Any] = {
        "dtype": dtype,
        "role": suggest_role(name, dtype, nunique, rows),
        "nulls": int(series.isna().sum()),
        "null_pct": round(float(series.isna().mean() * 100), 2),
        "nunique": nunique,
    }

    if non_null.empty:
        return info

    if dtype == "numeric":
        numeric = pd.to_numeric(
            non_null.astype(str).str.replace(",", "", regex=False)
            if non_null.dtype == object else non_null,
            errors="coerce",
        ).dropna()
        if not numeric.empty:
            q1, q3 = numeric.quantile(0.25), numeric.quantile(0.75)
            iqr = q3 - q1
            outliers = numeric[(numeric < q1 - 1.5 * iqr) | (numeric > q3 + 1.5 * iqr)]
            info.update({
                "min": _num(numeric.min()),
                "max": _num(numeric.max()),
                "mean": _num(numeric.mean()),
                "median": _num(numeric.median()),
                "std": _num(numeric.std()),
                "zeros": int((numeric == 0).sum()),
                "negatives": int((numeric < 0).sum()),
                "outlier_count": int(len(outliers)),
            })

    elif dtype == "date":
        dates = pd.to_datetime(non_null, errors="coerce", format="mixed").dropna()
        if not dates.empty:
            info.update({
                "min": str(dates.min().date()),
                "max": str(dates.max().date()),
                "span_days": int((dates.max() - dates.min()).days),
            })

    else:
        counts = non_null.astype(str).value_counts().head(config.TOP_VALUES_COUNT)
        info["top_values"] = [str(v) for v in counts.index.tolist()]
        info["top_counts"] = [int(v) for v in counts.values.tolist()]
        lengths = non_null.astype(str).str.len()
        info["avg_length"] = round(float(lengths.mean()), 1)

    return info


def _num(v: Any) -> Any:
    if v is None or (isinstance(v, float) and (np.isnan(v) or np.isinf(v))):
        return None
    return round(float(v), 4)


# --------------------------------------------------------------------------
# quality
# --------------------------------------------------------------------------

def quality_issues(table: str, cols: Dict[str, Dict[str, Any]],
                   rows: int, dup_rows: int) -> List[Dict[str, str]]:
    issues: List[Dict[str, str]] = []

    if dup_rows:
        issues.append({
            "severity": "medium", "table": table, "column": None,
            "issue": f"{dup_rows} duplicate rows ({dup_rows / max(rows,1):.1%} of the table).",
        })

    for col, info in cols.items():
        if info["null_pct"] > 40:
            issues.append({
                "severity": "high", "table": table, "column": col,
                "issue": f"{info['null_pct']}% of values are missing.",
            })
        elif info["null_pct"] > 10:
            issues.append({
                "severity": "low", "table": table, "column": col,
                "issue": f"{info['null_pct']}% of values are missing.",
            })

        if info["nunique"] == 1 and rows > 1:
            issues.append({
                "severity": "low", "table": table, "column": col,
                "issue": "Every row holds the same value, so it cannot explain anything.",
            })

        if info.get("outlier_count", 0) > 0:
            pct = info["outlier_count"] / max(rows, 1)
            if pct > 0.05:
                issues.append({
                    "severity": "medium", "table": table, "column": col,
                    "issue": f"{info['outlier_count']} values sit far outside the normal range.",
                })

        if info.get("negatives", 0) and any(
            k in col.lower() for k in ("amount", "price", "revenue", "sales", "qty", "quantity", "count")
        ):
            issues.append({
                "severity": "medium", "table": table, "column": col,
                "issue": f"{info['negatives']} negative values in a column that should not go below zero.",
            })

    return issues


def quality_score(rows: int, cols: Dict[str, Dict[str, Any]], dup_rows: int) -> int:
    if not cols:
        return 0
    avg_null = sum(c["null_pct"] for c in cols.values()) / len(cols)
    dup_pct = (dup_rows / max(rows, 1)) * 100
    constants = sum(1 for c in cols.values() if c["nunique"] <= 1)
    score = 100 - avg_null * 0.8 - dup_pct * 0.5 - constants * 3
    return max(0, min(100, int(round(score))))


# --------------------------------------------------------------------------
# relationships
# --------------------------------------------------------------------------

def detect_relations(frames: Dict[str, pd.DataFrame],
                     schema: Dict[str, Dict[str, Dict[str, Any]]],
                     sample: int = 5000) -> List[Dict[str, Any]]:
    """
    Find join candidates by comparing value overlap between columns
    across tables. Name similarity alone is not enough.
    """
    relations: List[Dict[str, Any]] = []
    tables = list(frames.keys())

    for i, left in enumerate(tables):
        for right in tables[i + 1:]:
            for lc, linfo in schema[left].items():
                if linfo["dtype"] not in {"categorical", "numeric", "text"}:
                    continue
                if linfo["nunique"] < 2:
                    continue
                lvals = set(frames[left][lc].dropna().astype(str).head(sample))
                if not lvals:
                    continue

                for rc, rinfo in schema[right].items():
                    if rinfo["dtype"] != linfo["dtype"]:
                        continue
                    rvals = set(frames[right][rc].dropna().astype(str).head(sample))
                    if not rvals:
                        continue

                    overlap = len(lvals & rvals) / min(len(lvals), len(rvals))
                    if overlap < 0.6:
                        continue

                    name_match = lc == rc or lc.endswith(rc) or rc.endswith(lc)
                    confidence = overlap * (1.0 if name_match else 0.75)
                    if confidence < 0.6:
                        continue

                    l_unique = linfo["nunique"] == len(frames[left])
                    r_unique = rinfo["nunique"] == len(frames[right])
                    if l_unique and not r_unique:
                        card = "one_to_many"
                    elif r_unique and not l_unique:
                        card = "many_to_one"
                    elif l_unique and r_unique:
                        card = "one_to_one"
                    else:
                        card = "many_to_many"

                    relations.append({
                        "left_table": left, "left_col": lc,
                        "right_table": right, "right_col": rc,
                        "overlap": round(overlap, 3),
                        "confidence": round(confidence, 3),
                        "cardinality": card,
                    })

    relations.sort(key=lambda r: r["confidence"], reverse=True)
    return relations[:20]


# --------------------------------------------------------------------------
# main entry point
# --------------------------------------------------------------------------

def profile_database(db_path: Path, manifest: Dict[str, Any]) -> Dict[str, Any]:
    """
    Profile every table listed in the ingest manifest.

    Returns:
      {
        "schema":    {table: {col: {...}}},
        "tables":    {table: {rows, columns, duplicate_rows, quality_score}},
        "relations": [...],
        "issues":    [...],
      }
    """
    schema: Dict[str, Dict[str, Dict[str, Any]]] = {}
    tables_meta: Dict[str, Any] = {}
    issues: List[Dict[str, str]] = []
    frames: Dict[str, pd.DataFrame] = {}

    for table, tinfo in manifest["tables"].items():
        df = load_table(db_path, table, limit=config.PROFILE_SAMPLE_ROWS)
        frames[table] = df
        rows = len(df)
        dup_rows = int(df.duplicated().sum())

        cols = {c: profile_column(df[c], c, rows) for c in df.columns}

        # carry the user's original column names through
        originals = tinfo.get("original_names", {})
        for c in cols:
            if originals.get(c) and originals[c] != c:
                cols[c]["original_name"] = originals[c]

        schema[table] = cols
        tables_meta[table] = {
            "rows": int(tinfo.get("rows", rows)),
            "sampled_rows": rows,
            "column_count": len(cols),
            "duplicate_rows": dup_rows,
            "source_file": tinfo.get("source_file"),
            "quality_score": quality_score(rows, cols, dup_rows),
            "measures": [c for c, i in cols.items() if i["role"] == "measure"],
            "dimensions": [c for c, i in cols.items() if i["role"] == "dimension"],
            "dates": [c for c, i in cols.items() if i["role"] == "timestamp"],
        }
        issues.extend(quality_issues(table, cols, rows, dup_rows))

    relations = detect_relations(frames, schema) if len(frames) > 1 else []

    log.info("profiled %d tables, %d issues, %d relations",
             len(schema), len(issues), len(relations))

    return {
        "schema": schema,
        "tables": tables_meta,
        "relations": relations,
        "issues": sorted(
            issues,
            key=lambda i: {"high": 0, "medium": 1, "low": 2}[i["severity"]],
        ),
    }