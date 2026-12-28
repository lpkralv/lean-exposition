"""Parse author–year citations and bind printed editions without fetching sources."""

from collections import defaultdict
from dataclasses import dataclass
import re
from urllib.parse import unquote, urlsplit

import review_citations as citations
import review_locators as locators
from run_pipeline import BIB_LABEL, BIB_TITLE, whitespace_mask

LINK = re.compile(r"\[([^]\n]+)\]\((https?://[^\s)]+)\)", re.I)
YEAR = r"[12]\d{3}[a-z]?"
DESCRIPTOR = re.compile(rf"(?:(?P<venue>[A-Z][A-Z0-9-]*)\s+)?(?P<year>{YEAR})(?:\s+(?P<preprint>preprint))?")
ARXIV = re.compile(r"(?:arXiv[:, ]+report\s+|arXiv:\s*)((?:[a-z.-]+/\d{7}|\d{4}\.\d{4,5})(?:v\d+)?)", re.I)
DOI = re.compile(r"10\.\d{4,9}/\S+", re.I)
AUTHOR = re.compile(r"[^\W\d_][\w'’.-]*(?:[ ,]+[^\W\d_][\w'’.-]*)*")
POINT = re.compile(
    rf"§{{1,2}}\s*{locators.ID}(?:\s*[-–]\s*{locators.ID})?|\b(?:introduction|abstract)\b"
    rf"|Equations?\s+\({locators.ID}\)|(?:{locators.KINDS})s?\s+{locators.ID}(?:\s*[-–]\s*{locators.ID})?", re.I)
ECCC = re.compile(r"^https?://eccc\.[^/]+/report/(\d{4})/\d+(?:/|$)", re.I)
VENUES = {
    "journal of the acm": "JACM", "journal of computer and system sciences": "JCSS",
    "theoretical computer science": "TCS", "symposium on theory of computing": "STOC",
}


def normalized(text):
    return " ".join(re.findall(r"[^\W_]+", text.casefold()))


def author_name(text):
    return re.sub(r"\b(?:and)\b\s*", "", normalized(text)).strip()


def edition_identity(url):
    parts = urlsplit(url.partition("#")[0])
    if parts.hostname == "arxiv.org":
        match = re.fullmatch(r"/(?:abs|pdf|html)/(.+?)(?:\.pdf)?", parts.path)
        if match:
            return "arxiv:" + match[1]
    if doi := DOI.search(unquote(parts.path)):
        return "doi:" + doi[0].casefold().rstrip("/")
    return url.partition("#")[0]


@dataclass(frozen=True)
class Entry:
    start: int
    stop: int
    key: str
    text: str
    names: tuple
    surnames: tuple
    title: str
    metadata: str

    def matches(self, author, descriptor):
        if author not in self.names:
            return False
        if not descriptor:
            return True
        year, venue = descriptor["year"], descriptor["venue"]
        if not re.search(rf"\b{re.escape(year)}\b", self.metadata):
            return False
        return not venue or bool(re.search(rf"\b{re.escape(venue)}\b", self.metadata, re.I)) or any(
            venue == key and phrase in self.metadata.casefold() for phrase, key in VENUES.items())

    def urls(self):
        found = citations.manuscript_locators(self.text)
        if not found and (arxiv := ARXIV.search(self.metadata)):
            found = {"https://arxiv.org/abs/" + arxiv[1]}
        return found


def reference_entries(external, entries):
    for start, stop, key in entries:
        text = external[start:stop]
        content = re.sub(r"^\s*[-+*]\s+", "", text)
        if label := BIB_LABEL.match(content):
            content = content[label.end():].lstrip(": ")
        if not (title := BIB_TITLE.search(content)):
            continue
        authors = content[:title.start()].strip(" .,")
        surnames = tuple(normalized(name.strip(" .").split()[-1])
                         for name in re.split(r",\s*(?:and\s+)?|\s+(?:and|&)\s+", authors) if name.strip(" ."))
        if not surnames:
            continue
        names = {author_name(authors), " ".join(surnames)}
        if len(surnames) >= 3:
            names.add(surnames[0] + " et al")
        # Surnames such as de Colnet include a particle.
        names.add(" ".join(normalized(name[0]) for part in re.split(
            r",\s*(?:and\s+)?|\s+(?:and|&)\s+", authors)
            if (name := re.search(r"(?:(?:de|van|von|da|del)\s+)*[^\s.]+[.]?$", part.strip(), re.I))))
        yield Entry(start, stop, key, text, tuple(sorted(names)), surnames,
                    normalized(next(part for part in title.groups() if part is not None)), content[title.end():])


