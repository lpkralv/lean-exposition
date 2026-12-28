"""Typed gate obligations and same-manuscript evidence generations."""
from collections import Counter
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

from review_history import contained, encoded, observation_category, publish, sha
from review_paper import PAPER_FILES, PDF, TEXT, URL
from report_markup import report_keyword
from text_match import contains, same_passage
from run_pipeline import PipelineError, input_hash, read_record

FEATURE = "evidence-retry"
FULL_REVIEW = "Review the complete frozen manuscript for release on the evidence in this packet."
INSTRUCTION = """
For an explicitly nonmathematical reader finding whose entire remedy is a missing
verifier row for an otherwise correct numbered citation to the frozen source PDF,
use decision accept and edit "Rebind verifier coverage on unchanged text".
Include verifier_binding with reference (the missing occurrence ID), claim (the
complete manuscript line), edition (the exact pinned source URL), and source_quote
(a verbatim source passage including the numbered locator and supporting the claim).
Use this only after independently verifying the attribution, claim and locator.
"""


def enabled(record):
    return FEATURE in record.get("review_workflow", {}).get("features", [])


def obligation(key, category, message, action=""):
    return dict(id=key, category=category, blocker=message, action=action)


def reconcile(rows, blockers):
    """New effective holds lack a positive classification until a gate supplies it."""
    by_message = {}
    for row in rows:
        by_message.setdefault(row["blocker"], []).append(row)
    result = []
    for message in blockers:
        candidates = by_message.get(message, [])
        if candidates:
            result.append(candidates.pop(0))
        else:
            key = message.partition(": ")[0]
            result.append(obligation(key, "layout" if key.startswith("layout/") else "unknown", message))
    return result


def would_park(record):
    rows = record.get("obligations", [])
    if record.get("status") != "held" or not rows or [r["blocker"] for r in rows] != record["blockers"]:
        return False
    missing = record.get("unreadable_readers", ())
    if not (missing or record.get("checks_complete") is True):
        return False
    version = f"v{record.get('version')}"
    missing_ids = {f"{version}/{slot}/{kind}" for slot in missing
                   for kind in ("report-format", "proof-verdict", "unreadable-reply")}
    return all((row["category"] in {"B2", "E"} and row["action"])
               or (row["category"] == "unknown" and (row["id"] in missing_ids or missing and row["id"] == version
                   and row["blocker"] == "Release gates incomplete for this manuscript")) for row in rows)


def ruling_category(row, original):
    if original.get("unreadable_review") or (original.get("unclassified_review") and row["decision"] == "held"):
        return "unknown"
    category = observation_category(report_keyword(row["classification"]), original.get("observation", ""))
    if row["contested"] or category == "A":
        return "A"
    if report_keyword(row["decision"]) == "owner-decision":
        return "D"
    return category


def coverage_bindings(directory, state, rows, protected, ledger):
    """Only an independent, receipt-bound diagnosis of a missing numbered check."""
    from review_citations import MISSING_REASON, numbered_results
    from run_pipeline import BIB_LABEL, bibliography_entry_spans, external_urls
    from release_review import CITATIONS
    required = PAPER_FILES | {"manuscript.md", CITATIONS}
    if not required <= state["hashes"].keys():
        return {}
    inputs = directory / "inputs"
    packet = read_record(directory / "adjudicate/result.json").get("packet", {}).get("inputs", {})
    if any(packet.get(k) != state["hashes"][k] for k in required):
        return {}
    missing = {r["reference"]: r for r in ledger["citations"] if r.get("reason") == MISSING_REASON
               and r["status"] == "UNVERIFIABLE" and r.get("result") and not r.get("locator_reference")}
    counts = Counter(r.get("reference") for r in ledger["citations"])
    manuscript = (inputs / "manuscript.md").read_text()
    lines = manuscript.splitlines()
    editions = {}
    for start, _, end in bibliography_entry_spans(manuscript):
        entry = manuscript[start:end]
        label = BIB_LABEL.match(entry)
        if label and label[1]:
            editions.setdefault(label[1], []).append(list(external_urls(entry)))

    source = (inputs / TEXT).read_text()
    edition = (inputs / URL).read_text()
    bindings = {}
    for r in rows:
        b = r.get("verifier_binding")
        if (not isinstance(b, dict) or not isinstance(b.get("reference"), str)
                or r["id"] in protected or r["contested"] or r.get("requires_repair")
                or r["decision"] != "accept" or r["classification"] != "defect"
                or r["edit"] != "Rebind verifier coverage on unchanged text"):
            continue
        ref = b["reference"]
        c = missing.get(ref)
        quote = b.get("source_quote")
        if (c and counts[ref] == 1 and c["line"] == r["line"] and 1 <= r["line"] <= len(lines)
                and isinstance(b.get("claim"), str) and same_passage(lines[r["line"]-1], b["claim"])
                and contains(lines[r["line"]-1], r["quote"])
                and c["result"] in numbered_results(b["claim"]) and editions.get(c["key"]) == [[edition]]
                and b.get("edition") == edition and contains(source, quote)
                and c["result"] in numbered_results(quote) and len(quote.split()) >= 4):
            action = f"Recheck {ref} against the frozen edition {state['hashes'][PDF]}"
            bindings[r["id"]] = bindings[f"{directory.name}/citation/{ref}"] = action
    return bindings


