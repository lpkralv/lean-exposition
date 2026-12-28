import json
from types import SimpleNamespace

import pytest

import auto_release
import revisers
from repair_batches import Batch
from review_collateral import checker
from review_replies import classifier_stop
from review_revision import ValidationFailure
from run_pipeline import PipelineError
from text_match import AnchorResolver


STOP = dict(type="user", isSynthetic=True, refused_message_id="msg_123", refusal_retry=True)


def test_classifier_stop_requires_harness_event():
    assert classifier_stop(json.dumps([STOP]))
    assert classifier_stop("{}\n" + json.dumps(STOP))
    for event in (dict(STOP, type="assistant"), dict(STOP, isSynthetic=False),
                  dict(STOP, refusal_retry=False), dict(STOP, refused_message_id=""),
                  dict(type="user", message=dict(content=[STOP]))):
        assert not classifier_stop(json.dumps(event))
    assert not classifier_stop("Your response above was stopped by a safety classifier")


@pytest.fixture
def panel():
    def engine(backend, model):
        return dict(engine=dict(backend=backend, family=backend, model=model, effort="high"))
    return dict(version=1, review_policy=7, reviser_slot="journal-1", slots={
        "journal-1": engine("claude", "opus"),
        "journal-2": engine("codex", "example-deep"),
        "adversarial-2": engine("codex", "example-deep"),
    })


def test_reviser_override_requires_assignment_and_independent_reader(panel):
    slot = revisers.selected(panel, "journal-2")
    assert slot == "journal-2" and checker(panel, slot) == "journal-1"
    assert checker(panel) == "adversarial-2"
    del panel["slots"]["journal-2"]
    with pytest.raises(PipelineError, match="not assigned"):
        revisers.selected(panel, "journal-2")
    panel["slots"]["journal-2"] = panel["slots"]["journal-1"]
    with pytest.raises(PipelineError, match="different journal family"):
        revisers.alternate(panel, "journal-1")


@pytest.fixture
def batch_run(tmp_path, panel, monkeypatch):
    directory = tmp_path / "run/release-review/v1"
    directory.mkdir(parents=True)
    folder = directory / "auto-repair-batch-001"
    records = []
    attempts = SimpleNamespace(records=lambda: records, retry_validation=True, call_cap=None,
                               admit=lambda jobs: {jobs[0].engine: {}}, packet_directory=lambda: tmp_path)
    batch = Batch(1, [dict(id="x", lines=[1])], {}, {}, "A passage.", {})
    success = json.dumps(dict(edits=[], answers=dict(x=dict(status="verify", reason="Already correct.", edits=[]))))
    replies = [(True, "invalid JSON"), (True, "invalid JSON"), (False, success)]

    def transport(job, packet, task, attempts, login, *, read_files, prepare):
        number = len(records) + 1
        records.append(dict(id=number, job=job.name, kind="retry" if job.retry else "initial",
                            outcome="exit 0", backend=job.engine.backend, model=job.engine.model,
                            effort=job.engine.effort))
        stopped, response = replies[number-1]
        events = [dict(type="system", subtype="init", apiKeySource="none")]
        if stopped:
            events.append(STOP)
        if job.engine.backend == "claude":
            events.append(dict(type="result", subtype="success", result=response))
        else:
            events.append(dict(type="item.completed", item=dict(type="agent_message", text=response)))
        prepare(number).write_text(json.dumps(events))
        return response

    monkeypatch.setattr("review_revision.provider_text", transport)

    def collect():
        return auto_release.collect_repair_batch(directory, panel, {}, attempts, batch, {}, {},
                                                 AnchorResolver(batch.before), "Repair", lambda: None)
    return collect, folder, records, replies, attempts


def test_two_bound_stops_switch_once_and_replay(batch_run, panel):
    collect, folder, records, _, _ = batch_run
    assert collect() == collect()
    assert [r["backend"] for r in records] == ["claude", "claude", "codex"]
    result = json.loads((folder / "result.json").read_text())
    route = result["substitution"]
    assert route["stops"] == [1, 2] and route["slot"] == "journal-2"
    assert route["engine"] == result["packet"]["engine"] == panel["slots"]["journal-2"]["engine"]
    assert "Safety classifier" in route["reason"]
    assert "Safety classifier" in (folder / "validation-1.json").read_text()
    assert checker(panel, revisers.batch_writer(folder.parent, panel, "001")) == "journal-1"
    (folder / "reply-1.raw").write_text("[]")
    with pytest.raises(PipelineError, match="Missing classifier evidence"):
        collect()


@pytest.mark.parametrize("stops", [(False, False), (False, True), (True, False), (True, True)])
def test_no_extra_dispatch_after_failure(batch_run, stops):
    collect, folder, records, replies, _ = batch_run
    replies[:] = [(flag, "malformed") for flag in (*stops, False)]
    for _ in range(2):
        with pytest.raises(ValidationFailure):
            collect()
    assert len(records) == (3 if all(stops) else 2)
    assert not (folder / "result.json").exists()


def test_recovered_reply_with_marker_is_usable(batch_run):
    collect, folder, records, replies, _ = batch_run
    replies[0] = (True, replies[-1][1])
    assert collect() == collect()
    assert len(records) == 1 and not (folder / "substitution.json").exists()


