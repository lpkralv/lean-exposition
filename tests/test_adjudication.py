"""Missing-check identity, archived adjudication and editorial reply replay."""

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from collections import Counter

import pytest


FIXTURES = Path(__file__).parent / "fixtures"
PIPELINE = Path(__file__).resolve().parents[1] / "src/engine"
ENGINE = dict(backend="claude", model="fixture-writer", effort="high", family="Claude")
SCOPE_ENGINE = dict(backend="codex", model="fixture-checker", effort="high", family="scope")
CHECK = "adjudicator/missing-check-1"


@pytest.fixture
def review(monkeypatch):
    monkeypatch.syspath_prepend(str(PIPELINE))
    import review_revision
    return review_revision


@pytest.mark.parametrize("spelling", [CHECK, "editor/missing-check-1", "missing-check-1",
                                      "adversarial-1/missing-check-1"])
def test_missing_check_and_group_aliases(review, spelling):
    second = "adjudicator/missing-check-2"
    rows = [dict(id="F1", group=spelling), dict(id=spelling, group=spelling), dict(id=second, group=spelling)]
    review.ruling_ids(rows, {"F1": {}})
    assert rows == [dict(id="F1", group=CHECK), dict(id=CHECK, group=CHECK), dict(id=second, group=CHECK)]


@pytest.mark.parametrize("bad", ["other/missing-check-1", "editor/", "editor/bad id", "v1/reader/F9"])
def test_coverage_names_each_problem(review, bad):
    rows = [dict(id=k, confirmed=True, reason="Confirmed.") for k in ["F2", "F2", bad]]
    review.confirm_rows(rows, ["F1", "F2"])
    assert [(r["id"], r["confirmed"], r["reason"]) for r in rows] == [
        ("F2", False, "Duplicated finding ID: F2"),
        ("unbound-row-1", False, f"Unknown or missing finding ID: {bad!r}"),
        ("F1", False, "Missing finding ID: F1")]


def test_missing_check_collisions(review):
    rows = [dict(id=CHECK), dict(id="editor/missing-check-1")]
    review.ruling_ids(rows, {})
    review.confirm_rows(rows, [CHECK])
    assert rows == [dict(id=CHECK, confirmed=False, reason="Duplicated finding ID: " + CHECK)]
    with pytest.raises(review.PipelineError, match="reserved ID collision"):
        review.ruling_ids(rows, {CHECK: {}})


@pytest.fixture
def archive(tmp_path, review, request):
    data = json.loads((FIXTURES / "missing-check.json").read_bytes())
    # Use the synthetic reader identities, duplicate groups, decisions and line
    # numbers. Substitute short prose for the 113 long reader explanations.
    manuscript = tmp_path / "inputs/manuscript.md"
    manuscript.parent.mkdir()
    lines = ["A reader passage."] * 924
    prompt = data["historical_prompt"]
    if getattr(request, "param", None) == "d2":
        data = json.loads((FIXTURES / "grouped-review.json").read_bytes())
        for n, passage in data["manuscript_lines"].items():
            lines[int(n)-1] = passage
        extras = data["extra"]
    else:
        lines[705] = data["manuscript_line_706"]
        extras = [data["extra"]]
    manuscript.write_text("\n".join(lines))
    rows = [dict(id=k, group=g, classification=c, decision=d, line=n, quote=lines[n-1],
                 contested=False, reason="Reader observation.", evidence="Reviewed passage.", edit="See ruling.")
            for k, g, c, d, n in data["reader_rows"]]
    rows.extend(extras)
    slots = {}
    counts = Counter(k.split("/")[1] for k, *_ in data["reader_rows"])
    for slot, n in counts.items():
        report = tmp_path / slot / "report.md"
        report.parent.mkdir()
        observations = data.get("reader_observations", {})
        entries = [f"F{i}: " + observations.get(f"v1/{slot}/F{i}", "[nonmathematical] Reader observation.")
                   for i in range(1, n+1)]
        report.write_text("\n"*5 + "\n".join(entries))
        slots[slot] = dict(engine=ENGINE.copy(), report_sha256=review.input_hash(report, slot))
    sha = review.input_hash(manuscript, "draft")
    state = dict(version=1, review_policy=6, findings_format=1, slots=slots, hashes={"manuscript.md": sha}, manuscript_sha256=sha)
    review.write_json(tmp_path / "round.json", state)
    originals = review.findings(tmp_path, state)
    for source in originals.values():
        review.annotate_reader_quote(source, lines)
    review.write_json(tmp_path / "findings.json", originals)
    folder = tmp_path / "adjudicate"
    folder.mkdir()
    (folder / "TASK-retry.md").write_text(prompt)
    events = [dict(type="system", subtype="init", apiKeySource="none"),
              dict(type="result", subtype="success", result="```json\n" + json.dumps(rows) + "\n```")]
    (folder / "claude-retry.log").write_text(json.dumps(events))
    # Exercise a fixed attempt window on filesystems with coarse timestamps.
    for file in tmp_path.rglob("*"):
        if file.is_file():
            os.utime(file, (100, 100))
    os.utime(folder / "TASK-retry.md", (110, 110))
    os.utime(folder / "claude-retry.log", (120, 120))
    record = dict(id=15, job="release-v1/adjudicate", kind="retry", outcome="exit 0",
                  started="1970-01-01T00:01:51+00:00", ended="1970-01-01T00:02:01+00:00", **ENGINE)
    attempts = SimpleNamespace(records=lambda: [record], admit=lambda _: pytest.fail("unexpected provider dispatch"))
    return state, rows, attempts


def test_explicit_import_and_completed_receipt(tmp_path, archive, review, capsys):
    state, _, attempts = archive
    log = tmp_path / "adjudicate/claude-retry.log"
    request = (log, 15, "I verified the archived packet.")
    rows = review.adjudicate(tmp_path, state, attempts, import_request=request)
    key = "v1/adjudicator/missing-check-1"
    assert len(rows) == len({r["id"] for r in rows}) == 114
    row, = [r for r in rows if r.get("origin") == "adjudicator"]
    assert (row["id"], row["group"], row["line"]) == (key, "v1/adversarial-1/F3", 706)
    assert "quote_unmatched" not in row and "quote_too_short" not in row
    assert "Normalized missing check ID editor/missing-check-1" in capsys.readouterr().out
    assert key in (tmp_path / "CONSOLIDATED.md").read_text()
    receipt = tmp_path / "adjudicate/result.json"
    assert json.loads(receipt.read_bytes())["packet"]["prompt"] == (receipt.parent / "TASK-retry.md").read_text()
    provenance = review.read_record(receipt)["provenance"]
    assert provenance["imported"] and not provenance["dispatched_by_this_run"]
    assert provenance["log_sha256"] == hashlib.sha256(log.read_bytes()).hexdigest()
    assert provenance["attempt"] == 15 and provenance["attestation"] == request[-1]
    for name in ("CONSOLIDATED.md", "ADJUDICATION.md"):
        assert provenance["log_sha256"] in (tmp_path / name).read_text()
    with pytest.raises(review.PipelineError, match="Already completed"):
        review.adjudicate(tmp_path, state, attempts, import_request=request)
    log.unlink()
    assert review.adjudicate(tmp_path, state, attempts) == rows


@pytest.mark.parametrize("changed", ["task", "manuscript", "engine", "partial log", "exit", "index", "job", "report", "attempt", "log"])
def test_import_checks_dispatch(tmp_path, archive, review, changed):
    state, _, attempts = archive
    folder = tmp_path / "adjudicate"
    log = folder / "claude-retry.log"
    attempt = 15
    if changed == "task":
        (folder / "TASK-retry.md").write_text("Earlier assignment")
        os.utime(folder / "TASK-retry.md", (110, 110))
    elif changed == "manuscript":
        (tmp_path / "inputs/manuscript.md").write_text("Unrelated draft")
        os.utime(tmp_path / "inputs/manuscript.md", (100, 100))
    elif changed == "engine":
        state["slots"]["journal-1"]["engine"]["model"] = "another"
    elif changed == "partial log":
        (folder / "claude-retry.log").write_text("[]")
        os.utime(folder / "claude-retry.log", (120, 120))
    elif changed == "exit":
        attempts.records()[0]["outcome"] = "exit 1"
    elif changed == "job":
        attempts.records()[0]["job"] = "release-v2/adjudicate"
    elif changed == "report":
        state["slots"]["journal-1"]["report_sha256"] = "wrong"
    elif changed == "attempt":
        attempt = 10
    elif changed == "log":
        log = folder / "claude.log"
        log.write_bytes((folder / "claude-retry.log").read_bytes())
    else:
        (tmp_path / "findings.json").unlink()
    with pytest.raises(review.PipelineError):
        review.adjudicate(tmp_path, state, attempts, import_request=(log, attempt, "Verified."))
    assert not (folder / "result.json").exists()


