"""Bind local layout checks to review rounds and their repair instructions."""

from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import re

import manuscript_layout as layout


def numbered(findings):
    occurrences = Counter()
    for finding in findings:
        occurrences[finding.id] += 1
        yield f"{finding.id}/{occurrences[finding.id]}", finding


EXAMPLE_PREFIX = f"layout/{layout.WORKED_EXAMPLES}/"
RELEASE_PREFIXES = tuple(f"layout/{check}/" for check in layout.RELEASE_CHECKS)
EXAMPLE_COUNTS = re.compile(r"Worked examples: (\d+) required, (\d+) found\.")


@dataclass(frozen=True)
class Waivers:
    ids: frozenset = frozenset()
    example_shortfall: int = 0


def example_shortfall(message):
    match = EXAMPLE_COUNTS.search(message)
    return int(match[1]) - int(match[2]) if match else 0


def is_waived(key, message, waived):
    if not isinstance(waived, Waivers):
        return key in waived
    if key in waived.ids:
        return True
    return (key.startswith(EXAMPLE_PREFIX)
            and 0 < example_shortfall(message) <= waived.example_shortfall)


def open_release_findings(text, table, waived=()):
    return ((key, row) for key, row in numbered(layout.release_findings(text, table))
            if row.check == layout.CHECKING_SECTION or not is_waived(key, row.message, waived))


def review_admission_errors(text, table, waived=()):
    return [blocker(key, row) for key, row in open_release_findings(text, table, waived)
            if row.check in layout.REVIEW_ADMISSION_CHECKS]


def release_blockers(text, table, waived=()):
    return [blocker(key, row) for key, row in open_release_findings(text, table, waived)]


def blocker(key, finding):
    return f"{key}: Line {finding.line}: {finding.message}"


def obligations(directory, state, *, run=None):
    if "layout_limits" not in state:
        return []
    from review_parking import obligation
    from review_settling import source
    text = source(directory)
    table = state["layout_limits"]
    findings = (layout.release_findings(text, table) if table.keys() <= layout.RELEASE_SETTINGS
                else layout.check(text, table, legacy_concordance="concordance" not in state))
    rows = []
    for key, finding in numbered(layout.substantive(findings, run, f"{directory.name} review layout")):
        message = blocker(key, finding)
        row = obligation(key, "layout", message, finding.message)
        if finding.check == layout.WORKED_EXAMPLES:
            major, examples = layout.example_inventory(text)
            row["regions"] = [(text.count("\n", 0, start) + 1, text.count("\n", 0, end - 1) + 1)
                              for start, end, _ in major if not any(start <= a < end for a, _ in examples)]
            if not row["regions"]:
                headings = list(layout.headings(layout.markup(text)))
                start = headings[0][1] if headings and headings[0][2] == 1 else 0
                row["regions"] = [(text.count("\n", 0, start) + 1, len(text.splitlines()))] if text else []
        rows.append(row)
    return rows


def waivers(directory, *, include_current=False):
    from run_pipeline import read_record
    from review_revision import parse_ruling_form

    ids = set()
    shortfall = 0
    for n in range(1, int(directory.name[1:]) + include_current):
        record = read_record(directory.parent / f"v{n}/disposition.json")
        for ruling in record.get("owner_rulings", []):
            key = ruling["id"]
            if ruling["decision"] != "reject" or not key.startswith("layout/"):
                continue
            ids.add(key)
            digest = ruling.get("owner_form_sha256", "")
            if not key.startswith(EXAMPLE_PREFIX) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                continue
            # The signed form records the original counts even if a later
            # scanner would classify that frozen manuscript differently.
            form = directory.parent.parent / "decisions" / digest
            if form.is_file() and sha256(raw := form.read_bytes()).hexdigest() == digest:
                binding = parse_ruling_form(raw.decode())["binding"]
                for message in binding["findings"].get(key, ()):
                    shortfall = max(shortfall, example_shortfall(message))
    return Waivers(frozenset(ids), shortfall)


def open_layout(directory, state, *, run=None):
    rows = obligations(directory, state, run=run)
    if rows:
        waived = waivers(directory)
        return [row for row in rows if not is_waived(row["id"], row["blocker"], waived)]
    return rows


def candidate_errors(candidate, table, waived=(), *, legacy_concordance=False):
    return [blocker(key, row) for key, row in numbered(
        layout.candidate_findings(candidate, table, legacy_concordance=legacy_concordance))
        if row.check == layout.CHECKING_SECTION or not is_waived(key, row.message, waived)]


def repair_errors(parent, candidate, table, repairs, *, run=None, legacy_concordance=False):
    from review_settling import parent_locations
    failures = list(layout.substantive(layout.growth(parent, candidate, table, legacy_concordance=legacy_concordance),
                                       run, "repair layout"))
    if failures:
        lines = candidate.splitlines()
        locations = parent_locations(parent.splitlines(), lines)
        doc = layout.Manuscript(candidate, legacy_concordance=legacy_concordance)
        errors = []
        for failure in failures:
            if failure.check.startswith("abstract-"):
                start = candidate.count("\n", 0, doc.abstract_start) + 1
                end = candidate.count("\n", 0, doc.abstract_end) + 1
            else:
                start = failure.line
                end = start + failure.passage.strip().count("\n")
            named = [f"{r['id']} ({r['edit']})" for r, parent_lines, located in repairs
                     if (located and start <= located <= end)
                     or (not located and any(start <= target <= end for line in parent_lines
                                             for target in locations.get(line, ())))]
            repair = ", ".join(named) or f"candidate edit at line {failure.line}"
            errors.append(f"{repair}: {failure.message}")
        return errors
    return []


def report_preflight(*groups, citation_lines=()):
    from run_pipeline import PipelineError
    blocks = [title + ":\n" + "\n".join(errors) for title, errors in groups if errors]
    lines = sorted(set(citation_lines))
    if lines:
        shown = ", ".join(map(str, lines[:8]))
        if len(lines) > 8:
            shown += f", and {len(lines)-8} more"
        blocks.append(f"Citation disclosures:\n{len(lines)} citation disclosure lines ({shown}). "
                      "Use the generated citation note for citation check results.")
    if blocks:
        raise PipelineError("\n\n".join(blocks))


def preflight(parent, candidate, table, repairs, *, run=None, waived=(), legacy_concordance=False):
    report_preflight(
        ("Layout checks failed", candidate_errors(candidate, table, waived, legacy_concordance=legacy_concordance)),
        ("Layout growth guard", repair_errors(parent, candidate, table, repairs, run=run,
                                             legacy_concordance=legacy_concordance)))


def freehand_lines(text, quotes):
    """Retain the existing citation rule outside layout-controlled passages."""
    from review_settling import CHECK_CLAIM
    doc = layout.Manuscript(text)
    ignored = [(doc.abstract_start, doc.abstract_end), *doc.proofs,
               *layout.provenance_ranges(doc.headings, len(text))]
    offset = 0
    for number, line in enumerate(text.splitlines(keepends=True), 1):
        in_notes = line.lstrip().startswith("[^") and "]:" in line
        if (not in_notes and not any(offset < end and offset+len(line) > start for start, end in ignored)
                and (CHECK_CLAIM.search(line) or any(q in line for q in quotes))):
            yield number
        offset += len(line)
