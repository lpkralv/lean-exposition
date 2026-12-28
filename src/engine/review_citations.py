"""Verify the citations in one frozen manuscript before readers receive it."""

from bisect import bisect_right
from itertools import accumulate, product
from dataclasses import replace
from datetime import datetime, timezone
from difflib import SequenceMatcher
from hashlib import sha256
from html import unescape
from html.parser import HTMLParser
from ipaddress import ip_address
from pathlib import Path
import json
import socket
import subprocess
from urllib.parse import unquote, urlsplit
import re
from tempfile import TemporaryDirectory

from citation_problem import INSTRUCTION as PROBLEM_INSTRUCTION, classified_prompt, problem as source_problem
from model_backends import run_template
from portable_build import write_json
from model_json import encodable_reply
import reply_policy
from packet_prompt import INPUT_REQUEST, JSON_LIST, SUFFIX, is_retry, retry_prompt, with_manifest
from report_markup import report_keyword, report_line
from review_lean_refs import LeanReferences, repository_origin
from release_review import CITATIONS, frozen_concordance, citation_model_digest, provider_log_text, provider_text
from review_paper import PAPER_FILES, PDF, TEXT, URL, paper_urls
from review_history import packet_identity
from review_replies import imported_reply, prepare_reply, saved_replies
from text_match import AnchorResolver, contains
from run_pipeline import (BIB_LABEL, CONCORDANCE, EXTERNAL_URL, Job, PipelineError, ProviderAccessPaused, bibliography_entry_spans, check_citation_host, check_provider_access,
                          citation_host, trim_url_punctuation, input_hash, logged_web_hosts, parse_model_json, read_record)


def citation_reply(response, *, inventory=True):
    rows = parse_model_json(response, citation_commentary=inventory,
                            expected_fields={"checked", "line", "passage", "url", "quote", "status",
                                             "correction", "result", "key", "column", "id", "page", "problem"})
    if not isinstance(rows, list):
        raise ValueError("Expected a list of citation evidence")
    return encodable_reply(rows)


def unreadable_citation_rows(ledger):
    return [row for row in ledger.get("citations", ()) if row.get("status") == "UNVERIFIABLE"
            and row.get("checked", "").startswith("Not checked:") and "Reply error:" in row["checked"]]


CITATION_REPLY_CHATTER = re.compile(r"(?im)^[ \t]*(?:Here are the (?:citation )?rows:|Hope this helps[.!]?)[ \t]*$")


def unbound_citation_prose(response):
    """Preserve free text outside a rejected citation envelope as unchecked evidence."""
    fences = list(re.finditer(r"(?m)^\s*```[^\n]*$", response))
    tail = response[fences[-1].end():] if len(fences) >= 2 else response
    tail = CITATION_REPLY_CHATTER.sub("", tail).strip()
    while tail.startswith(("[", "{")):
        try:
            _, end = json.JSONDecoder().raw_decode(tail)
        except ValueError:
            return ""
        tail = tail[end:].strip()
    return tail


