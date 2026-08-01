"""
core/ingest.py
--------------
Load one or many files into a single session SQLite database.

Each file (or Excel sheet) becomes one table. Column names are normalised
to safe SQL identifiers, and the original names are kept so the UI can
still show what the user uploaded.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd

log = logging.getLogger(__name__)

RESERVED = {
    "select", "from", "where", "group", "order", "by", "table", "index",
    "join", "on", "as", "and", "or", "not", "null", "limit", "having",
}


class IngestError(Exception):
    pass


# --------------------------------------------------------------------------
# name cleaning
# --------------------------------------------------------------------------

def clean_identifier(name: str, fallback: str = "col") -> str:
    """'Total Revenue (INR)' -> 'total_revenue_inr'"""
    s = str(name).strip().lower()
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\s+", "_", s.strip())
    s = re.sub(r"_+", "_", s).strip("_")
    if not s:
        s = fallback
    if s[0].isdigit():
        s = f"c_{s}"
    if s in RESERVED:
        s = f"{s}_col"
    return s[:60]


def dedupe(names: List[str]) -> List[str]:
    seen: Dict[str, int] = {}
    out = []
    for n in names:
        if n in seen:
            seen[n] += 1
            out.append(f"{n}_{seen[n]}")
        else:
            seen[n] = 0
            out.append(n)
    return out


# --------------------------------------------------------------------------
# file readers
# --------------------------------------------------------------------------

def _read_csv(path: Path, sep: str = ",") -> pd.DataFrame:
    for enc in ("utf-8", "utf-8-sig", "latin-1"):
        try:
            return pd.read_csv(path, sep=sep, encoding=enc,
                               low_memory=False, on_bad_lines="warn")
        except UnicodeDecodeError:
            continue
    raise IngestError(f"Could not decode {path.name}. Save it as UTF-8 and retry.")


def read_file(path: Path) -> Dict[str, pd.DataFrame]:
    """Returns {suggested_table_name: dataframe}. Excel gives one per sheet."""
    ext = path.suffix.lower()
    stem = clean_identifier(path.stem, "dataset")

    if ext == ".csv":
        return {stem: _read_csv(path)}
    if ext == ".tsv":
        return {stem: _read_csv(path, sep="\t")}
    if ext == ".json":
        df = pd.read_json(path)
        return {stem: df}
    if ext in (".xlsx", ".xls"):
        sheets = pd.read_excel(path, sheet_name=None)
        if len(sheets) == 1:
            return {stem: list(sheets.values())[0]}
        return {
            clean_identifier(f"{stem}_{name}", stem): df
            for name, df in sheets.items()
            if not df.empty
        }
    raise IngestError(f"Unsupported file type: {ext}")


# --------------------------------------------------------------------------
# dataframe preparation
# --------------------------------------------------------------------------

def prepare(df: pd.DataFrame) -> tuple[pd.DataFrame, Dict[str, str]]:
    """Clean column names and try to parse dates. Returns (df, name_map)."""
    if df.empty:
        raise IngestError("File contains no rows.")

    df = df.copy()
    df = df.dropna(axis=1, how="all")
    df.columns = [str(c) for c in df.columns]

    original = list(df.columns)
    cleaned = dedupe([clean_identifier(c, f"col_{i}") for i, c in enumerate(original)])
    name_map = dict(zip(cleaned, original))
    df.columns = cleaned

    # attempt date parsing on object columns that look like dates
    for col in df.columns:
        if df[col].dtype != object:
            continue
        sample = df[col].dropna().astype(str).head(200)
        if sample.empty:
            continue
        looks_like_date = sample.str.match(
            r"^\s*\d{4}[-/]\d{1,2}[-/]\d{1,2}|^\s*\d{1,2}[-/]\d{1,2}[-/]\d{2,4}"
        ).mean()
        if looks_like_date > 0.8:
            parsed = pd.to_datetime(df[col], errors="coerce", format="mixed")
            if parsed.notna().mean() > 0.8:
                df[col] = parsed
                log.info("parsed %s as datetime", col)

    return df, name_map


def _sqlite_safe(df: pd.DataFrame) -> pd.DataFrame:
    """Convert types SQLite cannot store."""
    out = df.copy()
    for col in out.columns:
        dt = out[col].dtype
        if pd.api.types.is_datetime64_any_dtype(dt):
            out[col] = out[col].dt.strftime("%Y-%m-%d %H:%M:%S")
        elif pd.api.types.is_bool_dtype(dt):
            out[col] = out[col].astype("Int64")
        elif dt == object:
            out[col] = out[col].apply(
                lambda v: v if v is None or isinstance(v, (str, int, float)) else str(v)
            )
    return out


# --------------------------------------------------------------------------
# main entry point
# --------------------------------------------------------------------------

def ingest_files(paths: List[Path], db_path: Path) -> Dict[str, Any]:
    """
    Load every file into db_path. Returns a manifest describing what landed.
    """
    if not paths:
        raise IngestError("No files provided.")

    db_path.parent.mkdir(parents=True, exist_ok=True)
    manifest: Dict[str, Any] = {"tables": {}, "warnings": []}

    conn = sqlite3.connect(db_path)
    try:
        for path in paths:
            try:
                frames = read_file(Path(path))
            except Exception as exc:
                manifest["warnings"].append(f"{Path(path).name}: {exc}")
                log.warning("skipping %s: %s", path, exc)
                continue

            for table, df in frames.items():
                try:
                    df, name_map = prepare(df)
                except IngestError as exc:
                    manifest["warnings"].append(f"{table}: {exc}")
                    continue

                # keep table names unique within the session
                base, n = table, 1
                while base in manifest["tables"]:
                    n += 1
                    base = f"{table}_{n}"

                _sqlite_safe(df).to_sql(base, conn, index=False, if_exists="replace")

                manifest["tables"][base] = {
                    "source_file": Path(path).name,
                    "rows": int(len(df)),
                    "columns": list(df.columns),
                    "original_names": name_map,
                }
                log.info("ingested %s: %d rows, %d cols", base, len(df), len(df.columns))

        conn.commit()
    finally:
        conn.close()

    if not manifest["tables"]:
        raise IngestError(
            "No usable tables found. " + " ".join(manifest["warnings"])
        )

    return manifest


def load_table(db_path: Path, table: str, limit: int | None = None) -> pd.DataFrame:
    """Read a table back out, used by the profiler."""
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", table):
        raise IngestError(f"Invalid table name: {table!r}")
    conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    try:
        sql = f'SELECT * FROM "{table}"'
        if limit:
            sql += f" LIMIT {int(limit)}"
        return pd.read_sql_query(sql, conn)
    finally:
        conn.close()