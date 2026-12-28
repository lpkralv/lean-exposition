"""Check manuscript claims against the staged proof and literature evidence."""

from bisect import bisect_right
from collections import Counter
from dataclasses import asdict, dataclass, replace
import json
import re
import subprocess

from manuscript_layout import formulas, markup
from model_json import encodable_reply, manuscript_edit_error, parse_model_json
from packet_prompt import JSON_OBJECT, with_manifest
from reply_policy import UnusableReply


MAX_ITEMS = 100
VERDICTS = {"supported", "false", "unsupported", "no claim"}
FINDING_PREFIX = "NewClaim"


@dataclass(frozen=True)
class Claim:
    id: str
    kind: str
    start: int
    end: int
    first: int
    last: int
    text: str

    @property
    def key(self):
        from statement_invariance import unquote
        return self.kind, " ".join(unquote(self.text).split())


def table_rows(text, visible=None):
    """Return spans of pipe table rows, omitting Markdown's separator."""
    from run_pipeline import PIPE_TABLE
    from statement_invariance import QUOTE_PREFIX

    if visible is None:
        visible = QUOTE_PREFIX.sub(lambda m: " " * len(m[0]), markup(text))
    for table in PIPE_TABLE.finditer(visible):
        start = table.start()
        for index, line in enumerate(table[0].splitlines(keepends=True)):
            end = start + len(line.rstrip("\r\n"))
            if index != 1:
                yield start, end
            start += len(line)


def manuscript_claims(text, *, prefix="C", footnote_boundaries=False):
    from run_pipeline import draft_sentence_spans, whitespace_mask
    from statement_invariance import QUOTE_PREFIX

    unquoted = QUOTE_PREFIX.sub(lambda m: whitespace_mask(m[0]), text)
    visible = markup(unquoted)
    displays = [span for span in formulas(visible) if not span.inline]
    prose = unquoted
    for span in reversed(displays):
        prose = prose[:span.start] + whitespace_mask(prose[span.start:span.end]) + prose[span.end:]
    spans = [*((a, b, "sentence") for a, b in draft_sentence_spans(prose, footnote_boundaries=footnote_boundaries)),
             *((a, b, "table row") for a, b in table_rows(text, visible)),
             *((span.start, span.end, "display") for span in displays)]
    newlines = [m.start() for m in re.finditer("\n", text)]
    for n, (start, end, kind) in enumerate(sorted(spans), 1):
        value = text[start:end]
        if value.strip():
            yield Claim(f"{prefix}{n}", kind, start, end, bisect_right(newlines, start) + 1,
                        bisect_right(newlines, end - 1) + 1, value)


def new_claims(before, after):
    present = {item.key for item in manuscript_claims(before)}
    return [item for item in manuscript_claims(after) if item.key not in present]


def scoped_claims(before, after, *, first_round=False, supported=(), prefix="C"):
    from manuscript_layout import example_inventory
    from run_pipeline import reference_ranges, required_passages

    present = Counter(item.key for item in manuscript_claims(before, footnote_boundaries=True))
    references = list(reference_ranges(after))
    passages = []
    if first_round:
        _, examples = example_inventory(after, require_calculation=False)
        passages = required_passages(after) + examples
    for item in manuscript_claims(after, prefix=prefix, footnote_boundaries=True):
        old = present[item.key] > 0
        present[item.key] -= 1
        # The citation checks own the bibliography.
        if any(start <= item.start < end for start, end in references):
            continue
        if (item.kind, item.text) not in supported and (
                not old or any(item.start < end and start < item.end for start, end in passages)):
            yield item


def claim_batches(items):
    batch = []
    for item in items:
        batch.append(item)
        if len(batch) == MAX_ITEMS:
            yield batch
            batch = []
    if batch:
        yield batch


def packet_item(item):
    return dict(id=item.id, kind=item.kind, first=item.first, last=item.last, text=item.text)


