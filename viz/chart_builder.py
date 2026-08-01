"""
viz/chart_builder.py
--------------------
Spec + result table -> Plotly figure. Rule-based, no LLM.

The decision table lives in choose_chart(). It reads the shape of the
result, not the wording of the question, which is why it is reliable.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from core.spec import AnalysisSpec

log = logging.getLogger(__name__)

PALETTE = ["#1B6E5F", "#B4690E", "#2F6D9E", "#8A4B6E", "#5C7A3F",
           "#A8562C", "#3F5E8C", "#77694A"]


def choose_chart(spec: AnalysisSpec, columns: List[str], row_count: int) -> str:
    """Return a chart type name. See the table in the project README."""
    n_measures = len(spec.measures)
    n_dims = len(spec.dimensions)
    has_time = bool(spec.time_grain and spec.date_col)

    if not spec.measures:
        return "table"

    if has_time:
        if n_dims == 0:
            return "line"
        if n_dims == 1:
            return "multi_line"
        return "table"

    if n_dims == 0:
        return "kpi"

    if n_dims == 1:
        if spec.intent == "distribution":
            return "histogram"
        if row_count <= 6 and n_measures == 1 and spec.intent != "ranking":
            return "pie"
        if row_count > 12:
            return "bar_h"
        return "bar"

    if n_dims == 2:
        return "grouped_bar" if row_count <= 40 else "heatmap"

    return "table"


def _rows_to_cols(rows: List[Dict[str, Any]], key: str) -> List[Any]:
    return [r.get(key) for r in rows]


def build_figure(spec: AnalysisSpec, columns: List[str],
                 rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    Returns a Plotly figure dict ({"data": [...], "layout": {...}}) that the
    frontend renders with Plotly.newPlot. Returns None for table/kpi output.
    """
    if not rows:
        return None

    chart = choose_chart(spec, columns, len(rows))
    if chart in ("table", "kpi"):
        return None

    measures = [m.alias for m in spec.measures]
    dims = [d.alias for d in spec.dimensions]
    time_key = spec.grain_alias

    layout: Dict[str, Any] = {
        "margin": {"t": 30, "r": 20, "b": 60, "l": 70},
        "hovermode": "closest",
        "paper_bgcolor": "rgba(0,0,0,0)",
        "plot_bgcolor": "rgba(0,0,0,0)",
        "font": {"family": "Segoe UI, system-ui, sans-serif", "size": 12},
        "colorway": PALETTE,
        "showlegend": len(measures) > 1,
    }

    # ---------------- time series ----------------
    if chart == "line":
        x = _rows_to_cols(rows, time_key)
        data = [{
            "type": "scatter", "mode": "lines+markers",
            "name": m, "x": x, "y": _rows_to_cols(rows, m),
            "line": {"width": 2},
        } for m in measures]
        layout["xaxis"] = {"title": {"text": time_key}}
        layout["yaxis"] = {"title": {"text": measures[0]}}
        return {"data": data, "layout": layout}

    if chart == "multi_line":
        dim = dims[0]
        measure = measures[0]
        series: Dict[Any, Dict[str, List]] = {}
        for r in rows:
            key = r.get(dim)
            series.setdefault(key, {"x": [], "y": []})
            series[key]["x"].append(r.get(time_key))
            series[key]["y"].append(r.get(measure))
        data = [{
            "type": "scatter", "mode": "lines+markers", "name": str(k),
            "x": v["x"], "y": v["y"], "line": {"width": 2},
        } for k, v in series.items()]
        layout["showlegend"] = True
        layout["xaxis"] = {"title": {"text": time_key}}
        layout["yaxis"] = {"title": {"text": measure}}
        return {"data": data, "layout": layout}

    # ---------------- categorical ----------------
    if chart in ("bar", "bar_h"):
        dim = dims[0]
        horizontal = chart == "bar_h"
        labels = [str(v) for v in _rows_to_cols(rows, dim)]
        data = []
        for m in measures:
            values = _rows_to_cols(rows, m)
            data.append({
                "type": "bar", "name": m,
                "x": values if horizontal else labels,
                "y": labels if horizontal else values,
                "orientation": "h" if horizontal else "v",
            })
        if horizontal:
            layout["margin"]["l"] = 160
            layout["yaxis"] = {"automargin": True, "autorange": "reversed"}
            layout["height"] = max(320, 26 * len(rows))
        else:
            layout["xaxis"] = {"title": {"text": dim}, "automargin": True}
            layout["yaxis"] = {"title": {"text": measures[0]}}
        return {"data": data, "layout": layout}

    if chart == "pie":
        dim, measure = dims[0], measures[0]
        return {
            "data": [{
                "type": "pie", "hole": 0.45,
                "labels": [str(v) for v in _rows_to_cols(rows, dim)],
                "values": _rows_to_cols(rows, measure),
                "textinfo": "label+percent",
            }],
            "layout": {**layout, "showlegend": True},
        }

    if chart == "grouped_bar":
        outer, inner = dims[0], dims[1]
        measure = measures[0]
        groups: Dict[Any, Dict[str, List]] = {}
        for r in rows:
            key = r.get(inner)
            groups.setdefault(key, {"x": [], "y": []})
            groups[key]["x"].append(str(r.get(outer)))
            groups[key]["y"].append(r.get(measure))
        data = [{"type": "bar", "name": str(k), "x": v["x"], "y": v["y"]}
                for k, v in groups.items()]
        layout.update({"barmode": "group", "showlegend": True,
                       "xaxis": {"title": {"text": outer}, "automargin": True},
                       "yaxis": {"title": {"text": measure}}})
        return {"data": data, "layout": layout}

    if chart == "heatmap":
        row_dim, col_dim = dims[0], dims[1]
        measure = measures[0]
        row_keys = sorted({str(r.get(row_dim)) for r in rows})
        col_keys = sorted({str(r.get(col_dim)) for r in rows})
        index = {(str(r.get(row_dim)), str(r.get(col_dim))): r.get(measure) for r in rows}
        z = [[index.get((rk, ck)) for ck in col_keys] for rk in row_keys]
        layout.update({"xaxis": {"title": {"text": col_dim}},
                       "yaxis": {"title": {"text": row_dim}}})
        return {
            "data": [{"type": "heatmap", "z": z, "x": col_keys, "y": row_keys,
                      "colorscale": "Teal", "hoverongaps": False}],
            "layout": layout,
        }

    if chart == "histogram":
        measure = measures[0]
        return {
            "data": [{"type": "histogram", "x": _rows_to_cols(rows, measure),
                      "nbinsx": 30}],
            "layout": {**layout, "xaxis": {"title": {"text": measure}},
                       "yaxis": {"title": {"text": "count"}}},
        }

    return None


