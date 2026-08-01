"""
agents/planner.py
-----------------
Natural language question -> validated AnalysisSpec.

This is the only place in the query path where the LLM decides anything.
Everything after it (SQL, charts, DAX) is deterministic template code.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Dict, List, Optional

import config
from core.spec import AnalysisSpec, SpecError, validate

log = logging.getLogger(__name__)


class PlanningError(Exception):
    def __init__(self, message: str, last_raw: str = "",
                 errors: Optional[List[str]] = None):
        super().__init__(message)
        self.last_raw = last_raw
        self.errors = errors or []


# --------------------------------------------------------------------------
# LLM client
# --------------------------------------------------------------------------

def groq_client(model: Optional[str] = None) -> Callable[[str, str], str]:
    """Returns callable(system, user) -> str. Swap freely for any other provider."""
    from groq import Groq

    if not config.GROQ_API_KEY:
        raise RuntimeError(
            "GROQ_API_KEY is not set. Add it to your environment or a .env file."
        )
    client = Groq(api_key=config.GROQ_API_KEY)
    model_name = model or config.LLM_MODEL

    def _call(system: str, user: str) -> str:
        resp = client.chat.completions.create(
            model=model_name,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}],
            temperature=0,
            max_tokens=2600,
            response_format={"type": "json_object"},
            timeout=config.LLM_TIMEOUT_S,
        )
        return resp.choices[0].message.content or ""

    return _call


# --------------------------------------------------------------------------
# JSON extraction
# --------------------------------------------------------------------------

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def extract_json(text: str) -> Dict[str, Any]:
    if not text or not text.strip():
        raise SpecError("Model returned an empty response.")

    candidate = text.strip()
    fence = _FENCE_RE.search(candidate)
    if fence:
        candidate = fence.group(1).strip()

    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass

    start = candidate.find("{")
    if start == -1:
        raise SpecError("No JSON object found in the model response.")

    depth, in_str, esc = 0, False, False
    for i in range(start, len(candidate)):
        ch = candidate[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(candidate[start:i + 1])
                except json.JSONDecodeError as exc:
                    raise SpecError(f"Malformed JSON: {exc}") from exc
    raise SpecError("Unbalanced JSON in the model response.")


# --------------------------------------------------------------------------
# schema rendering
# --------------------------------------------------------------------------

def render_schema(schema: Dict[str, Dict[str, Dict[str, Any]]],
                  relevant: Optional[Dict[str, List[str]]] = None) -> str:
    lines: List[str] = []
    for table, cols in schema.items():
        keep = relevant.get(table) if relevant else None
        if relevant and not keep:
            continue
        lines.append(f"TABLE {table}")
        for col, info in cols.items():
            if keep and col not in keep:
                continue
            bits = [f"  - {col} ({info.get('dtype', 'unknown')})"]
            role = info.get("role")
            if role == "identifier":
                bits.append(" [identifier, never aggregate this]")
            elif info.get("dtype") == "numeric" and not info.get("summable", True):
                bits.append(" [quantity, use avg/min/max but never sum]")
            if info.get("original_name"):
                bits.append(f' [shown as "{info["original_name"]}"]')
            if info.get("description"):
                bits.append(f": {info['description']}")
            if info.get("top_values"):
                bits.append(f" [e.g. {', '.join(str(v) for v in info['top_values'][:4])}]")
            elif info.get("min") is not None:
                bits.append(f" [{info['min']} to {info['max']}]")
            lines.append("".join(bits))
        lines.append("")
    return "\n".join(lines).strip()


def render_relations(relations: Optional[List[Dict[str, Any]]]) -> str:
    if not relations:
        return ""
    out = ["RELATIONSHIPS"]
    for r in relations[:10]:
        out.append(f"  - {r['left_table']}.{r['left_col']} joins "
                   f"{r['right_table']}.{r['right_col']} ({r['cardinality']})")
    return "\n".join(out)


# --------------------------------------------------------------------------
# prompts
# --------------------------------------------------------------------------

SYSTEM_PROMPT = """You are a query planner for a business intelligence system.

You convert a business question into a strict JSON analysis spec. You never
write SQL, Python, or DAX. You never explain yourself. You output JSON only.

SPEC SHAPE
{
  "intent": "aggregate|comparison|trend|ranking|distribution|correlation|detail|anomaly",
  "table": "<primary table name>",
  "joins": [{"table": "...", "left_on": "...", "right_on": "...", "how": "inner|left"}],
  "measures": [{"col": "<column>", "agg": "sum|avg|count|count_distinct|min|max|median|stddev"}],
  "dimensions": [{"col": "<column>"}],
  "filters": [{"col": "<column>", "op": "=|!=|>|<|>=|<=|in|not_in|between|contains|starts_with|is_null|not_null", "val": <value>}],
  "date_col": "<date column, only when time_grain is used>",
  "time_grain": "day|week|month|quarter|year",
  "order": {"by": "<result column>", "dir": "asc|desc"},
  "limit": <integer or null>,
  "notes": "<one short sentence on any assumption you made>"
}

