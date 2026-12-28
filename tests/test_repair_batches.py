"""Regressions for the repair work list and per-edit protection."""

import json
from pathlib import Path

import pytest

from packet_prompt import with_manifest


def test_claude_manifest_projects_oversized_inputs(tmp_path):
    from packet_prompt import read_packet

    task = with_manifest("Read repairs.json and manuscript.md.", ["repairs.json", "manuscript.md"])
    repairs = tmp_path / "repairs.json"
    repairs.write_text(json.dumps({"findings": {str(i): "x" * 450 for i in range(400)},
                                   "long": "é" * 2100}))
    manuscript = tmp_path / "manuscript.md"
    manuscript.write_text("A short paragraph.\n")
    original = repairs.read_bytes()
    with read_packet(tmp_path, task) as view:
        assert view.prompt != task
        parts = list(view.inputs)
        assert len(parts) > 2
        for name in parts:
            contents = (tmp_path / name).read_text()
            assert len(contents.encode()) <= 60_000
            assert max(map(len, contents.splitlines()), default=0) < 2000
            assert f"`{name}`" in view.prompt
        assert "read these parts in order" in view.prompt
        assert "`manuscript.md`" in view.prompt
    assert repairs.read_bytes() == original
    assert not any((tmp_path / name).exists() for name in parts)


def test_protected_edits_are_skipped_individually():
    from repair_batches import merge_edits

    from front_matter import heading

    fields = dict(title="Title", short_title="Short title", byline="Author", footnote="Footnote",
                  written_by="Written by the author.", about="About.", companion="A companion",
                  source_disclaimer="Disclaimer.")
    source = heading(fields) + "\n\n**Abstract.** Abstract.\n\n## Introduction\n\nDisclaimer.\n\nWrong sign.\n"
    patches = [
        ("batch", 1, {"old": "A companion", "new": "Version 2 · A companion"}),
        ("batch", 2, {"old": "Disclaimer.", "new": "Changed."}),
        ("batch", 3, {"old": "Wrong sign.", "new": "Correct sign."}),
    ]
    revised, applied, refused = merge_edits(source, patches, fields)
    assert revised == source.replace("Wrong sign.", "Correct sign.")
    assert applied == {("batch", 3)}
    assert [row["edit"] for row in refused] == [1, 2]


def test_batch_plan_includes_ledger_only_ids_and_exact_evidence(tmp_path):
    from repair_batches import plan, validate_answer
    from review_settling import citation_key
    from run_pipeline import PipelineError
    import pytest

    directory = tmp_path / "v1"
    evidence = directory / "inputs/evidence"
    lean = evidence / "source/Proof.lean"
    lean.parent.mkdir(parents=True)
    lean.write_text("theorem Proof.bound : True := by\n  trivial\n")
    (evidence / "coverage.json").write_text(json.dumps(dict(root="Proof.bound", declarations={
        "Proof.bound": dict(file="Proof.lean", lines=[1, 2])})))
    (evidence / "source-paper.txt").write_text("=== PDF page 1 ===\nThe published result.\n")
    passages = [f"The passage at line {n} cites [VP26, p. 1]." for n in range(1, 32)]
    (directory / "inputs/manuscript.md").write_text("\n".join(passages) + "\n")
    rows = [dict(key="VP26", line=n, claim=passage, status="UNVERIFIABLE", locator="p. 1",
                 passage="[VP26, p. 1]", reason="edition binding absent") for n, passage in enumerate(passages, 1)]
    (evidence / "citation-verification.json").write_text(json.dumps({"citations": rows}))
    obligation_ids = [f"citation/{citation_key(row, passages)}" for row in rows]
    held = [f"{key}: edition binding absent" for key in obligation_ids]
    current = dict(blockers=held, obligations=[
        dict(id=key, category="unknown", blocker=blocker) for key, blocker in zip(obligation_ids, held)])
    state = dict(version=1, hashes={"evidence/source/Proof.lean": "frozen"})
    batches, count = plan(directory, state, current)
    assert count == 31
    assert [key for batch in batches for key in batch.ids] == obligation_ids
    assert len(batches) > 1
    batch = batches[-1]
    last_id = obligation_ids[-1]
    row_index, = batch.context["by_obligation"][last_id]
    assert batch.context["citation_rows"][row_index] == rows[-1]
    assert batch.before.splitlines()[30] == passages[-1]
    assert "theorem Proof.bound : True" in batch.evidence["evidence/source/Proof.lean"]
    assert "The published result." in batch.evidence["evidence/source-paper.txt"]
    answers = {key: dict(status="verify", reason="The cited text is verbatim.", edits=[]) for key in batch.ids}
    validate_answer(dict(edits=[], answers=answers), batch)
    del answers[last_id]
    with pytest.raises(PipelineError, match="answer every listed obligation"):
        validate_answer(dict(edits=[], answers=answers), batch)


