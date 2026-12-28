"""Adversarial release controls exercised without live providers."""
import hashlib
import json
from datetime import date
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace as NS

import pytest

from test_portable_cli import TOOL
from test_release_review import paper_conventions, plan_review_run


@pytest.fixture(autouse=True)
def imports(monkeypatch):
    monkeypatch.syspath_prepend(str(TOOL / "src/engine"))


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def decision(tmp_path, monkeypatch):
    import review_revision as rr
    root = tmp_path / "release-review"
    folder = root / "v1"
    draft = folder / "inputs/manuscript.md"
    draft.parent.mkdir(parents=True)
    draft.write_text("Cancel the common factor.\n\n## About this document\nSeminar notes.")
    digest = hashlib.sha256(draft.read_bytes()).hexdigest()
    state = dict(version=1, review_policy=rr.REVIEW_POLICY, manuscript_sha256=digest, slots={}, hashes={})
    pointer = dict(version=1, review_policy=rr.REVIEW_POLICY, manuscript="v1/inputs/manuscript.md",
                   manuscript_sha256=digest, status="ready for owner", blockers=[], qualifications=[],
                   hashes={"v1/inputs/manuscript.md":digest})
    monkeypatch.setattr(rr, "axiom_blocker", lambda *_: None)

    def read():
        pointer["hashes"]["v1/round.json"] = put(folder / "round.json", state)
        put(folder / "disposition.json", pointer)
        put(root / "current.json", pointer)
        return rr.checked_disposition(root)
    return folder, state, pointer, read


def test_unverifiable_cannot_be_waived(decision):
    import review_revision as rr
    folder, state, record, read = decision
    digest = put(folder / "inputs" / rr.CITATIONS, dict(citations=[
        dict(status="UNVERIFIABLE", reference="R1", reason="source edition unavailable")]))
    record["hashes"]["v1/inputs/" + rr.CITATIONS] = state["hashes"][rr.CITATIONS] = digest
    record["owner_rulings"] = [dict(id="v1/citation/R1", decision="accept")]
    assert "v1/citation/R1: source edition unavailable" in read()["blockers"]


@pytest.mark.parametrize("decision", ["accept", "reject"])
def test_whole_math_repair(tmp_path, decision):
    import review_revision as rr
    tmp_path = tmp_path / "v1"
    (tmp_path / "inputs").mkdir(parents=True)
    (tmp_path / "inputs/manuscript.md").write_text("Cancel zero.\nAcknowledgments\n")
    row = dict(id="F1", group="F1", decision=decision, contested=False, classification="mathematical-error",
               line=1, quote="Cancel zero.")
    assert rr.repair_checks([row], {"F1":{"observation":"Invalid cancellation"}}, rr.REVIEW_POLICY) == {"F1"}
    verdict = dict(resolved=True, repair_quote="Acknowledgments")
    assert not rr.confirms_repair(verdict, "Cancel zero.\nAcknowledgments\nThanks.\n", False, row, tmp_path, {})


@pytest.mark.parametrize("body,role", [("PROOF CORRECT\nNO FINDINGS","adversarial"),
                                       ("NO FINDINGS","journal"), ("Reject. The proof divides by zero.\nNO FINDINGS","journal")])
def test_empty_or_contradictory_reader(decision, body, role):
    folder, state, record, read = decision
    path = folder / "reader/report.md"
    path.parent.mkdir()
    path.write_text("# reader\n\nManuscript SHA-256: " + state["manuscript_sha256"] + "\nReviewer: local\n\n" + body)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    state["slots"]["reader"] = dict(role=role, status="complete", report_sha256=digest)
    record["hashes"]["v1/reader/report.md"] = digest
    state["findings_format"] = 2
    assert read()["status"] == "held"


def test_internal_mathematical_hold(decision):
    folder, state, _, read = decision
    state["internal_gate"] = dict(status="max-rounds", verdict="FAIL", round=1,
                                  open_findings={"r1/journal/M1":"MATH-FIX"})
    assert any("r1/journal/M1" in reason for reason in read()["blockers"])


