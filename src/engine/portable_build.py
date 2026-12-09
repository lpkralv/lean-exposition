"""Local, resumable build-and-plan stage for generated targets."""

from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tomllib

import owner_decisions as owner
import review_history
from attempts import Attempts
from estimate import estimate, show_estimate_summary, show_estimate_details
from model_backends import run_claude, run_codex
from build_and_plan import build_and_plan, cache_paths, verify_revisions
from extractor_cache import extractor_path
from inputs import ROOT
from root_coverage import compare, read_json
from run_pipeline import AXIOM_LOG, DEFAULT_AUDIENCE, Pipeline, PipelineError, RunPaused, claude_final, input_hash, read_record


def write_json(path, record):
    path = path.absolute()
    review_history.publish(path.parent, path, (json.dumps(record, indent=2, ensure_ascii=False) + "\n").encode())


def walk_files(root, *, exclude=()):
    def unreadable(error):
        raise error

    for current, dirs, files in os.walk(root, onerror=unreadable):
        dirs[:] = [d for d in dirs if d not in {".git", ".lake"} and Path(current, d) not in exclude]
        for name in files:
            yield Path(current, name)


BUILD_TOOLS = (
    "bin/lean-exposition", "src/engine/portable_cli.py", "src/engine/run_pipeline.py",
    "src/engine/model_json.py", "src/engine/root_coverage.py", "src/engine/portable_build.py", "src/engine/build_and_plan.py", "src/engine/root_axioms.py",
    "src/plan/build_units_v4.py", "src/plan/interface_statements.py", "src/plan/interface_closure.py",
    "src/extract/pipeline.py", "src/extract/build_space.py", "src/extract/extractor_cache.py", "src/extract/graph.py", "src/extract/inputs.py", "src/extract/storage.py", "src/extract/report.py",
    "src/extract/Main.lean", "src/extract/lakefile.lean", "src/extract/lake-manifest.json",
)


def build_inputs(project, source, extractor, *, multi_root=False):
    lakefile = project / "lakefile.toml"
    manifest = project / "lake-manifest.json"
    pin = project / "lean-toolchain"
    config = tomllib.loads(lakefile.read_text())
    dep_sources, libraries = cache_paths(project)
    verify_revisions(project)
    paths = {pin, lakefile, *(ROOT / path for path in BUILD_TOOLS)}
    if manifest.exists():
        paths.add(manifest)
    directories = {source, *dep_sources}
    if multi_root:
        directories.update(project / config.get("srcDir", ".") / lib.get("srcDir", ".")
                           for lib in config.get("lean_lib", []))
    for directory in directories:
        if not directory.is_dir():
            continue
        paths.update(p for p in walk_files(directory) if p.suffix == ".lean")
    packages = json.loads(manifest.read_text()).get("packages", []) if manifest.exists() else []
    for entry, library in zip(packages, libraries, strict=True):
        if library.is_dir():
            paths.update(walk_files(library))
        package = library.parents[3]
        paths.update(p for p in (package / name for name in
                     (entry.get("configFile", "lakefile.toml"), "lakefile.lean", "lake-manifest.json", "lean-toolchain")) if p.is_file())
    toolchain = pin.read_text().strip()
    prefix = Path(subprocess.check_output(
        ["elan", "run", toolchain, "lean", "--print-prefix"], cwd=project, text=True).strip())
    paths.update(prefix / "bin" / name for name in ("lean", "lake"))
    paths.add(extractor)
    hashes = {str(p): input_hash(p, "build-and-plan") if p.is_file() else None for p in sorted(paths)}
    if shutil.which("git"):
        revision = subprocess.run(["git", "-C", project, "rev-parse", "--verify", "HEAD"],
                                  capture_output=True, text=True)
        hashes["Git revision"] = revision.stdout.strip() if revision.returncode == 0 else None
    return hashes


def build_outputs(cfg):
    paths = [cfg.tool / "coverage.json", cfg.planner, cfg.statement_file, cfg.project / AXIOM_LOG, cfg.project / "PROVENANCE.md",
             cfg.tool / "extracted/graph.sqlite", cfg.tool / "extracted/explicit_edges.jsonl",
             cfg.project / "commands.json", cfg.project / "build.log"]
    return {str(p): input_hash(p, "build-and-plan") if p.exists() else None for p in paths}