def verify_citations(directory, state, attempts, config, *, import_request=None, retry_failed=False):
    def hold_reply_objections(objections):
        raise reply_policy.UnresolvedReviewFinding("An unreadable citation reply left unclassified source evidence:\n"
                                                   + "\n".join(objections))

    manuscript = directory / "inputs/manuscript.md"
    source = manuscript.read_bytes().decode()
    digest = sha256(source.encode()).hexdigest()
    if digest != state["manuscript_sha256"]:
        raise PipelineError("Changed frozen input: manuscript.md")
    if objections := [text for saved in state.get("citation_reply_objections", ())
                      if (text := unbound_citation_prose(saved))]:
        hold_reply_objections(objections)
    state.pop("citation_reply_objections", None)
    side = frozen_concordance(directory, state)
    scoped = state.get("settling_policy") == 7
    workflow_inventory = "citation-inventory" in state.get("review_workflow", {}).get("features", [])
    inventory_mode = scoped or workflow_inventory
    output = directory / "inputs" / CITATIONS
    replace_ledger = False
    readers_started = False
    if state.get("citation_manuscript") == digest:
        if import_request:
            raise PipelineError("Already completed citation verification")
        if input_hash(output, "citations") != state["hashes"][CITATIONS]:
            raise PipelineError(f"Changed frozen input: {CITATIONS}")
        if state.get("evidence_generation"):
            from review_parking import citation_receipt
            citation_receipt(directory, state)
        ledger = read_record(output)
        if workflow_inventory or (scoped and "citation_editions_sha256" in state):
            from citation_inventory import verify_objects
            verify_objects(directory, state, ledger)
        replace_ledger = retry_failed and bool(unreadable_citation_rows(ledger)) and not state.get("evidence_generation")
        if not replace_ledger:
            return
        from review_parking import reader_step
        readers_started = any(row["job"].startswith(reader_step(state) + "/") for row in attempts.records())
        if readers_started and (directory / "disposition.json").is_file():
            raise PipelineError("Retry citations for a completed review through a new evidence generation.")
    repository = state["lean_repository"] if "lean_repository" in state else repository_origin(config)
    refs = LeanReferences(directory / "inputs", state["hashes"], repository, config.archive)
    internal_findings = []
    side_checks = concordance_references(side.read_text(encoding="utf-8"), refs) if side else {}

    if inventory_mode and PAPER_FILES.intersection(state["hashes"]) and not PAPER_FILES <= state["hashes"].keys():
        raise PipelineError("Incomplete frozen source paper")

    folder = directory / "verify-citations"
    folder.mkdir(exist_ok=True)
    engine = config.settings("lit")
    grader = directory.name
    if "evidence_generation" in state:
        grader += "-evidence-" + state["evidence_generation"]
    job = Job("release-citations", folder, folder, "", engine, False, (), (), grader=grader)
    records = [r for r in attempts.records() if r["job"] == job.name and r["outcome"] != "access paused"]
    job = replace(job, retry=bool(records))
    # Resume pre-13z12 per-edition packets using their original grouping.
    historical_prompts = (read_record(folder / f"reply-{row['id']}.json").get("packet", {}).get("prompt")
                          for row in records)
    batching = inventory_mode and all(
        prompt.endswith(SUFFIX + JSON_LIST + ".\n") for prompt in historical_prompts if prompt is not None
    )
    scope = """Verify every external literature reference in manuscript.md, including bibliography-only
entries, repeated uses, every numbered result in a sentence containing a citation key, and link captions containing a citation key."""
    prompt = """
Frozen Lean references have been blanked out. Check only the visible external references.
Brackets in mathematical expressions such as $[a,b]$ denote mathematical notation.
Expand lists and ranges. If attribution is ambiguous, supply a row for each key in the sentence.
Fetch the source and check author, title, year, venue, DOI, page range, pinpoint and support for
the attached claim. Use the final URL after redirects. Never confirm from memory or search snippets.
Return a JSON list with one row per occurrence and distinct numbered result. Include checked (what
you checked), line (1-based manuscript line), passage (exact substring of that line including the
citation key and numbered result when present), url (final fetched or attempted URL), quote
(short verbatim source passage), status (VERIFIED, CORRECTED or UNVERIFIABLE). For CORRECTED
give correction (the exact replacement value). For a numbered citation include result (one
singular locator, e.g. Theorem 2, even in a plural list). Include key (the exact citation key
without brackets) when several keys occur or the sentence wraps.
If a result is on another line, quote the key on its line and supply the result. For repeated identical passages
on one line give column (1-based).
For UNVERIFIABLE explain what failed in checked and use empty strings for unavailable
URL or quotation. Include each printed DOI and external URL, including inline occurrences, verbatim in its row's passage. Return []
only if there are no references.
Leave the manuscript intact.
""" + config.exclusion_text() + "\nDisallowed evidence hosts: " + ", ".join(config.disallowed_hosts)
    if not inventory_mode and classified_prompt(folder):
        prompt += PROBLEM_INSTRUCTION
    ledger = "citations-final.md"
    with TemporaryDirectory(dir=attempts.packet_directory(), prefix="exposition-citations-") as temp:
        packet = Path(temp).resolve()
        local_sources = {}
        if PDF in state["hashes"]:
            for name in sorted(PAPER_FILES):
                data = (directory / "inputs" / name).read_bytes()
                if sha256(data).hexdigest() != state["hashes"].get(name):
                    raise PipelineError(f"Changed frozen input: {name}")
                dest = packet / name
                dest.parent.mkdir(exist_ok=True)
                dest.write_bytes(data)
            pinned = (packet / URL).read_text()
            text = (packet / TEXT).read_bytes().decode()
            receipt = dict(url=pinned, source=PDF, pdf_sha256=state["hashes"][PDF], sha256=state["hashes"][TEXT])
            local_sources = dict.fromkeys(paper_urls(pinned), (receipt, text))
            prompt += (f"\nFor {pinned}, use the frozen {PDF} and page-marked {TEXT} in place of a web fetch. "
                       "Check page, section and result locators and quote the supporting text. "
                       "Report the pinned URL in each row for this paper.")
        # Archived inventories and their reply packets keep their original coordinates and bytes.
        from front_matter import citation_text
        citation_source = source
        inventory_path = folder / "inventory.json"
        saved_inventory = read_record(inventory_path) if inventory_mode else {}
        if inventory_mode and ((not records and not inventory_path.exists())
                               or saved_inventory.get("template_exemption")):
            citation_source = citation_text(source, state.get("front_matter"))
        omit_note = (scoped and not saved_inventory
                     or saved_inventory.get("citation_note_exemption"))
        if inventory_mode and omit_note:
            citation_source = mask_citation_note(citation_source)
        external, internal = external_manuscript(citation_source, refs, findings=internal_findings, local_sources=local_sources,
                                                 coordinates=inventory_mode, scoped=scoped)
        (packet / "manuscript.md").write_bytes(external.encode())
        if ledger in state["hashes"]:
            leads = (directory / "inputs" / ledger).read_bytes()
            if sha256(leads).hexdigest() != state["hashes"][ledger]:
                raise PipelineError(f"Changed frozen input: {ledger}")
            try:
                external_leads, _ = external_manuscript(leads.decode(), refs, local_sources=local_sources)
            except PipelineError:
                # Optional drafting leads may refer to stale source locations.
                external_leads = ""
            if external_leads:
                (packet / ledger).write_bytes(external_leads.encode())
                prompt += "\nUse citations-final.md from drafting as leads. Verify each against this manuscript."

        if inventory_mode:
            from citation_inventory import CitationReview
            review = CitationReview(directory, state, external, source, local_sources, refs, config.disallowed_hosts,
                                    internal, internal_findings)
            if citation_source != source:
                from citation_inventory import digest as inventory_digest
                if citation_text(source, state.get("front_matter")) != source:
                    review.inventory["template_exemption"] = True
                if omit_note:
                    review.inventory["citation_note_exemption"] = True
                review.inventory_digest = inventory_digest(review.inventory)
            review.stage(packet, cached_only=getattr(attempts, "fake", False))
        dispatch_inputs = {str(p.relative_to(packet)): input_hash(p, job.name) for p in packet.rglob("*") if p.is_file()}
        pending = state.get("pending_citation_coverage")
        provenance = pending.get("provenance", {}) if pending else {}

        checker_attempt = None
        validation_error = ""
        reply_objections = [text for saved in (pending or {}).get("reply_objections", ())
                            if (text := unbound_citation_prose(saved))]

        def save_objection(response):
            objection = unbound_citation_prose(response)
            if objection and objection not in reply_objections:
                reply_objections.append(objection)
            return objection

        def packet_for(instruction):
            historical = with_manifest(instruction, dispatch_inputs)
            prompt = with_manifest(instruction, dispatch_inputs, reply=JSON_LIST)
            compatible = {instruction, historical, retry_prompt(historical, legacy=True), prompt, retry_prompt(prompt)}
            inputs = {k: v for k, v in state["hashes"].items() if not replace_ledger or k != CITATIONS}
            identity = dict(inputs=inputs, engine=citation_model_digest(engine),
                            prompt=prompt, **packet_identity(state))
            return prompt, compatible, identity

        def request(worker, instruction, validate, *, previous=None):
            nonlocal provenance, checker_attempt, validation_error
            from review_revision import InputRequest, record_input_request

            instruction, compatible, identity = packet_for(instruction)
            if previous is not None:
                compatible.update(packet_for(previous)[1])

            def accept(response, log, *, remember=True, unreadable=None):
                nonlocal pending, validation_error
                try:
                    if unreadable is not None:
                        raise ValueError(str(unreadable))
                    rows = citation_reply(response, inventory=inventory_mode)
                except ValueError as error:
                    objection = save_objection(response)
                    if INPUT_REQUEST.search(response):
                        raise InputRequest(worker, response) from error
                    if import_request:
                        raise
                    validation_error = str(error) + (f" Reader objection: {objection}" if objection else "")
                    rows = []
                hosts = logged_web_hosts(log)
                try:
                    return validate(rows, hosts)
                except MissingCoverage:
                    if remember and not pending:
                        pending = dict(rows=rows, hosts=sorted(hosts))
                        if validation_error:
                            pending["validation_error"] = validation_error
                        if reply_objections:
                            pending["reply_objections"] = reply_objections.copy()
                        if provenance:
                            pending["provenance"] = provenance
                        state["pending_citation_coverage"] = pending
                        write_json(directory / "round.json", state)
                    raise

            importing = import_request is not None
            if importing and inventory_mode:
                manifest = read_record(folder / f"reply-{import_request[1]}.json")
                archived = manifest.get("packet", {})
                historical = archived.get("prompt")
                importing = historical in compatible and archived == dict(identity, prompt=historical)
            if importing:
                checker_attempt = import_request[1]
                if engine.backend == "template":
                    raise PipelineError("Citation log import requires a direct provider")
                raw, _, provenance = imported_reply(worker, records, import_request, identity, compatible,
                                                     dispatch_inputs)
                if "review_workflow" in state and provenance["binding"] != "manifest-verified":
                    raise PipelineError("Import requires the frozen workflow packet manifest")
                return accept(provider_log_text(worker, raw), raw.decode())
            regenerate = False
            for raw, historical, attempt in saved_replies(worker, records, identity, compatible, dispatch_inputs):
                checker_attempt = attempt
                try:
                    if engine.backend == "template":
                        saved = json.loads(raw)
                        if not isinstance(saved, dict) or not all(isinstance(saved.get(k), str)
                                                                 for k in ("response", "log")):
                            raise PipelineError("Invalid saved template reply")
                        response, log = saved["response"], saved["log"]
                    else:
                        response, log = provider_log_text(worker, raw), raw.decode()
                    if retry_failed:
                        try:
                            citation_reply(response, inventory=inventory_mode)
                        except ValueError:
                            save_objection(response)
                            raise
                    return accept(response, log)
                except MissingCoverage:
                    raise
                except InputRequest as error:
                    record_input_request(attempts, worker, attempt, error)
                    if batching:
                        validation_error = str(error)
                        return []
                    if is_retry(historical) or any(r["id"] > attempt for r in records):
                        raise
                    regenerate = True
                    break
                except reply_policy.UnusableReply as error:
                    if retry_failed:
                        break
                    return accept("", "", unreadable=error)
                except (ValueError, PipelineError) as error:
                    if not retry_failed:
                        raise PipelineError(f"Saved citation attempt {attempt} failed validation: {error}. "
                                            "Use --retry-citations for a new call.") from error
                    break
            if inventory_mode and import_request:
                if provenance:
                    raise ImportComplete()
                raise PipelineError("Import does not match the pending citation packet")
            if not inventory_mode and engine.backend == "template" and records and not retry_failed:
                last = records[-1]
                archived = replace(worker, retry=last["kind"] == "retry")
                # Older templates left only the task, response and diagnostic log.
                # They can reproduce a hard error but cannot prove packet binding.
                if (last["outcome"] == "exit 0" and not (folder / f"reply-{last['id']}.json").exists()
                        and archived.task.is_file() and archived.task.read_text() in compatible
                        and archived.response.is_file() and archived.log.is_file()):
                    try:
                        accept(archived.response.read_text(), archived.log.read_text(), remember=False)
                    except MissingCoverage:
                        pass
                    except (ValueError, PipelineError) as error:
                        raise PipelineError(f"Saved citation attempt {last['id']} failed validation: {error}. "
                                            "Use --retry-citations for a new call.") from error
            for recovered in (regenerate, True):
                dispatch_prompt = retry_prompt(instruction) if recovered else instruction
                if recovered:
                    worker = replace(worker, retry=True)
                    worker.task.write_text(dispatch_prompt, encoding="utf-8")
                login = attempts.admit([worker])[engine]

                def prepare(attempt):
                    nonlocal checker_attempt
                    checker_attempt = attempt
                    return prepare_reply(worker, attempt, dict(identity, prompt=dispatch_prompt), dispatch_inputs)

                if engine.backend == "template":
                    worker = replace(worker, cwd=packet, prompt=dispatch_prompt)
                    worker.task.write_text(dispatch_prompt)
                    worker.response.unlink(missing_ok=True)
                    raw_path = None

                    def prepare_template(attempt):
                        nonlocal raw_path
                        raw_path = prepare(attempt)

                    def dispatch_template():
                        code = run_template(worker)
                        log = worker.log.read_text(errors="replace") if worker.log.is_file() else ""
                        try:
                            check_provider_access(worker, log, failed=bool(code))
                        except ProviderAccessPaused:
                            raw_path.with_suffix(".json").unlink(missing_ok=True)
                            raise
                        if not code and worker.response.is_file():
                            write_json(raw_path, dict(response=worker.response.read_text(), log=log))
                        return code

                    if attempts.invoke(worker, dispatch_template, prepare=prepare_template) or not worker.response.is_file():
                        raise PipelineError(f"Citation verification failed. See {worker.log}")
                    response = worker.response.read_text()
                else:
                    try:
                        response = provider_text(worker, packet, dispatch_prompt, attempts, login, read_files=True,
                                                 prepare=prepare)
                    except reply_policy.UnusableReply as error:
                        return accept("", "", unreadable=error)
                try:
                    return accept(response, worker.log.read_text())
                except InputRequest as error:
                    record_input_request(attempts, worker, checker_attempt, error)
                    if batching:
                        validation_error = str(error)
                        return []
                    if recovered:
                        raise

        def validate_first(rows, hosts):
            return validate_citations(rows, external, config.disallowed_hosts, hosts, refs, local_sources=local_sources)

        if inventory_mode:
            class ImportComplete(Exception):
                """An imported packet committed its rows. Further calls require resume."""

            def check(items, retry):
                nonlocal validation_error
                validation_error = ""
                if retry:
                    reply_policy.decide(reply_policy.run_for(attempts), job.name, "item",
                                        ", ".join(row["id"] for row in items),
                                        "Missing or invalid edition-bound source verdicts", calls=1)
                instruction = review.instruction(items, retry)
                worker = replace(job, retry=retry or (not batching and job.retry))
                rows = request(worker, instruction, lambda data, hosts: data,
                               previous=review.instruction(items, retry, diagnostics=False))
                return rows, checker_attempt, validation_error

            def preflight(batches, retry):
                pending = []
                for items in batches:
                    _, compatible, identity = packet_for(review.instruction(items, retry))
                    compatible.update(packet_for(review.instruction(items, retry, diagnostics=False))[1])
                    if next(saved_replies(job, records, identity, compatible, dispatch_inputs), None) is None:
                        pending.append(job)
                attempts.preflight(pending, stage="Citation verification retry" if retry else "Citation verification")

            try:
                citations, fetches, support = review.verify(
                    check, preflight if getattr(attempts, "retry_validation", False) else None,
                    legacy=not batching)
            except ImportComplete:
                return provenance
            if import_request and not provenance:
                raise PipelineError("Import does not match a checked citation packet")
        else:
            importing_initial = import_request is not None and not pending
            try:
                if pending:
                    citations, fetches = validate_first(pending["rows"], set(pending["hosts"]))
                    if import_request:
                        raise PipelineError("Saved citation rows already cover the manuscript. Resume review directly")
                else:
                    citations, fetches = request(job, scope + prompt, validate_first)
            except MissingCoverage as error:
                if importing_initial:
                    # Importing an initial reply never dispatches the missing-coverage retry.
                    return provenance
                problem = pending.get("validation_error")
                diagnostic = f"\nThe previous reply failed validation: {problem}" if problem else ""
                instruction = ("Verify only the listed missing items in manuscript.md." + prompt + diagnostic
                               + "\nReturn rows only for these missing items:\n" + json.dumps(error.items))

                def validate_retry(rows, hosts):
                    return validate_citations(pending["rows"], external, config.disallowed_hosts, set(pending["hosts"]),
                                              refs, retry=(rows, hosts), local_sources=local_sources)

                reply_policy.decide(reply_policy.run_for(attempts), job.name, "item", "missing citation rows",
                                    "Unverified source coverage", calls=1)
                citations, fetches = request(replace(job, retry=True), instruction, validate_retry)
        if reply_objections:
            state["citation_reply_objections"] = reply_objections
            write_json(directory / "round.json", state)
            hold_reply_objections(reply_objections)
    state.pop("pending_citation_coverage", None)
    from review_settling import enabled, citation_key
    if enabled(state):
        lines = manuscript_lines(source)
        for index, row in enumerate(citations):
            match = re.match(r"(\d+):(\d+):(\d+):", row["reference"])
            if match:
                row.setdefault("line", int(match[1]))
                row.setdefault("passage", lines[int(match[1])-1][int(match[2]):int(match[3])])
            if match:
                row["content_key"] = citation_key(row, lines)
                row["coordinates"] = row["reference"]
                row["reference"] = row["content_key"]
                if "locator_reference" in row:
                    row["locator_reference"] = row["content_key"]
                # Whole-document coverage may append a hold absent from the
                # primary inventory. It has coordinates but no support entry.
                if inventory_mode and index < len(support):
                    support[index].update(reference=row["reference"], coordinates=row["coordinates"])
    if getattr(attempts, "continue_editorial", False):
        from operational_issues import record
        if unreadable := unreadable_citation_rows({"citations": citations}):
            record(attempts.path.parent, "Unreadable citation reply",
                   f"{len(unreadable)} rows remain Not checked. {unreadable[0]['checked']}")
    if readers_started:
        # Keep the ledger and reports that the earlier reader packets used.
        from release_review import pending_slot
        from review_history import contained, publish

        old_hash = state["hashes"][CITATIONS]
        history = folder / "superseded" / old_hash
        publish(directory, history / CITATIONS, output.read_bytes(), immutable=True)
        publish(directory, history / "round.json", (directory / "round.json").read_bytes(), immutable=True)
        for name, slot in state["slots"].items():
            report = directory / name / "report.md"
            if report.is_file():
                if slot.get("report_sha256") and input_hash(report, name) != slot["report_sha256"]:
                    raise PipelineError(f"Changed completed report: {name}")
                publish(directory, history / name / "report.md", report.read_bytes(), immutable=True)
        for name in ("adjudicate", "adjudicate-quote-followup", "findings.json", "CONSOLIDATED.md", "ADJUDICATION.md"):
            path = contained(directory, directory / name)
            if path.exists():
                path.rename(contained(directory, history / name))
        state["reader_citation_pass"] = old_hash
        state["slots"] = {name: pending_slot(slot["role"], slot["engine"]) for name, slot in state["slots"].items()}
        state["review_scope"], state["scope_text"] = "full", ""
    write_json(output, dict(manuscript_sha256=digest, model=engine.model, citations=citations,
                            fetches=fetches, internal=internal, internal_findings=internal_findings,
                            **({"concordance": side_checks} if side else {}),
                            **({"occurrences": support, "inventory_sha256": review.inventory_digest,
                                "editions_sha256": review.editions_digest} if inventory_mode else {}),
                            **({"provenance": provenance} if provenance else {})))
    output.chmod(0o444)
    state["hashes"][CITATIONS] = input_hash(output, job.name)
    state["citation_manuscript"] = digest
    if state.get("evidence_generation"):
        from review_parking import citation_receipt
        citation_receipt(directory, state, commit=True)
    write_json(directory / "round.json", state)
    return provenance