@pytest.mark.parametrize(("change", "error"), [
    ({"line": 0}, "Invalid manuscript line"), ({"line": True}, "Invalid manuscript line"),
    ({"quote": " "}, "requires nonempty"), ({"evidence": ""}, "requires nonempty"),
    ({"decision": "waive"}, "Invalid ruling"), ({"contested": 0}, "Invalid ruling"),
    ({"group": "v1/absent/F1"}, "Invalid ruling"),
])
def test_missing_check_validation(tmp_path, archive, review, monkeypatch, change, error):
    state, rows, attempts = archive
    rows[-1].update(change)

    def adjudicator(directory, state, attempts, stage, reader, prompt, files, validate, fields, **kwargs):
        validate(rows)
        return rows

    monkeypatch.setattr(review, "editorial", adjudicator)
    result = review.adjudicate(tmp_path, state, attempts)
    assert result[-1]["decision"] == "held" and result[-1]["requires_repair"] is True
    assert error in result[-1]["reason"]
    assert result[0]["decision"] == rows[0]["decision"]


def test_partly_accepted_math_error_with_edit_is_a_fix(tmp_path, archive, review, monkeypatch):

    state, rows, attempts = archive
    rows[-1].update(classification="mathematical-error", decision="partly",
                    edit="Replace the sentence with an upper bound.")
    def adjudicator(directory, state, attempts, stage, reader, prompt, files, validate, fields, **kwargs):
        validate(rows)
        return rows

    monkeypatch.setattr(review, "editorial", adjudicator)
    ruling = review.adjudicate(tmp_path, state, attempts)[-1]
    assert ruling["decision"] == "partly" and ruling["edit"] == "Replace the sentence with an upper bound."


def provider_stub(tmp_path, review, monkeypatch, responses):
    import release_review
    attempts = review.Attempts(tmp_path, 1, None)
    monkeypatch.setattr(attempts, "admit", lambda jobs: {jobs[0].engine: {}})
    replies = iter(responses)

    def dispatch(job, *args, **kwargs):
        reply = next(replies)
        if job.engine.backend == "codex":
            event = dict(type="item.completed", item=dict(type="agent_message", text=reply))
            output = json.dumps(event) + '\n' + json.dumps(dict(type="turn.completed"))
        else:
            events = [dict(subtype="init", apiKeySource="none"),
                      dict(type="result", subtype="success", result=reply)]
            output = json.dumps(events)
        kwargs["output"].write_text(output)
        return 0

    monkeypatch.setattr(release_review, "run_command", dispatch)
    return attempts


def test_input_request_retry_stops_after_second_failure(tmp_path, review, monkeypatch):
    run = tmp_path / "run"
    directory = run / "auto/gate"
    directory.mkdir(parents=True)
    source = directory / "before-cut.md"
    source.write_text("Text to review.")
    response = "The input file is missing. Please upload the manuscript."
    attempts = provider_stub(run, review, monkeypatch, [response, response])
    state = dict(version=0, slots={"journal-1": dict(engine=ENGINE)}, review_policy=7)
    stage = directory / "optional-cut"
    for _ in range(2):
        with pytest.raises(review.PipelineError, match=r"Tool could not read the packet.*auto-diagnostic.txt") as error:
            review.editorial(directory, state, attempts, "optional-cut", "journal-1",
                             "Return a JSON object with a delete array.", {"before-cut.md": source},
                             lambda _: pytest.fail("An input request passed validation"), {"delete"})
        assert response not in str(error.value)
    assert [(row["id"], row["kind"]) for row in attempts.records()] == [(1, "initial"), (2, "retry")]
    assert "`before-cut.md`" in (stage / "TASK-retry.md").read_text()
    assert (run / "auto-diagnostic.txt").read_text().count(response) == 2
    assert not (stage / "result.json").exists()


@pytest.mark.parametrize("change", ["none", "input", "prompt", "engine", "hash"])
def test_failed_reply_revalidated_before_admission(tmp_path, review, monkeypatch, change):
    prompt = "Review this packet."
    state = dict(version=1, slots={"journal-2": dict(engine=ENGINE.copy())})
    packet = tmp_path / "manuscript.md"
    packet.write_text("Old text")
    attempts = provider_stub(tmp_path, review, monkeypatch,
                             ['[{"edit":"first reply"}]', '[{"edit":"fresh reply"}]'])

    def submit(validate):
        return review.editorial(tmp_path, state, attempts, "revise", "journal-2", prompt,
                                {"manuscript.md": packet}, validate, {"edit"})

    def reject(_):
        raise review.PipelineError("old validator")

    with pytest.raises(review.PipelineError, match="old validator"):
        submit(reject)
    pending = tmp_path / "revise/reply-1.json"
    saved = json.loads(pending.read_bytes())
    assert json.loads(pending.with_suffix(".raw").read_bytes())[-1]["result"] == '[{"edit":"first reply"}]'
    task = (pending.parent / "TASK.md").read_bytes()
    assert b"`manuscript.md`" in task
    assert saved["prompt_sha256"] == hashlib.sha256(task).hexdigest()
    if change == "input":
        packet.write_text("Another draft")
    elif change == "prompt":
        prompt += " A different instruction."
    elif change == "engine":
        state["slots"]["journal-2"]["engine"]["effort"] = "low"
    elif change == "hash":
        review.write_json(pending, dict(saved, prompt_sha256="stale"))
    else:
        attempts.admit = lambda _: pytest.fail("budget admission during replay")
    if change != "none":
        with pytest.raises(review.PipelineError, match="--retry-editorial"):
            submit(lambda _: None)
        attempts.retry_editorial = True
    assert submit(lambda _: None) == [{"edit": "first reply" if change == "none" else "fresh reply"}]


@pytest.mark.parametrize(("quote", "flag"), [("uniform", "quote_too_short"), ("Unrelated phrase.", "quote_unmatched")])
def test_missing_check_quote_rules(tmp_path, archive, review, monkeypatch, quote, flag):
    state, rows, attempts = archive
    rows[-1]["quote"] = quote

    def adjudicator(directory, state, attempts, stage, reader, prompt, files, validate, fields, **kwargs):
        validate(rows)
        return rows

    monkeypatch.setattr(review, "editorial", adjudicator)
    added = review.adjudicate(tmp_path, state, attempts)[-1]
    assert added[flag] is True and added["line"] == 706
    assert flag.replace("_", " ") in (tmp_path / "CONSOLIDATED.md").read_text()


def test_group_cannot_waive_adjudicator_math(tmp_path, archive, review, monkeypatch):
    state, rows, attempts = archive
    added = rows[-1]
    added["classification"] = "mathematical-error"
    next(row for row in rows if row["id"] == added["group"])["decision"] = "reject"

    def adjudicator(directory, state, attempts, stage, reader, prompt, files, validate, fields, **kwargs):
        validate(rows)
        return rows

    monkeypatch.setattr(review, "editorial", adjudicator)
    result = review.adjudicate(tmp_path, state, attempts)
    representative = next(r for r in result if r["id"] == "v1/adversarial-1/F3")
    assert representative["decision"] == "reject" and representative["requires_repair"]



def test_unbound_legacy_sidecar_never_authorizes_replay(tmp_path, archive, review):
    state, _, attempts = archive
    folder = tmp_path / "adjudicate"
    raw = json.loads((folder / "claude-retry.log").read_bytes())[-1]["result"]
    historical = (folder / "TASK-retry.md").read_text()
    hashes = {f"{s}/report.md": slot["report_sha256"] for s, slot in state["slots"].items()}
    hashes.update(state["hashes"])
    hashes["findings.json"] = review.input_hash(tmp_path / "findings.json", "index")
    packet = dict(inputs=hashes, engine=ENGINE, prompt=historical)
    review.write_json(folder / "reply.json", dict(packet=packet, reply=raw,
                      prompt_sha256=hashlib.sha256(historical.encode()).hexdigest()))
    (folder / "claude-retry.log").unlink()
    attempts.admit = lambda _: pytest.fail("fresh dispatch")
    with pytest.raises(review.PipelineError, match="--retry-editorial"):
        review.adjudicate(tmp_path, state, attempts)
    assert not (folder / "result.json").exists()


def test_invalid_json_preserved(tmp_path, review, monkeypatch):
    attempts = provider_stub(tmp_path, review, monkeypatch, ['Unfinished [{"id":'])
    state = dict(version=1, slots={"journal-1": dict(engine=ENGINE)})
    with pytest.raises(review.PipelineError, match="Invalid JSON"):
        review.editorial(tmp_path, state, attempts, "adjudicate", "journal-1", "Read.", {}, lambda _: None, {"id"})
    assert json.loads((tmp_path / "adjudicate/reply-1.raw").read_bytes())[-1]["result"] == 'Unfinished [{"id":'


def test_legacy_reviser_log(tmp_path, archive, review):
    state, _, attempts = archive
    record = attempts.records()[0]
    record.update(job="release-v1/revise", kind="initial", backend="codex")
    state["slots"]["journal-2"]["engine"]["backend"] = "codex"
    folder = tmp_path / "revise"
    folder.mkdir()
    task = folder / "TASK.md"
    task.write_text("""Revise only the accepted portions of rulings in ADJUDICATION.md. Return a JSON list
of exact edits {id: original accepted ruling ID, old: unique exact text in manuscript.md,
new: replacement text}. Use the smallest sufficient passage. Preserve all unrelated text.
Use the frozen citation evidence for any changed locator. Do not return a rewritten manuscript.""")
    os.utime(task, (110, 110))
    key = "v1/adjudicator/missing-check-1"
    ruling = dict(id=key, decision="accept", line=706, quote="uniformly in $h$.")
    report = tmp_path / "ADJUDICATION.md"
    report.write_text(f"## {key} — accept (defect)\n\nState the scope.")
    os.utime(report, (100, 100))
    log = folder / "codex.log"
    edit = dict(id=key, old=ruling["quote"], new="uniformly at the covered heights.")
    log.write_text(json.dumps(dict(type="item.completed", item=dict(type="agent_message", text=json.dumps([edit])))))
    os.utime(log, (120, 120))
    def dispatch(_):
        raise RuntimeError("new dispatch")
    attempts.admit = dispatch
    with pytest.raises(review.PipelineError, match="--retry-editorial"):
        review.revise(tmp_path, state, attempts, [ruling])
    assert not (folder / "result.json").exists()


