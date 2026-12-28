"""Local, resumable build-and-plan stage for generated targets."""

from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tomllib

import owner_decisions as owner
import review_history
from attempts import Attempts
from assembly_edits import EDITS, legacy_supply_edit
from estimate import estimate, show_estimate_summary, show_estimate_details
from model_backends import run_claude, run_codex
from build_and_plan import build_and_plan, cache_paths, verify_revisions
from extractor_cache import extractor_path
from inputs import ROOT
from root_coverage import compare, read_json
from run_pipeline import AXIOM_LOG, DEFAULT_AUDIENCE, LEGACY_DRAFT_TASKS, ORDER, FamilyBudgetPaused, Pipeline, PipelineError, ProviderFailure, RunPaused, check_provider_access, claude_final, input_hash, read_record, version, versions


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
    "scripts/lean-exposition", "src/engine/portable_cli.py", "src/engine/run_pipeline.py",
    "src/engine/model_json.py", "src/engine/root_coverage.py", "src/engine/portable_build.py", "src/engine/build_and_plan.py", "src/engine/root_axioms.py",
    "src/plan/build_units_v4.py", "src/plan/interface_statements.py", "src/plan/interface_closure.py",
    "src/extract/pipeline.py", "src/extract/build_space.py", "src/extract/extractor_cache.py", "src/extract/graph.py", "src/extract/inputs.py", "src/extract/storage.py", "src/extract/report.py",
    "src/extract/Main.lean", "src/extract/lakefile.lean", "src/extract/lake-manifest.json",
)


# These 13z7 files include launcher and drafting orchestration, so they were
# historically included in the local build fingerprint. This upgrade changes
# their drafting paths while keeping the build, extractor and planner intact.
DRAFT_UPGRADE_BASELINE = {
    "src/engine/run_pipeline.py": "e2fd6214e191bb6fa9cf6ce7c34f0be09f546c53a0afe1550191712c3c0bef32",
    "src/engine/portable_build.py": "b53770d6b8d9ef0e413b5ada886f9c35b7d7835ca1b697b08758748564099b6e",
    "src/engine/portable_cli.py": "6db3caf0a39c155b33f1eeef7b078b412f7ce64bb335bb23ef149fe005a9bd85",
}


DRAFT_13Z8 = {
    "src/engine/run_pipeline.py": "75e6ac41fdddc1cd939385667ff4e8c0fe57c9d42f1eb0a8fac6307fc01bcd6f",
    "src/engine/portable_cli.py": "52e0976143d91bafc9667c142a884b82ac742aca8f25e87c8261557a4ea54edd",
    "src/engine/portable_build.py": "3c6f16ed3787f5d9827ca261a45ad074d017019f27211becd1661207c4308964",
}


# The reader-report upgrade changes prompt and runner code only.
DRAFT_REPORTS_BASELINE = {
    "src/engine/run_pipeline.py": "9f584e921ae906d6306912975c3564cbaf31e44b57aeb1d0ff06e9f78cf4a3d5",
    "src/engine/portable_cli.py": "04d0c60813400177d23f1a01b46cc4802f3d4f9924229cff1957506e2cca2b2b",
    "src/engine/portable_build.py": "4b18eb3df4fdb2688cc6c6486aeb88c478f5a769802377791ac95513dc3d8d32",
}

# The strategy rewrite changes drafting only. Keep completed build evidence
# usable with the same saved steps and prompt policy.
CLAIMCHECK_BASELINE = {
    "src/engine/run_pipeline.py": "abb918678c9abce43e1d5284126598d018061a947762a3eb4b21fbea59f02383",
    "src/engine/portable_build.py": "bab5a5a3785c604658ce192c84d841ba4c81a5e337e5c3aa7e6446a74400b11e",
    "src/engine/portable_cli.py": "2b2c24a270d239ff0729225a52e255dd995ffd39f2cc1dcc81e1d5249631cb6f",
}
PROVIDER_AND_CLAIMCHECK_BASELINE = {
    "src/engine/run_pipeline.py": "5955d9305a801e8814d7cc48c2e0b654b8e19283e3295e531234edad6c9e5c8f",
    "src/engine/portable_build.py": "ca7294406b179aad2c66d0f8633386ac81b085059b2fbcc771666f39e44a7efa",
    "src/engine/model_json.py": "74c4a2fb35924cd0a3b7e2e56a85efdb61a443c99a3da1e6ec203ae84e2c67cc",
}
REWRITE_GUARD_BASELINE = {
    "src/engine/portable_build.py": "d341b5ed4d004280c2a995207bc387acbcb51a203885fc2779b9ff3b3abd2aa0",
    "src/engine/run_pipeline.py": "67ea708e372fedf847072951a5c2079e7e55b4809c5748ad5263b3476fd1bd25",
}

