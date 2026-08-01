"""
app.py
------
InsightIQ - automated data analyst.

Routes
    GET  /                 the single page UI
    POST /api/upload       upload one or more files, ingest and profile them
    GET  /api/profile      the full profile of the current session
    GET  /api/questions    auto-generated questions for the current dataset
    POST /api/ask          question -> spec -> SQL -> rows -> chart -> insight
    GET  /api/health       liveness probe

This file only wires modules together. All logic lives in core/, agents/,
translate/ and viz/, so nothing here needs to change as those grow.
"""

from __future__ import annotations

import io
import json
import logging
import logging.handlers
import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict

from flask import (Flask, jsonify, render_template, request,
                   send_file, session)
from werkzeug.utils import secure_filename

import config
from agents.dashboard import (apply_cross_filter, build_dashboards,
                              execute_blueprints)
from agents.insight import generate_insight
from agents.planner import Planner, PlanningError, groq_client
from agents.question_gen import generate_questions, group_by_category
from core.ingest import IngestError, ingest_files
from core.profiler import profile_database
from core.spec import AnalysisSpec
from report.pdf_builder import build_report
from core.sql_executor import (SQLExecutionError, SQLExecutor, SQLGuardError,
                               SQLTimeout)
from translate import to_dax, to_excel, to_pandas
from translate.to_sql import TranslationError, to_sql, translation_notes
from viz.chart_builder import alternative_charts, build_figure, choose_chart

# --------------------------------------------------------------------------
# logging
# --------------------------------------------------------------------------

handler = logging.handlers.RotatingFileHandler(
    config.LOG_DIR / "insightiq.log", maxBytes=2_000_000, backupCount=3,
    encoding="utf-8",
)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    handlers=[handler, logging.StreamHandler()],
)
log = logging.getLogger("insightiq")

# --------------------------------------------------------------------------
# app
# --------------------------------------------------------------------------

app = Flask(__name__)
app.config["SECRET_KEY"] = config.SECRET_KEY
app.config["MAX_CONTENT_LENGTH"] = config.MAX_UPLOAD_MB * 1024 * 1024

# session_id -> {"profile": ..., "manifest": ..., "db_path": ...}
# Kept in memory for speed, mirrored to disk so a restart does not lose it.
SESSIONS: Dict[str, Dict[str, Any]] = {}


def state_path(sid: str) -> Path:
    return config.DATA_DIR / f"{sid}.state.json"


def save_state(sid: str, state: Dict[str, Any]) -> None:
    SESSIONS[sid] = state
    try:
        state_path(sid).write_text(json.dumps(state, default=str), encoding="utf-8")
    except Exception:
        log.exception("could not persist session state")


def sweep_old_sessions(max_age_hours: int | None = None) -> int:
    """
    Delete session databases, state files and uploads past their expiry.

    Without this a long running server slowly fills its disk with abandoned
    uploads. Called at startup and after each new upload, both cheap.
    """
    hours = config.SESSION_TTL_HOURS if max_age_hours is None else max_age_hours
    cutoff = time.time() - hours * 3600
    removed = 0

    for path in list(config.DATA_DIR.glob("*.db")) + \
            list(config.DATA_DIR.glob("*.state.json")):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
                removed += 1
        except OSError:
            pass

    for folder in config.UPLOAD_DIR.iterdir() if config.UPLOAD_DIR.exists() else []:
        try:
            if folder.is_dir() and folder.stat().st_mtime < cutoff:
                shutil.rmtree(folder, ignore_errors=True)
                removed += 1
        except OSError:
            pass

    # drop anything from the in memory cache whose files are gone
    for sid in list(SESSIONS):
        if not Path(SESSIONS[sid].get("db_path", "")).exists():
            SESSIONS.pop(sid, None)

    if removed:
        log.info("swept %d expired session artefact(s)", removed)
    return removed


def load_state(sid: str) -> Dict[str, Any] | None:
    """Rebuild an in-memory session from disk after a restart."""
    path = state_path(sid)
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        log.exception("session state file is unreadable, discarding it")
        path.unlink(missing_ok=True)
        return None

    if not Path(state.get("db_path", "")).exists():
        log.warning("session %s has state but no database, discarding", sid)
        path.unlink(missing_ok=True)
        return None

    SESSIONS[sid] = state
    log.info("restored session %s from disk", sid)
    return state

_LLM = None
_LLM_ERROR = None


