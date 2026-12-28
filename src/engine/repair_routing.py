"""Route completed repair checks using the frozen obligation and its evidence."""

from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from itertools import islice
import json
import re

from citation_inventory import EDITIONS_PER_CALL, edition_quote_span, source_verdict
from front_matter import protected_lines
from repair_batches import dump
import reply_policy
import revisers
from packet_prompt import JSON_OBJECT
from review_citations import fetch_text
from review_revision import editorial
from run_pipeline import PipelineError, RunPaused, read_record

VERSION = re.compile(r"\b(?:placement of the version|version label|sets the version to|version to)\b", re.I)
METADATA = re.compile(r"check the author, title, venue and year|metadata (?:needs checking|check remains)", re.I)
EDITION_RECEIPT = re.compile(
    r"Recheck against ([A-Z]+) (\d+) \((\d{4})\) and record the receipt\. "
    r"Drop any numbered locator that cannot be confirmed\.")
EDITION_REFRESH = re.compile(r"re-fetch arXiv (\d+\.\d+v\d+).*no text change", re.I)
PACKET = re.compile(
    r"(?:not in this packet|outside the packet|outside the manuscript excerpt|absent from (?:this packet|the staged)"
    r"|no (?:text in the staged|[\w.]+\.lean excerpt)|begins at .{0,25}frozen lean line"
    r"|not present|candidate contains only ledger rows|coverage (?:should be extended|result)"
    r"|extend (?:verifier )?coverage|could not be anchored|candidate excerpts do not show)", re.I)


@dataclass
class Route:
    kind: str
    reason: str
    requests: tuple = ()
    preference: str = ""


def originals(batch, row):
    return [batch.findings[key] for key in row.get("related_findings", [row.get("finding_id", row["id"])])
            if key in batch.findings]


def template_route(row, batch, frozen, fields, *, mathematical=False):
    if not fields or mathematical:
        return None
    protected = protected_lines(fields)
    lines = frozen.splitlines()
    anchor_lines = [lines[n-1] for n in row["lines"] if 1 <= n <= len(lines)]
    text = row["blocker"]
    related = originals(batch, row)
    if any((binding := r.get("verifier_binding")) and binding.get("claim") in protected for r in related):
        return Route("template-owned", "Verifier binding concerns the literal source disclaimer")
    # A mixed ruling can have a body correction beside its front-matter request.
    if re.search(r"owner (?:rechecks|checks) novelty and chooses the venue", text, re.I):
        return Route("preference", "Publication venue after the novelty check", preference="venue")
    if (anchor_lines and all(line in protected for line in anchor_lines)) or (
            VERSION.search(text + " " + " ".join(r.get("claim", "") for r in related))
            and any(r.get("preference") == "version" for r in related)):
        if re.search(r"owner to supply .{0,30}titles", text, re.I):
            return Route("preference", "Whether to list the other papers by title", preference="companions")
        if any(r.get("preference") == "wording" and r.get("decision") == "owner-decision" for r in related):
            return Route("preference", "Wording of the owner-supplied template", preference="wording")
        return Route("template-owned", "Literal owner template or version-label request")
    return None


def classify(row, batch, reason, frozen, fields, *, mathematical=False, repinned=None):
    if route := template_route(row, batch, frozen, fields, mathematical=mathematical):
        return route
    key = row["id"]
    related = originals(batch, row)
    exact = [batch.context["citation_rows"][str(n)] if str(n) in batch.context["citation_rows"]
             else batch.context["citation_rows"][n]
             for n in batch.context.get("by_obligation", {}).get(key, [])]
    binding = next((r["verifier_binding"] for r in related if r.get("verifier_binding")), None)
    meta = bool(METADATA.search(row["blocker"] + " " + reason))
    requests = []
    if binding:
        ruling = next(r for r in related if r.get("verifier_binding") == binding)
        page = re.search(r"\bp\.\s*(\d+)", ruling.get("quote", ""))
        url = binding["edition"] + ("#page=" + page[1] if page else "")
        requests.append(dict(url=url, key="VP26", line=ruling["line"],
                             claim=binding["claim"], locator="", kind="binding",
                             reference=binding["reference"]))
    elif key.startswith(("citation/", "locator/")) or re.search(r"/(?:citation|locator)/", key):
        for item in exact:
            url = item.get("url")
            if not url and repinned:
                from citation_sources import record_for, record_for_author_year
                problem = item.get("reason", "")
                record = None
                if problem.startswith("No source URL or DOI"):
                    record = record_for_author_year(repinned, item["key"])
                elif problem.startswith("No URL, DOI or matching citation link identifies the References edition"):
                    record = record_for(repinned, claim=item["claim"])
                if record and record.get("repinned"):
                    # A missing edition binding can be resolved locally. A claim
                    # with a numbered locator still needs support in the copy.
                    locator = item.get("locator", "")
                    requests.append(dict(url=record.get("url", ""), source_key=record["key"],
                                         key=item["key"], line=item["line"], claim=item["claim"],
                                         locator=locator, kind="citation" if locator else "bibliography"))
            elif url:
                requests.append(dict(url=url, key=item.get("key", ""), line=item["line"],
                                     claim=item.get("claim") or item.get("passage", ""),
                                     locator=item.get("locator") or item.get("result") or "",
                                     kind="bibliography" if meta else "citation"))
    else:
        if repinned and not mathematical and (edition := EDITION_RECEIPT.fullmatch(
                row["blocker"].removeprefix(key + ": "))):
            from citation_sources import record_for_volume
            record = record_for_volume(repinned, *edition.groups())
            if record and record.get("repinned") and record["status"] == "unfetched":
                requests.append(dict(url="", source_key=record["key"], key=key, line=0,
                                     claim=row["blocker"], locator="", kind="bibliography"))
        # Hash-only findings can share the new edition check with their citation rows.
        edit = related[0].get("edit", "") if related else ""
        if EDITION_REFRESH.search(edit):
            version = re.search(r"\b\d+\.\d+v\d+\b", edit)[0]
            url = next((item["url"] for item in batch.context.get("citation_rows", {}).values()
                        if version in item.get("url", "")), "https://arxiv.org/html/" + version)
            requests.append(dict(url=url, key=version, line=related[0]["line"],
                                 claim=related[0]["claim"], locator="", kind="edition"))
    if requests:
        return Route("citation-fetch", "Bibliographic metadata" if meta else "Edition, locator or support receipt",
                     tuple(requests))
    return route_without_source_requests(reason)