def test_two_marked_replies_accept_valid_fenced_retry(batch_run, panel):
    collect, folder, records, replies, _ = batch_run
    panel["forced_reviser"] = "journal-1"
    replies[1] = (True, "Read required_evidence `[[1,647]]`.\n```json\n" + replies[-1][1] + "\n```\nDone.")
    first = collect()
    assert json.loads((folder / "result.json").read_text())["attempt"] == 2
    (folder / "result.json").unlink()
    assert collect() == first == collect()
    assert len(records) == 2 and not (folder / "substitution.json").exists()
    assert not (folder / "validation-2.json").exists()


@pytest.mark.parametrize("valid", [0, 1])
def test_pending_route_rechecks_both_saved_replies_before_substitution(batch_run, monkeypatch, valid):
    from run_pipeline import RunPaused
    import review_revision

    collect, folder, records, replies, attempts = batch_run
    replies[valid] = (True, replies[-1][1])
    attempts.no_dispatch = True

    def old_parser(*args, **kwargs):
        raise ValueError("Previously unreadable")

    with monkeypatch.context() as old:
        old.setattr(review_revision, "parse_model_json", old_parser)
        with pytest.raises(RunPaused, match="Recoverable"):
            collect()
    assert (folder / "substitution.json").exists()
    assert collect() == collect()
    result = json.loads((folder / "result.json").read_text())
    assert result["attempt"] == valid + 1 and "substitution" not in result
    assert not revisers.substitution_active(folder)
    assert len(records) == 2


def test_stopped_validation_keeps_reason_and_forced_slot(batch_run, panel):
    collect, folder, records, replies, attempts = batch_run
    panel["forced_reviser"] = "journal-1"
    attempts.path = folder.parents[2] / "attempts.sqlite"
    replies[:2] = [(True, "{}")] * 2
    reason = "Repair reply requires edits and answers for this task"
    for _ in range(2):
        with pytest.raises(ValidationFailure, match=reason + ".*Forced reviser"):
            collect()
    for attempt in (1, 2):
        message = json.loads((folder / f"validation-{attempt}.json").read_text())["message"]
        assert reason in message and "Safety classifier" in message
    assert reason in (folder / "TASK-retry.md").read_text()
    decisions = (attempts.path.parent / "validation-decisions.jsonl").read_text().splitlines()
    assert all(reason in json.loads(row)["reason"] for row in decisions) and len(decisions) == 2
    assert len(records) == 2 and not (folder / "substitution.json").exists()


def test_repair_fence_still_rejects_extra_json():
    from model_json import parse_model_json

    fenced = 'Read `[[1,647]]`.\n```json\n{"edits": [], "answers": {}}\n```\n'
    for extra in ('[[1,647]]', '`[{"old":"x","new":"y"}]`', '{"answers":', '`{"edits": []}`'):
        with pytest.raises(ValueError, match="Unexpected JSON outside the fence"):
            parse_model_json(fenced + extra, expected_fields=("edits", "answers"))


def test_forced_writer_for_new_batch(batch_run, panel):
    collect, folder, records, replies, _ = batch_run
    panel.update(reviser_slot="journal-2", forced_reviser="journal-2")
    replies[0] = replies[-1]
    assert collect() == collect()
    assert [r["backend"] for r in records] == ["codex"]


@pytest.mark.parametrize("round_number", [1, 4])
def test_mixed_batch_checks_and_merged_checks_are_bound(batch_run, panel, monkeypatch, round_number):
    _, folder, records, replies, attempts = batch_run
    directory = folder.parent
    (directory / "inputs").mkdir()
    manuscript = "A passage.\n\nAnother passage.\n"
    (directory / "inputs/manuscript.md").write_text(manuscript)
    a, b = [Batch(n, [dict(id=key, lines=[line])], {}, {}, manuscript, {}, round_number)
            for n, key, line in [(1, "x", 1), (2, "y", 3)]]
    from review_history import sha
    panel.update(hashes={"manuscript.md": sha(manuscript.encode())}, manuscript_sha256=sha(manuscript.encode()))
    for name, slot in panel["slots"].items():
        slot["role"] = name.split("-")[0]
    replies.append((False, replies[-1][1].replace('"x"', '"y"')))
    final = ["abstract", "statement-invariance", "citation-attributions"]
    for ids in (["x"], ["y"], final, final):
        replies.append((False, json.dumps({key: dict(verdict="verified", reason="Confirmed.") for key in ids})))
    suffix = "" if round_number == 1 else f"-r{round_number}"
    plan = dict(batches=[dict(batch=a.label, ids=["x"]), dict(batch=b.label, ids=["y"])])
    (directory / f"auto-repair-plan{suffix}.json").write_text(json.dumps(plan))
    actual_pass = auto_release.repair_pass
    def repair_pass(directory, state, current, attempts, batches, preferences, budget, parent, number, **kwargs):
        return actual_pass(directory, state, current, attempts, batches, preferences, budget, parent,
                           round_number, **kwargs)
    monkeypatch.setattr(auto_release, "repair_pass", repair_pass)
    monkeypatch.setattr("review_settling.preflight", lambda *a, **kw: None)
    _, path = auto_release.repair(directory, panel, {}, attempts, [a, b], {}, lambda: None)
    seen = {r["job"].split("/")[-1]: r["backend"] for r in records if "auto-verify" in r["job"]}
    assert seen == {f"auto-verify-batch-{a.label}": "claude", f"auto-verify-batch-{b.label}": "codex",
                    "auto-verify-final": "claude", "auto-verify-final-additional": "codex"}
    receipt = json.loads(path.read_text())
    assert receipt["finding_writers"] == {"x": ["journal-2"], "y": ["journal-1"]}
    revisers.verify_writers(directory, panel, receipt)
    import release_review
    for omission in ("batch", "all", "authors", "finding", "coverage", "check", "extra"):
        changed = json.loads(path.read_text())
        if omission == "batch":
            del changed["batch_writers"][a.label]
            for prefix in ("auto-repair-batch-", "auto-verify-batch-"):
                del changed["receipts"][prefix + a.label]
        elif omission == "all":
            for key in ("batch_writers", "repair_writers", "finding_writers"):
                del changed[key]
        elif omission == "authors":
            changed["repair_writers"] = []
        elif omission == "finding":
            changed["finding_writers"]["x"] = ["journal-1"]
        elif omission == "check":
            del changed["receipts"][f"auto-verify-batch-{a.label}"]
        elif omission == "extra":
            changed["verified_repairs"].append("unverified")
        else:
            del changed["coverage"]["x"]
        bad = path.with_name("incomplete.json")
        bad.write_text(json.dumps(changed))
        with pytest.raises(PipelineError, match="writer|missing repair actor"):
            release_review.next_round(directory, panel, manuscript.encode(), auto_verdict=bad)
    release_review.next_round(directory, panel, manuscript.encode(), auto_verdict=path)
    following = json.loads((directory.parent / "v2/round.json").read_text())
    assert following["finding_writers"] == receipt["finding_writers"]
    receipt["batch_writers"][a.label] = "journal-1"
    with pytest.raises(PipelineError, match="Wrong or missing repair actor"):
        revisers.verify_writers(directory, panel, receipt)


