"""An offline citation-policy upgrade for a held settling review."""
from collections import defaultdict
from pathlib import Path
import json
import re

from citation_inventory import edition_quote_span, frozen, inventory, read_object, source_verdict, verify_objects
import review_author_year as author_year
import review_settling as settling
from release_review import CITATIONS, citation_model_digest, provider_log_text
from review_history import encoded, publish, sha
from review_parking import reconcile
from run_pipeline import Job, PipelineError, bibliography_entry_spans, parse_model_json, read_record, whitespace_mask

POLICY = 1
FOLDER = "citation-upgrade"
INDEPENDENT = "Missing or invalid independent source check"
PARSE_ERRORS = ("missing or ambiguous source edition", "Unparsed citation qualifier:")


def visible_manuscript(source, internal):
    external = list(source)
    for row in internal:
        a, b = row["span"]
        if source[a:b] != row["reference"]:
            raise PipelineError("Archived internal citation span differs from the manuscript")
        external[a:b] = whitespace_mask(source[a:b])
    return "".join(external)


def saved_rows(ledger, previous):
    decisions = {(row["reference"], row.get("coordinates")): row for row in ledger["citations"]}
    old = {row["id"]: row for row in previous["occurrences"]}
    for item in ledger["occurrences"]:
        yield old[item["id"]], item, decisions[item["reference"], item.get("coordinates")]


def locator(row):
    value = row["locator"]
    if row["kind"] in {"url", "doi"} or value in row["urls"]:
        return ""
    return " ".join(value.casefold().split())


def overlaps(left, right):
    a, b = left["span"]
    c, d = right["span"]
    return a < d and c < b


def valid_transfer(row, old):
    return (row["urls"] == old["urls"] and row["claim"] == old["claim"]
            and row["context_sha256"] == old["context_sha256"] and locator(row) == locator(old)
            and overlaps(row, old) and old["kind"] != "unsupported")


def key_for(row, lines):
    return "citation/" + (row.get("content_key") or settling.citation_key(row, lines))


def projected_row(row, **verdict):
    line, col, passage = row["line"], row["column"] - 1, row["passage"]
    return dict(line=line, column=col+1, passage=passage, key=row["key"], locator=row["locator"],
                claim=row["claim"], url=next(iter(row["urls"]), ""), quote="",
                reference=f"{line}:{col}:{col + len(passage)}:{row['locator']}", **verdict)


def archived_retry(directory, engine, rows, sources, texts):
    """Revalidate the archived answer without the reply-size admission limit."""
    folder = directory / "verify-citations"
    job = Job("release-citations", folder, folder, "", engine, False, (), ())
    attempts, accepted, failures = {}, {}, {}
    for old, item, verdict in rows:
        checker = item["checker"]
        if verdict.get("reason") != INDEPENDENT or not checker or len(old["urls"]) != 1:
            continue
        url, = old["urls"]
        base = url.partition("#")[0]
        if base not in sources:
            continue
        number = checker["attempt"]
        if number not in attempts:
            raw = frozen(directory.parents[1], folder / f"reply-{number}.raw", checker["raw"])
            try:
                reply = json.loads(raw)["response"] if engine.backend == "template" else provider_log_text(job, raw)
                entries = parse_model_json(reply, expected_fields={"status", "id", "checked", "quote"})
                attempts[number] = entries if isinstance(entries, list) else []
            except (PipelineError, ValueError, KeyError, TypeError):
                attempts[number] = []
        matched = [v for v in attempts[number] if isinstance(v, dict) and v.get("id") == old["id"]]
        if len(matched) != 1 or matched[0].get("status") != "VERIFIED":
            continue
        answer, = matched
        edition = sources[base]
        span = edition_quote_span(texts[base], edition, url, answer)
        page = re.search(r"#page=(\d+)$", url, re.I)
        if source_verdict(old, answer, edition, span, archived=True):
            accepted[old["id"]] = (item, answer, span)
        elif page and answer.get("page") != int(page[1]):
            failures[old["id"]] = (f"Attempt {number} quotes PDF page {answer.get('page')}. "
                                  f"The link opens page {page[1]}")
        elif span is None:
            failures[old["id"]] = f"Attempt {number} has no unique verbatim quotation on the reported page"
    return accepted, failures


