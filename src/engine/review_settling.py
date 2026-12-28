"""Passage-bound review, enabled only by a new plan or a recorded version upgrade."""
from collections import Counter, defaultdict
from hashlib import sha256
from html import unescape
from difflib import SequenceMatcher
import json
import re
import unicodedata

from quote_followup import effective_rows
from review_history import converging
from text_match import AnchorResolver, contains
from run_pipeline import PipelineError, read_record


REFUSAL = re.compile(
    r"wrong|contradict|mismatch|counterexample|false|missing hypothes|does not support|"
    r"does not match|not a match|requires a single exact locator|source quotation or locator could not be verified|"
    r"\b(?:unsupported|supported|misattributed|misquoted)\b|attributes? a claim|no explicit statement|"
    r"\bstates? (?:an? |the )?(?:necessary.and.sufficient criterion|inequality|identity|formula|bound)\b|"
    r"apply correction|owner requires repair|requires? (?:a )?verified repair|"
    r"repair (?:was )?not (?:independently )?verified|repair verification failed|"
    r"\b(?:contested|incorrect|reversed|miscited|retracted)\b|"
    r"\bproves? only\b|\b(?:upper|lower) bound,? not (?:the )?(?:upper|lower)\b|"
    r"\bno (?:theorem|lemma|proposition) .+ exists\b|"
    r"\b(?:theorem|lemma|proposition|corollary) [\w.]+ (?:there )?(?:concerns|asserts|is about|states|proves)\b|"
    r"\b(?:unrelated|different) (?:article|paper|work)|(?:theorem|lemma|proposition) is not in (?:this|the) source|"
    r"\b(?:upper|lower) bound,? but .{0,80}\b(?:upper|lower) bound", re.I)
LOCATOR_BLOCKER = re.compile(r"unverifi(?:ed|able) locator(?: https?://[^\s<>]+)?", re.I)
LOCATOR_LIMITATION = re.compile(
    r"(?:page|section)(?: [\w.]+)?(?: locator)? (?:could not be|not) confirmed(?: against a copy)?", re.I)
BIBLIOGRAPHY_LIMITATION = re.compile(
    r"(?:entry (?:authentication missing|not independently authenticated)|"
    r"check the author, title, venue and year(?: against the edition at https?://[^\s<>]+)?|"
    r"(?:author |bibliographic |publication )?metadata "
    r"(?:needs checking|check remains|(?:was |is )?(?:unconfirmed|not confirmed)|could not be confirmed)|"
    r"(?:check|confirm|standardize) (?:the )?(?:author names?|edition(?: label)?|version[ -]date)(?: formatting)?|"
    r"(?:author names?|edition(?: label)?|version[ -]date) formatting)", re.I)
REFERENCE_LIMITATION = re.compile(
    r"(?:source edition unavailable|edition receipt missing|no edition bytes returned|"
    r"(?:the )?(?:cited )?(?:source|copy|original-language source|original article|original text|publisher(?:'s)? (?:page|site))"
    r" (?:(?:was |is )?(?:unreachable|unavailable|inaccessible|blocked)|could not be fetched)|"
    r"no (?:accessible |retrievable |accepted cached )?copy"
    r"(?: of the \d{4} article)?(?: (?:available|could be (?:obtained|found|located)))?|"
    r"no lead supplied a matching source copy|no fetchable source|"
    r"(?:[a-z][a-z0-9]*\d[a-z0-9]* has )?no (?:source )?URL(?: or DOI)?|"
    r"(?:it |no source )?could not be fetched|"
    r"(?:(?:the )?(?:source|publisher version) (?:is )?)?(?:behind (?:a )?)?"
    r"(?:paywall(?: or cookie wall)?|cookie wall|cookie challenge)|"
    r"doi (?:(?:was |is )?(?:unresolved|blocked)|resolution (?:was )?blocked|did not resolve|could not be resolved)|"
    r"(?:(?:the )?(?:URL|publisher(?:'s)? (?:page|website|site)) )?"
    r"return(?:ed|s) (?:HTTP )?(?:40[1345]|5\d\d)(?: Not Found)?|"
    r"(?:the )?passage was not read|(?:original|primary-source) passage (?:unread|not (?:read|checked))|"
    r"unpublished companion)", re.I)
CHECK_ATTEMPT = re.compile(
    r"(?:i )?could not check (?:it|the (?:source|citation)(?: or support)?|"
    r"(?:the )?author, title, (?:venue,? and year|year, venue)(?: or support)?)", re.I)
NEUTRAL_CHECK = re.compile(r"(?:the )?title (?:was )?confirmed(?: (?:via|by) Crossref)?", re.I)
CHECKER_TITLE = re.compile(
    r"""\btitle\s*(?::\s*|(?:is|was|reads)\s+)?(?:"[^"\n]+"|“[^”\n]+”|'[^'\n]+'|‘[^’\n]+’)""",
    re.I)
SUBSTANTIVE_SENTENCE = re.compile(
    r"\b(?:theorems?|lemmas?|propositions?|corollaries|corollary|hypothesis|hypotheses|"
    r"bounds?|fields?|assum(?:e[sd]?|ing|ptions?))\b", re.I)
MANUSCRIPT_SUBJECT = re.compile(r"\bmanuscript\b", re.I)
MISSING_CHECK = re.compile(r"\b(?:missing or invalid independent source check|no claim check|"
                           r"no independent (?:source|citation) check|(?:not|never) (?:independently )?checked)\b", re.I)
SOURCE_CHECK = "Rebind verifier coverage on unchanged text"
CITATION_CHECK = re.compile(
    r"\b(?:citations?|references?|bibliograph\w*|locators?|metadata|dois?|urls?|"
    r"source(?:[- ]check| edition| copy| support)|verifier coverage|paywall)\b", re.I)
UNBOUND_EDITION = "missing or ambiguous source edition"
DOCUMENT_LIMITATIONS = "Limitations: Add the generated limitations to the manuscript."


def accepting(state):
    return state.get("review_workflow", {}).get("accept_limitations") == 1


def checker_sentences(text):
    visible = CHECKER_TITLE.sub("title", text)
    return [part.strip().rstrip(".!?") for part in
            re.split(r"(?<=[.!?])\s+|;\s*|,\s+so\s+", visible, flags=re.I)
            if part.strip()]


def refuses_acceptance(message, row, *, allow_manuscript_reference=False):
    from citation_sources import SEMANTIC
    from review_citations import MISSING_REASON
    from review_revision import MATH_OBJECTION

    if LOCATOR_BLOCKER.fullmatch(message.strip()):
        message = ""
    texts = (message, *(row.get(field) or "" for field in
                        ("checked", "reason", "edit", "observation", "evidence")))
    return bool(row.get("mathematical_ids") or row.get("category") in {"A", "D"}
                or row.get("contested") or row.get("correction") or row.get("status") == "CORRECTED"
                or row.get("reason_type") == "mismatch"
                or row.get("classification") == "mathematical-error"
                or row.get("lean_declaration") and row.get("lean_quote")
                or row.get("decision") in {"owner-decision", "require-fix"}
                or any(MISSING_REASON in text.casefold() or MISSING_CHECK.search(text) for text in texts)
                or any(REFUSAL.search(sentence) or MATH_OBJECTION.search(sentence) or SUBSTANTIVE_SENTENCE.search(sentence)
                       or not allow_manuscript_reference and MANUSCRIPT_SUBJECT.search(sentence)
                       or SEMANTIC.search(sentence) and not CHECK_ATTEMPT.fullmatch(sentence)
                       for text in texts for sentence in checker_sentences(text)))


