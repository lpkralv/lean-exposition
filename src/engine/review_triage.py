"""Route review findings using the frozen manuscript and its source evidence."""
import json
import re

from citation_inventory import PARSER_VERSION, frozen, inventory
from citation_problem import MISSING_EVIDENCE, SOURCE_DISPUTES, problem
from citation_upgrade import visible_manuscript
from release_review import CITATIONS
from run_pipeline import read_record


CONCORDANCE_ONLY = re.compile(r"\b(?:concordance|concordance-only)\b|\b(?:projection|structure field) (?:lookup|coordinate|binding)", re.I)


def parser_artifacts(directory, ledger):
    """Return archived occurrence IDs that the current prose grammar cannot produce."""
    archived = json.loads(frozen(directory.parents[1], directory / "verify-citations/inventory.json",
                                 ledger["inventory_sha256"]))
    if archived.get("parser_version", 0) == PARSER_VERSION:
        return set()
    from review_settling import source
    from run_pipeline import reference_ranges

    manuscript = source(directory)
    outside = list(reference_ranges(manuscript))
    # The two exclusions are position-based. A surviving citation whose edition
    # changes during reparsing still has to be judged on its original evidence.
    external = visible_manuscript(manuscript, ledger.get("internal", ()))
    current = inventory(manuscript, external, settling=True)
    def location(row):
        return row["kind"], row["key"], tuple(row["span"]), tuple(row["locator_span"])
    locations = {location(row) for row in current["occurrences"]}
    return {row["id"] for row in archived["occurrences"] if location(row) not in locations
            and row["kind"] != "bibliography" and (any(a <= row["span"][0] < b for a, b in outside)
                                                    or row["key"].startswith("^")
                                                    or row["kind"] in {"plain-key", "plain-result"} and row["key"].isdecimal())}


def contradictory(row):
    return (problem(row) in SOURCE_DISPUTES or row.get("status") == "CORRECTED"
            or row.get("reason_type") == "mismatch" or row.get("correction")
            or row.get("contested") or row.get("classification") == "mathematical-error"
            or row.get("lean_declaration") and row.get("lean_quote"))


def citation_limitation(finding, verdict, *, in_citations):
    if (contradictory(finding) or contradictory(verdict) or finding.get("verifier_binding")
            or finding.get("checking_disclosure")):
        return None
    if in_citations:
        if verdict.get("status") != "UNVERIFIABLE" or problem(verdict) != MISSING_EVIDENCE:
            return None
    elif finding.get("decision") not in {"accept", "partly"} or problem(finding) != MISSING_EVIDENCE:
        return None
    if not in_citations:
        # A statement supported by the saved check can still have unverified
        # publication metadata or an unverified historical attribution nearby.
        # Describe only what the reader actually asked to check.
        claim = finding.get("claim", "")
        if scope := re.fullmatch(r"(Reference \[\d+\]) lacks (?:frozen )?verification of (.+)", claim, re.I):
            return "coverage", f"{scope[1]} — {scope[2].rstrip('.')}"
        scope = re.split(r"\b(?:lacks?|remains? unverified|are unattested)\b", claim or finding.get("edit", ""), maxsplit=1, flags=re.I)[0].strip()
        return "coverage", scope.rstrip(".")
    label = verdict.get("reference_key") or verdict.get("key") or "cited source"
    label = "reference " + label if label.isdecimal() else label
    if loc := verdict.get("locator") or verdict.get("result"):
        return "locator", f"{label}, {loc} against the cited edition"
    return "reference", f"{label}, cited edition and support"


