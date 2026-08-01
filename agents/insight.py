"""
agents/insight.py
-----------------
Result table -> deep, specific findings.

The important design choice: statistics are computed in Python first, then
handed to the model as facts. A language model asked to eyeball a table will
guess at shares and growth rates. Given the numbers, it only has to explain
what they mean, which is what it is actually good at.
"""

from __future__ import annotations

import logging
import statistics
from typing import Any, Callable, Dict, List, Optional

from agents.planner import extract_json
from core.spec import AnalysisSpec

log = logging.getLogger(__name__)

MAX_ROWS_TO_LLM = 40


def _fmt(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return str(v)
    if isinstance(v, float):
        if abs(v) >= 1_000_000:
            return f"{v/1_000_000:,.2f}M"
        return f"{v:,.2f}".rstrip("0").rstrip(".")
    if isinstance(v, int):
        return f"{v:,}"
    return str(v)


def _numeric(values: List[Any]) -> List[float]:
    return [float(v) for v in values
            if isinstance(v, (int, float)) and not isinstance(v, bool)]


# --------------------------------------------------------------------------
# deterministic statistics
# --------------------------------------------------------------------------

def compute_stats(spec: AnalysisSpec, columns: List[str],
                  rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Everything the model should not have to work out for itself."""
    stats: Dict[str, Any] = {"row_count": len(rows)}
    if not rows or not spec.measures:
        return stats

    measure = spec.measures[0].alias
    values = _numeric([r.get(measure) for r in rows])
    if not values:
        return stats

    total = sum(values)
    stats["measure"] = measure
    stats["total"] = total
    stats["mean"] = total / len(values)
    stats["median"] = statistics.median(values)
    stats["min"] = min(values)
    stats["max"] = max(values)
    if len(values) > 1:
        sd = statistics.pstdev(values)
        stats["stdev"] = sd
        mean = total / len(values)
        stats["spread_ratio"] = round(sd / mean, 3) if mean else None

    # ---- categorical breakdown ----
    label_key = spec.grain_alias or (
        spec.dimensions[0].alias if spec.dimensions else None)

    if label_key and len(rows) > 1:
        pairs = [(str(r.get(label_key)), float(r.get(measure)))
                 for r in rows
                 if isinstance(r.get(measure), (int, float))
                 and not isinstance(r.get(measure), bool)]
        ranked = sorted(pairs, key=lambda x: x[1], reverse=True)

        if ranked:
            stats["categories"] = len(ranked)
            stats["top"] = {
                "label": ranked[0][0], "value": ranked[0][1],
                "share_pct": round(ranked[0][1] / total * 100, 1) if total else None,
            }
            stats["bottom"] = {
                "label": ranked[-1][0], "value": ranked[-1][1],
                "share_pct": round(ranked[-1][1] / total * 100, 1) if total else None,
            }
            if ranked[-1][1]:
                stats["top_to_bottom_ratio"] = round(ranked[0][1] / ranked[-1][1], 1)
            stats["gap"] = ranked[0][1] - ranked[-1][1]

            if len(ranked) >= 3 and total:
                stats["top3_share_pct"] = round(
                    sum(v for _, v in ranked[:3]) / total * 100, 1)

            # how many categories make up 80 percent of the total
            if total > 0:
                running, pareto = 0.0, 0
                for _, v in ranked:
                    running += v
                    pareto += 1
                    if running / total >= 0.8:
                        break
                stats["categories_for_80pct"] = pareto
                stats["concentrated"] = pareto <= max(1, len(ranked) // 4)

            zeros = [k for k, v in pairs if v == 0]
            negatives = [k for k, v in pairs if v < 0]
            if zeros:
                stats["zero_categories"] = zeros[:5]
            if negatives:
                stats["negative_categories"] = negatives[:5]

    # ---- time series ----
    if spec.time_grain and spec.grain_alias and len(rows) > 2:
        series = [(str(r.get(spec.grain_alias)), float(r.get(measure)))
                  for r in rows
                  if isinstance(r.get(measure), (int, float))
                  and not isinstance(r.get(measure), bool)]
        series.sort(key=lambda x: x[0])

        if len(series) > 2:
            first_label, first_val = series[0]
            last_label, last_val = series[-1]
            stats["period_first"] = {"label": first_label, "value": first_val}
            stats["period_last"] = {"label": last_label, "value": last_val}
            if first_val:
                stats["change_pct"] = round(
                    (last_val - first_val) / abs(first_val) * 100, 1)

            peak = max(series, key=lambda x: x[1])
            trough = min(series, key=lambda x: x[1])
            stats["peak"] = {"label": peak[0], "value": peak[1]}
            stats["trough"] = {"label": trough[0], "value": trough[1]}

            n = len(series)
            xs, ys = list(range(n)), [v for _, v in series]
            mean_x, mean_y = sum(xs) / n, sum(ys) / n
            denom = sum((x - mean_x) ** 2 for x in xs)
            slope = (sum((x - mean_x) * (y - mean_y)
                         for x, y in zip(xs, ys)) / denom) if denom else 0
            stats["trend"] = ("rising" if slope > 0 else
                              "falling" if slope < 0 else "flat")
            stats["slope_per_period"] = round(slope, 2)

            moves = [(series[i][0], series[i][1] - series[i - 1][1])
                     for i in range(1, n)]
            biggest = max(moves, key=lambda x: abs(x[1]))
            stats["largest_swing"] = {"period": biggest[0], "change": biggest[1]}

    return stats


def _render_stats(stats: Dict[str, Any]) -> str:
    lines = []
    for key, value in stats.items():
        if isinstance(value, dict):
            lines.append(f"{key}: " + ", ".join(f"{k}={_fmt(v)}"
                                                for k, v in value.items()))
        elif isinstance(value, list):
            lines.append(f"{key}: " + ", ".join(str(v) for v in value))
        else:
            lines.append(f"{key}: {_fmt(value)}")
    return "\n".join(lines)


def _render_table(columns: List[str], rows: List[Dict[str, Any]],
                  limit: int = MAX_ROWS_TO_LLM) -> str:
    lines = [" | ".join(columns)]
    for r in rows[:limit]:
        lines.append(" | ".join(_fmt(r.get(c)) for c in columns))
    return "\n".join(lines)


# --------------------------------------------------------------------------
# prompt
# --------------------------------------------------------------------------

SYSTEM_PROMPT = """You are a senior data analyst writing the commentary that sits
under a chart in a BI report. Your reader is a manager who will act on what you
write, so vagueness costs them money.

You receive the question, the analysis performed, precomputed statistics, and
the result table. Return JSON only:

{
  "headline": "<one sentence, the single most important finding, with the number in it>",
  "narrative": "<two or three full paragraphs, separated by \\n\\n. See below.>",
  "findings": ["<3 to 5 observations, each containing a specific number>"],
  "why": "<the most plausible explanation, stated as a hypothesis>",
  "problem": {
    "summary": "<what is wrong, in one sentence>",
    "evidence": "<the specific numbers that prove it>",
    "impact": "<what it costs the business if nothing changes>"
  },
  "solution": {
    "summary": "<the recommended course of action, in one sentence>",
    "steps": ["<3 to 4 concrete actions, each naming a column, segment or metric>"],
    "expected_outcome": "<what should improve, and how you would measure it>"
  },
  "caveats": ["<0 to 2 things this result does not prove>"]
}

THE NARRATIVE
This is the part people actually read. Write it as flowing prose, not bullets.

Paragraph one states what the data shows. Lead with the biggest number, then
give it context by comparing it to something else in the result: the runner up,
the average, the first period. A number alone means nothing; a number next to
another number means everything.

Paragraph two explains what is driving the pattern and why it matters. Be
explicit about what is a fact from the data and what is your inference. Say
"the data shows" for the former and "this likely reflects" for the latter.
Never present a guess as a finding.

Paragraph three, when there is a problem worth acting on, explains what to do
and what should change as a result. If the result looks healthy, use this
paragraph to say what to monitor instead, and at what threshold to worry.

WHEN THERE IS NO PROBLEM
Set "problem" to null. Do not manufacture a crisis to sound useful. A result
that looks healthy is a legitimate finding, and saying so plainly builds more
trust than inventing a risk.

RULES
- Use the precomputed statistics. Never recalculate or estimate.
- Every claim in the narrative needs a number behind it.
- Plain language. No jargon, no hedging, no filler openers like "In summary".
- Never invent a currency symbol or unit that is not in the column name.
- Never describe the chart. Describe what the data says.
- Sentences under 30 words. Paragraphs under 5 sentences.

Output JSON only."""

USER_TEMPLATE = """QUESTION
{question}

ANALYSIS PERFORMED
{summary}

PRECOMPUTED FACTS
{stats}

RESULT TABLE ({row_count} rows{truncation})
{table}

Return the JSON commentary."""


# --------------------------------------------------------------------------
# fallback
# --------------------------------------------------------------------------

def _shape(headline, narrative, findings, why=None, problem=None,
           solution=None, caveats=None) -> Dict[str, Any]:
    return {"headline": headline, "narrative": narrative,
            "findings": findings or [], "why": why, "problem": problem,
            "solution": solution, "caveats": caveats or []}


def fallback_insight(spec: AnalysisSpec, columns: List[str],
                     rows: List[Dict[str, Any]],
                     stats: Dict[str, Any]) -> Dict[str, Any]:
    """
    Used when no model is configured, or when the model call fails.
    Written from the precomputed statistics, so it is still specific.
    """
    if not rows:
        return _shape(
            "The query returned no rows.",
            "No records matched the filters that were applied. Either the "
            "combination of conditions is too narrow, or the data does not "
            "cover this case at all.\n\nRemove one filter at a time and rerun. "
            "The filter that brings rows back is the one that was wrong.",
            ["No records matched the filters that were applied."],
            problem={"summary": "The filters exclude every record.",
                     "evidence": "Zero rows returned.",
                     "impact": "This question cannot be answered as asked."},
            solution={"summary": "Loosen the filters one at a time.",
                      "steps": ["Drop the most specific filter and rerun.",
                                "Check the column's actual values in the dictionary.",
                                "Confirm date filters match the range in the data."],
                      "expected_outcome": "A non-empty result you can interpret."})

    top, bottom = stats.get("top"), stats.get("bottom")
    measure_name = (stats.get("measure") or "the measure").replace("_", " ")

    if stats.get("trend"):
        direction = stats["trend"]
        change = stats.get("change_pct", 0)
        first, last = stats["period_first"], stats["period_last"]
        peak, trough = stats["peak"], stats["trough"]
        falling = direction == "falling"

        para1 = (f"The measure moved from {_fmt(first['value'])} in "
                 f"{first['label']} to {_fmt(last['value'])} in {last['label']}, "
                 f"a change of {change}%. The series is {direction} overall.")
        para2 = (f"The high point was {_fmt(peak['value'])} in {peak['label']} and "
                 f"the low was {_fmt(trough['value'])} in {trough['label']}. "
                 f"The average period sits at {_fmt(stats.get('mean'))}, so the "
                 f"peak is well clear of the norm rather than typical.")
        swing = stats.get("largest_swing")
        para3 = (f"The sharpest single move was in {swing['period']}, a change of "
                 f"{_fmt(swing['change'])} against the period before. That one "
                 f"period is worth investigating before drawing conclusions from "
                 f"the overall direction." if swing else
                 "Split this series by a category to see which segment drives it.")

        return _shape(
            f"The measure is {direction}, changing {change}% from "
            f"{first['label']} to {last['label']}.",
            f"{para1}\n\n{para2}\n\n{para3}",
            [f"Peak was {_fmt(peak['value'])} in {peak['label']}.",
             f"Lowest was {_fmt(trough['value'])} in {trough['label']}.",
             f"Average per period is {_fmt(stats.get('mean'))}."],
            problem=({"summary": f"{measure_name} is declining.",
                      "evidence": f"Down {abs(change)}% from {first['label']} "
                                  f"to {last['label']}.",
                      "impact": "If the slope holds, the next period lands lower again."}
                     if falling and abs(change) > 5 else None),
            solution={"summary": "Find which segment is moving the total.",
                      "steps": ["Split this series by your main dimension.",
                                f"Compare {peak['label']} against {trough['label']} "
                                f"on that split.",
                                "Check whether record volume moved with the value, "
                                "or only the value changed."],
                      "expected_outcome": "You will know if this is broad or "
                                          "isolated to one segment."})

    if top and bottom:
        share = top.get("share_pct")
        ratio = stats.get("top_to_bottom_ratio")
        pareto = stats.get("categories_for_80pct")
        total = stats.get("categories")

        findings = [
            f"{top['label']} leads at {_fmt(top['value'])}, {share}% of the total.",
            f"{bottom['label']} is lowest at {_fmt(bottom['value'])}.",
        ]
        if ratio:
            findings.append(f"The leader is {ratio}x the smallest category.")
        if pareto and total:
            findings.append(f"{pareto} of {total} categories make up 80% of the total.")

        para1 = (f"{top['label']} accounts for {_fmt(top['value'])}, which is "
                 f"{share}% of the {_fmt(stats.get('total'))} total. At the other "
                 f"end, {bottom['label']} contributes {_fmt(bottom['value'])}"
                 + (f", making the leader {ratio} times larger." if ratio else "."))
        para2 = (f"Across {total} categories the average is "
                 f"{_fmt(stats.get('mean'))} and the median is "
                 f"{_fmt(stats.get('median'))}. "
                 + ("The gap between them indicates a skewed distribution rather "
                    "than an even spread."
                    if stats.get("mean") and stats.get("median")
                    and abs(stats["mean"] - stats["median"]) > 0.1 * abs(stats["mean"])
                    else "Those two sitting close together suggests a fairly even spread."))

        concentrated = bool(share and share > 40)
        if concentrated:
            para3 = (f"With {share}% of the total resting on {top['label']}, any "
                     f"disruption there moves the headline number immediately. "
                     f"Break {top['label']} down by another dimension to see "
                     f"whether that share is broad or resting on a few records.")
            problem = {
                "summary": f"The total is concentrated in {top['label']}.",
                "evidence": f"{top['label']} holds {share}% of {_fmt(stats.get('total'))}"
                            + (f", and {pareto} of {total} categories make up 80%."
                               if pareto and total else "."),
                "impact": "A decline in one category would move the headline "
                          "number with nothing to offset it.",
            }
            solution = {
                "summary": f"Understand what sits inside {top['label']}, then "
                           f"look at why the smaller categories lag.",
                "steps": [
                    f"Split {top['label']} by a second dimension to see if the "
                    f"share is broad or driven by a few records.",
                    f"Compare {bottom['label']} against {top['label']} on the same "
                    f"breakdown to find what is missing.",
                    "Track the leader's share over time to see if concentration "
                    "is increasing.",
                ],
                "expected_outcome": "You will know whether this is a healthy "
                                    "market position or a single point of failure.",
            }
        else:
            para3 = (f"No single category dominates here, so the total is not "
                     f"resting on one segment. Worth monitoring if "
                     f"{top['label']}'s share climbs past 50%.")
            problem = None
            solution = {
                "summary": "No action needed. Set up monitoring instead.",
                "steps": [f"Watch {top['label']}'s share and flag it above 50%.",
                          f"Investigate why {bottom['label']} lags the others.",
                          "Rerun this split by time period to check stability."],
                "expected_outcome": "Early warning before the mix becomes lopsided.",
            }

        return _shape(
            f"{top['label']} leads with {_fmt(top['value'])}, {share}% of the total.",
            f"{para1}\n\n{para2}\n\n{para3}", findings,
            problem=problem, solution=solution)

    if "total" in stats and len(rows) == 1:
        value = stats["total"]
        return _shape(
            f"{measure_name} is {_fmt(value)}.",
            f"{measure_name.capitalize()} across the whole dataset is "
            f"{_fmt(value)}. On its own this number has no context, because "
            f"there is nothing here to compare it against.\n\n"
            f"A single aggregate tells you the size of something but not its "
            f"shape. Two datasets with the same total can behave completely "
            f"differently once you split them.\n\n"
            f"Break this down by a category or by month. That is where the "
            f"actionable part of this number lives.",
            ["This is a single aggregate with no breakdown."],
            solution={"summary": "Add a breakdown to make this number useful.",
                      "steps": ["Group it by your main category column.",
                                "Group it by month to see the trend.",
                                "Compare the average per record, not just the total."],
                      "expected_outcome": "A number you can act on rather than "
                                          "just report."})

    return _shape(
        f"The query returned {len(rows)} rows across {len(columns)} columns.",
        f"The result has {len(rows)} rows and {len(columns)} columns. Without an "
        f"aggregation or a grouping there is no pattern to describe here.\n\n"
        f"Add a measure and a dimension, and the same data will start telling "
        f"you something.",
        [], solution={"summary": "Narrow the question.",
                      "steps": ["Pick one measure to aggregate.",
                                "Group it by one dimension.",
                                "Add a filter if the result is still too broad."],
                      "expected_outcome": "A result small enough to interpret."})


# --------------------------------------------------------------------------
# main entry point
# --------------------------------------------------------------------------

def generate_insight(spec: AnalysisSpec, columns: List[str],
                     rows: List[Dict[str, Any]],
                     llm: Optional[Callable[[str, str], str]] = None,
                     truncated: bool = False) -> Dict[str, Any]:
    stats = compute_stats(spec, columns, rows)

    if llm is None or not rows:
        result = fallback_insight(spec, columns, rows, stats)
        result["stats"] = stats
        return result

    user = USER_TEMPLATE.format(
        question=spec.question or "(not recorded)",
        summary=spec.human_summary(),
        stats=_render_stats(stats) or "(none)",
        row_count=len(rows),
        truncation=", truncated" if truncated or len(rows) > MAX_ROWS_TO_LLM else "",
        table=_render_table(columns, rows),
    )

    try:
        payload = extract_json(llm(SYSTEM_PROMPT, user))
    except Exception as exc:
        log.warning("insight generation failed, using fallback: %s", exc)
        result = fallback_insight(spec, columns, rows, stats)
        result["stats"] = stats
        return result

    def _block(raw, keys):
        """Accept either the structured object or a bare string."""
        if isinstance(raw, dict):
            out = {k: (raw.get(k) or None) for k in keys}
            if "steps" in keys:
                out["steps"] = [s for s in (raw.get("steps") or []) if s][:4]
            return out if any(out.values()) else None
        if isinstance(raw, str) and raw.strip():
            first = keys[0]
            return {**{k: None for k in keys}, first: raw.strip(),
                    **({"steps": []} if "steps" in keys else {})}
        return None

    narrative = payload.get("narrative") or ""
    if isinstance(narrative, list):
        narrative = "\n\n".join(str(p) for p in narrative if p)

    return {
        "headline": payload.get("headline") or "",
        "narrative": narrative.strip(),
        "findings": [f for f in (payload.get("findings") or []) if f][:5],
        "why": payload.get("why") or None,
        "problem": _block(payload.get("problem"),
                          ["summary", "evidence", "impact"]),
        "solution": _block(payload.get("solution") or payload.get("recommendation"),
                           ["summary", "steps", "expected_outcome"]),
        "caveats": [c for c in (payload.get("caveats") or []) if c][:2],
        "stats": stats,
    }