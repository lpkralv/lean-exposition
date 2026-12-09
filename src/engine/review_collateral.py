"""Check a proposed freeze while the parent round remains current."""

from collections import defaultdict
from itertools import accumulate
import re

from review_history import encoded, publish, sha
from run_pipeline import PipelineError, input_hash, read_record

FEATURE = "collateral-check"
INSTRUCTION = """Independently check the proposed freeze in manuscript.md against targets.json,
the parent, v1 and the supplied evidence. For every target read the complete argument and trace
its uses. Check new or stronger claims, reversed inequalities, quantifiers, dropped hypotheses,
comparisons, monotonicity, source attributions, broken cross-references, disclosures and protected
wording. Distinguish an unapplied proposal from a claim actually made. For the collateral row,
read the whole manuscript for implicit or ambiguous dependencies, deleted premises and new
claims without rulings. Check source or decision changes even if the manuscript is identical.
Return a JSON list with exactly one row per target id, including collateral. Give status
supported, failed or unknown, a concrete reason, and anchor, an exact nonblank quote from
the candidate target, or the parent for a deletion (use manuscript.md for a whole-text check). Use unknown when evidence or coverage is incomplete."""

# Both the old and new texts can name users of a changed premise. Recognize
# printed statement numbers, Markdown fragments and TeX labels/references.
NUMBER = re.compile(r"\b(lemma|theorem|proposition|claim|section|appendix|corollary|equation)\s+"
                    r"([A-Z](?:\.\d+)+|\d+(?:\.\d+)*[a-z]?|[A-Z]\b)", re.I)
TEX_LABEL = re.compile(r"\\label\{([^}]+)\}|\{#([^}]+)\}")
REFERENCE = re.compile(r"\]\(#([^)]+)\)|\\(?:eq|auto)?ref\{([^}]+)\}")
HEADING = re.compile(r"^ {0,3}#{1,6}\s+(.+)")


def dependent_blocks(blocks, changed):
    """Follow users of numbered statements and labeled sections to a fixed point."""
    index = defaultdict(set)
    names = []
    heading = set()
    for i, block in enumerate(blocks):
        title = HEADING.match(block)
        line = (title[1] if title else block).lstrip("*_ ")
        defines = {a or b for a, b in TEX_LABEL.findall(block)}
        match = NUMBER.match(line)
        if match and (title or re.match(r"[.*:()]", line[match.end():])):
            defines.add(match[0].lower())
        if title:
            slug = re.sub(r"[^\w -]", "", title[1].lower()).strip().replace(" ", "-")
            defines.add(slug)
            if section := re.match(r"(\d+(?:\.\d+)*)(?:\.|\s)", line):
                defines.add("section " + section[1])
            heading = defines
        uses = {a or b for a, b in REFERENCE.findall(block)}
        uses.update("section " + n for n in re.findall(r"§\s*(\d+(?:\.\d+)*)", block))
        uses.update(match[0].lower() for match in NUMBER.finditer(block))
        for key in uses - defines:
            index[key].add(i)
        names.append(defines | heading)
    seen = set(changed)
    pending = list(seen)
    while pending:
        for key in names[pending.pop()]:
            for i in index.pop(key, ()):
                if i not in seen:
                    seen.add(i)
                    pending.append(i)
    return seen


def select_targets(baselines, candidate, rulings=None):
    from review_revision import block_alignment, manuscript_blocks, compare_statements
    after = manuscript_blocks(candidate)
    edited = set()
    targets = {}
    comparisons = {}
    affected = set()
    for version, source in baselines.items():
        before = manuscript_blocks(source)
        comparisons[version] = compare_statements(source, candidate, "candidate", baseline_version=version)
        lines = list(accumulate((len(block.splitlines()) for block in before), initial=1))
        same = {}
        old_changes = set()
        for tag, i, j, k, end in block_alignment(before, after):
            if tag == "equal":
                same.update(zip(range(i, j), range(k, end)))
                continue
            old_changes.update(range(i, j))
            edited.update(range(k, end))
            for offset in range(max(j - i, end - k)):
                old = i + offset
                new = k + offset
                left = old + 1 if old < j else None
                right = new + 1 if new < end else None
                key = f"{version}/{left or '-'}:candidate/{right or '-'}"
                target = dict(kind="edit", before=before[old] if left else "",
                              after=after[new] if right else "")
                if left and rulings:
                    # A line binding gives the reader the ruling to inspect. It
                    # grants neither edit authority nor credit for resolving it.
                    target["rulings_at_passage"] = [
                        row["id"] for row in rulings[version]
                        if lines[old] <= row["line"] < lines[old + 1]]
                targets[key] = target
        affected.update(same[i] for i in dependent_blocks(before, old_changes) if i in same)
    for i in sorted(dependent_blocks(after, affected | edited) - edited):
        targets[f"candidate/{i+1}"] = dict(kind="dependent use", after=after[i])
    targets["collateral"] = dict(kind="whole manuscript")
    return targets, comparisons