def recover_grouped_repairs(directory, state, findings):
    """Recover anchored repair instructions from a rejected duplicate group."""
    from model_config import Model
    from release_review import provider_log_text
    from review_replies import matches_manifest
    from run_pipeline import Job, PipelineError, parse_model_json
    from review_settling import source

    held = {key for key, row in findings.items() if row["decision"] == "held"
            and row.get("reason") == "Duplicate group must identify its representative finding"}
    if not held:
        return {}
    folder = directory / "adjudicate"
    saved = read_record(folder / "result.json")
    attempt, packet = saved.get("attempt"), saved.get("packet", {})
    if not attempt or not packet:
        return {}
    from review_history import editorial_step
    job = Job(editorial_step(state), folder, folder, "", Model(**packet["engine"]), False, (), (), grader="adjudicate")
    archive = folder / f"reply-{attempt}"
    manifest = read_record(archive.with_suffix(".json"))
    if not matches_manifest(manifest, directory.parents[1].name, job.name, attempt, packet, packet["inputs"]):
        return {}
    raw = archive.with_suffix(".raw")
    if not raw.is_file():
        return {}
    try:
        rows = parse_model_json(provider_log_text(job, raw.read_bytes()))
    except (PipelineError, ValueError):
        return {}
    lines = source(directory).splitlines()
    result = {}
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            continue
        ident = row.get("id", "")
        if isinstance(ident, str) and not ident.startswith(directory.name + "/"):
            ident = directory.name + "/" + ident
        line, quote, edit = (row.get(key) for key in ("line", "quote", "edit"))
        if (isinstance(ident, str) and ident in held and row.get("decision") in {"accept", "partly"}
                and type(line) is int and 1 <= line <= len(lines) and isinstance(quote, str) and quote.strip()
                and quote in lines[line-1] and isinstance(edit, str) and edit.strip()):
            result[ident] = f"Line {line}: {quote} Repair: {edit}"
    return result


def reopen_unclassified(record, version):
    """Restore archived waivers that predate the required source classification."""
    stale = [item for item in record.get("accepted", ()) if problem(item) != MISSING_EVIDENCE]
    if not stale:
        return record
    blockers = list(record["blockers"])
    issues = {key: dict(issue) for key, issue in record.get("issues", {}).items()}
    open_ids = {blocker.partition(": ")[0] for blocker in blockers}
    for item in stale:
        ident = item["id"]
        detail = item.get("item") or item.get("label") or "Citation finding"
        reason = f"{detail.rstrip('.')} (source problem classification required)."
        key = item.get("key")
        if key in issues:
            issue = issues[key]
            issue.update(state="open", representative=ident, blocker=reason, resolution="unclassified source problem")
            issue["events"] = [*issue.get("events", ()), dict(version=version, state="reopened")]
        if ident not in open_ids:
            blockers.append(f"{ident}: {reason}")
            open_ids.add(ident)
    return dict(record, blockers=blockers, status="held", issues=issues,
                accepted=[item for item in record["accepted"] if problem(item) == MISSING_EVIDENCE])


