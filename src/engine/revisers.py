"""Select only frozen journal assignments and preserve the writer of a started packet."""

import re

from run_pipeline import PipelineError, input_hash, read_record

JOURNALS = ("journal-1", "journal-2")


def assigned(slots, slot):
    if slot not in JOURNALS or slot not in slots:
        raise PipelineError(f"Reviser slot {slot} is not assigned in this round")
    return slot


def selected(state, override=None):
    if override is not None:
        return assigned(state["slots"], override)
    return state.get("reviser_slot", "journal-2")


def alternate(state, original):
    other = assigned(state["slots"], next(slot for slot in JOURNALS if slot != original))
    left, right = (state["slots"][slot]["engine"] for slot in (original, other))
    if any(left[key] == right[key] for key in ("backend", "family")):
        raise PipelineError("Classifier recovery requires a different journal family and backend")
    return other


def original_writer(folder, state):
    default = selected(state)
    if not state.get("forced_reviser"):
        return default
    # Changing the operator preference cannot reattribute a started packet.
    manifests = [p for p in folder.glob("reply-*.json") if p.stem[6:].isdigit()]
    if not manifests:
        return default
    engine = read_record(min(manifests, key=lambda p: int(p.stem[6:])))["packet"]["engine"]
    for slot in (default, *JOURNALS):
        if state["slots"].get(slot, {}).get("engine") == engine:
            return slot
    raise PipelineError(f"Unassigned repair writer for {folder.name}")


def substitution_active(folder):
    # A pending route may be superseded by a valid primary answer on replay.
    return (folder / "substitution.json").is_file() and (
        not (folder / "result.json").is_file() or "substitution" in read_record(folder / "result.json"))


def batch_writer(directory, state, label):
    folder = directory / f"auto-repair-batch-{label}"
    original = original_writer(folder, state)
    if substitution_active(folder):
        return alternate(state, original)
    return original


def independent(left, right):
    # Older history events identified only the backend.
    return (left["backend"] != right["backend"] and
            left.get("family", left["backend"]) != right.get("family", right["backend"]))


def finding_ids(row):
    return row.get("related_findings") or [row.get("finding_id", row["id"])]


def writers_for(state, key):
    writers = state.get("finding_writers", {}).get(key) or state.get("repair_writers", [])
    if state.get("revision_outcome_sha256") and selected(state) in state.get("slots", {}):
        return set(writers) | {selected(state)}
    return writers


def can_check(state, actor, writers):
    return all(independent(actor, state["slots"][slot]["engine"]) for slot in writers)


def contributors(mapping, rows):
    return {slot for row in rows for key in finding_ids(row) for slot in mapping.get(key, ())}


def start_mapping(state, batches):
    # A new round can take responsibility for a held repair. Only reset
    # findings actually reassigned here, never between passes of one round.
    assigned_ids = {key for rows in batches.values() for row in rows for key in finding_ids(row)}
    renewed = assigned_ids.intersection(state.get("repair_holds", {}))
    return {key: slots for key, slots in state.get("finding_writers", {}).items() if key not in renewed}


def repair_holds(state, mapping):
    from review_collateral import checker
    held = {}
    for key, authors in mapping.items():
        if len(authors) > 1 and checker(state, authors, allow_hold=True) is None:
            names = ", ".join(f"{slot} ({state['slots'][slot]['engine']['backend']})" for slot in authors)
            held[key] = f"No independent reader for repair writers {names}"
    return held


def checkable(rows, held):
    """Keep eligible aliases even if another finding in the packet is held."""
    for row in rows:
        ids = finding_ids(row)
        remaining = [key for key in ids if key not in held]
        if remaining:
            yield row if remaining == ids else dict(row, related_findings=remaining)


def credit_key(row, held):
    # The representative of a grouped obligation may itself be held.
    if row["id"] in held:
        return next((key for key in finding_ids(row) if key not in held), row["id"])
    return row["id"]


def check_packet(packet, rows, held):
    return dict(packet, obligations=rows,
                findings={key: item for key, item in packet["findings"].items() if key not in held})


def attribute_pass(directory, previous, batches, writers, report, reconciler):
    """A later replacement can retain any earlier contribution to the finding."""
    mapping = {key: set(slots) for key, slots in previous.items()}
    merged = {key for conflict in report.get("conflicts", []) if "receipt" in conflict
              for key in conflict["obligations"]}
    shared = {}
    for patch in report.get("mechanical", []):
        if patch["method"] == "adjacent":
            continue
        actors = {writers[edit["batch"].removesuffix("-followup")] for edit in patch["edits"]}
        if len(actors) > 1:
            for edit in patch["edits"]:
                stage = "auto-repair-batch-" + edit["batch"]
                answers = read_record(directory / stage / "result.json")["result"]["answers"]
                for key, answer in answers.items():
                    if isinstance(answer, dict) and isinstance(answer.get("edits"), list) and edit["edit"] in answer["edits"]:
                        shared.setdefault(key, set()).update(actors)
    for label, rows in batches.items():
        for row in rows:
            for key in finding_ids(row):
                authors = mapping.setdefault(key, set())
                authors.add(writers[label])
                authors.update(shared.get(row["id"], ()))
                if row["id"] in merged:
                    authors.add(reconciler)
    return {key: sorted(slots) for key, slots in mapping.items()}