def test_no_dispatch_preserves_substitute_call(batch_run, monkeypatch):
    from run_pipeline import RunPaused
    collect, folder, records, replies, attempts = batch_run
    import review_revision
    original = review_revision.provider_text

    def pause(*args, **kwargs):
        response = original(*args, **kwargs)
        attempts.no_dispatch = len(records) == 2
        return response

    monkeypatch.setattr(review_revision, "provider_text", pause)
    with pytest.raises(RunPaused, match="Recoverable"):
        collect()
    assert len(records) == 2
    assert (folder / "substitution.json").exists()
    assert not (folder / "result.json").exists()
    attempts.no_dispatch = False
    collect()
    assert len(records) == 3


@pytest.mark.parametrize("command", ["auto", "review"])
def test_operator_option_persists_without_changing_frozen_round(command, tmp_path, panel, monkeypatch):
    import portable_cli
    from test_portable_cli import FIXTURE, stub_models
    state = tmp_path / "state"
    with monkeypatch.context() as planning:
        planning.setattr(portable_cli, "execute", lambda *args: None)
        assert portable_cli.main(["plan", "--legacy-workflow", "--project", str(FIXTURE), "--root", "tri_twice",
                                  "--models", str(stub_models(tmp_path)), "--state-dir", str(state)]) == 0
    run, = state.iterdir()
    frozen = run / "release-review/v1/round.json"
    frozen.parent.mkdir(parents=True)
    frozen.write_text(json.dumps(panel))
    selected = []
    def capture(pipeline, *args, **kwargs):
        selected.append(pipeline.reviser_slot)
    monkeypatch.setattr(auto_release, "drive", capture)
    monkeypatch.setattr(portable_cli, "review", capture)
    monkeypatch.setattr("layout_stage.finish_review", lambda *args: None)
    args = [command, run.name, "--state-dir", str(state), "--call-cap", "10"]
    sealed = {name: (run / name).read_bytes() for name in ("plan.json", "models.toml")}
    assert portable_cli.main([*args, "--reviser-slot", "journal-2"]) == 0
    assert portable_cli.main(args) == 0
    assert selected == ["journal-2", "journal-2"]
    assert json.loads(frozen.read_text()) == panel
    assert all((run / name).read_bytes() == data for name, data in sealed.items())
    (run / "models.toml").write_bytes(sealed["models.toml"] + b"\n# changed\n")
    with pytest.raises(SystemExit) as error:
        portable_cli.main([*args, "--reviser-slot", "journal-1"])
    assert error.value.code == 1 and len(selected) == 2
    assert json.loads((run / "reviser-slot.json").read_text())["slot"] == "journal-2"


def test_interrupted_substitution_spends_the_only_start(batch_run, monkeypatch):
    collect, folder, records, _, _ = batch_run
    import review_revision
    original = review_revision.provider_text

    def interrupt(*args, **kwargs):
        response = original(*args, **kwargs)
        if len(records) == 3:
            records[-1]["outcome"] = None
            (folder / "reply-3.raw").write_bytes(b"")
            raise KeyboardInterrupt
        return response

    monkeypatch.setattr(review_revision, "provider_text", interrupt)
    with pytest.raises(KeyboardInterrupt):
        collect()
    with pytest.raises(ValidationFailure, match="One-shot repair substitution already used"):
        collect()
    assert len(records) == 3