def point_list(text, offset):
    pos = 0
    while pos < len(text):
        sep = locators.SEP.match(text, pos)
        pos = sep.end() if sep else pos
        if pos == len(text):
            return
        point = max(filter(None, (locators.ITEM.match(text, pos), POINT.match(text, pos))),
                    key=lambda item: item.end(), default=None)
        if point and (point.end() == len(text) or locators.SEP.match(text, point.end())):
            yield point[0], offset + pos, offset + point.end(), ""
            pos = point.end()
        else:
            end = text.find(",", pos)
            end = len(text) if end < 0 else end
            yield text[pos:end], offset + pos, offset + end, "Unparsed citation locator: " + text[pos:end]
            pos = end


def caption(text):
    """Return authors and the first edition field, allowing commas within author lists."""
    for comma in re.finditer(r",\s*", text):
        rest = text[comma.end():]
        if descriptor := DESCRIPTOR.match(rest):
            if descriptor.end() == len(rest) or rest[descriptor.end()] in ",;":
                return text[:comma.start()], comma.end(), descriptor
    return None


def matches_metadata(entry, text):
    """Require the title and byline names in the retained opening material."""
    opening = normalized(re.sub(r"-\s*\n\s*", "", text[:8000]))
    if not entry.title or entry.title not in opening:
        return False
    title_at = opening.index(entry.title)
    around_title = opening[max(0, title_at - 700):title_at + len(entry.title) + 1000]
    years = re.findall(YEAR, entry.metadata)
    return (all(re.search(rf"\b{re.escape(name)}\b", around_title) for name in entry.surnames)
            and bool(years) and bool(re.search(rf"\b{re.escape(years[-1])}\b", opening)))