def test_completed_receipt_before_quote_annotation(tmp_path, archive, review):
    state, rows, attempts = archive
    folder = tmp_path / "adjudicate"
    prompt = (folder / "TASK-retry.md").read_text().rsplit("\n", 1)[0]
    report = tmp_path / "journal-1/report.md"
    report.write_text(report.read_text().replace("Reader observation.", 'Line 1, “A reader passage.”', 1))
    originals = review.findings(tmp_path, state)
    review.write_json(tmp_path / "findings.json", originals)
    files = review.evidence(tmp_path, state) | {"findings.json": tmp_path / "findings.json"}
    files.update({f"{slot}/report.md": tmp_path / slot / "report.md" for slot in state["slots"]})
    packet = dict(inputs={name: review.input_hash(path, name) for name, path in files.items()},
                  prompt=prompt, engine=ENGINE)
    receipt = folder / "result.json"
    review.write_json(receipt, dict(packet=packet, result=rows[:-1]))
    before = receipt.read_bytes()
    assert len(review.adjudicate(tmp_path, state, attempts)) == 113
    assert "Direct dispatch and pre-fix automatic replay" in (tmp_path / "ADJUDICATION.md").read_text()
    assert receipt.read_bytes() == before
    assert review.read_record(tmp_path / "findings.json") == originals
    report.write_text(report.read_text().replace("Reader observation.", "A different observation.", 1))
    with pytest.raises(review.PipelineError, match="Changed inputs to completed"):
        review.adjudicate(tmp_path, state, attempts)


@pytest.mark.parametrize("archive", ["d2"], indirect=True)
def test_d2_import_preserves_decisions_and_original_ids(tmp_path, archive, review):
    state, raw, attempts = archive
    expected = ["editor/O1", "editor/M1", "editor/M2"]
    assert [r["id"] for r in raw if r["id"].startswith("editor/")] == expected
    log = tmp_path / "adjudicate/claude-retry.log"
    rows = review.adjudicate(tmp_path, state, attempts, import_request=(log, 15, "Checked D.2 packet."))
    assert len({r["id"] for r in rows}) == 108
    extras = [r for r in rows if r.get("origin") == "adjudicator"]
    assert [r["original_id"] for r in extras] == expected
    assert [r["decision"] for r in extras] == ["owner-decision", "accept", "accept"]
    assert extras[0]["group"] == "v1/adversarial-1/F6"
    assert all(r["id"] == r["group"] for r in extras[1:])
    assert review.adjudicate(tmp_path, state, attempts) == rows
    originals = review.read_record(tmp_path / "findings.json")
    assert extras[0]["id"] in review.protected_findings(rows, originals)
    originals[extras[0]["group"]]["observation"] = "[mathematical-error] Incorrect quantifier."
    assert extras[0]["id"] in review.protected_findings(rows, originals)


def test_coherent_second_packet_never_replays_legacy_log(tmp_path, archive, review):
    state, _, attempts = archive
    extra = tmp_path / "inputs/extra.md"
    extra.write_text("Additional evidence.")
    state["hashes"]["extra.md"] = review.input_hash(extra, "extra")
    review.write_json(tmp_path / "round.json", state)
    for path in (extra, tmp_path / "round.json"):
        os.utime(path, (100, 100))
    attempts.admit = lambda jobs: pytest.fail("fresh attempt required")
    with pytest.raises(review.PipelineError, match="--retry-editorial"):
        review.adjudicate(tmp_path, state, attempts)
    assert not (tmp_path / "adjudicate/result.json").exists()


@pytest.mark.parametrize("different_packet", [False, True])
def test_resume_newest_paid_response_before_decoding(tmp_path, review, monkeypatch, different_packet):
    import attempts as accounting
    attempts = provider_stub(tmp_path, review, monkeypatch, ["broken", '[{"edit":"paid retry"}]'])
    state = dict(version=1, slots={"journal-2": dict(engine=ENGINE)})
    source = tmp_path / "manuscript.md"
    source.write_text("First packet.")
    def submit():
        return review.editorial(tmp_path, state, attempts, "revise", "journal-2", "Review.",
                                {"manuscript.md": source}, lambda _: None, {"edit"})

    with pytest.raises(review.PipelineError, match="Invalid JSON"):
        submit()
    if different_packet:
        source.write_text("Changed packet.")
    with monkeypatch.context() as patch:
        patch.setattr(accounting, "token_usage", lambda *a, **kw: pytest.fail("interrupted before decode"))
        attempts.retry_editorial = True
        with pytest.raises(pytest.fail.Exception, match="interrupted before decode"):
            submit()
    assert not (tmp_path / "revise/result.json").exists()
    assert attempts.records()[-1]["outcome"] is None
    attempts.admit = lambda _: pytest.fail("retry was already paid")
    assert submit() == [{"edit": "paid retry"}]
    assert review.read_record(tmp_path / "revise/result.json")["attempt"] == 2


def test_surrogate_quarantined_on_first_submission_and_resume(tmp_path, review, monkeypatch):
    bad = json.dumps([dict(id="bad", reason=chr(0xd800)), dict(id="good", reason="Checked.", confirmed=True)])
    attempts = provider_stub(tmp_path, review, monkeypatch, [bad])
    state = dict(version=1, slots={"journal-1": dict(engine=ENGINE)})
    for _ in range(2):
        rows = review.editorial(tmp_path, state, attempts, "qualifications", "journal-1", "Read.", {},
                                lambda rows: review.confirm_rows(rows, ["bad", "good"]), {"reason"})
        assert rows == [dict(id="bad", confirmed=False, reason="Invalid UTF-8 string (lone surrogate)"),
                        dict(id="good", confirmed=True, reason="Checked.")]
    raw = (tmp_path / "qualifications/reply-1.raw").read_bytes()
    assert json.loads(raw)[-1]["result"] == bad
    assert len(attempts.records()) == 1


def test_dispatch_manifest_includes_optional_delta_inputs(tmp_path, review, monkeypatch):
    attempts = provider_stub(tmp_path, review, monkeypatch, ['[{"id":"first"}]', '[{"id":"second"}]'])
    state = dict(version=2, slots={"adversarial-2": dict(engine=ENGINE)})
    file = tmp_path / "owner-disposition.json"
    file.write_text("Previous owner rulings.")
    files = {"v1/owner-disposition.json": file}

    def submit(validate):
        return review.editorial(tmp_path, state, attempts, "delta", "adversarial-2", "Review.",
                                files, validate, {"id"})

    def interrupt(_):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        submit(interrupt)
    files.clear()
    with pytest.raises(review.PipelineError, match="--retry-editorial"):
        submit(lambda _: None)
    attempts.retry_editorial = True
    assert submit(lambda _: None) == [{"id": "second"}]
    assert review.read_record(tmp_path / "delta/result.json")["attempt"] == 2


def test_import_without_task_records_prompt_uncertainty(tmp_path, archive, review):
    state, _, attempts = archive
    folder = tmp_path / "adjudicate"
    (folder / "TASK-retry.md").unlink()
    review.adjudicate(tmp_path, state, attempts, import_request=(folder / "claude-retry.log", 15, "Verified."))
    receipt = review.read_record(folder / "result.json")
    assert receipt["packet"]["prompt"] is None
    assert receipt["provenance"]["task_present"] is False
    assert receipt["provenance"]["binding"] == "operator-attested"
    for name in ("CONSOLIDATED.md", "ADJUDICATION.md"):
        assert "Historical prompt unknown" in (tmp_path / name).read_text()
    assert len(review.adjudicate(tmp_path, state, attempts)) == 114