def verdicts(reply, claims):
    raw = encodable_reply(parse_model_json(
        reply, repair_latex=True, expected_fields={"verdicts", "id", "status", "evidence"}))
    if not isinstance(raw, dict) or not isinstance(raw.get("verdicts"), list):
        return {}
    allowed = {item.id for item in claims}
    rows, duplicates = {}, set()
    for row in raw["verdicts"]:
        if not isinstance(row, dict):
            continue
        ident, status, evidence = (row.get(key) for key in ("id", "status", "evidence"))
        if (isinstance(ident, str) and ident in allowed and isinstance(status, str)
                and status in VERDICTS and isinstance(evidence, str) and evidence.strip()):
            if ident in rows:
                duplicates.add(ident)
            rows[ident] = (status, evidence.strip())
    return {key: value for key, value in rows.items() if key not in duplicates}


def replacements(reply, claims):
    raw = parse_model_json(reply)
    if not isinstance(raw, dict) or not isinstance(raw.get("edits"), list):
        return {}
    wanted = {item.id: item for item in claims}
    edits, duplicates = {}, set()
    for row in raw["edits"]:
        if not isinstance(row, dict):
            continue
        ident, replacement = row.get("id"), row.get("replacement")
        if isinstance(ident, str) and ident in wanted and isinstance(replacement, str):
            if ident in edits:
                duplicates.add(ident)
            edits[ident] = replacement
    return {key: value for key, value in edits.items()
            if key not in duplicates and not manuscript_edit_error(wanted[key].text, value)}


def issues(claims, decisions):
    return [(item, *decisions.get(item.id, ("unchecked", "The checker supplied no usable ruling.")))
            for item in claims if decisions.get(item.id, ("unchecked",))[0]
            not in {"supported", "no claim"}]


def apply_repairs(draft, findings, edits):
    """Apply only disjoint replacements of findings with adverse rulings."""
    selected = [item for item, status, _ in findings if status != "unchecked"
                and item.id in edits and edits[item.id] != item.text
                and not manuscript_edit_error(draft, edits[item.id], (item.start, item.end))]
    # Duplicate or overlapping requests must stay visible for the gate.
    selected = [item for item in selected if not any(other.id != item.id
                and item.start < other.end and other.start < item.end for other in selected)]
    candidate, repairs, delta = [], {}, 0
    end = 0
    for item in sorted(selected, key=lambda claim: claim.start):
        replacement = edits[item.id]
        start = item.start + delta
        candidate += [draft[end:item.start], replacement]
        repairs[item.id] = (start, start + len(replacement))
        end = item.end
        delta += len(replacement) - len(item.text)
    return "".join(candidate) + draft[end:], repairs, selected


