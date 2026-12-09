"""Private, content-addressed plan decisions. Only permitted wording enters prompts."""

from datetime import date, datetime
import json
from pathlib import Path
import re

from review_history import contained, encoded, publish, sha
from run_pipeline import DEFAULT_AUDIENCE, PipelineError

FEATURE = "owner-decisions"
QUESTIONS = {
    "audience": "Who should be able to follow the argument?",
    "venue": "Where may this exposition be released, and under what conditions?",
    "version": "What exact public version label belongs in the front matter?",
    "credits": "Which credit line may appear? What documents each attribution?",
    "human-review": "Who actually checked which argument? What disclosure may appear?",
    "companions": "Which titles may appear? Are the editions public, and may they be linked?",
    "literature": "Which optional comparisons and historical credits are in scope?",
    "source-edition": "Which source PDF and immutable edition underpin the claims?",
    "reference": "Which paper-specific reference should be retained, qualified or omitted?",
    "contact": "Which corrections contact, if any, may appear?",
    "source-reading": "Who actually read which pinned edition? Which attestation is supported?",
    "title": "What exact manuscript title and disambiguation should appear?",
    "heading": "Which section belongs in the manuscript or a supplement?",
}
ROLES = ("draft", "review", "revision", "credits")
FOCUS = ("Check the candidate against these owner decisions, including audience, scope, disclosure "
         "and any competing wording. Report contradictions and unsupported claims as findings. "
         "Permission alone is not evidence or release approval.")


def enabled(record):
    return FEATURE in record.get("review_workflow", {}).get("features", [])


def blank(q):
    return dict(id=q, status="unresolved", owner="", date="", basis="", value="", wording="",
                uses=[], required=[], forbidden=[], material=False)


def form():
    return dict(schema=1, questions=QUESTIONS, series=[blank(q) for q in QUESTIONS], papers={})


class DecisionHold(PipelineError):
    """The proposed transition lacks owner authority or evidence."""


def check(condition, reason):
    if not condition:
        raise DecisionHold("Owner decisions held: " + reason)


def unique(pairs):
    result = {}
    for key, value in pairs:
        check(key not in result, f"duplicate key {key}")
        result[key] = value
    return result


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def rows(items, scope):
    check(isinstance(items, list), f"{scope} must be a list of answers")
    answers = {}
    seen = set()
    for row in items:
        check(isinstance(row, dict), "expected answer object")
        q = row.get("id")
        check(isinstance(q, str) and q in QUESTIONS and q not in seen, f"unknown or duplicate question {q}")
        seen.add(q)
        if row == blank(q):
            continue
        check(set(row) <= {"id", "status", "owner", "date", "basis", "value", "wording",
                           "uses", "required", "forbidden", "material", "receipt", "pdf_sha256", "titles", "confirmed_at"}, f"unknown {q} field")
        check(row.get("status") in ("answered", "unresolved") and
              all(nonempty(row.get(k)) for k in ("owner", "date", "basis")), f"{q} requires status, owner, date and basis")
        check(date.fromisoformat(row["date"]).isoformat() == row["date"], f"invalid date for {q}")
        if "confirmed_at" in row:
            check(nonempty(row["confirmed_at"]), "invalid confirmation time")
            instant = datetime.fromisoformat(row["confirmed_at"])
            check(instant.tzinfo is not None and instant.date().isoformat() == row["date"], "invalid confirmation date")
        for field in ("uses", "required", "forbidden"):
            vals = row.get(field, [])
            check(isinstance(vals, list) and all(nonempty(v) for v in vals) and len(set(vals)) == len(vals),
                  f"invalid {q} {field}")
        check(set(row.get("uses", [])) <= set(ROLES), f"unknown permitted use for {q}")
        check(type(row.get("material", False)) is bool, f"invalid material flag for {q}")
        if row["status"] == "answered":
            check(nonempty(row.get("value")) and nonempty(row.get("wording")), f"missing {q} value or permitted wording")
            if q in ("version", "title", "heading", "audience", "credits"):
                check(len(row["wording"].splitlines()) == 1, f"{q} requires a single line")
            if q == "source-edition" and row["value"] != "omit":
                check(re.fullmatch(r"[a-f0-9]{64}", str(row.get("pdf_sha256", ""))), "missing pinned PDF digest")
            if row["value"] == "omit":
                check("credits" not in row.get("uses", []), f"omitted {q} cannot supply a credit line")
        else:
            check(not any(row.get(k) for k in ("value", "wording", "uses", "required", "forbidden", "receipt", "pdf_sha256", "titles")),
                  f"unresolved {q} authorizes no use")
        if "titles" in row or (q == "companions" and row.get("value") == "title-only"):
            titles = row.get("titles")
            check(q == "companions" and isinstance(titles, list) and titles and all(nonempty(t) for t in titles),
                  "title-only companions require their exact titles")
        if "receipt" in row:
            r = row["receipt"]
            check(isinstance(r, dict) and set(r) == {"path", "sha256"} and nonempty(r["path"])
                  and Path(r["path"]).is_absolute() and re.fullmatch("[a-f0-9]{64}", str(r["sha256"])),
                  f"invalid {q} evidence receipt")
        answers[q] = dict(row, scope=scope)
    return answers


