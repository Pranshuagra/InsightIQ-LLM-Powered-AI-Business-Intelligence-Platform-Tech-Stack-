"""
agents/question_gen.py
----------------------
Profile -> a ranked list of questions this dataset can actually answer.

Template driven, so every suggestion is guaranteed answerable. No LLM call,
which means this runs instantly right after upload.
"""

from __future__ import annotations

from typing import Any, Dict, List

CATEGORY_ORDER = ["overview", "trend", "comparison", "ranking",
                  "distribution", "relationship", "quality"]


def _label(col: str, info: Dict[str, Any]) -> str:
    return (info.get("original_name") or col).replace("_", " ")


def generate_questions(profile: Dict[str, Any], limit: int = 24) -> List[Dict[str, Any]]:
    schema = profile.get("schema", {})
    tables_meta = profile.get("tables", {})
    relations = profile.get("relations", [])
    out: List[Dict[str, Any]] = []

    for table, cols in schema.items():
        meta = tables_meta.get(table, {})
        measures = [c for c, i in cols.items() if i["role"] == "measure"]
        dims = [c for c, i in cols.items() if i["role"] == "dimension"
                and 1 < i["nunique"] <= 60]
        dates = [c for c, i in cols.items() if i["role"] == "timestamp"]
        rows = meta.get("rows", 0)

        # ---- overview ----
        out.append({
            "question": f"How many records are in {table} and what does each row represent?",
            "category": "overview", "table": table, "score": 100,
        })

        # ---- single measure totals ----
        for m in measures[:4]:
            out.append({
                "question": f"What is the total {_label(m, cols[m])}?",
                "category": "overview", "table": table, "score": 92,
            })

        # ---- trend ----
        for d in dates[:2]:
            span = cols[d].get("span_days", 0)
            grain = "month" if span > 90 else "day"
            for m in measures[:2]:
                out.append({
                    "question": f"How has {_label(m, cols[m])} changed by {grain}?",
                    "category": "trend", "table": table, "score": 95,
                })
            if measures:
                out.append({
                    "question": f"Which {grain} had the highest {_label(measures[0], cols[measures[0]])}?",
                    "category": "trend", "table": table, "score": 84,
                })

        # ---- comparison and ranking ----
        for dim in dims[:4]:
            for m in measures[:2]:
                out.append({
                    "question": f"What is the {_label(m, cols[m])} by {_label(dim, cols[dim])}?",
                    "category": "comparison", "table": table,
                    "score": 90 - cols[dim]["nunique"] * 0.1,
                })
            if measures and cols[dim]["nunique"] > 5:
                out.append({
                    "question": (f"Which are the top 10 {_label(dim, cols[dim])} values "
                                 f"by {_label(measures[0], cols[measures[0]])}?"),
                    "category": "ranking", "table": table, "score": 88,
                })
            if not measures:
                out.append({
                    "question": f"How many records fall under each {_label(dim, cols[dim])}?",
                    "category": "comparison", "table": table, "score": 80,
                })

        # ---- two dimensions ----
        if len(dims) >= 2 and measures:
            out.append({
                "question": (f"How does {_label(measures[0], cols[measures[0]])} break down "
                             f"across {_label(dims[0], cols[dims[0]])} and "
                             f"{_label(dims[1], cols[dims[1]])}?"),
                "category": "comparison", "table": table, "score": 82,
            })

        # ---- distribution and anomaly ----
        for m in measures[:2]:
            out.append({
                "question": f"What does the distribution of {_label(m, cols[m])} look like?",
                "category": "distribution", "table": table, "score": 74,
            })
            if cols[m].get("outlier_count", 0) > 0:
                out.append({
                    "question": f"Which records have unusually high {_label(m, cols[m])}?",
                    "category": "distribution", "table": table, "score": 78,
                })

        # ---- relationship ----
        if len(measures) >= 2:
            out.append({
                "question": (f"Is there a relationship between {_label(measures[0], cols[measures[0]])} "
                             f"and {_label(measures[1], cols[measures[1]])}?"),
                "category": "relationship", "table": table, "score": 70,
            })

        # ---- quality ----
        gappy = [c for c, i in cols.items() if i["null_pct"] > 10]
        if gappy:
            out.append({
                "question": f"Which records are missing {_label(gappy[0], cols[gappy[0]])}?",
                "category": "quality", "table": table, "score": 66,
            })
        if meta.get("duplicate_rows"):
            out.append({
                "question": f"Which rows in {table} are exact duplicates?",
                "category": "quality", "table": table, "score": 64,
            })

    # ---- cross-table ----
    for rel in relations[:3]:
        out.append({
            "question": (f"How does {rel['left_table']} compare when joined to "
                         f"{rel['right_table']} on {rel['left_col']}?"),
            "category": "relationship", "table": rel["left_table"], "score": 86,
        })

    # dedupe, sort, trim
    seen, unique = set(), []
    for q in sorted(out, key=lambda x: -x["score"]):
        key = q["question"].lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(q)

    return unique[:limit]


def group_by_category(questions: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    grouped: Dict[str, List[str]] = {}
    for q in questions:
        grouped.setdefault(q["category"], []).append(q["question"])
    return {c: grouped[c] for c in CATEGORY_ORDER if c in grouped}