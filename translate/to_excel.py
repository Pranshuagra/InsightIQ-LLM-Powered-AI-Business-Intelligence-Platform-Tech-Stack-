"""
translate/to_excel.py
---------------------
AnalysisSpec -> Excel formula and PivotTable instructions, plus the
Tableau equivalent.

Excel has no grouping in a formula. Anything with a dimension becomes a
PivotTable, so this returns both a formula for the filtered total and the
steps to build the pivot.
"""

from __future__ import annotations

from typing import Any, Dict, List

from core.spec import AnalysisSpec, Filter

AGG_EXCEL = {
    "sum": ("SUM", "SUMIFS"),
    "avg": ("AVERAGE", "AVERAGEIFS"),
    "count": ("COUNTA", "COUNTIFS"),
    "count_distinct": ("SUMPRODUCT", None),
    "min": ("MIN", "MINIFS"),
    "max": ("MAX", "MAXIFS"),
    "median": ("MEDIAN", None),
    "stddev": ("STDEV.P", None),
}

AGG_PIVOT = {
    "sum": "Sum", "avg": "Average", "count": "Count",
    "count_distinct": "Distinct Count", "min": "Min", "max": "Max",
    "median": "not available in a pivot, use a formula",
    "stddev": "StdDevp",
}

AGG_TABLEAU = {
    "sum": "SUM", "avg": "AVG", "count": "COUNT",
    "count_distinct": "COUNTD", "min": "MIN", "max": "MAX",
    "median": "MEDIAN", "stddev": "STDEVP",
}


def _col(ref: str) -> str:
    return ref.split(".")[-1]


def _val(v: Any) -> str:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(v)
    return '"' + str(v).replace('"', '""') + '"'


def _criteria(f: Filter, table: str) -> tuple[str, str] | None:
    """Returns (range, criteria) for a *IFS formula, or None if not expressible."""
    rng = f"{table}[{_col(f.col)}]"
    if f.op == "=":
        return rng, _val(f.val)
    if f.op == "!=":
        return rng, f'"<>"&{_val(f.val)}'
    if f.op in (">", "<", ">=", "<="):
        return rng, f'"{f.op}"&{_val(f.val)}'
    if f.op == "contains":
        return rng, f'"*"&{_val(f.val)}&"*"'
    if f.op == "starts_with":
        return rng, f'{_val(f.val)}&"*"'
    if f.op == "not_null":
        return rng, '"<>"'
    return None