def mask_citation_note(source):
    from manuscript_layout import headings, mask

    sections = list(headings(source))
    for index, (start, _, level, title) in reversed(list(enumerate(sections))):
        if title.strip().casefold() == "citation note":
            end = next((pos for pos, _, depth, _ in sections[index + 1:] if depth <= level), len(source))
            source = source[:start] + mask(source[start:end]) + source[end:]
    return source


class SourceHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in {"style", "script"}:
            self.hidden = True

    def handle_endtag(self, tag):
        if tag in {"style", "script"}:
            self.hidden = False

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def fetch_text(url, disallowed=(), lean_refs=None, *, edition=False):
    """Retrieve the source, checking the host and pinning its address at every hop."""
    hops = []
    for _ in range(6):
        if lean_refs and lean_refs.target(url) is not None:
            return None
        host = citation_host(url)
        if not host:
            return None
        check_citation_host("citation verification", host, disallowed)
        hops.append(url)
        result = fetch_hop(url, edition=True) if edition else fetch_hop(url)
        if not isinstance(result, str):
            return (*result, hops) if edition and result else result
        url = result
    return None


def fetch_hop(url, *, edition=False, raw=False):
    parsed = urlsplit(url)
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        host = parsed.hostname
        if (parsed.username is not None or not host or port not in {80, 443}
                or not re.fullmatch(r"[A-Za-z0-9.-]+", host) or "\\" in url):
            return None
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        address = ip_address(addresses[0][4][0])
        if not address.is_global or address.is_multicast:
            return None
        # Pin the public address used for the request. The URL is worker data.
        pinned = f"[{address}]" if address.version == 6 else str(address)
        with TemporaryDirectory() as folder:
            body = Path(folder) / "source"
            call = subprocess.run(
                ["curl", "-q", "--silent", "--fail", "--user-agent",
                 "lean-exposition/1.0 (+https://github.com/lpkralv/lean-exposition)", "--globoff", "--proto", "=http,https",
                 "--noproxy", "*", "--resolve", f"{host}:{port}:{pinned}", "--max-time", "15",
                 "--max-filesize", "8388608", "--output", str(body),
                 "--write-out", "%{http_code}\n%{url_effective}\n%{content_type}\n%{redirect_url}", "--", url],
                capture_output=True, timeout=20)
            if raw and call.stdout.partition(b"\n")[0] == b"429":
                raise PipelineError(f"Source fetch paused by {host} (HTTP 429). Resume later.")
            if call.returncode:
                return None
            status, final, content_type = call.stdout.decode().split("\n", 2)
            content_type, _, redirect = content_type.partition("\n")
            if status in {"301", "302", "303", "307", "308"}:
                return redirect if redirect and len(redirect) <= 2048 else None
            if status != "200" or len(final) > 2048:
                return None
            if raw:
                return 200, final, {"Content-Type": content_type}, body.read_bytes()
            original = body.read_bytes() if edition else None
            if content_type.lower().startswith("application/pdf"):
                converted = subprocess.run(["pdftotext", "-enc", "UTF-8", str(body), "-"],
                                           capture_output=True, timeout=20)
                if converted.returncode or len(converted.stdout) > 8388608:
                    return None
                text = converted.stdout.decode()
                if edition:
                    pages = text.removesuffix("\f").split("\f")
                    text = "\n".join(f"=== PDF page {i} ===\n{page}" for i, page in enumerate(pages, 1))
            elif content_type.lower().startswith("text/"):
                charset = re.search(r'charset=["\']?([\w.-]+)', content_type, re.I)
                text = body.read_bytes().decode(charset[1] if charset else "utf-8")
            else:
                return None
        if content_type.lower().startswith("text/html"):
            page = SourceHTML()
            page.feed(text)
            page.close()
            text = " ".join(page.parts)
        result = final, datetime.now(timezone.utc).isoformat(), text
        return (*result, original, content_type) if edition else result
    except (OSError, ValueError, LookupError, subprocess.TimeoutExpired):
        return None