def accept_class(key, message, row=None):
    from repair_routing import EDITION_REFRESH

    row = row or {}
    if (refuses_acceptance(message, row)
            or re.match(r"^(?:v\d+/)?(?:lean|concordance|layout)/", key)
            or key.endswith(("/proof-verdict", "/report-format"))):
        return None

    locator = bool(re.match(r"^(?:v\d+/)?locator/", key))
    diagnostics = {row.get("checked"), row.get("reason")} - {None, ""}
    texts = set(diagnostics)
    if locator:
        # The generic URL hold is a pointer into the ledger, not a diagnosis.
        if not diagnostics:
            return None
        if not LOCATOR_BLOCKER.fullmatch(message.strip()):
            texts.add(message)
    else:
        texts.add(message)
    if any(UNBOUND_EDITION == text.strip().casefold().rstrip(".") for text in texts):
        return None
    if row.get("category") != "B2":
        texts.update(row[field] for field in ("edit", "observation", "evidence") if row.get(field))

    kinds = set()
    for text in texts:
        for sentence in checker_sentences(text.strip()):
            if LOCATOR_LIMITATION.fullmatch(sentence):
                kinds.add("locator")
            elif BIBLIOGRAPHY_LIMITATION.fullmatch(sentence):
                kinds.add("bibliography")
            elif REFERENCE_LIMITATION.fullmatch(sentence) or EDITION_REFRESH.fullmatch(sentence):
                kinds.add("reference")
            elif row.get("category") == "B2" and sentence == SOURCE_CHECK:
                kinds.add("coverage")
            elif not (CHECK_ATTEMPT.fullmatch(sentence) or NEUTRAL_CHECK.fullmatch(sentence)):
                return None

    # A typed local result can settle a recognized accompanying clarification.
    if texts and row.get("reason_type") in {"access", "metadata"}:
        kinds.add("reference" if row["reason_type"] == "access" else "bibliography")
    if locator:
        return "locator" if kinds & {"reference", "locator"} else None
    return next((kind for kind in ("locator", "coverage", "bibliography", "reference") if kind in kinds), None)


def reference_label(message, row=None):
    return limitation(row or {}, auto=True) or limitation(dict(status="UNVERIFIABLE", checked=message), auto=True)


def enabled(record):
    return record.get("settling_policy") == 7


def validate_chain(root, plan):
    from review_candidate import verify_frozen_form
    previous = plan
    for path in sorted(root.glob("v*/round.json"), key=lambda p: int(p.parent.name[1:])):
        state = read_record(path)
        if enabled(state) and not enabled(previous):
            version = state["version"]
            expected = dict(previous=previous.get("review_policy"), policy=7, version=version,
                            parent_sha256=previous.get("manuscript_sha256"))
            if (state.get("policy_upgrade") != expected
                    or read_record(root / f"policy-upgrade-v{version}.json") != expected):
                raise PipelineError("Silent review policy change refused. Record --upgrade-policy 7.")
        if enabled(previous) and not enabled(state) or enabled(state) and state.get("review_policy") != 7:
            raise PipelineError("Silent review policy change refused. Record --upgrade-policy 7.")
        if enabled(state) and state.get("candidate_rulings"):
            verify_frozen_form(path.parent, state)
        previous = state


def digest(*fields):
    return sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


def source(directory):
    return (directory / "inputs/manuscript.md").read_bytes().decode()


def anchor(lines, row):
    number = row.get("line")
    if isinstance(number, int) and 1 <= number <= len(lines):
        return lines[number - 1]
    return ""


def rules(directory):
    from review_revision import round_rulings
    receipt = read_record(directory / "adjudicate/result.json")
    return round_rulings(effective_rows(directory, "adjudicate", receipt.get("result", [])),
                         int(directory.name[1:]))


def citation_key(row, lines):
    claim = row.get("claim") or row.get("passage", "")
    match = re.match(r"(\d+):(\d+):(\d+):(.*)", row.get("reference", ""))
    locator = row.get("locator") or row.get("result")
    if match and int(match[1]) <= len(lines):
        line = lines[int(match[1]) - 1]
        claim = row.get("claim") or line.strip()
        locator = locator or match[4].split(":")[-1] or line[int(match[2]):int(match[3])]
    return digest(row.get("key", ""), locator, claim)


LIMITATIONS = (
    ("Source behind a paywall or cookie wall", r"paywall|cookie wall|cookie challenge|requires? (?:a )?(?:subscription|cookies)"),
    ("DOI resolution blocked", r"doi.{0,100}(?:blocked|40[135]|cookie|denied)|(?:40[135]|blocked).{0,50}doi"),
    ("Original-language source unavailable", r"(?:russian|original.language|original (?:article|text)).{0,70}(?:unavailable|inaccessible|could not|not obtain)|(?:could not|unable to) (?:obtain|access|read).{0,35}original"),
    ("Unpublished companion", r"(?:companion|series).{0,80}(?:unpublished|not yet public)|unpublished companion|entry says it is unpublished"),
)
CHECK_CLAIM = re.compile(r"\b(?:an automated citation check compared|remains? unchecked|(?:the |our )?(?:citation (?:check|ledger)|checker) (?:could|verified|confirmed|found|read|marks?|reports?)|(?:we|I) (?:verified|checked) (?:all |the )?(?:citations|references|original)|(?:citations|references) (?:were|have been) (?:all )?(?:verified|checked))\b", re.I)


AUTO_LIMITATIONS = (
    ("Cited source page unreachable", r"cited source page unreachable"),
    ("Primary-source passage unread", r"(?:primary.source|original) passage (?:unread|not (?:read|checked))"),
    ("Publisher page unreachable", r"publisher(?:'s)? (?:page|site|website) (?:was |is )?(?:unreachable|unavailable|blocked|returned (?:HTTP )?40[134])"),
    ("DOI unresolved", r"doi (?:was |is )?(?:unresolved|did not resolve|could not be resolved)"),
    ("Metadata unconfirmed", r"(?:publication |bibliographic )?metadata (?:was |is )?(?:unconfirmed|not confirmed|could not be confirmed)"),
)


def limitation(row, auto=False):
    if row.get("status") == "UNVERIFIABLE":
        from citation_sources import UNAVAILABLE
        if row.get("source_key") and row.get("checked") == UNAVAILABLE:
            return UNAVAILABLE
        detail = row.get("checked", "") + " " + row.get("reason", "")
        if auto and (row.get("correction") or re.search(
                r"wrong|contradict|mismatch|counterexample|false|missing hypothes|does not support", detail, re.I)):
            return None
        patterns = LIMITATIONS + AUTO_LIMITATIONS if auto else LIMITATIONS
        return next((label for label, pattern in patterns if re.search(pattern, detail, re.I)), None)


def citation_note(rows, auto=False, accepted=()):
    notes = sorted({(r.get("key") or r.get("locator") or r.get("passage") or "Source", label)
                    for r in rows if (label := limitation(r, auto))})
    unchecked = defaultdict(set)
    for row in rows:
        if row.get("status") == "UNVERIFIABLE" and UNBOUND_EDITION in (row.get("checked"), row.get("reason")):
            name = row.get("reference_key") or row.get("key") or row.get("passage") or "Source"
            lines = unchecked[name]
            if row.get("line"):
                lines.add(row["line"])
    for name, lines in unchecked.items():
        label = "Not checked against a source copy"
        if lines:
            locations = ", ".join(map(str, sorted(lines)))
            label += f" (manuscript {'line' if len(lines) == 1 else 'lines'} {locations})"
        notes.append((name, label))
    notes.sort()
    body = [f"- {name} — {label}." for name, label in notes]
    if auto:
        sources = {}
        for name, label in notes:
            sources.setdefault(name, []).append(label)
        body = [f"- {name} — {', '.join(labels)}." for name, labels in sources.items()]
    corrections = sorted({r["correction"] for r in rows if r.get("status") == "CORRECTED" and r.get("correction")})
    if accepted:
        body.extend(["", limitations_note(accepted).rstrip()])
    if corrections:
        body.extend(["", "## Corrections recorded in the citation ledger", "",
                     *(f"- {correction}" for correction in corrections)])
    return "# Citation note\n\n" + "\n".join(body or ["No standard source-access qualifications."]).lstrip("\n") + "\n"


def note_item(value, fallback):
    from manuscript_layout import formal_language

    item = " ".join(value.split())[:80].rstrip()
    if not item or re.search(r"[<>\[\]|`]|\b\w+[._]\w+\b", item) or list(formal_language(item, None)):
        return fallback
    return item


