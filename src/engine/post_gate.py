"""Catch content lost between the gate and publication."""

from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
import re
import unicodedata

from manuscript_layout import Manuscript, latex_source, markup, words
from statement_invariance import markdown_statements, mask_spans, normalize_math
from run_pipeline import PipelineError, mask_reference_sections

CUT_OR_CORRECT = re.compile(r"\b(?:delete|remove|cut|shorten|condense|replace|correct|rewrite|fix|change)\b", re.I)
GLOSS = re.compile(r"\*\*(?![^*\n]*[.:]\*\*)[^*\n]+\*\*(?=\s*(?:is|are|means|denotes|,))", re.I)
SYMBOL_DEFINITION = re.compile(
    r"\b(?:define|write)\s+(?:\\\(([^\n]+?)\\\)|\$([^$\n]+)\$)\s+(?:as|by|for|to denote)\b", re.I
)


@dataclass(frozen=True)
class Passage:
    kind: str
    label: str
    start: int
    end: int
    size: int
    key: object


@dataclass(frozen=True)
class Loss:
    start: int
    end: int
    message: str


def name_tokens(text):
    """Fold TeX accents and dash spellings for printed names."""
    text = re.sub(r"""\\(?:['`"^~.=]|[Huvckrbdt](?![a-zA-Z]))\s*(?:\{([a-zA-Z])\}|([a-zA-Z]))""",
                  lambda match: match[1] or match[2], text)
    text = unicodedata.normalize("NFKD", text.casefold())
    return tuple(re.findall(r"\w+", "".join(c for c in text if not unicodedata.combining(c))))


def inventory(doc, *, layout=False):
    def definition_extent(match):
        terminal = re.search(r"\n|[.!?](?=\s|$)", doc.prose[match.end():])
        end = match.end() + terminal.end() if terminal else len(doc.text)
        return end, len(words(doc.prose[match.start():end]))

    for match in GLOSS.finditer(doc.visible):
        name = match[0].strip("*")
        key = name_tokens(doc.prose[match.start():match.end()])
        end, size = definition_extent(match)
        yield Passage("definition", f"definition of {name!r}", match.start(), end, size, ("name", key))
    for match in SYMBOL_DEFINITION.finditer(markup(doc.text)):
        name = match[1] or match[2]
        key = normalize_math(name)
        end, size = definition_extent(match)
        yield Passage("definition", f"definition of {name!r}", match.start(), end, size, ("symbol", key))
    if not layout:
        for span in doc.math:
            if not span.inline:
                key = normalize_math(span.body)
                yield Passage("display", "displayed formula", span.start, span.end, len(key), key)
        for label, start, body in markdown_statements(doc.text, mask_spans(doc.visible, doc.math), doc.math):
            if body.strip():
                end = doc.text.index(body, start) + len(body)
                kind = label.split()[0]
                yield Passage(kind, label, start, end, len(words(body)), " ".join(body.split()))


def line_changes(before, after):
    """Return aligned runs as character spans, including zero-width insertions."""
    def boundaries(text):
        return [0, *(match.end() for match in re.finditer("\n", text)), len(text)]
    old, new = map(boundaries, (before, after))
    for tag, a, b, c, d in SequenceMatcher(None, before.split("\n"), after.split("\n"), autojunk=False).get_opcodes():
        if tag != "equal":
            yield old[a], old[b], new[c], new[d]


def intersects(start, end, left, right):
    return start < right and left < end


def materially_shorter(before, after):
    return after * 2 < before and before - after > 5