# The reference ID encodes the manuscript span and optional individual locator.
RESULT_KINDS = {
    "theorem": r"theorems?|thms?\.?", "lemma": r"lemmas?|lems?\.?",
    "proposition": r"propositions?|props?\.?", "corollary": r"corollar(?:y|ies)|cors?\.?",
    "equation": r"equations?|eqs?\.?", "definition": r"definitions?|defs?\.?",
    "section": r"sections?|secs?\.?|§{1,2}", "chapter": r"chapters?|chs?\.?",
    "appendix": r"appendi(?:x|ces|xes)", "example": r"examples?", "remark": r"remarks?",
}
ROMAN = r"(?=[MDCLXVI])M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})"
# Lex the printed span before deciding whether its contents are supported.
# Sentence punctuation ends an item, but punctuation inside a token belongs
# to the item even when the identifier grammar below rejects it.
KINDS = "|".join(RESULT_KINDS.values())
KIND_END = r"(?:(?![a-z])|(?<=§))"
# Lex the remaining Unicode Dash characters, soft hyphen and invisible
# spacing controls so they produce a hold even when surrounded by spaces.
UNSUPPORTED_SEPARATORS = (
    r"\u00ad\u058a\u05be\u1400\u1806\u2010-\u2012\u2015\u2053\u207b\u208b\u2212\u2e17\u2e1a"
    r"\u2e3a\u2e3b\u2e40\u2e5d\u301c\u3030\u30a0\ufe31\ufe32\ufe58\ufe63\uff0d\U00010d6e\U00010ead"
    r"\u180e\u200b-\u200f\u2060\ufeff"
)
CHAR = rf"(?:[^\s.,;&:!?()\[\]`–—{UNSUPPORTED_SEPARATORS}-]|-(?!\s))"
INTERNAL_PUNCT = r"[.:!?](?=[^\s,)\];`])"
GROUP = r"\([^()\s,;\[\]]*\)?"
TOKEN = rf"(?:{CHAR}|{INTERNAL_PUNCT}|\s*{GROUP})+"
# A list can introduce another locator or a new result kind ("2 and Eq 3").
# A plain prose word after "and" is not another numbered item.
ITEM_START = r"(?=\w*\d|(?-i:[A-Z])|[mdclxvi]+\b|[a-z](?=\s*(?:$|[.,;)&\]]))|\()"
CONJUNCTION = r"(?:\b(?:and|or)\b|&)"
LIST = rf"(?:\s*(?:[,;]|{CONJUNCTION}))+\s*"
LIST_SEPARATOR = re.compile(rf"(?:[,;](?:\s*{CONJUNCTION})?|{CONJUNCTION})", re.I)
DASH_RANGE = rf"[–—{UNSUPPORTED_SEPARATORS}]|\s+-\s*|\s*-\s+|\b(?:to|through)\b"
SEPARATOR = rf"{LIST}|\s*(?:{DASH_RANGE})\s*"
RESULTS = re.compile(rf"(?<!\w)({KINDS}){KIND_END}(?:\s+|(?=[\w(])|(?<=§))({TOKEN}"
                     rf"(?:(?:{SEPARATOR})(?!(?:{KINDS}){KIND_END}){ITEM_START}{TOKEN})*"
                     rf"(?:\s*(?:{DASH_RANGE})\s*(?:{TOKEN})?)?)", re.I)

# ASCII hyphens join components in an individual locator. In plural ranges
# (e.g. "Props. 4-6") the same character separates endpoints.
COMPONENT = rf"(?:[a-z]?\d+[a-z]?|{ROMAN}|[a-z])"
NUMBER = rf"{COMPONENT}(?:(?:[.-]{COMPONENT})|['′″]|\s*\([a-z0-9]+\))*"
AUTHOR = r"[A-ZÀ-Þ][^\W\d_]*(?:[’'-][^\W\d_]+)*"
YEAR = r"[12]\d{3}[a-z]?"
AUTHOR_DATE = re.compile(rf"\b{AUTHOR}(?:\s+(?:and|&)\s+{AUTHOR}|\s+et al\.)?"
                         rf"(?:\s*\(\s*{YEAR}\s*\)|,?\s+{YEAR}\b)")
ATTRIBUTION = re.compile(rf"\s*(?:(?i:of|in|from)\s+)?(?:{AUTHOR}(?:[ ,]+(?:and )?{AUTHOR})*(?: et al\.)?)?\s*")
BRACKET = re.compile(r"\[([^]]+)\]")


class UnparsedLocator(ValueError):
    pass


def range_interior(first, last, limit):
    def interior(lo, hi):
        if abs(hi - lo) - 1 > limit:
            raise PipelineError(f"Missing citation evidence for numbered range: {first}–{last}")
        step = 1 if lo < hi else -1
        return range(lo + step, hi, step)

    if all(re.fullmatch(ROMAN, n, re.I) for n in (first, last)):
        if len(first) == len(last) == 1:
            raise UnparsedLocator("ambiguous Roman or alphabetic range")
        # Canonical numerals in increasing order from 0 (empty) through 3999.
        places = [("", "m", "mm", "mmm")]
        for one, five, ten in ("cdm", "xlc", "ivx"):
            places.append(("", one, one * 2, one * 3, one + five, five,
                           five + one, five + one * 2, five + one * 3, one + ten))
        numerals = ["".join(digits) for digits in product(*places)]
        lo, hi = (numerals.index(n.lower()) for n in (first, last))
        return (numerals[n] for n in interior(lo, hi))
    for pattern, decode, encode in ((r"(.*?)(\d+)", int, str), (r"(.*?)([a-z])", ord, chr)):
        a, b = (re.fullmatch(pattern, n.lower()) for n in (first, last))
        if a and b and a[1] == b[1]:
            if decode is int and any(not re.fullmatch(r"0|[1-9][0-9]*", m[2]) for m in (a, b)):
                raise UnparsedLocator("ambiguous range numbering")
            return (a[1] + encode(n) for n in interior(decode(a[2]), decode(b[2])))
    raise UnparsedLocator("incompatible range endpoints")


