"""Locate reader quotations while retaining coordinates in the frozen manuscript."""

import re
from text_match import AnchorResolver


QUOTES = str.maketrans("‘’“”", "''\"\"")
EMPHASIS = re.compile(r"(?<!\w)(\*{1,3}|_{1,3})(?=\S)(.+?)(?<=\S)\1(?!\w)")
TOKEN = re.compile(r"\s+|\\\(|\\\)|\\\[|\\\]|\$\$|.", re.S)
DELIMITERS = {r"\(": "$", r"\)": "$", r"\[": "$$", r"\]": "$$"}


def normalized(text):
    """Return comparable text and the original bounds of each normalized character."""
    markup = set()
    for match in EMPHASIS.finditer(text):
        markup.update(range(match.start(), match.start(2)))
        markup.update(range(match.end(2), match.end()))
    chars, bounds = [], []
    math_delimiter = None
    for token in TOKEN.finditer(text):
        if token.start() in markup:
            continue
        raw = token.group()
        value = " " if raw.isspace() else DELIMITERS.get(raw, raw.translate(QUOTES))
        if value in {"$", "$$"}:
            math_delimiter = None if value == math_delimiter else value
        elif math_delimiter and raw.isspace():
            # TeX permits padding at delimiters and around mathematical operators.
            adjacent = text[token.start() - 1:token.start()] + text[token.end():token.end() + 1]
            if any(ch in "$()[]{}=+-*/^_<>" for ch in adjacent) or text.startswith((r"\)", r"\]"), token.end()):
                continue
        chars.append(value)
        bounds.extend([(token.start(), token.end())] * len(value))
    return "".join(chars), bounds


class AmbiguousQuote(ValueError):
    pass


def has_token_boundaries(text, start, end, suffix):
    if start and (text[start - 1].isalnum() or text[start - 1] in "_^\\"):
        return False
    if (text[end:end + 1] in {"'", "{", "}", "$"} and text[end - 1].isalpha()
            and (end - start == 1 or not text[end - 2].isalnum())):
        return False
    # A prefix match can omit the reader's final punctuation. If it is
    # present in the manuscript, check the boundary after it as well.
    for offset, char in enumerate(suffix, end):
        if text[offset:offset + 1] != char:
            break
        if not char.isspace():
            end = offset + 1
    if end == len(text):
        return True
    following = text[end]
    if following.isalnum() or following in "_^":
        return False
    return not (following in ".," and text[end + 1:end + 2].isdigit())


def unique_segments(text, parts, *, final_suffix=""):
    """The earliest and latest ordered matches coincide iff the anchor is unique."""
    def locate(index, start, stop, *, reverse=False):
        part = parts[index]
        suffix = final_suffix if index == len(parts) - 1 else ""
        search = text.rfind if reverse else text.find
        while (at := search(part, start, stop)) >= 0:
            end = at + len(part)
            if has_token_boundaries(text, at, end, suffix):
                return at
            if reverse:
                stop = end - 1
            else:
                start = at + 1
        return -1

    starts = []
    cursor = 0
    for index, part in enumerate(parts):
        at = locate(index, cursor, len(text))
        if at < 0:
            return []
        starts.append(at)
        cursor = at + len(part)
    cursor = len(text)
    for index, at in reversed(list(enumerate(starts))):
        if locate(index, 0, cursor, reverse=True) != at:
            raise AmbiguousQuote("ambiguous manuscript quote")
        cursor = at
    return [(at, at + len(part)) for at, part in zip(starts, parts)]


def nonspace_length(text):
    return sum(not char.isspace() for char in text)


def quote_too_short(quote):
    return nonspace_length(quote) < 12


def quote_regions(lines, line, quote, *, reject_ambiguous=False, tolerant=True):
    """Map a unique quote to (1-based line, start, end) within two lines."""
    if quote_too_short(quote) or not 1 <= line <= len(lines):
        return []
    first = max(1, line - 2)
    selected = lines[first - 1:line + 2]
    text, bounds = normalized("\n".join(selected))
    full = normalized(quote)[0].strip()
    if not full:
        return []
    try:
        spans = unique_segments(text, [full])
        if not spans and tolerant:
            matches = [(start, end) for start, end in AnchorResolver(text).matches(full)
                       if has_token_boundaries(text, start, end, "")]
            if len(matches) > 1:
                raise AmbiguousQuote("ambiguous manuscript quote")
            spans = matches
        if not spans and (not tolerant or re.search(r"\.\.\.|…", full)):
            parts = [p.strip() for p in re.split(r"\.\.\.|…", full) if p.strip()]
            if not parts:
                return []
            last = parts[-1]
            parts[-1] = last.rstrip(".,;:!?。！？").rstrip()
            if not parts[-1]:
                return []
            spans = unique_segments(text, parts, final_suffix=last[len(parts[-1]):])
    except AmbiguousQuote:
        if reject_ambiguous:
            raise
        return []

    regions = []
    for start, end in spans:
        left, right = bounds[start][0], bounds[end - 1][1]
        offset = 0
        for n, raw in enumerate(selected, first):
            a, b = max(0, left - offset), min(len(raw), right - offset)
            if a < b:
                regions.append((n, a, b))
            offset += len(raw) + 1
    return regions


# Reader findings are free prose. Annotate recognizable line/quotation pairs.
LOCATION = re.compile(r"\b(?:lines?\s+|l\.\s*)(\d+)\b", re.I)
QUOTED = re.compile(r'“([^”]+)”|"([^"]+)"|‘(.+?)’|\x27(.+?)\x27')


def annotate_reader_quote(finding, lines, *, tolerant=True):
    observation = finding["observation"]
    location = LOCATION.search(observation)
    if location and (quoted := QUOTED.search(observation, location.end())):
        if len(location[1]) > 12:
            finding["quote_unmatched"] = True
            return
        line = int(location[1])
        quote = next(group for group in quoted.groups() if group is not None)
        finding.update(manuscript_line=line, quote=quote)
        if quote_too_short(quote):
            finding["quote_too_short"] = True
        else:
            finding["quote_unmatched"] = not bool(quote_regions(lines, line, quote, tolerant=tolerant))
