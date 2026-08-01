"""
report/charts.py
----------------
Chart images for the PDF.

The web UI uses Plotly, but Plotly's image export now needs a headless
Chrome, which is a heavy dependency to force on anyone running this
locally. Matplotlib renders the same data to PNG with no system
dependencies at all, so the PDF path uses that instead.

Both paths read the same spec and the same rows, so the picture in the
PDF matches the picture on screen.
"""

from __future__ import annotations

import io
import logging
from typing import Any, Dict, List, Optional

import matplotlib
matplotlib.use("Agg")  # no display needed, must be set before pyplot
import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter

log = logging.getLogger(__name__)

PALETTE = ["#14675a", "#a3620c", "#2f5670", "#7d3f5e", "#4f6b33",
           "#96502a", "#3a5478", "#6b6042"]
INK = "#15222b"
GRID = "#e0e4dd"

plt.rcParams.update({
    "font.size": 8,
    "axes.edgecolor": GRID,
    "axes.labelcolor": INK,
    "text.color": INK,
    "xtick.color": INK,
    "ytick.color": INK,
    "axes.grid": True,
    "grid.color": GRID,
    "grid.linewidth": 0.6,
    "figure.facecolor": "white",
    "axes.facecolor": "white",
    "savefig.facecolor": "white",
})


def _short(v: Any, limit: int = 18) -> str:
    text = str(v)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _compact(value: float, _pos=None) -> str:
    for cutoff, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(value) >= cutoff:
            return f"{value / cutoff:,.1f}{suffix}"
    return f"{value:,.0f}"


def _finish(fig, ax=None) -> bytes:
    if ax is not None:
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
    fig.tight_layout(pad=0.7)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=170, bbox_inches="tight")
    plt.close(fig)
    buf.seek(0)
    return buf.read()


def render(spec: Dict[str, Any], columns: List[str], rows: List[Dict[str, Any]],
           chart_type: str, width: float = 6.0, height: float = 2.9
           ) -> Optional[bytes]:
    """
    Returns PNG bytes, or None when this result is better shown as a table.
    """
    if not rows or not columns:
        return None

    try:
        return _render(spec, columns, rows, chart_type, width, height)
    except Exception as exc:
        log.warning("pdf chart failed (%s): %s", chart_type, exc)
        plt.close("all")
        return None


