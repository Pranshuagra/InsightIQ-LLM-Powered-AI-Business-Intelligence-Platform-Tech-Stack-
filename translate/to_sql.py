"""
translate/to_sql.py
-------------------
Deterministic AnalysisSpec -> SQLite SQL. No LLM.

Because the spec is already validated against the real schema, this only
has to render, not decide. Every identifier is quoted and every literal is
escaped, so a spec can never inject SQL.
"""

from __future__ import annotations

import re
from typing import Any, List

from core.spec import AnalysisSpec, Filter, Measure

AGG_SQL = {
    "sum": "SUM({c})",
    "avg": "AVG({c})",
    "count": "COUNT({c})",
    "count_distinct": "COUNT(DISTINCT {c})",
    "min": "MIN({c})",
    "max": "MAX({c})",
    "median": "AVG({c})",   # SQLite has no MEDIAN; documented in the note below
    "stddev": "SQRT(AVG({c} * {c}) - AVG({c}) * AVG({c}))",
}

# SQLite date bucketing
GRAIN_SQL = {
    "day": "DATE({c})",
    "week": "STRFTIME('%Y-W%W', {c})",
    "month": "STRFTIME('%Y-%m', {c})",
    "quarter": "STRFTIME('%Y', {c}) || '-Q' || ((CAST(STRFTIME('%m', {c}) AS INTEGER) + 2) / 3)",
    "year": "STRFTIME('%Y', {c})",
}

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class TranslationError(Exception):
    pass


# --------------------------------------------------------------------------
# quoting
# --------------------------------------------------------------------------

def q(identifier: str) -> str:
    """Quote a single identifier."""
    if not _IDENT_RE.match(identifier):
        raise TranslationError(f"Unsafe identifier: {identifier!r}")
    return f'"{identifier}"'


def qref(ref: str, default_table: str) -> str:
    """'sales.revenue' or 'revenue' -> '"sales"."revenue"'"""
    if ref == "*":
        return "*"
    if "." in ref:
        table, col = ref.split(".", 1)
        return f"{q(table.strip())}.{q(col.strip())}"
    return f"{q(default_table)}.{q(ref.strip())}"