def test_pending_route_respects_forced_writer(batch_run, monkeypatch, panel):
    import review_revision
    from run_pipeline import RunPaused
    collect, folder, records, _, attempts = batch_run
    original = review_revision.provider_text

    def pause(*args, **kwargs):
        response = original(*args, **kwargs)
        attempts.no_dispatch = len(records) == 2
        return response

    monkeypatch.setattr(review_revision, "provider_text", pause)
    with pytest.raises(RunPaused):
        collect()
    assert (folder / "substitution.json").exists()
    attempts.no_dispatch = False
    panel["forced_reviser"] = "journal-1"
    with pytest.raises(ValidationFailure, match="Forced reviser"):
        collect()
    assert len(records) == 2


@pytest.mark.parametrize("code", [0, 1])
def test_classifier_error_envelope_is_evidence_only(batch_run, monkeypatch, code):
    import release_review
    collect, folder, records, replies, attempts = batch_run
    attempts.worker = lambda job: job

    def invoke(job, dispatch, *, prepare):
        attempt = len(records) + 1
        prepare(attempt)
        outcome = dispatch()
        records.append(dict(id=attempt, job=job.name, kind="retry" if job.retry else "initial",
                            outcome=f"exit {outcome}", backend=job.engine.backend, model=job.engine.model,
                            effort=job.engine.effort))
        return outcome

    def run(job, command, *, output, **kw):
        if job.engine.backend == "claude":
            events = [dict(type="system", subtype="init", apiKeySource="none"), STOP,
                      dict(type="result", subtype="error", is_error=True)]
            output.write_text(json.dumps(events))
            return code
        output.write_text(json.dumps([dict(type="item.completed", item=dict(type="agent_message", text=replies[-1][1]))]))
        return 0

    attempts.invoke = invoke
    monkeypatch.setattr("review_revision.provider_text", release_review.provider_text)
    monkeypatch.setattr(release_review, "review_command", lambda *a, **kw: [])
    monkeypatch.setattr(release_review, "run_command", run)
    assert collect() == collect()
    assert [r["backend"] for r in records] == ["claude", "claude", "codex"]
    assert json.loads((folder / "result.json").read_text())["attempt"] == 3


def test_independence_requires_both_family_and_backend(panel):
    panel["slots"]["adversarial-2"]["engine"]["family"] = "claude"
    assert checker(panel, "journal-1") == "journal-2"
    with pytest.raises(PipelineError, match="independent"):
        checker(panel, {"journal-1", "journal-2"})


def test_delta_selects_independent_row_and_preserves_both_vetoes(tmp_path, panel, monkeypatch):
    import review_revision as review
    from review_history import sha
    first, second = tmp_path / "v1", tmp_path / "v2"
    manuscript = "The evidence supports the statement in full."
    for path in (first, second):
        (path / "inputs").mkdir(parents=True)
        (path / "inputs/manuscript.md").write_text(manuscript)
    (first / "ADJUDICATION.md").write_text("Review the statement.")
    keys = ["v1/" + k for k in ("codex", "claude", "both", "veto", "other-veto")]
    authors = [["journal-2"], ["journal-1"], ["journal-2", "journal-1"], ["journal-2"], ["journal-1"]]
    digest = sha(manuscript.encode())
    panel.update(version=2, manuscript_sha256=digest, hashes={"manuscript.md": digest},
                 repair_writers=["journal-1", "journal-2"], finding_writers=dict(zip(keys, authors)))
    (second / "round.json").write_text(json.dumps(panel))
    seen = []

    def read(directory, state, attempts, stage, slot, prompt, files, validate, fields, **kwargs):
        actor = state["slots"][slot]["engine"]
        backend = actor["backend"]
        seen.append((stage, backend))
        veto = keys[3 if backend == "codex" else 4]
        quote = "evidence supports" if backend == "claude" else "statement in full"
        rows = [dict(id=k, resolved=k != veto, reason=f"{backend} checked {k}", repair_quote=quote) for k in keys]
        result = dict(findings=rows, checks={k: dict(passed=True, evidence="Read the evidence.") for k in
                                           ("statements", "fidelity", "citations", "collateral", "new_claims")})
        validate(result)
        auto_release.stored(directory, stage + "/result.json", json.dumps(dict(packet=dict(engine=actor), result=result)))
        return result

    monkeypatch.setattr(review, "editorial", read)
    rulings = [dict(id=k, group=k, decision="reject", classification="style", reason="No change required.") for k in keys]
    blockers, _ = review.check_delta([(first, dict(manuscript_sha256=digest), rulings), (second, panel, [])], object())
    assert seen == [("delta", "codex"), ("delta-additional", "claude")]
    assert [b.partition(":")[0] for b in blockers] == keys[2:]
    report = (second / "DELTA.md").read_text()
    assert "claude checked v1/codex" in report and "codex checked v1/claude" in report
    rows = review.saved_delta_findings(second)
    assert [row["resolved"] for row in rows] == [True, True, False, False, False]
    assert [row["repair_quote"] for row in rows[:2]] == ["evidence supports", "statement in full"]
    (second / "delta-additional/result.json").unlink()
    assert not review.saved_delta_findings(second)[0]["resolved"]