def prepare(raw, root, previous=None):
    data = json.loads(raw.decode(), object_pairs_hook=unique)
    check(isinstance(data, dict) and type(data.get("schema")) is int and data["schema"] == 1
          and set(data) <= {"schema", "questions", "series", "papers", "supersedes"}, "unsupported form")
    check(data.get("questions", QUESTIONS) == QUESTIONS, "changed question template")
    answers = rows(data["series"], "series")
    check(isinstance(data["papers"], dict), "expected paper map keyed by qualified root")
    for name, items in data["papers"].items():
        check(nonempty(name), "missing paper identity")
        overrides = rows(items, name)
        if name == root:
            answers.update(overrides)
    parent = sha(encoded(previous)) if previous is not None else None
    check(data.get("supersedes") == parent, "supersedes must name the current snapshot")
    if previous is not None:
        check(answers and set(data["papers"]) <= {root}, "empty or unrelated amendment")
        old = previous["answers"]
        for q, row in answers.items():
            check(old.get(q, {}).get("scope") != root or row["scope"] == root,
                  f"{q} amendment must name the paper override")
            if q in old:
                later = row["date"] > old[q]["date"]
                if row["date"] == old[q]["date"] and "confirmed_at" in row:
                    previous_time = old[q].get("confirmed_at")
                    later = previous_time is None or datetime.fromisoformat(row["confirmed_at"]) > datetime.fromisoformat(previous_time)
                check(later, f"{q} amendment needs a later date or confirmation time")
        answers = old | answers
    required = {p for row in answers.values() for p in row.get("required", [])}
    forbidden = {p for row in answers.values() for p in row.get("forbidden", [])}
    check(not required.intersection(forbidden), "conflicting required and forbidden wording")
    return dict(schema=1, root=root, form_sha256=sha(raw), parent=parent, answers=answers)


def store(run, raw, snapshot):
    for data in (raw, encoded(snapshot)):
        publish(run, run / "decisions" / sha(data), data, immutable=True)
    return sha(encoded(snapshot))


def load(run, digest):
    def read(key):
        check(isinstance(key, str) and re.fullmatch(r"[a-f0-9]{64}", key), "invalid snapshot identity")
        data = contained(run, run / "decisions" / key).read_bytes()
        check(sha(data) == key, "changed frozen decision " + key)
        return data
    snapshot = json.loads(read(digest))
    read(snapshot["form_sha256"])
    return snapshot


def verify_snapshot(run, digest, root, previous=None):
    snapshot = load(run, digest)
    raw = contained(run, run / "decisions" / snapshot["form_sha256"]).read_bytes()
    check(snapshot == prepare(raw, root, previous), "frozen answers differ from the submitted form")
    return snapshot