def _render(spec, columns, rows, chart_type, width, height) -> Optional[bytes]:
    measures = [m["alias"] for m in spec.get("measures") or []]
    dims = [d["alias"] for d in spec.get("dimensions") or []]
    grain_key = None
    if spec.get("time_grain") and spec.get("date_col"):
        date_col = str(spec["date_col"]).split(".")[-1]
        grain_key = f"{date_col}_{spec['time_grain']}"
        if grain_key not in columns:
            grain_key = columns[0]

    if chart_type in ("table", "kpi") or not measures:
        return None

    measure = measures[0]
    values = [r.get(measure) for r in rows]
    if not any(isinstance(v, (int, float)) for v in values):
        return None

    fig, ax = plt.subplots(figsize=(width, height))
    ax.yaxis.set_major_formatter(FuncFormatter(_compact))

    # ---------------- time series ----------------
    if chart_type in ("line", "column") and grain_key:
        labels = [str(r.get(grain_key)) for r in rows]
        ax.plot(labels, values, color=PALETTE[0], linewidth=1.8,
                marker="o", markersize=3)
        ax.fill_between(range(len(values)), values, alpha=0.07, color=PALETTE[0])
        _thin_xticks(ax, labels)
        ax.set_ylabel(measure.replace("_", " "))
        return _finish(fig, ax)

    if chart_type == "multi_line" and grain_key and dims:
        series: Dict[Any, Dict[str, List]] = {}
        for r in rows:
            key = r.get(dims[0])
            series.setdefault(key, {"x": [], "y": []})
            series[key]["x"].append(str(r.get(grain_key)))
            series[key]["y"].append(r.get(measure))
        for i, (key, data) in enumerate(series.items()):
            ax.plot(data["x"], data["y"], linewidth=1.5, marker="o",
                    markersize=2.5, color=PALETTE[i % len(PALETTE)],
                    label=_short(key, 14))
        ax.legend(fontsize=6, frameon=False, ncol=min(4, len(series)))
        all_labels = sorted({str(r.get(grain_key)) for r in rows})
        _thin_xticks(ax, all_labels)
        ax.set_ylabel(measure.replace("_", " "))
        return _finish(fig, ax)

    # ---------------- categorical ----------------
    if chart_type == "pie" and dims:
        plt.close(fig)
        fig, ax = plt.subplots(figsize=(width, height))
        labels = [_short(r.get(dims[0]), 16) for r in rows]
        ax.pie(values, labels=labels, autopct="%1.0f%%",
               colors=PALETTE[: len(values)], startangle=90,
               wedgeprops={"width": 0.55, "edgecolor": "white"},
               textprops={"fontsize": 7})
        ax.axis("equal")
        return _finish(fig)

    if chart_type == "bar_h" and dims:
        labels = [_short(r.get(dims[0]), 24) for r in rows]
        ax.barh(labels, values, color=PALETTE[0], height=0.68)
        ax.invert_yaxis()
        ax.xaxis.set_major_formatter(FuncFormatter(_compact))
        ax.set_xlabel(measure.replace("_", " "))
        return _finish(fig, ax)

    if chart_type == "grouped_bar" and len(dims) >= 2:
        outer = sorted({str(r.get(dims[0])) for r in rows})
        inner = sorted({str(r.get(dims[1])) for r in rows})
        index = {(str(r.get(dims[0])), str(r.get(dims[1]))): r.get(measure)
                 for r in rows}
        span = 0.8 / max(len(inner), 1)
        for i, key in enumerate(inner):
            xs = [j + i * span for j in range(len(outer))]
            ys = [index.get((o, key), 0) or 0 for o in outer]
            ax.bar(xs, ys, width=span, color=PALETTE[i % len(PALETTE)],
                   label=_short(key, 14))
        ax.set_xticks([j + 0.4 - span / 2 for j in range(len(outer))])
        ax.set_xticklabels([_short(o, 12) for o in outer], rotation=0)
        ax.legend(fontsize=6, frameon=False, ncol=min(4, len(inner)))
        ax.set_ylabel(measure.replace("_", " "))
        return _finish(fig, ax)

    if chart_type == "heatmap" and len(dims) >= 2:
        row_keys = sorted({str(r.get(dims[0])) for r in rows})
        col_keys = sorted({str(r.get(dims[1])) for r in rows})
        index = {(str(r.get(dims[0])), str(r.get(dims[1]))): r.get(measure)
                 for r in rows}
        grid = [[index.get((rk, ck)) or 0 for ck in col_keys] for rk in row_keys]
        image = ax.imshow(grid, cmap="YlGnBu", aspect="auto")
        ax.set_xticks(range(len(col_keys)))
        ax.set_xticklabels([_short(c, 12) for c in col_keys], rotation=30,
                           ha="right")
        ax.set_yticks(range(len(row_keys)))
        ax.set_yticklabels([_short(r, 16) for r in row_keys])
        ax.grid(False)
        fig.colorbar(image, ax=ax, shrink=0.75,
                     format=FuncFormatter(_compact))
        return _finish(fig)

    if chart_type == "histogram" and dims:
        centres = [r.get(dims[0]) for r in rows]
        weights = values
        pairs = [(c, w) for c, w in zip(centres, weights)
                 if isinstance(c, (int, float)) and isinstance(w, (int, float))]
        if not pairs:
            plt.close(fig)
            return None
        ax.hist([c for c, _ in pairs], bins=min(30, len(pairs)),
                weights=[w for _, w in pairs], color=PALETTE[0])
        ax.set_xlabel(dims[0].replace("_", " "))
        ax.set_ylabel("records")
        ax.xaxis.set_major_formatter(FuncFormatter(_compact))
        return _finish(fig, ax)

    if chart_type == "scatter" and len(measures) >= 2:
        xs = [r.get(measures[0]) for r in rows]
        ys = [r.get(measures[1]) for r in rows]
        ax.scatter(xs, ys, color=PALETTE[0], s=18, alpha=0.75)
        ax.set_xlabel(measures[0].replace("_", " "))
        ax.set_ylabel(measures[1].replace("_", " "))
        ax.xaxis.set_major_formatter(FuncFormatter(_compact))
        return _finish(fig, ax)

    # ---------------- default: vertical bars ----------------
    if dims:
        labels = [_short(r.get(dims[0]), 14) for r in rows[:25]]
        ax.bar(labels, values[:25], color=PALETTE[0], width=0.68)
        if max((len(l) for l in labels), default=0) > 6:
            plt.setp(ax.get_xticklabels(), rotation=30, ha="right")
        ax.set_ylabel(measure.replace("_", " "))
        return _finish(fig, ax)

    plt.close(fig)
    return None


def _thin_xticks(ax, labels: List[str], target: int = 10) -> None:
    """Keep date axes readable when there are many periods."""
    step = max(1, len(labels) // target)
    ax.set_xticks(range(0, len(labels), step))
    ax.set_xticklabels([labels[i] for i in range(0, len(labels), step)],
                       rotation=30, ha="right")