def not_checked_note(detail):
    from manuscript_layout import formal_language

    text = re.sub(r"(?i)\b(reference|entry) \[(\d+)\]", r"\1 \2", detail)
    text = re.sub(r"\[(\d+)\]", r"reference \1", text)
    text = re.sub(r"[<>{}\[\]|`]", "", " ".join(text.split())).rstrip(".")
    return text if text and not list(formal_language(text, None)) else "see the source-check details in ISSUES.md"


def limitations_note(accepted):
    if not accepted:
        return ""
    bullets = {
        "bibliography": ("Bibliography", "entry not independently authenticated"),
        "locator": ("Locator", "page or section locator not confirmed against a copy"),
        "reference": ("Reference", "source copy not checked"),
        "coverage": ("Source check", "the cited source was not checked against this statement"),
    }
    entries = sorted({(r["class"], r.get("label", r["id"]), r.get("detail", "")) for r in accepted if not r.get("not_checked")})
    lines = []
    for kind, item, detail in entries:
        label, default = bullets[kind]
        explanation = f"{default} ({detail.rstrip('.')})" if kind == "reference" and detail else detail or default
        lines.append(f"- {label}: {note_item(item, 'See ISSUES.md')} — {explanation}.")
    lines.extend(f"- not checked: {detail}." for detail in sorted({not_checked_note(r["not_checked"])
                 for r in accepted if r.get("not_checked")}))
    return ("### Limitations\n\n"
            "The items below describe gaps in source access or citation checks. "
            "ISSUES.md records each limitation.\n\n"
            + "\n".join(dict.fromkeys(lines)) + "\n")


def with_limitations(text, accepted):
    """Insert or update the generated subsection without replacing other citation notes."""
    note = limitations_note(accepted)
    section = re.search(r"^## Citation note[ \t]*\n.*?(?=^## [^#]|\Z)", text, re.M | re.S)
    if not section:
        return text.rstrip() + "\n\n## Citation note\n\n" + note if note else text
    existing = re.search(r"^### Limitations[ \t]*\n.*?(?=^#{1,3} [^#]|\Z)", section[0], re.M | re.S)
    if existing:
        start, end = section.start() + existing.start(), section.start() + existing.end()
        if existing[0].rstrip() == note.rstrip():
            return text
        return text[:start] + note + ("\n" if note and end < len(text) else "") + text[end:]
    if not note:
        return text
    return text[:section.end()].rstrip() + "\n\n" + note + ("\n" if section.end() < len(text) else "") + text[section.end():]


def claim_identity(lines, r, by_id, version):
    group = by_id.get(r.get("group"), r)
    passage = anchor(lines, r)
    if isinstance(r.get("claim"), str) and r["claim"].strip():
        return passage, " ".join(r["claim"].split())
    if anchor(lines, group) != passage:
        group = r
    # Older adjudications often refer to another proposed edit in prose
    # while their group represents several passages. Resolve a local
    # reference only at the very same source passage.
    if not group.get("claim"):
        for ref in re.findall(r"\b(?:v\d+/)?(?:adversarial|cold_read|journal|prose|senior)-\d+/F\d+\b",
                              r.get("edit", "")):
            other = by_id.get(ref if ref.startswith("v") else f"v{version}/{ref}")
            if other and anchor(lines, other) == passage:
                group = other
                break
    claim = group.get("claim") if isinstance(group.get("claim"), str) else None
    claim = claim or group.get("edit") or group["reason"]
    # A qualification and a repair at different quotes within one long
    # line are distinct even when a historical adjudicator copied its edit.
    if not group.get("claim"):
        claim = group.get("quote", "") + " — " + claim
    claim = " ".join(claim.split())
    return passage, claim


def passage_rulings(directory, *, include_current=True, current_qualifications=None):
    mapped = {}
    result = {}
    for n in range(1, int(directory.name[1:]) + 1):
        path = directory.parent / f"v{n}"
        lines = source(path).splitlines()
        present = {digest(line) for line in lines}
        result = {k: v for k, v in result.items() if k[0] in present}
        rows = {r["id"]: r for r in rules(path)}
        mapped.update((ident, claim_identity(lines, r, rows, n)) for ident, r in rows.items())
        disposition = read_record(path / "disposition.json")
        confirmed = (current_qualifications if path == directory and current_qualifications is not None
                     else {s.partition(": ")[0] for s in disposition.get("qualifications", [])})
        for row in read_record(path / "round.json").get("candidate_rulings", []):
            # Supersession retires the previous binding even if the old text survives elsewhere.
            for choices in result.values():
                choices.pop(row["id"], None)
            if row["decision"] != "accept-as-qualification" or row["id"] in confirmed:
                result.setdefault((row["passage_sha256"], row["claim"]), {})[row["id"]] = row
        if path == directory and not include_current:
            continue
        for row in disposition.get("owner_rulings", []):
            passage, claim = mapped.get(row["id"], ("", ""))
            if passage and passage in lines and row.get("passage_sha256", digest(passage)) == digest(passage):
                result.setdefault((digest(passage), claim), {})[row["id"]] = row
    return result


def close_issue(issue, reason, version):
    if issue["state"] != "closed":
        issue["events"] = [*issue["events"], dict(version=version, state=reason),
                           dict(version=version, state="closed")]
    issue.update(state="closed", resolution=reason)


def project_history(directory):
    """Import old receipts at an upgrade without changing any old version."""
    previous = {}
    for n in range(1, int(directory.name[1:])+1):
        path = directory.parent / f"v{n}"
        record = read_record(path / "disposition.json")
        if "issues" in record:
            from review_triage import route
            previous = route(path, record, prior=previous)
            continue
        if not record:  # v1 automatic repair can predate a saved disposition
            record = dict(blockers=[r["id"] + ": " + r["edit"] for r in rules(path)
                                    if r["decision"] not in {"reject", "qualification"}])
        # Policy 7 asks for parent-to-candidate edit verdicts. Older packets
        # also contain a second, cumulative v1 comparison and its static alarm.
        blockers = [b for b in record["blockers"] if not (
            n > 2 and b.startswith(f"v1-v{n}/") or
            b.startswith(("Changed theorem statement since v1.", "Changed quantified assertion since v1.")))]
        previous = project(path, dict(record, blockers=blockers), previous, include_current=True)
    return previous


def carry_holds(record, state, parent=(), candidate=()):
    """Keep one blocker per open issue and retain every held alias for repair."""
    held = state.get("repair_holds", {})
    if not held:
        return record
    pending = dict(held)
    blockers = [b for b in record["blockers"] if b.partition(": ")[0] not in held]
    for issue in record.get("issues", {}).values():
        aliases = [key for key in issue["ids"] if key in held]
        if not aliases:
            continue
        key = aliases[0]
        representative = issue.get("representative", issue["ids"][0])
        blockers = [b for b in blockers if b.partition(": ")[0] != representative]
        issue.pop("pinned_citation_closed", None)
        issue.pop("repaired_passage_sha256", None)
        issue.update(state="open", representative=key, resolution=held[key])
        issue["events"] = [event for event in issue["events"] if event["version"] != state["version"]]
        issue["events"].append(dict(version=state["version"], state="open"))
        blockers.append(f"{key}: {held[key]}. {issue.get('blocker', issue['claim'])}")
        for alias in aliases:
            pending.pop(alias, None)
    # Layout and other gates have no adjudicated issue to locate them.
    # Preserve the original instruction and rebind its line in this version.
    prior = {b.partition(": ")[0]: b.partition(": ")[2] for b in state.get("open_items", [])}
    locations = parent_locations(parent, candidate) if pending and parent else {}

    def rebind(match):
        mapped = locations.get(int(match[1]))
        return f"Line {mapped[0]}" if mapped else match[0]

    for key, reason in pending.items():
        detail = prior.get(key, "").removeprefix(reason + ". ")
        detail = re.sub(r"\bLine (\d+)", rebind, detail)
        blockers.append(f"{key}: {reason}" + (f". {detail}" if detail else ""))
    qualifications = [q for q in record.get("qualifications", []) if q.partition(": ")[0] not in held]
    return dict(record, repair_holds=held, status="held", blockers=blockers, qualifications=qualifications)