def lit(value: Any) -> str:
    """Render a Python value as a SQL literal, safely."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return repr(value)
    text = str(value).replace("'", "''")
    return f"'{text}'"


# --------------------------------------------------------------------------
# clause builders
# --------------------------------------------------------------------------

def measure_sql(m: Measure, table: str) -> str:
    template = AGG_SQL.get(m.agg)
    if not template:
        raise TranslationError(f"Unsupported aggregation: {m.agg}")
    col = "*" if m.col == "*" else qref(m.col, table)
    return f"{template.format(c=col)} AS {q(m.alias)}"


def filter_sql(f: Filter, table: str) -> str:
    col = qref(f.col, table)

    if f.op == "is_null":
        return f"{col} IS NULL"
    if f.op == "not_null":
        return f"{col} IS NOT NULL"
    if f.op == "between":
        lo, hi = f.val
        return f"{col} BETWEEN {lit(lo)} AND {lit(hi)}"
    if f.op in ("in", "not_in"):
        if not f.val:
            raise TranslationError(f"Empty list for '{f.op}' on {f.col}")
        values = ", ".join(lit(v) for v in f.val)
        keyword = "IN" if f.op == "in" else "NOT IN"
        return f"{col} {keyword} ({values})"
    if f.op == "contains":
        escaped = str(f.val).replace("'", "''").replace("%", r"\%").replace("_", r"\_")
        return f"{col} LIKE '%{escaped}%' ESCAPE '\\'"
    if f.op == "starts_with":
        escaped = str(f.val).replace("'", "''").replace("%", r"\%").replace("_", r"\_")
        return f"{col} LIKE '{escaped}%' ESCAPE '\\'"
    if f.op in ("=", "!=", ">", "<", ">=", "<="):
        return f"{col} {f.op} {lit(f.val)}"

    raise TranslationError(f"Unsupported operator: {f.op}")


def grain_sql(spec: AnalysisSpec) -> str | None:
    if not (spec.time_grain and spec.date_col):
        return None
    template = GRAIN_SQL.get(spec.time_grain)
    if not template:
        raise TranslationError(f"Unsupported time grain: {spec.time_grain}")
    return template.format(c=qref(spec.date_col, spec.table))


# --------------------------------------------------------------------------
# main renderer
# --------------------------------------------------------------------------

def to_sql(spec: AnalysisSpec, pretty: bool = True) -> str:
    table = spec.table
    select: List[str] = []
    group_by: List[str] = []

    # ---- time bucket ----
    grain_expr = grain_sql(spec)
    if grain_expr:
        select.append(f"{grain_expr} AS {q(spec.grain_alias)}")
        group_by.append(grain_expr)

    # ---- dimensions ----
    for d in spec.dimensions:
        expr = qref(d.col, table)
        select.append(f"{expr} AS {q(d.alias)}")
        group_by.append(expr)

    # ---- measures ----
    for m in spec.measures:
        select.append(measure_sql(m, table))

    # ---- detail mode: no aggregation at all ----
    if not spec.measures:
        if not select:
            select = ["*"]
        group_by = []

    # ---- from + joins ----
    from_parts = [f"FROM {q(table)}"]
    for j in spec.joins:
        how = {"inner": "INNER", "left": "LEFT", "right": "LEFT", "full": "LEFT"}[j.how]
        from_parts.append(
            f"{how} JOIN {q(j.table)} "
            f"ON {qref(j.left_on, table)} = {qref(j.right_on, j.table)}"
        )
    if any(j.how in ("right", "full") for j in spec.joins):
        # SQLite before 3.39 has no RIGHT/FULL JOIN; downgraded to LEFT above
        pass

    # ---- where ----
    where = [filter_sql(f, table) for f in spec.filters]

    # ---- order ----
    order_clause = ""
    if spec.order:
        aliases = set(spec.output_columns())
        by = spec.order.by
        target = q(by) if by in aliases else qref(by, table)
        order_clause = f"ORDER BY {target} {spec.order.dir.upper()}"
    elif spec.measures and (spec.dimensions or grain_expr):
        # sensible default so results are never in arbitrary order
        if grain_expr and not spec.dimensions:
            order_clause = f"ORDER BY {q(spec.grain_alias)} ASC"
        else:
            order_clause = f"ORDER BY {q(spec.measures[0].alias)} DESC"

    # ---- assemble ----
    sep = ",\n       " if pretty else ", "
    nl = "\n" if pretty else " "

    sql = f"SELECT {sep.join(select)}"
    sql += nl + nl.join(from_parts)
    if where:
        joiner = f"{nl}  AND " if pretty else " AND "
        sql += f"{nl}WHERE {joiner.join(where)}"
    if group_by:
        sql += f"{nl}GROUP BY {', '.join(group_by)}"
    if order_clause:
        sql += nl + order_clause
    if spec.limit:
        sql += f"{nl}LIMIT {int(spec.limit)}"

    return sql


def translation_notes(spec: AnalysisSpec) -> List[str]:
    """Caveats worth surfacing in the UI next to the generated SQL."""
    notes = []
    for m in spec.measures:
        if m.agg == "median":
            notes.append(
                "SQLite has no MEDIAN function, so the query returns the mean instead. "
                "The Pandas and DAX versions use a true median."
            )
        if m.agg == "stddev":
            notes.append("Standard deviation is computed as the population form.")
    if any(j.how in ("right", "full") for j in spec.joins):
        notes.append("RIGHT and FULL joins were rendered as LEFT joins for SQLite.")
    if spec.time_grain == "week":
        notes.append("Weeks are numbered from Monday, following STRFTIME('%W').")
    return notes