@pytest.mark.parametrize("agent,tty", [(False,False),(True,True)])
def test_owner_terminal(decision, monkeypatch, agent, tty):
    import package_export as pkg
    folder, state, record, read = decision
    read()
    pipe = NS(run_dir=folder.parents[1], plan={})
    args = NS(version=1, sha256=record["manuscript_sha256"], public_url=[], output_license=None,
              disposition_sha256=hashlib.sha256((folder / "disposition.json").read_bytes()).hexdigest())
    monkeypatch.setattr(sys.stdin,"isatty",lambda: tty)
    if agent:
        monkeypatch.setenv("LEAN_EXPOSITION_AGENT","1")
    with pytest.raises(pkg.PipelineError, match="terminal|agent session"):
        pkg.approve_release(pipe, args)


@pytest.mark.parametrize("text", ["We use the reduction of @smith2020.", "See Smith, ‘Groups’ (2020), for the reduction.",
                                  r"We use \citep{smith2020} here."])
def test_citation_forms(text):
    from citation_inventory import inventory
    rows = inventory(text,text)["occurrences"]
    assert len(rows) == 1 and rows[0]["hold"]


def test_annotation_documentary_evidence(tmp_path):
    import owner_decisions as owner
    path = tmp_path / "review-history/invocations/note.md"
    path.parent.mkdir(parents=True)
    path.write_text("A private annotation.")
    claim = "Editor read the proof."
    today = str(date.today())
    receipt = tmp_path / "receipt.json"
    pin = put(receipt, dict(id="human-review", claim=claim, checked_by="Editor", checked_on=today, valid_through=today,
              evidence=dict(path=str(path),sha256=hashlib.sha256(path.read_bytes()).hexdigest())))
    with pytest.raises(owner.PipelineError,match="private|handoff"):
        owner.verify_receipt("human-review",dict(receipt=dict(path=str(receipt),sha256=pin),wording=claim))


def test_unbound_owner_form(tmp_path):
    import owner_interview as oi
    args = NS(command="owner-ruling-form", form=tmp_path/"ruling.json", id="v1/journal-1/F1", reason="Attention",
              decision="reject", owner="Editor", quote=None, run_id=None)
    with pytest.raises(oi.PipelineError, match="held run"):
        oi.execute(args,tmp_path/"state",None)


def test_legacy_release(decision):
    import package_export as pkg
    folder, _, record, read = decision
    read()
    with pytest.raises(pkg.PipelineError, match="current release"):
        pkg.release_files(folder.parent, record)


def test_saved_ready_with_adverse_proof(decision):
    folder,state,record,read = decision
    path = folder / "proof/report.md"
    path.parent.mkdir()
    path.write_text("# proof\n\nManuscript SHA-256: "+state["manuscript_sha256"]+"\nReviewer: local\n\nPROOF WRONG\nF1: Division by zero.\n")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    state["slots"]["proof"] = dict(role="adversarial",status="complete", report_sha256=digest)
    record["hashes"]["v1/proof/report.md"] = digest
    assert any("PROOF WRONG" in reason for reason in read()["blockers"])


def test_uncapped_live_admission(tmp_path):
    from attempts import Attempts, RunPaused
    put(tmp_path/"plan.json", {"review_workflow":{"max_rounds":3}})
    ledger = Attempts(tmp_path,1,None)
    assert ledger.admit([]) == {}
    with pytest.raises(RunPaused, match="call cap"):
        ledger.admit([NS(name="proof",engine=template())])


def template():
    from model_config import Model
    return Model("template","uncontrolled","high","unknown",(sys.executable,))


def test_template_billing(tmp_path):
    from attempts import required_login, RunPaused
    with pytest.raises(RunPaused,match="billing"):
        required_login(template(),"literature",tmp_path)