def project(directory, record, previous=None, *, include_current=False):
    """Reduce adjudications and delta receipts to distinct currently blocking issues."""
    from release_review import CITATIONS
    from review_revision import MATH_OBJECTION, report_keyword, saved_delta_findings
    text = source(directory)
    lines = text.splitlines()
    n = int(directory.name[1:])
    parent = directory.parent / f"v{n-1}"
    old = source(parent).splitlines() if n > 1 else []
    old_text = "\n".join(old)
    old_lines = set(old)
    replacements = {}
    for tag, a, b, c, d in SequenceMatcher(None, old, lines, autojunk=False).get_opcodes():
        if tag == "replace" and b-a == d-c:
            replacements.update(zip(old[a:b], lines[c:d]))
    previous = previous or {}
    issues = {k: dict(v) for k, v in previous.get("issues", {}).items()}
    messages = {s.partition(": ")[0]: s for s in record["blockers"]}
    qualified = {s.partition(": ")[0] for s in record.get("qualifications", [])}
    verdicts = {r["id"]: r for r in saved_delta_findings(directory)}
    handled = set()
    for issue in issues.values():
        aliases = issue["ids"]
        handled.update(aliases)
        if issue["state"] == "open" and any(verdicts.get(i, {}).get("resolved") for i in aliases) and not any(i in messages for i in aliases):
            issue["repaired_passage_sha256"] = issue["passage_sha256"]
            close_issue(issue, "delta-confirmed", n)
    candidate_state = read_record(directory / "round.json")
    from citation_sources import UNAVAILABLE, policy_ruling, round_pack
    pinned = round_pack(directory, candidate_state)
    if pinned and (receipt_digest := candidate_state.get("auto_verdict_sha256")):
        from citation_inventory import frozen
        verified = json.loads(frozen(directory.parents[1], directory / "auto-verdict.json", receipt_digest))
        closures = verified.get("pinned_citation_closures", {})
        for issue in issues.values():
            reason = next((closures[i] for i in issue["ids"] if i in closures), None)
            if reason and not issue.get("mathematical_ids"):
                issue["pinned_citation_closed"] = reason
                close_issue(issue, reason, n)
    candidate_rulings = candidate_state.get("candidate_rulings", [])
    required_by_owner = {r["id"] for r in (*candidate_rulings, *record.get("owner_rulings", []))
                         if r["decision"] == "require-fix"}
    failed_locations = {r["id"] for r in candidate_state.get("repair_locators", [])
                        if not verdicts.get(r["id"], {}).get("resolved")}
    owners = passage_rulings(directory, include_current=include_current, current_qualifications=qualified)
    rows = rules(directory)
    by_id = {r["id"]: r for r in rows}
    originals = read_record(directory / "findings.json")
    accept = accepting(candidate_state)
    citations = {row["reference"]: row for row in read_record(directory / "inputs" / CITATIONS).get("citations", [])
                 if "reference" in row}
    access = {key: label for key, row in citations.items()
              if (label := limitation(row, candidate_state.get("auto_review")))}
    categories = {r["id"]: r["category"] for r in record.get("obligations", [])}
    disclosures = [q for q in previous.get("checking_disclosures", []) if q in text]
    groups = {}
    bindings = {}
    for key, issue in issues.items():
        bindings.setdefault((issue["passage"], issue["claim"]), key)
    changed_bindings = {(replacements[passage], claim): key for (passage, claim), key in bindings.items()
                        if passage in replacements and passage not in lines}
    for r in rows:
        ident = r["id"]
        passage, claim = claim_identity(lines, r, by_id, n)
        key = bindings.get((passage, claim)) or changed_bindings.get((passage, claim)) or digest(passage, claim)
        choices = owners.get((digest(passage), claim), {})
        original = originals.get(ident, {})
        observation = original.get("observation", "")
        finding_text = " ".join([observation, r.get("reason", ""), r.get("edit", ""), claim])
        math = (originals.get(ident, {}).get("carried_math")
                or report_keyword(r.get("classification", "")) == "mathematical-error" or r.get("contested")
                or MATH_OBJECTION.search(finding_text) or r.get("lean_declaration") and r.get("lean_quote")
                or re.search(r"\b(?:missing hypothes(?:is|es)|wrong dependenc(?:y|ies))\b", finding_text, re.I))
        if original.get("unreadable_review") or (original.get("unclassified_review") and r["decision"] == "held"):
            math = False
        if math and issues.get(key, {}).get("pinned_citation_closed"):
            key = digest(passage, claim, "mathematical objection")
        owner = choices.get(ident)
        if choices and not owner:
            if math:
                # This finding needs its own disposition even if the adjudicator
                # grouped it under the exact same claim as the ruled finding.
                key = digest(passage, claim, "unruled math")
            else:
                owner = next(reversed(choices.values()))
        if r.get("checking_disclosure") is True and r.get("quote") and contains(passage, r["quote"]):
            disclosures.append(r["quote"])
        held = ident in messages or (owner and owner["id"] == ident and owner["decision"] == "require-fix")
        handled.add(ident)
        eligible = None
        ordinary_style = False
        if accept and held:
            evidence = r | {"category": categories.get(ident), "observation": observation}
            detail = messages.get(ident, "").partition(": ")[2]
            if not math and not owner:
                eligible = accept_class(ident, detail, evidence)
                ordinary_style = (
                    r["classification"] == "style" and issues.get(key, {}).get("state") in {None, "suggestion"}
                    and not eligible
                    and not any(r.get(field) for field in ("requires_repair", "citation_reference", "verifier_binding"))
                    and ident not in failed_locations and ident not in candidate_state.get("repair_holds", {})
                    and ident not in record.get("unresolved_revision", {})
                    and ident not in verdicts and ident not in required_by_owner
                    and not refuses_acceptance(detail, evidence, allow_manuscript_reference=True)
                    and not CITATION_CHECK.search(f"{detail} {finding_text}")
                )
        status = "open" if held else "closed"
        why = r["decision"]
        if ident in qualified and not held:
            why = "qualified"
        if owner and owner["decision"] != "require-fix":
            status, why = "closed", "ruled " + owner["id"]
        elif not accept and not math and r.get("access_only") is True and r.get("citation_reference") in access:
            status, why = "closed", "qualified"
        elif (held and (not accept or ordinary_style) and not math and not owner
              and r["decision"] != "held" and passage
              and (passage in old_lines or (len(quote := r.get("quote", "")) >= 12 and contains(passage, quote)
                                            and AnchorResolver(text).unique(quote) is not None
                                            and AnchorResolver(old_text).unique(quote) is not None))):
            status, why = "suggestion", "unchanged passage"
        citation_closure = None
        if pinned and not math and not owner and not accept:
            citation_closure = policy_ruling(finding_text)
            if (r.get("access_only") is True and access.get(r.get("citation_reference")) == UNAVAILABLE):
                citation_closure = UNAVAILABLE
        issue = issues.setdefault(key, dict(state="open", events=[dict(version=n, state="open")], resolution=why, ids=[], passage=passage,
                                            passage_sha256=digest(passage), claim=claim))
        if eligible:
            issue["limitation_class"] = eligible
        if accept and held:
            from repair_routing import EDITION_REFRESH, route_without_source_requests
            from review_history import observation_category

            category = categories.get(ident)
            if category in {None, "", "unknown"}:
                category = "A" if math else observation_category(r["classification"], observation)
            if category != "unknown":
                route = ("citation-fetch" if r.get("verifier_binding") or EDITION_REFRESH.search(r.get("edit", ""))
                         else route_without_source_requests(detail).kind)
                issue.update(category=category, route=route)
        if citation_closure or (issue.get("pinned_citation_closed") and not math):
            if not issue.get("pinned_citation_closed"):
                issue["pinned_citation_closed"] = citation_closure
                close_issue(issue, citation_closure, n)
            if ident not in issue["ids"]:
                issue["ids"] = [*issue["ids"], ident]
            continue
        # The same Lean excerpt on an incidental wording edit supplies no new evidence.
        referent = (digest(r["lean_declaration"], r["lean_quote"])
                    if r.get("lean_declaration") and r.get("lean_quote") else None)
        new_referent = referent and referent not in issue.get("referents", [])
        if new_referent:
            issue["referents"] = [*issue.get("referents", []), referent]
        returned = (key in previous.get("issues", {}) and issue["state"] == "closed"
                    and passage and passage not in old_lines)
        stale_ruling = (issue["resolution"].startswith("ruled ") and status == "open"
                        and issue["resolution"][6:] not in choices)
        if issue["passage"] != passage or returned or stale_ruling or (new_referent and issue["state"] == "closed"):
            issue.update(passage=passage, passage_sha256=digest(passage), representative=ident)
            regression = (issue.get("repaired_passage_sha256") == digest(passage)
                          or issue["resolution"] == "delta-confirmed" and key == digest(passage, claim))
            adverse = any(verdicts.get(i, {}).get("resolved") is False for i in issue["ids"])
            if held and (issue["state"] != "closed" or regression or adverse
                         or issue["resolution"].startswith("ruled ") or new_referent):
                issue["events"] = [*issue["events"], dict(version=n, state="reopened")]
                issue.update(state="open", resolution="changed passage")
        if math and ident not in issue.get("mathematical_ids", []):
            issue["mathematical_ids"] = [*issue.get("mathematical_ids", []), ident]
        if ident not in issue["ids"]:
            issue["ids"] = [*issue["ids"], ident]
        if accept and held and issue["resolution"].startswith("accepted-limitation:"):
            issue["events"] = [*issue["events"], dict(version=n, state="reopened")]
            issue.update(state="open", representative=ident, resolution="new evidence")
        if held and (ident == issue.get("representative", issue["ids"][0]) or "blocker" not in issue):
            issue["blocker"] = messages.get(ident, f"{ident}: {claim}").partition(": ")[2]
        groups.setdefault(key, []).append((status, why))
    for key, votes in groups.items():
        issue = issues[key]
        if key in previous.get("issues", {}) and issue["state"] == "closed":
            continue
        if any(status == "open" for status, _ in votes):
            issue["state"] = "open"
        elif key not in previous.get("issues", {}):
            status, why = votes[0]
            if status == "closed":
                close_issue(issue, why, n)
            else:
                issue.update(state=status, resolution=why)
    for issue in issues.values():
        if issue.get("pinned_citation_closed"):
            continue
        # Carry the location across an edit even when no reader repeats the
        # issue. A later rollback then counts as a change to this same passage.
        old_passage = issue["passage"]
        if old_passage in replacements and old_passage not in lines:
            issue.update(passage=replacements[old_passage], passage_sha256=digest(replacements[old_passage]))
        for ruling in candidate_rulings:
            if ruling["id"] in issue["ids"] and ruling["claim"] == issue["claim"]:
                issue.update(passage=lines[ruling["line"] - 1], passage_sha256=ruling["passage_sha256"])
        choices = owners.get((issue["passage_sha256"], issue["claim"]), {})
        owner = next((choices[i] for i in issue["ids"] if i in choices), None)
        unnamed_math = set(issue.get("mathematical_ids", [])) - choices.keys()
        pending = [r for r in candidate_rulings if r["id"] in issue["ids"] and (
            r["decision"] == "require-fix" and not verdicts.get(r["id"], {}).get("resolved")
            or r["decision"] == "accept-as-qualification" and r["id"] not in qualified)]
        failed = next((i for i in issue["ids"] if i in failed_locations), None)
        if failed:
            issue.update(state="open", representative=failed, blocker=messages.get(
                failed, issue["claim"]).removeprefix(failed + ": "))
        elif pending:
            ruling = pending[0]
            issue.update(state="open", representative=ruling["id"], blocker=messages.get(
                ruling["id"], ruling["reason"]).removeprefix(ruling["id"] + ": "))
        elif owner and unnamed_math and issue["state"] == "open":
            ident = next(i for i in issue["ids"] if i in unnamed_math)
            issue.update(representative=ident, blocker=messages.get(ident, issue["claim"]).removeprefix(ident + ": "))
        elif owner and owner["decision"] != "require-fix" and not unnamed_math:
            close_issue(issue, "ruled " + owner["id"], n)
    # Independently failed evidence, proof verdicts and delta checks survive reduction.
    gates = {}
    quals = list(record.get("qualifications", []))
    for item in previous.get("qualifications", []):
        ident, sep, disclosure = item.partition(": ")
        if sep and disclosure in text:
            quals.append(item)
        elif ident in handled and ident not in verdicts:
            gates[ident] = f"{ident}: Recheck the changed qualification disclosure"
    lookup = {}
    ledger_rows = {}
    verified_citations, unverified_citations = set(), set()
    historical_passages = {}
    finding_rows = {}
    required = failed_locations | {key for key, row in verdicts.items() if not row.get("resolved")}
    required.update(record.get("unresolved_revision", {}))
    required.update(row["id"] for row in record.get("owner_rulings", []) if row["decision"] == "require-fix")
    for v in range(1, n + 1):
        p = directory.parent / f"v{v}"
        if accept:
            state = candidate_state if v == n else read_record(p / "round.json")
            rulings = state.get("candidate_rulings", [])
            if v < n or include_current:
                rulings = [*rulings, *read_record(p / "disposition.json").get("owner_rulings", [])]
            required.update(row["id"] for row in rulings if row["decision"] == "require-fix")
            findings = originals if v == n else read_record(p / "findings.json")
            for row in rows if v == n else rules(p):
                ident = row["id"]
                finding_rows[ident] = row | {"observation": findings.get(ident, {}).get("observation", "")}
        entries = read_record(p / "inputs" / CITATIONS).get("citations", [])
        reviewed = text if v == n else source(p)
        if accept:
            # The disclosure can quote the very passage it documents.
            historical_passages[p.name] = with_limitations(reviewed, ())
        src = reviewed.splitlines()
        for row in entries:
            content_key = row.get("content_key") or citation_key(row, src)
            key = "citation/" + content_key
            if v == n:
                (verified_citations if row.get("status") == "VERIFIED" else unverified_citations).add(key)
            for kind, field in (("locator", "locator_reference"), ("citation", "reference")):
                if field in row:
                    ident = f"v{v}/{kind}/{row[field]}"
                    lookup[ident] = (key, limitation(row, candidate_state.get("auto_review")))
                    ledger_rows[ident] = (f"{kind}/{content_key}", row)
            if v == n and (label := limitation(row, candidate_state.get("auto_review"))):
                quals.append(f"{key}: {label}")
    for message in record["blockers"]:
        ident = message.partition(": ")[0]
        if ident in handled:
            continue
        key, label = lookup.get(ident, (message, None))
        if accept:
            gates.setdefault(message, message)
        elif not label or "Apply correction" in message:
            gates.setdefault(key, message if key == message else key + ": " + message.partition(": ")[2])
    for i in disclosure_lines(text, disclosures, candidate_state.get("layout_limits")):
        gates[digest(lines[i-1])] = f"Line {i}: Move the citation checking disclosure into the generated citation note."
    blockers = [v.get("representative", v["ids"][0]) + ": " + v.get("blocker", v["claim"]) for v in issues.values() if v["state"] == "open"]
    blockers.extend(gates.values())
    projected = dict(record, issues=issues, checking_disclosures=sorted(set(disclosures)), blockers=blockers,
                     qualifications=list(dict.fromkeys(quals)), status="held" if blockers else "ready for owner")
    projected = carry_holds(projected, candidate_state, old, lines)
    if accept:
        verified = verified_citations - unverified_citations
        prior = dict(previous, accepted=[
            item for item in previous.get("accepted", [])
            if not resolved_limitation(item, issues, verdicts, finding_rows, ledger_rows,
                                       verified, historical_passages, historical_passages[directory.name])
        ])
        projected = accept_open(projected, record, prior, n, finding_rows, ledger_rows, required)
        from review_triage import route
        projected = route(directory, projected, prior=previous)
    return projected