@pytest.mark.parametrize("archive", ["d2"], indirect=True)
@pytest.mark.parametrize("decision", ["reject", "accept-as-qualification"])
def test_owner_cannot_waive_o1_in_authorship_group(tmp_path, archive, review, decision):
    state, rows, attempts = archive
    o1 = next(r for r in rows if r["id"] == "editor/O1")
    o1.update(reason="Division by zero invalidates the proof", evidence="The denominator vanishes.")
    directory = tmp_path / "v1"
    directory.mkdir()
    for path in list(tmp_path.iterdir()):
        if path != directory:
            path.rename(directory / path.name)
    log = directory / "adjudicate/claude-retry.log"
    events = json.loads(log.read_bytes())
    events[-1]["result"] = json.dumps(rows)
    log.write_text(json.dumps(events))
    result = review.adjudicate(directory, state, attempts, import_request=(log, 15, "Checked packet."))
    referral, = [r for r in result if r.get("original_id") == "editor/O1"]
    key = "v1/adjudicator/missing-check-1"
    assert (referral["id"], referral["group"], referral["decision"]) == (key, "v1/adversarial-1/F6", "owner-decision")
    manuscript = "v1/inputs/manuscript.md"
    pointer = dict(version=1, manuscript=manuscript, manuscript_sha256=state["manuscript_sha256"],
                   hashes={manuscript: state["manuscript_sha256"]}, status="held", blockers=[key + ": open"])
    review.save_disposition(tmp_path, directory, pointer)
    request = tmp_path / "owner.json"
    request.write_text(json.dumps(dict(owner="Editor", entries=[dict(id=key, decision=decision,
                                        reason="Authorship is up to the owner.", quote=referral["quote"])])))
    with pytest.raises(review.PipelineError, match="Mathematical finding cannot be waived: " + key):
        review.apply_owner_rulings(tmp_path, request, attempts)
    assert review.checked_disposition(tmp_path) == pointer

    # A completed disposition from the vulnerable validator must also hold on resume.
    legacy = dict(pointer, status="ready for owner", blockers=[],
                  owner_rulings=[dict(id=key, decision=decision)])
    review.save_disposition(tmp_path, directory, legacy)
    current = review.checked_disposition(tmp_path)
    assert current["status"] == "held" and current["blockers"] == [key + ": Prior owner waiver requires verified repair"]


@pytest.mark.parametrize("archive", ["d2"], indirect=True)
def test_dangling_m2_group_before_renumbering(tmp_path, archive, review):
    state, rows, attempts = archive
    next(r for r in rows if r["id"] == "editor/M2")["group"] = "adjudicator/missing-check-2"
    log = tmp_path / "adjudicate/claude-retry.log"
    events = json.loads(log.read_bytes())
    events[-1]["result"] = json.dumps(rows)
    log.write_text(json.dumps(events))
    result = review.adjudicate(tmp_path, state, attempts, import_request=(log, 15, "Checked packet."))
    held, = [r for r in result if r.get("original_id") == "editor/M2"]
    assert held["decision"] == "held" and held["requires_repair"] is True
    assert "unknown group 'adjudicator/missing-check-2'" in held["reason"]


@pytest.mark.parametrize("retry", [None, "not JSON", "[]"])
def test_partial_reviser_replay_is_bounded(tmp_path, review, monkeypatch, retry):
    fixture = json.loads((FIXTURES / "abstract-edit.json").read_bytes())
    source = fixture["manuscript"]
    edit, ruling = fixture["edit"], fixture["ruling"]
    bad = dict(edit, old="absent")
    approval = dict(id="1", verdict="IN_SCOPE", authorization=ruling["edit"])
    attempts = provider_stub(tmp_path, review, monkeypatch, [json.dumps([edit, bad]), json.dumps([approval]), retry])
    state = dict(version=1, hashes={"manuscript.md": "unused"}, slots={
        "journal-2": dict(engine=ENGINE), "adversarial-1": dict(engine=SCOPE_ENGINE),
    })
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs/manuscript.md").write_text(source)
    (tmp_path / "ADJUDICATION.md").write_text(ruling["edit"])

    # Interrupt after the full paid response is on disk, before it gets a receipt.
    write = review.write_json
    def interrupt(path, data):
        if path.name == "result.json":
            raise KeyboardInterrupt
        write(path, data)
    monkeypatch.setattr(review, "write_json", interrupt)
    with pytest.raises(KeyboardInterrupt):
        review.revise(tmp_path, state, attempts, [ruling])
    monkeypatch.setattr(review, "write_json", write)
    attempts.call_cap = 2 if retry is None else 3
    expected = source.replace(edit["old"], edit["new"]).encode()
    for _ in range(2):
        assert review.revise(tmp_path, state, attempts, [ruling]) == expected
        outcome = json.loads((tmp_path / "revise/outcome.json").read_bytes())
        assert outcome["applied"] == [edit]
        assert outcome["rejected"][0]["edit"] == bad
        assert set(outcome["unresolved"]) == {ruling["id"]}
        if retry is None:
            assert "No call budget" in outcome["unresolved"][ruling["id"]]
        assert [r["job"] for r in attempts.records()] == (
            ["release-v1/revise", "release-v1/scope-check"] + ([] if retry is None else ["release-v1/revise-retry"]))


def scope_fixture(tmp_path):
    fixture = json.loads((FIXTURES / "scope-edits.json").read_bytes())
    source = "\n".join(fixture["lines"].get(str(i), "") for i in range(1, 263))
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs/manuscript.md").write_text(source)
    (tmp_path / "ADJUDICATION.md").write_text(json.dumps(fixture["rulings"]))
    state = dict(version=1, hashes={"manuscript.md": "unused"}, slots={
        "journal-2": dict(engine=dict(ENGINE, family="reviser")),
        "adversarial-1": dict(engine=SCOPE_ENGINE.copy()),
    })
    return source, state, fixture["proposals"], fixture["rulings"]


@pytest.mark.parametrize("mislabel", [False, True])
def test_batched_scope_keeps_unrepaired_f8_link_open(tmp_path, review, monkeypatch, mislabel):
    source, state, proposals, rulings = scope_fixture(tmp_path)
    f8 = proposals["5"]["id"]
    rename = proposals["44"]["id"]
    wrong = dict(id=rename, old="Applying the product bound in the other ordering gives",
                 new="Ignoring the product bound gives")
    edits = [proposals["5"], proposals["6"], proposals["38"], proposals["50"], wrong]
    verdicts = [dict(id=str(i), verdict="OUT_OF_SCOPE", reason="No authority for this change.")
                for i in (1, 2, 5)]
    for i in (3, 4):
        verdicts.append(dict(id=str(i), verdict="IN_SCOPE", authorization=rulings[edits[i-1]["id"]]["edit"]))
    retry = dict(target="1", id=f8, old="The companion fact check records", new="The build records show")
    retries = [retry]
    if mislabel:
        retries.append(dict(target="2", id=f8, old="elaborated", new="checked"))
    attempts = provider_stub(tmp_path, review, monkeypatch, list(map(json.dumps, [edits, verdicts, retries])))
    rulings["unproposed"] = dict(rulings[f8], id="unproposed")
    expected = source.replace(retry["old"], retry["new"])
    for edit in edits[2:4] + retries[1:]:
        expected = expected.replace(edit["old"], edit["new"])
    for _ in range(2):
        assert review.revise(tmp_path, state, attempts, rulings.values()).decode() == expected
        saved = review.read_record(tmp_path / "revise/outcome.json")
        assert saved["open_targets"] == ["2", "5"]
        assert set(saved["unresolved"]) == {f8, rename}
        assert saved["awaiting_delta"] == {"unproposed": "no edit proposed"}
    batch = json.loads((tmp_path / "scope-check/proposals.json").read_bytes())
    assert [r["old"] for r in batch] == [e["old"] for e in edits]
    assert batch[2]["context_line"] == 143 and batch[3]["context_line"] == 261
    receipt = review.read_record(tmp_path / "scope-check/result.json")
    checker = receipt["packet"]["engine"]
    assert (checker["backend"], checker["model"], checker["family"]) == ("codex", "fixture-checker", "scope")
    assert receipt["attempt"] == 2
    assert len(attempts.records()) == 3


@pytest.mark.parametrize("defect", ["missing", "duplicate", "unknown", "authorization", "family", "same_engine", "duplicate_key"])
def test_incomplete_scope_never_applies_batch(tmp_path, review, monkeypatch, defect):
    source, state, proposals, rulings = scope_fixture(tmp_path)
    edit = proposals["50"]
    row = dict(id="1", verdict="IN_SCOPE", authorization=rulings[edit["id"]]["edit"])
    verdicts = dict(missing=[], duplicate=[row, row], unknown=[dict(row, id="9")],
                    authorization=[dict(row, authorization="invented authority")], family=[row],
                    same_engine=[row], duplicate_key=[row])
    raw = json.dumps(verdicts[defect])
    if defect == "duplicate_key":
        raw = raw.replace('"verdict":', '"verdict":"OUT_OF_SCOPE","verdict":')
    if defect == "same_engine":
        state["slots"]["adversarial-1"]["engine"] = dict(ENGINE, family="scope")
    attempts = provider_stub(tmp_path, review, monkeypatch, [json.dumps([edit]), raw])
    if defect == "family":
        state["slots"].pop("adversarial-1")
    if defect in {"family", "same_engine"}:
        attempts.call_cap = 1
        for _ in range(2):
            assert review.revise(tmp_path, state, attempts, rulings.values()).decode() == source
            unresolved = review.read_record(tmp_path / "revise/outcome.json")["unresolved"]
            assert "scope requires a different family" in unresolved[edit["id"]]
        assert len(attempts.records()) == 1
        assert not (tmp_path / "scope-check/result.json").exists()
        return
    reason = dict(missing="missing", duplicate="duplicated", unknown="unknown", authorization="must quote",
                  duplicate_key="Invalid JSON")
    if defect == "authorization":
        attempts.call_cap = 2
        for _ in range(2):
            with pytest.raises(review.RunPaused, match="exceeds call cap 2"):
                review.revise(tmp_path, state, attempts, rulings.values())
        pending = review.read_record(tmp_path / "scope-check/quote-failures.json")
        assert "invented authority" in pending["1"] and "Nearest candidate span" in pending["1"]
        assert len(attempts.records()) == 2
        return
    if defect in ("missing", "unknown", "duplicate"):
        attempts.call_cap = 2
        for _ in range(2):
            assert review.revise(tmp_path, state, attempts, rulings.values()).decode() == source
            saved = review.read_record(tmp_path / "scope-check/result.json")["result"]
            assert all(r["verdict"] == "OUT_OF_SCOPE" for r in saved)
            assert any(reason[defect] in r["reason"].lower() for r in saved)
            assert edit["id"] in review.read_record(tmp_path / "revise/outcome.json")["unresolved"]
        assert len(attempts.records()) == 2
        return
    for _ in range(2):
        with pytest.raises(review.PipelineError, match=reason[defect]):
            review.revise(tmp_path, state, attempts, rulings.values())
    assert not (tmp_path / "scope-check/result.json").exists()
    assert not (tmp_path / "revise/outcome.json").exists()
    assert (tmp_path / "inputs/manuscript.md").read_text() == source
    assert len(attempts.records()) == 2