def get_llm():
    """Lazily create the LLM client so the app still boots without an API key."""
    global _LLM, _LLM_ERROR
    if _LLM is None:
        try:
            _LLM = groq_client()
            _LLM_ERROR = None
        except Exception as exc:
            _LLM_ERROR = str(exc)
            log.warning("LLM unavailable: %s", exc)
            return None
    return _LLM


def session_id() -> str:
    if "sid" not in session:
        session["sid"] = uuid.uuid4().hex[:16]
    return session["sid"]


def current() -> Dict[str, Any] | None:
    sid = session_id()
    return SESSIONS.get(sid) or load_state(sid)


def require_dataset():
    state = current()
    if not state:
        return None, (jsonify({"error": "Upload a dataset first."}), 400)
    return state, None


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/health")
def health():
    """Liveness probe. Returns 200 even without an LLM so the host does not
    restart the container over a missing API key."""
    ready = get_llm() is not None
    return jsonify({"status": "ok", "llm": ready,
                    "llm_error": None if ready else _LLM_ERROR,
                    "model": config.LLM_MODEL,
                    "env": config.ENV,
                    "active_sessions": len(SESSIONS)})


@app.route("/api/upload", methods=["POST"])
def upload():
    files = request.files.getlist("files")
    if not files or all(not f.filename for f in files):
        return jsonify({"error": "No files were attached."}), 400
    if len(files) > config.MAX_FILES_PER_SESSION:
        return jsonify({
            "error": f"Upload at most {config.MAX_FILES_PER_SESSION} files at a time."
        }), 400

    sweep_old_sessions()

    sid = session_id()
    upload_dir = config.UPLOAD_DIR / sid
    upload_dir.mkdir(parents=True, exist_ok=True)

    saved = []
    for f in files:
        if not f.filename:
            continue
        name = secure_filename(f.filename)
        if Path(name).suffix.lower() not in config.ALLOWED_EXTENSIONS:
            return jsonify({
                "error": f"{name} is not a supported file type. "
                         f"Use {', '.join(sorted(config.ALLOWED_EXTENSIONS))}."
            }), 400
        target = upload_dir / name
        f.save(target)
        saved.append(target)

    db_path = config.session_db_path(sid)
    if db_path.exists():
        db_path.unlink()

    try:
        manifest = ingest_files(saved, db_path)
    except IngestError as exc:
        log.warning("ingest failed: %s", exc)
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        log.exception("ingest crashed")
        return jsonify({"error": f"Could not read those files: {type(exc).__name__}: {exc}"}), 500

    try:
        profile = profile_database(db_path, manifest)
    except Exception as exc:
        log.exception("profiling crashed")
        return jsonify({"error": f"Files loaded but profiling failed: "
                                 f"{type(exc).__name__}: {exc}"}), 500

    questions = generate_questions(profile)
    save_state(sid, {
        "manifest": manifest,
        "profile": profile,
        "db_path": str(db_path),
        "questions": questions,
    })

    log.info("session %s ready: %d tables", sid, len(profile["schema"]))

    return jsonify({
        "tables": profile["tables"],
        "schema": profile["schema"],
        "relations": profile["relations"],
        "issues": profile["issues"][:15],
        "questions": questions,
        "questions_by_category": group_by_category(questions),
        "warnings": manifest.get("warnings", []),
    })


@app.route("/api/profile")
def get_profile():
    state, err = require_dataset()
    if err:
        return err
    return jsonify(state["profile"])


@app.route("/api/questions")
def get_questions():
    state, err = require_dataset()
    if err:
        return err
    return jsonify({
        "questions": state["questions"],
        "by_category": group_by_category(state["questions"]),
    })