def normalize_locator(number):
    return " ".join(number.lower().split())


PART_STYLES = [re.compile(pattern, re.I) for pattern in (r"[a-z]", ROMAN, r"\d+")]


def numbered_part(number):
    """Identify the parent and possible label styles of a single explicit part."""
    match = re.fullmatch(r"([^()]+)\(([a-z0-9]+)\)", number)
    if match and (re.search(r"\d", match[1]) or re.fullmatch(ROMAN, match[1].strip(), re.I)):
        return match[1], [style for style in PART_STYLES if style.fullmatch(match[2])]
    return "", []


def expand_results(match, limit):
    kind, numbers = match.groups()
    singular = next(name for name, pattern in RESULT_KINDS.items() if re.fullmatch(pattern, kind, re.I))
    plural = kind.rstrip(".").lower().endswith(("s", "§§"))
    range_separator = DASH_RANGE + (r"|-" if plural else "")
    parts = re.split(rf"({LIST}|\s*(?:{range_separator})\s*)", numbers, flags=re.I)
    previous = None
    parent, styles = "", []
    for i in range(0, len(parts), 2):
        number = normalize_locator(parts[i])
        bare = re.fullmatch(r"\(([^()]*)\)", number)
        if bare and singular == "equation":
            # Each parenthesized equation label is a complete locator.
            number = bare[1]
        elif bare and previous:
            # Keep the styles compatible with every sibling in this list.
            # A single (i) alone could be either a letter or a Roman numeral.
            styles = [style for style in styles if style.fullmatch(bare[1])]
            if not styles:
                raise UnparsedLocator("ambiguous part continuation")
            number = parent + number
        else:
            if bare:
                standalone = re.search(r"\d", bare[1]) or (len(bare[1]) > 1 and re.fullmatch(ROMAN, bare[1], re.I))
                if len(parts) > 1 or not standalone:
                    raise UnparsedLocator("part has no preceding number")
                number = bare[1]
            if previous and "(" in previous and re.fullmatch(r"[a-z]", number):
                raise UnparsedLocator("mixed part and identifier list")
            parent, styles = numbered_part(number)
        if not re.fullmatch(NUMBER, number, re.I):
            raise UnparsedLocator("unrecognized or incomplete locator")
        if previous and not LIST_SEPARATOR.fullmatch(parts[i - 1].strip()):
            if not re.fullmatch(r"[-–—]|to|through", parts[i - 1].strip(), re.I):
                raise UnparsedLocator("ambiguous locator separator")
            for n in range_interior(previous, number, limit):
                yield f"{singular} {n}"
        yield f"{singular} {number}"
        previous = number


def parsed_results(match, limit):
    try:
        return list(expand_results(match, limit)), ""
    except UnparsedLocator as error:
        return [], str(error)


BLOCK_END = re.compile(r"\n[^\S\n]*\n|\n(?=[ \t]*(?:#{1,6} |[-*+] ))")


def paragraph_spans(text):
    start = 0
    for boundary in BLOCK_END.finditer(text):
        yield start, boundary.start()
        start = boundary.end()
    yield start, len(text)


def numbered_results(text, limit=2048):
    return [result for start, end in paragraph_spans(text)
            for match in RESULTS.finditer(text, start, end) for result in parsed_results(match, limit)[0]]


SENTENCE_ABBREVIATION = re.compile(r"\b(?:et al|e\.g|i\.e|cf|pp?)\.")
SENTENCE_END = re.compile(r"""[.!?](?:["'”’)]*)(?=\s|$)""")


def sentence_spans(text):
    for start, end in paragraph_spans(text):
        for left, right in paragraph_sentences(text[start:end]):
            yield start + left, start + right


def paragraph_sentences(text):
    # Preserve offsets while protecting punctuation internal to tokens.
    masked = list(text)
    for pattern in (RESULTS, AUTHOR_DATE, BRACKET, LOCATOR, SENTENCE_ABBREVIATION):
        for m in pattern.finditer(text):
            end = m.end()
            if pattern is LOCATOR:
                end = m.start() + len(m[0].rstrip(".,;:!?"))
            masked[m.start():end] = "x" * (end - m.start())
    start = 0
    for boundary in SENTENCE_END.finditer("".join(masked)):
        yield start, boundary.start()
        start = boundary.end()
    yield start, len(text)


def bibliography_keys(text, known):
    return [key for key in sorted(known)
            if re.search(r"(?<![\w./-])" + re.escape(key) + r"(?![\w./-])", text)]


def citation_labels(text, known=()):
    brackets = list(BRACKET.finditer(text))
    for match in brackets:
        # Pinpoints within brackets belong to the preceding key.
        for part in re.finditer(r"[^;]+", match[1]):
            # Preserve the brackets for single-entry citations and the individual
            # entry for grouped citations such as [L, Thm 1; K, Lemma 2].
            left, right = match.span()
            if part.span() != (0, len(match[1])):
                left, right = match.start(1) + part.start(), match.start(1) + part.end()
            result = RESULTS.search(part[0])
            prefix = (part[0][:result.start()] if result else part[0]).strip(" ,;")
            # A linked author/title caption can contain commas within the author list.
            if (text[match.end():].startswith("(") and not bibliography_keys(prefix, known)
                    and (title := re.fullmatch(r"(.+?),\s*([*_]).+\2", prefix))):
                yield title[1], left, right
            elif part[0].strip() in known:
                yield part[0].strip(), left, right
            elif AUTHOR_DATE.fullmatch(prefix):
                yield prefix, left, right
            else:
                for i, key in enumerate(re.split(r"\s*,\s*", prefix)):
                    members = bibliography_keys(key, known)
                    if members:
                        for member in members:
                            yield member, left, right
                    elif key and (i == 0 or re.fullmatch(r"@?[\w^][\w:/+?.-]*", key)):
                        yield key.lstrip("@"), left, right
            # Captions may put the source after its numbered result.
            if result:
                for key in bibliography_keys(part[0][result.end():], known):
                    if key not in bibliography_keys(prefix, known):
                        yield key, left, right
    for match in AUTHOR_DATE.finditer(text):
        if not any(a.start() <= match.start() < a.end() for a in brackets):
            yield match[0], match.start(), match.end()


def citation_requirements(text, known, limit, *, holds=None):
    """Yield key, result and both spans. Enumerate results before assigning keys."""
    text = re.sub(r"(?<!\\)\$[^$\n]+(?<!\\)\$", lambda m: " " * len(m[0]), text)
    for start, end in sentence_spans(text):
        sentence = text[start:end]
        labels = [label for label in citation_labels(sentence, known) if label[0].strip()]
        if not labels:
            continue
        cited = set()
        for match in RESULTS.finditer(sentence):
            direct = []
            for label in labels:
                _, left, right = label
                if (left <= match.start() < right
                        or (match.end() <= left and ATTRIBUTION.fullmatch(sentence[match.end():left]))
                        or (right <= match.start() and re.fullmatch(r"[,;:]?\s*", sentence[right:match.start()]))):
                    direct.append(label)
            contained = [label for label in labels if label[1] <= match.start() < label[2]]
            owners = contained or labels
            if not contained and len(direct) == 1:
                _, left, right = direct[0]
                # A result next to a coordinated citation ("of [L] and [K]")
                # has no single owner.
                grouped = any(re.fullmatch(r"\s*(?:,|,?\s*and|&)\s*", sentence[end:left] if end <= left
                                           else sentence[right:begin], re.I)
                              for _, begin, end in labels if end <= left or right <= begin)
                if not grouped:
                    owners = direct
            for key, left, right in owners:
                cited.add((key, left, right))
                try:
                    results, problem = parsed_results(match, limit)
                    if problem and holds is not None:
                        holds.append((key, match[0], start + match.start(), start + match.end(), problem))
                except PipelineError as error:
                    line = text.count("\n", 0, start + match.start()) + 1
                    raise PipelineError(f"Manuscript citation [{key}], {match[0]} at line {line}: {error}") from error
                for result in results:
                    yield key, result, start + left, start + right, start + match.start(), start + match.end()
        for key, left, right in labels:
            if key in known and (key, left, right) not in cited:
                yield key, "", start + left, start + right, start + left, start + right


