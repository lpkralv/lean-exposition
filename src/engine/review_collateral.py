"""Check a proposed freeze while the parent round remains current."""

from collections import defaultdict
from itertools import accumulate
import re

from review_history import encoded, publish, sha
from run_pipeline import PipelineError, input_hash, read_record
from text_match import AnchorResolver
import quote_followup
import review_settling as settling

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


def select_targets(baselines, candidate, rulings=None, *, run=None):
    from review_revision import block_alignment, manuscript_blocks, compare_statements
    from reply_policy import decide, terminal_period_only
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
                if run is not None and terminal_period_only(target["before"], target["after"]):
                    decide(run, "collateral", "cosmetic", key, "Review the terminal period in the revised passage")
                    continue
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


def checker(state, writer=None, *, allow_hold=False):
    slots = state["slots"]
    from revisers import can_check, JOURNALS
    if (writer or state.get("forced_reviser")) and all(name in slots for name in JOURNALS):
        if slots["journal-1"]["engine"]["backend"] == slots["journal-2"]["engine"]["backend"]:
            raise PipelineError("Independent repair checking requires different journal backends")
    writers = writer or state.get("reviser_slot", "journal-2")
    if isinstance(writers, str):
        writers = [writers]
    order = ["adversarial-2", *sorted(slots)]
    for slot in order:
        if slot in slots and can_check(state, slots[slot]["engine"], writers):
            return slot
    if allow_hold and len(writers) > 1:
        # A bad assignment is still fatal, even inside a joint repair.
        for slot in writers:
            checker(state, slot)
        return None
    if writer or state.get("forced_reviser"):
        raise PipelineError("No independent family and backend for repair writers")
    return order[0]  # Legacy single-family panel, independent session.


def validate_rows(rows, targets, candidate, *, collect=False):
    if not isinstance(rows, list) or not rows:
        raise PipelineError("Collateral reply requires a list of verdicts")
    indexed = {}
    duplicates = set()
    for row in rows:
        key = row.get("id") if isinstance(row, dict) else None
        if not isinstance(key, str) or key not in targets:
            continue
        if key in indexed:
            duplicates.add(key)
        indexed[key] = row
    if not indexed:
        raise PipelineError("Collateral reply does not contain verdicts for this task")
    rejected = {}
    for key, target in targets.items():
        row = indexed.get(key)
        if key in duplicates or row is None:
            rejected[key] = f"Missing or duplicate collateral verdict for {key}"
            continue
        passage = target.get("after") or target.get("before") or candidate
        anchor = row.get("anchor")
        if (row.get("status") not in ("supported", "failed", "unknown")
                or not isinstance(row.get("reason"), str) or not row["reason"].strip()):
            rejected[key] = f"Invalid collateral verdict for {key}"
            continue
        matcher = AnchorResolver(passage if passage.strip() else candidate)
        if not matcher.matches(anchor):
            rejected[key] = matcher.diagnostic(key, anchor, label="unanchored collateral verdict")
    if not collect:
        quote_followup.require_quotes(rejected)
    return rejected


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
    from run_pipeline import CONCORDANCE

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
        rulings[base.name] = settling.rules(base)
    for name in state["hashes"]:
        if (name.startswith("evidence/") or name == CONCORDANCE) and state["hashes"][name] != hashes.get(name):
            path = directory / "inputs" / name
            if input_hash(path, "parent evidence") != state["hashes"][name]:
                raise PipelineError(f"Changed parent evidence: {name}")
            files[f"parent/{name}"] = path
    from reply_policy import run_for
    targets, comparisons = select_targets(baselines, text, rulings, run=run_for(attempts))
    if generated:
        targets.update(revision_targets(directory, baselines[directory.name], text))
    # Collateral readers still check every change for regressions. Their
    # whole-manuscript verdicts cannot sign off on a jointly written finding.
    if held := state.get("repair_holds"):
        targets["collateral"]["open_repair_holds"] = held
    writers = state.get("repair_writers", [])
    readers = list(dict.fromkeys(checker(state, writer) for writer in writers)) or [checker(state)]
    pins = [_check_targets(directory, state, inputs, hashes, attempts, generated, candidate, text,
                           files.copy(), targets, comparisons, reader) for reader in readers]
    if len(pins) > 1:
        pins[0]["additional"] = pins[1:]
    return pins[0]