def test_merge_rejects_conflicts_and_coalesces_identical_patches():
    import pytest
    from repair_batches import merge_edits
    from run_pipeline import PipelineError

    source = "The sign is negative."
    patch = {"old": "negative", "new": "positive"}
    result, applied, refused = merge_edits(source, [("001", 1, patch), ("002", 2, patch)], None)
    assert result == "The sign is positive."
    assert applied == {("001", 1), ("002", 2)}
    assert refused == []
    with pytest.raises(PipelineError, match="Overlapping repair patches"):
        merge_edits(source, [("001", 1, patch), ("002", 2, dict(patch, new="zero"))], None)


def test_repair_budget_requires_enough_for_the_next_round(tmp_path):
    from types import SimpleNamespace

    import pytest
    from auto_release import repair_budget
    from run_pipeline import RunPaused

    directory = tmp_path / "run/release-review/v1"
    folder = directory / "verify-citations"
    folder.mkdir(parents=True)
    (folder / "editions.json").write_text(json.dumps({str(n): str(n) for n in range(6)}))
    claude = dict(engine=dict(backend="claude", family="Claude"))
    codex = dict(engine=dict(backend="codex", family="Codex"))
    state = dict(version=1, slots={"adversarial-2": codex, "journal-1": claude, "journal-2": claude},
                 review_workflow={"features": ["collateral-check"]})
    pipeline = SimpleNamespace(run_dir=directory.parents[1], plan={"release_layout": "required"},
                               config=SimpleNamespace(settings=lambda role: SimpleNamespace(
                                   family={"lit": "Codex", "writer": "Claude"}[role])))
    attempts = SimpleNamespace(records=lambda: [None] * 20, all_records=lambda: [None] * 100,
                               call_cap=114, no_dispatch=True)
    batches = [SimpleNamespace(label=f"{n:03d}", ids=[str(n)], obligations=[{"lines": [n]}]) for n in (1, 2)]
    with pytest.raises(RunPaused, match="raise the total call cap to 115"):
        repair_budget(pipeline, directory, state, attempts, batches, 2)
    plan = json.loads((directory / "auto-repair-plan.json").read_bytes())
    assert plan["budget"]["by_family"] == {"Claude": 6, "Codex": 9}
    attempts.call_cap = 115
    repair_budget(pipeline, directory, state, attempts, batches, 2)
    stage = directory / "auto-repair-batch-001"
    stage.mkdir()
    (stage / "result.json").write_text("{}")
    (stage / "anchor-resolution.json").write_text('{"deferred": ["1"]}')
    with pytest.raises(RunPaused, match="raise the total call cap to 115"):
        attempts.call_cap = 114
        repair_budget(pipeline, directory, state, attempts, batches, 2)
    plan = json.loads((directory / "auto-repair-plan.json").read_bytes())
    assert {"stage": "V1 repair follow-ups", "family": "Claude", "calls": 1} in plan["budget"]["stages"]
    attempts.call_cap = None
    attempts.cap_required = True
    repair_budget(pipeline, directory, state, attempts, batches, 2)
    plan = json.loads((directory / "auto-repair-plan.json").read_bytes())
    assert plan["budget"]["cap"] is None and plan["budget"]["used"] == 100