def test_freeze_custom_config(tmp_path, monkeypatch):
    cli,run = plan_review_run(tmp_path,monkeypatch)
    original = (tmp_path/"models.toml").read_bytes()
    (tmp_path/"models.toml").unlink()
    result = cli("estimate",run.name,check=False)
    assert result.returncode == 0 and (run/"models.toml").read_bytes() == original


def test_model_family_alias():
    from model_config import ModelConfig
    parse = object.__new__(ModelConfig)
    parse.refuse_api_key = True
    def family(name):
        return parse.parse_model("reader",dict(backend="claude",model=name,family=name)).family
    assert family("example-medium") == family("claude-example-medium")


def test_email_scan():
    from package_export import inspect_public, PipelineError
    with pytest.raises(PipelineError,match="contact|email"):
        inspect_public({"report.md":b"Ask someone@example.org."},set(),set())
    inspect_public({"report.md":b"Write to mailto:public@example.org."},{"mailto:public@example.org"},set())


@pytest.mark.parametrize("leak", [
    "/Users/reader/notes.md", "/home/reader/notes.md", "/Volumes/Review/notes.md",
    "/tmp/session/notes.md", "_Scratch/session/notes.md", ".wt/branch/notes.md",
    "worktrees/branch/notes.md", "pipeline-work-example", "proof-checker-Orchid",
])
def test_public_export_denies_workspace_leaks(leak):
    from package_export import inspect_public, PipelineError
    inspect_public({"report.md": b"See the cross-reference in analysis/root-coverage.md."}, set(), set())
    with pytest.raises(PipelineError, match="Suspect local path.*report.md"):
        inspect_public({"report.md": f"See {leak}.".encode()}, set(), set())


def test_linked_json_temp(tmp_path):
    from portable_build import write_json
    sentinel = tmp_path/"secret"
    sentinel.write_text("intact")
    (tmp_path/"plan.tmp").symlink_to(sentinel)
    write_json(tmp_path/"plan.json",{"ready":True})
    assert sentinel.read_text() == "intact"
    assert json.loads((tmp_path/"plan.json").read_bytes()) == {"ready":True}


def test_pending_credits(decision):
    folder,state,record,read = decision
    doc = folder / "inputs/manuscript.md"
    doc.write_text("## About this document\nCredits pending owner review.")
    digest = hashlib.sha256(doc.read_bytes()).hexdigest()
    record["manuscript_sha256"] = record["hashes"][record["manuscript"]] = state["manuscript_sha256"] = digest
    assert any("credits" in b.lower() for b in read()["blockers"])


def test_zsh_form_and_routing(tmp_path, monkeypatch):
    skill = (TOOL / "skills/explain/SKILL.md").read_text()
    setup, plan, *_ = re.findall(r"```sh\n(.*?)```", skill, re.S)
    launcher = tmp_path / "lean-exposition"
    launcher.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    launcher.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    for key in ("models", "no_accept", "front_matter"):
        monkeypatch.delenv(key, raising=False)
    inputs = 'root=Foo\nform="owner file"\nprofile=mixed\nbackend=codex\nstate_dir="custom state"\n'
    result = subprocess.check_output(["zsh", "-ec", setup + inputs + plan], text=True)
    assert result.splitlines() == ["--state-dir", "custom state", "plan", "--project", ".", "--root", "Foo",
                                  "--owner-decisions", "owner file", "--profile", "mixed", "--backend", "codex"]


@pytest.mark.parametrize(("cap_required", "label"), [(False, "unlimited"), (True, "approval required")])
def test_release_quote(capsys, cap_required, label):
    from estimate import show_estimate_summary
    show_estimate_summary(dict(calls=(1,2),seconds=(1,2),input_tokens=(1,2),output_tokens=(1,2),
                          call_cap=None,call_cap_required=cap_required,time_cap=None,profile="mixed",prior_attempts=0,
                          unknown_usage_attempts=0,release_first_round={"proof":2}))
    quote = capsys.readouterr().out.lower()
    assert "edition" in quote and "collateral" in quote
    assert f"call cap: {label}" in quote