@pytest.mark.parametrize("split", ["valid", "outside", "invented", "unchanged", "entire"])
def test_scope_split_revalidated_on_retry(tmp_path, review, monkeypatch, split):
    source, state, proposals, rulings = scope_fixture(tmp_path)
    edit = proposals["50"]
    mixed = dict(edit, new=edit["new"] + " and an unrelated claim")
    ruling = rulings[edit["id"]]
    sub = dict(id="1", verdict="SPLIT", authorization=ruling["edit"], old=edit["old"], new=edit["new"])
    if split == "outside":
        sub.update(old=proposals["6"]["old"], new="")
    elif split == "invented":
        sub["new"] = "entirely fabricated material"
    elif split == "unchanged":
        sub["new"] = sub["old"]
    elif split == "entire":
        sub["new"] = mixed["new"]
    attempts = provider_stub(tmp_path, review, monkeypatch, list(map(json.dumps, [
        [mixed], [dict(id="1", verdict="OUT_OF_SCOPE", reason="Bundled claim.")],
        [dict(mixed, target="1")], [sub]])))
    for _ in range(2):
        candidate = review.revise(tmp_path, state, attempts, [ruling]).decode()
        outcome = review.read_record(tmp_path / "revise/outcome.json")
        if split == "valid":
            assert candidate == source.replace(edit["old"], edit["new"])
            assert outcome["applied"] == [edit] and outcome["unresolved"] == {}
        else:
            assert candidate == source and outcome["open_targets"] == ["1"]
            assert len(outcome["unresolved"]) == 1
    assert len(attempts.records()) == 4


@pytest.mark.parametrize("retry_at_label", [False, True])
def test_f12_insertion_retry_must_touch_original_position(tmp_path, review, monkeypatch, retry_at_label):
    fixture = json.loads((FIXTURES / "abstract-edit.json").read_bytes())
    source, ruling, real = fixture["manuscript"], fixture["ruling"], fixture["edit"]
    bogus = dict(real, new="**Abstract.** Every field is finite.")
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs/manuscript.md").write_text(source)
    (tmp_path / "ADJUDICATION.md").write_text(ruling["edit"])
    state = dict(version=1, hashes={"manuscript.md": "unused"}, slots={
        "journal-2": dict(engine=ENGINE), "adversarial-1": dict(engine=SCOPE_ENGINE),
    })
    retry = real if retry_at_label else dict(real, old="For a price", new="For a fixed price")
    replies = [[bogus], [dict(id="1", verdict="OUT_OF_SCOPE", reason="Unsupported claim.")],
               [dict(retry, target="1")]]
    if retry_at_label:
        replies.append([dict(id="1", verdict="IN_SCOPE", authorization=ruling["edit"])])
    attempts = provider_stub(tmp_path, review, monkeypatch, map(json.dumps, replies))
    assert review.revise(tmp_path, state, attempts, [ruling]).decode() == source.replace(retry["old"], retry["new"])
    proposal, = json.loads((tmp_path / "scope-check/proposals.json").read_bytes())
    assert proposal["new"] == "**Abstract.** Every field is finite."
    outcome = review.read_record(tmp_path / "revise/outcome.json")
    assert outcome["open_targets"] == ([] if retry_at_label else ["1"])


@pytest.mark.parametrize("change_credit", [False, True])
def test_f8_retry_overlapping_only_line_context(tmp_path, review, monkeypatch, change_credit):
    source, state, proposals, rulings = scope_fixture(tmp_path)
    link = proposals["6"]
    line = source.splitlines()[6]
    edit = dict(link, old=line, new=line.replace(link["old"], link["new"]))
    if change_credit:
        # The build sentence lies between two changes to this line.
        edit["new"] = edit["new"].replace("authored", "wrote")
    retry = dict(id=link["id"], target="1", old="elaborated", new="checked")
    attempts = provider_stub(tmp_path, review, monkeypatch, map(json.dumps, [
        [edit], [dict(id="1", verdict="OUT_OF_SCOPE", reason="Denied.")], [retry]]))
    candidate = review.revise(tmp_path, state, attempts, [rulings[link["id"]]]).decode()
    assert candidate == source.replace("elaborated", "checked")
    assert review.read_record(tmp_path / "revise/outcome.json")["open_targets"] == ["1"]


@pytest.mark.parametrize("prepend", [True, False])
def test_f12_quote_endpoint_needs_scope(tmp_path, review, monkeypatch, prepend):
    fixture = json.loads((FIXTURES / "abstract-edit.json").read_bytes())
    source, ruling = fixture["manuscript"], fixture["ruling"]
    quote = ruling["quote"]
    new = "Every field is finite. " + quote if prepend else quote + " Every field is finite."
    edit = dict(id=ruling["id"], old=quote, new=new)
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs/manuscript.md").write_text(source)
    (tmp_path / "ADJUDICATION.md").write_text(ruling["edit"])
    state = dict(version=1, hashes={"manuscript.md": ""}, slots={
        "journal-2": dict(engine=ENGINE), "adversarial-1": dict(engine=SCOPE_ENGINE)})
    attempts = provider_stub(tmp_path, review, monkeypatch, map(json.dumps, [
        [edit], [dict(id="1", verdict="OUT_OF_SCOPE", reason="Unsupported claim.")], []]))
    assert review.revise(tmp_path, state, attempts, [ruling]).decode() == source
    assert json.loads((tmp_path / "scope-check/proposals.json").read_bytes())[0]["new"] == new


@pytest.mark.parametrize(("retry_passage", "verdict"), [
    ("previous-edition link", False),
    ("build sentence", None),
    ("build sentence", False),
    ("build sentence", True),
    ("ruling link", True),
    ("ruling link", "math waiver"),
])
def test_unlocatable_f8_requires_whole_finding_verdict(tmp_path, review, monkeypatch, retry_passage, verdict):
    v1, v2 = tmp_path / "v1", tmp_path / "v2"
    v1.mkdir()
    _, state, proposals, rulings = scope_fixture(v1)
    link, build = proposals["6"], proposals["5"]
    key = link["id"]
    ruling = rulings[key]
    previous = "[Previous-edition link](../output/FACTCHECKS.md)"
    source = "\n" * 6 + build["old"] + " " + link["old"]
    if retry_passage == "previous-edition link":
        source += "\n" + previous
    (v1 / "inputs/manuscript.md").write_text(source)
    bad = dict(link, old=(previous.replace("FACTCHECKS", "FACTCHECK") if retry_passage == "previous-edition link"
                          else "The missing local evidence hyperlink"))
    repair = {"previous-edition link": dict(link, old=previous), "build sentence": build, "ruling link": link}[retry_passage]
    delta = dict(findings=[], checks={k: dict(passed=True, evidence="Checked the build links.") for k in
                                      ("statements", "fidelity", "citations", "collateral", "new_claims")},
                 edit_verdicts=[dict(id="v1-v2/1", confirmed=True, reason="Checked the revised block.")])
    if verdict == "math waiver":
        ruling = dict(ruling, classification="mathematical-error")
        (v1 / "ADJUDICATION.md").write_text(json.dumps([ruling]))
        delta["findings"].append(dict(id=key, resolved=True, reason="Accept as a qualification.", qualification=link["new"]))
    elif verdict is True:
        delta["findings"].append(dict(id=key, resolved=True, reason="Verified the full instruction in v2."))
    else:
        if verdict is False:
            delta["findings"].append(dict(id=key, resolved=False, reason="F8 still needs repair."))
        # Even a verbatim quote of the sole, uncredited edit cannot stand in for a finding.
        delta["target_verdicts"] = [dict(target="1", resolved=True, quote=repair["new"])]
    replies = [[bad], [dict(repair, target="1")],
               [dict(id="1", verdict="IN_SCOPE", authorization=ruling["edit"])], delta]
    attempts = provider_stub(tmp_path, review, monkeypatch, map(json.dumps, replies))
    candidate = review.revise(v1, state, attempts, [ruling])
    assert candidate.decode() == source.replace(repair["old"], repair["new"])
    outcome = v1 / "revise/outcome.json"
    saved = review.read_record(outcome)
    assert saved["rejected"][0]["edit"] == bad
    assert saved["target_locations"] == {"1": {"method": "unlocated"}}
    assert saved["open_targets"] == ["1"] and key in saved["unresolved"]
    assert saved["awaiting_delta"] == {key: "unlocatable proposal"}

    (v2 / "inputs").mkdir(parents=True)
    (v2 / "inputs/manuscript.md").write_bytes(candidate)
    state["manuscript_sha256"] = hashlib.sha256(source.encode()).hexdigest()
    second = dict(state, version=2, manuscript_sha256=hashlib.sha256(candidate).hexdigest(),
                  slots={"adversarial-2": dict(engine=SCOPE_ENGINE)},
                  revision_outcome_sha256=hashlib.sha256(outcome.read_bytes()).hexdigest())
    history = [(v1, state, [ruling]), (v2, second, [])]
    if verdict is None:
        blockers, _ = review.check_delta(history, attempts)
        assert f"{key}: Missing finding ID: {key}" in blockers
        return
    if verdict == "math waiver":

        blockers, _ = review.check_delta(history, attempts)
        row, = [r for r in review.read_record(v2 / "delta/result.json")["result"]["findings"] if r["id"] == key]
        assert row["resolved"] is False and row["qualification"] is None
        assert "cannot be waived" in row["reason"]
        assert any(b.startswith(key + ": Mathematical finding cannot be waived") for b in blockers)
        return
    for _ in range(2):
        blockers, _ = review.check_delta(history, attempts)
        receipt = review.read_record(v2 / "delta/result.json")
        inputs = receipt["packet"]["inputs"]
        assert inputs["v1/revision-outcome.json"] == second["revision_outcome_sha256"]
        assert inputs["v1/ADJUDICATION.md"] == hashlib.sha256((v1 / "ADJUDICATION.md").read_bytes()).hexdigest()
        assert inputs["manuscript.md"] == second["manuscript_sha256"]
        assert receipt["result"]["findings"] == delta["findings"]
        assert [b for b in blockers if b.startswith(key)] == ([] if verdict else [key + ": F8 still needs repair."])


