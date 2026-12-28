"""Durable provider dispatch accounting for a single portable run."""

from collections import Counter
from contextlib import closing, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
import shutil
import sqlite3
import subprocess
from threading import Lock
from time import monotonic

from model_config import BACKEND_DEFAULT, BACKEND_FAMILIES, Model
from provider_login import claude_login, codex_login
from provider_defaults import native_engine
from run_pipeline import FamilyBudgetPaused, PipelineError, ProviderAccessPaused, RunPaused, log_events, read_record, token_usage


DISPATCH_DENIED = ContextVar("dispatch_denied", default=False)
FAKE_PROVIDER = "LEAN_EXPOSITION_FAKE_PROVIDER"
FAKE_LEDGER = "fake-attempts.sqlite"


def fake_enabled():
    return os.environ.get(FAKE_PROVIDER) == "1"


class FamilyBudget:
    def __init__(self, caps):
        self.caps = caps
        self.started = Counter()
        self.lock = Lock()

    def remaining(self, backend):
        return self.caps.get(backend, float("inf")) - self.started[backend]

    def options(self):
        return [arg for backend, cap in self.caps.items() for arg in (f"--{backend}-call-cap", str(cap))]

    def split(self, jobs):
        allowed, waiting = [], []
        reserved = Counter()
        for job in jobs:
            backend = job.engine.backend
            if reserved[backend] < self.remaining(backend):
                allowed.append(job)
                reserved[backend] += 1
            else:
                waiting.append(job)
        return allowed, waiting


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
    def __init__(self, directory, cone, call_cap, *, family_budget=None):
        self.real_path = directory / "attempts.sqlite"
        self.fake = fake_enabled()
        self.fake_path = directory / FAKE_LEDGER
        self.path = self.fake_path if self.fake else self.real_path
        self.cone = cone
        self.call_cap = call_cap
        self.family_budget = family_budget
        self.no_dispatch = DISPATCH_DENIED.get()
        from review_history import converging
        plan_path = directory / "plan.json"
        plan = read_record(plan_path)
        self.cap_required = plan_path.is_file() and not (converging(plan) or plan.get("call_cap_waived"))
        self.deadline = None
        self.engines = {}
        self.cost_question = None
        self.record_after = 0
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
            if self.no_dispatch:
                raise RunPaused("Dispatch disabled before provider admission.")
            if not self.fake and self.fake_path.exists():
                raise RunPaused(f"Rehearsal state requires {FAKE_PROVIDER}=1. Use the original state for live dispatch.")
            if self.cap_required and self.call_cap is None:
                raise RunPaused("Live dispatch needs an approved call cap. Pass --call-cap N.")
            used = self.used(db)
            if self.call_cap is not None and used + count > self.call_cap:
                raise RunPaused(f"Paused before dispatch: {used} prior calls + {count} pending "
                                f"exceeds call cap {self.call_cap}.")
            if self.deadline is not None and monotonic() >= self.deadline:
                raise RunPaused("Paused before dispatch: elapsed time budget reached.")

    def preflight(self, jobs, *, stage=None):
        if not jobs or self.cost_question is None:
            return
        with closing(sqlite3.connect(self.path)) as db:
            used = self.used(db)
        if self.call_cap is not None and used + len(jobs) > self.call_cap:
            question = self.cost_question(used, self.call_cap, jobs, stage)
            raise RunPaused(question)

    def split_batch(self, jobs):
        if self.family_budget is None:
            return jobs, []
        return self.family_budget.split(jobs)

    def admit(self, jobs):
        _, waiting = self.split_batch(jobs)
        if waiting:
            raise FamilyBudgetPaused(waiting)
        self.preflight(jobs)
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
                environments[job.engine] = {} if self.fake else required_login(job.engine, job.name, self.path.parent)
                if job.engine not in self.engines:
                    self.engines[job.engine] = (job.engine if self.fake else
                                                native_engine(job.engine, self.path.parent, environments[job.engine]))
        return environments

    def worker(self, job):
        return replace(job, engine=self.engines.get(job.engine, job.engine))

    def invoke(self, job, dispatch, *, prepare=None, fake_dispatch=None):
        if self.fake:
            if fake_dispatch is None:
                raise PipelineError(f"No fake provider transport for {job.name}")
            dispatch = fake_dispatch
        kind = "loss-repair" if job.loss_repair else "retry" if job.retry else "initial"
        if job.format_repair:
            kind = "format-repair"
        with closing(sqlite3.connect(self.path)) as db:
            # Acquire SQLite's write lock first, then hold the invocation's
            # counter lock through commit so parallel starts see the debit.
            db.execute("BEGIN IMMEDIATE")
            budget = self.family_budget
            with budget.lock if budget is not None else nullcontext():
                _, waiting = self.split_batch([job])
                if waiting:
                    raise FamilyBudgetPaused(waiting)
                self.check(db, 1)
                ident = None
                if self.fake:
                    last, = db.execute("SELECT max(id) FROM starts").fetchone()
                    ident = max(last or 0, self.prior_summary()[1]) + 1
                attempt = db.execute("INSERT INTO starts VALUES (?,?,?,?,?,?,?,?,?)",
                                     (ident, job.name, job.role, kind, job.engine.backend, job.model, job.effort,
                                      self.cone, datetime.now(timezone.utc).isoformat())).lastrowid
                # Frozen replays may inspect the old schema without changing its bytes.
                db.execute("CREATE TABLE IF NOT EXISTS call_settings (id INTEGER PRIMARY KEY, "
                           "actual_model TEXT, model_source TEXT, actual_effort TEXT, effort_source TEXT, "
                           "dispatch_model TEXT, dispatch_effort TEXT)")
                engine = self.engines.get(job.engine, job.engine)
                db.execute("INSERT INTO call_settings VALUES (?,?,?,?,?,?,?)",
                           (attempt, *effective_settings(job, "", engine), engine.model, engine.effort))
                db.commit()
                if budget is not None:
                    budget.started[job.engine.backend] += 1
            started = monotonic()
            outcome = "error"
            previous_log = job.log.stat() if job.log.exists() else None
            try:
                if prepare is not None:
                    prepare(attempt)
                code = dispatch()
                outcome = f"exit {code}"
                return code
            except ProviderAccessPaused:
                outcome = "access paused"
                raise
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
        return [row for row in self.all_records() if row["id"] > self.record_after]

    def all_records(self):
        prior = self.read_records(self.real_path) if self.fake and self.real_path.exists() else []
        return prior + self.read_records(self.path)

    def prior_summary(self):
        if not self.fake or not self.real_path.exists():
            return 0, 0
        with closing(sqlite3.connect(self.real_path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("SELECT count(*), coalesce(max(id), 0) FROM starts").fetchone()

    def used(self, db):
        used, = db.execute("SELECT count(*) FROM starts").fetchone()
        return self.prior_summary()[0] + used

    @staticmethod
    def read_records(path):
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            has_settings = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='call_settings'").fetchone()
            join = "LEFT JOIN call_settings USING (id)" if has_settings else ""
            rows = db.execute(f"SELECT * FROM starts LEFT JOIN finishes USING (id) {join} ORDER BY id")
            return [dict(row) | {"tokens": json.loads(row["tokens"] or '"unknown"')} for row in rows]