def test_release_transport_sends_readable_parts_and_archives_the_rendered_manifest(tmp_path, monkeypatch):
    from hashlib import sha256
    from types import SimpleNamespace

    from model_config import Model
    from packet_prompt import ENTRY, MANIFEST
    from release_review import provider_text
    from review_replies import prepare_reply
    from run_pipeline import Job

    model = Model("claude", "offline", "high", "Claude")
    packet = tmp_path / "packet"
    packet.mkdir()
    staged = {"editions.json": json.dumps({"source": "word " * 5000}).encode(),
              "manuscript.md": b"line\n" * 5000,
              "source-paper.pdf": (Path(__file__).parent / "fixtures/source-paper.pdf").read_bytes(),
              "source-paper.txt": b"=== PDF page 1 ===\nThe theorem is printed here.\n"}
    for name, data in staged.items():
        (packet / name).write_bytes(data)
    dispatched = {name: sha256(data).hexdigest() for name, data in staged.items()}
    task = with_manifest("Read the staged packet.", staged)
    received = {}

    def subprocess_reply(argv, *, cwd, input, stdout, **kwargs):
        prompt = input.decode()
        parts = {}
        for match in ENTRY.finditer(prompt.partition(MANIFEST)[2]):
            content = (cwd / match[1]).read_bytes()
            assert len(content) <= 19_000
            assert len(content.splitlines()) <= 1800
            assert max(map(len, content.decode().splitlines())) < 2000
            parts[match[1]] = sha256(content).hexdigest()
        assert len(parts) >= 4
        assert "The page-marked text for `source-paper.pdf` is supplied as `source-paper.txt`." in prompt
        assert all(not name.endswith(".pdf") and "source-paper.part-" not in name for name in parts)
        assert parts["source-paper.txt"] == sha256(staged["source-paper.txt"]).hexdigest()
        received.update(prompt=prompt, inputs={name: digest for name, digest in parts.items() if name not in dispatched})
        stdout.write(json.dumps([dict(type="system", subtype="init", apiKeySource="none"),
                                 dict(type="result", subtype="success", result="Checked.")]))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("model_backends.subprocess.run", subprocess_reply)

    def invoke(job, dispatch, *, prepare):
        prepare(1)
        return dispatch()

    attempts = SimpleNamespace(worker=lambda job: job, invoke=invoke)
    for stage in ("reader", "adjudicate", "citations", "delta", "collateral", "layout",
                  "gate-verification", "optional-cut", "repair-batch", "verify-batch", "abstract"):
        folder = tmp_path / "run/release-review/v1" / stage
        folder.mkdir(parents=True)
        job = Job("release-review", folder, packet, task, model, False, (), (), grader=stage)
        result = provider_text(job, packet, task, attempts, {}, read_files=stage != "reader",
                               prepare=lambda attempt: prepare_reply(job, attempt, dict(prompt=task), dispatched))
        assert result == "Checked."
        receipt = json.loads((folder / "reply-1.json").read_bytes())
        assert receipt["read_view"] == received
        assert receipt["dispatch_inputs"] == dispatched
        assert receipt["packet"]["prompt"] == task
    assert {path.name: path.read_bytes() for path in packet.iterdir()} == staged


def test_held_finding_recovers_passage_from_the_reader_observation(tmp_path):
    from repair_batches import plan

    directory = tmp_path / "v1"
    inputs = directory / "inputs"
    inputs.mkdir(parents=True)
    exact = "The exposition uses the smaller constant."
    (inputs / "manuscript.md").write_text(f"First line.\n{exact}\nLast line.\n")
    key = "v1/adversarial-1/F7"
    original = dict(manuscript_line=2, line=40, quote=exact, observation="The comparison uses the larger constant.")
    (directory / "findings.json").write_text(json.dumps({key: original}))
    blocker = f"{key}: math-evidence check failed"
    batches, count = plan(directory, dict(version=1), dict(blockers=[blocker]))
    assert count == 1
    batch, = batches
    assert batch.obligations[0]["lines"] == [2]
    assert batch.findings[key]["reader_finding"] == original
    assert batch.before.splitlines()[1] == exact