def reference_span(reference):
    line, start, stop, *_, locator = reference.split(":")
    return int(line), int(start), int(stop), locator


# Treat a printed DOI as its resolver URL. Consume complete URLs first so a DOI
# inside a publisher URL does not replace the URL the reader actually follows.
DOI = r"""10\.\d{4,9}/[^\s<>"'`|]+"""
LOCATOR = re.compile(rf"{EXTERNAL_URL.pattern}|(?<![\w/]){DOI}", re.I)


def locator_occurrences(text):
    for match in LOCATOR.finditer(text):
        raw = match[0]
        if text[max(0, match.start() - 2):match.start()] == "](":
            # Stop at the closing Markdown delimiter even when a footnote or
            # punctuation is attached to the link with no intervening space.
            depth = 0
            for i, char in enumerate(raw):
                if char == ")" and not depth:
                    raw = raw[:i]
                    break
                depth += (char == "(") - (char == ")")
        raw = trim_url_punctuation(raw)
        locator = unescape(raw)
        if raw.startswith("10."):
            locator = "https://doi.org/" + locator
        yield match.start(), match.start() + len(raw), locator


def manuscript_locators(text):
    return {url for _, _, url in locator_occurrences(text)}


def external_manuscript(source, refs, *, findings=None, local_sources=(), coordinates=False, scoped=False):
    """Mask checked internal references, retaining manuscript line and column coordinates."""
    masked = list(source)
    internal = []
    known = {m[1] for start, _, stop in bibliography_entry_spans(source)
             if (m := BIB_LABEL.match(source[start:stop])) and m[1]}

    def check(start, end, verify, *args):
        try:
            return verify(*args)
        except PipelineError as error:
            if findings is None:
                raise
            line = source.count("\n", 0, start) + 1
            column = start - source.rfind("\n", 0, start)
            findings.append(dict(line=line, column=column, reference=source[start:end], reason=str(error)))
            return True  # The failed reference is internal and stays out of the worker packet.

    def hide(start, end):
        internal.append(dict(line=source.count("\n", 0, start) + 1, reference=source[start:end]))
        if coordinates:
            internal[-1].update(span=[start, end], column=start - source.rfind("\n", 0, start))
        masked[start:end] = " " * (end - start)

    # A comma before another line number belongs to the same file reference.
    parts = re.compile(r"(?:[^,;]|,(?=\s*\d))+")

    def hide_link(start, end, caption):
        # Preserve the caption coordinates for the worker's evidence rows.
        if scoped:
            hide(start, end)
            return
        if bibliography_keys(caption, known):
            start += len(caption) + 2
        else:
            for part in parts.finditer(caption):
                check(start + 1 + part.start(), start + 1 + part.end(), refs.check_key, part[0].strip(), known)
        hide(start, end)

    for start, end, url in locator_occurrences(source):
        if url.partition("#")[0] in local_sources:
            continue
        if check(start, end, refs.check_url, url):
            line_start = source.rfind("\n", 0, start) + 1
            caption = re.search(r"\[([^]\n]+)\]\($", source[line_start:start])
            if caption and source[end:end + 1] == ")":
                hide_link(line_start + caption.start(), end + 1, caption[1])
            else:
                hide(start, end)

    for link in re.finditer(r"\[([^]\n]+)\]\(([^()\s]+\.lean)(?:#([^()\s]+))?\)", "".join(masked)):
        target = urlsplit(link[2])
        if target.scheme or target.netloc:
            continue
        path = unquote(target.path).removeprefix("/").removeprefix("./")
        if path not in refs.files:
            path = path.removeprefix(refs.prefix)
        check(*link.span(), refs.check_file_anchor, path, link[3])
        hide_link(*link.span(), link[1])

    # Internal Lean anchors are single-line references.
    for bracket in re.finditer(r"\[([^]\n]+)\]", "".join(masked)):
        if bracket[1] in known:
            continue
        for part in parts.finditer(bracket[1]):
            left, right = bracket.start(1) + part.start(), bracket.start(1) + part.end()
            if check(left, right, refs.check_key, part[0].strip(), known):
                if part.span() == (0, len(bracket[1])):
                    hide(*bracket.span())
                else:
                    hide(left, right)
    for code in re.finditer(r"`([^`\n]+)`", "".join(masked)):
        if check(*code.span(), refs.check_key, code[1], known):
            hide(*code.span())
    return "".join(masked), internal


def concordance_references(source, refs):
    """Check source locators in their own coordinates, outside the literature inventory."""
    from repair_evidence import LEAN

    findings = []
    visible, internal = external_manuscript(source, refs, findings=findings, coordinates=True, scoped=True)
    for match in LEAN.finditer(visible):
        line = source.count("\n", 0, match.start()) + 1
        column = match.start() - source.rfind("\n", 0, match.start())
        reference = match[0]
        try:
            first, last = match["start"], match["end"]
            refs.check_file(match["file"], f"{first}-{last}" if last else first)
        except PipelineError as error:
            findings.append(dict(line=line, column=column, reference=reference, reason=str(error)))
        else:
            internal.append(dict(line=line, column=column, reference=reference, span=list(match.span())))
    return dict(path=CONCORDANCE, internal=internal, findings=findings)


def resolver_doi(url):
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.netloc.lower() not in {"doi.org", "dx.doi.org"}:
        return None
    path = unquote(parsed.path.removeprefix("/"))
    return path.casefold() if re.fullmatch(DOI, path, re.I) else None


MISSING_REASON = "not covered by the citation worker"


class MissingCoverage(PipelineError):
    def __init__(self, missing):
        self.items = [{k: row[k] for k in ("key", "result", "line")} for row in missing]
        super().__init__("Missing citation evidence for " + ", ".join(
            f"[{r['key']}] at line {r['line']}: {r['result']}" for r in self.items))


def missing_row(key, result, line, start, end):
    return dict(key=key, result=result, line=line, reference=f"{line}:{start}:{end}:{result}",
                checked=MISSING_REASON, reason=MISSING_REASON, status="UNVERIFIABLE", url="", quote="")


def check_result_coverage(lines, keys, rows, passages, citations, empty_entries):
    missing = []
    offsets = [0, *accumulate(len(line) + 1 for line in lines)]
    normalized = "\n".join(lines)
    used = set()
    range_limit = max(2048, len(rows))
    holds = []
    for key, result, left, right, a, b in citation_requirements(normalized, keys, range_limit, holds=holds):
        key_line = bisect_right(offsets, left)
        base, line_end = offsets[key_line - 1:key_line + 1]
        key_end = min(right, line_end - 1)  # A wrapped caption starts on the quoted line.
        wrapped = a < base or b >= line_end
        candidates = []
        for lo, hi, locator, index in passages.get(key_line, []):
            if index in used or rows[index].get("key", key).strip("[]") != key or result != locator:
                continue
            if base + lo <= left and key_end <= base + hi and (wrapped or base + lo <= a and b <= base + hi):
                # A row quoting several keys must say which one it verifies.
                if result and "key" not in rows[index] and len(set(
                        label for label, _, _ in citation_labels(rows[index]["passage"]))) > 1:
                    continue
                candidates.append(("reason" in citations[index], hi - lo, index))
        if not candidates:
            missing.append(missing_row(key, result, key_line, left - base, key_end - base))
            continue
        index = min(candidates)[-1]
        used.add(index)
        if result:
            citations[index]["key"] = key
    # Only a row bound to a complete frozen occurrence can certify a numbered
    # result. In particular a substring ending inside a numeral is insufficient.
    for line, spans in passages.items():
        for _, _, result, index in spans:
            if result and index not in used and "reason" not in citations[index]:
                hold_row(citations[index], rows[index], index, result, lines[line - 1],
                         "does not match a complete numbered citation in the manuscript")
    for key, locator, start, end, problem in holds:
        line = bisect_right(offsets, start)
        column = start - offsets[line - 1]
        held = missing_row(key, locator, line, column, end - offsets[line - 1])
        held["reason"] = held["checked"] = f"[{key}] {locator} at line {line}: {problem}"
        citations.append(held)
    missing_lines = {row["line"] for row in missing}
    for first, last, entry in empty_entries:
        if not any(i in missing_lines for i in range(first, last + 1)):
            missing.append(entry)
    citations.extend(missing)
    # Several key-specific rows can legitimately quote the same characters.
    # Keep each ruling addressable while retaining historical single-row IDs.
    counts = {}
    for row in citations:
        ref = row["reference"]
        counts[ref] = counts.get(ref, 0) + 1
        if counts[ref] > 1:
            span, result = ref.rsplit(":", 1)
            row["reference"] = f"{span}:{counts[ref]}:{result}"
    return missing