RULES
1. Use only table and column names that appear in the schema. Never invent one.
2. Match the intent to the question:
   - one total or average, no breakdown -> aggregate
   - a measure split by a category -> comparison
   - a measure over time -> trend (needs date_col and time_grain)
   - top or bottom N -> ranking (needs dimensions and limit)
   - spread of one column -> distribution
   - relationship between two numerics -> correlation
   - listing raw records -> detail
   - unusual values -> anomaly
3. sum, avg, median and stddev work only on numeric columns. For text or
   categorical columns use count or count_distinct.
3b. Never sum a column marked "identifier" or "never sum" in the schema.
   Zip codes, phone numbers, ages, ratings, years and scores are not totals.
   Use avg, min, max, or count_distinct instead, or group by them.
4. "ranking" always needs a limit. Default to 10 when the question does not say.
5. Add a join only when a needed column lives in another table.
6. For "this year" or "last month", use a between filter on the date column
   with explicit ISO dates, and state the assumption in notes.
7. When the question cannot be answered with the available columns, return:
   {"intent": "detail", "table": "<best guess>", "error": "<what is missing>"}
8. Output only the JSON object."""

USER_TEMPLATE = """SCHEMA
{schema}

{relations}

QUESTION
{question}

Return the JSON spec."""

REPAIR_TEMPLATE = """Your previous spec was rejected.

SPEC YOU RETURNED
{previous}

VALIDATION ERRORS
{errors}

SCHEMA
{schema}

{relations}

QUESTION
{question}

Fix every error listed above and return the corrected JSON spec only."""

SQL_REPAIR_SYSTEM = """You fix broken SQLite queries. Return only the corrected
SQL, with no fences and no explanation. It must be a single read-only SELECT."""

SQL_REPAIR_TEMPLATE = """SCHEMA
{schema}

QUERY THAT FAILED
{sql}

ERROR
{error}

Return the corrected SQLite query only."""


# --------------------------------------------------------------------------
# planner
# --------------------------------------------------------------------------

class Planner:
    def __init__(self, schema: Dict[str, Dict[str, Dict[str, Any]]],
                 llm: Optional[Callable[[str, str], str]] = None,
                 relations: Optional[List[Dict[str, Any]]] = None,
                 retriever: Optional[Any] = None,
                 max_retries: Optional[int] = None):
        self.schema = schema
        self.llm = llm or groq_client()
        self.relations = relations or []
        self.retriever = retriever
        self.max_retries = (
            config.PLANNER_MAX_RETRIES if max_retries is None else max_retries
        )

    def _context(self, question: str) -> tuple[str, str]:
        relevant = None
        if self.retriever is not None:
            try:
                relevant = self.retriever.relevant_columns(question)
            except Exception as exc:
                log.warning("retriever failed, using full schema: %s", exc)
        schema_text = render_schema(self.schema, relevant) or render_schema(self.schema)
        return schema_text, render_relations(self.relations)

    def plan(self, question: str) -> AnalysisSpec:
        if not question or not question.strip():
            raise PlanningError("Question is empty.")

        schema_text, rel_text = self._context(question)
        user = USER_TEMPLATE.format(schema=schema_text, relations=rel_text,
                                    question=question.strip())
        raw, previous, errors = "", "", []

        for attempt in range(self.max_retries + 1):
            if attempt:
                user = REPAIR_TEMPLATE.format(
                    previous=previous,
                    errors="\n".join(f"- {e}" for e in errors),
                    schema=schema_text, relations=rel_text,
                    question=question.strip(),
                )
                log.info("planner repair attempt %d: %s", attempt, errors)

            raw = self.llm(SYSTEM_PROMPT, user)
            previous = raw

            try:
                payload = extract_json(raw)
            except SpecError as exc:
                errors = [str(exc)]
                continue

            if payload.get("error"):
                raise PlanningError(
                    f"This question cannot be answered from the data: {payload['error']}",
                    last_raw=raw,
                )

            payload.setdefault("question", question.strip())

            try:
                spec = AnalysisSpec.from_dict(payload)
            except SpecError as exc:
                errors = [str(exc)]
                continue

            errors = validate(spec, self.schema)
            if not errors:
                log.info("valid spec in %d attempt(s)", attempt + 1)
                return spec

        raise PlanningError(
            f"Could not produce a valid spec after {self.max_retries + 1} attempts.",
            last_raw=raw, errors=errors,
        )

    def sql_repair_fn(self) -> Callable[[str, str], str]:
        schema_text = render_schema(self.schema)

        def _repair(bad_sql: str, error: str) -> str:
            out = self.llm(SQL_REPAIR_SYSTEM, SQL_REPAIR_TEMPLATE.format(
                schema=schema_text, sql=bad_sql, error=error))
            cleaned = out.strip()
            fence = _FENCE_RE.search(cleaned)
            if fence:
                cleaned = fence.group(1).strip()
            return cleaned.rstrip(";").strip()

        return _repair