def test_anchor_recovers_the_real_manuscript_span():
    from repair_batches import merge_edits

    source = 'Before.\n“Ｃafe\u0301”  —\n bound (k = 142 > 1692).†\nAfter.'
    patch = {"old": '"Café" - bound (k = 142 > 1692)†', "new": "The bound is strict."}
    revised, applied, refused = merge_edits(source, [("004", 15, patch)], None)
    assert revised == "Before.\nThe bound is strict.\nAfter."
    assert applied == {("004", 15)}
    assert refused == []


def test_anchor_refusals_leave_other_edits_intact():
    from repair_batches import merge_edits

    source = ("Unique heading.\nThe bound is 1.42.\nThe bound is strict.\n“A label.”\n“A label.”"
              "\nThe value is 142%.\nThe total is 1,420.")
    edits = [
        ("001", 1, {"old": "Unique heading.", "new": "New heading."}),
        ("001", 2, {"old": "The bound is 1.43.", "new": "A replacement."}),
        ("001", 3, {"old": "The bound is exact.", "new": "A replacement."}),
        ("001", 4, {"old": '"A label."', "new": "A replacement."}),
        ("001", 5, {"old": "The bound is 142.", "new": "A replacement."}),
        ("001", 6, {"old": "The bound is strict!?;", "new": "A replacement."}),
        ("001", 7, {"old": "The value is 142.", "new": "A replacement."}),
        ("001", 8, {"old": "The total is 1.", "new": "A replacement."}),
    ]
    result, applied, refused = merge_edits(source, edits, None)
    assert result == source.replace("Unique heading.", "New heading.")
    assert applied == {("001", 1)}
    assert [(row["edit"], row["match_count"]) for row in refused] == [
        (2, 0), (3, 0), (4, 2), (5, 0), (6, 0), (7, 0), (8, 0),
    ]
    assert refused[0]["nearest"] == {"line": 2, "passage": "The bound is 1.42."}
    assert 'Edit 2' in refused[0]["reason"]
    assert repr("The bound is 1.43.") in refused[0]["reason"]
    assert "0 matches" in refused[0]["reason"]
    assert "line 2" in refused[0]["reason"]


def test_anchor_accepts_two_punctuation_edits_and_prefers_an_exact_match():
    from repair_batches import AnchorResolver

    source = 'Use the (strict), bound. Forms “A label” and "A label".'
    resolver = AnchorResolver(source)
    span, error = resolver.locate(dict(old="Use the [strict), bound.", new="Use the bound."), 1)
    assert error is None and source[slice(*span)] == "Use the (strict), bound."
    span, error = resolver.locate(dict(old='"A label"', new='"New label"'), 2)
    assert error is None and source[slice(*span)] == '"A label"'


def test_anchor_diagnostic_quotes_the_match_inside_a_long_line():
    from repair_batches import AnchorResolver

    source = "The time is 143.\n" + "Background sentence. " * 25 + "The bound is 142. Other context."
    span, error = AnchorResolver(source).locate(dict(old="The bound is 143.", new="The bound is 144."), 2)
    assert span is None
    assert error["nearest"] == {"line": 2, "passage": "The bound is 142."}