@pytest.mark.parametrize("numbered", [False, True])
@pytest.mark.parametrize("verdict", [None, False, True])
def test_completed_target_delta_replays_with_finding_hold(tmp_path, review, monkeypatch, verdict, numbered):
    key = "v1/adversarial-1/F8"
    v1, v2 = tmp_path / "v1", tmp_path / "v2"
    for folder in (v1, v2):
        (folder / "inputs").mkdir(parents=True)
        (folder / "inputs/manuscript.md").write_text("See the old link.")
    (v1 / "ADJUDICATION.md").write_text("Repair the link.")
    (v1 / "revise").mkdir()
    outcome = v1 / "revise/outcome.json"
    rejected = dict(ruling=key, edit=dict(old="Absent link"))
    record = dict(rejected=[rejected], unresolved={key: "Dead link."})
    if numbered:
        rejected["target"] = "1"
        record["open_targets"] = ["1"]
    review.write_json(outcome, record)
    sha = review.input_hash(v1 / "inputs/manuscript.md", "test")
    state = dict(version=2, slots={"adversarial-2": dict(engine=SCOPE_ENGINE)}, hashes={"manuscript.md": sha},
                 manuscript_sha256=sha, revision_outcome_sha256=review.input_hash(outcome, "test"))
    history = [(v1, dict(manuscript_sha256=sha), [dict(id=key, decision="accept")]), (v2, state, [])]
    row = dict(id=key, resolved=True, reason="Checked the link.")
    response = dict(findings=[row], edit_verdicts=[], checks={k: dict(passed=True, evidence="Checked.")
                    for k in ("statements", "fidelity", "citations", "collateral", "new_claims")})
    attempts = provider_stub(tmp_path, review, monkeypatch, [json.dumps(response)])
    review.check_delta(history, attempts)
    receipt = v2 / "delta/result.json"
    saved = review.read_record(receipt)
    # Recreate the round-4 packet on these same frozen files. Its target
    # verdict alone could formerly clear F8.
    prompt = saved["packet"]["prompt"].partition("\n\n## Packet inputs\n")[0].splitlines()
    line = next(i for i, text in enumerate(prompt) if text.startswith("For these rulings,"))
    prompt[line] = "These rejected rulings remain unresolved in this candidate: " + key
    if numbered:
        prompt.append(f"Review these open target numbers in v1/revision-outcome.json: 1 ({key}). "
                      "For each, compare the original rejected proposal and its adjudicated ruling with "
                      "the current manuscript.md. Return target_verdicts rows with target (string), resolved "
                      "(boolean), and, for a repaired target, quote (verbatim repaired text from the current "
                      "manuscript). Leave the target open unless the quoted passage implements the repair. "
                      "Quote a passage occurring exactly once, containing changed characters from one "
                      "uncredited edit under this ruling. Each edit can verify only one target.")
    saved["packet"]["prompt"] = "\n".join(prompt)
    saved["result"]["findings"] = [] if verdict is None else [dict(row, resolved=verdict)]
    saved["result"]["target_verdicts"] = [dict(target="1", resolved=True, quote="old link")]
    review.write_json(receipt, saved)
    original = receipt.read_bytes()
    monkeypatch.setattr(attempts, "admit", lambda jobs: pytest.fail("provider admission on replay"))
    blockers, _ = review.check_delta(history, attempts)
    assert any(b.startswith(key + ":") for b in blockers) == (verdict is not True)
    assert receipt.read_bytes() == original
    saved["packet"]["prompt"] += " Modified."
    review.write_json(receipt, saved)
    with pytest.raises(review.PipelineError, match="Changed inputs to completed release-v2/delta"):
        review.check_delta(history, attempts)
    receipt.write_bytes(original)
    (v1 / "ADJUDICATION.md").write_text("A different ruling.")
    with pytest.raises(review.PipelineError, match="Changed inputs to completed release-v2/delta"):
        review.check_delta(history, attempts)


@pytest.mark.parametrize("confirmed", [False, True])
def test_saved_disposition_requires_finding_verdict_for_unlocated_link(tmp_path, review, confirmed):
    key = "v1/adversarial-1/F8"
    relative = "v2/inputs/manuscript.md"
    manuscript = tmp_path / relative
    manuscript.parent.mkdir(parents=True)
    manuscript.write_text("No human has checked the English argument. [Fact check](../in/FACTCHECK.md)")
    outcome = tmp_path / "v1/revise/outcome.json"
    outcome.parent.mkdir(parents=True)
    outcome.write_text(json.dumps(dict(open_targets=["1"], target_locations={"1": {"method": "unlocated"}},
                                       rejected=[dict(target="1", ruling=key)],
                                       unresolved={key: "Dead link."})))
    sha = hashlib.sha256(manuscript.read_bytes()).hexdigest()
    digest = hashlib.sha256(outcome.read_bytes()).hexdigest()
    (tmp_path / "v2/round.json").write_text(json.dumps(dict(manuscript_sha256=sha, revision_outcome_sha256=digest)))
    pointer = dict(version=2, manuscript=relative, manuscript_sha256=sha, status="held", blockers=["New claim."],
                   hashes={relative: sha, "v1/revise/outcome.json": digest})
    delta = tmp_path / "v2/delta/result.json"
    delta.parent.mkdir()
    findings = [dict(id=key, resolved=True, reason="Checked the whole ruling.")] if confirmed else []
    delta.write_text(json.dumps(dict(result=dict(findings=findings,
                                                target_verdicts=[dict(target="1", resolved=True, quote="Fact check")]))))
    pointer["hashes"]["v2/delta/result.json"] = hashlib.sha256(delta.read_bytes()).hexdigest()
    review.save_disposition(tmp_path, tmp_path / "v2", pointer)
    current = review.checked_disposition(tmp_path)
    if confirmed:
        assert current == pointer
    else:
        assert current["blockers"] == ["New claim.", key + ": Dead link."]
        assert current["unresolved_revision"] == {key: "Dead link."}


def test_static_changes_strictly_inside_f12_quote(review):
    fixture = json.loads((FIXTURES / "abstract-edit.json").read_bytes())
    source, ruling = fixture["manuscript"], fixture["ruling"]
    quote = ruling["quote"]
    for old, new in [("For a price", "At a price"), ("rank one.", "rank one"),
                     (quote, quote.replace("binary", "real") + " Added.")]:
        with pytest.raises(review.PipelineError, match="outside ruling region"):
            review.exact_edits(source, [dict(id=ruling["id"], old=old, new=new)], [ruling])
    for new in ["real", "", "binary square"]:
        edit = dict(id=ruling["id"], old="binary", new=new)
        assert review.exact_edits(source, [edit], [ruling]) == source.replace("binary", new)


@pytest.mark.parametrize(("old", "repair", "competitor", "method", "pending"), [
    ("[Fact Check](../in/FACTCHECK.md)", True, "", "normalized", []),
    ("[Fact   Check](../in/FACTCHECK.md)", False, "", "normalized", ["1"]),
    ("[Fact Check](../in/FACTCHECK.md)", True, "\n" * 12 + "[FACT CHECK](../in/FACTCHECK.md)", "unlocated", ["1"]),
])
def test_rejected_link_location(tmp_path, review, monkeypatch, old, repair, competitor, method, pending):
    source, state, proposals, rulings = scope_fixture(tmp_path)
    link = proposals["6"]
    ruling = rulings[link["id"]]
    if competitor:
        source = source.replace(link["old"], link["old"] + "\n" + competitor)
        (tmp_path / "inputs/manuscript.md").write_text(source)
    retry = dict(link, target="1") if repair else dict(id=link["id"], target="1", old="elaborated", new="checked")
    replies = [[dict(link, old=old)], [retry]]
    if repair:
        replies.append([dict(id="1", verdict="IN_SCOPE", authorization=ruling["edit"])])
    attempts = provider_stub(tmp_path, review, monkeypatch, map(json.dumps, replies))
    candidate = review.revise(tmp_path, state, attempts, [ruling]).decode()
    assert candidate == source.replace(retry["old"], retry["new"])
    outcome = review.read_record(tmp_path / "revise/outcome.json")
    assert outcome["open_targets"] == pending
    assert outcome["target_locations"]["1"]["method"] == method


