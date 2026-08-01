# InsightIQ

Upload a dataset, ask a question in plain language, get the SQL, the chart,
and a written insight.

## Setup (Windows, PowerShell)

```powershell
cd insightiq
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt

Copy-Item .env.example .env
notepad .env          # paste your GROQ_API_KEY

python app.py
```

Open [http://127.0.0.1:5000](https://insightiq-wkck.onrender.com/)

Without a Groq key the app still boots, profiles files and generates suggested
questions. Only `/api/ask` needs the model.

## How it works

```
upload -> ingest -> profiler -> planner -> to_sql -> executor -> chart + insight
                                  ^                      |
                                  +-- repair loop -------+
```

The planner is the only place the LLM decides anything. It emits an
`AnalysisSpec` (see `core/spec.py`), which is validated against the real
schema before a single character of SQL is written. Every output format is
then derived from that one spec, so SQL and DAX can never disagree.

### Chart selection

Rule-based, driven by the shape of the result rather than the wording of the
question:

| Dimensions | Time | Rows | Chart |
|---|---|---|---|
| 0 | no | 1 | KPI card |
| 1 | no | <= 6 | pie |
| 1 | no | 7-12 | vertical bar |
| 1 | no | > 12 | horizontal bar |
| 0 | yes | any | line |
| 1 | yes | any | multi-line |
| 2 | no | <= 40 | grouped bar |
| 2 | no | > 40 | heatmap |

### Safety

`core/sql_executor.py` is the only path to the database. It opens a read-only
connection, strips comments before inspecting the query, allows a single
statement that must begin with SELECT or WITH, blocks write keywords, injects
a LIMIT, enforces a wall-clock timeout, and caps returned rows.

LLM-generated Python is never executed. Only spec-derived template code runs.

## Files

```
app.py                  Flask routes only, no logic
config.py               all tunables, reads .env
core/ingest.py          files -> SQLite, column name cleaning, date parsing
core/profiler.py        stats, semantic types, quality issues, join detection
core/spec.py            the AnalysisSpec contract and its validator
core/sql_executor.py    read-only execution with guardrails and repair loop
agents/planner.py       question -> validated spec
agents/insight.py       result table -> narrative, with rule-based fallback
agents/question_gen.py  profile -> answerable questions, no LLM
translate/to_sql.py     spec -> SQLite SQL
viz/chart_builder.py    spec + result -> Plotly figure
templates/index.html    single page UI
```

## Deploying

The app keeps session state in the worker process and on local disk, so it runs
as **one worker with several threads**, never multiple workers. A second worker
would not see the first one's uploads. Threads give concurrency without that
problem, and the workload is IO bound anyway.

### Render (free, simplest)

1. Push the repo to GitHub. `.gitignore` already excludes `.env`, `data/`,
   `uploads/` and `logs/`.
2. In Render choose **New > Blueprint** and point it at the repo. `render.yaml`
   sets everything up.
3. Add `GROQ_API_KEY` in the dashboard under Environment. It is deliberately
   marked `sync: false` so it never lands in git.

`SECRET_KEY` is generated for you. Without it the app refuses to start in
production rather than falling back to a predictable key.

### Anywhere else

```bash
export APP_ENV=production
export SECRET_KEY=$(python -c "import secrets; print(secrets.token_hex(32))")
export GROQ_API_KEY=gsk_your_key

pip install -r requirements.txt
gunicorn app:app --workers 1 --threads 4 --timeout 120 --bind 0.0.0.0:$PORT
```

A `Dockerfile` is included for Fly.io, Cloud Run, or a plain VPS.

### Environment variables

| Variable | Default | Notes |
|---|---|---|
| `APP_ENV` | `development` | Set to `production` to disable debug |
| `SECRET_KEY` | dev fallback | **Required** in production, app will not boot without it |
| `GROQ_API_KEY` | none | Upload and profiling still work without it, only asking needs it |
| `PORT` | 5000 | Most hosts set this for you |
| `MAX_UPLOAD_MB` | 25 in prod | Raise only if the host has memory to spare |
| `SESSION_TTL_HOURS` | 6 | Uploads and databases older than this are deleted |
| `LLM_MODEL` | llama-3.3-70b-versatile | Any Groq model id |
| `MPLCONFIGDIR` | none | Set to `/tmp/matplotlib` on read-only filesystems |

### Things to know before you share the link

**Disk is ephemeral.** On Render and most free tiers the filesystem resets when
the container restarts, taking uploaded datasets with it. That is fine here,
since sessions expire in six hours anyway, but do not treat it as storage.

**Free tiers sleep.** Render spins the service down after 15 minutes idle, so
the first request afterwards takes about 30 seconds. Not a bug.

**Memory is the real limit.** A 512 MB container cannot profile a 100 MB CSV,
because pandas expands it several times over in memory. `MAX_UPLOAD_MB` drops
to 25 automatically in production for exactly this reason.

**Sessions are per browser, not per user.** There is no login. Anyone with the
link gets their own session cookie and their own data, but a shared cookie
means shared data. Add real auth before putting anything sensitive through it.

## Roadmap

Built:
- multi-file ingest with relationship detection
- deterministic profiling and data quality scoring
- auto-generated questions
- planner with schema validation and a repair loop
- spec to SQL, chart selection, insight generation

Next, in order:
1. `translate/to_pandas.py`, `to_dax.py`, `to_excel.py`, `to_tableau.py` —
   same spec, four more renderings. Each is a template function, no LLM.
2. `agents/semantic.py` — one LLM pass over the profile to write a plain
   language description per column. Cached, runs once per upload.
3. `rag/indexer.py` and `rag/retriever.py` — Chroma index over the schema
   cards so the planner only sees relevant columns on wide datasets.
4. `agents/dashboard.py` — 3 to 4 dashboard blueprints with KPI cards, visual
   list, grid positions and slicers, ready to rebuild in Power BI.
5. `report/pdf_builder.py` — Jinja2 template to WeasyPrint, exporting the
   overview, dictionary, quality report, every answered question and the
   dashboard blueprints.