def test_partial_reply_retries_only_the_unserved_obligation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import pytest
    from auto_release import repair
    from repair_batches import Batch
    from run_pipeline import RunPaused

    v1 = tmp_path / "run/release-review/v1"
    (v1 / "inputs").mkdir(parents=True)
    parent = "The sign is negative.\nThe value is 142.\n"
    (v1 / "inputs/manuscript.md").write_text(parent)
    model = dict(backend="claude", model="offline", effort="high", family="Claude")
    state = dict(version=1, slots={"journal-2": {"engine": model}})
    batch = Batch(1, [dict(id=key, lines=[line]) for key, line in [
        ("sign", 1), ("value", 2), ("shared", 1)]], {}, {}, parent, {})
    attempts = SimpleNamespace(records=list, retry_validation=True,
                               admit=lambda jobs: {jobs[0].engine: {}}, packet_directory=lambda: tmp_path)
    wrong = dict(old="The value is 143.", new="The value is 144.")
    right = dict(old="The value is 142.", new="The value is 144.")
    sign = dict(old="negative", new="positive")

    def answer(*indices):
        return dict(status="repaired", reason="Checked the supplied passage.", edits=list(indices))

    def transport(job, packet, task, attempts, login, *, read_files, prepare):
        if job.grader.endswith("-followup"):
            failure, = json.loads((packet / "anchor-failures.json").read_bytes())
            assert failure["nearest"] == {"line": 2, "passage": right["old"]}
            assert failure["obligations"] == ["shared", "value"]
            assert [row["id"] for row in json.loads((packet / "repairs.json").read_bytes())["obligations"]] == ["value"]
            return json.dumps(dict(edits=[right], answers={"value": answer(1)}))
        return json.dumps(dict(edits=[sign, wrong], answers={
            "sign": answer(1), "value": answer(2), "shared": answer(1, 2),
        }))

    monkeypatch.setattr("review_revision.provider_text", transport)

    def capped():
        log = json.loads((v1 / "auto-repair-batch-001/anchor-resolution.json").read_bytes())
        assert log["applied"] == [1] and log["deferred"] == ["value"]
        raise RunPaused("Cap leaves no follow-up call")

    with pytest.raises(RunPaused, match="Cap leaves no follow-up call"):
        repair(v1, state, {}, attempts, [batch], {}, capped)
    assert not (v1 / "auto-repair-batch-001-followup/result.json").exists()

    def verifier(directory, state, attempts, files, ids, stage, instruction, **kwargs):
        if stage == "auto-verify-batch-001":
            answers = json.loads(files["answers.json"].read_bytes())
            assert answers["sign"]["applied"] == answers["shared"]["applied"] == [sign]
            assert answers["value"]["applied"] == [right]
            excerpts = json.loads(files["candidate-excerpts.json"].read_bytes())
            assert excerpts == [{"line": 1, "lines": ["The sign is positive.", "The value is 144."]}]
        rows = {key: dict(verdict="verified", reason="Fixture evidence checked.") for key in ids}
        folder = directory / stage
        folder.mkdir()
        (folder / "result.json").write_text(json.dumps(rows))
        return rows

    monkeypatch.setattr("auto_release.verdicts", verifier)
    monkeypatch.setattr("auto_release.evidence_files", lambda *args: {})
    monkeypatch.setattr("review_settling.preflight", lambda *args, **kwargs: None)
    candidate, receipt = repair(v1, state, {}, attempts, [batch], {}, lambda: None)
    assert candidate.read_text() == "The sign is positive.\nThe value is 144.\n"
    assert json.loads(receipt.read_bytes())["coverage"] == {
        key: {"batch": "001", "status": "repaired", "verdict": "verified"} for key in batch.ids
    }
    refusal, = json.loads((v1 / "auto-refused-edits.json").read_bytes())
    assert refusal["edit"] == 2 and refusal["obligations"] == ["shared", "value"]


def test_cross_batch_mechanical_reconciliation():
    from repair_batches import AnchorResolver
    from repair_merge import apply, prepare

    source = "A brown fox jumps.\nA small dog rests.\nThe field is real and finite.\nOld title. Old subtitle."
    proposals = [
        ("001", 1, dict(old="brown fox", new="red fox")),
        ("002", 1, dict(old="brown fox", new="red fox")),
        ("001", 2, dict(old="A small dog rests.", new="A small dog sleeps.")),
        ("002", 2, dict(old="small dog", new="young dog")),
        ("001", 3, dict(old="The field is real", new="The field is complex")),
        ("002", 3, dict(old="is real and finite.", new="is real and countable.")),
        ("001", 4, dict(old="Old title. ", new="New title. ")),
        ("002", 4, dict(old="Old subtitle.", new="New subtitle.")),
    ]
    merge = prepare(source, proposals[::-1], AnchorResolver(source), None, complete=True)
    text, applied = apply(source, merge.patches, None)
    assert text == "A red fox jumps.\nA young dog sleeps.\nThe field is complex and countable.\nNew title. New subtitle."
    assert set(applied) == {(f"{batch:03}", edit) for batch in (1, 2) for edit in range(1, 5)}
    assert not merge.conflicts
    assert [(row["method"], row["line"], row["new"]) for row in merge.report["mechanical"]] == [
        ("identical", 1, "red fox"),
        ("nested", 2, "A young dog sleeps."),
        ("overlap", 3, "The field is complex and countable."),
        ("adjacent", 4, "New title. New subtitle."),
    ]