def route_without_source_requests(reason):
    if PACKET.search(reason) or re.search(r"\bsupplements/", reason):
        return Route("packet-completeness", "Missing passage, evidence file or coverage record")
    return Route("repair", "Candidate still needs a substantive correction")


def citation_groups(routes):
    by_source = defaultdict(list)
    for key, route in routes.items():
        for n, request in enumerate(route.requests, 1):
            by_source[request["url"].partition("#")[0]].append(dict(request, id=f"{key}:{n}", obligation=key))
    groups = iter(sorted(by_source.items()))
    while group := dict(islice(groups, EDITIONS_PER_CALL)):
        yield group


def independent_groups(routes, writers):
    # Two individually checkable repairs may need opposite readers even
    # when they cite the same edition. Keep existing packet order otherwise.
    for group in citation_groups(routes):
        if len(source_writers(group, writers)) <= 1:
            yield group
            continue
        split = {}
        for url, rows in group.items():
            for row in rows:
                excluded = tuple(sorted(writers[row["obligation"]]))
                split.setdefault(excluded, {}).setdefault(url, []).append(row)
        yield from split.values()


def source_writers(group, writers):
    return {slot for rows in group.values() for row in rows for slot in writers.get(row["obligation"], ())}


def citation_engine(config, state, writers=()):
    model = config.settings("lit")
    if model.backend == "codex" and revisers.can_check(state, vars(model), writers):
        return "repair-citation", json.loads(dump(vars(model)))
    for name, slot in state["slots"].items():
        if slot["engine"]["backend"] == "codex" and revisers.can_check(state, slot["engine"], writers):
            return name, slot["engine"]
    if writers:
        from review_collateral import checker
        reader = checker(state, writers)
        return reader, state["slots"][reader]["engine"]
    raise PipelineError("Set a Codex citation verifier in the target model settings.")