def resolved_limitation(item, issues, verdicts, findings, ledger, verified, manuscripts, text):
    """Retire disclosures only with new evidence about the original occurrence."""
    ident = item["id"]
    issue = issues.get(item["key"], {})
    if any(verdicts.get(alias, {}).get("resolved") for alias in {ident, *issue.get("ids", [])}):
        return True
    version = ident.partition("/")[0]
    finding = findings.get(ident, {})
    reference = finding.get("citation_reference") or (finding.get("verifier_binding") or {}).get("reference")
    key, citation = ledger.get(ident, ledger.get(f"{version}/citation/{reference}", ("", {})))
    if key and "citation/" + key.partition("/")[2] in verified:
        return True
    original = manuscripts.get(version, "")
    return cited_item_changed(original, text, citation, finding.get("quote") or issue.get("passage", ""),
                              metadata_only=item["class"] == "bibliography")


def cited_item_changed(original, current, citation, quote, *, metadata_only=False):
    from review_citations import locator_occurrences, result_occurrences
    from run_pipeline import BIB_LABEL, bibliography_entry_spans

    urls = {url for _, _, url in locator_occurrences(original)}
    linked = {url for _, _, url in locator_occurrences(quote)}
    if len(linked) == 1:
        locator, = linked
    else:
        locator = next((value for value in (citation.get("locator"), citation.get("url")) if value in urls), None)
    if locator in urls:
        current_urls = {url for _, _, url in locator_occurrences(current)}
        if metadata_only:
            locator = locator.partition("#")[0]
            current_urls = {url.partition("#")[0] for url in current_urls}
        if locator not in current_urls:
            return True

    brackets = re.findall(r"\[([\w.-]+)\]", quote)
    key = citation.get("key") or (brackets[0] if len(brackets) == 1 else "")
    if not key:
        return False

    def entries(text):
        matches = []
        for start, _, end in bibliography_entry_spans(text):
            entry = text[start:end]
            label = BIB_LABEL.match(entry)
            if label and key in label.groups():
                matches.append(entry[label.end():])
        return matches

    before, after = entries(original), entries(current)
    if len(before) == 1:
        identity = bibliography_identity(before[0])
        if not any(identity == bibliography_identity(entry) for entry in after):
            return True
    if not before and f"[{key}]" in original and f"[{key}]" not in current:
        return True

    if metadata_only or not (result := citation.get("result") or citation.get("locator")) or result in urls:
        return False

    from review_locators import requirements

    def locations(text):
        known = {key: entries(text)}
        explicit = {(k, point.casefold()) for kind, k, point, *_ in requirements(text, known) if kind == "pinpoint"}
        return explicit | {(k, point.casefold()) for k, point, _, _ in result_occurrences(text)}

    try:
        item = key, result.casefold()
        return item in locations(original) and item not in locations(current)
    except PipelineError:
        return False


