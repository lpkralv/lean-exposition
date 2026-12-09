"""Plan a Lean declaration locally and resume its exposition by run ID."""

import argparse
from contextlib import nullcontext, redirect_stdout
import json
import os
from pathlib import Path
import re
import shlex
import shutil
from tempfile import TemporaryDirectory
import subprocess
import sys
import tomllib
import uuid

import review_history
import owner_decisions as owner
import owner_interview

from model_profiles import PROFILES, profile_toml
from model_config import BACKEND_FAMILIES, ModelConfig
from attempts import backend_status
from estimate import show_estimate_summary, show_estimate_details
from portable_build import PortablePipeline, build_inputs, walk_files, write_json
from build_and_plan import cache_paths
from review_revision import checked_disposition, receipt_notice, review
from run_pipeline import Config, HERE, ORDER, PipelineError, declaration_names, read_record, target_lock


def state_directory(override=None):
    if chosen := override or os.environ.get("LEAN_EXPOSITION_STATE"):
        return Path(chosen).expanduser().resolve()
    default = Path.home() / ("Library/Application Support" if sys.platform == "darwin" else ".local/state")
    return (Path(os.environ.get("XDG_STATE_HOME") or default) / "lean-exposition").resolve()


def check_location(directory, project, explicit=False):
    if any(directory.is_relative_to(p) or p.is_relative_to(directory) for p in (project, HERE.parents[1])):
        raise PipelineError(f"Choose --state-dir outside the source project and tool installation: {directory}")
    if not explicit and any((p / ".git").exists() for p in (directory, *directory.parents)):
        raise PipelineError(f"Use --state-dir to select run state inside a Git checkout: {directory}")


def resolve_root(project, root, module):
    lakefile = project / "lakefile.toml"
    if not lakefile.is_file() or (project / "lakefile.lean").exists():
        raise PipelineError(f"Expected a declarative Lake project at {lakefile}")
    config = tomllib.loads(lakefile.read_text())
    _, libraries = cache_paths(project)
    packages = {library.parents[3] for library in libraries}
    sources = sorted({(project / config.get("srcDir", ".") / lib.get("srcDir", ".")).resolve()
                      for lib in config.get("lean_lib") or [{}]})
    matches = []
    for source in sources:
        if not source.is_relative_to(project):
            raise PipelineError(f"Source root outside project: {source}")
        if module:
            if not all(p.isidentifier() for p in module.split(".")):
                raise PipelineError(f"Invalid Lean module: {module}")
            paths = [source.joinpath(*module.split(".")).with_suffix(".lean")]
        else:
            paths = walk_files(source, exclude=packages)
        for path in paths:
            if path.suffix != ".lean" or not path.is_file() or path.name == "lakefile.lean":
                continue
            mod = ".".join(path.relative_to(source).with_suffix("").parts)
            if not all(p.isidentifier() for p in mod.split(".")):
                continue
            for name in declaration_names(path.read_text(), qualified=True):
                if name == root or ("." not in root and name.rsplit(".", 1)[-1] == root):
                    matches.append((name, mod, source, path))
    if len(matches) != 1:
        candidates = "\n".join(f"  {name} --module {mod} ({p})" for name, mod, _, p in matches)
        if candidates:
            raise PipelineError(f"Ambiguous root {root}. Select a qualified name and --module:\n{candidates}")
        raise PipelineError(f"No declaration {root} in {module or 'project modules'}. "
                            f"Searched {', '.join(map(str, sources))}")
    return matches[0]


def target_fields(plan, run):
    build = run / "build"
    fields = {
        "target": plan["target"], "root": plan["root"], "module": plan["module"],
        "archive_source": plan["project"], "tool_dir": str(build), "build_project": str(build / "project"),
        "planner_dir": str(build / "planner"), "work_dir": str(run / "jobs"),
        "statement_file": str(build / "root.lean.txt"), "build_cache": str(Path(plan["project"]) / ".lake"),
    }
    if len(plan.get("roots", [])) > 1:
        fields.update(roots=plan["roots"], modules=plan["modules"])
    if plan.get("audience") is not None:
        fields["audience"] = plan["audience"]
    if plan.get("main_theorem"):
        fields["main_theorem"] = plan["main_theorem"]
    return fields


