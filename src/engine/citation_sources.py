"""A run-local bibliography and the immutable copies used to check it."""
from collections import defaultdict
from datetime import datetime, timezone
from functools import lru_cache
from html.parser import HTMLParser
import fcntl
import time
import json
from mimetypes import guess_type
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unicodedata
from urllib.parse import quote, urlencode, urljoin, urlsplit

import review_author_year as author_year
from review_history import contained, encoded, publish, sha
from run_pipeline import (BIB_LABEL, BIB_TITLE, PipelineError, bibliography_entry_spans,
                          check_citation_host, citation_host)

POLICY = 1
SUCCESSOR = ".repinned"
ARXIV_ID = r"(?:[a-z.-]+/\d{7}|\d{4}\.\d{4,5})(?:v\d+)?"
STAMP = re.compile(rf"arXiv:\s*({ARXIV_ID})\s*(?:\[[^\]]+\])?\s*([^\n]{{0,45}})", re.I)
REVISION = re.compile(r"v\d+$")
OUTSIDE = "outside the pinned referent"
UNAVAILABLE = "not checked against a copy"


def folded(text):
    text = unicodedata.normalize("NFKD", text.translate(str.maketrans("łŁ", "lL")))
    return author_year.normalized("".join(c for c in text if not unicodedata.combining(c)))


def arxiv_id(value):
    identity = author_year.edition_identity(value)
    return identity[6:] if identity.startswith("arxiv:") else ""


def bibliography(source):
    spans = []
    for start, _, stop in bibliography_entry_spans(source):
        stop = start + len(source[start:stop].rstrip())
        label = BIB_LABEL.match(source[start:stop])
        spans.append((start, stop, (label[1] or label[2]) if label else ""))
    for start, stop, label in spans:
        entry = next(author_year.reference_entries(source, [(start, stop, label)]), None)
        title = folded(entry.title) if entry else folded(source[start:stop])
        key = re.sub(r"[^\w.-]+", "-", label).strip(".-") if label else ""
        yield key or "ref-" + sha(title.encode())[:16], start, stop, entry


class CopyMetadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields = defaultdict(list)

    def handle_starttag(self, tag, attributes):
        values = dict(attributes)
        if tag == "meta" and values.get("name") and values.get("content"):
            self.fields[values["name"].casefold()].append(values["content"])
        if tag == "link" and values.get("type") == "application/pdf" and values.get("href"):
            self.fields["citation_pdf_url"].append(values["href"])


