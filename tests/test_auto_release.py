import hashlib
import json
from pathlib import Path

import pytest

from auto_gate import apply_prescriptions
from auto_release import failures, owner_form
from review_settling import citation_note, limitation
from run_pipeline import PipelineError


def test_preference_form_uses_only_known_editorial_choices():
    rows = owner_form(["missing hypothesis", "MATH-ERROR", "source-reading", "title", "contact"])
    assert [r["preference"] for r in rows] == ["title", "contact"]
    assert all(r["proposed_default"] for r in rows)


def test_failed_final_abstract_check_is_repaired_and_rechecked(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import auto_release as auto

    directory = tmp_path / "release-review/v1"
    inputs = directory / "inputs"
    inputs.mkdir(parents=True)
    source = "# Bound\n\nThe bound always holds.\n\n## Proof\n\nAssume the finite case.\n"
    (inputs / "manuscript.md").write_text(source)
    candidate = directory / "candidate.md"
    candidate.write_text(source)
    first = SimpleNamespace(candidate=candidate, verified={}, coverage={}, receipts={}, unresolved={},
                            batch_writers={}, finding_writers={}, holds={}, findings={})
    monkeypatch.setattr(auto, "repair_pass", lambda *a, **kw: first)
    monkeypatch.setattr(auto, "converge", lambda *a, **kw: (first, []))
    monkeypatch.setattr(auto, "repair_merged_candidate", lambda *a, **kw: candidate)
    monkeypatch.setattr(auto, "evidence_files", lambda *a: {})
    monkeypatch.setattr(auto.settling, "preflight", lambda *a, **kw: None)
    checks = []

    def verdicts(directory, state, attempts, files, keys, stage, instruction):
        checks.append(stage)
        rows = dict.fromkeys(keys, dict(verdict="verified", reason="Checked against the proof."))
        if len(checks) == 1:
            rows["abstract"] = dict(verdict="repair", reason="The abstract omits the finite-case hypothesis.")
        else:
            assert "The bound holds in the finite case." in files["candidate.md"].read_text()
        auto.stored(directory, stage + "/result.json", "{}")
        return rows

    def editorial(directory, state, attempts, stage, author, prompt, files, validate, fields, **kwargs):
        assert "finite-case hypothesis" in files["final-findings.json"].read_text()
        result = {"edits": [{"old": "The bound always holds.", "new": "The bound holds in the finite case."}],
                  "answers": {"abstract": {"status": "repaired", "reason": "Added the hypothesis", "edits": [1]}}}
        validate(result)
        auto.stored(directory, stage + "/result.json", "{}")
        return result

    monkeypatch.setattr(auto, "verdicts", verdicts)
    monkeypatch.setattr(auto, "editorial", editorial)
    pipeline = SimpleNamespace(config=SimpleNamespace(archive=tmp_path), continue_editorial=True)
    result, receipt = auto.repair(directory, {"hashes": {}, "reviser_slot": "journal-1"}, {},
                                  None, [], {}, lambda: None, pipeline=pipeline)
    assert checks == ["auto-verify-final", "auto-verify-final-refined"]
    assert result.read_text() == source.replace("The bound always holds.", "The bound holds in the finite case.")
    assert auto.read_record(receipt)["result"]["abstract"]["verdict"] == "verified"


def test_gate_repairs_require_a_unique_anchor():
    text = "The sign is negative."
    fixed = apply_prescriptions(text, {"G1": dict(old="negative", new="positive")})
    assert fixed == "The sign is positive."
    with pytest.raises(PipelineError, match="unique"):
        apply_prescriptions(text * 2, {"G1": dict(old="negative", new="positive")})


def test_source_gaps_grouped_and_mathematical_contradiction_held():
    rows = [dict(key="Work", status="UNVERIFIABLE", reason=gap) for gap in
            ("Primary-source passage unread", "Publisher page unreachable", "DOI unresolved", "Metadata unconfirmed")]
    note = citation_note(rows, auto=True)
    assert note.count("- Work") == 1
    assert all(limitation(row, True) in note for row in rows)
    assert not limitation(rows[0] | {"reason": "DOI unresolved and attribution contradicts the source"}, True)
    with pytest.raises(PipelineError, match="MATH-ERROR"):
        failures({"root": dict(verdict="MATH-ERROR", reason="Counterexample at zero.")})


def test_merged_guard_packet_respects_legacy_concordance_titles(tmp_path, monkeypatch):
    from auto_release import repair_merged_candidate

    directory = tmp_path / "v1"
    directory.mkdir()
    heading = "## Concordance of two knots\n\n"
    parent = heading + "One two three four five six seven eight nine ten.\n\n## Proof\n\nA bound.\n"
    candidate = directory / "candidate.md"
    passage = "The estimate holds for all points here."
    candidate.write_text(parent.replace("A bound.", passage))
    state = {"layout_limits": {"paragraph_words": 5, "section_words": 8}}

    def editorial(_directory, _state, _attempts, _stage, _reader, _prompt, files, validate, *_args, **_options):
        rows = json.loads(files["merged-guards.json"].read_text())
        assert [(row["check"], row["passage"]) for row in rows.values()] == [("paragraph-growth", passage)]
        reply = {"edits": [{"old": passage, "new": "A bound."}],
                 "answers": {key: {"status": "repaired", "reason": "Shorten the paragraph.", "edits": [1]}
                             for key in rows}}
        validate(reply)
        return reply

    monkeypatch.setattr("auto_release.editorial", editorial)
    assert repair_merged_candidate(directory, state, {}, None, parent, candidate).read_text() == parent


@pytest.mark.parametrize(("partial_repair", "not_located"), [(False, False), (True, False), (False, True)])
def test_automatic_review_produces_pdf(tmp_path, monkeypatch, partial_repair, not_located):
    from test_release_review import CHECKING_NOTE, CITATION_NOTICE, plan_review_run
    notice = (CITATION_NOTICE + " A dagger marks claims from other work with no source cited in that "
              "sentence. These claims are also outside the formal check.")
    cli, run = plan_review_run(tmp_path, monkeypatch, mixed_external=True, legacy=False, layout=True,
                               plan_options=("--call-cap", "106"))
    background = "\n\n".join((word + " ") * 115 + "applies." for word in ("Background", "Construction", "Recurrence"))
    optional = "**Optional background reading.** " + " ".join(["Background reading"] * 24) + "."
    keep = "**Optional context.** " + " ".join(["Context"] * 45) + "."
    short = "Suppose D(1)=1. The identity holds."
    example = ("For the input $x=3$, the added summand is zero. Computing $3+0=3$ gives the original "
               "input back, illustrating why adding zero preserves the value in the proof.")
    draft = tmp_path / "paper.md"
    draft.write_text(f"# Paper\n\n**Abstract.** {short}\n\n## Notation\n\n{notice}\n\n## The proof\n\nSuppose D(1)=1.\n\n"
                     f"{background}\n\n"
                     "**Theorem 1.** The identity $x=x+0$ holds.\n\n"
                     "**Proof.** The new summand is negative. We have $x=x+0=x+0$.\n\n∎\n\n"
                     f"The primary article proves it.†\n\n{optional}\n\n{keep}\n\n"
                     f"### Worked example\n\n{example}\n\n"
                     f"## Sources and checking\n\n{CHECKING_NOTE}\n\n"
                     "## About this document\n\nSeminar notes.\n\n## References\n- [Comp26] A companion, not yet public.\n")
    appendix = "## Appendix: concordance\n\n| Claim | Source |\n| --- | --- |\n| Induction | `Example.tri_twice` |\n"
    if not partial_repair:
        appendix = appendix.replace("`Example.tri_twice`", "`Example/Basic.lean:99999`")
    if not_located:
        appendix += "| Supporting lemma | `Missing.lean:1` |\n"
    draft.write_text(draft.read_text() + "\n" + appendix)
    patches = [dict(old="negative", new="positive"),
               dict(old="$x=x+0=x+0$", new="\n\n$$x=x+0=x+0$$\n\n"),
               dict(old="The primary article proves it.", new="The secondary account attributes this identity to the article.")]
    tex = (r"\documentclass{article}\usepackage{amsmath,amsthm}\newtheorem{theorem}{Theorem}"
           "\n" r"\begin{document}\begin{abstract}Suppose D(1)=1. The identity holds.\end{abstract}"
           r"\section{Notation}" + "\n" + notice + "\n\n" +
           r"\section{The proof}Suppose D(1)=1." "\n\n" + background + "\n\n" +
           r"\subsection{Worked example}" "\n" + example + "\n" +
           r"\begin{theorem}The identity $x=x+0$ holds.\end{theorem}"
           r"\begin{proof}The new summand is positive. We have \[x=x+0=x+0\].\end{proof}"
           r"The secondary account attributes this identity to the article.\textdagger{}" + "\n\n"
           + optional.replace("**", "") + "\n\n"
           + keep.replace("**", "") + "\n\n"
           + r"\section{Sources and checking}" + "\n" + CHECKING_NOTE + "\n\n"
           r"\section*{About this document}" "\nSeminar notes.\n"
           r"\section*{Citation note}" "\n"
           r"\subsection*{Limitations}" "\n"
           "The items below describe gaps in source access or citation checks. ISSUES.md records each limitation.\n\n"
           "Reference: Comp26 — source copy not checked (unpublished companion).\n"
           r"\end{document}")
    monkeypatch.setenv("SEED_PAPER", str(draft))
    monkeypatch.setenv("NAMED_PACKET", "1")
    for name in ("codex", "claude"):
        path = tmp_path / "bin" / name
        script = path.read_text().replace('if "Adversarial mathematical review" in task:\n    result =',
            'if first and "Adversarial mathematical review" in task and not codex:\n'
            '    result = "F1: [mathematical-error] The summand is positive by the triangular recurrence."\n'
            'if "Adversarial mathematical review" in task:\n    result =')
        script = script.replace('reason="Checked the revised induction step.",',
                                'reason="Checked the revised induction step.",repair_quote="The new summand is positive.",')
        handlers = r'''if task.startswith("Repair the source locators listed"):
    findings = json.loads(Path("concordance-findings.json").read_bytes())
    assert {row["reference"] for row in findings.values()} == (
        {"`Example/Basic.lean:99999`", "`Missing.lean:1`"} if os.environ["NOT_LOCATED"] == "1"
        else {"`Example/Basic.lean:99999`"})
    reply(json.dumps([dict(id=key, not_located="The supporting lemma is absent from the frozen sources.")
                      if row["reference"] == "`Missing.lean:1`" else dict(id=key, replacement="`Example/Basic.lean:1`")
                      for key, row in findings.items()]))
if task.startswith("# Layout pass"):
    assert reply_contract == "Deliver a complete LaTeX document."
    assert "Suppose D(1)=1." in Path("manuscript.md").read_text()
    tex = os.environ["LAYOUT_REPLY"]
    if "The first layout failed verification" not in task:
        tex = tex.replace("Suppose D(1)=1. The identity holds.", "The identity holds.")
    reply(tex)
if task.startswith("Adjudicate"):
    assert reply_contract == "Deliver a JSON list."
    findings = json.loads(Path("findings.json").read_bytes())
    rows = []
    for key in findings:
        quote = "The new summand is negative."
        line = next(i for i,s in enumerate(Path("manuscript.md").read_text().splitlines(),1) if quote in s)
        rows.append(dict(id=key, group=key, line=line, quote=quote, classification="mathematical-error",
                         decision="accept", contested=False, reason="Successor summand has positive sign.",
                         edit="Change negative to positive.", evidence="Example.tri",
                         lean_declaration="Example.tri", lean_quote="| n + 1 => tri n + (n + 1)"))
    reply(json.dumps(rows))
if task.startswith("Resolve every open finding"):
    assert reply_contract == "Deliver a JSON object."
    reply_data = json.loads(os.environ["AUTO_EDITS"])
    batch = json.loads(Path("repairs.json").read_text())
    source = Path("manuscript.md").read_text()
    edits = [edit for edit in reply_data["edits"] if edit["old"] in source]
    if os.environ["PARTIAL_REPAIR"] == "1" and not any("prior_check" in row for row in batch["obligations"]):
        edits = [edit for edit in edits if edit["old"] != "negative"]
    answers = {row["id"]: dict(status="repaired" if edits else "verify",
                               reason="Checked against the frozen passage.",
                               edits=list(range(1, len(edits)+1))) for row in batch["obligations"]}
    reply(json.dumps(dict(edits=edits, answers=answers)))
if "Return a JSON object keyed by each exact ID" in task:
    assert reply_contract == "Deliver a JSON object."
    target = Path("candidate.md") if "candidate.md" in files else Path("manuscript.md")
    if "candidate-excerpts.json" in files:
        excerpts = json.loads(Path("candidate-excerpts.json").read_text())
        source = "\n".join(line for part in excerpts for line in part["lines"])
    else:
        source = target.read_text()
    ids = json.loads(task.split("\n\n## Packet inputs\n", 1)[0].splitlines()[-1])
    bad = {"abstract": "**Abstract.** Background" in source,
           "citation-attributions": "The primary article proves" in source}
    if "layout.tex" in files:
        abstract = Path("layout.tex").read_text().split("end{abstract}")[0]
        bad["abstract"] = "D(1)=1" not in abstract
    for key in ids:
        if key.startswith("layout/worked-examples/"):
            assert "independently check each added example" in task
            bad[key] = "$3+0=3$" not in source
        if key.endswith("/F1"):
            bad[key] = "The new summand is negative." in source
    reply(json.dumps({key:dict(verdict="repair" if bad.get(key) else "verified",
        reason="Restore the normalization and attribute the unchecked passage." if bad.get(key)
        else "Compared the body and the abstract against the staged evidence.",
        lean=dict(file="evidence/source/Example/Basic.lean",quote="| n + 1 => tri n + (n + 1)")) for key in ids}))
'''
        fixtures = Path(__file__).parent / "fixtures"
        draft_provider = (fixtures / "named_packet_provider.py").read_text() + "\n" + (
            fixtures / "auto_draft_provider.py").read_text()
        monkeypatch.setenv("STUB_PATH", str(Path(__file__).parent / "fixtures/markdown_stub.py"))
        script = script.replace("assert Path.cwd().parent.name", draft_provider + "\nassert Path.cwd().parent.name")
        script = script.replace("task = task.partition", "reply_contract = task.splitlines()[-1]\ntask = task.partition", 1)
        path.write_text(script.replace('if task.startswith("Reformat only"):', handlers + '\nif task.startswith("Reformat only"):'))
    result = cli("auto", run.name, "--call-cap", "106", NO_FINDINGS="1",
        AUTO_EDITS=json.dumps(dict(edits=patches, locators=[])), LAYOUT_REPLY=tex,
        PARTIAL_REPAIR=str(int(partial_repair)), NOT_LOCATED=str(int(not_located)))
    root = run / "release-review"
    current = json.loads((root / "current.json").read_bytes())
    assert current["status"] == "ready for owner" and current["version"] == 2
    decisions = [json.loads(line) for line in (run / "validation-decisions.jsonl").read_text().splitlines()]
    assert all(r["stage"] != "optional-cut" for r in decisions)
    frozen = (root / "v1/inputs/manuscript.md").read_text()
    assert optional in frozen and keep in frozen and example in frozen
    assert example in (root / "v2/inputs/manuscript.md").read_text()
    assert "Appendix: concordance" not in frozen
    side = (root / "v1/inputs/concordance.md").read_bytes()
    revised_side = (root / "v2/inputs/concordance.md").read_bytes()
    if partial_repair:
        assert b"| Induction | `Example.tri_twice` |" in side
    else:
        assert b"| Induction | `Example/Basic.lean:99999` |" in side
        assert "Invalid frozen Lean line: Example/Basic.lean:99999" in (run / "ISSUES.md").read_text()
    assert revised_side == side
    assert json.loads((root / "v2/round.json").read_bytes())["hashes"]["concordance.md"] == hashlib.sha256(revised_side).hexdigest()
    if not_located:
        assert b"`Missing.lean:1`" in revised_side
        assert "Lean citation outside frozen build closure: Missing.lean" in (run / "ISSUES.md").read_text()
    layout_side = next(name for name in current["layout"]["artifacts"] if name.endswith("/concordance.md"))
    assert (root / layout_side).read_bytes() == revised_side
    assert "Unknown optional unit ID" not in (run / "STOP.md").read_text()
    from attempts import Attempts
    records = Attempts(run, 1, 106).records()
    assert [r["kind"] for r in records if r["job"] == "release-v0/optional-cut"] == []
    assert [r["kind"] for r in records if r["job"] == "review/reader-1"] == ["initial", "retry"]
    assert not list((run / "jobs").glob("*-gate-r2"))
    assert "Unpublished companion" in (root / "v2/CITATION-NOTE.md").read_text()
    verified = json.loads((root / "v1/auto-verify-1/result.json").read_bytes())
    assert verified["result"]["v1/adversarial-1/F1"]["verdict"] == "verified"
    followups = [name for name in verified["receipts"] if name.startswith("auto-verify-batch-r2-")]
    if partial_repair:
        assert followups == ["auto-verify-batch-r2-001"]
        assert verified["coverage"]["v1/adversarial-1/F1"]["batch"] == "r2-001"
        assert "The new summand is positive." in (root / "v2/inputs/manuscript.md").read_text()
    else:
        assert verified["coverage"]["v1/adversarial-1/F1"]["batch"] == "001"
    assert (root / "v2/auto-layout-2.tex").exists()
    assert current["layout"]["abstract_verdict_sha256"]
    assert current["layout"]["statement_invariance"] == "passed"
    assert (root / next(p for p in current["layout"]["artifacts"] if p.endswith(".pdf"))).read_bytes().startswith(b"%PDF-")
    assert not (run / "preferences.json").exists()
    for summary in [run / "SUMMARY.md", *root.glob("v*/SUMMARY.md")]:
        assert "Unanswered owner questions" not in summary.read_text()


def test_statement_invariance_rejects_unrelated_constant():
    from auto_release import statement_changes
    before = "**Theorem 1.** The constant is $2$.\n\n**Proof.** Calculation.\n"
    after = before.replace("$2$", "$3$")
    with pytest.raises(PipelineError, match="outside"):
        statement_changes(before, after, {})
    assert statement_changes(before, after, {"F": dict(decision="accept", quote="The constant is")})


def test_root_error_never_creates_a_preference_form(tmp_path):
    from types import SimpleNamespace
    from auto_release import close_gate
    p = SimpleNamespace(run_dir=tmp_path)
    with pytest.raises(PipelineError, match="MATH-ERROR"):
        close_gate(p, {"status": "math-error"}, None)
    assert not list(tmp_path.glob("*form*")) and not (tmp_path / "preferences.json").exists()


def test_denied_admission_leaves_the_budget_intact(tmp_path, monkeypatch):
    from attempts import Attempts, DISPATCH_DENIED
    token = DISPATCH_DENIED.set(True)
    try:
        attempts = Attempts(tmp_path, 7, 106)
        monkeypatch.setattr("attempts.required_login", lambda *args: pytest.fail("Unexpected login"))
        with pytest.raises(PipelineError, match="Dispatch disabled"):
            attempts.admit([object()])
        assert not attempts.records()
    finally:
        DISPATCH_DENIED.reset(token)


def test_mathematical_referral_is_routed_away_from_owner(tmp_path, monkeypatch):
    from auto_release import pending_preferences
    rows = [dict(id="math", decision="owner-decision", classification="style", preference="title"),
            dict(id="preference", decision="owner-decision", classification="style", preference="venue")]
    monkeypatch.setattr("review_settling.rules", lambda directory: rows)
    current = dict(blockers=[], issues={
        "error": dict(state="open", ids=["math"], mathematical_ids=["math"]),
        "journal": dict(state="open", ids=["preference"])})
    assert owner_form(pending_preferences(tmp_path / "v1", dict(version=1), current)) == owner_form(["venue"])


def test_preference_defaults_keep_the_manuscript_text(tmp_path):
    from types import SimpleNamespace
    import owner_decisions as owner
    from auto_release import DEFAULTS, preference_amendment
    from review_history import encoded

    raw = encoded(owner.form())
    root = "Example.tri"
    initial = owner.prepare(raw, root)
    digest = owner.store(tmp_path, raw, initial)
    p = SimpleNamespace(run_dir=tmp_path, plan=dict(root=root, owner_decisions=digest,
                                                    review_workflow=dict(features=[owner.FEATURE])))
    choices = {k: dict(answer=DEFAULTS[k], owner="Editor", date="2026-12-10")
               for k in ("title", "contact", "companions", "heading")}
    amendment = preference_amendment(p, tmp_path / "v1", {}, choices)
    snapshot = owner.prepare(amendment.read_bytes(), root, initial)
    assert set(snapshot["answers"]) == set(choices)
    owner.enforce(snapshot, b"# A title\n\n## Main result\n", tmp_path, "About this document")


def test_auto_quotes_entire_reader_stage_before_dispatch(tmp_path, monkeypatch):
    from attempts import Attempts
    from test_release_review import paper_conventions, plan_review_run

    cli, run = plan_review_run(tmp_path, monkeypatch, mixed_external=True, legacy=False, layout=True)
    draft = tmp_path / "paper.md"
    draft.write_text(paper_conventions("# Example\n\n## The proof\n\nThe identity holds for every natural number.\n\n"
                     "## About this document\n\nNotes.\n"))
    args = ("auto", run.name, "--manuscript", str(draft), "--call-cap", "7")
    result = cli(*args, check=False)
    stop = (run / "STOP.md").read_text()
    assert result.returncode == 1
    assert "spent 0 calls" in stop and "needs 8 calls" in stop and "leaves 7 available" in stop
    assert "Adjudication" in stop and "LaTeX layout" in stop and "Independent abstract check" in stop
    assert "Anthropic Claude models" in stop and "OpenAI models via Codex" in stop
    assert "May I raise the total call cap to 11" in stop
    assert Attempts(run, 1, 7).records() == []


def test_auto_family_caps_resume_independent_readers(tmp_path, monkeypatch):
    from collections import Counter
    from attempts import Attempts
    from test_release_review import paper_conventions, plan_review_run

    cli, run = plan_review_run(tmp_path, monkeypatch, mixed_external=True, legacy=False)
    draft = tmp_path / "paper.md"
    draft.write_text(paper_conventions("# Example\n\n## The proof\n\nThe identity holds for every natural number.\n\n"
                     "## About this document\n\nNotes.\n"))
    common = ("auto", run.name, "--call-cap", "40", "--claude-call-cap", "0", "--codex-call-cap", "2")
    result = cli(*common, "--manuscript", draft, NO_FINDINGS="1", check=False)
    assert result.returncode == 1
    assert "Waiting for Claude budget:" in result.stderr
    assert "Waiting for Codex budget:" in result.stderr
    ledger = Attempts(run, 1, 40)
    assert Counter(row["backend"] for row in ledger.records()) == {"codex": 2}

    result = cli(*common, NO_FINDINGS="1", check=False)
    assert result.returncode == 1
    assert "Waiting for Claude budget:" in result.stderr
    rows = ledger.records()
    assert Counter(row["backend"] for row in rows) == {"codex": 4}
    assert len({row["job"] for row in rows}) == 4
    slots = json.loads((run / "release-review/v1/round.json").read_text())["slots"]
    assert Counter((slot["engine"]["backend"], slot["status"]) for slot in slots.values()) == {
        ("claude", "pending"): 4, ("codex", "complete"): 4,
    }
    assert not (run / "release-review/v1/adjudicate/result.json").exists()


@pytest.mark.parametrize("role,assessment", [
    ("adversarial", "Central proof step"), ("journal", "Journal assessment"),
    ("cold_read", "Reader assessment"), ("prose", "Prose assessment"), ("senior", "Senior assessment"),
])
def test_reader_manifest_and_validator_accept_the_same_report(role, assessment):
    from release_review import reader_hold, reader_identity, report_findings, normalize_reader

    passage = "The same spectral point prices every cut."
    header = ["PROOF CORRECT"] if role == "adversarial" else []
    header += ["Recommendation: revise", f"{assessment}: The claim is correct within the specified mathematical scope.",
               "Passage: " + passage]
    if role == "journal":
        header.append("External citations: []")
    report = "\n".join(header + ["F1: [nonmathematical] State the scope earlier."])
    packet = reader_identity({"prompt": "Read the manuscript."}, {"manuscript.md": "x"}, role,
                             {"findings_format": 2})
    assert packet["prompt"].splitlines()[-1] == (
        "Deliver a Markdown report with the structured recommendation and final numbered findings list (or NO FINDINGS).")
    wrapped = "```json\n" + json.dumps({"report": report}) + "\n```"
    recovered = normalize_reader(wrapped, role)
    assert recovered == report
    assert reader_hold(recovered, role, passage) is None
    assert report_findings(recovered, 2)[0][1:] == ("F1", "[nonmathematical] State the scope earlier.")
    assert reader_hold(recovered, role, "The same spectral point prices every cut!") is None
    hold = reader_hold(recovered, role, "The same spectral point prices every edge.")
    assert role in hold and passage in hold and "prices every edge." in hold


def test_drafting_manifest_matches_each_stage_output(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from model_config import Model
    from run_pipeline import Job, Pipeline, REPORT_STEPS, STEPS
    from model_backends import run_claude
    from packet_prompt import ENTRY, MANIFEST, retry_prompt

    contents = "A" * 2000 + "\n" + ("The staged source.\n" * 1500)
    (tmp_path / "input.md").write_text(contents)
    observed = []

    def fake_provider(argv, *, cwd, input, stdout, **kwargs):
        rendered = input.decode()
        files = [cwd / match[1] for match in ENTRY.finditer(rendered.partition(MANIFEST)[2])]
        parts = [path.read_bytes() for path in files]
        assert len(parts) > 1 and all(len(part) <= 19_000 for part in parts)
        assert all(len(line) < 2000 for part in parts for line in part.decode().splitlines())
        assert b"".join(parts).decode().replace("↩\n", "") == contents
        observed.append(rendered.splitlines()[-1])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("model_backends.subprocess.run", fake_provider)
    pipeline = SimpleNamespace(config=SimpleNamespace(project=tmp_path, archive=tmp_path))
    for stage in STEPS:
        job = Job(stage, tmp_path, tmp_path, "Read the input.", Model("claude", "fixture", "low", "fixture"),
                  False, (), (), generated=(("input.md", contents),))
        prompt = Pipeline.task_text(pipeline, job, job.prompt)
        if stage in REPORT_STEPS:
            expected = "Deliver a Markdown report in the specified format."
        elif stage in {"review", "claimcheck"}:
            expected = "Deliver a JSON object."
        else:
            expected = "Deliver the requested output files in the specified formats."
        assert prompt.splitlines()[-1] == expected, stage
        retry = retry_prompt(prompt, "Use the requested assessment.")
        assert retry.splitlines()[-1] == expected, stage
        for task in (prompt, retry):
            job.task.write_text(task)
            assert run_claude(job, [], [], env={}) == 0
        assert observed[-2:] == [expected, expected], stage


def test_journal_saved_reply_with_inventory_differences_passes(tmp_path):
    from release_review import CITATIONS, recover_reader, reader_hold, report_findings

    passage = "The cited construction keeps the same cut for every input."
    inputs = tmp_path / "inputs"
    (inputs / CITATIONS).parent.mkdir(parents=True)
    (inputs / "manuscript.md").write_text(passage)
    (inputs / CITATIONS).write_text(json.dumps({"citations": [
        {"line": 1, "passage": passage}, {"line": 7, "passage": "An omitted edition"},
    ]}))
    state = {"slots": {"journal-2": {"role": "journal"}}}
    archived = json.dumps({
        "recommendation": "revise", "journal_assessment": "The claim is correct within the specified mathematical scope.",
        "passage": passage, "external_citations": [[2, "keeps the same cut"], [8, "Another citation"]],
        "findings": ["F1: State the scope in the theorem."],
    })
    recovered = recover_reader(archived, tmp_path, state, "journal-2")
    assert reader_hold(recovered, "journal", passage) is None
    assert report_findings(recovered, 2)[0][1:] == ("F1", "State the scope in the theorem.")


def test_citation_survey_matches_containment_and_punctuation_on_nearby_lines():
    from release_review import citation_survey, journal_inventory

    survey = journal_inventory("External citations: " + json.dumps([
        [11, "Author’s   notes — section 3"], [20, "Peters, The geometry of networks"],
        [29, "Brandt"], [43, "Too far away"], [51, "Lemma 21"],
    ]))
    ledger = {"citations": [dict(line=line, passage=text) for line, text in [
        (10, "Author's notes"), (11, "section 3"), (20, "Peters, The geometry of network"),
        (30, "Brand"), (41, "Too far away"), (51, "Lemma 2"),
    ]]}
    assert citation_survey(survey, ledger) == {
        "reader_only": [[20, "Peters, The geometry of networks"], [29, "Brandt"], [43, "Too far away"], [51, "Lemma 21"]],
        "ledger_only": [[20, "Peters, The geometry of network"], [30, "Brand"], [41, "Too far away"], [51, "Lemma 2"]],
    }


@pytest.mark.parametrize("line,message", [
    ("", "Journal reader did not inventory external citations"),
    ("External citations: [", "Invalid journal citation inventory"),
    ('External citations: [[true, "A source"]]', "Journal citation inventory needs positive line numbers"),
    ('External citations: [[0, "A source"]]', "Journal citation inventory needs positive line numbers"),
    ('External citations: [[1, " "]]', "Journal citation inventory needs positive line numbers"),
])
def test_journal_inventory_holds_for_missing_or_malformed_data(line, message):
    from release_review import reader_hold

    passage = "The cited construction keeps the same cut for every input."
    header = ("Recommendation: accept\n"
              "Journal assessment: The claim is correct within the specified mathematical scope.\n"
              f"Passage: {passage}\n")
    assert reader_hold(header + line + "\nNO FINDINGS", "journal", passage).startswith(message)
    assert reader_hold(header + "External citations: []\nNO FINDINGS", "journal", passage) is None


def test_completed_journal_inventory_adds_only_unchecked_citations_to_adjudication(tmp_path, monkeypatch):
    import review_revision
    from model_config import Model
    from release_review import CITATIONS, collect_round, engine_record, expected_slots
    from run_pipeline import input_hash
    from types import SimpleNamespace

    directory = tmp_path / "v1"
    inputs = directory / "inputs"
    (inputs / CITATIONS).parent.mkdir(parents=True)
    passage = "The same cut works in every circuit in this construction."
    (inputs / "manuscript.md").write_text(passage)
    (inputs / CITATIONS).write_text(json.dumps({
        "citations": [{"line": 1, "passage": "An omitted edition"}],
    }))
    hashes = {name: input_hash(inputs / name, name) for name in ("manuscript.md", CITATIONS)}
    sha = hashes["manuscript.md"]
    engine = engine_record(Model("codex", "fixture", "low", "fixture"))
    slots = {}
    for name, role in expected_slots(hashes).items():
        report = directory / name / "report.md"
        report.parent.mkdir()
        body = ("Recommendation: accept\n"
                "Journal assessment: The claim is correct within the specified mathematical scope.\n"
                f"Passage: {passage}\n"
                f"External citations: {json.dumps([[1, 'Additional attribution']]) if name == 'journal-2' else '[]'}\n"
                "NO FINDINGS\n")
        report.write_text(f"# {name}\n\nManuscript SHA-256: {sha}\nReviewer: fixture\n\n"
                          + (body if role == "journal" else "NO FINDINGS\n"))
        slots[name] = dict(role=role, status="complete", attempts=[], engine=engine,
                           report_sha256=input_hash(report, name))
    slots["journal-2"]["report_hold"] = "Journal citation inventory differs from the frozen verification ledger"
    state = dict(version=1, review_policy=7, hashes=hashes, manuscript_sha256=sha,
                 findings_format=2, slots=slots, panel_note="Fixture panel")
    attempts = SimpleNamespace(records=lambda: [])
    collect_round(directory, state, attempts)
    saved = json.loads((directory / "round.json").read_bytes())["slots"]
    assert saved["journal-1"]["citation_survey"] == {
        "reader_only": [], "ledger_only": [[1, "An omitted edition"]], "report_line": 9,
    }
    assert saved["journal-2"]["citation_survey"]["reader_only"] == [[1, "Additional attribution"]]
    assert "report_hold" not in saved["journal-2"]

    key = "v1/journal-2/citation-1"
    def local_editorial(_directory, _state, _attempts, stage, _reader, prompt, files, validate, *_args, **_kwargs):
        assert stage == "adjudicate"
        assert json.loads(files["findings.json"].read_bytes()) == {key: {
            "report": "journal-2/report.md", "line": 9, "citation_survey": True,
            "observation": "Journal citation survey found no ledger match for manuscript line 1: "
                           "'Additional attribution'. Check the passage and its source.",
        }}
        assert "Accept or partly accept a genuine gap for repair" in prompt
        for decision, expected, needs_repair in (
                ("accept", "accept", True), ("owner-decision", "held", True), ("reject", "reject", False)):
            rows = [dict(id=key, group=key, classification="style", decision=decision, preference="literature",
                         line=1, quote=passage, reason="The attribution does not occur at the reported line.",
                         evidence=passage, edit="Keep the line.", contested=False)]
            validate(rows)
            assert rows[0]["decision"] == expected
            assert rows[0].get("requires_repair", False) is needs_repair
        return rows

    monkeypatch.setattr(review_revision, "editorial", local_editorial)
    assert review_revision.adjudicate(directory, state, attempts)[0]["decision"] == "reject"


def test_merged_guard_recovers_example_split_by_another_edit(tmp_path, monkeypatch):
    from auto_release import repair_merged_candidate
    from review_layout import release_blockers
    from test_manuscript_layout import EXAMPLE_BODY

    directory = tmp_path / "v1"
    directory.mkdir()
    parent = "# Paper\n\n## Main\n\n### Worked example\n\n" + EXAMPLE_BODY + "\n"
    broken = EXAMPLE_BODY.replace("The total", "\n\n### Count\n\nThe total")
    candidate = directory / "candidate.md"
    candidate.write_text(parent.replace(EXAMPLE_BODY, broken))
    state = {"layout_limits": {"sections_per_example": 4}}
    assert "1 required, 0 found" in release_blockers(candidate.read_text(), state["layout_limits"])[0]

    def editorial(_directory, _state, _attempts, _stage, _reader, _prompt, files, validate, *_args, **options):
        assert options["allow_retry"] is False
        rows = json.loads(files["merged-guards.json"].read_text())
        key, = rows
        assert rows[key]["check"] == "worked-examples" and broken in rows[key]["passage"]
        reply = {"edits": [{"old": broken, "new": EXAMPLE_BODY}],
                 "answers": {key: {"status": "repaired", "reason": "Reconnect the calculation.", "edits": [1]}}}
        validate(reply)
        return reply

    monkeypatch.setattr("auto_release.editorial", editorial)
    assert repair_merged_candidate(directory, state, {}, None, parent, candidate).read_text() == parent


@pytest.mark.parametrize("prior", [{}, {"gate-1/OptionalMaterial": "BLOCKING"}])
def test_optional_over_budget_is_listed_as_a_limitation(prior):
    from release_review import resolve_optional_cut

    open_ids = prior.copy()
    assert resolve_optional_cut(open_ids, 430, 500, "Review retains the original draft", protect_examples=True) == {
        "optional": 430, "total": 500, "resolved": list(prior),
    }
    assert open_ids == {}


@pytest.mark.parametrize(("enabled", "stopped_in_repair"), [(True, False), (False, False), (True, True)],
                         ids=["stop-on-flat-rounds", "old-run-uses-limit", "record-unresolved-repairs"])
def test_drive_stops_at_convergence_and_keeps_accepted_items_out_of_repair(tmp_path, monkeypatch, capsys, enabled,
                                                                         stopped_in_repair):
    from contextlib import nullcontext
    from types import SimpleNamespace

    import auto_release as auto
    from release_review import CITATIONS
    from test_review_settling import finding, put, round_data

    root = tmp_path / "release-review"
    workflow = {"max_rounds": 4}
    if enabled:
        workflow["accept_limitations"] = 1
    plan = dict(settling_policy=7, review_workflow=workflow, cone_nodes=1)
    pipeline = SimpleNamespace(run_dir=tmp_path, plan=plan, config=SimpleNamespace(archive=tmp_path),
                               refresh_budgets=lambda: None, run_lock=nullcontext, family_budget=None, review_ledger=SimpleNamespace())
    draft = tmp_path / "draft.md"
    draft.write_text("# A paper\n\nThe layout needs work.\n")
    versions = []
    sent = []

    def review_with_fake_provider(pipeline, manuscript=None, revision=None, **_):
        version = len(versions) + 1
        previous = auto.settling.read_record(root / "current.json")
        source = (revision or manuscript).read_text()
        finding_row = finding(version, "journal", 3, "The layout needs work.", f"Improve layout in round {version}.", "mathematical-error")
        other = f"v{version}/locator/demo"
        directory = round_data(root, version, source, [finding_row])
        state = auto.settling.read_record(directory / "round.json")
        put(directory / "round.json", state | dict(review_workflow=workflow, slots={}, auto_review=True, hashes={}))
        if enabled:
            put(directory / "inputs" / CITATIONS, {"citations": [
                dict(reference="demo", locator_reference="demo", status="UNVERIFIABLE", checked="URL returned 404",
                     problem="missing-evidence"),
            ]})
        blockers = [finding_row["id"] + ": " + finding_row["edit"], other + ": Unverified locator"]
        record = {"version": version, "manuscript": f"v{version}/inputs/manuscript.md", "blockers": blockers}
        current = auto.settling.project(directory, record, previous={**previous, "issues": {}})
        if auto.settling.with_limitations(source, current.get("accepted", [])) != source:
            current["blockers"].append(auto.settling.DOCUMENT_LIMITATIONS)
        put(directory / "disposition.json", current)
        put(root / "current.json", current)
        versions.append(version)

    def repair_with_fake_provider(directory, state, current, attempts, batches, *args, **kwargs):
        sent.append([key for batch in batches for key in batch.ids])
        if stopped_in_repair:
            result = SimpleNamespace(holds={}, unresolved={"v1/journal/F1": "The repaired proof still lacks a step."})
            raise auto.RepairStalled("Unresolved repairs did not decrease in two passes (1, 1, 1).", result)
        # Force a new reading while the simulated editor keeps one issue open.
        candidate = auto.settling.with_limitations(auto.settling.source(directory), current.get("accepted", []))
        path = directory / "candidate.md"
        path.write_text(candidate + f"\nEdit in round {state['version']}.\n")
        return path, None

    monkeypatch.setattr(auto, "review", review_with_fake_provider)
    monkeypatch.setattr(auto, "checked_disposition", lambda root: auto.settling.read_record(root / "current.json"))
    monkeypatch.setattr(auto, "finish_review", lambda *_: None)
    monkeypatch.setattr(auto, "series_preferences", lambda _: {})
    monkeypatch.setattr(auto, "initial_routes", lambda *_: ({}, {}))
    monkeypatch.setattr(auto, "repair_budget", lambda *_, **__: None)
    monkeypatch.setattr(auto, "repair", repair_with_fake_provider)
    args = SimpleNamespace(no_dispatch=False, call_cap=None if stopped_in_repair else 100,
                           preferences=None, source_pdf=None, manuscript=draft)
    if stopped_in_repair:
        auto.drive(pipeline, args)
        assert versions == [1]
        issues = (tmp_path / "ISSUES.md").read_text()
        assert "Disposition: held." in issues
        assert "## Open items\n\n- v1/journal/F1: The repaired proof still lacks a step." in issues
        assert "budget" not in (tmp_path / "STOP.md").read_text()
    elif enabled:
        auto.drive(pipeline, args)
        assert versions == [1, 2, 3]
        assert sent == [["v1/journal/F1"], ["v2/journal/F1"]]
        assert (tmp_path / "STOP.md").read_text().startswith("# Review stopped: not converging\n")
        assert capsys.readouterr().out.startswith("Convergence stopped. Open findings did not decrease")
        issues = (tmp_path / "ISSUES.md").read_text()
        assert "| v1/locator/demo | locator | v1 | 2 | Unverified locator |" in issues
        assert "## Open items\n\n- v3/journal/F1: Improve layout in round 3." in issues
        assert "## Stop reason\n\nOpen findings did not decrease in two consecutive review-and-fix rounds (1, 1, 1)." in issues
    else:
        with pytest.raises(PipelineError, match="4 approved review rounds have been used"):
            auto.drive(pipeline, args)
        assert versions == [1, 2, 3, 4]
        assert sent == [[f"v{n}/journal/F1", f"v{n}/locator/demo"] for n in range(1, 4)]
        assert (tmp_path / "STOP.md").read_text().startswith("# Work paused\n")


def test_budget_pause_on_resume_preserves_last_issue_report(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import auto_release as auto
    from run_pipeline import RunPaused
    from test_review_settling import put

    root = tmp_path / "release-review"
    put(root / "v1/round.json", {"version": 1})
    issues = tmp_path / "ISSUES.md"
    original = "# Known issues: A paper v1\n\n- The first version is held.\n"
    issues.write_text(original)
    plan = dict(settling_policy=7, review_workflow={"accept_limitations": 1}, cone_nodes=1)
    pipeline = SimpleNamespace(run_dir=tmp_path, plan=plan, config=SimpleNamespace(archive=tmp_path),
                               refresh_budgets=lambda: None, family_budget=None)

    def review(*args, **kwargs):
        raise RunPaused("The next reader needs more calls.")

    monkeypatch.setattr(auto, "review", review)
    monkeypatch.setattr(auto, "series_preferences", lambda _: {})
    args = SimpleNamespace(no_dispatch=False, call_cap=100, preferences=None, source_pdf=None)
    with pytest.raises(RunPaused, match="next reader needs more calls"):
        auto.drive(pipeline, args)
    assert issues.read_text() == original
    assert "The next reader needs more calls." in (tmp_path / "STOP.md").read_text()