def source_check(directory, state, attempts, config, group, stage, candidate, originals, store, *, pack_digest=None, writers=None):
    """Fetch each edition once and bind verdicts to the stored source and candidate bytes."""
    from review_settling import parent_locations
    from review_paper import PDF, TEXT, URL as PAPER_URL, paper_urls

    folder = directory / stage
    from citation_sources import load as source_pack, pack_root, record_for, repair_pack_digest
    digest = pack_digest or repair_pack_digest(directory, state)
    resolution = folder / "sources.json"
    lines = candidate.read_text().splitlines()
    mapping = parent_locations(originals.splitlines(), lines)
    if not resolution.exists():
        if attempts.no_dispatch:
            raise RunPaused("Dispatch disabled before provider admission.")
        pack = source_pack(directory.parents[1], digest) if digest else {}
        resolved = {}
        for url in group:
            inputs = directory / "inputs"
            try:
                if PAPER_URL in state["hashes"] and url in paper_urls((inputs / PAPER_URL).read_text()):
                    for name in (PDF, TEXT, PAPER_URL):
                        if sha256((inputs / name).read_bytes()).hexdigest() != state["hashes"][name]:
                            raise PipelineError(f"Changed pinned source {name}")
                    data, text = (inputs / PDF).read_bytes(), (inputs / TEXT).read_text()
                    fetch = (url, None, text, data, "application/pdf", [url])
                elif pack:
                    record = record_for(pack, url=url)
                    fetch = None
                    if record and record["status"] == "fetched" and record["url"] == url:
                        root = pack_root(directory.parents[1], digest) / record["key"]
                        fetch = (url, record["fetch_date"], (root / "copy.txt").read_text(),
                                 (root / "copy").read_bytes(), record["media"], [url])
                else:
                    fetch = fetch_text(url, config.disallowed_hosts, edition=True)
            except (OSError, ValueError):
                fetch = None
            if not fetch:
                resolved[url] = None
                continue
            final, when, text, data, media, hops = fetch
            i = len(resolved) + 1
            store(directory, f"{stage}/{i}.txt", text)
            from review_history import publish
            publish(directory, folder / f"{i}.source", data)
            resolved[url] = dict(url=final, original=sha256(data).hexdigest(), text=sha256(text.encode()).hexdigest(),
                                 media=media, retrieved_at=when, hops=hops, index=i)
        store(directory, f"{stage}/sources.json", dump(resolved))

    resolved = read_record(resolution)
    if resolved.keys() != group.keys():
        raise PipelineError("Changed repair citation source list")
    files = {"sources.json": resolution, "candidate.md": candidate}
    pending, outcomes, texts = {}, {}, {}
    for url, rows in group.items():
        edition = resolved[url]
        if edition:
            i = edition["index"]
            path = folder / f"{i}.txt"
            data = path.read_bytes()
            if sha256(data).hexdigest() != edition["text"] or sha256(
                    (folder / f"{i}.source").read_bytes()).hexdigest() != edition["original"]:
                raise PipelineError("Changed repair citation source")
            texts[url] = data.decode()
            files[f"source-{i}.txt"] = path
        for row in rows:
            ident = row["id"]
            if not edition:
                outcomes[ident] = dict(status="unavailable", request=row, checked="Cited source page unreachable")
                continue
            positions = mapping.get(row["line"], ())
            start = max(0, min(positions, default=1)-2)
            stop = min(len(lines), max(positions, default=1)+1)
            passage = "\n".join(lines[start:stop])
            claim = row["claim"]
            if row["kind"] == "bibliography" and len(positions) == 1:
                current_line = lines[positions[0]-1].strip()
                if current_line.startswith(("- ", "* ")):
                    claim = current_line
            request = dict(row, source=f"source-{edition['index']}.txt", source_sha256=edition["original"],
                           claim=claim, candidate_passage=passage)
            pending[ident] = request

    if pending:
        files["citation-requests.json"] = store(directory, f"{stage}/citation-requests.json", dump(pending))

        def inspect(reply):
            if not isinstance(reply, dict) or not reply.keys() & pending.keys():
                raise PipelineError("Expected an independent citation verdict object for this task")
            accepted = {}
            for key, verdict in reply.items():
                if key not in pending or not isinstance(verdict, dict):
                    continue
                row = pending[key]
                base = row["url"].partition("#")[0]
                edition = resolved[base]
                span = edition_quote_span(texts[base], edition, row["url"], verdict)
                if source_verdict(dict(row, urls=[row["url"]]), verdict, edition, span):
                    accepted[key] = verdict
            return accepted

        metadata = ("Check title, authors and date as printed in the pinned copy. "
                    if digest else
                    "Check author, title, venue and year for bibliography requests. ")
        excluded = source_writers(group, writers or {})
        reader, engine = citation_engine(config, state, excluded)
        state = dict(state, slots=state["slots"] | {reader: {"engine": engine}})
        reply = editorial(directory, state, attempts, stage, reader,
                          "Independently verify each request in citation-requests.json against the staged edition "
                          "and the current candidate. " + metadata +
                          "Check the precise claim and candidate locator for an attribution. A valid hash alone is "
                          "insufficient for claim or metadata support. If a claim or locator changed, verify it only "
                          "if the requested support still matches; otherwise report the needed correction. Return a "
                          "JSON object keyed by every request ID with status (VERIFIED, CORRECTED, UNVERIFIABLE), "
                          "checked (specific evidence), supported_claim (copy claim exactly), quote (exact unique "
                          "source passage), page (PDF page, or 0 for text), url, locator and source_sha256 copied "
                          "exactly for VERIFIED or CORRECTED. For CORRECTED add correction. Use UNVERIFIABLE for "
                          "missing support. Keep the manuscript intact.",
                          files, inspect, (), reply=JSON_OBJECT)
        accepted = inspect(reply)
        outcomes.update({key: dict(value, request=pending[key]) for key, value in accepted.items()})
        for key in sorted(pending.keys() - accepted.keys()):
            reason = f"Missing or unbound citation verdict for {key}"
            reply_policy.decide(reply_policy.run_for(attempts), stage, "item", key, reason)
            outcomes[key] = dict(status="UNVERIFIABLE", checked=reason, request=pending[key])
    store(directory, f"{stage}/outcomes.json", dump(outcomes))
    return outcomes