def test_codex_read_boundary(tmp_path):
    from model_backends import isolated_codex_command
    from model_config import Model
    job = NS(step="grade", cwd=tmp_path/"grade", write=True,model="m",effort="high",engine=Model("codex","m","high","x"))
    cmd = isolated_codex_command(job, [tmp_path / "private"], [])
    assert any('":root"="deny"' in arg for arg in cmd) and "--ignore-user-config" in cmd


def test_install_prerequisite():
    install = (TOOL/"docs/GUIDE.md").read_text().split("## Plan")[0]
    assert "lakefile.toml" in install and "lakefile.lean" in install


def test_generation_editorial_binding(tmp_path):
    from review_history import History, sha, encoded
    directory = tmp_path / "v1"
    folder = directory / "qualifications-test"
    packet = dict(prompt="Proposals follow.\n[]", inputs={"manuscript.md":"abc"})
    put(folder/"result.json",dict(attempt=2,packet=packet,result=[]))
    put(folder/"reply-2.json",dict(dispatch_inputs=packet["inputs"], prompt_sha256=sha(packet["prompt"].encode()),
                    attempt=2,packet=packet,run=tmp_path.name,job="release-v1-evidence-example/qualifications-test"))
    (folder/"reply-2.raw").write_bytes(b"[]")
    events = []
    history = NS(run=tmp_path,seen={},refs=lambda p:{str(p):"x"},digest=lambda p:sha(p.read_bytes()),
                 emit=lambda version,stage,refs,data: events.append(data))
    History.editorial(history,directory,dict(version=1,evidence_generation="example"),NS(version=1,digest="abc"))
    assert events[0]["binding"] == "manifest-verified"


def test_retry_qualification_agrees_with_summary(tmp_path, monkeypatch):
    cli, run = plan_review_run(tmp_path, monkeypatch, sections_per_example=0, mixed_external=True, legacy=False,
                               plan_options=("--call-cap", "60"))
    monkeypatch.setenv("NO_FINDINGS", "1")
    draft = tmp_path / "paper.md"
    draft.write_text(paper_conventions("The new summand completes the step.\nExternal application unverified by this build.\n\n## About this document\nSeminar notes.\n"))
    for program in (tmp_path / "bin").iterdir():
        code = program.read_text().replace('if "Adversarial mathematical review" in task:\n    result =',
             '''if os.getenv("QUALIFY") and cold:
    result = "F1: [nonmathematical] At line 2: External application unverified by this build."
if "Adversarial mathematical review" in task:
    result =''').replace('if task.startswith("Adjudicate"):', '''if task.startswith("Adjudicate") and os.getenv("QUALIFY"):
    originals = json.loads(Path("findings.json").read_bytes())
    reply(json.dumps([dict(id=k, group=k, decision="qualification", classification="style",
        line=2, quote="External application unverified by this build.", reason="The limitation is disclosed.",
        evidence="Stated scope at line 2", edit="Retain the disclosure", contested=False) for k in originals]))
if task.startswith("Adjudicate"):''').replace('reply(result)\n',
        'reply(result.replace("**PROOF CORRECT**","MISSING") if os.getenv("PARK") else result)\n')
        program.write_text(code)
    first = cli("review", run.name, "--manuscript", draft, PARK="1")
    assert "Parked" in first.stdout
    second = cli("review", run.name, "--retry-evidence", QUALIFY="1")
    assert "ready for owner" in second.stdout
    ledger = json.loads((run / "findings-ledger.json").read_bytes())
    for slot in (1, 2):
        key = f"v1/cold_read-{slot}/F1"
        assert ledger["issues"][key]["status"] == "qualified"
        unresolved = (run / "SUMMARY.md").read_text().split("## Unresolved")[1].split("## Owner decisions")[0]
        assert key not in unresolved


def test_distribution_license():
    license_text = (TOOL / "LICENSE").read_text()
    assert "Copyright (c) 2026" in license_text
    assert "Permission is hereby granted, free of charge" in license_text
    assert "THE SOFTWARE IS PROVIDED" in license_text