STRATEGY_REWRITE_BASELINE = {
    "src/engine/run_pipeline.py": "99db8eb3bc2edd83af1a9f162df8d059d5ed1a77985d8937044357aed01a3c9f",
    "src/engine/portable_build.py": "dbd53a1a074738bc625fecc86dab44d3dd4e2006e7b1337cd3d8491d6b40b0c8",
    "src/engine/portable_cli.py": "5bda81c4a73a3e5d6748512169f9ccbaa4123faf948385affdbd6dcd4712e6e9",
}

# The uncited dagger convention changes drafting and layout, while reusing verified build evidence.
UNCITED_DAGGERS_BASELINE = {
    "src/engine/portable_build.py": "5b752e3bfe1c8078075551c14567ef4e730e15cc146f8aca28f21b63ec7ae851",
    "src/engine/portable_cli.py": "000d4ae639284f9c87e967a68dc09b02e9b5c958e8e51876a01b0cb355b16294",
    "src/engine/run_pipeline.py": "8e274e181895e184ec0d1ca58652a23dedd5aa66a28f10cc89e9840e86eaca78",
}

# This draft-only change preserves the verified build evidence.
HARDEST_STEP_BASELINE = {
    "src/engine/run_pipeline.py": "59bc3d9e6fb7543bf169dd367a36f4ef175dd582387aca55ce499efea53ea4c6",
    "src/engine/portable_cli.py": "d07f4916d0890126e82b5d3c859a33e682e1a9a06a8c5221de583c316e99d1a8",
    "src/engine/portable_build.py": "eb31f3551321daa209db08a6ccf01bb1d711c7fde372aa173ce768aecea993f0",
}