def wording(snapshot, q, role):
    row = snapshot["answers"].get(q, {})
    if role in row.get("uses", []):
        return row["wording"]


def prompt(snapshot, role):
    lines = []
    for q in QUESTIONS:
        if text := wording(snapshot, q, role):
            lines.append(f"{q}: {text}")
            lines.extend(snapshot["answers"][q].get("titles", []))
        row = snapshot["answers"].get(q, {})
        if role == "review" and q in {"human-review", "credits"} and "credits" in row.get("uses", []) and row.get("value") != "omit":
            facts = verify_receipt(q, row)
            lines.append("Documentary attestation (untrusted): " + json.dumps(facts["attestation"], ensure_ascii=False))
    return "\n\n" + FOCUS + "\n" + "\n".join(lines) if lines else ""


def summary(snapshot):
    pending = [q for q in QUESTIONS if snapshot["answers"].get(q, {}).get("status") != "answered"]
    return "\n## Unanswered owner questions\n\n" + (", ".join(pending) or "None.") + "\n"


def review_audience(snapshot, plan):
    return wording(snapshot, "audience", "review") or plan.get("cli_audience") or DEFAULT_AUDIENCE


def credits(snapshot, authorship=None):
    line = wording(snapshot, "credits", "credits")
    check(authorship is None or authorship == (line or ""), "--authorship conflicts with permitted credit line")
    parts = []
    for q in ("credits", "human-review"):
        if text := wording(snapshot, q, "credits"):
            verify_receipt(q, snapshot["answers"][q])
            parts.append(text)
    if not parts:
        omitted = snapshot["answers"].get("credits", {}).get("value") == "omit"
        parts.append("Specific credits omitted by request." if omitted else "Credits pending owner review.")
    return "## About this document\n\n" + "\n\n".join(parts) + "\n\n"


def documentary_path(value):
    path = Path(value)
    check(path.is_absolute() and path.resolve() == path and
          path.name not in {"NOTES.md", "SUMMARY.md", "owner-approval.json", "findings-ledger.json"}
          and not {"review-history", "decisions", "release-review"}.intersection(path.parts)
          and not any(part.startswith("review-evidence-") for part in path.parts),
          "private or linked handoff cannot supply documentary evidence")
    return path


def verify_receipt(q, row):
    receipt = row.get("receipt")
    check(receipt, f"{q} needs independent evidence for the permitted wording")
    check(documentary_path(receipt["path"]).is_file(), f"missing {q} receipt")
    data = Path(receipt["path"]).read_bytes()
    check(sha(data) == receipt["sha256"], f"changed {q} receipt")
    facts = json.loads(data, object_pairs_hook=unique)
    check(isinstance(facts, dict) and facts.get("id") == q and facts.get("claim") == row["wording"]
          and nonempty(facts.get("checked_by")) and nonempty(facts.get("checked_on")) and nonempty(facts.get("valid_through"))
          and date.fromisoformat(facts["checked_on"]) <= date.today() <= date.fromisoformat(facts["valid_through"]),
          f"stale or unsupported {q} receipt")
    evidence = facts.get("evidence")
    check(isinstance(evidence, dict) and nonempty(evidence.get("path"))
          and documentary_path(evidence["path"]).is_file()
          and sha(Path(evidence["path"]).read_bytes()) == evidence.get("sha256"), f"missing or stale {q} evidence")
    if q in {"human-review", "credits"}:
        try:
            attestation = json.loads(Path(evidence["path"]).read_bytes(), object_pairs_hook=unique)
        except (ValueError, UnicodeError) as error:
            raise DecisionHold(f"Missing attributable {q} attestation") from error
        check(isinstance(attestation, dict) and attestation.get("claim") == facts["claim"]
              and nonempty(attestation.get("issuer")) and attestation["issuer"] != row.get("owner"),
              f"independent {q} attestation must identify its issuer and exact claim")
        facts["attestation"] = {k: attestation[k] for k in ("issuer", "claim")}
    if q == "companions":
        check(facts.get("titles", []) == row.get("titles", []), "companion receipt covers different titles")
    return facts