def nonnegative(value):
    n = int(value)
    if n < 0:
        raise argparse.ArgumentTypeError("must be nonnegative")
    return n


def positive(value):
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return n


FEATURES = ("review-history", owner.FEATURE, "citation-inventory", "stable-prefixes", "collateral-check", "evidence-retry")


def create_plan(args, state):
    project = args.project.resolve()
    explicit = bool(args.state_dir or os.environ.get("LEAN_EXPOSITION_STATE"))
    check_location(state, project, explicit)
    _, libraries = cache_paths(project)
    for library in libraries:
        if state.is_relative_to(library.parents[3]):
            raise PipelineError(f"Choose --state-dir outside dependency {library.parents[3]}")
    selected = list(dict.fromkeys(resolve_root(project, root, args.module) for root in args.root))
    name, module, source, path = selected[0]
    run = state / uuid.uuid4().hex
    plan = {"version": 1, "run_id": run.name, "project": str(project), "root": name, "module": module,
            "roots": [r[0] for r in selected], "modules": [r[1] for r in selected],
            "main_theorem": args.main_theorem, "audience": args.audience,
            "source_root": str(source), "file": str(path.relative_to(project)),
            "target": re.sub(r"[^A-Za-z0-9._-]", "-", name).strip(".-")[:100] or "theorem"}
    plan.update(explicit_state=explicit, allow_dependency_build=args.allow_dependency_build,
                dependency_job_limit=args.dependency_job_limit,
                profile="custom" if args.models else (args.profile or "session"),
                call_cap=args.call_cap, time_cap=args.time_cap, calibrate=args.calibrate)
    if args.review_workflow and not args.legacy_workflow:
        raise PipelineError("Use --legacy-workflow to reproduce an earlier feature selection")
    features = set(args.review_workflow or []) if args.legacy_workflow else set(FEATURES)
    if args.legacy_workflow and args.max_rounds != 3:
        raise PipelineError("--max-rounds is for new workflows")
    if args.owner_decisions or owner.FEATURE in features:
        raw = args.owner_decisions.read_bytes() if args.owner_decisions else review_history.encoded(owner.form())
        snapshot = owner.prepare(raw, name)
        features.add(owner.FEATURE)
        plan["owner_decisions"] = review_history.sha(review_history.encoded(snapshot))
        audience = owner.wording(snapshot, "audience", "draft")
        chosen = snapshot["answers"].get("audience", {})
        owner.check(not args.audience or chosen.get("status") != "answered"
                    or args.audience == chosen["wording"], "conflicting --audience")
        plan["cli_audience"] = args.audience
        plan["audience"] = audience or args.audience
    if features:
        plan["review_workflow"] = review_history.workflow(features, plan.get("owner_decisions"),
                                                          None if args.legacy_workflow else args.max_rounds)
    if args.coverage_index:
        plan["coverage_index"] = str(args.coverage_index.resolve())
    if not plan["target"][0].isalnum():
        plan["target"] = "theorem-" + plan["target"]
    fields = target_fields(plan, run) | {
        "models_file": "models.toml",
        "max_gate_rounds": args.max_fix_rounds,
        "steps": ORDER[:ORDER.index("credits") + 1],
    }
    if plan["profile"] == "mixed":
        # Release citation verification shares the literature assignment. Keep
        # the drafting scope and citation checks on the checker backend too.
        fields["overrides"] = {step: {"level": "standard"} for step in ("scope", "citecheck", "citefinal")}
    if args.standing_report:
        fields["standing_report"] = str(args.standing_report.resolve())
    routing = None
    if args.models is None:
        if args.refuse_api_key is None:
            args.refuse_api_key = True
        routing = profile_toml(args)
    elif any(getattr(args, key) is not None for key in
             ("backend", "model", "effort", "claude_model", "claude_effort", "codex_model", "codex_effort")) or args.refuse_api_key is not None:
        raise PipelineError("Set routing and refuse_api_key in the selected --models file")
    if args.models:
        routing = args.models.read_bytes().decode("utf-8")
    Config(fields, run, ModelConfig(tomllib.loads(routing)), allow_worktree=explicit)
    plan["models_sha256"] = review_history.sha(routing.encode())
    run.mkdir(mode=0o700, parents=True)
    if owner.FEATURE in features:
        owner.store(run, raw, snapshot)
    if routing:
        (run / "models.toml").write_text(routing)
    overrides = fields.pop("overrides", {})
    target = "".join(f"{k} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in fields.items())
    for step, settings in overrides.items():
        target += f'[overrides.{step}]\nlevel = "{settings["level"]}"\n'
    (run / "target.toml").write_text(target, encoding="utf-8")
    if "review_workflow" in plan:
        review_history.seal(run, plan)
    if args.owner_decisions and not review_history.has_history(plan):
        review_history.publish(run, run / "SUMMARY.md", owner.summary(snapshot).encode())
    write_json(run / "plan.json", plan)
    return run


def load_run(run):
    plan = read_record(run / "plan.json")
    if plan.get("version") != 1 or plan.get("run_id") != run.name:
        raise PipelineError(f"Missing or incompatible saved plan at {run}")
    review_history.validate(run, plan)
    project = Path(plan["project"])
    check_location(run.parent, project, plan.get("explicit_state", False))
    data = tomllib.loads((run / "target.toml").read_text())
    if any(data.get(k) != v for k, v in target_fields(plan, run).items()):
        raise PipelineError("Generated target identity and paths changed. Use plan to select a new root.")
    if data.get("interfaces"):
        raise PipelineError("Released interfaces require the legacy target runner")
    if "models_sha256" in plan and (data.get("models_file") != "models.toml" or
            review_history.sha(review_history.contained(run, run / "models.toml").read_bytes()) != plan["models_sha256"]):
        raise PipelineError("Model configuration differs from the plan and estimate")
    cfg = Config(data, run, allow_worktree=plan.get("explicit_state", False))
    # Only the fixed build directory belonging to this run may be replaced.
    if cfg.tool != run / "build" or cfg.work != run / "jobs":
        raise PipelineError(f"Run directories must stay inside {run}")
    return plan, PortablePipeline(cfg, plan, run)


def project_shadow(source, destination, decision_form=None, citation_inventory=False):
    """Take a separate copy before allocating a lock or writing any handoff."""
    destination = destination.resolve()
    if (destination.is_relative_to(source.parent) or source.parent.is_relative_to(destination)
            or destination.is_relative_to(HERE.parents[1])):
        raise PipelineError("Choose a separate shadow state directory")
    source_plan = read_record(source / "plan.json")
    if source_plan.get("run_id") != source.name:
        raise PipelineError("Expected a saved run for shadow projection")
    check_location(destination, Path(source_plan["project"]), explicit=True)
    destination.mkdir(parents=True, exist_ok=True)
    run = destination / source.name
    if run.exists():
        raise PipelineError(f"Shadow run already exists: {run}")
    with TemporaryDirectory(dir=destination) as temporary:
        stage = Path(temporary) / source.name
        shutil.copytree(source, stage, symlinks=True)
        plan = json.loads(review_history.contained(stage, stage / "plan.json").read_bytes())
        if plan.get("run_id") != source.name or "review_workflow" in plan:
            raise PipelineError("Shadow projection requires a frozen legacy plan")
        plan.update(review_workflow=review_history.workflow(), history_shadow=True)
        if decision_form:
            raw = decision_form.read_bytes()
            digest = owner.store(stage, raw, owner.prepare(raw, plan["root"]))
            plan.update(owner_decisions=digest, review_workflow=review_history.workflow(["review-history", owner.FEATURE], digest))
        if citation_inventory:
            from citation_inventory import FEATURE, project_legacy
            plan["review_workflow"] = review_history.workflow(
                [*plan["review_workflow"]["features"], FEATURE], plan.get("owner_decisions"))
            project_legacy(stage)
        review_history.seal(stage, plan)
        review_history.publish(stage, stage / "plan.json", review_history.encoded(plan))
        stage.rename(run)
    target = plan["target"]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", target):
        raise PipelineError("Invalid archived target name")
    work = run / "jobs"
    review_history.contained(run, work / f".{target}-pipeline.lock")
    with review_history.invocation(run, plan, target_lock(work, target), "history-shadow " + source.name, 0, shadow=True):
        pass
    print(f"Shadow handoffs: {run}")


def show_status(pipeline):
    previous = read_record(pipeline.manifest)
    if previous.get("extractor"):
        try:
            inputs = build_inputs(pipeline.config.archive, pipeline.source, Path(previous["extractor"]),
                                  multi_root=len(pipeline.config.roots) > 1)
            changes = pipeline.build_changes(inputs, previous)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            changes = [str(error)]
    else:
        changes = ["no completed build"]
    print("build-and-plan: " + ("stale (" + ", ".join(changes[:5]) + ")" if changes else "current"))
    print("Recorded job states:")
    for name, path in pipeline.execution_manifests(pipeline.config.steps):
        if name == "build-and-plan":
            continue
        status = read_record(path).get("execution", {}).get("status", "pending")
        if (path.parent / ".incomplete").exists():
            status = "incomplete"
        print(f"  {name}: {status}")
    root = pipeline.run_dir / "release-review"
    from review_parking import evidence_root
    root = evidence_root(root, pipeline.plan)
    current = checked_disposition(root)
    for file in sorted(root.glob("v*/round.json")):
        state = read_record(file)
        print(f"Release review {file.parent.name}: {state['manuscript_sha256']}")
        for receipt in sorted(file.parent.glob("*/result.json")):
            if notice := receipt_notice(read_record(receipt)):
                print(f"  {receipt.parent.name}: {notice}")
        if not current:
            outcome = read_record(file.parent / "revise/outcome.json")
            for key, reason in outcome.get("unresolved", {}).items():
                print(f"  Unresolved in {file.parent.name} revision: {key}: {reason}")
        if origin := state.get("provenance"):
            print(f"  {origin['type']} manuscript: {origin['path']} (SHA-256 {origin['sha256']})")
        for name, slot in state["slots"].items():
            print(f"  {name}: {slot['status']} ({slot['engine']['family']})")
    if limit := pipeline.plan.get("review_workflow", {}).get("max_rounds"):
        print(f"Version limit: {limit}")
    if current:
        from review_parking import would_park
        print(f"Review {current['status']}: {root / current['manuscript']}")
        if current["status"] == "ready for owner" and "max_rounds" in pipeline.plan.get("review_workflow", {}):
            from package_export import approval_target, owner_decision
            _, identity, _ = approval_target(root, current)
            print(f"Disposition SHA-256: {identity['disposition_sha256']}")
            try:
                owner_decision(root, current)
            except PipelineError:
                print("Release approval: required")
            else:
                print("Release approval: recorded")
        if would_park(current):
            print(f"Parked {current['manuscript_sha256']}. Resume with --retry-evidence.")
            for row in current["obligations"]:
                print(f"  {row['id']} ({row['category']}): {row['action']}")
        for key in current.get("adjudicator_findings", []):
            print(f"  Adjudicator finding: {key}")
        for qualification in current.get("qualifications", []):
            print(f"  Qualification: {qualification}")
        for blocker in current["blockers"]:
            print(f"  {blocker}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    backends = commands.add_parser("backends", help="check local provider logins without a model call")
    commands.add_parser("owner-decisions-form", help="print a blank JSON owner form")
    plan_parser = commands.add_parser("plan", help="build the local evidence and save a run")
    plan_parser.add_argument("--legacy-workflow", action="store_true", help="reproduce an old run's workflow at plan creation")
    plan_parser.add_argument("--max-rounds", type=positive, default=3, help="maximum manuscript review versions (default: 3)")
    plan_parser.add_argument("--review-workflow", action="append", choices=FEATURES,
                             help="select an earlier opt-in feature with --legacy-workflow (repeatable)")
    plan_parser.add_argument("--owner-decisions", type=Path, help="freeze this private owner form at planning")
    plan_parser.add_argument("--project", type=Path, default=Path.cwd())
    plan_parser.add_argument("--root", required=True, action="append")
    plan_parser.add_argument("--module")
    plan_parser.add_argument("--main-theorem")
    plan_parser.add_argument("--audience", help="intended reader of the exposition")
    plan_parser.add_argument("--coverage-index", type=Path)
    plan_parser.add_argument("--standing-report", type=Path)
    plan_parser.add_argument("--allow-dependency-build", action="store_true")
    plan_parser.add_argument("--dependency-job-limit", type=nonnegative, default=200)
    models = plan_parser.add_mutually_exclusive_group()
    models.add_argument("--models", type=Path)
    models.add_argument("--profile", choices=PROFILES, help="role assignments (default: session)")
    for sub in (plan_parser, backends):
        sub.add_argument("--refuse-api-key", action=argparse.BooleanOptionalAction, default=True if sub is backends else None,
                         help="require subscription authentication (default: enabled)")
    plan_parser.add_argument("--backend", choices=tuple(BACKEND_FAMILIES), help="calling backend or mixed author")
    plan_parser.add_argument("--model", help="author backend's model")
    plan_parser.add_argument("--effort", help="author backend's reasoning effort")
    for backend in BACKEND_FAMILIES:
        for field in ("model", "effort"):
            plan_parser.add_argument(f"--{backend}-{field}", help=f"{backend} {field} override")
    plan_parser.add_argument("--max-fix-rounds", type=nonnegative, default=2)
    plan_parser.add_argument("--calibrate", action="store_true",
                             help="use comparable attempts from this run for local forecasts")
    preview = commands.add_parser("estimate", help="refresh local evidence and remaining forecast")
    run_parser = commands.add_parser("run", help="resume the selected pipeline stages")
    run_parser.add_argument("--force", choices=ORDER, action="append", default=[])
    review_parser = commands.add_parser("review", help="review, adjudicate and recheck the versioned exposition")
    versions = review_parser.add_mutually_exclusive_group()
    versions.add_argument("--manuscript", type=Path, help="adopt external Markdown as the first version")
    review_parser.add_argument("--amend-owner-decisions", type=Path, help="supersede named answers with this revision")
    credits = review_parser.add_mutually_exclusive_group()
    credits.add_argument("--generate-credits", action="store_true", help="append missing credits before adopting v1")
    review_parser.add_argument("--authorship", metavar="TEXT", help="owner-supplied authorship line for generated credits")
    credits.add_argument("--credits-heading", metavar="TEXT", help="level-2 heading for manuscript credits")
    review_parser.add_argument("--source-pdf", type=Path, help="freeze a source PDF tracked at HEAD in a GitHub checkout")
    review_parser.add_argument("--focus", type=Path, help="freeze a note for every release reader")
    review_parser.add_argument("--retry-editorial", action="store_true", help="retry a failed editorial reply or a pending adjudication with repair holds")
    versions.add_argument("--retry-evidence", action="store_true", help="rerun evidence and release gates on the parked manuscript")
    versions.add_argument("--retry-citations", action="store_true", help="retry a saved citation validation failure")
    versions.add_argument("--import-reply", type=Path, help="import a saved adjudicator or citation log for this run")
    review_parser.add_argument("--attempt", type=int, help="attempt ledger ID of the imported response")
    review_parser.add_argument("--attest", help="operator attestation that the log reviewed this exact packet")
    versions.add_argument("--owner-ruling", type=Path, help="apply YAML or JSON decisions to held findings")
    versions.add_argument("--revision", type=Path, help="submit edited Markdown as a new review version")
    for sub in (plan_parser, run_parser, review_parser):
        sub.add_argument("--call-cap", type=nonnegative, help="total provider attempts for this run ID")
        sub.add_argument("--time-cap", type=nonnegative, help="model dispatch window in seconds per invocation")
    shadow = commands.add_parser("history-shadow", help="project a frozen legacy run in a separate offline copy")
    shadow.add_argument("--citation-inventory", action="store_true", help="inventory historical citation ledgers offline")
    shadow.add_argument("--owner-decisions", type=Path, help="evaluate a plan-time form in the offline copy")
    shadow.add_argument("--dest", required=True, type=Path, help="separate directory for shadow runs")
    owner_interview.add_commands(commands)
    approval = commands.add_parser("approve-release", help="record the owner's release decision for exact reviewed bytes")
    approval.add_argument("--version", type=positive, required=True)
    approval.add_argument("--sha256", required=True)
    approval.add_argument("--disposition-sha256", required=True)
    approval.add_argument("--public-url", action="append", default=[])
    approval.add_argument("--output-license")
    status = commands.add_parser("status", help="inspect build freshness and recorded jobs")
    export = commands.add_parser("export", help="package a reading copy or an owner-approved release")
    export.add_argument("--dest", required=True, type=Path)
    export.add_argument("--purpose", choices=("reading", "release"), default="reading")
    export.add_argument("--version", type=int, help="select a frozen version number")
    export.add_argument("--sha256", help="require these exact manuscript bytes")
    export.add_argument("--public-url", action="append", default=[], metavar="URL",
                        help="include this verified public link in a reading copy (repeatable)")
    export.add_argument("--replace", action="store_true", help="replace a previously exported bundle")
    for sub in (preview, run_parser, review_parser, status, export, shadow, approval):
        sub.add_argument("run_id")
    for sub in commands.choices.values():
        sub.add_argument("--state-dir", type=Path, default=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.command == "owner-decisions-form":
            print(json.dumps(owner.form(), indent=2, ensure_ascii=False))
            return 0
        if args.command == "backends":
            for backend, reason in backend_status(Path.cwd(), args.refuse_api_key).items():
                print(f"{backend}: " + (f"unavailable ({reason})" if reason else "available"))
            return 0
        state = state_directory(args.state_dir)
        if args.command in owner_interview.COMMANDS:
            owner_interview.execute(args, state, load_run)
            return 0
        if args.command == "plan":
            run = create_plan(args, state)
        else:
            if not re.fullmatch("[0-9a-f]{32}", args.run_id):
                raise PipelineError(f"Invalid run ID: {args.run_id}")
            run = state / args.run_id
        if args.command == "history-shadow":
            project_shadow(run, args.dest, args.owner_decisions, args.citation_inventory)
            return 0
        plan, pipeline = load_run(run)
        history = nullcontext()
        if review_history.has_history(plan) and args.command in {"plan", "run", "estimate", "review", "export"}:
            command = shlex.join(["lean-exposition", *(sys.argv[1:] if argv is None else map(str, argv))])
            history = review_history.invocation(run, plan, pipeline.run_lock(), command, getattr(args, "call_cap", None))
        with history:
            execute(args, state, run, plan, pipeline)
    except (PipelineError, OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"lean-exposition: {error}\n")
    return 0


def execute(args, state, run, plan, pipeline):
    resume = "review" if args.command == "review" else "run"
    resume_args = ["lean-exposition", resume, run.name]
    if plan.get("explicit_state"):
        resume_args.extend(["--state-dir", str(state)])
    run_info = f"Run ID: {run.name}\nRun directory: {run}\nResume: {shlex.join(resume_args)}"
    if args.command != "plan":
        print(run_info, flush=True)
    pipeline.preview = args.command in {"plan", "estimate"}
    if args.command in {"run", "review"}:
        pipeline.budget_updates = {key: getattr(args, key) for key in ("call_cap", "time_cap")
                                   if getattr(args, key) is not None}
    if args.command == "approve-release":
        from package_export import approve_release
        with pipeline.run_lock():
            approve_release(pipeline, args)
    elif args.command == "export":
        from package_export import export_bundle
        with pipeline.run_lock():
            export_bundle(pipeline, args)
    elif args.command == "review":
        review(pipeline, args.revision, args.manuscript, args.focus, args.credits_heading, args.owner_ruling,
               source_pdf=args.source_pdf, generate_credits=args.generate_credits, authorship=args.authorship,
               import_reply=args.import_reply, attempt=args.attempt, attest=args.attest, retry_citations=args.retry_citations,
               retry_editorial=args.retry_editorial, retry_evidence=args.retry_evidence, amend=args.amend_owner_decisions)
    elif args.command == "status":
        show_status(pipeline)
    elif args.command in {"run", "estimate"}:
        steps = pipeline.config.steps
        if set(getattr(args, "force", ())) - {"build-and-plan", *steps}:
            raise PipelineError("--force must name a selected step")
        # The selected module may now live under a different Lake srcDir.
        project = pipeline.config.archive
        _, _, pipeline.source, path = resolve_root(project, plan["root"], plan["module"])
        plan.update(source_root=str(pipeline.source), file=str(path.relative_to(project)))
        pipeline.run(steps, force=getattr(args, "force", ()))
        if args.command == "estimate":
            report = read_record(run / "estimate.json")
            show_estimate_summary(report)
            show_estimate_details(report)
    else:
        with (run / "planning.log").open("w") as log, redirect_stdout(log):
            pipeline.run(["build-and-plan"])
        print(f"{plan['root']} in {plan['module']} ({plan['file']}:{plan['line']})")
        if len(plan.get("roots", [])) > 1:
            print("Roots: " + ", ".join(plan["roots"]))
        print(plan["statement"])
        print(f"Intended reader: {pipeline.config.audience}")
        report = read_record(run / "estimate.json")
        show_estimate_summary(report)
        print(run_info)
        print(f"Git revision: {plan['revision'] or 'unavailable'}")
        coverage = read_record(pipeline.config.tool / "coverage.json")
        entries = len(coverage["declarations"])
        print(f"The proof uses {plan['cone_nodes']} project declarations after grouping "
              f"Lean-generated helpers with their parent declarations. "
              f"Before grouping, Lean records {entries} entries.")
        comparison = read_record(pipeline.config.tool / "comparison.json")
        shared = comparison["shared_lines"]
        new = comparison["new_lines"]
        print(f"Indexed cone lines: {comparison['total_lines']} total, "
              f"{shared if shared is not None else 'unknown'} shared, "
              f"{new if new is not None else 'unknown'} new.")
        print(f"Of the {entries} underlying entries, {comparison['missing_ranges']} lack source line ranges "
              "and contribute no lines to this count.")
        if comparison.get("reason"):
            print("Overlap: " + comparison["reason"])
        for item in comparison["suggested_interfaces"]:
            print(f"Suggested [[interfaces]]: {item['root']} — {item['exposition']} ({item['url']})")
        print(f"Coverage manifest: {pipeline.config.tool / 'coverage.json'}")
        print("Running will send staged proof material to the configured models. Literature stages can search the web.")
        print(f"Proof plan: {pipeline.config.planner / 'plan4.md'}")
        show_estimate_details(report)
