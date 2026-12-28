import json
from hashlib import sha256
from types import SimpleNamespace

import pytest

import auto_release
import repair_evidence
import repair_routing
from front_matter import citation_text, heading
from repair_batches import Batch
from run_pipeline import PipelineError, RunPaused


FIELDS = dict(title="Title", short_title="Short title", byline="Owner",
              footnote="ORCID [0000](https://orcid.org/0000)", written_by="Written by Claude.",
              companion="A companion", about="About.", source_disclaimer="Source disclaimer.")


def test_template_exemption_preserves_body_coordinates_and_mixed_body_repair():
    source = heading(FIELDS) + "\n\nSource disclaimer.\n\nBody cites https://orcid.org/0000.\n"
    from citation_inventory import inventory
    masked = citation_text(source, FIELDS)
    rows = inventory(source, masked, settling=True)["occurrences"]
    start = source.index("https://orcid.org/0000", source.index("Body"))
    assert [(row["span"], row["line"], row["passage"]) for row in rows] == [
        ([start, start + len("https://orcid.org/0000")], 17, "https://orcid.org/0000")]
    batch = Batch(1, [], {}, {}, source, {})
    contact = dict(id="contact", lines=[7], blocker="Verify the ORCID in the releasing author footnote")
    mixed = dict(id="mixed", lines=[15, 17], blocker="Keep the disclaimer and repair the citation in the body")
    companion = dict(id="companion", lines=[11], blocker="Owner to supply the five titles.")
    assert repair_routing.classify(contact, batch, "", source, FIELDS).kind == "template-owned"
    assert repair_routing.classify(mixed, batch, "", source, FIELDS).kind == "repair"
    assert repair_routing.classify(companion, batch, "", source, FIELDS).preference == "companions"


def test_packet_includes_cited_lean_range_and_frozen_artifact(tmp_path):
    directory = tmp_path / "v1"
    evidence = directory / "inputs/evidence"
    lean = evidence / "source/Paper/Flat.lean"
    lean.parent.mkdir(parents=True)
    lean.write_text("\n".join(f"-- original {n}" for n in range(1, 401)) + "\n")
    log = evidence / "build.log"
    log.write_text("Lean build passed.\n")
    hashes = {str(path.relative_to(directory / "inputs")): sha256(path.read_bytes()).hexdigest()
              for path in (lean, log)}
    state = dict(hashes=hashes)
    clues = "Paper/Flat.lean:134–151, evidence/build.log, Paper/Rate.lean:488 and supplements/build.log"
    sources, required = repair_evidence.collect(state, clues, clues, {"Paper/Flat.lean": lean.read_text().splitlines()},
                                               {"Paper/Flat.lean": [(327, 330)]}, {})
    name = "evidence/source/Paper/Flat.lean"
    assert required == dict(files={name: [[134, 151], [327, 330]], "evidence/build.log": None},
                            unavailable=["Paper/Rate.lean:488", "supplements/build.log"])
    packet = tmp_path / "Flat.lean"
    packet.write_text(sources[name])
    staged = repair_evidence.bind(directory, state, required, {name: packet})
    assert staged["evidence/build.log"].read_text() == "Lean build passed.\n"
    assert "-- original 134\n" in packet.read_text()
    assert "-- original 151\n" in packet.read_text()
    assert repair_evidence.prose_lean_locations(
        "Paper/Flat.lean:327 shows a use. The declaration at line 151 is missing from Flat.lean.",
        {"Paper/Flat.lean": []}) == ["Paper/Flat.lean:151"]
    packet.write_text(packet.read_text().replace("-- original 134\n", ""))
    with pytest.raises(PipelineError, match="Incomplete repair evidence packet"):
        repair_evidence.bind(directory, state, required, {name: packet})
    assert list(repair_evidence.manuscript_lines("original lines 7–9, 13 and 16", {n: [n+5] for n in range(20)})) == [
        12, 13, 14, 18, 21]


def test_only_shipped_supplement_links_survive():
    source = "See [build](supplements/build.log) and [axioms](supplements/axioms.log)."
    assert repair_evidence.prune_supplements(source, {"supplements/axioms.log"}) == (
        "See build and [axioms](supplements/axioms.log).", ["supplements/build.log"])


