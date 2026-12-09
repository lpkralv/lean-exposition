"""Durable provider dispatch accounting for a single portable run."""

from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import json
import shutil
import sqlite3
import subprocess
from time import monotonic

from model_config import BACKEND_DEFAULT, BACKEND_FAMILIES, Model
from provider_login import claude_login, codex_login
from provider_defaults import native_engine
from run_pipeline import PipelineError, RunPaused, log_events, token_usage


def required_login(engine, role, cwd):
    backend = engine.backend
    if backend == "template" and engine.refuse_api_key:
        raise RunPaused(f"Paused at {role}: template billing requires explicit refuse_api_key = false")
    program = engine.command[0] if backend == "template" else backend
    if not shutil.which(program):
        raise RunPaused(f"Paused at {role}: missing {backend} executable {program}.")
    try:
        if backend == "claude":
            return claude_login(cwd, role, engine.refuse_api_key)
        if backend == "codex":
            return codex_login(cwd, engine.refuse_api_key)
    except (OSError, PipelineError, subprocess.TimeoutExpired) as error:
        raise RunPaused(f"Paused at {role} ({backend}): {error}") from error


def backend_status(cwd, refuse_api_key=True):
    status = {}
    for backend, family in BACKEND_FAMILIES.items():
        try:
            required_login(Model(backend, "", "", family, refuse_api_key=refuse_api_key), "discovery", cwd)
        except RunPaused as error:
            status[backend] = str(error)
        else:
            status[backend] = None
    return status


def effective_settings(job, log, engine=None):
    values = {}
    for key in ("model", "effort"):
        selected = getattr(engine or job.engine, key)
        source = "native" if selected != getattr(job.engine, key) else "configured"
        values[key] = (selected, source) if selected != BACKEND_DEFAULT else (None, "unreported")
    for event in log_events(log):
        if event.get("subtype") == "init" or event.get("type") in ("thread.started", "turn.started", "turn_context"):
            metadata = event.get("payload", event)
        elif job.engine.backend == "claude" and event.get("type") == "assistant":
            metadata = event.get("message")
        else:
            continue
        if isinstance(metadata, dict):
            for key, value in (("model", metadata.get("model")),
                               ("effort", metadata.get("effort") or metadata.get("reasoning_effort"))):
                if isinstance(value, str) and value.strip():
                    values[key] = (value, "reported")
    return (*values["model"], *values["effort"])


class Attempts:
    def __init__(self, directory, cone, call_cap):
        self.path = directory / "attempts.sqlite"
        self.cone = cone
        self.call_cap = call_cap
        self.cap_required = (directory / "plan.json").is_file()
        self.deadline = None
        self.engines = {}
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS starts (
                    id INTEGER PRIMARY KEY, job TEXT, role TEXT, kind TEXT, backend TEXT,
                    model TEXT, effort TEXT, cone INTEGER, started TEXT);
                CREATE TABLE IF NOT EXISTS finishes (
                    id INTEGER PRIMARY KEY, ended TEXT, seconds REAL, outcome TEXT, tokens TEXT);
            """)

    def packet_directory(self):
        root = self.path.parent / "private-packets"
        if root.resolve() != root:
            raise PipelineError("Linked private packet directory")
        root.mkdir(mode=0o700, exist_ok=True)
        return root

    def start_window(self, seconds):
        self.deadline = monotonic() + seconds if seconds is not None else None

    def check(self, db, count):
        if count:
            if self.cap_required and self.call_cap is None:
                raise RunPaused("Live dispatch needs an approved call cap. Pass --call-cap N.")
            used, = db.execute("SELECT count(*) FROM starts").fetchone()
            if self.call_cap is not None and used + count > self.call_cap:
                raise RunPaused(f"Paused before dispatch: {used} prior calls + {count} pending "
                                f"exceeds call cap {self.call_cap}.")
            if self.deadline is not None and monotonic() >= self.deadline:
                raise RunPaused("Paused before dispatch: elapsed time budget reached.")

    def admit(self, jobs):
        with closing(sqlite3.connect(self.path)) as db:
            self.check(db, len(jobs))
            if jobs and db.execute("SELECT 1 FROM sqlite_master WHERE name='call_settings'").fetchone():
                # Pin native defaults across clean sessions and process restarts.
                # The run lock serializes admission outside the parallel reader batch.
                for job in jobs:
                    engine = job.engine
                    if engine in self.engines or BACKEND_DEFAULT not in (engine.model, engine.effort):
                        continue
                    row = db.execute("SELECT dispatch_model, dispatch_effort FROM starts JOIN call_settings USING (id) "
                                     "WHERE backend=? AND model=? AND effort=? ORDER BY id LIMIT 1",
                                     (engine.backend, engine.model, engine.effort)).fetchone()
                    if row:
                        self.engines[engine] = replace(engine, model=row[0], effort=row[1])
        environments = {}
        for job in jobs:
            if job.engine not in environments:
                environments[job.engine] = required_login(job.engine, job.name, self.path.parent)
                if job.engine not in self.engines:
                    self.engines[job.engine] = native_engine(job.engine, self.path.parent, environments[job.engine])
        return environments

    def worker(self, job):
        return replace(job, engine=self.engines.get(job.engine, job.engine))

    def invoke(self, job, dispatch, *, prepare=None):
        kind = "loss-repair" if job.loss_repair else "retry" if job.retry else "initial"
        if job.format_repair:
            kind = "format-repair"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("BEGIN IMMEDIATE")
            self.check(db, 1)
            attempt = db.execute("INSERT INTO starts VALUES (NULL,?,?,?,?,?,?,?,?)",
                                 (job.name, job.role, kind, job.engine.backend, job.model, job.effort,
                                  self.cone, datetime.now(timezone.utc).isoformat())).lastrowid
            # Migrate older ledgers only on a new admission. A frozen replay
            # can inspect the prior schema without changing its database bytes.
            db.execute("CREATE TABLE IF NOT EXISTS call_settings (id INTEGER PRIMARY KEY, "
                       "actual_model TEXT, model_source TEXT, actual_effort TEXT, effort_source TEXT, "
                       "dispatch_model TEXT, dispatch_effort TEXT)")
            engine = self.engines.get(job.engine, job.engine)
            db.execute("INSERT INTO call_settings VALUES (?,?,?,?,?,?,?)",
                       (attempt, *effective_settings(job, "", engine), engine.model, engine.effort))
            db.commit()
            started = monotonic()
            outcome = "error"
            previous_log = job.log.stat() if job.log.exists() else None
            try:
                if prepare is not None:
                    prepare(attempt)
                code = dispatch()
                outcome = f"exit {code}"
                return code
            finally:
                log = job.log.read_text(errors="replace") if job.log.is_file() and job.log.stat() != previous_log else ""
                db.execute("UPDATE call_settings SET actual_model=?, model_source=?, actual_effort=?, effort_source=? "
                           "WHERE id=?", (*effective_settings(job, log, engine), attempt))
                tokens = token_usage(log, codex=job.engine.backend == "codex")
                db.execute("INSERT INTO finishes VALUES (?,?,?,?,?)",
                           (attempt, datetime.now(timezone.utc).isoformat(), monotonic() - started,
                            outcome, json.dumps(tokens)))
                db.commit()

    def records(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            has_settings = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='call_settings'").fetchone()
            join = "LEFT JOIN call_settings USING (id)" if has_settings else ""
            rows = db.execute(f"SELECT * FROM starts LEFT JOIN finishes USING (id) {join} ORDER BY id")
            return [dict(row) | {"tokens": json.loads(row["tokens"] or '"unknown"')} for row in rows]