def header(entry, source, url, data=b""):
    """Read matching words from the opening of the retained copy."""
    identifier = arxiv_id(url)
    opening = unicodedata.normalize("NFC", re.sub(r"-\s*\n\s*", "", source[:6500]))
    if data and not data.startswith(b"%PDF-"):
        # Landing pages with only an abstract do not supply the paper.
        parsed = urlsplit(url)
        full_text = ("/html/" in parsed.path or re.search(r"\b(?:theorem|bibliography|references)\b", source[2000:], re.I)
                     and len(source) > 8000 and "/entities/document/" not in parsed.path
                     and "link.springer.com" != parsed.hostname)
        if not full_text:
            return None
        metadata = CopyMetadata()
        metadata.feed(data.decode(errors="replace"))
        fields = metadata.fields
        titles = fields["citation_title"] or fields["dc.title"]
        names = fields["citation_author"] or fields["dc.creator.personalname"]
        dates = fields["citation_date"] or fields["dc.date.issued"]
        if titles and names and dates and folded(titles[0]) == folded(entry.title):
            opening = titles[0] + "\n" + " and ".join(
                " ".join(reversed(name.split(", ", 1))) for name in names
            ) + "\n" + dates[0] + "\n" + opening
            if not identifier:
                year = re.search(r"\b(?:18|19|20)\d\d\b", dates[0])
                return dict(url=url, version="linked copy", title=titles[0],
                            authors=[" ".join(reversed(name.split(", ", 1))) for name in names],
                            year=int(year[0]) if year else None)
    # Keep the date window and names tied to the title occurrence in this copy.
    tokens = list(re.finditer(r"[^\W_]+", opening))
    words = " " + " ".join(folded(m[0]) or m[0] for m in tokens) + " "
    title = folded(entry.title)
    starts = [m.start() for m in re.finditer(re.escape(" " + title + " "), words)]
    if not starts:
        # Abbreviations in a title's first words can differ from the citation.
        # The unique remaining title and matching byline must both be present.
        suffix = " ".join(title.split()[-6:])
        tail = list(re.finditer(r" " + re.escape(suffix) + r" ", words))
        if len(title.split()) <= 6 or len(tail) != 1:
            return None
        j = words[:tail[0].start()].count(" ") + len(suffix.split()) - 1
        i = j
        while i > 0 and "\n" not in opening[tokens[i-1].end():tokens[i].start()]:
            i -= 1
    else:
        # arXiv HTML repeats the title in chrome. The article's title lies
        # immediately before its byline, not in the browser title.
        start = starts[-1] if identifier and "/html/" in url else starts[0]
        i = words[:start].count(" ")
        j = i + len(title.split()) - 1
    if j >= len(tokens):
        return None
    title_end = tokens[j].end()
    title_text = " ".join(opening[tokens[i].start():title_end].split())
    title_text = re.sub(r"[=]\u0338|\u0338\s*=", "≠", title_text)
    remainder = opening[title_end:title_end+2200]
    # Where a long boilerplate cover precedes the article, its date can still
    # identify the copy. Prefer an explicit arXiv version stamp.
    stamp = next((m for m in STAMP.finditer(opening)
                  if not identifier or REVISION.sub("", identifier) == REVISION.sub("", m[1])), None)
    if identifier and stamp and REVISION.search(stamp[1]):
        identifier = stamp[1]
    if identifier and not REVISION.search(identifier):
        return None
    title_markup = BIB_TITLE.search(entry.text)
    prefix = entry.text[:title_markup.start()]
    prefix = re.sub(r"^\s*[-+*]\s+", "", prefix)
    if label := BIB_LABEL.match(prefix):
        prefix = prefix[label.end():]
    authors = []
    for name in re.split(r",\s*(?:and\s+)?|\s+(?:and|&)\s+", prefix.strip(" .,\n")):
        if not name:
            continue
        # The printed initials and spelling may differ from the bibliography.
        parts = re.findall(r"[^\W_]+", name)
        if not parts:
            continue
        candidates = list(re.finditer(r"[^\W_]+\.?", remainder))
        hits = [k for k, m in enumerate(candidates) if folded(m[0]) == folded(parts[-1])]
        if not hits:
            return None
        k = hits[0]
        first = k
        for word in reversed(parts[:-1]):
            if first and folded(candidates[first-1][0]).startswith(folded(word)):
                first -= 1
            else:
                break
        if "(" in name:
            if first != k - len(parts) + 1:
                return None
            authors.append(name.strip())
        else:
            authors.append(" ".join(m[0] for m in candidates[first:k+1]).rstrip("."))
    year_pattern = r"\b(?:18|19|20)\d\d\b"
    years = re.findall(year_pattern, stamp[2] if stamp else "")
    if not years:
        front = opening[max(0, tokens[i].start()-350):title_end]
        byline = re.split(r"\b(?:abstract|introduction|contents|keywords)\b", remainder[:450],
                          maxsplit=1, flags=re.I)[0]
        date_lines = [line for line in (front + byline).splitlines() if re.search(
            r"\b(?:volume|vol\.|copyright|printed|published|proceedings|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*)\b"
            r"|©|\(\d{4}\)", line, re.I)]
        years = re.findall(year_pattern, "\n".join(date_lines))
        bibliography_years = re.findall(year_pattern, entry.metadata)
        years = [year for year in bibliography_years if year in years] or years
    if not years:
        imprint = re.search(r"(?im)^.*(?:©|copyright|published|proceedings) [^\n]{0,110}\b((?:19|20)\d{2})\b", opening)
        if imprint:
            years = [imprint[1]]
    if identifier:
        version = "arXiv:" + identifier
        url = "https://arxiv.org/" + ("html/" if "/html/" in url else "pdf/") + identifier
    else:
        version = "ECCC " + urlsplit(url).path.split("/download")[0].removeprefix("/report/") if author_year.ECCC.match(url) else "linked copy"
    return dict(url=url, version=version, title=title_text, authors=authors, year=int(years[-1]) if years else None)


def archived_editions(run):
    from citation_inventory import read_object

    for path in sorted((run / "citation-cache/editions").glob("*")):
        receipt = json.loads(read_object(run, "editions", path.name))
        edition = receipt["edition"]
        # A frozen project paper has its own provenance and may lack a fetch date.
        yield (edition["url"], receipt["retrieved_at"], edition["media"],
               read_object(run, "bytes", edition["original"]),
               read_object(run, "bytes", edition["text"]).decode(),
               tuple(dict.fromkeys([receipt["requested"], *receipt["hops"], edition["url"]])))


def polite_fetch(url, disallowed=()):
    """Keep source discovery serial across local runs. Check each redirect before retrieval."""
    from review_citations import fetch_hop

    cache = Path.home() / ".cache" / "lean-exposition"
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / "source-fetch.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for _ in range(6):
            host = citation_host(url)
            if not host:
                break
            check_citation_host("source pack", host, disallowed)
            lock.seek(0)
            last = float(lock.read() or 0)
            time.sleep(max(0, min(5, 5 - (time.time() - last))))
            try:
                result = fetch_hop(url, raw=True)
            finally:
                lock.seek(0)
                lock.truncate()
                lock.write(str(time.time()))
                lock.flush()
            if not result:
                break
            if not isinstance(result, str):
                return result
            url = result
    return 0, url, {}, b""


