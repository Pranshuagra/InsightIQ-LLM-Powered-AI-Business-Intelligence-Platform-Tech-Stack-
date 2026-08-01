

from __future__ import annotations

import re
from typing import Any, Dict, List

from core.spec import AnalysisSpec, Filter

AGG_DAX = {
    "sum": "SUM", "avg": "AVERAGE", "count": "COUNTA",
    "count_distinct": "DISTINCTCOUNT", "min": "MIN", "max": "MAX",
    "median": "MEDIAN", "stddev": "STDEV.P",
}

GRAIN_DAX = {
    "day": ("Date", "'Date'[Date]"),
    "week": ("Week", "'Date'[Year] & \"-W\" & WEEKNUM('Date'[Date])"),
    "month": ("Year Month", "FORMAT('Date'[Date], \"YYYY-MM\")"),
    "quarter": ("Year Quarter", "'Date'[Year] & \"-Q\" & QUARTER('Date'[Date])"),
    "year": ("Year", "YEAR('Date'[Date])"),
}


def _title(name: str) -> str:
    return " ".join(w.capitalize() for w in re.split(r"[_\s]+", name) if w)


def _ref(ref: str, default_table: str) -> str:
    if "." in ref:
        table, col = ref.split(".", 1)
        return f"'{table}'[{col}]"
    return f"'{default_table}'[{ref}]"


def _val(v: Any) -> str:
    if isinstance(v, bool):
        return "TRUE()" if v else "FALSE()"
    if isinstance(v, (int, float)):
        return str(v)
    return '"' + str(v).replace('"', '""') + '"'


def _filter_dax(f: Filter, table: str) -> str:
    col = _ref(f.col, table)
    if f.op == "is_null":
        return f"ISBLANK({col})"
    if f.op == "not_null":
        return f"NOT ISBLANK({col})"
    if f.op == "between":
        lo, hi = f.val
        return f"{col} >= {_val(lo)} && {col} <= {_val(hi)}"
    if f.op == "in":
        return f"{col} IN {{{', '.join(_val(v) for v in f.val)}}}"
    if f.op == "not_in":
        return f"NOT {col} IN {{{', '.join(_val(v) for v in f.val)}}}"
    if f.op == "contains":
        return f'SEARCH({_val(f.val)}, {col}, 1, 0) > 0'
    if f.op == "starts_with":
        return f'LEFT({col}, {len(str(f.val))}) = {_val(f.val)}'
    if f.op == "!=":
        return f"{col} <> {_val(f.val)}"
    return f"{col} {f.op} {_val(f.val)}"


def translate(spec: AnalysisSpec) -> Dict[str, Any]:
    table = spec.table
    measures: List[str] = []

    for m in spec.measures:
        name = _title(m.alias)
        if m.col == "*":
            inner = f"COUNTROWS('{table}')"
        else:
            inner = f"{AGG_DAX[m.agg]}({_ref(m.col, table)})"

        if spec.filters:
            conditions = ",\n    ".join(_filter_dax(f, table) for f in spec.filters)
            measures.append(
                f"{name} = \nCALCULATE(\n    {inner},\n    {conditions}\n)"
            )
        else:
            measures.append(f"{name} = {inner}")

    # a ranking measure is genuinely useful and people rarely write it correctly
    extras: List[str] = []
    if spec.intent == "ranking" and spec.measures and spec.dimensions:
        base = _title(spec.measures[0].alias)
        dim = spec.dimensions[0].col
        extras.append(
            f"{base} Rank = \n"
            f"RANKX(\n    ALLSELECTED('{table}'[{dim}]),\n"
            f"    [{base}],\n    ,\n    DESC,\n    Dense\n)"
        )
    if spec.intent == "trend" and spec.measures:
        base = _title(spec.measures[0].alias)
        extras.append(
            f"{base} MoM % = \n"
            f"VAR Current = [{base}]\n"
            f"VAR Previous = CALCULATE([{base}], DATEADD('Date'[Date], -1, MONTH))\n"
            f"RETURN DIVIDE(Current - Previous, Previous)"
        )

    # ---- how to actually use it ----
    steps: List[str] = []
    if spec.dimensions:
        dims = ", ".join(d.col for d in spec.dimensions)
        steps.append(f"Put {dims} on the axis or rows of the visual.")
    if spec.time_grain and spec.date_col:
        label, _ = GRAIN_DAX[spec.time_grain]
        steps.append(
            f"Put the {label} column from your Date table on the axis, "
            f"not {spec.date_col} directly."
        )
    steps.append(f"Drop {_title(spec.measures[0].alias)} into Values."
                 if spec.measures else "Use a table visual, no measure is needed.")
    if spec.limit:
        steps.append(
            f"Apply a Top N filter of {spec.limit} on the visual, "
            f"ranked by {_title(spec.measures[0].alias)}."
        )

    notes: List[str] = []
    if spec.time_grain:
        notes.append(
            "Power BI needs a proper Date table marked as a date table for time "
            "intelligence. Create one with: "
            "Date = CALENDAR(MIN('%s'[%s]), MAX('%s'[%s]))"
            % (table, (spec.date_col or "").split(".")[-1], table,
               (spec.date_col or "").split(".")[-1])
        )
    if any(m.agg == "count" for m in spec.measures):
        notes.append("COUNTA counts non-blank values. Use COUNTROWS for every row.")
    if any(m.agg == "stddev" for m in spec.measures):
        notes.append("STDEV.P is the population form. Use STDEV.S for a sample.")

    return {
        "language": "dax",
        "code": "\n\n".join(measures + extras),
        "steps": steps,
        "notes": notes,
    }