def run(driver, job, manifest, *, force=False):
    from run_pipeline import (CONCORDANCE, TASKS, PipelineError, ProviderFailure, claude_final, codex_final,
                              input_hash, read_record, readonly_snapshot)
    from rewrite_guard import check_rewrite

    phase = job.grader
    enhanced = driver.config.hardest_step_checks
    gatefix = phase == "gatefix"
    citefinal = phase == "citefinal"
    supported = set()
    for _, dest in job.inputs:
        if dest.startswith("claim-history/"):
            supported.update(map(tuple, read_record(job.folder / dest).get("supported", [])))

    draft = (job.folder / job.inputs[-1][1]).read_text(encoding="utf-8")
    original = (job.folder / "revised.md").read_text(encoding="utf-8")
    staged_evidence = [(job.folder / dest, dest) for _, dest in job.inputs[:-1]
                       if dest not in {"revised.md", f"previous/{CONCORDANCE}"}
                       and not dest.startswith("claim-history/")]

    def request(name, text, items, packet, prompt, parse, *, cached_only=False):
        folder = job.folder / name
        generated = (("manuscript.md", text), ("claims.json", json.dumps(packet, ensure_ascii=False, indent=2)))
        worker = replace(job, folder=folder, cwd=folder, grader=name, write=False, inputs=tuple(staged_evidence),
                         outputs=(), generated=generated, prompt=prompt)
        fingerprint = driver.fingerprint(worker)
        receipt = folder / "reply.json"
        saved = read_record(receipt)
        def interpret(reply):
            try:
                return parse(reply, items)
            except (ValueError, UnicodeError):
                return {}

        if not force and saved.get("fingerprint") == fingerprint["fingerprint"]:
            return interpret(saved.get("reply", ""))
        if cached_only:
            return {}
        driver.admit_batch([worker])
        driver.stage(worker, {})
        if not enhanced:
            worker.task.write_text(with_manifest(prompt, ["manuscript.md", "claims.json",
                                   *(dest for _, dest in staged_evidence)], reply=JSON_OBJECT), encoding="utf-8")
        for path in (worker.log, worker.response, receipt):
            driver.check_write_path(path)
            path.unlink(missing_ok=True)
        snapshot = readonly_snapshot(worker)
        try:
            code = driver.dispatch(worker, driver.claimcheck_blocked_paths(), [])
            if code:
                raise ProviderFailure(f"provider exited {code}")
            log = worker.log.read_text(encoding="utf-8", errors="replace") if worker.log.is_file() else ""
            reply = (claude_final(worker, log) if worker.engine.backend == "claude" else
                     codex_final(log) if worker.engine.backend == "codex" else
                     worker.response.read_text(encoding="utf-8"))
        except (ProviderFailure, UnusableReply, OSError, subprocess.TimeoutExpired) as error:
            driver.log_gate(f"{worker.name}: WARNING: {error}; no usable reply")
            reply = ""
        if readonly_snapshot(worker) != snapshot:
            raise PipelineError(f"{worker.name}: read-only checker changed undeclared files")
        result = interpret(reply)
        # An empty reply means the call failed, so a resumed run asks again.
        if result or enhanced and reply:
            receipt.write_text(json.dumps({"fingerprint": fingerprint["fingerprint"], "reply": reply}) + "\n",
                               encoding="utf-8")
        return result

    def numbered(text):
        return "".join(f"{n} | {line}" for n, line in enumerate(text.splitlines(keepends=True), 1))

    def check(text, claims, round_number):
        decisions = {}
        retry_prompt = job.prompt + "\nThis is a retry. Give verdicts only for the IDs in this packet.\n"
        for index, batch in enumerate(claim_batches(claims), 1):
            name = f"round-{round_number}/check-{index:03d}"
            packet = [packet_item(item) for item in batch]
            # If the first call failed and its full retry completed, resume at
            # that retry without dispatching the failed call again.
            rows = request(name + "-retry", text, batch, packet, retry_prompt, verdicts, cached_only=True)
            if not rows:
                rows = request(name, text, batch, packet, job.prompt, verdicts)
                missing = [item for item in batch if item.id not in rows]
                if missing:
                    rows.update(request(name + "-retry", text, missing, [packet_item(item) for item in missing],
                                        retry_prompt, verdicts))
            decisions.update(rows)
        if enhanced:
            supported.update((item.kind, item.text) for item in claims
                             if decisions.get(item.id, (None,))[0] == "supported")
        return decisions

    prefix = f"G{job.gate_round}C" if gatefix else "FinalC" if citefinal else "C"
    first = (list(scoped_claims(original, draft, first_round=not phase, supported=supported, prefix=prefix))
             if enhanced else new_claims(original, draft))
    numbered_draft = numbered(draft)
    findings = issues(first, check(numbered_draft, first, 1))
    adverse = {item.id: (status, evidence) for item, status, evidence in findings if status != "unchecked" and not gatefix}
    edits = {}
    repair_prompt = (TASKS / "claimcheck-repair.md").read_text(encoding="utf-8")
    if citefinal:
        repair_prompt += ("\nMake one pass. Correct the specific claim using the staged notes. "
                          "Keep the paper’s citation and dagger convention. "
                          "Use only sources in the staged notes.\n")
    for index, batch in enumerate(claim_batches(item for item, _, _ in findings if item.id in adverse), 1):
        packet = [packet_item(item) | dict(status=adverse[item.id][0], evidence=adverse[item.id][1]) for item in batch]
        edits.update(request(f"round-1/repair-{index:03d}", numbered_draft, batch, packet, repair_prompt, replacements))
    candidate, repaired, selected = apply_repairs(draft, findings, edits)
    from front_matter import require
    if repaired:
        try:
            require(driver.config.front_matter, candidate)
            if citefinal:
                from post_gate import require_preserved
                require_preserved(original, candidate)
            elif errors := check_rewrite(original, candidate).errors:
                raise PipelineError("; ".join(errors))
        except PipelineError as error:
            driver.log_gate(f"claimcheck: WARNING: rejected repair: {error}")
            candidate, repaired, selected = draft, {}, []
    if repaired:
        # Compare exact scopes. Only items touched by a replacement are
        # reconsidered, including a replacement spanning multiple sentences.
        second = [item for item in manuscript_claims(candidate, prefix="D", footnote_boundaries=enhanced)
                  if any(item.start < end and start < item.end or
                         start == end and item.start < start < item.end for start, end in repaired.values())]
        retained = []
        for item, status, evidence in findings:
            if item.id in repaired:
                continue
            shift = sum(len(edits[edit.id]) - len(edit.text) for edit in selected if edit.end <= item.start)
            start, end = item.start + shift, item.end + shift
            if any(item2.start <= start and end <= item2.end for item2 in second if item2.kind == item.kind):
                continue
            retained.append((replace(item, start=start, end=end, first=1 + candidate.count("\n", 0, start),
                                     last=1 + candidate.count("\n", 0, end - 1)), status, evidence))
        if enhanced:
            second = [item for item in second if (item.kind, item.text) not in supported]
        findings = retained + issues(second, check(numbered(candidate), second, 2))
    assembly = job.folder / job.inputs[-1][1] if gatefix else job.outputs[-1][0]
    if not gatefix:
        assembly.write_text(candidate, encoding="utf-8")
    if job.side_concordance:
        manifest["concordance"] = driver.write_concordance(assembly, driver.staged_concordance(job), job.folder)
    report = {"draft_sha256": input_hash(assembly, job.name), "checked": len(first), "repaired": len(repaired),
              "findings": [asdict(item) | dict(status=status, evidence=evidence)
                           for item, status, evidence in findings]}
    if enhanced:
        report["supported"] = sorted(supported)
    job.outputs[0][0].write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