def hold_row(clean, row, index, result, content, problem):
    labels = list(citation_labels(row["passage"])) or list(citation_labels(content))
    key = row.get("key") or ", ".join(dict.fromkeys(k for k, _, _ in labels)) or "(unknown)"
    line = row.get("line")
    line = line if type(line) is int else "(unknown)"
    reason = f"Row {index + 1}: [{key}] {result} at line {line} {problem}"
    clean.update(key=key, line=line, result=result, reason=reason, status="UNVERIFIABLE")


def manuscript_lines(source):
    # Keep Unicode spaces (including NEL and U+2028) at their printed columns.
    return source.replace("\r\n", "\n").split("\n")


def validate_citations(rows, source, disallowed, logged_hosts=(), lean_refs=None, *, retry=None,
                       local_sources=None, frozen_only=False, scoped=False):
    if not isinstance(rows, list):
        raise PipelineError("Expected a list of citation evidence")
    local_sources = local_sources or {}
    initial_count = len(rows)
    if retry is not None:
        retry_rows, retry_hosts = retry
        rows = rows + retry_rows
    lines = manuscript_lines(source)
    citations = []
    sources = {}
    fetches = {}
    passages = {}
    limits = dict(checked=1024, passage=2048, url=2048, quote=2048, status=16,
                  correction=512, result=128, key=256)
    range_limit = max(2048, len(rows))

    def validate_row(index, row, hosts):
        if isinstance(row, dict) and isinstance(row.get("checked"), list) and all(
                isinstance(p, str) and p.strip() for p in row["checked"]):
            row = dict(row, checked="\n\n".join(p.strip() for p in row["checked"]))
        if not isinstance(row, dict):
            raise PipelineError("Incomplete citation evidence")
        problem = None
        if not all(isinstance(row.get(k), str) for k in ("checked", "url", "quote")):
            problem = "Incomplete citation evidence"
        row = row.copy()
        for field, limit in limits.items():
            if field not in row and field not in {"status", "passage", "checked", "quote", "url"}:
                continue
            if not isinstance(row.get(field), str) or len(row[field]) > limit:
                if field in {"key", "result"}:
                    # Cannot bind coverage to a non-string or oversized locator.
                    raise PipelineError("Invalid or oversized citation evidence")
                if field not in {"status", "passage"} and problem is None:
                    problem = "Invalid or oversized citation evidence"
                row[field] = ""
        line = row.get("line")
        row["status"] = report_line(row["status"]).removesuffix(".")
        passage, url, status = row["passage"], row["url"], row["status"]

        def invalid_row(problem, reference=None):
            # An unbound reply row has an identity, but no manuscript coordinates.
            clean = dict(checked="", url="", quote="", reference=reference or f"unbound-row-{index + 1}")
            hold_row(clean, row, index, row.get("result", ""), "", problem)
            clean["checked"] = clean["reason"]
            return clean

        if type(line) is not int or not 1 <= line <= len(lines) or not passage.strip():
            if problem:
                raise PipelineError(problem)
            return invalid_row("has no valid manuscript line or passage")
        content = lines[line - 1]
        matcher = AnchorResolver(content)
        column = row.get("column")
        matches = matcher.matches(passage, column=column - 1 if type(column) is int else None)
        if not matches or ("column" in row and type(column) is not int):
            return invalid_row(matcher.diagnostic(f"citation row {index + 1}, line {line}", passage,
                                                  label="does not quote the frozen passage at the reported location"))
        start, end = matches[0]
        passage = content[start:end]
        results = [] if scoped else numbered_results(passage, range_limit)
        inferred = results[0] if len(results) == 1 and status != "VERIFIED" else ""
        result = row.get("result", inferred)
        if not BLOCK_END.search(result) and (match := RESULTS.fullmatch(result)):
            parsed, _ = parsed_results(match, range_limit)
            if len(parsed) == 1:
                result = parsed[0]
        result = result.lower()
        ref = f"{line}:{start}:{start + len(passage)}:{result}"
        if len(ref) > 256:
            raise PipelineError("Oversized citation reference")
        passages.setdefault(line, []).append((start, start + len(passage), result, index))
        if problem:
            raise PipelineError(problem)
        if status not in {"VERIFIED", "CORRECTED", "UNVERIFIABLE"} or not row["checked"].strip():
            return invalid_row("has an invalid citation verdict", ref)
        clean = {k: row[k] for k in ("checked", "url", "quote", "status")}
        clean["reference"] = ref
        if url and not citation_host(url):
            raise PipelineError("Citation evidence requires an HTTP(S) URL")
        local = local_sources.get(url.partition("#")[0])
        if url and not local and lean_refs and lean_refs.target(url) is not None:
            raise PipelineError("Internal Lean URL returned as external evidence")
        if url and status != "UNVERIFIABLE":
            check_citation_host("citation verification", citation_host(url), disallowed)
        if not scoped and not result and (match := RESULTS.search(passage)):
            hold_row(clean, row, index, match[0], lines[line - 1], "requires a single exact locator")
            return clean
        if status == "CORRECTED":
            if not url or not clean["quote"].strip():
                raise PipelineError("Corrected citation requires a URL and source quotation")
            if local:
                receipt, text = local
                if not contains(text, clean["quote"]):
                    raise PipelineError(AnchorResolver(text).diagnostic(
                        f"citation row {index + 1}", clean["quote"], label="corrected source quotation"))
                fetches[url] = receipt
            elif hosts and citation_host(url) not in hosts:
                raise PipelineError(f"Citation host absent from fetch record: {url}")
            if not row.get("correction", "").strip():
                raise PipelineError("Corrected citation requires the correct value")
            clean["correction"] = row["correction"]
        elif status == "VERIFIED":
            clean["status"] = "UNVERIFIABLE"
            if url and clean["quote"].strip():
                sources.setdefault(url, []).append((index, manuscript_locators(passage)))
        elif classification := source_problem(row):
            clean["problem"] = classification
        return clean

    def row_error(index, error):
        fields = rows[index] if isinstance(rows[index], dict) else {}
        result = fields.get("result")
        if not isinstance(result, str) or len(result) > limits["result"]:
            result = ""
        passage = fields.get("passage")
        if not result and isinstance(passage, str) and len(passage) <= limits["passage"]:
            match = RESULTS.search(passage)
            result = match[0] if match else None
        line = fields.get("line")
        line = line if type(line) is int else "(unknown)"
        return f"Citation row {index + 1}, result {result or '(unspecified)'!r}, line {line}: {error}"

    for index, row in enumerate(rows):
        hosts = logged_hosts if index < initial_count else retry_hosts
        try:
            citations.append(validate_row(index, row, hosts))
        except (PipelineError, ValueError) as error:
            reason = row_error(index, error)
            ref = f"unbound-row-{index + 1}"
            # A failure after the location check still covers that occurrence.
            line = row.get("line") if isinstance(row, dict) else None
            spans = passages.get(line, []) if type(line) is int else []
            if spans and spans[-1][3] == index:
                start, end, result, _ = spans[-1]
                ref = f"{line}:{start}:{end}:{result}"
            citations.append(dict(checked=reason, url="", quote="", status="UNVERIFIABLE",
                                  reason=reason, reference=ref))
    keys = set()
    empty_entries = []
    for start, body, stop in bibliography_entry_spans(source):
        if not source[body:stop].strip() and not BIB_LABEL.match(source[start:body]):
            continue
        first = source.count("\n", 0, start) + 1
        last = first + source[start:stop].rstrip().count("\n")
        match = BIB_LABEL.match(source[start:stop])
        if match and match[1]:
            keys.add(match[1])
        if not any(i in passages for i in range(first, last + 1)):
            column = start - source.rfind("\n", 0, start) - 1
            # Identify an unlabelled bibliography entry by its printed text.
            key = ((match[1] or match[2]).strip() if match else "") or source[start:stop].strip()
            empty_entries.append((first, last, missing_row(key, "", first, column, len(lines[first - 1]))))
    missing = [] if scoped else check_result_coverage(lines, keys, rows, passages, citations, empty_entries)
    # Keep final URLs for comparison. Release each source body after checking its quotes.
    targets = {}

    def retrieve(url, index):
        if local := local_sources.get(url.partition("#")[0]):
            receipt, text = local
            fetches[url] = receipt
            targets[url] = receipt["url"]
            return text
        if frozen_only:
            targets[url] = None
            return ""
        try:
            fetched = fetch_text(url, disallowed, lean_refs)
        except (PipelineError, ValueError) as error:
            targets[url] = None
            citations[index]["reason"] = row_error(index, error)
            return ""
        if fetched is None:
            targets[url] = None
            return ""
        final, when, text = fetched
        targets[url] = final
        fetches[url] = dict(url=final, retrieved_at=when, sha256=sha256(text.encode()).hexdigest())
        return text

    def matches_locator(locator, url, index):
        final = targets[url]
        if locator in {url, final}:
            return True
        printed = resolver_doi(locator)
        cited = resolver_doi(url) or resolver_doi(final)
        if printed and cited:
            return printed == cited
        if locator not in targets:
            retrieve(locator, index)
        return targets[locator] == final

    quoted = []
    for url, candidates in sources.items():
        candidates = [(i, locators) for i, locators in candidates if "reason" not in citations[i]]
        if not candidates:
            continue
        matcher = AnchorResolver(retrieve(url, candidates[0][0]))
        for index, locators in candidates:
            if matcher.matches(citations[index]["quote"]):
                quoted.append((index, locators))
    for index, locators in quoted:
        row = citations[index]
        if all(matches_locator(locator, row["url"], index) for locator in locators) and "reason" not in row:
            row["status"] = "VERIFIED"
    for index, clean in enumerate(citations[:len(rows)]):
        if (clean["status"] == "UNVERIFIABLE" and "reason" not in clean
                and isinstance(rows[index].get("status"), str)
                and report_line(rows[index]["status"]).removesuffix(".") == "VERIFIED"):
            clean["reason"] = row_error(index, "Source quotation or locator could not be verified")
    # Bind a verdict to each physical occurrence, even when a worker quotes only
    # a nearby key or another copy of the same URL on the same line.
    for line, content in enumerate(lines, 1):
        for start, end, locator in locator_occurrences(content):
            candidates = [citations[index] for lo, hi, _, index in passages.get(line, [])
                          if lo <= start and end <= hi and citations[index]["status"] != "CORRECTED"
                          and "locator_reference" not in citations[index]]
            if candidates:
                row = min(candidates, key=lambda r: r["status"] != "VERIFIED")
            else:
                row = missing_row(content[start:end], "", line, start, end)
                missing.append(row)
                citations.append(row)
            row.update(locator=locator, locator_reference=f"{line}:{start}:{end}")
    if missing and retry is None:
        raise MissingCoverage(missing)
    return citations, fetches