def extract_copy(data, media):
    if data.startswith(b"%PDF-"):
        result = subprocess.run(["pdftotext", "-enc", "UTF-8", "-", "-"], input=data,
                                capture_output=True, timeout=60)
        if not result.returncode and result.stdout.strip():
            return "application/pdf", "\n".join(f"=== PDF page {i} ===\n{page}"
                for i, page in enumerate(result.stdout.decode().removesuffix("\f").split("\f"), 1))
    elif media.startswith("text/html"):
        from review_citations import SourceHTML
        parser = SourceHTML()
        parser.feed(data.decode("utf-8", errors="replace"))
        parser.close()
        return media, " ".join(parser.parts)
    return media, ""


def pdf_links(url, data):
    metadata = CopyMetadata()
    metadata.feed(data.decode(errors="replace"))
    return sorted({urljoin(url, link) for link in metadata.fields["citation_pdf_url"] +
                   metadata.fields["dc.identifier"] if urlsplit(link).path.lower().endswith(".pdf")})


def discover_doi(entry, request):
    params = urlencode({"query.bibliographic": entry.title, "rows": 5,
                        "select": "DOI,title,author"})
    _, _, _, data = request("https://api.crossref.org/works?" + params)
    if not data:
        return []
    try:
        items = json.loads(data)["message"]["items"]
    except (KeyError, ValueError):
        return []
    return sorted({"https://doi.org/" + item["DOI"] for item in items
                   if any(folded(title) == folded(entry.title) for title in item.get("title", []))
                   and set(map(folded, entry.surnames)) <=
                   {folded(person.get("family", "")) for person in item.get("author", [])}})


def doi_arxiv(url, request):
    identity = author_year.edition_identity(url)
    if not identity.startswith("doi:"):
        return []
    if match := re.fullmatch(r"doi:10\.48550/arxiv\.(" + ARXIV_ID + ")", identity, re.I):
        return ["https://arxiv.org/pdf/" + match[1]]
    _, _, _, data = request("https://api.crossref.org/works/" + quote(identity[4:], safe="/"))
    if not data:
        return []
    try:
        record = json.loads(data)["message"]
    except (KeyError, ValueError):
        return []
    links = [item.get("URL", "") for item in record.get("link", [])]
    for relation in record.get("relation", {}).values():
        for item in relation:
            ident = item.get("id", "")
            if match := re.fullmatch(r"10\.48550/arxiv\.(" + ARXIV_ID + ")", ident, re.I):
                links.append("https://arxiv.org/pdf/" + match[1])
            elif arxiv_id(ident):
                links.append(ident)
    return sorted(set(link for link in links if arxiv_id(link)))


def source_request(fetch, disallowed):
    @lru_cache(maxsize=None)
    def request(url):
        host = citation_host(url)
        if not host:
            raise PipelineError(f"Invalid source URL: {url}")
        check_citation_host("source pack", host, disallowed)
        status, final, headers, data = (fetch(url, disallowed) if fetch is polite_fetch else fetch(url))
        if status == 200:
            check_citation_host("source pack", citation_host(final), disallowed)
        return status, final, headers, data

    return request


def fetched_record(record, selected, candidates):
    _, _, _, digest, meta, when, media, data, text, aliases = selected
    record.update(meta, status="fetched", sha256=digest, text_sha256=sha(text.encode()), media=media,
                  fetch_date=when, aliases=sorted(set(aliases) | {meta["url"]}), leads=sorted(set(candidates)))
    return data, text.encode()