CITEFINAL_DRAFT = "before-claimcheck.md"
CITEFINAL_LEDGER = "before-claimcheck-citations-final.md"


def snapshot_citefinal(driver, producer):
    # Keep the checker input stable even if publication is interrupted.
    for group, name in zip((producer.outputs[-1], producer.outputs[0]), (CITEFINAL_DRAFT, CITEFINAL_LEDGER)):
        path = producer.folder / name
        driver.check_write_path(path)
        path.write_bytes(group[0].read_bytes())


def late_job(driver, producer):
    from run_pipeline import CLAIMCHECK_REPORT, STEPS, TASKS, Job

    cfg = driver.config
    citefinal = producer.step == "citefinal"
    folder = producer.folder / "claimcheck"
    report = cfg.folder("claimcheck") / CLAIMCHECK_REPORT
    history = [report]
    previous = (driver.gate_status().get("fix_round") or 0) if citefinal else (producer.gate_round or 1) - 1
    history += [cfg.folder(f"gatefix-r{n}") / "claimcheck" / CLAIMCHECK_REPORT for n in range(1, previous + 1)]
    inputs = [(path, f"claim-history/{n}.json") for n, path in enumerate(history)
              if path.is_file() and not path.with_name(".incomplete").is_file()]
    for origin, *names in STEPS["claimcheck"].inputs:
        source = cfg.planner if origin == "planner" else cfg.folder(origin)
        inputs.extend((source / name, name) for name in names)
    if (cfg.planner / "slices").is_dir():
        inputs.append((cfg.planner / "slices", "slices"))
    outputs = ((folder / CLAIMCHECK_REPORT,),)
    draft = producer.outputs[-1][0]
    before = producer.folder / producer.inputs[-1][1]
    if citefinal:
        draft = producer.folder / CITEFINAL_DRAFT
        inputs.append((producer.folder / CITEFINAL_LEDGER, "citations-final.md"))
        outputs += ((folder / "checked.md",),)
    inputs.extend(((before, "revised.md"), (draft, "draft.md")))
    return Job("claimcheck", folder, folder, (TASKS / "claimcheck.md").read_text(encoding="utf-8"),
               cfg.settings("claimcheck"), False, outputs, tuple(inputs), grader=producer.step,
               gate_round=producer.gate_round, contract_cards=producer.contract_cards)