def checker(state):
    slots = state["slots"]
    reviser = slots[state.get("reviser_slot", "journal-2")]["engine"]
    order = ["adversarial-2", *sorted(slots)]
    return next((slot for slot in order if slots[slot]["engine"]["backend"] != reviser["backend"]), order[0])


def validate_rows(rows, targets, candidate):
    if (not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows)
            or sorted(str(row.get("id")) for row in rows) != sorted(targets)):
        raise PipelineError("Collateral verdict must cover every target exactly once")
    for row in rows:
        target = targets[row["id"]]
        passage = target.get("after") or target.get("before") or candidate
        if not passage.strip():
            passage = candidate
        anchor = row.get("anchor")
        if (row.get("status") not in ("supported", "failed", "unknown")
                or not isinstance(row.get("reason"), str) or not row["reason"].strip()
                or not isinstance(anchor, str) or not anchor.strip()
                or anchor not in passage):
            raise PipelineError(f"Invalid or unanchored collateral verdict for {row['id']}")


def revision_targets(directory, parent, candidate):
    from review_revision import apply_spans, locate_target, unique_start
    outcome = directory / "revise/outcome.json"
    repairs = (read_record(outcome) if outcome.exists() else
               dict(applied=read_record(directory / "revise/result.json")["result"]))
    targets = {}
    spans = []
    for i, edit in enumerate(repairs["applied"], 1):
        start = unique_start(parent, edit["old"])
        if start is None:
            raise PipelineError(f"Cannot bind applied edit to parent: {edit['id']}")
        spans.append((start, start + len(edit["old"]), edit))
        targets[f"applied/{i}"] = dict(kind="applied repair", before=edit["old"], after=edit["new"],
                                        ruling=edit["id"], parent_offset=start)
    if apply_spans(parent, spans) != candidate:
        raise PipelineError("Applied repair receipt differs from the candidate")
    for i, rejected in enumerate(repairs.get("rejected", []), 1):
        proposal = rejected.get("edit")
        old = proposal.get("old") if isinstance(proposal, dict) else None
        location = locate_target(parent, old)
        target = dict(kind="rejected proposal", proposal=rejected, location=location)
        if "start" in location:
            # Enclose any authorized replacement crossing a proposal boundary.
            left, right = location["start"], location["end"]
            overlapping = [(a, b) for a, b, _ in spans if a < right and b > left]
            for start, end in overlapping:
                left = min(left, start)
                right = max(right, end)
            local = [(a - left, b - left, edit) for a, b, edit in spans if left <= a and b <= right]
            target.update(before=parent[left:right], after=apply_spans(parent[left:right], local))
        targets[f"rejected/{i}"] = target
    return targets