def build(run, manuscript, *, offline=False, fetch=polite_fetch, leads=None, disallowed=(), activate=True):
    """Stage exact bytes once. A network failure leaves the pack unsealed."""
    root = run / "sources"
    manifest = root / "policy.json"
    if manifest.exists():
        return load(run)
    source = manuscript.read_text()
    cache = list(archived_editions(run))
    leads = leads or {}
    records = {}

    request = source_request(fetch, disallowed)
    for key, start, stop, entry in bibliography(source):
        if key in records:
            raise PipelineError(f"Duplicate bibliography key for the source pack: {key}")
        saved = root / key / "source.json"
        if saved.is_file():
            record = json.loads(contained(run, saved).read_bytes())
            if record["entry"] != source[start:stop]:
                raise PipelineError("Saved source copy belongs to a different bibliography entry")
            if record["status"] == "fetched":
                from citation_inventory import frozen
                frozen(run, root / key / "copy", record["sha256"])
                frozen(run, root / key / "copy.txt", record["text_sha256"])
            if record["status"] == "pending":
                # An interrupted legacy build may have left an unsealed pending row.
                record.update(status="unfetched", reason="Legacy staging supplied no accepted source copy")
                publish(run, saved, encoded(record))
            records[key] = record
            continue
        printed = sorted(entry.urls(), key=lambda url: (not bool(arxiv_id(url)), url)) if entry else []
        if entry and (match := author_year.ARXIV.search(entry.metadata)):
            printed = list(dict.fromkeys(["https://arxiv.org/pdf/" + match[1], *printed]))
        discovered = list(leads.get(key, []))
        candidates = [*printed, *discovered]
        matches = []
        if entry:
            for final, when, media, data, text, aliases in cache:
                if any(citation_host(link) in disallowed for link in aliases):
                    continue
                if not data.startswith(b"%PDF-") and folded(entry.title) in folded(text[:5000]):
                    discovered.extend(pdf_links(final, data))
                if meta := header(entry, text, final, data):
                    priority = next((i for i, u in enumerate(candidates) if any(
                        author_year.edition_identity(u) in {author_year.edition_identity(a), author_year.edition_identity(meta["url"])}
                        for a in aliases)), len(candidates))
                    matches.append((priority, not bool(arxiv_id(meta["url"])), meta["url"], sha(data),
                                    meta, when, media, data, text, aliases))
        selected = min(matches, key=lambda item: item[:4], default=None)
        reason = "No accepted cached copy" if offline else "No lead supplied a matching source copy"
        if entry and not offline and (selected is None or selected[0] >= len(printed)):
            explicit = [u for u in printed if urlsplit(u).hostname not in {"doi.org", "dx.doi.org"}]
            if selected is not None:
                explicit = explicit[:selected[0]]
            dois = [u for u in printed if urlsplit(u).hostname in {"doi.org", "dx.doi.org"}]
            for phase in (0, 1, 2):
                if phase == 0:
                    urls = explicit
                elif phase == 1:
                    known_dois = dois or (discover_doi(entry, request) if selected is None and not explicit and not discovered else [])
                    urls = [link for doi in known_dois for link in doi_arxiv(doi, request)]
                else:
                    urls = discovered if selected is None else []
                for url in dict.fromkeys(urls):
                    ident = arxiv_id(url)
                    if ident and "/pdf/" not in url and "/html/" not in url:
                        url = "https://arxiv.org/pdf/" + ident
                    status, final, headers, data = request(url)
                    if status != 200:
                        continue
                    attempts = [(url, final, headers, data)]
                    if not data.startswith(b"%PDF-"):
                        for link in pdf_links(final, data):
                            code, target, kind, body = request(link)
                            if code == 200:
                                attempts.append((link, target, kind, body))
                    for requested, final, headers, data in attempts:
                        media, text = extract_copy(data, headers.get("Content-Type", ""))
                        if meta := header(entry, text, final, data):
                            when = datetime.now(timezone.utc).isoformat()
                            selected = (0, False, meta["url"], sha(data), meta, when, media, data, text,
                                        (requested, final))
                            break
                        if data.startswith(b"%PDF-") and not text:
                            reason = "PDF has no text layer"
                    else:
                        continue
                    break
                else:
                    continue
                break
        record = dict(key=key, entry=source[start:stop], status="unfetched",
                      aliases=sorted(set(candidates)))
        if selected:
            data, text = fetched_record(record, selected, candidates)
            publish(run, root / key / "copy", data, immutable=True)
            publish(run, root / key / "copy.txt", text, immutable=True)
        else:
            record["reason"] = reason
        publish(run, root / key / "source.json", encoded(record), immutable=True)
        records[key] = record
    cuts = {key: records[key]["entry"] for key in cut_candidates(source, records)}
    publish(run, root / "cut-candidates.json", encoded(cuts), immutable=True)
    if activate:
        policy = dict(policy=POLICY, manuscript_sha256=sha(source.encode()), cuts_sha256=sha(encoded(cuts)),
                      records={key: sha(encoded(record)) for key, record in records.items()})
        publish(run, manifest, encoded(policy), immutable=True)
    return records


def pack_root(run, digest=None):
    root = run / "sources"
    original = root / "policy.json"
    if digest is not None and original.is_file() and sha(contained(run, original).read_bytes()) == digest:
        return root
    successor = root / SUCCESSOR / "policy.json"
    if successor.is_file():
        data = contained(run, successor).read_bytes()
        if digest is not None and sha(data) != digest:
            raise PipelineError("Changed frozen citation source policy")
        from citation_inventory import frozen
        frozen(run, original, json.loads(data)["previous_policy_sha256"])
        return successor.parent
    if digest is not None:
        raise PipelineError("Changed frozen citation source policy")
    return root


def load(run, digest=None):
    root = pack_root(run, digest)
    manifest = root / "policy.json"
    if not manifest.is_file():
        return {}
    policy = json.loads(contained(run, manifest).read_bytes())
    if policy["policy"] != POLICY:
        raise PipelineError("Unknown pinned citation policy")
    records = {}
    from citation_inventory import frozen
    frozen(run, root / "cut-candidates.json", policy["cuts_sha256"])
    for key, digest in policy["records"].items():
        if not re.fullmatch(r"[\w.-]+", key) or key in {".", ".."}:
            raise PipelineError("Invalid source pack key")
        folder = root / key
        record = json.loads(frozen(run, folder / "source.json", digest))
        if record["status"] == "fetched":
            frozen(run, folder / "copy", record["sha256"])
            frozen(run, folder / "copy.txt", record["text_sha256"])
        records[key] = record
    return records