def test_qualification_excludes_writer_in_dispatch_and_history(tmp_path, panel, monkeypatch):
    import review_revision as review
    from review_history import closure_authority
    key = "v1/disclosure"
    quote = "This build did not check the application."
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs/manuscript.md").write_text(quote)
    panel.update(hashes={}, finding_writers={key: ["journal-2"]})
    monkeypatch.setattr(review, "editorial", lambda *args: pytest.fail("writer asked to confirm its disclosure"))
    held, confirmed, _ = review.check_qualifications(tmp_path, panel, None, [dict(id=key, quote=quote)])
    assert held and not confirmed

    assignments = {name: row["engine"] for name, row in panel["slots"].items()}
    document = dict(assignments=assignments, dependencies={}, finding_writers=panel["finding_writers"])
    anchor = dict(binding="located", quote=quote)
    issue = dict(observation_binding="manifest-verified", ruling_binding="manifest-verified",
                 ruling_actor=assignments["journal-1"], protected=False,
                 ruling=dict(decision="qualification", quote=quote, anchor=anchor))
    data = dict(actor=assignments["journal-2"], binding="manifest-verified")
    verdict = dict(id=key, confirmed=True, reason="Visible.")
    args = issue, data, verdict, anchor, document, "qualifications-test"
    assert closure_authority(*args) is None
    document["finding_writers"] = {key: ["journal-1"]}
    assert closure_authority(*args)[0] == "qualified"


def test_reconciliation_holds_only_joint_repair_and_replans_it(batch_run, panel):
    import release_review
    import review_settling
    import repair_batches
    from review_history import sha
    _, folder, records, replies, attempts = batch_run
    parent = "The limit is small."
    directory = folder.parent
    (directory / "inputs").mkdir()
    (directory / "inputs/manuscript.md").write_text(parent)
    digest = sha(parent.encode())
    panel.update(hashes={"manuscript.md": digest}, manuscript_sha256=digest, settling_policy=7)
    for name, slot in panel["slots"].items():
        slot["role"] = name.split("-")[0]
    (directory / "round.json").write_text(json.dumps(panel))
    batches = [Batch(n, [dict(id=key, lines=[1])], {}, {}, parent, {})
               for n, key in enumerate(("range", "value"), 1)]

    def replacement(text, *keys):
        answers = {key: dict(status="repaired", reason="Clarified.", edits=[1]) for key in keys}
        return False, json.dumps(dict(edits=[dict(old=parent, new=text)], answers=answers))

    replies[2:] = [replacement("For positive indices, the limit exists.", "range"),
                   replacement("The limit is exactly 3.", "value"),
                   replacement("For positive indices, the limit is 3.", "range", "value")]
    final = ["abstract", "statement-invariance", "citation-attributions"]
    for keys in (["value"], final, final):
        replies.append((False, json.dumps({key: dict(verdict="verified", reason="Confirmed.") for key in keys})))
    plan = dict(batches=[dict(batch=b.label, ids=b.ids) for b in batches])
    (directory / "auto-repair-plan.json").write_text(json.dumps(plan))
    candidate, path = auto_release.repair(directory, panel, {}, attempts, batches, {}, lambda: None)
    assert records[4]["backend"] == "claude" and "auto-reconcile-" in records[4]["job"]
    assert records[5]["job"].endswith("auto-verify-batch-002") and records[5]["backend"] == "codex"
    receipt = json.loads(path.read_text())
    assert receipt["verified_repairs"] == ["value"] and set(receipt["coverage"]) == {"value"}
    assert "range" not in receipt["result"]
    reason = receipt["repair_holds"]["range"]
    assert "claude" in reason and "codex" in reason
    for change in (dict(repair_holds={}), dict(verified_repairs=["value", "range"]),
                   dict(result=receipt["result"] | {"range": receipt["result"]["value"]})):
        bad = path.with_name("incomplete.json")
        bad.write_text(json.dumps(receipt | change))
        with pytest.raises(PipelineError, match="writer holds"):
            release_review.next_round(directory, panel, candidate.read_bytes(), auto_verdict=bad)
    release_review.next_round(directory, panel, candidate.read_bytes(), auto_verdict=path)
    following = directory.parent / "v2"
    frozen = json.loads((following / "round.json").read_text())
    issue = dict(state="open", ids=["range"], passage=parent, passage_sha256=digest,
                 claim="Specify range", resolution="open", events=[])
    disposition = review_settling.project(following, dict(blockers=[], qualifications=["range: disclosed"]),
                                         dict(issues={"issue": issue}))
    assert disposition["status"] == "held" and not disposition["qualifications"]
    assert reason in disposition["blockers"][0] and disposition["issues"]["issue"]["state"] == "open"
    planned, count = repair_batches.plan(following, frozen, disposition)
    assert count == 1 and planned[0].ids == ["range"]


def test_residue_excludes_previous_writer_even_on_verify(batch_run, panel, monkeypatch):
    _, folder, records, replies, attempts = batch_run
    directory = folder.parent
    (directory / "inputs").mkdir()
    candidate = directory / "inputs/manuscript.md"
    candidate.write_text("A passage.")
    row = dict(id="x", lines=[1], line=1, blocker="x: Clarify this passage")
    batch = Batch(1, [row], {}, {}, candidate.read_text(), {})
    panel["hashes"] = {}
    current = dict(obligations=[row], blockers=[row["blocker"]])
    unchanged = replies[-1]
    replies[2] = False, json.dumps(dict(edits=[dict(old="A passage.", new="A clearer passage.")],
                                         answers=dict(x=dict(status="repaired", reason="Clarified.", edits=[1]))))
    replies.append((False, json.dumps(dict(x=dict(verdict="repair", reason="Still unclear.")))))
    first = auto_release.repair_pass(directory, panel, current, attempts, [batch], {}, lambda: None,
                                     candidate.read_text(), 1)
    assert first.candidate.read_text() == "A clearer passage."
    replies.append(unchanged)
    replies.append((False, json.dumps(dict(x=dict(verdict="verified", reason="Clear.")))))
    monkeypatch.setattr(auto_release, "repair_budget", lambda *a, **kw: None)
    result, _ = auto_release.converge(SimpleNamespace(run_dir=directory.parents[1]), directory, panel, current,
                                       attempts, [batch], first, {}, {}, {})
    assert set(result.holds) == {"x"}
    assert not result.verified and not result.coverage and not result.unresolved
    assert [r["backend"] for r in records[2:]] == ["codex", "claude", "claude"]