def test_cross_batch_conflicting_nested_and_transitive_overlap():
    from repair_batches import AnchorResolver
    from repair_merge import apply, prepare

    source = "A small dog rests.\nOne single simple statement ends.\nA separate note."
    proposals = [
        ("001", 1, dict(old="A small dog rests.", new="A puppy sleeps.")),
        ("002", 1, dict(old="small dog", new="young dog")),
        ("001", 2, dict(old="One single simple", new="One long simple")),
        ("002", 2, dict(old="single simple statement", new="complicated simple statement")),
        ("003", 1, dict(old="statement ends.", new="statement concludes.")),
        ("003", 2, dict(old="separate note", new="clarifying note")),
    ]
    merge = prepare(source, proposals, AnchorResolver(source), None, complete=True)
    assert [(row["line"], row["passage"]) for row in merge.report["conflicts"]] == [
        (1, "A small dog rests."),
        (2, "One single simple statement ends."),
    ]
    assert [len(group) for group in merge.conflicts] == [2, 3]
    text, applied = apply(source, merge.patches, None)
    assert text == source.replace("separate note", "clarifying note")
    assert set(applied) == {("003", 2)}


@pytest.mark.parametrize("held", [False, True])
def test_layout_packet_tracks_the_original_paragraph_across_splits(tmp_path, held):
    import repair_batches
    from auto_release import batch_files

    key = "layout/paragraph/310f58accef6717bd0f0/1"
    items = [f"- (T{i}) Statement {i}." for i in range(1, 10)]
    original = ["Before.", "", *items, "", "After."]
    split = ["Preface.", "", "Before.", "", *items[:2], "", *items[2:7], "", *items[7:], "", "After."]
    source = "\n".join(split) + "\n"

    def disposition(line):
        blocker = f"{key}: Line {line}: paragraph has 379 words (limit 200)"
        return dict(blockers=[blocker], obligations=[dict(id=key, category="layout", blocker=blocker)])

    directory = tmp_path / "v1"
    (directory / "inputs").mkdir(parents=True)
    (directory / "inputs/manuscript.md").write_text("\n".join(original) + "\n")
    current = disposition(3)
    state = dict(version=1)
    kwargs = dict(source=source, residue={key: "T3–T7 still need a break."}, round_number=2)
    if held:
        (directory / "disposition.json").write_text(json.dumps(current))
        directory = tmp_path / "v2"
        (directory / "inputs").mkdir(parents=True)
        (directory / "inputs/manuscript.md").write_text(source)
        current = disposition(5)
        state = dict(version=2, repair_holds={key: "No independent reader"})
        kwargs = {}
    (batch,), _ = repair_batches.plan(directory, state, current, **kwargs)
    files = batch_files(directory, batch, {}, current, state=state)
    row, = json.loads(files["repairs.json"].read_text())["obligations"]
    assert row["regions"] == [[5, 6], [8, 12], [14, 15]]
    excerpt = files["manuscript.md"].read_text().splitlines()
    assert [line for line in excerpt if line] == items
    for start, end in row["regions"]:
        assert excerpt[start-1:end] == split[start-1:end]
    passages = json.loads(files["passages-and-citations.json"].read_text())["passages"]
    assert [line for part in passages for line in part["lines"] if line] == items