@pytest.fixture
def f30(tmp_path, review, monkeypatch):
    data = json.loads((FIXTURES / "credit-referral.json").read_bytes())
    state = dict(version=2, review_policy=6, manuscript_sha256="draft",
                 slots={"journal-1": dict(engine=ENGINE)}, hashes={"manuscript.md": "draft"})
    (tmp_path / "inputs").mkdir()
    lines = [""] * 672
    for row in data["rulings"]:
        lines[row["line"] - 1] += row["quote"]
    (tmp_path / "inputs/manuscript.md").write_text("\n".join(lines))
    (tmp_path / "journal-1").mkdir()
    (tmp_path / "journal-1/report.md").write_text("Reader findings")
    monkeypatch.setattr(review, "findings", lambda *_: data["findings"])
    return state, data


def test_retry_carries_pending_f30_check(tmp_path, f30, review, monkeypatch):
    state, data = f30
    replacement = [dict(row, decision="reject") for row in data["rulings"][:-1]]
    attempts = provider_stub(tmp_path, review, monkeypatch,
                             map(json.dumps, [data["rulings"], replacement]))
    write = review.write_json
    def interrupt(path, value):
        if path.name == "result.json":
            raise KeyboardInterrupt
        write(path, value)
    with monkeypatch.context() as patch:
        patch.setattr(review, "write_json", interrupt)
        with pytest.raises(KeyboardInterrupt):
            review.adjudicate(tmp_path, state, attempts)
    attempts.retry_editorial = True
    rows = review.adjudicate(tmp_path, state, attempts)
    assert {r["id"] for r in rows if r.get("requires_repair")} == {
        "v2/adversarial-1/F9", "v2/journal-1/F6", "v2/senior-1/F11", "v2/" + CHECK}
    receipt = review.read_record(tmp_path / "adjudicate/result.json")
    assert receipt["carried_forward_ids"] == [CHECK]
    assert review.adjudicate(tmp_path, state, attempts) == rows


def test_retry_remembers_checks_from_earlier_failed_attempts(tmp_path, f30, review, monkeypatch):
    state, data = f30
    readers = data["rulings"][:-1]
    first = data["rulings"][-1]
    second = dict(first, id="editor/independent", group="editor/independent", reason="Check the panel records.")
    # Each paid reply parses, but the first two omit a required reader ID.
    # The last one rules on the second check and regroups the original readers.
    rejected = [dict(row, group=row["id"], decision="reject") for row in readers]
    attempts = provider_stub(tmp_path, review, monkeypatch, map(json.dumps, [
        readers[:-1] + [first], readers[:-1] + [second], rejected + [second]]))
    for retry in (False, True):
        attempts.retry_editorial = retry
        write = review.write_json
        def interrupt(path, value):
            if path.name == "result.json":
                assert any(r["reason"] == "Missing finding ID: v2/senior-1/F11" for r in value["result"])
                raise KeyboardInterrupt
            write(path, value)
        with monkeypatch.context() as patch:
            patch.setattr(review, "write_json", interrupt)
            with pytest.raises(KeyboardInterrupt):
                review.adjudicate(tmp_path, state, attempts)
    rows = review.adjudicate(tmp_path, state, attempts)
    receipt = review.read_record(tmp_path / "adjudicate/result.json")
    assert receipt["carried_forward_ids"] == [CHECK, "adjudicator/missing-check-2"]
    assert {r["id"] for r in rows if r.get("requires_repair")} == {
        "v2/adversarial-1/F9", "v2/journal-1/F6", "v2/" + CHECK}
    assert rows[3]["reason"] == "Check the panel records."
    assert rows[3]["decision"] == "accept"
    assert first["edit"] in receipt["packet"]["prompt"]
    assert receipt["attempt"] == 3


def test_f30_credit_group_preserves_referral(tmp_path, f30, review, monkeypatch):
    state, data = f30
    key = "v2/adversarial-1/F9"
    attempts = provider_stub(tmp_path, review, monkeypatch, [json.dumps(data["rulings"])])
    rows = review.adjudicate(tmp_path, state, attempts)
    assert [row["id"] for row in rows if row.get("requires_repair")] == [key, "v2/journal-1/F6"]
    assert rows[0]["decision"] == "owner-decision"
    assert rows[0]["edit"] == data["rulings"][0]["edit"]
    assert rows[0]["reason"] == data["rulings"][0]["reason"]
    receipt = tmp_path / "adjudicate/result.json"
    before = receipt.read_bytes()
    assert len(json.loads(before)["result"]) == 4
    attempts.retry_editorial = True
    assert review.adjudicate(tmp_path, state, attempts) == rows
    assert receipt.read_bytes() == before and len(attempts.records()) == 1

@pytest.mark.parametrize("decision,proof", [
    (decision, proof) for proof in ("accepted edit only", "qualified", "repaired")
    for decision in ("partly", "reject", "owner-decision", "qualification")
] + [("partly", proof) for proof in ("unchanged quote", "duplicate", "elsewhere", "applied edit", "deletion",
                                      "null quote")])
def test_delta_checks_substance_of_original_objection(tmp_path, review, monkeypatch, decision, proof):
    key = "v1/journal-1/F1"
    v1, v2 = tmp_path / "v1", tmp_path / "v2"
    original = "4 is prime. (Typo.)"
    revised = "2 is prime." if proof == "repaired" else "4 is prime."
    anchor = original
    quote = revised
    if proof == "duplicate":
        original += " Compare 2 is prime."
        revised = "2 is prime. Compare 2 is prime."
        quote = "2 is prime."
    if proof in {"elsewhere", "applied edit"}:
        original += " See Appendix A."
        revised = original.replace("Appendix A", "Appendix B")
        quote = "Appendix B"
    if proof == "deletion":
        original = anchor = "The number 4 is not composite."
        revised = quote = "The number 4 is composite."
    for directory, manuscript in ((v1, original), (v2, revised)):
        (directory / "inputs").mkdir(parents=True)
        (directory / "inputs/manuscript.md").write_text(manuscript)
    row = dict(id=key, group=key, classification="mathematical-error", decision=decision, contested=False,
               reason="Correct the typo only.", edit="Remove the parenthesis.", line=1, quote=anchor)
    if decision != "partly":
        row["requires_repair"] = True
    (v1 / "ADJUDICATION.md").write_text(row["reason"])
    review.write_json(v1 / "findings.json", {key: dict(observation="The claim is false at n=4.")})
    first = dict(manuscript_sha256=hashlib.sha256(original.encode()).hexdigest())
    sha = hashlib.sha256(revised.encode()).hexdigest()
    state = dict(version=2, manuscript_sha256=sha, hashes={"manuscript.md": sha},
                 slots={"adversarial-2": dict(engine=SCOPE_ENGINE)})
    verdict = dict(id=key, resolved=True, reason="Checked the revised passage.")
    if proof != "accepted edit only":
        verdict["repair_quote"] = quote
    if proof == "applied edit":
        (v1 / "revise").mkdir()
        review.write_json(v1 / "revise/result.json", dict(result=[dict(id=key, old="Appendix A", new="Appendix B")]))
    if proof == "unchanged quote":
        verdict["reason"] = "I confirmed the typo was removed."
    if proof == "null quote":
        verdict["repair_quote"] = None
    if proof == "qualified":
        verdict["qualification"] = revised
    delta = dict(findings=[verdict], edit_verdicts=[dict(id="v1-v2/1", confirmed=True, reason="Checked text.")],
                 checks={k: dict(passed=True, evidence="Checked.") for k in
                         ("statements", "fidelity", "citations", "collateral", "new_claims")})
    if proof == "null quote":
        delta["checks"]["statements"]["evidence"] = ["Checked one.", "Checked two."]
    attempts = provider_stub(tmp_path, review, monkeypatch, [json.dumps(delta)])
    blockers, qualifications = review.check_delta([(v1, first, [row]), (v2, state, [])], attempts)
    assert qualifications == []
    if proof == "null quote":
        saved = review.read_record(v2 / "delta/result.json")["result"]["checks"]["statements"]["evidence"]
        assert saved == "Checked one.\n\nChecked two."
    resolved = proof in {"repaired", "applied edit", "deletion"}
    assert [b.partition(":")[0] for b in blockers] == ([] if resolved else [key])
    receipt = review.read_record(v2 / "delta/result.json")
    assert receipt["result"]["findings"][0]["resolved"] is resolved
    assert "The claim is false at n=4." in receipt["packet"]["prompt"]


