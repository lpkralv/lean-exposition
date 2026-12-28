from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
import errno
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import select
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import threading
import tomllib
import unittest
from unittest.mock import patch

from algorithm_cards import parse_cards
import lean_route
from portable_build import PortablePipeline
import run_pipeline as pipeline


EMPTY_CITATION_LEDGER = (
    "| Line | Status | Fetched URL | Citation and evidence |\n"
    "| --- | --- | --- | --- |\n\n"
    "Confirmed: 0\nReplaced: 0\nRemoved: 0\nPinpoints unverified: 0\nRemaining unconfirmed: 0\n"
)


def initial_ledger(*verdicts):
    return ("# Citation fetch-check\n\n"
            "| Line | Quotation | Reference | Verdict | Fetched URL | Correction |\n"
            "| --- | --- | --- | --- | --- | --- |\n"
            + "".join(f"| {line} | Claim | Cited work | {verdict} | — | — |\n"
                      for line, verdict in enumerate(verdicts, 1))
            + "\n" + "".join(f"{label}: {verdicts.count(label)}\n"
                            for label in ("Confirmed", "Partly", "Wrong", "Could not fetch")))


SCOPE_JSON = {"consumers": [{"name": "Demo.root"}], "variants": [], "conditions": []}
SUPPLY_JSON = {"suppliers": [{"name": "Demo.root"}]}
LEVELS_JSON = [{"level": 1, "declarations_opened": ["Demo.root"], "closure_lines_added": 8,
                "unopened_dependencies": [], "rule_says": "stop"}]


def recheck_report(verdict="PASS", *, resolved=(), unresolved=(), findings=""):
    return (f"{verdict}\n\n"
            "| Previous finding | Resolution | Evidence |\n"
            "| --- | --- | --- |\n"
            + "".join(f"| {ref} | RESOLVED | Draft line 2 now states the condition. |\n" for ref in resolved)
            + "".join(f"| {ref} | NOT RESOLVED | Draft line 2 still omits the condition. |\n" for ref in unresolved)
            + "\n" + findings)


ROUND_ONE_FINDINGS = ("r1/example-deep/G1", "r1/example-standard/G1")


class PipelineTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(dir=os.environ.get("PIPELINE_TEST_TMP"))
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.data = {
            "target": "example", "root": "Demo.root", "module": "Demo.Module",
            "archive_source": "lean", "tool_dir": "tool", "work_dir": str(self.base / "work"),
            "answer_key_dir": "keys", "grade_keys": ["2", "A"],
            "models_file": str(Path(__file__).resolve().parent / "fixtures/codex-routing.toml"),
            "notice_text": "This example was prepared using {{model_families}}. {{lean_build_check}}",
            "steps": [step for step in pipeline.ORDER if step not in {"rewrite", "claimcheck"}],
            "exclusions": {"sites": ["excluded.example"], "authors": ["Someone"],
                           "topics": ["A particular exposition"]},
            "overrides": {"grade.sol": {"level": "standard"}},
        }
        self.config = pipeline.Config(self.data, self.base)
        self.config.tool.mkdir()
        self.config.keys.mkdir()
        (self.config.keys / "key-insights.md").write_text("SECRET INSIGHTS", encoding="utf-8")
        (self.config.keys / "sources.md").write_text("SECRET SOURCES", encoding="utf-8")
        self.calls = []
        self.console = io.StringIO()
        self.enterContext(redirect_stdout(self.console))
        self.enterContext(redirect_stderr(self.console))
        self.enterContext(patch.object(subprocess, "run", side_effect=AssertionError("Unexpected subprocess")))

    def panel_config(self, *, review=None, gate=None, settings=None):
        data = tomllib.loads(Path(self.data["models_file"]).read_text())
        for step, labels in (("review", review), ("gate", gate)):
            if labels is None:
                continue
            data["panels"][step] = labels
            for label in labels:
                backend, _, model = label.partition(":")
                data["models"][label] = {"backend": backend if model else "codex",
                                         "model": model or label, "effort": "high"}
        return pipeline.Config(self.data | (settings or {}), self.base, pipeline.ModelConfig(data))

    def fake_runner(self, job):
        self.calls.append(job.name)
        self.assertEqual(job.write, job.step not in pipeline.REVIEW_STEPS)
        self.assertTrue((job.folder / "TASK.md").is_file())
        inputs = {destination for _, destination in job.inputs}
        if job.step in pipeline.GRADING_STEPS:
            self.assertIn("key-insights.md", inputs)
            self.assertEqual((job.folder / "key-insights.md").read_text(), "SECRET INSIGHTS")
            self.assertEqual("sources.md" in inputs, job.step == "grade")
        else:
            self.assertNotRegex(job.prompt.lower(), r"answer[- ]key|key-insights\.md")
            self.assertNotIn(str(self.config.keys), job.prompt)
            self.assertFalse({"key-insights.md", "sources.md"} & inputs)
            self.assertFalse({"key-insights.md", "sources.md"} & {p.name for p in job.folder.rglob("*")})
        if job.step == "build-and-plan":
            self.assertEqual(job.cwd.resolve(), self.config.tool.resolve())
            statement = next(group[0] for group in job.outputs if group[0].name == "statements") / "root.lean.txt"
            statement.parent.mkdir(parents=True, exist_ok=True)
            statement.write_text("theorem Demo.root : True := trivial", encoding="utf-8")
        for variants in job.outputs:
            destination = variants[-1]  # Use drafts/ for the known writer slips.
            if destination.name == pipeline.EDITS or (
                job.step in pipeline.PRESERVATION_STEPS and destination == job.outputs[-1][0]
            ):
                continue  # This stand-in writes only model-owned outputs.
            if destination.name in {"report.md", "r0.json", "r0.md", "paper.tex", "paper.pdf", "package-files.md"}:
                continue  # The pipeline generates this from the model log.
            if destination.name in {"slices", "statements"}:
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_text("mock output", encoding="utf-8")
        if job.step in {"paper", "paperfix"}:
            self.write_paper_fields(job)
        json_outputs = {
            "why": {"root": {"reasons": [{"claim": "The bound follows."}]}},
            "strategy": [{"decision": "Use the bound."}],
            "v7": [{"lean_names": ["Demo.root"]}],
            "scope": SCOPE_JSON,
            "supply": SUPPLY_JSON,
            "chase": [{"lean_names": ["Demo.root"]}],
        }
        if job.step in json_outputs:
            path = next(group[0] for group in job.outputs if group[0].suffix == ".json")
            path.write_text(json.dumps(json_outputs[job.step]))
        if job.step == "writer":
            (job.folder / "drafts/trace.json").write_text(json.dumps([
                {"source": "why5:a:root:1", "file": "00-overview.md"},
                {"source": "strategy:1", "file": "00-overview.md"},
            ]))
        if job.step in {"scope", "supply"}:
            level_file = "scope-levels.json" if job.step == "scope" else "levels.json"
            (job.folder / level_file).write_text(json.dumps(LEVELS_JSON))
        if job.step == "skeleton":
            (job.folder / "skeleton.md").write_text("Units: Demo.root\n")
        if job.step in pipeline.PRESERVATION_STEPS:
            source = (job.folder / job.inputs[-1][1]).read_text().splitlines()
            paragraphs = {
                "v7": "**The idea in brief.** Test thesis.",
                "scope": "### Scope: what this theorem does not do\n\nTest scope.\n\n"
                         "**Role in the whole proof.** Test role.",
                "supply": "**Where the hypothesis comes from.** Test supply.",
                "skeleton": "Test skeleton.",
            }
            edits = [] if job.step == "chase" else [
                {"line": 1, "after": source[0], "insert": paragraphs[job.step]}
            ]
            (job.folder / pipeline.EDITS).write_text(json.dumps(edits))
        if job.step == "citefinal":
            job.outputs[-1][0].write_bytes((job.folder / job.inputs[-1][1]).read_bytes())
        if job.step == "citecheck":
            (job.folder / "citation-check.md").write_text(initial_ledger())
        if job.step == "citefinal":
            (job.folder / "citations-final.md").write_text(EMPTY_CITATION_LEDGER)
        final = "Final report"
        if job.step in {"gate", "citefinal-recheck", "papercheck"}:
            final = "PASS\nThe exposition checks out."
        if job.step == "review":
            final = json.dumps({
                "findings": [{
                    "id": "F1", "type": "missing", "line": 1, "quote": "mock output",
                    "claim": f"{job.model} found a gap", "evidence": "Demo.root",
                    "severity": "insight gap",
                }],
                "heart": [
                    {"idea": "The reduction", "conveyed": "no", "where": None},
                    {"idea": "The construction", "conveyed": "buried", "where": 1},
                    {"idea": "The final step", "conveyed": "yes", "where": 2},
                ],
                "markdown": f"# Review by {job.model}\n\nF1 identifies a gap.",
            })
        job.log.write_text(f"[codex] starting\nIntermediate text\n[codex] finished\n{final}\n",
                           encoding="utf-8")
        return 0

    @staticmethod
    def write_paper_fields(job, *, title="A mathematical exposition", abstract="This paper explains the Lean statement."):
        abstract += "\n\n" + (job.folder / "disclosures.md").read_text()
        (job.folder / "title.md").write_text(title + "\n")
        (job.folder / "abstract.md").write_text(abstract)
        (job.folder / "POSTING.md").write_text(
            f"| Field | Entry |\n| --- | --- |\n| Title | {title} |\n\n### Abstract\n\n{abstract}"
        )

    def fake_pdflatex(self, command, *, cwd, **kwargs):
        self.assertEqual(command[0], "pdflatex")
        (cwd / "paper.log").write_text("Output written on paper.pdf")
        (cwd / "paper.pdf").write_bytes(b"%PDF-release")
        return subprocess.CompletedProcess(command, 0)

    def test_render_and_no_target_literals_or_leftover_placeholders(self):
        self.assertEqual(pipeline.render_template("for {{ root }}", {"root": "Demo.root"}), "for Demo.root")
        with self.assertRaisesRegex(pipeline.PipelineError, "Unknown template placeholder"):
            pipeline.render_template("{{ typo }}", {})
        runner = pipeline.Pipeline(self.config)
        web_or_exposition = {
            "related", "lit", "citecheck", "citefinal", "writer", "v7", "scope", "supply",
            "skeleton", "chase", "revise", "gate", "gatefix", "paper",
        }
        for step in pipeline.ORDER:
            with self.subTest(step=step):
                for job in runner.jobs(step):
                    self.assertNotRegex(job.prompt, pipeline.PLACEHOLDER)
                    if step in web_or_exposition:
                        self.assertIn("excluded.example", job.prompt)
                        self.assertIn("Someone", job.prompt)
                        self.assertIn("A particular exposition", job.prompt)

    def test_interfaces_load_from_target_and_render_in_proof_and_review_briefs(self):
        target = self.base / "target.toml"
        target.write_text("\n".join(f"{key} = {json.dumps(self.data[key])}" for key in
                                    ("target", "root", "module", "archive_source", "tool_dir", "work_dir",
                                     "models_file", "steps")) + """
[[interfaces]]
root = "Demo.previous"
exposition = "examples/previous"
url = "https://example.org/previous"
propositions = "Lemma A"
[[interfaces]]
root = "Demo.other"
exposition = "examples/other"
url = "https://example.org/other"
""")
        cfg = pipeline.Config.load(target)
        self.assertEqual([row["root"] for row in cfg.interfaces], ["Demo.previous", "Demo.other"])
        runner = pipeline.Pipeline(cfg)
        cfg.planner.mkdir(parents=True)
        statement = "theorem Demo.previous (p : Prop) (h : p) : p"
        (cfg.planner / "units4.json").write_text(json.dumps({"main_theorem": cfg.root, "standard_inputs": [
            {"interface": cfg.interfaces[0], "interface_verified": True, "statement": statement}]}))
        for step in ("build-and-plan", "scope", "supply", "writer", "skeleton", "audit", "audit2", "gate"):
            for job in runner.jobs(step, planning=True, gate_round=2 if step == "gate" else None):
                with self.subTest(job=job.name):
                    self.assertIn("Demo.previous — examples/previous (https://example.org/previous), Lemma A", job.prompt)
                    if step in {"build-and-plan", "scope", "supply"}:
                        self.assertIn("Demo.other — examples/other (https://example.org/other)", job.prompt)
                    else:
                        self.assertNotIn("Demo.other", job.prompt)
                        self.assertIn(statement, job.prompt)
                        self.assertIn("At each call site, check that every hypothesis holds", job.prompt)
                        self.assertIn("stronger conclusion, or missing intervening argument", job.prompt)

    def test_build_prompt_without_interfaces(self):
        base, = pipeline.Pipeline(self.config).jobs("build-and-plan", planning=True)
        configured = pipeline.Config(self.data | {"interfaces": []}, self.base)
        explicit, = pipeline.Pipeline(configured).jobs("build-and-plan", planning=True)
        self.assertIn("src/plan/build_units_v4.py", base.prompt)
        self.assertEqual(explicit.prompt, base.prompt)

    def test_interfaces_reject_invalid_rows(self):
        good = {"root": "Demo.previous", "exposition": "example", "url": "https://example.org"}
        for rows in (good, ["Demo.previous"], [{}], [good | {"url": " "}], [good | {"propositions": 2}],
                     [good | {"module": " "}],
                     [good | {"url": "relative/path"}], [good, good]):
            with self.subTest(rows=rows), self.assertRaises(pipeline.PipelineError):
                pipeline.Config(self.data | {"interfaces": rows}, self.base)

    def test_own_root_is_rejected_before_build(self):
        row = {"root": self.config.root, "exposition": "example", "url": "https://example.org"}
        with self.assertRaisesRegex(pipeline.PipelineError, "Demo.root cannot be its own interface"):
            pipeline.Config(self.data | {"interfaces": [row]}, self.base)

    def test_interface_verifier_rejects_olean_paths_outside_copied_project(self):
        with patch.object(sys, "path", [str(pipeline.HERE.parent / "plan"), *sys.path]):
            from interface_statements import verified_statements

        self.config.project.mkdir(parents=True)
        outside = self.base / "other-build" / "Demo" / "Module.olean"
        outside.parent.mkdir(parents=True)
        outside.touch()
        link = self.config.project / "build"
        link.symlink_to(outside.parent.parent, target_is_directory=True)
        statements = self.base / "interface-statements.json"
        statements.write_text('{"Demo.previous": "theorem Demo.previous : True"}')
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.executescript("""
                create table modules (name text, olean text);
                create table nodes (id text, name text, module text);
                insert into nodes values ('Demo.previous', 'Demo.previous', 'Demo.Module');
            """)
            for indexed in (str(outside), os.path.relpath(outside, self.config.project), "build/Demo/Module.olean"):
                with self.subTest(indexed=indexed):
                    db.execute("delete from modules")
                    db.execute("insert into modules values ('Demo.Module', ?)", (indexed,))
                    with self.assertRaisesRegex(ValueError, r"Demo\.Module .*compiled module.*outside copied project"):
                        verified_statements(db, self.config.project, statements, {"Demo.previous"}, self.config.root)

    def compile_interface_fixture(self, cfg, other):
        tool = pipeline.HERE.parent / "extract"
        sys.path.insert(0, str(tool))
        try:
            from inputs import Module, write_manifest
            from pipeline import build_graph
            from storage import write_database
        finally:
            sys.path.pop(0)
        cfg.project.mkdir(parents=True)
        cfg.planner.mkdir(parents=True)
        extracted = cfg.planner.parent
        (cfg.project / "lakefile.toml").write_text('name = "fixture"\n')
        shutil.copyfile(tool / "lean-toolchain", cfg.project / "lean-toolchain")
        shutil.copyfile(pipeline.HERE.parents[1] / "tests/fixtures/interface-caller.lean", cfg.project / "Demo.lean")
        (cfg.project / "Other.lean").write_text(other)
        build = cfg.project / "build"
        build.mkdir()
        modules = {}
        def lean(args, **kw):
            return pipeline.run_subprocess(["lean", *args], cwd=cfg.project, text=True, capture_output=True, **kw)
        for name in ("Demo", "Other"):
            module = Module(name, cfg.project / f"{name}.lean", build / f"{name}.olean")
            result = lean(["-o", module.olean, "-i", module.ilean, module.source])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            modules[name] = module
        manifest = extracted / "modules.tsv"
        write_manifest(manifest, modules)
        result = lean(["--run", tool / "Main.lean", manifest, extracted / "modules.jsonl",
                       extracted / "nodes.jsonl", extracted / "edges.jsonl"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        graph = build_graph(extracted, modules, [cfg.root])
        db_path = extracted / "graph.sqlite"
        write_database(db_path, cfg.project, modules, graph)
        return lean, db_path

    @unittest.skipUnless(shutil.which("lean"), "compiled planner fixture requires Lean")
    def test_interface_planner_requires_defining_module_for_ambiguous_name(self):
        row = {"root": "Demo.previous", "exposition": "example", "url": "https://example.org"}
        data = self.data | {"module": "Demo", "interfaces": [row]}
        cfg = pipeline.Config(data, self.base)
        self.compile_interface_fixture(cfg, "theorem Demo.previous : True := trivial\n")
        signature = "theorem Demo.previous (n : Nat) (h : n = 0) : Demo.P n ∧ Demo.P 0"
        (cfg.planner / "interface-statements.json").write_text(
            "```json\n" + json.dumps({"Demo.previous": signature}) + "\n```")
        with patch.object(subprocess, "run", pipeline.run_subprocess):
            with self.assertRaisesRegex(pipeline.PipelineError, r"Ambiguous interface Demo\.previous.*Demo, Other.*module"):
                pipeline.Pipeline(cfg).plan_with_interfaces()
            cfg = pipeline.Config(data | {"interfaces": [row | {"module": "Missing"}]}, self.base)
            with self.assertRaisesRegex(pipeline.PipelineError, r"Demo\.previous is not defined in configured module Missing"):
                pipeline.Pipeline(cfg).plan_with_interfaces()
            cfg = pipeline.Config(data | {"interfaces": [row | {"module": "Demo"}]}, self.base)
            runner = pipeline.Pipeline(cfg)
            job, = runner.jobs("build-and-plan", planning=True)
            self.assertIn("Demo.previous (defining module Demo)", job.prompt)
            runner.plan_with_interfaces()

        units = json.loads((cfg.planner / "units4.json").read_text())
        self.assertEqual([(u["id"], u["statement"]) for u in units["standard_inputs"] if "interface" in u],
                         [("Demo::Demo.previous", signature)])

    @unittest.skipUnless(shutil.which("lean"), "compiled planner fixture requires Lean")
    def test_interface_planner_on_compiled_project(self):
        row = {"root": "Demo.previous", "exposition": "example", "url": "https://example.org"}
        cfg = pipeline.Config(self.data | {"module": "Demo", "interfaces": [row]}, self.base)
        runner = pipeline.Pipeline(cfg)
        # The .ilean endpoints must resolve to the copy that the root uses.
        lean, db_path = self.compile_interface_fixture(
            cfg, "def Demo.zero := 1\ntheorem Demo.shared : True := trivial\n")
        signature = "theorem Demo.previous (n : Nat) (h : n = 0) : Demo.P n ∧ Demo.P 0"
        file = cfg.planner / "interface-statements.json"
        with patch.object(subprocess, "run", pipeline.run_subprocess):
            for invalid in ([], {}, {"Demo.previous": signature.replace(" (h : n = 0)", "")},
                            {"Demo.previous": signature.replace("Demo.previous", "Demo.hidden")},
                            {"Demo.previous": signature + " := by trivial"}):
                file.write_text(json.dumps(invalid))
                with self.subTest(invalid=invalid):
                    with self.assertRaises(pipeline.PipelineError) as failure:
                        runner.plan_with_interfaces()
                    self.assertIn(str(file), str(failure.exception))
                    self.assertIn("Demo.root", str(failure.exception))
                    self.assertIn("Demo.previous", str(failure.exception))

            # The build job removes prior outputs before dispatching the worker.
            # Publish the real Pass A graph and index through that entry point.
            graph_bytes = db_path.read_bytes()
            index = db_path.parent / "explicit_edges.jsonl"
            index_bytes = index.read_bytes()

            def publish_extraction(job):
                db_path.write_bytes(graph_bytes)
                index.write_bytes(index_bytes)
                file.write_text(json.dumps({"Demo.previous": signature}))
                (cfg.project / "PROVENANCE.md").write_text("Root build: succeeded\n")
                (cfg.project / pipeline.AXIOM_LOG).touch()
                job.log.write_text("[codex] finished\nExtracted\n")
                return 0

            with patch.object(pipeline, "run_codex", side_effect=publish_extraction):
                runner.run(["build-and-plan"])

            units = json.loads((cfg.planner / "units4.json").read_text())
            previous, = [u for u in units["standard_inputs"] if "interface" in u]
            self.assertEqual(previous["statement"], signature)
            self.assertEqual([s["declaration"] for s in units["slices"]], ["Demo.root"])
            self.assertIn("previous n h", (cfg.planner / "slices/1.lean.txt").read_text())
            self.assertIn("Eq", previous["library_citations"])
            self.assertNotIn("And.intro", previous["library_citations"])
            self.assertNotIn("Demo.hidden", json.dumps(units))
            self.assertIn("Demo.P", previous["citations"])
            spine, = units["spine_units"]
            self.assertIn("Demo::Demo.shared", [m["id"] for m in spine["absorbed_members"]])
            self.assertIn({"target": "Demo::Demo.zero", "source_reference": True},
                          units["citation_graph"][cfg.root])
            self.assertIn({"target": "Demo.previous", "source_reference": True},
                          units["citation_graph"][cfg.root])
            facts = json.loads((cfg.planner / "slices/1.facts.json").read_text())
            self.assertIn("Demo::Demo.shared", [ref["name"] for ref in facts["named_constants"]])

            # The real application works with h. Removing it leaves precisely
            # the obligation reviewers must check before accepting a citation.
            bad = "import Demo\nexample (n : Nat) : Demo.P n ∧ Demo.P 0 := by apply Demo.previous\n"
            failed = lean(["--stdin"], input=bad, env=os.environ | {"LEAN_PATH": str(cfg.project / "build")})
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("⊢ n = 0", failed.stdout)
            for gate in runner.jobs("gate", planning=True):
                self.assertIn(signature, gate.prompt)
                self.assertIn("Flag any undischarged hypothesis", gate.prompt)

            with closing(sqlite3.connect(db_path)) as db:
                db.execute("insert into roots values ('Demo.previous')")
                db.commit()
            with self.assertRaisesRegex(pipeline.PipelineError, "Required proof root Demo.previous"):
                runner.plan_with_interfaces()
            cfg.interfaces = [row | {"root": "Demo.P"}]
            with self.assertRaisesRegex(pipeline.PipelineError, "Demo.P in Demo is a definition"):
                runner.plan_with_interfaces()

    def test_trace_prompts_render_default_and_independent_configured_caps(self):
        for settings, caps in (({}, (5, 5)), ({"scope_max_levels": 3, "supply_max_levels": 2}, (3, 2))):
            runner = pipeline.Pipeline(pipeline.Config(self.data | settings, self.base))
            for step, cap in zip(("scope", "supply"), caps):
                with self.subTest(settings=settings, step=step):
                    job = runner.jobs(step)[0]
                    self.assertIn(f"The maximum depth is {cap}.", job.prompt)

    def test_trace_steps_reject_invalid_caps(self):
        for key in ("scope_max_levels", "supply_max_levels"):
            for cap in (0, -1, True, 1.5, "5"):
                with self.subTest(key=key, cap=cap):
                    with self.assertRaisesRegex(pipeline.PipelineError, f"{key} must be a positive integer"):
                        pipeline.Config(self.data | {key: cap}, self.base)

    def test_rewrite_hands_the_accepted_draft_or_revision_to_every_check(self):
        original = ("# Addition\n\n**Theorem 1.** The sum is even.\n\n"
                    "## Calculation\n\n**Proof.** The sum is twice the first term. ∎\n\n$$s=2a$$\n\n"
                    "## Setting\n\nBoth terms are equal.\n")
        moved = ("# Addition\n\n**Theorem 1.** The sum is even.\n\n"
                 "## Equal terms\n\nBoth terms are equal.\n\n"
                 "## Calculation\n\n**Proof.** The sum is twice the first term. ∎\n\n$$s=2a$$\n")
        for mode in ("move", "fallback", "retry-exit", "retry-timeout", "mechanical", "audit",
                     "audit-missing", "restore-timeout", "restore-gut"):
            invalid = mode in {"fallback", "retry-exit", "retry-timeout"}
            has_candidates = mode in {"audit", "audit-missing", "restore-timeout", "restore-gut"}
            with self.subTest(mode=mode):
                data = self.data | {"target": f"rewrite-{mode}",
                                    "steps": ["rewrite", "citecheck", "audit2", "gate"]}
                cfg = pipeline.Config(data, self.base)
                driver = pipeline.Pipeline(cfg)
                driver.manifest = cfg.work / "build-manifest.json"
                self.config = cfg
                revised = cfg.folder("revise")
                paths = {
                    cfg.planner / "units4.json": "{}",
                    revised / "assembled-v12.md": original,
                    revised / "concordance.md": "Theorem 1 is recorded here.\n",
                    revised / "revise-log.md": "Reviewed.",
                    revised / "review/one/r0.json": '{"findings":[]}',
                    revised / "reader-reports/report-1.md": "Explain why doubling matters.",
                    revised / "step-manifest.json": json.dumps({"inputs": {
                        "review/one/r0.json": "fixture",
                        "reader-reports/report-1.md": "fixture",
                    }}),
                }
                staged = {
                    "strategy": ("strategy.json",), "scope": ("scope.json",), "supply": ("supply.json",),
                    "why": ("why5-a.json",), "digest": ("digest.json", "digest.md"),
                    "v7": ("digest-v7.json", "digest-v7.md"), "skeleton": ("skeleton.md",),
                    "related": ("related-work.md",), "lit": ("lit.json", "lit.md"),
                }
                evidence = [name for names in staged.values() for name in names]
                for stage, names in staged.items():
                    paths.update({cfg.folder(stage) / name: name for name in names})
                for path, contents in paths.items():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(contents)
                checks = []
                draft = moved.replace("$$s=2a$$", "") if invalid else moved
                restored = moved
                if mode == "mechanical":
                    restored = moved.replace("## Equal terms", "Pair the terms to exhibit a double.\n\n## Equal terms")
                    draft = restored.replace("The sum is even.", "The sum is odd.")
                if has_candidates:
                    draft = moved.replace("Both terms are equal.", "The two summands coincide.").replace(
                        "The sum is twice the first term.", "Do not expand the sum.")
                rewritten = original if invalid else restored if mode == "mechanical" else draft
                attempts = []

                def provider(job):
                    if job.step == "rewrite":
                        for name in evidence:
                            self.assertEqual((job.folder / name).read_text(), name)
                        self.assertEqual((job.folder / "reader-reports/report-1.md").read_text(),
                                         "Explain why doubling matters.")
                        self.assertEqual((job.folder / "review/one/r0.json").read_text(), '{"findings":[]}')
                        self.assertEqual((job.folder / "previous/concordance.md").read_text(),
                                         "Theorem 1 is recorded here.\n")
                        self.assertTrue((job.folder / "facts.md").read_text())
                        self.assertEqual(json.loads((job.folder / "route.json").read_text())["root"], "Demo.root")
                        attempts.append("restore" if job.loss_repair else "retry" if job.retry else "initial")
                        if job.retry:
                            self.assertEqual(job.outputs[-1][0].read_text(), draft)
                            self.assertEqual((job.folder / "rewrite-rejected.md").read_text(), draft)
                            self.assertIn("Displayed formula missing", (job.folder / "rewrite-errors.md").read_text())
                            if mode == "retry-exit":
                                return 1
                            if mode == "retry-timeout":
                                raise subprocess.TimeoutExpired("fake worker", 1)
                        if job.loss_repair:
                            from rewrite_guard import CANDIDATES
                            candidates = pipeline.read_record(job.folder / CANDIDATES)["candidates"]
                            self.assertIn("Both terms are equal.", {row["old"] for row in candidates})
                            self.assertTrue(any("The sum is twice the first term." in row["old"] for row in candidates))
                            self.assertEqual(job.outputs[-1][0].read_text(), draft)
                            if mode in {"restore-timeout", "restore-gut"}:
                                job.outputs[-1][0].write_text(draft.replace(
                                    "The two summands coincide.", "").replace("Do not expand the sum.", ""))
                                if mode == "restore-timeout":
                                    raise subprocess.TimeoutExpired("fake restore worker", 1)
                                return 0
                        job.outputs[-1][0].write_text(draft)
                        (job.folder / "concordance.md").write_text("Theorem 1 is recorded here.\n")
                        (job.folder / "rewrite-log.md").write_text("The calculation is under Calculation.\n")
                    else:
                        self.assertEqual((job.folder / "assembled-v13.md").read_text(), rewritten)
                        checks.append(job.step)
                        if job.step == "citecheck":
                            (job.folder / "citation-check.md").write_text(initial_ledger())
                        elif has_candidates and job.step == "audit2":
                            from rewrite_guard import CANDIDATES
                            candidates = pipeline.read_record(job.folder / CANDIDATES)["candidates"]
                            omitted = next(row for row in candidates if "twice the first term" in row["old"])
                            if job.retry:
                                self.assertIn(omitted["id"], job.task.read_text())
                                report = (
                                    f"- **Loss {omitted['id']}:** LOST | Restore the doubling step."
                                    if mode == "audit" else "")
                            else:
                                report = "\n".join(
                                    f"- **Loss {row['id']}:** PRESENT | Lines 5–7 give the same equality."
                                    for row in candidates if row != omitted)
                            job.log.write_text("[codex] finished\n" + report + "\n")
                        else:
                            job.log.write_text("[codex] finished\nPASS\n")
                    return 0

                from estimate import estimate
                with patch.object(pipeline, "run_codex", side_effect=provider):
                    forecast = estimate(driver, cfg.steps, (), [], False)
                    self.assertEqual(forecast["calls_per_role"]["rewrite"], [1, 3])
                    if has_candidates:
                        with self.assertRaisesRegex(pipeline.PipelineError, "Gate has unresolved findings"):
                            driver.run(cfg.steps)
                    else:
                        driver.run(cfg.steps)
                expected = ["citecheck", "audit2"] + ["audit2"] * int(has_candidates) + ["gate", "gate"]
                self.assertEqual(checks, expected)
                rewrite = cfg.folder("rewrite")
                self.assertEqual((rewrite / "assembled-v13.md").read_text(), rewritten)
                if invalid:
                    self.assertEqual(attempts, ["initial", "retry"])
                    explanation = {"fallback": "Displayed formula missing", "retry-exit": "provider exited 1",
                                   "retry-timeout": "timed out"}[mode]
                    self.assertIn(explanation, (rewrite / "rewrite-log.md").read_text())
                    warning = "WARNING: rewrite rejected, revised draft kept (1 losses)"
                    self.assertIn(warning, (cfg.work / "ISSUES.md").read_text())
                    self.assertIn(warning, (cfg.work / f"{cfg.target}-pipeline-log.md").read_text())
                elif has_candidates:
                    self.assertEqual(attempts, ["initial", "restore"])
                    if mode.startswith("restore-"):
                        self.assertIn("targeted rewrite restore rejected",
                                      (cfg.work / f"{cfg.target}-pipeline-log.md").read_text())
                    for folder, _ in cfg.job_folders("gate", 1):
                        report = (folder / "report.md").read_text()
                        self.assertIn("Restore the doubling step." if mode == "audit"
                                      else "Audit supplied no usable disposition.", report)
                        self.assertIn("The sum is twice the first term.", report)
                        self.assertNotIn("Both terms are equal.", report)
                else:
                    self.assertEqual(attempts, ["initial"])
                    self.assertEqual((rewrite / "rewrite-log.md").read_text(),
                                     "The calculation is under Calculation.\n")

    def claimcheck_fixture(self, draft, original="# Proof\n\nThe original proof remains here.\n", *, models=None,
                           settings=None):
        cfg = pipeline.Config(self.data | {"steps": ["rewrite", "claimcheck"], "overrides": {}}
                              | (settings or {}), self.base, models)
        driver = pipeline.Pipeline(cfg)
        driver.manifest = cfg.work / "build-manifest.json"
        revised = cfg.folder("revise") / "assembled-v12.md"
        rewritten = cfg.folder("rewrite") / "assembled-v13.md"
        inputs = {revised: original, rewritten: draft, cfg.planner / "units4.json": "{}"}
        for role, files in {"scope": ("scope.json",), "supply": ("supply.json",), "strategy": ("strategy.json",),
                            "why": ("why5-a.json",), "related": ("related-work.md",), "lit": ("lit.json", "lit.md")}.items():
            inputs.update({cfg.folder(role) / name: role for name in files})
        for path, text in inputs.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return cfg, driver

    def test_claimcheck_old_examples_and_required_passages_in_new_runs_only(self):
        old = ("# Proof\n\n"
               "<!-- exposition:required -->\n\nThe pivot must be negative.\n\n"
               "<!-- /exposition:required -->\n\n"
               "## Worked example\n\nWith entries 1 and 2, their sum is 4.\n\n"
               "## Consequences\n\nAn unrelated old sentence stays here.\n")
        for settings, wanted in (({}, ["A new consequence follows."]),
                                 ({"hardest_step_checks": True},
                                  ["The pivot must be negative.", "With entries 1 and 2, their sum is 4.",
                                   "A new consequence follows."])):
            with self.subTest(settings=settings):
                draft = old + "\nA new consequence follows.\n"
                cfg, driver = self.claimcheck_fixture(draft, old, settings=settings)
                seen, prompts = [], []

                def provider(job):
                    items = json.loads((job.folder / "claims.json").read_text())
                    seen.extend(row["text"] for row in items)
                    prompts.append(job.task.read_text())
                    job.log.write_text("[codex] finished\n" + json.dumps({"verdicts": [
                        dict(id=row["id"], status="supported", evidence="Fixture evidence.")
                        for row in items]}) + "\n")
                    return 0

                with patch.object(pipeline, "run_codex", side_effect=provider):
                    driver.run(["claimcheck"], force={"claimcheck"})
                self.assertEqual(seen, wanted)
                task, = prompts
                self.assertEqual("Compare its hypotheses and quantifiers" in task, bool(settings))
                self.assertEqual("Check claims introduced by the rewrite" in task, not settings)
                self.assertEqual((cfg.folder("claimcheck") / "assembled-v14.md").read_text(), draft)

    def test_strategy_retries_a_missing_hardest_step_and_accepts_an_explained_gap(self):
        cfg = pipeline.Config(self.data | {"steps": ["strategy"], "hardest_step_checks": True}, self.base)
        driver = pipeline.Pipeline(cfg)
        cfg.planner.mkdir(parents=True)
        (cfg.planner / "slices").mkdir()
        (cfg.planner / "plan4.md").write_text("The proof uses pairing.")
        for step, names in {"why": ("why5-a.json", "why5-a.md"), "related": ("related-work.md",)}.items():
            cfg.folder(step).mkdir(parents=True)
            for name in names:
                (cfg.folder(step) / name).write_text("Pairing evidence.")
        hardest = [{"step": "Pair the lists", "why_hard": "Their sizes can differ",
                    "model_calculation": None, "survives": "The matching criterion",
                    "unexplained": "No smaller case explains how the second list is chosen."}]
        replies = iter([{"decisions": []}, {"decisions": [], "hardest_steps": hardest}])

        def provider(job):
            if job.retry:
                self.assertIn("hardest_steps must contain one to three entries", job.task.read_text())
            for group in job.outputs:
                group[0].write_text("Pairing notes.\n")
            job.outputs[0][0].write_text(json.dumps(next(replies)))
            job.log.write_text("[codex] finished\nWritten.\n")
            return 0

        with patch.object(pipeline, "run_codex", side_effect=provider):
            driver.run(["strategy"])
        self.assertEqual(json.loads((cfg.folder("strategy") / "strategy.json").read_text())["hardest_steps"],
                         hardest)

    def test_gatefix_claim_reaches_next_gate_as_blocking_finding(self):
        original = "# Proof\n\nThe bound follows.\n"
        cfg, driver = self.claimcheck_fixture(original, original, settings={
            "hardest_step_checks": True, "steps": ["rewrite", "claimcheck", "gate", "gatefix"],
            "max_gate_rounds": 1, "gate_convergence": True,
        })
        hardest = {"hardest_steps": [{"step": "Match the two lists", "why_hard": "Pairing may fail",
                    "model_calculation": "The two pairs cancel.", "survives": "The pairing", "unexplained": "none"}]}
        (cfg.folder("strategy") / "strategy.json").write_text(json.dumps(hardest))
        cfg.folder("citecheck").mkdir()
        (cfg.folder("citecheck") / "citation-check.md").write_text(initial_ledger())
        new_claim = "Four entries always cancel."
        (cfg.folder("route")).mkdir()
        (cfg.folder("route") / "route.json").write_text("{}")
        (cfg.folder("audit2")).mkdir()
        (cfg.folder("audit2") / "report.md").write_text("No objection.\n")
        (cfg.folder("lit") / "lit.md").write_text("The literature proves cancellation in pairs.\n")
        assembly = cfg.folder("rewrite") / "assembled-v13.md"
        for step in ("citecheck", "audit2"):
            (cfg.folder(step) / "step-manifest.json").write_text(json.dumps({
                "inputs": {assembly.name: pipeline.input_hash(assembly, "test")}}))
        planned = []

        def provider(job):
            if job.step == "gate":
                self.assertEqual(json.loads((job.folder / "strategy.json").read_text()), hardest)
                prompt = job.task.read_text()
                self.assertIn("Check each entry in strategy.json’s hardest_steps", prompt)
                self.assertIn("A missing or stated-only calculation is a BLOCKING finding.", prompt)
                if job.gate_round == 1:
                    reply = "FAIL\n\nFinding G1: BLOCKING\nDraft sentence: The bound follows.\nExplain this bound.\n"
                else:
                    reply = recheck_report(resolved=ROUND_ONE_FINDINGS)
            elif job.step == "gatefix":
                job.outputs[-1][0].write_text(original + "\n" + new_claim + "\n")
                job.outputs[0][0].write_text("Edited lines: 3\n")
                job.outputs[1][0].write_text("No ideas removed.\n")
                reply = "Written."
            else:
                rows = json.loads((job.folder / "claims.json").read_text())
                self.assertEqual([row["text"] for row in rows], [new_claim])
                reply = json.dumps({"verdicts": [dict(id=rows[0]["id"], status="false",
                                                     evidence="Cancellation requires opposite signs.")]})
            planned.append(job.name)
            job.log.write_text("[codex] finished\n" + reply + "\n")
            return 0

        from estimate import estimate
        with patch.object(driver, "prepare_route"), patch.object(pipeline, "run_codex", side_effect=provider):
            forecast = estimate(driver, ["gate", "gatefix"], (), [], False)
            driver.run(["gate", "gatefix"], continue_on_gate_fail=True)
        self.assertEqual(forecast["calls_per_role"]["claimcheck/gatefix"], [0, None])
        self.assertEqual(len([name for name in planned if name.startswith("claimcheck")]), 1)
        for folder, _ in cfg.job_folders("gate", 2):
            report = (folder / "report.md").read_text()
            self.assertIn("Finding NewClaimG1C2: BLOCKING", report)
            self.assertIn(f"Draft sentence: {new_claim}", report)

    def test_citefinal_claim_gets_one_repair_and_open_issue_across_resume(self):
        original = "# Proof\n\nThe bound follows.\n"
        cfg, driver = self.claimcheck_fixture(original, original, settings={
            "hardest_step_checks": True, "steps": ["rewrite", "claimcheck", "citefinal"],
        })
        new_claim = "Taylor proved the sharp bound in 1998."
        repaired = "Taylor proved the sharp bound."
        supported = "The comparison uses a finite list."
        history = cfg.folder("claimcheck")
        history.mkdir()
        (history / "claimcheck.json").write_text(json.dumps({"supported": [["sentence", supported]]}))
        (cfg.folder("lit") / "lit.md").write_text("Abstract only: Taylor studies bounds.\n")
        calls = []
        pause = True

        def provider(job):
            nonlocal pause
            if job.step == "citefinal":
                job.outputs[0][0].write_text(EMPTY_CITATION_LEDGER)
                job.outputs[-1][0].write_text(f"{original}\n{new_claim} {supported}\n")
                reply = "Written."
            else:
                self.assertEqual((job.folder / "citations-final.md").read_text(), EMPTY_CITATION_LEDGER)
                rows = json.loads((job.folder / "claims.json").read_text())
                item, = rows
                if "/repair-" in job.grader:
                    self.assertEqual(item["text"], new_claim)
                    reply = json.dumps({"edits": [dict(id=item["id"], replacement=repaired)]})
                else:
                    if job.grader.startswith("round-2"):
                        self.assertEqual(item["text"], repaired)
                        if pause:
                            pause = False
                            raise pipeline.RunPaused("Interrupted before the recheck")
                    else:
                        self.assertEqual(item["text"], new_claim)
                    reply = json.dumps({"verdicts": [dict(id=item["id"], status="unsupported",
                                                         evidence="lit.md:1 gives no sharp constant.")]})
            calls.append(job.name)
            job.log.write_text("[codex] finished\n" + reply + "\n")
            return 0

        from estimate import estimate
        with patch.object(pipeline, "run_codex", side_effect=provider):
            forecast = estimate(driver, ["citefinal"], (), [], False)
            with self.assertRaisesRegex(pipeline.RunPaused, "before the recheck"):
                driver.run(["citefinal"])
            driver.run(["citefinal"])
            driver.run(["citefinal"])
        self.assertEqual(forecast["calls_per_role"]["claimcheck/citefinal"], [0, None])
        self.assertEqual(calls, ["citefinal", "claimcheck/round-1/check-001",
                                 "claimcheck/round-1/repair-001", "claimcheck/round-2/check-001"])
        self.assertEqual((cfg.folder("citefinal") / "assembled-v14.md").read_text(),
                         f"{original}\n{repaired} {supported}\n")
        issues = (cfg.work / "ISSUES.md").read_text()
        self.assertIn("Final citation claims remain open", issues)
        self.assertIn(f"{repaired} lit.md:1 gives no sharp constant.", issues)

    def test_provider_limit_and_login_pause_claimcheck_without_receipts(self):
        from types import MethodType
        from portable_build import PortablePipeline

        draft = "# Proof\n\nHere is a new assertion.\n"
        models = Path(__file__).parent / "fixtures/claude-routing.toml"
        cfg, driver = self.claimcheck_fixture(draft, models=models)
        driver.dispatch = MethodType(PortablePipeline.dispatch, driver)
        driver.attempts = SimpleNamespace(worker=lambda job: job, invoke=lambda job, work: work())
        driver.environments = {cfg.settings("claimcheck"): {}}
        outcome = "limit"

        def provider(job, *args, **kwargs):
            if outcome == "limit":
                job.log.write_text('{"type":"rate_limit_event","rate_limit_info":{"status":"rejected"}}\n')
                return 1
            if outcome == "login":
                job.log.write_text("Not logged in. Please run /login.\n")
                return 1
            packet = json.loads((job.folder / "claims.json").read_text())
            payload = {"verdicts": [dict(id=row["id"], status="supported", evidence="The proof gives it.")
                                    for row in packet]}
            job.log.write_text(json.dumps([
                {"type": "system", "subtype": "init", "apiKeySource": "none"},
                {"type": "result", "subtype": "success", "result": json.dumps(payload)},
            ]))
            return 0

        folder = cfg.folder("claimcheck")
        with patch("portable_build.run_claude", side_effect=provider):
            for outcome, expected in (("limit", "usage limit"), ("login", "login")):
                with self.assertRaisesRegex(pipeline.RunPaused, expected):
                    driver.run(["claimcheck"])
                self.assertEqual(list(folder.rglob("reply.json")), [])
                self.assertTrue((folder / ".incomplete").exists())
            outcome = "ok"
            driver.run(["claimcheck"])
        self.assertEqual((folder / "assembled-v14.md").read_text(), draft)
        report = json.loads((folder / "claimcheck.json").read_text())
        self.assertEqual((report["checked"], report["findings"]), (1, []))
        self.assertEqual(len(list(folder.rglob("reply.json"))), 1)

    def test_claimcheck_sends_compact_batches_and_retries_only_unreadable_ids(self):
        draft = "# Proof\n\n" + " ".join(f"Claim number {i} is true." for i in range(210)) + "\n"
        cfg, driver = self.claimcheck_fixture(draft)
        first_ids = {}
        retry_ids = {}

        def provider(job):
            packet = json.loads((job.folder / "claims.json").read_text())
            paper = (job.folder / "manuscript.md").read_text()
            self.assertEqual(paper.splitlines()[0], "1 | # Proof")
            self.assertEqual(paper.splitlines()[2], "3 | " + draft.splitlines()[2])
            for row in packet:
                self.assertEqual(set(row), {"id", "kind", "first", "last", "text"})
                self.assertEqual((row["first"], row["last"]), (3, 3))
            name = job.grader.split("/")[-1]
            is_retry = name.endswith("-retry")
            batch = int(name.removesuffix("-retry").rsplit("-", 1)[-1])
            ids = [row["id"] for row in packet]
            (retry_ids if is_retry else first_ids)[batch] = ids
            if not is_retry and batch == 2:
                raise subprocess.TimeoutExpired("fake worker", 1)
            if not is_retry and batch in {1, 3} or is_retry and batch == 3:
                ids = ids[1:]
            raw = r'{"verdicts":[' + ",".join(
                r'{"id":"' + ident + r'","status":"supported","evidence":"Use $x\le 2$."}' for ident in ids
            ) + "]}"
            job.log.write_text("[codex] finished\n" + raw + "\n")
            return 0

        with patch.object(pipeline, "run_codex", side_effect=provider):
            driver.run(["claimcheck"])
        self.assertEqual([len(ids) for ids in first_ids.values()], [100, 100, 10])
        self.assertEqual(retry_ids, {1: first_ids[1][:1], 2: first_ids[2], 3: first_ids[3][:1]})
        folder = cfg.folder("claimcheck")
        self.assertFalse((folder / "round-1/check-002/reply.json").exists())
        report = json.loads((folder / "claimcheck.json").read_text())
        self.assertEqual([(row["id"], row["status"]) for row in report["findings"]],
                         [(first_ids[3][0], "unchecked")])

    def test_claimcheck_batches_the_rewrite_repairs_and_rechecks_only_changed_items(self):
        cfg = pipeline.Config(self.data | {"steps": ["rewrite", "claimcheck", "citecheck", "audit2", "gate"],
                                          "max_gate_rounds": 0}, self.base)
        driver = pipeline.Pipeline(cfg)
        driver.manifest = cfg.work / "build-manifest.json"
        original = "# Proof\n\nThe original proof remains here.\n"
        draft = (original + "\nThe factor is $4$. The bound is unique.\n\n"
                 "| Object | Value |\n| --- | --- |\n| Size | 40 |\n\n"
                 "$$x=x+0$$\n\n" + "\n\n".join(f"Unchanged after check {n}." for n in range(52)) + "\n")
        revised = cfg.folder("revise") / "assembled-v12.md"
        rewritten = cfg.folder("rewrite") / "assembled-v13.md"
        inputs = {
            revised: original, rewritten: draft, revised.with_name("concordance.md"): "Revision locators.\n",
            rewritten.with_name("concordance.md"): "Rewrite locators.\n",
            cfg.planner / "units4.json": "{}",
        }
        evidence = {
            "scope": "scope.json", "supply": "supply.json", "strategy": "strategy.json",
            "why": "why5-a.json", "related": "related-work.md", "lit": "lit.json",
        }
        for step, name in evidence.items():
            inputs[cfg.folder(step) / name] = step
        inputs[cfg.folder("lit") / "lit.md"] = "The literature evidence."
        for file, value in inputs.items():
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(value)
        checked, rechecked, downstream = [], [], []

        def provider(job):
            if job.step == "claimcheck":
                self.assertEqual(job.model, cfg.settings("strategy").model)
                packet = json.loads((job.folder / "claims.json").read_text())
                paper = (job.folder / "manuscript.md").read_text()
                for step, name in evidence.items():
                    self.assertEqual((job.folder / name).read_text(), step)
                for row in packet:
                    excerpt = "\n".join(line.partition(" | ")[2]
                                        for line in paper.splitlines()[row["first"] - 1:row["last"]])
                    self.assertIn(row["text"], excerpt)
                if "/repair-" in job.grader:
                    self.assertEqual({row["text"] for row in packet}, {"The factor is $4$.", "The bound is unique."})
                    result = {"edits": [{"id": row["id"], "replacement": "The factor is $2$."
                                         if "factor" in row["text"] else "Equality occurs only once."}
                                        for row in packet]}
                else:
                    self.assertLessEqual(len(packet), 100)
                    ordered = rechecked if job.grader.startswith("round-2") else checked
                    if not job.grader.endswith("-retry"):
                        ordered.extend((row["kind"], row["text"]) for row in packet)
                    result = {"verdicts": [dict(id=row["id"],
                        status="false" if row["text"] == "The factor is $4$." else
                               "unsupported" if row["text"] in {"The bound is unique.", "Equality occurs only once."}
                               else "supported",
                        evidence="The calculation gives a factor of two." if "factor" in row["text"]
                                 else "No uniqueness assertion is recorded."
                                 if row["text"] in {"The bound is unique.", "Equality occurs only once."}
                                 else "The staged proof supplies the identity.")
                        for row in packet if row["text"] != "| Size | 40 |"]}
                job.log.write_text("[codex] finished\n" + json.dumps(result) + "\n")
            else:
                received = (job.folder / "assembled-v14.md").read_text()
                self.assertEqual(received, draft.replace("The factor is $4$.", "The factor is $2$.")
                                 .replace("The bound is unique.", "Equality occurs only once."))
                if job.step == "audit2":
                    self.assertFalse((job.folder / "claims.json").exists())
                downstream.append(job.step)
                if job.step == "citecheck":
                    (job.folder / "citation-check.md").write_text(initial_ledger())
                else:
                    job.log.write_text("[codex] finished\nPASS\n")
            return 0

        from estimate import estimate
        selected = ["claimcheck", "citecheck", "audit2", "gate"]
        with patch.object(pipeline, "run_codex", side_effect=provider):
            quote = estimate(driver, selected, (), [], False)
            self.assertEqual(quote["calls_per_role"]["claimcheck"], [1, None])
            driver.run(selected)
        self.assertEqual(len(checked), 57)
        self.assertIn(("table row", "| Size | 40 |"), checked)
        self.assertIn(("display", "$$x=x+0$$"), checked)
        self.assertEqual(rechecked, [("sentence", "The factor is $2$."), ("sentence", "Equality occurs only once.")])
        self.assertEqual(downstream, ["citecheck", "audit2", "gate", "gate"])
        for folder, _ in cfg.job_folders("gate", 1):
            report = (folder / "report.md").read_text()
            self.assertIn("Unsupported: No uniqueness assertion is recorded.", report)
            self.assertIn("Unchecked: The checker supplied no usable ruling.", report)
            self.assertIn("Draft sentence: Equality occurs only once.", report)
            self.assertNotIn("Draft sentence: The factor is $4$.", report)

    def test_claimcheck_model_can_be_overridden_independently(self):
        overrides = {"claimcheck": {"level": "light"}}
        config = pipeline.Config(self.data | {"overrides": overrides}, self.base)
        self.assertEqual(config.settings("claimcheck"), config.models.resolve("light"))
        self.assertEqual(config.settings("strategy"), config.models.resolve("intensive"))
        self.assertEqual(config.settings("rewrite"), config.models.resolve("intensive"))

    def test_declared_required_parts_are_exempt_and_reader_copy_is_clean(self):
        from manuscript_layout import candidate_findings

        words = " ".join(["a structural explanation"] * 75)
        draft = ("# Paper\n\n<!-- exposition:required -->\n\n## Optional argument\n\n"
                 f"{words}.\n\n<!-- /exposition:required -->\n\n"
                 "## Optional note\n\nA different argument.\n")
        plain = draft.replace("<!-- exposition:required -->", "").replace("<!-- /exposition:required -->", "")
        marked, total = pipeline.optional_material_counts(draft, protect_examples=True)
        unmarked, plain_total = pipeline.optional_material_counts(plain, protect_examples=True)
        self.assertEqual((marked, unmarked, total, plain_total), (5, 232, 233, 233))
        self.assertFalse(any(row.check == "paragraph" for row in candidate_findings(draft, {})))
        self.assertTrue(any(row.check == "paragraph" for row in candidate_findings(plain, {})))

        driver = pipeline.Pipeline(self.config)
        source = self.config.folder("citefinal") / "assembled-v15.md"
        source.parent.mkdir(parents=True)
        source.write_text(draft)
        driver.run_credits(source)
        reading_copy = (self.config.folder("credits") / "assembled.md").read_text()
        self.assertTrue(reading_copy.endswith(plain))
        self.assertNotIn("exposition:required", reading_copy)

    def test_outline_list_counts_each_item_as_a_paragraph(self):
        from manuscript_layout import candidate_findings

        item = " ".join(["one dependency"] * 75)
        outline = f"## Argument\n\n1. {item}.\n2. {item}.\n"
        merged = outline.replace("\n2. ", " ")
        self.assertFalse(any(row.check == "paragraph" for row in candidate_findings(outline, {})))
        self.assertTrue(any(row.check == "paragraph" for row in candidate_findings(merged, {})))

    def test_reader_finding_for_missing_connections_holds_the_draft(self):
        driver = pipeline.Pipeline(self.config)
        report = self.config.folder("gate") / "example-deep" / "report.md"
        report.parent.mkdir(parents=True)
        other = report.parent.with_name("example-standard") / "report.md"
        other.parent.mkdir()
        report.write_text("FAIL\n\nFinding RequiredExposition1: BLOCKING\nWrite the missing proof outline.\n")
        other.write_text("PASS\n")
        driver.check_release_gate(True)
        self.assertIn("RequiredExposition1", (self.config.work / "ISSUES.md").read_text())
        with self.assertRaisesRegex(pipeline.RunPaused, "Required exposition remains open"):
            driver.check_release_gate(True, paper=True)
        report.write_text("PASS\n")
        driver.check_release_gate(True, paper=True)
        issue = (self.config.work / "ISSUES.md").read_text()
        self.assertIn("Required exposition resolved by the draft gate.", issue)
        self.assertNotIn("Required exposition remains open", issue)

    def test_gate_inputs_include_strategy_evidence_for_all_editors_and_readers(self):
        cfg = pipeline.Config(self.data | {"steps": list(pipeline.ORDER)}, self.base)
        draft = cfg.folder("writer") / "assembled.md"
        draft.parent.mkdir(parents=True)
        draft.write_text("# Proof\n")
        evidence = {"strategy.json": "strategy", "scope.json": "scope", "supply.json": "supply"}
        for name, step in evidence.items():
            target = cfg.folder(step) / name
            target.parent.mkdir()
            target.write_text(f"Evidence for {step}")
        driver = pipeline.Pipeline(cfg)
        for step, round_number in [("revise", None), ("gate", 1), ("gate", 2), ("gatefix", 2)]:
            with self.subTest(step=step, round=round_number):
                job = driver.jobs(step, planning=True, gate_round=round_number, assembly=draft)[0]
                actual = {dest: source.read_text() for source, dest in job.inputs if dest in evidence}
                self.assertEqual(actual, {name: f"Evidence for {source}" for name, source in evidence.items()})

    def test_old_gatefix_contract_does_not_inherit_the_new_role_rule(self):
        legacy = pipeline.Config(self.data | {"contract_cards": True}, self.base)
        modern = pipeline.Config(self.data | {"contract_cards": True, "steps": list(pipeline.ORDER)}, self.base)
        old, new = (pipeline.Pipeline(cfg).jobs("gatefix", planning=True)[0].prompt.partition("# Release fixes")[0]
                    for cfg in (legacy, modern))
        self.assertIn("caller and supplier walkthroughs in Context", old)
        self.assertIn("write missing required exposition", new)
        self.assertNotIn("caller and supplier walkthroughs in Context", new)

    def test_gatefix_shrink_guard_counts_marked_role_after_context(self):
        first = "## Proof\n\nThe result follows.\n\n## Context\n\nBackground.\n"
        old = first + "\n<!-- exposition:required -->\n\n## Role\n\nThe application uses this bound directly.\n\n<!-- /exposition:required -->\n"
        diff = pipeline.gatefix_length_diff(self.base / "before.md", old, self.base / "after.md",
                                            first, .25, proof_only=True)
        self.assertIn("statement and proof shrank", diff[0])
        self.assertIn("The application uses this bound directly.", diff[1])

    def test_gatefix_optional_cut_does_not_exempt_marked_text_from_edit_guard(self):
        source = self.base / "before.md"
        text = ("# Proof\n\nThis sentence stays.\n\n<!-- exposition:required -->\n\n"
                "One required sentence goes. Another required sentence goes.\n\n<!-- /exposition:required -->\n")
        source.write_text(text)
        changed = text.replace("One required sentence goes. Another required sentence goes.", "")
        counts = {}
        pipeline.gatefix_sentence_diff(source, pipeline.draft_sentences(text), self.base / "after.md", changed,
                                       {}, "", counts=counts, cut_citations={"r1/reader/G1": [["Draft lines: 7"]]},
                                       cut_evidence={"r1/reader/G1": ["Cut the cited lines as redundant."]})
        self.assertEqual(counts["changed"], 2)
        plain = pipeline.strip_required_markers(text)
        source.write_text(plain)
        pipeline.gatefix_sentence_diff(source, pipeline.draft_sentences(plain), self.base / "after.md",
                                       pipeline.strip_required_markers(changed), {}, "", counts=counts,
                                       cut_citations={"r1/reader/G1": [["Draft lines: 7"]]},
                                       cut_evidence={"r1/reader/G1": ["Cut the cited lines as redundant."]})
        self.assertEqual(counts["changed"], 0)

    def test_round_two_accepts_a_complete_required_insertion(self):
        source = self.base / "before.md"
        old = "# Proof\n\nThis calculation proves the bound.\n"
        source.write_text(old)
        new = old + ("\n<!-- exposition:required -->\n\n## Outline\n\n"
                     "First form the sum. The symmetry cancels opposing terms. Divide by two.\n"
                     "\n<!-- /exposition:required -->\n")
        args = source, pipeline.draft_sentences(old), self.base / "after.md", new
        _, failure = pipeline.gatefix_sentence_diff(*args, {"r1/reader/RequiredExposition1": []}, "")
        self.assertIsNone(failure)
        _, failure = pipeline.gatefix_sentence_diff(*args, {"r1/reader/G1": []}, "")
        self.assertIn("3 of 1 sentences changed", failure[0])

    def test_close_gate_records_required_exposition_and_continues(self):
        from auto_release import close_gate
        from review_history import History, seal, workflow
        from run_pipeline import input_hash

        driver = pipeline.Pipeline(self.config)
        driver.plan = {}
        driver.run_dir = self.base
        driver.manifest = self.base / "build-manifest.json"
        driver.review_ledger = SimpleNamespace()
        driver.continue_editorial = True
        draft = self.config.folder("writer") / "assembled.md"
        draft.parent.mkdir(parents=True)
        draft.write_text("# Manuscript\n\nThe argument needs an outline.\n")
        for number, (folder, _) in enumerate(self.config.job_folders("gate", 1)):
            folder.mkdir(parents=True)
            (folder / draft.name).write_bytes(draft.read_bytes())
            (folder / "step-manifest.json").write_text(json.dumps({
                "execution": {"status": "ok"}, "inputs": {draft.name: input_hash(draft, "test")}}))
            report = "PASS\n" if number else (
                "FAIL\n\nFinding RequiredExposition1: BLOCKING\nWrite the proof outline.\n")
            (folder / "report.md").write_text(report)
        state = {"status": "max-rounds", "round": 1}
        driver.save_gate_status(state)
        output = close_gate(driver, state, None)
        self.assertEqual(output.read_text(), draft.read_text())
        self.assertIn("Release held until the gate findings are repaired and verified. r1/example-deep/RequiredExposition1",
                      (self.base / "ISSUES.md").read_text())
        plan = {"review_workflow": workflow()}
        seal(self.base, plan)
        History(self.base, plan, "run").outcome("completed")
        summary = self.base / "SUMMARY.md"
        self.assertIn("Required exposition remains open", summary.read_text())
        with self.assertRaisesRegex(pipeline.RunPaused, "Required exposition remains open"):
            driver.check_release_gate(False, paper=True)

        draft.write_text("# Manuscript\n\n## Outline\n\nPair the terms to obtain the bound.\n")
        for folder, _ in self.config.job_folders("gate", 1):
            (folder / draft.name).write_bytes(draft.read_bytes())
            (folder / "step-manifest.json").write_text(json.dumps({
                "execution": {"status": "ok"}, "inputs": {draft.name: input_hash(draft, "test")}}))
            (folder / "report.md").write_text("PASS\n")
        driver.save_gate_status({"status": "passed", "round": 1})
        driver.check_release_gate(False, paper=True)
        History(self.base, plan, "run").outcome("completed")
        for path in (summary, self.base / "ISSUES.md"):
            self.assertNotIn("Required exposition remains open", path.read_text())
            self.assertIn("Required exposition resolved by the draft gate.", path.read_text())

    def test_old_run_estimate_and_gate_use_the_saved_workflow(self):
        cfg, steps = self.prepare_gate_loop()
        driver = pipeline.Pipeline(cfg)
        driver.manifest = cfg.work / "build-manifest.json"
        gate = driver.jobs("gate", planning=True)[0]
        self.assertIn("recommend moving only the upstream derivation", gate.prompt)
        self.assertFalse(any(dest in {"strategy.json", "supply.json"} for _, dest in gate.inputs))
        from estimate import estimate
        quote = estimate(driver, steps[:3], (), [], False)
        self.assertEqual(set(quote["by_stage"]), {"citecheck", "audit2", "gate"})
        self.assertEqual(driver.assembly("citecheck").read_text(), "Draft 13\n")

    def test_full_run_staging_versions_and_parallel_groups(self):
        self.config = pipeline.Config(self.data | {"main_theorem": "Demo.finish"}, self.base)
        self.config.archive.mkdir()
        (self.config.archive / "Root.lean").write_text(
            "namespace Demo\ntheorem root : True := trivial\nend Demo\n"
        )
        (self.config.archive / "Consumers.lean").write_text(
            "namespace Demo\n"
            "lemma hop : True := Demo.root\n"
            "def bridge : True := hop\n"
            "theorem detour : True := bridge\n"
            "theorem finish : Carrier where\n"
            "  -- root would give a false direct route.\n"
            "  root := bridge\n"
            "  extra := detour\n"
            "end Demo\n"
        )
        route = {"root": "Demo.root", "main_theorem": "Demo.finish", "status": "found",
                 "main_signature": "Demo.finish : Carrier", "hypothesis_inputs": [], "chain": [
            {"name": "Demo.root", "location": "Root.lean:2"},
            {"name": "Demo.hop", "location": "Consumers.lean:2"},
            {"name": "Demo.bridge", "location": "Consumers.lean:3"},
            {"name": "Demo.finish", "location": "Consumers.lean:5"},
        ], "links": [
            {"from": "Demo.root", "to": "Demo.hop", "evidence": "Consumers.lean:2", "resolution": "resolved"},
            {"from": "Demo.hop", "to": "Demo.bridge", "evidence": "Consumers.lean:3", "resolution": "resolved"},
            {"from": "Demo.bridge", "to": "Demo.finish", "evidence": "Consumers.lean:7", "resolution": "resolved"},
        ]}
        status_group = threading.Barrier(3, timeout=5)
        graders = threading.Barrier(2, timeout=5)
        levels = json.dumps([{
            "level": 1, "declarations_opened": ["Demo.root"], "closure_lines_added": 8,
            "unopened_dependencies": [], "rule_says": "stop",
        }])
        scope_levels = json.dumps([{
            "level": 1, "declarations_opened": ["Demo.root"], "closure_lines_added": 12,
            "unopened_dependencies": [], "rule_says": "stop",
        }])

        def parallel_runner(job):
            if job.step in ("status", "why", "related"):
                status_group.wait()
            if job.step == "grade":
                graders.wait()
                expected_settings = {
                    "reader-a": ("example-deep", "high"), "sol": ("example-standard", "medium"),
                }
                self.assertEqual((job.model, job.effort), expected_settings[job.grader])
                self.assertEqual((job.folder / "assembled-v14.md").read_text(), "Citation-checked exposition\n")
            result = self.fake_runner(job)
            if job.step in ("writer", "scope", "revise", "gate", "gatefix", "papercheck"):
                self.assertEqual(json.loads((job.folder / "route.json").read_text()), route)
                if job.step not in {"scope", "papercheck"}:
                    task = (job.folder / "TASK.md").read_text()
                    self.assertIn("Display the central construction in its natural form", task)
                    self.assertIn("Root axiom check:", (job.folder / "facts.md").read_text())
            else:
                self.assertFalse((job.folder / "route.json").exists())
            if job.step == "scope":
                (job.folder / "scope-levels.json").write_text(scope_levels, encoding="utf-8")
            if job.step == "supply":
                (job.folder / "levels.json").write_text(levels, encoding="utf-8")
            if job.step == "revise":
                self.assertEqual((job.model, job.effort), ("example-standard", "high"))
                (job.folder / "assembled-v12.md").write_text("Edited exposition\n")
                (job.folder / "revise-log.md").write_text(
                    "Edited old lines: 1\nApplied: 4\nRejected: 1\nInapplicable: 0\n"
                )
            if job.step == "build-and-plan":
                (self.config.project / "PROVENANCE.md").write_text("Local import closure lines: 183\n")
            if job.step == "citecheck":
                self.assertEqual((job.model, job.effort, job.write), ("example-standard", "high", True))
                self.assertEqual((job.folder / "assembled-v12.md").read_text(), "Edited exposition\n")
                (job.folder / "citation-check.md").write_text(initial_ledger(*(["Confirmed"] * 9), "Could not fetch"))
            if job.step == "audit2":
                self.assertEqual((job.folder / "assembled-v12.md").read_text(), "Edited exposition\n")
                self.assertIn("Check every claim of these three kinds", job.prompt)
            if job.step == "gate":
                self.assertEqual((job.model, job.effort, job.write), (job.grader, "high", False))
                filename, draft = ("assembled-v12.md", "Edited exposition\n") if job.gate_round == 1 else (
                    "assembled-v13.md", "Release exposition\n"
                )
                self.assertEqual((job.folder / filename).read_text(), draft)
                if job.gate_round == 1:
                    for obligation in (
                        r"both locations for each notation collision",
                        r"check each item in the writing brief",
                        r"classify every section as root, context, or padding",
                        r"use `rg`.*callers and upstream declarations for every claim",
                        r"a referee would ask to change first.*rank",
                    ):
                        self.assertRegex(job.prompt.lower(), obligation)
                    report = "PASS WITH FIXES\nFinding G1: BLOCKING\nCorrect the pinpoint.\n"
                else:
                    report = recheck_report("PASS WITH FIXES", resolved=ROUND_ONE_FINDINGS,
                                            findings="Finding G1: MINOR\nScope: CHANGED\nTidy a reference.\n")
                job.log.write_text("[codex] finished\n" + report)
            if job.step == "gatefix":
                self.assertEqual(job.cwd, job.folder)
                self.assertEqual((job.model, job.effort, job.write), ("example-standard", "high", True))
                self.assertEqual((job.folder / "previous/assembled-v12.md").read_text(), "Edited exposition\n")
                self.assertEqual((job.folder / "audit2-report.md").read_text(), "Final report\n")
                self.assertEqual((job.folder / "gate/example-deep/report.md").read_text(),
                                 "PASS WITH FIXES\nFinding G1: BLOCKING\nCorrect the pinpoint.\n")
                self.assertEqual((job.folder / "gate/example-standard/report.md").read_text(),
                                 "PASS WITH FIXES\nFinding G1: BLOCKING\nCorrect the pinpoint.\n")
                self.assertEqual((job.folder / "citation-check.md").read_text(), initial_ledger(*(["Confirmed"] * 9), "Could not fetch"))
                for obligation in (
                    r"introduction and setting followed by the root statement and proof",
                    r"caller walkthrough and the derivation of the hypotheses into a final “context” section",
                    r"one meaning within a section and its neighbours",
                ):
                    self.assertRegex(job.prompt.lower(), obligation)
                (job.folder / "assembled-v13.md").write_text("Release exposition\n")
                (job.folder / "gatefix-log.md").write_text(
                    "Edited old lines: 1\nCitations corrected: 2\nCitations removed: 1\n"
                )
            if job.step == "citefinal":
                self.assertEqual((job.model, job.effort, job.write), ("example-standard", "high", True))
                self.assertEqual((job.folder / "previous/assembled-v13.md").read_text(), "Release exposition\n")
                (job.folder / "assembled-v14.md").write_text("Citation-checked exposition\n")
            if job.step == "paper":
                released = (job.folder / "assembled.md").read_text()
                self.assertTrue(released.startswith("## About this document\n"))
                self.assertTrue(released.endswith("Citation-checked exposition\n"))
                facts = (job.folder / "facts.md").read_text()
                for line in ("Theorem: `Demo.root`", "Local import closure lines: 183",
                             "| grade | example-deep | high | 1 |", "Applied: 4",
                             "Citations corrected: 2", "Confirmed: 9", "Partly: 0",
                             "Gate verdict: PASS WITH FIXES", "Remaining unconfirmed: 0"):
                    self.assertIn(line, facts)
                self.assertNotIn("SECRET", facts)
                self.assertNotIn("Final report", facts)
                notice = (job.folder / "notice.tex").read_text()
                self.assertEqual(notice, "This example was prepared using OpenAI models via Codex. "
                                 "See Sources and checking for the scope of proof checking.")
                for stage in ("grade", "grade-keys"):
                    for folder, _ in self.config.job_folders(stage):
                        self.assertEqual(sorted(p.name for p in folder.glob("*.md")
                                                if p.name in {"key-insights.md", "sources.md"}), [])
            if job.step == "papercheck":
                self.assertEqual((job.model, job.effort, job.write), ("example-standard", "high", False))
                paper = self.config.folder("paper")
                self.assertEqual((paper / "paper.pdf").read_bytes(), b"%PDF-1.5")
                self.assertEqual((paper / "package/paper.pdf").read_bytes(), b"%PDF-1.5")
                self.assertEqual((job.folder / "package-files.md").read_text(),
                                 "# Posting package files\n\n- `paper.tex`\n- `paper.pdf`\n- `citations-final.md`\n")
                for name in ("paper.tex", "facts.md", "notice.tex"):
                    self.assertEqual((job.folder / name).read_bytes(), (paper / name).read_bytes())
                released = (job.folder / "assembled.md").read_text()
                self.assertTrue(released.startswith("## About this document\n"))
                self.assertTrue(released.endswith("Citation-checked exposition\n"))
            return result

        def latex(command, **kwargs):
            self.assertEqual(command[0], "pdflatex")
            build = kwargs["cwd"]
            self.assertEqual(build.parent, self.config.folder("paper"))
            (build / "paper.log").write_text("Output written on paper.pdf")
            (build / "paper.pdf").write_bytes(b"%PDF-1.5")
            return subprocess.CompletedProcess(command, 0)

        with (patch.object(pipeline, "run_codex", side_effect=parallel_runner),
              patch.object(subprocess, "run", side_effect=latex)):
            pipeline.Pipeline(self.config).run(self.config.steps)
        self.assertCountEqual(self.calls, [
            *pipeline.ORDER[:pipeline.ORDER.index("review")], "review/example-deep",
            "review/example-standard", "revise", "citecheck", "audit2", "gate-r1/example-deep",
            "gate-r1/example-standard", "gatefix-r1", "gate-r2/example-deep", "gate-r2/example-standard",
            "citefinal", "citefinal-recheck/example-deep", "citefinal-recheck/example-standard",
            "grade/reader-a", "grade/sol", "grade-keys", "paper", "papercheck",
        ])
        sequence = ("revise", "citecheck", "audit2", "gate-r1/example-deep", "gatefix-r1",
                    "gate-r2/example-deep", "citefinal", "grade/reader-a", "grade-keys", "paper", "papercheck")
        for earlier, later in zip(sequence, sequence[1:]):
            self.assertLess(self.calls.index(earlier), self.calls.index(later))
        self.assertLess(self.calls.index("gate-r1/example-standard"), self.calls.index("gatefix-r1"))
        self.assertEqual(json.loads((self.config.folder("route") / "route.json").read_text()), route)
        self.assertEqual((self.config.folder("paper") / "paper.pdf").read_bytes(), b"%PDF-1.5")
        self.assertEqual((self.config.folder("paper") / "pdflatex.log").read_text(), "Pass 1\nPass 2\nPass 3\n")
        self.assertTrue((self.config.folder("chase") / "assembled-v11.md").is_file())
        self.assertTrue((self.config.folder("audit") / "assembled-v11.md").is_file())
        self.assertIn("2, A", (self.config.folder("grade-keys") / "TASK.md").read_text())
        self.assertEqual((self.config.folder("grade-keys") / "levels.json").read_text(), levels)
        for folder in ("supply", "grade-keys", "grade/reader-a", "grade/sol"):
            with self.subTest(folder=folder):
                copied = self.config.work / f"example-{folder}" / "scope-levels.json"
                self.assertEqual(copied.read_text(), scope_levels)
        for folder in ("audit", "grade/reader-a", "grade/sol", "grade-keys"):
            report = self.config.work / f"example-{folder}" / "report.md"
            self.assertEqual(report.read_text(), "Final report\n")
        revision = self.config.folder("revise")
        self.assertEqual((revision / "previous/assembled-v11.md").read_bytes(),
                         (self.config.folder("chase") / "assembled-v11.md").read_bytes())
        self.assertEqual((revision / "report.md").read_text(), "Final report\n")
        self.assertEqual((revision / "units4.json").read_text(), "mock output")
        self.assertEqual((revision / "revise-log.md").read_text(),
                         "Edited old lines: 1\nApplied: 4\nRejected: 1\nInapplicable: 0\n")
        revision_prompt = (revision / "TASK.md").read_text()
        self.assertIn("previous/assembled-v11.md", revision_prompt)
        self.assertIn("assembled-v12.md", revision_prompt)
        for model in ("example-deep", "example-standard"):
            with self.subTest(model=model):
                review = self.config.folder("review") / model
                self.assertEqual((review / "assembled-v11.md").read_bytes(),
                                 (self.config.folder("chase") / "assembled-v11.md").read_bytes())
                self.assertEqual((review / "report.md").read_text(), "Final report\n")
                self.assertIn("Review assembled-v11.md", (review / "TASK.md").read_text())
                self.assertEqual((review / "units4.json").read_text(), "mock output")
                self.assertEqual(json.loads((review / "scope.json").read_text()), SCOPE_JSON)
                self.assertEqual(json.loads((review / "supply.json").read_text()), SUPPLY_JSON)
                self.assertFalse((review / "review").exists())
                self.assertEqual((review / "r0.md").read_text(),
                                 f"# Review by {model}\n\nF1 identifies a gap.\n")
                data = json.loads((review / "r0.json").read_text())
                self.assertEqual(set(data), {"findings", "heart"})
                self.assertEqual(data["findings"][0]["claim"], f"{model} found a gap")
                self.assertEqual([entry["conveyed"] for entry in data["heart"]],
                                 ["no", "buried", "yes"])
                report_path = f"review/{model}/r0.json"
                self.assertIn(report_path, revision_prompt)
                self.assertEqual(json.loads((revision / report_path).read_text()), data)
        log = self.config.work / "example-pipeline-log.md"
        self.assertEqual(sum(line.startswith("- ") and not line.startswith("- credits: ")
                             for line in log.read_text().splitlines()), len(self.calls) + 5)

    def test_review_json_repairs_latex_and_preserves_valid_escapes(self):
        job = pipeline.Pipeline(self.config).jobs("review")[1]
        job.folder.mkdir(parents=True)
        final = (r'{"findings": [{"claim": "Use \(0<C<2\) and \underbrace{x}."}], '
                 r'"heart": [], "markdown": "# Review\n\n\"\u03b1\" and \\quad"}')

        pipeline.Pipeline.save_review(job, final)

        self.assertEqual(json.loads((job.folder / "r0.json").read_text()), {
            "findings": [{"claim": r"Use \(0<C<2\) and \underbrace{x}."}],
            "heart": [],
        })
        self.assertEqual((job.folder / "r0.md").read_text(), '# Review\n\n"α" and \\quad\n')

    def test_review_json_accepts_surrounding_json_fence(self):
        job = pipeline.Pipeline(self.config).jobs("review")[1]
        job.folder.mkdir(parents=True)
        final = '  \n```json\n{"findings": [], "heart": [], "markdown": "# Review"}\n```\n'

        pipeline.Pipeline.save_review(job, final)

        self.assertEqual((job.folder / "r0.md").read_text(), "# Review\n")

    def test_review_json_rejects_unterminated_string(self):
        job = pipeline.Pipeline(self.config).jobs("review")[1]
        job.folder.mkdir(parents=True)
        final = r'{"findings": [], "heart": [], "markdown": "Use \(0<C<2\)'

        with self.assertRaisesRegex(pipeline.PipelineError, "review/example-standard: invalid review JSON"):
            pipeline.Pipeline.save_review(job, final)

    def test_custom_reviewers_retry_and_revise_requires_log(self):
        models = ["custom-a", "custom-b", "custom-c"]
        config = self.panel_config(review=models)
        runner = pipeline.Pipeline(config)
        writer = config.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Original draft\n")
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            runner.run(["build-and-plan", "scope", "supply", "audit"])
        self.calls.clear()

        def missing_markdown(job):
            result = self.fake_runner(job)
            if job.name == "review/custom-b":
                job.log.write_text('[codex] finished\n{"findings": [], "heart": []}\n')
            return result

        with patch.object(pipeline, "run_codex", side_effect=missing_markdown):
            with self.assertRaisesRegex(pipeline.PipelineError, "review/custom-b: review requires"):
                runner.run(["review", "revise"])
        self.assertCountEqual(self.calls, ["review/custom-a", "review/custom-b", "review/custom-c"])
        self.assertFalse((config.folder("review") / "custom-b/r0.json").exists())
        self.assertFalse(config.folder("revise").exists())
        self.calls.clear()

        def missing_log(job):
            result = self.fake_runner(job)
            if job.step == "revise":
                (job.folder / "revise-log.md").unlink()
            return result

        with patch.object(pipeline, "run_codex", side_effect=missing_log):
            with self.assertRaisesRegex(pipeline.PipelineError, "revise: missing expected outputs: .*revise-log.md"):
                runner.run(["review", "revise"])
        self.assertEqual(self.calls, ["review/custom-b", "revise"])
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            runner.run(["revise"])
        revision = config.folder("revise")
        self.assertEqual((revision / "assembled-v10.md").read_text(), "mock output")
        self.assertEqual((revision / "revise-log.md").read_text(), "mock output")
        self.assertCountEqual(
            [path.relative_to(revision).as_posix() for path in (revision / "review").rglob("r0.json")],
            ["review/custom-a/r0.json", "review/custom-b/r0.json", "review/custom-c/r0.json"],
        )

    def test_answer_key_cannot_be_configured_as_blind_input(self):
        self.data["research_status"] = str(self.config.keys / "key-insights.md")
        cfg = pipeline.Config(self.data, self.base)
        cfg.planner.mkdir(parents=True)
        (cfg.planner / "statements").mkdir()
        for path in (cfg.planner / "spine.json", cfg.planner / "statements/premises.lean.txt"):
            path.touch()
        with patch.object(pipeline, "run_codex") as mock:
            with self.assertRaisesRegex(pipeline.PipelineError, "overlaps answer_key_dir"):
                pipeline.Pipeline(cfg).run(["status"])
        mock.assert_not_called()
        self.assertFalse((cfg.folder("status") / "research-status.md").exists())

    def test_review_and_revise_reject_an_audit_report_linked_to_the_answer_key(self):
        config = self.panel_config(review=["custom-reviewer"])
        runner = pipeline.Pipeline(config)
        writer = config.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Original draft\n")
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            runner.run(["build-and-plan", "scope", "supply", "audit"])
        audit = config.folder("audit") / "report.md"
        audit.unlink()
        audit.symlink_to(config.keys / "key-insights.md")
        self.calls.clear()
        for step, folder in (("review", config.folder("review") / "custom-reviewer"),
                             ("revise", config.folder("revise"))):
            with self.subTest(step=step), patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
                with self.assertRaisesRegex(pipeline.PipelineError, f"{step}: .*overlaps answer_key_dir"):
                    runner.run([step])
                self.assertFalse((folder / "report.md").exists())
        self.assertEqual(self.calls, [])

    def test_overlaps_resolves_symlink_aliases(self):
        alias = self.base / "keys-alias"
        alias.symlink_to(self.config.keys, target_is_directory=True)
        key = self.config.keys / "key-insights.md"
        self.assertTrue(pipeline.overlaps(alias, key))
        self.assertTrue(pipeline.overlaps(key, alias))
        self.assertFalse(pipeline.overlaps(alias, self.config.tool))

    def test_skip_resume_force_cli(self):
        config_file = self.base / "target.toml"
        fields = ("target", "root", "module", "archive_source", "tool_dir", "work_dir",
                  "models_file")
        config_file.write_text(
            "\n".join(f'{field} = "{self.data[field]}"' for field in fields)
            + '\nsteps = ["build-and-plan", "status", "why"]\n',
            encoding="utf-8",
        )
        cli = ["--config", str(config_file)]
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            self.assertEqual(pipeline.main(cli), 0)
            self.assertCountEqual(self.calls, ["build-and-plan", "status", "why"])
            self.calls.clear()
            self.assertEqual(pipeline.main(cli), 0)
            self.assertEqual(self.calls, [])
            self.assertEqual(pipeline.main(cli + ["--from", "why", "--force", "why"]), 0)
            self.assertEqual(self.calls, ["why"])
            self.calls.clear()
            self.assertEqual(pipeline.main(cli + ["--steps", "status", "--force", "status"]), 0)
            self.assertEqual(self.calls, ["status"])
            self.calls.clear()
            self.assertEqual(pipeline.main(cli + ["--force", "build-and-plan"]), 0)
            self.assertCountEqual(self.calls, ["build-and-plan", "status", "why"])

    def test_force_runs_transitive_dependents_and_marks_omitted_jobs(self):
        runner = pipeline.Pipeline(self.config)
        writer = self.config.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Original draft\n")
        steps = ["scope", "supply", "audit", "grade-keys"]
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            runner.run(["build-and-plan", *steps])
            self.calls.clear()
            runner.run(steps[:-1], force=["scope"])
            self.assertEqual(self.calls, ["scope", "supply", "audit"])
            self.calls.clear()
            pipeline.Pipeline(self.config).run(steps)
            self.assertEqual(self.calls, ["grade-keys"])

    def test_changed_revision_refreshes_omitted_grades_on_next_run(self):
        cfg = self.config
        for step, artifacts in {
            "writer": {"assembled.md": "First draft\n"},
            "audit": {"report.md": "First audit\n"},
            "v7": {"digest-v7.md": "Digest\n"},
            "lit": {"lit.md": "Literature\n"},
        }.items():
            folder = cfg.folder(step)
            folder.mkdir(parents=True)
            for name, content in artifacts.items():
                (folder / name).write_text(content)
        for folder, _ in cfg.job_folders("review"):
            folder.mkdir(parents=True)
            (folder / "r0.json").write_text("{}")
        cfg.planner.mkdir(parents=True)
        (cfg.planner / "units4.json").write_text("{}")

        def grade_current_assembly(job):
            code = self.fake_runner(job)
            if job.step == "revise":
                previous, = (job.folder / "previous").glob("assembled*.md")
                assembly, = job.folder.glob("assembled-v*.md")
                assembly.write_text(previous.read_text())
            if job.step == "grade":
                assembly, = job.folder.glob("assembled-v*.md")
                job.log.write_text(f"[codex] finished\nGrade for {assembly.name}: {assembly.read_text()}")
            return code

        with patch.object(pipeline, "run_codex", side_effect=grade_current_assembly):
            pipeline.Pipeline(cfg).run(["revise", "grade"])
            report = cfg.folder("grade") / "reader-a/report.md"
            self.assertEqual(report.read_text(), "Grade for assembled-v1.md: First draft\n")
            self.calls.clear()
            chase = cfg.folder("chase")
            chase.mkdir()
            (chase / "assembled-v2.md").write_text("New draft\n")
            pipeline.Pipeline(cfg).run(["revise"])
            pipeline.Pipeline(cfg).run(["grade"])
            self.assertCountEqual(self.calls, ["revise", "grade/reader-a", "grade/sol"])
            self.assertEqual(report.read_text(), "Grade for assembled-v3.md: New draft\n")
            self.assertEqual(sorted(path.name for path in report.parent.glob("assembled-*.md")),
                             ["assembled-v3.md"])
            previous = cfg.folder("revise") / "previous"
            self.assertEqual(sorted(path.name for path in previous.iterdir()), ["assembled-v2.md"])
            manifest = json.loads(report.with_name("step-manifest.json").read_text())
            self.assertEqual(manifest["inputs"]["assembled-v3.md"],
                             hashlib.sha256(b"New draft\n").hexdigest())
            self.assertEqual(manifest["task_sha256"],
                             hashlib.sha256(report.with_name("TASK.md").read_bytes()).hexdigest())
            self.calls.clear()
            pipeline.Pipeline(cfg).run(["revise", "grade"])
            self.assertEqual(self.calls, [])

    def test_changed_task_invalidates_dependents_even_when_outputs_match(self):
        tasks = self.base / "tasks"
        tasks.mkdir()
        for name in ("build-and-plan.md", "plan-units.md", "status.md"):
            (tasks / name).write_bytes((pipeline.TASKS / name).read_bytes())

        with (patch.object(pipeline, "HERE", self.base), patch.object(pipeline, "TASKS", self.base / "tasks"),
              patch.object(pipeline, "run_codex", side_effect=self.fake_runner)):
            pipeline.Pipeline(self.config).run(["build-and-plan", "status"])
            status_manifest = self.config.folder("status") / "step-manifest.json"
            first = json.loads(status_manifest.read_text())
            with (tasks / "build-and-plan.md").open("a") as brief:
                brief.write("\nRecord the toolchain version in the final message.\n")
            self.calls.clear()
            pipeline.Pipeline(self.config).run(["build-and-plan"])
            pipeline.Pipeline(self.config).run(["status"])
            second = json.loads(status_manifest.read_text())
        self.assertEqual(self.calls, ["build-and-plan", "status"])
        self.assertEqual(first["fingerprint"], second["fingerprint"])
        self.assertNotEqual(first["execution"]["start"], second["execution"]["start"])

    def test_gatefix_requires_reports_for_the_current_assembly(self):
        cfg = self.config
        cfg.planner.mkdir(parents=True)
        (cfg.planner / "units4.json").write_text("{}")
        revised = cfg.folder("revise")
        revised.mkdir(parents=True)
        assembly = revised / "assembled-v4.md"
        assembly.write_text("Checked draft\n")
        checks = ["citecheck", "audit2", "gate"]
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            pipeline.Pipeline(cfg).run(checks)
            assembly.write_text("Replacement draft\n")
            with self.assertRaisesRegex(pipeline.PipelineError, r"gatefix: round 1 gate is stale"):
                pipeline.Pipeline(cfg).run(["gatefix"])
            self.assertFalse((cfg.folder("gatefix-r1") / "assembled-v5.md").exists())
            pipeline.Pipeline(cfg).run(["gate"])
            with self.assertRaisesRegex(pipeline.PipelineError, r"citation-check.md is stale for assembled-v4.md"):
                pipeline.Pipeline(cfg).run(["gatefix"])
            pipeline.Pipeline(cfg).run(checks)
            pipeline.Pipeline(cfg).run(["gatefix"])
            gate = cfg.folder("gate-r1") / "example-deep"
            (gate / "step-manifest.json").unlink()
            with self.assertRaisesRegex(pipeline.PipelineError, r"gatefix: round 1 gate is stale"):
                pipeline.Pipeline(cfg).run(["gatefix"])
        self.assertEqual((cfg.folder("gatefix-r1") / "previous/assembled-v4.md").read_text(),
                         "Replacement draft\n")
        self.assertEqual((cfg.folder("gatefix-r1") / "assembled-v5.md").read_text(), "mock output")
        self.assertEqual(json.loads((cfg.work / "example-gate-status.json").read_text())["status"], "running")

    def test_gatefix_lints_release_text_before_accepting_it(self):
        cfg = self.config
        module = cfg.archive / "Demo" / "Module.lean"
        module.parent.mkdir(parents=True)
        module.write_text("".join(f"theorem {name} : True := trivial\n"
                                  for name in ("VLen", "VWin", "LemmaLift", "LemmaLower", "LemmaK")))
        cfg.planner.mkdir(parents=True)
        (cfg.planner / "units4.json").write_text("{}")
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Draft\n")
        release = (
            "## Notation and conventions\n\n| Symbol | Meaning |\n| --- | --- |\n| `VLen` | Length of a vector |\n\n"
            "## Context\n\nThe proof uses `VLen`. `VWin` denotes the vector window. "
            "The proof uses two lifting lemmas (`LemmaLift`, `LemmaLower`). Set `x` and `local`. It invokes `LemmaK`. "
            "The next sentence explains the constant bound.\n"
        )
        wording = ""

        def write_release(job):
            code = self.fake_runner(job)
            if job.step == "gatefix":
                job.outputs[-1][0].write_text(release + wording)
                (job.folder / "gatefix-log.md").write_text("Edited old lines: 1\n")
            return code

        runner = pipeline.Pipeline(cfg)
        with patch.object(pipeline, "run_codex", side_effect=write_release):
            runner.run(["citecheck", "audit2", "gate"])
            for wording in ("Checked BY\nHAND.", "HAND-CHECKED.", "Verified MaNuAlLy.",
                            "Checked BY A HUMAN.", "Verified By The Author.", "A hand check.",
                            "The result was hand-verified.", "A handchecked identity.", "Manual check.",
                            "Manual verification.", "By inspection (by the reader).",
                            "This follows by inspection of the signatures.", "The process inspected the proof."):
                with self.subTest(wording=wording):
                    with self.assertRaisesRegex(pipeline.PipelineError,
                                                r"gatefix-r1: assembled-v1.md:\d+: prohibited provenance wording"):
                        runner.run(["gatefix"])
                    self.assertTrue((cfg.folder("gatefix-r1") / ".incomplete").is_file())
                    report = (cfg.folder("gatefix-r1") / "provenance-lint.txt").read_text()
                    for line in wording.splitlines():
                        self.assertIn(f": {line}", report)
            wording = ""
            runner.run(["gatefix"])
        self.assertEqual(runner.assembly("paper").read_text(), release)
        self.assertIn("Lean identifier 'LemmaK' needs an explanation", self.console.getvalue())
        self.assertNotRegex(self.console.getvalue(), r"Lean identifier '(?:VLen|VWin|LemmaLift|LemmaLower|x|local)'")
        self.assertFalse((cfg.folder("gatefix-r1") / "provenance-lint.txt").exists())
        self.assertNotRegex(self.console.getvalue(), r"Lean identifier '(?:VLen|VWin|LemmaLift)'")

    def test_gate_fail_blocks_release_and_cached_gate_obeys_cli_override(self):
        cfg = self.config
        config_path = self.base / "target.toml"
        values = {name: self.data[name] for name in (
            "target", "root", "module", "archive_source", "tool_dir", "work_dir",
            "notice_text", "models_file",
        )}
        values["steps"] = ["citecheck", "audit2", "gate", "gatefix", "citefinal", "paper"]
        config_path.write_text("\n".join(f"{name} = {json.dumps(value)}" for name, value in values.items()))
        cfg.planner.mkdir(parents=True)
        (cfg.planner / "units4.json").write_text("{}")
        cfg.folder("writer").mkdir(parents=True)
        (cfg.folder("writer") / "assembled.md").write_text("Draft\n")

        def panel(job):
            code = self.fake_runner(job)
            if job.step == "gate":
                verdict = "PASS WITH FIXES" if job.model == "example-deep" else "**FAIL**"
                job.log.write_text(f"[codex] finished\n{verdict}\nPASS appears later.\n")
            return code

        def latex(command, **kwargs):
            self.assertEqual(command[0], "pdflatex")
            (kwargs["cwd"] / "paper.log").write_text("Output written on paper.pdf")
            (kwargs["cwd"] / "paper.pdf").write_bytes(b"%PDF-released")
            return subprocess.CompletedProcess(command, 0)

        cli = ["--config", str(config_path)]
        with (patch.object(pipeline, "run_codex", side_effect=panel),
              patch.object(subprocess, "run", side_effect=latex)):
            self.assertEqual(pipeline.main(cli + ["--steps", "citecheck,audit2,gate"]), 1)
            self.assertCountEqual(self.calls, ["citecheck", "audit2", "gate-r1/example-deep", "gate-r1/example-standard"])
            self.assertIn("Gate verdict: FAIL (example-deep: PASS WITH FIXES [BLOCKING: no parseable findings], "
                          "example-standard: FAIL [UNCLASSIFIED])",
                          self.console.getvalue())
            self.calls.clear()
            self.assertEqual(pipeline.main(cli + ["--steps", "paper"]), 1)
            self.assertEqual(pipeline.main(cli + ["--steps", "citefinal"]), 1)
            self.assertEqual(pipeline.main(cli + ["--continue-on-gate-fail"]), 0)
            self.assertEqual(pipeline.main(cli + ["--steps", "paper"]), 1)
        self.assertEqual(self.calls, ["gatefix-r1", "citefinal", "paper", "papercheck"])
        paper = cfg.folder("paper")
        self.assertEqual((paper / "paper.pdf").read_bytes(), b"%PDF-released")
        self.assertIn("- Gate verdict: FAIL\n", (paper / "facts.md").read_text())

    def prepare_gate_loop(self, **settings):
        cfg = pipeline.Config(self.data | settings, self.base)
        cfg.planner.mkdir(parents=True)
        (cfg.planner / "units4.json").write_text("{}")
        cfg.folder("revise").mkdir(parents=True)
        (cfg.folder("revise") / "assembled-v13.md").write_text("Draft 13\n")
        return cfg, ["citecheck", "audit2", "gate", "gatefix", "citefinal"]

    def gate_loop_worker(self, job, report):
        code = self.fake_runner(job)
        if job.step == "gate":
            job.log.write_text("[codex] finished\n" + report(job))
        if job.step in {"gatefix", "citefinal"}:
            draft = (job.folder / job.inputs[-1][1]).read_text()
            note = f"<!-- Fixed in round {job.gate_round} -->" if job.step == "gatefix" else "Citations checked"
            job.outputs[-1][0].write_text(f"{draft}{note}\n")
            if job.step == "gatefix":
                (job.folder / "gatefix-log.md").write_text("Edited old lines: none\n")
        return code

    def test_gatefix_loss_repair_restores_content_or_keeps_valid_draft(self):
        for outcome in ("restore", "missing_anchor", "duplicate_anchor", "replace", "wrong_replace",
                        "invalid", "cite", "short", "unrelated", "no_reason", "tamper", "report_error"):
            with self.subTest(outcome=outcome):
                cfg, steps = self.prepare_gate_loop(target=f"loss-repair-{outcome}", max_gatefix_proof_shrink=0.55)
                preserved = "A collision of distinct label roots forces the fourth-power inequality."
                draft = f"The endpoint is open.\n{preserved}\nThe labels are distinct by hypothesis.\n"
                fixed = draft.replace("open", "closed").replace(f"{preserved}\n", "")
                anchor = "The endpoint is closed."
                weakened = "A collision of distinct label roots occurs."
                if outcome in {"replace", "wrong_replace"}:
                    fixed = fixed.replace(anchor, f"{anchor} {weakened}")
                if outcome == "duplicate_anchor":
                    fixed += f"\n{anchor}\n"
                proposed = ("Distinct label roots can collide only if the fourth-power inequality holds."
                            if outcome == "restore" else preserved)
                restored = fixed.replace(anchor, f"{anchor} {proposed}", 1)
                if outcome == "replace":
                    restored = fixed.replace(weakened, preserved)
                finding = (
                    "FAIL\nFinding G1: BLOCKING\nDraft lines: 1\n"
                    "Draft sentence: The endpoint is open.\nSet the endpoint to closed.\n"
                )
                exception = "The claim that a collision of distinct label roots forces the fourth-power inequality is unsupported."
                unrelated = "The opening explanation of the endpoint does not use the same convention as the statement."
                rationale = "The argument never links a collision of label roots to the fourth-power inequality."
                cites = outcome in {"cite", "short", "unrelated", "no_reason"}
                if cites:
                    finding += f"\nFinding G2: BLOCKING\n{exception} {unrelated}\n"
                (cfg.folder("revise") / "assembled-v13.md").write_text(draft)
                repair_calls = []

                def worker(job):
                    if getattr(job, "loss_repair", False):
                        repair_calls.append((job.model, job.effort, job.engine.family))
                        task = job.task.read_text()
                        self.assertIn("preserve its explicit attribution to a classical or previously published result or method and any supported source citation", task)
                        self.assertIn("Restore stated distinctions between what works, what fails, and why", task)
                        self.assertIn("what works, what fails, and why", task)
                        self.assertIn(preserved, (job.folder / "loss-candidates.md").read_text())
                        self.assertEqual((job.folder / "gate/example-deep/report.md").read_text(), finding)
                        staged_draft = job.folder / "assembled-v14.md"
                        self.assertEqual(staged_draft.read_text(), fixed)
                        if cites:
                            quote = {"short": "distinct label roots", "unrelated": unrelated}.get(outcome, exception)
                            decision = {"item": 2, "action": "keep_removed", "finding": quote,
                                        "reason": "" if outcome == "no_reason" else rationale}
                        else:
                            chosen_anchor = {"replace": weakened, "missing_anchor": "An absent sentence."}
                            decision = {"item": 2, "action": "restore", "text": proposed,
                                        "anchor": chosen_anchor.get(outcome, anchor),
                                        "mode": "replace_anchor" if outcome in {"replace", "wrong_replace"}
                                        else "insert_after"}
                        response = job.folder / "loss-repair.json"
                        response.write_text("invalid JSON" if outcome == "invalid" else json.dumps([decision]))
                        if outcome == "tamper":
                            staged_draft.write_text(restored)
                        job.log.write_text("")
                        return 0
                    code = self.gate_loop_worker(job, lambda _: (
                        finding if job.gate_round == 1 else recheck_report(
                            resolved=ROUND_ONE_FINDINGS + (
                                ("r1/example-deep/G2", "r1/example-standard/G2") if cites else ()
                            )
                        )
                    ))
                    if job.step == "gatefix":
                        job.outputs[-1][0].write_text(fixed)
                        (job.folder / "gatefix-log.md").write_text("Edited old lines: 1-2\nFirst edit log\n")
                    return code

                write_text = Path.write_text

                def write(path, *args, **kwargs):
                    if path.name == pipeline.GATEFIX_LOSSES_REPORT and outcome == "report_error":
                        raise OSError("report write failed")
                    return write_text(path, *args, **kwargs)

                with (patch.object(pipeline, "run_codex", side_effect=worker),
                      patch.object(Path, "write_text", write)):
                    pipeline.Pipeline(cfg).run(steps)
                fix = cfg.folder("gatefix-r1")
                if outcome != "report_error":
                    report = (fix / "gatefix-unrequested-losses.md").read_text()
                    self.assertIn("1 repair, 0 advisory, 1 filtered", report)
                    self.assertIn("## Filtered items", report)
                    self.assertIn("Reason: r1/example-deep/G1, r1/example-standard/G1", report)
                    self.assertIn({
                        "restore": "Decision: restored",
                        "replace": "Decision: restored",
                        "wrong_replace": "Decision: restored",
                        "missing_anchor": "anchor did not match exactly one sentence 'An absent sentence.' (0 matches)",
                        "duplicate_anchor": "anchor did not match exactly one sentence 'The endpoint is closed.' (2 matches)",
                        "invalid": "still missing (repair rejected:",
                        "tamper": "still missing (repair rejected: repair changed staged inputs",
                        "cite": f"kept removed (r1/example-deep/G2: {exception}) — {rationale}",
                    }.get(outcome, "invalid exception: finding quotation or item-specific reason"), report)
                self.assertEqual(repair_calls, [("example-standard", "high", cfg.settings("gatefix").family)])
                applied = outcome in {"restore", "replace", "wrong_replace"}
                self.assertEqual((fix / "assembled-v14.md").read_text(), restored if applied else fixed)
                edits = (fix / "gatefix-log.md").read_text()
                self.assertTrue(edits.startswith("Edited old lines: 1-2\nFirst edit log\n"))
                if applied:
                    self.assertIn(f"New text: {proposed}", edits)
                    recheck = next(cfg.folder("gate-r2").glob("*/gate-recheck.diff"))
                    self.assertIn(f"New text: {proposed}", recheck.with_name("gatefix-log.md").read_text())
                    self.assertTrue(any(line.startswith("+") and proposed in line
                                        for line in recheck.read_text().splitlines()))
                else:
                    self.assertEqual(edits, "Edited old lines: 1-2\nFirst edit log\n")
                if outcome not in {"restore", "replace", "wrong_replace", "cite"}:
                    self.assertIn("WARNING:", self.console.getvalue())
                if outcome == "report_error":
                    self.assertIn("report write failed", self.console.getvalue())

    def test_gatefix_loss_repair_applies_restores_around_invalid_exception(self):
        self.check_gatefix_loss_repair_isolates_invalid_item(
            {"action": "keep_removed", "finding": "This quotation was never in the finding.",
             "reason": "The positivity of the norm was questioned."},
            r"loss 3: invalid exception: finding quotation or item-specific reason .*Nearest candidate span .*",
        )

    def test_gatefix_loss_repair_applies_restores_around_internal_citation(self):
        self.check_gatefix_loss_repair_isolates_invalid_item(
            {"action": "restore", "anchor": "The endpoint is closed.", "mode": "insert_after",
             "text": "The argument for the norm is in route.json."},
            "invalid restore: repair draft cites internal run files",
        )

    def check_gatefix_loss_repair_isolates_invalid_item(self, decision, expected_reason):
        cfg, steps = self.prepare_gate_loop(max_gatefix_proof_shrink=0.9)
        anchor = "The endpoint is closed."
        first = "Equality of the two distinct label roots forces the coefficient identity $a=b$."
        invalid = "The norm is positive because $d>0$."
        last = "The supply is positive because $Y>1$."
        fixed = f"{anchor}\nThe labels are distinct by hypothesis.\n"
        draft = f"The endpoint is open.\n{first}\n{invalid}\n{last}\nThe labels are distinct by hypothesis.\n"
        (cfg.folder("revise") / "assembled-v13.md").write_text(draft)
        finding = "FAIL\nFinding G1: BLOCKING\nDraft lines: 1\nSet the endpoint to closed.\n"

        def worker(job):
            if job.loss_repair:
                (job.folder / "loss-repair.json").write_text(json.dumps([
                    {"item": 2, "action": "restore", "anchor": anchor, "mode": "insert_after", "text": first},
                    {"item": 3, **decision},
                    {"item": 4, "action": "restore", "anchor": anchor, "mode": "insert_after", "text": last},
                ]))
                job.log.write_text("")
                return 0
            code = self.gate_loop_worker(job, lambda _: (
                finding if job.gate_round == 1 else recheck_report(resolved=ROUND_ONE_FINDINGS)
            ))
            if job.step == "gatefix":
                job.outputs[-1][0].write_text(fixed)
            return code

        with patch.object(pipeline, "run_codex", side_effect=worker):
            pipeline.Pipeline(cfg).run(steps)
        fix = cfg.folder("gatefix-r1")
        self.assertEqual((fix / "assembled-v14.md").read_text(),
                         fixed.replace(anchor, f"{anchor} {first} {last}"))
        report = (fix / "gatefix-unrequested-losses.md").read_text()
        self.assertEqual(report.count("Decision: restored"), 2)
        self.assertRegex(report, rf"(?m)^- 3\. .*\n  - Reason: .*\n  - Decision: still missing \({expected_reason}\)$")

    def test_gatefix_detector_failure_keeps_accepted_draft_and_continues(self):
        cfg, steps = self.prepare_gate_loop()
        finding = "FAIL\nFinding G1: BLOCKING\nDraft lines: 1\nUpdate the draft.\n"

        def worker(job):
            return self.gate_loop_worker(job, lambda _: (
                finding if job.gate_round == 1 else recheck_report(resolved=ROUND_ONE_FINDINGS)
            ))

        with (patch.object(pipeline, "run_codex", side_effect=worker),
              patch.object(pipeline, "gatefix_losses", side_effect=RuntimeError("broken detector"))):
            pipeline.Pipeline(cfg).run(steps)
        fix = cfg.folder("gatefix-r1")
        self.assertEqual((fix / "assembled-v14.md").read_text(), "Draft 13\n<!-- Fixed in round 1 -->\n")
        self.assertEqual((fix / "gatefix-log.md").read_text(), "Edited old lines: none\n")
        self.assertIn("gatefix-r1", self.calls)
        self.assertIn("citefinal", self.calls)
        self.assertIn("WARNING: gatefix loss repair rejected: broken detector", self.console.getvalue())

    def test_gatefix_warns_about_removed_ideas_and_passes_them_to_the_next_round(self):
        for full_review in (False, True):
            with self.subTest(full_review=full_review):
                self.calls.clear()
                cfg, steps = self.prepare_gate_loop(max_gate_rounds=2, max_gatefix_proof_shrink=0.4,
                                                    full_review_every_round=full_review,
                                                    target=f"removed-ideas-{full_review}")
                motivation = "We choose a smaller domain because the bound is uniform there."
                shortcut = "A direct estimate DOES NOT SUFFICE at the endpoint."
                precedent = "For the reduction, see [Example, § 2]."
                linked = "The identity appears in [Example](https://journal.example/identity)."
                partly = "A stronger version appears elsewhere."
                moved = "We take a maximum so that the estimate is uniform."
                repeated = "The boundary case cannot occur."
                later = "The last step follows the same argument."
                proof = "\n\n".join(f"Proof sentence {number} stays." for number in range(20))
                first = f"{moved}\n\n{proof}\n\n{repeated}\n\n{later}\n"
                original = (f"{proof}\n\n{repeated}\n\n{later}\n\n## Context\n\n"
                            + "\n\n".join([motivation, shortcut, precedent, linked, partly,
                                           "An illustrative example can be skipped.",
                                           moved.replace("so that", "so\nthat"), repeated]) + "\n")
                (cfg.folder("revise") / "assembled-v13.md").write_text(original)
                final = first.replace(f"\n{later}\n", "")

                def report(job):
                    if job.gate_round == 3:
                        return "PASS\n" if full_review else recheck_report(resolved=ROUND_ONE_FINDINGS)
                    if job.gate_round == 2 and not full_review:
                        return recheck_report("FAIL", unresolved=ROUND_ONE_FINDINGS)
                    return "FAIL\nFinding G1: BLOCKING\nClarify the endpoint.\n"

                def worker(job):
                    code = self.gate_loop_worker(job, report)
                    if job.step == "citecheck":
                        (job.folder / "citation-check.md").write_text(
                            "# Citation fetch-check\n\n"
                            "| Line | Quotation | Reference | Verdict | Fetched URL | Correction |\n"
                            "| --- | --- | --- | --- | --- | --- |\n"
                            f"| 51 | “{precedent}” | Example, § 2 | **Confirmed** | https://journal.example/book | — |\n"
                            "| 53 | The identity is recorded | Example | Confirmed | https://journal.example/identity | — |\n"
                            f"| 55 | {partly} | Example | Partly | https://journal.example/other | Narrow |\n"
                            "\nConfirmed: 2\nPartly: 1\nWrong: 0\nCould not fetch: 0\n"
                        )
                    if job.step == "gatefix":
                        job.outputs[-1][0].write_text(first if job.gate_round == 1 else final)
                    return code

                runner = pipeline.Pipeline(cfg)
                with patch.object(pipeline, "run_codex", side_effect=worker):
                    runner.run(steps)
                self.assertEqual(runner.gate_status()["status"], "passed")
                self.assertEqual(self.calls.count("gatefix-r1"), 1)
                self.assertEqual(self.calls.count("gatefix-r2"), 1)
                for round_number, expected in ((1, [motivation, shortcut, precedent, linked]), (2, [later])):
                    report = (cfg.folder(f"gatefix-r{round_number}") / "gatefix-removed-ideas.md").read_text()
                    self.assertIn("WARNING", report)
                    self.assertEqual([line.split(": ", 1)[1] for line in report.splitlines() if line.startswith("- ")],
                                     expected)
                    next_jobs = [folder for folder, _ in cfg.job_folders("gate", round_number + 1)]
                    if round_number == 1:
                        next_jobs.append(cfg.folder("gatefix-r2"))
                    for folder in next_jobs:
                        self.assertEqual((folder / "previous-gatefix-removed-ideas.md").read_text(), report)
                        task = (folder / "TASK.md").read_text()
                        self.assertIn("previous-gatefix-removed-ideas.md", task)
                        self.assertIn("only statement of an idea", task)
                        self.assertIn("advisory", task)

    def test_proof_part_stops_at_context_roles_or_reference_headings(self):
        proof = "The endpoint caps logarithms.\n\n"
        after = "\n\nAn unrelated explanation.\n\n## References\n\nA long bibliography.\n"
        for heading in ("## Context", "**Context**", "2. **Context**", "## Context and background", "## Context.",
                        "## 1. Context", "###### (2.3) cOnTeXtual details",
                        "## Role in the whole proof", "### 2) Role in the whole proof: application",
                        "# References", "### 3. Bibliography", "Notes\n-----", r"\paragraph*{Context appendix}"):
            with self.subTest(heading=heading):
                self.assertEqual(pipeline.statement_and_proof(proof + heading + after), proof)
        background = proof + "## Background\n\nFurther proof details.\n\n"
        self.assertEqual(pipeline.statement_and_proof(background + "## References\n\nA citation.\n"),
                         background)
        self.assertEqual(pipeline.statement_and_proof(background), background)
        self.assertEqual(pipeline.statement_and_proof(background + "[source]: https://example.org\n").strip(),
                         background.strip())
        bib = "\\begin{thebibliography}{1}\n\\bibitem{a} Reference.\n\\end{thebibliography}\n"
        self.assertEqual(pipeline.statement_and_proof(proof + bib + background).split(), (proof + background).split())

    def test_gate_blocks_labelled_optional_material_and_gatefix_can_cut_it(self):
        cfg, steps = self.prepare_gate_loop(max_gatefix_proof_shrink=0.65)
        proof = "The bound follows from the stated hypothesis.†\n\n"
        references = "## References\n\n" + "Bibliography words " * 100 + "\n"
        original = (proof + "## Alternative proof\n\nSeveral worked cases are optional.\n\n"
                    + "## Further remarks\n\nOptional. A separate estimate can also be cut.\n\n"
                    + references)
        (cfg.folder("revise") / "assembled-v13.md").write_text(original)
        # Keep the non-optional heading as well as the proof.
        revised = proof + "## Further remarks\n\n" + references
        runner = pipeline.Pipeline(cfg)
        runner.auto_review = True

        def worker(job):
            report = "PASS\n"
            if job.step == "gate" and job.gate_round == 2:
                report = recheck_report(resolved=[ref.replace("/G1", "/OptionalMaterial")
                                                  for ref in ROUND_ONE_FINDINGS])
            code = self.gate_loop_worker(job, lambda _: report)
            if job.step == "gatefix":
                checks = sorted(job.folder.glob("gate/*/report.md"))
                self.assertEqual(len(checks), 2)
                for check in checks:
                    self.assertIn("Finding OptionalMaterial: BLOCKING", check.read_text())
                    self.assertIn("excluding references", check.read_text())
                job.outputs[-1][0].write_text(revised)
            return code

        with patch.object(pipeline, "run_codex", side_effect=worker):
            runner.run(steps, continue_on_gate_fail=True)
        self.assertEqual(runner.gate_status()["status"], "passed")
        self.assertEqual(self.calls.count("gatefix-r1"), 1)
        self.assertEqual((cfg.folder("gatefix-r1") / "assembled-v14.md").read_text(), revised)
        log = (cfg.work / "example-pipeline-log.md").read_text()
        self.assertIn("gate-r1: BLOCKING: Labelled optional material: 15/24 words (62.5%", log)

    def test_gate_blocks_run_file_citations_and_passes_after_minimal_patch(self):
        cfg, steps = self.prepare_gate_loop(max_gatefix_proof_shrink=0.65)
        clean = ("## Context\n\nThe route axiom check was not run. "
                 "The trace begins at `Demo/Root.lean:32` and uses [@smith].\n\n"
                 "## References\n\nSmith, A paper.\n")
        original = clean.replace(
            "was not run. The trace", "was not run (`facts.md:3`). The trace in `route.json`",
        )
        (cfg.folder("revise") / "assembled-v13.md").write_text(original)
        runner = pipeline.Pipeline(cfg)

        def worker(job):
            code = self.gate_loop_worker(job, lambda _: "PASS\n")
            if job.step == "gatefix":
                for report in sorted(job.folder.glob("gate/*/report.md")):
                    self.assertIn("Finding RunFileCitation-L3: BLOCKING\nCategory: citation format\nDraft lines: 3",
                                  report.read_text())
                    self.assertIn("facts.md:3", report.read_text())
                    self.assertIn("route.json", report.read_text())
                job.outputs[-1][0].write_text(clean)
            return code

        with patch.object(pipeline, "run_codex", side_effect=worker):
            runner.run(steps, continue_on_gate_fail=True)
        self.assertEqual(runner.gate_status()["status"], "passed")
        self.assertEqual(self.calls.count("gatefix-r1"), 1)
        self.assertEqual((cfg.folder("gatefix-r1") / "assembled-v14.md").read_text(), clean)

    def test_gate_repairs_named_assistant_in_verification_prose(self):
        cfg, steps = self.prepare_gate_loop()
        claim = "Lean checked the theorem and found only standard Lean axioms."
        corrected = "A proof assistant checked the theorem and its proof. The examples were outside the scope of that check."
        original = f"Draft 13\n\n## Sources and checking\n\n{claim}\n"
        draft = cfg.folder("revise") / "assembled-v13.md"
        draft.write_text(original)
        runner = pipeline.Pipeline(cfg)

        def worker(job):
            report = ("PASS\n" if job.gate_round == 1 else recheck_report(resolved=[
                ref.replace("/G1", "/FormalLanguage-L5") for ref in ROUND_ONE_FINDINGS
            ]))
            code = self.gate_loop_worker(job, lambda _: report)
            if job.step == "gatefix":
                checks = list(job.folder.glob("gate/*/report.md"))
                self.assertEqual(len(checks), 2)
                for path in checks:
                    check = path.read_text()
                    self.assertIn("Finding FormalLanguage-L5: BLOCKING\nCategory: wording\nDraft lines: 5\n", check)
                    self.assertIn(f"Draft sentence: {claim}", check)
                    self.assertEqual(check.count("Finding FormalLanguage-L5:"), 1)
                from auto_gate import obligations
                key = "r1/reader/FormalLanguage-L5"
                repairs = obligations({"reader": {"open_findings": {key: "BLOCKING"}}},
                                      {("r1", "reader"): checks[0].read_text()})
                self.assertEqual(repairs[key]["old"], claim)
                job.outputs[-1][0].write_text(original.replace(claim, corrected))
            return code

        with patch.object(pipeline, "run_codex", side_effect=worker):
            with self.assertRaisesRegex(pipeline.PipelineError, "Gate has unresolved formal language findings"):
                runner.run(["gate"], continue_on_gate_fail=True)
            runner.run([*steps, "credits"], continue_on_gate_fail=True)
        self.assertEqual(runner.gate_status()["round"], 2)
        self.assertEqual(runner.gate_status()["status"], "passed")
        final = (cfg.folder("credits") / "assembled.md").read_text()
        self.assertIn(corrected, final)
        self.assertNotIn(claim, final)

    def test_credits_rejects_formal_language_added_after_gate(self):
        draft = self.config.folder("citefinal") / "assembled-v14.md"
        draft.parent.mkdir(parents=True)
        draft.write_text("## Checking\n\nLean checked the theorem.\n")
        writer = self.config.folder("writer") / "assembled.md"
        writer.parent.mkdir(parents=True)
        writer.write_text(draft.read_text())
        with self.assertRaisesRegex(pipeline.PipelineError, r"credits: .*line 3.*Lean"):
            pipeline.Pipeline(self.config).run(["credits"])
        self.assertFalse((self.config.folder("credits") / "assembled.md").exists())

    def test_run_file_citation_lint_handles_step_artifacts_and_links(self):
        text = ("See `drafts/concordance.md:8`, pdflatex.log, [the check](gate-r2/sol/report.md).\n"
                "See [trace][trail].\n\n[trail]: ../gate-recheck.diff\n\n"
                "See `planner/slices/proof.lean.txt:3` and build.out:12.\n"
                "See [Smith](papers/smith.pdf), `novel.epub:12`, and manifest.json.\n"
                "Smith, *facts.md* (2020).\n"
                "See [an external article](https://example.org/report.md) and `Nested/Archive.lean:21`.\n"
                "<!-- See facts.md. -->\n\n## References\n\nA title mentioning facts.md.\n")
        self.assertEqual(pipeline.run_file_citations(text), {
            1: ["drafts/concordance.md:8", "pdflatex.log", "gate-r2/sol/report.md"],
            4: ["../gate-recheck.diff"],
            7: ["manifest.json"],
        })

    def test_scripted_optional_material_budget_handles_examples_and_the_boundary(self):
        finding = pipeline.optional_material_finding
        self.assertEqual(finding("One two three four five six seven eight.\n\nExample: nine."),
                         None)
        self.assertIn("3/11 words (27.3%", finding(
            "One two three four five six seven eight.\n\nAlternative: nine ten."
        ))
        self.assertEqual(pipeline.optional_material_counts(
            "One two three four.\n\n\\begin{example}\nAn optional calculation here.\n\\end{example}\n"
            "\\begin{thebibliography}{1}References excluded.\\end{thebibliography}",
            latex=True,
        ), (4, 8))

    def test_gatefix_measures_cumulative_shrink_from_the_first_output(self):
        cfg, steps = self.prepare_gate_loop(max_gate_rounds=3)
        proof = [f"Proof sentence {number} stays." for number in range(20)]
        narrative = "\n\nThe caller supplies the remaining estimates. " * 20
        references = "\n\n## References\n\n" + "Reference words " * 100
        original = "\n".join(proof) + narrative + references
        context = "\n\n## Context" + narrative + references
        first = "\n".join(proof) + context
        second = "\n".join(proof[3:]) + context
        third = "\n".join(proof[6:]) + context
        (cfg.folder("revise") / "assembled-v13.md").write_text(original)

        def worker(job):
            finding = "Finding G1: BLOCKING\nClarify the endpoint.\n"
            report = {
                1: "FAIL\n" + finding,
                2: recheck_report("FAIL", unresolved=ROUND_ONE_FINDINGS),
                3: recheck_report("FAIL", unresolved=ROUND_ONE_FINDINGS),
                4: recheck_report(resolved=ROUND_ONE_FINDINGS),
            }.get(job.gate_round, "PASS\n")
            code = self.gate_loop_worker(job, lambda _: report)
            if job.step == "gatefix":
                revised = {1: first, 2: second, 3: second if job.retry else third}[job.gate_round]
                job.outputs[-1][0].write_text(revised)
            return code

        # Both cuts are within 25% of the immediately preceding draft.
        with patch.object(pipeline, "run_codex", side_effect=worker):
            runner = pipeline.Pipeline(cfg)
            runner.run(steps)
        self.assertEqual(self.calls.count("gatefix-r1"), 1)
        self.assertEqual(self.calls.count("gatefix-r2"), 1)
        self.assertEqual(self.calls.count("gatefix-r3"), 2)
        self.assertEqual(runner.gate_status()["baseline_proof_words"], 80)
        diff = (cfg.folder("gatefix-r3") / "gatefix-removed-sentences.diff").read_text()
        self.assertIn("shrank from 80 to 56 words", diff)
        self.assertIn("\n-Proof sentence 0 stays.\n", diff)
        self.assertEqual((cfg.folder("gatefix-r3") / "assembled-v16.md").read_text(), second)

    def test_gatefix_recheck_retries_broad_edits_and_warns_about_uncited_sentences(self):
        cfg, steps = self.prepare_gate_loop()
        route = "The wrapper supplies the bound. The caller obtains finiteness."
        original = (route + "\nThe next step invokes the wrapper.\nThe final estimate follows.\n"
                    + "".join(f"Proof sentence {number} stays.\n" for number in range(16)))
        (cfg.folder("revise") / "assembled-v13.md").write_text(original)
        targeted = original.replace("wrapper supplies", "caller supplies").replace(
            "next step invokes the wrapper", "next step invokes the caller"
        )
        uncited = targeted.replace("obtains finiteness", "obtains compactness")
        broad = uncited.replace("final estimate follows", "final estimate is immediate")

        reject_retry = True

        def worker(job):
            reports = {
                1: "FAIL\nFinding G1: BLOCKING\nVerify the wrapper inputs.\n",
                2: ("FAIL\n\n"
                    "| r1/example-deep/G1 | NOT RESOLVED | Draft lines: 1. Draft sentence: "
                    "The wrapper supplies the bound. |\n"
                    "| r1/example-standard/G1 | RESOLVED | Draft lines: 1. Draft sentence: "
                    "The caller obtains finiteness. |\n"),
                3: recheck_report(resolved=ROUND_ONE_FINDINGS[:1]),
            }
            code = self.gate_loop_worker(job, lambda _: reports[job.gate_round])
            if job.step == "gatefix":
                revised = original if job.gate_round == 1 else broad
                if job.gate_round == 2 and job.retry and not reject_retry:
                    revised = uncited
                job.outputs[-1][0].write_text(revised)
                (job.folder / "gatefix-log.md").write_text(
                    "Edited old lines: 1-3\n"
                    "Dependency repair for r1/example-deep/G1: The next step invokes the wrapper.\n"
                    "Dependency repair for r1/example-standard/G1: The caller obtains finiteness.\n"
                )
            return code

        folder = cfg.folder("gatefix-r2")
        with patch.object(pipeline, "run_codex", side_effect=worker):
            with self.assertRaisesRegex(pipeline.PipelineError, "4 of 20 sentences changed .* after retry"):
                pipeline.Pipeline(cfg).run(steps)
            self.assertTrue((folder / ".incomplete").is_file())
            self.assertIn("4 of 20 sentences changed", (folder / "gatefix-retry-removed-sentences.diff").read_text())
            self.assertNotIn("gate-r3/example-deep", self.calls)
            reject_retry = False
            self.calls.clear()
            self.console.seek(0)
            self.console.truncate()
            pipeline.Pipeline(cfg).run(steps)
        self.assertEqual(self.calls.count("gatefix-r2"), 1)
        diff = (folder / "gatefix-removed-sentences.diff").read_text()
        self.assertIn("4 of 20 sentences changed (20.0%; limit 15%)", diff)
        self.assertIn("-The final estimate follows.", diff)
        self.assertIn("restore sentences outside the smallest necessary patch", (folder / "TASK-retry.md").read_text())
        self.assertIn("WARNING: gatefix changed sentences outside cited findings or logged dependency repairs:"
                      " old line 1: The caller obtains finiteness.", self.console.getvalue())
        self.assertNotIn("old line 2: The next step invokes the wrapper.", self.console.getvalue())
        self.assertEqual((folder / "assembled-v15.md").read_text(), uncited)

    def test_gatefix_resume_uses_the_checkpointed_second_attempt(self):
        cfg, steps = self.prepare_gate_loop()
        original = "The endpoint bounds logarithms. Slack pays for search.\n"
        (cfg.folder("revise") / "assembled-v13.md").write_text(original)
        attempts = []

        def worker(job):
            report = ("FAIL\nFinding G1: BLOCKING\nClarify the endpoint.\n" if job.gate_round == 1
                      else recheck_report(resolved=ROUND_ONE_FINDINGS))
            code = self.gate_loop_worker(job, lambda _: report)
            if job.step != "gatefix":
                return code
            attempts.append(2 if job.retry else 1)
            if not job.retry:
                job.outputs[-1][0].write_text("Slack pays for search.\n")
            elif attempts == [1, 2]:
                raise KeyboardInterrupt
            else:
                self.assertIn("Read gatefix-removed-sentences.diff", job.task.read_text())
                self.assertIn("\n-The endpoint bounds logarithms.\n",
                              (job.folder / "gatefix-removed-sentences.diff").read_text())
                job.outputs[-1][0].write_text(original)
            return code

        with patch.object(pipeline, "run_codex", side_effect=worker):
            runner = pipeline.Pipeline(cfg)
            with self.assertRaises(KeyboardInterrupt):
                runner.run(steps)
            checkpoint = runner.gate_status().get("gatefix_retry", {})
            resumed = pipeline.Pipeline(cfg)
            resumed.run(steps)
        self.assertEqual(attempts, [1, 2, 2])
        self.assertEqual((checkpoint["round"], checkpoint["attempt"], checkpoint["diff"]),
                         (1, 2, "gatefix-removed-sentences.diff"))
        self.assertEqual(resumed.gate_status()["status"], "passed")

    def test_gatefix_round_one_counts_context_and_excludes_references(self):
        cfg, steps = self.prepare_gate_loop()
        proof = "The endpoint caps logarithms. Slack pays search costs.\n\n"
        context = "## Context\n\n"
        references = "\n\n## References\n\n" + "Bibliography words " * 100
        original = proof + context + "The caller supplies a bound. Another estimate provides slack." + references
        cut = proof + context + references
        result = proof + context + "The caller supplies a bound." + references
        (cfg.folder("revise") / "assembled-v13.md").write_text(original)

        def worker(job):
            report = ("FAIL\nFinding G1: BLOCKING\nShorten Context.\n" if job.gate_round == 1
                      else recheck_report(resolved=ROUND_ONE_FINDINGS))
            code = self.gate_loop_worker(job, lambda _: report)
            if job.step == "gatefix":
                job.outputs[-1][0].write_text(result if job.retry else cut)
            return code

        with patch.object(pipeline, "run_codex", side_effect=worker):
            pipeline.Pipeline(cfg).run(steps)
        self.assertEqual(self.calls.count("gatefix-r1"), 2)
        diff = (cfg.folder("gatefix-r1") / "gatefix-removed-sentences.diff").read_text()
        self.assertIn("whole draft excluding references shrank from 18 to 9 words", diff)
        self.assertEqual((cfg.folder("gate-r2") / "example-deep" / "assembled-v14.md").read_text(), result)

    def test_gatefix_retries_proof_shrink_in_a_later_round_and_reuses_the_repair(self):
        cfg, steps = self.prepare_gate_loop()
        proof = "# Proof\n\nThe lower endpoint bounds logarithms. Slack pays for search.\n\n"
        background = "Other prose. " * 5 + "\n"
        original = proof + "## Context\n\nThe caller supplies another estimate. " + background
        cut = original.replace("The lower endpoint bounds logarithms. ", "")
        repaired = proof + "## Context\n\nThe caller supplies an estimate. " + background
        (cfg.folder("revise") / "assembled-v13.md").write_text(original)

        def worker(job):
            report = {
                1: "FAIL\nFinding G1: BLOCKING\nClarify the endpoint.\n",
                2: recheck_report("FAIL", unresolved=ROUND_ONE_FINDINGS).replace(
                    "Draft line 2 still omits the condition.",
                    "Draft sentence: The caller supplies another estimate."
                ),
                3: recheck_report(resolved=ROUND_ONE_FINDINGS),
            }.get(job.gate_round, "PASS\n")
            code = self.gate_loop_worker(job, lambda _: report)
            if job.step == "gatefix" and job.gate_round == 1:
                job.outputs[-1][0].write_text(original)
            if job.step == "gatefix" and job.gate_round == 2:
                job.log.write_text("tokens used: 7\n" if job.retry else "tokens used: 11\n")
                job.outputs[-1][0].write_text(repaired if job.retry else cut)
            return code

        runner = pipeline.Pipeline(cfg)
        with patch.object(pipeline, "run_codex", side_effect=worker):
            runner.run(steps)
            self.assertEqual(self.calls.count("gatefix-r1"), 1)
            self.assertEqual(self.calls.count("gatefix-r2"), 2)
            self.calls.clear()
            runner.run(steps)
        self.assertEqual(self.calls, [])
        folder = cfg.folder("gatefix-r2")
        diff = (folder / "gatefix-removed-sentences.diff").read_text()
        self.assertIn("shrank from 10 to 5 words (limit 25%)", diff)
        self.assertIn("\n-The lower endpoint bounds logarithms.\n", diff)
        self.assertNotIn("Other prose", diff)
        task = (folder / "TASK-retry.md").read_text()
        self.assertIn("Read gatefix-removed-sentences.diff", task)
        self.assertIn("restore the explanations that were cut", task)
        manifest = json.loads((folder / "step-manifest.json").read_text())
        self.assertEqual(manifest["execution"]["tokens"], {"total_tokens": 18})
        self.assertEqual((cfg.folder("gate-r3") / "example-deep" / "assembled-v15.md").read_text(), repaired)

    def test_gatefix_rejects_a_second_cut_and_uses_the_configured_limit(self):
        cfg, steps = self.prepare_gate_loop(max_gatefix_proof_shrink=0.4)
        original = "The endpoint bounds logarithms. Slack pays for search.\n"
        cut = "Slack pays for search.\n"
        previous = cfg.folder("revise") / "assembled-v13.md"
        previous.write_text(original)

        def worker(job):
            report = ("FAIL\nFinding G1: BLOCKING\nClarify the endpoint.\n" if job.gate_round == 1
                      else recheck_report(resolved=ROUND_ONE_FINDINGS))
            code = self.gate_loop_worker(job, lambda _: report)
            if job.step == "gatefix":
                job.outputs[-1][0].write_text(cut)
            return code

        with patch.object(pipeline, "run_codex", side_effect=worker):
            with self.assertRaisesRegex(pipeline.PipelineError, "8 to 4 words .*limit 40%.*after retry"):
                pipeline.Pipeline(cfg).run(steps)
            folder = cfg.folder("gatefix-r1")
            self.assertIn("\n-The endpoint bounds logarithms.\n",
                          (folder / "gatefix-retry-removed-sentences.diff").read_text())
            manifest = json.loads((folder / "step-manifest.json").read_text())
            self.assertEqual(manifest["execution"]["status"], "failed")
            self.assertEqual(previous.read_text(), original)
            self.assertEqual(self.calls.count("gatefix-r1"), 2)
            self.assertNotIn("gate-r2/example-deep", self.calls)
            self.assertNotIn("citefinal", self.calls)
            self.calls.clear()
            relaxed = pipeline.Config(self.data | {"max_gatefix_proof_shrink": 0.5}, self.base)
            pipeline.Pipeline(relaxed).run(steps)
        self.assertEqual(self.calls.count("gatefix-r1"), 1)
        self.assertEqual((cfg.folder("gate-r2") / "example-deep" / "assembled-v14.md").read_text(), cut)

    def test_gate_loop_stops_when_both_models_accept(self):
        cfg, steps = self.prepare_gate_loop()

        def report(job):
            if job.gate_round > 1:
                findings = ("Finding G1: MINOR\nScope: CHANGED\nPolish the wording.\n"
                            if job.model == "example-standard" else "")
                return recheck_report("PASS WITH FIXES" if findings else "PASS",
                                      resolved=(ROUND_ONE_FINDINGS[1],), findings=findings)
            return ("PASS WITH FIXES\nFinding G1: BLOCKING\nExplain the hypothesis.\n"
                    if job.model == "example-standard" else "PASS\n")

        with patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, report)):
            pipeline.Pipeline(cfg).run(steps)
        self.assertEqual((cfg.folder("citefinal") / "assembled-v15.md").read_text(),
                         "Draft 13\n<!-- Fixed in round 1 -->\nCitations checked\n")
        self.assertFalse(cfg.folder("gatefix-r2").exists())
        costs = json.loads((cfg.work / "example-costs.json").read_text())
        self.assertEqual(costs["gate"]["status"], "editorial-incomplete")
        self.assertEqual({job["step"]: (job["verdict"], job["findings"])
                          for job in costs["jobs"] if "verdict" in job}, {
            "gate-r1/example-deep": ("PASS", []),
            "gate-r1/example-standard": ("PASS WITH FIXES", ["BLOCKING"]),
            "gate-r2/example-deep": ("PASS", []),
            "gate-r2/example-standard": ("PASS WITH FIXES", ["MINOR"]),
        })
        log = (cfg.work / "example-pipeline-log.md").read_text()
        self.assertIn("gate-r1: Gate verdict: PASS WITH FIXES (example-deep: PASS, "
                      "example-standard: PASS WITH FIXES [BLOCKING])", log)
        self.assertIn("gate-r2: Gate verdict: PASS WITH FIXES (example-deep: PASS, "
                      "example-standard: PASS WITH FIXES [MINOR])", log)

    def test_converging_gate_stops_on_an_oscillation(self):
        cfg, steps = self.prepare_gate_loop(gate_convergence=True)
        counts = (5, 4, 5, 4)
        runner = pipeline.Pipeline(cfg)

        def report(job):
            count = counts[job.gate_round - 1]
            findings = "".join(f"Finding G{n}: BLOCKING\nScope: CHANGED\nRepair item {n}.\n" for n in range(count))
            return recheck_report("FAIL", resolved=job.gate_previous or (), findings=findings)

        with patch.object(pipeline, "run_codex", side_effect=lambda *a: self.gate_loop_worker(*a, report)):
            with self.assertRaisesRegex(pipeline.RunPaused, "Convergence stopped"):
                runner.run(steps[:-1])
        self.assertEqual(runner.gate_status()["round"], 4)
        self.assertIn("did not decrease", (cfg.work / "ISSUES.md").read_text())

    def test_unformatted_math_error_survives_repeated_bad_gate_replies(self):
        cfg, steps = self.prepare_gate_loop(gate_convergence=True)
        runner = pipeline.Pipeline(cfg)
        runner.run_dir = cfg.work
        runner.continue_editorial = True

        def report(_):
            return "MATH-ERROR, Lemma 2 is false.\n"

        with patch.object(pipeline, "run_codex", side_effect=lambda *a: self.gate_loop_worker(*a, report)):
            runner.run(steps[:-1])
        status = runner.gate_status()
        self.assertEqual(status["verdict"], "FAIL")
        self.assertEqual(status["status"], "reader-incomplete")
        for folder, _ in cfg.job_folders("gate", status["round"]):
            self.assertIn("Lemma 2 is false", (folder / "report.md").read_text())

    def test_unstructured_proof_failure_remains_open_alongside_a_layout_finding(self):
        from operational_issues import record

        cfg, steps = self.prepare_gate_loop(gate_convergence=True)
        draft = cfg.folder("revise") / "assembled-v13.md"
        draft.write_text("# The result\n\n" + "word " * 260 + "\n")
        runner = pipeline.Pipeline(cfg)
        runner.run_dir = cfg.work
        runner.continue_editorial = True
        record(cfg.work, "Prior repair", "Leave the earlier diagnosis in the log.")
        record(cfg.work, "Earlier response", "Preserve this other issue too.")

        def report(_):
            return "FAIL\n\nThe proof is wrong.\n"

        with patch.object(pipeline, "run_codex", side_effect=lambda *a: self.gate_loop_worker(*a, report)):
            with self.assertRaisesRegex(pipeline.PipelineError, "MATH-ERROR|Convergence stopped"):
                runner.run(steps[:-1])
        status = runner.gate_status()
        self.assertEqual(status["verdict"], "FAIL")
        self.assertNotEqual(status["status"], "passed")
        for folder, _ in cfg.job_folders("gate", status["round"]):
            self.assertIn("The proof is wrong.", (folder / "report.md").read_text())
            self.assertIn("paragraph has", (folder / "report.md").read_text())
        issues = (cfg.work / "ISSUES.md").read_text()
        for row in (cfg.work / "editorial-issues.jsonl").read_text().splitlines():
            self.assertIn(json.loads(row)["detail"], issues)

    def test_gate_preserves_unreadable_replies_and_continues_drafting(self):
        for n, prose in enumerate(("there is an error in Lemma 2; the induction is circular", "Lemma 2 is not true")):
            with self.subTest(prose=prose):
                cfg, steps = self.prepare_gate_loop(gate_convergence=True, target=f"unreadable-{n}",
                                                    work_dir=str(self.base / f"unreadable-{n}"))
                runner = pipeline.Pipeline(cfg)
                runner.run_dir, runner.continue_editorial = cfg.work, True
                with patch.object(pipeline, "run_codex", side_effect=lambda *a: self.gate_loop_worker(*a, lambda _: prose)):
                    runner.run(steps, force=set(steps))
                status = runner.gate_status()
                self.assertEqual(status["status"], "reader-incomplete")
                self.assertEqual(set(pipeline.gate_open_findings(status["panel"]).values()), {"UNCLASSIFIED"})
                issues = (cfg.work / "ISSUES.md").read_text()
                self.assertIn("reader reply unreadable; gate not passed", issues)
                self.assertIn(prose, issues)
                self.assertIn("Citations checked", (cfg.folder("citefinal") / "assembled-v14.md").read_text())

    def test_gate_keeps_unlisted_fail_prose_separate_from_editorial_finding(self):
        for n, prose in enumerate(("the bound is false without compactness", "a serious error, circular")):
            with self.subTest(prose=prose):
                cfg, steps = self.prepare_gate_loop(gate_convergence=True, target=f"failed-{n}",
                                                    work_dir=str(self.base / f"failed-{n}"))
                runner = pipeline.Pipeline(cfg)
                runner.run_dir, runner.continue_editorial = cfg.work, True
                findings = f"Finding G1: BLOCKING\nCategory: layout\nSplit the opening paragraph.\n\n{prose}\n"

                def report(job):
                    return recheck_report("FAIL", resolved=job.gate_previous or (), findings=findings)

                with patch.object(pipeline, "run_codex", side_effect=lambda *a: self.gate_loop_worker(*a, report)):
                    with self.assertRaisesRegex(pipeline.RunPaused, "Convergence stopped"):
                        runner.run(steps, force=set(steps))
                status = runner.gate_status()
                self.assertEqual(status["required_counts"], [4, 4, 4])
                panel = status["panel"]
                for assessment in panel.values():
                    self.assertEqual({key.rsplit('/', 1)[-1]: value for key, value in assessment["open_findings"].items()},
                                     {"G1": "BLOCKING", "ReaderObjection": "UNCLASSIFIED"})
                self.assertTrue(all(key.endswith("/G1") for key in pipeline.editorial_gate_findings(panel)))

    def test_gate_pass_with_prose_about_a_closed_gap(self):
        cfg, steps = self.prepare_gate_loop(gate_convergence=True)
        runner = pipeline.Pipeline(cfg)
        runner.run_dir, runner.continue_editorial = cfg.work, True
        report = "PASS\n\nThe gap flagged earlier is now closed.\n"
        with patch.object(pipeline, "run_codex", side_effect=lambda *a: self.gate_loop_worker(*a, lambda _: report)):
            runner.run(steps)
        self.assertEqual(runner.gate_status()["status"], "passed")

    def test_converging_gate_applies_exact_replacement_and_rechecks_it(self):
        cfg, steps = self.prepare_gate_loop(gate_convergence=True)
        runner = pipeline.Pipeline(cfg)

        def report(job):
            if job.gate_round == 1:
                return ("FAIL\nFinding G1: BLOCKING\nDraft sentence: Draft 13\n"
                        "Replacement sentence: The bound holds.\n")
            assert (job.folder / job.inputs[-1][1]).read_text() == "The bound holds.\n"
            return recheck_report("PASS", resolved=job.gate_previous or ())

        with patch.object(pipeline, "run_codex", side_effect=lambda *a: self.gate_loop_worker(*a, report)):
            runner.run(steps[:-1])
        self.assertEqual(runner.gate_status()["status"], "passed")
        self.assertEqual(runner.fixed_assembly(runner.gate_status()).read_text(), "The bound holds.\n")
        self.assertNotIn("gatefix-r1", self.calls)

    def test_gate_rechecks_an_exact_replacement_at_the_convergence_stop(self):
        cfg, steps = self.prepare_gate_loop(gate_convergence=True)
        runner = pipeline.Pipeline(cfg)

        def report(job):
            findings = "Finding G1: BLOCKING\nScope: CHANGED\nThe claim needs a correction.\n"
            if job.gate_round == 3:
                findings += "Draft sentence: Draft 13\nReplacement sentence: The corrected bound holds.\n"
            if job.gate_round == 4:
                draft = (job.folder / job.inputs[-1][1]).read_text()
                self.assertIn("The corrected bound holds.", draft)
                self.assertNotIn("Draft 13", draft)
                return recheck_report("PASS", resolved=job.gate_previous or ())
            return recheck_report("FAIL", resolved=job.gate_previous or (), findings=findings)

        with patch.object(pipeline, "run_codex", side_effect=lambda *a: self.gate_loop_worker(*a, report)):
            runner.run(steps[:-1])
        self.assertEqual(runner.gate_status()["round"], 4)
        self.assertEqual(runner.gate_status()["status"], "passed")
        self.assertNotIn("gatefix-r3", self.calls)

    def test_gate_stages_fresh_verification_facts_and_replaces_stale_file(self):
        cfg, steps = self.prepare_gate_loop()
        expected = ("- Root build: not rebuilt by this pipeline.\n"
                    "- Root axiom check: not run by this pipeline.\n"
                    "- Route axiom check: not run by this pipeline.\n")
        folder = cfg.job_folders("gate", 1)[0][0]
        folder.mkdir(parents=True)
        (folder / "facts.md").write_text("stale status\n")

        def worker(job):
            if job.step == "gate":
                self.assertEqual((job.folder / "facts.md").read_text(), expected)
            return self.gate_loop_worker(job, lambda job: "PASS\n")

        with patch.object(pipeline, "run_codex", side_effect=worker):
            pipeline.Pipeline(cfg).run(steps)
        self.assertEqual((folder / "facts.md").read_text(), expected)

    def test_paper_rejects_changed_gate_verification_status(self):
        runner = pipeline.Pipeline(self.config)
        runner.job("gate", self.config.job_folders("gate", 1)[0][0], gate_round=1)
        self.config.project.mkdir(parents=True, exist_ok=True)
        (self.config.project / "PROVENANCE.md").write_text(
            "Root declaration: Demo.root\nRoot build: failed\n")
        with self.assertRaisesRegex(pipeline.PipelineError, "verification statuses differ"):
            runner.paper_facts()

    def test_gate_loop_reports_max_rounds_and_checks_final_citations(self):
        cfg, steps = self.prepare_gate_loop(max_gate_rounds=1)
        for step, name in (("v7", "digest-v7.md"), ("lit", "lit.md")):
            cfg.folder(step).mkdir(parents=True)
            (cfg.folder(step) / name).write_text("Grading background\n")

        def report(job):
            finding = f"G{job.gate_round}" if job.model == "example-deep" else "G_9"
            header = f"Finding {finding}: BLOCKING\n"
            if job.gate_round == 1:
                return "FAIL\n" + header + "Context lacks a definition.\n"
            return recheck_report("FAIL", resolved=(ROUND_ONE_FINDINGS[0], "r1/example-standard/G_9"),
                                  findings=header + "Scope: CHANGED\nThe added context exceeds its word budget.\n")

        omit_disclosure = True

        def worker(job):
            code = self.gate_loop_worker(job, report)
            if job.step == "paper" and omit_disclosure:
                abstract = job.folder / "abstract.md"
                abstract.write_text(abstract.read_text().split("\n\nThe release gate")[0] + "\n")
            return code

        with (patch.object(pipeline, "run_codex", side_effect=worker),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            with self.assertRaisesRegex(pipeline.PipelineError, r"paper: .*Finding IDs: G2, G_9\."):
                pipeline.Pipeline(cfg).run(steps + ["grade", "paper"])
            self.assertEqual((cfg.folder("grade") / "reader-a/assembled-v15.md").read_text(),
                             "Draft 13\n<!-- Fixed in round 1 -->\nCitations checked\n")
            with self.assertRaisesRegex(pipeline.PipelineError, "abstract.md is missing a required paragraph"):
                pipeline.Pipeline(cfg).run(["paper"], continue_on_gate_fail=True)
            omit_disclosure = False
            pipeline.Pipeline(cfg).run(["paper"], continue_on_gate_fail=True)
        disclosure = "The gate's blocking findings were not resolved. Finding IDs: G2, G_9."
        self.assertIn(disclosure, (cfg.folder("paper") / "facts.md").read_text())
        self.assertIn(disclosure.replace("_", r"\_"),
                      (cfg.folder("paper") / "paper.tex").read_text().replace(r"\textquotesingle ", "'"))
        costs = json.loads((cfg.work / "example-costs.json").read_text())
        self.assertEqual((costs["gate"]["status"], costs["gate"]["round"]), ("max-rounds", 2))
        self.assertIn("Gate loop status: max-rounds after gate-r2 (assembled-v14.md)", self.console.getvalue())
        self.assertEqual((cfg.folder("citefinal") / "previous/assembled-v14.md").read_text(),
                         "Draft 13\n<!-- Fixed in round 1 -->\n")
        self.assertFalse(cfg.folder("gatefix-r2").exists())

    def test_gate_loop_zero_budget_keeps_unclassified_finding_blocking(self):
        cfg, steps = self.prepare_gate_loop(max_gate_rounds=0)

        def report(job):
            return "PASS WITH FIXES\n### 1. Finding G7 (MIINOR).\nExplain the hypothesis.\n"

        with (patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, report)),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            with self.assertRaisesRegex(pipeline.PipelineError, r"paper: .*Finding IDs: G7\."):
                pipeline.Pipeline(cfg).run(steps + ["paper"])
            pipeline.Pipeline(cfg).run(steps + ["paper"], continue_on_gate_fail=True)
        status = json.loads((cfg.work / "example-gate-status.json").read_text())
        self.assertEqual((status["status"], status["round"]), ("max-rounds", 1))
        self.assertEqual(status["panel"]["example-standard"]["findings"], ["UNCLASSIFIED"])
        self.assertIn("Finding IDs: G7.", (cfg.folder("paper") / "paper.tex").read_text())
        self.assertEqual((cfg.folder("citefinal") / "assembled-v14.md").read_text(),
                         "Draft 13\nCitations checked\n")
        self.assertFalse(cfg.folder("gatefix-r1").exists())

    def test_gate_loop_uses_full_review_after_pass_with_fixes_without_findings(self):
        cfg, steps = self.prepare_gate_loop()

        def report(job):
            self.assertTrue(job.task.read_text().startswith("# Release-gate check\n"))
            return "PASS WITH FIXES\nThe draft needs edits.\n" if job.gate_round == 1 else "PASS\n"

        with patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, report)):
            pipeline.Pipeline(cfg).run(steps)
        self.assertEqual((cfg.folder("citefinal") / "assembled-v15.md").read_text(),
                         "Draft 13\n<!-- Fixed in round 1 -->\nCitations checked\n")
        log = (cfg.work / "example-pipeline-log.md").read_text()
        self.assertIn("PASS WITH FIXES [BLOCKING: no parseable findings]", log)
        self.assertIn("Gate loop status: passed after gate-r2", log)

    def test_gate_loop_rechecks_math_fix_even_with_override(self):
        cfg, steps = self.prepare_gate_loop()
        original = "The parent is squarefree and monic."
        correction = "The parent is squarefree and monic and belongs to Z[X]."
        report = f"FAIL\nFinding G1: MATH-FIX\nCorrected text: {correction}\n"
        draft = cfg.folder("revise") / "assembled-v13.md"
        draft.write_text(f"Draft 13\n\n## Context\n\n{original}\n")
        corrected = draft.read_text().replace(original, correction)
        edit_log = "Finding G1: applied\nEdited old lines: 5\n"

        def worker(job):
            code = self.gate_loop_worker(
                job,
                lambda _: report if job.gate_round == 1 else recheck_report(resolved=ROUND_ONE_FINDINGS),
            )
            if job.step == "gatefix":
                job.outputs[-1][0].write_text(corrected)
                (job.folder / "gatefix-log.md").write_text(edit_log)
            if job.step == "gate" and job.gate_round == 2:
                self.assertEqual((job.folder / "assembled-v14.md").read_text(), corrected)
                self.assertEqual((job.folder / "previous-gate/example-deep/report.md").read_text(), report)
                self.assertEqual((job.folder / "previous-gate/example-standard/report.md").read_text(), report)
                self.assertEqual((job.folder / "gatefix-log.md").read_text(), edit_log)
                self.assertEqual((job.folder / "gate-recheck.diff").read_text(),
                                 "--- assembled-v13.md\n+++ assembled-v14.md\n@@ -2,4 +2,4 @@\n"
                                 f" \n ## Context\n \n-{original}\n+{correction}\n")
                task = job.task.read_text()
                self.assertTrue(task.startswith("# Release-gate recheck\n"))
                for name in ("previous-gate/example-deep/report.md", "previous-gate/example-standard/report.md",
                             "gatefix-log.md", "gate-recheck.diff", "assembled-v14.md", str(cfg.archive)):
                    self.assertIn(name, task)
            return code

        with patch.object(pipeline, "run_codex", side_effect=worker):
            pipeline.Pipeline(cfg).run(steps, continue_on_gate_fail=True)
        self.assertIn("Gate loop status: passed after gate-r2 (assembled-v14.md)", self.console.getvalue())
        self.assertEqual((cfg.folder("citefinal") / "assembled-v15.md").read_text(), corrected + "Citations checked\n")

    def test_gate_recheck_defers_new_presentation_findings_on_unchanged_text(self):
        cfg, steps = self.prepare_gate_loop(max_gate_rounds=1)

        def report(job):
            if job.gate_round == 1:
                self.assertTrue(job.task.read_text().startswith("# Release-gate check\n"))
                return "FAIL\nFinding G1: BLOCKING\nExplain the endpoint.\n"
            report = recheck_report(resolved=ROUND_ONE_FINDINGS,
                                    findings="Finding G2: BLOCKING\n\n**sCoPe: unCHANGED.**\n"
                                             "Line 1 could use a more specific heading.\n")
            return report.replace("Draft line 2 now states the condition.", 'Line 2: "The endpoint is positive."')

        with (patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, report)),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            runner = pipeline.Pipeline(cfg)
            runner.run(steps)
            runner.run(["paper"])
        status = runner.gate_status()
        self.assertEqual((status["status"], status["round"], status["verdict"]), ("passed", 2, "PASS"))
        self.assertEqual(status["panel"]["example-standard"]["deferred"], [
            {"id": "G2", "model": "example-standard", "severity": "BLOCKING", "line": "Finding G2: BLOCKING"},
        ])
        log = (cfg.work / "example-pipeline-log.md").read_text()
        self.assertIn("gate-r2/example-standard: deferred G2: Finding G2: BLOCKING", log)
        self.assertIn("gate-r2/example-standard resolutions", log)
        self.assertIn('| r1/example-deep/G1 | RESOLVED | Line 2: "The endpoint is positive." |', log)

    def test_gate_recheck_requires_a_resolution_from_each_referee_for_every_prior_finding(self):
        cfg, steps = self.prepare_gate_loop(max_gate_rounds=2)

        def report(job):
            if job.gate_round == 1:
                return "FAIL\nFinding G1: BLOCKING\nExplain the endpoint.\n"
            if job.gate_round == 2:
                return recheck_report(resolved=ROUND_ONE_FINDINGS[:1]) + (
                    "| r1/example-standard/G1 | RESOLVED | Missing closing pipe\n"
                )
            self.assertIn("`r1/example-standard/G1`", job.task.read_text())
            self.assertIn("Explain the endpoint.",
                          (job.folder / "original-gate/r1/example-standard/report.md").read_text())
            return recheck_report(resolved=ROUND_ONE_FINDINGS[1:])

        with patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, report)):
            runner = pipeline.Pipeline(cfg)
            runner.run(steps)
        self.assertEqual((runner.gate_status()["status"], runner.gate_status()["round"]), ("passed", 3))
        log = (cfg.work / "example-pipeline-log.md").read_text()
        self.assertIn("gate-r2/example-standard: WARNING: missing resolution for r1/example-standard/G1", log)
        self.assertIn("| r1/example-standard/G1 | NOT RESOLVED | no row |", log)

    def test_gate_recheck_keeps_the_worse_duplicate_and_logs_unexpected_rows(self):
        cfg, steps = self.prepare_gate_loop(max_gate_rounds=1)

        def report(job):
            if job.gate_round == 1:
                return "FAIL\nFinding G1: BLOCKING\nExplain the endpoint.\n"
            duplicate = (
                "| R1/EXAMPLE-DEEP/g1 | resolved | Has an endpoint. |\n",
                "| r1/example-deep/G1 | Not Resolved | Endpoint is still undefined. |\n",
            )
            if job.model == "example-deep":
                duplicate = duplicate[::-1]
            return (recheck_report(resolved=ROUND_ONE_FINDINGS[1:]).replace("RESOLVED", "resolved")
                    + "".join(duplicate) + "| r1/other/G9 | NOT RESOLVED | Unknown issue. |\n")

        with patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, report)):
            runner = pipeline.Pipeline(cfg)
            runner.run(steps)
        status = runner.gate_status()
        self.assertEqual((status["status"], status["verdict"]), ("max-rounds", "FAIL"))
        for model, assessment in status["panel"].items():
            self.assertEqual(assessment["resolutions"], {
                "r1/example-deep/G1": {"status": "NOT RESOLVED", "evidence": "Endpoint is still undefined."},
                "r1/example-standard/G1": {"status": "RESOLVED", "evidence": "Draft line 2 now states the condition."},
            })
            self.assertEqual(assessment["blocking_ids"], ["r1/example-deep/G1"])
            log = (cfg.work / "example-pipeline-log.md").read_text()
            self.assertIn(f"gate-r2/{model}: WARNING: unexpected resolution for r1/other/G9", log)
            self.assertIn(f"gate-r2/{model}: WARNING: duplicate resolution for r1/example-deep/G1", log)

    def test_gate_panels_recheck_without_a_readable_manifest(self):
        cfg, _ = self.prepare_gate_loop()
        for round_number in (1, 2):
            for folder, model in cfg.job_folders("gate", round_number):
                folder.mkdir(parents=True)
                report = ("FAIL\nFinding G1: BLOCKING\nExplain the endpoint.\n" if round_number == 1 else
                          recheck_report(resolved=ROUND_ONE_FINDINGS[1:], unresolved=ROUND_ONE_FINDINGS[:1]))
                (folder / "report.md").write_text(report)
                if round_number == 2 and model == "example-standard":
                    (folder / "step-manifest.json").write_text("{corrupt")
        runner = pipeline.Pipeline(cfg)
        for assessment in runner.gate_assessments(2).values():
            self.assertEqual(assessment["verdict"], "FAIL")
            self.assertEqual(assessment["open_findings"], {"r1/example-deep/G1": "BLOCKING"})
        (cfg.folder("gate-r2") / "example-standard/step-manifest.json").write_text('{"inputs": {}}')
        with self.assertRaisesRegex(pipeline.PipelineError, "gate mode disagrees"):
            runner.gate_assessments(2)

    def test_gate_loop_uses_full_review_after_an_unstructured_fail(self):
        cfg, steps = self.prepare_gate_loop(max_gate_rounds=2)

        def report(job):
            task = job.task.read_text()
            citation_check = cfg.folder("citecheck") / "citation-check.md"
            self.assertEqual((job.folder / "citation-check.md").read_bytes(), citation_check.read_bytes())
            if job.gate_round == 1:
                return "FAIL\nFinding G1: BLOCKING\nExplain the endpoint.\n"
            if job.gate_round == 2:
                self.assertTrue(task.startswith("# Release-gate recheck\n"))
                return recheck_report("FAIL", resolved=ROUND_ONE_FINDINGS, findings=(
                    "Finding G2: MINOR\nScope: CHANGED\nTidy the heading.\n\n"
                    "The proof misses the zero case.\n"
                ))
            self.assertTrue(task.startswith("# Release-gate check\n"))
            self.assertFalse((job.folder / "gate-recheck.diff").exists())
            return "PASS\n"

        with patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, report)):
            runner = pipeline.Pipeline(cfg)
            runner.run(steps)
        self.assertEqual((runner.gate_status()["status"], runner.gate_status()["round"]), ("passed", 3))
        assessment = runner.gate_assessments(2)["example-standard"]
        self.assertEqual((assessment["verdict"], assessment["findings"]), ("FAIL", ["MINOR", "UNCLASSIFIED"]))

    def test_gatefix_prompt_adds_resolution_instructions_only_for_rechecks(self):
        instructions = "Treat each NOT RESOLVED row in a gate report as an actionable finding"
        for full_review in (False, True):
            with self.subTest(full_review=full_review):
                cfg, steps = self.prepare_gate_loop(max_gate_rounds=2, full_review_every_round=full_review,
                                                    target=f"prompt-{full_review}")

                def report(job):
                    if job.gate_round == 2 and not full_review:
                        return recheck_report("FAIL", unresolved=ROUND_ONE_FINDINGS)
                    if job.gate_round == 3:
                        return recheck_report(resolved=ROUND_ONE_FINDINGS) if not full_review else "PASS\n"
                    return "FAIL\nFinding G1: BLOCKING\nExplain the endpoint.\n"

                with patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, report)):
                    pipeline.Pipeline(cfg).run(steps)
                first_task = (cfg.folder("gatefix-r1") / "TASK.md").read_text()
                second_task = (cfg.folder("gatefix-r2") / "TASK.md").read_text()
                self.assertNotIn(instructions, first_task)
                if full_review:
                    self.assertNotIn(instructions, second_task)
                else:
                    self.assertIn(instructions, second_task)
                    self.assertIn("`r1/example-deep/G1`", second_task)

    def test_full_review_every_round_keeps_the_full_prompt_and_presentation_findings(self):
        cfg, steps = self.prepare_gate_loop(max_gate_rounds=1, full_review_every_round=True)

        def report(job):
            self.assertTrue(job.task.read_text().startswith("# Release-gate check\n"))
            self.assertFalse((job.folder / "gate-recheck.diff").exists())
            if job.gate_round == 1:
                return "FAIL\nFinding G1: BLOCKING\nExplain the endpoint.\n"
            return "FAIL\nFinding G2: BLOCKING\nScope: UNCHANGED\nLine 1 needs a more specific heading.\n"

        with patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, report)):
            runner = pipeline.Pipeline(cfg)
            runner.run(steps)
            with self.assertRaisesRegex(pipeline.PipelineError, r"paper: .*Finding IDs: G2\."):
                runner.run(["paper"])
        status = runner.gate_status()
        self.assertEqual((status["status"], status["round"], status["verdict"]), ("max-rounds", 2, "FAIL"))

    def test_gate_loop_blocks_paper_when_math_fix_survives_fix_budget(self):
        cfg, steps = self.prepare_gate_loop(max_gate_rounds=1)

        def report(job):
            if job.gate_round == 1:
                return ("PASS WITH FIXES\nFinding G1: MATH FIX\n"
                        "Corrected text: The parent belongs to Z[X].\n")
            return recheck_report("FAIL", resolved=ROUND_ONE_FINDINGS,
                                  findings="Finding G2: MATH-FIX\nScope: UNCHANGED\n"
                                           "Corrected text: The discriminant is nonzero.\n")

        with patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, report)):
            with self.assertRaisesRegex(pipeline.PipelineError, r"paper: .*Finding IDs: G2\."):
                pipeline.Pipeline(cfg).run(steps + ["paper"])
            with self.assertRaisesRegex(pipeline.PipelineError, r"paper: .*Finding IDs: G2\."):
                pipeline.Pipeline(cfg).run(["paper"])
        status = json.loads((cfg.work / "example-gate-status.json").read_text())
        self.assertEqual((status["status"], status["round"], status["fix_round"]), ("max-rounds", 2, 1))
        self.assertEqual((cfg.folder("citefinal") / "assembled-v15.md").read_text(),
                         "Draft 13\n<!-- Fixed in round 1 -->\nCitations checked\n")

    def test_gate_loop_accepts_negated_summary_and_logs_unlabelled_mention(self):
        cfg, steps = self.prepare_gate_loop()
        report = "PASS\nI found no `MATH-ERROR` in the root.\nThe appendix has a MATH-ERROR.\n"
        with patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, lambda _: report)):
            pipeline.Pipeline(cfg).run(steps)
        log = (cfg.work / "example-pipeline-log.md").read_text()
        self.assertIn("WARNING: unlabelled MATH-ERROR mention at line 3: The appendix has a MATH-ERROR.", log)
        self.assertNotIn("mention at line 2", log)
        self.assertEqual((cfg.folder("citefinal") / "assembled-v14.md").read_text(), "Draft 13\nCitations checked\n")

    def test_gate_loop_stops_on_math_error_even_with_override(self):
        cfg, steps = self.prepare_gate_loop()

        def report(job):
            if job.model == "example-deep":
                return "PASS\n"
            return "PASS\nFinding G1: MATH-ERROR\nThe conclusion drops a quantifier.\n"

        with patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, report)):
            with self.assertRaisesRegex(pipeline.PipelineError, "gate-r1: MATH-ERROR reported by example-standard"):
                pipeline.Pipeline(cfg).run(steps, continue_on_gate_fail=True)
            with self.assertRaisesRegex(pipeline.PipelineError, "Gate MATH-ERROR"):
                pipeline.Pipeline(cfg).run(["citefinal"], continue_on_gate_fail=True)
        costs = json.loads((cfg.work / "example-costs.json").read_text())
        self.assertEqual(costs["gate"]["status"], "math-error")
        self.assertFalse(cfg.folder("gatefix-r1").exists())
        self.assertFalse(cfg.folder("citefinal").exists())

    def test_gate_loop_resume_skips_finished_rounds(self):
        cfg, steps = self.prepare_gate_loop()
        interrupted = True

        def report(job):
            if job.gate_round == 1:
                return "FAIL\nFinding G1: BLOCKING\nContext is too long.\n"
            if interrupted and job.model == "example-standard":
                raise RuntimeError("Interrupted during the second gate")
            return recheck_report(resolved=ROUND_ONE_FINDINGS)

        with patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, report)):
            with self.assertRaisesRegex(RuntimeError, "Interrupted during the second gate"):
                pipeline.Pipeline(cfg).run(steps)
            completed = [cfg.folder("gate-r1") / f"{model}/step-manifest.json" for model in cfg.models.panels["gate"]]
            completed.append(cfg.folder("gatefix-r1") / "step-manifest.json")
            completed.append(cfg.folder("gate-r2") / "example-deep/step-manifest.json")
            recorded = [path.read_bytes() for path in completed]
            interrupted = False
            pipeline.Pipeline(cfg).run(steps)
        self.assertEqual([path.read_bytes() for path in completed], recorded)
        self.assertEqual((cfg.folder("citefinal") / "assembled-v15.md").read_text(),
                         "Draft 13\n<!-- Fixed in round 1 -->\nCitations checked\n")

    def test_gate_rerun_marks_later_rounds_stale(self):
        cfg, steps = self.prepare_gate_loop()
        updated = False

        def report(job):
            if updated:
                return "PASS\n"
            if job.gate_round == 1:
                return "FAIL\nFinding G1: BLOCKING\nContext is too long.\n"
            if job.gate_round == 2:
                return recheck_report("FAIL", unresolved=ROUND_ONE_FINDINGS)
            return recheck_report(resolved=ROUND_ONE_FINDINGS)

        with patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, report)):
            pipeline.Pipeline(cfg).run(steps)
            updated = True
            (cfg.planner / "units4.json").write_text('{"updated": true}')
            pipeline.Pipeline(cfg).run(["gate"])
        later_jobs = [cfg.folder(f"gate-r{number}") / model
                      for number in (2, 3) for model in cfg.models.panels["gate"]]
        later_jobs.append(cfg.folder("gatefix-r2"))
        for folder in later_jobs:
            self.assertTrue((folder / ".incomplete").is_file(), folder)
        self.assertEqual(pipeline.Pipeline(cfg).assembly("paper").read_text(), "Draft 13\n")

    def test_interrupted_gate_restart_preserves_status_and_refuses_partial_release(self):
        cfg, steps = self.prepare_gate_loop()

        def report(job):
            return ("FAIL\nFinding G1: BLOCKING\nExplain the field.\n" if job.gate_round == 1
                    else recheck_report(resolved=ROUND_ONE_FINDINGS))

        runner = pipeline.Pipeline(cfg)
        path = cfg.work / "example-gate-status.json"
        with (patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, report)),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            runner.run(steps[:-1])
            previous = json.loads(path.read_text())
            self.assertEqual((previous["fix_round"], previous["assembly"], previous["verdict"]),
                             (1, "assembled-v14.md", "PASS"))
            with patch.object(runner, "run_jobs", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    runner.run(["gate", "gatefix"])
            state = json.loads(path.read_text())
            self.assertEqual(state["status"], "running")
            self.assertEqual(state["previous"], previous)
            self.assertEqual(json.loads((cfg.work / "example-costs.json").read_text())["gate"], state)
            for step in ("citefinal", "paper"):
                with self.subTest(step=step), self.assertRaisesRegex(pipeline.PipelineError, "resume the gate loop"):
                    pipeline.Pipeline(cfg).run([step], continue_on_gate_fail=True)
            runner.run(steps)
        self.assertEqual(json.loads(path.read_text()), previous)
        self.assertEqual((cfg.folder("citefinal") / "assembled-v15.md").read_text(),
                         "Draft 13\n<!-- Fixed in round 1 -->\nCitations checked\n")

    def test_gate_requires_every_configured_model_report(self):
        cfg, _ = self.prepare_gate_loop()
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            pipeline.Pipeline(cfg).run(["gate"])
            panel = cfg.folder("gate-r1")
            (panel / "example-standard/report.md").unlink()
            with self.assertRaisesRegex(pipeline.PipelineError, "missing or incomplete gate report for example-standard"):
                pipeline.Pipeline(cfg).run(["citefinal"])
            (panel / "example-deep/.incomplete").touch()
            with self.assertRaisesRegex(pipeline.PipelineError, "missing or incomplete gate report for example-deep"):
                pipeline.Pipeline(cfg).run(["gatefix"])
            pipeline.Pipeline(cfg).run(["gate", "citefinal"])
        self.assertEqual((cfg.folder("citefinal") / "assembled-v14.md").read_text(), "Draft 13\n")

    def test_gate_loop_chains_numbered_versions(self):
        cfg, steps = self.prepare_gate_loop()

        def report(job):
            if job.gate_round == 1:
                return "FAIL\nFinding G1: BLOCKING\nExplain the field.\n"
            if job.gate_round == 2:
                if job.model == "example-standard":
                    return recheck_report(resolved=ROUND_ONE_FINDINGS[1:], unresolved=ROUND_ONE_FINDINGS[:1])
                return recheck_report(resolved=ROUND_ONE_FINDINGS)
            return recheck_report(resolved=ROUND_ONE_FINDINGS[:1])

        with patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, report)):
            pipeline.Pipeline(cfg).run(steps)
        for folder, name, contents in (
            ("gatefix-r1", "previous/assembled-v13.md", "Draft 13\n"),
            ("gate-r2/example-standard", "assembled-v14.md", "Draft 13\n<!-- Fixed in round 1 -->\n"),
            ("gatefix-r2", "previous/assembled-v14.md", "Draft 13\n<!-- Fixed in round 1 -->\n"),
            ("gate-r3/example-standard", "assembled-v15.md", "Draft 13\n<!-- Fixed in round 1 -->\n<!-- Fixed in round 2 -->\n"),
            ("citefinal", "assembled-v16.md", "Draft 13\n<!-- Fixed in round 1 -->\n<!-- Fixed in round 2 -->\nCitations checked\n"),
        ):
            self.assertEqual((cfg.folder(folder) / name).read_text(), contents)
        self.assertEqual((cfg.folder("gate-r3") / "example-standard/gate-recheck.diff").read_text(),
                         "--- assembled-v14.md\n+++ assembled-v15.md\n@@ -1,2 +1,3 @@\n"
                         " Draft 13\n <!-- Fixed in round 1 -->\n+<!-- Fixed in round 2 -->\n")
        shorter = pipeline.Config(self.data | {"max_gate_rounds": 1}, self.base)
        with patch.object(pipeline, "run_codex", side_effect=lambda *args: self.gate_loop_worker(*args, report)):
            runner = pipeline.Pipeline(shorter)
            runner.run(steps)
            with self.assertRaisesRegex(pipeline.PipelineError, r"paper: .*Finding IDs: r1/example-deep/G1\."):
                runner.run(["paper"])
        self.assertEqual(runner.gate_status()["status"], "max-rounds")
        self.assertEqual((cfg.folder("citefinal") / "assembled-v15.md").read_text(),
                         "Draft 13\n<!-- Fixed in round 1 -->\nCitations checked\n")

    def test_gate_requires_verdict_before_report_body(self):
        with self.assertRaisesRegex(pipeline.PipelineError, "gate report must start"):
            pipeline.gate_verdict("After reviewing this draft:\nPASS\n")
        self.assertEqual(pipeline.gate_verdict("\nPASS\nA separate citation could FAIL.\n"), "PASS")

    def test_gate_accepts_formatted_verdicts(self):
        for line, expected in (("Verdict: PASS", "PASS"),
                               ("**PASS WITH FIXES.**", "PASS WITH FIXES"),
                               ("**Verdict:** PASS", "PASS"),
                               ("Verdict: PASS.", "PASS"),
                               ("verdict: pass with fixes", "PASS WITH FIXES")):
            with self.subTest(line=line):
                self.assertEqual(pipeline.gate_verdict(f"\n  \n{line}\nDetails\n"), expected)
        for line in ('__Verdict__: "PASS" would be premature.', "PASSING is possible.",
                     "FAIL - incomplete proof", "Verdict: PASS WITH FIXES if revised"):
            with self.subTest(line=line), self.assertRaisesRegex(pipeline.PipelineError, "gate report must start"):
                pipeline.gate_assessment(f"{line}\nPASS\n")

    def test_gate_disambiguates_duplicate_ids_and_keeps_carried_references(self):
        report = ("FAIL\nFinding G1: BLOCKING\nFinding G1: MATH-FIX\n"
                  "Finding G1-2: BLOCKING\nFinding G1: UNCLASSIFIED\n")
        assessment = pipeline.gate_assessment(report, round_number=2, model="referee",
                                              previous={"r1/referee/G1": "BLOCKING"})
        self.assertEqual(assessment["open_findings"], {
            "r2/referee/G1": "BLOCKING", "r2/referee/G1-3": "MATH-FIX",
            "r2/referee/G1-2": "BLOCKING", "r2/referee/G1-4": "UNCLASSIFIED",
            "r1/referee/G1": "BLOCKING",
        })
        self.assertEqual(assessment["blocking_ids"], ["G1", "G1-3", "G1-2", "G1-4", "r1/referee/G1"])

    def test_gate_recheck_ignores_fenced_rows_and_keeps_the_model_fail(self):
        reference = "r1/referee/G1"
        row = f"| {reference} | RESOLVED | Draft line 2 states the condition. |\n"
        report = "FAIL\n\n~~~md\n" + row + "~~~\n\nFinding G2: BLOCKING\nScope: UNCHANGED\n"
        for live_row, resolution in (("", {"status": "NOT RESOLVED", "evidence": "no row"}),
                                     (row, {"status": "RESOLVED", "evidence": "Draft line 2 states the condition."})):
            with self.subTest(live_row=live_row):
                assessment = pipeline.gate_assessment(report + live_row, round_number=2, model="referee",
                                                      previous={reference: "BLOCKING"})
                self.assertEqual(assessment["resolutions"], {reference: resolution})
                self.assertEqual(assessment["verdict"], "FAIL")
                self.assertEqual(assessment["findings"], [] if live_row else ["BLOCKING"])

    def test_gate_recheck_counts_mathematics_on_unchanged_text(self):
        for severity in ("MATH-ERROR", "MATH-FIX"):
            with self.subTest(severity=severity):
                report = f"PASS\nFinding G1: {severity}\n\n**Scope:** **unchanged**\n"
                assessment = pipeline.gate_assessment(report, previous={}, round_number=2, model="referee")
                self.assertEqual(assessment["verdict"], "FAIL")
                self.assertEqual(assessment["open_findings"], {"r2/referee/G1": severity})

    def test_gate_accepts_formatted_findings_and_ignores_quoted_draft_text(self):
        report = (
            "### Pass With Fixes.\n"
            "### Finding G1: **minor.**\nRephrase this.\n"
            "> 2) Finding G2 - (MINOR)!\n"
            "- ‘Finding G3 (minor).’\n"
            "- > MATH-ERROR is used as an example.\n"
            'The draft says "a math_error warning" on line 12.\n'
            'Draft quotation: “the wording\nMATH ERROR is confusing.”\n'
        )
        self.assertEqual(pipeline.gate_assessment(report), {
            "verdict": "PASS WITH FIXES", "findings": ["MINOR", "MINOR", "MINOR"], "blocking_ids": [],
        })

    def test_gate_severity_requires_a_complete_label(self):
        report = "PASS WITH FIXES\nFinding G1: **MINOR** would be premature.\n"
        self.assertEqual(pipeline.gate_assessment(report)["findings"], ["UNCLASSIFIED"])

    def test_gate_classifies_formatted_math_errors_and_warns_about_other_mentions(self):
        for line in ("### Finding G1: MATH-ERROR:", "> Finding G1: MATH ERROR",
                     "1. Finding G1 - Math_Error.", "Finding G1 (MATH-ERROR)"):
            with self.subTest(line=line):
                self.assertEqual(pipeline.gate_assessment(f"FAIL\n{line}\n"), {
                    "verdict": "FAIL", "findings": ["MATH-ERROR"], "blocking_ids": ["G1"],
                })
        report = 'PASS\nThe draft says "obviously." The proof has a `MATH_ERROR`.\n'
        self.assertEqual(pipeline.gate_assessment(report), {"verdict": "PASS", "findings": [], "blocking_ids": [],
            "warnings": ['line 2: The draft says "obviously." The proof has a `MATH_ERROR`.']})
        with self.assertRaises(pipeline.PipelineError):
            pipeline.gate_assessment("MATH-ERROR: invalid inequality\n")
        self.assertEqual(pipeline.gate_assessment("PASS\nNo issue; a MATH-ERROR remains.\n")["warnings"],
                         ["line 2: No issue; a MATH-ERROR remains."])

    def test_gate_classifies_math_fix_headers_and_warns_on_unlabelled_math_errors(self):
        for separator in ("-", " ", "_"):
            with self.subTest(separator=separator):
                fix = f"Math{separator}Fix"
                error = f"Math{separator}Error"
                self.assertEqual(pipeline.gate_assessment(f"PASS\n### Finding G7 ({fix})\n"), {
                    "verdict": "PASS", "findings": ["MATH-FIX"], "blocking_ids": ["G7"],
                })
                self.assertEqual(pipeline.gate_assessment(f"PASS\nA `{fix}` was applied.\n"), {
                    "verdict": "PASS", "findings": [], "blocking_ids": [],
                })
                self.assertEqual(pipeline.gate_assessment(f"PASS\nThe proof has a `{error}`.\n"), {
                    "verdict": "PASS", "findings": [], "blocking_ids": [],
                    "warnings": [f"line 2: The proof has a `{error}`."],
                })

    def test_unlogged_edits_accepts_formatted_log_lines(self):
        old_lines = ["Old first line", "Old second line", "Old third line"]
        new_lines = ["New first line", "New second line", "New third line"]
        for log in ("  `Edited old lines: 1-2`  ", "  **Edited old lines: 1-2**  "):
            with self.subTest(log=log):
                self.assertEqual(pipeline.unlogged_edits(old_lines, new_lines, log), [3])

    def test_gatefix_warns_for_unlogged_changes_and_accepts_logged_ranges(self):
        cfg = self.config
        cfg.planner.mkdir(parents=True)
        (cfg.planner / "units4.json").write_text("{}")
        revised = cfg.folder("revise")
        revised.mkdir(parents=True)
        assembly = revised / "assembled-v4.md"
        assembly.write_text("Intro\nRepeat\nRepeat\nCitation\nBad line\nKeep this\nLast line\n")
        released = "Title\nLast line\nIntro\nRepeat\nFixed citation\nUnexpected rewrite\n"
        checks = ["citecheck", "audit2", "gate"]

        def edit(job):
            code = self.fake_runner(job)
            if job.step == "gatefix":
                (job.folder / "assembled-v5.md").write_text(released)
                (job.folder / "gatefix-log.md").write_text(edited_lines)
            return code

        with patch.object(pipeline, "run_codex", side_effect=edit):
            runner = pipeline.Pipeline(cfg)
            edited_lines = "Edited old lines: none\nEdited old lines: 3-4\nFinding near line 5.\n"
            runner.run(checks)
            runner.run(["gatefix"])
            self.assertIn("gatefix-r1: ok (exit 0) | WARNING: unlogged changes to assembled-v4.md lines 5, 6",
                          self.console.getvalue())
            self.assertIn("WARNING: unlogged changes", (cfg.work / "example-pipeline-log.md").read_text())
            self.console.seek(0)
            self.console.truncate()
            edited_lines = "Edited old lines: 2, 4-6\n"
            runner.run(["gatefix"], force=["gatefix"])
        self.assertIn("gatefix-r1: ok (exit 0)", self.console.getvalue())
        self.assertNotIn("WARNING", self.console.getvalue())
        self.assertEqual((cfg.folder("gatefix-r1") / "assembled-v5.md").read_text(), released)

    def test_q59_ledger_counts_all_rows_across_vertical_tabs(self):
        fixture = Path(__file__).resolve().parent / "fixtures" / "citations-final.md"
        ledger = self.base / "citations-final.md"
        ledger.write_bytes(fixture.read_bytes())
        assembly = self.base / "assembly.md"
        assembly.write_text("# Enclosing the layer in a cyclotomic field\n# Cancelling the index in the discriminant tower\n# Absorbing the constant and variable terms\n# Bibliography\n")
        pipeline.check_final_citations(ledger, assembly, [], "")
        ledger.write_bytes(fixture.read_bytes().replace(b"Confirmed: 5", b"Confirmed: 3"))
        with self.assertRaisesRegex(pipeline.PipelineError, "Confirmed count must match"):
            pipeline.check_final_citations(ledger, assembly, [], "")

    def test_contract_card_preambles_match_every_step_and_preserve_upstream_aims(self):
        text = (pipeline.HERE / "ALGORITHM.md").read_text()
        data = self.data | {"steps": list(pipeline.ORDER)}
        off = pipeline.Pipeline(pipeline.Config(data, self.base))
        on = pipeline.Pipeline(pipeline.Config(data | {"contract_cards": True}, self.base))
        cards = parse_cards(pipeline.select_dagger_policy(text, on.config.layout_limits))
        for step in pipeline.ORDER:
            if step == "credits":
                continue
            modes = (1, 2) if step in pipeline.GATE_STEPS else (None,)
            for round_number in modes:
                with self.subTest(step=step, round_number=round_number):
                    old, *_ = off.jobs(step, planning=True, gate_round=round_number)
                    new, *_ = on.jobs(step, planning=True, gate_round=round_number)
                    self.assertNotIn("## Contract card", old.prompt)
                    if step in {"audit", "audit2", "review", "gate", "citecheck", "citefinal-recheck",
                                "grade", "grade-keys", "papercheck"}:
                        self.assertEqual(new.prompt.encode("utf-8"), old.prompt.encode("utf-8"))
                        continue
                    self.assertTrue(new.prompt.startswith("## Contract card\n"))
                    self.assertTrue(new.prompt.endswith(old.prompt))
                    preamble = new.prompt.removesuffix(old.prompt)
                    card = cards[step]
                    for label, field in (("Guarantees", "ensures"), ("Aims", "aims"), ("Judged by", "judged_by")):
                        self.assertIn(f"{label}: {card[field]}\n", preamble)
                    if step in {"gatefix", "revise", "citefinal"}:
                        for upstream in ("writer", "why", "strategy"):
                            self.assertIn(f"- {upstream}: {cards[upstream]['aims']}\n", preamble)
                    else:
                        self.assertNotIn("Upstream aims to preserve:", preamble)

    def test_contract_preamble_reads_an_edited_card(self):
        original = (pipeline.HERE / "ALGORITHM.md").read_text()
        writer_aims = parse_cards(original)["writer"]["aims"]
        aim = "Explain the two endpoint cases before giving the bound."
        (self.base / "ALGORITHM.md").write_text(original.replace(writer_aims, aim, 1))
        (self.base / "tasks").symlink_to(pipeline.TASKS, target_is_directory=True)
        cfg = pipeline.Config(self.data | {"contract_cards": True}, self.base)
        with patch.object(pipeline, "HERE", self.base), patch.object(pipeline, "TASKS", self.base / "tasks"):
            runner = pipeline.Pipeline(cfg)
            writer, = runner.jobs("writer", planning=True)
            citefinal, = runner.jobs("citefinal", planning=True)
        self.assertIn(f"\nAims: {aim}\n", writer.prompt)
        self.assertIn(f"\n- writer: {aim}\n", citefinal.prompt)
        self.assertNotIn(writer_aims, citefinal.prompt)

    def test_contract_card_flag_changes_fingerprint_and_is_reported_in_costs(self):
        cfg = self.config
        config_path = self.base / "target.toml"
        values = {name: self.data[name] for name in (
            "target", "root", "module", "archive_source", "tool_dir", "work_dir", "models_file",
        )}
        config_path.write_text("\n".join(f"{name} = {json.dumps(value)}" for name, value in values.items())
                               + '\nsteps = ["build-and-plan"]\ncontract_cards = true\n')
        runner = pipeline.Pipeline(cfg)
        job, = runner.jobs("build-and-plan")
        self.assertNotEqual(runner.fingerprint(job)["fingerprint"],
                            runner.fingerprint(replace(job, contract_cards=True))["fingerprint"])

        cli = ["--config", str(config_path)]
        manifest = cfg.folder("build-and-plan") / "step-manifest.json"
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            self.assertEqual(pipeline.main(cli + ["--no-contract-cards"]), 0)
            disabled = json.loads(manifest.read_text())
            self.assertIs(disabled["contract_cards"], False)
            self.assertNotIn("## Contract card", (manifest.parent / "TASK.md").read_text())
            self.assertEqual(pipeline.main(cli), 0)
            enabled = json.loads(manifest.read_text())
            self.assertIs(enabled["contract_cards"], True)
            self.assertNotEqual(enabled["fingerprint"], disabled["fingerprint"])
            self.assertIn("## Contract card", (manifest.parent / "TASK.md").read_text())
            self.assertEqual(pipeline.main(cli + ["--contract-cards"]), 0)
            self.assertEqual(json.loads(manifest.read_text()), enabled)
        self.assertEqual(self.calls, ["build-and-plan", "build-and-plan"])
        records = json.loads((cfg.work / "example-costs.json").read_text())["jobs"]
        self.assertIs(records[0]["contract_cards"], True)
        costs = (cfg.work / "example-costs.md").read_text().splitlines()
        self.assertIn("Contract cards |", costs[2])
        self.assertTrue(costs[4].endswith("| true |"))

    def test_contract_cards_requires_a_boolean_and_examples_state_the_setting(self):
        with self.assertRaisesRegex(pipeline.PipelineError, "contract_cards must be a boolean"):
            pipeline.Config(self.data | {"contract_cards": "true"}, self.base)

    def test_costs_record_current_contract_card_flag_when_recheck_mode_changes(self):
        cfg = self.panel_config(gate=["referee"])
        cfg.planner.mkdir(parents=True)
        (cfg.planner / "units4.json").write_text("{}")
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("The bound is uniform.\n")
        revised = "The bound is uniform."
        costs = cfg.work / "example-costs.json"

        def worker(job):
            code = self.fake_runner(job)
            if job.step == "citefinal":
                job.outputs[-1][0].write_text(revised + "\n")
            return code

        def rechecks():
            return [(row["step"], row["status"], row["contract_cards"])
                    for row in json.loads(costs.read_text())["jobs"]
                    if row["step"].startswith("citefinal-recheck")]

        with patch.object(pipeline, "run_codex", side_effect=worker):
            steps = ["citefinal", "citefinal-recheck"]
            enabled = pipeline.Config(self.data | {"contract_cards": True}, self.base, cfg.models)
            runner = pipeline.Pipeline(cfg)
            runner.run(steps)
            self.assertEqual(rechecks(), [("citefinal-recheck", "skipped", False)])
            revised = "The bound is uniform in the positive case."
            pipeline.Pipeline(enabled).run(steps)
            self.assertEqual(rechecks(), [("citefinal-recheck/referee", "ok", True)])
            revised = "The bound is uniform."
            runner.run(steps)
            self.assertEqual(rechecks(), [("citefinal-recheck", "skipped", False)])
            names = [name for name, _, _ in runner.execution_records(steps, for_notice=True)]
            self.assertEqual(names, ["citefinal"])

    def citation_revert(self, before, after, quote):
        gated = self.base / "gated.md"
        final = self.base / "final.md"
        gated.write_bytes(before.encode())
        final.write_bytes(after.encode())
        report = f"FAIL\nFinding G1: MATH-ERROR\n\n> {quote}\n"
        return pipeline.citation_recheck_result(pipeline.CitationChanges(gated, final), [("referee", report)])

    def test_citefinal_recheck_reverts_both_paragraphs_after_a_sentence_move(self):
        before = "Assume n > 0.\n\nThe bound follows. Apply induction.\n\nKeep this anchor.  \n\nOld note.\n"
        after = "Assume n > 0. Apply induction.\n\nThe bound follows.\n\nKeep this anchor.  \n\nNew note.\n"
        result, _ = self.citation_revert(before, after, "Apply induction.")
        self.assertEqual(result, "Assume n > 0.\n\nThe bound follows. Apply induction.\n\n"
                                 "Keep this anchor.  \n\nNew note.\n")

    def test_citefinal_recheck_uses_exact_gated_text_when_citefinal_deleted_an_entry(self):
        before = ("The old estimate follows from [1].\r\n\r\nSame anchor.\r\n\r\n"
                  "## References\r\n\r\n[1] Ada Example. *Old estimate*. Press, 2001.\r\n"
                  "[2] Ada Example. *Another estimate*. Press, 2002.  ")
        after = ("The false estimate follows.\n\nSame anchor.\n\n"
                 "## References\n\n[2] Ada Example. *Revised estimate*. Press, 2002.\n"
                 "[3] Ada Example. *New estimate*. Press, 2003.\n")
        for quote in ("The false estimate follows.", "Unmatched excerpt."):
            with self.subTest(quote=quote):
                result, log = self.citation_revert(before, after, quote)
                self.assertEqual(result, before)
                self.assertIn("Returned the gated assembly exactly because the revert "
                              "introduced dangling citation markers: 1.", log)

    def test_citefinal_recheck_keeps_revert_with_preexisting_dangling_marker(self):
        before = ("The old estimate follows from [@missing].\n\nSame anchor.\n\n"
                  "## References\n\n[2] Ada Example. *Old title*. Press, 2002.\n")
        after = ("The false estimate follows.\n\nSame anchor.\n\n"
                 "## References\n\n[2] Ada Example. *Revised title*. Press, 2002.\n")
        result, _ = self.citation_revert(before, after, "The false estimate follows.")
        self.assertEqual(result, "The old estimate follows from [@missing].\n\nSame anchor.\n\n"
                                 "## References\n\n[2] Ada Example. *Revised title*. Press, 2002.\n")

    def test_citefinal_recheck_drops_insertions_and_restores_deletions_by_hunk(self):
        before = "First anchor.\r\n\r\nKeep this step.\r\n\r\nLast anchor.\r\n"
        inserted = ("First anchor.\r\n\r\nNew sentence.\r\n\r\nAnother sentence.\r\n\r\n"
                    "Keep this step.\r\n\r\nLast anchor.\r\n")
        deleted = "First anchor.\r\n\r\nLast anchor.\r\n"
        self.assertEqual(self.citation_revert(before, inserted, "New sentence.")[0], before)
        self.assertEqual(self.citation_revert(before, deleted, "Keep this step.")[0], before)

    def test_citefinal_recheck_uses_exact_gated_text_for_new_dangling_marker_without_an_entry(self):
        before = ("The estimate follows from [8].\n \nKeep this anchor.  \n\nOld explanation.\n\n"
                  "## References\n\n[2] Ada Example. *Old title*. Press, 2002.")
        after = ("The false estimate follows.\n\nKeep this anchor.  \n\nSee [9].\n\n"
                 "## References\n\n[2] Ada Example. *Revised title*. Press, 2002.")
        result, log = self.citation_revert(before, after, "The false estimate follows.")
        self.assertEqual(result, before)
        self.assertIn("Returned the gated assembly exactly because the revert "
                      "introduced dangling citation markers: 9.", log)

    def test_citefinal_recheck_resume_retries_a_failed_verdict(self):
        cfg = self.panel_config(gate=["referee"])
        cfg.planner.mkdir(parents=True)
        (cfg.planner / "units4.json").write_text('{"Demo.root": "The integer is positive."}')
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Assume n > 0.\n")
        report = "FAIL\nFinding G1: MATH-ERROR\n\n> Assume n < 0."

        def worker(job):
            code = self.fake_runner(job)
            if job.step == "citefinal":
                job.outputs[-1][0].write_text("Assume n < 0.\n")
            if job.step == "citefinal-recheck":
                job.log.write_text(f"[codex] finished\n{report}\n")
            return code

        steps = ["citefinal", "citefinal-recheck"]
        output = cfg.folder("citefinal-recheck") / "assembled-v1.md"
        with patch.object(pipeline, "run_codex", side_effect=worker):
            pipeline.Pipeline(cfg).run(steps)
            self.assertEqual(output.read_text(), "Assume n > 0.\n")
            report = "PASS"
            pipeline.Pipeline(cfg).run(steps)
        self.assertEqual(output.read_text(), "Assume n < 0.\n")

    def run_citation_recheck(self, report, *, references=False):
        cfg = self.panel_config(gate=["referee-a", "referee-b"])
        cfg.planner.mkdir(parents=True)
        units = '{"Demo.root": "The integer is positive."}'
        (cfg.planner / "units4.json").write_text(units)
        for step, name in (("v7", "digest-v7.md"), ("lit", "lit.md")):
            cfg.folder(step).mkdir(parents=True)
            (cfg.folder(step) / name).write_text("Grading background\n")
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        old_first = "Use the positive case. Assume n > 0. The bound follows."
        old_second = "The source gives an estimate."
        new_first = "Use the positive case. Assume n < 0 [Example, Lemma 1]."
        new_second = "The source gives a uniform estimate."
        unchanged = "Unrelated paragraph."
        old_refs = "\n## References\n\n- Old bibliography entry.\n" if references else ""
        new_refs = "\n## References\n\n- Revised bibliography entry.\n" if references else ""
        before = "\n\n".join((old_first, unchanged, old_second)) + "\n" + old_refs
        after = "\n\n".join((new_first, unchanged, new_second)) + "\n" + new_refs
        (writer / "assembled.md").write_text(before)
        ledger = EMPTY_CITATION_LEDGER.replace(
            "Confirmed: 0", "| 2 | Confirmed | https://example.org/work | “A uniform estimate” (§2). |\n\nConfirmed: 1"
        ).replace("| --- |\n\n", "| --- |\n")

        def worker(job):
            code = self.fake_runner(job)
            if job.step == "citefinal":
                job.outputs[-1][0].write_text(after)
                (job.folder / "citations-final.md").write_text(ledger)
            if job.step == "citefinal-recheck":
                self.assertEqual({p.name for p in job.folder.iterdir()}, {
                    ".incomplete", "TASK.md", "step-manifest.json", "units4.json",
                    "citefinal-recheck.diff", "citations-final.md", "codex.log", "previous",
                })
                self.assertEqual((job.folder / "units4.json").read_text(), units)
                self.assertEqual((job.folder / "citations-final.md").read_text(), ledger)
                diff = (job.folder / "citefinal-recheck.diff").read_text()
                self.assertIn("\n Use the positive case.\n", diff)
                self.assertIn("\n-Assume n > 0.\n-The bound follows.\n+Assume n < 0 [Example, Lemma 1].\n", diff)
                self.assertNotIn("Unrelated paragraph.", diff)
                response = "PASS" if job.grader == "referee-a" else report
                job.log.write_text(f"[codex] finished\n{response}\n")
            return code

        runner = pipeline.Pipeline(cfg)
        with patch.object(pipeline, "run_codex", side_effect=worker):
            runner.run(["citefinal"])
            runner.run(["grade"])
            if report == "PASS":
                runner.run(["grade"])
        self.assertCountEqual(self.calls, [
            "citefinal", "citefinal-recheck/referee-a", "citefinal-recheck/referee-b", "grade/reader-a", "grade/sol",
        ])
        folder = cfg.folder("citefinal-recheck")
        assembly = folder / "assembled-v1.md"
        reverts = folder / "recheck-reverts.md"
        grade_folder = cfg.folder("grade") / "reader-a"
        grade_manifest = grade_folder / "step-manifest.json"
        self.assertEqual((grade_folder / "report.md").read_text(), "Final report\n")
        self.assertEqual((grade_folder / assembly.name).read_bytes(), assembly.read_bytes())
        manifest = json.loads((folder / "step-manifest.json").read_text())
        artifacts = [assembly, reverts, folder / "concordance.md"]
        if report.startswith("FAIL"):
            artifacts.append(folder / "citations-final.md")
            self.assertEqual(pipeline.effective_citation_ledger(cfg), artifacts[-1])
        self.assertEqual(manifest["outputs"], {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                                               for path in artifacts})
        log = reverts.read_text()
        if report.startswith("FAIL"):
            previous = json.loads(grade_manifest.read_text())
            report += "\n\nThe referee added an explanation to the same finding."
            self.calls.clear()
            with patch.object(pipeline, "run_codex", side_effect=worker):
                runner.run(["grade"])
            current = json.loads(grade_manifest.read_text())
            self.assertCountEqual(self.calls, ["citefinal-recheck/referee-b", "grade/reader-a", "grade/sol"])
            self.assertEqual(current["inputs"][assembly.name], previous["inputs"][assembly.name])
            self.assertNotEqual(current["inputs"][reverts.name], previous["inputs"][reverts.name])
            self.assertNotEqual(current["fingerprint"], previous["fingerprint"])
        return assembly.read_text(), log

    def test_citefinal_recheck_reverts_only_the_quoted_paragraph_and_runs_grade(self):
        assembly, log = self.run_citation_recheck(
            "FAIL\n### Finding G1: MATH-ERROR\n\n> Assume n < 0.\n\n"
            "The hypothesis changed sign.\n\n> Assume n > 0."
        )
        self.assertEqual(assembly,
                         "Use the positive case. Assume n > 0. The bound follows.\n\n"
                         "Unrelated paragraph.\n\nThe source gives a uniform estimate.\n")
        self.assertIn("## referee-b\n\n### Finding G1: MATH-ERROR", log)
        self.assertIn("Reverted citation-checked paragraphs 1.", log)

    def test_citefinal_recheck_unmatched_quote_reverts_all_prose_edits(self):
        assembly, log = self.run_citation_recheck(
            "FAIL\nFinding G1: MATH-ERROR\n\n> This sentence is absent.", references=True,
        )
        self.assertEqual(assembly,
                         "Use the positive case. Assume n > 0. The bound follows.\n\n"
                         "Unrelated paragraph.\n\nThe source gives an estimate.\n"
                         "\n## References\n\n- Revised bibliography entry.\n")
        self.assertIn("Could not match the quoted excerpt to a changed paragraph.", log)
        self.assertIn("kept the separate final reference list", log)

    def test_citefinal_recheck_unmatched_quote_without_reference_list_keeps_gated_assembly(self):
        assembly, log = self.run_citation_recheck(
            "FAIL\nFinding G1: MATH-ERROR\n\n> Unrelated paragraph.",
        )
        self.assertEqual(assembly,
                         "Use the positive case. Assume n > 0. The bound follows.\n\n"
                         "Unrelated paragraph.\n\nThe source gives an estimate.\n")
        self.assertIn("kept the gated assembly as is", log)

    def test_citefinal_recheck_pass_keeps_citefinal_output(self):
        assembly, log = self.run_citation_recheck("PASS")
        self.assertEqual(assembly,
                         "Use the positive case. Assume n < 0 [Example, Lemma 1].\n\n"
                         "Unrelated paragraph.\n\nThe source gives a uniform estimate.\n")
        self.assertEqual(log, "# Final citation recheck reverts\n\nNo paragraphs reverted.\n")

    def test_citefinal_recheck_records_no_change_without_staging_units(self):
        cfg = self.config
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("The bound is uniform.\n")
        runner = pipeline.Pipeline(cfg)
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            runner.run(["citefinal", "citefinal-recheck"])
        summary = json.loads((cfg.work / "example-costs.json").read_text())
        self.assertEqual([(row["step"], row["status"]) for row in summary["jobs"]],
                         [("citefinal", "ok"), ("citefinal-recheck", "skipped")])
        self.assertIn("citefinal-recheck: skipped (citefinal left the assembly unchanged)",
                      (cfg.work / "example-pipeline-log.md").read_text())

    def test_initial_citation_check_retries_with_error_and_fails_bad_second_output(self):
        cfg = self.config
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("A cited claim.\n")
        ledger = initial_ledger("Partly")
        invalid = ledger.replace("Partly: 1", "Partly: 4")
        retry_output = ledger.split("\n\n", 1)[1]

        def worker(job):
            code = self.fake_runner(job)
            job.outputs[0][0].write_text(retry_output if job.retry else invalid)
            return code

        runner = pipeline.Pipeline(cfg)
        with patch.object(pipeline, "run_codex", side_effect=worker):
            with self.assertRaisesRegex(pipeline.PipelineError, "missing initial citation report heading"):
                runner.run(["citecheck"])
            folder = cfg.folder("citecheck")
            self.assertTrue((folder / ".incomplete").exists())
            self.assertIn("Partly count must match the initial citation table",
                          (folder / "TASK-retry.md").read_text())
            retry_output = ledger
            runner.run(["citecheck"])
        self.assertFalse((folder / ".incomplete").exists())
        self.assertEqual((folder / "citation-check.md").read_text(), ledger)

    def test_initial_citation_counts_must_close_the_report(self):
        path = self.base / "citation-check.md"
        path.write_text(initial_ledger("Confirmed") + "\nMore notes after the totals.\n")
        with self.assertRaisesRegex(pipeline.PipelineError, "must end with the four count lines"):
            pipeline.check_initial_citations(path)

    def test_writer_rejects_non_list_trace(self):
        runner = pipeline.Pipeline(self.config)

        def worker(job):
            code = self.fake_runner(job)
            if job.step == "writer":
                (job.folder / "drafts/trace.json").write_text('{"file": "missing.md"}')
            return code

        with patch.object(pipeline, "run_codex", side_effect=worker):
            runner.run(["build-and-plan", "status", "why", "related", "strategy"])
            with self.assertRaisesRegex(pipeline.PipelineError, "invalid trace structure: expected a list"):
                runner.run(["writer"])
        self.assertTrue((self.config.folder("writer") / ".incomplete").exists())

    def test_writer_rejects_invalid_trace_and_warns_on_unknown_reasons(self):
        cfg = self.config
        runner = pipeline.Pipeline(cfg)
        trace_dir = cfg.folder("writer") / "drafts"
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            runner.run(["build-and-plan", "status", "why", "related", "strategy"])
        for value, error in (
            ("{", "invalid JSON"),
            (json.dumps([{"source": "why5:a:root:1", "file": "missing.md"}]), "missing draft file"),
        ):
            with self.subTest(error=error):
                def worker(job):
                    code = self.fake_runner(job)
                    (trace_dir / "trace.json").write_text(value)
                    return code

                with (patch.object(pipeline, "run_codex", side_effect=worker),
                      self.assertRaisesRegex(pipeline.PipelineError, error)):
                    runner.run(["writer"])
                self.assertTrue((trace_dir.parent / ".incomplete").exists())
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            runner.run(["writer"])
        manifest = json.loads((trace_dir.parent / "step-manifest.json").read_text())
        self.assertEqual(manifest["execution"]["status"], "ok")

        def unmatched_reason(job):
            code = self.fake_runner(job)
            (trace_dir / "trace.json").write_text(json.dumps([
                {"source": "why5:a:root:99", "file": "00-overview.md"},
            ]))
            return code

        with patch.object(pipeline, "run_codex", side_effect=unmatched_reason):
            runner.run(["writer"], force={"writer"})
        log = (cfg.work / "example-pipeline-log.md").read_text()
        self.assertRegex(log, r"writer .*? \| ok .*?WARNING: .*unknown reason 'why5:a:root:99'")

    def test_preservation_reports_validate_names_and_assembly(self):
        cfg = self.config
        runner = pipeline.Pipeline(cfg)
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Original exposition.\n")
        cases = (
            ("scope.json", "{", "invalid JSON"),
            ("scope.md", " \n", "empty preservation report"),
            (pipeline.EDITS, " \n", "invalid assembly-edits"),
        )
        for name, contents, error in cases:
            with self.subTest(error=error):
                def worker(job):
                    code = self.fake_runner(job)
                    (job.folder / name).write_text(contents)
                    return code

                with (patch.object(pipeline, "run_codex", side_effect=worker),
                      self.assertRaisesRegex(pipeline.PipelineError, error)):
                    runner.run(["scope"])
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            runner.run(["scope"])
        self.assertTrue((cfg.folder("scope") / "assembled-v8.md").read_text().startswith("Original exposition.\n"))

    def test_preservation_warns_on_missing_empty_or_unknown_units(self):
        cfg = self.config
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Original exposition.\n")
        runner = pipeline.Pipeline(cfg)
        calls = [
            ("scope", "scope-levels.json", "[]", "scope-levels.json"),
            ("scope", "scope.json", '{"consumers":[{"name":"Demo.invented"}]}', "unknown Lean unit 'Demo.invented'"),
            ("skeleton", "skeleton.md", "# Classical skeleton", "Units"),
            ("chase", "chase.json", '[{"idea":"A bound"}]', "lean_names"),
            ("chase", "chase.json", '[{"lean_names":[]}]', "lean_names"),
        ]
        for step, name, text, message in calls:
            with self.subTest(step=step, text=text):
                def worker(job):
                    code = self.fake_runner(job)
                    (job.folder / name).write_text(text)
                    return code

                with patch.object(pipeline, "run_codex", side_effect=worker):
                    self.run_preservation_job(runner, step, writer / "assembled.md")
                record = json.loads((cfg.folder(step) / "step-manifest.json").read_text())
                self.assertEqual(record["execution"]["status"], "ok")
                self.assertTrue(any(message in item for item in record["execution"]["warnings"]))

    def test_drafting_edits_apply_without_model_commands_or_full_output(self):
        writer = self.config.folder("writer")
        writer.mkdir(parents=True)
        source = writer / "assembled.md"
        original = "First line.\n\nClassical fact, 1979.\n\nFirst line.\n"
        source.write_text(original)
        runner = pipeline.Pipeline(self.config)
        for step in sorted(pipeline.PRESERVATION_STEPS):
            with self.subTest(step=step):
                def worker(job, *_):
                    code = self.fake_runner(job)
                    self.assertFalse(job.outputs[-1][0].exists())
                    if step in {"chase", "v7"}:
                        path = job.folder / pipeline.EDITS
                        edits = json.loads(path.read_text())
                        edits.append({"line": 3, "old": "Classical fact, 1979.", "new": "Classical fact, 1980."})
                        path.write_text(json.dumps(edits))
                    job.log.write_text(json.dumps({"type": "result", "subtype": "success", "result": "Done"}))
                    return code

                with patch.object(pipeline, "run_claude", side_effect=worker):
                    job = self.run_preservation_job(runner, step, source, claude=True)
                after = job.outputs[-1][0].read_text()
                self.assertEqual(after.count("First line."), 2)
                self.assertIn("Classical fact, 1980." if step in {"v7", "chase"} else "Classical fact, 1979.", after)
                if step != "chase":
                    self.assertIn("Test ", after)
                self.assertEqual(source.read_text(), original)

    def test_drafting_upgrade_recovers_legacy_supply_only_for_matching_inputs(self):
        cfg = self.config
        runner = PortablePipeline(cfg, {"source_root": str(cfg.archive)}, self.base)
        scope = cfg.folder("scope")
        scope.mkdir(parents=True)
        source = scope / "assembled-v8.md"
        before = ("## Overview\n\n### Scope: what this theorem does not do\n\nScope.\n\n"
                  "**Role in the whole proof.** The route passes here.\n\n## Proof\n")
        source.write_text(before)
        for name in ("scope.md", "scope.json", "scope-levels.json"):
            (scope / name).write_text("Original staged input")
        job = runner.job("supply", cfg.folder("supply"), legacy_drafting=True)
        runner.stage(job, {})
        record = runner.fingerprint(job, staged=True)
        record["execution"] = {"status": "failed", "exit": 0, "tokens": {"output_tokens": 2}}
        job.manifest.write_text(json.dumps(record))
        job.marker.touch()
        paragraph = "**Where the hypothesis comes from.** A supplier establishes it."
        (job.folder / "supply.md").write_text(paragraph + "\n\n| Suppliers |\n")
        (job.folder / "supply.json").write_text(json.dumps(SUPPLY_JSON))
        (job.folder / "levels.json").write_text(json.dumps(LEVELS_JSON))
        current = runner.job("supply", job.folder)
        with patch.object(runner, "dispatch", side_effect=AssertionError("unexpected dispatch")):
            (scope / "scope.md").write_text("Changed staged input")
            runner.upgrade_draft_jobs(["supply"], set(), {})
            self.assertTrue(job.marker.exists())
            self.assertFalse(current.outputs[-1][0].exists())
            (scope / "scope.md").write_text("Original staged input")
            runner.upgrade_draft_jobs(["supply"], set(), {})
        self.assertFalse(job.marker.exists())
        self.assertEqual(current.outputs[-1][0].read_text(),
                         before.replace("\n## Proof", f"\n{paragraph}\n\n## Proof"))
        self.assertTrue(runner.skipped(current, set()))
        migrated = json.loads(job.manifest.read_text())
        self.assertEqual(migrated["task_sha256"], record["task_sha256"])
        self.assertEqual(migrated["execution"]["tokens"], record["execution"]["tokens"])

    def test_v7_accepts_the_saved_digest_envelope(self):
        writer = self.config.folder("writer")
        writer.mkdir(parents=True)
        source = writer / "assembled.md"
        source.write_text("Overview.\n")
        runner = pipeline.Pipeline(self.config)

        def worker(job):
            code = self.fake_runner(job)
            (job.folder / "digest-v7.json").write_text(json.dumps({"ideas": [{"lean": ["Demo.root"]}]}))
            return code

        with patch.object(pipeline, "run_codex", side_effect=worker):
            job = self.run_preservation_job(runner, "v7", source)
        self.assertNotIn("warnings", json.loads(job.manifest.read_text())["execution"])

    def test_scope_accepts_blank_line_before_the_inserted_paragraphs(self):
        writer = self.config.folder("writer")
        writer.mkdir(parents=True)
        source = writer / "assembled.md"
        overview = "**The idea in brief.** The argument starts with a split."
        old_role = "**Role in the whole proof.** The trace stops here."
        scope = "**Scope: what this theorem does not do.** It gives no explicit choice."
        role = "**Role in the whole proof.** Each case ends at the theorem."
        source.write_text(f"{overview}\n\n{old_role}\n\n## Proof\n")
        runner = pipeline.Pipeline(self.config)

        def worker(job):
            code = self.fake_runner(job)
            (job.folder / pipeline.EDITS).write_text(json.dumps([
                {"line": 1, "after": overview, "insert": f"\n{scope}\n\n{role}"},
                {"line": 3, "old": old_role, "new": ""},
            ]))
            return code

        with patch.object(pipeline, "run_codex", side_effect=worker):
            job = self.run_preservation_job(runner, "scope", source)
        self.assertEqual(job.outputs[-1][0].read_text(), f"{overview}\n\n{scope}\n\n{role}\n\n\n## Proof\n")

    def test_operational_stop_examples_finish_with_an_issue(self):
        from review_revision import ValidationFailure

        cfg = self.config
        runner = pipeline.Pipeline(cfg)
        runner.run_dir = cfg.work
        runner.continue_editorial = True
        source = cfg.folder("writer") / "assembled.md"
        source.parent.mkdir(parents=True)
        source.write_text("An opening.\n\n## Proof\n")
        scope = "**Scope: what this theorem does not do.** It gives no explicit choice."
        modes = {
            "Insertion whitespace": json.dumps([{"line": 1, "after": "An opening.", "insert": "\n" + scope}]),
            "Read-only staged copy": json.dumps([{"line": 1, "after": "An opening.", "insert": scope}]),
            "Unusable model reply": 'stray {"edit":0} text before ```json\n[]\n```',
        }
        issues = cfg.work / "ISSUES.md"
        table = (pipeline.HERE.parent.parent / "docs/STOPS.md").read_text()
        for trigger, reply in modes.items():
            with self.subTest(trigger=trigger):
                self.assertIn(trigger, table)
                calls = []
                if trigger == "Read-only staged copy":
                    (job.folder / job.inputs[-1][1]).chmod(0o444)

                def worker(job):
                    calls.append(job.retry)
                    code = self.fake_runner(job)
                    (job.folder / pipeline.EDITS).write_text(reply)
                    return code

                with patch.object(pipeline, "run_codex", side_effect=worker):
                    job = self.run_preservation_job(runner, "scope", source)
                expected = source.read_text() if trigger == "Unusable model reply" else f"An opening.\n\n{scope}\n\n## Proof\n"
                self.assertEqual(job.outputs[-1][0].read_text(), expected)
                self.assertIn(trigger, issues.read_text())
                self.assertEqual(calls, [False, True] if trigger == "Unusable model reply" else [False])

        long = ("Twelve words fit easily in this sentence about the stated assumptions and conclusion. " * 20).strip()
        source.write_text("# Example\n\n" + long + "\n")
        with (patch("draft_layout_repair.review_attempts", return_value=SimpleNamespace()),
              patch("draft_layout_repair.editorial", side_effect=ValidationFailure("Two unreadable JSON replies"))):
            runner.run_credits(source)
        self.assertIn(long, (cfg.folder("credits") / "assembled.md").read_text())
        self.assertIn("paragraph has 260 words (limit 200)", issues.read_text())

    def test_credits_uses_the_editorial_repair_for_a_long_paragraph(self):
        cfg = self.config
        runner = pipeline.Pipeline(cfg)
        runner.run_dir = cfg.work
        runner.continue_editorial = True
        source = cfg.folder("writer") / "assembled.md"
        source.parent.mkdir(parents=True)
        sentence = "Twelve words fit easily in this sentence about the assumptions and conclusion."
        long = " ".join([sentence] * 20)
        source.write_text("# Example\n\n" + long + "\n")
        split = "\n\n".join([" ".join([sentence] * 10)] * 2)
        with (patch("draft_layout_repair.review_attempts", return_value=SimpleNamespace()),
              patch("draft_layout_repair.editorial", return_value=[{"line": 3, "paragraph": split}])):
            runner.run_credits(source)
        self.assertIn(split, (cfg.folder("credits") / "assembled.md").read_text())
        self.assertIn(long, source.read_text())

    def test_unusable_citefinal_table_retains_the_draft_and_unchecked_urls(self):
        cfg = self.config
        runner = pipeline.Pipeline(cfg)
        runner.run_dir = cfg.work
        runner.continue_editorial = True
        source = cfg.folder("writer") / "assembled.md"
        source.parent.mkdir(parents=True)
        draft = "# Example\n\nThe claim uses https://example.org/paper.\n"
        source.write_text(draft)
        attempts = []

        def worker(job):
            attempts.append(job.retry)
            result = self.fake_runner(job)
            (job.folder / "citations-final.md").write_text("This reply has no citation table.")
            job.outputs[-1][0].write_text("# An unrelated proof\n")
            return result

        with patch.object(pipeline, "run_codex", side_effect=worker):
            job = self.run_preservation_job(runner, "citefinal", source)
        self.assertEqual(attempts, [False, True])
        self.assertIn("missing final citation table", (cfg.work / "ISSUES.md").read_text())
        self.assertEqual(job.outputs[-1][0].read_text(), draft)
        self.assertIn("Remaining unconfirmed | https://example.org/paper",
                      (job.folder / "citations-final.md").read_text())

    def test_scope_insertion_needs_no_role_paragraph(self):
        writer = self.config.folder("writer")
        writer.mkdir(parents=True)
        source = writer / "assembled.md"
        opening = "The estimate controls the whole sum."
        scope = "**Scope: what this theorem does not do.** It gives no explicit choice."
        source.write_text(f"{opening}\n\n## Proof\n")
        runner = pipeline.Pipeline(self.config)

        def worker(job):
            code = self.fake_runner(job)
            (job.folder / pipeline.EDITS).write_text(json.dumps([
                {"line": 1, "after": opening, "insert": scope},
            ]))
            return code

        with patch.object(pipeline, "run_codex", side_effect=worker):
            job = self.run_preservation_job(runner, "scope", source)
        self.assertEqual(job.outputs[-1][0].read_text(), f"{opening}\n\n{scope}\n\n## Proof\n")

    def test_drafting_edits_reject_imprecise_anchor(self):
        writer = self.config.folder("writer")
        writer.mkdir(parents=True)
        source = writer / "assembled.md"
        source.write_text("Original exposition.\n")
        runner = pipeline.Pipeline(self.config)

        def worker(job):
            code = self.fake_runner(job)
            (job.folder / pipeline.EDITS).write_text(json.dumps([
                {"line": 1, "after": "Different text", "insert": "Scope paragraph."}
            ]))
            return code

        with (patch.object(pipeline, "run_codex", side_effect=worker),
              self.assertRaisesRegex(pipeline.PipelineError, "scope has the wrong number of insertions")):
            self.run_preservation_job(runner, "scope", source)
        self.assertFalse((self.config.folder("scope") / "assembled-v8.md").exists())
        decisions = [json.loads(line) for line in (self.config.work / "validation-decisions.jsonl").read_text().splitlines()]
        self.assertEqual([(row["severity"], row["unit"], row["calls"]) for row in decisions], [("item", "edit 1", 0)])
        self.assertIn("anchor does not match", decisions[0]["reason"])

    def run_preservation_job(self, runner, step, assembly, *, claude=False):
        job, = runner.jobs(step, assembly=assembly)
        if claude:
            job = replace(job, engine=replace(job.engine, backend="claude", refuse_api_key=False))
        for source, _ in job.inputs:
            if not source.exists():
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text("{}")
        runner.run_job(job, False)
        return job

    def test_readonly_guard_checks_worker_mutations_on_every_backend(self):
        for backend in ("codex", "claude", "template"):
            with self.subTest(backend=backend):
                data = tomllib.loads(Path(self.data["models_file"]).read_text())
                settings = {"backend": backend, "model": "local", "effort": "high"}
                if backend == "template":
                    settings.update(command=["local"], family="Local")
                data["models"]["checker"] = settings
                cfg = pipeline.Config(
                    self.data | {"target": backend, "overrides": {"audit": {"entry": "checker"}}},
                    self.base, pipeline.ModelConfig(data),
                )
                cfg.folder("writer").mkdir(parents=True)
                (cfg.folder("writer") / "assembled.md").write_text("Original draft.\n")
                cfg.planner.mkdir(parents=True)
                (cfg.planner / "units4.json").write_text("{}")

                def mutate(job, *_):
                    (job.folder / "assembled.md").write_text("Tampered draft.\n")
                    (job.folder / "scratch.txt").write_text("New file.\n")
                    return 0

                with (patch.object(pipeline, f"run_{backend}", side_effect=mutate),
                      self.assertRaisesRegex(pipeline.PipelineError,
                                             "read-only job changed undeclared paths: assembled.md, scratch.txt")):
                    pipeline.Pipeline(cfg).run(["audit"])
                record = json.loads((cfg.folder("audit") / "step-manifest.json").read_text())
                self.assertEqual(record["execution"]["status"], "failed")
                self.assertFalse((cfg.folder("audit") / "report.md").exists())

    def test_readonly_snapshot_skips_claude_cli_state_only_for_claude_backend(self):
        for backend in ("claude", "codex"):
            with self.subTest(backend=backend), TemporaryDirectory() as tmp:
                folder = Path(tmp)
                (folder / "input.md").write_text("Draft.\n")
                job = SimpleNamespace(name="audit", folder=folder, log=folder / "log.txt", outputs=(),
                                      response=folder / "response.md", engine=SimpleNamespace(backend=backend))
                before = pipeline.readonly_snapshot(job)
                (folder / ".claude").mkdir()
                (folder / ".claude" / ".cc-writes").write_text("state\n")
                self.assertEqual(pipeline.readonly_snapshot(job) != before, backend == "codex")
                (folder / "input.md").write_text("Tampered.\n")
                self.assertNotEqual(pipeline.readonly_snapshot(job), before)

    def test_citefinal_retries_validation_once_with_error(self):
        cfg = pipeline.Config(self.data, self.base)
        gatefix = cfg.folder("gatefix")
        gatefix.mkdir(parents=True)
        (gatefix / "assembled-v19.md").write_text("Claim.\n")
        prompts = []

        def fake(job):
            prompts.append(job.task.read_text())
            self.fake_runner(job)
            ledger = job.folder / "citations-final.md"
            if len(prompts) == 1:
                ledger.write_text(EMPTY_CITATION_LEDGER.replace("Confirmed: 0", "Confirmed: 1"))
            return 0

        with patch.object(pipeline, "run_codex", side_effect=fake):
            pipeline.Pipeline(cfg).run(["citefinal"])
        self.assertEqual(len(prompts), 2)
        self.assertIn("Confirmed count must match the final citation table", prompts[1])
        self.assertEqual((cfg.folder("citefinal") / "citations-final.md").read_text(), EMPTY_CITATION_LEDGER)

    def test_citefinal_checks_reported_evidence_and_retries_a_failed_ledger(self):
        cfg = pipeline.Config(self.data | {"disallowed_hosts": ["Mirror.Example", "mirror-lib"]}, self.base)
        gatefix = cfg.folder("gatefix")
        gatefix.mkdir(parents=True)
        (gatefix / "assembled-v19.md").write_text("Claim with independently checkable citations.\n")
        report = cfg.folder("citefinal") / "citations-final.md"
        final = cfg.folder("citefinal") / "assembled-v20.md"
        allowed_report = (
            "| Line | Status | Fetched URL | Citation and evidence |\n"
            "| --- | --- | --- | --- |\n"
            "| 1 | Confirmed | https://journal.example/paper | Original paper, section 2 |\n"
            "| 1 | Replaced | https://author.example/paper | Replacement, page 3 |\n"
            "| 1 | Removed | - | Deleted claim unsupported by the source |\n\n"
            "Confirmed: 1\nReplaced: 1\nRemoved: 1\nPinpoints unverified: 0\nRemaining unconfirmed: 0\n"
        )
        ledger = allowed_report

        def cli(command, **kwargs):
            if command == ["codex", "login", "status"]:
                return subprocess.CompletedProcess(command, 0, "", "Logged in using ChatGPT")
            self.assertEqual(command[:2], ["codex", "exec"])
            self.assertEqual(command[command.index("--model") + 1], "example-standard")
            self.assertIn('model_reasoning_effort="high"', command)
            prompt = kwargs["stdin"].read().decode()
            for requirement in ("Use the web", "fetch and verify every external citation occurrence",
                                "Verify all replacements by fetching them too",
                                "remove the citation and any claim that depended solely on it",
                                "mirror.example, mirror-lib", "excluded.example"):
                self.assertIn(requirement, prompt)
            self.assertEqual((kwargs["cwd"] / "previous/assembled-v19.md").read_text(),
                             "Claim with independently checkable citations.\n")
            final.write_text("Claim with confirmed citations.\n")
            report.write_text(ledger)
            kwargs["stdout"].write("[codex] finished\nFinal citations checked.\n")
            return subprocess.CompletedProcess(command, 0)

        runner = pipeline.Pipeline(cfg)
        bad_ledgers = [
            (allowed_report.replace("journal.example", "m.MIRROR.example."), "disallowed citation host"),
            (allowed_report.replace("author.example", "mirror-lib.org"), "disallowed citation host"),
            (allowed_report.replace("https://author.example/paper", "-"), "needs a fetched URL"),
            (allowed_report.replace("Replaced: 1", "Replaced: 2"), "count must match"),
            (allowed_report.replace("| Line |", "| Paper section |"), "invalid final citation row"),
            ("See previous/assembled-v19.md.\n" + allowed_report.replace("| Line |", "| Paper section |")
             .replace("| 1 | Removed", "| — | Removed").replace("| 1 |", "| Unsectioned body |"),
             "reference to an unshipped draft assembly"),
        ]
        with patch.object(subprocess, "run", side_effect=cli):
            for ledger, error in bad_ledgers:
                with self.subTest(error=error), self.assertRaisesRegex(pipeline.PipelineError, error):
                    runner.run(["citefinal"])
                self.assertEqual(runner.assembly("paper"), gatefix / "assembled-v19.md")
            ledger = allowed_report
            runner.run(["citefinal"])
        self.assertEqual(report.read_text(), allowed_report)
        self.assertEqual(runner.assembly("paper"), final)
        self.assertEqual(final.read_text(), "Claim with confirmed citations.\n")
        self.assertIn("WARNING: codex.log has no web events with URLs", self.console.getvalue())

    def test_citefinal_flags_hosts_missing_from_logged_web_events(self):
        cfg = self.config
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Draft\n")

        def cite(job):
            code = self.fake_runner(job)
            (job.folder / "assembled-v1.md").write_text(
                "## Estimates\n\n[Confirmed](https://journal.example/paper), <https://author.example/paper>, "
                "https://press.example/paper.\n"
            )
            (job.folder / "citations-final.md").write_text(
                EMPTY_CITATION_LEDGER.replace("| Line |", "| Paper section |").replace("\n\n",
                    "\n| Estimates | Confirmed | https://journal.example/paper | Section 2 |\n"
                    "| Estimates | Replaced | https://author.example/paper | Page 3 |\n"
                    "| Estimates | Confirmed | https://press.example/paper | Section 4 |\n\n")
                .replace("Confirmed: 0", "Confirmed: 2").replace("Replaced: 0", "Replaced: 1")
            )
            job.log.write_text(
                '{"type":"item.completed","item":{"type":"web_search",'
                '"action":{"type":"open_page","url":"https://journal.example/other"}}}\n'
                '{"type":"item.completed","item":{"type":"web_search",'
                '"action":{"type":"search","query":"https://author.example/paper"}}}\n'
                '{"type":"event_msg","payload":{"type":"web_search_end",'
                '"action":{"type":"search","results":[{"url":"https://press.example/paper"}]}}}\n'
                '[codex] finished\nI fetched https://author.example/paper.\n'
                '{"type":"item.completed","item":{"type":"web_search",'
                '"action":{"type":"open_page","url":"https://author.example/paper"}}}\n'
            )
            return code

        with patch.object(pipeline, "run_codex", side_effect=cite):
            pipeline.Pipeline(cfg).run(["citefinal"])
            pipeline.Pipeline(cfg).run(["citefinal"])
        ledger = (cfg.folder("citefinal") / "citations-final.md").read_text()
        self.assertIn("| Estimates | Confirmed | https://journal.example/paper | Section 2 |", ledger)
        self.assertIn("| Estimates | Confirmed | https://press.example/paper | Section 4 |", ledger)
        self.assertRegex(ledger, r"(?m)^\| Estimates \| Replaced .*unverified by log")
        self.assertIn("WARNING: 1 citation row unverified by log", self.console.getvalue())
        self.assertEqual(self.calls, ["citefinal"])

    def test_unverified_pinpoint_allows_paper_and_warns_about_missing_bibliography_fields(self):
        cfg = self.config
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Original citation.\n")
        draft = (
            "The source gives this estimate (Theorem 4, unverified).\n\n"
            "## References\n\n"
            "- Ada Example. *A complete entry*. Journal of Bounds, 2020.\n"
            "- *An entry with no author*. Journal of Bounds, 2020.\n"
            "- Ada Example. Journal of Bounds, 2020.\n"
            "- Ada Example. *An entry with no venue*, 2020.\n"
            "- Ada Example. *An entry with no year*. Journal of Bounds.\n"
        )

        cfg.planner.mkdir(parents=True)
        (cfg.planner / "units4.json").write_text("{}")

        def worker(job):
            code = self.fake_runner(job)
            if job.step == "citefinal":
                job.outputs[-1][0].write_text(draft)
                ledger = EMPTY_CITATION_LEDGER.replace(
                    "\n\n", "\n| 1 | Pinpoint unverified | https://journal.example/bound | "
                    "Claim confirmed from the text, theorem number unchecked. |\n\n",
                ).replace("Pinpoints unverified: 0", "Pinpoints unverified: 1")
                (job.folder / "citations-final.md").write_text(ledger)
            return code

        with (patch.object(pipeline, "run_codex", side_effect=worker),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            pipeline.Pipeline(cfg).run(["citefinal", "paper", "papercheck"])
            self.assertEqual(self.calls[0], "citefinal")
            self.assertCountEqual(self.calls[1:3],
                                  ["citefinal-recheck/example-deep", "citefinal-recheck/example-standard"])
            self.assertEqual(self.calls[3:], ["paper", "papercheck"])
            draft = draft.replace(", unverified", "")
            pipeline.Pipeline(cfg).run(["citefinal"], force=["citefinal"])

        self.assertIn("- Pinpoints unverified: 1", (cfg.folder("paper") / "facts.md").read_text())
        summary = json.loads((cfg.work / "example-costs.json").read_text())
        self.assertEqual((summary["pinpoints_unverified"], summary["remaining_unconfirmed"]), (1, 0))
        console = self.console.getvalue()
        for line, field in enumerate(("author", "title", "venue/publisher", "year"), 6):
            self.assertIn(f":{line}: bibliography entry may be missing {field}", console)
        self.assertNotIn(":5: bibliography entry may be missing", console)
        self.assertIn("pinpoint marked unverified in the ledger needs an unverified label", console)

    def test_citefinal_checks_urls_in_the_new_assembly(self):
        cfg = self.config
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Draft\n")

        def cite(job):
            code = self.fake_runner(job)
            (job.folder / "assembled-v1.md").write_text(assembly)
            return code

        with patch.object(pipeline, "run_codex", side_effect=cite):
            for assembly, message in (
                ("[Source][ref]\n\n[ref]: <https://www.scribd.com/book>\n", "disallowed citation host"),
                ("[Source](https://journal.example/unlisted)\n", "missing from the final citation ledger"),
            ):
                with self.subTest(assembly=assembly), self.assertRaisesRegex(pipeline.PipelineError, message):
                    pipeline.Pipeline(cfg).run(["citefinal"])
                self.assertEqual(pipeline.Pipeline(cfg).assembly("paper"), writer / "assembled.md")
            assembly = "[Local](#thm), [source file](Archive.lean)\n"
            pipeline.Pipeline(cfg).run(["citefinal"])
        self.assertEqual(pipeline.Pipeline(cfg).assembly("paper").read_text(), assembly)

    def test_unconfirmed_citations_keep_citefinal_and_block_paper_across_runs(self):
        cfg = self.config
        config_path = self.base / "target.toml"
        values = {name: self.data[name] for name in (
            "target", "root", "module", "archive_source", "tool_dir", "work_dir",
            "notice_text", "models_file",
        )}
        values["steps"] = ["citefinal", "paper"]
        config_path.write_text("\n".join(f"{name} = {json.dumps(value)}" for name, value in values.items()))
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Draft\n")

        def cite(job):
            code = self.fake_runner(job)
            if job.step == "citefinal":
                (job.folder / "citations-final.md").write_text(
                    EMPTY_CITATION_LEDGER.replace("\n\n", "\n| 1 | Remaining unconfirmed | - | Paywall |\n\n")
                    .replace("Remaining unconfirmed: 0", "Remaining unconfirmed: 1")
                )
            return code

        def latex(command, **kwargs):
            (kwargs["cwd"] / "paper.log").write_text("Output written on paper.pdf")
            (kwargs["cwd"] / "paper.pdf").write_bytes(b"%PDF-allowed")
            return subprocess.CompletedProcess(command, 0)

        cli = ["--config", str(config_path)]
        paper = cfg.folder("paper")
        with (patch.object(pipeline, "run_codex", side_effect=cite),
              patch.object(subprocess, "run", side_effect=latex)):
            self.assertEqual(pipeline.main(cli + ["--steps", "citefinal"]), 0)
            self.assertIn("- Remaining unconfirmed: 1", (paper / "facts.md").read_text())
            for options in ([], ["--steps", "paper"]):
                self.assertEqual(pipeline.main(cli + options), 1)
                self.assertIn("- Remaining unconfirmed: 1", (paper / "facts.md").read_text())
            self.assertEqual(self.calls, ["citefinal"])
            self.assertEqual(pipeline.main(cli + ["--allow-unconfirmed-citations"]), 0)
        self.assertEqual(self.calls, ["citefinal", "paper", "papercheck"])
        self.assertEqual((paper / "paper.pdf").read_bytes(), b"%PDF-allowed")
        self.assertIn("WARNING: 1 unconfirmed citation remains", self.console.getvalue())
        self.assertIn("Remaining unconfirmed: 1", (cfg.work / "example-costs.md").read_text())
        self.assertEqual(json.loads((cfg.work / "example-costs.json").read_text())["remaining_unconfirmed"], 1)

    def test_citefinal_default_host_exclusions_apply_to_confirmation(self):
        cfg = self.config
        folder = cfg.folder("writer")
        folder.mkdir(parents=True)
        (folder / "assembled.md").write_text("Unverified citations.\n")

        def cite(job):
            code = self.fake_runner(job)
            (job.folder / "citations-final.md").write_text(
                EMPTY_CITATION_LEDGER.replace("\n\n", f"\n| 1 | Confirmed | https://{host}/paper | Claim |\n\n")
                .replace("Confirmed: 0", "Confirmed: 1")
            )
            return code

        with patch.object(pipeline, "run_codex", side_effect=cite):
            for host in ("www.scribd.com", "z-lib.org", "libgen.rs", "annas-archive.org", "vk.com"):
                with self.subTest(host=host), self.assertRaisesRegex(pipeline.PipelineError, "disallowed citation host"):
                    pipeline.Pipeline(cfg).run(["citefinal"])
            host = "scribd.com.journal.example"
            pipeline.Pipeline(cfg).run(["citefinal"])
        self.assertEqual(pipeline.Pipeline(cfg).assembly("grade").name, "assembled-v1.md")

    def test_scope_continues_without_route_and_refreshes_when_archive_changes(self):
        cfg = pipeline.Config(self.data | {"main_theorem": "finish"}, self.base)
        cfg.archive.mkdir()
        (cfg.archive / "Root.lean").write_text("theorem Demo.root : True := trivial\n")
        main = cfg.archive / "Main.lean"
        header = "theorem finish\n  (h : Demo.root = Demo.root) : True := by\n"
        main.write_text(header + '  /- outer /- inner -/ exact Demo.root -/\n  trace "Demo.root"\n  trivial\n')
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Original exposition\n")
        route = cfg.folder("scope") / "route.json"
        runner = pipeline.Pipeline(cfg)
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            runner.run(["scope"])
            self.assertEqual(json.loads(route.read_text()), {
                "root": "Demo.root", "main_theorem": "finish", "chain": [], "links": [],
                "main_signature": "finish\n  (h : Demo.root = Demo.root) : True",
                "status": "not_found", "reason": "No reverse-reference path",
            })
            main.write_text(header + "  exact Demo.root\n")
            runner.run(["scope"])
            self.assertEqual(json.loads(route.read_text()), {
                "root": "Demo.root", "main_theorem": "finish", "status": "found",
                "main_signature": "finish\n  (h : Demo.root = Demo.root) : True",
                "hypothesis_inputs": [], "chain": [
                    {"name": "Demo.root", "location": "Root.lean:1"},
                    {"name": "finish", "location": "Main.lean:1"},
                ],
                "links": [
                    {"from": "Demo.root", "to": "finish", "evidence": "Main.lean:3", "resolution": "resolved"},
                ],
            })
        self.assertEqual(self.calls, ["scope", "scope"])

    def test_route_excludes_local_binders_and_tactic_words(self):
        cfg = pipeline.Config(self.data | {"main_theorem": "finish"}, self.base)
        cfg.archive.mkdir()
        (cfg.archive / "Main.lean").write_text(
            "theorem Other.key : True := trivial\n"
            "theorem Other.at : True := trivial\n"
            "theorem Other.bound : True := trivial\n"
            "theorem Other.typed : True := trivial\n"
            "theorem Other.argument : True := trivial\n"
            "theorem Other.tmp : True := trivial\n"
            "theorem Other.pattern : True := trivial\n"
            "theorem Other.witness : True := trivial\n"
            "theorem Other.introduced : True := trivial\n"
            "theorem Other.real : True := trivial\n"
            "theorem finish (argument : True) : True := by\n"
            "  have key : True := trivial\n"
            "  rwa [Other.real] at key\n"
            "  obtain ⟨witness, _⟩ := pair\n"
            "  let tmp := argument\n"
            "  have h := fun (bound : True) (typed : True) => ⟨bound, typed⟩\n"
            "  intro introduced\n"
            "  rintro ⟨pattern, _⟩\n"
            "  exact tmp\n"
        )
        for root in ("Other.key", "Other.at", "Other.bound", "Other.typed", "Other.argument", "Other.tmp",
                     "Other.pattern", "Other.witness", "Other.introduced", "Other.real"):
            with self.subTest(root=root):
                self.assertEqual(pipeline.build_route(cfg.archive, root, "finish", timeout=10)["chain"],
                                 [{"name": "Other.real", "location": "Main.lean:10"},
                                  {"name": "finish", "location": "Main.lean:11"}]
                                 if root == "Other.real" else [])

    def test_route_resolves_namespaces_and_scoped_opens_before_falling_back(self):
        cfg = self.config
        cfg.archive.mkdir()
        (cfg.archive / "Main.lean").write_text(
            "namespace A\ntheorem window : True := trivial\n"
            "theorem localUse : True := window\nend A\n"
            "namespace B\ntheorem window : True := trivial\nend B\n"
            "section\nopen A\ntheorem viaOpen : True := window\nend\n"
            "theorem ambiguous : True := window\n"
            "open B in\ntheorem viaSingleOpen : True := window\n"
            "theorem qualified : True := B.window\n"
            "theorem A.start : True := trivial\n"
            "theorem A.hop : True := A.start\n"
            "theorem preferred : True ∧ True := ⟨start, A.hop⟩\n"
            "theorem fallbackOnly : True := by\n"
            "  -- start\n"
            "  exact start\n"
        )
        for target, expected in (("A.localUse", "A.window"), ("viaOpen", "A.window"),
                                 ("ambiguous", None), ("viaSingleOpen", "B.window"),
                                 ("qualified", "B.window")):
            for root in ("A.window", "B.window"):
                with self.subTest(target=target, root=root):
                    record = pipeline.build_route(cfg.archive, root, target, timeout=10)
                    self.assertEqual([node["name"] for node in record["chain"]],
                                     [root, target] if root == expected else [])
        preferred = pipeline.build_route(cfg.archive, "A.start", "preferred", timeout=10)
        self.assertEqual([node["name"] for node in preferred["chain"]], ["A.start", "A.hop", "preferred"])
        fallback = pipeline.build_route(cfg.archive, "A.start", "fallbackOnly", timeout=10)
        self.assertEqual(fallback["links"], [
            {"from": "A.start", "to": "fallbackOnly", "evidence": "Main.lean:21",
             "resolution": "short_name_fallback"},
        ])

    def test_gatefix_checks_literature_hypotheses_and_where_a_route_stops(self):
        cfg, steps = self.prepare_gate_loop(main_theorem="Demo.finish")
        cfg.archive.mkdir()
        (cfg.archive / "Inputs.lean").write_text(
            "namespace Demo\nstructure LiteratureBoundHypothesis : Prop where\n  bound : True\nend Demo\n"
        )
        proof = cfg.archive / "Proof.lean"
        proof.write_text(
            "namespace Demo\ntheorem root : True := trivial\n"
            "theorem middle\n  (h : LiteratureBoundHypothesis) : True := by\n  exact root\n"
            "def unused : LiteratureBoundHypothesis := ⟨trivial⟩\n"
            "theorem provides : LiteratureBoundHypothesis := ⟨trivial⟩\n"
            "theorem finish : True := by\n  exact middle provides\nend Demo\n"
        )
        paragraph = "The bound package supplies the input to the next step.\n"

        def worker(job):
            report = ("FAIL\nFinding G1: BLOCKING\nCorrect the route description.\n" if job.gate_round == 1
                      else recheck_report(resolved=ROUND_ONE_FINDINGS))
            code = self.gate_loop_worker(job, lambda _: report)
            if job.step == "gatefix":
                route = json.loads((job.folder / "route.json").read_text())
                self.assertIn("- Route axiom check: not run by this pipeline.",
                              (job.folder / "facts.md").read_text())
                if route["status"] == "found":
                    self.assertEqual(route["links"][0], {
                        "from": "Demo.root", "to": "Demo.middle", "evidence": "Proof.lean:5",
                        "resolution": "resolved", "signature_refs": [{
                            "name": "Demo.LiteratureBoundHypothesis", "evidence": "Proof.lean:4",
                            "location": "Inputs.lean:2", "literature_hypothesis": True,
                        }],
                    })
                job.outputs[-1][0].write_text(
                    "Draft 13\n\n## Context\n\n" + paragraph
                )
            return code

        with patch.object(pipeline, "run_codex", side_effect=worker):
            runner = pipeline.Pipeline(cfg)
            runner.run(steps)
            route = json.loads((cfg.folder("route") / "route.json").read_text())
            self.assertEqual(route["main_signature"], "Demo.finish : True")
            self.assertEqual([(entry["status"], entry["discharge"], entry["use_evidence"])
                              for entry in route["hypothesis_inputs"]], [
                ("discharged", "discharged at Demo.provides Proof.lean:7", "Proof.lean:9"),
            ])
            proof.write_text(proof.read_text().replace("exact middle provides", "exact middle ⟨trivial⟩"))
            route = pipeline.build_route(cfg.archive, "Demo.root", "Demo.finish", timeout=10)
            self.assertEqual([(entry["discharge"], entry["use_evidence"])
                              for entry in route["hypothesis_inputs"]],
                             [("discharged at Demo.LiteratureBoundHypothesis.mk Inputs.lean:2", "Proof.lean:9")])

            proof.write_text(proof.read_text().replace("exact middle ⟨trivial⟩",
                                                       "exact middle (by exact ⟨trivial⟩)"))
            route = pipeline.build_route(cfg.archive, "Demo.root", "Demo.finish", timeout=10)
            self.assertEqual([entry["status"] for entry in route["hypothesis_inputs"]], ["unresolved"])

            proof.write_text(proof.read_text().replace("finish : True", "finish : LiteratureBoundHypothesis → True")
                             .replace("exact middle (by exact ⟨trivial⟩)", "exact fun h => middle h"))
            paragraph = "Assuming the bound package, the chain reaches the main theorem.\n"
            runner.run(steps)
            route = json.loads((cfg.folder("route") / "route.json").read_text())
            self.assertEqual(route["main_signature"], "Demo.finish : LiteratureBoundHypothesis → True")
            self.assertEqual([entry["discharge"] for entry in route["hypothesis_inputs"]],
                             ["not discharged (assumption of Demo.finish)"])
            proof.write_text(proof.read_text().replace("exact root", "exact trivial"))
            paragraph = "The argument establishes the intermediate bound.\n"
            runner.run(steps)
        fixed = (cfg.folder("gatefix-r1") / "assembled-v14.md").read_text()
        self.assertIn("The argument establishes the intermediate bound.", fixed)
        self.assertEqual(runner.gate_status()["status"], "passed")

    def test_gate_repairs_unsupported_route_claims(self):
        cases = (
            ({"status": "timed_out"}, "The chain reaches the main theorem.",
             "The chain establishes the intermediate bound."),
            ({"status": "found", "hypothesis_inputs": [{"status": "assumed"}]},
             "The proof discharges all assumptions of the main theorem.",
             "The proof uses the main theorem's assumptions."),
        )
        for number, (route, claim, correction) in enumerate(cases):
            with self.subTest(route=route):
                cfg, steps = self.prepare_gate_loop(target=f"route-claims-{number}")
                draft = "Draft 13\n\n## Implications\n\n" + claim + "\n"
                (cfg.folder("revise") / "assembled-v13.md").write_text(draft)

                def worker(job):
                    report = ("PASS\n" if job.gate_round == 1 else
                              recheck_report(resolved=[r.replace("/G1", "/RouteEvidence5")
                                                       for r in ROUND_ONE_FINDINGS]))
                    code = self.gate_loop_worker(job, lambda _: report)
                    if job.step == "gatefix":
                        checks = [path.read_text() for path in job.folder.glob("gate/*/report.md")]
                        self.assertEqual(len(checks), 2)
                        for check in checks:
                            self.assertIn("Finding RouteEvidence5: BLOCKING", check)
                            self.assertIn("Draft lines: 5", check)
                            self.assertIn(f"Draft sentence: {claim}", check)
                        from auto_gate import obligations
                        key = "r1/reader/RouteEvidence5"
                        items = obligations({"reader": {"open_findings": {key: "BLOCKING"}}},
                                            {("r1", "reader"): checks[0]})
                        self.assertEqual(items[key]["old"], claim)
                        job.outputs[-1][0].write_text(draft.replace(claim, correction))
                    return code

                runner = pipeline.Pipeline(cfg)
                def saved_route(*args, checkpoint, **kwargs):
                    checkpoint.parent.mkdir(parents=True, exist_ok=True)
                    checkpoint.write_text(json.dumps(route))
                    return route

                with patch.object(pipeline, "build_route", side_effect=saved_route), \
                     patch.object(pipeline, "run_codex", side_effect=worker):
                    runner.run(steps, continue_on_gate_fail=True)
                self.assertEqual(runner.gate_status()["round"], 2)
                self.assertEqual(runner.gate_status()["status"], "passed")
                self.assertIn(correction, (cfg.folder("gatefix-r1") / "assembled-v14.md").read_text())

    def test_route_graph_reads_once_and_is_shared_across_targets(self):
        cfg = pipeline.Config(self.data | {"main_theorem": "Demo.finish"}, self.base)
        other = pipeline.Config(self.data | {"target": "second", "root": "Demo.hop",
                                             "main_theorem": "Demo.finish"}, self.base)
        cfg.archive.mkdir()
        source = cfg.archive / "Main.lean"
        source.write_text("theorem Demo.root : True := trivial\n"
                          "theorem Demo.hop : True := Demo.root\n"
                          "theorem Demo.finish : True := Demo.hop\n")
        reads = []
        original = Path.read_text

        def count_reads(path, *args, **kwargs):
            if path == source:
                reads.append(path)
            return original(path, *args, **kwargs)

        with patch.object(Path, "read_text", count_reads):
            pipeline.Pipeline(cfg).prepare_route()
            pipeline.Pipeline(other).prepare_route()
        second = other.folder("route") / "route.json"
        self.assertEqual(json.loads(second.read_text())["links"], [
            {"from": "Demo.hop", "to": "Demo.finish", "evidence": "Main.lean:3", "resolution": "resolved"},
        ])
        self.assertEqual(reads, [source])
        original_stat = source.stat()
        source.write_text(source.read_text().replace(":= Demo.hop", ":= trivial "))
        os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns + 1_000_000_000))
        self.assertEqual(source.stat().st_size, original_stat.st_size)
        pipeline.Pipeline(other).prepare_route()
        self.assertEqual(json.loads(second.read_text())["reason"], "No reverse-reference path")

    def test_resume_at_gate_reuses_timed_out_route_until_forced(self):
        cfg, _ = self.prepare_gate_loop(main_theorem="Demo.finish")
        cfg.archive.mkdir()
        (cfg.archive / "Main.lean").write_text(
            "theorem Demo.root : True := trivial\ntheorem Demo.finish : True := Demo.root\n"
        )
        route = cfg.folder("route") / "route.json"
        with patch.object(lean_route, "reverse_path", side_effect=TimeoutError):
            pipeline.Pipeline(cfg).prepare_route()
        saved = json.loads(route.read_text())
        self.assertEqual(saved["status"], "timed_out")

        cli = ["--config", str(self.base / "target.toml"), "--steps", "scope,gate", "--from", "gate"]

        def check_gate(runner, steps, *_args, **_kwargs):
            self.assertEqual(steps, ["gate"])
            self.assertEqual(json.loads(route.read_text()), saved)

        with (patch.object(pipeline.Config, "load", return_value=cfg),
              patch.object(pipeline.Pipeline, "run_gate_loop", check_gate)):
            with patch.object(lean_route, "archive_graph", side_effect=AssertionError("route graph loaded")):
                self.assertEqual(pipeline.main(cli), 0)
            with patch.object(pipeline.Pipeline, "run_gate_loop"):
                self.assertEqual(pipeline.main([*cli, "--force-route"]), 0)
        self.assertEqual(json.loads(route.read_text())["links"], [
            {"from": "Demo.root", "to": "Demo.finish", "evidence": "Main.lean:2", "resolution": "resolved"},
        ])

    def test_route_graph_lock_excludes_other_processes_during_build_and_read(self):
        archive = self.base / "lean"
        archive.mkdir()
        (archive / "Main.lean").write_text("theorem root : True := trivial\ntheorem finish : True := root\n")
        cache = self.base / "cache"
        cache.mkdir()
        script = """
from pathlib import Path
import sys
from unittest.mock import patch
from algorithm_cards import parse_cards
import lean_route

archive, cache = map(Path, sys.argv[1:3])
stage = sys.argv[3]
original = getattr(lean_route, stage)

def pause(*args, **kwargs):
    print("paused", flush=True)
    sys.stdin.readline()
    return original(*args, **kwargs)

with patch.object(lean_route, stage, pause):
    print(lean_route.build_route(archive, "root", "finish", timeout=20, cache_dir=cache)["status"])
"""
        for stage in ("build_graph", "reverse_path"):
            with self.subTest(stage=stage), subprocess.Popen(
                [sys.executable, "-c", script, str(archive), str(cache), stage],
                cwd=pipeline.HERE, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            ) as worker:
                try:
                    self.assertTrue(select.select([worker.stdout], [], [], 10)[0])
                    self.assertEqual(worker.stdout.readline().strip(), "paused")
                    with (cache / ".route-graph.lock").open("a") as contender:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    output, _ = worker.communicate("\n", timeout=10)
                self.assertEqual(output.strip(), "found")
                self.assertEqual(worker.returncode, 0)

    def route_fixture(self):
        archive = self.base / "lean"
        archive.mkdir()
        source = archive / "Main.lean"
        source.write_text("theorem root : True := trivial\ntheorem finish : True := root\n")
        cache = self.base / "cache"
        cache.mkdir()
        return archive, source, cache, self.base / "route.json"

    def test_exclusive_route_lock_works_when_flock_requires_writable_descriptor(self):
        archive, _, cache, _ = self.route_fixture()
        flock = fcntl.flock

        def require_writable(lock, operation):
            if operation & fcntl.LOCK_EX and fcntl.fcntl(lock, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
                raise OSError(errno.EBADF, "exclusive flock requires a writable descriptor")
            return flock(lock, operation)

        with patch.object(fcntl, "flock", require_writable):
            route = lean_route.build_route(archive, "root", "finish", timeout=10, cache_dir=cache)
        self.assertEqual(route["status"], "found")

    def test_lock_wait_timeout_leaves_checkpoint_untouched_and_retries(self):
        archive, _, cache, checkpoint = self.route_fixture()
        options = {"timeout": 10, "cache_dir": cache, "checkpoint": checkpoint}
        old = lean_route.build_route(archive, "root", "finish", **options)
        old_key = checkpoint.with_suffix(".key").read_bytes()
        now = 0

        def expire(_seconds):
            nonlocal now
            now = 11

        def wait_for_timeout(*, force):
            nonlocal now
            now = 0
            with (cache / ".route-graph.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with (patch.object(lean_route, "monotonic", lambda: now),
                      patch.object(lean_route, "sleep", expire)):
                    return lean_route.build_route(archive, "root", "finish", force=force, **options)

        self.assertEqual(wait_for_timeout(force=True)["status"], "timed_out")
        self.assertEqual(json.loads(checkpoint.read_text()), old)
        self.assertEqual(checkpoint.with_suffix(".key").read_bytes(), old_key)

        checkpoint.unlink()
        self.assertEqual(wait_for_timeout(force=False)["status"], "timed_out")
        self.assertFalse(checkpoint.exists())
        retry = lean_route.build_route(archive, "root", "finish", **options)
        self.assertEqual(retry["status"], "found")
        self.assertEqual(json.loads(checkpoint.read_text()), retry)

    def test_archive_edit_while_waiting_for_lock_rebuilds_index(self):
        archive, source, cache, checkpoint = self.route_fixture()
        options = {"timeout": 10, "cache_dir": cache, "checkpoint": checkpoint}
        self.assertEqual(lean_route.build_route(archive, "root", "finish", **options)["status"], "found")
        checkpoint.unlink()
        searched = []
        search_route = lean_route.search_route

        def record_search(*args):
            result = search_route(*args)
            searched.append(result["status"])
            return result

        with (cache / ".route-graph.lock").open("a") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def edit_and_release(_seconds):
                source.write_text(source.read_text().replace(":= root", ":= trivial"))
                fcntl.flock(holder, fcntl.LOCK_UN)

            with (patch.object(lean_route, "sleep", edit_and_release),
                  patch.object(lean_route, "search_route", record_search)):
                result = lean_route.build_route(archive, "root", "finish", **options)
        self.assertEqual(searched, ["not_found"])
        self.assertEqual(result["reason"], "No reverse-reference path")
        with patch.object(lean_route, "archive_graph", side_effect=AssertionError("checkpoint missed")):
            self.assertEqual(lean_route.build_route(archive, "root", "finish", **options), result)

    def test_archive_edit_during_search_discards_stale_result(self):
        archive, source, cache, checkpoint = self.route_fixture()
        search_route = lean_route.search_route

        def search_then_edit(*args):
            result = search_route(*args)
            if result["status"] == "found":
                source.write_text(source.read_text().replace(":= root", ":= trivial"))
            return result

        with patch.object(lean_route, "search_route", search_then_edit):
            result = lean_route.build_route(archive, "root", "finish", timeout=10,
                                            cache_dir=cache, checkpoint=checkpoint)
        self.assertEqual(result["status"], "not_found")
        self.assertEqual(result["reason"], "No reverse-reference path")
        self.assertEqual(json.loads(checkpoint.read_text()), result)

    def write_legacy_route_fixture(self, archive, cache):
        archive_id, key, paths = lean_route.archive_snapshot(archive, lambda: None)
        graph = lean_route.build_graph(archive, paths, lambda: None)
        legacy = cache / f"route-graph-{archive_id}.json"
        legacy.write_text(key + "\n" + json.dumps(graph))
        return legacy.with_suffix(".sqlite3"), key

    def test_legacy_decode_checks_deadline_during_a_large_entry(self):
        class SlowEntry(io.StringIO):
            expired = False

            def read(self, size):
                if self.tell():
                    self.expired = True
                return super().read(size)

        stream = SlowEntry(json.dumps([{"root": "x" * (128 * 1024)}, {}, {}, {}, {}, {}, {}]))

        def check_time():
            if stream.expired:
                raise TimeoutError

        with self.assertRaises(TimeoutError):
            next(lean_route.legacy_rows(stream, check_time))

    def test_index_insertion_timeout_releases_lock_and_retries(self):
        archive, _, cache, checkpoint = self.route_fixture()
        index, _ = self.write_legacy_route_fixture(archive, cache)
        options = {"timeout": 10, "cache_dir": cache, "checkpoint": checkpoint}
        now = 0
        connect = sqlite3.connect
        legacy_rows = lean_route.legacy_rows
        inserted_at_timeout = []

        class SlowInsert(sqlite3.Connection):
            def executemany(self, sql, rows):
                def slow_rows():
                    nonlocal now
                    yield next(rows)
                    now = 11
                    yield from rows

                try:
                    return super().executemany(sql, slow_rows())
                except TimeoutError:
                    inserted_at_timeout.append(self.execute("SELECT count(*) FROM graph").fetchone()[0])
                    raise

        with (patch.object(lean_route, "monotonic", lambda: now),
              patch.object(lean_route, "legacy_rows", lambda stream, _: legacy_rows(stream, lambda: None)),
              patch.object(sqlite3, "connect", lambda *args, **kwargs: connect(*args, factory=SlowInsert, **kwargs))):
            result = lean_route.build_route(archive, "root", "finish", **options)
        self.assertEqual(result["status"], "timed_out")
        self.assertEqual(inserted_at_timeout, [1])
        self.assertFalse(checkpoint.exists())
        self.assertFalse(index.exists())
        with patch.object(lean_route, "build_graph", side_effect=AssertionError("legacy cache was ignored")):
            retry = lean_route.build_route(archive, "root", "finish", **options)
        self.assertEqual(retry["status"], "found")
        self.assertEqual(json.loads(checkpoint.read_text()), retry)

    def test_crash_during_legacy_conversion_leaves_index_incomplete(self):
        archive, _, cache, checkpoint = self.route_fixture()
        index, key = self.write_legacy_route_fixture(archive, cache)
        script = """
import os
from pathlib import Path
import sqlite3
import sys
from unittest.mock import patch
from algorithm_cards import parse_cards
import lean_route

archive, cache = map(Path, sys.argv[1:])
connect = sqlite3.connect

class CrashDuringInsert(sqlite3.Connection):
    def executemany(self, sql, rows):
        super().executemany(sql, [next(rows)])
        os._exit(42)

with patch.object(sqlite3, "connect", lambda *args, **kw: connect(*args, factory=CrashDuringInsert, **kw)):
    lean_route.build_route(archive, "root", "finish", timeout=10, cache_dir=cache)
"""
        with subprocess.Popen([sys.executable, "-c", script, str(archive), str(cache)],
                              cwd=pipeline.HERE) as worker:
            self.assertEqual(worker.wait(timeout=10), 42)
        self.assertFalse(index.exists())
        partials = [path for path in cache.glob("tmp*") if not path.name.endswith("-journal")]
        self.assertEqual(len(partials), 1)
        # Opening the leftover database read-write permits any pending SQLite recovery.
        with closing(sqlite3.connect(partials[0])) as db:
            self.assertNotIn(("fingerprint", "table"), db.execute(
                "SELECT name, type FROM sqlite_master"
            ).fetchall())
        self.assertIsNone(lean_route.open_graph_index(partials[0], key))
        with patch.object(lean_route, "build_graph", side_effect=AssertionError("legacy cache was ignored")):
            retry = lean_route.build_route(archive, "root", "finish", timeout=10,
                                          cache_dir=cache, checkpoint=checkpoint)
        self.assertEqual(retry["status"], "found")
        self.assertEqual(json.loads(checkpoint.read_text()), retry)

    def test_legacy_and_indexed_caches_preserve_route_and_tie_order(self):
        archive = self.base / "lean"
        archive.mkdir()
        source = archive / "Main.lean"
        source.write_text(
            "namespace Demo\n"
            "structure LiteratureBoundHypothesis : Prop where\n  bound : True\n"
            "theorem root : True := trivial\n"
            "theorem zFirst (h : LiteratureBoundHypothesis) : True := root\n"
            "theorem aSecond (h : LiteratureBoundHypothesis) : True := root\n"
            "theorem supplies : LiteratureBoundHypothesis := ⟨trivial⟩\n"
            "theorem finish : True := by\n  exact zFirst supplies\n  exact aSecond supplies\n"
            "end Demo\n"
        )
        cache = self.base / "cache"
        cache.mkdir()
        archive_id = hashlib.sha256(os.fsencode(archive.resolve())).hexdigest()
        stat = source.stat()
        # Version 8 wrote a fingerprint line followed by a seven-element JSON array.
        key = hashlib.sha256(f"8\0{archive_id}\0Main.lean\0{stat.st_size}\0{stat.st_mtime_ns}\0".encode())
        legacy = cache / f"route-graph-{archive_id}.json"
        graph = lean_route.build_graph(archive, [source], lambda: None)
        legacy.write_text(key.hexdigest() + "\n" + json.dumps(graph, ensure_ascii=False))
        original = legacy.read_bytes()
        expected = lean_route.build_route(archive, "Demo.root", "finish", timeout=10)
        self.assertEqual([node["name"] for node in expected["chain"]],
                         ["Demo.root", "Demo.zFirst", "Demo.finish"])
        self.assertEqual(expected["hypothesis_inputs"][0]["producer"], "Demo.supplies")
        with patch.object(lean_route, "build_graph", side_effect=AssertionError("archive rescanned")):
            from_legacy = lean_route.build_route(archive, "Demo.root", "finish", timeout=10, cache_dir=cache)
            self.assertEqual(legacy.read_bytes(), original)
            legacy.unlink()
            from_index = lean_route.build_route(archive, "Demo.root", "finish", timeout=10, cache_dir=cache)
        self.assertEqual(from_legacy, expected)
        self.assertEqual(from_index, expected)

    def test_scope_stages_a_timed_out_route_and_proceeds(self):
        cfg = pipeline.Config(self.data | {"main_theorem": "Demo.finish"}, self.base)
        cfg.archive.mkdir()
        (cfg.archive / "Main.lean").write_text(
            "theorem Demo.root : True := trivial\ntheorem Demo.finish : True := Demo.root\n"
        )
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Original exposition\n")
        with (patch.object(pipeline, "ROUTE_TIMEOUT_SECONDS", 0),
              patch.object(pipeline, "run_codex", side_effect=self.fake_runner)):
            pipeline.Pipeline(cfg).run(["scope"])
        self.assertFalse((cfg.folder("route") / "route.json").exists())
        self.assertEqual(json.loads((cfg.folder("scope") / "route.json").read_text()), {
            "root": "Demo.root", "main_theorem": "Demo.finish", "status": "timed_out", "chain": [], "links": [],
        })
        self.assertTrue((cfg.folder("scope") / "assembled-v8.md").read_text().startswith("Original exposition\n"))

    def test_route_cannot_follow_a_symlink_into_the_answer_key(self):
        cfg = pipeline.Config(self.data | {"main_theorem": "finish"}, self.base)
        cfg.archive.mkdir()
        (cfg.archive / "Root.lean").write_text("theorem Demo.root : True := trivial\n")
        held_out = cfg.keys / "Blind.lean"
        held_out.write_text("theorem finish : True := Demo.root\n")
        (cfg.archive / "Blind.lean").symlink_to(held_out)
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Original exposition\n")
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            pipeline.Pipeline(cfg).run(["scope"])
        route = json.loads((cfg.folder("scope") / "route.json").read_text())
        self.assertEqual(route["reason"], "Declaration unavailable or ambiguous: finish")
        self.assertEqual(route["chain"], [])

    def test_staging_purges_untracked_numbered_assemblies(self):
        cfg = self.config
        revised = cfg.folder("revise")
        revised.mkdir(parents=True)
        (revised / "assembled-v4.md").write_text("Current draft\n")
        review = cfg.folder("citecheck")
        (review / "previous").mkdir(parents=True)
        (review / "assembled-v4.md").write_text("Old bytes at the staging destination\n")
        (review / "assembled-v99.md").write_text("Obsolete draft\n")
        (review / "previous/assembled-v98.md").write_text("Obsolete staged input\n")
        (review / "notes.md").write_text("Keep my notes\n")
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            pipeline.Pipeline(cfg).run(["citecheck"])
        self.assertEqual([path.relative_to(review).as_posix() for path in review.rglob("assembled-v*.md")],
                         ["assembled-v4.md"])
        self.assertEqual((review / "assembled-v4.md").read_text(), "Current draft\n")
        self.assertEqual((review / "notes.md").read_text(), "Keep my notes\n")

    def test_archive_change_requires_forcing_build_and_plan(self):
        self.config.archive.mkdir()
        source = self.config.archive / "Root.lean"
        source.write_text("First archive contents\n")
        runner = pipeline.Pipeline(self.config)
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            runner.run(["build-and-plan", "status"])
            self.calls.clear()
            source.write_text("Updated archive contents\n")
            runner.run(["build-and-plan", "status"])
            self.assertEqual(self.calls, [])
            runner.run(["build-and-plan", "status"], force=["build-and-plan"])
        self.assertEqual(self.calls, ["build-and-plan", "status"])

    def test_cost_summary_records_usage_failed_jobs_and_skips(self):
        def logged_runner(job):
            code = self.fake_runner(job)
            if job.step == "build-and-plan":
                job.log.write_text("[codex] finished\ntokens used\n12,345\n")
            if job.step == "why":
                job.log.write_text(
                    '{"type":"turn.completed","usage":{"input_tokens":10,"output_tokens":2}}\n'
                    '{"type":"turn.completed","usage":{"input_tokens":15,"output_tokens":4}}\n'
                )
                return 7
            return code

        with patch.object(pipeline, "run_codex", side_effect=logged_runner):
            pipeline.Pipeline(self.config).run(["build-and-plan"])
            costs_json = self.config.work / "example-costs.json"
            first = json.loads(costs_json.read_text())["jobs"][0]
            self.assertEqual(first["backend"], "codex")
            self.assertEqual(first["tokens"], {"total_tokens": 12345})
            pipeline.Pipeline(self.config).run(["build-and-plan"])
            self.assertEqual(self.calls, ["build-and-plan"])
            self.assertEqual(json.loads(costs_json.read_text())["jobs"], [first])
            other = pipeline.Config(self.data | {"target": "other"}, self.base)
            pipeline.Pipeline(other).run(["build-and-plan"])
            self.assertEqual(json.loads(costs_json.read_text())["jobs"], [first])
            self.assertEqual(json.loads((other.work / "other-costs.json").read_text())["target"], "other")
            self.assertIn("total_tokens=12345", (other.work / "other-costs.md").read_text())
            self.assertFalse((other.work / "costs.json").exists())
            with self.assertRaisesRegex(pipeline.PipelineError, "why: Codex exited 7"):
                pipeline.Pipeline(self.config).run(["why"])
        costs = json.loads(costs_json.read_text())
        self.assertEqual(costs["target"], "example")
        earlier, failed = costs["jobs"]
        self.assertEqual(earlier, first)
        self.assertEqual((failed["step"], failed["model"], failed["effort"], failed["exit"], failed["status"]),
                         ("why", "example-standard", "high", 7, "failed"))
        self.assertEqual(failed["tokens"], {"input_tokens": 25, "output_tokens": 6})
        self.assertLessEqual(failed["start"], failed["end"])
        self.assertGreaterEqual(failed["duration_seconds"], 0)
        self.assertIn("input_tokens=25, output_tokens=6",
                      (self.config.work / "example-costs.md").read_text())

    def test_cost_summary_uses_matching_codex_session_totals(self):
        thread = "11111111-2222-4333-8444-555555555555"
        missing_thread = "11111111-2222-4333-8444-666666666666"
        codex_home = self.base / "codex"
        sessions = codex_home / "sessions" / "2026/11/24"
        sessions.mkdir(parents=True)
        shutil.copyfile(pipeline.HERE.parents[1] / "tests/fixtures/codex-token-count.jsonl",
                        sessions / f"rollout-2026-11-24T19-34-46-{thread}.jsonl")

        def logged_runner(job):
            code = self.fake_runner(job)
            thread_id = thread if job.step == "build-and-plan" else missing_thread
            job.log.write_text(json.dumps({"type": "thread.started", "thread_id": thread_id}) + "\n")
            return code

        with (patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}),
              patch.object(pipeline, "run_codex", side_effect=logged_runner)):
            pipeline.Pipeline(self.config).run(["build-and-plan", "status"])
        costs = json.loads((self.config.work / "example-costs.json").read_text())
        counts = {"input_tokens": 270, "cached_input_tokens": 192, "output_tokens": 30,
                  "reasoning_output_tokens": 9, "total_tokens": 300}
        self.assertEqual({record["step"]: record["tokens"] for record in costs["jobs"]},
                         {"build-and-plan": counts, "status": "unknown"})
        markdown = (self.config.work / "example-costs.md").read_text()
        for count in ("input_tokens=270", "cached_input_tokens=192", "output_tokens=30",
                      "reasoning_output_tokens=9", "total_tokens=300"):
            self.assertIn(count, markdown)

    def test_work_dir_rejects_git_ancestors(self):
        repository = self.base / "repository"
        repository.mkdir()
        self.data["work_dir"] = str(repository / "deep" / "work")
        git = repository / ".git"
        git.mkdir()
        with self.assertRaisesRegex(pipeline.PipelineError, "work_dir .* is inside a Git repository"):
            pipeline.Config(self.data, self.base)
        git.rmdir()
        git.write_text("gitdir: /some/worktree/metadata\n")
        with self.assertRaisesRegex(pipeline.PipelineError, "work_dir .* is inside a Git repository"):
            pipeline.Config(self.data, self.base)
        git.unlink()
        self.assertEqual(pipeline.Config(self.data, self.base).work.resolve(),
                         (repository / "deep" / "work").resolve())

    def test_todo_values_allow_dry_run_and_block_live_run(self):
        self.data["module"] = "TODO"
        self.data["exclusions"]["sites"] = ["TODO: verify exclusion"]
        runner = pipeline.Pipeline(pipeline.Config(self.data, self.base))
        tasks = self.base / "tasks"
        tasks.mkdir()
        (tasks / "scope.md").write_text((pipeline.TASKS / "scope.md").read_text())
        with patch.object(pipeline, "HERE", self.base), patch.object(pipeline, "TASKS", self.base / "tasks"):
            runner.run(["scope"], dry=True)
            self.assertIn("scope [run]", self.console.getvalue())
            with self.assertRaisesRegex(pipeline.PipelineError, r"TODO config values.*module, exclusions\.sites\[0\]"):
                runner.run(["scope"])
        self.assertFalse(self.config.work.exists())

    def test_main_statement_prefers_full_name_and_requires_unique_fallback(self):
        statements = self.config.planner / "statements"
        statements.mkdir(parents=True)
        (statements / "a-reference.lean.txt").write_text(
            "/- /- An example -/\ntheorem Demo.root : True\n-/\n"
            "theorem other : Demo.root := by trivial\n"
        )
        short = statements / "b-short.lean.txt"
        short.write_text("theorem root : True\n")
        full = statements / "z-full.lean.txt"
        full.write_text("@[simp] theorem Demo.root : True\n")
        (statements / "premises.lean.txt").write_text("theorem Demo.root : True\n")
        runner = pipeline.Pipeline(self.config)
        self.assertEqual(runner.main_statement(required=True).resolve(), full.resolve())
        second = statements / "c-second.lean.txt"
        second.write_text("theorem Demo.root : True\n")
        with self.assertRaisesRegex(pipeline.PipelineError, r"Ambiguous statement.*c-second.*z-full"):
            runner.main_statement(required=True)
        full.unlink()
        second.unlink()
        self.assertEqual(runner.main_statement(required=True).resolve(), short.resolve())
        second.write_text("theorem root : True\n")
        with self.assertRaisesRegex(pipeline.PipelineError, r"Ambiguous statement.*b-short.*c-second"):
            runner.main_statement(required=True)

    def test_review_fails_for_empty_final_report_or_nonzero_exit(self):
        runner = pipeline.Pipeline(self.config)
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            runner.run(["build-and-plan"])
        writer = self.config.folder("writer")
        writer.mkdir()
        (writer / "assembled.md").write_text("Original draft\n")

        for body, code, error in (("", 0, "audit: missing expected outputs: .*report.md"),
                                  (" \n", 0, "audit: missing expected outputs: .*report.md"),
                                  ("A final report\n", 7, "audit: Codex exited 7")):
            with self.subTest(body=body, code=code):
                def review_runner(job):
                    job.log.write_text("[codex] starting\nOld text\n[codex] finished\n" + body)
                    return code

                with patch.object(pipeline, "run_codex", side_effect=review_runner):
                    with self.assertRaisesRegex(pipeline.PipelineError, error):
                        runner.run(["audit"])
                self.assertEqual((self.config.folder("audit") / "report.md").read_text(), body)
                self.assertTrue((self.config.folder("audit") / ".incomplete").is_file())

    def test_find_asm_and_newest_numeric_version(self):
        folder = self.config.folder("writer")
        (folder / "drafts").mkdir(parents=True)
        with self.assertRaisesRegex(pipeline.PipelineError, "No assembled.md"):
            pipeline.findAsm(folder)
        (folder / "drafts/assembled.md").touch()
        self.assertEqual(pipeline.findAsm(folder).resolve(), (folder / "drafts/assembled.md").resolve())
        (folder / "assembled.md").touch()
        self.assertEqual(pipeline.findAsm(folder).resolve(), (folder / "assembled.md").resolve())
        for step, name in (("scope", "assembled-v12.md"), ("supply", "assembled-v9.md"),
                           ("chase", "assembled-v999-old.md")):
            self.config.folder(step).mkdir()
            (self.config.folder(step) / name).touch()
        self.assertEqual(pipeline.Pipeline(self.config).assembly("audit").name, "assembled-v12.md")

    def test_missing_expected_output_fails_and_stops_later_steps(self):
        def incomplete_runner(job):
            result = self.fake_runner(job)
            (job.folder / "why5-a.json").unlink()
            return result

        runner = pipeline.Pipeline(self.config)
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            runner.run(["build-and-plan"])
        self.calls.clear()
        with patch.object(pipeline, "run_codex", side_effect=incomplete_runner):
            with self.assertRaisesRegex(pipeline.PipelineError, "why: missing expected outputs.*why5-a.json"):
                runner.run(["why", "strategy"])
        self.assertEqual(self.calls, ["why"])
        self.assertTrue((self.config.folder("why") / ".incomplete").exists())
        self.assertIn("exit 0 | failed", (self.config.work / "example-pipeline-log.md").read_text())

    def test_trace_steps_require_levels_json_to_resume_or_complete(self):
        writer = self.config.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Original draft\n", encoding="utf-8")
        runner = pipeline.Pipeline(self.config)
        for step, assembly, trace in (("scope", "assembled-v8.md", "scope-levels.json"),
                                      ("supply", "assembled-v9.md", "levels.json")):
            with self.subTest(step=step):
                folder = self.config.folder(step)
                folder.mkdir()
                for name in (f"{step}.md", f"{step}.json", assembly):
                    (folder / name).write_text("old output", encoding="utf-8")

                def incomplete_runner(job):
                    result = self.fake_runner(job)
                    (job.folder / trace).unlink(missing_ok=True)
                    return result

                with patch.object(pipeline, "run_codex", side_effect=incomplete_runner):
                    with self.assertRaisesRegex(
                        pipeline.PipelineError, rf"{step}: missing expected outputs: .*{re.escape(trace)}"
                    ):
                        runner.run([step])
                with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
                    runner.run([step])
                self.assertEqual(json.loads((folder / trace).read_text()), LEVELS_JSON)

    def test_run_codex_build_cwd_and_read_only_flag(self):
        runner = pipeline.Pipeline(self.config)
        jobs = [job for step in ("build-and-plan", "audit", "review", "revise")
                for job in runner.jobs(step)]
        for job in jobs:
            job.folder.mkdir(parents=True, exist_ok=True)
            job.task.write_text(job.prompt)
            replies = [subprocess.CompletedProcess([], 0, "", "Logged in using ChatGPT"),
                       subprocess.CompletedProcess([], 0)]
            with patch.object(subprocess, "run", side_effect=replies) as mock:
                self.assertEqual(pipeline.run_codex(job), 0)
            args, kwargs = mock.call_args
            command = args[0]
            cwd_arg = command[command.index("--cd") + 1]
            self.assertIsInstance(cwd_arg, str)
            self.assertTrue(Path(cwd_arg).is_absolute())
            self.assertTrue(kwargs["cwd"].is_absolute())
            self.assertEqual(Path(cwd_arg).resolve(), job.cwd.resolve())
            self.assertEqual(kwargs["cwd"].resolve(), job.cwd.resolve())
            self.assertEqual(command[command.index("--sandbox") + 1],
                             "workspace-write" if job.step in {"build-and-plan", "revise"} else "read-only")
            if job.step == "review":
                self.assertEqual(command[command.index("--model") + 1], job.folder.name)
                self.assertIn('model_reasoning_effort="high"', command)
            self.assertTrue(job.log.is_file())

    def test_claude_review_and_gate_use_subscription_and_limit_is_failure(self):
        cfg = self.panel_config(review=["claude:example-intensive"], gate=["claude:example-medium"])
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Original draft\n")
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            pipeline.Pipeline(cfg).run(["build-and-plan", "scope", "supply", "audit"])

        review = {"findings": [], "heart": [], "markdown": "No issue found."}
        replies = iter((json.dumps(review), "PASS\nThe central calculation checks out.",
                        "You've hit your session limit · resets at 8pm"))
        subprocess_calls = []

        def cli(command, **kwargs):
            if command == ["claude", "auth", "status", "--json"]:
                return subprocess.CompletedProcess(command, 0, '{"loggedIn":true,"authMethod":"claude.ai"}')
            subprocess_calls.append((command, kwargs["cwd"], kwargs["env"], kwargs["stdin"].read().decode()))
            kwargs["stdout"].write("CLI startup diagnostic\n" + json.dumps([
                {"type": "system", "subtype": "init", "apiKeySource": "none"},
                {"type": "result", "subtype": "success", "result": next(replies),
                 "usage": {"input_tokens": 23, "output_tokens": 5, "cache_read_input_tokens": 12}},
            ]) + "\n")
            return subprocess.CompletedProcess(command, 0)

        runner = pipeline.Pipeline(cfg)
        with (patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "must be stripped",
                                     "CLAUDE_CODE_USE_BEDROCK": "1"}, clear=True),
              patch.object(subprocess, "run", side_effect=cli),
              patch.object(pipeline, "run_codex", side_effect=AssertionError("Claude uses its own CLI"))):
            runner.run(["review", "gate"])
            self.assertEqual((cfg.folder("review") / "claude:example-intensive/r0.md").read_text(), "No issue found.\n")
            report = cfg.folder("gate-r1") / "claude:example-medium/report.md"
            self.assertEqual(report.read_text(), "PASS\nThe central calculation checks out.\n")
            first_costs = json.loads((cfg.work / "example-costs.json").read_text())["jobs"]
            review_cost = next(record for record in first_costs if record["step"] == "review/claude:example-intensive")
            self.assertEqual(review_cost["tokens"],
                             {"input_tokens": 23, "output_tokens": 5, "cache_read_input_tokens": 12})
            with self.assertRaisesRegex(pipeline.PipelineError, "Claude subscription usage limit"):
                runner.run(["gate"], force=["gate"])
        for (command, cwd, env, brief), (step, model) in zip(
            subprocess_calls, (("review", "example-intensive"), ("gate-r1", "example-medium"), ("gate-r1", "example-medium")), strict=True,
        ):
            self.assertEqual(command[:4], ["claude", "-p", "--model", model])
            self.assertEqual(cwd, cfg.folder(step) / f"claude:{model}")
            self.assertEqual(brief, (cwd / "TASK.md").read_text())
            self.assertEqual(command[command.index("--tools") + 1], "Read,Grep,Glob")
            self.assertEqual(command[command.index("--allowedTools") + 1],
                             "Read,Grep,Glob")
            settings = json.loads(command[command.index("--settings") + 1])
            self.assertIs(settings["sandbox"]["failIfUnavailable"], True)
            self.assertIs(settings["sandbox"]["allowUnsandboxedCommands"], False)
            self.assertIn(str(cfg.keys), settings["sandbox"]["filesystem"]["denyRead"])
            self.assertIn(str(cwd), settings["sandbox"]["filesystem"]["denyWrite"])
            self.assertFalse({"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK"} & env.keys())
        self.assertFalse(report.exists())
        self.assertTrue((report.parent / ".incomplete").is_file())
        costs = json.loads((cfg.work / "example-costs.json").read_text())["jobs"]
        failure = next(record for record in costs if record["step"] == "gate-r1/claude:example-medium")
        self.assertEqual((failure["exit"], failure["status"]), (0, "failed"))

    def test_claude_short_usage_limit_replies_fail_despite_success_event(self):
        cfg = self.panel_config(gate=["claude:example-medium"])
        cfg.folder("writer").mkdir(parents=True)
        (cfg.folder("writer") / "assembled.md").write_text("Draft\n")
        cfg.planner.mkdir(parents=True)
        (cfg.planner / "units4.json").write_text("{}")

        def cli(command, **kwargs):
            if command == ["claude", "auth", "status", "--json"]:
                return subprocess.CompletedProcess(command, 0, '{"loggedIn":true,"authMethod":"claude.ai"}')
            for event in (
                {"type": "system", "subtype": "init", "apiKeySource": "none"},
                {"type": "result", "subtype": "success", "result": reply},
            ):
                kwargs["stdout"].write(json.dumps(event) + "\n")
            return subprocess.CompletedProcess(command, 0)

        with patch.dict(os.environ, {}, clear=True), patch.object(subprocess, "run", side_effect=cli):
            runner = pipeline.Pipeline(cfg)
            for reply in ("Claude AI usage limit reached|ts", "5-hour limit reached",
                          "Notice: your limit resets at 8pm", "Subscription: limit exceeded"):
                with self.subTest(reply=reply):
                    with self.assertRaisesRegex(pipeline.PipelineError, "Claude subscription usage limit"):
                        runner.run(["gate"])
            reply = "PASS\nThe limit reached by the sequence is exact.\n" + ("Detailed proof. " * 30)
            runner.run(["gate"])
        self.assertEqual((cfg.folder("gate-r1") / "claude:example-medium/report.md").read_text(), reply + "\n")

    def test_claude_grade_can_read_its_staged_keys(self):
        cfg = pipeline.Config(self.data | {"overrides": {}}, self.base,
                              Path(__file__).resolve().parent / "fixtures/claude-routing.toml")
        for step, name in (("writer", "assembled.md"), ("v7", "digest-v7.md"), ("lit", "lit.md")):
            folder = cfg.folder(step)
            folder.mkdir(parents=True)
            (folder / name).write_text("Draft input\n")
        cfg.planner.mkdir(parents=True)
        (cfg.planner / "units4.json").write_text("{}")

        def cli(argv, **kwargs):
            if argv == ["claude", "auth", "status", "--json"]:
                return subprocess.CompletedProcess(argv, 0, '{"loggedIn":true,"authMethod":"claude.ai"}')
            cwd = kwargs["cwd"]
            sibling = "analysis" if cwd.name == "referee" else "referee"
            sandbox = json.loads(argv[-1])["sandbox"]["filesystem"]
            self.assertEqual(sandbox["denyRead"], [
                str(cfg.folder("grade-keys")), str(cwd.parent / sibling), str(cfg.folder("credits")), str(cfg.keys),
            ])
            self.assertEqual((cwd / "key-insights.md").read_text(), "SECRET INSIGHTS")
            for event in (
                {"type": "system", "subtype": "init", "apiKeySource": "none"},
                {"type": "result", "subtype": "success", "result": "The exposition conveys both ideas."},
            ):
                kwargs["stdout"].write(json.dumps(event) + "\n")
            return subprocess.CompletedProcess(argv, 0)

        with patch.dict(os.environ, {}, clear=True), patch.object(subprocess, "run", side_effect=cli):
            pipeline.Pipeline(cfg).run(["grade"])
        for folder, _ in cfg.job_folders("grade"):
            self.assertEqual((folder / "report.md").read_text(), "The exposition conveys both ideas.\n")
            self.assertFalse((folder / "key-insights.md").exists())

    def test_grade_removes_staged_keys_even_on_worker_failure(self):
        cfg = self.config
        for step, name in (("writer", "assembled.md"), ("v7", "digest-v7.md"), ("lit", "lit.md")):
            folder = cfg.folder(step)
            folder.mkdir(parents=True)
            (folder / name).write_text("Draft input\n")
        cfg.planner.mkdir(parents=True)
        (cfg.planner / "units4.json").write_text("{}")

        def grade(job):
            self.fake_runner(job)
            self.assertEqual((job.folder / "sources.md").read_text(), "SECRET SOURCES")
            return 7 if job.grader == "sol" else 0

        with patch.object(pipeline, "run_codex", side_effect=grade):
            with self.assertRaisesRegex(pipeline.PipelineError, "grade/sol: Codex exited 7"):
                pipeline.Pipeline(cfg).run(["grade"])
        for folder, _ in cfg.job_folders("grade"):
            self.assertEqual((folder / "report.md").read_text(), "Final report\n")
            self.assertFalse((folder / "key-insights.md").exists())
            self.assertFalse((folder / "sources.md").exists())
        self.assertEqual((cfg.keys / "key-insights.md").read_text(), "SECRET INSIGHTS")
        self.assertEqual((cfg.keys / "sources.md").read_text(), "SECRET SOURCES")

    def test_paper_stages_config_notice_and_rejects_glue_warning(self):
        notice = "An example notice for this run."
        cfg = pipeline.Config(self.data | {"notice_text": notice + " {{lean_build_check}}"}, self.base)
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Original draft\n")
        passes = []

        def latex(command, **kwargs):
            folder = kwargs["cwd"]
            passes.append(sorted(path.name for path in folder.iterdir()))
            (folder / "paper.log").write_text("! Infinite glue shrinkage found in box being split.")
            (folder / "paper.pdf").write_bytes(b"%PDF-1.5")
            return subprocess.CompletedProcess(command, 0)

        with (patch.object(pipeline, "run_codex", side_effect=self.fake_runner),
              patch.object(subprocess, "run", side_effect=latex)):
            grade = cfg.folder("grade") / "reader-a"
            grade.mkdir(parents=True)
            (grade / "key-insights.md").write_text("A legacy staged key\n")
            with self.assertRaisesRegex(pipeline.PipelineError, "glue or longtable warning"):
                pipeline.Pipeline(cfg).run(["paper"])
        paper = cfg.folder("paper")
        self.assertFalse((grade / "key-insights.md").exists())
        brief = (paper / "TASK.md").read_text()
        self.assertIn(f"Read only files in {paper}/ and the paths this brief names.", brief)
        self.assertIn("Use no web.", brief)
        self.assertIn("paper-preamble.tex", brief)
        self.assertIn("posting-skeleton.md", brief)
        preamble = (paper / "paper-preamble.tex").read_text()
        self.assertIn(r"\documentclass[11pt]{amsart}", preamble)
        self.assertIn(r"\usepackage[margin=1.1in]{geometry}", preamble)
        self.assertIn(r"\renewcommand{\@setabstract}{\aboutnotice\amssetabstract}", preamble)
        posting = (paper / "posting-skeleton.md").read_text()
        for heading in ("Common fields", "Hexagon", "Zenodo", "After posting"):
            self.assertIn(f"## {heading}\n", posting)
        self.assertIn("### AI disclosures\n", posting)
        self.assertEqual((paper / "notice.tex").read_text(),
                         notice + " See Sources and checking for the scope of proof checking."
                         "\n\nThe recorded model families were OpenAI models via Codex."
                         "\n\nSome job manifests were missing or unreadable. The model list reflects the available records.")
        self.assertIn("WARNING: notice_text is missing {{model_families}}", self.console.getvalue())
        self.assertEqual(passes, [["paper.tex"], ["paper.log", "paper.pdf", "paper.tex"],
                                  ["paper.log", "paper.pdf", "paper.tex"]])
        self.assertFalse((paper / "paper.pdf").exists())

    def test_paper_uses_final_transcript_and_keeps_pdf_from_live_case(self):
        case = pipeline.HERE.parents[1] / "tests/fixtures/paper-case"
        folder = self.config.folder("paper")
        folder.mkdir(parents=True)
        for name in ("paper.tex", "POSTING.md"):
            shutil.copyfile(case / name, folder / name)
        job = pipeline.Job("paper", folder, folder, "", self.config.settings("paper"), True, (), (),
                           generated=(("notice.tex", (case / "notice.tex").read_text()),))
        ignored = "ignored: Infinite glue shrinkage found in box being split [3]\n"
        longtable = "Package longtable Warning: Table widths have changed. Rerun LaTeX.\n"
        glue = "./paper.tex:4: Infinite glue shrinkage found in box being split.\n"
        pdf = folder / "paper.pdf"
        for final_warning in ("", longtable, glue):
            with self.subTest(final_warning=final_warning):
                passes = iter((longtable, "", final_warning))

                def latex(command, *, cwd, stdout, **kwargs):
                    (cwd / "paper.log").write_text(ignored + next(passes))
                    stdout.write("Output written on paper.pdf\n")
                    (cwd / "paper.pdf").write_bytes(b"%PDF-1.5")
                    return subprocess.CompletedProcess(command, 0)

                with patch.object(subprocess, "run", side_effect=latex):
                    if final_warning:
                        with self.assertRaisesRegex(pipeline.PipelineError, "glue or longtable warning"):
                            pipeline.compile_paper(job)
                        self.assertFalse(pdf.exists())
                        self.assertIn(final_warning.strip(), (folder / "pdflatex.log").read_text())
                    else:
                        pipeline.compile_paper(job)
                        self.assertEqual(pdf.read_bytes(), b"%PDF-1.5")

    def test_paper_rejects_only_final_pass_overfull_boxes_wider_than_ten_points(self):
        case = pipeline.HERE.parents[1] / "tests/fixtures/paper-case"
        folder = self.config.folder("paper")
        folder.mkdir(parents=True)
        for name in ("paper.tex", "POSTING.md"):
            shutil.copyfile(case / name, folder / name)
        job, = pipeline.Pipeline(self.config).jobs("paper", planning=True)
        fixture = (case / "overfull.log").read_text()
        acceptable = "\n".join(fixture.splitlines()[:3]) + "\n"

        for final in (fixture, acceptable):
            with self.subTest(final=final):
                passes = iter((fixture, "", final))

                def latex(command, *, cwd, stdout, **kwargs):
                    stdout.write(next(passes))
                    (cwd / "paper.log").write_text("Output written on paper.pdf")
                    (cwd / "paper.pdf").write_bytes(b"%PDF-fixed")
                    return subprocess.CompletedProcess(command, 0)

                with patch.object(subprocess, "run", side_effect=latex):
                    if final == fixture:
                        with self.assertRaisesRegex(pipeline.PipelineError, r"Overfull .*42--44.*line 51"):
                            pipeline.compile_paper(job)
                        self.assertFalse((folder / "paper.pdf").exists())
                    else:
                        pipeline.compile_paper(job)
                        self.assertEqual((folder / "paper.pdf").read_bytes(), b"%PDF-fixed")

    def test_paper_requires_explicit_notice(self):
        data = self.data.copy()
        del data["notice_text"]
        cfg = pipeline.Config(data, self.base)
        with self.assertRaisesRegex(pipeline.PipelineError, "paper requires notice_text in the target config"):
            pipeline.Pipeline(cfg).run(["paper"])

    def test_release_prompts_retain_required_checks(self):
        runner = pipeline.Pipeline(self.config)
        briefs = {step: runner.jobs(step, planning=True)[0].prompt
                  for step in ("gate", "gatefix", "paper", "papercheck", "citefinal")}
        briefs["gate-recheck"] = runner.jobs("gate", planning=True, gate_round=2)[0].prompt
        for step in ("gate", "gatefix", "gate-recheck"):
            with self.subTest(step=step):
                for rule in ("about 15%", "unformalized examples", "alternative proofs", "related estimates"):
                    self.assertIn(rule, briefs[step])
                self.assertRegex(briefs[step], r"excluding references")
        for step in ("gate", "gatefix", "gate-recheck"):
            with self.subTest(step=step):
                for rule in ("assumptions that remain", "route.json", "concordance",
                             "what a proof assistant checked", "what the evidence leaves unchecked",
                             "Omit the system’s name and the names of its axioms."):
                    self.assertIn(rule, briefs[step])
                self.assertNotIn("Route axiom check", briefs[step])
        for rule in ("authors with first names or initials", "full title", "venue or publisher", "year",
                     "mark that pinpoint “unverified”", "Pinpoints unverified: N"):
            self.assertIn(rule, briefs["citefinal"])
        for rule in ("Check the notice against notice.tex and facts.md", "model families",
                     "Check the closing Sources and checking section against the proof-checking evidence",
                     "Check POSTING.md against the assembly, facts.md, and paper.tex"):
            self.assertIn(rule, briefs["papercheck"])

    def test_release_prompts_preserve_distinct_insights_when_cutting_optional_material(self):
        runner = pipeline.Pipeline(self.config)
        briefs = [runner.jobs("gatefix", planning=True)[0], runner.jobs("gate", planning=True)[0],
                  runner.jobs("gate", planning=True, gate_round=2)[0]]
        for job in briefs:
            with self.subTest(job=job.name):
                self.assertRegex(job.prompt, r"one verified sentence for each distinct proof motivation")
                self.assertIn("failed-shortcut explanation", job.prompt)
                self.assertIn("confirmed precedent or classical source", job.prompt)
                self.assertIn("beside the proof step it explains", job.prompt)
                self.assertIn("Exclude these sentences from the optional word count", job.prompt)
                self.assertIn("what works, what fails, and why", job.prompt)
                self.assertIn({"gate": "Preserve existing attribution where supported",
                               "gate-recheck": "keep existing attribution where supported",
                               "gatefix": "Keep existing attribution at the proof step, correcting it when the saved citation check warrants a change"}
                              ["gate-recheck" if job.step == "gate" and job.gate_round == 2 else job.step], job.prompt)

    def test_proof_prompts_require_naming_classical_antecedents_at_the_step(self):
        runner = pipeline.Pipeline(self.config)
        briefs = [runner.jobs(step, planning=True)[0] for step in ("writer", "revise", "gate", "gatefix")]
        briefs.append(runner.jobs("gate", planning=True, gate_round=2)[0])
        for job in briefs:
            with self.subTest(job=job.name, round=job.gate_round):
                self.assertIn("Classical antecedents must be named.", job.prompt)
                self.assertIn("at the step", job.prompt)
        rules = (
            ("cite their sources where the evidence supports it",
             "Qualify any claim about priority to the scope of the sources checked"),
            ("along with any supported source citation", "Never present such a step as new"),
            ("cite its source where the saved citation check supports it",
             "Read citation-check.md if staged and match its evidence to the claim",
             "Never present a classical or previously published step as new",
             "Report a BLOCKING finding for missing attribution or a misleading claim of novelty"),
            ("Cite its source where citation-check.md supports the attribution", "Never present such a step as new"),
            ("cites its source where supported by the saved citation check",
             "Read citation-check.md if staged and match its evidence to the claim",
             "Check whether an edit misrepresents a classical or previously published step as new",
             "Report a BLOCKING finding with Scope: CHANGED for missing attribution, a misleading claim of novelty"),
        )
        for job, required in zip(briefs, rules):
            with self.subTest(job=job.name, round=job.gate_round):
                for phrase in required:
                    self.assertIn(phrase, job.prompt)

    def test_paper_requires_the_build_notice_placeholder_and_checks_the_inlined_sentence(self):
        cfg = pipeline.Config(self.data | {"notice_text": "Generated by {{model_families}}."}, self.base)
        with self.assertRaisesRegex(pipeline.PipelineError, r"notice_text must include \{\{lean_build_check\}\}"):
            pipeline.Pipeline(cfg).run(["paper"])
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Draft\n")

        def worker(job):
            code = self.fake_runner(job)
            notice = job.folder / "notice.tex"
            notice.write_text("\\begin{comment}\n" + notice.read_text() + "\n\\end{comment}")
            return code

        with patch.object(pipeline, "run_codex", side_effect=worker):
            with self.assertRaisesRegex(pipeline.PipelineError, "a staged input changed"):
                pipeline.Pipeline(self.config).run(["paper"])

    def test_notice_rejects_missing_duplicate_or_unparseable_status_lines(self):
        build = "- Root build: succeeded.\n"
        axioms = "- Root axiom check: completed (standard axioms only).\n"
        cases = (
            (axioms, "exactly one Root build"),
            (build, "exactly one Root axiom check"),
            (build + axioms + build, "exactly one Root build"),
            (build + axioms + "- Root build: build failed.\n", "exactly one Root build"),
            (build + axioms + "- Root axiom check: failed.\n", "exactly one Root axiom check"),
            (build.replace("succeeded", "weird") + axioms, "unparseable"),
            (build + axioms.replace("standard axioms only", "weird"), "unparseable"),
        )
        self.assertEqual(pipeline.lean_build_check_notice(build + axioms),
                         "The pipeline completed a formal proof build and axiom check of the root.")
        for facts, message in cases:
            with self.subTest(facts=facts), self.assertRaisesRegex(pipeline.PipelineError, message):
                pipeline.lean_build_check_notice(facts)

    def test_papercheck_fails_blocking_findings_and_rechecks_changed_tex(self):
        models = tomllib.loads(Path(self.data["models_file"]).read_text())
        models["models"]["comparison"] = {"backend": "codex", "model": "example-deep", "effort": "medium"}
        cfg = pipeline.Config(self.data | {"overrides": {"papercheck": {"entry": "comparison"}}},
                              self.base, pipeline.ModelConfig(models))
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("The bound is $x^2$.\n")
        paper = cfg.folder("paper")
        check = cfg.folder("papercheck")
        runner = pipeline.Pipeline(cfg)
        report = "PASS\n"
        with self.assertRaisesRegex(pipeline.PipelineError, "papercheck: run paper first"):
            runner.run(["papercheck"])

        def worker(job):
            if job.step == "paper":
                return self.fake_runner(job)
            self.assertEqual((job.model, job.effort, job.write), ("example-deep", "medium", False))
            self.assertEqual((check / "assembled.md").read_text(), "The bound is $x^2$.\n")
            self.assertEqual((check / "paper.tex").read_text(), (paper / "paper.tex").read_text())
            self.assertIn("Root build: not rebuilt by this pipeline.", (check / "facts.md").read_text())
            route = check / "route.json"
            self.assertTrue(route.is_file(), "papercheck needs the staged route evidence")
            self.assertEqual(route.read_bytes(), (cfg.folder("route") / "route.json").read_bytes())
            self.assertEqual(json.loads(route.read_bytes())["status"], "not_configured")
            self.assertIn("Check any claimed connection to the main theorem against route.json", job.prompt)
            self.assertEqual((check / "pdflatex.log").read_text(), "Pass 1\nPass 2\nPass 3\n")
            self.assertEqual((check / "POSTING.md").read_text(),
                             (paper / "POSTING.md").read_text().removeprefix(
                                 "DO NOT POST: release blocked, see RELEASE-BLOCKED.md\n\n"
                             ))
            self.calls.append(job.name)
            job.log.write_text("[codex] finished\n" + report)
            return 0

        with (patch.object(pipeline, "run_codex", side_effect=worker),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            runner.run(["paper"])
            runner.run(["papercheck"])
            runner.run(["papercheck"])
            self.assertEqual(self.calls, ["paper", "papercheck"])
            self.assertEqual((check / "report.md").read_text(), "PASS\n")
            tex = paper / "paper.tex"
            tex.write_text(tex.read_text().replace("This paper explains the Lean statement.", "A different abstract."))
            release = paper / "RELEASE-BLOCKED.md"
            posting = paper / "POSTING.md"
            original = posting.read_text()
            block = "DO NOT POST: release blocked, see RELEASE-BLOCKED.md\n\n"
            for label in ("MATH-ERROR", "MATH-FIX", "BLOCKING"):
                with self.subTest(label=label):
                    report = f"PASS\nFinding P1: {label}\nThe paper changed the bound.\n"
                    with self.assertRaisesRegex(pipeline.PipelineError, r"papercheck: comparison failed \(P1\)"):
                        runner.run(["papercheck"], continue_on_gate_fail=True)
                    self.assertEqual((check / "report.md").read_text(), report)
                    self.assertIn(report, release.read_text())
                    self.assertEqual(posting.read_text(), block + original)
                    self.assertEqual((paper / "paper.pdf").read_bytes(), b"%PDF-release")
                    execution = json.loads((check / "step-manifest.json").read_text())["execution"]
                    self.assertEqual((execution["status"], execution["findings"]), ("failed", [label]))
            with self.assertRaisesRegex(pipeline.PipelineError, "Release blocked; see .*RELEASE-BLOCKED"):
                runner.run(["paper"])
            report = "FAIL\nNo numbered findings supplied.\n"
            with self.assertRaisesRegex(pipeline.PipelineError, "papercheck: comparison failed"):
                runner.run(["papercheck"])
            for verdict in ("PASS WITH FIXES", "PASS"):
                report = f"{verdict}\nFinding P2: MINOR\nFix the spacing.\n"
                runner.run(["papercheck"], force=["papercheck"])
                self.assertEqual((check / "report.md").read_text(), report)
                self.assertFalse(release.exists())
                self.assertEqual(posting.read_text(), original)
            posting.write_text("New posting abstract\n")
            report = "FAIL\nFinding P3: BLOCKING\nPOSTING.md has an unsupported claim.\n"
            with self.assertRaisesRegex(pipeline.PipelineError, r"comparison failed \(P3\)"):
                runner.run(["papercheck"])
            self.assertIn("POSTING.md has an unsupported claim.", release.read_text())
            report = "PASS\n"
            with self.assertRaisesRegex(pipeline.PipelineError, "papercheck: paper is incomplete or stale"):
                runner.run(["papercheck"], force=["paper"])
            runner.run(["papercheck", "paper"], force=["paper"])
            self.assertEqual((check / "report.md").read_text(), "PASS\n")
            self.assertEqual(posting.read_text(), original)
            self.assertFalse(release.exists())
            calls = self.calls.copy()
            runner.run(["papercheck"])
            self.assertEqual(self.calls, calls)

    def test_paper_preserves_assembly_and_blocks_content_lost_during_conversion(self):
        cfg = self.config
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        draft = (
            "# The bound\n\nFor positive integers $n$, the bound holds. Keep the second sentence.\n\n"
            r"\[n^2\ge 0.\]" "\n\n"
            "1. Use `Demo.root`.\n2. Apply [the cited lemma](https://example.org/lemma).\n\n"
            "- Keep the endpoint.\n\n"
            "| Symbol | Meaning |\n| --- | --- |\n| $n$ | A positive integer. |\n\n"
            "## References\n\nSee the [citation ledger](citations-final.md).\n"
        )
        (writer / "assembled.md").write_text(draft)
        paper = cfg.folder("paper")
        runner = pipeline.Pipeline(cfg)
        converter = pipeline.pandoc_markup
        with (patch.object(pipeline, "run_codex", side_effect=self.fake_runner),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            runner.run(["paper"])
            body = (paper / "paper.tex").read_text().split("% Begin converted assembly\n")[1]
            for part in (
                r"\section{The bound}", r"For positive integers \(n\), the bound holds.",
                "Keep the second sentence.", r"n^2\ge 0.", r"\begin{enumerate}", r"\begin{itemize}",
                r"\texttt{Demo.root}", r"\href{https://example.org/lemma}{the cited lemma}",
                r"\begin{longtable}", "A positive integer.",
                r"\href{citations-final.md}{citation ledger}",
            ):
                self.assertIn(part, body)
            for omitted in ("positive ", " Keep the second sentence.", r"\ge", "citations-final.md"):
                with self.subTest(omitted=omitted):
                    def lossy_converter(content, reader, writer):
                        result = converter(content, reader, writer)
                        return result.replace(omitted, "", 1) if content.startswith("# The bound\n") and writer == "latex" else result

                    with (patch.object(pipeline, "pandoc_markup", side_effect=lossy_converter),
                          self.assertRaisesRegex(pipeline.PipelineError, "assembly body conversion changed or lost")):
                        runner.run(["paper"], force=["paper"])
                    self.assertFalse((paper / "paper.pdf").exists())

    def test_standing_handoff_keeps_seeded_account_out_of_writer_and_credits_it(self):
        path = self.base / "standing.json"
        account = {"title": "An earlier explanation", "author_or_system": "Orbit",
                   "url": "https://example.org/earlier", "extent": "full", "scope": "The complete argument",
                   "access": "public", "authorship": "AI"}
        record = {"version": 1, "root": "Demo.root", "treatment": "method example",
                  "searches": [{"query": "scout-only query", "date": "2026-11-25", "outcome": "failed"}],
                  "accounts": [account], "approved_status": {"date": "2026-11-21", "statement": "Conditional.",
                                                            "evidence_url": "https://example.org/status"}}
        path.write_text(json.dumps(record))
        cfg = pipeline.Config(self.data | {"standing_report": str(path)}, self.base)
        runner = pipeline.Pipeline(cfg)

        def worker(job):
            if job.step == "related":
                self.assertIn(account["url"], job.prompt)
            if job.step == "writer":
                packet = b" ".join(f.read_bytes() for f in job.folder.rglob("*") if f.is_file())
                self.assertIn(b"Owner-approved status (2026-11-21): Conditional.", packet)
                for secret in (account["title"], account["url"], account["author_or_system"], "scout-only query"):
                    self.assertNotIn(secret.encode(), packet)
                self.assertFalse(cfg.folder("credits").exists())
            return self.fake_runner(job)

        with patch.object(pipeline, "run_codex", side_effect=worker):
            runner.run(["build-and-plan", "status", "why", "related", "strategy", "writer", "citefinal", "credits"])
        credited = (cfg.folder("credits") / "assembled.md").read_text()
        self.assertIn("[An earlier explanation](<https://example.org/earlier>) by Orbit (public, AI, full)", credited)
        self.assertNotIn(account["title"], pipeline.findAsm(cfg.folder("writer")).read_text())
        path.write_text(json.dumps(record | {"accounts": []}))
        runner = pipeline.Pipeline(pipeline.Config(self.data | {"standing_report": str(path)}, self.base))
        runner.run(["credits"])
        self.assertIn("Prior explanation: unknown.", (cfg.folder("credits") / "assembled.md").read_text())
        self.assertIn("Prior explanation is unknown.", runner.jobs("writer", planning=True)[0].prompt)
        path.write_text(json.dumps(record | {"accounts": [], "prior_explanation": "novel"}))
        with self.assertRaisesRegex(pipeline.PipelineError, "standing_report"):
            pipeline.Config(self.data | {"standing_report": str(path)}, self.base)

        # Even an upstream worker that echoes the excluded citation cannot give it to the writer.
        (cfg.folder("related") / "related-work.md").write_text(account["url"])
        with self.assertRaisesRegex(pipeline.PipelineError, "prior account in"):
            pipeline.Pipeline(cfg).run(["writer"], force=["writer"])

    def test_credits_reads_target_provenance_and_renders_only_for_release(self):
        path = self.base / "target.toml"
        fields = ("target", "root", "module", "archive_source", "tool_dir", "work_dir", "models_file", "notice_text")
        path.write_text("\n".join(f"{key} = {json.dumps(self.data[key])}" for key in fields) + """
steps = ["citefinal-recheck"]

[provenance]
prover = "Proof Model"
lean_repository = "https://example.org/lean"
lean_commit = "abcdef"
lean_file = "Proofs/Main.lean"
benchmark_or_source = { text = "Benchmark [edition 2]", url = "https://example.org/benchmark" }
human_accounts = [
    { text = "Human account A", url = "https://excluded.example/account-a" },
    { text = "Human account B", url = "https://excluded.example/account-b" },
]
method_example = true
initiator = "Example Editor"
error_reports = "corrections@example.org"
""")
        cfg = pipeline.Config.load(path)
        runner = pipeline.Pipeline(cfg)
        source = cfg.folder("writer") / "assembled.md"
        source.parent.mkdir(parents=True)
        source.write_text("# Theorem\n\nThe estimate holds.\n\n"
                          "## Overview\n\n1. Bound the sum.\n\n"
                          "## Worked example\n\nAt $n=1$ the bound is one.\n")
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            runner.run(["citefinal"])
        with patch.object(pipeline, "run_codex", side_effect=AssertionError("unexpected model call")):
            runner.run(cfg.steps)
            first_release = (cfg.folder("credits") / "assembled.md").read_bytes()
            runner.run(["credits"])
            self.assertEqual((cfg.folder("credits") / "assembled.md").read_bytes(), first_release)
        checked = cfg.folder("citefinal-recheck") / "assembled-v1.md"
        released = cfg.folder("credits") / "assembled.md"
        self.assertEqual(checked.read_bytes(), source.read_bytes())
        self.assertEqual(released.read_bytes(), (
            "## About this document\n\n"
            "This exposition was generated automatically and reviewed by AI models. No human checked it.\n\n"
            "Models configured for this run: example-deep, example-light, example-standard.\n\n"
            "## Scope and credits\n\n"
            "- Formal proof found by: Proof Model\n"
            "- Proof repository: [Repository](<https://example.org/lean>)\n"
            "- Proof commit: abcdef\n"
            "- Proof source file: Proofs/Main.lean\n"
            "- Benchmark or source: [Benchmark \\[edition 2\\]](<https://example.org/benchmark>)\n"
            "- Initiated by: Example Editor\n"
            "- Report errors: [Email corrections](<mailto:corrections@example.org>)\n"
            "- Human accounts: [Human account A](<https://excluded.example/account-a>), "
            "[Human account B](<https://excluded.example/account-b>)\n\n"
            "This text is an example of an automatic exposition method. "
            "It was written without reading the human accounts. "
            "Readers interested in the problem should read those accounts.\n\n"
        ).encode() + source.read_bytes().replace(
            b"# Theorem\n\n", b"# Theorem\n\nProof Model proved the result.\n\n", 1))
        self.assertEqual(runner.assembly("grade"), checked)
        self.assertEqual(runner.assembly("grade-keys"), checked)
        self.assertEqual(runner.assembly("paper"), released)
        self.assertNotIn("missing the Overview heading", self.console.getvalue())
        self.assertNotIn("missing the Worked example heading", self.console.getvalue())

        with (patch.object(pipeline, "run_codex", side_effect=self.fake_runner),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            path.write_text(path.read_text().replace(
                'method_example = true', 'method_example = false'
            ).replace('corrections@example.org', 'https://example.org/issues'))
            pipeline.Pipeline(pipeline.Config.load(path)).run(["credits", "paper", "papercheck"])
        tex = (cfg.folder("paper") / "paper.tex").read_text()
        self.assertIn(r"\href{https://excluded.example/account-a}{Human account A}", tex)
        self.assertIn(r"\href{https://example.org/issues}{Report an error}", tex)
        self.assertNotIn("It was written without reading", tex)
        self.assertEqual(checked.read_bytes(), source.read_bytes())

    def test_credits_warns_and_uses_process_notice_without_provenance(self):
        cfg = self.config
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        draft = "# Theorem\n\nThis pipeline reached the archive [read: notes].\n"
        (writer / "assembled.md").write_text(draft)
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            pipeline.Pipeline(cfg).run(["citefinal", "credits"])
        released = (cfg.folder("credits") / "assembled.md").read_text()
        self.assertTrue(released.startswith("## About this document\n"))
        self.assertTrue(released.endswith(draft))
        self.assertNotIn("Scope and credits", released)
        warnings = (cfg.work / "example-pipeline-log.md").read_text()
        self.assertIn("credits: WARNING: [provenance] is missing; using the minimal notice", warnings)
        for message in ("1 remaining [read: ...] markers", "2 remaining workflow phrases"):
            self.assertIn(f"credits: WARNING: {message}", warnings)
        self.assertNotIn("missing the Overview heading", warnings)
        self.assertNotIn("missing the Worked example heading", warnings)

    def test_credits_warns_when_method_example_has_no_human_accounts(self):
        for provenance in ({"method_example": True}, {"method_example": True, "human_accounts": []}):
            with self.subTest(provenance=provenance):
                cfg = pipeline.Config(self.data | {"provenance": provenance}, self.base)
                source = cfg.folder("writer") / "assembled.md"
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_text("The estimate holds.\n")
                with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
                    pipeline.Pipeline(cfg).run(["citefinal", "credits"])
                released = (cfg.folder("credits") / "assembled.md").read_text()
                self.assertIn("This text is an example of an automatic exposition method.", released)
                self.assertNotIn("human accounts", released)
                self.assertNotIn("read those accounts", released)
                self.assertIn("credits: WARNING: provenance.method_example requires at least one human_accounts entry",
                              self.console.getvalue())
                self.console.truncate(0)
                self.console.seek(0)

    def test_cleanup_preserves_protected_syntax(self):
        samples = {
            "inline code": "See `res:123` for details.",
            "multi-line inline code": "See ``example\nres:123 (not formalised)`` for details.",
            "code inside brackets": "See [read: `res:123`] for details.",
            "backtick fence": "```text\n\nres:123 (not formalised)\n```",
            "tilde fence": "~~~text\n\nsource:123 (not formalised)\n~~~~",
            "quoted fence": "> ```text\n> res:123 (not formalised)\n> ```",
            "LaTeX citation": r"See \cite[res:123]{source:123} and \cite{source:456}.",
            "Markdown citation": "See [@source:123, res:456] for details.",
            "numbered reference": 'See [123] for details.\n\n[123]: https://example.org "source:123"',
            "Markdown link": "See [source:123](https://example.org/#res:123) for details.",
            "inline dollars": "Use $x_{res:123}$.",
            "inline LaTeX math": r"Use \(x_{res:123}\).",
            "display LaTeX math": "\\[\nx_{res:123}\n\\]",
            "display dollars": "$$\nx_{source:123}\n$$",
            "bare HTTPS URL": "See https://example.org/search?q=res:123 for details.",
            "bare FTP URL": "See ftp://example.org/search?q=res:123 for details.",
            "code containing a math delimiter": "See `$res:123` (source:8), then use $x$.",
        }
        for syntax, sample in samples.items():
            with self.subTest(syntax=syntax):
                prose = "Take the bound (res:7).\n\n" + sample + "\n"
                expected = sample
                if syntax == "code containing a math delimiter":
                    expected = "See `$res:123`, then use $x$."
                result, side, log = pipeline.clean_exposition(prose)
                self.assertTrue(result.startswith("Take the bound.\n\n" + expected + "\n"), result)
                count = 2 if syntax == "code containing a math delimiter" else 1
                self.assertIn(f"Moved Lean references: {count}\n", log)
                self.assertEqual(pipeline.clean_exposition(result)[0], result)

    def test_cleanup_inserts_dagger_convention_outside_code(self):
        from manuscript_layout import check

        code = "```text\nExample\n\n†\n```\n\n"
        source = "The bound holds (not formalised).\n"
        result, _, _ = pipeline.clean_exposition(code + source)
        self.assertEqual(result, code + "The bound holds†.\n\n## Sources and checking\n\n"
                         "A dagger (†) marks a claim that has not been machine-checked.\n")
        self.assertEqual(list(check(result)), [])
        legacy = "A dagger (†) marks a claim outside the Lean formalization.\n\n"
        self.assertEqual(pipeline.clean_exposition(legacy + source)[0], legacy + "The bound holds†.\n")

    def test_cleanup_preserves_latex_citation_variants(self):
        citations = (
            r"\autocite{source:123}",
            r"\parencite[see res:12][pp. 7–9]{source:123}",
            r"\textcite{source:123}",
            r"\citep*[see {note with ]}][p. 7]{alpha,source:123}",
            r"\citet*[see {§ [2]}]{alpha,source:123}",
            r"\footcite{source:123}",
            r"\Cite[see {note with ]}]{source:123}",
            r"\MyCiteCommand*[][res:12]{source:123}",
            r"\autocites(see source:12)(also res:13)[p. 7]{alpha}[see][p. 8]{source:123}",
            r"\parencites{alpha}[p. 7]{source:123}{res:456}",
            r"\cites{alpha}[p. 7]{source:123}",
            r"\volcite[see]{2}[7]{source:123}",
            r"\citetext{see \citep{alpha}, (source:123)}",
            r"\textcites[see \emph{{note with ] and (res:12)}}]{alpha}{source:123}",
        )
        for citation in citations:
            with self.subTest(citation=citation):
                cleaned, side, log = pipeline.clean_exposition(f"See {citation} (res:7) for details.\n")
                self.assertEqual(cleaned, f"See {citation} for details.\n")
                self.assertEqual(side, "| Draft line before cleanup | Source location |\n"
                                       "| --- | --- |\n| Line 1 | `res:7` |\n")
                self.assertIn("Moved Lean references: 1\n", log)

    def test_citefinal_moves_prose_markers_and_preserves_math_and_citations(self):
        cfg = self.config
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        untouched = (
            "The formula $x_{res:30}$, $$(not formalised)_{source:7}$$ and "
            "\\(y_{source:12}\\) have indices. See [source:51](https://example.org/source:61) "
            "and [@source:52] and [source:71].\n\n"
            "[source:71]: https://example.org/source:61\n\n"
            "```text\nres:999 (not formalised)\n```\n"
        )
        draft = (
            "# Theorem\n\nThis is the estimate (res:12–15; source:24) (not formalised).\n"
            "The endpoint follows [read: res:18–res:20].\n\n## Bounds (not formalized)\n\n" + untouched
            + "\n## Appendix: concordance\n\n| Claim | Lean |\n| --- | --- |\n| Bound | `res:1` |\n"
        )
        (writer / "assembled.md").write_text(draft)
        (writer / "drafts").mkdir()
        (writer / "drafts/concordance.md").write_text(
            "| Claim | Lean |\n| --- | --- |\n| Bound | `res:1` |\n| Endpoint | `res:2` |\n"
        )
        ledger = EMPTY_CITATION_LEDGER.replace(
            "| --- |\n\n", "| --- |\n| Bounds (not formalized) | Confirmed | https://example.org/source:61 | Good. |\n\n"
        ).replace("| Line |", "| Paper section |").replace("Confirmed: 0", "Confirmed: 1")

        def worker(job):
            code = self.fake_runner(job)
            (job.folder / "citations-final.md").write_text(ledger)
            return code

        runner = pipeline.Pipeline(cfg)
        with patch.object(pipeline, "run_codex", side_effect=worker):
            runner.run(["citefinal", "citefinal-recheck"])
            final = cfg.folder("citefinal") / "assembled-v1.md"
            first_pass = final.read_bytes()
            self.assertIn(b"This is the estimate", first_pass)
            self.assertNotIn(b"(res:12", first_pass)
            runner.run(["citefinal", "citefinal-recheck"])
        self.assertEqual(final.read_bytes(), first_pass)
        self.assertEqual(self.calls, ["citefinal"])
        cleaned = (
            "# Theorem\n\nThis is the estimate†.\nThe endpoint follows.\n\n## Bounds†\n\n"
            + untouched + "\n## Sources and checking\n\nA dagger (†) marks a claim that has not been machine-checked.\n"
        )
        self.assertEqual((cfg.folder("citefinal") / "assembled-v1.md").read_text(), cleaned)
        self.assertEqual((cfg.folder("citefinal-recheck") / "assembled-v1.md").read_text(), cleaned)
        for stage in ("citefinal", "citefinal-recheck"):
            side = (cfg.folder(stage) / "concordance.md").read_text()
            self.assertEqual(side.count("| Bound | `res:1` |"), 1)
            self.assertIn("| Endpoint | `res:2` |", side)
            self.assertIn("| Draft line before cleanup | Source location |", side)
            self.assertIn("| Line 3 | `res:12–15, source:24` |\n| Line 4 | `res:18–res:20` |\n", side)
        self.assertEqual((cfg.folder("citefinal") / "residue-cleanup.md").read_text(),
                         "Moved Lean references: 4\nReplaced formalization tags: 2\n"
                         "- Line 3: res:12–15, source:24\n- Line 4: res:18–res:20\n")

    def test_citation_recheck_cleans_a_restored_paragraph_before_credits(self):
        cfg = self.panel_config(gate=["referee-a"])
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text(r"Take a positive integer (res:19). See `res:123` and \cite{source:123}." + "\n")
        cfg.planner.mkdir(parents=True)
        (cfg.planner / "units4.json").write_text("{}")

        def worker(job):
            code = self.fake_runner(job)
            if job.step == "citefinal":
                job.outputs[-1][0].write_text("Take a negative integer (res:20).\n")
            else:
                self.assertIn("+Take a negative integer (res:20).",
                              (job.folder / "citefinal-recheck.diff").read_text())
                job.log.write_text("[codex] finished\nFAIL\nFinding G1: MATH-FIX\n\n"
                                   "> Take a negative integer (res:20).\n")
            return code

        with patch.object(pipeline, "run_codex", side_effect=worker):
            pipeline.Pipeline(cfg).run(["citefinal", "credits"])
        released = (cfg.folder("credits") / "assembled.md").read_text()
        self.assertIn(r"Take a positive integer. See `res:123` and \cite{source:123}.", released)
        self.assertNotIn("## Appendix: concordance", released)
        side = (cfg.folder("credits") / "concordance.md").read_text()
        self.assertIn("| Line 1 | `res:19` |", side)
        self.assertNotIn("res:20", side)
        self.assertIn("- Line 1: res:19", (cfg.folder("citefinal-recheck") / "residue-cleanup.md").read_text())

    def test_paper_packages_concordance_separately(self):
        cfg = self.config
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text(
            "# Theorem\n\nFor $n=1$ the bound is one (res:12) (not formalised).\n"
        )
        with (patch.object(pipeline, "run_codex", side_effect=self.fake_runner),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            pipeline.Pipeline(cfg).run(["citefinal", "paper", "papercheck"])
        manuscript = (cfg.folder("paper") / "paper.tex").read_text()
        self.assertIn(r"the bound is one†.", manuscript)
        self.assertNotIn("concordance", manuscript.casefold())
        side = cfg.folder("paper") / "concordance.md"
        self.assertIn("| Line 3 | `res:12` |", side.read_text())
        self.assertFalse((side.parent / "package" / side.name).exists())
        self.assertNotIn("concordance.md", (side.parent / "package-files.md").read_text())
        # A package from the earlier side-file implementation is rebuilt locally.
        stale = side.parent / "package" / side.name
        stale.write_bytes(side.read_bytes())
        inventory = side.parent / "package-files.md"
        inventory.write_text(inventory.read_text() + "- `concordance.md`\n")
        with patch.object(pipeline, "run_codex", side_effect=AssertionError("No new model draft required")):
            pipeline.Pipeline(cfg).run(["paper"])
        self.assertFalse(stale.exists())
        self.assertNotIn("concordance.md", inventory.read_text())

    def test_clean_manuscript_cannot_cite_concordance(self):
        draft = "See [the source concordance](concordance.md#L8) for the proof.\n"
        finding, = pipeline.run_file_gate_findings(Path("assembled.md"), draft)
        self.assertIn("BLOCKING", finding)
        self.assertIn("concordance.md#L8", finding)
        self.assertIn("Keep source names and locations only in concordance.md.", finding)

    def test_extracts_only_whole_concordance_titles(self):
        from manuscript_layout import check

        proof = ("## Concordance of the two knots\n\nThis pipeline proves the knots bound an annulus.\n\n"
                 "## 3. Concordance invariants\n\nThese nine words will exceed our tiny paragraph limit.\n")
        for title in ("Concordance", "Appendix: Concordance", "Lean concordance",
                      "Appendix A: Lean concordance", "4. Appendix B. Concordance"):
            with self.subTest(title=title):
                appendix = f"\n## {title}\n\n| Bound | `res:5` |\n"
                manuscript, side, _ = pipeline.clean_exposition(proof + appendix)
                self.assertEqual(manuscript, proof)
                self.assertIn("| Bound | `res:5` |", side)
                self.assertIn("1 remaining workflow phrases in the final draft", list(pipeline.exposition_warnings(manuscript)))
                self.assertEqual([r.line for r in check(manuscript, {"paragraph_words": 5}) if r.check == "paragraph"],
                                 [3, 7])
        self.assertFalse(any(r.check == "paragraph" for r in check(
            proof, {"paragraph_words": 5}, legacy_concordance=True)))
        legacy, _, _ = pipeline.clean_exposition(proof.replace("This pipeline", "This pipeline (res:1)"), None)
        self.assertIn("This pipeline (res:1)", legacy)

    def test_concordance_stops_at_footnotes_and_bold_references(self):
        for tail in ("[^note]: A note for the proof.\n    More detail.\n",
                     "**References**\n\n- [Example] An article.\n"):
            with self.subTest(tail=tail):
                draft = "# Proof\n\nThe bound holds.\n\n## Concordance\n\n`res:4`\n\n" + tail
                manuscript, side, _ = pipeline.clean_exposition(draft)
                self.assertEqual(manuscript, "# Proof\n\nThe bound holds.\n\n" + tail)
                self.assertEqual(side, "## Concordance\n\n`res:4`\n")

    def test_writer_requires_concordance_or_appendix_and_warns_if_empty(self):
        runner = pipeline.Pipeline(self.config)
        for worker in ("missing", "empty", "appendix"):
            with self.subTest(worker=worker):
                job = runner.job("writer", self.config.folder("writer"), planning=True)
                job = replace(job, inputs=(), generated=())
                def provider(attempt):
                    code = self.fake_runner(attempt)
                    side = attempt.folder / "drafts/concordance.md"
                    (side.parent / "trace.json").write_text("[]")
                    if worker == "empty":
                        side.write_bytes(b"")
                    else:
                        side.unlink()
                    if worker == "appendix":
                        pipeline.findAsm(attempt.folder).write_text("Proof.\n\n## Concordance\n\n`res:5`\n")
                    return code
                with patch.object(pipeline, "run_codex", side_effect=provider):
                    if worker == "missing":
                        with self.assertRaisesRegex(pipeline.PipelineError, "missing expected outputs: .*drafts/concordance.md"):
                            runner.run_job(job, False)
                    else:
                        runner.run_job(job, False)
                        side = job.folder / "drafts/concordance.md"
                        if worker == "empty":
                            self.assertIn("WARNING: writer concordance is empty", self.console.getvalue())
                        else:
                            self.assertIn("`res:5`", side.read_text())
                            self.assertEqual(pipeline.findAsm(job.folder).read_text(), "Proof.\n")

    def test_reviser_keeps_unlogged_concordance_entries_and_replaces_rows(self):
        cfg = self.config
        runner = pipeline.Pipeline(cfg)
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("The estimate holds.\n")
        table = "| Claim | Source |\n| --- | --- |\n"
        before = ("# Sources\n\nA note.\n\n- Keep this bullet.\n- Retire this bullet.\n\n"
                  + table + "| Bound | `res:5` |\n| Endpoint | `res:2` |\n| Obsolete | `res:9` |\n")
        (writer / "concordance.md").write_text(before)
        job = runner.job("revise", cfg.folder("revise"), planning=True)
        job = replace(job, inputs=tuple((path, dest) for path, dest in job.inputs if path.parent == writer))

        def provider(attempt):
            code = self.fake_runner(attempt)
            (attempt.folder / "concordance.md").write_text(
                "# Sources\n\n" + table + "| Bound | `res:6` |\n| New | `res:10` |\n")
            (attempt.folder / "revise-log.md").write_text(
                "Removed concordance entry: | Obsolete | `res:9` |\n"
                "Removed concordance entry: - Retire this bullet.\n")
            return code

        with patch.object(pipeline, "run_codex", side_effect=provider):
            runner.run_job(job, False)
        revised = (job.folder / "concordance.md").read_text()
        self.assertIn("A note.", revised)
        self.assertIn("- Keep this bullet.", revised)
        self.assertIn("| Endpoint | `res:2` |", revised)
        self.assertIn("| Bound | `res:6` |", revised)
        self.assertIn("| New | `res:10` |", revised)
        self.assertNotIn("| Bound | `res:5` |", revised)
        self.assertNotIn("| Obsolete |", revised)
        self.assertNotIn("Retire this bullet.", revised)
        self.assertIn("WARNING: restored 3 unlogged concordance entries", self.console.getvalue())
        log = (job.folder / "concordance-removed-rows.md").read_text()
        self.assertIn("| Obsolete | `res:9` |", log)
        self.assertIn("- Retire this bullet.", log)
        self.assertNotIn("| Bound |", log)

    def test_target_resumes_old_review_fingerprint_with_hand_placed_draft(self):
        runner = pipeline.Pipeline(self.config)
        writer = self.config.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("The estimate holds.\n")
        self.config.planner.mkdir(parents=True)
        (self.config.planner / "units4.json").write_text("{}")
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            with patch.object(runner, "uses_side_concordance", return_value=False):
                runner.run(["gate"])
            folder, _ = self.config.job_folders("gate", 1)[0]
            manifest = folder / "step-manifest.json"
            saved = manifest.read_bytes()
            runner.run(["gate"])
        self.assertEqual(manifest.read_bytes(), saved)
        self.assertEqual(len(self.calls), len(self.config.job_folders("gate", 1)))

    def test_missing_or_empty_writer_concordance(self):
        cfg = self.config
        writer = cfg.folder("writer")
        drafts = writer / "drafts"
        drafts.mkdir(parents=True)
        source = writer / "assembled.md"
        source.write_text("The estimate holds.\n")
        runner = pipeline.Pipeline(cfg)
        for empty_file in (False, True):
            with self.subTest(empty_file=empty_file):
                if empty_file:
                    (drafts / "concordance.md").write_bytes(b"")
                runner.run_credits(source)
                assert (cfg.folder("credits") / "concordance.md").read_bytes() == b""

    def test_legacy_appended_concordance_keeps_manuscript_bytes_on_resume(self):
        cfg = self.config
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("The estimate holds (res:12).\n")
        runner = pipeline.Pipeline(cfg)
        with patch.object(pipeline, "run_codex", side_effect=self.fake_runner):
            with patch.object(runner, "uses_side_concordance", return_value=False):
                runner.run(["citefinal", "credits"])
            draft = cfg.folder("credits") / "assembled.md"
            original = draft.read_bytes()
            digest = pipeline.input_hash(draft, "test")
            self.assertIn(b"## Appendix: concordance", original)
            runner.run(["citefinal", "credits"])
        self.assertEqual(self.calls, ["citefinal"])
        self.assertEqual(draft.read_bytes(), original)
        self.assertEqual(pipeline.input_hash(draft, "test"), digest)
        self.assertFalse(draft.with_name("concordance.md").exists())


    def test_example_paper_preserves_source_citation_positions(self):
        cfg = self.config
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        draft = (
            "# Comparison of proofs\n\n"
            "This comparison needs no constituent multiplicities from exterior Pieri. "
            "Aster’s coordinate proof follows. "
            "[Exterior Pieri, Proposition 2.1](https://example.org/citation-1), "
            "[Orthogonal complete reducibility and highest weights, lectures 18 and 25–26]"
            "(https://example.org/citation-2), "
            "[Trace-form eigenvalues, Example 5.4](https://example.org/citation-3), "
            "[Example sums, §2](https://example.org/citation-4), "
            "[Cartan component, summation note, Proposition 3.2]"
            "(https://example.org/citation-5).\n"
        )
        (writer / "assembled.md").write_text(draft)
        runner = pipeline.Pipeline(cfg)
        with (patch.object(pipeline, "run_codex", side_effect=self.fake_runner),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            runner.run(["paper"])
            path = cfg.folder("paper") / "paper.tex"
            manuscript = path.read_text()
            citation_paragraph = (
                "This comparison needs no constituent multiplicities from exterior Pieri. "
                "Aster's coordinate proof follows. "
                r"\href{https://example.org/citation-1}{Exterior Pieri, Proposition 2.1}, "
                r"\href{https://example.org/citation-2}"
                "{Orthogonal complete reducibility and highest weights, lectures 18 and 25--26}, "
                r"\href{https://example.org/citation-3}{Trace-form eigenvalues, Example 5.4}, "
                r"\href{https://example.org/citation-4}{Example sums, §2}, "
                r"\href{https://example.org/citation-5}"
                "{Cartan component, summation note, Proposition 3.2}."
            )
            self.assertIn(citation_paragraph, manuscript)
            self.assertIn("paragraph-final citation list after a named proof; check attribution",
                          self.console.getvalue())
            historical_rewrite = (
                "This comparison needs no constituent multiplicities from exterior Pieri. "
                "Aster's coordinate proof follows\n"
                r"\cite[Proposition~2.1]{First}, \cite[lectures 18 and 25--26]{Second},"
                "\n"
                r"\cite[Example~5.4]{Third}, \cite[\S 2]{Fourth}, \cite[Proposition~3.2]{Fifth}."
            )
            for changed in (
                citation_paragraph.replace("coordinate proof follows. ", "coordinate proof follows "),
                historical_rewrite,
            ):
                with self.subTest(changed=changed):
                    path.write_text(manuscript.replace(citation_paragraph, changed))
                    with self.assertRaisesRegex(pipeline.PipelineError, "dropped a full stop before a citation list"):
                        runner.run(["papercheck"])
            path.write_text(manuscript.replace("coordinate proof follows. ", "coordinate proof follows.\n\n"))
            with self.assertRaisesRegex(pipeline.PipelineError, "conversion changed a citation paragraph"):
                runner.run(["papercheck"])

    def test_paper_preserves_plain_final_citation_list_and_mid_sentence_citations(self):
        cfg = self.config
        source = cfg.folder("writer") / "assembled.md"
        source.parent.mkdir(parents=True)
        source.write_text("A claim. [One], [Two].\n\n"
                          "The trace-form computation uses [Example 5.4](https://example.org/trace) "
                          "to fix the normalization and [3] to check the sign.\n\n"
                          "The sources are @one and @two.\n\n"
                          "See the cited sources. [see @one; @two].\n")
        with (patch.object(pipeline, "run_codex", side_effect=self.fake_runner),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            pipeline.Pipeline(cfg).run(["paper"])
        body = (cfg.folder("paper") / "paper.tex").read_text().split("% Begin converted assembly\n")[1]
        self.assertEqual(body, (
            "A claim. {[}One{]}, {[}Two{]}.\n\n"
            r"The trace-form computation uses \href{https://example.org/trace}{Example 5.4} "
            "to fix the normalization and {[}3{]} to check the sign.\n\n"
            "The sources are @one and @two.\n\n"
            "See the cited sources. {[}see @one; @two{]}.\n\n"
            r"\subsection{Sources and checking}\label{sources-and-checking}" "\n\n"
            "The run record does not establish a completed check of the proof by a proof assistant.\n"
            "\\end{document}\n"
        ))
        self.assertNotIn("paragraph-final citation list", self.console.getvalue())

    def test_paper_lints_final_citation_list_after_lean_proof_without_rewriting(self):
        cfg = self.config
        source = cfg.folder("writer") / "assembled.md"
        source.parent.mkdir(parents=True)
        source.write_text("The Lean proof gives the bound [1], and [2].\n\n"
                          "The Lean proof gives the bound. A comparison follows. [1], [2].\n\n"
                          "```text\nEuler's proof follows. [1], [2].\n```\n\n"
                          "The proof by Euler follows. [@one; @two].\n")
        with (patch.object(pipeline, "run_codex", side_effect=self.fake_runner),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            pipeline.Pipeline(cfg).run(["paper"])
        manuscript = (cfg.folder("paper") / "paper.tex").read_text()
        self.assertIn("The Lean proof gives the bound {[}1{]}, and {[}2{]}.", manuscript)
        warnings = re.findall(r"assembled\.md:(\d+): paragraph-final citation list", self.console.getvalue())
        self.assertEqual(warnings, ["1", "9"])

    def test_nested_bibliography_counts_entries_once(self):
        assembly = "## References\n\nSources.\n\n### Bibliography\n\n" + "".join(
            f"- Author {i}. *Title*. 2020.\n" for i in range(4)
        )
        self.assertEqual(len(list(pipeline.bibliography_entries(assembly))), 4)

    def test_paper_proof_checking_belongs_in_the_closing_section(self):
        writer = self.config.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("# A bound\n\nThe bound holds.\n")
        with (patch.object(pipeline, "run_codex", side_effect=self.fake_runner),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            pipeline.Pipeline(self.config).run(["paper"])
        paper = self.config.folder("paper")
        abstract = (paper / "abstract.md").read_text()
        posting = (paper / "POSTING.md").read_text()
        tex = (paper / "paper.tex").read_text()
        for text in (abstract, posting, tex):
            self.assertNotIn("Root axiom check:", text)
            self.assertNotIn("Route axiom check:", text)
        self.assertIn("Sources and checking", tex)
        self.assertIn("proof assistant", tex.split("Sources and checking")[-1])

    def test_paper_requires_stage_counts_and_notice_disclosure_in_shared_abstract(self):
        cfg = pipeline.Config(self.data | {"notice_text": (
            "Prepared with {{model_families}}. {{lean_build_check}} "
            "No human wrote, edited or checked the mathematical text, including its framing sections. "
            "The owner decided to publish."
        )}, self.base)
        for step in ("writer", "citecheck", "citefinal"):
            cfg.folder(step).mkdir(parents=True)
        (cfg.folder("writer") / "assembled.md").write_text(
            "The bound holds for positive integers.\n\n## References\n\n"
            + "".join(f"- Ada Example. *Bound {index}*. Journal of Bounds, 2020.\n" for index in range(5))
        )
        (cfg.folder("citecheck") / "citation-check.md").write_text(
            "Confirmed: 44\nPartly: 4\nWrong: 0\nCould not fetch: 18\n"
        )
        (cfg.folder("citefinal") / "citations-final.md").write_text(
            "Confirmed: 5\nReplaced: 2\nRemoved: 1\nPinpoints unverified: 3\nRemaining unconfirmed: 0\n"
        )
        paper = cfg.folder("paper")
        runner = pipeline.Pipeline(cfg)
        cases = (
            ("notice states", ("abstract.md", "POSTING.md"), "missing a required paragraph"),
            ("confirmed 44", ("abstract.md", "POSTING.md"), "missing a required paragraph"),
            ("pinpoints unverified 3", ("POSTING.md",), "must copy the paper abstract"),
            ("66 citation occurrences", ("abstract.md", "POSTING.md"), "missing a required paragraph"),
        )

        with (patch.object(pipeline, "run_codex", side_effect=self.fake_runner),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            runner.run(["paper"])
        for name in ("paper.tex", "POSTING.md"):
            contents = (paper / name).read_text()
            for text in (
                "No human wrote, edited or checked the mathematical text, including its framing sections.",
                "Citation fetch-check: confirmed 44, partly 4, wrong 0, could not fetch 18.",
                "Initial citation check covered 66 citation occurrences in an earlier draft.",
                "Final bibliography has 5 entries.",
                "Final citation check: confirmed 5, replaced 2, removed 1, pinpoints unverified 3, remaining unconfirmed 0.",
                "Automated reviewers and graders can share blind spots.",
            ):
                self.assertIn(text, contents)

        for omitted, files, error in cases:
            with self.subTest(omitted=omitted):
                def incomplete(job):
                    result = self.fake_runner(job)
                    for name in files:
                        path = job.folder / name
                        path.write_text(path.read_text().replace(omitted, ""))
                    return result

                with (patch.object(pipeline, "run_codex", side_effect=incomplete),
                      patch.object(subprocess, "run", side_effect=self.fake_pdflatex),
                      self.assertRaisesRegex(pipeline.PipelineError, error)):
                    runner.run(["paper"], force=["paper"])
                self.assertFalse((paper / "paper.pdf").exists())

    def test_process_account_edits_are_scoped_and_repairable(self):
        original = "## The theorem\n\nThe bound holds.\n\n## Provenance\n\nOld account.\n"
        revised = original.replace("Old account.", "Citation checks were reported by stage.")
        pipeline.check_paper_assembly(original, revised)
        with self.assertRaisesRegex(pipeline.PipelineError, "outside the process account"):
            pipeline.check_paper_assembly(original, revised.replace("## Provenance", "## Process"))
        with self.assertRaisesRegex(pipeline.PipelineError, "outside the process account"):
            pipeline.check_paper_assembly(original, revised.replace("The bound holds.", "The bound fails."))
        manuscript = "\\title{Title}\n\\begin{abstract}\nAbstract.\n\\end{abstract}\n\\section{Theorem}\nThe bound holds.\n\\section{Provenance}\nOld account.\n\\end{document}\n"
        report = "FAIL\nFinding P3: BLOCKING\nLocation: paper.tex:8\nFix account.\n"
        self.assertTrue(pipeline.repairable_paper_findings(report, manuscript, "Posting\n"))
        self.assertFalse(pipeline.repairable_paper_findings(report.replace(":8", ":7"), manuscript, "Posting\n"))
        self.assertFalse(pipeline.repairable_paper_findings(report.replace(":8", ":6"), manuscript, "Posting\n"))
        manuscript = manuscript.replace("\\end{document}", "\\subsection{Checks}\n"
                                        "Build status.\n\\section{Appendix}\n\\end{document}")
        self.assertFalse(pipeline.repairable_paper_findings(report.replace(":8", ":10"), manuscript, "Posting\n"))
        with self.assertRaisesRegex(pipeline.PipelineError, "outside the process account"):
            pipeline.check_paper_assembly(original + "\n### Mathematics\n\nA bound.\n",
                                          revised + "\n### Mathematics\n\nA different bound.\n")
        self.assertFalse(pipeline.repairable_paper_findings(report.replace(":8", ":11"), manuscript, "Posting\n"))

    def test_package_rebuild_removes_stale_files(self):
        folder = self.config.folder("paper")
        (folder / "package").mkdir(parents=True)
        (folder / "package/old.txt").write_text("stale")
        (folder / "paper.tex").write_text("source")
        (folder / "paper.pdf").write_bytes(b"new pdf")
        pipeline.Pipeline(self.config).package_paper(folder)
        self.assertEqual(sorted(p.name for p in (folder / "package").iterdir()), ["paper.pdf", "paper.tex"])
        self.assertEqual((folder / "package-files.md").read_text(),
                         "# Posting package files\n\n- `paper.tex`\n- `paper.pdf`\n")

    def test_failed_recompilation_blocks_existing_package(self):
        folder = self.config.folder("paper")
        (folder / "package").mkdir(parents=True)
        (folder / "package/paper.pdf").write_bytes(b"old pdf")
        (folder / "package-files.md").write_text("# Posting package files\n\n- `paper.tex`\n- `paper.pdf`\n")
        (folder / "paper.tex").write_text("\\documentclass[11pt]{amsart}\n")
        (folder / "POSTING.md").write_text("Posting\n")
        job = pipeline.Job("paper", folder, folder, "", self.config.settings("paper"), True, (), ())
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1)):
            with self.assertRaisesRegex(pipeline.PipelineError, "pdflatex failed"):
                pipeline.compile_paper(job)
        self.assertFalse((folder / "package/paper.pdf").exists())
        self.assertIn("blocked", (folder / "RELEASE-BLOCKED.md").read_text().lower())
        self.assertNotIn("`paper.pdf`", (folder / "package-files.md").read_text())

    def test_paper_stages_citation_ledger(self):
        cfg = pipeline.Config(self.data | {"steps": ["paper"]}, self.base)
        ledger = cfg.folder("citefinal") / "citations-final.md"
        ledger.parent.mkdir(parents=True)
        ledger.write_text(
            "Lines refer to previous/assembled-v15.md.\n\n"
            "| Line | Status | Fetched URL | Citation and evidence |\n"
            "| --- | --- | --- | --- |\n"
            "| 92 | Confirmed | https://example.org/book | The proof confirms the estimate. |\n"
            "| 202 | Removed | - | Superseded by the replacement recorded at line 92. |\n"
        )
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("## Cyclotomic estimates\n\nSee <https://example.org/book>.\n")
        runner = pipeline.Pipeline(cfg)
        job, = runner.jobs("paper")
        runner.stage(job, {})
        released = (job.folder / "citations-final.md").read_text()
        self.assertIn("| Paper section | Status | Fetched URL | Citation and evidence |", released)
        self.assertIn("| Cyclotomic estimates | Confirmed | https://example.org/book |", released)
        self.assertIn("| — | Removed | - | Superseded by the replacement described in the ledger. |", released)
        self.assertNotIn("previous/assembled-v15.md", released)
        self.assertIn("| 92 | Confirmed", ledger.read_text())
        self.assertIn("citations-final.md", (pipeline.TASKS / "posting-skeleton.md").read_text())

    def test_paperfix_only_repairs_localized_findings_and_rechecks_once(self):
        cfg = pipeline.Config(self.data | {"steps": ["paper"]}, self.base)
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("## The theorem\n\nFor positive integers the bound holds.\n")
        runner = pipeline.Pipeline(cfg)
        paper, check = (cfg.folder(step) for step in ("paper", "papercheck"))
        block = paper / "RELEASE-BLOCKED.md"

        for scenario in ("pass", "fixed", "still failing", "mixed", "missing location", "out of range"):
            with self.subTest(scenario=scenario):
                calls = []
                checked_bodies = []
                route_status = "Route axiom check: not run by this pipeline."
                supported = "The generated exposition is based on dependency extraction and scripted checks."
                unsupported = "Optional material was checked against a 15% target."

                def provenance(job, *, include_route):
                    posting = job.folder / "POSTING.md"
                    summary = supported if include_route else unsupported
                    with posting.open("a") as stream:
                        stream.write(f"\n### AI disclosures\n\n| Provenance | {summary} |\n")

                def worker(job):
                    calls.append(job.step)
                    result = self.fake_runner(job)
                    if job.step == "paperfix":
                        self.write_paper_fields(job, title="A bound for positive integers",
                                                abstract="For positive integers the bound holds.")
                        provenance(job, include_route=True)
                    elif job.step == "paper":
                        provenance(job, include_route=scenario == "pass")
                    elif job.step == "papercheck":
                        lines = (check / "paper.tex").read_text().splitlines()
                        posting = (check / "POSTING.md").read_text()
                        self.assertNotIn(route_status, "\n".join(lines))
                        self.assertIn(route_status, (check / "facts.md").read_text())
                        self.assertIn("Sources and checking", "\n".join(lines))
                        self.assertIn("- `paper.pdf`\n", (check / "package-files.md").read_text())
                        field = next(i for i, line in enumerate(posting.splitlines(), 1)
                                     if line.startswith("| Provenance |"))
                        repaired = calls.count("papercheck") == 2
                        package_pdf = paper / "package/paper.pdf"
                        self.assertEqual(package_pdf.read_bytes(), b"%PDF-repaired" if repaired else b"%PDF-release")
                        checked_bodies.append(lines[lines.index("% Begin converted assembly") + 1:])
                        if scenario == "pass" or scenario == "fixed" and repaired:
                            self.assertNotIn(unsupported, posting)
                            self.assertIn(supported, posting.splitlines()[field - 1])
                            report = "PASS\n"
                        else:
                            title = next(i for i, line in enumerate(lines, 1) if line.startswith(r"\title{"))
                            abstract = lines.index(r"\begin{abstract}") + 2
                            body = lines.index("% Begin converted assembly") + 2
                            ranges = f"paper.tex:{title}, paper.tex:{abstract}, POSTING.md:{field}"
                            if scenario == "out of range":
                                ranges += ", POSTING.md:999"
                            report = "FAIL\nFinding P1: BLOCKING\n"
                            if scenario != "missing location":
                                report += f"Location: {ranges}\n"
                            report += "Keep the hypothesis that the integers are positive.\n"
                            if scenario == "mixed":
                                report += f"Finding P2: MINOR\nLocation: paper.tex:{body}\nAdjust the heading.\n"
                        job.log.write_text("[codex] finished\n" + report)
                    return result

                def latex(command, *, cwd, **kwargs):
                    result = self.fake_pdflatex(command, cwd=cwd, **kwargs)
                    if cwd.parent == cfg.folder("paperfix"):
                        (cwd / "paper.pdf").write_bytes(b"%PDF-repaired")
                    return result

                with (patch.object(pipeline, "run_codex", side_effect=worker),
                      patch.object(subprocess, "run", side_effect=latex)):
                    if scenario in {"pass", "fixed"}:
                        runner.run(cfg.steps, force=["paper"])
                        self.assertEqual((check / "report.md").read_text(), "PASS\n")
                        self.assertFalse(block.exists())
                    else:
                        with self.assertRaisesRegex(pipeline.PipelineError, "papercheck: comparison failed"):
                            runner.run(cfg.steps, force=["paper"])
                        self.assertIn("Finding P1: BLOCKING", block.read_text())
                        self.assertTrue((paper / "POSTING.md").read_text().startswith("DO NOT POST: release blocked"))
                if scenario in {"fixed", "still failing", "mixed"}:
                    self.assertEqual(calls, ["paper", "papercheck", "paperfix", "papercheck"])
                    self.assertEqual(checked_bodies[0], checked_bodies[1])
                    self.assertIn(r"\title{A bound for positive integers}", (paper / "paper.tex").read_text())
                    self.assertIn("For positive integers the bound holds.", (paper / "POSTING.md").read_text())
                else:
                    self.assertEqual(calls, ["paper", "papercheck"])
                    self.assertIn(r"\title{A mathematical exposition}", (paper / "paper.tex").read_text())

    def test_notice_names_only_families_with_recorded_runs(self):
        cfg = self.panel_config(gate=["claude:example-medium"], settings={
            "notice_text": "This paper used {{model_families}}. {{lean_build_check}}",
        })
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Draft\n")
        cfg.planner.mkdir(parents=True)
        (cfg.planner / "units4.json").write_text("{}")

        failed = True

        def referee(job, blocked, readonly):
            if failed:
                job.log.write_text("The referee did not complete.")
                return 7
            events = [
                {"subtype": "init", "apiKeySource": "none"},
                {"type": "result", "subtype": "success", "result": "PASS\nThe proof checks out."},
            ]
            job.log.write_text("\n".join(json.dumps(event) for event in events))
            return 0

        missing = ("\n\nSome job manifests were missing or unreadable. "
                   "The model list reflects the available records.")
        build_sentence = " See Sources and checking for the scope of proof checking."
        openai_only = "This paper used OpenAI models via Codex." + build_sentence + missing
        paper = cfg.folder("paper")
        runner = pipeline.Pipeline(cfg)
        with (patch.object(pipeline, "run_codex", side_effect=self.fake_runner),
              patch.object(pipeline, "run_claude", side_effect=referee),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            runner.run(["paper"])
            self.assertEqual((paper / "notice.tex").read_text(), openai_only)
            with self.assertRaisesRegex(pipeline.PipelineError, "Claude exited 7"):
                runner.run(["gate"])
            self.assertEqual(runner.paper_notice(cfg.settings("paper"), runner.paper_facts()), openai_only)
            failed = False
            runner.run(["gate"])
            runner.run(["paper"])

        notice = "This paper used OpenAI models via Codex and Anthropic Claude models." + build_sentence + missing
        self.assertEqual((paper / "notice.tex").read_text(), notice)
        self.assertIn(notice, (paper / "paper.tex").read_text())
        gate_manifest = cfg.folder("gate-r1") / "claude:example-medium" / "step-manifest.json"
        gate_manifest.write_text("{invalid JSON")
        with (patch.object(pipeline, "run_codex", side_effect=self.fake_runner),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            runner.run(["paper"])
            self.assertIn(notice, (paper / "paper.tex").read_text())
            self.assertIn("WARNING: gate-r1/claude:example-medium: missing or unreadable execution manifest",
                          self.console.getvalue())
            gate_manifest.unlink()
            runner.run(["paper"], force=["paper"])
            self.assertEqual((paper / "notice.tex").read_text(), notice)
            (cfg.work / "example-costs.json").unlink()
            runner.run(["paper"])
            self.assertEqual((paper / "notice.tex").read_text(),
                             notice.replace(" and Anthropic Claude models", ""))

    def test_legacy_execution_records_use_only_recorded_backends(self):
        cfg = self.config
        for step, model in (("writer", "gpt-legacy"), ("why", "claude:legacy")):
            folder = cfg.folder(step)
            folder.mkdir(parents=True)
            (folder / "step-manifest.json").write_text(json.dumps({
                "execution": {"model": model, "status": "ok"},
            }))
        costs_path = cfg.work / "example-costs.json"
        costs_path.write_text(json.dumps({"target": cfg.target, "jobs": [
            {"step": "related", "model": "gpt-older", "status": "ok"},
        ]}))
        runner = pipeline.Pipeline(cfg)
        engine = cfg.settings("paper")
        notice = runner.paper_notice(engine, runner.paper_facts())
        self.assertIn("using OpenAI models via Codex and unknown.", notice)

        costs = json.loads(costs_path.read_text())
        costs["jobs"].append({"step": "lit", "model": "gpt-misleading", "backend": "claude", "status": "ok"})
        costs_path.write_text(json.dumps(costs))
        notice = runner.paper_notice(engine, runner.paper_facts())
        self.assertIn("using OpenAI models via Codex and Anthropic Claude models and unknown.", notice)

        runner.save_costs()
        self.assertEqual({row["step"]: row["backend"] for row in json.loads(costs_path.read_text())["jobs"]},
                         {"writer": "unknown", "why": "unknown", "related": "unknown", "lit": "claude"})


    def test_paper_closing_disclosure_distinguishes_completed_and_unverified_checks(self):
        cfg = pipeline.Config(self.data | {
            "notice_text": "Generated by {{model_families}}. {{lean_build_check}}",
        }, self.base)
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Draft\n")
        paper = cfg.folder("paper")
        def build_and_write(job):
            code = self.fake_runner(job)
            if job.step == "build-and-plan":
                (cfg.project / "PROVENANCE.md").write_text(
                    f"Root declaration: Demo.root\nRoot build: {build_status}\n{exit_record}"
                )
                (cfg.project / "root-axioms.log").write_text(axiom_output)
            return code

        runner = pipeline.Pipeline(cfg)
        with (patch.object(pipeline, "run_codex", side_effect=build_and_write),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            for build_status, exit_record, axiom_output, expected in (
                ("not run", "", "", "does not establish a completed check"),
                ("succeeded", "Root axiom command exit: 0\n", "'Demo.root' does not depend on any axioms\n",
                 "A proof assistant checked the formal proof of the theorem."),
                ("succeeded", "Root axiom command exit: 1\n", "",
                 "did not establish that this proof uses only standard assumptions"),
                ("succeeded", "", "", "did not establish that this proof uses only standard assumptions"),
                ("failed", "", "", "does not establish a completed check"),
            ):
                with self.subTest(build=build_status, exit_record=exit_record):
                    runner.run(["build-and-plan", "paper"], force=["build-and-plan"])
                    notice = (
                        "Generated by OpenAI models via Codex. See Sources and checking for the scope of proof checking."
                        + "\n\nSome job manifests were missing or unreadable. "
                        "The model list reflects the available records."
                    )
                    self.assertEqual((paper / "notice.tex").read_text(), notice)
                    tex = (paper / "paper.tex").read_text()
                    self.assertIn(notice, tex)
                    self.assertIn(expected, tex.split(r"\label{sources-and-checking}")[-1])
                    self.assertNotIn("Root axiom check:", tex)

    def test_paper_discloses_root_checks_from_build_records(self):
        cfg = self.config
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Draft\n")
        paper = cfg.folder("paper")
        def build_and_write(job):
            code = self.fake_runner(job)
            if job.step == "build-and-plan":
                (cfg.project / "PROVENANCE.md").write_text(
                    "- **Root declaration:** `Demo.root`.\r\n"
                    "1. **Root build: succeeded.**\r\n"
                    "- Root axiom command exit: `0`.\r\n"
                )
                (cfg.project / "root-axioms.log").write_text(
                    "CheckRoot.lean:2:0: info: 'Demo.root' depends on axioms: [propext, Classical.choice, Quot.sound]\n"
                )
            return code

        def check_disclosure(build, axioms):
            for status in (f"Root build: {build}.", f"Root axiom check: {axioms}."):
                self.assertIn(f"- {status}\n", (paper / "facts.md").read_text())
                active = "\n".join(line for line in (paper / "paper.tex").read_text().splitlines()
                                   if not line.startswith("%"))
                self.assertNotIn(status, active)
                self.assertNotIn(status, (paper / "POSTING.md").read_text())
            checking = active.split(r"\label{sources-and-checking}")[-1]
            expected = ("A proof assistant checked the formal proof" if build == "succeeded"
                        else "does not establish a completed check")
            self.assertIn(expected, checking)

        runner = pipeline.Pipeline(cfg)
        with (patch.object(pipeline, "run_codex", side_effect=build_and_write),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            runner.run(["paper"])
            check_disclosure("not rebuilt by this pipeline", "not run by this pipeline")
            runner.run(["build-and-plan", "paper"])
            check_disclosure("succeeded", "completed (standard axioms only)")
            self.assertEqual((paper / "paper.pdf").read_bytes(), b"%PDF-release")

    def test_paper_ignores_build_and_axioms_from_a_foreign_root(self):
        cfg = self.config
        cfg.project.mkdir(parents=True)
        (cfg.project / "PROVENANCE.md").write_text("Root declaration: Other.root\nRoot build: succeeded\n")
        (cfg.project / "root-axioms.log").write_text("'Demo.root' depends on axioms: [sorryAx]\n")
        facts = pipeline.Pipeline(cfg).paper_facts()
        self.assertIn("- Root build: not rebuilt by this pipeline.\n", facts)
        self.assertIn("- Root axiom check: not run by this pipeline.\n", facts)

    def test_paper_maps_build_not_run_to_not_rebuilt(self):
        cfg = self.config
        cfg.project.mkdir(parents=True)
        (cfg.project / "PROVENANCE.md").write_text("Root declaration: Demo.root\nRoot build: not run\n")
        facts = pipeline.Pipeline(cfg).paper_facts()
        self.assertIn("- Root build: not rebuilt by this pipeline.\n", facts)
        self.assertIn("- Root axiom check: not run by this pipeline.\n", facts)

    def test_paper_gives_failed_build_precedence_over_axiom_reports(self):
        cfg = self.config
        cfg.project.mkdir(parents=True)
        provenance = cfg.project / "PROVENANCE.md"
        (cfg.project / "root-axioms.log").write_text("'Demo.root' depends on axioms: [sorryAx]\n")
        for claimed in ("failed", "completed (axioms reported)"):
            with self.subTest(claimed=claimed):
                provenance.write_text(
                    f"Root declaration: Demo.root\nRoot build: failed\nRoot axiom check: {claimed}\n"
                )
                facts = pipeline.Pipeline(cfg).paper_facts()
                self.assertIn("- Root build: build failed.\n", facts)
                self.assertIn("- Root axiom check: not run by this pipeline.\n", facts)
                self.assertNotIn("sorryAx", facts)
        provenance.write_text("Root declaration: Demo.root\n- **Root build:** yes.\n")
        facts = pipeline.Pipeline(cfg).paper_facts()
        self.assertIn("- Root build: not rebuilt by this pipeline.\n", facts)
        self.assertIn("WARNING: unparseable Root build", self.console.getvalue())

    def test_paper_checks_the_actual_axiom_transcript(self):
        cfg = self.config
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Draft\n")
        cfg.project.mkdir(parents=True)
        (cfg.project / "PROVENANCE.md").write_text(
            "Root declaration: Demo.root\nRoot build: succeeded\n"
            "Root axiom check: completed (standard axioms only)\nRoot axiom command exit: 0\n"
        )
        transcript = cfg.project / "root-axioms.log"
        manifest = cfg.folder("build-and-plan") / "step-manifest.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"axiom_log_after_ns": 1, "execution": {"status": "ok"}}))
        runner = pipeline.Pipeline(cfg)
        for axiom in ("sorryAx", "Demo.extra"):
            with self.subTest(axiom=axiom):
                transcript.write_text(f"Check.lean:2:0: info: 'Demo.root' depends on axioms: [propext,\n {axiom}]\n")
                with self.assertRaisesRegex(pipeline.PipelineError, f"paper: Unexpected root axioms: {axiom}"):
                    runner.run(["paper"])
                facts = (cfg.folder("paper") / "facts.md").read_text()
                self.assertIn("Root axiom check: completed (sorryAx or nonstandard axioms).", facts)
                self.assertIn(f"Unexpected root axioms: {axiom}.", facts)
                notice = (cfg.folder("paper") / "notice.tex").read_text()
                self.assertNotIn(axiom, notice)
                self.assertIn("See Sources and checking for the scope of proof checking.", notice)
                self.assertEqual(self.calls, [])
        transcript.write_text("'Other.root' does not depend on any axioms\n")
        self.assertIn("- Root axiom check: failed.\n", runner.paper_facts())
        transcript.write_text("'Demo.root' does not depend on any axioms\n")
        with (patch.object(pipeline, "run_codex", side_effect=self.fake_runner),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            runner.run(["paper"])
        tex = (cfg.folder("paper") / "paper.tex").read_text()
        self.assertIn("Root axiom check: completed (no axioms reported).",
                      (cfg.folder("paper") / "facts.md").read_text())
        self.assertIn("A proof assistant checked the formal proof", tex.split(r"\label{sources-and-checking}")[-1])
        self.assertNotIn("Root axiom check:", tex)

    def test_nonzero_axiom_exit_rejects_valid_diagnostic(self):
        cfg = self.config
        cfg.project.mkdir(parents=True)
        (cfg.project / "PROVENANCE.md").write_text(
            "Root declaration: Demo.root\nRoot build: succeeded\nRoot axiom command exit: 1\n")
        (cfg.project / "root-axioms.log").write_text("'Demo.root' does not depend on any axioms\n")
        manifest = cfg.folder("build-and-plan") / "step-manifest.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"axiom_log_after_ns": 1, "execution": {"status": "ok"}}))
        self.assertIn("- Root axiom check: failed.\n", pipeline.Pipeline(cfg).paper_facts())

    def test_stale_axiom_log_is_rejected(self):
        cfg = self.config
        cfg.project.mkdir(parents=True)
        (cfg.project / "PROVENANCE.md").write_text(
            "Root declaration: Demo.root\nRoot build: succeeded\nRoot axiom command exit: 0\n")
        transcript = cfg.project / "root-axioms.log"
        transcript.write_text("'Demo.root' does not depend on any axioms\n")
        manifest = cfg.folder("build-and-plan") / "step-manifest.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"axiom_log_after_ns": transcript.stat().st_mtime_ns,
                                        "execution": {"status": "ok"}}))
        runner = pipeline.Pipeline(cfg)
        self.assertIn("- Root axiom check: failed.\n", runner.paper_facts())
        os.utime(transcript, ns=(transcript.stat().st_atime_ns, transcript.stat().st_mtime_ns + 1_000_000_000))
        self.assertIn("- Root axiom check: completed (no axioms reported).\n", runner.paper_facts())

    def test_paper_preflight_lints_prose_and_writes_all_offending_lines(self):
        cfg = pipeline.Config(self.data | {"provenance_allowlist": ["manual verification appendix"]}, self.base)
        source = cfg.folder("writer") / "assembled.md"
        source.parent.mkdir(parents=True)
        safe = (
            'Proved by the author of [Smith 2019]. Illustrated by a human-readable log.\n'
            'Compare "Hand-checking proofs" [Smith 2019] and the manual verification appendix.\n'
            'See [Smith](https://example.org/smith "Hand check of an identity").\n'
            'Compare Lean.Meta.manually with `Lean.Meta.manually`, ``checked by hand``, or \\texttt{Verified manually}.\n'
            '\n```lean\n-- verified manually\n```\n'
            '\nReferences\n----------\n- Smith. Manual verification.\n'
            '\n## Appendix\nA later section.\n'
        )
        source.write_text(safe + "The result was hand-verified.\nManual inspection followed.\n")
        runner = pipeline.Pipeline(cfg)
        report = cfg.folder("paper") / "assembly-provenance-lint.txt"
        with self.assertRaisesRegex(pipeline.PipelineError, "paper: assembled.md:.*hand-verified"):
            runner.run(["paper"])
        self.assertEqual(self.calls, [])
        self.assertIn(": The result was hand-verified.\n", report.read_text())
        self.assertIn(": Manual inspection followed.\n", report.read_text())
        self.assertNotIn("Smith", report.read_text())
        source.write_text(safe)
        with (patch.object(pipeline, "run_codex", side_effect=self.fake_runner),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            runner.run(["paper"])
        self.assertFalse(report.exists())
        self.assertEqual((cfg.folder("paper") / "paper.pdf").read_bytes(), b"%PDF-release")

    def test_paper_lints_manuscript_and_posting_handoff(self):
        cfg = self.config
        module = cfg.archive / "Demo" / "Module.lean"
        module.parent.mkdir(parents=True)
        module.write_text("".join(f"theorem {name} : True := trivial\n"
                                  for name in ("VLen", "VWin", "Lemma_K", "archive_lemma")))
        writer = cfg.folder("writer")
        writer.mkdir(parents=True)
        (writer / "assembled.md").write_text("Draft\n")
        paper = cfg.folder("paper")
        (writer / "assembled.md").write_text(
            "## Notation\n\n| Symbol | Meaning |\n| --- | --- |\n"
            "| `VLen` | length of a vector |\n\n## Proof\n\n"
            "The proof uses `VLen`. `VWin` denotes the vector window. It invokes `Lemma_K`. "
            "It uses `math.Demo.bound`, `nat.add`, and `archive_lemma`. "
            "See `Archive.lean:42` in `lean.tar.gz`. "
            "The verdict is `PASS`.\n\n## References\n\nSmith, Manual verification.\n"
        )
        bad_output = None

        def write_paper(job):
            code = self.fake_runner(job)
            if bad_output == "paper.tex":
                self.write_paper_fields(job, abstract="Verified MANUALLY.")
            elif bad_output:
                posting = job.folder / bad_output
                posting.write_text(posting.read_text() + "\n## Notes\n\nVerified MANUALLY.\n")
            return code

        runner = pipeline.Pipeline(cfg)
        with (patch.object(pipeline, "run_codex", side_effect=write_paper),
              patch.object(subprocess, "run", side_effect=self.fake_pdflatex)):
            for bad_output in ("paper.tex", "POSTING.md"):
                with self.subTest(bad_output=bad_output):
                    # The abstract is shared, so a bad abstract can flag both files.
                    with self.assertRaisesRegex(pipeline.PipelineError,
                                                rf"paper: {re.escape(bad_output)}:\d+: prohibited provenance wording"):
                        runner.run(["paper"])
                    self.assertFalse((paper / "paper.pdf").exists())
            bad_output = None
            runner.run(["paper"])
        self.assertEqual((paper / "paper.pdf").read_bytes(), b"%PDF-release")
        self.assertEqual(re.findall(r"paper\.tex:\d+: Lean identifier '([^']+)'", self.console.getvalue()),
                         ["Lemma_K", "math.Demo.bound", "nat.add", "archive_lemma"])

    def test_release_lint_indexes_declarations_across_the_archive(self):
        cfg = self.config
        module = cfg.archive / "Nested" / "Support.lean"
        module.parent.mkdir(parents=True)
        module.write_text(
            "theorem VLen : True := trivial\nlemma support.lower_bound : True := trivial\n"
            "def lt_irrefl := True\nstructure LemmaK where\n  bound : Nat\n"
            "abbrev alias := Nat\ninstance support.namedInstance : Inhabited Nat := inferInstance\n"
            "class IsWindow where\n  width : Nat\ninductive support.windowKind where\n  | first\n"
            "namespace outer.inner\nsection\ndef scopedName := Nat\nend\nend outer.inner\n"
            "def paper.tex := Nat\ntheorem HTTP : True := trivial\n"
            "/- lemma comment_lie : True := trivial -/\n"
        )
        runner = pipeline.Pipeline(cfg)
        job, = runner.jobs("paper")
        job.folder.mkdir(parents=True)
        markdown = job.folder / "POSTING.md"
        markdown.write_text(
            "| Symbol | Meaning |\n| --- | --- |\n| `windowKind` | Window classification |\n\n"
            "We use `VLen`, `support.lower_bound`, `lower_bound`, `lt_irrefl`, `alias`, "
            "`support.namedInstance`, `outer.inner.scopedName`, `support.windowKind`, and `IsWindow`. "
            "The proof uses `windowKind`, `paper.tex`, `HTTP`, `comment_lie`, and `unknown`. "
            "`IsWindow` denotes the window predicate.\n"
        )
        tex = job.folder / "paper.tex"
        tex.write_text(r"We use \texttt{LemmaK}. \texttt{lt\_irrefl} states irreflexivity." + "\n")

        def warnings():
            return re.findall(r"Lean identifier '([^']+)'", runner.lint_job_outputs(job, [markdown, tex]))

        expected = ["VLen", "support.lower_bound", "lower_bound", "lt_irrefl", "alias",
                    "support.namedInstance", "outer.inner.scopedName", "support.windowKind", "IsWindow", "LemmaK"]
        self.assertEqual(warnings(), expected)
        module.unlink()
        self.assertEqual(warnings(), expected)

if __name__ == "__main__":
    unittest.main()