def test_single_character_pandoc_key():
    from citation_inventory import inventory
    source = "We apply @A."
    assert [(r["key"], r["passage"]) for r in inventory(source, source)["occurrences"]] == [("A", "@A")]


def test_proof_assessment_requires_a_passage():
    from release_review import reader_hold
    manuscript = "Summing the recurrence cancels all the internal terms."
    assessment = ("PROOF CORRECT\nRecommendation: accept\n"
                  "Central proof step: The cancellation follows by telescoping the recurrence.\n"
                  "Passage: {}\nNO FINDINGS")
    assert reader_hold(assessment.format("."), "adversarial", manuscript)
    assert reader_hold(assessment.format(manuscript), "adversarial", manuscript) is None


def test_adverse_proof_without_numbered_findings_retains_the_objection():
    from release_review import reader_hold, unlisted_reader_prose
    passage = "Summing the recurrence cancels all the internal terms."
    body = ("PROOF HAS A FIXABLE GAP\nRecommendation: accept\n"
            "Central proof step: The cancellation follows by telescoping the recurrence.\n"
            f"Passage: {passage}\nNO FINDINGS")
    assert reader_hold(body, "adversarial", passage) is None
    assert unlisted_reader_prose(body, "adversarial", []) == body


def test_reader_can_quote_an_adverse_word():
    from release_review import reader_hold
    passage = "This example shows why dividing by zero is invalid."
    body = ("PROOF CORRECT\nRecommendation: accept\n"
            "Central proof step: The example establishes the need for a nonzero denominator.\n"
            f"Passage: {passage}\nNO FINDINGS")
    assert reader_hold(body, "adversarial", passage) is None


def test_legacy_workflow_cannot_start_an_uncapped_review(tmp_path, monkeypatch):
    from test_portable_cli import planned
    cli, _ = plan_review_run(tmp_path, monkeypatch, mixed_external=True)
    run = planned(cli("plan", "--root", "tri_twice", "--profile", "mixed", "--legacy-workflow"))
    draft = tmp_path / "private.md"
    draft.write_text("The induction uses the upper summation limit.\n\n## About this document\nSeminar notes.\n")
    result = cli("review", run.name, "--manuscript", draft, check=False)
    assert result.returncode and "call cap" in result.stderr
    import sqlite3
    with sqlite3.connect(run / "attempts.sqlite") as db:
        assert db.execute("select count(*) from starts").fetchone() == (0,)


@pytest.mark.parametrize("role", ["writer", "review", "grade", "grade-keys", "audit", "audit2", "gate",
                                  "citecheck", "citefinal-recheck", "papercheck"])
def test_portable_codex_role_permissions(tmp_path, monkeypatch, role):
    """Inspect the permission profile sent through the ordinary portable dispatch."""
    import tomllib
    import model_backends
    from model_config import Model
    from portable_build import PortablePipeline
    from run_pipeline import Job

    engine = Model("codex", "test-model", "high", "codex")
    project = tmp_path / "build/project"
    project.mkdir(parents=True)
    staged = project / "Lemma.lean"
    staged.write_text("example : True := trivial")
    sibling = tmp_path / "jobs/sibling"
    sibling.mkdir(parents=True)
    sentinel = sibling / "report.md"
    sentinel.write_text("private grade")
    folder = tmp_path / "jobs" / role
    folder.mkdir()
    job = Job(role, folder, folder, "", engine, True, (), ())
    settings = {}

    def inspect(worker, command, **options):
        profile = next(arg for arg in command if arg.startswith("permissions.packet="))
        settings.update(tomllib.loads(profile)["permissions"]["packet"]["filesystem"])
        assert command[command.index("--cd") + 1] == str(folder)
        assert "--ignore-user-config" in command and "project_doc_max_bytes=0" in command
        return 0

    monkeypatch.setattr(model_backends, "run_command", inspect)
    attempts = NS(worker=lambda j: j, invoke=lambda j, dispatch: dispatch())
    pipeline = NS(environments={engine: {}}, attempts=attempts, config=NS(project=project))
    PortablePipeline.dispatch(pipeline, job, [sibling], [])
    assert settings[":root"] == "deny" and settings[":workspace_roots"] == "write"
    assert settings[str(staged.parent)] == "read" and settings[str(sentinel.parent)] == "deny"
    assert not any(Path(path) in sentinel.parents for path, mode in settings.items()
                   if path.startswith("/") and mode != "deny")


