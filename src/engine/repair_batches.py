"""Plan bounded, independently checkable patches against a frozen manuscript."""

from collections import defaultdict
from dataclasses import dataclass
import json
import re

import front_matter
from model_json import manuscript_edit_error
from packet_prompt import READ_BYTES
import review_settling as settling
from run_pipeline import PipelineError, read_record
from text_match import AnchorResolver


BATCH_COUNT = 28
WORK_BYTES = 2 * READ_BYTES
BATCH_BYTES = 130_000
RESIDUE_BYTES = 280_000
LINE = re.compile(r"\b[Ll]ines?\s+(\d+)")
LEAN_LOCATION = re.compile(r"([\w./-]+\.lean)(?:[:#]L?(\d+)(?:[-–]L?(\d+))?)?")
SOURCE_LOCATION = re.compile(r"source-paper\.txt[: ]+(\d+)(?:[-–](\d+))?")
PAGES = re.compile(r"\b(?:p\.|pp\.|pages?)\s*(\d+)(?:[–-](\d+))?", re.I)
DECLARATION = re.compile(r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
VERSION = re.compile(r"\bversion\s+\d+\b", re.I)


def dump(value):
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


def coordinates(row):
    return row.get("line") or (int(match[1]) if (match := LINE.search(row["blocker"])) else 0)


def line_excerpt(lines, ranges):
    """Preserve exact source lines and record each excerpt's original coordinates."""
    selected = {n for start, end in ranges for n in range(max(start, 1), min(len(lines), end) + 1)}
    blocks = []
    for n in sorted(selected):
        if blocks and blocks[-1]["line"] + len(blocks[-1]["lines"]) == n:
            blocks[-1]["lines"].append(lines[n-1])
        else:
            blocks.append(dict(line=n, lines=[lines[n-1]]))
    return blocks


def paragraph_regions(lines):
    regions = {}
    start = 0
    for end, line in enumerate([*lines, ""], 1):
        if line.strip():
            start = start or end
        elif start:
            regions.update((n, (start, end-1)) for n in range(start, end))
            start = 0
    return regions


def mapped_regions(lines, locations, spans):
    """Keep the surviving pieces of a frozen region without filling new gaps."""
    points = ((n, n) for a, b in spans for old in range(max(1, a), min(b, len(locations))+1)
              for n in locations.get(old, ()))
    return {(part["line"], part["line"] + len(part["lines"])-1) for part in line_excerpt(lines, points)}


def paragraph_groups(items):
    """Connect obligations that share any localized paragraph."""
    owners = {}
    parents = list(range(len(items)))

    def root(index):
        while index != parents[index]:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    for i, (_, row) in enumerate(items):
        if row["lines"]:
            for region in row["regions"]:
                prior = root(owners.setdefault(region, i))
                current = root(i)
                parents[max(prior, current)] = min(prior, current)
    groups = defaultdict(list)
    for i, (_, row) in enumerate(items):
        groups[root(i)].append(row)
    return groups.values()


@dataclass
class Batch:
    number: int
    obligations: list
    findings: dict
    context: dict
    before: str
    evidence: dict
    round_number: int = 1
    requirements: dict | None = None
    generation: str = ""

    @property
    def label(self):
        return (f"r{self.round_number}{self.generation}-" if self.round_number > 1 else "") + f"{self.number:03d}"

    @property
    def ids(self):
        return [row["id"] for row in self.obligations]


def plan(directory, state, current, *, source=None, residue=None, round_number=1, omit=(), ignore_saved=False,
         prior_residue=(), generation="", prior_checks=None):
    frozen = settling.source(directory)
    source = frozen if source is None else source
    lines = source.splitlines()
    saved = read_record(directory / "auto-repair-plan.json") if residue is None and not ignore_saved else {}
    complete_packets = not saved or saved.get("complete_packets", False)
    use_regions = not saved or saved.get("paragraph_regions", False)
    regions = paragraph_regions(lines) if use_regions else {}
    # Preserve the original packet for writers already dispatched before
    # split paragraphs were tracked. A repin has its own dispatch history.
    suffix = f"-r{round_number}{generation}" if residue is not None else ""
    previous = read_record(directory / f"auto-repair-plan{suffix}.json") if residue is not None else saved
    bound_regions = {}
    for batch in previous.get("batches", ()):
        if batch.get("regions") and any((directory / f"auto-repair-batch-{batch['batch']}").glob("reply-*.json")):
            bound_regions.update({key: {tuple(span) for span in spans}
                                  for key, spans in batch["regions"].items() if key.startswith("layout/paragraph/")})
    findings = {}
    originals = {}
    held_paragraphs = {}
    parent_locations = {}
    for n in range(1, state["version"] + 1):
        earlier = directory.parent / f"v{n}"
        original = settling.source(earlier).splitlines()
        parent_locations[n] = settling.parent_locations(original, lines)
        if n < state["version"] and state.get("repair_holds"):
            for row in read_record(earlier / "disposition.json").get("obligations", ()):
                if row["id"].startswith("layout/paragraph/") and row["id"] in state["repair_holds"]:
                    held_paragraphs.setdefault(row["id"], (n, paragraph_regions(original).get(coordinates(row))))
        originals.update(read_record(earlier / "findings.json"))
        for row in settling.rules(earlier):
            findings[row["id"]] = row

    issues = {key: issue for key, issue in current.get("issues", {}).items() if issue["state"] == "open"}
    related = {ident: issue for issue in issues.values() for ident in issue["ids"]}
    evidence = directory / "inputs/evidence"
    from citation_upgrade import repair_ledger
    ledger = repair_ledger(directory, current)
    citation_rows = defaultdict(list)
    for row in ledger.get("citations", []):
        key = row.get("content_key") or settling.citation_key(row, frozen.splitlines())
        citation_rows[f"citation/{key}"].append(row)
        for field, kind in (("reference", "citation"), ("locator_reference", "locator")):
            if reference := row.get(field):
                citation_rows[f"v{state['version']}/{kind}/{reference}"].append(row)
    for row in ledger.get("internal_findings", []):
        citation_rows[f"v{state['version']}/lean/{row['line']}:{row['column']}"].append(row)

    obligations = current.get("obligations") or [
        dict(id=blocker.partition(": ")[0], category="unknown", blocker=blocker)
        for blocker in current["blockers"]
    ]
    if sorted(row["blocker"] for row in obligations) != sorted(current["blockers"]):
        raise PipelineError("Repair plan does not match the held disposition")
    ids = [row["id"] for row in obligations]
    if len(set(ids)) != len(ids):
        # Some legacy holds use the same identifier for distinct reasons.
        counts = defaultdict(int)
        for row in obligations:
            counts[row["id"]] += 1
        occurrences = defaultdict(int)
        distinct = []
        for row in obligations:
            key = row["id"]
            occurrences[key] += 1
            distinct.append(dict(row, id=f"{key}/hold-{occurrences[key]}", finding_id=key)
                            if counts[key] > 1 else row)
        obligations = distinct
    extra = []
    for issue in issues.values():
        if not set(issue["ids"]).intersection(ids):
            ident = next((key for key in issue["ids"] if key in findings), issue["ids"][0])
            extra.append(dict(id=ident, category="issue", blocker=issue.get("blocker", ident)))

    if residue is not None:
        obligations = [dict(row, prior_check=residue[row["id"]]) for row in obligations + extra
                       if row["id"] in residue]
        extra = []
    elif not saved:
        obligations = [row for row in obligations if row["id"] not in omit]
        extra = [row for row in extra if row["id"] not in omit]
    else:
        obligations = [row for row in obligations if row["id"] not in saved.get("omitted", [])]
        extra = [row for row in extra if row["id"] not in saved.get("omitted", [])]

    if prior_checks:
        obligations = [dict(row, prior_check=prior_checks[row["id"]]) if row["id"] in prior_checks else row
                       for row in obligations]
    frozen_regions = regions if source == frozen else paragraph_regions(frozen.splitlines())
    explicit_regions = {row["id"] for row in obligations + extra if use_regions and row.get("regions")}
    small_manuscript = len(source.encode()) <= READ_BYTES
    items = []
    for obligation in obligations + extra:
        key = obligation.get("finding_id", obligation["id"])
        ruled = findings.get(key)
        issue = related.get(key)
        citations = citation_rows.get(key, [])
        mapping = parent_locations[state["version"]]
        positions = [n for row in citations for n in mapping.get(row.get("line"), ())]
        locations = issue["ids"] if issue and (complete_packets or not (ruled and ruled.get("line"))) else [key]
        for finding_id in locations:
            ruling = findings.get(finding_id, {})
            original = originals.get(finding_id, {})
            if num := ruling.get("line") or original.get("manuscript_line"):
                version = int(finding_id.split("/")[0][1:])
                positions += parent_locations[version].get(num, ())
        if num := coordinates(obligation):
            positions.extend(mapping.get(num, ()))
        if complete_packets:
            from repair_evidence import manuscript_lines
            for finding_id in locations:
                ruling = findings.get(finding_id, {})
                original = originals.get(finding_id, {})
                version = int(finding_id.split("/")[0][1:]) if re.match(r"v\d+/", finding_id) else state["version"]
                positions.extend(n for old in manuscript_lines(dump(ruling) + dump(original))
                                 for n in parent_locations[version].get(old, ()))
            positions.extend(n for old in manuscript_lines(obligation["blocker"]) for n in mapping.get(old, ()))
            positions.extend(n for n in manuscript_lines(obligation.get("prior_check", ""), mapping)
                             if 1 <= n <= len(lines))
        if not positions and issue and issue.get("passage"):
            quote = issue["passage"]
            if quote in source:
                positions.append(source.count("\n", 0, source.index(quote)) + 1)
        if key == "citation-attributions" and (small_manuscript or complete_packets):
            # A global attribution verdict may have no coordinates, and a bare
            # attribution may itself be missing from the frozen ledger.
            positions.extend(range(1, len(lines)+1))
        if key == "abstract":
            from manuscript_layout import Manuscript
            abstract = Manuscript(source)
            positions.append(source.count("\n", 0, abstract.abstract_start) + 1)
        row = dict(obligation, lines=sorted(set(positions)))
        if use_regions:
            spans = {regions.get(n, (n, n)) for n in positions if 1 <= n <= len(lines)}
            if row["id"] in explicit_regions:
                # Explicit ranges are already localized, even without a line hint.
                spans = mapped_regions(lines, mapping, obligation["regions"])
                if not spans:
                    raise PipelineError(f"No manuscript lines for repair regions of {key}")
                if not row["lines"]:
                    row["lines"] = sorted(a for a, _ in spans)
            elif key.startswith("layout/paragraph/") and bound_regions.get(row["id"]) != spans:
                # A repair may have split the named paragraph into several pieces.
                # Map all its lines, not just the first one, through earlier edits.
                origin, paragraph = held_paragraphs.get(key, (state["version"], frozen_regions.get(coordinates(row))))
                if paragraph:
                    spans.update(mapped_regions(lines, parent_locations[origin], [paragraph]))
            row["regions"] = sorted(spans)
            if not row["regions"] and lines:
                row["regions"] = [(1, len(lines))]
        if issue:
            row["related_findings"] = issue["ids"]
        items.append((min(row["lines"], default=len(lines)+1), row))
    items.sort(key=lambda item: item[0])

    finding_context = {}
    for key in findings.keys() | originals.keys():
        ruling = findings.get(key, {})
        original = originals.get(key, {})
        if original and (not ruling.get("line") or not ruling.get("quote") or ruling.get("requires_repair")):
            ruling = dict(ruling, reader_finding=original)
        finding_context[key] = ruling

    # Keep nearby obligations together while bounding both the reply and work list.
    groups = []
    group = []
    size = 0
    def weight(row):
        findings_size = sum(len(dump(finding_context[key]).encode())
                            for key in row.get("related_findings", [row.get("finding_id", row["id"])])
                            if key in finding_context)
        return len(dump(row).encode()) + findings_size

    by_id = {row["id"]: row for _, row in items}
    if saved:
        groups = [[by_id[key] for key in entry["ids"]] for entry in saved["batches"]]
    elif prior_residue and by_id.keys() <= {key for entry in prior_residue for key in entry["ids"]}:
        groups = [[by_id[key] for key in entry["ids"] if key in by_id] for entry in prior_residue]
        groups = [group for group in groups if group]
    else:
        for unit in paragraph_groups(items):
            unit_size = sum(map(weight, unit))
            if group and (len(group) + len(unit) > BATCH_COUNT or size + unit_size > WORK_BYTES):
                groups.append(group)
                group, size = [], 0
            for row in unit:
                row_size = weight(row)
                if group and (len(group) >= BATCH_COUNT or size + row_size > WORK_BYTES):
                    groups.append(group)
                    group, size = [], 0
                group.append(row)
                size += row_size
        if group:
            groups.append(group)

    coverage = read_record(evidence / "coverage.json")
    declarations = coverage.get("declarations", {})
    from release_review import frozen_concordance
    side = frozen_concordance(directory, state)
    side_lines = side.read_text(encoding="utf-8").splitlines() if side else []
    lean = {name.removeprefix("evidence/source/"): (directory / "inputs" / name).read_text().splitlines()
            for name in state.get("hashes", {}) if name.startswith("evidence/source/") and name.endswith(".lean")}
    paper_path = evidence / "source-paper.txt"
    paper = paper_path.read_text().splitlines() if paper_path.is_file() else []
    pages = [(int(match[1]), n) for n, line in enumerate(paper, 1)
             if (match := re.fullmatch(r"=== PDF page (\d+) ===", line))]
    page_ranges = {page: (start, end-1) for (page, start), (_, end) in
                   zip(pages, pages[1:] + [(None, len(paper)+1)])}

    def build_batch(number, group):
        batch_ids = {key for row in group for key in row.get("related_findings", [row.get("finding_id", row["id"])])}
        batch_findings = {key: finding_context[key] for key in sorted(batch_ids) if key in finding_context}
        positions = {n for row in group for n in row["lines"]}
        ranges = [(n-1, n+1) for row in group if row["id"] not in explicit_regions for n in row["lines"]]
        ranges.extend(region for row in group if row["lines"] for region in row.get("regions", ()))
        passages = line_excerpt(lines, ranges)
        selected = {n for part in passages for n in range(part["line"], part["line"] + len(part["lines"]))}
        visible = "\n".join(line if n in selected else "" for n, line in enumerate(lines, 1)) + "\n"
        exact_rows = {row.get("finding_id", row["id"]): citation_rows[row.get("finding_id", row["id"])]
                      for row in group if row.get("finding_id", row["id"]) in citation_rows}
        local_rows = [row for row in ledger.get("citations", [])
                      if ((not complete_packets and row.get("line") in positions)
                          or complete_packets and positions.intersection(
                              parent_locations[state["version"]].get(row.get("line"), ())))
                      and (not complete_packets or len(positions) != len(lines)
                           or row.get("status") != "VERIFIED")]
        citations = {}
        for item in [*local_rows, *(item for rows in exact_rows.values() for item in rows)]:
            citations.setdefault(dump(item), len(citations) + 1)
        by_obligation = {key: [citations[dump(item)] for item in rows] for key, rows in exact_rows.items()}
        citations = {number: json.loads(raw) for raw, number in citations.items()}
        obligation_text = dump(group) + dump(batch_findings)
        clues = obligation_text + "\n".join(lines[n-1] for n in sorted(selected))
        if side:
            from repair_evidence import concordance_lines
            clues += "\n" + "\n".join(side_lines[n-1] for n in sorted(concordance_lines(obligation_text))
                                        if 1 <= n <= len(side_lines))
        lean_ranges = defaultdict(list)
        for match in LEAN_LOCATION.finditer(clues):
            path, start, end = match.groups()
            name = next((name for name in lean if path == name or path.endswith("/" + name)), None)
            if name and start:
                lean_ranges[name].append((int(start)-3, int(end or start)+3))
        names = set(DECLARATION.findall(clues)) | {coverage.get("root")}
        for name in names.intersection(declarations):
            entry = declarations[name]
            if entry.get("file") in lean and entry.get("lines"):
                start, end = entry["lines"]
                lean_ranges[entry["file"]].append((start, end))
        # Coordinates in the headers refer to the frozen source, not the packet.
        def excerpts(arr, ranges, header):
            return "\n\n".join(f"{header} {part['line']}\n" + "\n".join(part["lines"])
                               for part in line_excerpt(arr, ranges)) + "\n"

        sources = {f"evidence/source/{name}": excerpts(lean[name], ranges, "-- Frozen Lean line")
                   for name, ranges in sorted(lean_ranges.items())}
        ranges = [(int(a), int(b or a)) for a, b in SOURCE_LOCATION.findall(clues)]
        pinned_mentions = [line for line in clues.splitlines()
                           if re.search(r"VP26|source-paper|pinned (?:PDF|paper)", line, re.I)]
        pinned_mentions.extend(dump(row) for row in citations.values()
                               if row.get("key", "").split(",")[0] == "VP26")
        for start, end in PAGES.findall("\n".join(pinned_mentions)):
            ranges += [span for page, span in page_ranges.items() if int(start) <= page <= int(end or start)]
        if ranges and paper:
            sources["evidence/source-paper.txt"] = excerpts(paper, ranges, "=== Frozen paper text line")
        context = dict(passages=passages, by_obligation=by_obligation, citation_rows=citations)
        requirements = None
        if complete_packets:
            from repair_evidence import collect, prose_lean_locations
            related_lean = [location for row in group
                            for location in prose_lean_locations(row.get("prior_check", ""), lean)]
            obligation_text += "\n" + "\n".join(related_lean)
            sources, requirements = collect(state, obligation_text, clues, lean, lean_ranges, sources)
            context["required_evidence"] = requirements
        return Batch(number, group, batch_findings, context, visible, sources, round_number, requirements, generation)

    batches = []

    def add_group(group):
        batch = build_batch(len(batches)+1, group)
        contents = [dump(group), dump(batch.findings), dump(batch.context), *batch.evidence.values()]
        if not saved and len(group) > 1 and sum(len(text.encode()) for text in contents) > (RESIDUE_BYTES if residue is not None else BATCH_BYTES):
            boundaries = []
            count = 0
            for unit in paragraph_groups([(0, row) for row in group]):
                count += len(unit)
                if count < len(group):
                    boundaries.append(count)
            middle = min(boundaries, key=lambda n: abs(n - len(group)/2), default=len(group)//2)
            add_group(group[:middle])
            add_group(group[middle:])
        else:
            batches.append(batch)

    for group in groups:
        add_group(group)
    scheduled = [key for batch in batches for key in batch.ids]
    expected = [row["id"] for row in obligations + extra]
    if sorted(scheduled) != sorted(expected) or len(set(scheduled)) != len(scheduled):
        raise PipelineError("Repair batches omit or duplicate obligations")
    return batches, len(obligations)


def fixed_regions(source, fields):
    if not fields:
        return ()
    heading = front_matter.heading(fields)
    return tuple((start, start + len(text)) for text in (heading, fields["source_disclaimer"])
                 if text and (start := source.find(text)) >= 0)


def header_versions(source):
    from manuscript_layout import abstract_range, headings, markup

    visible = markup(source)
    start, _ = abstract_range(visible, list(headings(visible)))
    boundary = start or (intro.start() if (intro := front_matter.INTRO.search(source)) else 0)
    return VERSION.findall(source[:boundary])


def merge_edits(source, proposals, fields, *, resolver=None, recovered=None):
    """Apply unique, nonoverlapping patches and record refusals and recovered anchors."""
    resolver = resolver or AnchorResolver(source)
    refused = []
    applied = set()
    pending = defaultdict(list)
    regions = fixed_regions(source, fields)
    first_versions = header_versions(source)
    for batch, index, edit in proposals:
        span, problem = resolver.locate(edit, index)
        if problem:
            refused.append(dict(batch=batch, edit=index, **edit, **problem))
            continue
        start, end = span
        new = edit["new"]
        if error := manuscript_edit_error(source, new, span):
            refused.append(dict(batch=batch, edit=index, reason=error, invalid_text=True, **edit))
        elif any(start < right and left < end for left, right in regions):
            refused.append(dict(batch=batch, edit=index, reason="Touches protected front matter", **edit))
        else:
            pending[start, end, new].append((batch, index, edit))
    boundary = len(source)
    revised = source
    for (start, end, new), duplicates in sorted(pending.items(), reverse=True):
        proposal = revised[:start] + new + revised[end:]
        try:
            if header_versions(proposal) != first_versions:
                raise PipelineError("Version labels cannot be added to front matter")
            front_matter.require(fields, proposal)
        except PipelineError as error:
            refused.extend(dict(batch=batch, edit=index, reason=str(error), **edit)
                           for batch, index, edit in duplicates)
            continue
        if end > boundary:
            names = ", ".join(f"{batch} edit {index}" for batch, index, _ in duplicates)
            raise PipelineError("Overlapping repair patches from " + names)
        boundary = start
        revised = proposal
        applied.update((batch, index) for batch, index, _ in duplicates)
        if recovered is not None:
            for batch, index, edit in duplicates:
                actual = source[start:end]
                if actual != edit["old"]:
                    recovered.append(dict(batch=batch, edit=index, old=edit["old"], actual=actual,
                                          line=source.count("\n", 0, start) + 1))
    return revised, applied, refused


def validate_answer(reply, batch):
    if (not isinstance(reply, dict) or not isinstance(reply.get("edits"), list)
            or not isinstance(reply.get("answers"), dict) or set(reply["answers"]) != set(batch.ids)):
        raise PipelineError("Repair reply must answer every listed obligation exactly once")
    for edit in reply["edits"]:
        if (not isinstance(edit, dict) or edit.keys() != {"old", "new"}
                or any(not isinstance(edit[k], str) for k in ("old", "new"))):
            raise PipelineError("Invalid repair patch")
    used = set()
    for key, row in reply["answers"].items():
        if (not isinstance(row, dict) or row.get("status") not in ("repaired", "qualified", "verify")
                or not isinstance(row.get("reason"), str) or not row["reason"].strip()
                or not isinstance(row.get("edits"), list)
                or any(type(i) is not int or not 1 <= i <= len(reply["edits"]) for i in row["edits"])
                or row["status"] == "repaired" and not row["edits"]):
            raise PipelineError(f"Invalid repair answer for {key}")
        used.update(row["edits"])
    if used != set(range(1, len(reply["edits"])+1)):
        raise PipelineError("Each proposed edit must name at least one obligation")


def salvage_batch(reply, batch, resolver, fields, label):
    """Validate each answer and each referenced edit without renumbering the reply."""
    if (not isinstance(reply, dict) or not isinstance(reply.get("edits"), list)
            or not isinstance(reply.get("answers"), dict) or not reply["answers"].keys() & set(batch.ids)):
        raise PipelineError("Repair reply requires edits and answers for this task")
    answers, edits, rejected = {}, defaultdict(list), {}
    for key in batch.ids:
        row = reply["answers"].get(key)
        if (not isinstance(row, dict) or row.get("status") not in ("repaired", "qualified", "verify")
                or not isinstance(row.get("reason"), str) or not row["reason"].strip()
                or not isinstance(row.get("edits"), list)):
            rejected[key] = "Missing or invalid repair answer"
            continue
        valid = []
        for index in row["edits"]:
            if type(index) is not int or not 1 <= index <= len(reply["edits"]):
                rejected[key] = "Invalid repair edit index"
                continue
            edit = reply["edits"][index - 1]
            if (not isinstance(edit, dict) or edit.keys() != {"old", "new"}
                    or any(not isinstance(edit[k], str) for k in ("old", "new"))):
                rejected[key] = "Invalid repair edit"
                continue
            if index not in valid:
                valid.append(index)
        if row["status"] == "repaired" and not valid:
            rejected.setdefault(key, "No usable edit for this answer")
            continue
        answers[key] = dict(row, edits=valid)
        for index in valid:
            edits[index].append(key)

    proposals, recovered, refused = [], [], []
    for index, ids in edits.items():
        edit = reply["edits"][index - 1]
        proposal = (label, index, edit)
        _, applied, problems = merge_edits(resolver.source, [proposal], fields, resolver=resolver,
                                           recovered=recovered)
        if applied:
            proposals.append(proposal)
        for problem in problems:
            refused.append(dict(problem, obligations=sorted(ids)))
            for key in ids:
                if "match_count" in problem or problem.get("invalid_text"):
                    rejected[key] = problem["reason"]
    applied = {index for _, index, _ in proposals}
    deferred = sorted(key for key in rejected if not applied.intersection(answers.get(key, {}).get("edits", ())))
    log = dict(applied=sorted(applied), recovered=recovered, refused=refused, deferred=deferred)
    if rejected:
        log["unresolved"] = rejected
    return proposals, answers, log


def inspect_batch(reply, batch, resolver, fields, *, label=None, defer_unanchored=False):
    validate_answer(reply, batch)
    label = label or batch.label
    proposals = [(label, index, edit) for index, edit in enumerate(reply["edits"], 1)]
    recovered = []
    text, applied, refused = merge_edits(resolver.source, proposals, fields, resolver=resolver,
                                        recovered=recovered)
    obligations = defaultdict(list)
    for key, answer in reply["answers"].items():
        for index in answer["edits"]:
            obligations[index].append(key)
    for row in recovered + refused:
        row["obligations"] = sorted(obligations[row["edit"]])
    unanchored = {row["edit"] for row in refused if "match_count" in row}
    if proposals and not applied and not (defer_unanchored and unanchored):
        raise PipelineError("\n".join(
            f"{row['reason']} (obligations: {', '.join(row['obligations'])})" for row in refused))
    deferred = sorted(key for key, answer in reply["answers"].items()
                      if unanchored.intersection(answer["edits"])
                      and not any((label, index) in applied for index in answer["edits"]))
    log = dict(applied=sorted(index for _, index in applied), recovered=recovered,
               refused=refused, deferred=deferred)
    return text, proposals, log
