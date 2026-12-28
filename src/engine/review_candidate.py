"""Owner decisions and operator repair locations for a policy-7 revision."""
from difflib import SequenceMatcher
from hashlib import sha256
import re

import review_settling as settling
from text_match import AnchorResolver, contains
from run_pipeline import PipelineError, read_record


def file_digest(data):
    return sha256(data).hexdigest()


def open_ids(record):
    ids = {b.partition(": ")[0] for b in record.get("blockers", [])}
    ids.update(i for issue in record.get("issues", {}).values() if issue["state"] == "open"
               for i in issue["ids"])
    return ids


def candidate_binding(parent, manuscript):
    return dict(run=parent.parents[1].name, candidate=file_digest(manuscript),
                disposition=file_digest((parent / "disposition.json").read_bytes()))


def verify_frozen_form(directory, state):
    from review_revision import parse_ruling_form
    entries = state["candidate_rulings"]
    digest = entries[0]["owner_form_sha256"]
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise PipelineError("Invalid signed form digest")
    form = directory.parents[1] / "decisions" / digest
    if form.is_symlink() or not form.is_file() or file_digest(form.read_bytes()) != digest:
        raise PipelineError("Changed or missing signed candidate ruling")
    parent = directory.parent / f"v{state['version']-1}"
    frozen = parse_ruling_form(form.read_text())
    expected = owner_entries(parent, (directory / "inputs/manuscript.md").read_bytes(), frozen, digest,
                             read_record(parent / "disposition.json"))
    if expected != entries:
        raise PipelineError("Frozen candidate decisions differ from signed form")


def prepare_entry(parent, current, manuscript, row, line, supersedes):
    key = row["id"]
    if key not in open_ids(current):
        raise PipelineError(f"Unknown open finding: {key}")
    for n in range(1, int(parent.name[1:]) + 1):
        origin = parent.parent / f"v{n}"
        rows = {r["id"]: r for r in settling.rules(origin)}
        if key in rows:
            _, claim = settling.claim_identity(settling.source(origin).splitlines(), rows[key], rows, n)
            break
    else:
        raise PipelineError(f"No adjudicated finding: {key}")
    lines = manuscript.decode().splitlines()
    if type(line) is not int or not 1 <= line <= len(lines):
        raise PipelineError("Select the candidate passage with --line")
    row.update(line=line, claim_sha256=settling.digest(claim), passage_sha256=settling.digest(lines[line-1]))
    if supersedes:
        row["supersedes"] = dict(id=key, owner_form_sha256=supersedes)


def owner_entries(parent, manuscript, form, form_digest, current):
    from review_revision import parse_ruling_form, require_text
    if not isinstance(form, dict) or not isinstance(form.get("entries"), list) or not form["entries"]:
        raise PipelineError("Expected a candidate ruling form with named entries")
    require_text(form, ["owner"])
    if form.get("binding") != candidate_binding(parent, manuscript):
        raise PipelineError("Stale candidate ruling binding")
    available = open_ids(current)
    claims = {}
    signed = {}
    for n in range(1, int(parent.name[1:]) + 1):
        path = parent.parent / f"v{n}"
        rows = {r["id"]: r for r in settling.rules(path)}
        lines = settling.source(path).splitlines()
        for key in available.intersection(rows):
            _, claims[key] = settling.claim_identity(lines, rows[key], rows, n)
        for old in [*read_record(path / "round.json").get("candidate_rulings", []),
                    *read_record(path / "disposition.json").get("owner_rulings", [])]:
            signed[old["id"]] = old["owner_form_sha256"]
    lines = manuscript.decode().splitlines()
    entries = []
    for row in form["entries"]:
        require_text(row, ["id", "decision", "reason"])
        key = row["id"]
        if key not in available or key not in claims:
            raise PipelineError(f"Duplicate or unknown open finding: {key}")
        available.remove(key)
        if row["decision"] not in {"reject", "require-fix", "accept-as-qualification"}:
            raise PipelineError(f"Unknown owner decision: {key}")
        if row["decision"] == "accept-as-qualification":
            require_text(row, ["quote"])
            matcher = AnchorResolver(manuscript.decode())
            if not matcher.matches(row["quote"]):
                raise PipelineError(matcher.diagnostic(key, row["quote"], label="missing candidate qualification"))
        expected = dict(id=key, owner_form_sha256=signed[key]) if key in signed else None
        if row.get("supersedes") != expected:
            raise PipelineError(f"Supersession must identify the prior signed decision and digest: {key}")
        if expected:
            if not re.fullmatch(r"[0-9a-f]{64}", signed[key]):
                raise PipelineError(f"Invalid prior signed form digest: {key}")
            old_form = parent.parents[1] / "decisions" / signed[key]
            if old_form.is_symlink() or not old_form.is_file() or file_digest(old_form.read_bytes()) != signed[key]:
                raise PipelineError(f"Missing or changed prior signed form: {key}")
            if not any(r["id"] == key for r in parse_ruling_form(old_form.read_text())["entries"]):
                raise PipelineError(f"Prior signed form does not name {key}")
        line = row.get("line")
        if (type(line) is not int or not 1 <= line <= len(lines) or not lines[line-1].strip()
                or row.get("passage_sha256") != settling.digest(lines[line-1])
                or row.get("claim_sha256") != settling.digest(claims[key])):
            raise PipelineError(f"Candidate passage or adjudicated claim differs: {key}")
        entries.append(dict(row, owner=form["owner"], claim=claims[key], owner_form_sha256=form_digest))
    return entries


def verify_locators(parent, candidate, rows):
    """Require the quoted span itself to overlap a substantive edit."""
    if not isinstance(rows, list):
        raise PipelineError("Expected a JSON list of repair locators")
    if not rows:
        return {}
    old, new = parent.splitlines(), candidate.splitlines()
    removed = set()
    changed = {}
    for op, a, b, c, d in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if op != "equal":
            earlier = old[a:b]
            removed.update(earlier)
            for offset in range(d - c):
                # Equal-size replacements have a corresponding parent line.
                changed[c + offset + 1] = [earlier[offset]] if b - a == d - c else earlier
    verified = {}
    for row in rows:
        if not isinstance(row, dict):
            raise PipelineError("Expected a repair locator object")
        key, n, quote = (row.get(k) for k in ("id", "line", "quote"))
        if (not isinstance(key, str) or key in verified or type(n) is not int or n not in changed
                or not contains(new[n-1], quote) or new[n-1] in removed
                or any(contains(line, quote) for line in changed[n])):
            passage = new[n-1] if type(n) is int and 1 <= n <= len(new) else candidate
            raise PipelineError(AnchorResolver(passage).diagnostic(key, quote, label="repair locator requires changed text"))
        verified[key] = row
    return verified