def test_residue_citation_uses_nonwriter_for_related_finding(batch_run, panel, monkeypatch):
    from hashlib import sha256
    import repair_routing
    _, folder, records, replies, attempts = batch_run
    directory = folder.parent
    (directory / "inputs").mkdir()
    candidate = directory / "inputs/manuscript.md"
    claim = "- A. Author. *The Title*. Journal 4, 2025."
    candidate.write_text(claim)
    url = "https://example.org/paper"
    key = "citation/meta"
    row = dict(id=key, lines=[1], blocker="Check the author, title, venue and year", related_findings=["v1/F1"])
    citation = dict(url=url, key="Author", line=1, claim=claim, locator="", kind="bibliography")
    context = dict(by_obligation={key: [1]}, citation_rows={1: citation})
    batch = Batch(1, [row], {}, context, claim, {})
    panel["hashes"] = {}
    current = dict(obligations=[row], blockers=[row["blocker"]])
    body = "The Title\nA. Author\nJournal 4, 2025"
    monkeypatch.setattr(repair_routing, "fetch_text",
                        lambda *a, **kw: (url, None, body, body.encode(), "text/plain", [url]))
    monkeypatch.setattr(auto_release, "repair_budget", lambda *a, **kw: None)
    model = SimpleNamespace(**panel["slots"]["journal-2"]["engine"])
    config = SimpleNamespace(settings=lambda role: model, disallowed_hosts=())
    pipeline = SimpleNamespace(run_dir=directory.parents[1], config=config)
    attempts.no_dispatch = False
    answer = dict(status="VERIFIED", quote="The Title", url=url, locator="", page=0,
                  source_sha256=sha256(body.encode()).hexdigest(), supported_claim=claim,
                  checked="The source gives the title, author, journal and year.")
    original = claim.replace("2025", "2024")
    candidate.write_text(original)
    batch.before = original
    replies[2] = False, json.dumps(dict(edits=[dict(old=original, new=claim)],
                                         answers={key: dict(status="repaired", reason="Fixed the year.", edits=[1])}))
    replies.append((False, json.dumps({key: dict(verdict="repair", reason="Missing independent evidence.")})))
    first = auto_release.repair_pass(directory, panel, current, attempts, [batch], {}, lambda: None, original, 1)
    assert first.candidate.read_text() == claim
    replies.append((False, json.dumps({key + ":1": answer})))
    result, _ = auto_release.converge(pipeline, directory, panel, current, attempts, [batch], first, {}, {}, {})
    assert [r["backend"] for r in records[2:]] == ["codex", "claude", "claude"]
    assert result.coverage[key]["status"] == "citation-verified"


def test_later_freeze_keeps_finding_writers(tmp_path, panel):
    from release_review import next_round
    from review_history import sha
    parent = tmp_path / "release-review/v2"
    (parent / "inputs").mkdir(parents=True)
    manuscript = b"A repaired manuscript."
    (parent / "inputs/manuscript.md").write_bytes(manuscript)
    for row in panel["slots"].values():
        row["role"] = "journal"
    panel.update(version=2, hashes={"manuscript.md": sha(manuscript)}, manuscript_sha256=sha(manuscript),
                 repair_writers=["journal-2"], finding_writers={"v1/F1": ["journal-2"]})
    next_round(parent, panel, manuscript)
    following = json.loads((parent.parent / "v3/round.json").read_bytes())
    assert following["finding_writers"] == panel["finding_writers"]


def test_collateral_followup_cannot_change_reader_even_with_new_hash(tmp_path, panel):
    from review_collateral import verified_receipts
    from review_history import sha
    panel.update(version=2, repair_writers=["journal-2"], manuscript_sha256=sha(b"Candidate"))
    targets = b'{"reader":"journal-1"}'
    key = sha(targets)
    parent = tmp_path / "v1"
    folder = parent / ("collateral-" + key)
    folder.mkdir(parents=True)
    (folder / "targets.json").write_bytes(targets)
    (folder / "candidate.md").write_bytes(b"Candidate")
    result, followup = [json.dumps(dict(packet=panel["slots"][slot])).encode()
                        for slot in ("journal-1", "journal-2")]
    (folder / "result.json").write_bytes(result)
    extra = folder.with_name(folder.name + "-quote-followup")
    extra.mkdir()
    (extra / "result.json").write_bytes(followup)
    panel["collateral_check"] = dict(packet=key, manuscript_sha256=sha(b"Candidate"),
                                     result_sha256=sha(result), quote_followup_sha256=sha(followup))
    with pytest.raises(PipelineError, match="follow-up reader"):
        verified_receipts(tmp_path / "v2", panel)