def excel(spec: AnalysisSpec) -> Dict[str, Any]:
    table = spec.table
    formulas: List[str] = []
    steps: List[str] = []
    notes: List[str] = []

    if not spec.measures:
        return {
            "language": "excel",
            "code": "' This question returns raw rows, so no formula is needed.\n"
                    "' Use a filter on the table instead.",
            "steps": ["Select the data range and press Ctrl+Shift+L to add filters."],
            "notes": [],
        }

    usable = [c for c in (_criteria(f, table) for f in spec.filters) if c]
    unsupported = len(spec.filters) - len(usable)

    for m in spec.measures:
        plain, conditional = AGG_EXCEL[m.agg]
        col_ref = f"{table}[{_col(m.col)}]" if m.col != "*" else f"{table}"

        if m.agg == "count_distinct":
            formulas.append(
                f"' {m.alias}\n"
                f"=SUMPRODUCT((({col_ref}<>\"\")/COUNTIF({col_ref}, {col_ref}&\"\")))"
            )
            notes.append(
                "Excel has no DISTINCTCOUNT function, so SUMPRODUCT is used. "
                "It is slow on large sheets; a PivotTable with Distinct Count is faster."
            )
            continue

        if usable and conditional:
            args = ", ".join(f"{r}, {c}" for r, c in usable)
            formulas.append(f"' {m.alias}\n={conditional}({col_ref}, {args})")
        elif usable and not conditional:
            formulas.append(f"' {m.alias}\n={plain}({col_ref})")
            notes.append(
                f"{plain} has no conditional version in Excel. Filter the data "
                "first, or use a PivotTable with the filter applied."
            )
        else:
            formulas.append(f"' {m.alias}\n={plain}({col_ref})")

    if unsupported:
        notes.append(
            f"{unsupported} filter could not be expressed in a formula. "
            "Apply it as a slicer or a filter on the sheet."
        )

    # ---- pivot instructions ----
    if spec.dimensions or spec.time_grain:
        steps.append("Select any cell in the data, then Insert, PivotTable.")
        if spec.time_grain and spec.date_col:
            steps.append(
                f"Drag {_col(spec.date_col)} to Rows, right click a date, choose "
                f"Group, and pick {spec.time_grain.capitalize()}."
            )
        for d in spec.dimensions:
            steps.append(f"Drag {_col(d.col)} to Rows.")
        for m in spec.measures:
            steps.append(
                f"Drag {_col(m.col)} to Values, then set the summary to "
                f"{AGG_PIVOT[m.agg]}."
            )
        for f in spec.filters:
            steps.append(f"Drag {_col(f.col)} to Filters and select {f.val}.")
        if spec.order:
            direction = "smallest to largest" if spec.order.dir == "asc" \
                else "largest to smallest"
            steps.append(f"Right click a value, Sort, {direction}.")
        if spec.limit:
            steps.append(
                f"Right click the row labels, Filter, Top 10, and set it to "
                f"Top {spec.limit}."
            )
    else:
        steps.append(
            "Convert your range to a Table first, Ctrl+T, and name it "
            f"{table}, so the formula above works as written."
        )

    return {"language": "excel", "code": "\n\n".join(formulas),
            "steps": steps, "notes": notes}


def tableau(spec: AnalysisSpec) -> Dict[str, Any]:
    fields: List[str] = []
    steps: List[str] = []

    for m in spec.measures:
        agg = AGG_TABLEAU[m.agg]
        inner = "1" if m.col == "*" else f"[{_col(m.col)}]"

        if spec.filters:
            conditions = " AND ".join(_tableau_condition(f) for f in spec.filters)
            fields.append(
                f"// {m.alias}\n{agg}(IF {conditions} THEN {inner} END)"
            )
        else:
            fields.append(f"// {m.alias}\n{agg}({inner})")

    if spec.time_grain and spec.date_col:
        steps.append(
            f"Drag {_col(spec.date_col)} to Columns, then click the pill and "
            f"choose {spec.time_grain.capitalize()} under the continuous section."
        )
    for d in spec.dimensions:
        steps.append(f"Drag {_col(d.col)} to Rows.")
    if spec.measures:
        steps.append("Drag the calculated field above to Rows or Text.")
    if spec.limit and spec.dimensions:
        steps.append(
            f"Right click {_col(spec.dimensions[0].col)}, Filter, Top, "
            f"By field, Top {spec.limit} by the measure."
        )

    return {"language": "tableau", "code": "\n\n".join(fields),
            "steps": steps, "notes": []}


def _tableau_condition(f: Filter) -> str:
    col = f"[{_col(f.col)}]"
    if f.op == "is_null":
        return f"ISNULL({col})"
    if f.op == "not_null":
        return f"NOT ISNULL({col})"
    if f.op == "between":
        lo, hi = f.val
        return f"{col} >= {_val(lo)} AND {col} <= {_val(hi)}"
    if f.op == "in":
        return f"{col} IN ({', '.join(_val(v) for v in f.val)})"
    if f.op == "not_in":
        return f"NOT {col} IN ({', '.join(_val(v) for v in f.val)})"
    if f.op == "contains":
        return f"CONTAINS({col}, {_val(f.val)})"
    if f.op == "starts_with":
        return f"STARTSWITH({col}, {_val(f.val)})"
    if f.op == "!=":
        return f"{col} <> {_val(f.val)}"
    return f"{col} {f.op} {_val(f.val)}"