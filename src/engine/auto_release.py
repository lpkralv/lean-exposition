"""Unattended policy-7 driver. Provider work uses the ordinary dispatch ledger."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import re
import shlex

from itertools import count as integers_from
from packet_prompt import JSON_OBJECT
import auto_gate
import review_layout
import review_settling as settling
import repair_batches
import revisers
import repair_merge
import repair_evidence
import repair_routing
import quote_followup
import reply_policy
from text_match import AnchorResolver, same_passage
from attempts import Attempts
from layout_stage import finish_review, LayoutFindings
from manuscript_layout import placement, candidate_findings
import owner_decisions as owner
from release_review import panel, ReaderValidationError
from review_collateral import checker
from review_history import contained, encoded, publish, sha
from review_paper import SourcePaper
from review_parking import evidence_root
from review_revision import ClassifierPair, ValidationFailure, checked_disposition, editorial, evidence as evidence_files, review, review_attempts
from run_pipeline import (CONCORDANCE, FORMAL_GATE_FINDING, LAYOUT_GATE_FINDING, ROUTE_FINDING, FamilyBudgetPaused, PipelineError, RunPaused, gate_assessment, input_hash,
                          optional_material_counts, optional_material_summary, read_record, route_gate_findings)

ABSTRACT = ("Compare the abstract's hypotheses, quantifiers, normalizations (including the object "
            "in D(1)=1), constants and conclusions against the body and the frozen sources. "
            "Flag a dropped normalization or change of domain. Check every assertion.")


def require(ok, message):
    if not ok:
        raise PipelineError(message)


class RepairStalled(RunPaused):
    def __init__(self, message, result):
        super().__init__("Convergence stopped. " + message)
        self.open_findings = (result.holds or {}) | result.unresolved


def stored(directory, name, text):
    path = directory / name
    publish(directory, path, text.encode())
    return path


def verdicts(directory, state, attempts, files, ids, stage, instruction, *, math_ids=None, qualification=None, check_budget=None):
    if math_ids is None:
        math_ids = {key for key in ids if not key.startswith("evidence/")
                    and not key.rsplit("/", 1)[-1].startswith((FORMAL_GATE_FINDING, LAYOUT_GATE_FINDING))} - {
            "abstract", "statement-invariance", "citation-attributions"}
    prompt = (instruction + " For each verified mathematical finding include lean={file,quote} "
              "and, when a source paper is supplied, source={file,quote}. Quote the exact supporting "
              "passages from the staged evidence.\nReturn a JSON object keyed by each exact ID below. Each value has "
              "verdict (verified, repair, or MATH-ERROR) and reason citing specific source evidence. "
              "Reserve MATH-ERROR for a gap in the root statement or proof.\n" + json.dumps(sorted(ids)))
    def inspect(rows, expected):
        require(isinstance(rows, dict) and (rows.keys() & set(expected)), "Missing independent verdict object for this task")
        accepted, rejected = {}, {}
        expected = set(expected)
        for key in dict.fromkeys([*rows, *sorted(expected)]):
            if key not in expected:
                continue
            row = rows.get(key)
            if (not isinstance(row, dict) or row.get("verdict") not in ("verified", "repair", "MATH-ERROR")
                    or not isinstance(row.get("reason"), str) or not row["reason"].strip()):
                rejected[key] = f"Missing or invalid verdict for {key}"
                continue
            if row["verdict"] == "verified":
                if qualification is not None and (problem := qualification(key, row)):
                    rejected[key] = problem
                    continue
                if key in math_ids:
                    for field in ("lean", "source"):
                        if field == "source" and "evidence/source-paper.txt" not in files:
                            continue
                        cite = row.get(field)
                        name, quote = (cite.get("file"), cite.get("quote")) if isinstance(cite, dict) else (None, None)
                        valid_file = isinstance(name, str) and name in files and (
                            name.endswith(".lean") if field == "lean" else name == "evidence/source-paper.txt")
                        matcher = AnchorResolver(files[name].read_text() if valid_file else "")
                        if not isinstance(quote, str) or len(quote.strip()) < 8 or not matcher.matches(quote):
                            rejected[key] = matcher.diagnostic(key, quote, label=f"{field} citation in {name!r}")
                            break
                    if key in rejected:
                        continue
            accepted[key] = row
        return accepted, rejected

    reader = checker(state, state.get("checking_writer"))
    rows = editorial(directory, state, attempts, stage, reader, prompt, files,
                     lambda result: inspect(result, ids), (), reply=JSON_OBJECT)
    accepted, rejected = inspect(rows, ids)

    def followup(path, pending):
        def validate(result):
            inspect(result, pending)

        result = editorial(directory, state, attempts, stage + "-quote-followup", reader,
                         "Correct only the verdicts listed in quote-failures.json. It identifies the submitted "
                         "quote and the nearest span in the frozen evidence. Return the same verdict object "
                         "format for only these IDs. Use repair if the evidence cannot support the finding.\n"
                         + json.dumps(pending),
                         files | {path.name: path}, validate, (), reply=JSON_OBJECT, allow_retry=False,
                         citation_commentary=True)

        corrected, remaining = inspect(result, pending)
        for key, reason in remaining.items():
            reply_policy.decide(reply_policy.run_for(attempts), stage, "item", key, reason, exhausted=True)
        return corrected

    checked = quote_followup.resolve(directory, stage, accepted, rejected, followup, check_budget=check_budget,
                                     attempts=attempts)
    return {key: checked.get(key, dict(verdict="repair", reason=rejected.get(key)))
            for key in dict.fromkeys([*rows, *sorted(set(ids) - rows.keys())]) if key in ids}


def layout_candidate(pipeline, directory, state, brief, supplied=None):
    from layout_stage import LayoutFindings, verify_candidate, write_candidate
    from review_layout import waivers
    original = settling.source(directory)
    waived = waivers(directory, include_current=True)
    for attempt in (1, 2):
        path = directory / f"auto-layout-{attempt}.tex"
        if supplied is not None:
            data = supplied
        elif path.is_file():
            data = path.read_text()
        else:
            from release_review import frozen_concordance
            side = frozen_concordance(directory, state)
            data = write_candidate(pipeline, brief, original, concordance=side.read_bytes() if side else None)
        path = stored(directory, path.name, data)
        try:
            verify_candidate(original, data, state["layout_limits"], state.get("front_matter"),
                             run=pipeline.run_dir, waived=waived, legacy_concordance="concordance" not in state)
            stage = "layout-abstract-" + input_hash(path, "layout verification")[:16]
            checks = verdicts(directory, state, review_attempts(pipeline),
                              evidence_files(directory, state) | {"layout.tex": path}, {"abstract"}, stage,
                              "Check the typeset layout.tex abstract against its body AND manuscript.md. " + ABSTRACT)
            problems = failures(checks)
            require(not problems, json.dumps(problems))
            return data, directory / stage / "result.json"
        except LayoutFindings as error:
            if not getattr(pipeline, "continue_editorial", False) or not reply_policy.decide(
                    pipeline.run_dir, "layout", "structural", "typeset passages", str(error),
                    calls=1, exhausted=supplied is not None or attempt == 2):
                raise
            brief += "\nThe first layout failed verification. Repair the following discrepancy:\n" + str(error)
        except PipelineError as error:
            if isinstance(error, (RunPaused, ValidationFailure)) or "MATH-ERROR" in str(error):
                raise
            if not reply_policy.decide(pipeline.run_dir, "layout", "structural", "reply", str(error),
                                       calls=1, exhausted=supplied is not None or attempt == 2):
                raise
            brief += "\nThe first layout failed verification. Repair the following discrepancy:\n" + str(error)


def failures(rows):
    for key, row in rows.items():
        if row["verdict"] == "MATH-ERROR":
            raise PipelineError(f"MATH-ERROR at {key}. {row['reason']}")
    return {key: row["reason"] for key, row in rows.items() if row["verdict"] != "verified"}


def close_gate(p, gate, pdf):
    require(gate.get("status") != "math-error", "MATH-ERROR. The draft readers found a gap in the root proof.")
    source = p.fixed_assembly(gate) or p.assembly("gate")
    directory = contained(p.run_dir, p.run_dir / "auto" / "gate")
    directory.mkdir(parents=True, exist_ok=True)
    number = gate["round"]
    reports = {}
    side = p.manuscript_concordance(source, "auto gate") if p.uses_side_concordance() else None
    for folder, reader in p.config.job_folders("gate", number):
        manifest = read_record(folder / "step-manifest.json")
        require(manifest.get("execution", {}).get("status") == "ok" and
                manifest.get("inputs", {}).get(source.name) == input_hash(source, "auto gate"),
                "Gate reader did not complete on this draft")
        require((folder / source.name).read_bytes() == source.read_bytes(), "Gate draft differs from reader input")
        if side:
            require(manifest["inputs"].get(CONCORDANCE) == input_hash(side, "auto gate"),
                    "Gate concordance differs from reader input")
        reports[f"r{number}", reader] = (folder / "report.md").read_text()
    panel_reports = p.gate_assessments(number)
    deferred = set(gate.get("editorial_findings", ()))
    if deferred:
        panel_reports = {slot: dict(assessment, open_findings={key: severity
                         for key, severity in assessment["open_findings"].items() if key not in deferred})
                         for slot, assessment in panel_reports.items()}
    from run_pipeline import required_exposition_findings
    if required_exposition := required_exposition_findings(panel_reports):
        p.record_required_exposition(required_exposition)
    optional_findings = set()
    for assessment in panel_reports.values():
        for key, severity in assessment["open_findings"].items():
            if key.endswith("/OptionalMaterial") and severity == "BLOCKING":
                optional_findings.add(key)
            elif not auto_gate.needs_gate_repair(key, severity):
                continue
            round_name, origin, _ = key.split("/")
            if (round_name, origin) not in reports:
                folder = next(folder for folder, reader in p.config.job_folders("gate", int(round_name[1:]))
                              if reader == origin)
                reports[round_name, origin] = (folder / "report.md").read_text()
    items = auto_gate.obligations(panel_reports, reports)
    state = dict(version=0, slots=panel(p.config), review_policy=7)
    author = "journal-1" if p.plan.get("profile") == "mixed" else "journal-2"
    state["reviser_slot"] = author = getattr(p, "reviser_slot", None) or author
    data = source.read_text()
    files = {"original.md": source}
    if any(key.rsplit("/", 1)[-1].startswith(ROUTE_FINDING) for key in items):
        folder, _ = p.config.job_folders("gate", number)[0]
        route_path = folder / "route.json"
        require(read_record(folder / "step-manifest.json")["inputs"].get("route.json")
                == input_hash(route_path, "auto gate"), "Gate route differs from reader input")
        files["route.json"] = route_path
    if side:
        files[CONCORDANCE] = side
    manifest = read_record(p.manifest)
    for path in p.config.project.rglob("*.lean"):
        if path.name == "lakefile.lean":
            continue
        name = path.relative_to(p.config.project)
        require(manifest["inputs"].get(str(p.config.archive / name)) == input_hash(path, "gate verification"),
                f"Lean evidence changed: {name}")
        files["lean/" + str(name)] = path
    if pdf:
        p.check_blind_path("source paper", pdf)
        packet = directory / "source"
        (packet / "evidence").mkdir(parents=True, exist_ok=True)
        frozen = SourcePaper.load(pdf)
        # SourcePaper.freeze creates read-only files. Compare an existing packet before reusing it.
        from tempfile import TemporaryDirectory
        with TemporaryDirectory(dir=directory) as temp:
            tmp = Path(temp)
            (tmp / "evidence").mkdir()
            hashes = {}
            frozen.freeze(tmp, hashes)
            for key in hashes:
                publish(directory, packet / key, (tmp / key).read_bytes(), immutable=True)
                files[key] = packet / key
    attempts = review_attempts(p)
    final = verified_patches = {}
    if items:
        items_path = stored(directory, "findings.json", json.dumps(items, ensure_ascii=False, indent=2))
        files["findings.json"] = items_path
        matcher = AnchorResolver(data)
        patches, rejected = {}, {}
        for key, item in items.items():
            try:
                auto_gate.apply_prescriptions(data, patches | {key: item})
            except PipelineError as error:
                rejected[key] = str(error)
            else:
                patches[key] = item

        def select(base, edits, expected, anchor, *, existing=None):
            require(isinstance(edits, dict) and edits.keys() & set(expected), "Missing gate patch object for this task")
            kept = {}
            for key in expected:
                edit = edits.get(key)
                try:
                    require(isinstance(edit, dict) and all(isinstance(edit.get(k), str) for k in ("old", "new")),
                            f"Missing or invalid gate patch {key}")
                    require(anchor(key, edit["old"]), f"Gate patch escaped its original passage: {key}")
                    auto_gate.apply_prescriptions(base, (existing or {}) | kept | {key: edit})
                except PipelineError as error:
                    reply_policy.decide(reply_policy.run_for(attempts), "gate", "item", key, str(error))
                else:
                    kept[key] = edit
            return kept

        def followup(path, ids):
            def anchored(key, old):
                original = items[key]["old"]
                return matcher.unique(original) is None or same_passage(old, original)

            def validate(edits):
                return select(data, edits, ids, anchored, existing=patches)

            edits = editorial(directory, state, attempts, "gate-patches", author,
                              "Apply the prescribed corrections for the IDs in quote-failures.json. "
                              "Return one object keyed by finding ID with old and new passages.",
                              files | {path.name: path}, validate, (), reply=JSON_OBJECT, allow_retry=False)
            return validate(edits)

        (directory / "gate-prescriptions").mkdir(exist_ok=True)
        patches = quote_followup.resolve(directory, "gate-prescriptions", patches, rejected, followup, attempts=attempts)
        candidate = auto_gate.apply_prescriptions(data, patches)
        files["repaired.md"] = stored(directory, "repaired.md", candidate)
        require(patches.keys() == items.keys(), "Gate corrections remain unresolved: " + ", ".join(sorted(items.keys() - patches.keys())))
        print(f"Applied {len(items)} gate corrections. Independent verification precedes the cut and release review.", flush=True)
        rows = verdicts(directory, state, attempts, files, items, "gate-verify",
                        "Check only the listed corrections and any new mathematical slips in the changed sentences. "
                        "Compare both versions against Lean and the source paper when supplied.")
        final = rows
        verified_patches = patches
        problems = failures(rows)
        if problems and reply_policy.decide(reply_policy.run_for(attempts), "gate-refine", "item",
                                            ", ".join(sorted(problems)), "Correct independently identified gate defects",
                                            calls=1):
            prompt = ("The independent reader found the following defects in the patched sentences. "
                      "Return a JSON object keyed by each failed ID with old (exact text in repaired.md) "
                      "and new. Follow the prescribed corrections and edit only the changed sentences.\n"
                      + json.dumps(problems))
            def refine(edits):
                return select(candidate, edits, problems,
                              lambda key, old: AnchorResolver(patches[key]["new"]).unique(old) is not None)
            edits = editorial(directory, state, attempts, "gate-refine", author, prompt, files, refine, (), reply=JSON_OBJECT)
            edits = refine(edits)
            candidate = auto_gate.apply_prescriptions(candidate, edits)
            verified_patches = {key: (dict(new=edits[key]["new"]) if key in edits else patch)
                                for key, patch in patches.items()}
            files["final.md"] = stored(directory, "final.md", candidate)
            stage = "gate-verify-final"
            final = verdicts(directory, state, attempts, files, items, stage,
                             "Verify final.md against each original finding and check changed sentences.")
            require(not failures(final), "The two approved terminal gate passes have been used.")
            p.gate_verifier_stage = stage
        data = candidate
    optional, total = optional_material_counts(data, protect_examples=True)
    if "route.json" in files:
        require(not any(route_gate_findings(data, read_record(files["route.json"]))),
                "Unsupported route claims remain after gate repair. Correct the findings and rerun the gate.")
    p.optional_cut_qualification = None
    p.reader_optional_findings = False
    for key in optional_findings:
        round_name, reader, _ = key.split("/")
        evidence = defaultdict(list)
        gate_assessment(reports[round_name, reader], round_number=int(round_name[1:]), model=reader,
                        finding_evidence=evidence)
        if evidence[key] and not any(line.startswith("Runner word count (referee verdict ") for line in evidence[key]):
            p.reader_optional_findings = True
            break
    if optional * 100 > 15 * total or p.reader_optional_findings:
        note = "Layout qualification. "
        if total:
            note += optional_material_summary(optional, total) + " "
        if p.reader_optional_findings:
            note += "A gate reader identified additional optional material. "
        note += "The gate's optional-material target remains open. The reviewed text is retained.\n"
        p.optional_cut_qualification = stored(directory, "optional-layout.txt", note)
    if items:
        p.verified_gate_findings = set(items)
    from front_matter import citation_text
    layout_text = citation_text(data, p.config.front_matter)
    if not getattr(p, "continue_editorial", False) and (finding := next((row for row in candidate_findings(layout_text, p.draft_layout_limits())
                        if row.check != "first-dagger" or not getattr(p, "citefinal_editor_note", None)), None)):
        raise PipelineError(f"A layout finding remains after the draft gate at line {finding.line}: "
                            f"{finding.message} Repair the prose and rerun the gate.")
    if not getattr(p, "continue_editorial", False) and (line := next(review_layout.freehand_lines(layout_text, ()), None)):
        raise PipelineError(f"A layout finding remains after the draft gate at line {line}: "
                            "Use the generated citation note for citation check results.")
    output = stored(directory, source.name, data)
    if side:
        publish(directory, output.with_name(CONCORDANCE), side.read_bytes())
    return output


def statement_changes(before, after, findings, *, run=None):
    from manuscript_layout import markup, formulas
    from statement_invariance import compare, markdown_statements, mask_spans
    differences = []
    for change in compare(before, after):
        if not change.category.startswith("statement "):
            continue
        if change.cosmetic:
            reply_policy.decide(run, "repair", "cosmetic", change.category, "Review the terminal period in the statement")
        else:
            differences.append(change)
    if not differences:
        return []
    visible = markup(before)
    spans = list(formulas(visible))
    statements = dict((name, body) for name, _, body in markdown_statements(before, mask_spans(visible, spans), spans))
    for change in differences:
        name = change.category.removeprefix("statement ")
        body = statements.get(name, "")
        matcher = AnchorResolver(body)
        authorized = any(matcher.matches(r.get("quote"))
                         or name in (r.get("edit", "") + " " + r.get("claim", "")).lower()
                         for r in findings.values() if r.get("decision") in ("accept", "partly"))
        require(authorized, f"Revision changes {name} outside the accepted repairs")
    return [vars(change) for change in differences]


def reconciliation_slot(state):
    if state.get("forced_reviser"):
        return revisers.selected(state)
    slots = state["slots"]
    preferred = state.get("reviser_slot", "journal-2")
    for slot in dict.fromkeys([preferred, "journal-1", *slots]):
        if slot in slots and slots[slot]["engine"]["backend"] == "claude":
            return slot
    raise PipelineError("Repair reconciliation requires a configured Claude repair model")


def repair_budget(p, directory, state, attempts, batches, obligation_count, *,
                  round_number=1, fetch_stages=(), omitted=(), exhausted=False, repin_digest=None, citation_writers=None):
    from citation_inventory import edition_calls

    slots = state["slots"]
    default = revisers.selected(state)
    independent = slots[checker(state)]["engine"]["family"]
    used = len(attempts.all_records())
    completed = {path.parent.name for path in directory.glob("*/result.json")}
    generation = "-repin" if repin_digest else ""
    final_stage = f"auto-verify-final{generation}"
    authors = {batch.label: revisers.batch_writer(directory, state, batch.label) for batch in batches}
    readers = {label: checker(dict(state, reviser_slot=slot)) for label, slot in authors.items()}
    suffix = "" if round_number == 1 else f"-r{round_number}{generation}"
    holds = read_record(directory / f"auto-repair-holds{suffix}.json")
    skipped = {batch.label for batch in batches
               if holds and not any(revisers.checkable(batch.obligations, holds))}
    pending = Counter()
    for label, author in authors.items():
        stage = f"auto-repair-batch-{label}"
        if stage not in completed:
            pending["repair batches", author] += 1
        if (f"{stage}-followup" not in completed
                and read_record(directory / stage / "anchor-resolution.json").get("deferred")):
            pending["repair follow-ups", author] += 1
        if label not in skipped and f"auto-verify-batch-{label}" not in completed:
            pending["independent batch checks", readers[label]] += 1
    reconciliation = read_record(directory / f"merge-reconciliation{suffix}.json")
    pending_reconciliations = sum(row["stage"] not in completed for row in reconciliation.get("conflicts", []))
    from citation_sources import load as source_pack, repair_pack_digest
    digest = repin_digest or repair_pack_digest(directory, state)
    pack = source_pack(directory.parents[1], digest) if digest else {}
    edition_count = (len({row["sha256"] for row in pack.values() if row["status"] == "fetched"}) if pack else
                     len(set(read_record(directory / "verify-citations/editions.json").values()) - {None}))
    calls = []

    def add(stage, family, count):
        if count:
            calls.append(dict(stage=stage, family=family, calls=count))

    before, after = f"V{state['version']}", f"V{state['version']+1}"
    citation_counts = Counter()
    for stage in fetch_stages:
        if not (directory / stage / "outcomes.json").is_file():
            excluded = (repair_routing.source_writers(fetch_stages[stage], citation_writers)
                        if citation_writers else set())
            _, engine = repair_routing.citation_engine(p.config, state, excluded)
            citation_counts[engine["family"]] += 1
    for family, count in citation_counts.items():
        add(f"{before} residue citation checks", family, count)
    for (name, slot), count in pending.items():
        add(f"{before} {name}", slots[slot]["engine"]["family"], count)
    if pending_reconciliations:
        family = slots[reconciliation_slot(state)]["engine"]["family"]
        add(f"{before} repair reconciliation", family, pending_reconciliations)
    checks = {f"auto-verify-batch-{label}": reader for label, reader in readers.items() if label not in skipped}
    collateral = "collateral-check" in state.get("review_workflow", {}).get("features", [])
    combined = list(dict.fromkeys(readers.values())) or [checker(state)]
    routed = bool(state.get("forced_reviser") or authors)
    if round_number > 1 and (routed or any(directory.glob("auto-repair-batch-*/substitution.json"))):
        routed = True
        earlier = [revisers.batch_writer(directory, state, path.parent.name.removeprefix("auto-repair-batch-"))
                   for path in sorted(directory.glob("auto-repair-batch-*/result.json"))
                   if not path.parent.name.endswith("-followup")]
        combined = list(dict.fromkeys([*(checker(state, slot) for slot in earlier), *combined]))
    for index, reader in enumerate(combined):
        name = final_stage + ("-additional" if index else "")
        checks[name] = reader
        family = slots[reader]["engine"]["family"]
        add(f"{before} combined manuscript check", family, int(name not in completed))
        if collateral and not any(stage.startswith("collateral-") and
                                  read_record(directory / stage / "result.json").get("packet", {}).get("engine")
                                  == slots[reader]["engine"] for stage in completed):
            add(f"Collateral check before freezing {after}", family, 1)
        if routed and slots[reader]["engine"]["backend"] != slots["adversarial-2"]["engine"]["backend"]:
            add(f"{after} additional delta", family, 1)
    for stage, reader in checks.items():
        if (directory / stage / "quote-failures.json").exists() and f"{stage}-quote-followup" not in completed:
            add(f"{before} verification quote follow-ups", slots[reader]["engine"]["family"], 1)
    add(f"{after} citation checks if all resolved editions need checking",
        p.config.settings("lit").family, edition_calls(edition_count))
    panel_families = Counter(slot["engine"]["family"] for slot in slots.values())
    for family, count in panel_families.items():
        add(f"{after} readers", family, count)
    add(f"{after} adjudication", slots["journal-1"]["engine"]["family"], 1)
    add(f"{after} delta", slots["adversarial-2"]["engine"]["family"], 1)
    if p.plan.get("release_layout") == "required":
        add("LaTeX layout", p.config.settings("writer").family, 1)
        add("Independent layout abstract check", independent, 1)

    total = sum(row["calls"] for row in calls)
    families = Counter()
    for row in calls:
        families[row["family"]] += row["calls"]
    details = dict(used=used, cap=attempts.call_cap, remaining_calls=total, required_cap=used+total,
                   by_family=dict(families), stages=calls, resolved_editions=edition_count)
    plan = dict(obligations=obligation_count, scheduled=sum(len(batch.ids) for batch in batches),
                batches=[dict(batch=batch.label, ids=batch.ids,
                              lines=sorted({n for row in batch.obligations for n in row["lines"]}))
                         for batch in batches], budget=details)
    if any("regions" in row for batch in batches for row in batch.obligations):
        plan["paragraph_regions"] = True
        for entry, batch in zip(plan["batches"], batches):
            entry["regions"] = {row["id"]: row["regions"] for row in batch.obligations}
    if omitted:
        plan["omitted"] = sorted(omitted)
    if repin_digest:
        plan["source_pack_sha256"] = repin_digest
    if not batches or getattr(batches[0], "requirements", None) is not None:
        plan["complete_packets"] = True
    stored(directory, f"auto-repair-plan{suffix}.json", repair_batches.dump(plan))
    cap = attempts.call_cap
    if exhausted:
        return details
    if cap is not None and used + total > cap:
        stages = "\n".join(f"- {row['stage']} ({row['family']}) · {row['calls']}" for row in calls)
        models = ", ".join(f"{count} {name} calls" for name, count in families.items())
        available = f"Cap {cap} leaves {max(0, cap-used)} calls."
        command = ["lean-exposition", "auto", p.run_dir.name, "--state-dir", str(p.run_dir.parent),
                   "--call-cap", str(used+total)]
        command.extend(dispatch_options(getattr(attempts, "family_budget", None), attempts.no_dispatch))
        raise RunPaused(f"The run has used {used} calls. {available} "
                        f"Budget {total} more calls to reach your release decision, including {obligation_count} repair obligations "
                        f"in {len(batches)} batches ({models}).\n\n{stages}\n\n"
                        "If the checks pass, you get a reviewed manuscript and its release disposition"
                        + (", with a compiled PDF for your release decision" if p.plan.get("release_layout") == "required" else "")
                        + ". This estimate assumes no retries, new citations or further revision.\n\n"
                        f"May I raise the total call cap to {used+total}? If you approve, run {shlex.join(command)}")
    print(f"Repair plan covers {obligation_count} obligations in {len(batches)} batches. "
          f"Budget {total} more calls ({used+total} total) before retries.", flush=True)


def batch_files(directory, batch, preferences, current, *, label=None, state=None):
    label = label or batch.label
    folder = directory / f"auto-repair-inputs/{label}"
    stage = directory / f"auto-repair-batch-{label}"
    if (stage / "result.json").is_file() or any(stage.glob("reply-*.json")):
        # A preference answer supplied during a budget pause belongs in new
        # packets. Keep the input to a previously attempted writer intact.
        preferences = read_record(folder / "repairs.json").get("publication_preferences", preferences)
    files = {
        "repairs.json": repair_batches.dump(dict(obligations=batch.obligations, findings=batch.findings,
                                               publication_preferences=preferences)),
        "passages-and-citations.json": repair_batches.dump(batch.context),
        "manuscript.md": batch.before,
        **batch.evidence,
    }
    for name in ("PROVENANCE.md", "root-axioms.log", "route.json", "source-paper.url"):
        path = directory / "inputs/evidence" / name
        if path.is_file():
            files[f"evidence/{name}"] = path.read_text()
    from citation_upgrade import repair_note
    if note := repair_note(directory, current):
        files["CITATION-NOTE.md"] = note
    if limitations := [row["not_checked"] for row in current.get("accepted", ()) if row.get("not_checked")]:
        files["accepted-source-limitations.json"] = repair_batches.dump(limitations)
    staged = {name: stored(folder, name, content) for name, content in files.items()}
    from release_review import frozen_concordance
    if state and (side := frozen_concordance(directory, state)):
        staged[CONCORDANCE] = side
    return repair_evidence.bind(directory, state, batch.requirements, staged)


def collect_repair_batch(directory, state, current, attempts, batch, preferences, files, resolver, prompt,
                         check_budget):
    author = revisers.original_writer(directory / f"auto-repair-batch-{batch.label}", state)
    fields = state.get("front_matter")

    run = reply_policy.run_for(attempts)
    def collect(batch, label, prompt, files):
        nonlocal author
        stage = f"auto-repair-batch-{label}"
        def validate(reply):
            nonlocal inspected
            inspected = repair_batches.salvage_batch(reply, batch, resolver, fields, label)

        inspected = None
        try:
            reply = editorial(directory, state, attempts, stage, author, prompt, files, validate,
                              ("edits", "answers"), reply=JSON_OBJECT, allow_retry=label == batch.label)
        except ClassifierPair as error:
            other = revisers.alternate(state, author)
            folder = directory / stage
            started = any(r["job"].endswith("/" + stage) and r["id"] > max(error.stops)
                          for r in attempts.records())
            if state.get("forced_reviser") and state["forced_reviser"] != other and not started:
                message = read_record(folder / f"validation-{error.stops[-1]}.json").get("message", "")
                raise ValidationFailure(f"{error}. {message} Forced reviser prevents substitution.") from error
            engine = state["slots"][other]["engine"]
            route = dict(batch=stage, original=author, slot=other, engine=engine,
                         stops=error.stops, reason=str(error))
            publish(directory, folder / "substitution.json", repair_batches.dump(route).encode(), immutable=True)
            author = other
            if not started:
                message = f"{error}. Recoverable with one call to {other} ({engine['backend']} {engine['model']})."
                print(message, flush=True)
                check_budget()
                if getattr(attempts, "no_dispatch", False):
                    raise RunPaused(message + " Dispatch disabled before provider admission.")
            reply = editorial(directory, state, attempts, stage, other, prompt, files, validate,
                              ("edits", "answers"), reply=JSON_OBJECT, allow_retry=False, substitution=route)
        proposals, kept, log = inspected
        stored(directory, f"{stage}/anchor-resolution.json", repair_batches.dump(log))
        answers = {key: (label, answer, reply["edits"]) for key, answer in kept.items()}
        return proposals, answers, log

    proposals, answers, log = collect(batch, batch.label, prompt, files)
    refused = log["refused"]
    deferred = set(log["deferred"])
    if deferred and revisers.substitution_active(directory / f"auto-repair-batch-{batch.label}"):
        raise ValidationFailure(f"Substitute left unresolved repairs in {batch.label}: {sorted(deferred)}")
    if deferred and reply_policy.decide(run, batch.label, "item", ", ".join(sorted(deferred)),
                                        "Repair answers need usable edits", calls=1):
        label = f"{batch.label}-followup"
        obligations = [row for row in batch.obligations if row["id"] in deferred]
        followup = replace(batch, obligations=obligations)
        files = batch_files(directory, followup, preferences, current, label=label, state=state) | {
            name: path for name, path in files.items() if name.startswith("citation-recovery/")
        }
        failures = [row for row in refused if "nearest" in row and deferred.intersection(row["obligations"])]
        files["anchor-failures.json"] = stored(directory, f"auto-repair-inputs/{label}/anchor-failures.json",
                                               repair_batches.dump(failures or log["unresolved"]))
        check_budget()
        try:
            extra, replacements, followup_log = collect(
                followup, label, prompt + "\nThis follow-up covers only the obligations in repairs.json. "
                "The prior edits for these IDs could not be anchored. Read anchor-failures.json for each diagnostic "
                "and its verbatim parent passage. Use the exact parent text as the old passage. Other accepted "
                "edits will be merged separately, so do not repeat them.", files)
        except ValidationFailure as error:
            reply_policy.decide(run, label, "item", ", ".join(sorted(deferred)), str(error), exhausted=True)
            return proposals, answers, refused
        for key in followup_log["deferred"]:
            reply_policy.decide(run, label, "item", key, followup_log["unresolved"][key], exhausted=True)
        proposals.extend(extra)
        answers.update(replacements)
        refused += followup_log["refused"]
    return proposals, answers, refused


def reconcile_repairs(directory, state, attempts, merge, resolver, batches, replies,
                      *, packet_files=None, suffix=""):
    obligations = {row["id"]: (batch, row) for batch in batches for row in batch.obligations}
    answers = {key: item for reply in replies.values() for key, item in reply.items()}
    by_edit = {}
    for key, (origin, answer, _) in answers.items():
        for index in answer["edits"]:
            by_edit.setdefault((origin, index), []).append(key)
    reconciled_answers = {}
    patches = merge.patches.copy()
    for conflict, group in zip(merge.report["conflicts"], merge.conflicts):
        edits = tuple(sorted(edit for patch in group for edit in patch.edits))
        ids = sorted({key for edit in edits for key in by_edit[edit]})
        scope = []
        for key in ids:
            batch, row = obligations[key]
            findings = row.get("related_findings", [row.get("finding_id", key)])
            scope.append(dict(obligation=row, findings={key: batch.findings[key] for key in findings
                                                       if key in batch.findings}, answer=answers[key][1]))
        stage = conflict["stage"]
        proposed = [dict(entry, obligations=by_edit[patch.edits[0]])
                    for entry, patch in zip(conflict["edits"], group)]
        request = dict(passage=conflict["passage"], line=conflict["line"], edits=proposed, obligations=scope)
        files = {"reconciliation.json": stored(directory, f"{stage}/reconciliation.json",
                                                repair_batches.dump(request))}
        if packet_files and any(obligations[key][0].requirements is not None for key in ids):
            for label in sorted({obligations[key][0].label for key in ids}):
                files.update({f"batch-{label}/{name}": path for name, path in packet_files[label].items()
                              if name.startswith(("evidence/", "citation-recovery/"))})
        batch = repair_batches.Batch(0, [obligations[key][1] for key in ids], {}, {}, "", {})

        def validate(reply):
            repair_batches.validate_answer(reply, batch)
            if len(reply["edits"]) != 1 or not same_passage(request["passage"], reply["edits"][0]["old"]):
                quoted = [edit["old"] for edit in reply["edits"]]
                raise PipelineError(AnchorResolver(request["passage"]).diagnostic(
                    stage + " (" + ", ".join(ids) + ")", quoted[0] if len(quoted) == 1 else quoted,
                    label="reconciliation must anchor exactly the supplied union"))
            require(all(row["status"] != "verify" and row["edits"] == [1] for row in reply["answers"].values()),
                    "Every reconciliation obligation must be served by the replacement")
            canonical = dict(reply, edits=[dict(reply["edits"][0], old=request["passage"])])
            repair_batches.inspect_batch(canonical, batch, resolver, state.get("front_matter"), label=stage)

        reply_policy.decide(reply_policy.run_for(attempts), stage, "item", ", ".join(ids),
                            "Reconcile overlapping substantive repair edits", calls=1)
        try:
            reply = editorial(
                directory, state, attempts, stage, reconciliation_slot(state),
                "Read reconciliation.json. Reconcile the competing edits against the frozen passage. "
                "Return one JSON object with edits (a one-element array with old equal to the exact passage "
                "and new equal to the combined replacement) and answers keyed by every supplied obligation ID. "
                "Preserve all compatible corrections, qualifications, and protected front matter. "
                "Do not extend the union span or introduce unsupported claims. Each answer must have status "
                "(repaired or qualified), a specific reason explaining how the replacement serves the finding, "
                "and edits equal to [1]. The independent checker will verify each obligation.",
                files, validate, ("edits", "answers"), reply=JSON_OBJECT, allow_retry=False)
        except ValidationFailure as error:
            reply_policy.decide(reply_policy.run_for(attempts), stage, "item", ", ".join(ids),
                                str(error), exhausted=True)
            conflict.update(unresolved=ids, reason=str(error))
            stored(directory, f"merge-reconciliation{suffix}.json", repair_batches.dump(merge.report))
            continue
        replacement = reply["edits"][0]
        patches.append(repair_merge.Patch(conflict["start"], conflict["end"], replacement["new"], edits))
        for key, answer in reply["answers"].items():
            reconciled_answers.setdefault(key, []).append(answer)
        conflict.update(replacement=replacement, obligations=ids,
                        receipt=input_hash(directory / stage / "result.json", "repair reconciliation"))
        stored(directory, f"merge-reconciliation{suffix}.json", repair_batches.dump(merge.report))
    return patches, reconciled_answers


@dataclass
class RepairPass:
    candidate: Path
    verified: dict
    unresolved: dict
    coverage: dict
    findings: dict
    receipts: dict
    batch_writers: dict = field(default_factory=dict)
    finding_writers: dict = field(default_factory=dict)
    holds: dict = field(default_factory=dict)


def report_holds(directory, suffix, holds):
    if holds:
        stored(directory, f"auto-repair-holds{suffix}.json", repair_batches.dump(holds))
        print(f"Held {len(holds)} findings for the next repair round.", flush=True)
        for key, reason in sorted(holds.items()):
            print(f"  {key}: {reason}", flush=True)


def repair_pass(directory, state, current, attempts, batches, preferences, check_budget, parent, round_number,
                *, source_files=None, archive=None, generation="", previous=None):
    suffix = "" if round_number == 1 else f"-r{round_number}{generation}"
    if all(name in state.get("slots", {}) for name in revisers.JOURNALS):
        checker(state, revisers.selected(state))
    resolver = repair_batches.AnchorResolver(parent)
    packet_files = {batch.label: batch_files(directory, batch, preferences, current, state=state) for batch in batches}
    if source_files:
        for batch in batches:
            for key in batch.ids:
                packet_files[batch.label].update(source_files.get(key, {}))
    replies = {}
    proposals = []
    refused = []
    waiting = []

    def prepare(*, complete):
        merge = repair_merge.prepare(parent, proposals, resolver, state.get("front_matter"), complete=complete, suffix=suffix)
        stored(directory, f"merge-reconciliation{suffix}.json", repair_batches.dump(merge.report))
        check_budget()
        return merge
    prompt = (
        "Resolve every open finding assigned to this batch. Read repairs.json for obligation IDs "
        "and the adjudicated findings, passages-and-citations.json for exact passages and ledger rows, "
        "and the Lean and pinned paper excerpts for evidence. The excerpt manuscript.md preserves the "
        "parent's line numbers with blanks for omitted lines. Anchor each edit in exact text present "
        "in the packet. Combine changes that overlap the same passage into a single edit. "
        "Keep the fixed title, byline, notice, companion line and source disclaimer verbatim and in "
        "place. The front-matter template has no Version N label. Remove unsupported claims or attribute "
        "them through the secondary source, using the generated citation note for access gaps. "
        + placement(state.get("layout_limits")) + " " + ABSTRACT +
        " Return JSON with edits (an array of exact old/new passages, or []) and answers (an object keyed "
        "by every obligation ID in this batch). Each answer has status (repaired, qualified, or verify), "
        "a specific reason, and edits (an array of one-based indices into edits, or [] for an unchanged "
        "passage). Use qualified for a limitation accurately disclosed in the candidate, and verify for "
        "a claim or citation that can be resolved by checking frozen evidence. Account for every related "
        "finding in the answer. A missing answer holds the batch."
    )
    if batches and batches[0].requirements is not None:
        prompt += (" Read required_evidence in passages-and-citations.json. Each unavailable item is absent "
                   "from the frozen evidence. Remove an unsupported attribution or qualify its scope using "
                   "evidence you actually have. Remove links to supplement paths that the release does not ship. "
                   "Treat prior_check as the outstanding part of an earlier independent verdict. Ignore "
                   "version label requests and leave the fixed template unchanged. If citation recovery files "
                   "are supplied, use their edition receipts, quotations and source text for attribution repairs.")
    if source_files and (directory.parents[1] / "sources/policy.json").is_file():
        prompt += (" The pinned-check packet gives the one saved check of this attribution."
                   " Apply a supported correction from that copy or drop an unsupported pinpoint."
                   " Put any edition disclosure in the reference entry.")
    from review_layout import EXAMPLE_PREFIX
    for batch in batches:
        label = batch.label
        batch_prompt = prompt
        if any(key.startswith(EXAMPLE_PREFIX) for key in batch.ids):
            batch_prompt += (" To add a worked example, replace a unique existing passage with that same "
                             "passage followed by a new paragraph or subsection. Place the example beside "
                             "the construction it illustrates. Use an unnumbered example heading or an "
                             "Example. paragraph lead. Check the hypotheses and arithmetic and leave "
                             "numbered statements unchanged.")
        if proposals and not (directory / f"auto-repair-batch-{label}/result.json").is_file():
            prepare(complete=False)
        try:
            patches, replies[label], dropped = collect_repair_batch(
                directory, state, current, attempts, batch, preferences, packet_files[label], resolver, batch_prompt,
                check_budget)
        except FamilyBudgetPaused as error:
            waiting.extend(error.jobs)
            continue
        dropped_edits = {(row["batch"], row["edit"]) for row in dropped}
        proposals.extend(patch for patch in patches if patch[:2] not in dropped_edits)
        refused.extend(dropped)

    if waiting:
        raise FamilyBudgetPaused(waiting)
    merge = prepare(complete=True)
    patches, reconciled_answers = reconcile_repairs(directory, state, attempts, merge, resolver, batches, replies,
                                                   packet_files=packet_files, suffix=suffix)
    example_repair = any(key.startswith(EXAMPLE_PREFIX) for batch in batches for key in batch.ids)
    text, applied = repair_merge.apply(parent, patches, state.get("front_matter"), include_spans=example_repair)
    stored(directory, f"auto-refused-edits{suffix}.json", repair_batches.dump(refused))
    path = stored(directory, f"auto-candidate{suffix}.md", text)
    from manuscript_layout import RELEASE_CHECKS, WORKED_EXAMPLES, check, substantive
    from review_layout import RELEASE_PREFIXES, numbered
    active_layout = {row["id"] for row in current.get("obligations", [])
                     if row.get("category") == "layout"}
    active_passages = {key.rsplit("/", 1)[0] for key in active_layout}
    layout_issues = {}
    findings = check(text, state.get("layout_limits"), legacy_concordance="concordance" not in state)
    for key, issue in numbered(substantive(findings, reply_policy.run_for(attempts), "repair layout")):
        if issue.check == WORKED_EXAMPLES:
            # A changed count changes the waiver ID, but leaves the active
            # paper-wide repair incomplete until it meets the floor.
            layout_issues.update((ident, issue.blocker) for ident in active_layout if ident.startswith(EXAMPLE_PREFIX))
        elif issue.check in RELEASE_CHECKS:
            if key in active_layout:
                layout_issues[key] = issue.blocker
        elif issue.id in active_passages:
            layout_issues[issue.id] = issue.blocker
    findings = {key: row for batch in batches for key, row in batch.findings.items()}
    statement_changes(parent, text, findings, run=reply_policy.run_for(attempts))
    verified = {}
    unresolved = {}
    coverage = {}
    receipts = {}
    writers = {b.label: revisers.batch_writer(directory, state, b.label) for b in batches}
    for label in writers:
        stage = f"auto-repair-batch-{label}"
        for name in (stage, stage + "-followup"):
            if (directory / name / "result.json").is_file():
                receipts[name] = input_hash(directory / name / "result.json", "repair writer")
    for conflict in merge.report["conflicts"]:
        if "receipt" in conflict:
            receipts[conflict["stage"]] = conflict["receipt"]
    assignments = {b.label: b.obligations for b in batches}
    mapping = revisers.attribute_pass(
        directory, previous if previous is not None else revisers.start_mapping(state, assignments),
        assignments, writers, merge.report, reconciliation_slot(state) if reconciled_answers else None)
    holds = revisers.repair_holds(state, mapping)
    report_holds(directory, suffix, holds)
    expected = set()
    parent_lines, candidate_lines = parent.splitlines(), text.splitlines()
    candidate_locations = settling.parent_locations(parent_lines, candidate_lines)
    mathematical_ids = mathematical_obligations(current)
    from citation_upgrade import repair_note
    note = repair_note(directory, current)
    # Existing batch packets keep their original excerpt offsets and note file.
    # The qualified candidate carries that exact note as a Markdown section.
    section = note.replace("# Citation note\n", "## Citation note\n", 1)
    if settling.accepting(state) and current.get("accepted"):
        text_with_note = settling.with_limitations(text, current["accepted"])
        rendered = stored(directory, f"auto-candidate-with-note{suffix}.md", text_with_note)
    elif section.strip() and (section.strip() not in text if round_number == 1 else "\n## Citation note\n" not in text) and "\n- " in section:
        text_with_note = text.rstrip() + "\n\n" + section
        rendered = stored(directory, f"auto-candidate-with-note{suffix}.md", text_with_note)
    else:
        text_with_note, rendered = text, path
    disclosures = AnchorResolver(text_with_note)
    reference_check = None
    if archive is not None and batches and batches[0].requirements is not None:
        reference_check = repair_evidence.check_candidate_references(directory, state, text, archive)
    for batch in batches:
        label = batch.label
        eligible = list(revisers.checkable(batch.obligations, holds))
        if not eligible:
            continue
        if eligible != batch.obligations:
            files = packet_files[label]
            packet = revisers.check_packet(read_record(files["repairs.json"]), eligible, holds)
            files["repairs.json"] = stored(directory, f"auto-repair-inputs/{label}/check/repairs.json",
                                           repair_batches.dump(packet))
            batch = replace(batch, obligations=eligible)
        expected.update(batch.ids)
        answers = {}
        relevant_lines = {old for row in batch.obligations for old in row["lines"]}
        if batch.requirements is not None:
            relevant_lines.update(n for row in batch.obligations if row["lines"]
                                  for a, b in row.get("regions", ()) for n in range(a, b+1))
        positions = {n for old in relevant_lines for n in candidate_locations.get(old, ())}
        for key, (origin, answer, _) in replies[label].items():
            if key not in batch.ids:
                continue
            edits = answer["edits"]
            surviving = [i for i in edits if (origin, i) in applied]
            status = "verify" if answer["status"] == "repaired" and not surviving else answer["status"]
            reason = answer["reason"]
            for correction in reconciled_answers.get(key, []):
                reason += "\nReconciliation: " + correction["reason"]
                if correction["status"] == "qualified":
                    status = "qualified"
            replacements = []
            for i in surviving:
                replacement, span = applied[origin, i]
                if replacement not in replacements:
                    replacements.append(replacement)
                if span:
                    positions.update(range(span[0], span[1] + 1))
            answers[key] = dict(status=status, reason=reason, applied=replacements,
                                refused=[i for i in edits if i not in surviving])
        excerpt = repair_batches.line_excerpt(candidate_lines, [(n-1, n+1) for n in positions])
        folder = directory / f"auto-repair-inputs/{label}"
        files = repair_evidence.bind(directory, state, batch.requirements, packet_files[label].copy()) | {
            "answers.json": stored(folder, "answers.json", repair_batches.dump(answers)),
            "candidate-excerpts.json": stored(folder, "candidate-excerpts.json", repair_batches.dump(excerpt)),
        }
        if reference_check is not None:
            accepted_refs, rejected_refs = reference_check
            shown_lines = {n for part in excerpt for n in range(part["line"], part["line"] + len(part["lines"]))}
            local_ref_check = dict(checked=[row for row in accepted_refs if row["line"] in shown_lines],
                                   findings=[row for row in rejected_refs if row["line"] in shown_lines])
            files["candidate-lean-references.json"] = stored(folder, "candidate-lean-references.json",
                                                             repair_batches.dump(local_ref_check))
        math_ids = {row["id"] for row in batch.obligations
                    if mathematical_ids.intersection(row.get("related_findings", [row["id"]]))}
        stage = f"auto-verify-batch-{label}"
        def qualification(key, row):
            if answers.get(key, {}).get("status") == "qualified":
                quote = row.get("qualification")
                if not isinstance(quote, str) or len(quote.strip()) < 12 or not disclosures.matches(quote):
                    return disclosures.diagnostic(key, quote, label="qualification")

        instruction = (
            "Verify every obligation in repairs.json and its related findings against the candidate "
            "excerpts and applied edits. Use answers.json for the proposed resolution. Refused edits "
            "were never applied. For a qualification supply qualification (the exact visible disclosure), and "
            "an unchanged answer needs evidence that the existing text is correct or the finding is "
            "inapplicable. A missing repair or unsupported answer requires a repair verdict."
        )
        if any(key.startswith(EXAMPLE_PREFIX) for key in math_ids):
            instruction += (" For the worked-example finding, independently check each added example's "
                            "inputs against the hypotheses, recompute the calculation, and check the stated "
                            "outcome and explanation. Quote the frozen evidence for the proof step it illustrates.")
        if reference_check is not None:
            instruction += (" For Lean coverage read candidate-lean-references.json, the mechanical check "
                            "against the frozen release sources. Check the cited passages themselves for support.")
        checking = dict(state, checking_writer=revisers.contributors(mapping, batch.obligations))
        try:
            rows = verdicts(directory, checking, attempts, files, batch.ids, stage, instruction,
                            math_ids=math_ids, qualification=qualification, check_budget=check_budget)
        except FamilyBudgetPaused as error:
            waiting.extend(error.jobs)
            continue
        for key in batch.ids:
            issue = layout_issues.get(key if key.startswith(RELEASE_PREFIXES) else key.rsplit("/", 1)[0])
            if issue and rows[key]["verdict"] == "verified":
                rows[key] = dict(verdict="repair", reason=issue)
        unresolved.update(failures(rows))
        receipts[stage] = input_hash(directory / stage / "result.json", "repair batch verification")
        if (followup := directory / (stage + "-quote-followup") / "result.json").is_file():
            receipts[followup.parent.name] = input_hash(followup, "verification quote follow-up")
        verified.update(rows)
        check_budget()
        for row in batch.obligations:
            key = row["id"]
            evidence = answers.get(key, {"status": "unanswered"})
            coverage[key] = dict(batch=label, status=evidence["status"], verdict=rows[key]["verdict"])

    if waiting:
        raise FamilyBudgetPaused(waiting)
    require(verified.keys() == expected and coverage.keys() == expected, "Incomplete verified repair coverage")
    pass_coverage = {revisers.credit_key(row, holds): coverage[row["id"]]
                     for batch in batches for row in batch.obligations if row["id"] in coverage}
    stored(directory, f"auto-repair-coverage{suffix}.json", repair_batches.dump(pass_coverage))
    return RepairPass(rendered, verified, unresolved, coverage, findings, receipts, writers, mapping, holds)


def repair_concordance(directory, state, attempts, archive, findings):
    """Correct frozen locators or record where the supporting source could not be located."""
    from release_review import frozen_concordance
    from review_citations import concordance_references
    from review_lean_refs import LeanReferences

    original = frozen_concordance(directory, state).read_bytes().decode("utf-8")
    refs = LeanReferences(directory / "inputs", state["hashes"], state.get("lean_repository", ""), archive)
    stage = "auto-concordance-repair"
    files = evidence_files(directory, state) | {
        "concordance-findings.json": stored(directory, stage + "-findings.json", repair_batches.dump(findings))
    }
    prompt = (
        "Repair the source locators listed in concordance-findings.json using the frozen Lean evidence. "
        "Return a JSON list giving exactly one result per finding. Use {id, replacement} for a single "
        "verified locator that supports the claim. If the supporting source cannot be located, "
        "use {id, not_located} with a specific reason in not_located. "
        "The runner retains the row and changes only its reported locator."
    )

    def apply(rows):
        require(isinstance(rows, list) and len(rows) == len(findings), "Return one repair per concordance finding")
        lines = original.splitlines(keepends=True)
        offsets = [0]
        for line in lines:
            offsets.append(offsets[-1] + len(line))
        edits = {}
        not_located = []
        for row in rows:
            require(isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"] in findings
                    and row["id"] not in edits,
                    "Invalid concordance repair")
            item = findings[row["id"]]
            if row.keys() == {"id", "not_located"}:
                reason = row["not_located"]
                require(isinstance(reason, str) and reason.strip(), f"{row['id']}: give a reason the source was not located")
                not_located.append(dict(id=row["id"], line=item["line"], column=item["column"],
                                        reference=item["reference"], reason=" ".join(reason.split())))
                replacement = "Not located"
            else:
                replacement = row.get("replacement")
                require(row.keys() == {"id", "replacement"} and isinstance(replacement, str)
                        and not any(char in replacement for char in "\r\n|"), "Invalid concordance locator replacement")
                check = concordance_references(replacement, refs)
                require(not check["findings"] and [r["reference"] for r in check["internal"]] == [replacement],
                        f"{row['id']}: replacement must resolve to one frozen source locator")
            start = offsets[item["line"] - 1] + item["column"] - 1
            end = start + len(item["reference"])
            require(original[start:end] == item["reference"], f"{row['id']}: changed concordance anchor")
            edits[row["id"]] = start, end, replacement
        candidate = original
        stop = len(original)
        for start, end, replacement in sorted(edits.values(), reverse=True):
            require(end <= stop, "Overlapping concordance locator replacements")
            candidate = candidate[:start] + replacement + candidate[end:]
            stop = start
        # Waived issues can remain, but the patch must remove every selected failure.
        def failures_in(check):
            return Counter((r["reference"], r["reason"]) for r in check["findings"])
        remaining = failures_in(concordance_references(original, refs)) - Counter(
            (r["reference"], r["reason"]) for r in findings.values())
        require(not failures_in(concordance_references(candidate, refs)) - remaining,
                "The revised concordance still has unresolved source locators")
        return candidate.encode("utf-8"), not_located

    rows = editorial(directory, state, attempts, stage, revisers.selected(state), prompt, files, apply,
                     {"id", "replacement", "not_located"})
    candidate, not_located = apply(rows)
    for row in not_located:
        print(f"{CONCORDANCE}:{row['line']}:{row['column']}: not located: {row['reason']}", flush=True)
    return candidate, not_located


def repair_final_objections(directory, state, attempts, author, files, problems, stage):
    from post_gate import require_preserved

    previous = files["candidate.md"].read_text()
    request = stored(directory, stage + ".json", repair_batches.dump(problems))
    batch = repair_batches.Batch(0, [dict(id=key) for key in problems], {}, {}, "", {})

    def apply(reply):
        repair_batches.validate_answer(reply, batch)
        require(all(row["status"] == "repaired" and row["edits"] for row in reply["answers"].values()),
                "Each final-check finding needs an anchored repair.")
        proposed = [(stage, i, edit) for i, edit in enumerate(reply["edits"], 1)]
        result, _, refused = repair_batches.merge_edits(previous, proposed, state.get("front_matter"))
        require(not refused and result != previous, "The final-check findings need a usable edit.")
        statement_changes(previous, result, {})
        require_preserved(previous, result)
        return result

    rows = editorial(directory, state, attempts, stage, author,
                     "Repair the independent findings in final-findings.json. Correct the abstract hypotheses and "
                     "qualify or correct unsupported source claims. Preserve the proof and unrelated text. "
                     "Return JSON with anchored old/new edits and answers keyed by each finding, each with "
                     "status repaired, reason, and one-based edit numbers.",
                     files | {"final-findings.json": request}, apply, ("edits", "answers"), reply=JSON_OBJECT)
    return apply(rows)


def repair_base(directory, attempts):
    """Use an earlier candidate as repair text, with fresh verification against the same review."""
    seed = read_record(directory / "auto-repair-base.json")
    if not seed:
        return None, {}
    draft = directory / "auto-repair-base.md"
    require(seed["round_sha256"] == input_hash(directory / "round.json", "repair base review")
            and seed["manuscript_sha256"] == input_hash(draft, "repair base manuscript"),
            "The saved repair base or its review changed.")
    boundary = seed["last_attempt"]
    require(type(boundary) is int and 0 <= boundary <= max((row["id"] for row in attempts.all_records()), default=0),
            "The saved repair base has an invalid call boundary.")
    attempts.record_after = max(attempts.record_after, boundary)
    return draft, seed.get("prior_checks", {})


def repair(directory, state, current, attempts, batches, preferences, check_budget, *, pipeline=None, choices=(),
           exemptions=None, citation_only=None, concordance_changed=False, base=None):
    parent = settling.source(directory)
    archive = pipeline.config.archive if pipeline else None
    first = repair_pass(directory, state, current, attempts, batches, preferences, check_budget,
                        base.read_text() if base else parent, 1,
                        archive=archive)
    if pipeline:
        if citation_only:
            isolated = []
            for key, (batch, row, _) in citation_only.items():
                isolated.append(replace(batch, obligations=[row]))
                first.unresolved[key] = row["blocker"]
            batches = [*batches, *isolated]
        first, batches = converge(pipeline, directory, state, current, attempts, batches, first,
                                  preferences, choices, exemptions or {}, archive=archive)
    rendered, verified, coverage, receipts = first.candidate, first.verified, first.coverage, first.receipts
    text_with_note = rendered.read_text()
    if pipeline:
        shipped = {name for name in state["hashes"] if name.startswith("supplements/")}
        text_with_note, removed = repair_evidence.prune_supplements(text_with_note, shipped)
        if removed:
            rendered = stored(directory, "auto-supplement-candidate-final.md", text_with_note)
    from citation_sources import (citation_note as pins_note, load as source_pack, pack_root,
                                  repair_pack_digest, repair_repin_digest, rewrite as pin_bibliography)
    repin_digest = repair_repin_digest(directory, state) if pipeline else None
    generation = "-repin" if repin_digest else ""
    digest = repin_digest or repair_pack_digest(directory, state)
    pack = source_pack(directory.parents[1], digest) if digest else {}
    accepted = current.get("accepted", ())
    if settling.accepting(state):
        documented = settling.with_limitations(text_with_note, accepted)
        if documented != text_with_note:
            text_with_note = documented
            rendered = stored(directory, "auto-candidate-limitations.md", documented)
    if pack:
        text_with_note = pin_bibliography(text_with_note, pack, accepted=accepted)
        rendered = stored(directory, f"auto-pinned-candidate-final{generation}.md", text_with_note)
    require(not first.unresolved, "Unresolved repair obligations: " + json.dumps(first.unresolved, ensure_ascii=False))
    adjusted = repair_merged_candidate(directory, state, current, attempts, parent, rendered, generation=generation)
    guard_changed = adjusted != rendered
    if guard_changed:
        rendered = adjusted
        text_with_note = rendered.read_text()
        stage = f"auto-merged-guards{generation}"
        receipts[stage] = input_hash(directory / stage / "result.json", "merged guard repair")
    writers = first.batch_writers
    default = revisers.selected(state)
    authors = list(dict.fromkeys(writers.values())) or [default]
    if guard_changed:
        first.finding_writers = revisers.include_guard(first.finding_writers, default)
        if default not in authors:
            authors.append(default)
        first.holds = revisers.repair_holds(state, first.finding_writers)
        report_holds(directory, "-final" + generation, first.holds)
    # Later residue or a merged guard may invalidate an earlier positive row.
    for batch in batches:
        for row in batch.obligations:
            if all(key in first.holds for key in revisers.finding_ids(row)):
                verified.pop(row["id"], None)
                coverage.pop(row["id"], None)
    verified_repairs = {ident for batch in batches for row in batch.obligations if row["id"] in verified
                        for ident in revisers.finding_ids(row) if ident not in first.holds}
    differences = statement_changes(parent, text_with_note, first.findings)
    # These checks still run across the full merged manuscript.
    settling.preflight(directory, text_with_note, resume=True, verified_repairs=verified_repairs, repair_holds=first.holds,
                       layout_limits=state.get("layout_limits"), concordance_changed=concordance_changed, strict=False,
                       continue_editorial=getattr(pipeline, "continue_editorial", False))
    files = evidence_files(directory, state) | {
        "candidate.md": rendered,
        "statement-changes.json": stored(directory, f"auto-statements{generation}.json", repair_batches.dump(differences)),
    }
    if "citation_upgrade" in current:
        from citation_upgrade import repair_ledger, repair_note
        files.update({
            "evidence/citation-verification.json": stored(directory, "auto-citation-evidence.json",
                repair_batches.dump(repair_ledger(directory, current))),
            "CITATION-NOTE.md": stored(directory, "auto-citation-note.md", repair_note(directory, current)),
        })
    if pack:
        files["CITATION-NOTE.md"] = stored(directory, f"auto-pinned-citation-note{generation}.md", pins_note(pack))
        files["citation-cut-candidates.json"] = pack_root(directory.parents[1], digest) / "cut-candidates.json"
    if any(stage.startswith("auto-reconcile-") for stage in receipts):
        authors = list(dict.fromkeys([*authors, reconciliation_slot(state)]))
    routed = bool(writers or state.get("forced_reviser") or guard_changed)
    instruction = (ABSTRACT + " Verify statement invariance outside authorized edits and "
                   "removal or secondary attribution of unsupported claims across the merged manuscript.")
    if any(row.get("not_checked") for row in accepted):
        instruction += (" An edition, pinpoint, attribution or metadata check that the frozen sources cannot supply "
                        "is resolved by a specific 'not checked' disclosure in Limitations. Check that the manuscript "
                        "makes no contrary claim of verification. A documented access gap alone needs no further repair. "
                        "Keep evidence-backed misattributions and wrong edition bindings open until corrected.")
    from review_layout import EXAMPLE_PREFIX
    from manuscript_layout import EXAMPLE_SETTING
    if (any(key.startswith(EXAMPLE_PREFIX) for key in verified_repairs)
            or (guard_changed and (state.get("layout_limits") or {}).get(EXAMPLE_SETTING))):
        instruction += (" In the statement-invariance verdict, also recheck the final worked examples added or restored "
                        "in repair, including their inputs, arithmetic, outcomes and connection to the proof.")
    final_refined = False
    for suffix in ("", "-refined"):
        problems, final_checks = {}, {}
        for index, author in enumerate(authors):
            checking = dict(state, reviser_slot=author, checking_writer=author) if routed else state
            stage = f"auto-verify-final{generation}{suffix}" + ("-additional" if index else "")
            final = verdicts(directory, checking, attempts, files, {"abstract", "statement-invariance", "citation-attributions"},
                             stage, instruction)
            for key, reason in failures(final).items():
                problems[key] = "\n".join(dict.fromkeys(filter(None, (problems.get(key), reason))))
            final_checks[stage] = input_hash(directory / stage / "result.json", "merged repair verification")
            if (followup := directory / (stage + "-quote-followup") / "result.json").is_file():
                final_checks[followup.parent.name] = input_hash(followup, "verification quote follow-up")
        if not problems:
            receipts.update(final_checks)
            break
        stored(directory, f"auto-combined-repair{generation}{suffix}.json", repair_batches.dump(problems))
        if not pipeline or suffix or "statement-invariance" in problems:
            raise reply_policy.UnresolvedReviewFinding("Full-manuscript findings remain open. " + "; ".join(problems.values()))
        stage = f"auto-final-repair{generation}"
        try:
            text_with_note = repair_final_objections(directory, state, attempts, authors[0], files, problems, stage)
        except ValidationFailure as error:
            raise reply_policy.UnresolvedReviewFinding("Could not repair the full-manuscript findings. "
                                                       + "; ".join(problems.values())) from error
        receipts[stage] = input_hash(directory / stage / "result.json", "final finding repair")
        settling.preflight(directory, text_with_note, resume=True, verified_repairs=verified_repairs,
                           repair_holds=first.holds, layout_limits=state.get("layout_limits"),
                           concordance_changed=concordance_changed, strict=False,
                           continue_editorial=getattr(pipeline, "continue_editorial", False))
        rendered = stored(directory, f"auto-candidate-final-refined{generation}.md", text_with_note)
        files["candidate.md"] = rendered
        files["statement-changes.json"] = stored(directory, f"auto-statements-refined{generation}.json",
                                                repair_batches.dump(statement_changes(parent, text_with_note, first.findings)))
        final_refined = True
    for batch in batches:
        for row in batch.obligations:
            key = row["id"]
            claim = revisers.credit_key(row, first.holds)
            if claim != key and key in verified:
                verified[claim] = verified.pop(key)
                coverage[claim] = coverage.pop(key)
    record = dict(packet=dict(inputs={"candidate.md": input_hash(rendered, "repair candidate")}),
                  result=final | verified, coverage=coverage, verified_repairs=sorted(verified_repairs),
                  receipts=receipts, delta_verified_repairs=True)
    if base:
        record["repair_base_sha256"] = input_hash(base, "repair base")
    if first.holds:
        record["repair_holds"] = first.holds
        for key in first.holds:
            record["result"].pop(key, None)
    if routed:
        record.update(repair_writers=authors, batch_writers=writers, finding_writers=first.finding_writers)
    if final_refined:
        record["final_repair_writer"] = authors[0]
    if pack:
        record["pinned_citation_closures"] = {
            ident: verified[key]["reason"] for batch in batches for row in batch.obligations
            if coverage.get(key := revisers.credit_key(row, first.holds), {}).get("status")
            in {"pinned-citation-closed", "citation-verified"}
            for ident in revisers.finding_ids(row) if ident not in first.holds
        }
    if repin_digest:
        record["source_pack_sha256"] = repin_digest
    receipt = stored(directory, f"auto-verify-1{generation}/result.json", repair_batches.dump(record))
    return rendered, receipt


def repair_merged_candidate(directory, state, current, attempts, parent, candidate, *, generation=""):
    """Give the writer one bounded chance to fix mechanical holds after merging."""
    from manuscript_layout import WORKED_EXAMPLES, check, growth
    from review_layout import open_release_findings, waivers

    text = candidate.read_text()
    limits = state.get("layout_limits")
    legacy = "concordance" not in state
    disclosures = current.get("checking_disclosures", [])
    waived = waivers(directory, include_current=True) if limits is not None else ()
    def inspect(text):
        findings = list(growth(parent, text, limits, legacy_concordance=legacy)) if limits is not None else []
        # Avoid adding a separate call for layout-only holds. If the writer is
        # already revising, show overlong sections alongside the growth.
        rows = [dict(check=row.check, line=row.line, passage=row.passage, message=row.message)
                for row in findings]
        lines = text.splitlines()
        if limits is not None:
            rows.extend(dict(check=row.check, line=row.line, message=row.message,
                             passage=text if row.check == WORKED_EXAMPLES else lines[row.line-1])
                        for _, row in open_release_findings(text, limits, waived))
        rows.extend(dict(check="checking-disclosure", line=n, passage=lines[n-1],
                         quotes=[q for q in disclosures if q in lines[n-1]],
                         message="Remove the freehand checking disclosure.")
                    for n in settling.disclosure_lines(text, disclosures, limits))
        return rows

    findings = inspect(text)
    if not findings:
        return candidate
    if limits is not None:
        findings.extend(dict(check=row.check, line=row.line, passage=row.passage, message=row.message)
                        for row in check(text, limits, legacy_concordance=legacy) if row.check == "section")
    stage = f"auto-merged-guards{generation}"
    targets = {f"guard/{i}": row
               for i, row in enumerate(findings, 1)}
    files = {"candidate.md": candidate, "merged-guards.json": stored(
        directory, stage + ".json", repair_batches.dump(targets))}
    batch = repair_batches.Batch(0, [dict(id=key) for key in targets], {}, {}, "", {})

    def apply(reply):
        repair_batches.validate_answer(reply, batch)
        for key, answer in reply["answers"].items():
            if not answer["edits"] or any(reply["edits"][i-1]["old"] not in targets[key]["passage"]
                                         for i in answer["edits"]):
                raise PipelineError(f"Merged guard edit must anchor in the cited passage for {key}")
        proposed = [(stage, i, edit) for i, edit in enumerate(reply["edits"], 1)]
        result, _, refused = repair_batches.merge_edits(text, proposed, state.get("front_matter"))
        require(not refused, "Refused merged guard edits: " + repair_batches.dump(refused))
        require(not inspect(result), "Mechanical holds remain after the merged repair")
        return result

    example_instruction = ""
    if any(row["check"] == WORKED_EXAMPLES for row in findings):
        example_instruction = ("Restore worked example leads alongside their calculations or restore complete "
                               "worked examples to meet the floor. Check the inputs and arithmetic. ")
    reply = editorial(directory, state, attempts, stage, state.get("reviser_slot", "journal-2"),
                      "Fix the mechanical holds shown in merged-guards.json without changing the mathematics. "
                      "Split overlong paragraphs at sentence or list item boundaries. Subdivide long sections. "
                      "Move freehand disclosures into an appropriate note, or remove inaccurate attributions. "
                      + example_instruction + "Return JSON with edits "
                      "(each old and new text, anchored inside its cited passage) and answers keyed by every "
                      "guard ID, each with status repaired, reason, and one-based edits.",
                      files, apply, ("edits", "answers"), reply=JSON_OBJECT, allow_retry=False)
    return stored(directory, f"auto-candidate-merged-guards{generation}.md", apply(reply))


def mathematical_obligations(current):
    from review_layout import EXAMPLE_PREFIX
    return ({key for issue in current.get("issues", {}).values() if issue["state"] == "open"
             for key in issue.get("mathematical_ids", [])}
            | {row["id"] for row in current.get("obligations", []) if row["id"].startswith(EXAMPLE_PREFIX)})


def initial_routes(directory, state, current, batches):
    frozen = settling.source(directory)
    math = mathematical_obligations(current)
    owned, citations = {}, {}
    for batch in batches:
        for row in batch.obligations:
            key = row["id"]
            if any(ident in state.get("repair_holds", {}) for ident in revisers.finding_ids(row)):
                continue
            route = repair_routing.classify(row, batch, "", frozen, state.get("front_matter"),
                mathematical=bool(math.intersection(row.get("related_findings", [key]))))
            if route.kind in {"template-owned", "preference"}:
                owned[key] = dict(row=row, route=vars(route))
            elif route.requests and all(req["kind"] in {"bibliography", "binding", "edition"} for req in route.requests):
                citations[key] = (batch, row, route)
    return owned, citations


def converge(p, directory, state, current, attempts, original_batches, result, preferences, choices, exemptions,
             *, archive=None):
    """Replay the first pass, then advance only the independently unresolved IDs."""
    frozen = settling.source(directory)
    index = {row["id"]: (batch, row) for batch in original_batches for row in batch.obligations}
    math = mathematical_obligations(current)
    all_batches = list(original_batches)
    questions = {}
    source_files = {}
    import citation_sources as pins
    repin_digest = pins.repair_repin_digest(directory, state)
    generation = "-repin" if repin_digest else ""
    digest = repin_digest or pins.repair_pack_digest(directory, state)
    pack = pins.load(directory.parents[1], digest) if digest else {}
    archived_checks = pins.saved_outcomes(directory) if pack else {}

    def close(key, row, status, reason):
        result.verified[key] = dict(verdict="verified", reason=reason)
        result.coverage[key] = dict(status=status, verdict="verified")
        result.unresolved.pop(key, None)
        if key not in index:
            all_batches.append(repair_batches.Batch(0, [row], {}, {}, "", {}))

    for key, item in exemptions.items():
        route = repair_routing.Route(**item["route"])
        if route.preference:
            questions[route.preference] = route.reason
        close(key, item["row"], route.kind, route.reason)
    write_preference_form(p, questions, choices)
    preferences = proposed_preferences(questions.keys() - choices.keys()) | preferences

    convergence = attempts.call_cap is None or settling.converging(state)
    counts = [len(result.unresolved)]
    returns = Counter()
    for number in integers_from(2) if convergence else range(2, 5):
        if not result.unresolved:
            break
        if convergence and (flat := settling.two_rounds_without_improvement(counts)):
            totals = ", ".join(map(str, flat[-3:]))
            raise RepairStalled(f"Unresolved repairs did not decrease in two passes ({totals}).", result)
        if convergence and (repeated := next((key for key in sorted(result.unresolved) if returns[key] >= 3), None)):
            raise RepairStalled(f"Finding {repeated} returned three times after repair.", result)
        exhausted = not convergence and number == 4
        routes = {}
        writers = {}
        result.holds = revisers.repair_holds(state, result.finding_writers)
        for key, reason in list(result.unresolved.items()):
            batch, row = index[key]
            eligible = list(revisers.checkable([row], result.holds))
            if not eligible:
                result.unresolved.pop(key)
                result.verified.pop(key, None)
                result.coverage.pop(key, None)
                continue
            writers[key] = revisers.contributors(result.finding_writers, eligible)
            routes[key] = repair_routing.classify(
                row, batch, reason, frozen, state.get("front_matter"),
                mathematical=bool(math.intersection(row.get("related_findings", [key]))),
                repinned=pack if repin_digest else None)

        if not routes:
            break
        if pack:
            for key, route in routes.items():
                batch, row = index[key]
                if route.kind in {"template-owned", "preference"}:
                    continue
                archived = archived_checks.get(key, [])
                if writers[key]:
                    archived = [item for item in archived
                                if (actor := read_record(item[2].parent / "result.json").get("packet", {}).get("engine"))
                                and revisers.can_check(state, actor, writers[key])]
                evidence = pins.matching_checks(pack, archived)
                ruling = pins.residue_ruling(pack, evidence, route.requests)
                if not ruling and number == 2 and pins.closed_in_prior_pass(archived, route.requests):
                    ruling = "closure carried from the saved citation check"
                if not ruling and not math.intersection(row.get("related_findings", [key])):
                    ruling = pins.policy_ruling(row["blocker"])
                if ruling:
                    route.kind, route.reason, route.requests = "pinned-citation-closed", ruling, ()
                elif evidence:
                    # A completed check travels with the repair.
                    route.kind, route.requests = "repair", ()
                    source_files[key] = pins.repair_evidence(directory, key, evidence)
                elif route.requests:
                    resolved = tuple(pins.pinned_request(pack, r) for r in route.requests)
                    if any(not pins.record_for(pack, url=r["url"], claim=r["claim"]) or
                           pins.record_for(pack, url=r["url"], claim=r["claim"])["status"] == "pending"
                           for r in resolved):
                        route.kind, route.reason, route.requests = (
                            "packet-completeness", "Pinned source resolution remains pending", ())
                    else:
                        route.requests = resolved
        questions.update((route.preference, route.reason) for route in routes.values() if route.preference)
        write_preference_form(p, questions, choices)
        preferences = proposed_preferences(questions.keys() - choices.keys()) | preferences
        suffix = f"-r{number}{generation}"
        groups = {f"auto-citation{suffix}-{n + (100 if pack else 0):03d}": group for n, group in
                  enumerate(repair_routing.independent_groups(routes, writers), 1)}
        pending = {key: result.unresolved[key] for key, route in routes.items()
                   if route.kind in {"repair", "packet-completeness"}}
        shipped = {name for name in state.get("hashes", {}) if name.startswith("supplements/")}
        text, removed = repair_evidence.prune_supplements(result.candidate.read_text(), shipped)
        if removed:
            result.candidate = stored(directory, f"auto-supplement-candidate{suffix}.md", text)
        if pack:
            stored(directory, f"auto-pinned-candidate{suffix}.md", pins.rewrite(text, pack, accepted=current.get("accepted", ())))
        saved_residue = read_record(directory / "auto-repair-plan-r2.json") if pack and number == 2 else {}

        def plan_residue():
            return repair_batches.plan(directory, state, current, source=text, residue=pending, generation=generation,
                                       round_number=number, prior_residue=saved_residue.get("batches", ()))

        staged, count = plan_residue()
        if not exhausted:
            for batch in staged:
                batch_files(directory, batch, preferences, current, state=state)
        residue = dict(
            routes={key: dict(vars(route), prior_check=result.unresolved[key]) for key, route in routes.items()},
            removed_supplement_links=removed, citation_batches=groups, repair_batches=[b.ids for b in staged],
            unavailable={b.label: b.requirements["unavailable"] for b in staged})
        if repin_digest:
            residue["source_pack_sha256"] = repin_digest
        stored(directory, f"auto-residue{suffix}.json", repair_batches.dump(residue))

        # After the two additional writing passes, a source-only resolution may still
        # close an evidence gap. Further manuscript repair requires a separate decision.
        def budget():
            return repair_budget(p, directory, state, attempts, staged, count,
                                 round_number=number, fetch_stages=groups, citation_writers=writers,
                                 exhausted=exhausted, repin_digest=repin_digest)
        estimate = budget()
        if exhausted and groups:
            repair_budget(p, directory, state, attempts, [], 0, round_number=number, fetch_stages=groups,
                          citation_writers=writers, repin_digest=repin_digest)
        for key, route in routes.items():
            if route.kind in {"template-owned", "preference", "pinned-citation-closed"}:
                close(key, index[key][1], route.kind, route.reason)
        by_obligation = {}
        waiting = []
        for stage, group in groups.items():
            try:
                outcomes = repair_routing.source_check(directory, state, attempts, p.config, group, stage,
                                                       result.candidate, frozen, stored, writers=writers,
                                                       **({"pack_digest": repin_digest} if repin_digest else {}))
            except FamilyBudgetPaused as error:
                waiting.extend(error.jobs)
                continue
            except RunPaused:
                family_budget = getattr(attempts, "family_budget", None)
                if attempts.no_dispatch and family_budget is not None:
                    report_residue_budget(directory, state, family_budget, groups, staged, p.config, writers)
                raise
            result.receipts[stage] = input_hash(directory / stage / "outcomes.json", "repair citation verification")
            actor = read_record(directory / stage / "result.json").get("packet", {}).get("engine")
            for outcome in outcomes.values():
                request = outcome["request"]
                key = request["obligation"]
                if outcome["status"] == "VERIFIED" and writers[key]:
                    require(actor and revisers.can_check(state, actor, writers[key]),
                            f"Missing independent citation verification for {key}")
                by_obligation.setdefault(key, []).append(outcome)
                paths = {"outcomes.json": directory / stage / "outcomes.json"}
                if name := request.get("source"):
                    paths[name] = directory / stage / name.removeprefix("source-")
                source_files.setdefault(key, {}).update(
                    {f"citation-recovery/{stage}/{name}": path for name, path in paths.items()})
        if waiting:
            raise FamilyBudgetPaused(waiting)
        if pack and groups:
            archived_checks = pins.saved_outcomes(directory)
        qualifications = []
        for key, outcomes in by_obligation.items():
            if all(row["status"] == "VERIFIED" for row in outcomes):
                close(key, index[key][1], "citation-verified", "Independent, edition-bound citation verification.")
            elif all(row["status"] in {"unavailable", "VERIFIED"} and row["request"]["kind"] == "bibliography"
                     for row in outcomes):
                for row in outcomes:
                    if row["status"] == "unavailable":
                        qualifications.append(dict(key=row["request"]["key"], status="UNVERIFIABLE",
                                                   checked=row["checked"]))
                close(key, index[key][1], "qualified", "The citation note records the unavailable metadata source.")
            else:
                pending[key] = result.unresolved[key] + "\nCitation verifier: " + repair_batches.dump(outcomes)
                # Preserve the evidence of a failed edition check for the writer.
                result.unresolved[key] = pending[key]

        if qualifications:
            note = settling.citation_note(qualifications, auto=True).replace("# Citation note", "## Citation note", 1)
            section = "## Citation note\n"
            before, marker, after = text.partition(section)
            if marker:
                existing, divider, remainder = after.partition("\n## ")
                additions = [line for line in note.splitlines() if line.startswith("- ") and line not in existing.splitlines()]
                text = before + marker + existing.rstrip() + "\n" + "\n".join(additions) + "\n" + divider + remainder
            else:
                text = text.rstrip() + "\n\n" + note
            result.candidate = stored(directory, f"auto-citation-candidate{suffix}.md", text)

        if not pending or exhausted:
            break
        staged, count = plan_residue()
        budget()
        for batch in staged:
            reply_policy.decide(reply_policy.run_for(attempts), f"auto-repair-batch-{batch.label}", "item",
                                ", ".join(batch.ids), "Repair remaining substantive obligations", calls=1)
        followup = repair_pass(directory, state, current, attempts, staged, preferences, budget, text, number,
                               source_files=source_files, archive=archive, generation=generation,
                               previous=result.finding_writers)
        all_batches.extend(staged)
        for key in pending:
            result.unresolved.pop(key)
        result.unresolved.update(followup.unresolved)
        result.candidate = followup.candidate
        result.verified.update(followup.verified)
        result.coverage.update(followup.coverage)
        result.findings.update(followup.findings)
        result.receipts.update(followup.receipts)
        result.batch_writers.update(followup.batch_writers)
        result.finding_writers = followup.finding_writers
        result.holds = followup.holds
        for key in pending.keys() - followup.verified.keys():
            result.verified.pop(key, None)
            result.coverage.pop(key, None)
        counts.append(len(result.unresolved))
        returns.update(result.unresolved.keys())

    if result.unresolved:
        if convergence:
            raise RepairStalled("The remaining findings have no automatic repair path.", result)
        used = len(attempts.all_records())
        count = len(result.unresolved)
        quote = (f" A separate pass and the remaining review and layout are estimated at "
                 f"{estimate['remaining_calls']} more calls, for {estimate['required_cap']} total."
                 if estimate else "")
        remaining = "1 item still needs work" if count == 1 else f"{count} items still need work"
        raise RunPaused(f"The automatic repair limit has been reached. "
                        f"{remaining}. {used} calls used out of {attempts.call_cap}."
                        + quote + " May I prepare a separately budgeted repair pass, or should I hold this version?")
    return result, all_batches


def report_residue_budget(directory, state, budget, groups, batches, config, writers):
    by_backend = {}
    for stage, group in groups.items():
        if not (directory / stage / "outcomes.json").is_file():
            excluded = repair_routing.source_writers(group, writers)
            _, engine = repair_routing.citation_engine(config, state, excluded)
            by_backend.setdefault(engine["backend"], []).append(stage)
    for backend, sources in by_backend.items():
        ready = min(len(sources), budget.remaining(backend))
        if ready:
            print(f"Ready for {backend.title()} with dispatch enabled: {', '.join(sources[:ready])}, {ready} calls", flush=True)
        if ready < len(sources):
            print(f"Waiting for {backend.title()} budget: {', '.join(sources[ready:])}, {len(sources) - ready} calls", flush=True)
    pending = {}
    for batch in batches:
        stage = f"auto-repair-batch-{batch.label}"
        if not (directory / stage / "result.json").is_file():
            slot = revisers.batch_writer(directory, state, batch.label)
            pending.setdefault(state["slots"][slot]["engine"]["backend"], []).append(stage)
    for author, writers in pending.items():
        waiting = writers[budget.remaining(author):]
        if waiting:
            print(f"Waiting for {author.title()} budget: {', '.join(waiting)}, {len(waiting)} calls", flush=True)


# Only these fixed labels and prompts can be rendered in a preference form.
# Findings, even those referred to the owner by a reader, never supply form text.
DEFAULTS = {
    "title": "Keep the current title.", "audience": "Use the intended reader in the plan.",
    "venue": "Prepare a local release copy.", "version": "Keep the template without a version label.",
    "credits": "Omit optional credit details.", "contact": "Omit a contact line.",
    "companions": "Omit optional companion links.", "heading": "Keep the section in the paper.",
    "wording": "Use plain English.", "presentation": "Use the standard article layout.",
    "length": "Use the planned length.", "literature": "Keep the planned related-work scope.",
}


def owner_form(keys):
    return [{"preference": key, "proposed_default": DEFAULTS[key], "status": "proposed, not confirmed"}
            for key in DEFAULTS if key in keys]


def proposed_preferences(keys):
    return {key: f"proposed, not confirmed: {DEFAULTS[key]}" for key in keys if key in DEFAULTS}


def unconfirmed_preferences(run):
    proposals = read_record(run / "auto/proposed-preferences.json")
    choices = read_record(run / "auto/publication-choices.json")
    return {key: question for key, question in proposals.items() if key not in choices}


def write_preference_form(p, questions, choices):
    pending = questions.keys() - choices.keys()
    if not pending:
        return None
    proposals = unconfirmed_preferences(p.run_dir)
    proposals.update({key: questions[key] for key in pending if key in DEFAULTS})
    stored(p.run_dir, "auto/proposed-preferences.json", json.dumps(proposals))
    path = contained(p.run_dir, p.run_dir / "preferences.json")
    if path.is_file():
        try:
            existing = json.loads(path.read_bytes())
        except ValueError:
            # The owner may be editing the form while this run is resumed.
            existing = None
        if not isinstance(existing, list):
            print(f"Publication preferences: {path}", flush=True)
            return path
        prior = {row.get("preference"): row for row in existing
                 if isinstance(row, dict) and isinstance(row.get("preference"), str)}
    else:
        prior = {}
    form = owner_form((pending | prior.keys()) - choices.keys())
    for row in form:
        key = row["preference"]
        if question := questions.get(key, prior.get(key, {}).get("question")):
            row["question"] = question
        row.update({field: prior[key][field] for field in ("answer", "owner", "date") if field in prior.get(key, {})})
    stored(p.run_dir, path.name, json.dumps(form, indent=2))
    print(f"Publication preferences: {path}", flush=True)
    return path


def dispatch_options(budget, no_dispatch):
    options = budget.options() if budget is not None else []
    if no_dispatch:
        options.append("--no-dispatch")
    return options


def preference_prompt(p, path, cap, budget, no_dispatch):
    command = ["lean-exposition", "auto", p.run_dir.name, "--state-dir", str(p.run_dir.parent),
               "--preferences", str(path), *dispatch_options(budget, no_dispatch)]
    if cap is not None:
        command.extend(["--call-cap", str(cap)])
    return (f"Choose your publication preferences in {path}. Add answer, owner and date "
            f"(YYYY-MM-DD) to each row. To accept a default, copy it into answer.\n\n"
            f"Then run {shlex.join(command)}")


def pending_preferences(directory, state, current):
    pending = {b.removeprefix("Owner decision pending: ") for b in current["blockers"]
               if b.startswith("Owner decision pending: ")}
    safe_ids = {key for issue in current.get("issues", {}).values()
                if issue["state"] == "open" and not issue.get("mathematical_ids") for key in issue["ids"]}
    for n in range(1, state["version"] + 1):
        for row in settling.rules(directory.parent / f"v{n}"):
            if (row["id"] in safe_ids and row["decision"] == "owner-decision"
                    and row["classification"] == "style" and not row.get("contested")
                    and row.get("preference") in DEFAULTS):
                pending.add(row["preference"])
    if state.get("front_matter"):
        pending.difference_update({"title", "version", "credits", "contact"})
    return pending


def series_preferences(p):
    # Standalone runs use the current owner’s explicit choices.
    return {}


def completed_preferences(p, answers_path):
    path = p.run_dir / "auto/publication-choices.json"
    choices = read_record(path)
    if answers_path:
        rows = json.loads(answers_path.read_bytes())
        require(isinstance(rows, list), "Expected the completed preference form")
        for row in rows:
            require(isinstance(row, dict) and row.get("preference") in DEFAULTS and
                    all(isinstance(row.get(k), str) and row[k].strip() for k in ("answer", "owner", "date")),
                    "Each preference needs a listed topic, answer, owner and date")
            choices[row["preference"]] = row
        stored(p.run_dir, "auto/publication-choices.json", json.dumps(choices))
    return choices


def publication_choices_pending(run, state, choices=None):
    if choices is None:
        choices = read_record(run / "auto/publication-choices.json")
    recorded = state.get("publication_choices", {})
    return {key: row for key, row in choices.items()
            if row["answer"].strip() != DEFAULTS[key] and sha(encoded(row)) != recorded.get(key)}


def publication_wording(key, answer):
    if key == "contact":
        answer = re.sub(r"(?i)^add (?:the |a )?contact line(?:\s*:\s*|\s+)", "", answer)
        if answer.startswith(('"', '“')) and answer.endswith(('"', '”')):
            answer = answer[1:-1]
    return answer.strip()


def repair_publication_choices(directory, state, attempts, changes):
    from assembly_edits import apply_edits

    source = settling.source(directory)
    rows = {key: dict(row, wording=publication_wording(key, row["answer"])) for key, row in changes.items()}
    identity = sha(encoded(rows))[:16]
    request = stored(directory, f"publication-answers-{identity}.json", json.dumps(rows, ensure_ascii=False, indent=2))
    files = evidence_files(directory, state) | {"publication-answers.json": request}
    writer = revisers.selected(state)

    def apply(reply):
        text = apply_edits(source, reply["edits"], "revise")
        statement_changes(source, text, {})
        if "contact" in rows:
            require(rows["contact"]["wording"] in text, "The revised manuscript lacks the confirmed contact line.")
        return text

    edits = editorial(directory, state, attempts, f"publication-repair-{identity}", writer,
                      "Apply the owner’s confirmed directions in publication-answers.json. Preserve mathematical "
                      "statements, proofs and unrelated wording. Use the supplied exact wording for literal fields. "
                      "Return a JSON object with edits. Each edit gives the one-based line, the exact old and new "
                      "text for a replacement or the exact after anchor and insert text for an insertion.",
                      files, apply, ("edits",), reply=JSON_OBJECT)
    candidate = stored(directory, f"publication-candidate-{identity}.md", apply(edits))
    checks = verdicts(directory, dict(state, checking_writer=writer), attempts, files | {"candidate.md": candidate},
                      set(rows), f"publication-verify-{identity}",
                      "Compare the frozen manuscript, candidate and publication-answers.json. Verify only if "
                      "the candidate implements each confirmed answer and preserves the mathematics.",
                      math_ids=set())
    if problems := failures(checks):
        raise RunPaused("Publication preference repair still needs verification. " + "; ".join(problems.values()))
    return candidate


def preference_amendment(p, directory, prefs, choices):
    if not owner.enabled(p.plan):
        return None
    digest = read_record(directory / "round.json").get("owner_decisions", p.plan["owner_decisions"])
    previous = owner.load(p.run_dir, digest)
    answers = {}
    for key, item in choices.items():
        wording = publication_wording(key, item["answer"])
        if key not in owner.QUESTIONS or previous["answers"].get(key, {}).get("wording") == wording:
            continue
        value = wording
        if value == DEFAULTS[key]:
            # A direction such as "Keep the current title" authorizes no new
            # literal front-matter text or documentary attestation.
            value = "omit"
        answers[key] = dict(owner=item["owner"], value=value, wording=wording,
                            date=item["date"], basis="Completed publication preference form")
    if not answers:
        return None
    rows = [dict(id=key, status="answered", uses=["draft", "revision", "review"], **row)
            for key, row in answers.items()]
    form = dict(schema=1, supersedes=digest, series=[], papers={p.plan["root"]: rows})
    raw = json.dumps(form, ensure_ascii=False)
    owner.prepare(raw.encode(), p.plan["root"], previous)
    return stored(p.run_dir / "auto", "amendment.json", raw)


def cost_question(p, used, cap, jobs, stage):
    from citation_inventory import edition_calls
    from layout_stage import PENDING
    from model_config import BACKEND_FAMILIES

    def family(engine):
        return engine["family"] if isinstance(engine, dict) else engine.family

    if stage is None:
        job = jobs[0]
        stage = {
            "adjudicate": "Adjudication", "delta": "Repair delta", "release-layout": "LaTeX layout",
        }.get(job.grader or job.step, job.grader or job.step)
        for prefix, label in (("layout-abstract", "Independent abstract check"),
                              ("auto-repair", "Manuscript repair"),
                              ("auto-verify", "Independent repair check"),
                              ("collateral", "Collateral check")):
            if stage.startswith(prefix):
                stage = label
                break
    immediate = Counter(family(job.engine) for job in jobs)
    remaining = Counter()
    for model, count in immediate.items():
        remaining[stage, model] += count

    root = evidence_root(p.run_dir / "release-review", p.plan)
    rounds = sorted(root.glob("v*/round.json"), key=lambda path: int(path.parent.name[1:]))
    saved = rounds[-1] if rounds else None
    state = read_record(saved) if saved else {"slots": panel(p.config)}
    slots = state["slots"]
    if override := getattr(p, "reviser_slot", None):
        state = dict(state, reviser_slot=override, forced_reviser=override)

    def add(name, engine, count=1, *, quote=remaining):
        if count:
            quote[name, family(engine)] += count

    def readers(label, pending, *, quote=remaining):
        for slot in pending:
            add(label, slot["engine"], quote=quote)

    def revision(quote, directory, *, repair=True, verify=True, collateral=True):
        writer = revisers.selected(state)
        for job in jobs:
            if (job.grader or "").startswith("auto-repair-batch-"):
                writer = revisers.batch_writer(directory, state, job.grader.removeprefix("auto-repair-batch-").removesuffix("-followup"))
                break
        if repair:
            add("Manuscript repair", slots[writer]["engine"], quote=quote)
        if verify:
            add("Independent repair check", slots[checker(dict(state, reviser_slot=writer))]["engine"], quote=quote)
        if collateral and "collateral-check" in state.get("review_workflow", {}).get("features", []):
            authors = {writer}
            if not repair:
                for path in directory.glob("auto-repair-batch-*/result.json"):
                    if not path.parent.name.endswith("-followup"):
                        authors.add(revisers.batch_writer(directory, state, path.parent.name.removeprefix("auto-repair-batch-")))
            for actor in sorted(authors):
                add("Collateral check", slots[checker(dict(state, reviser_slot=actor))]["engine"], quote=quote)
        readers("Revised manuscript readers", slots.values(), quote=quote)
        add("Revised manuscript adjudication", slots["journal-1"]["engine"], quote=quote)
        add("Repair delta", slots["adversarial-2"]["engine"], quote=quote)
        editions = read_record(directory / "verify-citations/editions.json")
        add("Revised citations if all resolved editions need checking", p.config.settings("lit"),
            edition_calls(len(set(editions.values()) - {None})), quote=quote)

    conditional = Counter()

    if saved:
        directory = saved.parent
        current = read_record(directory / "disposition.json")
        if not current:
            if stage.startswith("Citation verification") or stage == "release-citations":
                readers("Release readers", [slot for slot in slots.values() if slot["status"] != "complete"])
            if not (directory / "adjudicate/result.json").is_file() and all(job.grader != "adjudicate" for job in jobs):
                add("Adjudication", slots["journal-1"]["engine"])
            if state["version"] > 1 and not (directory / "delta/result.json").is_file() and all(job.grader != "delta" for job in jobs):
                add("Repair delta", slots["adversarial-2"]["engine"])
        held = current.get("status") == "held" and any(
            blocker != PENDING for blocker in current.get("blockers", []))
        graders = tuple(job.grader or "" for job in jobs)
        if held and any(name.startswith(("auto-repair", "auto-verify", "collateral")) for name in graders):
            revision(remaining, directory, repair=False,
                     verify=any(name.startswith("auto-repair") for name in graders),
                     collateral=not any(name.startswith("collateral") for name in graders))
        elif (not current and (state["review_workflow"].get("max_rounds") is None
                               or state["version"] < state["review_workflow"]["max_rounds"])
              and any("\nRecommendation: revise\n" in report.read_text()
                      or "\nRecommendation: reject\n" in report.read_text()
                      for report in directory.glob("*/report.md")
                      if report.parent.name in slots and slots[report.parent.name]["status"] == "complete")):
            revision(conditional, directory)
    else:
        forecast = read_record(p.run_dir / "estimate.json").get("jobs", [])
        by_job = {job["job"]: job for job in forecast}
        batch = max((by_job.get(job.name, {}).get("batch", 0) for job in jobs), default=0)
        for job in forecast:
            if job.get("batch", 0) > batch and job["calls"][0]:
                add(job["role"], {"family": BACKEND_FAMILIES.get(job["backend"], job["backend"])}, job["calls"][0])
        readers("Release readers", slots.values())
        add("Adjudication", slots["journal-1"]["engine"])

    if p.plan.get("release_layout") == "required" and not any((job.grader or "").startswith("layout-abstract") for job in jobs):
        if all(job.step != "release-layout" for job in jobs):
            add("LaTeX layout", p.config.settings("writer"))
        if state.get("auto_review", getattr(p, "auto_review", False)):
            add("Independent abstract check", slots[checker(state)]["engine"])
    def detail(quote):
        return "\n".join(f"- {name} ({model}) · {count}" for (name, model), count in quote.items())

    projected = sum(remaining.values())
    revised = projected + sum(conditional.values())
    extra = (f"\n\nIf adjudication requires one revision, allow up to {revised} calls before retries."
             f" That adds these stages.\n\n{detail(conditional)}") if conditional else ""
    available = max(0, cap - used)
    return (f"The run has spent {used} calls. The next stage is {stage.lower()}. "
            f"It needs {len(jobs)} {'call' if len(jobs) == 1 else 'calls'} before it can start. "
            f"The current cap leaves {available} available.\n\n"
            f"If the remaining checks pass, {projected} more calls will bring the reviewed manuscript "
            f"to your release decision.\n\n{detail(remaining)}{extra}\n\n"
            "Additional revisions, newly cited sources and validation retries can add calls.\n\n"
            f"May I raise the total call cap to {used + revised} to continue toward the owner release decision?")


def reuse_checked_citations(p, gate):
    """Authenticate the finished citation recheck before continuing at credits."""
    from run_pipeline import ASSEMBLY

    stage = p.config.folder("citefinal-recheck")
    record = read_record(stage / "step-manifest.json")
    outputs = record.get("outputs", {})
    names = [name for name in outputs if ASSEMBLY.fullmatch(name)]
    require(len(names) == 1 and not (stage / ".incomplete").exists(),
            "No completed citation recheck is saved. Resume drafting before credits.")
    for name, digest in outputs.items():
        require(Path(name).name == name and input_hash(stage / name, "citation recheck") == digest,
                f"The saved citation recheck output changed: {name}")
    require(gate.get("status") in {"passed", "max-rounds", "overridden", "editorial-incomplete", "reader-incomplete"},
            "The saved draft gate is incomplete or has a mathematical finding.")
    terminal = p.run_dir / "auto/gate"
    gated = p.fixed_assembly(gate) or p.assembly("gate")
    p.auto_gate_draft = terminal / gated.name
    before = p.auto_gate_draft if p.auto_gate_draft.is_file() else gated
    original_check = read_record(p.config.folder("citefinal") / "step-manifest.json")
    require(original_check.get("inputs", {}).get(f"previous/{before.name}") == input_hash(before, "citefinal"),
            "The saved gated manuscript differs from the input to citation review.")
    p.auto_gate_draft = before
    p.optional_cut_qualification = (terminal / "optional-layout.txt") if (terminal / "optional-layout.txt").is_file() else None
    p.reuse_citefinal_recheck = True


def drive(p, args):
    from attempts import DISPATCH_DENIED
    token = DISPATCH_DENIED.set(args.no_dispatch)
    stop = p.run_dir / "STOP.md"
    root = p.run_dir / "release-review"
    last_disposition = {}
    cap = args.call_cap
    seen_version = same_round = 0

    def stop_review(note, reason=None):
        if last_disposition and (reason or settling.converging(p.plan) or settling.accepting(p.plan)):
            publish(p.run_dir, p.run_dir / "ISSUES.md", settling.issues_md(root, last_disposition, reason).encode())
        publish(p.run_dir, stop, note.encode())

    def stop_for_convergence(reason):
        command = getattr(p, "resume_command", "")
        resume = f" After addressing the open findings, run {command}." if command else ""
        stop_review(f"# Review stopped: not converging\n\nConvergence stopped. {reason} See ISSUES.md.{resume}\n", reason)
        print(f"Convergence stopped. {reason}", flush=True)

    def retain_review(trigger, error):
        from operational_issues import record
        record(p.run_dir, trigger, str(error))
        stop_review("# Review work saved\n\nThe checked manuscript and available reports were kept. See ISSUES.md.\n")
        print("The manuscript and reports were saved. See ISSUES.md for the remaining checks.", flush=True)

    try:
        require(settling.enabled(p.plan), "Automatic review requires a policy-7 plan.")
        current_root = p.run_dir / "release-review"
        root = evidence_root(current_root, p.plan)
        p.auto_review = True
        p.cost_question = lambda used, cap, jobs, stage: cost_question(p, used, cap, jobs, stage)
        p.refresh_budgets()
        cap = p.plan.get("call_cap", cap)
        choices = completed_preferences(p, args.preferences)
        prefs = series_preferences(p)
        presentation = prefs | {key: row["answer"] for key, row in choices.items()}
        p.publication_preferences = presentation
        source_record = p.run_dir / "auto/source.json"
        saved_pdf = read_record(source_record)
        pdf = args.source_pdf or (Path(saved_pdf["path"]) if saved_pdf else
                                  p.config.archive / "paper.pdf" if prefs else None)
        if pdf and not (root / "v1/round.json").exists():
            pdf = pdf.resolve()
            record = dict(path=str(pdf), sha256=input_hash(pdf, "source paper"))
            require(not saved_pdf or record == saved_pdf, "The pinned source paper changed on resume")
            stored(p.run_dir, "auto/source.json", json.dumps(record))
        kwargs = {}
        if args.no_dispatch:
            print(f"Dispatch disabled. {len(review_attempts(p).all_records())} prior calls. "
                  f"Call cap: {cap if cap is not None else 'unlimited'}.")
        if not (root / "v1/round.json").exists():
            amendment = preference_amendment(p, root / "v1", prefs, choices)
            if amendment:
                previous = owner.load(p.run_dir, p.plan["owner_decisions"])
                p.auto_decisions = owner.prepare(amendment.read_bytes(), p.plan["root"], previous)
                kwargs["amend"] = amendment
            if args.manuscript:
                kwargs["manuscript"] = args.manuscript
            elif getattr(args, "resume_after_citefinal", False):
                reuse_checked_citations(p, p.gate_status())
                p.upgrade_drafting = True
                p.run(["credits"])
            else:
                gate = p.gate_status()
                if gate.get("status") not in {"passed", "max-rounds", "math-error", "overridden", "editorial-incomplete", "reader-incomplete"}:
                    steps = [s for s in p.config.steps if s not in {"citefinal", "citefinal-recheck", "credits",
                                                                     "paper", "papercheck", "paperfix", "grade", "grade-keys"}]
                    p.run(steps)
                    gate = p.gate_status()
                p.upgrade_drafting = True
                p.auto_gate_draft = close_gate(p, gate, pdf)
                p.run(["citefinal", "citefinal-recheck", "credits"])
            if pdf:
                kwargs["source_pdf"] = pdf
            if presentation:
                kwargs["focus"] = stored(p.run_dir / "auto", "series-focus.md",
                                         "\n".join(presentation.values()) + "\n" + ABSTRACT)
        while True:
            review(p, **kwargs)
            kwargs = {}
            root = evidence_root(current_root, p.plan)
            current = checked_disposition(root)
            if settling.converging(p.plan):
                latest = max((int(path.parent.name[1:]) for path in root.glob("v*/round.json")), default=1)
                if not current or current["version"] < latest:
                    raise RunPaused(f"Review v{latest} is incomplete. Resume the frozen round before repairing the draft.")
            require(current is not None, "Review did not produce a disposition")
            last_disposition = current
            if settling.converging(p.plan):
                same_round = same_round + 1 if current["version"] == seen_version else 0
                seen_version = current["version"]
            from review_parking import would_park
            if would_park(current) and not current.get("unreadable_readers"):
                if same_round >= 2:
                    stop_for_convergence(f"Review v{seen_version} was unchanged after two automatic attempts.")
                    return
                if current.get("evidence_generation") and getattr(p, "continue_editorial", False):
                    retain_review("Review evidence missing after retry", "The saved citation or report checks remain incomplete.")
                    return
                require(not current.get("evidence_generation"), "Evidence retry still lacks verification.")
                kwargs = dict(retry_evidence=True)
                continue
            if not any(b.startswith("layout/") for b in current["blockers"]):
                try:
                    finish_review(p, None)
                except (ValidationFailure, LayoutFindings) as error:
                    retain_review("Release layout", error)
                    return
                current = checked_disposition(root)
                last_disposition = current
            directory = root / f"v{current['version']}"
            state = read_record(directory / "round.json")
            if override := getattr(p, "reviser_slot", None):
                state = dict(state, reviser_slot=revisers.selected(state, override), forced_reviser=override)
            reviewed = current
            unavailable = {name for name, slot in state.get("slots", {}).items() if slot.get("unavailable")}
            unreadable_gate = {"v1/internal/" + key for key in state.get("internal_gate", {}).get("open_findings", {})
                               if key.endswith("/ReaderUnreadable")}
            missing_reports = unreadable_gate | {f"{directory.name}/{name}/{kind}" for name in unavailable
                                                 for kind in ("unreadable-reply", "proof-verdict", "report-format")}
            if missing_reports:
                def missing_report(blocker):
                    key = blocker.removeprefix("Contested mathematics: ").partition(":")[0]
                    return (key in missing_reports or key in unavailable
                            or unavailable and blocker == "Release gates incomplete for this manuscript")

                available = [blocker for blocker in current["blockers"] if not missing_report(blocker)]
                if not available:
                    retain_review("Independent review incomplete", "reader reply unreadable; gate not passed")
                    return
                current = dict(current, blockers=available,
                               obligations=[row for row in current.get("obligations", ()) if row["blocker"] in available],
                               issues={key: row for key, row in current.get("issues", {}).items()
                                       if not missing_reports.intersection(row["ids"])})
            if current["status"] == "ready for owner" and not state.get("auto_review"):
                files = evidence_files(directory, state)
                for key in current.get("layout", {}).get("artifacts", {}):
                    if key.endswith("/paper.tex"):
                        files["layout.tex"] = root / key
                rows = verdicts(directory, state, review_attempts(p), files, {"abstract", "citation-attributions"},
                                "auto-readiness", ABSTRACT + " Compare layout.tex too when supplied. Require "
                                "secondary attribution or removal of unsupported claims.")
                if problems := failures(rows):
                    current = dict(current, status="held", blockers=[f"{k}: {v}" for k, v in problems.items()])
            last_disposition = current
            changes = publication_choices_pending(p.run_dir, state, choices)
            change_blockers = {f"Owner decision pending: {key}" for key in changes}
            if changes and all(blocker in change_blockers for blocker in current["blockers"]):
                if same_round >= 2:
                    stop_for_convergence(f"Review v{seen_version} was unchanged after two automatic attempts.")
                    return
                limit = state["review_workflow"].get("max_rounds")
                require(limit is None or state["version"] < limit,
                        f"Review round limit ({limit}) reached. The confirmed publication changes still need review.")
                with p.run_lock():
                    if checked_disposition(root) != reviewed:
                        continue
                    amendment = preference_amendment(p, directory, prefs, changes)
                    revised = repair_publication_choices(directory, state, review_attempts(p), changes)
                p.auto_verdict = None
                kwargs = dict(revision=revised, amend=amendment, resume_after_repair=True,
                              publication_choices={key: sha(encoded(row)) for key, row in changes.items()})
                continue
            if current["status"] == "ready for owner":
                pending = unconfirmed_preferences(p.run_dir)
                if path := write_preference_form(p, pending, choices):
                    raise RunPaused(preference_prompt(p, path, cap, p.family_budget, args.no_dispatch))
                layout = current.get("layout", {})
                result = "The reviewed manuscript is ready for your release decision."
                if layout.get("status") == "passed":
                    pdf_name = next(k for k in layout["artifacts"] if k.endswith("paper.pdf"))
                    result += f" Open the compiled PDF at {root / pdf_name}."
                from release_review import reader_reply_summary
                stop_review("# Ready for owner\n\n" + result + "\n"
                            + reader_reply_summary(directory, relative_to=p.run_dir))
                print("Ready for owner", flush=True)
                return
            if current.get("owner_items") and not current["blockers"]:
                questions = {row["topic"]: row["detail"] for row in current["owner_items"] if row["topic"] in DEFAULTS}
                if path := write_preference_form(p, questions, choices):
                    raise RunPaused(preference_prompt(p, path, cap, p.family_budget, args.no_dispatch))
                retain_review("Owner wording pending", "Complete the pending owner decisions before release.")
                return
            if same_round >= 2:
                stop_for_convergence(f"Review v{seen_version} was unchanged after two automatic attempts.")
                return
            pending = pending_preferences(directory, state, current)
            previous = owner.load(p.run_dir, state["owner_decisions"]) if owner.enabled(state) else {"answers": {}}
            answers = {key: row["wording"] for key, row in previous["answers"].items() if row["status"] == "answered"}
            applied_choices = {key: row for key, row in choices.items() if key not in changes}
            amendment = preference_amendment(p, directory, prefs, applied_choices) if pending else None
            snapshot = None
            if amendment:
                snapshot = owner.prepare(amendment.read_bytes(), p.plan["root"], previous)
                answers.update({key: row["wording"] for key, row in snapshot["answers"].items() if row["status"] == "answered"})
            pending -= presentation.keys() | answers.keys()
            deferred = proposed_preferences(pending)
            owner_blocks = {f"Owner decision pending: {key}" for key in deferred | answers | presentation}
            current = dict(current, blockers=[b for b in current["blockers"] if b not in owner_blocks],
                           obligations=[r for r in current.get("obligations", []) if r["blocker"] not in owner_blocks])
            path = write_preference_form(p, dict.fromkeys(pending), choices)
            if path and (pending - deferred.keys() or (not current["blockers"] and not amendment)):
                raise RunPaused(preference_prompt(p, path, cap, p.family_budget, args.no_dispatch))
            if reason := settling.not_converging(root, current["version"], current):
                obligations = current.get("obligations", ())
                if (getattr(p, "continue_editorial", False) and obligations
                        and all(row["category"] in {"E", "layout"} for row in obligations)):
                    retain_review("Unresolved editorial findings", reason)
                    return
                stop_for_convergence(reason)
                return
            limit = state["review_workflow"].get("max_rounds")
            require(limit is None or state["version"] < limit, f"The {limit} approved review rounds have been used. A further revision would need at least "
                    f"{len(state['slots']) + 5} calls for repair, verification and review. Hold this version.")
            with p.run_lock():
                if checked_disposition(root) != reviewed:
                    continue
                attempts = review_attempts(p)
                from review_revision import concordance_failures
                findings = {} if settling.accepting(state) else concordance_failures(directory)
                side, not_located = (repair_concordance(directory, state, attempts, p.config.archive, findings)
                                     if findings else (None, ()))
                if findings:
                    current = dict(current, blockers=[b for b in current["blockers"] if b.partition(": ")[0] not in findings],
                                   obligations=[r for r in current.get("obligations", []) if r["id"] not in findings])
                p.auto_verdict = None
                document_limitations = settling.DOCUMENT_LIMITATIONS in current["blockers"]
                if document_limitations:
                    current = dict(current,
                                   blockers=[b for b in current["blockers"] if b != settling.DOCUMENT_LIMITATIONS],
                                   obligations=[r for r in current.get("obligations", [])
                                                if r["blocker"] != settling.DOCUMENT_LIMITATIONS])
                if not current["blockers"] and document_limitations:
                    candidate = stored(directory, "auto-candidate-limitations.md",
                                       settling.with_limitations(settling.source(directory), current.get("accepted", ())))
                elif not current["blockers"]:
                    candidate = directory / "inputs/manuscript.md"
                else:
                    saved_plan = read_record(directory / "auto-repair-plan.json")
                    base, prior_checks = repair_base(directory, attempts)
                    basis = dict(source=base.read_text(), prior_checks=prior_checks) if base else {}
                    batches, count = repair_batches.plan(directory, state, current, **basis)
                    exemptions, citation_only, first_fetches = {}, {}, ()
                    omitted = saved_plan.get("omitted", [])
                    if not saved_plan or saved_plan.get("complete_packets"):
                        original = (repair_batches.plan(directory, state, current, ignore_saved=True, **basis)[0]
                                    if omitted else batches)
                        exemptions, citation_only = initial_routes(directory, state, current, original)
                        omitted = sorted(exemptions.keys() | citation_only.keys())
                        if omitted and not saved_plan:
                            batches, count = repair_batches.plan(directory, state, current, omit=omitted, **basis)
                        if exemptions:
                            stored(directory, "auto-template-exemptions.json", repair_batches.dump(exemptions))
                            write_preference_form(p, {route["preference"]: route["reason"] for item in exemptions.values()
                                                     if (route := item["route"])["preference"]}, choices)
                        groups = repair_routing.citation_groups({key: tup[2] for key, tup in citation_only.items()})
                        first_fetches = tuple(f"auto-citation-r2-{n:03d}" for n, _ in enumerate(groups, 1))
                    def check_budget():
                        repair_budget(p, directory, state, attempts, batches, count, omitted=omitted,
                                      fetch_stages=first_fetches)
                    check_budget()
                    candidate, p.auto_verdict = repair(directory, state, current, attempts, batches,
                                                       deferred | presentation | answers, check_budget, pipeline=p,
                                                       choices=choices, exemptions=exemptions, citation_only=citation_only,
                                                       concordance_changed=side is not None,
                                                       **({"base": base} if base else {}))
            if snapshot and snapshot["answers"].get("credits", {}).get("status") == "answered":
                raw = candidate.read_text()
                original_credits = owner.credits(previous)
                if raw.startswith(original_credits):
                    candidate = stored(directory, "auto-candidate-confirmed-credits.md",
                                       owner.credits(snapshot) + raw[len(original_credits):])
            kwargs = dict(revision=candidate, revision_concordance=side, concordance_not_located=not_located,
                          resume_after_repair=True, amend=amendment)
    except RepairStalled as error:
        last_disposition = dict(last_disposition, status="held",
                                blockers=[f"{key}: {reason}" for key, reason in error.open_findings.items()])
        stop_for_convergence(str(error).removeprefix("Convergence stopped. "))
    except reply_policy.UnresolvedReviewFinding as error:
        from operational_issues import record
        record(p.run_dir, "Open review finding", error)
        stop_review("# Review held\n\nA reader or checker reported a possible proof problem. See ISSUES.md.\n", str(error))
        raise
    except (ValidationFailure, ReaderValidationError) as error:
        if not getattr(p, "continue_editorial", False):
            raise
        retain_review("Unusable review reply", error)
    except (PipelineError, OSError, ValueError, KeyError) as error:
        used = len(Attempts(p.run_dir, p.plan["cone_nodes"], cap).records())
        spent = f"{used} calls used" + (f" out of {cap}" if cap is not None else "")
        note = f"# Work paused\n\n{spent}.\n\n"
        if "MATH-ERROR" in str(error):
            note += "The tool found a gap in the root theorem or its proof. Hold the paper from release.\n\n"
        elif args.no_dispatch:
            note += "Dispatch is disabled. The next provider step is pending.\n\n"
        if not args.no_dispatch and "exceeds call cap" in str(error):
            match = re.search(r"(\d+) prior calls \+ (\d+) pending", str(error))
            needed = int(match[2]) if match else 1
            cap = used + needed
            command = ["lean-exposition", "auto", p.run_dir.name, "--state-dir", str(p.run_dir.parent),
                       "--call-cap", str(cap), *dispatch_options(p.family_budget, args.no_dispatch)]
            note += (f"The next pending batch needs {needed} calls to continue checking the paper. "
                     f"If you approve a total of {cap}, run {shlex.join(command)}.\n\n")
        if isinstance(error, RunPaused) or args.no_dispatch or "approved" in str(error):
            note += str(error) + "\n"
        else:
            diagnostic = p.run_dir / "auto-diagnostic.txt"
            diagnostics = diagnostic.read_text() if diagnostic.exists() else ""
            details = stored(p.run_dir, "auto-diagnostic.txt", diagnostics + str(error) + "\n")
            note += f"Hold this version from release. The tool recorded the failed check in {details.name}.\n"
        stop_review(note)
        raise
    finally:
        DISPATCH_DENIED.reset(token)