def bibliography_identity(entry):
    from review_citations import locator_occurrences

    links = list(locator_occurrences(entry))
    for start, end, _ in reversed(links):
        entry = entry[:start] + " " + entry[end:]
    entry = re.sub(r"</?(?:i|em|b|strong|span|sub|sup)(?:\s+[^<>]*)?>", "", unescape(entry), flags=re.I)
    entry = re.sub(r"\\(?:emph|textit|textbf|textsc|texttt)\s*(?=\{)", "", entry)
    # Page and volume locators are not part of the bibliographic metadata.
    entry = re.sub(r"\b(?:pp?\.|pages?\s|vol\.?\s|no\.\s|issue\s)\s*"
                   r"\d+(?:\s*[-–]\s*\d+)?\b", "", entry, flags=re.I)
    words = "".join(c for c in unicodedata.normalize("NFKC", entry).casefold() if c.isalnum())
    return words, frozenset(url.partition("#")[0] for _, _, url in links)


def accept_open(record, raw, previous, version, findings, ledger, required):
    """Settle only positively classified blockers whose related evidence is safe."""
    from citation_problem import MISSING_EVIDENCE, SOURCE_DISPUTES, problem

    disputed = {ident.partition("/")[0] + "/citation/" + row["citation_reference"]
                for ident, row in findings.items()
                if problem(row) in SOURCE_DISPUTES and isinstance(row.get("citation_reference"), str)}
    from review_triage import contradictory
    accepted = {row["key"]: dict(row) for row in previous.get("accepted", [])}
    required = required | record.get("repair_holds", {}).keys()
    required_sources = {ledger[key][0] for key in required if key in ledger}
    issues = {issue.get("representative", issue["ids"][0]): (key, issue)
              for key, issue in record["issues"].items() if issue["state"] == "open"}
    typed = {r["id"]: r for r in raw.get("obligations", [])}
    messages = {}
    for blocker in raw["blockers"]:
        ident, _, detail = blocker.partition(": ")
        messages.setdefault(ident, []).append(detail)
    remaining = []
    for blocker in record["blockers"]:
        ident, _, message = blocker.partition(": ")
        stable, citation = ledger.get(ident, (re.sub(r"^v\d+/", "", ident), {}))
        key, issue = issues.get(ident, (stable, {}))
        finding = findings.get(ident, {})
        category = typed.get(ident, {}).get("category")
        row = (finding or citation) | {"category": category}
        related = issue.get("ids", ())
        refused = (ident in required or stable in required_sources or required.intersection(related)
                   or refuses_acceptance(". ".join(messages.get(ident, [message])),
                                      row | {"mathematical_ids": issue.get("mathematical_ids")})
                   or any(refuses_acceptance(". ".join(messages.get(alias, [])),
                                             findings.get(alias, {}) | typed.get(alias, {}))
                          for alias in related))
        reference = ident.partition("/")[0] + "/citation/"
        linked = ledger.get(reference + str(finding.get("citation_reference")), ("", {}))[1]
        missing_evidence = (problem(row) == MISSING_EVIDENCE and not contradictory(row)
                            and not contradictory(linked) and reference + str(citation.get("reference")) not in disputed
                            and all(alias not in findings or (problem(findings[alias]) == MISSING_EVIDENCE
                                                              and not contradictory(findings[alias])) for alias in related))
        kind = accept_class(ident, message, row) if missing_evidence and not refused else None
        if kind and any(not accept_class(alias, detail, row if alias == ident else (
                            findings.get(alias, {}) | typed.get(alias, {})))
                        for alias in {ident, *related} for detail in messages.get(alias, ())):
            kind = None
        if not kind:
            remaining.append(blocker)
            accepted.pop(key, None)
            continue
        item = accepted.get(key, {})
        if item.get("class") != kind:
            label = ((row.get("verifier_binding") or {}).get("claim") or row.get("claim")
                     if kind == "coverage" else None)
            label = label or citation.get("reference_key") or citation.get("key") or ident
            detail = (reference_label(message, row) or "").lower() if kind == "reference" else ""
            item = accepted[key] = {
                "key": key, "id": ident, "class": kind, "item": message, "label": label, "detail": detail,
                "first_version": version, "last_version": version, "returns": 0, "problem": MISSING_EVIDENCE,
            }
        item["problem"] = MISSING_EVIDENCE
        source = citation
        if not source and (reference := finding.get("citation_reference")):
            _, source = ledger.get((ident.partition("/")[0] + "/citation/" + reference), ("", {}))
        if source.get("reference_key") and source.get("title"):
            item.update(reference_key=source["reference_key"], title=source["title"])
        if version > item["last_version"]:
            item.update(last_version=version, returns=item["returns"] + 1)
        if issue:
            close_issue(issue, "accepted-limitation:" + kind, version)
    current = sorted(accepted.values(), key=lambda row: (row["class"], row["id"]))
    return dict(record, status="held" if remaining else "ready for owner", blockers=remaining,
                accepted=current)


def two_rounds_without_improvement(counts):
    """Return the tail since the last strict improvement after at least two attempts."""
    if len(counts) < 3:
        return ()
    best = min(counts)
    first = counts.index(best)
    return counts[first:] if len(counts) - first >= 3 else ()