@app.route("/api/ask", methods=["POST"])
def ask():
    state, err = require_dataset()
    if err:
        return err

    payload = request.get_json(silent=True) or {}
    question = (payload.get("question") or "").strip()
    if not question:
        return jsonify({"error": "Type a question first."}), 400
    if len(question) > 1000:
        return jsonify({"error": "That question is too long."}), 400

    profile = state["profile"]
    llm = get_llm()
    if llm is None:
        reason = _LLM_ERROR or "no reason recorded"
        log.error("ask blocked, LLM unavailable: %s", reason)
        return jsonify({
            "error": f"The language model could not start: {reason}",
            "hint": "Run `python doctor.py` in the project folder to find the cause.",
        }), 503

    # ---- 1. plan ----
    try:
        planner = Planner(schema=profile["schema"], llm=llm,
                          relations=profile.get("relations"))
        spec: AnalysisSpec = planner.plan(question)
    except PlanningError as exc:
        return jsonify({"error": str(exc), "detail": exc.errors}), 400
    except Exception as exc:
        log.exception("planning crashed")
        return jsonify({
            "error": f"The planner crashed: {type(exc).__name__}: {exc}",
            "hint": "Full traceback is in logs/insightiq.log",
        }), 500

    response: Dict[str, Any] = {
        "question": question,
        "spec": spec.to_dict(),
        "summary": spec.human_summary(),
        "assumption": spec.notes,
    }

    # ---- 2. translate ----
    try:
        sql = to_sql(spec)
        response["notes"] = translation_notes(spec)
    except TranslationError as exc:
        log.error("translation failed: %s", exc)
        return jsonify({**response, "error": f"Could not build SQL: {exc}"}), 500

    # the same spec rendered for every other tool the user might work in
    table_meta = state["manifest"]["tables"].get(spec.table, {})
    source = table_meta.get("source_file")
    name_map = table_meta.get("original_names")
    formats = {}
    for name, fn in (("python", lambda: to_pandas.translate(spec, source, name_map)),
                     ("dax", lambda: to_dax.translate(spec)),
                     ("excel", lambda: to_excel.excel(spec)),
                     ("tableau", lambda: to_excel.tableau(spec))):
        try:
            formats[name] = fn()
        except Exception as exc:
            log.warning("%s translation failed: %s", name, exc)
            formats[name] = {"code": f"Could not generate: {exc}",
                             "steps": [], "notes": []}
    response["formats"] = formats

    # ---- 3. execute ----
    try:
        executor = SQLExecutor(state["db_path"],
                               max_rows=config.SQL_MAX_ROWS,
                               timeout_s=config.SQL_TIMEOUT_S)
        result = executor.execute_with_repair(sql, planner.sql_repair_fn())
    except SQLTimeout as exc:
        return jsonify({**response, "sql": sql, "error": str(exc)}), 400
    except (SQLExecutionError, SQLGuardError) as exc:
        return jsonify({**response, "sql": sql, "error": str(exc)}), 400
    except Exception as exc:
        log.exception("execution crashed")
        return jsonify({**response, "sql": sql,
                        "error": f"Query execution crashed: {type(exc).__name__}: {exc}"}), 500

    rows = result.to_records()

    # ---- 4. chart ----
    try:
        figure = build_figure(spec, result.columns, rows)
        chart_type = choose_chart(spec, result.columns, len(rows))
        alternatives = alternative_charts(spec, len(rows))
    except Exception:
        log.exception("chart build failed")
        figure, chart_type, alternatives = None, "table", []

    # ---- 5. insight ----
    insight = generate_insight(spec, result.columns, rows, llm=llm,
                               truncated=result.truncated)

    response.update({
        "sql": result.sql,
        "columns": result.columns,
        "rows": rows,
        "row_count": result.row_count,
        "elapsed_ms": result.elapsed_ms,
        "truncated": result.truncated,
        "attempts": result.attempts,
        "chart_type": chart_type,
        "figure": figure,
        "alternative_charts": alternatives,
        "insight": insight,
    })

    # keep the history so the PDF can include every question that was asked
    history = state.setdefault("history", [])
    history.append({
        "asked_at": datetime.now().isoformat(timespec="seconds"),
        "question": question,
        "spec": response["spec"],
        "summary": response["summary"],
        "sql": response["sql"],
        "formats": response.get("formats"),
        "columns": result.columns,
        "rows": rows[:200],
        "row_count": result.row_count,
        "chart_type": chart_type,
        "insight": insight,
    })
    del history[:-40]
    save_state(session_id(), state)

    response["history_count"] = len(history)
    return jsonify(response)


@app.route("/api/session")
def session_state():
    """Lets the page restore itself after a refresh or a server restart."""
    state = current()
    if not state:
        return jsonify({"loaded": False})
    profile = state["profile"]
    return jsonify({
        "loaded": True,
        "tables": profile["tables"],
        "schema": profile["schema"],
        "relations": profile["relations"],
        "issues": profile["issues"][:15],
        "questions": state["questions"],
    })