def repin_record(record, entry, leads, request, cache, paper, disallowed):
    attempts = []
    for lead in dict.fromkeys(leads):
        local = Path(lead)
        if local.is_absolute():
            try:
                data = local.read_bytes()
            except OSError:
                attempts.append(dict(lead=lead, reason="Local file could not be read"))
                continue
            final = local.as_uri()
            if paper and sha(data) == paper["pdf_sha256"]:
                final = paper["url"]
                check_citation_host("source pack", citation_host(final), disallowed)
            copies = [(final, None, guess_type(local.name)[0] or "", data, None)]
        else:
            identifier = arxiv_id(lead)
            url = "https://arxiv.org/pdf/" + identifier if identifier and "/abs/" in lead else lead
            status, final, headers, data = request(url)
            copies = []
            if status == 200:
                copies.append((final, None, headers.get("Content-Type", ""), data, None))
                if not data.startswith(b"%PDF-"):
                    for link in pdf_links(final, data):
                        code, target, kind, body = request(link)
                        if code == 200:
                            copies.append((target, None, kind.get("Content-Type", ""), body, None))
            for final, when, media, data, text, aliases in cache:
                if lead in aliases:
                    for link in aliases:
                        if host := citation_host(link):
                            check_citation_host("source pack", host, disallowed)
                    copies.append((final, when, media, data, text))

        reason = "No copy could be retrieved"
        for final, when, media, data, text in copies:
            if text is None:
                try:
                    media, text = extract_copy(data, media)
                except subprocess.TimeoutExpired:
                    reason = "Text extraction timed out"
                    continue
            if data.startswith(b"%PDF-") and not re.sub(r"(?m)^=== PDF page \d+ ===$", "", text).strip():
                reason = "PDF has no text layer"
                continue
            if not entry or not (meta := header(entry, text, final, data)):
                reason = "Copy did not pass the title, byline and edition check"
                continue
            if when is None and not local.is_absolute():
                when = datetime.now(timezone.utc).isoformat()
            aliases = [final]
            if not local.is_absolute():
                aliases.append(lead)
            selected = (0, False, meta["url"], sha(data), meta, when, media, data, text, aliases)
            attempts.append(dict(lead=lead, result="accepted", url=meta["url"]))
            return fetched_record(record, selected, [*record["aliases"], *leads]), attempts
        attempts.append(dict(lead=lead, reason=reason))
    record.update(status="unfetched", leads=leads, reason="; ".join(dict.fromkeys(
        row["reason"] for row in attempts)) or "No new source lead supplied")
    return (), attempts


def repin(run, manuscript, *, leads, fetch=polite_fetch, disallowed=()):
    """Publish a single successor to a sealed legacy pack, under the run lock."""
    root = pack_root(run)
    old_digest = policy_digest(run)
    if not old_digest:
        raise PipelineError("Re-pinning requires a sealed citation source pack")
    records = load(run, old_digest)
    pending = {key for key, record in records.items() if record["status"] == "pending"}
    if not pending:
        return records
    if not isinstance(leads, dict) or any(
        key not in records or not isinstance(values, list)
        or any(not isinstance(lead, str) or not (Path(lead).is_absolute() or citation_host(lead))
               for lead in values)
        for key, values in leads.items()
    ):
        raise PipelineError("Source leads must map source pack keys to HTTP(S) URLs or absolute file paths")

    source = manuscript.read_text()
    original = json.loads((root / "policy.json").read_bytes())
    if sha(source.encode()) != original["manuscript_sha256"]:
        raise PipelineError("Re-pinning requires the manuscript used to seal the citation source pack")
    entries = {key: entry for key, _, _, entry in bibliography(source)}
    from run_pipeline import read_record
    from review_paper import PDF, URL
    from citation_inventory import frozen
    review = run / "release-review"
    version = read_record(review / "current.json").get("version")
    round_dir = review / f"v{version}"
    hashes = read_record(round_dir / "round.json").get("hashes", {})
    paper = (dict(pdf_sha256=hashes[PDF], url=frozen(run, round_dir / "inputs" / URL, hashes[URL]).decode())
             if PDF in hashes and URL in hashes else None)
    request = source_request(fetch, disallowed)
    cache = list(archived_editions(run))
    changes = {}
    with TemporaryDirectory(dir=root) as temporary:
        stage = Path(temporary) / "pack"
        for key, row in records.items():
            folder = stage / key
            if key in pending:
                row["repinned"] = True
                copies, changes[key] = repin_record(row, entries[key], leads.get(key, []),
                                                   request, cache, paper, disallowed)
                publish(run, folder / "source.json", encoded(row), immutable=True)
                for name, data in zip(("copy", "copy.txt"), copies):
                    publish(run, folder / name, data, immutable=True)
            else:
                names = ("source.json", "copy", "copy.txt") if row["status"] == "fetched" else ("source.json",)
                for name in names:
                    publish(run, folder / name, (root / key / name).read_bytes(), immutable=True)
        cuts = encoded({key: records[key]["entry"] for key in cut_candidates(source, records)})
        publish(run, stage / "cut-candidates.json", cuts, immutable=True)
        policy = dict(original, previous_policy_sha256=old_digest, review_version=version,
                      repin_attempts=changes, cuts_sha256=sha(cuts),
                      records={key: sha((stage / key / "source.json").read_bytes()) for key in records})
        publish(run, stage / "policy.json", encoded(policy), immutable=True)
        stage.rename(contained(run, root / SUCCESSOR))
    return records