@pytest.mark.parametrize("interrupted", [True, False])
def test_only_empty_interruption_can_reveal_earlier_paid_reply(tmp_path, review, monkeypatch, interrupted):
    import release_review
    attempts = provider_stub(tmp_path, review, monkeypatch, ['[{"id":"original"}]', 'malformed reply'])
    state = dict(version=2, slots={"journal-1": dict(engine=ENGINE)})

    def submit(validate):
        return review.editorial(tmp_path, state, attempts, "adjudicate", "journal-1", "Read.", {}, validate, {"id"})

    def obsolete_rule(_):
        raise review.PipelineError("old rule")

    with pytest.raises(review.PipelineError, match="old rule"):
        submit(obsolete_rule)
    attempts.retry_editorial = True
    if interrupted:
        def stop(*args, **kwargs):
            raise KeyboardInterrupt
        monkeypatch.setattr(release_review, "run_command", stop)
    with pytest.raises(KeyboardInterrupt if interrupted else review.PipelineError):
        submit(obsolete_rule)
    attempts.retry_editorial = False
    folder = tmp_path / "adjudicate"
    if interrupted:
        assert (folder / "TASK-retry.md").is_file()
        assert (folder / "reply-2.raw").read_bytes() == b""
        assert submit(lambda _: None) == [{"id": "original"}]
        assert review.read_record(folder / "result.json")["attempt"] == 1
    else:
        with pytest.raises(review.PipelineError, match="attempt 2 failed validation: Invalid JSON"):
            submit(lambda _: None)
        assert not (folder / "result.json").exists()
    assert len(attempts.records()) == 2


@pytest.mark.parametrize("change,expected", [
    ({"evidence": ["Proof", "Source"]}, "normal"),
    ({"reason": [["nested"]]}, "requires nonempty"),
    ({"quote": None}, "requires nonempty"),
    ({"edit": "x" * 65537}, "Oversized"),
    ({"id": "alien/F99"}, "Unknown or missing"),
    ({"id": ["F1"]}, "Unknown or missing"),
    ({"decision": "accept?"}, "Invalid ruling"),
    ({"extra_key": None}, "normal"),
])
def test_adjudication_keeps_sibling_on_replay(tmp_path, f30, review, monkeypatch, change, expected):
    state, data = f30
    a, sibling, *others = data["rulings"]
    attempts = provider_stub(tmp_path, review, monkeypatch, [json.dumps([a | change, sibling, *others])])
    for _ in range(2):
        result = review.adjudicate(tmp_path, state, attempts)
        assert next(r for r in result if r["id"] == sibling["id"])["edit"] == sibling["edit"]
        if expected == "normal":
            assert result[0]["decision"] == a["decision"]
            if "evidence" in change:
                assert result[0]["evidence"] == "Proof\n\nSource"
        else:
            assert result[0]["requires_repair"] is True and expected in result[0]["reason"]
    assert len(attempts.records()) == 1


@pytest.mark.parametrize("bad", [None, [["1"]], {"target": None}, {"target": "9"}, {"id": "other"}])
def test_malformed_retry_keeps_valid_sibling(tmp_path, review, monkeypatch, bad):
    source = "The manuscript has an old term."
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs/manuscript.md").write_text(source)
    (tmp_path / "ADJUDICATION.md").write_text("Replace old with new.")
    state = dict(version=1, hashes={"manuscript.md": "unused"}, slots={"journal-2": dict(engine=ENGINE)})
    ruling = dict(id="F1", decision="accept", line=1, quote=source)
    edit = dict(id="F1", old="missing text", new="new")
    retry = dict(target="1", id="journal-1/F1", old="old", new="new")
    invalid = retry | bad if isinstance(bad, dict) else bad
    attempts = provider_stub(tmp_path, review, monkeypatch, map(json.dumps, [[edit], [invalid, retry]]))
    for _ in range(2):
        assert review.revise(tmp_path, state, attempts, [ruling]) == b"The manuscript has an new term."
        outcome = review.read_record(tmp_path / "revise/outcome.json")
        assert "Retry must identify its rejected target and ruling" in outcome["unresolved"].values()
        assert outcome["awaiting_delta"] == {"F1": "unlocatable proposal"}
        assert outcome["applied"] == [dict(id="F1", old="old", new="new")]
    assert len(attempts.records()) == 2


def test_collateral_traces_former_and_transitive_users(review):
    from review_collateral import select_targets
    original = ("Premise. {#first}\n\nUse [premise](#first). {#second}\n\n"
                "Apply [corollary](#second).\n\nUnrelated.\n")
    candidate = original.replace("Premise. {#first}\n\n", "")
    targets, _ = select_targets({"v1": original, "v2": candidate}, candidate)
    assert [(t["kind"], t.get("after", "").strip()) for t in targets.values()] == [
        ("edit", ""), ("dependent use", "Use [premise](#first). {#second}"),
        ("dependent use", "Apply [corollary](#second)."), ("whole manuscript", "")]


def test_collateral_fresh_reader_when_one_backend(review):
    from review_collateral import checker
    slots = {s: dict(engine=ENGINE) for s in ("adversarial-2", "journal-1", "journal-2")}
    assert checker(dict(slots=slots, reviser_slot="journal-1")) == "adversarial-2"
    slots["journal-2"]["engine"] = SCOPE_ENGINE
    assert checker(dict(slots=slots, reviser_slot="journal-1")) == "journal-2"


def test_collateral_maps_rejected_target_through_split(review, tmp_path):
    from review_collateral import revision_targets
    parent = "Under H, x < y. Keep the reference."
    candidate = "Under H, x ≤ y. Keep the reference."
    rejected = dict(ruling="F2", target="2", edit=dict(id="F2", old=parent, new="Always x ≤ y."))
    folder = tmp_path / "revise"
    folder.mkdir()
    (folder / "outcome.json").write_text(json.dumps(dict(applied=[dict(id="F1", old="<", new="≤")],
                                                         rejected=[rejected])))
    targets = revision_targets(tmp_path, parent, candidate)
    assert (targets["applied/1"]["before"], targets["applied/1"]["after"]) == ("<", "≤")
    assert (targets["rejected/1"]["before"], targets["rejected/1"]["after"]) == (parent, candidate)
    with pytest.raises(review.PipelineError, match="differs from the candidate"):
        revision_targets(tmp_path, parent, "Always x ≤ y.")


@pytest.mark.parametrize("defect", ["missing", "duplicate", "wrong quote", "old quote", "verdict"])
def test_collateral_requires_anchored_complete_coverage(review, defect):
    from review_collateral import validate_rows
    targets = {"edit": {"before": "old claim", "after": "new claim"}, "collateral": {}}
    row = dict(id="edit", status="supported", reason="Located the bound.", anchor="new claim")
    other = dict(row, id="collateral", status="unknown", reason="Untraced uses.")
    rows = [row, other]
    if defect == "missing":
        rows.pop()
    elif defect == "duplicate":
        rows.append(other)
    elif defect == "wrong quote":
        other["anchor"] = "another claim"
    elif defect == "old quote":
        row["anchor"] = "old claim"
    else:
        row["status"] = "OK"
    rejected = validate_rows(rows, targets, "new claim", collect=True)
    affected = "edit" if defect in {"old quote", "verdict"} else "collateral"
    assert list(rejected) == [affected]
    assert affected in rejected[affected]
    with pytest.raises(review.PipelineError, match=affected):
        validate_rows(rows, targets, "new claim")


@pytest.mark.parametrize("retry_valid", [True, False])
def test_auto_stage_resumes_one_validation_retry(tmp_path, review, monkeypatch, retry_valid):
    directory = tmp_path / "run/auto/gate"
    directory.mkdir(parents=True)
    attempts = provider_stub(directory.parents[1], review, monkeypatch,
                             ['{"answer":1}', '{"answer":2}' if retry_valid else '{"answer":3}'])
    attempts.retry_validation = True
    state = dict(version=0, slots={"journal-1": dict(engine=ENGINE)}, review_policy=7)
    message = "The answer must be 2.\nCheck the second line of the source."
    source = directory / "source.md"
    source.write_text("First line.\nSecond line: 2.\n")

    def validate(reply):
        if reply["answer"] != 2:
            raise review.PipelineError(message)

    def submit(ledger):
        return review.editorial(directory, state, ledger, "example", "journal-1",
                                "Read source.md and return the answer.", {"source.md": source},
                                validate, {"answer"})

    admit = attempts.admit
    def pause_retry(jobs):
        if jobs[0].retry:
            raise review.RunPaused("Dispatch denied for the test")
        return admit(jobs)

    attempts.admit = pause_retry
    with pytest.raises(review.RunPaused, match="Dispatch denied"):
        submit(attempts)
    stage = directory / "example"
    assert message in (stage / "TASK-retry.md").read_text()
    assert json.loads((stage / "validation-1.json").read_bytes()) == {"message": message}

    attempts.admit = admit
    if retry_valid:
        assert submit(attempts) == submit(None) == {"answer": 2}
    else:
        for _ in range(2):
            with pytest.raises(review.ValidationFailure, match="The answer must be 2"):
                submit(attempts)
        assert json.loads((stage / "validation-2.json").read_bytes()) == {"message": message}
    assert [(row["id"], row["kind"]) for row in attempts.records()] == [(1, "initial"), (2, "retry")]
    assert all((stage / f"reply-{number}.raw").stat().st_size for number in (1, 2))
