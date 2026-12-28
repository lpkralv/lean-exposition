"""Reconcile patches against their shared, frozen parent coordinates."""

from dataclasses import dataclass
from difflib import SequenceMatcher
from hashlib import sha256
import re

from front_matter import require
from repair_batches import dump, header_versions
from text_match import AnchorResolver
from run_pipeline import PipelineError


TOKENS = re.compile(r"\w+|\s+|[^\w\s]")


@dataclass
class Patch:
    start: int
    end: int
    new: str
    edits: tuple

    def replacement(self, source):
        return dict(old=source[self.start:self.end], new=self.new)


def describe(source, patch):
    return dict(line=source.count("\n", 0, patch.start) + 1, start=patch.start, end=patch.end,
                edits=[dict(batch=batch, edit=index) for batch, index in patch.edits],
                **patch.replacement(source))


def change_hunks(source, patch):
    old, new = map(TOKENS.findall, (source[patch.start:patch.end], patch.new))
    offsets = [patch.start]
    for token in old:
        offsets.append(offsets[-1] + len(token))
    return {(offsets[a], offsets[b], "".join(new[c:d]))
            for op, a, b, c, d in SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
            if op != "equal"}


def compose(source, patches, edits):
    """Overlay compatible changes, retaining the unchanged parent text between them."""
    start, end = patches[0].start, max(patch.end for patch in patches)
    intentions = [change_hunks(source, patch) for patch in patches]

    def render(start, end, changes):
        chunks = []
        output = {}
        cursor = start
        length = 0
        previous = None
        for change in sorted(changes):
            a, b, new = change
            if a < cursor or (previous == (a, a) and a == b):
                return None, {}
            unchanged = source[cursor:a]
            chunks.extend((unchanged, new))
            length += len(unchanged)
            output[change] = (length, length + len(new))
            length += len(new)
            cursor = b
            previous = a, b
        return "".join(chunks) + source[cursor:end], output

    # First recover each full proposal from its changes. Then check the
    # replacement part of each change at its position in the composed text.
    if any(render(patch.start, patch.end, changes)[0] != patch.new
           for patch, changes in zip(patches, intentions)):
        return None
    changes = set().union(*intentions)
    new, output = render(start, end, changes)
    if new is None or any(new[slice(*output[hunk])] != hunk[2] for hunk in changes):
        return None
    return Patch(start, end, new, edits)


def mechanical(source, patches):
    """Deduplicate, handle strict containment, then compose the remaining changes."""
    deduped = {}
    for patch in patches:
        deduped.setdefault((patch.start, patch.end, patch.new), []).extend(patch.edits)
    pending = [Patch(a, b, new, tuple(edits)) for (a, b, new), edits in deduped.items()]
    records = [dict(method="identical", **describe(source, patch)) for patch in pending if len(patch.edits) > 1]
    while len(pending) > 1:
        containers = [(outer.end - outer.start, inner.end - inner.start, i, j)
                      for i, outer in enumerate(pending) for j, inner in enumerate(pending)
                      if outer.start <= inner.start and inner.end <= outer.end
                      and (outer.start, outer.end) != (inner.start, inner.end)]
        if not containers:
            edits = tuple(sorted(edit for patch in pending for edit in patch.edits))
            composed = compose(source, sorted(pending, key=lambda patch: patch.start), edits)
            if composed is not None:
                records.append(dict(method="overlap", **describe(source, composed)))
            return composed, records
        _, _, i, j = min(containers)
        outer, inner = pending[i], pending[j]
        old = source[inner.start:inner.end]
        span = AnchorResolver(outer.new).unique(old)
        if span is None:
            return None, records
        start, end = span
        edits = tuple(sorted(outer.edits + inner.edits))
        if outer.new[start:end] == old:
            merged = Patch(outer.start, outer.end, outer.new[:start] + inner.new + outer.new[end:], edits)
        else:
            # Matching the inner anchor does not authorize discarding punctuation
            # the outer edit deliberately changed. Both changes must survive.
            merged = compose(source, [outer, inner], edits)
            if merged is None:
                return None, records
        records.append(dict(method="nested", **describe(source, merged)))
        pending[i] = merged
        del pending[j]
    return pending[0], records


@dataclass
class Merge:
    patches: list
    conflicts: list
    report: dict


def prepare(source, proposals, resolver, fields, *, complete, suffix=""):
    """Plan from edits that survived their own batch validation."""
    patches = []
    for label, index, edit in proposals:
        span, problem = resolver.locate(edit, index)
        if problem:
            raise PipelineError(problem["reason"])
        patches.append(Patch(*span, edit["new"], ((label, index),)))
    groups = []
    right = -1
    for patch in sorted(patches, key=lambda item: (item.start, item.end, item.edits)):
        if patch.start >= right:
            groups.append([])
        groups[-1].append(patch)
        right = max(right, patch.end)

    merged, records, conflicts = [], [], []
    entries = []
    for group in groups:
        patch, steps = mechanical(source, group)
        # Check a mechanical result against the same protected front matter as
        # the individual edits. A composed result can change Markdown structure.
        if patch is not None and steps:
            candidate = source[:patch.start] + patch.new + source[patch.end:]
            try:
                require(fields, candidate)
                if header_versions(candidate) != header_versions(source):
                    raise PipelineError("Version labels cannot be added to front matter")
            except PipelineError:
                patch = None
        if patch is None:
            start = group[0].start
            end = max(item.end for item in group)
            passage = source[start:end]
            edits = [describe(source, item) for item in group]
            identity = sha256(dump(edits).encode()).hexdigest()[:20]
            entry = dict(stage=f"auto-reconcile{suffix}-{identity}", start=start, end=end,
                         line=source.count("\n", 0, start) + 1, passage=passage, edits=edits)
            if steps:
                entry["attempted_mechanical"] = steps
            entries.append(entry)
            conflicts.append(group)
        else:
            merged.append(patch)
            records.extend(steps)

    # Adjacent patches compose by concatenation in source order. Keep each
    # patch's coordinates for the independent checker and its existing packet.
    for left, right in zip(merged, merged[1:]):
        if left.end == right.start:
            edits = tuple(sorted(left.edits + right.edits))
            if len({label for label, _ in edits}) > 1:
                joined = Patch(left.start, right.end, left.new + right.new, edits)
                records.append(dict(method="adjacent", **describe(source, joined)))
    return Merge(merged, conflicts, dict(complete=complete, mechanical=records, conflicts=entries))


def apply(source, patches, fields, *, include_spans=False):
    """Apply validated replacements and map each original edit to its final passage."""
    cursor = 0
    parts = []
    applied = {}
    line = 1
    for patch in sorted(patches, key=lambda item: item.start):
        if patch.start < cursor:
            raise PipelineError("Overlapping patches after repair reconciliation")
        unchanged = source[cursor:patch.start]
        line += unchanged.count("\n")
        last = line + patch.new.count("\n")
        for edit in patch.edits:
            span = (line, last) if include_spans or len(patch.edits) > 1 else ()
            applied[edit] = (patch.replacement(source), span)
        parts.extend((unchanged, patch.new))
        line = last
        cursor = patch.end
    parts.append(source[cursor:])
    candidate = "".join(parts)
    require(fields, candidate)
    if header_versions(candidate) != header_versions(source):
        raise PipelineError("Version labels cannot be added to front matter")
    return candidate, applied