def test_citation_fetch_binds_verbatim_quote_and_reuses_one_source(tmp_path, monkeypatch):
    directory = tmp_path / "run/release-review/v1"
    directory.mkdir(parents=True)
    url = "https://example.org/paper"
    candidate = directory / "candidate.md"
    candidate.write_text("- A. Author. *The Title*. Journal 4, 2025.\n")
    body = "The Title\nA. Author\nJournal 4, 2025"
    edition = body.encode()
    row = dict(url=url, key="Author", line=1, claim=candidate.read_text().strip(), locator="", kind="bibliography")
    batch = Batch(1, [], {}, {"by_obligation": {"citation/key": [1]}, "citation_rows": {1: row}}, "", {})
    obligation = dict(id="citation/key", lines=[1], blocker="Check the author, title, venue and year")
    route = repair_routing.classify(obligation, batch, "Empty quote", candidate.read_text(), None)
    groups = list(repair_routing.citation_groups({"citation/key": route, "citation/also": route}))
    assert [[(k, [r["obligation"] for r in rows]) for k, rows in group.items()] for group in groups] == [
        [(url, ["citation/key", "citation/also"])]]
    fetched = []
    def fetch(url, hosts, edition=False):
        fetched.append(url)
        return url, None, body, body.encode(), "text/plain", [url]
    monkeypatch.setattr(repair_routing, "fetch_text", fetch)
    config = SimpleNamespace(settings=lambda role: SimpleNamespace(backend="codex", model="offline",
                                effort="high", family="Codex"), disallowed_hosts=())
    paused = SimpleNamespace(no_dispatch=True)
    args = directory, {"hashes": {}, "slots": {}}, paused, config, groups[0], "auto-citation-r2-001", candidate, candidate.read_text(), auto_release.stored
    with pytest.raises(RunPaused, match="Dispatch disabled"):
        repair_routing.source_check(*args)
    paused.no_dispatch = False

    with_bad_quote = True

    def check(folder, state, attempts, stage, reader, prompt, files, validate, expected, **kwargs):
        requests = json.loads(files["citation-requests.json"].read_text())
        rows = {key: dict(status="VERIFIED", quote="The Title", url=url, locator="", page=0,
                          source_sha256=sha256(edition).hexdigest(), supported_claim=row["claim"],
                          checked="The source gives the title, author, journal and year.") for key in requests}
        if with_bad_quote:
            rows["citation/key:1"]["quote"] = "Invented title"
        validate(rows)
        return rows
    monkeypatch.setattr(repair_routing, "editorial", check)
    outcomes = repair_routing.source_check(*args)
    assert outcomes["citation/key:1"]["status"] == "UNVERIFIABLE"
    assert outcomes["citation/also:1"]["quote"] == "The Title"
    with_bad_quote = False
    checked = repair_routing.source_check(*args)
    assert checked["citation/key:1"]["quote"] == "The Title"
    assert fetched == [url]


@pytest.mark.parametrize("settles,convergence,cap", [
    (3, False, 20), (None, False, 20), (None, True, 20),
    (4, False, None), (None, False, None),
])
def test_residue_loop_checks_only_open_ids_and_stops_after_two_rounds(tmp_path, monkeypatch, settles, convergence, cap):
    directory = tmp_path / "run/release-review/v1"
    (directory / "inputs").mkdir(parents=True)
    source = "Opening.\n\nAn unfinished sentence.\n\nA second unfinished sentence.\n"
    candidate = directory / "inputs/manuscript.md"
    candidate.write_text(source)
    rows = [dict(id=key, line=line, blocker=f"{key}: Finish the sentence", lines=[line])
            for key, line in [("done", 1), ("first", 3), ("second", 5)]]
    current = dict(obligations=rows, blockers=[r["blocker"] for r in rows])
    original = Batch(1, rows, {}, {}, source, {})
    first = auto_release.RepairPass(candidate, {"done": {"verdict": "verified"}},
                                    {"first": "Needs grammar.", "second": "Needs grammar."}, {}, {}, {})
    def verify(directory, state, attempts, files, ids, stage, instruction, **kwargs):
        return {key: dict(verdict="verified" if key == "first" or settles and f"r{settles}-" in stage else "repair",
                          reason="Needs grammar.") for key in ids}
    def edit(directory, state, attempts, stage, author, prompt, files, validate, expected, **kwargs):
        packet = json.loads(files["repairs.json"].read_text())
        edits, answers = [], {}
        for row in packet["obligations"]:
            key = row["id"]
            needle = {"first": "An unfinished sentence.", "second": "A second unfinished sentence."}[key]
            if needle in files["manuscript.md"].read_text().splitlines():
                edits.append(dict(old=needle, new=f"Repaired {key}."))
                answers[key] = dict(status="repaired", reason="Completed.", edits=[len(edits)])
            else:
                answers[key] = dict(status="verify", reason="Text already completed.", edits=[])
        reply = dict(edits=edits, answers=answers)
        validate(reply)
        return reply

    def verifier(*args, **kwargs):
        directory, _, _, _, _, stage, _ = args
        verdicts = verify(*args, **kwargs)
        auto_release.stored(directory, f"{stage}/result.json", json.dumps(verdicts))
        return verdicts
    monkeypatch.setattr(auto_release, "repair_budget", lambda *args, **kwargs: None)
    monkeypatch.setattr(auto_release, "editorial", edit)
    monkeypatch.setattr(auto_release, "verdicts", verifier)
    state = dict(version=1, hashes={}, slots={})
    if convergence:
        state["review_workflow"] = {"convergence": 1}
    attempts = SimpleNamespace(all_records=lambda: [], call_cap=cap)
    args = SimpleNamespace(run_dir=directory.parents[1]), directory, state, current, attempts, [original], first, {}, {}, {}
    if settles:
        result, _ = auto_release.converge(*args)
        assert result.candidate.read_text() == "Opening.\n\nRepaired first.\n\nRepaired second.\n"
        assert {k: v["verdict"] for k, v in result.verified.items()} == {
            "done": "verified", "first": "verified", "second": "verified"}
    elif convergence or cap is None:
        with pytest.raises(RunPaused, match=r"Convergence stopped.*\(1, 1, 1\)") as stopped:
            auto_release.converge(*args)
        assert "budget" not in str(stopped.value)
        assert json.loads((directory / "auto-verify-batch-r4-001/result.json").read_text())["second"]["verdict"] == "repair"
    else:
        with pytest.raises(RunPaused, match="automatic repair limit.*1 item.*0 calls used out of 20"):
            auto_release.converge(*args)
    r3 = json.loads((directory / "auto-residue-r3.json").read_text())
    assert r3["repair_batches"] == [["second"]]


