"""Match evidence quotes while retaining exact source coordinates."""

from difflib import SequenceMatcher
import re
import unicodedata


QUOTES = str.maketrans("‘’‚‛“”„‟", "\'\'\'\'\"\"\"\"")
PUNCTUATION_LIMIT = 2
BULLETS = re.compile(r"(?m)^([^\S\n]*)([•‣◦▪●∙*+])(?=[^\S\n])")


def normalize(text):
    """Project normalized characters onto complete spans of the original text."""
    bullets = {match.start(2) for match in BULLETS.finditer(text)}
    chars, spans = [], []
    start = 0
    while start < len(text):
        end = start + 1
        unit = text[start:end]
        while end < len(text):
            following = text[end]
            # Combining marks and composed sequences such as Hangul Jamo
            # must share a source span, as must expansions such as ligatures.
            if not unicodedata.combining(following) and (
                    following.isascii() or unicodedata.normalize("NFKC", unit + following)
                    == unicodedata.normalize("NFKC", unit) + unicodedata.normalize("NFKC", following)):
                break
            unit += following
            end += 1
        for char in unicodedata.normalize("NFKC", unit).translate(QUOTES):
            if char.isspace():
                if chars and chars[-1] == " ":
                    spans[-1] = (spans[-1][0], end)
                    continue
                char = " "
            elif start in bullets or unicodedata.category(char) == "Pd" or char == "−":
                char = "-"
            chars.append(char)
            spans.append((start, end))
        start = end
    return "".join(chars), spans


def word_character(char):
    return bool(char and (char.isalnum() or unicodedata.category(char)[0] == "M" or char == "_"))


def punctuation(char):
    return char not in "_†‡" and unicodedata.category(char).startswith("P")


def anchor_core(text):
    """Keep words, numbers, space and symbols fixed while exposing punctuation gaps."""
    kept = []
    i = 0
    while i < len(text):
        if not punctuation(text[i]):
            kept.append(i)
            i += 1
            continue
        start = i
        while i < len(text) and punctuation(text[i]):
            i += 1
        left, right = text[start-1] if start else "", text[i:i+1]
        if word_character(left) and word_character(right):
            # Keep separators within words, identifiers, and numeric literals.
            kept.extend(range(start, i))
        else:
            kept.extend(n for n in range(start, i)
                        if (text[n] in ".-," and text[n+1:n+2].isdigit())
                        or (text[n] in "%‰" and n and text[n-1].isdigit()))
    return "".join(text[i] for i in kept), kept


def gap_cost(a, b, budget):
    """Return the insertion/deletion distance for punctuation, bounded by budget."""
    if abs(len(a) - len(b)) > budget:
        return budget + 1
    common = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    a, b = a[common:], b[common:]
    if not a or not b:
        return len(a) + len(b)
    if not budget:
        return 1
    return 1 + min(gap_cost(a[1:], b, budget-1), gap_cost(a, b[1:], budget-1))


def occurrences(text, term):
    if term:
        start = text.find(term)
        while start >= 0:
            yield start
            start = text.find(term, start + 1)


def edge_spans(wanted, gap, *, leading):
    """Prefer the boundary that preserves adjacent punctuation outside the anchor."""
    if leading:
        gap, wanted = gap[::-1], wanted[::-1]
    # A different sentence terminator belongs to the anchored passage. Keep
    # surrounding quotation marks and markup outside an otherwise bare quote.
    terminators = ".,;:!?"
    if len(wanted) == 1 and wanted in terminators and gap and gap[0] in terminators:
        return gap_cost(wanted, gap[0], PUNCTUATION_LIMIT), [1]
    costs = [(gap_cost(wanted, gap[:n], PUNCTUATION_LIMIT), n)
             for n in range(min(len(gap), len(wanted) + PUNCTUATION_LIMIT) + 1)]
    best = min(cost for cost, _ in costs)
    return best, [n for cost, n in costs if cost == best]


