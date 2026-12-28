"""Explicit source pinpoints for review policy 7. Offsets are Unicode offsets."""
from bisect import bisect_right
from heapq import merge
import re

import review_citations as citations

BRACKET = re.compile(r"(?<![\\!])\[([^\[\]\n]+)\]")
ESCAPED_BRACKET = re.compile(r"(?<![\\!])\\\[([^\[\]\n]+)\\\]")

ID = r"(?:[A-Z]+\.)*\d+(?:\.\d+)*"
KINDS = r"Theorem|Lemma|Definition|Proposition|Corollary|Table|Section|Chapter|Remark|Example|Equation"
PAGES = r"\d+(?:\s*[-–]\s*\d+|\s+and\s+\d+)?"
ITEM = re.compile(
    rf"(?:(?P<proof>proof of )?(?P<kind>{KINDS})(?:s)?\s+(?P<ids>{ID}(?: and {ID})*)"
    rf"(?:\((?P<part>[a-z])\))?|§\s*(?P<section>{ID})|Appendix (?P<appendix>[A-Z](?:\.\d+)*)"
    rf"|(?P<bare>[IVX]+(?:\.\d+)+))"
    rf"(?:,\s*Steps? (?P<steps>\d+(?:[-–]\d+)?))?"
    rf"(?:,\s*pp?\.\s*(?P<pages>{PAGES}))?|pp?\.\s*(?P<only>{PAGES})", re.I)
SEP = re.compile(r"\s*(?:[,;]|\band\b)\s*", re.I)
PAGE_MARK = re.compile(r"^=== PDF page (\d+) ===$", re.M)
HEADING = re.compile(rf"^(?:{KINDS}) {ID}(?= \(|\.\s)|^(?:Appendix [A-Z]|{ID})\. ", re.M)


def edition_urls(bracket, entries):
    """A printed link caption can distinguish a preprint from its published edition."""
    captions = {part.strip().casefold() for part in re.split("[,;]", bracket)}
    return {m[2] for entry in entries for m in re.finditer(r"\[([^]\n]+)\]\((https?://[^)\s]+)\)", entry)
            if m[1].casefold() in captions}


def brackets(text, known, start=0, stop=None, *, legacy=False):
    stop = len(text) if stop is None else stop
    if legacy:
        yield from citations.BRACKET.finditer(text, start, stop)
        return
    regular = BRACKET.finditer(text, start, stop)
    escaped = (m for m in ESCAPED_BRACKET.finditer(text, start, stop) if escaped_citation(m[1], known))
    yield from merge(regular, escaped, key=lambda m: m.start())


def escaped_citation(body, known):
    return any(part.strip() in known for part in re.split("[,;]", body))


def requirements(text, known, *, legacy=False):
    """Assign only explicitly owned pinpoints, retaining a claim check for each key."""
    matches = list(brackets(text, known, legacy=legacy))
    for bracket in matches:
        if text[bracket.end():].startswith("(") and not re.match(r"\(https?://", text[bracket.end():], re.I):
            continue
        body = bracket[1]
        start = bracket.start(1)
        keys = citations.bibliography_keys(body, known)
        if not keys:
            # An absent bibliography is an edition hold, but a printed locator
            # still belongs to its printed key.
            prefix = body.partition(",")[0].strip()
            if re.fullmatch(r"@?[A-Za-z][\w:-]*", prefix):
                keys = [prefix]
            else:
                if ITEM.fullmatch(body.strip()) or re.fullmatch(r"lines? [\d ,–-]+", body.strip(), re.I):
                    continue
                for key, _, _ in citations.citation_labels(bracket[0], known):
                    yield ("key", key, "", *bracket.span(), *bracket.span(), "")
                continue
        if not any(re.match(re.escape(k) + r"(?:\s*[,;]|$)", body.lstrip()) for k in keys):
            # Linked author/title captions can mention a known key in the middle.
            for key, _, _ in citations.citation_labels(bracket[0], known):
                yield ("key", key, "", *bracket.span(), *bracket.span(), "")
            continue
        keys.sort(key=len, reverse=True)
        pos = len(body) - len(body.lstrip())
        key = ""
        while pos < len(body):
            owner = next((k for k in keys
                          if body.startswith(k, pos) and re.match(r"(?:\s*[,;]|$)", body[pos+len(k):])), None)
            if owner:
                key = owner
                end = pos + len(key)
                span = bracket.span() if body == key else (start + pos, start + end)
                yield ("key", key, "", *span, *span, "")
            else:
                item = ITEM.match(body, pos)
                end = item.end() if item else pos
                if not key or end == pos or (end < len(body) and not SEP.match(body, end)):
                    # Preserve edition descriptors and unsupported syntax, without
                    # guessing a result number from the surrounding sentence.
                    tail = re.match(r"[^,;]+", body[pos:])
                    end = pos + (tail.end() if tail else 1)
                    qualifier = body[pos:end]
                    if key and not edition_urls(qualifier, known.get(key, [])):
                        span = (start + pos, start + end)
                        legacy = citations.RESULTS.fullmatch(qualifier)
                        values, problem = citations.parsed_results(legacy, 2048) if legacy else (
                            [], "Unparsed citation qualifier: " + qualifier)
                        for value in values:
                            yield ("pinpoint", key, value, *span, *span, "")
                        if problem:
                            yield ("unsupported", key, qualifier, *span, *span, problem)
                else:
                    yield ("pinpoint", key, item[0], start + pos, start + end, start + pos, start + end, "")
            sep = SEP.match(body, end)
            pos = sep.end() if sep else end
        if body in keys:
            # Preserve explicit prose attributions across a soft line break.
            # The old sentence-wide fallback also assigned unrelated local items.
            prefix = text[:bracket.start()].rsplit("\n\n", 1)[-1]
            ownership = re.search(r"\s+(?:of|from|in)\s+$", prefix, re.I)
            if ownership:
                phrase = prefix[:ownership.start()]
                matches = [m for m in ITEM.finditer(phrase) if m.end() == len(phrase)]
                if matches:
                    point = matches[-1]
                    a = bracket.start() - len(prefix) + point.start()
                    yield ("pinpoint", body, point[0], *bracket.span(), a, a + len(point[0]), "")
                else:
                    for match in citations.RESULTS.finditer(phrase):
                        if match.end() == len(phrase):
                            a = bracket.start() - len(prefix) + match.start()
                            values, problem = citations.parsed_results(match, 2048)
                            for value in values:
                                yield ("pinpoint", body, value, *bracket.span(), a, a + len(match[0]), "")
                            if problem:
                                yield ("unsupported", body, match[0], *bracket.span(), a, a + len(match[0]), problem)
    for match in citations.AUTHOR_DATE.finditer(text):
        if not any(a.start() <= match.start() < a.end() for a in matches):
            yield ("key", match[0], "", *match.span(), *match.span(), "")