def test_recurrence_stops_uncapped_repair_even_as_open_count_falls(tmp_path, monkeypatch):
    directory = tmp_path / "run/release-review/v1"
    (directory / "inputs").mkdir(parents=True)
    source = "An unfinished proof.\n"
    candidate = directory / "inputs/manuscript.md"
    candidate.write_text(source)
    rows = [dict(id=f"finding-{n}", line=1, blocker=f"finding-{n}: Check the argument", lines=[1])
            for n in range(5)]
    current = dict(obligations=rows, blockers=[row["blocker"] for row in rows])
    batch = Batch(1, rows, {}, {}, source, {})
    pending = {row["id"]: "The proof still needs this step." for row in rows}
    first = auto_release.RepairPass(candidate, {}, pending, {}, {}, {})
    passes = []

    def repair_pass(directory, state, current, attempts, batches, preferences, budget, text, number, **kwargs):
        passes.append(number)
        count = 6 - number
        unresolved = dict(list(pending.items())[:count-1])
        return auto_release.RepairPass(candidate, {}, unresolved, {}, {}, {})

    monkeypatch.setattr(auto_release, "repair_pass", repair_pass)
    monkeypatch.setattr(auto_release, "repair_budget", lambda *args, **kwargs: None)
    attempts = SimpleNamespace(call_cap=None)
    with pytest.raises(auto_release.RepairStalled, match="finding-0 returned three times") as stopped:
        auto_release.converge(SimpleNamespace(run_dir=directory.parents[1]), directory, {"version": 1, "slots": {}}, current,
                              attempts, [batch], first, {}, {}, {})
    assert passes == [2, 3, 4]
    assert stopped.value.open_findings == {"finding-0": "The proof still needs this step."}