def derive(directory, state, prior, engine):
    run = directory.parents[1]
    inputs = directory / "inputs"
    ledger = json.loads(frozen(run, inputs / CITATIONS, state["hashes"][CITATIONS]))
    verify_objects(directory, state, ledger)
    source = frozen(run, inputs / "manuscript.md", state["manuscript_sha256"]).decode()
    lines = source.splitlines()
    folder = directory / "verify-citations"
    previous = json.loads(frozen(run, folder / "inventory.json", ledger["inventory_sha256"]))
    editions = json.loads(frozen(run, folder / "editions.json", ledger["editions_sha256"]))
    external = visible_manuscript(source, ledger["internal"])
    available = defaultdict(set)
    archived_text = {}
    source_editions = {}
    for url, receipt in editions.items():
        if receipt:
            fetch = json.loads(read_object(run, "editions", receipt))
            source_editions[url] = fetch["edition"]
            archived_text[url] = read_object(run, "bytes", fetch["edition"]["text"]).decode()
            for hop in (url, *fetch["hops"], fetch["edition"]["url"]):
                available[author_year.edition_identity(hop)].add(receipt)

    updated = inventory(source, external, settling=True, archived_urls=archived_text, archived_text=archived_text)
    if not updated.get("author_year_policy"):
        raise PipelineError("No author–year citations found for the citation-policy upgrade")
    entries = {entry.start: entry for entry in author_year.reference_entries(external, (
        (a, b, "") for a, _, b in bibliography_entry_spans(external)))}

    archived = list(saved_rows(ledger, previous))
    recovered, failed_replays = archived_retry(directory, engine, archived, source_editions, archived_text)
    by_line = defaultdict(list)
    by_ident = {}
    for old, item, verdict in archived:
        by_line[old["line"]].append((old, item, verdict))
        by_ident[key_for(verdict, lines)] = verdict
        if loc := verdict.get("locator_reference"):
            by_ident[f"{directory.name}/locator/{loc}"] = verdict
    prior_citations = {message.partition(": ")[0]: message for message in prior["blockers"]
                       if message.partition(": ")[0] in by_ident}
    projected = []
    carried = set()
    covered_old = set()
    qualified = []
    reused = []
    new_holds = {}
    # Match a DOI or equivalent arXiv link only through a retained edition
    # receipt. A null resolution is evidence about that exact printed URL.
    for row in updated["occurrences"]:
        candidates = by_line[row["line"]]
        old_exact = next(((old, verdict) for old, _, verdict in candidates if old == row), None)
        if old_exact:
            old, verdict = old_exact
            covered_old.add(old["id"])
            projected.append(verdict)
            ident = key_for(verdict, lines)
            if ident in prior_citations:
                carried.add(ident)
            continue

        url = next(iter(row["urls"]), "")
        archives = [item for old, item, verdict in candidates
                    if (overlaps(row, old) or row["kind"] == old["kind"] == "bibliography")
                    and (not old["urls"] or row["urls"] == old["urls"])]
        transfers = [(item, verdict) for old, item, verdict in candidates if valid_transfer(row, old)]
        positive = [(item, verdict) for item, verdict in transfers
                    if item["support"] and verdict["status"] == "VERIFIED"]
        adverse = [(item, verdict) for item, verdict in transfers
                   if verdict["status"] == "CORRECTED" or (
                       verdict["status"] == "UNVERIFIABLE" and verdict.get("reason")
                       and verdict["reason"] != INDEPENDENT and not verdict["reason"].startswith(PARSE_ERRORS)
                       and not settling.limitation(verdict, auto=True))]
        recovered_transfers = [recovered[item["id"]] for item, _ in transfers if item["id"] in recovered]
        for item in archives:
            covered_old.add(item["id"])
        # Preserve a concrete adverse verdict even when the syntax produced a
        # duplicate caption and URL row. Reuse positive support only when the
        # exact claim, context, edition, locator and occurrence agree.
        if not row["hold"] and positive and not adverse:
            item, verdict = positive[0]
            result = projected_row(row, status="VERIFIED", checked=verdict["checked"])
            result["quote"] = verdict["quote"]
            projected.append(result)
            reused.append(dict(id=row["id"], old_id=item["id"], support=item["support"]))
            continue
        if not row["hold"] and recovered_transfers and not adverse:
            item, answer, span = recovered_transfers[0]
            result = projected_row(row, status="VERIFIED", checked=answer["checked"])
            result["quote"] = answer["quote"]
            projected.append(result)
            reused.append(dict(id=row["id"], old_id=item["id"], checker=item["checker"],
                               quote_span=span, source_sha256=answer["source_sha256"]))
            continue

        base = url.partition("#")[0]
        entry = entries.get(row["span"][0]) if row["kind"] == "bibliography" else None
        if (not row["hold"] and not adverse and entry and base in archived_text
                and author_year.matches_metadata(entry, archived_text[base])):
            projected.append(projected_row(row, status="METADATA-BOUND",
                                           checked="Title, byline and year match the retained edition text"))
            continue
        result = projected_row(row, status="UNVERIFIABLE", checked="")
        ident = key_for(result, lines)
        reason = row["hold"]
        if adverse and not reason:
            # The archived verdict is also preserved at its own reference below.
            reason = adverse[0][1].get("reason") or adverse[0][1]["checked"]
        if not reason and base in editions and editions[base] is None and not available[author_year.edition_identity(base)]:
            result["checked"] = "DOI resolution blocked" if base.startswith("https://doi.org/") else "Cited source page unreachable"
            qualified.append(f"{ident}: {result['checked']}")
        else:
            label = row["key"] or row["passage"]
            point = f" ({row['locator']})" if row["locator"] and row["kind"] not in {"url", "doi"} else ""
            line = row["line"]
            if not reason:
                if row["kind"] == "bibliography":
                    reason = f"Check the author, title, venue and year against the edition at {url}"
                elif not available[author_year.edition_identity(base)]:
                    reason = f"Retain the edition at {url} and check the attributed claim"
                else:
                    attempts = sorted({item["checker"]["attempt"] for item in archives if item["checker"]})
                    receipt = f" (archived attempts {', '.join(map(str, attempts))})" if attempts else ""
                    reason = f"Verify the exact claim and locator against the retained edition at {url}{receipt}"
                    details = sorted({failed_replays[item["id"]] for item in archives if item["id"] in failed_replays})
                    if details:
                        reason += ". " + ". ".join(details)
            result.update(checked=reason, reason=reason)
            if not adverse:
                new_holds[ident] = f"{ident}: Line {line}, {label}{point}. {reason}"
        projected.append(result)

    # Keep independently reported problems and unresolved plain links at their
    # old IDs. Only parser-created requirements and superseded generic check
    # failures are eligible for removal.
    kept = []
    audit = {}
    for old, item, verdict in archived:
        ident = key_for(verdict, lines)
        reason = verdict.get("reason", "")
        if ident not in prior_citations:
            loc = verdict.get("locator_reference")
            ident = f"{directory.name}/locator/{loc}"
        if ident not in prior_citations:
            continue
        if ident in carried:
            outcome = "unchanged"
        elif reason.startswith(PARSE_ERRORS):
            outcome = "reparsed" if old["id"] in covered_old else "obsolete parser requirement"
        elif reason == INDEPENDENT and old["id"] in covered_old:
            outcome = "replaced by edition-bound check or access qualification"
        else:
            outcome = "archived finding retained"
            kept.append(verdict)
            carried.add(ident)
        entry = audit.setdefault(ident, dict(id=ident, blocker=prior_citations[ident], occurrences=[]))
        entry["occurrences"].append(dict(line=old["line"], passage=old["passage"], reason=reason, outcome=outcome,
                                         attempt=(item["checker"] or {}).get("attempt")))

    blockers = [msg for msg in prior["blockers"] if msg.partition(": ")[0] not in prior_citations
                or msg.partition(": ")[0] in carried]
    blockers.extend(msg for ident, msg in new_holds.items() if ident not in carried)
    if not blockers:
        raise PipelineError("An offline citation upgrade requires an independently held disposition")
    disposition = dict(prior, blockers=blockers, qualifications=list(dict.fromkeys(prior["qualifications"] + qualified)),
                       obligations=reconcile(prior["obligations"], blockers))
    return dict(policy=POLICY, before=dict(blockers=len(prior["blockers"]), obligations=len(prior["obligations"])),
                disposition=disposition, inventory=updated, reused=reused, audit=list(audit.values()),
                ledger=dict(ledger, citations=projected + kept))


