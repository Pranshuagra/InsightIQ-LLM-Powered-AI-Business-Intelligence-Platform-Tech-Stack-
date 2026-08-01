"""
core/sql_executor.py
--------------------
Safe, read-only SQL execution. Nothing else in the app touches sqlite3
for query execution.

Guardrails, in order:
  1. Connection opened in true read-only mode (mode=ro URI + query_only).
  2. Comments and string literals stripped before inspection.
  3. Single statement only.
  4. Must begin with SELECT or WITH.
  5. Forbidden keywords rejected on word-boundary match.
  6. LIMIT injected when absent.
  7. Wall-clock timeout via progress handler (works on Windows).
  8. Hard row cap on fetch.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

try:
    import pandas as pd
except ImportError:  # pragma: no cover
    pd = None

log = logging.getLogger(__name__)


class SQLGuardError(Exception):
    """Query rejected before execution."""


class SQLTimeout(Exception):
    """Query exceeded the wall-clock budget."""


class SQLExecutionError(Exception):
    def __init__(self, message: str, sql: str = ""):
        super().__init__(message)
        self.sql = sql
        self.message = message


@dataclass
class ExecutionResult:
    sql: str
    columns: List[str]
    rows: List[tuple]
    row_count: int
    elapsed_ms: int
    truncated: bool = False
    attempts: int = 1
    repair_log: List[str] = field(default_factory=list)

    def to_dataframe(self):
        if pd is None:
            raise RuntimeError("pandas is not installed")
        return pd.DataFrame(self.rows, columns=self.columns)

    def to_records(self) -> List[Dict[str, Any]]:
        return [dict(zip(self.columns, r)) for r in self.rows]


# --------------------------------------------------------------------------
# static analysis
# --------------------------------------------------------------------------

FORBIDDEN = [
    "insert", "update", "delete", "drop", "alter", "create", "replace",
    "truncate", "attach", "detach", "pragma", "vacuum", "reindex",
    "grant", "revoke", "commit", "rollback", "savepoint", "begin",
    "load_extension", "writefile", "readfile",
]

_FORBIDDEN_RE = re.compile(r"\b(" + "|".join(FORBIDDEN) + r")\b", re.IGNORECASE)
_LINE_COMMENT = re.compile(r"--[^\n]*")
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_STRING_LITERAL = re.compile(r"'(?:[^']|'')*'")
_LIMIT_RE = re.compile(r"\blimit\s+\d+", re.IGNORECASE)


def strip_noise(sql: str) -> str:
    s = _BLOCK_COMMENT.sub(" ", sql)
    s = _LINE_COMMENT.sub(" ", s)
    return _STRING_LITERAL.sub("''", s)


def split_statements(sql: str) -> List[str]:
    cleaned = _LINE_COMMENT.sub(" ", _BLOCK_COMMENT.sub(" ", sql))
    parts, buf, in_str, i = [], [], False, 0
    while i < len(cleaned):
        ch = cleaned[i]
        if ch == "'":
            if in_str and i + 1 < len(cleaned) and cleaned[i + 1] == "'":
                buf.append("''")
                i += 2
                continue
            in_str = not in_str
            buf.append(ch)
        elif ch == ";" and not in_str:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def guard(sql: str) -> str:
    if not sql or not sql.strip():
        raise SQLGuardError("Empty query.")

    statements = split_statements(sql)
    if not statements:
        raise SQLGuardError("Empty query.")
    if len(statements) > 1:
        raise SQLGuardError(f"Only one statement is allowed, found {len(statements)}.")

    stmt = statements[0]
    probe = strip_noise(stmt).strip()
    first = probe.split(None, 1)[0].lower() if probe.split() else ""

    if first not in {"select", "with"}:
        raise SQLGuardError(
            f"Query must start with SELECT or WITH, but starts with '{first}'."
        )

    hit = _FORBIDDEN_RE.search(probe)
    if hit:
        raise SQLGuardError(
            f"Keyword '{hit.group(1).upper()}' is not permitted. "
            "This executor is read-only."
        )
    return stmt


def enforce_limit(sql: str, max_rows: int) -> str:
    if _LIMIT_RE.search(strip_noise(sql)):
        return sql
    return f"{sql.rstrip().rstrip(';')}\nLIMIT {max_rows}"


def syntax_check(sql: str) -> Optional[str]:
    """Optional pre-flight parse via sqlglot, if installed."""
    try:
        import sqlglot
        from sqlglot.errors import ParseError
    except ImportError:
        return None
    try:
        sqlglot.parse_one(sql, read="sqlite")
    except ParseError as exc:
        return f"SQL syntax error: {exc}"
    except Exception:
        return None
    return None


# --------------------------------------------------------------------------
# executor
# --------------------------------------------------------------------------

class SQLExecutor:
    def __init__(self, db_path: str | Path, max_rows: int = 10_000,
                 timeout_s: float = 10.0):
        self.db_path = str(db_path)
        self.max_rows = max_rows
        self.timeout_s = timeout_s

    def _connect(self) -> sqlite3.Connection:
        p = Path(self.db_path)
        if not p.exists():
            raise SQLExecutionError(f"Database not found: {self.db_path}")
        conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True,
                               timeout=self.timeout_s)
        conn.execute("PRAGMA query_only = ON")
        return conn

    def _install_timeout(self, conn: sqlite3.Connection) -> None:
        deadline = time.monotonic() + self.timeout_s
        conn.set_progress_handler(
            lambda: 1 if time.monotonic() > deadline else 0, 2000
        )

    def list_tables(self) -> List[str]:
        conn = self._connect()
        try:
            cur = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
            return [r[0] for r in cur.fetchall()]
        finally:
            conn.close()

    def execute(self, sql: str, params: Optional[tuple] = None) -> ExecutionResult:
        stmt = guard(sql)

        syn = syntax_check(stmt)
        if syn:
            raise SQLExecutionError(syn, sql=stmt)

        final_sql = enforce_limit(stmt, self.max_rows)
        conn = self._connect()
        self._install_timeout(conn)
        started = time.monotonic()

        try:
            cur = conn.execute(final_sql, params or ())
            columns = [d[0] for d in (cur.description or [])]
            rows = cur.fetchmany(self.max_rows + 1)
        except sqlite3.OperationalError as exc:
            elapsed = time.monotonic() - started
            if "interrupted" in str(exc).lower() or elapsed >= self.timeout_s:
                raise SQLTimeout(
                    f"Query exceeded the {self.timeout_s:.0f}s budget. "
                    "Add a filter or reduce the grouping."
                ) from exc
            raise SQLExecutionError(str(exc), sql=final_sql) from exc
        except sqlite3.Error as exc:
            raise SQLExecutionError(str(exc), sql=final_sql) from exc
        finally:
            conn.set_progress_handler(None, 0)
            conn.close()

        truncated = len(rows) > self.max_rows
        if truncated:
            rows = rows[: self.max_rows]

        elapsed_ms = int((time.monotonic() - started) * 1000)
        log.info("SQL ok in %dms, %d rows", elapsed_ms, len(rows))

        return ExecutionResult(sql=final_sql, columns=columns, rows=rows,
                               row_count=len(rows), elapsed_ms=elapsed_ms,
                               truncated=truncated)

    def execute_with_repair(self, sql: str,
                            repair_fn: Callable[[str, str], str],
                            max_retries: int = 2) -> ExecutionResult:
        attempt, current, repair_log = 0, sql, []

        while True:
            attempt += 1
            try:
                result = self.execute(current)
                result.attempts = attempt
                result.repair_log = repair_log
                return result
            except SQLTimeout:
                raise  # retrying a timeout only burns the budget again
            except (SQLExecutionError, SQLGuardError) as exc:
                msg = str(exc)
                repair_log.append(f"attempt {attempt}: {msg}")
                log.warning("SQL attempt %d failed: %s", attempt, msg)
                if attempt > max_retries:
                    raise
                try:
                    current = repair_fn(current, msg)
                except Exception as repair_exc:
                    raise SQLExecutionError(
                        f"{msg} (repair failed: {repair_exc})", sql=current
                    ) from repair_exc
                if not current or not current.strip():
                    raise SQLExecutionError(msg, sql=sql)