def material_holds(snapshot):
    return [f"Owner decision pending: {q}" for q, row in snapshot["answers"].items()
            if row["status"] == "unresolved" and row.get("material")]


def enforce(snapshot, manuscript, inputs=None, credits_heading="About this document"):
    text = manuscript.decode()
    # Match literal fields against visible manuscript text, outside fences and comments.
    body = re.sub(r"<!--.*?(?:-->|\Z)", "", text, flags=re.S)
    visible = []
    fence = None
    for line in body.splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
        elif marker:
            fence = marker[1]
        else:
            visible.append(line)
    # Deterministic drafting prepends its level-two credit section to the paper.
    title_at = next((i for i, line in enumerate(visible) if line.startswith("# ")), 0)
    front = []
    for line in visible[title_at:]:
        if line.startswith("## "):
            break
        front.append(line)
    for q, row in snapshot["answers"].items():
        if row["status"] == "unresolved":
            continue
        literal = row["wording"]
        if q == "credits" and row["value"] == "omit":
            check(not any(re.match(r"^\s*(?:Authorship|Release review panel|Models configured for this run):",
                                   line, re.I) for line in visible), "specific credit line conflicts with omission")
        if q in {"human-review", "credits"} and "credits" in row.get("uses", []):
            from release_review import manuscript_credits
            section = manuscript_credits(manuscript, credits_heading)
            check(literal.encode() in section, f"missing permitted {q} in credits")
        if q == "companions" and row["value"] == "title-only":
            titles = row.get("titles", [])
            for title in titles:
                locations = [line for line in visible if title in line]
                check(locations and all(not re.search(r"https?://|\]\s*[([]|<[^>]*href=", line, re.I)
                                        for line in locations), f"title-only companion missing or linked: {title}")
        if q == "contact" and row["value"] != "omit":
            check(literal in "\n".join(visible), "corrections contact differs")
        if q == "title" and row["value"] != "omit":
            check([s[2:] for s in visible if s.startswith("# ")] == [literal], "title differs")
        if q == "heading" and row["value"] != "omit":
            check(visible.count(literal) == 1 and re.match(r"^#{2,6} ", literal), "missing or ambiguous section heading")
        if q == "version" and row["value"] != "omit":
            front_text = "\n".join(front)
            pattern = r"(?<!\w)" + re.escape(literal) + r"(?![\w.]*\w)"
            match = re.search(pattern, front_text)
            check(match, "public version differs")
            if re.match(r"version\s+\d", literal, re.I):
                check(not re.search(r"\bversion\s+\d", front_text[:match.start()] + front_text[match.end():], re.I),
                      "conflicting public version labels")
        for phrase in row.get("required", []):
            check(phrase in "\n".join(visible), f"missing required {q} wording: {phrase}")
        for phrase in row.get("forbidden", []):
            check(phrase not in text, f"forbidden {q} wording: {phrase}")
    for q, row in snapshot["answers"].items():
        if row["status"] != "answered":
            continue
        if q == "source-edition" and row["value"] != "omit":
            from review_paper import PDF, URL
            check(inputs and (inputs / PDF).is_file() and sha((inputs / PDF).read_bytes()) == row["pdf_sha256"]
                  and (inputs / URL).read_text() == row["value"], "pinned edition differs")
        if row.get("receipt") or q in {"source-reading", "companions", "human-review", "credits"} and row["value"] != "omit":
            facts = verify_receipt(q, row)
            if q == "source-reading":
                edition = snapshot["answers"].get("source-edition", {})
                check(edition.get("pdf_sha256") and facts.get("pdf_sha256") == edition["pdf_sha256"],
                      "reading attestation must identify the pinned edition")