class AnchorResolver:
    def __init__(self, source):
        self.source = source
        self.projection = None

    def normalized_spans(self, old):
        anchor, _ = normalize(old)
        anchor = anchor.strip()
        core, offsets = anchor_core(anchor)
        if not core.strip():
            return set()
        if self.projection is None:
            text, spans = normalize(self.source)
            searchable, positions = anchor_core(text)
            token_punctuation = {i for i in positions if punctuation(text[i])}
            self.projection = text, spans, searchable, positions, token_punctuation
        text, spans, searchable, positions, token_punctuation = self.projection

        def cuts_token(at):
            return 0 < at < len(text) and (
                spans[at-1][1] > spans[at][0]
                or all(word_character(text[i]) or i in token_punctuation for i in (at-1, at)))

        candidates = set()
        for match in occurrences(searchable, core):
            first, last = match, match + len(core) - 1
            left = positions[first-1] + 1 if first else 0
            right = positions[last+1] if last+1 < len(positions) else len(text)
            start, end = positions[first], positions[last] + 1
            before, starts = edge_spans(anchor[:offsets[0]], text[left:start], leading=True)
            after, ends = edge_spans(anchor[offsets[-1]+1:], text[end:right], leading=False)
            budget = PUNCTUATION_LIMIT - before - after
            if budget < 0:
                continue
            for i, (a, b) in enumerate(zip(offsets, offsets[1:]), first):
                x, y = positions[i:i+2]
                budget -= gap_cost(anchor[a+1:b], text[x+1:y], budget)
                if budget < 0:
                    break
            if budget < 0:
                continue
            for prefix in starts:
                for suffix in ends:
                    a, b = start-prefix, end+suffix
                    if cuts_token(a) or cuts_token(b):
                        continue
                    candidates.add((spans[a][0], spans[b-1][1]))
        return candidates

    def nearest(self, anchor, matches):
        if matches:
            start, end = min(matches)
            return dict(line=self.source.count("\n", 0, start) + 1, passage=self.source[start:end])
        # Similarity ranks diagnostic quotes only. It cannot authorize an edit.
        lines = self.source.split("\n")
        probe = anchor[:500]
        length = max(1, len(probe.splitlines()))
        matcher = SequenceMatcher(None, autojunk=False, b=probe)
        best = (-1, 1, "")
        for i in range(len(lines)):
            span = "\n".join(lines[i:i+length])
            matcher.set_seq1(span)
            line = i + 1
            if len(span) > len(probe) + 40:
                # A paragraph may contain a close match even when its full
                # line is much longer than the proposed anchor.
                seed = matcher.find_longest_match()
                start = max(0, seed.a - seed.b)
                end = min(len(span), start + len(probe))
                while start and word_character(span[start-1]) and word_character(span[start]):
                    start -= 1
                while end < len(span) and word_character(span[end-1]) and word_character(span[end]):
                    end += 1
                line += span.count("\n", 0, start)
                span = span[start:end]
                matcher.set_seq1(span)
            if matcher.quick_ratio() < best[0]:
                continue
            score = matcher.ratio()
            if score > best[0]:
                best = (score, line, span)
        return dict(line=best[1], passage=best[2])

    def matches(self, quote, *, column=None):
        if not isinstance(quote, str) or not quote.strip():
            return []
        exact = [(i, i + len(quote)) for i in occurrences(self.source, quote)
                 if (column is None or i == column) and self.boundaries(i, i + len(quote))]
        return exact or sorted((a, b) for a, b in self.normalized_spans(quote)
                               if (column is None or a == column) and self.boundaries(a, b))

    def boundaries(self, start, end):
        text = self.source
        left, first = text[start-1:start] if start else "", text[start]
        last, right = text[end-1], text[end:end+1]
        if ((word_character(left) and word_character(first))
                or (word_character(last) and word_character(right))):
            return False
        if first.isdigit() and left and (left in "+-−" or
                left in ".," and start > 1 and text[start-2].isdigit()):
            return False
        if first in ".," and left.isdigit() and text[start+1:start+2].isdigit():
            return False
        if last in ".," and right.isdigit() and end > 1 and text[end-2].isdigit():
            return False
        return not (last.isdigit() and right and
                    (right in "%‰" or right in ".," and text[end+1:end+2].isdigit()))

    def unique(self, quote, *, column=None):
        matches = self.matches(quote, column=column)
        return matches[0] if len(matches) == 1 else None

    def diagnostic(self, item, quote, *, label="quote", matches=None):
        probe = quote if isinstance(quote, str) else ""
        matches = self.matches(probe) if matches is None else matches
        nearest = self.nearest(probe, matches)
        return (f"{item}: {label} {quote!r} ({len(matches)} matches). "
                f"Nearest candidate span at line {nearest['line']}: {nearest['passage'][:500]!r}")

    def locate(self, edit, index):
        old, new = edit["old"], edit["new"]
        matches = self.matches(old)
        if len(matches) == 1:
            start, end = matches[0]
            if old != new and self.source[start:end] != new:
                return (start, end), None
        nearest = self.nearest(old, matches)
        detail = " (replacement is unchanged)" if len(matches) == 1 else ""
        message = (f"Edit {index} anchor {old[:120]!r}: {len(matches)} matches{detail}. "
                   f"Nearest manuscript span at line {nearest['line']}: {nearest['passage'][:240]!r}")
        return None, dict(reason=message, match_count=len(matches), nearest=nearest)


def same_passage(source, quote):
    """Compare complete passages, including their boundary punctuation."""
    if source == quote:
        return True
    a, b = normalize(source)[0].strip(), normalize(quote)[0].strip()
    left, x = anchor_core(a)
    right, y = anchor_core(b)
    if left != right or not left:
        return False
    budget = PUNCTUATION_LIMIT
    for start, end, other_start, other_end in zip([-1, *x], [*x, len(a)], [-1, *y], [*y, len(b)]):
        budget -= gap_cost(a[start+1:end], b[other_start+1:other_end], budget)
        if budget < 0:
            return False
    return True


def contains(source, quote):
    return bool(AnchorResolver(source).matches(quote))