def manuscript_requirements(external, masked, entries, archived_urls=(), archived_text=None):
    """Return author–year rows and a same-length mask for the bracket-key parser."""
    refs = list(reference_entries(external, entries))
    archived_text = archived_text or {}
    prose = list(masked)
    for a, b, _ in entries:
        prose[a:b] = whitespace_mask(masked[a:b])
    prose = "".join(prose)
    parsed = []
    occupied = []
    for link in LINK.finditer(prose):
        if parsed_caption := caption(link[1]):
            authors, offset, descriptor = parsed_caption
            if AUTHOR.fullmatch(authors):
                parsed.append((link.span(), link[1], link.start(1), authors, offset, descriptor, link[2]))
                occupied.append(link.span())
    aliases = {name for entry in refs for name in entry.names}
    # Match a narrative author phrase case-insensitively, including comma-separated names.
    narratives = sorted({r"(?:[ ,.’'-]+(?:and\s+)?|\s*&\s*)".join(map(re.escape, name.split())) for name in aliases},
                        key=lambda pattern: (-len(pattern), pattern))
    if narratives:
        pattern = rf"(?<![\w\[])({'|'.join(narratives)})\.?\s*\(({YEAR})([,;][^()\n]*)?\)"
        for match in re.finditer(pattern, prose, re.I):
            if any(a <= match.start() < b for a, b in occupied):
                continue
            parsed.append((match.span(), match[2] + (match[3] or ""), match.start(2), match[1], 0,
                           DESCRIPTOR.match(match[2]), ""))
            occupied.append(match.span())
    # A linked caption can omit the year when the exact author list and the edition URL
    # recur in a dated citation. A bare locator is never an edition descriptor.
    dated = {(author_name(authors), edition_identity(url)): desc[0]
             for _, _, _, authors, _, desc, url in parsed if url}
    for link in LINK.finditer(prose):
        if link.span() in occupied:
            continue
        for comma in re.finditer(r",\s*", link[1]):
            authors = link[1][:comma.start()]
            if descriptor := dated.get((author_name(authors), edition_identity(link[2]))):
                parsed.append((link.span(), link[1], link.start(1), authors, comma.end(),
                               DESCRIPTOR.fullmatch(descriptor), link[2]))
                occupied.append(link.span())
                break
    if not parsed:
        return None

    links = defaultdict(set)
    for _, _, _, authors, _, desc, url in parsed:
        # Repository reports are alternate editions, even when the References
        # contain the corresponding journal article.
        if url and desc["venue"] != "ECCC" and not (desc["venue"] and ECCC.match(url)):
            matching = [entry for entry in refs if entry.matches(author_name(authors), desc)]
            if len(matching) == 1:
                links[matching[0]].add(url.partition("#")[0])

    archived = defaultdict(set)
    for url in archived_urls:
        archived[edition_identity(url)].add(url)

    def resolved(url):
        alternatives = archived[edition_identity(url)]
        return next(iter(alternatives)) if len(alternatives) == 1 else url
    editions = {}
    for entry in refs:
        printed = entry.urls()
        candidates = printed or links[entry]
        if not candidates:
            candidates = {url for url, text in archived_text.items() if matches_metadata(entry, text)}
        editions[entry] = sorted({resolved(url) for url in candidates})

    def choices(entry):
        return editions[entry]

    rows = {}
    def add(kind, key, locator, a, b, c, d, reason, urls, bindings):
        requirement = kind, key, locator, a, b, c, d, reason
        rows[requirement] = (urls, bindings)

    for (a, b), body, base, authors, offset, descriptor, url in parsed:
        # Semicolons can introduce a second edition of the same work, or separate
        # pinpoints of the current edition.
        edition = descriptor
        segments = [(offset, len(body), edition)]
        for sep in re.finditer(r";\s*", body[offset:]):
            start = offset + sep.end()
            if extra := DESCRIPTOR.match(body, start):
                if extra.end() == len(body) or body[extra.end()] in ",;":
                    prev, _, desc = segments[-1]
                    segments[-1] = (prev, offset + sep.start(), desc)
                    segments.append((start, len(body), extra))
        for i, (start, stop, desc) in enumerate(segments):
            key = f"{authors}, {desc[0]}"
            matches = [entry for entry in refs if entry.matches(author_name(authors), desc)]
            bindings = [entry.text for entry in matches]
            urls = [url] if i == 0 and url else sorted({u for entry in matches for u in choices(entry)})
            reason = ""
            if len(matches) > 1 and url and i == 0:
                exact = [entry for entry in matches if any(edition_identity(url) == edition_identity(u)
                                                           for u in choices(entry))]
                if len(exact) == 1:
                    matches, bindings = exact, [exact[0].text]
            if len(matches) > 1 or len(urls) > 1:
                reason = f"Ambiguous source edition for {key}; identify the intended reference and edition URL"
            elif not urls:
                reason = f"No source URL or DOI for {key}; identify the cited edition and supply its source"
            elif matches and matches[0].urls() and not any(
                    edition_identity(urls[0]) == edition_identity(u) for u in matches[0].urls()):
                reason = f"Link for {key} differs from the edition identified in References"
            elif i == 0 and ECCC.match(url) and desc["venue"] and desc["venue"] != "ECCC":
                reason = (f"{key} names a proceedings or journal edition but links to an ECCC report. "
                          "Identify the linked preprint explicitly or cite the named edition")
            elif not matches and not (desc["venue"] == "ECCC" and ECCC.match(url) and i == 0
                                      and any(entry.matches(author_name(authors), None) for entry in refs)):
                reason = f"No matching References entry for {key}; reconcile the author, year or venue"
            left, right = (a, b) if i == 0 else (base + start, base + stop)
            add("author-year", key, "", left, right, left, right, reason, urls, bindings)
            tail = start + len(desc[0]) if body.startswith(desc[0], start) else start
            for point, c, d, problem in point_list(body[tail:stop], base + tail):
                add("author-pinpoint", key, point, left, right, c, d, problem or reason, urls, bindings)
    for entry in refs:
        if entry.key:
            continue
        urls = choices(entry)
        key = entry.text.partition("*")[0].strip(" -.") or entry.title
        reason = "" if len(urls) == 1 else (
            f"Multiple editions match this References entry for {key}; identify its edition URL"
            if urls else f"No URL, DOI or matching citation link identifies the References edition for {key}")
        add("bibliography", key, "", entry.start, entry.stop, entry.start, entry.stop, reason, urls, [entry.text])
    remainder = list(masked)
    for a, b in occupied:
        remainder[a:b] = whitespace_mask(masked[a:b])
    return rows, "".join(remainder)