def check_candidate(directory, state, inputs, hashes, attempts, generated):
    from review_revision import editorial, round_rulings
    if attempts is None:
        raise PipelineError("Collateral check requires a budgeted independent reader")
    candidate = (inputs / "manuscript.md").read_bytes()
    text = candidate.decode()
    files = {name: inputs / name for name in hashes if not name.startswith("briefs/")}
    baselines = {}
    rulings = {}
    for version in sorted({1, state["version"]}):
        base = directory.parent / f"v{version}"
        path = base / "inputs/manuscript.md"
        if input_hash(path, "collateral baseline") != read_record(base / "round.json")["manuscript_sha256"]:
            raise PipelineError("Changed collateral baseline")
        baselines[base.name] = path.read_bytes().decode()
        files[f"{base.name}/manuscript.md"] = path
        files[f"{base.name}/ADJUDICATION.md"] = base / "ADJUDICATION.md"
        if (base / "disposition.json").exists():
            files[f"{base.name}/disposition.json"] = base / "disposition.json"
        rulings[base.name] = round_rulings(read_record(base / "adjudicate/result.json")["result"], version)
    for name in state["hashes"]:
        if name.startswith("evidence/") and state["hashes"][name] != hashes.get(name):
            path = directory / "inputs" / name
            if input_hash(path, "parent evidence") != state["hashes"][name]:
                raise PipelineError(f"Changed parent evidence: {name}")
            files[f"parent/{name}"] = path
    targets, comparisons = select_targets(baselines, text, rulings)
    if generated:
        targets.update(revision_targets(directory, baselines[directory.name], text))
    reader = checker(state)
    packet = dict(targets=targets, statements=comparisons, origin="revision" if generated else "external",
                  parent_receipt=input_hash(directory / "round.json", "parent round"), hashes=hashes,
                  workflow=state["review_workflow"], credits_heading=state["credits_heading"], reader=reader,
                  files={name: input_hash(path, "collateral packet") for name, path in files.items()})
    if "owner_decisions" in state:
        import owner_decisions as owner
        digest = state["owner_decisions"]
        snapshot = owner.load(directory.parents[1], digest)
        packet.update(owner_decisions=digest, permitted_wording=owner.prompt(snapshot, "review"))
    if any(packet["files"][name] != digest for name, digest in hashes.items() if name in files):
        raise PipelineError("Changed collateral check inputs")
    key = sha(encoded(packet))
    stage = f"collateral-{key}"
    folder = directory / stage
    publish(directory, folder / "targets.json", encoded(packet), immutable=True)
    publish(directory, folder / "candidate.md", candidate, immutable=True)
    for name, digest in hashes.items():
        if name != "manuscript.md" and digest != state["hashes"].get(name):
            saved = folder / "proposed" / name
            publish(directory, saved, (inputs / name).read_bytes(), immutable=True)
            files[name] = saved
    files.update({"targets.json": folder / "targets.json", "manuscript.md": folder / "candidate.md"})

    def validate(rows):
        validate_rows(rows, targets, text)

    try:
        rows = editorial(directory, state, attempts, stage, reader, INSTRUCTION, files, validate,
                         {"id", "status", "reason", "anchor"})
    except PipelineError as error:
        publish(directory, folder / "hold.json", encoded(dict(candidate_sha256=sha(candidate), reason=str(error))))
        raise
    held = [row for row in rows if row["status"] != "supported"]
    if held:
        publish(directory, folder / "hold.json", encoded(dict(repairs=held)))
        raise PipelineError(f"Candidate held before freeze. See {folder}/hold.json: {held[0]['reason']}")
    for name, digest in hashes.items():
        if input_hash(inputs / name, "candidate publication") != digest:
            raise PipelineError(f"Changed input after collateral check: {name}")
    receipt = folder / "result.json"
    expected = dict(packet["files"], **{"targets.json": key})
    if read_record(receipt)["packet"]["inputs"] != expected:
        raise PipelineError("Collateral verdict covers different evidence")
    (folder / "hold.json").unlink(missing_ok=True)
    return dict(packet=key, result_sha256=input_hash(receipt, "collateral verdict"),
                manuscript_sha256=sha(candidate))


def verified_receipts(directory, state):
    """Bind the dispatched verdict and both content-addressed inputs to disposition."""
    pin = state.get("collateral_check", {})
    key = pin.get("packet", "")
    if not re.fullmatch(r"[0-9a-f]{64}", key) or pin.get("manuscript_sha256") != state["manuscript_sha256"]:
        raise PipelineError("Missing or mismatched pre-freeze collateral check")
    folder = directory.parent / f"v{state['version']-1}" / f"collateral-{key}"
    expected = {"targets.json": key, "candidate.md": pin["manuscript_sha256"],
                "result.json": pin.get("result_sha256")}
    for name, digest in expected.items():
        if input_hash(folder / name, "collateral check") != digest:
            raise PipelineError(f"Changed pre-freeze collateral check: {folder / name}")
    return [folder / name for name in expected]