EDITION_FOOTNOTE = re.compile(
    r"^\[\^([\w.-]+)\]:[ \t]*(.*(?:edition|copy|version|pagination|unreachable).*)"
    r"(?:\n[ \t]+[^\n]+)*\n?", re.M | re.I)
EDITION_DISCLOSURE = re.compile(
    r"^(?:the (?:linked|cited) (?:text|copy|edition|preprint|\w+ report)|"
    r"(?:definition, theorem and page|page|section|theorem|locator|pinpoint) (?:numbers?|references?|locators?) .*refer)", re.I)
EDITION_ONLY = re.compile(
    r"\b(?:check|verify|confirm|supply|recheck|fetch|give|request|record)\b.{0,110}"
    r"\b(?:journal|print|published|proceedings) (?:edition|version|pagination)\b|"
    r"\b(?:venue metadata|publication metadata|volume and issue|print pagination)\b", re.I)
SEMANTIC = re.compile(r"\b(?:attribution|attributed claim|hypotheses|proof|argument|supports?|scope|mathematical|frozen lean)\b", re.I)


def remove_edition_footnotes(source):
    moved = {}

    def remove(match):
        name, text = match.groups()
        if not (EDITION_DISCLOSURE.match(text) or re.search(r"(?:^|-)edition$", name)):
            return match[0]
        # Some old disclosures also contain an independent attribution.
        # Preserve that text as body prose at the same citation.
        sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z])", text)
        keep = [s for s in sentences if not (EDITION_DISCLOSURE.match(s) or
                s.startswith("The published article is "))]
        if len(keep) == len(sentences):
            return match[0]
        moved[name] = " ".join(keep)
        return ""

    text = EDITION_FOOTNOTE.sub(remove, source)
    for name, prose in moved.items():
        pattern = re.compile(r" ?\[\^" + re.escape(name) + r"\]")
        if hit := pattern.search(text):
            # Move mixed prose to the end of its paragraph, outside links.
            end = text.find("\n\n", hit.end())
            end = len(text) if end < 0 else end
            if prose:
                text = text[:end].rstrip() + " " + prose + text[end:]
        text = pattern.sub("", text)
    return text


def record_entry(record):
    """Print the copy's metadata, keeping the manuscript's citation label."""
    original = record["entry"]
    prefix = re.match(r"\s*(?:[-+*]\s+)?", original)[0]
    if label := BIB_LABEL.match(original):
        prefix = original[:label.end()] + " "
    authors = ", ".join(record["authors"])
    year = f" ({record['year']})" if record["year"] else ""
    return f"{prefix}{authors}. *{record['title']}*{year}. Cited from [{record['version']}]({record['url']})."


def citation_note(records):
    gaps = [record for record in records.values() if record["status"] == "unfetched"]
    if not gaps:
        return ""
    return "# Citation note\n\n" + "".join(f"- {record['entry'].lstrip('- ')} — {UNAVAILABLE}.\n" for record in gaps)


def replace_citation_note(source, records, *, accepted=()):
    # Replace the entire generated note, so the same unavailable work does
    # not survive under several aliases from pre-pack checking.
    note = citation_note(records).replace("# Citation note", "## Citation note", 1)
    if accepted:
        from review_settling import limitations_note
        note = (note or "## Citation note\n") + "\n" + limitations_note(accepted)
    section = re.compile(r"^## Citation note[ \t]*\n.*?(?=^## [^#]|\Z)", re.M | re.S)
    if section.search(source):
        return section.sub(lambda match: note + ("\n" if match.end() < len(source) else "") if note else "", source)
    return source.rstrip() + "\n\n" + note if note else source