def test_delta_qualification_needs_independence_from_both(panel):
    from review_revision import effective_delta
    panel["finding_writers"] = {"x": ["journal-2"]}
    actor = panel["slots"]["journal-2"]["engine"]
    other = panel["slots"]["journal-1"]["engine"]
    row = dict(id="x", resolved=True, qualification="Verbatim disclosure.", reason="Verified.")
    verdict, = effective_delta(panel, [row], actor, [row], other, {"x"})
    assert not verdict["resolved"] and not verdict["qualification"]


@pytest.mark.parametrize("slot,reader", [("journal-1", "codex"), ("journal-2", "claude")])
def test_forced_round_rechecks_previously_held_finding(batch_run, panel, slot, reader):
    import release_review
    from review_history import sha
    _, folder, records, replies, attempts = batch_run
    directory = folder.parent.with_name("v2")
    manuscript = "A passage."
    digest = sha(manuscript.encode())
    for path in (folder.parent, directory):
        (path / "inputs").mkdir(parents=True)
        (path / "inputs/manuscript.md").write_text(manuscript)
    for name, assignment in panel["slots"].items():
        assignment["role"] = name.split("-")[0]
    writers = {"x": ["journal-1", "journal-2"], "other": ["journal-1"]}
    panel.update(version=2, hashes={"manuscript.md": digest}, manuscript_sha256=digest,
                 finding_writers=writers, repair_holds=revisers.repair_holds(panel, writers))
    (directory / "round.json").write_text(json.dumps(panel))
    forced = dict(panel, reviser_slot=slot, forced_reviser=slot)
    assert auto_release.reconciliation_slot(forced) == slot
    batch = Batch(1, [dict(id="x", lines=[1])], {}, {}, manuscript, {})
    plan = dict(batches=[dict(batch=batch.label, ids=batch.ids)])
    (directory / "auto-repair-plan.json").write_text(json.dumps(plan))
    replies[:] = [replies[-1]]
    for ids in (["x"], ["abstract", "statement-invariance", "citation-attributions"]):
        replies.append((False, json.dumps({key: dict(verdict="verified", reason="Checked.") for key in ids})))
    candidate, path = auto_release.repair(directory, forced, {}, attempts, [batch], {}, lambda: None)
    assert [r["backend"] for r in records] == [panel["slots"][slot]["engine"]["backend"], reader, reader]
    receipt = json.loads(path.read_text())
    assert receipt["verified_repairs"] == ["x"] and "repair_holds" not in receipt
    release_review.next_round(directory, panel, candidate.read_bytes(), auto_verdict=path)
    frozen = json.loads((directory.with_name("v3") / "round.json").read_text())
    assert frozen["finding_writers"] == {"x": [slot], "other": ["journal-1"]}
    assert "repair_holds" not in frozen
    assert panel["finding_writers"] == writers and "x" in panel["repair_holds"]
    from review_revision import effective_delta
    positive = dict(id="x", resolved=True, reason="Confirmed.")
    actor = next(s["engine"] for s in frozen["slots"].values() if s["engine"]["backend"] == reader)
    assert list(effective_delta(frozen, [positive], actor)) == [positive]


def test_mixed_packet_keeps_check_and_quote_followup_for_eligible_sibling(batch_run, panel):
    _, folder, records, replies, attempts = batch_run
    panel.update(hashes={}, finding_writers={"x": ["journal-2"]})
    rows = [dict(id=k, lines=[1]) for k in ("x", "y")]
    batch = Batch(1, rows, {}, {}, "A passage.", {})
    answers = {k: dict(status="verify", edits=[], reason="Read the text.") for k in ("x", "y")}
    replies[:] = [(False, json.dumps(dict(edits=[], answers=answers))),
                  (False, json.dumps(dict(y=dict(verdict="verified")))),
                  (False, json.dumps(dict(y=dict(verdict="verified", reason="Confirmed."))))]
    final = ["abstract", "statement-invariance", "citation-attributions"]
    replies.append((False, json.dumps({key: dict(verdict="verified", reason="Checked.") for key in final})))
    (folder.parent / "inputs").mkdir()
    (folder.parent / "inputs/manuscript.md").write_text(batch.before)
    (folder.parent / "round.json").write_text(json.dumps(panel))
    plan = dict(batches=[dict(batch=batch.label, ids=batch.ids)])
    (folder.parent / "auto-repair-plan.json").write_text(json.dumps(plan))
    _, path = auto_release.repair(folder.parent, panel, {}, attempts, [batch], {}, lambda: None)
    receipt = json.loads(path.read_text())
    assert set(receipt["repair_holds"]) == {"x"} and receipt["verified_repairs"] == ["y"]
    assert set(receipt["coverage"]) == {"y"}
    revisers.verify_writers(folder.parent, panel, receipt)
    assert [r["backend"] for r in records] == ["claude", "codex", "codex", "codex"]
    assert records[2]["job"].endswith("-quote-followup")
    inputs = folder.parent / "auto-repair-inputs/001"
    assert json.loads((inputs / "repairs.json").read_text())["obligations"] == rows
    assert json.loads((inputs / "check/repairs.json").read_text())["obligations"] == rows[1:]
    assert set(json.loads((inputs / "answers.json").read_text())) == {"y"}


def test_configuration_errors_are_not_holds(panel):
    panel["slots"]["journal-2"] = panel["slots"]["journal-1"]
    with pytest.raises(PipelineError, match="different journal backends"):
        revisers.repair_holds(panel, {"x": ["journal-1", "journal-2"]})
    del panel["slots"]["journal-2"]
    del panel["slots"]["adversarial-2"]
    panel.update(forced_reviser="journal-1")
    with pytest.raises(PipelineError, match="independent"):
        checker(panel)