def not_converging(root, version, current=None):
    state = read_record(root / f"v{version}/round.json")
    if not (converging(state) or accepting(state)):
        return None
    rounds = [(current if n == version and current is not None else read_record(root / f"v{n}/disposition.json"))
              for n in range(1, version + 1)]
    from layout_stage import PENDING

    modern = converging(state)
    holds = [r["blockers"] for r in (rounds if modern else rounds[-3:]) if "blockers" in r]
    counts = [sum(b not in {DOCUMENT_LIMITATIONS, PENDING} and
                  not (modern and b.startswith("Owner decision pending: ")) for b in blockers)
              for blockers in holds]
    if modern:
        flat = ()
        if rounds[-1].get("blockers"):
            if counts[-1]:
                # Ready and documentation-only rounds end the previous run of open findings.
                start = max((i + 1 for i, count in enumerate(counts) if count == 0), default=0)
                flat = two_rounds_without_improvement(counts[start:])
            else:
                # A real ready result ends the hold. Repeated zero-count holds can still stall.
                start = max((i + 1 for i, blockers in enumerate(holds) if not blockers), default=0)
                current_holds = set(holds[-1])
                if sum(set(blockers) == current_holds for blockers in holds[start:]) >= 3:
                    return "Review remained held at zero open findings after two further attempts."
    else:
        flat = counts if len(counts) == 3 and counts[2] >= counts[1] >= counts[0] and counts[2] > 0 else ()
    if flat:
        return "Open findings did not decrease in two consecutive review-and-fix rounds (" + ", ".join(map(str, flat[-3:])) + ")."

    # Check for returns across the entire review, including ready rounds.
    # The projection retains issue IDs only when it can bind the claim to
    # the same passage or to a mapped replacement. A class alone is too broad.
    repaired, returns = set(), {}
    previous_open = set()
    for n, record in enumerate(rounds, 1):
        opened, currently_open = {}, set()
        accepted = {r.get("key") for r in record.get("accepted", [])}
        for issue_id, issue in record.get("issues", {}).items():
            if issue_id in accepted or issue.get("resolution", "").startswith("accepted-limitation:"):
                continue
            key = issue.get("representative") or issue["ids"][0]
            kind = issue.get("limitation_class") or accept_class(key, issue.get("blocker", issue.get("claim", "")), issue)
            if not kind:
                category, route = issue.get("category"), issue.get("route")
                if category in {None, "", "unknown"} or route in {None, "", "unknown"}:
                    continue
                kind = f"{category}/{route}"
            events = {e["state"] for e in issue.get("events", []) if e["version"] == n}
            if issue["state"] == "open":
                currently_open.add(issue_id)
                if "reopened" in events or "open" in events and issue_id not in previous_open:
                    opened[issue_id] = (key, kind)
            if issue["state"] == "closed" and "closed" in events and (
                    issue.get("resolution") == "delta-confirmed" or issue.get("pinned_citation_closed")):
                repaired.add(issue_id)
        for issue_id in sorted(opened.keys() & repaired):
            repaired.remove(issue_id)
            returns[issue_id] = returns.get(issue_id, 0) + 1
            if returns[issue_id] >= 3 and n == version and counts and counts[-1]:
                key, kind = opened[issue_id]
                return f"Finding {key} ({kind}) returned three times after repair."
        previous_open = currently_open
    return None


def stalled(current, previous, *, root=None):
    if root is not None:
        state = read_record(root / f"v{current.get('version', 0)}/round.json")
        if converging(state) or accepting(state):
            return bool(not_converging(root, current["version"], current))
    return ("issues" in current and "issues" in previous and bool(current["blockers"])
            and len(current["blockers"]) >= len(previous["blockers"]))


def issues_md(root, current, stop=None):
    version = current.get("version", 0)
    manuscript = current.get("manuscript")
    path = root / manuscript if manuscript else None
    lines = path.read_text().splitlines() if path and path.is_file() else ()
    title = next((line[2:].strip() for line in lines if line.startswith("# ")), "")
    lines = [f"# Known issues: {title or root.parent.name} v{version}",
             "", f"Disposition: {current.get('status', 'review pending')}.",
             "", "## Accepted limitations", ""]

    def cell(value):
        return " ".join(str(value).split()).replace("|", "&#124;")

    works = defaultdict(Counter)
    other = []
    scope = {
        "bibliography": "bibliography metadata not confirmed",
        "locator": "page or section locator not confirmed",
        "reference": "source copy not checked",
        "coverage": "support for the cited statement not checked",
    }
    for row in current.get("accepted", []):
        if row.get("reference_key") or row.get("title"):
            works[row.get("reference_key", ""), row.get("title", "")][scope[row["class"]], row["item"]] += 1
        else:
            other.append(row)
    if works:
        lines.extend(["| Reference key | Cited work | Places | What was not checked |",
                      "| --- | --- | --- | --- |"])
        for (key, title), counts in sorted(works.items()):
            details = []
            for (check, reason), count in sorted(counts.items()):
                places = "place" if count == 1 else "places"
                details.append(f"{count} {places}: {check} ({reason.rstrip('.')})")
            lines.append("| " + " | ".join(map(cell, (key, title, sum(counts.values()), "<br>".join(details)))) + " |")
    if other:
        if works:
            lines.append("")
        lines.extend(["| ID | Class | First seen | Times returned | Item |", "| --- | --- | --- | --- | --- |"])
        for row in other:
            lines.append("| " + " | ".join(map(cell, (row["id"], row["class"], f"v{row['first_version']}",
                                                     row.get("returns", 0), row["item"]))) + " |")
    if not (works or other):
        lines.append("None.")
    if blockers := current.get("blockers"):
        from release_review import CITATIONS

        lines.extend(["", "## Open items", ""])
        ledgers = {}
        open_works = defaultdict(Counter)
        for blocker in blockers:
            ident, _, reason = blocker.partition(": ")
            match = re.fullmatch(r"(v\d+)/(citation|locator)/(.+)", ident)
            if match:
                version_name, kind, reference = match.groups()
                if version_name not in ledgers:
                    entries = read_record(root / version_name / "inputs" / CITATIONS).get("citations", [])
                    ledgers[version_name] = {(k, row[field]): row for row in entries
                                             for k, field in (("citation", "reference"), ("locator", "locator_reference"))
                                             if field in row}
                evidence = ledgers[version_name].get((kind, reference), {})
                if evidence.get("reference_key") and evidence.get("title"):
                    open_works[evidence["reference_key"], evidence["title"]][reason] += 1
                    continue
            lines.append(f"- {cell(blocker)}")
        for (key, title), counts in sorted(open_works.items()):
            reasons = ", ".join(f"{cell(reason)} ({count})" for reason, count in sorted(counts.items()))
            lines.append(f"- {cell(key)} — {cell(title)} ({sum(counts.values())} open): {reasons}.")
    if owner_items := current.get("owner_items"):
        lines.extend(["", "## Owner decisions", ""])
        for topic in sorted({row["topic"] for row in owner_items}):
            lines.append("- credits wording awaits owner" if topic == "credits" else f"- {cell(topic)} awaits owner")
    if operational := current.get("operational"):
        lines.extend(["", "## Operational review issues", ""])
        lines.extend(f"- {cell(row['id'])}. {cell(row['detail'])}" for row in operational)
    state = read_record(root / f"v{version}/round.json")
    optional_note = state.get("internal_gate", {}).get("optional_words", {})
    if optional_note.get("layout_qualification") and path and path.is_file():
        from run_pipeline import optional_material_counts, optional_material_summary
        optional, total = optional_material_counts(path.read_text(encoding="utf-8"), protect_examples=True)
        if optional * 100 > 15 * total or optional_note.get("reader_finding"):
            note = optional_material_summary(optional, total) + " " if total else ""
            if optional_note.get("reader_finding"):
                note += "A gate reader identified additional optional material. "
            lines.extend(["", "## Optional-material limitation", "", note + "The gate's optional-material target remains open."])
    if stop:
        lines.extend(["", "## Stop reason", "", stop])
    from operational_issues import section
    return "\n".join(lines).rstrip() + (section(root.parent) or "\n")