def preservation_losses(before, after, *, authorized=(), layout=False):
    """Locate losses outside the lines named by a finding."""
    if before == after:
        return []
    before, after = map(mask_reference_sections, (before, after))
    old, new = Manuscript(before), Manuscript(after)
    authorized = set(authorized)
    before_lines = before.split("\n")
    changes = list(line_changes(before, after))

    def permitted(start, end):
        first = before.count("\n", 0, start) + 1
        last = before.count("\n", 0, max(start, end - 1)) + 1
        covered = {line for line in range(first, last + 1) if before_lines[line - 1].strip()}
        return bool(covered) and covered <= authorized

    losses = []
    original = sorted(inventory(old, layout=layout), key=lambda row: row.start)
    revised = sorted(inventory(new, layout=layout), key=lambda row: row.start)
    available = list(revised)
    if layout:
        # Layout may drop emphasis. Search the same normalized printed words
        # in the typeset result; statement_invariance checks its mathematics.
        printed = " " + " ".join(name_tokens(new.prose) + name_tokens(markup(after))) + " "
        original = [row for row in original if row.key[0] != "name" or
                    (" " + " ".join(row.key[1]) + " ") not in printed]
    unmatched = []
    for row in original:
        peer = next((candidate for candidate in available if (row.kind, row.key) == (candidate.kind, candidate.key)
                     and not materially_shorter(row.size, candidate.size)), None)
        if peer is None:
            unmatched.append(row)
        else:
            available.remove(peer)
    for row in unmatched:
        peer = next((candidate for candidate in available if candidate.kind == row.kind
                     and not materially_shorter(row.size, candidate.size)
                     and any(intersects(row.start, row.end, a, b) and intersects(candidate.start, candidate.end, c, d)
                             for a, b, c, d in changes)), None)
        if peer is not None:
            available.remove(peer)
        elif not permitted(row.start, row.end):
            line = before.count("\n", 0, row.start) + 1
            losses.append(Loss(row.start, row.end, f"Removed {row.label} at gated line {line} without an applicable finding"))

    def prose(doc):
        lines = doc.prose.split("\n")
        if latex_source(doc.text):
            start = next((i for i, line in enumerate(doc.text.split("\n")) if r"\begin{document}" in line), 0)
            lines[:start] = [""] * start
        return lines

    old_lines, new_lines = prose(old), prose(new)
    original_words = sum(len(words(line)) for line in old_lines)

    def bag(lines):
        return Counter(word.casefold() for line in lines for word in words(line))

    kept = bag(line for i, line in enumerate(old_lines, 1) if i not in authorized)
    lost = kept - bag(new_lines)
    shortened = []
    for a, b, c, d in changes:
        if a == b or permitted(a, b):
            continue
        removed = bag([old.prose[a:b]])
        missing = min((removed & lost).total(), removed.total() - len(words(new.prose[c:d])))
        if missing > 0:
            shortened.append((a, b, missing))
    cut = min(lost.total(), sum(count for _, _, count in shortened))
    if cut > 20 and 20 * cut > original_words:
        message = f"Removed {cut}/{original_words} words of gated prose outside applicable findings (limit 5%)"
        losses.extend(Loss(a, b, message) for a, b, _ in shortened)
    return losses


def preservation_errors(before, after, *, authorized=(), layout=False, review_revision=False):
    return list(dict.fromkeys(loss.message for loss in preservation_losses(before, after, authorized=authorized, layout=layout)))


def restore_losses(before, after):
    """Restore lossy edits while leaving independent edits in order."""
    log = []
    while losses := preservation_losses(before, after):
        changes = [(a, b, c, d) for a, b, c, d in line_changes(before, after)
                   if any(intersects(loss.start, loss.end, a, b) for loss in losses)]
        restored = after
        for a, b, c, d in reversed(changes):
            restored = restored[:c] + before[a:b] + restored[d:]
        log.extend(loss.message for loss in losses)
        if restored == after:
            raise PipelineError("Could not restore the gated passage: " + losses[0].message)
        after = restored
    return after, list(dict.fromkeys(log))


def require_preserved(before, after, *, authorized=(), layout=False, review_revision=False):
    if errors := preservation_errors(before, after, authorized=authorized, layout=layout, review_revision=review_revision):
        raise PipelineError("Post-gate preservation check failed:\n" + "\n".join(errors))