def test_new_plans_keep_paragraph_obligations_together_and_replay_old_assignments(tmp_path, monkeypatch):
    import repair_batches

    directory = tmp_path / "v1"
    inputs = directory / "inputs"
    inputs.mkdir(parents=True)
    (inputs / "manuscript.md").write_text("First paragraph.\n\nWrapped paragraph\ncontinues here.\n\nLast paragraph.\n")
    current = {"blockers": ["a: Line 1", "b: Line 3", "c: Line 4", "d: Line 6", "e: Global check"]}
    monkeypatch.setattr(repair_batches, "BATCH_COUNT", 2)
    batches, count = repair_batches.plan(directory, {"version": 1}, current)
    assert count == 5
    assert [batch.ids for batch in batches] == [["a"], ["b", "c"], ["d", "e"]]
    assert {row["id"]: row["regions"] for batch in batches for row in batch.obligations} == {
        "a": [(1, 1)], "b": [(3, 4)], "c": [(3, 4)], "d": [(6, 6)], "e": [(1, 6)],
    }
    (directory / "auto-repair-plan.json").write_text(json.dumps({
        "batches": [{"ids": ids} for ids in [["a", "b"], ["c", "d"], ["e"]]],
    }))
    batches, _ = repair_batches.plan(directory, {"version": 1}, current)
    assert [batch.ids for batch in batches] == [["a", "b"], ["c", "d"], ["e"]]
    assert all("regions" not in row for batch in batches for row in batch.obligations)