def applied_at(lines, revised):
    """Locate substantive changes, preserving repeated text at other positions."""
    from review_quotes import quote_regions
    from review_revision import changed_parts
    changes = {}
    for op, a, b, c, d in SequenceMatcher(None, lines, revised, autojunk=False).get_opcodes():
        if op == "insert":
            if a and any(line.strip() for line in revised[c:d]):
                changes.setdefault(a, []).append((len(lines[a-1]), len(lines[a-1])))
            continue
        if op == "equal":
            continue
        for i in range(a, b):
            new = revised[c+i-a] if c+i-a < d else ""
            if " ".join(lines[i].split()) != " ".join(new.split()):
                changes.setdefault(i+1, []).extend((start, end) for start, end, replacement in
                    changed_parts(lines[i], new) if lines[i][start:end].strip() or replacement.strip())
    def touched(ruling):
        line = ruling["line"]
        regions = quote_regions(lines, line, ruling["quote"])
        if not regions and 0 < line <= len(lines):
            regions = [(line, 0, len(lines[line-1]))]
        return any(left < stop and right > start or left == right and start <= left <= stop
                   for n, start, stop in regions for left, right in changes.get(n, []))
    return touched


def parent_locations(original, parent):
    """Map adjudicated lines to their current passage after earlier repair attempts."""
    locations = {}
    for op, a, b, c, d in SequenceMatcher(None, original, parent, autojunk=False).get_opcodes():
        for i in range(a, b):
            if op == "equal" or op == "replace" and b-a == d-c:
                locations[i+1] = (c + i-a + 1,)
            elif c < d:
                locations[i+1] = range(c+1, d+1)
            else:
                # A deleted passage can be restored at its surviving boundary.
                locations[i+1] = range(max(1, c), min(len(parent), c+1) + 1)
    return locations


def preflight(directory, candidate, *, resume=False, candidate_rulings=(), repair_locators=None,
              layout_limits=None, verified_repairs=(), repair_holds=(), concordance_changed=False,
              strict=True, continue_editorial=False):
    from review_candidate import verify_locators
    from review_layout import candidate_errors, release_blockers, repair_errors, report_preflight, review_admission_errors, waivers
    parent = source(directory)
    state = read_record(directory / "round.json")
    from front_matter import citation_text, require
    fields = state.get("front_matter")
    structural = []
    if fields:
        try:
            require(fields, candidate)
        except PipelineError as error:
            structural.append(str(error))
    current = read_record(directory / "disposition.json")
    n = state["version"]
    prior = read_record(directory.parent / f"v{n-1}/disposition.json")
    if stalled(current | {"version": n}, prior, root=directory.parent):
        rechecked = set(current.get("repair_holds", {})).intersection(verified_repairs)
        if not (resume and (parent != candidate or rechecked or concordance_changed)):
            structural.append("Convergence stopped. Qualify named items, repair with --resume-after-repair, or stop. "
                              "See ISSUES.md for the existing holds.")
            structural.extend(current["blockers"])
    gaps = []
    repairs = []
    owners = passage_rulings(directory)
    surviving = {digest(line) for line in candidate.splitlines()}
    signed = {ident: row for (passage, _), choices in owners.items() for ident, row in choices.items()
              if passage in surviving or row["decision"] == "require-fix"}
    active = current.get("issues")
    accepted_ids = {i for v in (active or {}).values() if v["state"] == "open" for i in v["ids"]}
    historical = {b.partition(": ")[0] for b in current.get("blockers", [])}
    parent_lines = parent.splitlines()
    located = {}
    if repair_locators is not None:
        try:
            located = verify_locators(parent, candidate, repair_locators)
        except PipelineError as error:
            structural.append(str(error))
    unused = set(located)
    decisions = {r["id"]: r for r in candidate_rulings}
    touched = applied_at(parent_lines, candidate.splitlines())
    for v in range(1, n+1):
        path = directory.parent / f"v{v}"
        lines = source(path).splitlines()
        locations = None
        rows = {r["id"]: r for r in rules(path)}
        for r in rows.values():
            owner = decisions.get(r["id"], signed.get(r["id"], {}))
            if r["decision"] not in {"accept", "partly"} and not (owner.get("id") == r["id"] and owner["decision"] == "require-fix"):
                continue
            if active is not None and r["id"] not in accepted_ids:
                continue
            if v < n and active is None and r["id"] not in historical:
                continue
            if owner and owner["decision"] != "require-fix":
                continue
            if locations is None:
                locations = parent_locations(lines, parent_lines)
            parent_lines_for_repair = locations.get(r["line"], ())
            location = located.get(r["id"])
            repairs.append((r, parent_lines_for_repair, location["line"] if location else None))
            if location:
                unused.remove(r["id"])
                continue
            if r["id"] in repair_holds:
                # A deferred obligation must stay open in the new disposition.
                continue
            if r["id"] in verified_repairs:
                continue
            if not any(touched(dict(r, line=line)) for line in parent_lines_for_repair):
                gaps.append(r["id"] + ": " + r["edit"])
    from post_gate import CUT_OR_CORRECT, preservation_errors
    authorized = {line for row, lines, _ in repairs
                  if CUT_OR_CORRECT.search(row.get("edit", "")) for line in lines}
    structural.extend(preservation_errors(parent, candidate, authorized=authorized, review_revision=True))
    gaps.extend(f"{key}: repair locator does not name an open repair" for key in sorted(unused))
    layout_errors, growth = [], []
    layout_text = citation_text(candidate, fields)
    if layout_limits is not None:
        waived = waivers(directory, include_current=True)
        legacy = "concordance" not in state
        layout_errors = (candidate_errors(layout_text, layout_limits, waived, legacy_concordance=legacy)
                         if strict else release_blockers(layout_text, layout_limits, waived))
        growth = repair_errors(parent, candidate, layout_limits, repairs, run=directory.parents[1],
                               legacy_concordance=legacy)
    disclosures = list(disclosure_lines(layout_text, current.get("checking_disclosures", []), layout_limits))
    if continue_editorial:
        mandatory = review_admission_errors(layout_text, layout_limits, waived) if layout_limits is not None else []
        layout_errors = [failure for failure in layout_errors if failure not in mandatory]
        from operational_issues import record
        for finding in [*layout_errors, *growth, *(f"Line {n}: checking disclosure needs relocation." for n in disclosures)]:
            record(directory.parents[1], "Review layout and wording", finding)
        layout_errors, growth, disclosures = mandatory, [], []
    report_preflight(("Review state", structural), ("Layout checks failed", layout_errors),
                     ("Layout growth guard", growth), ("Repair completeness gaps", gaps),
                     citation_lines=disclosures)


def excerpts(directory, candidate):
    from review_collateral import select_targets
    targets, _ = select_targets({directory.name: source(directory)}, candidate)
    include = {r["after"].strip() for r in targets.values() if r.get("after")}
    current = read_record(directory / "disposition.json")
    open_ids = {s.partition(": ")[0] for s in current.get("blockers", [])}
    include.update(v["passage"] for v in current.get("issues", {}).values() if v["state"] == "open")
    include.update(anchor(source(directory).splitlines(), r) for r in rules(directory) if r["id"] in open_ids)
    from review_revision import manuscript_blocks
    if not include or not any(s and s in candidate for s in include):
        # Same-byte evidence/decision changes still need a passage at which
        # the panel can assess the revised evidence and its attribution.
        credits = re.search(r"^## (?:About this document|Build and revision record).*?(?=^## |\Z)", candidate, re.M | re.S)
        if credits:
            include.update(b.strip() for b in manuscript_blocks(credits[0]))
    return "".join(b if b.strip() in include or any(l in include for l in b.splitlines() if l)
                   else "\n" * b.count("\n") for b in manuscript_blocks(candidate))


def disclosure_lines(text, quotes, layout_limits):
    if layout_limits is not None:
        from review_layout import freehand_lines
        return freehand_lines(text, quotes)
    return (i for i, line in enumerate(text.splitlines(), 1)
            if CHECK_CLAIM.search(line) or any(q in line for q in quotes))


def check_disclosures(candidate, layout_limits=None):
    gaps = list(map(str, disclosure_lines(candidate, (), layout_limits)))
    if gaps:
        raise PipelineError("Remove freehand citation checking disclosures on lines " + ", ".join(gaps))


def visible_ledger(state, ledger):
    if not enabled(state) or state.get("review_scope") != "changes":
        return ledger
    visible = {n for n, line in enumerate(state["scope_text"].splitlines(), 1) if line.strip()}
    rows = [r for r in ledger.get("citations", []) if r.get("line") in visible]
    return dict(manuscript_sha256=state["manuscript_sha256"], citations=rows, fetches={})