def record_upgrade(root: Path, engine):
    from review_revision import checked_disposition

    prior = checked_disposition(root)
    if not prior or prior["status"] != "held" or "obligations" not in prior:
        raise PipelineError("The citation upgrade requires a held settling review")
    directory = root / f"v{prior['version']}"
    state = read_record(directory / "round.json")
    if not settling.enabled(state) or state.get("evidence_generation"):
        raise PipelineError("The citation upgrade requires an original settling round")
    folder = directory / FOLDER
    if (folder / "receipt.json").exists():
        return prior
    if citation_model_digest(engine) != state["citation_model_sha256"]:
        raise PipelineError("Citation model settings differ from the frozen round")
    result = derive(directory, state, prior, engine)
    run = root.parent
    note = settling.citation_note(result["ledger"]["citations"], auto=True).encode()
    publish(run, folder / "CITATION-NOTE.md", note, immutable=True)
    for name, data in result.items():
        publish(run, folder / f"{name}.json", encoded(data), immutable=True)
    receipt = dict(policy=POLICY, parent=sha((directory / "disposition.json").read_bytes()),
                   manuscript=state["manuscript_sha256"], note_sha256=sha(note), files={k: sha(encoded(v)) for k, v in result.items()})
    publish(run, folder / "receipt.json", encoded(receipt), immutable=True)
    return active(directory, prior)