def rewrite(source, records, *, accepted=()):
    if any(row.get("repinned") and row["status"] == "unfetched" for row in records.values()):
        source = drop_unavailable_locators(source, records)
    edits = [(start, stop, record_entry(records[key])) for key, start, stop, _ in bibliography(source)
             if key in records and records[key]["status"] == "fetched"]
    # Avoid repeated formatting and blank-line edits when resuming a candidate.
    for start, stop, replacement in reversed(edits):
        source = source[:start] + replacement + source[stop:]
    def pin_link(match):
        record = record_for(records, url=match[2])
        if not record:
            return match[0]
        base, sep, fragment = match[2].partition("#")
        if record["status"] != "fetched":
            if record.get("repinned") and re.fullmatch(r"page=\d+", fragment, re.I):
                return f"[{match[1]}]({base})"
            return match[0]
        target = record["url"] + (sep + fragment if base in record["aliases"] else "")
        label = match[1]
        if record["year"] and (caption := author_year.caption(label)):
            _, start, descriptor = caption
            label = label[:start] + str(record["year"]) + label[start + descriptor.end():]
        return f"[{label}]({target})"

    source = author_year.LINK.sub(pin_link, remove_edition_footnotes(source))
    return replace_citation_note(source, records, accepted=accepted)


def drop_unavailable_locators(source, records):
    entries = [(start, stop, key if entry and entry.key else "") for key, start, stop, entry in bibliography(source)]
    masked = re.sub(r"(?<!\\)\$[^$\n]+(?<!\\)\$", lambda match: " " * len(match[0]), source)
    requirements = author_year.manuscript_requirements(source, masked, entries)
    if requirements is None:
        return source
    removals = set()
    for (kind, key, locator, start, _, left, right, _), (urls, entries) in requirements[0].items():
        if kind != "author-pinpoint" or not re.search(r"\d", locator):
            continue
        record = record_for(records, bibliography=entries) or record_for_author_year(records, key)
        if not record and len(urls) == 1:
            record = record_for(records, url=urls[0])
        if record and record.get("repinned") and record["status"] == "unfetched":
            while left > start and source[left - 1] in " \t":
                left -= 1
            if left > start and source[left - 1] in ",;":
                left -= 1
            removals.add((left, right))
    for left, right in sorted(removals, reverse=True):
        source = source[:left] + source[right:]
    return source


def record_for(records, *, bibliography=(), url="", claim=""):
    base = url.partition("#")[0]
    identity = author_year.edition_identity(base)
    candidates = []
    leads = []
    for record in records.values():
        if any(record["entry"] == text.rstrip() or (
                record["status"] == "fetched" and record_entry(record) == text.rstrip())
               for text in bibliography):
            return record
        if base and any(identity == author_year.edition_identity(alias) for alias in record.get("aliases", [])):
            candidates.append(record)
        elif base and any(identity == author_year.edition_identity(alias) for alias in record.get("leads", [])):
            leads.append(record)
        elif claim and (title := BIB_TITLE.search(record["entry"])):
            phrase = folded(next(value for value in title.groups() if value is not None))
            if phrase and phrase in folded(claim):
                candidates.append(record)
    matches = candidates or leads
    return matches[0] if len(matches) == 1 else None


def record_for_author_year(records, citation):
    if not (caption := author_year.caption(citation)):
        return None
    author, _, descriptor = caption
    matches = []
    for row in records.values():
        text = row["entry"]
        entries = author_year.reference_entries(text, [(0, len(text), row["key"])])
        if any(entry.matches(author_year.author_name(author), descriptor) for entry in entries):
            matches.append(row)
    return matches[0] if len(matches) == 1 else None


def record_for_volume(records, venue, volume, year):
    publication = next((name for name, abbreviation in author_year.VENUES.items() if abbreviation == venue), venue)
    imprint = rf"\b(?:{re.escape(venue)}|{re.escape(publication)})\s+{volume}\b[^.\n]*\b{year}\b"
    matches = [record for record in records.values() if re.search(imprint, record["entry"], re.I)]
    return matches[0] if len(matches) == 1 else None


def policy_ruling(text):
    """Auto-close edition demands only when no substantive obligation is mixed in."""
    return OUTSIDE if EDITION_ONLY.search(text) and not SEMANTIC.search(text) else None


def policy_digest(run):
    path = pack_root(run) / "policy.json"
    return sha(contained(run, path).read_bytes()) if path.is_file() else None


def round_pack(directory, state):
    if not (digest := state.get("source_pack_sha256")):
        return {}
    return load(directory.parents[1], digest)


def repair_repin_digest(directory, state):
    """Select the successor at the residue boundary of its activation version."""
    run = directory.parents[1]
    root = pack_root(run)
    if root.name == SUCCESSOR:
        data = (root / "policy.json").read_bytes()
        if (json.loads(data)["review_version"] == state["version"]
                and sha(data) != state.get("source_pack_sha256")):
            return sha(data)
    return None


def repair_pack_digest(directory, state):
    """Select a frozen pack, with the legacy fallback for pre-pack review rounds."""
    if digest := state.get("source_pack_sha256"):
        return digest
    run = directory.parents[1]
    original = run / "sources/policy.json"
    return sha(contained(run, original).read_bytes()) if original.is_file() else None