def outstanding_coverage(directory, ledger):
    """A changed reference span must still cover the original occurrence."""
    from review_citations import reference_span
    base = read_record(directory.parent / "base.json")
    for row in base["coverage"]:
        line, start, end, locator = reference_span(row.get("coordinates", row["reference"]))
        matched = []
        for verdict in ledger["citations"]:
            if (verdict["status"] != "VERIFIED" or verdict.get("key") != row["key"]
                    or verdict["url"] != row["edition"] or verdict["reference"].startswith("unbound-row-")):
                continue
            n, left, right, result = reference_span(verdict.get("coordinates", verdict["reference"]))
            if n == line and left <= start < end <= right and result == locator:
                matched.append(verdict)
        if len(matched) != 1:
            yield f"{directory.name}/citation/{row['reference']}"


def citation_receipt(directory, state, *, commit=False):
    """Commit before round.json so interrupted verification can replay the same raw reply."""
    from release_review import CITATIONS
    path = directory / "verify-citations/generation.json"
    value = dict(generation=state["evidence_generation"], manuscript_sha256=state["manuscript_sha256"],
                 model=state["citation_model_sha256"], ledger=state["hashes"][CITATIONS])
    if commit:
        publish(directory, path, encoded(value), immutable=True)
    elif read_record(path) != value:
        raise PipelineError("Missing or stale citation receipt for this evidence generation")


def check_full_panel(directory, state):
    from release_review import archived_reader_identity, reader_packet, recover_reader, saved_reader_report
    from run_pipeline import Job, Model
    from review_replies import matches_manifest
    for name, slot in state["slots"].items():
        records = [r for r in slot["attempts"] if r["kind"] in {"initial", "retry"}]
        if not records:
            raise PipelineError(f"Missing generation reader attempt: {name}")
        attempt = records[-1]["id"]
        manifest = directory / name / f"reply-{attempt}.json"
        packet, attachments, _ = reader_packet(name, directory, state)
        saved = read_record(manifest)
        packet = archived_reader_identity(packet, attachments, state, name, saved.get("packet", {}).get("prompt"),
                                          retry=records[-1]["kind"] == "retry")
        job = reader_step(state) + "/" + name
        if (not packet or not manifest.with_suffix(".raw").is_file() or not matches_manifest(saved,
                directory.parents[1].name, job, attempt, packet, attachments)):
            raise PipelineError(f"Missing generation-bound full reader packet: {name}")
        if slot.get("unavailable"):
            # The attempt is bound, but the saved report records missing coverage.
            # Disposition holds release without treating the placeholder as a model verdict.
            continue
        reader = Job(reader_step(state), directory / name, directory, "", Model(**slot["engine"]),
                     False, (), (), grader=name)
        raw = saved_reader_report(reader, directory, state, slot["attempts"])
        if raw is not None and state.get("findings_format") == 2:
            raw = recover_reader(raw, directory, state, name)
        report = (directory / name / "report.md").read_bytes().split(b"\n", 5)
        if raw is None or len(report) != 6 or report[-1] != (raw.strip() + "\n").encode():
            raise PipelineError(f"Reader verdict differs from the generation response: {name}")


def reader_step(state):
    step = "release-review" if state["version"] == 1 else f"release-review-v{state['version']}"
    if citation_pass := state.get("reader_citation_pass"):
        step += "-citations-" + citation_pass
    return step + "-evidence-" + state["evidence_generation"] if "evidence_generation" in state else step


def check_hashes(root, hashes):
    for name, digest in hashes.items():
        if input_hash(contained(root, root / name), "generation gate") != digest:
            raise PipelineError(f"Changed generation gate receipt: {name}")


def evidence_root(root, plan):
    """Resolve the atomically published generation and authenticate its ancestry."""
    if not enabled(plan):
        return root
    pointer = contained(root.parent, root / "active-evidence.json")
    if not pointer.exists():
        return root
    pin = read_record(pointer)
    active = None
    seen = set()
    while pin:
        key = pin.get("generation")
        if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key) or key in seen:
            raise PipelineError("Invalid evidence generation chain")
        seen.add(key)
        folder = contained(root.parent, root.parent / ("review-evidence-" + key))
        receipt = contained(root.parent, folder / "generation.json")
        if input_hash(receipt, "evidence generation") != pin.get("receipt"):
            raise PipelineError("Changed evidence generation receipt")
        record = read_record(receipt)
        base = record["base"]
        if sha(encoded(base)) != key:
            raise PipelineError("Changed evidence generation base")
        v = f"v{base['version']}"
        prior = base["parent"]
        origin = root if prior is None else root.parent / ("review-evidence-" + prior["generation"])
        if input_hash(contained(root.parent, origin / v / "disposition.json"), "base disposition") != base["disposition"]:
            raise PipelineError("Changed base disposition for evidence retry")
        check_hashes(origin, read_record(origin / v / "disposition.json")["hashes"])
        frozen = read_record(folder / "checked.json")
        if (input_hash(folder / "checked.json", "generation disposition") != record["checked"]
                or frozen["manuscript_sha256"] != base["manuscript_sha256"]
                or frozen.get("evidence_generation") != key):
            raise PipelineError("Changed checked evidence generation")
        check_hashes(folder, frozen["hashes"])
        active = active or folder
        pin = prior
    if active is None:
        raise PipelineError("Missing active evidence generation")
    return active


