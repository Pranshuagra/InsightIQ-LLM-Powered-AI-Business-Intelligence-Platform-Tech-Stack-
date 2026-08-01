"""
translate/to_pandas.py
----------------------
AnalysisSpec -> runnable pandas code, as a string.

The code is written to be read by a human, not just executed. It is never
run by the app; it is shown so the user can paste it into a notebook.
"""

from __future__ import annotations

from typing import Any, Dict, List

from core.spec import AnalysisSpec, Filter

AGG_PANDAS = {
    "sum": "sum", "avg": "mean", "count": "count",
    "count_distinct": "nunique", "min": "min", "max": "max",
    "median": "median", "stddev": "std",
}

GRAIN_PANDAS = {
    "day": '.dt.date.astype(str)',
    "week": '.dt.to_period("W").astype(str)',
    "month": '.dt.to_period("M").astype(str)',
    "quarter": '.dt.to_period("Q").astype(str)',
    "year": '.dt.year.astype(str)',
}


def _col(ref: str) -> str:
    return ref.split(".")[-1]


def _val(v: Any) -> str:
    if isinstance(v, str):
        escaped = v.replace('"', '\\"')
        return f'"{escaped}"'
    if v is None:
        return "None"
    return repr(v)


def _filter_line(f: Filter) -> str:
    c = f'df["{_col(f.col)}"]'
    if f.op == "is_null":
        return f"{c}.isna()"
    if f.op == "not_null":
        return f"{c}.notna()"
    if f.op == "between":
        lo, hi = f.val
        return f"{c}.between({_val(lo)}, {_val(hi)})"
    if f.op == "in":
        return f"{c}.isin([{', '.join(_val(v) for v in f.val)}])"
    if f.op == "not_in":
        return f"~{c}.isin([{', '.join(_val(v) for v in f.val)}])"
    if f.op == "contains":
        return f'{c}.astype(str).str.contains({_val(f.val)}, case=False, na=False)'
    if f.op == "starts_with":
        return f'{c}.astype(str).str.startswith({_val(f.val)}, na=False)'
    if f.op == "!=":
        return f"{c} != {_val(f.val)}"
    if f.op == "=":
        return f"{c} == {_val(f.val)}"
    return f"{c} {f.op} {_val(f.val)}"


def translate(spec: AnalysisSpec, source_hint: str | None = None,
              name_map: Dict[str, str] | None = None) -> Dict[str, Any]:
    """
    name_map maps the cleaned column names back to what is actually in the
    file, for example {"revenue_inr": "Revenue (INR)"}. Without it the code
    would reference names that only exist inside InsightIQ.
    """
    lines: List[str] = ["import pandas as pd", ""]
    source = source_hint or f"{spec.table}.csv"
    reader = "read_excel" if str(source).lower().endswith((".xlsx", ".xls")) \
        else "read_csv"
    lines.append(f'df = pd.{reader}("{source}")')

    # rename only the columns this analysis touches
    if name_map:
        used = {_col(c) for c in spec.referenced_columns()}
        renames = {orig: clean for clean, orig in name_map.items()
                   if clean in used and orig != clean}
        if renames:
            lines.append("")
            lines.append("# use the same column names InsightIQ used")
            lines.append("df = df.rename(columns={")
            for orig, clean in renames.items():
                lines.append(f'    "{orig}": "{clean}",')
            lines.append("})")

    if spec.joins:
        lines.append("")
        for j in spec.joins:
            lines.append(f'{j.table} = pd.read_csv("{j.table}.csv")')
            lines.append(
                f'df = df.merge({j.table}, how="{j.how}", '
                f'left_on="{_col(j.left_on)}", right_on="{_col(j.right_on)}")'
            )

    if spec.filters:
        lines.append("")
        lines.append("# filters")
        for f in spec.filters:
            lines.append(f"df = df[{_filter_line(f)}]")

    group_keys: List[str] = []

    if spec.time_grain and spec.date_col:
        date_col = _col(spec.date_col)
        alias = spec.grain_alias
        lines.append("")
        lines.append("# bucket the dates")
        lines.append(f'df["{date_col}"] = pd.to_datetime(df["{date_col}"], errors="coerce")')
        lines.append(f'df["{alias}"] = df["{date_col}"]{GRAIN_PANDAS[spec.time_grain]}')
        group_keys.append(alias)

    group_keys += [_col(d.col) for d in spec.dimensions]

    lines.append("")

    if not spec.measures:
        cols = group_keys or ["*"]
        if group_keys:
            lines.append(f"result = df[{group_keys!r}]")
        else:
            lines.append("result = df")
        if spec.limit:
            lines.append(f"result = result.head({spec.limit})")

    elif group_keys:
        aggs = ", ".join(
            f'{m.alias}=("{"".join(_col(m.col)) if m.col != "*" else group_keys[0]}", '
            f'"{AGG_PANDAS[m.agg]}")'
            for m in spec.measures
        )
        keys = group_keys[0] if len(group_keys) == 1 else group_keys
        lines.append("result = (")
        lines.append(f"    df.groupby({keys!r}, dropna=False)")
        lines.append(f"      .agg({aggs})")
        lines.append("      .reset_index()")
        if spec.order:
            asc = "True" if spec.order.dir == "asc" else "False"
            lines.append(f'      .sort_values("{spec.order.by}", ascending={asc})')
        elif spec.time_grain:
            lines.append(f'      .sort_values("{group_keys[0]}")')
        else:
            lines.append(f'      .sort_values("{spec.measures[0].alias}", ascending=False)')
        if spec.limit:
            lines.append(f"      .head({spec.limit})")
        lines.append(")")

    else:
        parts = []
        for m in spec.measures:
            if m.col == "*":
                parts.append(f'"{m.alias}": len(df)')
            else:
                parts.append(f'"{m.alias}": df["{_col(m.col)}"].{AGG_PANDAS[m.agg]}()')
        lines.append("result = pd.DataFrame([{")
        for p in parts:
            lines.append(f"    {p},")
        lines.append("}])")

    lines.append("")
    lines.append("print(result)")

    notes = []
    if spec.joins:
        notes.append("Adjust the file names if your tables live somewhere else.")
    if any(m.agg == "count_distinct" for m in spec.measures):
        notes.append("nunique ignores nulls, the same way COUNT(DISTINCT ...) does in SQL.")
    if spec.time_grain == "week":
        notes.append("Pandas weeks run Monday to Sunday, matching the SQL version.")

    return {"language": "python", "code": "\n".join(lines), "notes": notes}