@pytest.mark.parametrize("invalid", [None, "coverage", "anchor", "protected"])
def test_cross_batch_conflict_is_budgeted_and_checked_by_both_batches(tmp_path, monkeypatch, invalid):
    from types import SimpleNamespace

    from auto_release import repair, repair_budget
    from repair_batches import Batch
    from run_pipeline import PipelineError, RunPaused

    directory = tmp_path / "run/release-review/v1"
    (directory / "inputs").mkdir(parents=True)
    tail = "\n\n## Introduction\n\nOther text.\n"
    passage = "The limit is small."
    parent = passage + tail
    (directory / "inputs/manuscript.md").write_text(parent)
    codex = dict(backend="codex", model="offline", effort="high", family="Codex")
    claude = dict(backend="claude", model="offline", effort="high", family="Claude")
    # The successful path leaves Codex independent of both writers and the Claude reconciliation.
    state = dict(version=1, reviser_slot="journal-1", slots={
        "journal-1": {"engine": claude}, "journal-2": {"engine": codex}, "adversarial-2": {"engine": codex},
    })
    batches = [Batch(n, [dict(id=key, lines=[1], blocker=blocker)], {key: {"edit": finding}}, {}, parent, {})
               for n, (key, blocker, finding) in enumerate([
                   ("range", "State the applicable range.", "Require positive indices."),
                   ("value", "State the exact limit.", "Give the limit 3.")], 1)]
    pipeline = SimpleNamespace(run_dir=directory.parents[1], plan={},
                               config=SimpleNamespace(settings=lambda role: SimpleNamespace(family="Codex")))
    records = []
    attempts = SimpleNamespace(records=lambda: records, all_records=lambda: records, call_cap=10, no_dispatch=True, retry_validation=True,
                               admit=lambda jobs: {jobs[0].engine: {}}, packet_directory=lambda: tmp_path)
    replacement = dict(old=passage, new="For positive indices, the limit is 3.")
    sent = []

    def answer(reason):
        return dict(status="repaired", reason=reason, edits=[1])

    def transport(job, packet, task, attempts, login, *, read_files, prepare):
        records.append({"id": len(records)+1, "job": job.name})
        if job.grader.startswith("auto-reconcile-"):
            request = json.loads((packet / "reconciliation.json").read_bytes())
            assert job.engine.backend == "claude"
            assert request["passage"] == passage
            assert [row["obligations"] for row in request["edits"]] == [["range"], ["value"]]
            assert [row["new"] for row in request["edits"]] == [
                "For positive indices, the limit exists.", "The limit is exactly 3.",
            ]
            assert [row["findings"] for row in request["obligations"]] == [
                {"range": {"edit": "Require positive indices."}}, {"value": {"edit": "Give the limit 3."}},
            ]
            sent.append(request)
            answers = {"range": answer("States the range."), "value": answer("Gives the limit.")}
            edit = replacement.copy()
            if invalid == "coverage":
                del answers["value"]
            elif invalid == "anchor":
                edit["old"] = "limit is small"
            elif invalid == "protected":
                edit["new"] = "Version 2. " + edit["new"]
            return json.dumps(dict(edits=[edit], answers=answers))
        key, new = (("range", "For positive indices, the limit exists.") if job.grader.endswith("001")
                    else ("value", "The limit is exactly 3."))
        return json.dumps(dict(edits=[dict(old=passage, new=new)], answers={key: answer("Proposed edit.")}))

    def verifier(directory, state, attempts, files, ids, stage, instruction, **kwargs):
        if stage.startswith("auto-verify-batch-"):
            key, = ids
            answer = json.loads(files["answers.json"].read_bytes())[key]
            if invalid:
                assert answer == dict(status="verify", reason="Proposed edit.", applied=[], refused=[1])
                expected_text = passage
            else:
                assert answer["applied"] == [replacement]
                assert answer["status"] == "repaired" and "Reconciliation:" in answer["reason"]
                expected_text = replacement["new"]
            assert json.loads(files["candidate-excerpts.json"].read_bytes()) == [
                {"line": 1, "lines": [expected_text, ""]},
            ]
        decision = dict(verdict="repair", reason="Conflicting replacement still needed.") if invalid else dict(
            verdict="verified", reason="Fixture verified the replacement.")
        rows = dict.fromkeys(ids, decision)
        folder = directory / stage
        folder.mkdir(exist_ok=True)
        (folder / "result.json").write_text(json.dumps(rows))
        return rows

    monkeypatch.setattr("review_revision.provider_text", transport)
    monkeypatch.setattr("auto_release.verdicts", verifier)
    monkeypatch.setattr("auto_release.evidence_files", lambda *args: {})
    monkeypatch.setattr("review_settling.preflight", lambda *args, **kwargs: None)

    def budget():
        repair_budget(pipeline, directory, state, attempts, batches, 2)

    with pytest.raises(RunPaused, match="raise the total call cap to 11"):
        repair(directory, state, {}, attempts, batches, {}, budget)
    assert not sent
    plan = json.loads((directory / "auto-repair-plan.json").read_bytes())
    assert {"stage": "V1 repair reconciliation", "family": "Claude", "calls": 1} in plan["budget"]["stages"]
    attempts.call_cap = 11
    if invalid:
        message = {"coverage": "answer every listed obligation", "anchor": "exactly the supplied union",
                   "protected": "Version labels cannot be added"}[invalid]
        with pytest.raises(PipelineError, match="Unresolved repair obligations"):
            repair(directory, state, {}, attempts, batches, {}, budget)
        assert len(sent) == 1
        assert (directory / "auto-candidate.md").read_text() == parent
        conflict, = json.loads((directory / "merge-reconciliation.json").read_bytes())["conflicts"]
        assert conflict["unresolved"] == ["range", "value"]
        assert message in conflict["reason"]
        return
    for _ in range(2):
        candidate, receipt = repair(directory, state, {}, attempts, batches, {}, budget)
        assert candidate.read_text() == replacement["new"] + tail
        assert json.loads(receipt.read_bytes())["coverage"] == {
            "range": {"batch": "001", "status": "repaired", "verdict": "verified"},
            "value": {"batch": "002", "status": "repaired", "verdict": "verified"},
        }
    assert len(sent) == 1
    report = json.loads((directory / "merge-reconciliation.json").read_bytes())
    conflict, = report["conflicts"]
    assert conflict["replacement"] == replacement
    assert conflict["obligations"] == ["range", "value"]


def test_explicit_regions_do_not_expose_intervening_or_neighboring_text(tmp_path):
    from repair_batches import plan

    directory = tmp_path / "v1"
    (directory / "inputs").mkdir(parents=True)
    (directory / "inputs/manuscript.md").write_text("Outside\nA\nB\nIntervening\nC\nOutside\n")
    row = dict(id="layout/paragraph/example/1", blocker="Split this list", regions=[[2, 3], [5, 5]])
    current = dict(obligations=[row], blockers=[row["blocker"]])
    (batch,), _ = plan(directory, dict(version=1), current)
    assert batch.before.splitlines() == ["", "A", "B", "", "C", ""]
    assert batch.context["passages"] == [dict(line=2, lines=["A", "B"]), dict(line=5, lines=["C"])]