def leads_from_round(run):
    """Reuse resolved and unresolved bibliography URL bindings in prior inventories."""
    leads = defaultdict(set)
    for path in sorted((run / "release-review").glob("v*/citation-upgrade/inventory.json")):
        for row in json.loads(path.read_bytes())["occurrences"]:
            if row["kind"] != "bibliography":
                continue
            for key, _, _, _ in bibliography("## References\n\n" + row["passage"] + "\n"):
                leads[key].update(url.partition("#")[0] for url in row["urls"])
    return {key: sorted(urls) for key, urls in leads.items()}


def saved_outcomes(directory):
    from citation_inventory import edition_quote_span, source_verdict

    grouped = defaultdict(list)
    for path in sorted(directory.glob("auto-citation-r[234]-*/outcomes.json")):
        resolution = json.loads((path.parent / "sources.json").read_bytes())
        for row in json.loads(path.read_bytes()).values():
            request = row["request"]
            base = request["url"].partition("#")[0]
            edition = resolution.get(base)
            if not edition:
                continue
            stem = path.parent / str(edition["index"])
            data = stem.with_suffix(".source").read_bytes()
            text = stem.with_suffix(".txt").read_bytes()
            if sha(data) != edition["original"] or sha(text) != edition["text"]:
                raise PipelineError("Changed archived repair citation evidence")
            span = edition_quote_span(text.decode(), edition, request["url"], row)
            if source_verdict(dict(request, urls=[request["url"]]), row, edition, span):
                grouped[request["obligation"]].append((row, edition, stem.with_suffix(".txt")))
    return grouped


def residue_ruling(records, outcomes, requests):
    """Use only a ruling about the chosen bytes. Leave mixed claims for repair."""
    closed = []
    for request in requests:
        record = records.get(request.get("source_key")) or record_for(records, url=request["url"], claim=request["claim"])
        if not record or record["status"] == "pending":
            return None
        if record["status"] == "unfetched":
            closed.append(UNAVAILABLE)
        elif request["kind"] == "bibliography":
            closed.append(OUTSIDE)
        elif request["kind"] == "edition":
            if not arxiv_id(record["url"]) or arxiv_id(record["url"]) != request["key"]:
                return None
            closed.append("pinned edition receipt")
        elif any(row["status"] == "VERIFIED" and edition["original"] == record["sha256"]
                 and row["request"]["claim"] == request["claim"]
                 and row["request"]["locator"] == request["locator"] for row, edition, _ in outcomes):
            closed.append("confirmed against the pinned copy")
        else:
            return None
    return "; ".join(dict.fromkeys(closed)) if closed else None


def cut_candidates(source, records):
    """Only suggest unused works or citations confined to explicitly labelled context."""
    from run_pipeline import mask_reference_sections, PROSE_HEADING
    text = mask_reference_sections(source)
    fragments = re.split(r"\n\s*\n", text)
    for key, record in records.items():
        if record["status"] != "unfetched":
            continue
        cite = next((entry for k, _, _, entry in bibliography(source) if k == key), None)
        if not cite:
            continue
        hits = [p for p in fragments if any(url in p for url in record.get("aliases", [])) or
                re.search(r"\b" + re.escape(cite.surnames[0]) + r"\b", folded(p))]
        if not hits or all(re.match(r"^(?:background|related work|historical context)\b",
                                    PROSE_HEADING.sub("", p.strip()), re.I) for p in hits):
            yield key


def pinned_request(records, request):
    record = record_for(records, url=request["url"], claim=request["claim"])
    if not record or record["status"] != "fetched":
        return request
    base, sep, fragment = request["url"].partition("#")
    return dict(request, url=record["url"] + (sep + fragment if base in record["aliases"] else ""))


def matching_checks(records, evidence):
    matched = []
    for row, edition, path in evidence:
        request = row["request"]
        record = record_for(records, url=request["url"], claim=request["claim"])
        if record and record["status"] == "fetched" and edition["original"] == record["sha256"]:
            matched.append((row, edition, path))
    return matched


def repair_evidence(directory, key, evidence):
    data = encoded([row for row, _, _ in evidence])
    path = directory / f"pinned-check-{sha(key.encode() + data)}.json"
    publish(directory.parents[1], path, data, immutable=True)
    return {"pinned-checks/verdicts.json": path} | {
        f"pinned-checks/{i}.txt": text for i, (_, _, text) in enumerate(evidence, 1)}


def closed_in_prior_pass(outcomes, requests):
    # Preserve a saved closure even if a newer bibliography policy selects
    # different bytes. The earlier verdict is never evidence for the new copy.
    if not requests or len(outcomes) != len(requests):
        return False
    fields = ("url", "key", "locator", "kind")
    return all(row["status"] == "VERIFIED" for row, _, _ in outcomes) and sorted(
        tuple(row["request"].get(field, "") for field in fields) for row, _, _ in outcomes
    ) == sorted(tuple(req.get(field, "") for field in fields) for req in requests)