def include_guard(mapping, writer):
    # Guard edits address passages, without a finding-level assignment.
    return {key: sorted(set(slots) | {writer}) for key, slots in mapping.items()}


def verify_writers(directory, state, receipt):
    """Rebuild authorship from the planned passes and dispatch-bound repair inputs."""
    from review_collateral import checker

    generation = "-repin" if receipt.get("source_pack_sha256") else ""
    stages = receipt.get("receipts", {})
    coverage = receipt.get("coverage", {})
    authors = receipt.get("repair_writers")
    writers = receipt.get("batch_writers", {})
    slots = state["slots"]
    passes = {}
    planned = {}
    sources = {("", 1)}
    for prefix in ("auto-repair-plan", "auto-repair-coverage"):
        for path in directory.glob(prefix + "-r*.json"):
            match = re.fullmatch(r"-r([2-9]|[1-9]\d+)(-repin)?", path.stem.removeprefix(prefix))
            if match and (match[2] or "") == generation:
                sources.add((match[0], int(match[1])))
    for suffix, _ in sorted(sources, key=lambda item: item[1]):
        plan = read_record(directory / f"auto-repair-plan{suffix}.json")
        coverage_path = directory / f"auto-repair-coverage{suffix}.json"
        actual = read_record(coverage_path)
        labels = {row["batch"]: row["ids"] for row in plan.get("batches", [])}
        if suffix and not coverage_path.is_file() and not any(
                (directory / f"auto-repair-batch-{label}/result.json").is_file() for label in labels):
            continue
        if not plan:
            for key, row in actual.items():
                labels.setdefault(row["batch"], []).append(key)
        if labels:
            passes[suffix] = labels, actual
            planned.update(labels)
    covered = {row["batch"] for row in coverage.values() if "batch" in row}
    if not (planned or covered or authors or writers or receipt.get("finding_writers") or receipt.get("repair_holds")
            or any(directory.glob("auto-repair-batch-*/substitution.json"))
            or any(name.startswith(("auto-repair-batch-", "auto-verify-batch-")) for name in stages)):
        if receipt.get("verified_repairs") and not coverage:
            raise PipelineError("Missing repair writer coverage")
        return
    if (not authors or not isinstance(writers, dict) or writers.keys() != planned.keys() or not covered <= writers.keys()):
        raise PipelineError("Incomplete repair writer or batch coverage")

    def verify(stage, slot):
        path = directory / stage / "result.json"
        record = read_record(path)
        if (stage not in stages or record.get("packet", {}).get("engine") != slots[slot]["engine"]
                or input_hash(path, stage) != stages[stage]):
            raise PipelineError(f"Wrong or missing repair actor for {stage}")
        followup = stage + "-quote-followup"
        if followup in stages or (directory / followup / "result.json").is_file():
            correction = verify(followup, slot)
            failures = directory / stage / "quote-failures.json"
            if correction["packet"].get("inputs") != record["packet"]["inputs"] | {
                    failures.name: input_hash(failures, "verification quote failures")}:
                raise PipelineError("Unbound verification quote follow-up")
        return record

    mapping = None
    expected = set(writers.values())
    latest = {}
    verdicts = {}
    reconciliations = set()
    obligations = {}
    for suffix, (labels, actual) in passes.items():
        batches = {}
        for label, ids in labels.items():
            slot = assigned(slots, writers[label])
            stage = f"auto-repair-batch-{label}"
            record = verify(stage, slot)
            path = directory / "auto-repair-inputs" / label / "repairs.json"
            rows = read_record(path).get("obligations", [])
            if ([row["id"] for row in rows] != ids or
                    record["packet"].get("inputs", {}).get("repairs.json") != input_hash(path, stage)):
                raise PipelineError(f"Changed repair obligations for {label}")
            batches[label] = rows
            latest.update(dict.fromkeys(ids, label))
            obligations.update({row["id"]: row for row in rows})
            if (directory / (stage + "-followup") / "result.json").is_file():
                verify(stage + "-followup", slot)
        report = read_record(directory / f"merge-reconciliation{suffix}.json")
        reconciler = None
        for conflict in report.get("conflicts", []):
            if "receipt" in conflict:
                stage = conflict["stage"]
                engine = read_record(directory / stage / "result.json").get("packet", {}).get("engine")
                slot = next((s for s in JOURNALS if s in slots and slots[s]["engine"] == engine), None)
                if reconciler and slot != reconciler:
                    raise PipelineError("Changed reconciliation writer")
                reconciler = assigned(slots, slot)
                expected.add(reconciler)
                reconciliations.add(stage)
                reply = verify(stage, reconciler)
                if (stages[stage] != conflict["receipt"] or
                        set(reply["result"]["answers"]) != set(conflict["obligations"])):
                    raise PipelineError("Changed reconciliation coverage")
        if mapping is None:
            mapping = start_mapping(state, batches)
        mapping = attribute_pass(directory, mapping, batches, writers, report, reconciler)
        held = repair_holds(state, mapping)
        checked = {}
        for label, rows in batches.items():
            eligible = list(checkable(rows, held))
            if not eligible:
                continue
            stage = f"auto-verify-batch-{label}"
            reply = verify(stage, checker(state, contributors(mapping, eligible)))
            path = directory / "auto-repair-inputs" / label / "repairs.json"
            if eligible != rows:
                packet = check_packet(read_record(path), eligible, held)
                path = path.parent / "check/repairs.json"
                if read_record(path) != packet:
                    raise PipelineError("Changed independent check scope")
            if reply["packet"]["inputs"].get("repairs.json") != input_hash(path, stage):
                raise PipelineError("Unbound independent repair check")
            followup = stage + "-quote-followup"
            corrections = (read_record(directory / followup / "result.json")["result"]
                           if followup in stages else {})
            rejected = read_record(directory / stage / "quote-failures.json")
            for row in eligible:
                key = row["id"]
                checked[credit_key(row, held)] = label
                verdicts[key] = (corrections if key in rejected else reply["result"]).get(key)
        if {key: row["batch"] for key, row in actual.items()} != checked:
            raise PipelineError("Repair plan differs from pass coverage")
    if mapping is None:
        mapping = start_mapping(state, {})
    if reconciliations != {stage for stage in stages if stage.startswith("auto-reconcile-")}:
        raise PipelineError("Changed reconciliation writers")
    guard = "auto-merged-guards" + generation
    if guard in stages or (directory / guard / "result.json").is_file():
        engine = read_record(directory / guard / "result.json").get("packet", {}).get("engine")
        slot = next((s for s in authors if s in slots and slots[s]["engine"] == engine), None)
        expected.add(assigned(slots, slot))
        verify(guard, slot)
        mapping = include_guard(mapping, slot)
    if (set(authors) != (expected or {selected(state)}) or len(authors) != len(set(authors))
            or receipt.get("finding_writers") != mapping):
        raise PipelineError("Incorrect repair or finding writers")
    held = repair_holds(state, mapping)
    results = receipt.get("result", {})
    credited = set(receipt.get("verified_repairs", ()))
    if (receipt.get("repair_holds", {}) != held or held.keys() & (
            credited | results.keys() | coverage.keys() | receipt.get("pinned_citation_closures", {}).keys())):
        raise PipelineError("Incorrect repair writer holds or claimed resolution")
    checked = set()
    allowed = set()
    for key, row in obligations.items():
        eligible = set(finding_ids(row)) - held.keys()
        if not eligible:
            if key in coverage or key in results:
                raise PipelineError("Held repair cannot claim coverage")
            continue
        allowed.update(eligible)
        claim = credit_key(row, held)
        if claim not in coverage or claim not in results or not eligible <= credited:
            raise PipelineError("Incomplete repair writer or batch coverage")
        evidence = coverage[claim]
        if "batch" in evidence:
            if evidence["batch"] != latest[key]:
                raise PipelineError("Changed batch coverage")
            verdict = verdicts.get(key)
            if (not isinstance(verdict, dict) or verdict.get("verdict") != "verified"
                    or evidence.get("verdict") != "verified"):
                raise PipelineError(f"Missing independent repair verdict for {key}")
            checked.add(claim)
        elif evidence.get("status") not in {
                "template-owned", "preference", "pinned-citation-closed", "citation-verified", "qualified"}:
            raise PipelineError("Missing batch coverage")
    if checked != {key for key, row in coverage.items() if "batch" in row}:
        raise PipelineError("Changed batch coverage")
    # Template and citation routes can bypass the writer in the first plan.
    omitted = set(read_record(directory / "auto-repair-plan.json").get("omitted", ())) & coverage.keys()
    if omitted:
        allowed.update(omitted)
        for issue in read_record(directory / "disposition.json").get("issues", {}).values():
            if omitted.intersection(issue["ids"]):
                allowed.update(issue["ids"])
    if credited - allowed or receipt.get("pinned_citation_closures", {}).keys() - credited:
        raise PipelineError("Unbound repair writer coverage")
    refined = ""
    if final_writer := receipt.get("final_repair_writer"):
        if final_writer not in authors:
            raise PipelineError("The final-check repair has a different writer")
        verify("auto-final-repair" + generation, final_writer)
        refined = "-refined"
    for n, writer in enumerate(authors):
        stage = "auto-verify-final" + generation + refined + ("-additional" if n else "")
        reply = verify(stage, checker(state, writer))
        if reply["packet"]["inputs"].get("candidate.md") != receipt["packet"]["inputs"]["candidate.md"]:
            raise PipelineError("Unbound merged repair check")