class PortablePipeline(Pipeline):
    def __init__(self, config, plan, run):
        super().__init__(config)
        self.draft_decisions = None
        self.preview = False
        self.budget_updates = {}
        self.plan = plan
        self.run_dir = run
        self.source = Path(plan["source_root"])
        self.cache = run.parent / "extractors"
        self.build_folder = config.folder("build-and-plan")
        self.manifest = self.build_folder / "step-manifest.json"

    def run_lock(self):
        session = review_history.ACTIVE.get()
        if session and session.run == self.run_dir:
            return nullcontext()  # invocation already holds this pipeline's lock
        if "review_workflow" in self.plan:
            review_history.contained(self.run_dir, self.config.work / f".{self.config.target}-pipeline.lock")
        return super().run_lock()

    def check_blind_path(self, step, source):
        super().check_blind_path(step, source)
        if "review_workflow" in self.plan:
            path = source.resolve()
            generation_summary = (path.name == "SUMMARY.md" and path.is_relative_to(self.run_dir)
                                  and path.relative_to(self.run_dir).parts[0].startswith("review-evidence-"))
            if (generation_summary or path in {self.run_dir / name for name in ("NOTES.md", "SUMMARY.md", "findings-ledger.json")}
                    or path.is_relative_to(self.run_dir / "review-history")
                    or (owner.enabled(self.plan) and path.is_relative_to(self.run_dir / "decisions"))
                    or (path.is_relative_to(self.run_dir / "release-review") and path.name == "SUMMARY.md")):
                raise PipelineError(f"Private review handoff cannot supply evidence: {path}")

    def job(self, step, *args, **kwargs):
        job = super().job(step, *args, **kwargs)
        if job.engine.backend == "codex":
            job = replace(job, prompt=job.prompt.replace(str(self.config.archive) + "/", str(self.config.project) + "/"))
        if self.draft_decisions is not None:
            return replace(job, prompt=job.prompt + owner.prompt(self.draft_decisions, "draft"))
        return job

    def fingerprint(self, job, *, staged=False):
        record = super().fingerprint(job, staged=staged)
        if self.draft_decisions is not None:
            del record["fingerprint"]
            record["owner_decisions"] = self.draft_snapshot_sha256
            record["fingerprint"] = review_history.sha(json.dumps(record, sort_keys=True).encode())
        return record

    def credit_section(self, model_names):
        if self.draft_decisions is not None:
            return owner.credits(self.draft_decisions)
        return super().credit_section(model_names)

    def run_jobs(self, jobs, force, **kwargs):
        try:
            return super().run_jobs(jobs, force, **kwargs)
        finally:
            if "review_workflow" in self.plan:
                review_history.checkpoint()

    def run_credits(self, source):
        super().run_credits(source)
        if "review_workflow" in self.plan:
            review_history.checkpoint()

    def run_citefinal_recheck(self, force, *, required):
        super().run_citefinal_recheck(force, required=required)
        if "review_workflow" in self.plan:
            review_history.checkpoint()

    def admit_batch(self, pending):
        self.environments = self.attempts.admit(pending)

    def dispatch(self, job, blocked, readonly):
        worker = self.attempts.worker(job)

        def invoke():
            if job.engine.backend == "claude":
                code = run_claude(worker, blocked, readonly, env=self.environments[job.engine])
                if code == 0:
                    claude_final(job, job.log.read_text(errors="replace"))
                return code
            if job.engine.backend == "codex":
                return run_codex(worker, blocked, [self.config.project], env=self.environments[job.engine])
            return super(PortablePipeline, self).dispatch(job, blocked, readonly)

        try:
            code = self.attempts.invoke(job, invoke)
            if code:
                raise PipelineError(f"provider exited {code}. See {job.log}")
            return code
        except (OSError, PipelineError, subprocess.TimeoutExpired) as error:
            raise RunPaused(f"Paused at {job.name} ({job.engine.backend}): {error}") from error

    def build_changes(self, inputs, previous):
        if (self.build_folder / ".incomplete").exists():
            return ["incomplete build"]
        if (previous.get("execution", {}).get("status") != "ok"
                or not isinstance(previous.get("inputs"), dict) or not isinstance(previous.get("outputs"), dict)):
            return ["no completed build"]
        for label, old, new in (("input", previous["inputs"], inputs),
                                ("output", previous["outputs"], build_outputs(self.config))):
            changes = [f"{label} changed: {path}" for path in sorted(old.keys() | new.keys())
                       if path not in old or path not in new or old[path] != new[path]]
            if changes:
                return changes
        return []

    def refresh_budgets(self):
        saved = read_record(self.run_dir / "plan.json")
        for key in ("time_cap", "call_cap"):
            value = self.budget_updates.get(key, saved.get(key))
            if value is not None and (type(value) is not int or value < 0):
                raise PipelineError(f"{key} must be a nonnegative integer")
            self.plan[key] = value

    def run_batches(self, steps, force, **kwargs):
        # Pipeline.run holds the same target lock across local and model work.
        cfg = self.config
        if owner.enabled(self.plan):
            # An amendment may have committed after this invocation loaded its target.
            review_history.validate(self.run_dir, self.plan)
            from review_parking import evidence_root
            root = evidence_root(self.run_dir / "release-review", self.plan)
            pointer = max(root.glob("v*/round.json"),
                          key=lambda p: int(p.parent.name[1:]), default=None)
            effective = read_record(pointer) if pointer else self.plan
            self.draft_snapshot_sha256 = effective["owner_decisions"]
            self.draft_decisions = owner.load(self.run_dir, self.draft_snapshot_sha256)
            cfg.audience = (owner.wording(self.draft_decisions, "audience", "draft")
                            or self.plan.get("cli_audience") or DEFAULT_AUDIENCE)
        self.refresh_budgets()
        if not self.preview and "max_rounds" in self.plan.get("review_workflow", {}) and self.plan["call_cap"] is None:
            raise PipelineError("run needs a call cap; pass --call-cap N after the owner approves N calls")
        extractor = extractor_path(cfg.archive, self.cache)
        inputs = build_inputs(cfg.archive, self.source, extractor, multi_root=len(cfg.roots) > 1)
        changes = self.build_changes(inputs, read_record(self.manifest))
        if changes or "build-and-plan" in force:
            print("build-and-plan: " + (", ".join(changes[:5]) or "forced"), flush=True)
            self.build_folder.mkdir(parents=True, exist_ok=True)
            marker = self.build_folder / ".incomplete"
            marker.touch()
            self.mark_stale(self.stale_steps({"build-and-plan"}) - {"build-and-plan"})
            if cfg.tool.exists():
                shutil.rmtree(cfg.tool)
            started = datetime.now(timezone.utc)
            additional_roots = list(zip(cfg.roots[1:], self.plan.get("modules", [])[1:], strict=True))
            build_and_plan(cfg.archive, cfg.module, cfg.root, cfg.tool, source_root=self.source,
                           cache=self.cache, additional_roots=additional_roots,
                           allow_dependency_build=self.plan.get("allow_dependency_build", False),
                           dependency_job_limit=self.plan.get("dependency_job_limit", 200))
            units = json.loads((cfg.planner / "units4.json").read_text())
            by_root = {name: unit for unit in units["spine_units"] for name in unit.get("covered_roots", [])}
            root = by_root[cfg.root]
            if not root.get("statement_pack") or not root.get("statement"):
                raise PipelineError(f"Missing planner statement for {cfg.root}")
            packs = dict.fromkeys(by_root[name]["statement_pack"] for name in cfg.roots)
            cfg.statement_file.write_bytes(b"\n".join((cfg.planner / pack).read_bytes() for pack in packs))
            if inputs[str(extractor)] is None:
                inputs[str(extractor)] = input_hash(extractor, "build-and-plan")
            if inputs != build_inputs(cfg.archive, self.source, extractor, multi_root=len(cfg.roots) > 1):
                raise PipelineError("Build inputs changed during planning. Resume to rebuild.")
            with closing(sqlite3.connect(cfg.tool / "extracted/graph.sqlite")) as graph:
                row = graph.execute("SELECT source_range FROM nodes WHERE id=?", (cfg.root,)).fetchone()
                cone, = graph.execute("SELECT count(*) FROM nodes WHERE id=representative AND in_cone=1").fetchone()
            self.plan.update(statement=root["statement"], line=json.loads(row[0])[0] + 1 if row[0] else None,
                             cone_nodes=cone, revision=inputs.get("Git revision"))
            write_json(self.run_dir / "plan.json", self.plan)
            ended = datetime.now(timezone.utc)
            write_json(self.manifest, {
                "inputs": inputs, "outputs": build_outputs(cfg), "extractor": str(extractor),
                "axiom_log_after_ns": marker.stat().st_mtime_ns,
                "execution": {"start": started.isoformat(), "end": ended.isoformat(),
                              "duration_seconds": (ended - started).total_seconds(),
                              "model": "—", "effort": "—", "backend": "deterministic",
                              "status": "ok", "exit": 0},
            })
            marker.unlink()
            self.log_gate("build-and-plan: ok")
        else:
            print("build-and-plan: skipped", flush=True)
        index = self.plan.get("coverage_index")
        coverage = read_json(cfg.tool / "coverage.json")
        write_json(cfg.tool / "comparison.json", compare(coverage, Path(index) if index else None))
        write_json(self.run_dir / "plan.json", self.plan)
        if "review_workflow" in self.plan:
            review_history.checkpoint()
        self.attempts = Attempts(self.run_dir, self.plan["cone_nodes"], self.plan["call_cap"])
        remaining = [s for s in (cfg.steps if self.preview else steps) if s != "build-and-plan"]
        report = estimate(self, remaining, force, self.attempts.records(), self.plan.get("calibrate", False))
        report.update(refuse_api_key=cfg.models.refuse_api_key, profile=self.plan.get("profile", "local models"), call_cap=self.plan["call_cap"],
                      time_cap=self.plan["time_cap"])
        if "models_sha256" in self.plan:
            report["models_sha256"] = self.plan["models_sha256"]
        write_json(self.run_dir / "estimate.json", report)
        if not self.preview:
            show_estimate_summary(report)
            show_estimate_details(report)
            self.attempts.start_window(self.plan["time_cap"])
            super().run_batches(remaining, force, **kwargs)
            if {"credits", "citefinal", "gate"} <= set(remaining):
                draft = cfg.folder("credits") / "assembled.md"
                gate = self.gate_status()
                # All gate readers receive the same deterministic Lean facts.
                reader_folder, _ = cfg.job_folders("gate", gate["round"])[0]
                print(f"Credited Markdown: {draft}")
                print(f"SHA-256: {input_hash(draft, 'credits')}")
                print(f"Lean facts: {reader_folder / 'facts.md'}")
                print(f"Citation ledger: {cfg.folder('citefinal') / 'citations-final.md'}")
                print(f"Internal gate: {gate['verdict']} ({gate['status']}, round {gate['round']})")