def numbers(value):
    if not value:
        return []
    parts = list(map(int, re.findall(r"\d+", value)))
    if len(parts) == 2 and "and" not in value.lower():
        if parts[1] < parts[0] or parts[1] - parts[0] > 2048:
            raise ValueError("Invalid range " + value)
        return list(range(parts[0], parts[1] + 1))
    return parts


def check(locator, text):
    """Return the exact line supporting a locator, or a specific mismatch."""
    item = ITEM.fullmatch(locator)
    if not item:
        return "", "Unparsed locator: " + locator
    markers = list(PAGE_MARK.finditer(text))
    offsets = [m.start() for m in markers]
    pages = [int(m[1]) for m in markers]
    try:
        requested = numbers(item["pages"] or item["only"])
        steps = numbers(item["steps"])
    except ValueError as exc:
        return "", str(exc)
    for page in requested:
        if page not in pages:
            return "", f"Page {page} absent from frozen text"
    if item["only"]:
        return markers[pages.index(requested[0])][0], ""
    kind = (item["kind"] or "").title()
    if item["section"] or kind == "Section":
        patterns = [(item["section"] or item["ids"]).upper() + "."]
    elif item["appendix"]:
        appendix = item["appendix"].upper()
        patterns = [appendix + "." if "." in appendix else "Appendix " + appendix + "."]
    else:
        patterns = [f"{kind} {i.upper()}".strip() for i in re.split(r" and ", item["ids"] or item["bare"], flags=re.I)]
    for label in patterns:
        heading = re.search("^" + re.escape(label) + (r"(?=[ \t]+\S)" if label.endswith(".") else r"(?= \(|\.\s)"),
                            text, re.M)
        if not heading or not markers or heading.start() < offsets[0]:
            return "", f"{label} heading absent from frozen text"
        boundary = (re.compile(r"^Appendix [A-Z]\. ", re.M)
                    if item["appendix"] and "." not in item["appendix"] else HEADING)
        following = boundary.search(text, heading.end())
        if following and item["proof"] and re.match(
                rf"{ID}\. Proof of {re.escape(label)}\.", text[following.start():]):
            following = boundary.search(text, following.end())
        stop = following.start() if following else len(text)
        start = heading.start()
        targets = []
        if item["proof"] or steps:
            targets.append(("proof", r"^Proof\."))
        if item["part"]:
            targets.append(("part " + item["part"], r"^\(" + re.escape(item["part"]) + r"\)"))
        targets.extend((f"Step {step}", rf"^Step {step}(?=:|\.)") for step in steps)
        positions = []
        for name, pattern in targets:
            found = re.compile(pattern, re.M).search(text, start, stop)
            if not found:
                return "", f"{name} absent under {label}"
            start = found.start()
            if name != "proof" or not steps:
                positions.append((start, name))
        for start, name in positions or [(start, label)]:
            page = pages[bisect_right(offsets, start)-1]
            last = page
            if item["appendix"]:
                # A page marker immediately before the next heading belongs to
                # that next appendix, even with blank lines around the marker.
                end = re.search(r"(?:^=== PDF page \d+ ===\s*)?\Z", text[:stop].rstrip(), re.M)
                last = pages[bisect_right(offsets, end.start() - 1) - 1]
            if requested and not any(page <= p <= last for p in requested):
                location = f"p. {page}" if last == page else f"pp. {page}–{last}"
                return "", f"{locator} does not match. Found {name.rstrip('.')} on {location}."
        quote = text[start:].partition("\n")[0]
        if item["appendix"] and requested and page != requested[0]:
            quote = markers[pages.index(requested[0])][0]
    return quote, ""