def active(directory, original):
    """Read the overlay only after the historical disposition passes its checks."""
    folder = directory / FOLDER
    if not (folder / "receipt.json").exists():
        return original
    run = directory.parents[1]
    from review_history import contained
    receipt = json.loads(contained(run, folder / "receipt.json").read_bytes())
    if (receipt["policy"] != POLICY or receipt["manuscript"] != original["manuscript_sha256"]
            or receipt["parent"] != sha((directory / "disposition.json").read_bytes())):
        raise PipelineError("Citation upgrade differs from the held round")
    data = frozen(run, folder / "disposition.json", receipt["files"]["disposition"])
    return dict(json.loads(data), citation_upgrade=receipt)


def repair_note(directory, current):
    if receipt := current.get("citation_upgrade"):
        return frozen(directory.parents[1], directory / FOLDER / "CITATION-NOTE.md", receipt["note_sha256"]).decode()
    if (directory / "auto-repair-base.json").is_file():
        state = read_record(directory / "round.json")
        ledger = read_record(directory / "inputs" / CITATIONS)
        return settling.citation_note(ledger.get("citations", ()), auto=bool(state.get("auto_review")),
                                      accepted=current.get("accepted", ()))
    path = directory / "CITATION-NOTE.md"
    return path.read_text() if path.is_file() else ""


def repair_ledger(directory, current):
    if receipt := current.get("citation_upgrade"):
        return json.loads(frozen(directory.parents[1], directory / FOLDER / "ledger.json", receipt["files"]["ledger"]))
    return read_record(directory / "inputs" / CITATIONS)