@pytest.mark.parametrize("no_dispatch", [False, True])
def test_unreachable_metadata_adds_standard_note_and_owner_preference_stays_editorial(
        tmp_path, monkeypatch, capsys, no_dispatch):
    directory = tmp_path / "run/release-review/v1"
    (directory / "inputs").mkdir(parents=True)
    source = heading(FIELDS) + "\n\nBoth the abstract and body.\n\n- A. Author. *Title*, 2025.\n"
    candidate = directory / "inputs/manuscript.md"
    candidate.write_text(source)
    rows = [dict(id="companion", lines=[11], blocker="Owner to supply the five titles."),
            dict(id="citation/meta", lines=[17], blocker="Check the author, title, venue and year")]
    context = dict(by_obligation={"citation/meta": [1]}, citation_rows={
        1: dict(url="https://example.org/paper", line=17, key="Author, 2025", claim="Metadata")})
    batch = Batch(1, rows, {}, context, source, {})
    first = auto_release.RepairPass(candidate, {}, {r["id"]: "Missing independent evidence." for r in rows}, {}, {}, {})
    current = dict(obligations=rows, blockers=[r["blocker"] for r in rows])
    state = dict(version=1, front_matter=FIELDS, hashes={})
    attempts = SimpleNamespace(records=lambda: [], call_cap=15, no_dispatch=no_dispatch, family_budget=None)
    pipeline = SimpleNamespace(run_dir=directory.parents[1], config=SimpleNamespace(disallowed_hosts=()))
    monkeypatch.setattr(auto_release, "repair_budget", lambda *args, **kwargs: None)
    monkeypatch.setattr(repair_routing, "fetch_text", lambda *args, **kwargs: None)
    if no_dispatch:
        with pytest.raises(RunPaused, match="Dispatch disabled"):
            auto_release.converge(pipeline, directory, state, current, attempts, [batch], first, {}, {}, {})
    else:
        auto_release.converge(pipeline, directory, state, current, attempts, [batch], first, {}, {}, {})
    path = pipeline.run_dir / "preferences.json"
    assert f"Publication preferences: {path}" in capsys.readouterr().out
    form = json.loads(path.read_text())
    assert form == [{"preference": "companions", "proposed_default": "Omit optional companion links.",
                     "status": "proposed, not confirmed",
                     "question": "Whether to list the other papers by title"}]
    if no_dispatch:
        assert first.candidate.read_text() == source
        assert not (directory / "auto-citation-r2-001/sources.json").exists()
        form[0]["answer"] = "List only the first title."
        path.write_text(json.dumps(form))
        auto_release.write_preference_form(pipeline, {"venue": "Publication venue after the novelty check"}, {})
        assert json.loads(path.read_text()) == [
            {"preference": "venue", "proposed_default": "Prepare a local release copy.",
             "status": "proposed, not confirmed",
             "question": "Publication venue after the novelty check"},
            form[0],
        ]
        return
    assert first.candidate.read_text() == source.rstrip() + (
        "\n\n## Citation note\n\n- Author, 2025 — Cited source page unreachable.\n")
    assert first.coverage["citation/meta"] == dict(status="qualified", verdict="verified")


def test_new_initial_plan_keeps_citation_metadata_out_of_the_writer_batches(tmp_path):
    from repair_batches import plan
    from review_settling import citation_key

    directory = tmp_path / "v1"
    evidence = directory / "inputs/evidence"
    evidence.mkdir(parents=True)
    lines = ["Fix this sentence.", "", "- A. Author. *Title*. Journal, 2025."]
    (directory / "inputs/manuscript.md").write_text("\n".join(lines) + "\n")
    row = dict(key="Author", line=3, claim=lines[2], url="https://example.org/paper", status="UNVERIFIABLE")
    (evidence / "citation-verification.json").write_text(json.dumps({"citations": [row]}))
    key = "citation/" + citation_key(row, lines)
    obligations = [dict(id="style", line=1, blocker="style: Fix this sentence"),
                   dict(id=key, line=3, blocker=f"{key}: Check the author, title, venue and year")]
    current = dict(blockers=[r["blocker"] for r in obligations], obligations=obligations)
    state = dict(version=1, hashes={})
    baseline, _ = plan(directory, state, current)
    owned, citation_only = auto_release.initial_routes(directory, state, current, baseline)
    batches, count = plan(directory, state, current, omit=owned.keys() | citation_only.keys())
    assert (count, [batch.ids for batch in batches]) == (1, [["style"]])
    _, _, route = citation_only[key]
    assert route.requests[0]["url"] == "https://example.org/paper"


def test_candidate_lean_coverage_reports_the_corrected_reference(tmp_path):
    directory = tmp_path / "v1"
    evidence = directory / "inputs/evidence"
    evidence.mkdir(parents=True)
    coverage = evidence / "coverage.json"
    coverage.write_text(json.dumps({"declarations": {"Paper.result": {"file": "Paper/Flat.lean", "lines": [134, 151]}}}))
    provenance = evidence / "PROVENANCE.md"
    provenance.write_text("- Paper/Flat.lean (400 lines)\n")
    hashes = {str(path.relative_to(directory / "inputs")): sha256(path.read_bytes()).hexdigest()
              for path in (coverage, provenance)}
    state = dict(hashes=hashes)
    original = "The result is [Paper.old_name].\n"
    candidate = "The result is [Paper.result].\n"
    before, findings = repair_evidence.check_candidate_references(directory, state, original, tmp_path)
    after, remaining = repair_evidence.check_candidate_references(directory, state, candidate, tmp_path)
    assert [(row["reference"], row["reason"]) for row in findings] == [
        ("Paper.old_name", "Unknown frozen Lean declaration: Paper.old_name")]
    assert after == [{"line": 1, "reference": "[Paper.result]", "span": [14, 28], "column": 15}]
    assert remaining == []
