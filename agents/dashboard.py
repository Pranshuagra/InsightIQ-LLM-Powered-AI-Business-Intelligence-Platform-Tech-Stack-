"""
agents/dashboard.py
-------------------
Profile -> several dashboard blueprints, ready to rebuild in Power BI,
Tableau or anywhere else.

Rule driven, not LLM driven. A blueprint is only emitted when the dataset
actually supports it, so you never get a "revenue over time" page for a
table with no date column.

Layout uses a 12 column grid. Power BI's canvas is 1280x720 by default,
so one grid unit is roughly 106px wide and 60px tall.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from core.spec import AnalysisSpec, validate
from translate import to_dax
from translate.to_sql import to_sql

log = logging.getLogger(__name__)

GRID_COLS = 12


def _label(col: str, info: Dict[str, Any]) -> str:
    return (info.get("original_name") or col).replace("_", " ").title()


def _spec(table: str, measures=None, dimensions=None, date_col=None,
          grain=None, limit=None, intent="aggregate", order=None) -> AnalysisSpec:
    payload: Dict[str, Any] = {
        "intent": intent, "table": table,
        "measures": measures or [], "dimensions": dimensions or [],
    }
    if date_col and grain:
        payload["date_col"] = date_col
        payload["time_grain"] = grain
    if limit:
        payload["limit"] = limit
    if order:
        payload["order"] = order
    return AnalysisSpec.from_dict(payload)


def _render(spec: AnalysisSpec, schema: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """
    Attach SQL and DAX to a tile. Returns None when the spec does not
    validate, so a broken tile is dropped rather than shipped.
    """
    errors = validate(spec, schema)
    if errors:
        log.debug("dropping dashboard tile, invalid spec: %s", errors)
        return None

    out: Dict[str, Any] = {"spec": spec.to_dict()}
    try:
        out["sql"] = to_sql(spec)
    except Exception as exc:
        log.warning("dashboard sql failed: %s", exc)
        return None
    try:
        out["dax"] = to_dax.translate(spec)["code"]
    except Exception as exc:
        log.warning("dashboard dax failed: %s", exc)
        out["dax"] = None
    return out


# --------------------------------------------------------------------------
# what the table offers
# --------------------------------------------------------------------------

class Ingredients:
    def __init__(self, table: str, cols: Dict[str, Dict[str, Any]],
                 meta: Dict[str, Any], schema: Dict[str, Any]):
        self.table = table
        self.cols = cols
        self.meta = meta
        self.schema = schema
        self.rows = meta.get("rows", 0)

        self.summable = [c for c, i in cols.items() if i.get("summable")]
        self.averageable = [c for c, i in cols.items()
                            if i["role"] == "measure" and not i.get("summable")]

        dims = [(c, i) for c, i in cols.items()
                if i["role"] == "dimension" and 1 < i["nunique"] <= 200]
        dims.sort(key=lambda x: (x[1]["nunique"] > 25, x[1]["nunique"]))
        self.dimensions = [c for c, _ in dims]
        self.small_dims = [c for c, i in dims if i["nunique"] <= 8]
        self.wide_dims = [c for c, i in dims if i["nunique"] > 8]
        self.dates = [c for c, i in cols.items() if i["role"] == "timestamp"]

    @property
    def headline(self) -> Optional[str]:
        """
        The measure a dashboard should lead with. Column order is meaningless,
        so rank by what the name implies: money first, then volume, then the rest.
        """
        MONEY = ("revenue", "sales", "amount", "amt", "value", "total", "price",
                 "cost", "spend", "fee", "fees", "income", "profit", "margin",
                 "balance", "limit", "salary", "gmv", "turnover")
        VOLUME = ("qty", "quantity", "units", "count", "orders", "transactions",
                  "trans", "volume", "visits", "clicks")

        def rank(col: str) -> tuple:
            lowered = col.lower()
            if any(k in lowered for k in MONEY):
                tier = 0
            elif any(k in lowered for k in VOLUME):
                tier = 1
            else:
                tier = 2
            # a wider range usually means a more informative measure
            spread = self.cols[col].get("max") or 0
            return (tier, -float(spread or 0))

        pool = self.summable or self.averageable
        return sorted(pool, key=rank)[0] if pool else None

    def agg_for(self, col: str) -> str:
        return "sum" if col in self.summable else "avg"

    @property
    def primary_date(self) -> Optional[str]:
        if not self.dates:
            return None
        return max(self.dates, key=lambda c: self.cols[c].get("span_days", 0))

    def grain_for(self, date_col: str) -> str:
        span = self.cols[date_col].get("span_days", 0)
        if span > 1100:
            return "quarter"
        if span > 120:
            return "month"
        if span > 21:
            return "week"
        return "day"

    def tile(self, spec: AnalysisSpec, **fields) -> Optional[Dict[str, Any]]:
        rendered = _render(spec, self.schema)
        if rendered is None:
            return None
        return {**fields, **rendered}


# --------------------------------------------------------------------------
# KPI strips, one per blueprint purpose
# --------------------------------------------------------------------------
#
# A KPI is either a plain aggregate, or a "derived" one: the query returns a
# small result set and a named computation turns it into a single number.
# That is how "change since January" and "share held by the top segment"
# become KPIs without inventing a new query language.

def _overview_kpis(ing: Ingredients, limit: int = 5) -> List[Dict[str, Any]]:
    """For the executive page: how big is everything."""
    out: List[Optional[Dict[str, Any]]] = [
        ing.tile(_spec(ing.table, measures=[{"col": "*", "agg": "count"}]),
                 label="Total records",
                 why="The denominator for every other number on the page."),
    ]

    for col in ing.summable[:2]:
        out.append(ing.tile(
            _spec(ing.table, measures=[{"col": col, "agg": "sum"}]),
            label=f"Total {_label(col, ing.cols[col])}",
            why="The headline number this dataset exists to report."))

    for col in ing.averageable[:1]:
        out.append(ing.tile(
            _spec(ing.table, measures=[{"col": col, "agg": "avg"}]),
            label=f"Average {_label(col, ing.cols[col])}",
            why="A per record figure, so it stays comparable as volume changes."))

    if ing.summable:
        col = ing.summable[0]
        out.append(ing.tile(
            _spec(ing.table, measures=[{"col": col, "agg": "avg"}]),
            label=f"Average {_label(col, ing.cols[col])} per record",
            why="Shows whether growth comes from more records or bigger ones."))

    for col in ing.dimensions[:1]:
        out.append(ing.tile(
            _spec(ing.table, measures=[{"col": col, "agg": "count_distinct"}]),
            label=f"Distinct {_label(col, ing.cols[col])}",
            why="Coverage check. A sudden drop usually means a feed broke."))

    return [c for c in out if c][:limit]


def _trend_kpis(ing: Ingredients, date: str, grain: str,
                measure: str) -> List[Dict[str, Any]]:
    """For the trend page: direction and momentum, not size."""
    agg = ing.agg_for(measure)
    m = [{"col": measure, "agg": agg}]
    mlabel = _label(measure, ing.cols[measure])
    series = _spec(ing.table, measures=m, date_col=date, grain=grain, intent="trend")
    volume = _spec(ing.table, measures=[{"col": "*", "agg": "count"}],
                   date_col=date, grain=grain, intent="trend")

    out: List[Optional[Dict[str, Any]]] = [
        ing.tile(series, label=f"Latest {grain}", derive="last_value",
                 why=f"{mlabel} in the most recent {grain} on record."),
        ing.tile(series, label=f"Change across the period", derive="change_pct",
                 unit="%", why=f"First {grain} compared with the last."),
        ing.tile(series, label=f"Best {grain}", derive="peak_label",
                 why=f"The {grain} with the highest {mlabel}."),
        ing.tile(series, label=f"Average per {grain}", derive="mean",
                 why="The typical period, useful as a baseline."),
        ing.tile(volume, label=f"{grain.capitalize()}s covered", derive="row_count",
                 why="Too few periods and a trend line means nothing."),
    ]
    return [c for c in out if c][:5]


def _segment_kpis(ing: Ingredients, dim: str, measure: str) -> List[Dict[str, Any]]:
    """For the segment page: concentration and gaps, not totals."""
    agg = ing.agg_for(measure)
    m = [{"col": measure, "agg": agg}]
    dlabel = _label(dim, ing.cols[dim])
    mlabel = _label(measure, ing.cols[measure])
    grouped = _spec(ing.table, measures=m, dimensions=[dim], intent="comparison")

    out: List[Optional[Dict[str, Any]]] = [
        ing.tile(_spec(ing.table, measures=[{"col": dim, "agg": "count_distinct"}]),
                 label=f"{dlabel} values",
                 why="How many segments the total is being split across."),
        ing.tile(grouped, label=f"Leading {dlabel}", derive="top_label",
                 why=f"The segment with the most {mlabel}."),
        ing.tile(grouped, label="Share held by the leader", derive="top_share_pct",
                 unit="%", why="Above 50% and the business is concentrated in one segment."),
        ing.tile(grouped, label="Best to worst ratio", derive="range_ratio",
                 unit="x", why="How many times bigger the leader is than the smallest."),
        ing.tile(grouped, label="Segments making 80%", derive="pareto_count",
                 why="A small number here means most segments barely contribute."),
    ]
    return [c for c in out if c][:5]


def _distribution_kpis(ing: Ingredients, measure: str) -> List[Dict[str, Any]]:
    """For the distribution page: shape, not size."""
    mlabel = _label(measure, ing.cols[measure])
    info = ing.cols[measure]

    # value/count pairs, the same query the histogram uses
    counts = _spec(ing.table, measures=[{"col": measure, "agg": "count"}],
                   dimensions=[measure], intent="distribution")

    out: List[Optional[Dict[str, Any]]] = [
        ing.tile(_spec(ing.table, measures=[{"col": measure, "agg": "avg"}]),
                 label=f"Mean {mlabel}", why="Pulled around by extreme values."),
        ing.tile(counts, label=f"Median {mlabel}", derive="median_from_counts",
                 why="When this sits far from the mean, the data is skewed."),
        ing.tile(counts, label=f"90th percentile {mlabel}", derive="p90_from_counts",
                 why="Nine out of ten records fall below this."),
        ing.tile(_spec(ing.table, measures=[{"col": measure, "agg": "min"}]),
                 label=f"Lowest {mlabel}", why="Check for negatives that should not exist."),
        ing.tile(_spec(ing.table, measures=[{"col": measure, "agg": "max"}]),
                 label=f"Highest {mlabel}", why="Often a single record distorting every average."),
        {"label": "Outliers flagged", "value": info.get("outlier_count", 0),
         "why": f"Values beyond 1.5x the interquartile range of {mlabel}.",
         "sql": None, "dax": None, "spec": None},
    ]
    return [c for c in out if c][:6]


# kept for callers that just want something reasonable
def _kpis(ing: Ingredients, limit: int = 5) -> List[Dict[str, Any]]:
    return _overview_kpis(ing, limit)


# --------------------------------------------------------------------------
# blueprints
# --------------------------------------------------------------------------

def _executive(ing: Ingredients) -> Optional[Dict[str, Any]]:
    measure = ing.headline
    if not measure or not ing.dimensions:
        return None

    agg = ing.agg_for(measure)
    m = [{"col": measure, "agg": agg}]
    mlabel = _label(measure, ing.cols[measure])
    visuals: List[Optional[Dict[str, Any]]] = []
    side = 0

    if ing.primary_date:
        date = ing.primary_date
        grain = ing.grain_for(date)
        visuals.append(ing.tile(
            _spec(ing.table, measures=m, date_col=date, grain=grain, intent="trend"),
            title=f"{mlabel} by {grain}", type="line",
            axis=[date], values=[measure],
            grid={"row": 2, "col": 0, "w": 8, "h": 4},
            why="Direction over time is the first thing anyone looks for."))
        side = 8

    top_dim = ing.dimensions[0]
    visuals.append(ing.tile(
        _spec(ing.table, measures=m, dimensions=[top_dim], intent="comparison"),
        title=f"{mlabel} by {_label(top_dim, ing.cols[top_dim])}",
        type="donut" if ing.cols[top_dim]["nunique"] <= 6 else "bar",
        axis=[top_dim], values=[measure],
        grid={"row": 2, "col": side, "w": (12 - side) if side else 6, "h": 4},
        why="Shows where the total actually comes from."))

    col_after = 0
    if ing.wide_dims:
        wide = ing.wide_dims[0]
        visuals.append(ing.tile(
            _spec(ing.table, measures=m, dimensions=[wide], intent="ranking",
                  limit=10, order={"by": f"{measure}_{agg}", "dir": "desc"}),
            title=f"Top 10 {_label(wide, ing.cols[wide])}", type="bar_h",
            axis=[wide], values=[measure],
            grid={"row": 6, "col": 0, "w": 6, "h": 4},
            why="Ranking answers 'who do we deal with first'."))
        col_after = 6

    if len(ing.dimensions) >= 2:
        d1, d2 = ing.dimensions[0], ing.dimensions[1]
        visuals.append(ing.tile(
            _spec(ing.table, measures=m, dimensions=[d1, d2], intent="comparison"),
            title=(f"{mlabel} by {_label(d1, ing.cols[d1])} and "
                   f"{_label(d2, ing.cols[d2])}"),
            type="matrix", axis=[d1, d2], values=[measure],
            grid={"row": 6, "col": col_after,
                  "w": (12 - col_after) if col_after else 12, "h": 4},
            why="Two dimensions together usually reveal the real driver."))

    visuals = [v for v in visuals if v]
    if not visuals:
        return None

    return {
        "name": "Executive summary",
        "audience": "Managers who have two minutes",
        "answers": f"How much {mlabel} are we doing, and where does it come from?",
        "kpis": _overview_kpis(ing, 5),
        "visuals": visuals,
        "slicers": ([ing.primary_date] if ing.primary_date else []) + ing.small_dims[:3],
        "notes": [
            "Keep the KPI strip across the top. People read it first and leave.",
            "Every visual on this page must respond to the same slicers.",
        ],
    }


def _trend(ing: Ingredients) -> Optional[Dict[str, Any]]:
    date, measure = ing.primary_date, ing.headline
    if not date or not measure:
        return None

    agg = ing.agg_for(measure)
    m = [{"col": measure, "agg": agg}]
    mlabel = _label(measure, ing.cols[measure])
    grain = ing.grain_for(date)
    visuals: List[Optional[Dict[str, Any]]] = []

    visuals.append(ing.tile(
        _spec(ing.table, measures=m, date_col=date, grain=grain, intent="trend"),
        title=f"{mlabel} by {grain}", type="line",
        axis=[date], values=[measure],
        grid={"row": 2, "col": 0, "w": 12, "h": 4},
        why="The base series everything else on this page compares against."))

    coarser = {"day": "week", "week": "month", "month": "quarter",
               "quarter": "year", "year": "year"}[grain]
    if coarser != grain:
        visuals.append(ing.tile(
            _spec(ing.table, measures=m, date_col=date, grain=coarser, intent="trend"),
            title=f"{mlabel} by {coarser}", type="column",
            axis=[date], values=[measure],
            grid={"row": 6, "col": 0, "w": 6, "h": 4},
            why="A coarser grain removes noise and shows the real shape."))

    if ing.small_dims:
        dim = ing.small_dims[0]
        visuals.append(ing.tile(
            _spec(ing.table, measures=m, dimensions=[dim], date_col=date,
                  grain=grain, intent="trend"),
            title=f"{mlabel} by {grain}, split by {_label(dim, ing.cols[dim])}",
            type="multi_line", axis=[date], values=[measure], series=[dim],
            grid={"row": 6, "col": 6, "w": 6, "h": 4},
            why="Tells you which segment is driving the overall trend."))

    visuals.append(ing.tile(
        _spec(ing.table, measures=[{"col": "*", "agg": "count"}],
              date_col=date, grain=grain, intent="trend"),
        title=f"Record volume by {grain}", type="column",
        axis=[date], values=["record count"],
        grid={"row": 10, "col": 0, "w": 12, "h": 3},
        why="Separates 'more activity' from 'bigger activity'."))

    visuals = [v for v in visuals if v]
    if not visuals:
        return None

    return {
        "name": "Trend and momentum",
        "audience": "Anyone tracking whether things are getting better or worse",
        "answers": f"Is {mlabel} rising or falling, and which segment is moving it?",
        "kpis": _trend_kpis(ing, date, grain, measure),
        "visuals": visuals,
        "slicers": [date] + ing.small_dims[:3],
        "notes": [
            "Power BI needs a dedicated Date table for period over period measures. "
            f"Create it with: Date = CALENDAR(MIN('{ing.table}'[{date}]), "
            f"MAX('{ing.table}'[{date}]))",
            "Add a month over month measure and show it beside the KPI as a delta.",
        ],
    }


def _segment(ing: Ingredients) -> Optional[Dict[str, Any]]:
    measure = ing.headline
    if not measure or len(ing.dimensions) < 2:
        return None

    agg = ing.agg_for(measure)
    m = [{"col": measure, "agg": agg}]
    mlabel = _label(measure, ing.cols[measure])
    d1, d2 = ing.dimensions[0], ing.dimensions[1]
    visuals: List[Optional[Dict[str, Any]]] = []

    visuals.append(ing.tile(
        _spec(ing.table, measures=m, dimensions=[d1], intent="comparison"),
        title=f"{mlabel} by {_label(d1, ing.cols[d1])}", type="bar",
        axis=[d1], values=[measure],
        grid={"row": 2, "col": 0, "w": 6, "h": 4},
        why="The primary split, ranked so the gap is obvious."))

    visuals.append(ing.tile(
        _spec(ing.table, measures=m, dimensions=[d2], intent="comparison"),
        title=f"{mlabel} by {_label(d2, ing.cols[d2])}", type="bar",
        axis=[d2], values=[measure],
        grid={"row": 2, "col": 6, "w": 6, "h": 4},
        why="A second, independent split for comparison."))

    visuals.append(ing.tile(
        _spec(ing.table, measures=m, dimensions=[d1, d2], intent="comparison"),
        title=(f"{mlabel} across {_label(d1, ing.cols[d1])} and "
               f"{_label(d2, ing.cols[d2])}"),
        type="heatmap", axis=[d1, d2], values=[measure],
        grid={"row": 6, "col": 0, "w": 7, "h": 5},
        why="The cross tab is where underperforming combinations show up."))

    extra = [{"col": c, "agg": ing.agg_for(c)}
             for c in (ing.summable[:2] + ing.averageable[:1])][:3] or m
    visuals.append(ing.tile(
        _spec(ing.table, measures=extra, dimensions=[d1], intent="comparison"),
        title=f"Detail by {_label(d1, ing.cols[d1])}", type="table",
        axis=[d1], values=[x["col"] for x in extra],
        grid={"row": 6, "col": 7, "w": 5, "h": 5},
        why="Exact figures, because charts alone never survive a review meeting."))

    visuals = [v for v in visuals if v]
    if not visuals:
        return None

    return {
        "name": "Segment comparison",
        "audience": "Analysts hunting for the underperforming slice",
        "answers": (f"Which combination of {_label(d1, ing.cols[d1])} and "
                    f"{_label(d2, ing.cols[d2])} is behind?"),
        "kpis": _segment_kpis(ing, d1, measure),
        "visuals": visuals,
        "slicers": ing.small_dims[:4] + ([ing.primary_date] if ing.primary_date else []),
        "notes": [
            "Sort every bar chart by value, not alphabetically.",
            "Conditional formatting on the heatmap does most of the work here.",
        ],
    }


def _distribution(ing: Ingredients) -> Optional[Dict[str, Any]]:
    numerics = ing.summable + ing.averageable
    if not numerics:
        return None

    visuals: List[Optional[Dict[str, Any]]] = []
    row, col = 2, 0

    for measure in numerics[:2]:
        mlabel = _label(measure, ing.cols[measure])
        visuals.append(ing.tile(
            _spec(ing.table, measures=[{"col": measure, "agg": "count"}],
                  dimensions=[measure], intent="distribution"),
            title=f"Distribution of {mlabel}", type="histogram",
            axis=[measure], values=["record count"],
            grid={"row": row, "col": col, "w": 6, "h": 4},
            why="An average hides everything. The shape does not."))
        col += 6
        if col >= 12:
            col, row = 0, row + 4

    if ing.small_dims:
        dim, measure = ing.small_dims[0], numerics[0]
        visuals.append(ing.tile(
            _spec(ing.table,
                  measures=[{"col": measure, "agg": "median"},
                            {"col": measure, "agg": "min"},
                            {"col": measure, "agg": "max"}],
                  dimensions=[dim], intent="comparison"),
            title=(f"{_label(measure, ing.cols[measure])} spread by "
                   f"{_label(dim, ing.cols[dim])}"),
            type="box", axis=[dim], values=[measure],
            grid={"row": row, "col": 0, "w": 6, "h": 4},
            why="Compares medians and outliers between groups in one view."))

    if len(numerics) >= 2 and ing.dimensions:
        a, b = numerics[0], numerics[1]
        visuals.append(ing.tile(
            _spec(ing.table,
                  measures=[{"col": a, "agg": "avg"}, {"col": b, "agg": "avg"}],
                  dimensions=ing.dimensions[:1], intent="correlation"),
            title=f"{_label(a, ing.cols[a])} against {_label(b, ing.cols[b])}",
            type="scatter", axis=[a], values=[b],
            grid={"row": row, "col": 6, "w": 6, "h": 4},
            why="Reveals whether the two move together or independently."))

    visuals = [v for v in visuals if v]
    if not visuals:
        return None

    outliers = [c for c in numerics if ing.cols[c].get("outlier_count", 0) > 0]

    return {
        "name": "Distribution and outliers",
        "audience": "Whoever has to explain a number that looks wrong",
        "answers": "How are values spread, and which records sit outside the norm?",
        "kpis": _distribution_kpis(ing, numerics[0]),
        "visuals": visuals,
        "slicers": ing.small_dims[:3],
        "notes": [
            "Power BI has no native box plot. Use a Python visual, or the free "
            "'Box and Whisker' visual from AppSource.",
        ] + ([f"{', '.join(outliers)} already show outliers in the profile, "
              "so start there."] if outliers else []),
    }


def _quality(ing: Ingredients, issues: List[Dict[str, Any]]) -> Dict[str, Any]:
    # every column, worst first, so the tile is never blank on clean data
    gappy = sorted([(c, i["null_pct"]) for c, i in ing.cols.items()],
                   key=lambda x: -x[1])[:10]
    clean = all(p == 0 for _, p in gappy)
    first_col = next(iter(ing.cols))

    return {
        "name": "Data quality and coverage",
        "audience": "The person who owns the pipeline",
        "answers": "Can I trust the numbers on the other pages?",
        "kpis": [
            (ing.tile(_spec(ing.table, measures=[{"col": "*", "agg": "count"}]),
                      label="Total records", why="Watch for sudden drops.") or {}),
            {"label": "Duplicate rows",
             "value": ing.meta.get("duplicate_rows", 0),
             "why": "Exact repeats inflate every total on the other pages.",
             "sql": (f'SELECT COUNT(*) - COUNT(DISTINCT "{first_col}") '
                     f'AS duplicate_rows FROM "{ing.table}"'),
             "dax": None, "spec": None},
            {"label": "Quality score",
             "value": ing.meta.get("quality_score", 0),
             "why": "Out of 100, from nulls, duplicates and constant columns.",
             "sql": None, "dax": None, "spec": None},
            {"label": "Columns profiled",
             "value": len(ing.cols),
             "why": f"{len(ing.dimensions)} dimensions, "
                    f"{len(ing.summable) + len(ing.averageable)} measures, "
                    f"{len(ing.dates)} dates.",
             "sql": None, "dax": None, "spec": None},
        ],
        "visuals": [
            {"title": "Missing values by column", "type": "bar_h",
             "axis": ["column"], "values": ["null_pct"],
             "grid": {"row": 2, "col": 0, "w": 6, "h": 4},
             "why": "One tall bar here invalidates a whole page elsewhere.",
             "sql": None, "dax": None, "spec": None,
             "static_data": [{"column": c, "null_pct": p} for c, p in gappy]},
            {"title": "Column inventory", "type": "table",
             "axis": ["column"], "values": ["nunique"],
             "grid": {"row": 2, "col": 6, "w": 6, "h": 4},
             "why": "A column with one distinct value cannot explain anything.",
             "sql": None, "dax": None, "spec": None,
             "static_data": [{"column": c, "type": i["dtype"], "role": i["role"],
                              "distinct": i["nunique"], "missing_pct": i["null_pct"]}
                             for c, i in ing.cols.items()]},
        ],
        "slicers": [],
        "notes": ([f"{len(issues)} issue(s) were flagged during profiling."]
                  if issues else
                  ["Nothing is missing in this dataset."
                   if clean else "No quality issues were flagged."]),
    }


# --------------------------------------------------------------------------
# running the blueprints
# --------------------------------------------------------------------------

CHART_ROW_CAP = 60


def _derive(kind: str, columns: List[str], rows: List[Dict[str, Any]]) -> Any:
    """
    Turn a small result set into one number.

    The last column is always the measure, because to_sql emits dimensions
    first and measures last.
    """
    if not rows or not columns:
        return None

    measure = columns[-1]
    label_col = columns[0] if len(columns) > 1 else None
    values = [r.get(measure) for r in rows
              if isinstance(r.get(measure), (int, float)) and not isinstance(r.get(measure), bool)]

    if kind == "row_count":
        return len(rows)

    # SQLite has no MEDIAN, so compute it from a value/count result set.
    # The histogram tile already fetches exactly that, so this costs nothing.
    if kind in ("median_from_counts", "p90_from_counts"):
        pairs = []
        for r in rows:
            value, count = r.get(columns[0]), r.get(measure)
            if isinstance(value, (int, float)) and isinstance(count, (int, float)):
                pairs.append((float(value), int(count)))
        if not pairs:
            return None
        pairs.sort()
        total_count = sum(c for _, c in pairs)
        target = total_count * (0.5 if kind == "median_from_counts" else 0.9)
        running = 0
        for value, count in pairs:
            running += count
            if running >= target:
                return round(value, 2)
        return round(pairs[-1][0], 2)
    if not values:
        return None

    if kind == "last_value":
        return values[-1]
    if kind == "first_value":
        return values[0]
    if kind == "mean":
        return round(sum(values) / len(values), 2)
    if kind == "change_pct":
        if len(values) < 2 or not values[0]:
            return None
        return round((values[-1] - values[0]) / abs(values[0]) * 100, 1)

    ranked = sorted(
        [(str(r.get(label_col)), r.get(measure)) for r in rows
         if isinstance(r.get(measure), (int, float))],
        key=lambda x: x[1], reverse=True) if label_col else []

    if kind == "peak_label":
        return ranked[0][0] if ranked else None
    if kind == "top_label":
        return ranked[0][0] if ranked else None

    total = sum(values)
    if kind == "top_share_pct":
        return round(ranked[0][1] / total * 100, 1) if ranked and total else None
    if kind == "range_ratio":
        lo = ranked[-1][1] if ranked else 0
        return round(ranked[0][1] / lo, 1) if ranked and lo else None
    if kind == "pareto_count":
        if not total:
            return None
        running, count = 0.0, 0
        for _, v in ranked:
            running += v
            count += 1
            if running / total >= 0.8:
                break
        return count
    return None


def execute_blueprints(blueprints: List[Dict[str, Any]], db_path: str,
                       max_rows: int = 500, timeout_s: float = 8.0) -> None:
    """
    Run every tile's query and attach the result in place.

    KPIs get a `value`. Visuals get `columns`, `rows` and a Plotly `figure`.
    Identical queries appear across blueprints, so results are cached by SQL
    and each distinct query runs exactly once.
    """
    from core.sql_executor import SQLExecutor
    from viz.chart_builder import build_figure

    executor = SQLExecutor(db_path, max_rows=max_rows, timeout_s=timeout_s)
    cache: Dict[str, Any] = {}

    def run(sql: str) -> Optional[Dict[str, Any]]:
        if sql in cache:
            return cache[sql]
        try:
            result = executor.execute(sql)
            payload = {"columns": result.columns, "rows": result.to_records()}
        except Exception as exc:
            log.warning("dashboard tile query failed: %s", exc)
            payload = None
        cache[sql] = payload
        return payload

    for bp in blueprints:
        for kpi in bp.get("kpis", []):
            if not kpi.get("sql"):
                continue
            payload = run(kpi["sql"])
            if not payload or not payload["rows"]:
                kpi["error"] = "no result"
                continue
            if kpi.get("derive"):
                kpi["value"] = _derive(kpi["derive"], payload["columns"],
                                       payload["rows"])
                if kpi["value"] is None:
                    kpi["error"] = "not enough data"
            else:
                first_col = payload["columns"][0]
                kpi["value"] = payload["rows"][0].get(first_col)
                kpi["value_column"] = first_col

        for vis in bp.get("visuals", []):
            if vis.get("static_data"):
                vis["columns"] = list(vis["static_data"][0].keys()) \
                    if vis["static_data"] else []
                vis["rows"] = vis["static_data"]
                continue
            if not vis.get("sql"):
                continue

            payload = run(vis["sql"])
            if not payload:
                vis["error"] = "query failed"
                continue

            vis["columns"] = payload["columns"]
            vis["rows"] = payload["rows"][:CHART_ROW_CAP]
            vis["row_count"] = len(payload["rows"])

            if vis.get("spec") and vis.get("type") != "table":
                try:
                    spec = AnalysisSpec.from_dict(vis["spec"])
                    vis["figure"] = build_figure(spec, vis["columns"], vis["rows"])
                except Exception as exc:
                    log.warning("dashboard figure failed for %s: %s",
                                vis.get("title"), exc)
                    vis["figure"] = None

    log.info("executed %d distinct dashboard queries", len(cache))


def apply_cross_filter(blueprints: List[Dict[str, Any]],
                       filters: List[Dict[str, Any]],
                       schema: Dict[str, Any], db_path: str,
                       max_rows: int = 500, timeout_s: float = 8.0
                       ) -> List[Dict[str, Any]]:
    """
    Power BI style cross filtering.

    Clicking a bar sends the selection here. Every tile's spec gets the extra
    filter, the SQL is regenerated and everything reruns, so KPIs, charts and
    tables all move together.

    The original blueprints are never mutated, so clearing a selection is just
    a matter of returning the unfiltered set.
    """
    import copy

    if not filters:
        return blueprints

    out = copy.deepcopy(blueprints)
    applied, skipped = 0, 0

    for bp in out:
        for tile in list(bp.get("kpis", [])) + list(bp.get("visuals", [])):
            base_spec = tile.get("spec")
            if not base_spec:
                continue

            merged = dict(base_spec)
            merged["filters"] = list(base_spec.get("filters") or []) + filters

            try:
                spec = AnalysisSpec.from_dict(merged)
            except Exception:
                skipped += 1
                continue

            errors = validate(spec, schema)
            if errors:
                # the filter column does not belong to this tile's table
                log.debug("skipping cross filter on %s: %s",
                          tile.get("label") or tile.get("title"), errors)
                skipped += 1
                continue

            try:
                tile["sql"] = to_sql(spec)
                tile["spec"] = spec.to_dict()
                applied += 1
            except Exception as exc:
                log.warning("cross filter sql failed: %s", exc)
                skipped += 1

    execute_blueprints(out, db_path, max_rows=max_rows, timeout_s=timeout_s)

    for bp in out:
        bp["active_filters"] = filters

    log.info("cross filter applied to %d tiles, %d skipped", applied, skipped)
    return out


# --------------------------------------------------------------------------
# main entry point
# --------------------------------------------------------------------------

def build_dashboards(profile: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every dashboard blueprint this dataset can support, best first."""
    schema = profile.get("schema", {})
    tables_meta = profile.get("tables", {})
    issues = profile.get("issues", [])
    if not schema:
        return []

    # build against the largest table, which is almost always the fact table
    table = max(schema.keys(), key=lambda t: tables_meta.get(t, {}).get("rows", 0))
    ing = Ingredients(table, schema[table], tables_meta.get(table, {}), schema)

    blueprints: List[Dict[str, Any]] = []
    for builder in (_executive, _trend, _segment, _distribution):
        try:
            bp = builder(ing)
        except Exception as exc:
            log.warning("blueprint %s failed: %s", builder.__name__, exc)
            bp = None
        if bp:
            blueprints.append(bp)

    blueprints.append(_quality(ing, [i for i in issues if i.get("table") == table]))

    for bp in blueprints:
        bp["table"] = table
        bp["grid_columns"] = GRID_COLS
        bp["tile_count"] = len(bp["kpis"]) + len(bp["visuals"])

    log.info("built %d dashboard blueprints for %s", len(blueprints), table)
    return blueprints