def alternative_charts(spec: AnalysisSpec, row_count: int) -> List[Dict[str, str]]:
    """Other chart types that would also work, shown as suggestions in the UI."""
    primary = choose_chart(spec, [], row_count)
    options = {
        "line": [("bar", "Compare individual periods side by side"),
                 ("area", "Emphasise cumulative volume over time")],
        "bar": [("bar_h", "Better when category names are long"),
                ("pie", "Only if you want share of total and have few categories")],
        "bar_h": [("bar", "Vertical version, fine for short labels"),
                  ("treemap", "Shows share of total alongside rank")],
        "pie": [("bar", "Easier to read exact values"),
                ("donut", "Same data with a centre label")],
        "multi_line": [("grouped_bar", "Better for a handful of periods"),
                       ("heatmap", "Better when there are many categories")],
        "grouped_bar": [("stacked_bar", "Emphasises the total per group"),
                        ("heatmap", "Better when the grid gets dense")],
        "heatmap": [("grouped_bar", "Better when one dimension has few values")],
        "histogram": [("box", "Shows quartiles and outliers explicitly"),
                      ("violin", "Shows the full shape of the distribution")],
        "kpi": [("gauge", "Adds a target to compare against")],
    }
    return [{"type": t, "why": why} for t, why in options.get(primary, [])]