@app.route("/api/dashboards")
def dashboards():
    state, err = require_dataset()
    if err:
        return err

    if not state.get("dashboards"):
        try:
            blueprints = build_dashboards(state["profile"])
            execute_blueprints(blueprints, state["db_path"],
                               max_rows=config.SQL_MAX_ROWS,
                               timeout_s=config.SQL_TIMEOUT_S)
            state["dashboards"] = blueprints
        except Exception as exc:
            log.exception("dashboard build failed")
            return jsonify({"error": f"Could not build dashboards: "
                                     f"{type(exc).__name__}: {exc}"}), 500
        save_state(session_id(), state)

    return jsonify({"dashboards": state["dashboards"]})


@app.route("/api/dashboards/filter", methods=["POST"])
def dashboards_filter():
    """Cross filtering. Send the clicked selection, get every tile back updated."""
    state, err = require_dataset()
    if err:
        return err

    payload = request.get_json(silent=True) or {}
    filters = payload.get("filters") or []

    if not isinstance(filters, list) or len(filters) > 6:
        return jsonify({"error": "Send between zero and six filters."}), 400

    base = state.get("dashboards")
    if not base:
        return jsonify({"error": "Build the dashboards first."}), 400

    if not filters:
        return jsonify({"dashboards": base, "filters": []})

    try:
        updated = apply_cross_filter(
            base, filters, state["profile"]["schema"], state["db_path"],
            max_rows=config.SQL_MAX_ROWS, timeout_s=config.SQL_TIMEOUT_S)
    except Exception as exc:
        log.exception("cross filter failed")
        return jsonify({"error": f"Could not apply the filter: "
                                 f"{type(exc).__name__}: {exc}"}), 500

    return jsonify({"dashboards": updated, "filters": filters})


@app.route("/api/history")
def history():
    state, err = require_dataset()
    if err:
        return err
    return jsonify({"history": [
        {"asked_at": h["asked_at"], "question": h["question"],
         "summary": h.get("summary"), "row_count": h.get("row_count"),
         "headline": (h.get("insight") or {}).get("headline")}
        for h in state.get("history", [])]})


@app.route("/api/history", methods=["DELETE"])
def clear_history():
    state, err = require_dataset()
    if err:
        return err
    state["history"] = []
    save_state(session_id(), state)
    return jsonify({"status": "cleared"})


@app.route("/api/report.pdf")
def report_pdf():
    state, err = require_dataset()
    if err:
        return err

    # include the dashboards, building them now if they were never opened
    dashboards = state.get("dashboards")
    if dashboards is None and request.args.get("dashboards", "1") == "1":
        try:
            dashboards = build_dashboards(state["profile"])
            execute_blueprints(dashboards, state["db_path"],
                               max_rows=config.SQL_MAX_ROWS,
                               timeout_s=config.SQL_TIMEOUT_S)
            state["dashboards"] = dashboards
            save_state(session_id(), state)
        except Exception:
            log.exception("dashboards for report failed")
            dashboards = []

    try:
        pdf = build_report(
            profile=state["profile"],
            manifest=state["manifest"],
            questions=state.get("questions", []),
            history=state.get("history", []),
            dashboards=dashboards or [],
        )
    except Exception as exc:
        log.exception("report build failed")
        return jsonify({"error": f"Could not build the report: "
                                 f"{type(exc).__name__}: {exc}"}), 500

    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    return send_file(io.BytesIO(pdf), mimetype="application/pdf",
                     as_attachment=True,
                     download_name=f"insightiq-report-{stamp}.pdf")


@app.route("/api/reset", methods=["POST"])
def reset():
    sid = session_id()
    SESSIONS.pop(sid, None)
    state_path(sid).unlink(missing_ok=True)
    db = config.session_db_path(sid)
    if db.exists():
        db.unlink()
    return jsonify({"status": "cleared"})


@app.errorhandler(413)
def too_large(_):
    return jsonify({
        "error": f"That file is larger than the {config.MAX_UPLOAD_MB} MB limit."
    }), 413


# Run once at import so gunicorn workers clean up too, not just `python app.py`.
try:
    sweep_old_sessions()
except Exception:
    log.exception("startup sweep failed")


if __name__ == "__main__":
    # Local development only. In production gunicorn imports `app` directly
    # and this block never runs.
    host = "0.0.0.0" if config.IS_PRODUCTION else "127.0.0.1"
    log.info("InsightIQ starting on http://%s:%d (env=%s, debug=%s)",
             host, config.PORT, config.ENV, config.DEBUG)
    app.run(debug=config.DEBUG, host=host, port=config.PORT)