def retry(pipeline, root, record, attempts, *, unreadable=False):
    from release_review import CITATIONS, collect_round, pending_slot
    from review_citations import verify_citations
    from review_revision import adjudicate, check_delta, checked_disposition, disposition
    from portable_build import write_json
    if not record or not (unreadable or would_park(record)):
        raise PipelineError("Evidence retry requires a completed parked disposition")
    canonical = pipeline.run_dir / "release-review"
    version = record["version"]
    current = root / f"v{version}"
    base = dict(version=version, manuscript_sha256=record["manuscript_sha256"],
                disposition=input_hash(current / "disposition.json", "base disposition"),
                parent=read_record(canonical / "active-evidence.json") or None,
                affected=record.get("obligations", []))
    citations = read_record(current / "inputs" / CITATIONS)["citations"]
    keys = {r["id"] for r in base["affected"] if r["category"] == "B2"} if not unreadable else set()
    if unreadable:
        base["reason"] = "unreadable citation reply"
    base["coverage"] = [dict(reference=c["reference"], key=c["key"],
                             **({"coordinates": c["coordinates"]} if "coordinates" in c else {}),
                             edition=(current / "inputs" / URL).read_text())
                        for c in citations if f"{current.name}/citation/{c.get('reference')}" in keys]
    key = sha(encoded(base))
    folder = contained(pipeline.run_dir, pipeline.run_dir / ("review-evidence-" + key))
    directory = folder / current.name
    if not folder.exists():
        with TemporaryDirectory(dir=pipeline.run_dir) as tmp:
            stage = Path(tmp) / "review"
            stage.mkdir(mode=0o700)
            publish(stage, stage / "base.json", encoded(base), immutable=True)
            for n in range(1, version):
                shutil.copytree(root / f"v{n}", stage / f"v{n}")
            target = stage / current.name
            shutil.copytree(current / "inputs", target / "inputs")
            (target / "inputs" / CITATIONS).unlink()
            state = read_record(current / "round.json")
            state["hashes"].pop(CITATIONS)
            state.pop("citation_manuscript", None)
            state.pop("citation_editions_sha256", None)
            state.update(evidence_generation=key, slots={k: pending_slot(s["role"], s["engine"])
                         for k, s in state["slots"].items()})
            write_json(target / "round.json", state)
            stage.rename(folder)
    if (folder / "base.json").read_bytes() != encoded(base):
        raise PipelineError("Changed pending evidence generation base")
    state = read_record(directory / "round.json")
    original = read_record(current / "round.json")
    mutable = {"slots", "hashes", "citation_editions_sha256", "citation_manuscript",
               "pending_citation_coverage", "evidence_generation"}
    def fixed_fields(record):
        return {k: v for k, v in record.items() if k not in mutable}
    def assignments(record):
        return {k: (s["role"], s["engine"]) for k, s in record["slots"].items()}
    if (state.get("evidence_generation") != key or fixed_fields(state) != fixed_fields(original)
            or assignments(state) != assignments(original)
            or {k: v for k, v in state["hashes"].items() if k != CITATIONS}
            != {k: v for k, v in original["hashes"].items() if k != CITATIONS}):
        raise PipelineError("Changed frozen inputs to evidence retry")
    check_hashes(directory / "inputs", state["hashes"])
    check_hashes(folder, {k: v for k, v in record["hashes"].items()
                          if k.startswith("v") and not k.startswith(current.name + "/")})
    verify_citations(directory, state, attempts, pipeline.config, retry_failed=True)
    collect_round(directory, state, attempts)
    history = []
    for n in range(1, version):
        prior = folder / f"v{n}"
        from review_settling import rules
        rows = rules(prior)
        history.append((prior, read_record(prior / "round.json"), rows))
    history.append((directory, state, adjudicate(directory, state, attempts)))
    obligations = []
    blockers, qualifications = check_delta(history, attempts, obligations=obligations) if version > 1 else ([], [])
    disposition(folder, history, blockers, qualifications, attempts, delta_obligations=obligations)
    checked = checked_disposition(folder)
    if checked != read_record(folder / "current.json"):
        from review_revision import save_disposition
        save_disposition(folder, directory, checked)
    publish(folder, folder / "checked.json", encoded(checked), immutable=True)
    receipt = dict(base=base, checked=sha(encoded(checked)))
    publish(folder, folder / "generation.json", encoded(receipt), immutable=True)
    write_json(canonical / "active-evidence.json", dict(generation=key, receipt=sha(encoded(receipt))))