def route(directory, record, *, prior=None):
    """Project routing onto signed evidence without altering the underlying receipts."""
    from review_parking import reconcile
    from review_settling import accepting, close_issue, rules

    state = read_record(directory / "round.json")
    ledger = read_record(directory / "inputs" / CITATIONS)
    if not accepting(state):
        return record
    record = reopen_unclassified(record, state.get("version", 1))
    if not ledger.get("inventory_sha256"):
        return record
    retired = parser_artifacts(directory, ledger)
    by_occurrence = {(r["reference"], r.get("coordinates")): r["id"] for r in ledger.get("occurrences", ())}
    verdicts = {}
    bad_ids, live_ids = set(), set()
    for row in ledger.get("citations", ()):
        for field, kind in (("reference", "citation"), ("coordinates", "citation"), ("locator_reference", "locator")):
            if ref := row.get(field):
                ident = f"{directory.name}/{kind}/{ref}"
                verdicts[ident] = row
                if (by_occurrence.get((row["reference"], row.get("coordinates"))) in retired
                        and not contradictory(row)):
                    bad_ids.add(ident)
                else:
                    live_ids.add(ident)
    bad_ids -= live_ids
    findings = {row["id"]: row for row in rules(directory)}
    disputed_references = {row.get("citation_reference") for row in findings.values() if contradictory(row)} - {None}
    grouped_repairs = recover_grouped_repairs(directory, state, findings)
    originals = read_record(directory / "findings.json")
    issues = {key: dict(row) for key, row in record.get("issues", {}).items()}
    by_issue = {row.get("representative", row["ids"][0]): (key, row) for key, row in issues.items() if row.get("ids")}
    required = {row["id"] for row in (*state.get("candidate_rulings", ()), *record.get("owner_rulings", ()))
                if row["decision"] == "require-fix"} | record.get("repair_holds", {}).keys()
    accepted = {row["key"]: row for row in record.get("accepted", ()) if row["id"] not in bad_ids}
    operational = {row["id"]: row for row in (*((prior or {}).get("operational", ())), *record.get("operational", ()))}
    owner_items = {row["id"]: row for row in (*((prior or {}).get("owner_items", ())), *record.get("owner_items", ()))}
    remaining = []
    for blocker in record["blockers"]:
        ident, _, message = blocker.partition(": ")
        finding = findings.get(ident, {})
        key, issue = by_issue.get(ident, (ident, {}))
        aliases = {ident, *issue.get("ids", ())}
        topic = finding.get("preference") if finding.get("decision") == "owner-decision" else None
        if blocker == "Owner decision pending: credits":
            topic = "credits"
        verdict = verdicts.get(ident, verdicts.get(f"{directory.name}/citation/{finding.get('citation_reference')}", {}))
        if ident in bad_ids and not aliases & required:
            operational[ident] = dict(id=ident, detail=f"Obsolete citation inventory row. {message}")
            resolution = "obsolete-parser-row"
        elif "/concordance/" in ident or ((CONCORDANCE_ONLY.search(finding.get("claim", ""))
              or "concordance only" in finding.get("edit", "").casefold()) and not issue.get("mathematical_ids")
              and not contradictory(finding) and not aliases & required):
            operational[ident] = dict(id=ident, detail=message)
            resolution = "concordance-record"
        elif topic and not aliases & required and not issue.get("mathematical_ids") and not contradictory(finding):
            owner_items[ident] = dict(id=ident, topic=topic, detail=message)
            resolution = "owner-wording"
        elif (finding.get("decision") == "reject" and verdict.get("status") == "VERIFIED"
              and originals.get(ident, {}).get("citation_survey") and not aliases & required
              and not verdict.get("correction") and not contradictory(finding)):
            operational[ident] = dict(id=ident, detail="Reader citation survey was answered by the bound source verdict. " + message)
            resolution = "verified-source-verdict"
        elif (not aliases & required and not issue.get("mathematical_ids")
              and not any((alias in findings and (problem(findings[alias]) != MISSING_EVIDENCE
                                                   or contradictory(findings[alias])))
                          or originals.get(alias, {}).get("unreadable_review") for alias in aliases)
              and not (ident in verdicts and disputed_references.intersection(
                  verdict.get(field) for field in ("reference", "coordinates", "locator_reference")))
              and (limited := citation_limitation(finding, verdict, in_citations=ident in verdicts))):
            kind, detail = limited
            if ident in verdicts and verdict.get("content_key"):
                key = "citation/" + verdict["content_key"]
            item = dict(key=key, id=ident, **{"class": kind}, label=verdict.get("reference_key") or verdict.get("key") or ident,
                        item=f"not checked: {detail}", not_checked=detail, detail="",
                        first_version=state["version"], last_version=state["version"], returns=0, problem=MISSING_EVIDENCE)
            item.update({k: verdict[k] for k in ("reference_key", "title") if verdict.get(k)})
            accepted[key] = item
            resolution = "accepted-limitation:" + kind
        else:
            if repair := grouped_repairs.get(ident):
                remaining.append(f"{ident}: {repair}")
                if issue:
                    issue["blocker"] = repair
            else:
                remaining.append(blocker)
            continue
        if issue and issue["state"] == "open":
            close_issue(issue, resolution, state["version"])
    applied = state.get("publication_choices", {})
    owner_items = [item for item in owner_items.values() if item["topic"] not in applied]
    result = dict(record, blockers=remaining, accepted=sorted(accepted.values(), key=lambda item: item["id"]),
                  issues=issues, operational=list(operational.values()), owner_items=owner_items,
                  status="held" if remaining or owner_items else "ready for owner")
    if "obligations" in record:
        result["obligations"] = reconcile(record["obligations"], remaining)
    return result