def test_citation_recovery_holds_joint_finding_and_splits_opposite_readers(batch_run, panel, monkeypatch):
    import repair_routing
    _, folder, _, _, attempts = batch_run
    directory = folder.parent
    (directory / "inputs").mkdir()
    candidate = directory / "inputs/manuscript.md"
    candidate.write_text("A reference.")
    writers = {"joint": list(revisers.JOURNALS), "left": ["journal-1"], "right": ["journal-2"]}
    rows = [dict(id="citation/" + key, lines=[1], related_findings=[key],
                 blocker="Check the author, title, venue and year") for key in writers]
    context = dict(by_obligation={row["id"]: [1] for row in rows}, citation_rows={
        1: dict(url="https://example.org/paper", line=1, key="Author, 2025", claim="Metadata")})
    batch = Batch(1, rows, {}, context, candidate.read_text(), {})
    current = dict(obligations=rows, blockers=[row["blocker"] for row in rows])
    first = auto_release.RepairPass(candidate, {}, dict.fromkeys(batch.ids, "Check edition."), {}, {}, {},
                                    finding_writers=writers)
    seen = {}
    pipeline = SimpleNamespace(run_dir=directory.parents[1], config=SimpleNamespace(
        settings=lambda role: SimpleNamespace(**panel["slots"]["journal-2"]["engine"])))
    def check(directory, state, attempts, config, group, stage, *args, writers):
        excluded = repair_routing.source_writers(group, writers)
        _, actor = repair_routing.citation_engine(config, state, excluded)
        request, = next(iter(group.values()))
        seen[request["obligation"]] = actor["backend"]
        outcomes = {request["id"]: dict(request=request, status="VERIFIED")}
        auto_release.stored(directory, stage + "/result.json", json.dumps(dict(packet=dict(engine=actor))))
        auto_release.stored(directory, stage + "/outcomes.json", json.dumps(outcomes))
        return outcomes

    monkeypatch.setattr(repair_routing, "source_check", check)
    monkeypatch.setattr(auto_release, "repair_budget", lambda *a, **kw: None)
    result, _ = auto_release.converge(pipeline, directory, panel, current, attempts, [batch], first, {}, {}, {})
    assert set(result.holds) == {"joint"}
    assert seen == {"citation/left": "codex", "citation/right": "claude"}
    assert set(result.coverage) == set(result.verified) == set(seen)


def test_layout_repair_hold_keeps_its_instruction_and_new_location(panel):
    from review_settling import carry_holds
    key = "layout/paragraph/example/1"
    panel.update(version=2, open_items=[f"{key}: Line 1: long paragraph"],
                 repair_holds=revisers.repair_holds(panel, {key: list(revisers.JOURNALS)}))
    disposition = carry_holds(dict(blockers=[]), panel, ["Text"], ["Header", "Text"])
    blocker, = disposition["blockers"]
    assert blocker.startswith(key + ": ") and "Line 2: long paragraph" in blocker
    assert disposition["status"] == "held"


def test_collateral_checks_bind_open_holds_without_granting_credit(batch_run, panel):
    import review_collateral
    from review_history import sha
    _, folder, records, replies, attempts = batch_run
    directory = folder.parent
    manuscript = "A passage."
    digest = sha(manuscript.encode())
    inputs = directory / "inputs"
    inputs.mkdir()
    (inputs / "manuscript.md").write_text(manuscript)
    (directory / "ADJUDICATION.md").write_text("Review the passage.")
    writers = {"x": list(revisers.JOURNALS), "y": ["journal-1"]}
    panel.update(manuscript_sha256=digest, hashes={"manuscript.md": digest}, credits_heading="Credits",
                 review_workflow={"features": ["collateral-check"]}, repair_writers=list(revisers.JOURNALS),
                 finding_writers=writers, repair_holds=revisers.repair_holds(panel, writers))
    (directory / "round.json").write_text(json.dumps(panel))
    verdict = dict(id="collateral", status="supported", reason="No collateral change.", anchor=manuscript)
    replies[:] = [(False, json.dumps([verdict]))] * 2
    pin = review_collateral.check_candidate(directory, panel, inputs, panel["hashes"], attempts, False)
    frozen = dict(panel, version=2, collateral_check=pin)
    assert [r["backend"] for r in records] == ["codex", "claude"]
    assert len(review_collateral.verified_receipts(directory.with_name("v2"), frozen)) == 6
    assert set(frozen["repair_holds"]) == {"x"}


def test_paused_initial_stop_binds_revised_diagnostic_to_retry(batch_run):
    from run_pipeline import RunPaused

    collect, folder, records, _, attempts = batch_run
    original = attempts.admit

    def pause_retry(jobs):
        if jobs[0].retry:
            raise RunPaused("Paused before retry")
        return original(jobs)

    attempts.admit = pause_retry
    with pytest.raises(RunPaused):
        collect()
    (folder / "validation-1.json").write_text(json.dumps({"message": "Safety classifier stopped the repair reply."}))
    attempts.admit = original
    assert collect() == collect()
    assert [r["backend"] for r in records] == ["claude", "claude", "codex"]
    assert "Invalid JSON" in (folder / "TASK-retry.md").read_text()