def _check_targets(directory, state, inputs, hashes, attempts, generated, candidate, text,
                   files, targets, comparisons, reader):
    from review_revision import editorial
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

    from run_pipeline import CONCORDANCE
    editorial_state = state
    if CONCORDANCE in hashes:
        editorial_state = dict(state, hashes=state["hashes"] | {CONCORDANCE: hashes[CONCORDANCE]})

    def validate(rows):
        validate_rows(rows, targets, text, collect=True)

    try:
        rows = editorial(directory, editorial_state, attempts, stage, reader, INSTRUCTION, files, validate,
                         {"id", "status", "reason", "anchor"})
        rejected = validate_rows(rows, targets, text, collect=True)

        def followup(path, ids):
            subset = {key: targets[key] for key in ids}
            corrected = editorial(
                directory, editorial_state, attempts, stage + "-quote-followup", reader,
                INSTRUCTION + "\nReturn verdicts only for the IDs in quote-failures.json. "
                "Each entry gives the submitted anchor and nearest staged span.",
                files | {path.name: path}, lambda data: validate_rows(data, subset, text, collect=True),
                {"id", "status", "reason", "anchor"}, allow_retry=False)
            remaining = validate_rows(corrected, subset, text, collect=True)
            return bound_rows(corrected, subset, remaining)

        def bound_rows(rows, expected, rejected):
            return {row["id"]: row for row in rows if isinstance(row, dict)
                    and isinstance(row.get("id"), str) and row["id"] in expected and row["id"] not in rejected}

        accepted = bound_rows(rows, targets, rejected)
        corrected = quote_followup.resolve(directory, stage, accepted, rejected, followup, attempts=attempts)
        from reply_policy import decide, run_for
        for key in rejected.keys() - corrected.keys():
            decide(run_for(attempts), stage, "item", key, rejected[key], exhausted=True)
        order = list(accepted) if not rejected else list(targets)
        rows = [corrected.get(key, dict(id=key, status="unknown", reason=rejected.get(key))) for key in order]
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
    result = dict(packet=key, result_sha256=input_hash(receipt, "collateral verdict"),
                  manuscript_sha256=sha(candidate))
    if rejected:
        path = directory / (stage + "-quote-followup") / "result.json"
        result["quote_followup_sha256"] = input_hash(path, "collateral quote follow-up")
    return result


def verified_receipts(directory, state):
    """Bind the dispatched verdict and both content-addressed inputs to disposition."""
    pin = state.get("collateral_check", {})
    pins = [pin, *pin.get("additional", [])]
    writers = state.get("repair_writers", [])
    readers = list(dict.fromkeys(checker(state, writer) for writer in writers))
    if readers and len(pins) != len(readers):
        raise PipelineError("Incomplete independent collateral checks")
    files = []
    for n, receipt in enumerate(pins):
        files.extend(_verified_pin(directory, state, receipt, readers[n] if readers else None))
    return files


def _verified_pin(directory, state, pin, reader):
    key = pin.get("packet", "")
    if not re.fullmatch(r"[0-9a-f]{64}", key) or pin.get("manuscript_sha256") != state["manuscript_sha256"]:
        raise PipelineError("Missing or mismatched pre-freeze collateral check")
    folder = directory.parent / f"v{state['version']-1}" / f"collateral-{key}"
    expected = {"targets.json": key, "candidate.md": pin["manuscript_sha256"],
                "result.json": pin.get("result_sha256")}
    for name, digest in expected.items():
        if input_hash(folder / name, "collateral check") != digest:
            raise PipelineError(f"Changed pre-freeze collateral check: {folder / name}")
    if held := state.get("repair_holds"):
        target = read_record(folder / "targets.json")["targets"]["collateral"]
        if target.get("open_repair_holds") != held:
            raise PipelineError("Collateral packet differs from open repair holds")
    if reader and read_record(folder / "result.json")["packet"]["engine"] != state["slots"][reader]["engine"]:
        raise PipelineError("Wrong collateral reader for repair writer")
    files = [folder / name for name in expected]
    if "quote_followup_sha256" in pin:
        path = folder.with_name(folder.name + "-quote-followup") / "result.json"
        if input_hash(path, "collateral quote follow-up") != pin["quote_followup_sha256"]:
            raise PipelineError(f"Changed pre-freeze collateral follow-up: {path}")
        expected_reader = reader or read_record(folder / "targets.json").get("reader")
        if expected_reader and read_record(path)["packet"]["engine"] != state["slots"][expected_reader]["engine"]:
            raise PipelineError("Wrong collateral quote follow-up reader")
        files.append(path)
    return files