def projected_span(old, new, start, end):
    """Map one occurrence through the line edit, retaining insertions at its edges."""
    mapped = []
    for op, i, j, k, l in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if i < end and start < j:
            if op == "equal":
                k += max(start - i, 0)
                l -= max(j - end, 0)
            mapped.append((k, l))
        elif op == "insert" and start <= i <= end:
            mapped.append((k, l))
    return mapped[0][0], mapped[-1][1]


def result_occurrences(text):
    for key, result, left, right, a, b in citation_requirements(text, set(), 2048):
        yield key, result, min(left, a), max(right, b)


def correction_applied(old, new, start, end, locator, value, references):
    passage = old[start:end]
    if not locator:
        # Older ledgers only stored the passage. Infer its result if unambiguous.
        results = numbered_results(passage)
        if len(results) == 1:
            locator = results[0]
        elif results and (numbered_results(value) or re.fullmatch(NUMBER, value, re.I)):
            return False
    wanted = numbered_results(value)
    if locator and re.fullmatch(NUMBER, value, re.I):
        wanted = [locator.split()[0] + " " + value.lower()]
    if locator and wanted:
        # Project just the citation that supplied the corrected result, even if
        # the worker quoted a whole sentence with several unrelated citations.
        matches = [(key, a, b) for key, result, a, b in result_occurrences(passage) if result == locator]
        if len(matches) != 1 or len(wanted) != 1:
            return False
        key, a, b = matches[0]
        original = passage[a:b]
        slot = numbered_results(original).index(locator)
        left, right = projected_span(old, new, start + a, start + b)
        revised = list(result_occurrences(new[left:right]))
        if any((k, result) == (key, locator) for k, result, _, _ in revised) or slot >= len(revised):
            return False
        new_key, result, a, b = revised[slot]
        required_key = re.search(r"\[([^],]+)", value)
        if new_key != (required_key[1] if required_key else key) or result != wanted[0]:
            return False
        if required_key and value not in new[left + a:left + b]:
            return False
        return any(lo <= left + a and left + b <= hi for lo, hi in references)

    left, right = projected_span(old, new, start, end)
    if re.search(r"(?<!\w)" + re.escape(passage) + r"(?!\w)", new[left:right]):
        return False
    pattern = r"(?<!\w)" + re.escape(value) + r"(?!\w)"
    keys = set(re.findall(r"\[([^],]+)(?:,|\])", passage))
    for lo, hi in references:
        region = new[max(lo, left):min(hi, right)]
        if keys and "[" not in value and keys.isdisjoint(re.findall(r"\[([^],]+)(?:,|\])", region)):
            continue
        if len(re.findall(pattern, region)) > len(re.findall(pattern, passage)):
            return True
    return False


def correction_blockers(history):
    directory = history[-1][0]
    current = manuscript_lines((directory / "inputs/manuscript.md").read_bytes().decode())
    references = {}
    if CITATIONS in history[-1][1]["hashes"]:
        for row in read_record(directory / "inputs" / CITATIONS)["citations"]:
            if "reference" in row and not row["reference"].startswith("unbound-row-"):
                line, start, end, _ = reference_span(row.get("coordinates", row["reference"]))
                references.setdefault(line - 1, []).append((start, end))
    resolved_repairs = set()
    delta = directory / "delta/result.json"
    if delta.is_file():
        from review_revision import saved_delta_findings
        resolved_repairs = {r["id"] for r in saved_delta_findings(directory) if r["resolved"]}
    blockers = []
    for path, state, rulings in history:
        if CITATIONS not in state["hashes"]:
            continue
        ledger = read_record(path / "inputs" / CITATIONS)
        corrections = [r for r in ledger["citations"] if r["status"] == "CORRECTED"]
        if not corrections:
            continue
        lines = manuscript_lines((path / "inputs/manuscript.md").read_bytes().decode())
        # Only project locations through unambiguous line alignments.
        alignment = SequenceMatcher(None, lines, current, autojunk=False).get_opcodes()
        resolved = set()
        if path != directory and (path / "disposition.json").exists():
            prior = read_record(path / "disposition.json")
            confirmed = {q.split(": ", 1)[0] for q in prior.get("qualifications", [])}
            resolved = {r["id"] for r in prior.get("owner_rulings", [])
                        if r["decision"] == "reject" or r["id"] in confirmed}
            resolved.difference_update(r["id"] for r in rulings if r.get("origin") == "adjudicator")
        for row in corrections:
            if "reference" in row:
                line, start, end, locator = reference_span(row.get("coordinates", row["reference"]))
            else:
                line, locator = row["line"], ""
                start = lines[line - 1].index(row["passage"])
                end = start + len(row["passage"])
            passage = lines[line - 1][start:end]
            reference = row.get("reference", f"{line}:{start}:{end}:{locator}")
            # A current referral carries its own blocker until the owner resolves it.
            if history[-1][1].get("review_policy", 0) < 7 and any(r.get("citation_reference") == reference and r["line"] == line and r["quote"] in passage
                   and not r["contested"] and (report_keyword(r["decision"]) == "reject" or
                   (report_keyword(r["decision"]) in {"accept", "partly"} and r["id"] in resolved_repairs) or
                   (report_keyword(r["decision"]) == "owner-decision" and (path == directory or r["id"] in resolved)))
                   for r in rulings):
                continue
            _, a, b, c, d = next(block for block in alignment if block[1] <= line - 1 < block[2])
            target = c + line - 1 - a if b - a == d - c else None
            if target is None:
                keys = re.findall(r"\[[^],]+(?:,|\])", passage)
                matches = [i for i in range(c, d) if keys and all(key in current[i] for key in keys)]
                if len(matches) == 1 and all(sum(key in old for old in lines[a:b]) == 1 for key in keys):
                    target = matches[0]
            value = row["correction"]
            if target is None or not correction_applied(lines[line - 1], current[target], start, end,
                                                        locator, value, references.get(target, [])):
                blockers.append(f"{path.name}/citation/{reference}: Apply correction {value} at {passage}")
    return blockers