def test_drafted_gate_objection_survives_clean_release_panel(tmp_path, monkeypatch):
    import test_release_review as fixtures
    from test_portable_cli import template_models

    def models(directory, argv):
        delegate = tmp_path / "gate.py"
        delegate.write_text(
            "import os, sys\nfrom pathlib import Path\n"
            "stub, step, reply = sys.argv[1:]\n"
            "if step == 'gate':\n"
            "    Path(reply).write_text('FAIL\\nFinding G1: MATH-FIX\\nThe induction step needs a base case.')\n"
            "else:\n"
            "    os.execv(sys.executable, [sys.executable, '-B', stub, step, reply])\n")
        return template_models(directory, [*argv[:2], str(delegate), *argv[2:]])

    monkeypatch.setattr(fixtures, "template_models", models)
    cli, run = plan_review_run(tmp_path, monkeypatch, legacy=False,
                               plan_options=("--call-cap", "100", "--max-fix-rounds", "0", "--max-rounds", "1"))
    cli("run", run.name)
    cli("review", run.name, NO_FINDINGS="1")
    root = run / "release-review"
    gate = json.loads((root / "v1/round.json").read_bytes())["internal_gate"]
    assert gate["status"] == "max-rounds" and gate["open_findings"] == {"r1/stub/G1": "MATH-FIX"}
    assert "needs a base case" in (root / "v1/inputs/evidence/internal-gate/1/stub.md").read_text()
    current = json.loads((root / "current.json").read_bytes())
    assert current["status"] == "held" and any("v1/internal/r1/stub/G1" in b for b in current["blockers"])
    cli("export", run.name, "--dest", tmp_path / "local")
    assert (tmp_path / "local/exposition.md").read_bytes() == (root / current["manuscript"]).read_bytes()


@pytest.mark.parametrize("lean_quote", ["2 * tri n = n * (n + 1)", "2 * tri n = n * n"])
def test_capped_math_finding_cites_frozen_declaration(tmp_path, monkeypatch, lean_quote):
    cli, run = plan_review_run(tmp_path, monkeypatch, sections_per_example=0, mixed_external=True, legacy=False,
                               plan_options=("--max-rounds", "1"))
    for program in (tmp_path / "bin").iterdir():
        source = program.read_text().replace('reason="Missing induction index."',
            'lean_declaration="Example.tri_twice", lean_quote=os.environ["LEAN_QUOTE"], '
            'reason="The claimed square omits the successor factor."')
        program.write_text(source)
    paper = tmp_path / "draft.md"
    paper.write_text(paper_conventions("The new summand gives twice the sum as n squared.\n\n## About this document\nSeminar notes.\n"))
    cli("review", run.name, "--manuscript", paper, "--call-cap", "30",
        EXTRA_MATH="1", LEAN_QUOTE=lean_quote)
    record = json.loads((run / "release-review/current.json").read_bytes())
    blocker = next(b for b in record["blockers"] if b.startswith("v1/adjudicator/missing-check-1:"))
    if lean_quote.endswith("(n + 1)"):
        assert "accepted mathematical finding" in blocker
        assert "The new summand gives twice the sum as n squared." in blocker
        assert f"Lean (Example.tri_twice): {lean_quote}" in blocker
    else:
        assert "math-evidence check failed: Lean quotation differs" in blocker
    assert record["status"] == "held"
    for path in (run / "SUMMARY.md", run / "NOTES.md", run / "release-review/v1/SUMMARY.md"):
        assert "Version limit reached" in path.read_text()
        assert "--revision FILE" not in path.read_text()