def run_late(driver, producer):
    from operational_issues import record
    from review_history import publish
    from run_pipeline import (CITEFINAL_ORIGINAL_LEDGER, FamilyBudgetPaused, read_record,
                              reconciled_citation_ledger)

    job = late_job(driver, producer)
    if not driver.skipped(job, ()):
        try:
            driver.run_job(job, False)
        except FamilyBudgetPaused as error:
            raise FamilyBudgetPaused([replace(worker, step=producer.step) for worker in error.jobs]) from error
    if producer.step != "citefinal":
        return

    output = producer.outputs[-1][0]
    candidate = job.outputs[-1][0].read_text(encoding="utf-8")
    original = (producer.folder / CITEFINAL_DRAFT).read_text(encoding="utf-8")
    if candidate != original or output.read_text(encoding="utf-8") != candidate:
        ledger = producer.outputs[0][0]
        raw = (producer.folder / CITEFINAL_LEDGER).read_text(encoding="utf-8")
        prior = producer.folder / CITEFINAL_ORIGINAL_LEDGER
        for path in (output, ledger, prior):
            driver.check_write_path(path)
        if not prior.is_file():
            publish(producer.folder, prior, raw.encode("utf-8"))
        ledger_text = raw if candidate == original else reconciled_citation_ledger(
            raw, original, candidate, unchecked="Claim wording changed after the citation fetch.")
        publish(producer.folder, ledger, ledger_text.encode("utf-8"))
        publish(producer.folder, output, candidate.encode("utf-8"))
    findings = read_record(job.outputs[0][0]).get("findings", [])
    run_dir = getattr(driver, "run_dir", driver.config.work)
    trigger = "Final citation claims remain open"
    if findings:
        detail = "\n".join(f"Lines {row['first']}–{row['last']} ({row['status']}): "
                           f"{row['text']} {row['evidence']}" for row in findings)
        record(run_dir, trigger, detail, status="open")
    else:
        record(run_dir, trigger, "Final citation claims resolved.", status="resolved")


def gate_findings(packet):
    for row in packet.get("findings", []):
        label = f"{FINDING_PREFIX}{row['id']}"
        action = ("Check this item against the evidence and record the result." if row["status"] == "unchecked"
                  else "Correct or remove this claim using the staged evidence.")
        location = str(row["first"]) if row["first"] == row["last"] else f"{row['first']}-{row['last']}"
        text = " ".join(row["text"].split())
        yield (f"Finding {label}: BLOCKING\nDraft lines: {location}\nDraft sentence: {text}\n"
               f"{row['status'].capitalize()}: {' '.join(row['evidence'].split())}\n{action}")
