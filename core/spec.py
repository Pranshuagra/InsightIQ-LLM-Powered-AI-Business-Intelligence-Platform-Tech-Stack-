"""
core/spec.py
------------
The canonical AnalysisSpec contract.

    question -> Planner -> AnalysisSpec -> SQL / Pandas / DAX / Excel / Plotly

This is the single source of truth. The LLM produces a spec; every output
format is then derived deterministically, so SQL and DAX can never disagree.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

VALID_INTENTS = {
    "aggregate", "comparison", "trend", "ranking",
    "distribution", "correlation", "detail", "anomaly",
}
VALID_AGGS = {"sum", "avg", "count", "count_distinct", "min", "max", "median", "stddev"}
NUMERIC_ONLY_AGGS = {"sum", "avg", "median", "stddev"}
VALID_OPS = {
    "=", "!=", ">", "<", ">=", "<=",
    "in", "not_in", "between", "contains", "starts_with", "is_null", "not_null",
}
NULLARY_OPS = {"is_null", "not_null"}
LIST_OPS = {"in", "not_in", "between"}
VALID_GRAINS = {"day", "week", "month", "quarter", "year"}
VALID_JOIN_TYPES = {"inner", "left", "right", "full"}


class SpecError(ValueError):
    """Raised when a spec cannot be built or is structurally invalid."""


def _slug(text: str) -> str:
    return re.sub(r"\W+", "_", str(text)).strip("_").lower()


@dataclass
class Measure:
    col: str
    agg: str
    alias: Optional[str] = None

    def __post_init__(self) -> None:
        self.agg = (self.agg or "").strip().lower()
        if not self.alias:
            base = "rows" if self.col == "*" else _slug(self.col.split(".")[-1])
            self.alias = f"{base}_{self.agg}"

    def to_dict(self) -> Dict[str, Any]:
        return {"col": self.col, "agg": self.agg, "alias": self.alias}


@dataclass
class Dimension:
    col: str
    alias: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.alias:
            self.alias = _slug(self.col.split(".")[-1])

    def to_dict(self) -> Dict[str, Any]:
        return {"col": self.col, "alias": self.alias}


@dataclass
class Filter:
    col: str
    op: str
    val: Any = None

    def __post_init__(self) -> None:
        self.op = (self.op or "").strip().lower()

    def to_dict(self) -> Dict[str, Any]:
        return {"col": self.col, "op": self.op, "val": self.val}


@dataclass
class Join:
    table: str
    left_on: str
    right_on: str
    how: str = "inner"

    def __post_init__(self) -> None:
        self.how = (self.how or "inner").strip().lower()

    def to_dict(self) -> Dict[str, Any]:
        return {"table": self.table, "left_on": self.left_on,
                "right_on": self.right_on, "how": self.how}


@dataclass
class Order:
    by: str
    dir: str = "desc"

    def __post_init__(self) -> None:
        self.dir = (self.dir or "desc").strip().lower()
        if self.dir not in {"asc", "desc"}:
            self.dir = "desc"

    def to_dict(self) -> Dict[str, Any]:
        return {"by": self.by, "dir": self.dir}


@dataclass
class AnalysisSpec:
    intent: str
    table: str
    measures: List[Measure] = field(default_factory=list)
    dimensions: List[Dimension] = field(default_factory=list)
    filters: List[Filter] = field(default_factory=list)
    joins: List[Join] = field(default_factory=list)
    date_col: Optional[str] = None
    time_grain: Optional[str] = None
    order: Optional[Order] = None
    limit: Optional[int] = None
    question: Optional[str] = None
    notes: Optional[str] = None

    # ---------------- construction ----------------

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "AnalysisSpec":
        if not isinstance(raw, dict):
            raise SpecError("spec must be a JSON object")

        def _measure(m: Any) -> Measure:
            if isinstance(m, str):
                return Measure(col=m, agg="sum")
            if not isinstance(m, dict) or "col" not in m:
                raise SpecError(f"bad measure: {m!r}")
            return Measure(col=m["col"], agg=m.get("agg", "sum"), alias=m.get("alias"))

        def _dim(d: Any) -> Dimension:
            if isinstance(d, str):
                return Dimension(col=d)
            if not isinstance(d, dict) or "col" not in d:
                raise SpecError(f"bad dimension: {d!r}")
            return Dimension(col=d["col"], alias=d.get("alias"))

        def _filt(f: Any) -> Filter:
            if not isinstance(f, dict) or "col" not in f or "op" not in f:
                raise SpecError(f"bad filter: {f!r}")
            return Filter(col=f["col"], op=f["op"], val=f.get("val"))

        def _join(j: Any) -> Join:
            if not isinstance(j, dict) or any(
                k not in j for k in ("table", "left_on", "right_on")
            ):
                raise SpecError(f"bad join: {j!r}")
            return Join(table=j["table"], left_on=j["left_on"],
                        right_on=j["right_on"], how=j.get("how", "inner"))

        order_raw = raw.get("order")
        order = None
        if isinstance(order_raw, dict) and order_raw.get("by"):
            order = Order(by=order_raw["by"], dir=order_raw.get("dir", "desc"))
        elif isinstance(order_raw, str) and order_raw.strip():
            order = Order(by=order_raw)

        limit = raw.get("limit")
        if limit is not None:
            try:
                limit = int(limit)
            except (TypeError, ValueError):
                limit = None

        grain = raw.get("time_grain")
        if isinstance(grain, str):
            grain = grain.strip().lower() or None

        return cls(
            intent=str(raw.get("intent", "")).strip().lower(),
            table=str(raw.get("table", "")).strip(),
            measures=[_measure(m) for m in raw.get("measures") or []],
            dimensions=[_dim(d) for d in raw.get("dimensions") or []],
            filters=[_filt(f) for f in raw.get("filters") or []],
            joins=[_join(j) for j in raw.get("joins") or []],
            date_col=raw.get("date_col") or None,
            time_grain=grain,
            order=order,
            limit=limit,
            question=raw.get("question"),
            notes=raw.get("notes"),
        )

    @classmethod
    def from_json(cls, text: str) -> "AnalysisSpec":
        return cls.from_dict(json.loads(text))

    # ---------------- serialisation ----------------

    def to_dict(self) -> Dict[str, Any]:
        return {
            "intent": self.intent,
            "table": self.table,
            "measures": [m.to_dict() for m in self.measures],
            "dimensions": [d.to_dict() for d in self.dimensions],
            "filters": [f.to_dict() for f in self.filters],
            "joins": [j.to_dict() for j in self.joins],
            "date_col": self.date_col,
            "time_grain": self.time_grain,
            "order": self.order.to_dict() if self.order else None,
            "limit": self.limit,
            "question": self.question,
            "notes": self.notes,
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, default=str)

    # ---------------- helpers ----------------

    @property
    def all_tables(self) -> List[str]:
        return [self.table] + [j.table for j in self.joins]

    @property
    def grain_alias(self) -> Optional[str]:
        if self.time_grain and self.date_col:
            return f"{_slug(self.date_col.split('.')[-1])}_{self.time_grain}"
        return None

    def referenced_columns(self) -> List[str]:
        """Every column this analysis touches, in no particular order."""
        cols = [m.col for m in self.measures if m.col != "*"]
        cols += [d.col for d in self.dimensions]
        cols += [f.col for f in self.filters]
        for j in self.joins:
            cols += [j.left_on, j.right_on]
        if self.date_col:
            cols.append(self.date_col)
        return cols

    def output_columns(self) -> List[str]:
        out = []
        if self.grain_alias:
            out.append(self.grain_alias)
        out += [d.alias for d in self.dimensions]
        out += [m.alias for m in self.measures]
        return out

    def human_summary(self) -> str:
        """One-line description shown in the UI above the result."""
        parts = []
        if self.measures:
            parts.append(", ".join(f"{m.agg} of {m.col}" for m in self.measures))
        else:
            parts.append("rows")
        if self.dimensions:
            parts.append("by " + ", ".join(d.col for d in self.dimensions))
        if self.time_grain:
            parts.append(f"per {self.time_grain}")
        if self.filters:
            parts.append(f"filtered on {', '.join(f.col for f in self.filters)}")
        if self.limit:
            parts.append(f"top {self.limit}")
        return " ".join(parts)


# --------------------------------------------------------------------------
# validation against the real schema
# --------------------------------------------------------------------------

def _split_ref(ref: str) -> tuple[Optional[str], str]:
    if "." in ref:
        t, c = ref.split(".", 1)
        return t.strip(), c.strip()
    return None, ref.strip()


def validate(spec: AnalysisSpec,
             schema: Dict[str, Dict[str, Dict[str, Any]]]) -> List[str]:
    """
    Returns a list of human-readable errors. Empty list means valid.
    These strings go straight back to the LLM in the repair loop, so they
    are written to be actionable.
    """
    errors: List[str] = []

    if spec.intent not in VALID_INTENTS:
        errors.append(f"intent '{spec.intent}' is not allowed. "
                      f"Use one of: {', '.join(sorted(VALID_INTENTS))}.")

    if not spec.table:
        errors.append("'table' is required.")
        return errors

    known = set(schema.keys())
    for t in spec.all_tables:
        if t not in known:
            errors.append(f"table '{t}' does not exist. "
                          f"Available tables: {', '.join(sorted(known))}.")
    if errors and any("does not exist" in e for e in errors):
        return errors

    def _resolve(ref: str):
        t, c = _split_ref(ref)
        if t:
            return t, schema.get(t, {}).get(c)
        for tbl in spec.all_tables:
            info = schema.get(tbl, {}).get(c)
            if info:
                return tbl, info
        return None, None

    def _suggest(ref: str) -> str:
        _, c = _split_ref(ref)
        pool = [col for tbl in spec.all_tables for col in schema.get(tbl, {})]
        near = [p for p in pool if c.lower() in p.lower() or p.lower() in c.lower()]
        picks = near[:5] or pool[:8]
        return f" Did you mean one of: {', '.join(picks)}?" if picks else ""

    for m in spec.measures:
        if m.agg not in VALID_AGGS:
            errors.append(f"aggregation '{m.agg}' is not allowed. "
                          f"Use one of: {', '.join(sorted(VALID_AGGS))}.")
            continue
        if m.col == "*":
            if m.agg != "count":
                errors.append("'*' can only be used with agg 'count'.")
            continue
        _, info = _resolve(m.col)
        if info is None:
            errors.append(f"measure column '{m.col}' does not exist.{_suggest(m.col)}")
            continue
        if m.agg in NUMERIC_ONLY_AGGS and info.get("dtype") != "numeric":
            errors.append(
                f"cannot apply '{m.agg}' to '{m.col}' because it is "
                f"{info.get('dtype')}, not numeric. Use count or count_distinct."
            )

    for d in spec.dimensions:
        _, info = _resolve(d.col)
        if info is None:
            errors.append(f"dimension column '{d.col}' does not exist.{_suggest(d.col)}")

    for f in spec.filters:
        _, info = _resolve(f.col)
        if info is None:
            errors.append(f"filter column '{f.col}' does not exist.{_suggest(f.col)}")
        if f.op not in VALID_OPS:
            errors.append(f"filter operator '{f.op}' is not allowed. "
                          f"Use one of: {', '.join(sorted(VALID_OPS))}.")
            continue
        if f.op in NULLARY_OPS:
            continue
        if f.op in LIST_OPS:
            if not isinstance(f.val, (list, tuple)):
                errors.append(f"filter on '{f.col}' with op '{f.op}' needs a list value.")
            elif f.op == "between" and len(f.val) != 2:
                errors.append(f"'between' filter on '{f.col}' needs exactly 2 values.")
        elif f.val is None:
            errors.append(f"filter on '{f.col}' with op '{f.op}' is missing a value.")

    for j in spec.joins:
        if j.how not in VALID_JOIN_TYPES:
            errors.append(f"join type '{j.how}' is not allowed.")
        for ref in (j.left_on, j.right_on):
            _, info = _resolve(ref)
            if info is None:
                errors.append(f"join column '{ref}' does not exist.{_suggest(ref)}")

    if spec.time_grain:
        if spec.time_grain not in VALID_GRAINS:
            errors.append(f"time_grain '{spec.time_grain}' is not allowed. "
                          f"Use one of: {', '.join(sorted(VALID_GRAINS))}.")
        if not spec.date_col:
            errors.append("time_grain is set but 'date_col' is missing.")
        else:
            _, info = _resolve(spec.date_col)
            if info is None:
                errors.append(f"date_col '{spec.date_col}' does not exist.{_suggest(spec.date_col)}")
            elif info.get("dtype") != "date":
                errors.append(f"date_col '{spec.date_col}' is {info.get('dtype')}, "
                              "not a date column.")

    if spec.order:
        targets = set(spec.output_columns())
        targets |= {m.col for m in spec.measures} | {d.col for d in spec.dimensions}
        if spec.order.by not in targets:
            errors.append(f"order.by '{spec.order.by}' is not in the result set. "
                          f"Valid options: {', '.join(sorted(t for t in targets if t))}.")

    if spec.limit is not None and spec.limit <= 0:
        errors.append("limit must be a positive integer.")

    if spec.intent in {"aggregate", "comparison", "trend", "ranking"} and not spec.measures:
        errors.append(f"intent '{spec.intent}' requires at least one measure.")
    if spec.intent == "trend" and not spec.time_grain:
        errors.append("intent 'trend' requires a date_col and a time_grain.")
    if spec.intent == "ranking" and not spec.dimensions:
        errors.append("intent 'ranking' requires at least one dimension to rank.")
    if spec.intent == "ranking" and spec.limit is None:
        errors.append("intent 'ranking' requires a limit (for example 10).")

    return errors