# Checkouts with the report flags already in use can adopt frozen reports.
REPORT_RESUME_BASELINE = {
    "src/engine/model_json.py": ("ae5d3b4516cb6293bef85bc6c795415fd5cdeb47ec22d00c90b7cef30402f13c",),
    "src/engine/run_pipeline.py": (
        "fba272d01d88c80d4dd23c8df29798f1f390fa0ce35fe0d471992eb1b4e96676",
        "a172fdf2f812b3313e626f189b0d9684a159e006a9bf8664276e31d714da0cdc",
        "ae9a599789ebf65b50b6a067d68594b3362281272aac39ce87b6c8e17c66cbac",
        "37b142814f359cd063d902a15a65ee6846a2c372f8de544ed008e55d67e43a0c",
        "3b0db2767beec49a174b6a042608c90d4799156e8431a06f888b736732f24c1b",
        "d961cc9978013efd786bd9c15816b867b6078290d31b03d3b1b9516ed07397a3",
        "a908b226a2c7ba2c9de6af1ae133cdd56aab3a2b6c93aa0a3ed4e49d02d0916b",
        "576b96acc53bf5c22122ddb0be27f1048b547039eb6384aba8ad6f4160e7ae9f",
        "f2cb0138bb52a6c3a32a1db9cb2fd8916e402e142ad546a2021a0b9789d144db3",
        "f04b3ee43e93c259c826b7710d82a222b7832c89f0439abaf255301b90b32fd3",
        "e195d77414f79e5d604e26c8842fef2656469478422354cdbc2db20c1ccc69c9",
        "51d1fc07109c7743b1c08b0c0e768103b2076b7bab421662b69cd1660b3f0733",
        "a34a1955a7454e705f8193189b24dadffe7aab85427bf89e6040e366e9d2115b",
        "e6350d54c8e01c9df7c6a803ce8bd996bb89eab1368cd85891763c9ea1239c52",
    ),
    "src/engine/portable_cli.py": (
        "c89fef9da2d5985e287262457b4e6d56fa5f27e454aee6756f733f7453289c25",
        "cda90dc064824dd34275da6dbb20b04f5a22a1d2b2efac3c2738ba39a3bc4902",
        "69e69f7f96c5811e3a864ffcfb213c94aa0994491339407d7f3ba82ba1269904",
        "db69cf91c813e96ad474db44487ca4eb353d34e9c5f7f91e94347bce1087c2d3",
        "abd825e3d995ef8b08b3f7a0dd785ef2dccc9309eb66403c8acb6609487f0081",
        "a1864d9696cbda48124a7227bec3c81f9ecd89aa8e1d1ee77db0f15168a14678",
        "aba3b560b15ac7f025b49b30c030c6d21ecd886a32d7f5c4f35c317c792c1b82",
    ),
    "src/engine/portable_build.py": (
        "3c3884f687b40d35713cc78dabe6b00059379f3b109c754104e52aab2c333118",
        "cc4ed23f1de2001d10c89bcaa8a21183ce51efc55d2c2b52c5cd09b482dbe43c",
        "a2a9a33eb2b42343473f6560e767d278ce44501730fb83d6df4339f750d8270e",
        "468e62a60426e79d679555329b618206fc4e0fd861ecc6890b072df7b552e1de",
        "637c0fd74d6c91796ba23ea2547ad0568e759c06d2c66c401023cfd74e0a8249",
        "7f60f609938a82302661960eabc5734e92e27c8a9a1190d6c951dbd1368487b6",
        "f1a36fa29ff380c4a3fd70e96c568fea7b4ff827db9068d2e8278b3590f579ce",
        "5d394202190ad85bf2254bd116e56b2f48a364f2aace6ab69aa4c66aa86d8603",
        "03a894fe2a769cf3afa69edea19b00cf320d8f003be9e3ae9791f40fe40e195e",
        "f82f8e4b6cb4e0b072266ce4d581f5840fa631d864a7b2205b379c138295f9c1",
        "b717df0c004a23896af7e4981eeaa73305f052d6f51b5a2d807ba95d99b32944",
        "31376c7aebb515c852f141effe74430335069cea602e91ddee5612455ab851ce",
    ),
}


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
        self.upgrade_drafting = False
        self.budget_updates = {}
        self.family_budget = None
        self.plan = plan
        self.run_dir = run
        self.source = Path(plan["source_root"])
        self.cache = run.parent / "extractors"
        self.build_folder = config.folder("build-and-plan")
        self.manifest = self.build_folder / "step-manifest.json"
        self.requested_reader_reports = None

    def load_reader_reports(self):
        folder = self.run_dir / "reader-reports"
        pointer = review_history.contained(self.run_dir, folder / "manifest.json")

        def copy_path(digest):
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise PipelineError("Invalid saved reader report digest")
            return review_history.contained(self.run_dir, folder / f"{digest}.md")

        if self.requested_reader_reports:
            reports, reviewed, use_reviewed = self.requested_reader_reports
            sources = [*reports, *([reviewed] if reviewed else [])]
            side = reviewed.with_name("concordance.md") if use_reviewed else None
            if side and side.is_file():
                sources.append(side)
            else:
                side = None
            copies = []
            for path in sources:
                self.check_blind_path("revise", path)
                raw = path.read_bytes() if path.is_file() else b""
                if not raw.decode("utf-8").strip():
                    raise PipelineError(f"Expected a nonempty text file for revise: {path}")
                copies.append(raw)
            if self.preview:
                self.reader_reports = tuple(path.resolve() for path in reports)
                self.reviewed_manuscript = reviewed.resolve() if reviewed else None
                if use_reviewed:
                    self.revision_base = self.reviewed_manuscript
                    self.revision_concordance = side.resolve() if side else None
                return
            digests = [review_history.sha(raw) for raw in copies]
            for digest, raw in zip(digests, copies, strict=True):
                review_history.publish(self.run_dir, copy_path(digest), raw)
            record = dict(reports=digests[:len(reports)], reviewed_manuscript=digests[len(reports)] if reviewed else None)
            if use_reviewed:
                # The credits stage will restore the owner-controlled front matter.
                content = copies[len(reports)].removeprefix(b"## About this document\n\nCredits pending owner review.\n\n")
                record["revision_base"] = review_history.sha(content)
                record["revision_concordance"] = digests[-1] if side else None
                review_history.publish(self.run_dir, copy_path(record["revision_base"]), content)
            review_history.publish(self.run_dir, pointer, review_history.encoded(record))
        elif pointer.exists():
            record = json.loads(pointer.read_bytes())
        else:
            revision = read_record(self.config.folder("revise") / "step-manifest.json")
            if any(name.startswith("reader-reports/") for name in revision.get("inputs", {})):
                raise PipelineError("reader-reports/manifest.json is missing for a revision that used reader reports. "
                                    "Repeat --from revise with the original --reader-report flags "
                                    "and --reviewed-manuscript and --revise-from-reviewed if supplied.")
            return

        def load_copy(digest):
            path = copy_path(digest)
            if not path.is_file() or review_history.sha(path.read_bytes()) != digest:
                raise PipelineError(f"Missing or changed saved reader input: {path.name}")
            return path

        self.reader_reports = tuple(load_copy(digest) for digest in record["reports"])
        digest = record["reviewed_manuscript"]
        self.reviewed_manuscript = load_copy(digest) if digest is not None else None
        if digest := record.get("revision_base"):
            self.revision_base = load_copy(digest)
            side = record.get("revision_concordance")
            self.revision_concordance = load_copy(side) if side else None

    def manuscript_concordance(self, assembly, step):
        if assembly == getattr(self, "revision_base", None):
            return self.revision_concordance
        return super().manuscript_concordance(assembly, step)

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
        if step == "gate" and getattr(self, "auto_review", False):
            job = replace(job, prompt=job.prompt + "\nUse Finding OptionalMaterial: BLOCKING for "
                          "the optional-material word budget. The next gate round rechecks any cuts.")
        if step == "gatefix" and job.engine.backend == "claude":
            job = replace(job, prompt=job.prompt +
                          "\nUse Read, Write and Edit. The runner counts changed sentences and optional words. "
                          "Leave numeric manuscript counts to the runner; no shell or manual count is needed.")
        if job.engine.backend == "codex":
            job = replace(job, prompt=job.prompt.replace(str(self.config.archive) + "/", str(self.config.project) + "/"))
        if getattr(self, "publication_preferences", None) and step in {"writer", "revise", "rewrite", "citefinal", "gatefix"}:
            job = replace(job, prompt=job.prompt + "\nPublication preferences:\n" +
                          "\n".join(self.publication_preferences.values()))
        if self.draft_decisions is not None:
            job = replace(job, prompt=job.prompt + owner.prompt(self.draft_decisions, "draft"))
        if step == "revise" and not kwargs.get("legacy_drafting"):
            pending = read_record(self.run_dir / "redraft-pending.json")
            if pending:
                return self.with_carried_review(job, pending["findings"])
            saved = read_record(job.manifest).get("inputs", {}).get(review_history.CARRIED_REVIEW)
            if saved:
                path = job.folder / review_history.CARRIED_REVIEW
                self.check_blind_path(step, path)
                if input_hash(path, "carried review") != saved:
                    raise PipelineError("Changed carried review comments")
                return self.with_carried_review(job, packet=path.read_text(encoding="utf-8"))
        return job

    def fingerprint(self, job, *, staged=False, legacy_task=False):
        record = super().fingerprint(job, staged=staged, legacy_task=legacy_task)
        if self.draft_decisions is not None:
            del record["fingerprint"]
            record["owner_decisions"] = self.draft_snapshot_sha256
            record["fingerprint"] = review_history.sha(json.dumps(record, sort_keys=True).encode())
        return record

    def credit_section(self, model_names):
        if self.draft_decisions is not None:
            return owner.credits(self.draft_decisions)
        return super().credit_section(model_names)

    def fixed_assembly(self, status):
        return getattr(self, "auto_gate_draft", None) or super().fixed_assembly(status)

    @staticmethod
    def with_carried_review(job, findings=(), *, packet=None):
        name = review_history.CARRIED_REVIEW
        instruction = (
            "\nRead carried-review.md as comments on an earlier draft. Recheck each claim and owner require-fix "
            "ruling against the current text and Lean evidence. Repair any surviving issue and record its disposition.\n"
        )
        generated = tuple((key, text) for key, text in job.generated if key != name)
        prompt = job.prompt.removesuffix(instruction)
        if findings or packet is not None:
            generated += ((name, packet if packet is not None else review_history.carried_review_text(findings)),)
            prompt += instruction
        return replace(job, generated=generated, prompt=prompt)

    def revision_digest(self):
        folder = self.config.folder("revise")
        path = max(versions(folder), key=version, default=None)
        return input_hash(path, "redraft") if path else None

    def run_jobs(self, jobs, force, **kwargs):
        revise = next((job for job in jobs if job.step == "revise"), None)
        pending_path = self.run_dir / "redraft-pending.json"
        pending = read_record(pending_path) if revise is not None else {}
        reviewed = read_record(self.run_dir / "release-review/v1/round.json") if revise is not None else {}
        if reviewed:
            start = getattr(self, "draft_start", None)
            if not pending and (start or not self.skipped(revise, force)):
                before = reviewed.get("draft_revision_sha256") or self.revision_digest()
                pending = dict(before=before, findings=review_history.redraft_findings(self.run_dir, self.plan))
                write_json(pending_path, pending)
            if pending and hasattr(revise, "generated"):
                jobs = [self.with_carried_review(job, pending["findings"]) if job is revise else job for job in jobs]
        try:
            result = super().run_jobs(jobs, force, **kwargs)
            if pending and not revise.marker.exists():
                after = read_record(revise.manifest)
                if after.get("execution", {}).get("status") == "ok":
                    outputs = getattr(revise, "outputs", ())
                    path = outputs[-1][0] if outputs else None
                    digest = input_hash(path, "redraft") if path and path.is_file() else self.revision_digest()
                    if digest is not None and digest != pending["before"]:
                        review_history.archive_review_for_redraft(self.run_dir, self.attempts, findings=pending["findings"])
                    pending_path.unlink(missing_ok=True)
            return result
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

    def record_draft_input_request(self, job, response):
        path = review_history.contained(self.run_dir, self.run_dir / "auto-diagnostic.txt")
        with path.open("a", encoding="utf-8") as stream:
            stream.write(f"Tool defect at {job.name} ({'retry' if job.retry else 'initial'}):\n{response}\n")

    def admit_batch(self, pending):
        self.attempts.cost_question = getattr(self, "cost_question", None)
        self.environments = self.attempts.admit(pending)

    def split_batch(self, pending):
        return self.attempts.split_batch(pending)

    def dispatch(self, job, blocked, readonly):
        worker = self.attempts.worker(job)

        def invoke():
            if job.engine.backend == "claude":
                code = run_claude(worker, blocked, readonly, env=self.environments[job.engine])
            elif job.engine.backend == "codex":
                code = run_codex(worker, blocked, [self.config.project], env=self.environments[job.engine])
            else:
                return super(PortablePipeline, self).dispatch(job, blocked, readonly)
            log = job.log.read_text(errors="replace") if job.log.is_file() else ""
            if code or job.engine.backend != "claude":
                check_provider_access(job, log, failed=bool(code))
            else:
                claude_final(job, log)
            return code

        try:
            code = self.attempts.invoke(job, invoke)
            if code:
                raise PipelineError(f"provider exited {code}. See {job.log}")
            return code
        except FamilyBudgetPaused:
            raise
        except (OSError, PipelineError, subprocess.TimeoutExpired) as error:
            if isinstance(error, RunPaused):
                raise
            if job.step in {"rewrite", "claimcheck"} or job.step == "audit2" and job.retry:
                raise ProviderFailure(f"{job.name} ({job.engine.backend}): {error}") from error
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

    def upgrade_build(self, inputs, previous, extractor):
        if ((self.build_folder / ".incomplete").exists()
                or previous.get("execution", {}).get("status") != "ok"):
            raise PipelineError("Drafting upgrade requires a completed build-and-plan")
        old = dict(previous["inputs"])
        # Portable plans may be resumed from a different plugin checkout.
        launcher, = (Path(path) for path in old if path.endswith("/scripts/lean-exposition"))
        old_plugin = launcher.parents[1]
        for name in BUILD_TOOLS:
            old_hash = old.pop(str(old_plugin / name), None)
            current = str(ROOT / name)
            compatible = (inputs[current], DRAFT_UPGRADE_BASELINE.get(name), DRAFT_13Z8.get(name),
                          DRAFT_REPORTS_BASELINE.get(name), STRATEGY_REWRITE_BASELINE.get(name),
                          REWRITE_GUARD_BASELINE.get(name), CLAIMCHECK_BASELINE.get(name),
                          PROVIDER_AND_CLAIMCHECK_BASELINE.get(name), UNCITED_DAGGERS_BASELINE.get(name),
                          *REPORT_RESUME_BASELINE.get(name, ()))
            if old_hash is not None and old_hash in compatible:
                old[current] = inputs[current]
        old_extractor = previous["extractor"]
        old_state = Path(old_extractor).parents[2]
        if old_extractor != str(extractor) and Path(old_extractor).parent.name == extractor.parent.name:
            old[str(extractor)] = old.pop(old_extractor)
        old_build = old_state / self.run_dir.name / "build"
        current_outputs = build_outputs(self.config)
        old_outputs = {str(self.config.tool / Path(path).relative_to(old_build)): digest
                       for path, digest in previous["outputs"].items()}
        if old != inputs or old_outputs != current_outputs:
            mismatches = sorted(path for path in old.keys() | inputs.keys()
                                if path not in old or path not in inputs or old[path] != inputs[path])
            detail = mismatches[0] if mismatches else "saved build outputs"
            raise PipelineError(f"Drafting upgrade requires unchanged build evidence: {detail}")
        record = previous | {
            "inputs": inputs, "outputs": current_outputs, "extractor": str(extractor),
            "drafting_upgrade": {
                "from_plugin": str(old_plugin),
                "from_run": str(old_build.parent),
                "previous_tools": {name: previous["inputs"][str(old_plugin / name)] for name in BUILD_TOOLS},
                "recorded": datetime.now(timezone.utc).isoformat(),
            },
        }
        write_json(self.manifest, record)
        print("build-and-plan: verified saved evidence for drafting upgrade", flush=True)
        return record

    def upgrade_draft_jobs(self, steps, force, build):
        previous_run = build.get("drafting_upgrade", {}).get("from_run", str(self.run_dir))
        for step in steps:
            folder = self.config.folder(step)
            if (step in force or not (LEGACY_DRAFT_TASKS / f"{step}.md").is_file()
                    or not (folder / "step-manifest.json").is_file()):
                continue
            job = self.job(step, folder)
            old = read_record(job.manifest)
            if not old.get("execution") or (old.get("drafting_upgrade") and not job.marker.exists()):
                continue
            legacy = self.job(step, folder, legacy_drafting=True)
            if previous_run != str(self.run_dir):
                # Restore the recorded run prefix for task labels and copied Lean paths.
                legacy = replace(legacy, prompt=legacy.prompt.replace(
                    str(self.run_dir) + "/", previous_run + "/"))
            previous = self.fingerprint(legacy)
            if old.get("fingerprint") != previous["fingerprint"]:
                previous = self.fingerprint(legacy, legacy_task=True)
            if (old.get("fingerprint") != previous["fingerprint"]
                    or old.get("task_sha256") != input_hash(job.task, job.name)):
                continue
            current = self.fingerprint(job)
            upgrade = {"from": previous["fingerprint"], "to": current["fingerprint"],
                       "recorded": datetime.now(timezone.utc).isoformat()}
            if self.skipped(legacy, force):
                write_json(job.manifest, old | {"drafting_upgrade": upgrade})
                print(f"{step}: retained completed outputs for drafting upgrade", flush=True)
            elif (step == "supply" and job.marker.is_file()
                  and (old["execution"].get("status") == "failed" or old["execution"].get("recovered"))
                  and old["execution"].get("exit") == 0
                  and all(self.existing(legacy)[:-1])):
                self.recover_supply(job, old, current, upgrade)

    def recover_supply(self, job, old, current, upgrade):
        try:
            self.check_write_path(job.folder / EDITS)
            if self.fingerprint(job, staged=True)["inputs"] != current["inputs"]:
                raise PipelineError("staged supply inputs differ")
            report = (job.folder / "supply.md").read_text(encoding="utf-8")
            before = (job.folder / job.inputs[-1][1]).read_text(encoding="utf-8")
            edits = legacy_supply_edit(before, report)
            self.assemble_draft(job, recovered_edits=edits)
        except (OSError, ValueError, PipelineError) as error:
            print(f"supply: saved outputs could not be reused ({error})", flush=True)
            return
        write_json(job.folder / EDITS, edits)
        # Keep the provider execution and token totals visible. Its task and
        # manifest fingerprint remain those of the original attempt.
        recovered = old["execution"] | {"status": "ok", "recovered": "local assembly"}
        write_json(job.manifest, old | {"execution": recovered, "drafting_upgrade": upgrade})
        job.marker.unlink()
        self.log_gate("supply: recovered assembled manuscript from saved reports; zero provider calls")
        print("supply: recovered assembled manuscript from saved reports", flush=True)

    def refresh_budgets(self):
        saved = read_record(self.run_dir / "plan.json")
        for key in ("time_cap", "call_cap"):
            value = self.budget_updates.get(key, saved.get(key))
            if value is not None and (type(value) is not int or value < 0):
                raise PipelineError(f"{key} must be a nonnegative integer")
            self.plan[key] = value
        if "call_cap" in self.budget_updates:
            self.plan["call_cap_waived"] = self.plan["call_cap"] is None
        elif "call_cap_waived" in saved:
            self.plan["call_cap_waived"] = saved["call_cap_waived"]

    def run_batches(self, steps, force, **kwargs):
        # Pipeline.run holds the same target lock across local and model work.
        self.load_reader_reports()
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
            if getattr(self, "auto_decisions", None):
                self.draft_decisions = self.auto_decisions
                self.draft_snapshot_sha256 = review_history.sha(review_history.encoded(self.auto_decisions))
            cfg.audience = (owner.wording(self.draft_decisions, "audience", "draft")
                            or self.plan.get("cli_audience") or DEFAULT_AUDIENCE)
        self.refresh_budgets()
        if (not self.preview and "max_rounds" in self.plan.get("review_workflow", {})
                and self.plan["call_cap"] is None and not
                (review_history.converging(self.plan) or self.plan.get("call_cap_waived"))):
            raise PipelineError("run needs a call cap; pass --call-cap N after the owner approves N calls")
        extractor = extractor_path(cfg.archive, self.cache)
        inputs = build_inputs(cfg.archive, self.source, extractor, multi_root=len(cfg.roots) > 1)
        build = read_record(self.manifest)
        changes = self.build_changes(inputs, build)
        prior_inputs = build.get("inputs", {})
        strategy_changes = {f"input changed: {ROOT / name}"
                            for baseline in (STRATEGY_REWRITE_BASELINE, REWRITE_GUARD_BASELINE, CLAIMCHECK_BASELINE,
                                             PROVIDER_AND_CLAIMCHECK_BASELINE, UNCITED_DAGGERS_BASELINE, HARDEST_STEP_BASELINE)
                            for name, digest in baseline.items()
                            if prior_inputs.get(str(ROOT / name)) == digest}
        strategy_only = set(changes) <= strategy_changes
        if changes and (self.upgrade_drafting or strategy_only):
            build = self.upgrade_build(inputs, build, extractor)
            changes = []
        if changes and getattr(self, "draft_start", "build-and-plan") != "build-and-plan":
            raise PipelineError("Cannot start at a later stage with stale build evidence: " + changes[0])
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
        self.attempts = Attempts(self.run_dir, self.plan["cone_nodes"], self.plan["call_cap"],
                                 family_budget=self.family_budget)
        remaining = [s for s in (cfg.steps if self.preview else steps) if s != "build-and-plan"]
        if self.upgrade_drafting and "build-and-plan" not in force:
            self.upgrade_draft_jobs(remaining, force, build)
        report = estimate(self, remaining, force, self.attempts.records(), self.plan.get("calibrate", False))
        report.update(refuse_api_key=cfg.models.refuse_api_key, profile=self.plan.get("profile", "local models"), call_cap=self.plan["call_cap"],
                      time_cap=self.plan["time_cap"], call_cap_required=self.attempts.cap_required)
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
