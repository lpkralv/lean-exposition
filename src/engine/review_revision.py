"""Adjudicate release reports and bind the disposition to the checked bytes."""

from bisect import bisect_right
from collections import Counter
from dataclasses import replace
from datetime import date
import getpass
import hashlib
import difflib
from itertools import accumulate, zip_longest
import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
import unicodedata

from review_history import editorial_step, publish, checkpoint, has_history, packet_identity
import review_prompt as rp
import revisers
import review_parking as parking
import owner_decisions as owner
from attempts import Attempts
from model_config import BACKEND_DEFAULT, Model
from model_json import encodable_reply, manuscript_edit_error
from packet_prompt import INPUT_REQUEST, JSON_LIST, JSON_OBJECT, is_retry, retry_prompt, with_manifest
from portable_build import write_json
from text_match import AnchorResolver, contains, same_passage
import quote_followup
import reply_policy
from review_replies import classifier_stop, matches_manifest, imported_reply, prepare_reply, saved_replies
from review_citations import MISSING_REASON, correction_blockers, verify_citations
from review_paper import PAPER_FILES, PDF, URL, SourcePaper
from release_review import policy_for, reader_hold, REVIEW_POLICY, CITATIONS, DEFAULT_CREDITS_HEADING, check_release_models, citation_block, citation_data, collect_round, freeze, manuscript_credits, next_round, provider_log_text, provider_text, report_findings, supplied_concordance
from report_markup import MAX_REVIEW_TEXT, report_keyword, report_line
from review_quotes import AmbiguousQuote, annotate_reader_quote, quote_regions, quote_too_short
from root_axioms import AXIOM_LOG, STANDARD_AXIOM_RESULTS, classify_axioms
from run_pipeline import CONCORDANCE, Job, PipelineError, RunPaused, input_hash, parse_model_json, read_record


import review_settling as settling
import review_candidate as candidate_review
import review_layout
from manuscript_layout import placement, round_limits


def findings(directory, state):
    originals = {}
    for slot in sorted(state["slots"]):
        report = directory / slot / "report.md"
        # collect_one prepends a five-line attribution. Keep physical report line numbers.
        text = report.read_text(encoding="utf-8").split("\n", 5)[5]
        for body_line, local, observation in report_findings(text, state.get("findings_format")):
            key = f"v{state['version']}/{slot}/{local}"
            originals[key] = dict(report=f"{slot}/report.md", line=5 + body_line, observation=observation)
        slot_record = state["slots"][slot]
        if slot_record.get("unavailable"):
            key = f"v{state['version']}/{slot}/unreadable-reply"
            originals[key] = dict(report=f"{slot}/report.md", line=6, unreadable_review=True,
                                  observation=slot_record.get("unreadable_reply") or slot_record["report_hold"])
        elif prose := slot_record.get("unlisted_prose"):
            key = f"v{state['version']}/{slot}/unlisted-prose"
            originals[key] = dict(report=f"{slot}/report.md", line=6, observation=prose, unclassified_review=True)
        survey = state["slots"][slot].get("citation_survey", {})
        for n, (line, passage) in enumerate(survey.get("reader_only", []), 1):
            key = f"v{state['version']}/{slot}/citation-{n}"
            originals[key] = dict(report=f"{slot}/report.md", line=survey["report_line"],
                                  citation_survey=True,
                                  observation=f"Journal citation survey found no ledger match for manuscript "
                                              f"line {line}: {passage!r}. Check the passage and its source.")
    if state["version"] == 1:
        from claimcheck import FINDING_PREFIX
        from run_pipeline import REQUIRED_EXPOSITION_FINDING

        for key, severity in state.get("internal_gate", {}).get("open_findings", {}).items():
            reference = "evidence/internal-gate"
            unreadable = key.endswith("/ReaderUnreadable")
            observation = f"Unresolved internal gate finding {key}: {severity}. Check the frozen gate reports."
            local = key.rsplit("/", 1)[-1]
            required = local.casefold().startswith(REQUIRED_EXPOSITION_FINDING.casefold())
            if required or local.startswith(FINDING_PREFIX) or key.endswith(("/ReaderUnreadable", "/ReaderObjection")):
                round_name, reader, _ = key.split("/")
                reference += f"/{round_name[1:]}/{reader}.md"
                observation += "\n" + (directory / "inputs" / reference).read_text()
            elif severity in ("MATH-FIX", "MATH-ERROR") or not state.get("auto_review"):
                observation = "[mathematical-error] " + observation
            originals["v1/internal/" + key] = dict(report=reference, line=1, observation=observation)
            if required:
                originals["v1/internal/" + key]["required_exposition"] = True
            if unreadable:
                originals["v1/internal/" + key]["unreadable_review"] = True
            elif key.endswith("/ReaderObjection"):
                originals["v1/internal/" + key]["unclassified_review"] = True
        from review_history import CARRIED_HEADING, CARRIED_REVIEW, carried_review_text
        for number, row in enumerate(state.get("carried_findings", ()), 1):
            observation = carried_review_text([row]).removeprefix("# " + CARRIED_HEADING + "\n")
            originals[f"v1/carried/C{number}"] = dict(report=CARRIED_REVIEW, line=1,
                    carried_review=True, carried_math=row.get("mathematical", False),
                    observation=f"{CARRIED_HEADING}.\n{observation.strip()}")
    return originals


def import_notice(provenance):
    binding = provenance.get("binding", "operator-attested")
    prompt_note = "" if provenance["task_present"] else " Historical prompt unknown."
    if provenance.get("prompt_source") == "manifest":
        prompt_note = " Prompt recovered from dispatch manifest."
    return (f"Imported reply for {provenance['job']}, attempt {provenance['attempt']}. "
            f"Packet binding {binding}.{prompt_note} This run did not dispatch the imported reply. "
            f"Log SHA-256 {provenance['log_sha256']}. "
            f"{provenance['operator']} attested: {provenance['attestation']}")


def receipt_notice(receipt):
    if provenance := receipt.get("provenance"):
        return import_notice(provenance)
    if "packet" in receipt and "result" in receipt and "attempt" not in receipt:
        return "Legacy receipt with unknown binding. Direct dispatch and pre-fix automatic replay used the same format."
    return None


class InputRequest(PipelineError):
    def __init__(self, job, response):
        super().__init__(f"Tool could not read the packet for {job.name}. See auto-diagnostic.txt.")
        self.response = response


class ValidationFailure(PipelineError):
    """Both model reply attempts for an auto stage failed validation."""


class ClassifierPair(ValidationFailure):
    def __init__(self, job, records):
        super().__init__(f"Safety classifier stopped both repair attempts for {job.name}")
        self.stops = [row["id"] for row in records]


def record_input_request(attempts, job, attempt, error):
    path = attempts.path.parent / "auto-diagnostic.txt"
    previous = path.read_text() if path.exists() else ""
    entry = f"Tool defect at {job.name}, attempt {attempt}:\n{error.response}\n"
    if entry not in previous:
        publish(path.parent, path, (previous + entry + "\n").encode())


def editorial(directory, state, attempts, stage, reader, prompt, files, validate, expected_fields,
              *, previous_prompts=(), import_request=None, single_attempt=False, carry=None,
              task_notes="", replaced_input=None, reply=JSON_LIST, allow_retry=True, substitution=None,
              hold_unreadable=None, citation_commentary=False):
    """Keep a successful stage and its exact packet together across budget stops."""
    folder = directory / stage
    folder.mkdir(exist_ok=True)
    engine = state["slots"][reader]["engine"]
    step = editorial_step(state)
    job = Job(step, folder, folder, prompt, Model(**engine),
              False, (), (), grader=stage)
    receipt = folder / "result.json"
    if CONCORDANCE in files:
        frozen = state.get("hashes", {}).get(CONCORDANCE)
        if frozen is not None and input_hash(files[CONCORDANCE], job.name) != frozen:
            raise PipelineError(f"Changed frozen input: {CONCORDANCE}")
        task_notes += (f"Use {CONCORDANCE} to check formal source names and locations. "
                       "Keep source names and locations out of the manuscript. Anchor prose edits only in the manuscript.\n")
    inputs = {name: input_hash(path, job.name) for name, path in files.items()}
    compatible = {prompt} if "review_workflow" in state else {prompt, *previous_prompts}
    bare_prompts = compatible.copy()
    derived = {}
    if CITATIONS in files:
        ledger = citation_data(files[CITATIONS])
        if rp.enabled(state):
            index, derived = rp.citation_index(ledger, True)
            inputs.update({p: hashlib.sha256(b).hexdigest() for p, b in derived.items()})
            prompt = rp.WARNING + "\n" + index + "\n\n" + prompt
            compatible = {prompt}
        else:
            suffix = citation_block(ledger)
            prompt += suffix
            compatible = {p + suffix for p in compatible}
    compatible.add(with_manifest(prompt, inputs,
                                 preface="Return one JSON value in the format specified above.\n" + task_notes))
    prompt = with_manifest(prompt, inputs, reply=reply, preface=task_notes)
    compatible.add(prompt)
    identity = dict(inputs=inputs, prompt=prompt, engine=engine, **packet_identity(state))
    protect_objections = stage.startswith(("delta", "auto-verify", "gate-verify", "auto-readiness"))
    objections = []
    unreadable = ""

    def hold_objections():
        if objections:
            raise reply_policy.UnresolvedReviewFinding(f"{job.name} reported a possible proof problem:\n"
                                                       + "\n".join(objections))

    def parse(response):
        try:
            result = parse_model_json(response, expected_fields=expected_fields, citation_commentary=citation_commentary)
            result = encodable_reply(result)
            if stage == "adjudicate" and isinstance(result, list):
                for row in result:
                    if isinstance(row, dict):
                        row.pop("original_id", None)
                        row.pop("carried_group", None)
        except UnicodeEncodeError as error:
            raise PipelineError(f"Invalid UTF-8 string (lone surrogate) in {job.name}") from error
        except ValueError as error:
            if INPUT_REQUEST.search(response):
                raise InputRequest(job, response) from error
            raise PipelineError(f"Invalid JSON from {job.name}: {error}") from error
        return result

    retry_validation = (getattr(attempts, "retry_validation", False)
                        or hold_unreadable is not None and getattr(attempts, "retry_review_readers", False))

    def retry_allowed(error, *, exhausted):
        return reply_policy.decide(reply_policy.run_for(attempts), job.name, "structural",
                                   "reply", str(error), calls=1, exhausted=exhausted or not allow_retry)
    primary = stage.startswith("auto-repair-batch-") and allow_retry and engine["backend"] == "claude"
    routed = (folder / "substitution.json").is_file()
    ledger_records = attempts.records() if attempts is not None and (routed or not receipt.exists()) else []
    records = [r for r in ledger_records if r["job"] == job.name and r["outcome"] != "access paused"]
    if substitution:
        records = [r for r in records if r["id"] not in substitution["stops"]]
        if allow_retry or len(records) > 1 or (records and records[0]["id"] <= max(substitution["stops"])):
            raise PipelineError(f"Invalid substitution attempts for {job.name}")
    replaced = False
    if replaced_input:
        current = []
        for record in records:
            bound = read_record(folder / f"reply-{record['id']}.json")
            if bound and replaced_input not in bound.get("packet", {}).get("inputs", {}):
                replaced = True
            else:
                current.append(record)
        records = current

    retry_tasks = {}
    for path in folder.glob("validation-*.json"):
        number = path.stem.removeprefix("validation-")
        if not number.isdecimal():
            continue
        bound = read_record(folder / f"reply-{number}.json")
        historical = bound.get("packet", {}).get("prompt")
        diagnostic = read_record(path)
        message = diagnostic.get("message")
        if (isinstance(message, str) and isinstance(historical, str) and not is_retry(historical)
                and matches_manifest(bound, directory.parents[1].name, job.name, int(number),
                                     dict(identity, prompt=historical), inputs)):
            retry_tasks[historical] = message
            if hold_unreadable:
                unreadable = message
            if protect_objections and not receipt.exists():
                raw = path.with_name(f"reply-{number}.raw")
                objection = diagnostic.get("unparsed_reply", diagnostic.get("review_objection"))
                if raw.is_file():
                    try:
                        response = provider_log_text(job, raw.read_bytes())
                    except PipelineError:
                        pass
                    else:
                        try:
                            parse(response)
                        except PipelineError:
                            objection = response
                if objection and objection not in objections:
                    objections.append(objection)

    def with_retries(prompts):
        return prompts | {retry_prompt(text, legacy=legacy) for text in prompts for legacy in (False, True)} | {
            retry_prompt(text, retry_tasks[text], legacy=legacy)
            for text in prompts if text in retry_tasks for legacy in (False, True)}

    def stopped_pair(history):
        # Require both dispatch-bound replies, including the original retry prompt.
        # Older validation sidecars can describe the stop as a packet read error.
        if not primary or len(history) < 2:
            return
        pair = history[:2]
        if [row.get("kind") for row in pair] != ["initial", "retry"]:
            return
        replies = list(saved_replies(job, pair, identity, with_retries(compatible), inputs, include_stops=True))
        if (len(replies) == 2 and is_retry(replies[0][1]) and not is_retry(replies[1][1])
                and all(classifier_stop(raw.decode("utf-8", errors="replace")) for raw, _, _ in replies)):
            return replies

    if routed and not substitution and primary:
        if not stopped_pair(records):
            raise PipelineError(f"Missing classifier evidence for {job.name}")
        # Once the substitute has started, replay its bound receipt or hold.
        # A pending route can still recover a newly readable original answer.
        if len(records) > 2:
            raise ClassifierPair(job, records[:2])

    def record_validation(attempt, error):
        nonlocal unreadable
        message = str(error)
        if hold_unreadable:
            unreadable = message
        if attempt is not None:
            raw = folder / f"reply-{attempt}.raw"
            if engine["backend"] == "claude" and raw.exists() and classifier_stop(raw.read_text(errors="replace")):
                message += " Safety classifier stop recorded in the repair log."
            write_json(folder / f"validation-{attempt}.json", dict(message=message))
        if isinstance(error, InputRequest):
            record_input_request(attempts, job, attempt, error)
        return message

    def failed_dispatch(attempt, error, recovered):
        message = record_validation(attempt, error)
        if not recovered:
            retry_tasks[prompt] = message
        if not retry_validation or not retry_allowed(message, exhausted=bool(records) or recovered):
            hold_objections()
            if primary:
                history = [r for r in attempts.records() if r["job"] == job.name]
                if stopped_pair(history):
                    raise ClassifierPair(job, history[:2]) from error
            raise ValidationFailure(message) from error
        return retry_prompt(prompt, message)

    if receipt.exists():
        if import_request:
            raise PipelineError(f"Already completed {job.name}")
        saved = read_record(receipt)
        if substitution and (not records or saved.get("attempt") != records[0]["id"]):
            raise PipelineError(f"Missing substitution attempt for {job.name}")
        if saved.get("substitution") != substitution:
            raise PipelineError(f"Changed repair substitution for {job.name}")
        historical = saved["packet"].get("prompt")
        allowed = compatible | (bare_prompts if state.get("review_policy", 0) < 3 and not rp.enabled(state) else set())
        if carry is not None and saved.get("carried_forward_checks"):
            carry.checks.update(saved["carried_forward_checks"])
            allowed.update(text + carry.instruction() for text in list(allowed))
        allowed = with_retries(allowed)
        provenance = saved.get("provenance", {})
        if not rp.enabled(state) and provenance.get("imported") and provenance.get("task_present") is False:
            allowed.add(None)
        if historical not in allowed or saved["packet"] != dict(identity, prompt=historical):
            raise PipelineError(f"Changed inputs to completed {job.name}")
        if state.get("review_policy", 0) >= 7:
            attempt = saved.get("attempt", provenance.get("attempt"))
            raw = folder / f"reply-{attempt}.raw"
            manifest = read_record(raw.with_suffix(".json"))
            if not raw.is_file() or not matches_manifest(manifest, directory.parents[1].name, job.name,
                                                         attempt, saved["packet"], inputs):
                raise PipelineError(f"Missing dispatch-bound evidence for {job.name}")
            actual = parse(provider_log_text(job, raw.read_bytes()))
            if carry is not None and carry.checks:
                carry.apply(actual)
            validate(actual)
            if actual != saved["result"]:
                raise PipelineError(f"Saved outcome differs from the archived response for {job.name}")
        validate(saved["result"])
        return saved["result"]

    if attempts is None:
        raise PipelineError(f"Missing completed review receipt: {job.name}")

    def finish(result, actual_prompt, provenance):
        if hold_unreadable and unreadable:
            if provenance.get("unreadable") and carry is not None:
                carry.apply(result)
            result = hold_unreadable(result, unreadable, exhausted=provenance.get("unreadable", False))
        if substitution:
            provenance["substitution"] = substitution
        write_json(receipt, dict(packet=dict(identity, prompt=actual_prompt), result=result, **provenance))
        if "review_workflow" in state:
            checkpoint()
        return result

    def accept(response, actual_prompt, provenance, *, retry_held=False):
        try:
            result = parse(response)
        except PipelineError:
            if protect_objections and response.strip() and response not in objections:
                objections.append(response)
            raise
        if carry is not None and carry.checks:
            carry.apply(result)
            provenance.update(carried_forward_ids=sorted(carry.checks), carried_forward_checks=carry.checks)
        validate(result)
        if not retry_validation and retry_held and stage == "adjudicate" and any(r.get("requires_repair") for r in result):
            raise PipelineError("Pending adjudication has rows requiring repair")
        return finish(result, actual_prompt, provenance)

    dispatch_inputs = inputs.copy()
    if CITATIONS in files and state.get("review_policy", 0) < 3:
        projected = (json.dumps(ledger, indent=2, ensure_ascii=False) + "\n").encode()
        dispatch_inputs[CITATIONS] = hashlib.sha256(projected).hexdigest()

    if import_request:
        frozen = {name: digest for name, digest in state["hashes"].items() if not name.startswith("briefs/")}
        frozen.update({f"{slot}/report.md": slot_state["report_sha256"] for slot, slot_state in state["slots"].items()})
        for name, digest in frozen.items():
            if inputs.get(name) != digest:
                raise PipelineError(f"Changed input for {job.name}: {name}")
        if inputs["manuscript.md"] != state["manuscript_sha256"]:
            raise PipelineError("Changed manuscript digest")
        raw, historical, provenance = imported_reply(job, records, import_request, identity, compatible, dispatch_inputs,
                                                       use_manifest_prompt=rp.enabled(state))
        if "review_workflow" in state and provenance["binding"] != "manifest-verified":
            raise PipelineError("Import requires the frozen workflow packet manifest")
        return accept(provider_log_text(job, raw), historical, {"provenance": provenance})

    retry_failed = getattr(attempts, "retry_editorial", False)
    regenerate = False
    retry_task = None
    if carry is None:
        latest = next(saved_replies(job, records, identity, with_retries(compatible), dispatch_inputs, include_stops=primary), None)
    else:
        # Each bound reply sees the checks from all preceding parsed replies.
        # An empty interrupted dispatch leaves the last usable reply in place.
        latest = None
        for record in records:
            allowed = with_retries(compatible | {text + carry.instruction() for text in compatible})
            found = next(saved_replies(job, [record], identity, allowed, dispatch_inputs), None)
            if found is None:
                continue
            latest = found
            preceding = carry.checks.copy()
            try:
                parsed = parse(provider_log_text(job, found[0]))
            except PipelineError:
                continue
            carry.remember(parsed)
        if latest:
            including_latest = carry.checks
            carry.checks = preceding

    def replay(saved):
        raw, historical, attempt = saved
        if primary:
            outcome = next(r["outcome"] for r in records if r["id"] == attempt)
            if outcome not in {None, "error", "exit 0"}:
                raise reply_policy.UnusableReply(f"Unsuccessful Claude repair dispatch ({outcome})")
        return accept(provider_log_text(job, raw), historical, {"attempt": attempt}, retry_held=retry_failed)

    if latest:
        _, historical, attempt = latest
        try:
            return replay(latest)
        except (RunPaused, reply_policy.UnresolvedReviewFinding):
            raise
        except PipelineError as error:
            if not allow_retry:
                message = record_validation(attempt, error)
                hold_objections()
                raise ValidationFailure(message) from error
            if retry_validation:
                message = record_validation(attempt, error)
                if not retry_allowed(message, exhausted=is_retry(historical) or any(r["id"] > attempt for r in records)):
                    hold_objections()
                    if hold_unreadable:
                        return finish([], historical, {"attempt": attempt, "unreadable": True})
                    if pair := stopped_pair(records):
                        # A validator upgrade can also recover the initial answer.
                        # Preserve its original diagnostic binding the retry prompt.
                        try:
                            return replay(pair[1])
                        except RunPaused:
                            raise
                        except PipelineError:
                            raise ClassifierPair(job, records[:2]) from error
                    raise ValidationFailure(message) from error
                retry_tasks[prompt] = message
                retry_task = retry_prompt(prompt, message)
                retry_failed = regenerate = True
            elif isinstance(error, InputRequest):
                record_input_request(attempts, job, attempt, error)
                # A later start consumes the retry even without a complete response.
                if is_retry(historical) or any(r["id"] > attempt for r in records):
                    raise
                retry_failed = regenerate = True
            elif not retry_failed:
                failure = RetryUnavailable if single_attempt else PipelineError
                raise failure(f"Saved {job.name} attempt {attempt} failed validation: {error}. "
                              "Use --retry-editorial for a new call.") from error
            if carry is not None:
                carry.checks = including_latest
                prompt += carry.instruction()
                identity = dict(identity, prompt=prompt)

    if substitution and records:
        raise ValidationFailure(f"One-shot repair substitution already used for {job.name}")
    if not allow_retry and records:
        raise ValidationFailure(f"No valid reply for {job.name} after its reconciliation call")
    if single_attempt:
        if records and not retry_failed:
            raise RetryUnavailable(f"{job.name} attempt already used without a valid reply. Use --retry-editorial for a new call.")
        if stage == "revise-retry" and attempts.call_cap is not None and len(ledger_records) >= attempts.call_cap:
            raise RetryUnavailable("No call budget for revision retry")
    if records and not retry_failed:
        raise PipelineError(f"No reusable reply for {job.name}. Use --retry-editorial for a new call.")
    for recovered in (regenerate, True):
        dispatch_prompt = (retry_task or retry_prompt(prompt)) if recovered else prompt
        job = replace(job, retry=bool(records) or replaced or recovered)
        if recovered or replaced:
            job.task.write_text(dispatch_prompt, encoding="utf-8")
        login = attempts.admit([job])[job.engine]
        with TemporaryDirectory(dir=attempts.packet_directory(), prefix="exposition-editor-") as temporary:
            packet = Path(temporary).resolve()
            for name, source in files.items():
                destination = packet / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
                if input_hash(destination, job.name) != inputs[name]:
                    raise PipelineError(f"Changed packet file: {name}")
            for name, data in derived.items():
                (packet / name).write_bytes(data)
            if CITATIONS in files and state.get("review_policy", 0) < 3:
                (packet / CITATIONS).write_bytes(projected)
            attempt_id = None

            def prepare(attempt):
                nonlocal attempt_id
                attempt_id = attempt
                return prepare_reply(job, attempt, dict(identity, prompt=dispatch_prompt), dispatch_inputs)

            try:
                response = provider_text(job, packet, dispatch_prompt, attempts, login, read_files=True, prepare=prepare)
            except RunPaused:
                raise
            except reply_policy.UnusableReply as error:
                try:
                    retry_task = failed_dispatch(attempt_id, error, recovered)
                except ValidationFailure:
                    if hold_unreadable:
                        return finish([], dispatch_prompt, {"attempt": attempt_id, "unreadable": True})
                    raise
                continue
            except PipelineError as error:
                if single_attempt and attempt_id is not None:
                    raise RetryUnavailable(str(error)) from error
                raise
            try:
                return accept(response, dispatch_prompt, {"attempt": attempt_id})
            except (RunPaused, reply_policy.UnresolvedReviewFinding):
                raise
            except PipelineError as error:
                if not allow_retry:
                    message = record_validation(attempt_id, error)
                    hold_objections()
                    raise ValidationFailure(message) from error
                if retry_validation:
                    try:
                        retry_task = failed_dispatch(attempt_id, error, recovered)
                    except ValidationFailure:
                        if hold_unreadable:
                            return finish([], dispatch_prompt, {"attempt": attempt_id, "unreadable": True})
                        raise
                elif isinstance(error, InputRequest):
                    record_input_request(attempts, job, attempt_id, error)
                    if not retry_allowed(error, exhausted=bool(records) or recovered):
                        raise
                elif single_attempt and attempt_id is not None:
                    raise RetryUnavailable(str(error)) from error
                else:
                    raise


def write_packet_file(path, text):
    """Preserve dispatch-time evidence when regenerating an identical input."""
    data = text.encode("utf-8")
    publish(path.parent, path, data)


def write_packet_json(path, value):
    write_packet_file(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def evidence(directory, state):
    return {name: directory / "inputs" / name for name in state["hashes"] if not name.startswith("briefs/")}


def require_text(record, fields):
    if not isinstance(record, dict) or any(not isinstance(record.get(key), str) or
                                           not record[key].strip() for key in fields):
        raise PipelineError(f"Review response requires nonempty {', '.join(fields)}")


def reply_text(row, fields):
    """Only prose fields may be assembled from paragraphs."""
    if row.get("reply_error") == "Invalid UTF-8 string (lone surrogate)":
        raise PipelineError(row["reply_error"])
    for key in fields:
        value = row.get(key)
        if key in {"reason", "evidence", "checked"} and isinstance(value, list) and value and all(
                isinstance(part, str) and part.strip() for part in value):
            row[key] = "\n\n".join(part.strip() for part in value)
    require_text(row, fields)
    if any(len(row[key]) > MAX_REVIEW_TEXT for key in fields):
        raise PipelineError("Oversized review field")


def packet_id(key, expected):
    if not isinstance(key, str) or len(key) > 512:
        return None
    if key in expected:
        return key
    # Strip one redundant reader slot only when the remainder is a packet ID.
    prefix, sep, rest = key.partition("/")
    if sep and re.fullmatch(r"(?:adversarial|cold_read|journal|prose|senior)-[1-9][0-9]*", prefix) and rest in expected:
        return rest
    return key


def reconcile_rows(rows, expected, validate, held, *, unbound="unbound-row-"):
    """Bind rows before evaluating verdicts, so a duplicate can never clear an ID."""
    if not isinstance(rows, list):
        raise PipelineError("Review response requires a list of findings")
    expected = set(expected)
    ids = [packet_id(row.get("id"), expected) if isinstance(row, dict) else None for row in rows]
    counts = Counter(ids)
    seen = set()
    output = []
    orphan = 1
    for key, row in zip(ids, rows):
        if key not in expected:
            while f"{unbound}{orphan}" in expected:
                orphan += 1
            label = f"{unbound}{orphan}"
            orphan += 1
            # Preserve the diagnostic on replay of an already held, unbound row.
            reason = f"Unknown or missing finding ID: {key!r}"
            if (isinstance(row, dict) and key == label and isinstance(row.get("reason"), str)
                    and 0 < len(row["reason"]) <= MAX_REVIEW_TEXT):
                reason = row["reason"]
            output.append(held(label, reason))
            continue
        if key in seen:
            continue
        seen.add(key)
        if counts[key] != 1:
            output.append(held(key, f"Duplicated finding ID: {key}"))
            continue
        row["id"] = key
        try:
            validate(row)
        except PipelineError as error:
            row = held(key, str(error))
        output.append(row)
    output.extend(held(key, f"Missing finding ID: {key}") for key in sorted(expected - seen))
    rows[:] = output


def held_ruling(key, reason):
    return dict(id=key, group=key, classification="unclassified", decision="held",
                reason=reason, evidence="", edit="", quote="", line=0, contested=True)


MISSING_CHECK = re.compile(r"adjudicator/missing-check-([1-9][0-9]*)")
# Adjudicators sometimes prefix an added check with a reader or editor path
# slot (editor/missing-check-1, adversarial-1/missing-check-2). Other prefixes stay invalid.
# Only keys that are not original IDs reach this.
CHECK_ALIAS = re.compile(r"(?:(?:editor|prose|cold_read|journal|adversarial|senior)(?:-[1-9][0-9]*)?/)?"
                         r"(missing-check-[1-9][0-9]*)")


def check_label(key):
    match = CHECK_ALIAS.fullmatch(key)
    return "adjudicator/" + match[1] if match else key


def check_labels(rows, originals, prior=None):
    """Map submitted names to contiguous IDs, reserving numbers from earlier replies."""
    prior = prior or {}
    aliases = {check_label(entry["original_id"]): key for key, entry in prior.items()}
    names = {}
    for row in rows:
        key = row.get("id") if isinstance(row, dict) else None
        if isinstance(key, str) and len(key) <= 512 and key not in originals:
            label = check_label(key)
            if re.fullmatch(r"(?:editor|adjudicator)/(?:[^/\s]+/)*[^/\s]+", label):
                names[label] = aliases.get(label, label)
    submitted = set(prior) | set(names.values())
    numbers = [f"adjudicator/missing-check-{n}" for n in range(1, len(submitted) + 1)]
    free = iter(n for n in numbers if n not in submitted)
    normalized = {}
    for label in names.values():
        if label not in normalized:
            normalized[label] = label if label in numbers else next(free)
    return aliases | {name: normalized[label] for name, label in names.items()}


def ruling_ids(rows, originals):
    """Bind submitted names before assigning local numbers to added checks."""
    if not isinstance(rows, list):
        raise PipelineError("Review response requires a list of findings")
    labels = check_labels(rows, originals)
    added = set(labels.values())
    if any(MISSING_CHECK.fullmatch(key) for key in originals):
        raise PipelineError("reserved ID collision")
    aliases = {}
    invalid_groups = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        original_id = row.get("id")
        for field in ("id", "group"):
            raw = row.get(field)
            key = packet_id(raw, originals)
            if not isinstance(key, str):
                continue
            if key not in originals and check_label(key) in labels:
                key = labels[check_label(key)]
                if field == "id" and raw != key:
                    aliases[raw] = key
            elif field == "group" and key not in originals:
                # A submitted group may not anticipate a generated number.
                invalid_groups[id(row)] = f"Invalid ruling for {original_id!r}: unknown group {key!r}"
                continue
            row[field] = key
    return added, aliases, invalid_groups


class PriorChecks:
    def __init__(self, originals):
        self.originals = originals
        self.checks = {}

    def instruction(self):
        if not self.checks:
            return ""
        return ("\nRule on every previously raised check below, using its listed ID. "
                "Include these rulings even if you disagree.\n"
                + json.dumps(self.checks, ensure_ascii=False, sort_keys=True))

    def remember(self, rows):
        if not isinstance(rows, list):
            return
        labels = check_labels(rows, self.originals, self.checks)
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or check_label(row["id"]) not in labels:
                continue
            original = row["id"]
            key = labels[check_label(original)]
            group = row.get("group")
            group = labels.get(check_label(group), group) if isinstance(group, str) else key
            members = [labels.get(check_label(r["id"]), r["id"]) for r in rows if isinstance(r, dict)
                       and isinstance(r.get("id"), str) and r.get("group") == row.get("group")]
            prior = self.checks.get(key, {})
            self.checks[key] = dict(original_id=prior.get("original_id", original),
                                    members=sorted(set(members + prior.get("members", []))),
                                    ruling=dict(row, id=key, group=group))

    def apply(self, rows):
        if not isinstance(rows, list):
            return
        labels = check_labels(rows, self.originals, self.checks)
        present = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            for field in ("id", "group"):
                value = row.get(field)
                if isinstance(value, str):
                    row[field] = labels.get(check_label(value), value)
            if isinstance(row.get("id"), str):
                present.add(row["id"])
                if row["id"] in self.checks:
                    original = self.checks[row["id"]]["original_id"]
                    if original != row["id"]:
                        row["original_id"] = original
        for key, entry in self.checks.items():
            if key in present:
                continue
            old = entry["ruling"]
            group = old["group"]
            # The replacement may regroup the representative. Preserve the old
            # members' protection even when they now belong to separate groups.
            group = next((r.get("group", group) for r in rows
                          if isinstance(r, dict) and r.get("id") == group), group)
            decision = "owner-decision" if old.get("decision") == "owner-decision" else "reject"
            held = dict(old, group=group, decision=decision, carried_group=entry["members"],
                        reason="Retry omitted this check. " + str(old.get("reason", "")))
            if entry["original_id"] != key:
                held["original_id"] = entry["original_id"]
            rows.append(held)


MATH_OBJECTION = re.compile(
    r"\b(?:math(?:ematical)?[- ]error|(?:wrong|false|incorrect)[- ](?:quantifier|statement|claim|"
    r"corollary|lemma|theorem)|(?:quantifier|statement|claim|corollary|lemma|theorem)"
    r"(?: [\w.]+){0,4} (?:wrong|false|incorrect))\b", re.I)


def protected_findings(rows, originals, *, for_repair=False):
    from citation_problem import SOURCE_DISPUTES, problem

    # Require an affirmative reader classification before allowing a waiver.
    protected_groups = set()
    added = set()
    for r in rows:
        key = r["id"]
        if key in originals:
            original = originals[key]
            observation = original["observation"]
            needs_fix = (original.get("required_exposition") or original.get("unclassified_review") or original.get("unreadable_review")
                         or not observation.lower().startswith("[nonmathematical]")
                         or MATH_OBJECTION.search(observation))
            if (for_repair and r["decision"] == "reject"
                    and (originals[key].get("citation_survey") or originals[key].get("carried_review"))):
                # The editor checked the reported span and dismissed the gap.
                needs_fix = False
        else:
            added.add(key)
            # A referral stays protected individually. Other newly raised checks
            # also require repair of their duplicate group.
            needs_fix = (report_keyword(r["decision"]) != "owner-decision" or r["contested"]
                         or MATH_OBJECTION.search(" ".join(r.get(field, "") for field in ("reason", "evidence", "edit"))))
        if (needs_fix or r["decision"] == "held" or report_keyword(r["classification"]) == "mathematical-error"
                or problem(r) in SOURCE_DISPUTES):
            protected_groups.add(r["group"])
    carried = {member for row in rows for member in row.get("carried_group", [])}
    return added | carried | {r["id"] for r in rows if r["group"] in protected_groups}


COSMETIC_EDIT = re.compile(
    r"(?:add|remove|fix|insert|standardize|normalize|use|change|correct) "
    r"(?:(?:a|the|missing|final|extra|straight|curly|typographic|trailing|terminal) )*"
    r"(?:periods?|full stops?|commas?|punctuation|whitespace|spaces?|quotation marks|"
    r"quotes|en dashes|em dashes|dash style|line wrapping|heading capitalization)"
    r"(?:[.!]| (?:after|before|at|in|throughout|consistently) [^.;]+[.!]?)?\Z", re.I)


def cosmetic_ruling(row, original):
    from citation_problem import SOURCE_DISPUTES, problem

    return (row.get("classification") == "style" and not row.get("contested") and problem(row) not in SOURCE_DISPUTES
            and report_keyword(row.get("decision", "")) in {"accept", "partly"}
            and not (original.get("citation_survey") or original.get("unclassified_review") or original.get("unreadable_review"))
            and not MATH_OBJECTION.search(original.get("observation", "") + " " + row.get("reason", ""))
            and COSMETIC_EDIT.fullmatch(row.get("edit", "").strip()))


def repair_checks(rows, originals, policy):
    """Find non-clearing and partial decisions that need a whole-finding repair."""
    protected = protected_findings(rows, originals, for_repair=True)
    if policy < 3:
        # Legacy readers did not classify findings. Keep their previous group rule.
        new_groups = {r["group"] for r in rows if r["id"] not in originals}
        protected &= {r["id"] for r in rows if r["group"] in new_groups}
    return {r["id"] for r in rows if not r.get("cosmetic") and (policy >= 7 or report_keyword(r["decision"]) != "accept")
            and (r["id"] in protected or r["contested"]
                 or report_keyword(r["classification"]) == "mathematical-error")}


def check_math_evidence(row, directory, state, manuscript_lines, *, tolerant=True):
    """Validate both sides of a model-reported contradiction in the frozen packet."""
    name, quote = row.get("lean_declaration"), row.get("lean_quote")
    passage = manuscript_lines[row["line"] - 1]
    matches = contains(passage, row["quote"]) if tolerant else row["quote"].strip() and row["quote"] in passage
    if (report_keyword(row["decision"]) != "accept" or row["contested"]
            or not matches
            or row.get("quote_too_short")):
        if not tolerant:
            raise PipelineError("math-evidence check failed: need an accepted finding with an exact manuscript passage")
        raise PipelineError(AnchorResolver(passage).diagnostic(
            row["id"], row["quote"], label="math-evidence check failed: manuscript passage"))
    inputs = directory / "inputs"
    declarations = read_record(inputs / "evidence/coverage.json")["declarations"]
    location = declarations.get(name) if isinstance(name, str) else None
    if not location or not location.get("file") or not location.get("lines"):
        raise PipelineError("math-evidence check failed: unknown frozen Lean declaration")
    source = "evidence/source/" + location["file"]
    if source not in state["hashes"] or input_hash(inputs / source, "Lean declaration") != state["hashes"][source]:
        raise PipelineError("math-evidence check failed: missing frozen declaration source")
    start, end = location["lines"]
    lines = (inputs / source).read_text().splitlines()[start - 1:end]
    declaration = "\n".join(lines)
    matcher = AnchorResolver(declaration)
    if (not isinstance(quote, str) or quote_too_short(quote)
            or not (matcher.matches(quote) if tolerant else quote in declaration)):
        if not tolerant:
            raise PipelineError("math-evidence check failed: Lean quotation differs from the indexed declaration")
        raise PipelineError(matcher.diagnostic(row["id"], quote, label="math-evidence check failed: Lean quotation differs from the indexed declaration"))


def adjudicate(directory, state, attempts, *, import_request=None):
    originals = findings(directory, state)
    survey_ids = {key for key, finding in originals.items() if finding.get("citation_survey")}
    index = directory / "findings.json"
    files = evidence(directory, state) | {"findings.json": index}
    for slot in state["slots"]:
        files[f"{slot}/report.md"] = directory / slot / "report.md"
    manuscript_lines = files["manuscript.md"].read_text(encoding="utf-8").splitlines()
    receipt = directory / "adjudicate/result.json"
    quote_instruction = "For a quote_unmatched reader finding, check its cited manuscript line directly."
    # Completed historical packets must retain their original input hashes and prompt.
    saved = read_record(receipt)
    historical = saved.get("packet", {}).get("prompt")
    followup_policy = directory / "adjudicate/quote-followup-policy.json"
    # An old paid packet keeps the reader annotation and validator it was bound to.
    tolerant = followup_policy.exists() or not saved and attempts is not None and not import_request
    annotate = historical is None or quote_instruction in historical
    if annotate:
        for finding in originals.values():
            if not finding.get("citation_survey") and not finding.get("carried_review"):
                annotate_reader_quote(finding, manuscript_lines, tolerant=tolerant)
    if attempts is None or import_request or saved.get("provenance", {}).get("imported"):
        if not index.is_file() or json.loads(index.read_bytes()) != originals:
            raise PipelineError("Saved findings.json differs from current reader findings")
    else:
        write_packet_json(index, originals)
    prompt = """Adjudicate every ID in findings.json against manuscript.md, all seven reports and the evidence.
Return only a JSON list of objects with id, group (the first original ID for the same underlying
finding), classification (defect, imprecision or style), decision (accept, reject or partly),
reason, evidence (a specific passage or Lean reference you checked), edit (intended edit or why
none), and contested (boolean, true for unresolved mathematics requiring a subject reader).
Group duplicates. Keep opposing proposals separate and explain your choice. For partly, specify
which part to change and why you decline the rest. Include line (1-based integer in manuscript.md) and
quote (exact nonblank substring of that line). For an omission, quote the passage needing the addition."""
    if any(row.get("carried_review") for row in originals.values()):
        prompt += (" For each carried finding, check the new draft against the evidence and consider the panel's "
                   "assessment. Reject it with evidence if the new text already resolves it. Accept it for "
                   "repair if it survives. Use the new draft's coordinates. An earlier owner require-fix "
                   "ruling authorizes no waiver of a surviving problem. Use mathematical-error with Lean evidence "
                   "for a contradiction. Use defect for another required repair.")

    if state.get("review_policy", 0) >= 7:
        prompt += (" Independently reconcile every recommendation and substantive assessment in every reader report"
                   " against its numbered observations. Add a finding for each objection omitted from the list.")
    if state.get("review_policy", 0) >= 2:
        prompt = prompt.replace("defect, imprecision or style", "mathematical-error, defect, imprecision or style")
        prompt = prompt.replace("accept, reject or partly", "accept, reject, partly, qualification or owner-decision")
        prompt += """
Use evidence/citation-verification.json for every locator and numbered external result.
Identify missing checks. Classify a confirmed mathematical error as mathematical-error and accept
it for repair. Use classification defect for other material errors. Use decision qualification
only for a claim whose unverified status is accurately and visibly disclosed to the reader. Quote that disclosure and explain its scope in reason.
An absent, inaccurate or inconspicuous disclosure needs a fix. Use decision owner-decision
for a nonmathematical judgment that needs the owner, such as retaining an unavailable companion
paper. Keep required repairs separate from owner decisions."""

    if "senior-1" in state["slots"]:
        # Keep the prompt identity of existing seven-reader adjudication receipts.
        prompt = prompt.replace("all seven reports", "all reports including the senior report")

    if state.get("review_policy", 0) >= 3:
        prompt += """
The citation reference format is line:start:end:result (zero-based character offsets).
A mathematical-error finding from any reader in a duplicate group requires repair. Only
explicitly nonmathematical findings can be waived. To resolve a disputed CORRECTED citation,
cite its reference ID in citation_reference, quote the affected passage and explain why the
proposed correction is mistaken (reject), refer that specific dispute for owner-decision, or
accept an alternative repair whose resolution the delta reader must confirm."""

    if state.get("review_policy", 0) >= 4:
        prompt += "\nFor rows sharing a reference span, copy the full reference ID including its occurrence number."

    if annotate:
        prompt += "\n" + quote_instruction

    previous_prompt = prompt
    prompt += """
Report each missing check as another row with id adjudicator/missing-check-N (N = 1, 2, ...).
Include every ruling field, including manuscript line and quote. Use its own ID as group for
a new issue, or the representative ID for a duplicate. Accept newly raised checks for repair."""

    missing_check_prompt = prompt
    prompt += (" A nonmathematical owner decision may be referred to the owner when an original reader "
               "independently identifies the group as nonmathematical.")
    previous_prompts = (previous_prompt, missing_check_prompt, prompt)
    prompt += " A referral of an added check keeps the check open for repair and does not authorize an owner waiver."

    if parking.enabled(state):
        prompt += parking.INSTRUCTION

    if settling.enabled(state):
        prompt += (" Give claim, a short canonical description of the objection independent of line number"
                   " and wording of a proposed edit. For the same objection on the same passage reuse"
                   " the earlier claim exactly. Distinguish a false statement, missing hypothesis or wrong"
                   " dependency from a presentation suggestion. For freehand claims about citation checking set"
                   " checking_disclosure to true and quote the manuscript claim verbatim. The generated citation note"
                   " already discloses standard access limitations. Identify those with citation_reference and access_only=true"
                   " only if inability to obtain that ledger source is the entire objection.")
        if state["version"] > 1:
            prior = read_record(directory.parent / f"v{state['version']-1}/disposition.json")
            prompt += "\nPrevious passage and claim pairs:\n" + json.dumps(
                [(v["passage"], v["claim"]) for v in prior.get("issues", {}).values()], ensure_ascii=False)
    if state.get("review_policy", 0) >= 8 or settling.enabled(state):
        prompt += (" For a mathematical contradiction, accept the finding, quote the exact manuscript passage,"
                   " give lean_declaration (qualified name in evidence/coverage.json) and lean_quote (verbatim"
                   " text within that declaration in evidence/source/), and explain the mismatch in reason.")

    if state.get("auto_review"):
        prompt += (" Route mathematical questions, including disputed citations, to verification or repair. "
                   "For a publication preference requiring a human, use classification style, decision "
                   "owner-decision and preference equal to its topic (title, audience, venue, version, "
                   "credits, contact, companions, heading or literature). Never refer evidence checks.")
    if "layout_limits" in state:
        prompt += "\n" + placement(state.get("layout_limits"))
    if state.get("front_matter"):
        prompt += "\nKeep the fixed front matter verbatim. Refer concerns about its wording or attribution to the owner."
    if state.get("source_pack_sha256"):
        prompt += (" Request checks only against the pinned bibliography copies."
                   " An edition-only demand about another copy is outside the pinned referent."
                   " A work marked not checked against a copy has a final access disposition."
                   " For a checked misattribution correct it or remove the unsupported pinpoint."
                   " Keep edition notes in the bibliography.")
    if survey_ids:
        prompt += ("\nResolve every citation_survey finding in this adjudication. Check the manuscript and the frozen "
                   "ledger. Accept or partly accept a genuine gap for repair. Reject a false alarm with specific evidence "
                   "and an exact manuscript quotation. Keep every such finding and its duplicate group out of owner decisions.")

    from citation_problem import INSTRUCTION as PROBLEM_INSTRUCTION, MISSING_EVIDENCE, SOURCE_DISPUTES, classified_prompt, problem

    typed_problems = classified_prompt(directory / "adjudicate", historical)
    if typed_problems:
        prompt += PROBLEM_INSTRUCTION

    cosmetic_policy = directory / "adjudicate" / "severity-policy.json"
    if getattr(attempts, "retry_validation", False) and not saved:
        write_json(cosmetic_policy, {"version": 1})

    def validate(rows):
        added, aliases, invalid_groups = ruling_ids(rows, originals)
        ids = originals.keys() | added
        if (getattr(attempts, "retry_validation", False) and not saved and originals and rows
                and not any(isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"] in ids
                            for row in rows)):
            raise PipelineError("Adjudication reply has no IDs from the findings packet")
        original_ids = {key: alias for alias, key in aliases.items()}
        unreadable_rulings = {r["id"] for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)
                              and r.get("decision") == "held" and r.get("unreadable_adjudication") is True}

        def validate_ruling(r):
            if r.get("decision") == "held":
                reply_text(r, ["reason"])
                raise PipelineError(r["reason"])
            original = originals.get(r["id"], {})
            if original.get("unreadable_review"):
                raise PipelineError("reader reply unreadable; gate not passed. A new independent report is required.")
            if id(r) in invalid_groups:
                raise PipelineError(invalid_groups[id(r)])
            reply_text(r, ["group", "classification", "decision", "reason", "evidence", "edit", "quote"])
            if r["id"] in added:
                r["origin"] = "adjudicator"
                if r["id"] in original_ids:
                    r["original_id"] = original_ids[r["id"]]
            else:
                r.pop("origin", None)
            line = r.get("line")
            if type(line) is not int or not 1 <= line <= len(manuscript_lines):
                raise PipelineError(f"Invalid manuscript line for {r['id']}")
            r.pop("quote_unmatched", None)
            r.pop("quote_too_short", None)
            if quote_too_short(r["quote"]):
                r["quote_too_short"] = True
            elif not quote_regions(manuscript_lines, line, r["quote"], tolerant=tolerant):
                r["quote_unmatched"] = True
            classification = report_keyword(r["classification"])
            decision = report_keyword(r["decision"])
            if typed_problems and "problem" in r and problem(r) is None:
                r.pop("problem")
            citation_finding = any(r.get(field) for field in ("citation_reference", "verifier_binding", "access_only"))
            if typed_problems:
                if problem(r) in SOURCE_DISPUTES and decision not in {"accept", "partly"}:
                    raise PipelineError(f"Source contradiction requires repair for {r['id']}")
                if citation_finding and decision == "qualification" and problem(r) != MISSING_EVIDENCE:
                    raise PipelineError(f"Citation qualification needs an explicit missing-evidence classification for {r['id']}")
            if original.get("unclassified_review") and decision in {"qualification", "owner-decision"}:
                raise PipelineError("An unclassified reader finding requires independent adjudication")
            if (classification not in {"defect", "imprecision", "style", "mathematical-error"} or
                    decision not in {"accept", "reject", "partly", "qualification", "owner-decision"} or
                    type(r.get("contested")) is not bool or r["group"] not in ids):
                raise PipelineError(f"Invalid ruling for {r['id']}")
            carried = originals.get(r["id"], {})
            if carried.get("carried_review"):
                if decision not in {"accept", "reject"} or r.get("quote_unmatched") or r.get("quote_too_short"):
                    raise PipelineError(f"Carried finding requires a repair or a dismissal anchored to the new draft: {r['id']}")
            if r["group"] in survey_groups and decision == "owner-decision":
                raise PipelineError(f"Citation survey findings require editorial resolution: {r['id']}")
            if r["id"] in survey_ids and (decision == "qualification" or (
                    decision == "reject" and (r.get("quote_unmatched") or r.get("quote_too_short")))):
                raise PipelineError(f"Citation survey finding requires a repair or an evidence-backed dismissal: {r['id']}")
            if (state.get("review_policy", 0) >= 8 or settling.enabled(state)):
                observation = originals.get(r["id"], {}).get("observation", "")
                if (r["contested"] or classification == "mathematical-error"
                        or observation.lower().startswith("[mathematical-error]")):
                    check_math_evidence(r, directory, state, manuscript_lines, tolerant=tolerant)
                else:
                    r.pop("lean_declaration", None)
                    r.pop("lean_quote", None)


        counts = Counter(r["id"] for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str))
        submitted_groups = {r["id"]: r["group"] for r in rows if isinstance(r, dict)
                            and isinstance(r.get("id"), str) and isinstance(r.get("group"), str)
                            and counts[r["id"]] == 1 and r["group"] in ids and id(r) not in invalid_groups}
        survey_groups = survey_ids | {submitted_groups[key] for key in survey_ids & submitted_groups.keys()}
        reconcile_rows(rows, ids, validate_ruling, held_ruling, unbound="adjudicator/missing-check-")
        for row in rows:
            if row["decision"] == "held" and row["id"] in submitted_groups:
                row["group"] = submitted_groups[row["id"]]
        groups = {r["id"]: r["group"] for r in rows}
        for i, row in enumerate(rows):
            if groups.get(row["group"]) != row["group"]:
                row = rows[i] = held_ruling(row["id"], "Duplicate group must identify its representative finding")
            if row["id"] not in originals:
                row["origin"] = "adjudicator"
                if row["id"] in original_ids:
                    row["original_id"] = original_ids[row["id"]]
        for r in rows:
            r.pop("cosmetic", None)
            original = originals.get(r["id"], {})
            if r["decision"] == "held" and (original.get("unreadable_review") or original.get("unclassified_review")
                                           or r["id"] in unreadable_rulings):
                r["contested"] = False
                if r["id"] in unreadable_rulings:
                    r["unreadable_adjudication"] = True
            if cosmetic_policy.is_file() and not original.get("carried_review") and cosmetic_ruling(r, original):
                r["cosmetic"] = True
                reply_policy.decide(reply_policy.run_for(attempts), "adjudicate", "cosmetic", r["id"],
                                    "Apply the copy edit listed in the adjudication")
        checks = repair_checks(rows, originals, state.get("review_policy", 0))
        for r in rows:
            r.pop("requires_repair", None)
            if r["id"] in checks and report_keyword(r["decision"]) != "partly":
                r["requires_repair"] = True
        for alias, key in aliases.items():
            print(f"Normalized missing check ID {alias} to {key}", flush=True)

    fields = {"id", "group", "classification", "decision", "reason", "evidence", "edit",
              "contested", "line", "quote", "citation_reference", "problem"}
    if tolerant and not saved:
        write_json(followup_policy, {"attempts": 1})

    def hold_unreadable(rows, diagnostic, *, exhausted):
        from operational_issues import record
        reason = "Adjudication unreadable. The reader finding remains open. " + diagnostic
        record(directory.parents[1], "Unreadable adjudication", f"{directory.name}: {reason}")
        held = [held_ruling(key, reason) for key in sorted(originals)]
        if exhausted and not held:
            held.append(held_ruling("adjudicator/missing-check-1", reason))
        for row in held:
            row["unreadable_adjudication"] = True
        # Preserve independently added checks in the usable retry.
        rows = [r for r in rows if r["id"] not in originals] + held
        validate(rows)
        return rows

    rows = editorial(directory, state, attempts, "adjudicate", "journal-1", prompt, files, validate,
                     fields, previous_prompts=previous_prompts,
                     import_request=import_request, carry=PriorChecks(originals), hold_unreadable=hold_unreadable)
    followup_receipt = directory / "adjudicate-quote-followup/result.json"
    if (not import_request and state.get("review_policy", 0) >= 7
            and (followup_receipt.exists() or attempts is not None and followup_policy.exists())):
        rejected = {}
        for row in rows:
            key = row["id"]
            if row.get("cosmetic"):
                continue
            if row["decision"] == "held" and "math-evidence check failed:" in row["reason"] and (
                    "Nearest candidate span" in row["reason"]):
                rejected[key] = row["reason"]
            elif row.get("quote_unmatched"):
                line = row["line"]
                context = "\n".join(manuscript_lines[max(0, line - 3):line + 1])
                rejected[key] = AnchorResolver(context).diagnostic(key, row["quote"], label="ruling manuscript quote")

        def followup(path, ids):
            def validate_followup(result):
                if not isinstance(result, list):
                    raise PipelineError("Adjudication quote follow-up requires a list")
                # Ignore unrequested rows. Missing or duplicated IDs remain held.
                requested = [row for row in result if isinstance(row, dict) and row.get("id") in ids]
                counts = Counter(row["id"] for row in requested)
                requested = {row["id"]: row for row in requested if counts[row["id"]] == 1}
                # Validate with the original groups present. Only replacement rows
                # belong to the new receipt.
                combined = [dict(requested.get(row["id"], row)) for row in rows]
                validate(combined)
                result[:] = [row for row in combined if row["id"] in ids]

            corrected = editorial(directory, state, attempts, "adjudicate-quote-followup", "journal-1",
                                  prompt + "\nReturn adjudications only for the IDs in quote-failures.json. "
                                  "It gives each submitted quote and closest staged passage.",
                                  files | {path.name: path}, validate_followup, fields, allow_retry=False)
            return {row["id"]: row for row in corrected}

        accepted = {row["id"]: row for row in rows if row["id"] not in rejected}
        effective = quote_followup.resolve(directory, "adjudicate", accepted, rejected, followup, attempts=attempts)
        rows = [effective[row["id"]] for row in rows]
    rows = round_rulings(rows, state["version"])
    header = f"v{state['version']} ({state['manuscript_sha256']})\n"
    ledger = ["# Consolidated findings for " + header]
    rulings = ["# Adjudication for " + header]
    if notice := receipt_notice(read_record(receipt)):
        for document in (ledger, rulings):
            document.append(notice + "\n")
    for group in sorted({r["group"] for r in rows}):
        ledger.append(f"## {group}\n")
        for r in (row for row in rows if row["group"] == group):
            source = originals.get(r["id"]) or dict(report="adjudicator", line=r["line"], observation=r["reason"])
            flag = " (quote unmatched)" if r.get("quote_unmatched") else ""
            if r.get("quote_too_short"):
                flag = " (quote too short)"
            ledger.append(f"- {r['id']} ({r['classification']}, {source['report']}:{source['line']}) "
                          f"{source['observation']}\n  Manuscript line {r['line']}{flag}: {r['quote']}\n  Evidence: {r['evidence']}")
            rulings.append(f"## {r['id']} — {r['decision']} ({r['classification']})\n\n"
                           f"{r['reason']}\n\nEvidence: {r['evidence']}\n\nEdit: {r['edit']}\n"
                           + ("\nRequires subject review.\n" if r["contested"] else ""))
            if r.get("requires_repair"):
                rulings.append(repair_hold(r))
            if flag or r.get("origin") == "adjudicator":
                rulings.append(f"Manuscript line {r['line']}{flag}: {r['quote']}")
            if "citation_reference" in r:
                rulings.append(f"Disputed citation correction: {r['citation_reference']}")
        ledger.append("")
    for name, content in (("CONSOLIDATED.md", ledger), ("ADJUDICATION.md", rulings)):
        if attempts is not None:
            write_review_report(directory, name, "\n".join(content) + "\n")
    return rows


def write_review_report(directory, name, text):
    """Preserve historical report bytes used in completed review packets."""
    path = directory / name
    if path.is_file() and path.read_bytes() == text.encode():
        return
    scoped = f"{directory.name}/{name}"
    root = directory.parent
    # A reviser uses the local name. Delta and qualification readers use the
    # versioned name, including when they run several rounds later.
    pins = set()
    for receipt in set(directory.glob("*/result.json")).union(root.glob("v*/*/result.json")):
        inputs = read_record(receipt).get("packet", {}).get("inputs", {})
        if scoped in inputs:
            pins.add(inputs[scoped])
        if receipt.parent.parent == directory and name in inputs:
            pins.add(inputs[name])
    for disposition_file in root.glob("v*/disposition.json"):
        hashes = read_record(disposition_file).get("hashes", {})
        if scoped in hashes:
            pins.add(hashes[scoped])
    if pins:
        if not path.is_file() or pins != {input_hash(path, name)}:
            raise PipelineError(f"Changed or missing pinned report: {scoped}")
        return
    write_packet_file(path, text)


def round_rulings(rows, version):
    """Give a packet-local missing check a stable ID throughout revision history."""
    scoped = {r["id"]: f"v{version}/{r['id']}" for r in rows if MISSING_CHECK.fullmatch(r["id"])}
    return [dict(r, id=scoped.get(r["id"], r["id"]), group=scoped.get(r["group"], r["group"]),
                 **({"carried_group": [scoped.get(k, k) for k in r["carried_group"]]} if "carried_group" in r else {}))
            for r in rows]


class NeedsScopeCheck(PipelineError):
    pass


def unique_start(source, old):
    if isinstance(old, str) and old:
        start = source.find(old)
        if start >= 0 and source.find(old, start + 1) < 0:
            return start
    return None


def locate_target(source, old):
    missing = dict(method="unlocated")
    if not isinstance(old, str) or len(old) > MAX_REVIEW_TEXT or not old.strip():
        return missing
    if (start := unique_start(source, old)) is not None:
        return dict(method="exact", start=start, end=start + len(old))
    pattern = r"\s+".join(re.escape(part) for part in old.split())
    regex = re.compile(pattern, re.IGNORECASE)
    match = regex.search(source)
    if match and not regex.search(source, match.start() + 1):
        return dict(method="normalized", start=match.start(), end=match.end())
    return missing


def exact_bounds(source, edit, accepted):
    if isinstance(edit, dict) and edit.get("reply_error"):
        raise PipelineError("Invalid exact edit")
    require_text(edit, ["id", "old"])
    if any(isinstance(v, str) and len(v) > MAX_REVIEW_TEXT for v in edit.values()):
        raise PipelineError("Oversized exact edit")
    key, old = edit["id"], edit["old"]
    if set(edit) != {"id", "old", "new"} or not isinstance(edit["new"], str):
        raise PipelineError(f"Invalid exact edit for {key}")
    if key not in accepted:
        raise PipelineError(f"Rejected edit: no accepted ruling for {key}")
    matcher = AnchorResolver(source)
    span = matcher.unique(old)
    if span is None:
        raise PipelineError(matcher.diagnostic(key, old, label="rejected edit: old text must occur exactly once"))
    if error := manuscript_edit_error(source, edit["new"], span):
        raise PipelineError(f"{key}: {error}")
    if old == edit["new"] or source[slice(*span)] == edit["new"]:
        raise PipelineError(f"No change proposed for {key}")
    return span


def changed_parts(old, new):
    for tag, a, b, c, d in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag != "equal":
            yield a, b, new[c:d]


def static_scope(lines, line_ends, start, end, edit, ruling):
    anchor = bisect_right(line_ends, start)
    try:
        regions = quote_regions(lines, ruling["line"], ruling.get("quote") or "", reject_ambiguous=True)
    except AmbiguousQuote as error:
        raise PipelineError(f"Rejected edit for {edit['id']}: {error}") from error
    outside = NeedsScopeCheck(f"Rejected edit outside ruling region for {edit['id']}")
    line_start = line_ends[anchor - 1] if anchor else 0
    if not regions or end > line_start + len(lines[anchor]):
        raise outside
    old, new = edit["old"], edit["new"]
    allowed = [(line_start + a, line_start + b) for n, a, b in regions if n == anchor + 1]
    if not any(start < b and a < end for a, b in allowed):
        raise outside
    for a, b, _ in changed_parts(old, new):
        if not any(left < start + a <= start + b < right for left, right in allowed):
            raise outside


different_model = revisers.independent


def scope_check(directory, state, attempts, stage, batch):
    reviser = state["slots"][revisers.selected(state)]["engine"]
    reader = next((slot for slot, info in sorted(state["slots"].items())
                   if info["engine"]["family"] != reviser["family"]
                   and different_model(info["engine"], reviser)), None)
    if reader is None:
        reason = "Held: scope requires a different family and backend/model pair from the reviser"
        return {row["id"]: dict(verdict="OUT_OF_SCOPE", reason=reason) for row in batch}
    folder = directory / stage
    folder.mkdir(exist_ok=True)
    packet = folder / "proposals.json"
    write_packet_json(packet, batch)
    prompt = """Check revision scope for each proposal in proposals.json. The ruling's edit instruction
defines authority. Its quote locates the finding. The repair may belong elsewhere. A requested
rename includes bound uses of the same symbol. Evidence provides context, not additional authority.
Return a JSON list, exactly one verdict per proposal id. For IN_SCOPE include authorization
(verbatim authorizing words from the edit instruction). For SPLIT include authorization and an
exact old/new sub-edit in fields old and new, keeping only authorized changes from the proposal.
For OUT_OF_SCOPE include reason. Each row has id, verdict and only the indicated fields."""
    if "layout_limits" in state:
        prompt += "\n" + placement(state.get("layout_limits"))
    if state.get("front_matter"):
        prompt += "\nKeep the fixed front matter verbatim. Refer concerns about its wording or attribution to the owner."
    proposals = {row["id"]: row for row in batch}

    def validate(rows, expected=proposals, rejected=None):
        def validate_row(row):
            verdict = row.get("verdict")
            if isinstance(verdict, str):
                verdict = row["verdict"] = report_line(verdict).removesuffix(".")
            if verdict == "OUT_OF_SCOPE":
                fields = {"reason"}
                reply_text(row, fields)
            elif verdict in ("IN_SCOPE", "SPLIT"):
                fields = {"authorization"}
                reply_text(row, fields)
                matcher = AnchorResolver(expected[row["id"]]["ruling"]["edit"])
                if not matcher.matches(row["authorization"]):
                    reason = matcher.diagnostic(row["id"], row["authorization"],
                                                label="scope authorization must quote the edit instruction")
                    if rejected is not None:
                        rejected[row["id"]] = reason
                    raise PipelineError(reason)
                if verdict == "SPLIT":
                    fields.update(("old", "new"))
                    reply_text(row, ["old"])
                    if not isinstance(row.get("new"), str) or len(row["new"]) > MAX_REVIEW_TEXT:
                        raise PipelineError("SPLIT requires exact replacement text")
            else:
                raise PipelineError(f"Unknown scope verdict for {row['id']}")
            if set(row) != {"id", "verdict"} | fields:
                raise PipelineError(f"Invalid scope verdict fields for {row['id']}")

        reconcile_rows(rows, expected, validate_row,
                       lambda key, reason: dict(id=key, verdict="OUT_OF_SCOPE", reason=reason))

    files = {"proposals.json": packet, "manuscript.md": directory / "inputs/manuscript.md"}
    fields = {"id", "verdict", "authorization", "reason", "old", "new"}
    rejected = {}
    rows = editorial(directory, state, attempts, stage, reader, prompt, files,
                     lambda data: validate(data, rejected=rejected), fields, single_attempt=True)
    # Validated receipts store the hold. Reconstruct the queue on resume.
    rejected.update((row["id"], row["reason"]) for row in rows
                    if row.get("reason", "").startswith(f"{row['id']}: scope authorization "))
    if attempts is None and not (directory / f"{stage}-quote-followup/result.json").exists():
        return {row["id"]: row for row in rows}
    accepted = {row["id"]: row for row in rows if row["id"] not in rejected}

    def followup(path, ids):
        expected = {key: proposals[key] for key in ids}
        checked = editorial(directory, state, attempts, stage + "-quote-followup", reader,
                            prompt + "\nReturn only the IDs in quote-failures.json.",
                            files | {path.name: path}, lambda data: validate(data, expected), fields,
                            single_attempt=True, allow_retry=False)
        return {row["id"]: row for row in checked}

    return quote_followup.resolve(directory, stage, accepted, rejected, followup, attempts=attempts)


def split_edit(source, edit, verdict, accepted):
    sub = dict(id=edit["id"], old=verdict["old"], new=verdict["new"])
    start, end = exact_bounds(source, sub, accepted)
    sub["old"] = source[start:end]
    offset = start - source.index(edit["old"])
    old, proposed = edit["old"], edit["new"]
    if offset < 0 or offset + len(sub["old"]) > len(old):
        raise PipelineError("SPLIT old text outside original proposal")
    partial = old[:offset] + sub["new"] + old[offset + len(sub["old"]):]
    if partial == proposed:
        raise PipelineError("SPLIT must omit part of the original change")
    # Every retained change must use source positions and replacement bytes
    # from the same proposed change, in order and at most once.
    changes = iter(changed_parts(old, proposed))
    current = next(changes, None)
    for a, b, replacement in changed_parts(old, partial):
        while current and current[1] < a:
            current = next(changes, None)
        if current and current[0] <= a <= b <= current[1]:
            at = current[2].find(replacement)
            if at >= 0:
                current = b, current[1], current[2][at + len(replacement):]
                continue
        raise PipelineError("SPLIT must be a sub-edit of the original proposal")
    return start, end, sub


def normalize_edit_ids(edits, accepted):
    if not isinstance(edits, list):
        raise PipelineError("Reviser must return a list of exact edits")
    for edit in edits:
        if isinstance(edit, dict) and isinstance(edit.get("id"), str):
            edit["id"] = packet_id(edit["id"], accepted) or edit["id"]


def select_edits(source, edits, rulings, *, applied=(), check_scope=None):
    accepted = {row["id"]: row for row in rulings if report_keyword(row["decision"]) in {"accept", "partly"}}
    normalize_edit_ids(edits, accepted)
    lines = source.splitlines()
    line_ends = list(accumulate(map(len, source.splitlines(keepends=True))))
    failures = {}
    bounds = {}
    batch = []
    for i, edit in enumerate(edits, 1):
        try:
            start, end = exact_bounds(source, edit, accepted)
            bounds[i] = start, end
            edit = edits[i - 1] = dict(edit, old=source[start:end])
            static_scope(lines, line_ends, start, end, edit, accepted[edit["id"]])
        except NeedsScopeCheck as error:
            failures[i] = str(error)
            first = max(0, bisect_right(line_ends, start) - 1)
            last = bisect_right(line_ends, end - 1) + 2
            batch.append(dict(id=str(i), ruling=accepted[edit["id"]], old=edit["old"], new=edit["new"],
                              context_line=first + 1, context=lines[first:last]))
        except PipelineError as error:
            failures[i] = str(error)

    verdicts = check_scope(batch) if batch and check_scope else {}
    spans = list(applied)
    rejected = []
    for i, edit in enumerate(edits, 1):
        try:
            if verdict := verdicts.get(str(i)):
                if verdict["verdict"] == "OUT_OF_SCOPE":
                    raise PipelineError("OUT_OF_SCOPE: " + verdict["reason"])
                if verdict["verdict"] == "SPLIT":
                    start, end, edit = split_edit(source, edit, verdict, accepted)
                else:
                    start, end = bounds[i]
            elif i in failures:
                raise PipelineError(failures[i])
            else:
                start, end = bounds[i]
            if any(left < end and start < right for left, right, _ in spans):
                raise PipelineError(f"Rejected overlapping edit for {edit['id']}")
            spans.append((start, end, edit))
        except PipelineError as error:
            key = edit.get("id") if isinstance(edit, dict) else None
            ruling = key if isinstance(key, str) and key in accepted else None
            rejected.append(dict(target=str(i), ruling=ruling, edit=edits[i - 1], reason=str(error)))
    for key, verdict in verdicts.items():
        if key.startswith("unbound-row-"):
            rejected.append(dict(target=key, ruling=None, reason=verdict["reason"]))
    return spans, rejected


def apply_spans(source, spans):
    for start, end, edit in sorted(spans, reverse=True):
        source = source[:start] + edit["new"] + source[end:]
    return source


def exact_edits(source, edits, rulings):
    spans, rejected = select_edits(source, edits, rulings)
    if rejected:
        raise PipelineError(rejected[0]["reason"])
    return apply_spans(source, spans)


class RetryUnavailable(PipelineError):
    pass


def source_changes(start, edit):
    if start is None or not isinstance(edit.get("new"), str):
        return ()
    return tuple((start + a, start + b, replacement)
                 for a, b, replacement in changed_parts(edit["old"], edit["new"]))


def located_changes(source, edit, location):
    """Project only the proposal's changed characters through a nonliteral match."""
    if (location["method"] == "unlocated" or not isinstance(edit.get("new"), str)
            or len(edit["new"]) > MAX_REVIEW_TEXT):
        return ()
    start, end = location["start"], location["end"]
    if location["method"] == "exact":
        return source_changes(start, edit)
    # Translate boundaries between the proposed old text and the frozen passage.
    # Case/spacing differences in unchanged context must never bind a retry.
    old = edit["old"]
    boundaries = [0] * (len(old) + 1)
    for _, a, b, c, d in difflib.SequenceMatcher(None, old, source[start:end], autojunk=False).get_opcodes():
        for i in range(a, b):
            boundaries[i] = c + (i - a) * (d - c) // (b - a)
        boundaries[b] = d
    changes = []
    for a, b, replacement in changed_parts(old, edit["new"]):
        left, right = start + boundaries[a], start + boundaries[b]
        if left < right or a == b:
            changes.extend((left + i, left + j, value)
                           for i, j, value in changed_parts(source[left:right], replacement))
    return changes


def touches_target(target_changes, retry_changes):
    return any(max(a, c) < min(b, d) or a == b == c == d
               for a, b, _ in target_changes for c, d, _ in retry_changes)


def revise(directory, state, attempts, rulings):
    rulings = [row for row in rulings if not row.get("cosmetic")]
    prompt = """Revise only the accepted portions of rulings in ADJUDICATION.md. Return a JSON list
of exact edits {id: original accepted ruling ID, old: unique exact text in manuscript.md,
new: replacement text}. Use the smallest sufficient passage. Preserve all unrelated text.
Use the frozen citation evidence for any changed locator. Do not return a rewritten manuscript."""
    if owner.enabled(state):
        prompt += owner.prompt(owner.load(directory.parents[1], state["owner_decisions"]), "revision")
    historical = prompt
    if any(quote_too_short(r["quote"]) for r in rulings if r.get("quote")):
        historical += ("\nFor a quote too short, use longer, unique old text containing the cited region "
                       "on the cited line. Use the whole line if the wording differs.")
    prompt += ("\nThe quotation identifies where the finding was observed. Locate each repair where the "
               "accepted instruction requires it, including other lines or cells and bound uses of a renamed symbol.")
    if "layout_limits" in state:
        prompt += "\n" + placement(state.get("layout_limits"))
    if state.get("front_matter"):
        prompt += "\nKeep the fixed front matter verbatim. Refer concerns about its wording or attribution to the owner."
    source = (directory / "inputs/manuscript.md").read_bytes().decode()
    files = evidence(directory, state)

    accepted = {r["id"] for r in rulings if report_keyword(r["decision"]) in {"accept", "partly"}}

    def validate(edits):
        normalize_edit_ids(edits, accepted)

    reviser = revisers.selected(state)
    result = editorial(directory, state, attempts, "revise", reviser, prompt,
                       files | {"ADJUDICATION.md": directory / "ADJUDICATION.md"}, validate, {"id", "old", "new"},
                       previous_prompts=(historical,))

    def check(batch):
        return scope_check(directory, state, attempts, "scope-check", batch)

    spans, rejected = select_edits(source, result, rulings, check_scope=check)
    proposed = {e["id"] for e in result if isinstance(e, dict) and isinstance(e.get("id"), str)}
    awaiting_delta = {key: "no edit proposed" for key in sorted(accepted - proposed)}
    if not rejected and not awaiting_delta and not (directory / "scope-check/result.json").exists():
        return apply_spans(source, spans).encode()

    pending = {r["target"]: r for r in rejected if r["ruling"]}
    locations = {k: locate_target(source, r["edit"].get("old")) for k, r in pending.items()}
    for key, location in locations.items():
        if location["method"] == "unlocated":
            awaiting_delta[pending[key]["ruling"]] = "unlocatable proposal"
    target_changes = {k: located_changes(source, r["edit"], locations[k]) for k, r in pending.items()}
    outcome = directory / "revise/outcome.json"

    def save():
        reasons = {}
        for row in pending.values():
            reasons.setdefault(row["ruling"], []).append(row["reason"])
        unresolved = {key: ". ".join(values) for key, values in reasons.items()}
        for index, row in enumerate(rejected, 1):
            if not row["ruling"]:
                unresolved[f"{directory.name}/revision-row-{index}"] = row["reason"]
        write_packet_json(outcome, dict(applied=[edit for _, _, edit in spans], rejected=rejected,
                                        target_locations=locations,
                                        open_targets=list(pending), unresolved=unresolved, awaiting_delta=awaiting_delta))

    save()
    if pending and reply_policy.decide(reply_policy.run_for(attempts), "revise-retry", "item",
                                       ", ".join(sorted(pending)), "Substantive revision targets could not be applied",
                                       calls=1):
        target_ids = {r["ruling"] for r in pending.values()}
        targets = [r for r in rulings if r["id"] in target_ids]
        retry_packet = directory / "revise/retry-input.json"
        write_packet_json(retry_packet, dict(rulings=targets, rejected=list(pending.values()),
                                            applied=[edit for _, _, edit in spans]))
        retry_prompt = """Revise only the rejected targets in retry-input.json. It lists each target number,
ruling and reason. Return a JSON list of corrected {target, id, old, new} edits against the original
manuscript.md. Copy target (a string) and ruling id from the failed proposal you are correcting.
Keep already applied passages intact. Each replacement must implement the ruling's edit instruction."""

        if owner.enabled(state):
            retry_prompt += owner.prompt(owner.load(directory.parents[1], state["owner_decisions"]), "revision")
        if "layout_limits" in state:
            retry_prompt += "\n" + placement(state.get("layout_limits"))
        try:
            retry = editorial(directory, state, attempts, "revise-retry", reviser, retry_prompt,
                              files | {"retry-input.json": retry_packet}, validate, {"target", "id", "old", "new"},
                              single_attempt=True)
        except RetryUnavailable as error:
            for target, row in pending.items():
                pending[target] = dict(row, reason=f"{row['reason']}. {error}")
        else:
            def retry_scope(batch):
                return scope_check(directory, state, attempts, "scope-check-retry", batch)

            matched = []
            for row in retry:
                key = row.get("target") if isinstance(row, dict) else None
                if not isinstance(key, str) or key not in pending or row.get("id") != pending[key]["ruling"]:
                    rejected.append(dict(target=None, ruling=None, edit=row, attempt="retry",
                                         reason="Retry must identify its rejected target and ruling"))
                else:
                    matched.append(row)
            retry = matched
            edits = [{k: v for k, v in row.items() if k != "target"} for row in retry]
            previous_count = len(spans)
            spans, failed = select_edits(source, edits, targets, applied=spans, check_scope=retry_scope)
            failures = {int(row["target"]): row for row in failed if row["target"].isdigit()}
            applied_retry = iter(spans[previous_count:])
            for index, row in enumerate(retry, 1):
                key = row["target"]
                if index in failures:
                    failure = failures[index]
                    failure.update(target=key, attempt="retry")
                    if key in pending:
                        pending[key] = dict(pending[key], reason=failure["reason"])
                    continue
                # Use the sub-edit actually applied if the scope verdict was SPLIT.
                start, _, edit = next(applied_retry)
                if touches_target(target_changes[key], source_changes(start, edit)):
                    pending.pop(key, None)
            rejected.extend(failed)
        save()
    return apply_spans(source, spans).encode()


# Writer output typically labels a statement with a heading or bold lead-in, then
# a proof. Include intervening paragraphs and displays, retaining line endings.
STATEMENT = re.compile(r"^[>#*_\s-]*(?:\d+(?:\.\d+)*[.)]?\s+)?(?:theorem|proposition|lemma|corollary|claim|conjecture|"
                       r"main theorem|root statement|theorem statement)\b", re.I)
END = re.compile(r"^(?:[>#*_\s-]*proof\b|#{1,6}\s)", re.I)


def statements(text):
    blocks = []
    active = False
    for line in text.splitlines(keepends=True):
        label = report_line(line)
        if STATEMENT.match(label):
            blocks.append([])
            active = True
        elif END.match(line) or END.match(label):
            active = False
        if active:
            blocks[-1].append(line)
    return ["".join(block) for block in blocks]


QUANTIFIER = re.compile(r"[∀∃]|\\(?:forall|exists)\b|\b(?:all|each|every|some|any|no|exists?|"
                        r"at (?:least|most) one|exactly one)\b", re.I)


def quantified_assertions(text):
    # A paragraph can contain several clauses, or introduce a separate displayed formula.
    # Keep the whole context when the scope within it is ambiguous.
    paragraphs = re.split(r"\n\s*\n", text.strip())
    assertions = []
    for i, paragraph in enumerate(paragraphs):
        if not QUANTIFIER.search(paragraph):
            continue
        start, end = i, i + 1
        if i and re.match(r"(?:this|these|that|those|for\b|where\b)", paragraph, re.I):
            # A trailing qualifier can narrow the preceding assertion.
            start -= 1
        if end < len(paragraphs) and (
            paragraph.rstrip().endswith((":", ","))
            or re.search(r"\b(?:following|below)\b", paragraph, re.I)
            or paragraphs[end].lstrip().startswith(("$$", r"\[", "```"))
        ):
            end += 1
        assertions.append("\n\n".join(paragraphs[start:end]) + "\n")
    return assertions


CLAIM_WORD = re.compile(r"\b(?:at\s+(?:most|least)|iff|implies|theorems?|lemmas?|propositions?)\b", re.I)
MATH_MARK = re.compile(r"\$|\\[()[\]]|\\(?:begin|end)\{|^\s*(?:`{3,}|~{3,})\s*math\b", re.M)
ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
DISPLAY = re.compile(r"\$\$|\\\[|\\begin\{([^}]+)\}|^\s*(`{3,}|~{3,})")
TABLE_RULE = re.compile(r"^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")
HEADING = re.compile(r"^ {0,3}#{1,6}(?:\s|$)")
SETEXT = re.compile(r"^ {0,3}(?:=+|-+)\s*$")


def manuscript_blocks(text):
    """Partition the manuscript without discarding whitespace or line endings."""
    lines = text.splitlines(keepends=True)
    blocks = []
    i = 0
    in_table = False
    def table_header(index):
        return ("|" in lines[index] and index + 1 < len(lines)
                and TABLE_RULE.fullmatch(lines[index + 1]))

    while i < len(lines):
        start = i
        line = lines[i]
        i += 1
        in_table = (in_table and "|" in line) or table_header(start)
        if start == 0 and line.strip() in ("---", "+++"):
            ends = {"---", "..."} if line.strip() == "---" else {"+++"}
            i = next((j + 1 for j in range(i, len(lines)) if lines[j].strip() in ends), i)
        elif opening := DISPLAY.match(line.lstrip()):
            closer = (r"\end{" + opening[1] + "}" if opening[1] else opening[2]
                      or (r"\]" if opening[0] == r"\[" else "$$"))
            if closer not in line.lstrip()[opening.end():]:
                while i < len(lines):
                    i += 1
                    if closer in lines[i - 1]:
                        break
        elif not (in_table or HEADING.match(line)) and line.strip():
            item = ITEM.match(line)
            while i < len(lines):
                following = lines[i]
                if not following.strip():
                    if (item and i + 1 < len(lines) and lines[i + 1].strip()
                            and len(lines[i + 1]) - len(lines[i + 1].lstrip()) >= item.end()
                            and not ITEM.match(lines[i + 1])):
                        i += 1
                        continue
                    break
                if (ITEM.match(following) or HEADING.match(following) or DISPLAY.match(following.lstrip())
                        or table_header(i)):
                    break
                i += 1
                if SETEXT.fullmatch(following):
                    break
        while i < len(lines) and not lines[i].strip():
            in_table = False
            i += 1
        blocks.append("".join(lines[start:i]))
    return blocks


def mathematical(block):
    return (MATH_MARK.search(block) or QUANTIFIER.search(block) or CLAIM_WORD.search(block)
            or re.search(r"\w\s*[<=>≤≥]\s*\w", block)
            or (re.search(r"\d", block) and any(unicodedata.category(c) == "Sm" for c in block)))


def block_alignment(before, after):
    return difflib.SequenceMatcher(None, before, after, autojunk=False).get_opcodes()


def manuscript_edits(directory, candidate, *, run=None):
    # Recheck surviving changes from v1 even after an intervening held round.
    # Also compare the immediate parent to catch reversions and replacements.
    version = int(directory.name[1:])
    after = manuscript_blocks(candidate)
    edits = []
    baselines = {version - 1} if settling.enabled(read_record(directory / "round.json")) else {1, version - 1}
    for previous in sorted(baselines):
        path = directory.parent / f"v{previous}/inputs/manuscript.md"
        before = manuscript_blocks(path.read_bytes().decode())
        for tag, i, j, k, end in block_alignment(before, after):
            if tag == "equal":
                continue
            pairs = zip_longest(before[i:j], after[k:end], fillvalue="")
            for offset, (old, new) in enumerate(pairs):
                if run is not None and reply_policy.terminal_period_only(old, new):
                    reply_policy.decide(run, "delta", "cosmetic", f"{directory.name} block {k+offset+1}",
                                        "Review the terminal period in the revised passage")
                    continue
                label = "claim" if mathematical(old) or mathematical(new) else "prose"
                edits.append(dict(id=f"v{previous}-{directory.name}/{len(edits) + 1}", label=label,
                                  before_block=i + offset + 1 if old else None, before=old,
                                  after_block=k + offset + 1 if new else None, after=new))
    return sorted(edits, key=lambda edit: edit["label"])


def confirm_rows(rows, ids):
    def validate(row):
        reply_text(row, ["reason"])
        if type(row.get("confirmed")) is not bool:
            raise PipelineError(f"Missing confirmation verdict for {row['id']}")
    reconcile_rows(rows, ids, validate, lambda key, reason: dict(id=key, confirmed=False, reason=reason))


def edit_verdicts(edits, rows):
    if (not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
            or sorted(str(row.get("id")) for row in rows) != sorted(e["id"] for e in edits)):
        raise PipelineError("Delta reviewer must give one verdict for each edit")
    for row in rows:
        require_text(row, ["reason"])
        if type(row.get("confirmed")) is not bool:
            raise PipelineError(f"Missing delta verdict for {row['id']}")
    return rows


def reviewed_edits(packet, delta):
    if "edits" in packet:
        return packet["edits"], delta.get("edit_verdicts", [])
    # Completed reviews retain their original packet, prompt and verdict field.
    return packet.get("claim_edits", []), delta.get("claim_verdicts", [])


def edit_blockers(edits, packet, delta):
    recorded, rows = reviewed_edits(packet, delta)
    # The verdict covers the edit ID, both passages and their locations. The
    # classifier's display order and labels can change independently of coverage.
    def passages(entries):
        return sorted(({k: v for k, v in entry.items() if k != "label"} for entry in entries),
                      key=lambda entry: entry["id"])

    if passages(recorded) != passages(edits):
        return ["Delta reviewer has not reviewed the current list of edits"]
    try:
        edit_verdicts(edits, rows)
    except PipelineError as error:
        return [str(error)]
    return [f"{row['id']}: {row['reason']}" for row in rows if not row["confirmed"]]


def compare_statements(baseline, candidate, version, *, baseline_version="v1", run=None):
    old, new = statements(baseline), statements(candidate)

    def changed(left, right):
        return len(left) != len(right) or any(a != b and not reply_policy.terminal_period_only(a, b)
                                              for a, b in zip(left, right))

    substantive = changed(old, new)
    if old != new and not substantive:
        reply_policy.decide(run, "delta", "cosmetic", f"{version} statement", "Review the terminal period in the statement")
    before = "".join(old).splitlines(keepends=True)
    after = "".join(new).splitlines(keepends=True)
    diff = "".join(difflib.unified_diff(before, after, fromfile=baseline_version, tofile=version))
    old_assertions = quantified_assertions(baseline)
    new_assertions = quantified_assertions(candidate)
    quantifiers = changed(old_assertions, new_assertions)
    if not substantive:
        diff = ""
    if quantifiers and not diff:
        diff = "".join(difflib.unified_diff(old_assertions, new_assertions, fromfile=baseline_version, tofile=version))
    return dict(changed=substantive, diff=diff, quantifiers_changed=quantifiers)


def statement_blocker(result):
    if result["changed"]:
        return ("Changed theorem statement since v1. Inspect statements.json. "
                "Requires fresh Lean verification and review of downstream uses.")
    if result["quantifiers_changed"]:
        return ("Changed quantified assertion since v1. Verify the affected assertion, "
                "its quantifier scope and downstream uses against Lean.")


def axiom_blocker(directory, state):
    evidence = directory / "inputs/evidence"
    for name in ("commands.json", AXIOM_LOG):
        if f"evidence/{name}" not in state["hashes"]:
            return f"Missing frozen Lean evidence: {name}"
    commands = read_record(evidence / "commands.json")
    exit_code = commands.get("axioms", {}).get("exit")
    transcript = (evidence / AXIOM_LOG).read_text()
    for root in state.get("roots", [state["root"]]):
        status, unexpected = classify_axioms(root, transcript, str(exit_code))
        if status not in STANDARD_AXIOM_RESULTS:
            details = ", ".join(unexpected) or status
            return (f"Checked release requires standard axioms for {root}: {details}. "
                    f"See {directory.name}/inputs/evidence/{AXIOM_LOG}.")



def waived_added_checks(owner_rows):
    """Identify waivers that an older validator could grant to an added row."""
    return {row["id"] for row in owner_rows
            if row["decision"] in {"reject", "accept-as-qualification"}
            and MISSING_CHECK.fullmatch(row["id"].partition("/")[2])}


def revision_holds(outcome, parent_manuscript):
    """Separate pinned failures from rulings requiring a whole-finding verdict."""
    awaiting = outcome.get("awaiting_delta", {}).copy()
    locations = outcome.get("target_locations", {})
    source = None
    for row in outcome.get("rejected", []):
        key = row.get("ruling")
        if not key or row.get("attempt") == "retry":
            continue
        # Before target numbering, unresolved was the record of which rulings
        # still needed repair after the retry.
        if "target" not in row and key not in outcome.get("unresolved", {}):
            continue
        method = locations.get(row.get("target"), {}).get("method")
        if method is None and "edit" in row:
            # Outcomes predating location records still contain the original proposal.
            if source is None:
                source = parent_manuscript.read_bytes().decode()
            method = locate_target(source, row["edit"].get("old"))["method"]
        if method in {"unlocated", "approximate"}:
            awaiting[key] = "unlocatable proposal"
    pinned = {key: reason for key, reason in outcome.get("unresolved", {}).items() if key not in awaiting}
    return pinned, awaiting


def outstanding_revision_holds(outcome, parent_manuscript, findings, waived=()):
    pinned, awaiting = revision_holds(outcome, parent_manuscript)
    confirmed = {r["id"] for r in findings if r.get("resolved") is True}
    holds = {key: reason for key, reason in pinned.items() if key not in waived}
    for key, reason in awaiting.items():
        if key not in confirmed and key not in waived:
            holds[key] = outcome.get("unresolved", {}).get(key, reason)
    return holds


def delta_hold_instructions(pinned, unproposed):
    text = ""
    if pinned:
        text += "\nThese rejected rulings remain unresolved in this candidate: " + ", ".join(sorted(pinned))
    if unproposed:
        text += ("\nNo edit was proposed for these rulings. Give an explicit verdict for each after checking "
                 "the candidate against the instruction: " + ", ".join(sorted(unproposed)))
    return text


def historical_delta_prompts(prefix, suffix, outcome, parent):
    """Reconstruct completed pre-finding-verdict packets from their frozen inputs."""
    base = prefix + delta_hold_instructions(outcome.get("unresolved", {}), outcome.get("awaiting_delta", {})) + suffix
    pending = set(outcome.get("open_targets", []))
    if not pending:
        return (base,)
    source = (parent / "inputs/manuscript.md").read_bytes().decode()
    targets = []
    for row in outcome.get("rejected", []):
        key = row["target"]
        if key not in pending or row.get("attempt") == "retry":
            continue
        old = row["edit"].get("old")
        location = outcome.get("target_locations", {}).get(key, {}).get("method", "unlocated")
        if location == "unlocated" and isinstance(old, str) and old.strip() and unique_start(source, old) is None:
            targets.append(f"{key} ({row['ruling']})")
    if not targets:
        return (base,)
    target = (base + f"\nReview these open target numbers in {parent.name}/revision-outcome.json: "
              + ", ".join(targets)
              + ". For each, compare the original rejected proposal and its adjudicated ruling with "
                "the current manuscript.md. Return target_verdicts rows with target (string), resolved "
                "(boolean), and, for a repaired target, quote (verbatim repaired text from the current "
                "manuscript). Leave the target open unless the quoted passage implements the repair.")
    return (base, target, target + " Quote a passage occurring exactly once, containing changed characters from one "
            "uncredited edit under this ruling. Each edit can verify only one target.")


def applied_repair_edits(directory, source):
    following = directory.parent / f"v{int(directory.name[1:]) + 1}"
    outcome = directory / "revise/outcome.json"
    if outcome.exists():
        digest = read_record(following / "round.json").get("revision_outcome_sha256")
        if digest == input_hash(outcome, "revision outcome"):
            return read_record(outcome).get("applied", [])
        return []
    # A clean automated revision has no outcome file. Its proposals count as
    # applied only when the batch reproduces the next frozen manuscript.
    edits = read_record(directory / "revise/result.json").get("result")
    if not isinstance(edits, list) or not edits:
        return []
    accepted = {e["id"] for e in edits if isinstance(e, dict) and isinstance(e.get("id"), str)}
    try:
        spans = [(*exact_bounds(source, e, accepted), e) for e in edits]
    except PipelineError:
        return []
    spans.sort(key=lambda span: span[0])
    if any(left[1] > right[0] for left, right in zip(spans, spans[1:])):
        return []
    candidate = (following / "inputs/manuscript.md").read_bytes()
    return edits if apply_spans(source, spans).encode() == candidate else []


class RepairPassages:
    """Locate revised characters and deletion boundaries in the reviewed manuscript."""

    def __init__(self, directory, manuscript):
        self.source = (directory / "inputs/manuscript.md").read_bytes().decode()
        self.lines = self.source.splitlines(keepends=True)
        self.offsets = [0, *accumulate(map(len, self.lines))]
        self.edits = applied_repair_edits(directory, self.source)
        # Align complete lines first so long manuscripts pay the character-level
        # cost only for the passages that differ.
        after = manuscript.splitlines(keepends=True)
        offsets = [0, *accumulate(map(len, after))]
        self.changes = []
        for tag, i, j, k, end in difflib.SequenceMatcher(None, self.lines, after, autojunk=False).get_opcodes():
            if tag == "equal":
                continue
            left, right = self.offsets[i], offsets[k]
            old, new = self.source[left:self.offsets[j]], manuscript[right:offsets[end]]
            shift = 0
            for a, b, replacement in changed_parts(old, new):
                start = right + a + shift
                self.changes.append((left + a, left + b, start, start + len(replacement)))
                shift += len(replacement) - (b - a)

    def source_offset(self, position, *, end=False):
        """Project a revised quote boundary back through the character diff."""
        shift = 0
        for a, b, c, d in self.changes:
            if position < c:
                break
            if c <= position <= d:
                if c == d:
                    return a if end else b
                if position == c:
                    return a
                if position == d:
                    return b
                return b if end else a
            shift = b - d
        return position + shift

    def confirms(self, ruling, manuscript, quote, *, tolerant=True):
        if tolerant:
            span = AnchorResolver(manuscript).unique(quote)
        else:
            start = unique_start(manuscript, quote)
            span = (start, start + len(quote)) if start is not None else None
        if span is None:
            return False
        start, end = span
        lines = [line.rstrip("\r\n") for line in self.lines]
        line, anchor = ruling["line"], ruling["quote"]
        regions = quote_regions(lines, line, anchor, tolerant=tolerant)
        if quote_too_short(anchor) and 1 <= line <= len(lines):
            pos = unique_start(lines[line - 1], anchor)
            if pos is not None:
                regions = [(line, pos, pos + len(anchor))]
        old_start = self.source_offset(start)
        old_end = self.source_offset(end, end=True)
        nearby = []
        if regions:
            # Allow the surrounding line and immediate neighbors as context.
            # The changed characters themselves must touch the ruled passage.
            first_line, last_line = regions[0][0], regions[-1][0]
            if (self.offsets[max(0, first_line - 2)] <= old_start and
                    old_end <= self.offsets[min(len(lines), last_line + 1)]):
                nearby.extend((self.offsets[n - 1] + a, self.offsets[n - 1] + b) for n, a, b in regions)
        for edit in self.edits:
            if edit["id"] == ruling["id"] and (contains(edit["new"], quote) if tolerant else quote in edit["new"]):
                left = unique_start(self.source, edit["old"])
                if left is not None and left <= old_start and old_end <= left + len(edit["old"]):
                    nearby.append((left, left + len(edit["old"])))
        for a, b, c, d in self.changes:
            # A deletion has no surviving character. Its quote must straddle
            # the join, so quoting just the unchanged prefix cannot confirm it.
            if c == d:
                touched = start < c < end
                at_edge = (c == 0 and not manuscript[:start].strip("\r\n")
                           or c == len(manuscript) and not manuscript[end:].strip("\r\n"))
                if not touched and at_edge:
                    # The surviving text alone cannot prove a partial change
                    # to the anchor (e.g. merely deleting its parenthesis).
                    touched = bool(regions) and all(
                        a <= self.offsets[n - 1] + lo and self.offsets[n - 1] + hi <= b
                        for n, lo, hi in regions)
            else:
                touched = max(start, c) < min(end, d)
            if touched and any(not self.source[b:left].strip() and not self.source[right:a].strip()
                               for left, right in nearby):
                return True
        return False


def confirms_repair(row, manuscript, unchanged, ruling, path, passages, *, policy=REVIEW_POLICY, tolerant=True):
    quote = row.get("repair_quote")
    matched = (contains(manuscript, quote) if tolerant
               else isinstance(quote, str) and quote.strip() and quote in manuscript)
    if row.get("resolved") is not True or row.get("qualification") is not None or unchanged or not matched:
        return False
    if policy < 7 and report_keyword(ruling["decision"]) != "partly":
        return True
    if path not in passages:
        passages[path] = RepairPassages(path, manuscript)
    return passages[path].confirms(ruling, manuscript, quote, tolerant=tolerant)


def effective_delta(state, rows, actor, additional=(), other=None, qualifications=()):
    """Either reader may veto. Only an eligible reader supplies the entire positive row."""
    extra = {row["id"]: row for row in additional}
    for row in rows:
        key = row["id"]
        second = extra.get(key)
        writers = revisers.writers_for(state, key)
        if key in state.get("repair_holds", {}):
            yield dict(id=key, resolved=False, qualification=None, reason=state["repair_holds"][key])
        elif second and not second["resolved"]:
            yield second
        elif not row["resolved"] or not writers or (actor and revisers.can_check(state, actor, writers)):
            yield row
        elif (second and other and revisers.can_check(state, other, writers)
              and (key not in qualifications and not row.get("qualification") and not second.get("qualification")
                   or independent_of_adjudicator(state, other))):
            yield second
        else:
            yield dict(id=key, resolved=False, qualification=None,
                       reason="Held: no independent delta verdict for this repair")


def saved_delta_findings(directory):
    primary = read_record(directory / "delta/result.json")
    rows = quote_followup.effective_rows(directory, "delta", primary.get("result", {}).get("findings", []))
    state = read_record(directory / "round.json")
    if not rows or not any(revisers.writers_for(state, row["id"]) for row in rows):
        return rows
    actor = primary.get("packet", {}).get("engine")
    followup = read_record(directory / "delta-quote-followup/result.json")
    if followup and followup.get("packet", {}).get("engine") != actor:
        raise PipelineError("Wrong delta quote follow-up reader")
    extra_path = directory / "delta-additional/result.json"
    extra = read_record(extra_path)
    published = read_record(directory / "disposition.json")
    if extra and published:
        digest = published.get("hashes", {}).get(str(extra_path.relative_to(directory.parent)))
        if not digest or input_hash(extra_path, "additional delta") != digest:
            raise PipelineError("Unbound additional delta verdict")
    return list(effective_delta(state, rows, actor, extra.get("result", {}).get("findings", []),
                                extra.get("packet", {}).get("engine")))


def check_delta(history, attempts, *, obligations=None):
    directory, state, _ = history[-1]
    baseline = (history[0][0] / "inputs/manuscript.md").read_bytes().decode()
    candidate = (directory / "inputs/manuscript.md").read_bytes().decode()
    disclosures = AnchorResolver(candidate)
    completed = (directory / "delta/result.json").exists()
    followup_policy = directory / "delta/quote-followup-policy.json"
    tolerant = not completed or followup_policy.exists()

    def visible(quote):
        return disclosures.matches(quote) if tolerant else quote.strip() and quote in candidate

    active = None
    if settling.enabled(state):
        parent = history[-2][0]
        previous = read_record(parent / "disposition.json")
        baseline = settling.source(parent)
        if "issues" in previous:
            active = {i for v in previous["issues"].values() if v["state"] == "open" for i in v["ids"]}
        else:
            active = {s.partition(": ")[0] for s in previous.get("blockers", [])}
    located = {}
    if active is not None:
        located = candidate_review.verify_locators(baseline, candidate, state.get("repair_locators", []))
        active.update(located)
        active.update(s.partition(": ")[0] for s in previous.get("qualifications", [])
                      if not visible(s.partition(": ")[2]))
        for choice in state.get("candidate_rulings", []):
            if choice["decision"] == "require-fix":
                active.add(choice["id"])
            else:
                active.discard(choice["id"])
    result = compare_statements(baseline, candidate, directory.name,
                                baseline_version=history[-2][0].name if active is not None else "v1",
                                run=reply_policy.run_for(attempts))
    edits = manuscript_edits(directory, candidate, run=reply_policy.run_for(attempts) if not completed else None)
    comparison = directory / "statements.json"
    # Preserve the packet seen by a completed delta reader, including on upgrades.
    # editorial verifies its digest. The deterministic hold uses today's comparison.
    if attempts is None and not completed:
        raise PipelineError("Missing completed delta review")
    if not completed:
        write_json(followup_policy, {"attempts": 1})
        baseline_state = history[-2][1] if active is not None else history[0][1]
        write_packet_json(comparison, dict(result, edits=edits, baseline_sha256=baseline_state["manuscript_sha256"],
                                    manuscript_sha256=state["manuscript_sha256"]))
    files = evidence(directory, state) | {"statements.json": comparison}
    automatic_repairs = set()
    if digest := state.get("auto_verdict_sha256"):
        path = directory / "auto-verdict.json"
        if input_hash(path, "automatic repair verification") != digest:
            raise PipelineError("Changed automatic repair verification")
        verification = read_record(path)
        if verification.get("delta_verified_repairs") is True:
            files["auto-verdict.json"] = path
            automatic_repairs.update(verification.get("verified_repairs", ()))
    unresolved = {}
    awaiting_delta = {}
    saved_outcome = {}
    if digest := state.get("revision_outcome_sha256"):
        outcome = history[-2][0] / "revise/outcome.json"
        if input_hash(outcome, "revision outcome") != digest:
            raise PipelineError("Changed revision outcome for delta review")
        saved_outcome = read_record(outcome)
        unresolved, awaiting_delta = revision_holds(saved_outcome, history[-2][0] / "inputs/manuscript.md")
    prior = []
    prior_qualifications = set()
    old_waivers = set()
    mathematical_errors = set()
    full_repairs = {}
    repair_locations = {}
    passages = {}
    unchanged = set()
    for path, previous_state, rows in history[:-1]:
        rows = [row for row in rows if not row.get("cosmetic")]
        if active is not None:
            rows = [r for r in rows if r["id"] in active]
            if not rows and path != history[-2][0]:
                continue
        if active is None or rows:
            files[f"{path.name}/ADJUDICATION.md"] = path / "ADJUDICATION.md"
        files[f"{path.name}/manuscript.md"] = path / "inputs/manuscript.md"
        prior_side = previous_state.get("hashes", {}).get(CONCORDANCE)
        if prior_side is not None and prior_side != state["hashes"].get(CONCORDANCE):
            side = path / "inputs" / CONCORDANCE
            if input_hash(side, "delta concordance") != prior_side:
                raise PipelineError(f"Changed parent concordance: {side}")
            files[f"{path.name}/{CONCORDANCE}"] = side
        outcome = path / "revise/outcome.json"
        if outcome.exists():
            files[f"{path.name}/revision-outcome.json"] = outcome
        if active is not None or previous_state.get("review_policy", 0) >= 7 or any(r.get("requires_repair") or report_keyword(r["decision"]) == "partly" for r in rows):
            originals = read_record(path / "findings.json")
            checked = repair_checks(rows, originals, previous_state.get("review_policy", 0))
            if active is not None:
                checked.update(r["id"] for r in rows if r["decision"] in {"accept", "partly"})
                checked.update(r["id"] for r in state.get("candidate_rulings", []) if r["decision"] == "require-fix")
            for r in rows:
                if r["id"] in checked or r["id"] in located:
                    repair_locations[r["id"]] = r, path
                    full_repairs[r["id"]] = originals.get(r["id"], {}).get("observation", r["reason"])
            if previous_state["manuscript_sha256"] == state["manuscript_sha256"]:
                unchanged.update(checked)
        prior.extend(r["id"] for r in rows)
        mathematical_errors.update(r["id"] for r in rows if report_keyword(r.get("classification", "")) == "mathematical-error")
        prior_qualifications.update(r["id"] for r in rows if report_keyword(r["decision"]) == "qualification")
    prefix = """Delta check. Compare the current manuscript.md with the earlier versions and their rulings.
Fact-check every edited paragraph against the frozen Lean evidence. Verify hypotheses, quantifiers and
statements including unlabelled claims. Recheck downstream uses and collateral losses. Audit new claims
and every edited citation against the citation evidence. Hold unverifiable claims or citations.
For contested mathematics, act as the subject reader. Identify the Lean declaration and downstream
uses before marking the finding resolved. Leave it unresolved if an owner decision is still needed.
Return JSON containing findings (one {id, resolved: boolean, reason} per prior ID, verifying the accepted
edit or reason for rejection), and checks keyed by statements, fidelity, citations, collateral, new_claims.
Each check has passed (boolean) and evidence (specific passages and your reason)."""
    if state.get("review_policy", 0) >= 2:
        prefix = prefix.replace("Hold unverifiable claims or citations.",
                                "Hold claims of verification that the evidence cannot support.")
        prefix += """
Use evidence/citation-verification.json for the current version, including every edited
reference and cited numbered result. Confirm each automated edit implements its accepted ruling.
An external application accurately and visibly disclosed as unverified by this build is a
qualification. Such a disclosure passes scope checks. Hold inaccurate or hidden disclosures
and mathematical errors. In the findings row for every prior qualification, return qualification
(a description of the current visible limitation, or null if removed or now verified).
Respect prior owner rulings in supplied owner-disposition files. A require-fix needs verified repair."""
        for path, _, _ in history[:-1]:
            edits_receipt = path / "revise/result.json"
            if (f"{path.name}/revision-outcome.json" not in files and edits_receipt.exists()
                    and isinstance(read_record(edits_receipt).get("result"), list)):
                files[f"{path.name}/automated-edits.json"] = edits_receipt
            disposition_file = path / "disposition.json"
            if disposition_file.exists():
                owner_rows = read_record(disposition_file).get("owner_rulings", [])
                if owner_rows:
                    files[f"{path.name}/owner-disposition.json"] = disposition_file
                    old_waivers.update(waived_added_checks(owner_rows))
                    prior_qualifications.update(r["id"] for r in owner_rows if r["decision"] == "accept-as-qualification")
    if active is not None:
        prefix += "\nReturn findings only for these open IDs: " + json.dumps(prior)
        prefix += "\nStandard source-access qualifications are disclosed in the generated citation note. Do not require checking claims in the manuscript."
    if any(name.endswith("/revision-outcome.json") for name in files):
        prefix += ("\nUse revision-outcome.json for applied and rejected edits in each partial revision."
                   " Only the applied edits entered the automated manuscript.")
    unproposed = [key for key, reason in awaiting_delta.items() if reason == "no edit proposed"]
    instructions = delta_hold_instructions(unresolved, unproposed)
    unlocated = awaiting_delta.keys() - unproposed
    if unlocated:
        instructions += ("\nFor these rulings, compare each unapplied proposal (old and new text in revision-outcome.json) "
                         "and the full adjudicated instruction with the current manuscript.md. In findings, give an "
                         "explicit verdict on whether the entire ruling is repaired: " + ", ".join(sorted(unlocated)))
    suffix = ""
    if old_waivers:
        prior_qualifications -= old_waivers
        suffix += ("\nThese adjudicator checks require independently verified repair despite a prior owner waiver: "
                   + ", ".join(sorted(old_waivers)))
    if state.get("review_policy", 0) >= 3:
        prefix = prefix.replace("a description of the current visible limitation", "the verbatim manuscript disclosure, "
                                "independently confirmed accurate and visible")
        suffix += "\nFor rulings with a disputed citation correction, confirm the accepted repair resolves that correction before marking the ID resolved."
        for path, _, rows in history[:-1]:
            protected = protected_findings(rows, read_record(path / "findings.json"))
            if protected & prior_qualifications:
                suffix += ("\nThese formerly qualified mathematical or unclassified findings need verified repair: "
                           + ", ".join(sorted(protected & prior_qualifications)))
                prior_qualifications -= protected
    packet = read_record(comparison)
    if "edits" in packet:
        suffix += """
For every entry in edits in statements.json, return one edit_verdicts row with its id,
confirmed (boolean), and reason. Check the before and after blocks in context, including
deletions. Claims appear first. Check prose edits for fidelity and unintended changes too.
Mark incorrect or unverifiable edits unconfirmed and explain why."""
    elif "claim_edits" in packet:
        suffix += """
For each claim_edits entry in statements.json return one claim_verdicts row with its id,
confirmed (true only if the revised edit is mathematically correct in context), and reason
citing the evidence. Mark false or unverifiable edits unconfirmed."""
    previous_prompts = (historical_delta_prompts(prefix, suffix, saved_outcome, history[-2][0])
                        if completed and saved_outcome else ())
    prompt = prefix + instructions + suffix
    if full_repairs:
        prior_qualifications.difference_update(full_repairs)
        previous_prompts = (*previous_prompts, prompt)
        prompt += ("\nFor these original findings verify that the current revision repairs the entire substantive "
                   "objection, including any declined part. A ruling, referral, or qualification cannot clear it. "
                   "For a resolved finding give repair_quote (verbatim current manuscript passage showing the "
                   "repair, or the surrounding passage for a deletion) and explain the repair in reason.\n"
                   + json.dumps(full_repairs, ensure_ascii=False, sort_keys=True))
        previous_prompts = (*previous_prompts, prompt)
        prompt += (" For partly accepted findings, explicitly address the declined part of the objection in reason. "
                   "Quote a unique revised passage containing changed characters at the ruled passage or within "
                   "an applied edit for this ruling. For a deletion, quote across the deletion boundary.")
    if automatic_repairs & full_repairs.keys():
        prompt += ("\nFor IDs independently verified in auto-verdict.json, recheck the entire finding against "
                   "the same frozen candidate and quote a unique passage that demonstrates the resolution. "
                   "This passage may be unchanged if the verified resolution does not require an edit there.")
    if located:
        prompt += ("\nCheck the following operator repair locations against the original findings and evidence. "
                   "For a confirmed repair return the supplied verbatim quote as repair_quote.\n"
                   + json.dumps(located, sort_keys=True, ensure_ascii=False))
    checks = {"statements", "fidelity", "citations", "collateral", "new_claims"}

    def validate_finding(r):
        reply_text(r, ["reason"])
        if r["id"] in state.get("repair_holds", {}):
            r.update(resolved=False, qualification=None, reason=state["repair_holds"][r["id"]])
            return
        if type(r.get("resolved")) is not bool:
            raise PipelineError("Delta requires a resolution for each ID")
        if "repair_quote" in r and (not isinstance(r["repair_quote"], str) or len(r["repair_quote"]) > MAX_REVIEW_TEXT):
            # null, a list or another type is not evidence: drop it, so a repair that needs a quote stays held.
            r.pop("repair_quote")
        if r["id"] in located:
            expected, quoted = located[r["id"]]["quote"], r.get("repair_quote")
            matched = same_passage(expected, quoted) if tolerant and isinstance(quoted, str) else expected == quoted
            if r["resolved"] and (not matched or r.get("qualification") is not None):
                reason = (AnchorResolver(expected).diagnostic(r["id"], quoted, label="delta located repair quote")
                          if tolerant else "Delta did not confirm the located repair")
                r.update(resolved=False, qualification=None, reason=reason)
        elif r["id"] in full_repairs and r["resolved"] and not (
                r.get("qualification") is None and disclosures.unique(r.get("repair_quote"))
                if r["id"] in automatic_repairs else
                confirms_repair(r, candidate, r["id"] in unchanged, *repair_locations[r["id"]], passages,
                                policy=state.get("review_policy", 0), tolerant=tolerant)):
            reason = f"requires repair. Delta did not confirm the full finding in revised text. {r['reason']}"
            if tolerant:
                reason += " " + disclosures.diagnostic(r["id"], r.get("repair_quote"), label="delta repair quote")
            r.update(resolved=False, qualification=None, reason=reason)
        # Bind the effective verdict in the receipt as well as DELTA.md.
        # The attempt sidecar preserves the reader's original response.
        if r["id"] in unresolved:
            r.update(resolved=False, reason=unresolved[r["id"]], qualification=None)
        if r["id"] in full_repairs and not r["resolved"]:
            r["qualification"] = None
        if r.get("qualification") is not None and (r["id"] in old_waivers or r["id"] in mathematical_errors):
            # A delta reader may not waive mathematics. Hold the ID instead of discarding the paid review.
            r.update(resolved=False, qualification=None,
                     reason=f"Mathematical finding cannot be waived; requires repair. Reader's reason: {r['reason']}")
        if r["id"] in hold_qualifications:
            r.update(resolved=False, qualification=None,
                     reason="Held: delta qualification requires a different model from the adjudicator and repair writers")
        if r["id"] in prior_qualifications and ("qualification" not in r or
                (r["qualification"] is not None and not isinstance(r["qualification"], str))):
            raise PipelineError(f"Delta requires the current qualification for {r['id']}")
        if state.get("review_policy", 0) >= 3 and r.get("qualification") is not None and (
                r["id"] not in prior_qualifications or not isinstance(r["qualification"], str)
                or len(r["qualification"]) > MAX_REVIEW_TEXT or not visible(r["qualification"])):
            # A qualification the manuscript does not carry verbatim cannot support a resolution.
            # Hold this ID instead of discarding the whole paid delta review.
            shown = r["qualification"] if isinstance(r["qualification"], str) else repr(r["qualification"])
            reason = (disclosures.diagnostic(r["id"], shown, label="held qualification") if tolerant else
                      f"Held: the cited qualification is not verbatim in the current manuscript ({shown[:200]!r})")
            r.update(resolved=False, qualification=None, reason=reason + f". Reader's reason: {r.get('reason', '')}")

    def validate(result):
        if not isinstance(result, dict) or not ({"checks", "findings"} & result.keys()):
            raise PipelineError("Delta requires statement, fidelity, citation, collateral and new claim checks")
        if not isinstance(result.get("checks"), dict):
            result["checks"] = {}
        rows = result.get("findings")
        if not isinstance(rows, list):
            rows = result["findings"] = [None]
        if completed and isinstance(rows, list):
            # Materialize missing historical verdicts only in the effective review.
            # Leave the paid receipt unchanged, including its packet hashes.
            present = {r["id"] for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)}
            for key in sorted(awaiting_delta.keys() - present):
                rows.append(dict(id=key, resolved=False, reason="Historical delta lacks a finding verdict",
                                 qualification=None))
        reconcile_rows(rows, prior, validate_finding,
                       lambda key, reason: dict(id=key, resolved=False, reason=reason, qualification=None))
        for key in sorted(checks - result["checks"].keys()):
            result["checks"][key] = dict(passed=False, evidence=f"Missing delta check: {key}")
        for key, row in result["checks"].items():
            try:
                if key not in checks:
                    raise PipelineError(f"Unknown delta check: {key}")
                if not isinstance(row, dict) or type(row.get("passed")) is not bool:
                    raise PipelineError("Missing delta verdict")
                reply_text(row, ["evidence"])
            except PipelineError as error:
                result["checks"][key] = dict(passed=False, evidence=str(error))

        recorded, verdicts = reviewed_edits(packet, result)
        field = "edit_verdicts" if "edits" in packet else "claim_verdicts"
        if recorded or field in result:
            if not isinstance(verdicts, list):
                verdicts = [None]
            confirm_rows(verdicts, [e["id"] for e in recorded])
            result[field] = verdicts

    reader = "adversarial-2"
    if not state.get("repair_writers") and not prior_qualifications:
        # A later round can inherit an earlier writer without a new routed repair.
        # Use the one ordinary delta call for that writer's independent reader.
        writers = {slot for key in prior for slot in revisers.writers_for(state, key)}
        if len(writers) == 1:
            from review_collateral import checker
            reader = checker(state, writers)
    hold_qualifications = set()
    if prior_qualifications and state.get("review_policy", 0) >= 3:
        reader = independent_reader(state) or reader
        hold_qualifications = {key for key in prior_qualifications
                               if independent_reader(state, revisers.writers_for(state, key)) is None}
    if has_history(state):
        from review_history import RECONCILE, WHOLE
        observations = {}
        for path, _, rulings in history[:-1]:
            originals = read_record(path / "findings.json")
            for ruling in rulings:
                observation = originals.get(ruling["id"], {}).get("observation")
                if (ruling["classification"] == "style" and report_keyword(ruling["decision"]) in {"accept", "partly"}
                        and observation and len(observation) <= 800 and len(observations) < 12):
                    observations[ruling["id"]] = observation
        prompt += "\n" + WHOLE + json.dumps(observations, sort_keys=True)
        scope = {}
        for path, _, _ in history[-2:]:
            originals = read_record(path / "findings.json")
            short = [(key, r["observation"]) for key, r in originals.items() if len(r["observation"]) <= 800]
            scope.update(short[:8])
        prompt += "\n" + RECONCILE + json.dumps(scope, sort_keys=True)
    def read_delta(stage, slot):
        return editorial(directory, state, attempts, stage, slot, prompt, files, validate,
                         checks | {"checks", "findings", "id", "resolved", "reason", "qualification",
                                   "evidence", "passed", "repair_quote", "edit_verdicts", "claim_verdicts", "confirmed"},
                         previous_prompts=previous_prompts, reply=JSON_OBJECT)

    delta = read_delta("delta", reader)
    if tolerant and state.get("review_policy", 0) >= 7:
        def quote_problem(row):
            return any(fragment in row["reason"] for fragment in (
                ": delta located repair quote ", ": delta repair quote ", ": held qualification "))

        rejected = {row["id"]: row["reason"] for row in delta["findings"] if quote_problem(row)}
        accepted = {row["id"]: row for row in delta["findings"] if row["id"] not in rejected}

        def followup(path, ids):
            def validate_followup(rows):
                reconcile_rows(rows, set(ids), validate_finding,
                               lambda key, reason: dict(id=key, resolved=False, reason=reason, qualification=None))

            corrected = editorial(
                directory, state, attempts, "delta-quote-followup", reader,
                "Recheck only the findings in quote-failures.json in the frozen manuscript and evidence. "
                "Return a JSON list with id, resolved, reason, qualification, and repair_quote when applicable. "
                "Leave a finding unresolved if the evidence does not establish its repair.",
                files | {path.name: path}, validate_followup,
                {"id", "resolved", "reason", "qualification", "repair_quote"}, allow_retry=False)
            return {row["id"]: row for row in corrected}

        followup_receipt = directory / "delta-quote-followup/result.json"
        if rejected and (attempts is not None or followup_receipt.is_file()):
            effective = quote_followup.resolve(directory, "delta", accepted, rejected, followup, attempts=attempts)
            delta["findings"] = [effective[row["id"]] for row in delta["findings"]]
    actor = state.get("slots", {}).get(reader, {}).get("engine")
    extra, other = {}, None
    for writer in state.get("repair_writers", []):
        if different_model(actor, state["slots"][writer]["engine"]):
            continue
        from review_collateral import checker
        alternate = checker(state, writer)
        other = state["slots"][alternate]["engine"]
        extra = read_delta("delta-additional", alternate)
        delta["checks"].update({k: v for k, v in extra["checks"].items() if not v["passed"]})
        unresolved.update({f"delta-additional/{i}": reason
                           for i, reason in enumerate(edit_blockers(edits, packet, extra), 1)})
        break
    delta["findings"] = list(effective_delta(state, delta["findings"], actor,
                                              extra.get("findings", []), other, prior_qualifications))
    blockers = [f"{r['id']}: {r['reason']}" for r in delta["findings"] if not r["resolved"]]
    blockers.extend(f"{key}: {reason}" for key, reason in unresolved.items() if key not in prior)
    blockers.extend(f"{k}: {r['evidence']}" for k, r in delta["checks"].items() if not r["passed"])
    blockers.extend(edit_blockers(edits, packet, delta))
    if active is None and (reason := statement_blocker(result)):
        blockers.append(reason)
    lines = [f"# Delta review for {directory.name} ({state['manuscript_sha256']})", ""]
    for row in reviewed_edits(packet, delta)[1]:
        lines.append(f"- {row['id']} ({'confirmed' if row['confirmed'] else 'held'}) — {row['reason']}")
    for key, row in delta["checks"].items():
        lines.append(f"- {key} ({'pass' if row['passed'] else 'held'}) — {row['evidence']}")
    for row in delta["findings"]:
        lines.append(f"- {row['id']} ({'resolved' if row['resolved'] else 'open'}) — {row['reason']}")
    layout_rows = review_layout.open_layout(directory, state, run=reply_policy.run_for(attempts))
    if "layout_limits" in state:
        lines.extend(["", "## Layout", "", *([f"- {row['blocker']}" for row in layout_rows]
                                              or ["Layout passes or has an owner ruling."])])
    if blockers:
        lines.extend(["", "## Blockers", "", *[f"- {reason}" for reason in blockers]])
    if attempts is not None:
        write_review_report(directory, "DELTA.md", "\n".join(lines) + "\n")
    qualifications = []
    for r in delta["findings"]:
        if r["resolved"] and isinstance(r.get("qualification"), str) and r["qualification"].strip():
            qualifications.append(f"{r['id']}: {r['qualification']}")
    if obligations is not None:
        categories = {}
        for prior_directory, _, prior_rows in history[:-1]:
            originals = read_record(prior_directory / "findings.json")
            for ruling in prior_rows:
                key = ruling["id"]
                categories[key] = parking.ruling_category(ruling, originals.get(key, {}))
        for finding in delta["findings"]:
            if not finding["resolved"]:
                key = finding["id"]
                obligations.append(parking.obligation(key, categories.get(key, "unknown"),
                                                       f"{key}: {finding['reason']}"))
    return blockers, qualifications


def independent_of_adjudicator(state, engine):
    adjudicator = state["slots"]["journal-1"]["engine"]
    return (engine["model"] != adjudicator["model"] or engine["model"] == BACKEND_DEFAULT
            and engine["family"] != adjudicator["family"]) and different_model(engine, adjudicator)


def independent_reader(state, writers=()):
    for slot in ("adversarial-2", *state["slots"]):
        engine = state["slots"][slot]["engine"]
        if independent_of_adjudicator(state, engine) and revisers.can_check(state, engine, writers):
            return slot
    return None


def check_qualifications(directory, state, attempts, proposals):
    if not proposals:
        return [], [], {}
    matcher = AnchorResolver((directory / "inputs/manuscript.md").read_text())
    held = [matcher.diagnostic(row["id"], row["quote"], label="qualification disclosure")
            for row in proposals if not matcher.matches(row["quote"])]
    proposals = [row for row in proposals if matcher.matches(row["quote"])]
    if not proposals:
        return held, [], {}
    reader = independent_reader(state)
    writers = {slot for row in proposals for slot in revisers.writers_for(state, row["id"])}
    if reader is not None and writers:
        reader = independent_reader(state, writers) or reader
        actor = state["slots"][reader]["engine"]
        eligible = []
        for row in proposals:
            if revisers.can_check(state, actor, revisers.writers_for(state, row["id"])):
                eligible.append(row)
            else:
                held.append(f"{row['id']}: Qualification requires a reader independent of the repair writers")
        proposals = eligible
    if not proposals:
        return held, [], {}
    files = evidence(directory, state)
    for row in proposals:
        version = row["id"].split("/", 1)[0]
        for name in ("findings.json", "ADJUDICATION.md"):
            files[f"{version}/{name}"] = directory.parent / version / name
    request = json.dumps(proposals, sort_keys=True)
    stage = "qualifications-" + hashlib.sha256(request.encode()).hexdigest()
    prompt = """Check each proposed qualification against its original finding, the manuscript in
context and the evidence. Confirm only if the quoted disclosure accurately describes the limitation
and a reader can see it where the claim is made. Return one {id, confirmed: boolean, reason} per
proposal in a JSON list. Proposals follow.\n""" + request

    def validate(rows):
        confirm_rows(rows, [r["id"] for r in proposals])

    if reader is None:
        return held + [f"{r['id']}: Qualification requires a different model from the adjudicator"
                for r in proposals], [], {}
    rows = editorial(directory, state, attempts, stage, reader, prompt, files, validate, {"id", "confirmed", "reason"})
    quotes = {r["id"]: r["quote"] for r in proposals}
    held += [f"{r['id']}: Qualification unconfirmed: {r['reason']}" for r in rows if not r["confirmed"]]
    confirmed = [f"{r['id']}: {quotes[r['id']]}" for r in rows if r["confirmed"]]
    receipt = directory / stage / "result.json"
    return held, confirmed, {str(receipt.relative_to(directory.parent)): input_hash(receipt, stage)}


def concordance_failures(directory, *, include_current=True):
    """Locate failed source checks and carry owner waivers on the exact row."""
    def located(path):
        rows = read_record(path / "inputs" / CITATIONS).get("concordance", {}).get("findings", [])
        if not rows:
            return {}
        lines = (path / "inputs" / CONCORDANCE).read_text(encoding="utf-8").splitlines()
        return {f"{path.name}/concordance/{row['line']}:{row['column']}":
                dict(row, text=lines[row["line"] - 1]) for row in rows}

    def identity(row):
        return row["line"], row["text"], row["column"], row["reference"], row["reason"]

    rows = located(directory)
    if not rows:
        return rows
    waived = set()
    for n in range(1, int(directory.name[1:]) + int(include_current)):
        folder = directory.parent / f"v{n}"
        decisions = [r["id"] for r in read_record(folder / "disposition.json").get("owner_rulings", [])
                     if "/concordance/" in r["id"] and r["decision"] == "reject"]
        if decisions:
            previous = rows if folder == directory else located(folder)
            waived.update(identity(previous[key]) for key in decisions if key in previous)
    return {key: row for key, row in rows.items() if identity(row) not in waived}


def concordance_blockers(directory, *, include_current=True):
    return {key: f"{CONCORDANCE}:{r['line']}:{r['column']}: {r['reason']}"
            for key, r in concordance_failures(directory, include_current=include_current).items()}


def citation_blockers(directory, *, all_rows=False, include_current=True):
    path = directory / "inputs" / CITATIONS
    if not path.is_file():
        return {}
    blockers = concordance_blockers(directory, include_current=include_current)
    ledger = read_record(path)
    for finding in ledger.get("internal_findings", []):
        key = f"{directory.name}/lean/{finding['line']}:{finding['column']}"
        blockers[key] = finding["reason"]
    for row in ledger["citations"]:
        if row["status"] != "UNVERIFIABLE":
            continue
        if "locator_reference" in row:
            blockers[f"{directory.name}/locator/{row['locator_reference']}"] = f"UNVERIFIABLE locator {row['locator']}"
        elif row.get("reason") == MISSING_REASON:
            key = f"{directory.name}/citation/{row['reference']}"
            blockers[key] = f"UNVERIFIABLE [{row['key']}] {row['result']} at line {row['line']}: {MISSING_REASON}"
        if row.get("reason") and row["reason"] != MISSING_REASON:
            blockers[f"{directory.name}/citation/{row['reference']}"] = row["reason"]
        if all_rows and not row.get("reason") and "locator_reference" not in row:
            blockers[f"{directory.name}/citation/{row['reference']}"] = row.get("checked") or "Missing independent source support"
    return blockers


def credits_pending(snapshot):
    row = snapshot["answers"].get("credits", {})
    return row.get("value") != "omit" and not owner.wording(snapshot, "credits", "credits")


def proof_evidence(slot, verdict, rows, version):
    prefix = f"{version}/{slot}/"
    accepted = [r["id"] for r in rows if r["id"].startswith(prefix) and r["decision"] == "accept"
                and r.get("lean_declaration") and r.get("lean_quote")]
    if accepted:
        return f"{verdict}: accepted mathematical finding {', '.join(accepted)}"
    return f"proof-verdict reconciliation failed: {verdict} lacks an accepted mathematical finding from {slot}"


def repair_hold(row):
    if row.get("lean_declaration") and row.get("lean_quote"):
        return (f"{row['id']}: accepted mathematical finding. Manuscript: {row['quote']} "
                f"Lean ({row['lean_declaration']}): {row['lean_quote']} Discrepancy: {row['reason']}")
    referral = " (referred to owner)" if report_keyword(row["decision"]) == "owner-decision" else ""
    return f"{row['id']}: requires repair{referral}. {row['reason']} Edit: {row['edit']}"


def reader_verdict_objections(directory, state):
    from release_review import reader_math_verdict

    if state.get("findings_format") != 2:
        return
    for name, slot in state["slots"].items():
        path = directory / name / "report.md"
        if not path.is_file():
            continue
        body = slot.get("unreadable_reply") or path.read_text(encoding="utf-8").split("\n", 5)[-1]
        if reasons := list(reader_math_verdict(body, slot["role"])):
            key = f"{directory.name}/{name}/reader-verdict"
            yield key, f"{key}: [mathematical-error] " + " | ".join(reasons)


def disposition(root, history, blockers, qualifications, attempts, *, preview=False, typed_shadow=False, delta_obligations=(), readback=False):
    directory, state, rows = history[-1]
    typed = parking.enabled(state) or typed_shadow
    blockers = list(blockers)
    qualifications = list(qualifications)
    types = dict(enumerate(parking.reconcile(delta_obligations, blockers))) if typed else {}

    def add(message, key, category, action=""):
        if typed:
            types[len(blockers)] = parking.obligation(key, category, message, action)
        blockers.append(message)

    originals = read_record(directory / "findings.json") if typed else {}
    bindings = parking.coverage_bindings(directory, state, rows, protected_findings(rows, originals),
                   read_record(directory / "inputs" / CITATIONS)) if typed else {}
    proposals = [dict(id=r["id"], quote=r["quote"], reason=r["reason"])
                 for r in rows if report_keyword(r["decision"]) == "qualification" and not r.get("requires_repair")]
    proposals.extend({k: r[k] for k in ("id", "reason", "quote")}
                     for r in state.get("candidate_rulings", []) if r["decision"] == "accept-as-qualification")
    if owner.enabled(state):
        snapshot = owner.load(root.parent, state["owner_decisions"])
        if state.get("review_policy", 0) >= 7 and credits_pending(snapshot):
            add("Owner decision pending: credits", "credits", "D")
        for reason in owner.material_holds(snapshot):
            topic = reason.removeprefix("Owner decision pending: ")
            if state.get("auto_review") and topic in {"source-reading", "source-edition", "reference", "human-review"}:
                continue
            else:
                add(reason, "owner-decisions", "D")
    held, confirmed, receipts = check_qualifications(directory, state, attempts, proposals)
    blockers.extend(held)
    qualifications.extend(confirmed)
    for reason in correction_blockers(history):
        add(reason, reason.partition(": ")[0], "B1")
    citations = citation_blockers(directory, include_current=False)
    if typed:
        for i, row in enumerate(read_record(directory / "inputs" / CITATIONS).get("citations", []), 1):
            if row["status"] == "UNVERIFIABLE":
                key = f"{directory.name}/citation/{row.get('reference', i)}"
                locator = f"{directory.name}/locator/{row.get('locator_reference')}"
                if key not in citations and locator not in citations:
                    citations[key] = row.get("checked") or "Missing independent source support"
    if state.get("evidence_generation"):
        ledger = read_record(directory / "inputs" / CITATIONS)
        for key in parking.outstanding_coverage(directory, ledger):
            citations.setdefault(key, "Original citation occurrence still needs verified edition and locator support")
    for key, reason in citations.items():
        category = "B1" if reason == "source edition unavailable" else "unknown"
        add(f"{key}: {reason}", key, "B2" if key in bindings else category, bindings.get(key, ""))
    if state.get("revision_outcome_sha256"):
        saved = read_record(history[-2][0] / "revise/outcome.json")
        findings = saved_delta_findings(directory)
        unresolved = outstanding_revision_holds(saved, history[-2][0] / "inputs/manuscript.md", findings)
    else:
        outcome = read_record(directory / "revise/outcome.json")
        unresolved = outcome.get("unresolved", {}) | outcome.get("awaiting_delta", {})
        blockers.extend(f"{key}: {reason}" for key, reason in unresolved.items())
    for r in rows:
        if r.get("requires_repair"):
            add(repair_hold(r), r["id"], parking.ruling_category(r, originals.get(r["id"], {})))
    for r in rows:
        key = r["id"]
        if r.get("cosmetic"):
            continue
        if not r.get("requires_repair") and key not in unresolved and report_keyword(r["decision"]) not in {"reject", "qualification"}:
            category = "B2" if key in bindings else parking.ruling_category(r, originals.get(key, {}))
            add(f"{key}: {r['edit']}", key, category, bindings.get(key, ""))
    for r in rows:
        if r["contested"] and (state.get("review_policy", 0) < 8 and not settling.enabled(state) or r["decision"] != "held"):
            add(f"Contested mathematics: {r['id']}", r["id"], "A")
    for slot, s in state["slots"].items():
        if reason := s.get("report_hold"):
            add(f"{slot}: {reason}", f"{directory.name}/{slot}/report-format", "E" if reason == "Oversized reader report line" else "unknown",
                "Rerun the reader for a complete report within the line limit")
        if s["role"] == "adversarial":
            verdict = (directory / slot / "report.md").read_text().splitlines()[5].strip()
            if report_keyword(verdict) != "PROOF CORRECT":
                missing = s.get("verdict_hold") and report_keyword(verdict) not in {"PROOF WRONG", "PROOF HAS A FIXABLE GAP"}
                detail = s.get("verdict_hold", verdict)
                if (state.get("review_policy", 0) >= 8 or settling.enabled(state)) and not missing:
                    detail = proof_evidence(slot, verdict, rows, directory.name)
                category = "A"
                if missing:
                    category = "unknown" if settling.enabled(state) or s.get("unavailable") else "E"
                add(f"{slot}: {detail}", f"{directory.name}/{slot}/proof-verdict", category,
                    "Obtain the missing independent proof verdict" if missing else "")
    for key, reason in reader_verdict_objections(directory, state):
        add(reason, key, "A")
    hashes = receipts
    for path, record, _ in history:
        frozen = {path / "inputs" / name: digest for name, digest in record["hashes"].items()}
        frozen.update({path / slot / "report.md": s["report_sha256"] for slot, s in record["slots"].items()})
        for filename, digest in frozen.items():
            if input_hash(filename, "review disposition") != digest:
                raise PipelineError(f"Review held: changed reviewed evidence: {filename}")
        paths = [path / name for name in ("round.json", "findings.json", "CONSOLIDATED.md", "ADJUDICATION.md")]
        paths.append(path / "adjudicate/result.json")
        if path != directory and (path / "disposition.json").exists() and (settling.enabled(state) or read_record(path / "disposition.json").get("owner_rulings")):
            paths.append(path / "disposition.json")
        for artifact in ("revise/result.json", "revise/outcome.json", "revise/retry-input.json", "revise-retry/result.json",
                         "scope-check/proposals.json", "scope-check/result.json",
                         "scope-check-retry/proposals.json", "scope-check-retry/result.json"):
            if (path / artifact).exists():
                paths.append(path / artifact)
        if digest := record.get("auto_verdict_sha256"):
            frozen[path / "auto-verdict.json"] = digest
            if input_hash(path / "auto-verdict.json", "repair verification") != digest:
                raise PipelineError("Automatic repair verification changed after submission")
        if record["version"] > 1:
            if "collateral-check" in record.get("review_workflow", {}).get("features", []):
                from review_collateral import verified_receipts
                paths.extend(verified_receipts(path, record))
            if record.get("repair_writers") and (path / "delta-additional/result.json").exists():
                paths.append(path / "delta-additional/result.json")
            paths.extend((path / "statements.json", path / "delta/result.json", path / "DELTA.md"))
        for stage in ("adjudicate", "scope-check", "scope-check-retry", "delta"):
            followup = path / f"{stage}-quote-followup/result.json"
            if followup.exists():
                paths.append(followup)
        frozen.update({p: input_hash(p, "review disposition") for p in paths})
        hashes.update({str(p.relative_to(root)): digest for p, digest in frozen.items()})
    if reason := axiom_blocker(directory, state):
        blockers.append(reason)
    status = "held" if blockers else "ready for owner"
    pointer = dict(review_policy=state.get("review_policy"), version=state["version"], manuscript=f"{directory.name}/inputs/manuscript.md",
                   manuscript_sha256=state["manuscript_sha256"], status=status, blockers=blockers,
                   qualifications=qualifications, hashes=hashes)
    if unresolved:
        pointer["unresolved_revision"] = unresolved
    raised = [r["id"] for _, _, rulings in history for r in rulings if r.get("origin") == "adjudicator"]
    if raised:
        pointer["adjudicator_findings"] = raised
    if typed:
        if not typed_shadow:
            parking.check_full_panel(directory, state)
        pointer["obligations"] = [types.get(i) or parking.obligation(b.partition(": ")[0], "unknown", b)
                                  for i, b in enumerate(blockers)]
        if missing := sorted(name for name, slot in state["slots"].items() if slot.get("unavailable")):
            pointer["unreadable_readers"] = missing
        from release_review import expected_slots
        pointer["checks_complete"] = (state.get("citation_manuscript") == state["manuscript_sha256"]
            and CITATIONS in state["hashes"] and set(state["slots"]) == set(expected_slots(state["hashes"]))
            and all(s["status"] == "complete" and not s.get("unavailable") for s in state["slots"].values()))
        if not pointer["checks_complete"]:
            pointer["status"] = "held"
            reason = "Release gates incomplete for this manuscript"
            pointer["blockers"].append(reason)
            pointer["obligations"].append(parking.obligation(directory.name, "unknown", reason))
        if state.get("evidence_generation"):
            parking.citation_receipt(directory, state)
            verifier = directory / "verify-citations/generation.json"
            pointer["hashes"][str(verifier.relative_to(root))] = input_hash(verifier, "citation generation")
            pointer["evidence_generation"] = state["evidence_generation"]
            pointer["hashes"]["base.json"] = state["evidence_generation"]
            for receipt in sorted(directory.glob("*/reply-*")):
                if receipt.suffix in {".json", ".raw"}:
                    pointer["hashes"][str(receipt.relative_to(root))] = input_hash(receipt, "evidence retry")
        previous = pointer["obligations"]
        if not readback and not settling.enabled(state):
            pointer = effective_disposition(root, directory, pointer)
        pointer["obligations"] = parking.reconcile(previous, pointer["blockers"])
    if settling.enabled(state):
        parent = settling.project_history(history[-2][0]) if len(history) > 1 else {}
        pointer = settling.project(directory, pointer, parent)
        if typed:
            pointer["obligations"] = parking.reconcile(pointer["obligations"], pointer["blockers"])
        note = directory / "CITATION-NOTE.md"
        accepted = pointer.get("accepted", [])
        content = settling.citation_note(read_record(directory / "inputs" / CITATIONS)["citations"],
                                         state.get("auto_review"), accepted).encode()
        if settling.accepting(state):
            manuscript = settling.source(directory)
            if settling.with_limitations(manuscript, accepted) != manuscript:
                pointer["blockers"].append(settling.DOCUMENT_LIMITATIONS)
                pointer["status"] = "held"
        if readback:
            if not note.exists() or note.read_bytes() != content:
                raise PipelineError("Citation note differs from the ledger")
        else:
            publish(root.parent, note, content)
        pointer["hashes"][str(note.relative_to(root))] = input_hash(note, "citation note")
    if state.get("auto_review"):
        from auto_release import ABSTRACT, evidence_files, failures, verdicts
        checks = {"abstract", "citation-attributions"}
        if owner.enabled(state):
            checks.update("evidence/" + q for q, row in snapshot["answers"].items()
                          if row.get("material") and row["status"] == "unresolved"
                          and q in {"source-reading", "source-edition", "reference", "human-review"})
        if any(row["role"] == "adversarial" and report_keyword(
                (directory / slot / "report.md").read_text().splitlines()[5]) == "PROOF WRONG"
               for slot, row in state["slots"].items()):
            checks.add("root-proof")
        rows = verdicts(directory, state, attempts, evidence_files(directory, state),
                        checks, "abstract-check", ABSTRACT +
                        " For root-proof, independently assess the root statement and proof against Lean. "
                        "Report MATH-ERROR if the root gap is confirmed." +
                        " For evidence/ items check every corresponding assertion against the records and "
                        "require its removal or qualification where unsupported."
                        " For citation-attributions check every unsupported primary-source claim is removed "
                        "or attributed through a checked secondary source.")
        for key, reason in failures(rows).items():
            pointer["blockers"].append(f"{key}: {reason}")
            pointer["status"] = "held"
        receipt = directory / "abstract-check/result.json"
        pointer["hashes"][str(receipt.relative_to(root))] = input_hash(receipt, "abstract check")
    if not settling.enabled(state) and state.get("repair_holds"):
        pointer = settling.carry_holds(pointer, state)
        if typed:
            pointer["obligations"] = parking.reconcile(pointer["obligations"], pointer["blockers"])
    layout_rows = [row for row in review_layout.open_layout(directory, state, run=reply_policy.run_for(attempts))
                   if row["id"] not in state.get("repair_holds", {})]
    if layout_rows:
        pointer["blockers"].extend(row["blocker"] for row in layout_rows)
        pointer["obligations"] = [*pointer.get("obligations", []), *layout_rows]
        pointer["status"] = "held"
    from layout_stage import gate
    pointer = gate(root, state, pointer, bind=True)
    if preview:
        return pointer
    save_disposition(root, directory, pointer)


def save_disposition(root, directory, pointer):
    write_json(directory / "disposition.json", pointer)
    write_json(root / "current.json", pointer)
    state = read_record(directory / "round.json")
    if pointer["version"] > 1 and pointer["status"] == "ready for owner":
        from run_pipeline import REQUIRED_EXPOSITION_FINDING, REQUIRED_EXPOSITION_ISSUE
        initial = read_record(root / "v1/round.json")
        if any(key.rsplit("/", 1)[-1].casefold().startswith(REQUIRED_EXPOSITION_FINDING.casefold())
               for key in initial.get("internal_gate", {}).get("open_findings", {})):
            from operational_issues import record
            record(root.parent, REQUIRED_EXPOSITION_ISSUE, "Required exposition resolved by release review.",
                   status="resolved")
    if settling.converging(state) or settling.accepting(state):
        reason = settling.not_converging(root, pointer["version"], pointer)
        publish(root.parent, root.parent / "ISSUES.md", settling.issues_md(root, pointer, reason).encode())
    approval = directory / "owner-approval.json"
    if pointer["status"] == "ready for owner" and not approval.exists():
        write_json(approval, dict(version=pointer["version"], manuscript_sha256=pointer["manuscript_sha256"],
                                  disposition_sha256=input_hash(directory / "disposition.json", "release approval"),
                                  owner_approved=False, public_urls=[], output_license=None))
    show_disposition(root, pointer)


def show_disposition(root, record):
    print(f"Release review {record['status']}: {root / record['manuscript']}\n"
          f"SHA-256: {record['manuscript_sha256']}")
    if settling.stalled(record, read_record(root / f"v{record['version']-1}/disposition.json"), root=root):
        print("Convergence stopped. Qualify named items, repair with --resume-after-repair, or stop.")
    if parking.would_park(record):
        print("Parked on this manuscript. Resume with --retry-evidence.")
        for row in record["obligations"]:
            print(f"  {row['id']} ({row['category']}): {row['action']}")
    for key in record.get("adjudicator_findings", []):
        print(f"  Adjudicator finding: {key}")
    for qualification in record.get("qualifications", []):
        print(f"  Qualification: {qualification}")
    for blocker in record["blockers"]:
        print(f"  {blocker}")


def checked_disposition(root):
    if root.name == "release-review" and (root / "active-evidence.json").exists():
        root = parking.evidence_root(root, read_record(root.parent / "plan.json"))
    pointer = root / "current.json"
    if not pointer.exists():
        return None
    record = json.loads(pointer.read_bytes())
    version = record.get("version")
    if type(version) is not int or version < 1:
        raise PipelineError("Review held: invalid version pointer")
    directory = root / f"v{version}"
    if (record != read_record(directory / "disposition.json") or (root / f"v{version + 1}").exists()
            or record["manuscript"] != f"v{version}/inputs/manuscript.md"
            or record["manuscript_sha256"] != read_record(directory / "round.json").get("manuscript_sha256")):
        raise PipelineError("Review held: current pointer differs from the reviewed version")
    for name, digest in record["hashes"].items():
        path = root / name
        if not path.resolve().is_relative_to(root) or not path.is_file() or input_hash(path, "review") != digest:
            if "/inputs/" in name:
                raise PipelineError(f"Review held. Changed frozen input: {name.split('/inputs/')[1]} ({name})")
            raise PipelineError(f"Review held: changed or missing reviewed evidence: {name}")
    if record["hashes"].get(record["manuscript"]) != record["manuscript_sha256"]:
        raise PipelineError("Review held: current manuscript digest differs from reviewed bytes")
    frozen = read_record(directory / "round.json")
    if settling.enabled(frozen):
        settling.validate_chain(root, read_record(root.parent / "plan.json"))
    if parking.enabled(frozen):
        if record.get("evidence_generation") != frozen.get("evidence_generation"):
            raise PipelineError("Disposition belongs to a different evidence generation")
        if record.get("evidence_generation"):
            parking.citation_receipt(directory, frozen)
            # Owner rulings may extend a held decision. The original full-panel
            # decision and every input it pinned must still belong to this version.
            certified = read_record(root / "checked.json")
            if certified and certified["version"] == version:
                # A layout can complete after the panel certifies a generation.
                from layout_stage import gate
                expected = gate(root, frozen, certified, bind=record.get("layout", {}).get("status") == "passed")
                if (record["hashes"] | expected["hashes"] != record["hashes"]
                        or (not record.get("owner_rulings") and expected != record)):
                    raise PipelineError("Disposition differs from the certified full-panel decision")
        if record["status"] == "ready for owner" and record.get("checks_complete") is not True:
            raise PipelineError("Release requires a completed full review")
    checked = effective_disposition(root, directory, record)
    from layout_stage import gate
    checked = gate(root, frozen, checked)
    if "obligations" in checked:
        checked["obligations"] = parking.reconcile(checked["obligations"], checked["blockers"])
    from citation_upgrade import active
    return active(directory, checked)


def parse_ruling_form(text):
    try:
        return json.loads(text)
    except ValueError:
        try:
            import yaml
        except ImportError as error:
            raise PipelineError("Install PyYAML for YAML owner rulings, or supply JSON") from error
        try:
            return yaml.safe_load(text)
        except yaml.YAMLError as error:
            raise PipelineError(f"Invalid owner ruling YAML: {error}") from error


def reviewed_gate_holds(root, record):
    """Rebuild mandatory checks offline, then apply only documented editorial referrals."""
    history = []
    for number in range(1, record["version"] + 1):
        directory = root / f"v{number}"
        state = read_record(directory / "round.json")
        if f"v{number}/adjudicate/result.json" not in record["hashes"]:
            return [f"Missing reviewed adjudication for v{number}"]
        history.append((directory, state, adjudicate(directory, state, None)))
    directory, state, rows = history[-1]
    blockers, qualifiers = check_delta(history, None) if len(history) > 1 else ([], [])
    rebuilt = disposition(root, history, blockers, qualifiers, None, preview=True, readback=True)
    holds = list(rebuilt["blockers"])
    if settling.accepting(state) and record.get("accepted") != rebuilt["accepted"]:
        holds.append("Accepted limitations differ from the reviewed findings")
    if any(record["hashes"].get(k) != v for k, v in rebuilt["hashes"].items()):
        holds.append("Release decision lacks matching hashes for all mandatory evidence")
    referrals = set()
    for path, _, group in (history if settling.enabled(state) else history[-1:]):
        protected = protected_findings(group, read_record(path / "findings.json"))
        referrals.update(r["id"] for r in group if r["id"] not in protected
                         and (settling.enabled(state) or r["decision"] == "owner-decision"))
    referrals.update(r["id"] for r in rebuilt.get("obligations", []) if r["category"] == "layout")
    referrals.update(concordance_failures(directory, include_current=False))
    confirmed = list(rebuilt["qualifications"])
    forms = {}
    for decision in record.get("owner_rulings", []):
        key = decision["id"]
        digest = decision.get("owner_form_sha256", "")
        if key not in referrals or not re.fullmatch("[0-9a-f]{64}", digest):
            holds.append(f"{key}: Missing documented editorial referral")
            continue
        form = root.parent / "decisions" / digest
        if form.resolve() != form or input_hash(form, "owner ruling") != digest:
            holds.append(f"{key}: Changed bound owner form")
            continue
        payload = parse_ruling_form(form.read_text())
        binding = payload["binding"]
        fields = ("id", "reason", "decision", "quote")
        matched = [b for b in holds if b.startswith(key + ": ")]
        if (not matched or binding.get("run") != root.parent.name or binding.get("manuscript") != state["manuscript_sha256"]
                or binding.get("findings", {}).get(key) != matched or payload.get("owner") != decision["owner"]
                or not any(all(row.get(k) == decision.get(k) for k in fields) for row in payload["entries"])):
            holds.append(f"{key}: Owner decision differs from its bound referral")
            continue
        if decision["decision"] in {"accept-as-qualification", "reject"}:
            for blocker in matched:
                holds.remove(blocker)
        if decision["decision"] == "accept-as-qualification":
            forms.setdefault(digest, []).append({k: decision[k] for k in ("id", "reason", "quote")})
    for proposals in forms.values():
        held, accepted, receipts = check_qualifications(directory, state, None, proposals)
        holds.extend(held)
        confirmed.extend(accepted)
        if any(record["hashes"].get(k) != v for k, v in receipts.items()):
            holds.append("Missing reviewed qualification evidence")
    if sorted(confirmed) != sorted(record["qualifications"]):
        holds.append("Disclosed qualifications differ from the independent confirmations")
    return holds


def effective_disposition(root, directory, record):
    version = record["version"]
    for key in sorted(waived_added_checks(record.get("owner_rulings", []))):
        reason = f"{key}: Prior owner waiver requires verified repair"
        if reason not in record["blockers"]:
            record = dict(record, status="held", blockers=[*record["blockers"], reason],
                          qualifications=[q for q in record.get("qualifications", []) if not q.startswith(key + ": ")])
    state = read_record(directory / "round.json")
    if ("citation-inventory" in state.get("review_workflow", {}).get("features", [])
            or settling.enabled(state) and "citation_editions_sha256" in state):
        from citation_inventory import verify_objects
        verify_objects(directory, state, read_record(directory / "inputs" / CITATIONS))
    existing_verdicts = set(record["blockers"])
    adverse = [(key, reason) for key, reason in reader_verdict_objections(directory, state)
               if reason not in existing_verdicts]
    if adverse:
        record = dict(record, status="held", blockers=record["blockers"] + [reason for _, reason in adverse])
        if "obligations" in record:
            record["obligations"] = record["obligations"] + [parking.obligation(key, "A", reason)
                                                             for key, reason in adverse]
    if settling.accepting(state) and "issues" in record:
        from review_triage import route
        record = route(directory, record)
        manuscript = settling.source(directory)
        document = settling.DOCUMENT_LIMITATIONS
        needs_note = settling.with_limitations(manuscript, record.get("accepted", ())) != manuscript
        if needs_note and document not in record["blockers"]:
            record = dict(record, blockers=[*record["blockers"], document], status="held")
        elif not needs_note and document in record["blockers"]:
            blockers = [reason for reason in record["blockers"] if reason != document]
            record = dict(record, blockers=blockers, status="held" if blockers or record.get("owner_items") else "ready for owner")
    waived_side = {r["id"] for r in record.get("owner_rulings", [])
                   if "/concordance/" in r["id"] and r["decision"] == "reject"}
    existing = {blocker.partition(": ")[0] for blocker in record["blockers"]}
    routed = {row["id"] for row in record.get("operational", ())}
    added = [f"{key}: {reason}" for key, reason in concordance_blockers(directory).items()
             if key not in existing and key not in waived_side and key not in routed]
    if added:
        record = dict(record, status="held", blockers=[*record["blockers"], *added])
    if settling.enabled(state) and "issues" in record:
        if record["status"] == "ready for owner" and (holds := reviewed_gate_holds(root, record)):
            return dict(record, status="held", blockers=holds)
        return record
    if version > 1 and state.get("revision_outcome_sha256"):
        saved = read_record(root / f"v{version - 1}/revise/outcome.json")
        delta = f"v{version}/delta/result.json"
        findings = saved_delta_findings(directory) if delta in record["hashes"] else []
        waived = {r["id"] for r in record.get("owner_rulings", [])}
        holds = outstanding_revision_holds(saved, root / f"v{version - 1}/inputs/manuscript.md", findings, waived)
        if holds:
            blockers = list(record["blockers"])
            blockers.extend(f"{key}: {reason}" for key, reason in holds.items()
                            if not any(b.startswith(key + ": ") for b in blockers))
            record = dict(record, status="held", blockers=blockers,
                          unresolved_revision=record.get("unresolved_revision", {}) | holds)
    # A historical delta could confirm only the accepted portion of a mathematical
    # objection. Apply the same whole-finding guard on status and export.
    delta_file = f"v{version}/delta/result.json"
    verdicts = {row["id"]: row for row in saved_delta_findings(directory)} if delta_file in record["hashes"] else {}
    manuscript = (root / record["manuscript"]).read_bytes().decode()
    blockers = list(record["blockers"])
    passages = {}
    for n in range(1, version + 1):
        path = root / f"v{n}"
        if f"v{n}/adjudicate/result.json" not in record["hashes"]:
            continue
        rows = settling.rules(path)
        prior_state = read_record(path / "round.json")
        checks = repair_checks(rows, read_record(path / "findings.json"), prior_state.get("review_policy", 0))
        unchanged = record["manuscript_sha256"] == prior_state["manuscript_sha256"]
        for r in rows:
            key = r["id"]
            if key in checks and not any(b.startswith(key + ": ") for b in blockers):
                if n == version or not confirms_repair(verdicts.get(key, {}), manuscript, unchanged, r, path, passages, policy=state.get("review_policy", 0)):
                    blockers.append(repair_hold(r))
    if blockers != record["blockers"]:
        record = dict(record, status="held", blockers=blockers)
    # Older ready decisions predate these checks. Reassess the frozen version even
    # when the caller is only resuming, displaying status, or exporting it.
    if record["status"] == "ready for owner":
        reasons = [axiom_blocker(directory, state)]
        if state.get("review_policy", 0) >= 7:
            for key, severity in state.get("internal_gate", {}).get("open_findings", {}).items():
                original = "v1/internal/" + key
                first = root / "v1"
                rows = settling.rules(first)
                ruling = next((r for r in rows if r["id"] == original), None)
                if version == 1 or not ruling or not confirms_repair(verdicts.get(original, {}), manuscript,
                        False, ruling, first, passages):
                    reasons.append(f"{original}: {severity} requires verified repair")
            reasons.extend(f"{key}: {message}" for key, message in citation_blockers(directory, all_rows=True).items()
                           if key not in waived_side)
            if "Credits pending owner review." in manuscript:
                reasons.append("Owner decision pending: credits")
            if owner.enabled(state):
                snapshot = owner.load(root.parent, state["owner_decisions"])
                reasons.extend(owner.material_holds(snapshot))
                if credits_pending(snapshot):
                    reasons.append("Owner decision pending: credits")
                owner.enforce(snapshot, manuscript.encode(), directory / "inputs", state["credits_heading"])
            for name, slot in state["slots"].items():
                body = (directory / name / "report.md").read_text().split("\n", 5)[-1]
                if slot["role"] == "adversarial":
                    verdict = report_keyword(next(iter(body.splitlines()), ""))
                    if verdict != "PROOF CORRECT":
                        if (state.get("review_policy", 0) >= 8 or settling.enabled(state)) and verdict:
                            rows = settling.rules(directory)
                            verdict = proof_evidence(name, verdict, rows, directory.name)
                        reasons.append(f"{name}: {verdict or 'Missing proof verdict'}")
                if state.get("findings_format") == 2:
                    reasons.append(reader_hold(body, slot["role"], manuscript,
                                               item_issue=(lambda _: None) if state.get("auto_review") else None))
            if parking.enabled(state):
                reasons.extend(reviewed_gate_holds(root, record))
        if record.get("review_policy") != state.get("review_policy") or state.get("review_policy") not in (6, 7, REVIEW_POLICY):
            reasons.append("Review the manuscript with --revision FILE to check citation evidence and waivers")
        if version > 1:
            baseline = (root / "v1/inputs/manuscript.md").read_bytes().decode()
            candidate = (root / record["manuscript"]).read_bytes().decode()
            reasons.append(statement_blocker(compare_statements(baseline, candidate, directory.name)))
            edits = manuscript_edits(directory, candidate)
            if edits:
                packet = read_record(directory / "statements.json")
                receipt = read_record(directory / "delta/result.json")
                inputs = receipt.get("packet", {}).get("inputs", {})
                if (inputs.get("statements.json") != record["hashes"].get(f"v{version}/statements.json")
                        or inputs.get("manuscript.md") != record["manuscript_sha256"]):
                    reasons.append("Delta reviewer has not reviewed the current list of edits")
                reasons.extend(edit_blockers(edits, packet, receipt.get("result", {})))
        if blockers := [reason for reason in reasons if reason]:
            return dict(record, status="held", blockers=blockers)
    return record


def ruling_binding(root, current, entries):
    if not current or current["status"] != "held":
        raise PipelineError("Owner rulings require a completed held run")
    observations = {}
    for row in entries:
        key = row["id"]
        blockers = [b for b in current["blockers"] if b.startswith(key + ": ")]
        if not blockers:
            raise PipelineError(f"Unknown held finding: {key}")
        observations[key] = blockers
    return dict(run=root.parent.name, manuscript=current["manuscript_sha256"],
                disposition=input_hash(root / f"v{current['version']}/disposition.json", "owner ruling"),
                findings=observations)


def apply_owner_rulings(root, path, attempts):
    current = checked_disposition(root)
    if not current or current["status"] != "held":
        raise PipelineError("Owner rulings require a completed held review")
    directory = root / f"v{current['version']}"
    state = read_record(directory / "round.json")
    if owner.enabled(state):
        source = (directory / "inputs/manuscript.md").read_bytes()
        snapshot = owner.load(root.parent, state["owner_decisions"])
        owner.enforce(snapshot, source, directory / "inputs", state.get("credits_heading", DEFAULT_CREDITS_HEADING))
    text = path.read_text(encoding="utf-8")
    payload = parse_ruling_form(text)
    entries = payload.get("entries") if isinstance(payload, dict) else payload
    signer = payload.get("owner") if isinstance(payload, dict) else None
    if not isinstance(entries, list) or not entries or not isinstance(signer, str) or not signer.strip():
        raise PipelineError("Expected owner ruling entries and a nonempty owner name")
    binding = payload.get("binding")
    rulings = {}
    protected = set()
    proposals = []
    for version in range(1, current["version"] + 1):
        rows = settling.rules(root / f"v{version}")
        protected.update(protected_findings(rows, read_record(root / f"v{version}/findings.json")))
        rulings.update((r["id"], r) for r in rows)
    blockers = list(current["blockers"])
    decisions = list(current.get("owner_rulings", []))
    seen = {r["id"] for r in decisions}
    if settling.enabled(state):
        for n in range(1, current["version"] + 1):
            seen.update(r["id"] for r in read_record(root / f"v{n}/round.json").get("candidate_rulings", []))
    for version in range(1, current["version"]):
        previous = root / f"v{version}/disposition.json"
        if previous.exists():
            seen.update(r["id"] for r in read_record(previous).get("owner_rulings", []))
    qualifications = list(current.get("qualifications", []))
    citations = citation_blockers(root / f"v{current['version']}")
    layout_ids = {r["id"] for r in review_layout.open_layout(directory, state)}
    side_ids = concordance_failures(directory)
    for row in entries:
        require_text(row, ["id", "decision", "reason"])
        key, decision = row["id"], row["decision"]
        if key in state.get("repair_holds", {}) and decision != "require-fix":
            raise PipelineError(f"Independent repair verification required for {key}")
        ruling = rulings.get(key)
        held = [b for b in blockers if b.startswith(key + ": ")]
        if (any(r["id"] == key and r["category"] in {"B2", "E"} for r in current.get("obligations", []))
                or (key in citations and key not in side_ids and decision != "require-fix")):
            raise PipelineError(f"Evidence repair requires an independent retry: {key}")
        if key in seen or (not ruling and key not in citations and key not in layout_ids) or not held:
            raise PipelineError(f"Duplicate or unknown held finding: {key}")
        if key in side_ids:
            if decision not in {"reject", "require-fix"}:
                raise PipelineError(f"Concordance requires an explicit reject or require-fix ruling: {key}")
        elif key in citations:
            if decision != "require-fix":
                raise PipelineError(f"Evidence failure requires repair: {key}")
        elif key in layout_ids and decision not in {"reject", "require-fix"}:
            raise PipelineError(f"Layout requires an explicit reject or require-fix ruling: {key}")
        elif decision not in {"accept-as-qualification", "reject", "require-fix"}:
            raise PipelineError(f"Unknown owner decision: {decision}")
        if key not in citations and key not in layout_ids and decision != "require-fix":
            issue = next((item for item in current.get("issues", {}).values() if key in item["ids"]), {})
            if (protected.intersection(issue.get("ids", [key])) or issue.get("mathematical_ids")
                    or ruling["contested"] or report_keyword(ruling["classification"]) == "mathematical-error"):
                raise PipelineError(f"Mathematical finding cannot be waived: {key}")
            if (not settling.enabled(state) and report_keyword(ruling["decision"]) != "owner-decision"
                    and (state.get("review_policy", 0) >= 7 or key not in current.get("unresolved_revision", {}))):
                raise PipelineError(f"Only a finding referred for owner decision can be waived: {key}")
        blockers = [b for b in blockers if b not in held]
        if decision == "require-fix":
            blockers.append(f"{key}: Owner requires repair: {row['reason']}")
        if decision == "accept-as-qualification":
            require_text(row, ["quote"])
            proposals.append(dict(id=key, reason=row["reason"], quote=row["quote"]))
        seen.add(key)
        passage = {}
        if settling.enabled(state) and ruling:
            origin = root / key.split("/", 1)[0]
            located = settling.anchor(settling.source(origin).splitlines(), ruling)
            if located and located in settling.source(directory).splitlines():
                passage = {"passage_sha256": settling.digest(located)}
        decisions.append(dict(id=key, **passage, decision=decision, reason=row["reason"], owner=signer,
                              owner_form_sha256=hashlib.sha256(text.encode()).hexdigest(),
                              **({"quote": row["quote"]} if decision == "accept-as-qualification" else {}),
                              date=date.today().isoformat()))
    if binding != ruling_binding(root, current, entries):
        raise PipelineError("Missing or stale ruling binding. Generate the form from this held run.")
    prior = (directory / "disposition.json").read_bytes()
    prior_digest = hashlib.sha256(prior).hexdigest()
    if prior_digest != binding["disposition"]:
        raise PipelineError("Disposition changed while applying the owner ruling")
    archive = directory / f"disposition.pre-owner-{prior_digest}.json"
    publish(root.parent, root.parent / "decisions" / hashlib.sha256(text.encode()).hexdigest(),
            text.encode(), immutable=True)
    held, confirmed, receipts = check_qualifications(directory, state, attempts, proposals)
    blockers.extend(held)
    qualifications.extend(confirmed)
    updated = dict(current, hashes=current["hashes"] | receipts, status="held" if blockers else "ready for owner", blockers=blockers,
                   qualifications=qualifications, owner_rulings=decisions)
    if settling.enabled(state):
        bound = {r["id"]: r for r in decisions}
        for issue in updated["issues"].values():
            choice = next((bound[i] for i in issue["ids"] if i in bound), None)
            if choice and choice["decision"] != "require-fix":
                settling.close_issue(issue, "ruled " + choice["id"], state["version"])
    if "unresolved_revision" in updated:
        still_held = {blocker.partition(": ")[0] for blocker in blockers}
        updated["unresolved_revision"] = {k: v for k, v in current["unresolved_revision"].items() if k in still_held}
    if "obligations" in updated:
        updated["obligations"] = parking.reconcile(updated["obligations"], blockers)
    updated["hashes"][archive.relative_to(root).as_posix()] = prior_digest
    updated = effective_disposition(root, directory, updated)
    publish(root, archive, prior, immutable=True)
    save_disposition(root, directory, updated)


def review_attempts(pipeline, retry_editorial=False):
    attempts = getattr(pipeline, "review_ledger", None)
    if attempts is None:
        pipeline.refresh_budgets()
        if pipeline.budget_updates and pipeline.plan != read_record(pipeline.run_dir / "plan.json"):
            write_json(pipeline.run_dir / "plan.json", pipeline.plan)
        attempts = Attempts(pipeline.run_dir, pipeline.plan["cone_nodes"], pipeline.plan["call_cap"],
                            family_budget=getattr(pipeline, "family_budget", None))
        attempts.start_window(pipeline.plan["time_cap"])
        pipeline.review_ledger = attempts
    if isinstance(attempts, Attempts):
        from review_history import redraft_boundary
        attempts.record_after = redraft_boundary(attempts.path.parent).get("attempts", 0)
    attempts.cost_question = getattr(pipeline, "cost_question", None)
    attempts.retry_editorial = retry_editorial
    attempts.retry_validation = getattr(pipeline, "auto_review", False)
    attempts.continue_editorial = getattr(pipeline, "continue_editorial", False)
    attempts.retry_review_readers = settling.enabled(getattr(pipeline, "plan", {}))
    return attempts


def review(pipeline, revision=None, manuscript=None, focus=None, credits_heading=None, owner_ruling=None,
           *, source_pdf=None, generate_credits=False, authorship=None, import_reply=None, attempt=None, attest=None, retry_citations=False,
           retry_editorial=False, retry_evidence=False, amend=None, upgrade_policy=None, preflight=False,
           final_read=False, resume_after_repair=False, candidate_ruling=None, repair_locators=None, revision_concordance=None,
           concordance_not_located=(), publication_choices=None):
    root = pipeline.run_dir / "release-review"
    with pipeline.run_lock():
        packets = pipeline.run_dir / "private-packets"
        if packets.is_symlink():
            raise PipelineError("Linked private packet directory")
        if packets.exists():
            shutil.rmtree(packets)
        root = parking.evidence_root(root, pipeline.plan)
        versions = sorted((p for p in root.glob("v*") if p.name[1:].isdigit()), key=lambda p: int(p.name[1:]))
        latest = versions[-1] if versions else None
        frozen = read_record(latest / "round.json") if latest else pipeline.plan
        layout_limits = round_limits(pipeline.config.layout_limits, frozen if latest else None, plan=pipeline.plan)
        if latest:
            settling.validate_chain(root, pipeline.plan)
        if upgrade_policy:
            if not latest or settling.enabled(frozen) or not (latest / "disposition.json").is_file():
                raise PipelineError("Policy upgrade requires a completed earlier-policy version")
            if any((retry_evidence, owner_ruling, import_reply, manuscript, final_read, retry_citations)):
                raise PipelineError("Upgrade applies only to the next version")
            checked_disposition(root)
            transition = dict(previous=frozen.get("review_policy"), policy=7, version=frozen["version"]+1,
                              parent_sha256=frozen["manuscript_sha256"])
            publish(pipeline.run_dir, root / f"policy-upgrade-v{transition['version']}.json",
                    json.dumps(transition, sort_keys=True).encode(), immutable=True)
            print(f"Recorded policy 7 for v{transition['version']}.")
            if not revision:
                return
        if latest and not settling.enabled(frozen):
            transition = read_record(root / f"policy-upgrade-v{frozen['version']+1}.json")
            if transition:
                if transition != dict(previous=frozen.get("review_policy"), policy=7, version=frozen["version"]+1,
                                      parent_sha256=frozen["manuscript_sha256"]):
                    raise PipelineError("Policy upgrade differs from the frozen parent")
                upgrade_policy = 7
        answers = {}
        candidate_bytes = None
        if candidate_ruling or repair_locators:
            if not (latest and revision and (settling.enabled(frozen) or upgrade_policy)):
                raise PipelineError("Candidate answers require --revision under policy 7")
            current = checked_disposition(root)
            if not current:
                raise PipelineError("Candidate answers require a completed parent")
            pipeline.check_blind_path("candidate", revision)
            candidate_bytes = revision.read_bytes()
            if candidate_ruling:
                pipeline.check_blind_path("candidate ruling", candidate_ruling)
                form_bytes = candidate_ruling.read_bytes()
                form_hash = candidate_review.file_digest(form_bytes)
                entries = candidate_review.owner_entries(latest, candidate_bytes, parse_ruling_form(form_bytes.decode()),
                                                         form_hash, current)
                answers["candidate_rulings"] = entries
            if repair_locators:
                pipeline.check_blind_path("repair locators", repair_locators)
                try:
                    answers["repair_locators"] = json.loads(repair_locators.read_bytes())
                except ValueError as error:
                    raise PipelineError("Invalid repair locator JSON") from error
        if final_read:
            current_final = checked_disposition(root)
            if (not latest or not settling.enabled(frozen) or not current_final or current_final["status"] != "ready for owner"
                    or any(read_record(p / "round.json").get("final_read") for p in versions)):
                raise PipelineError("Final full read requires a ready candidate and is available once")
            revision = latest / "inputs/manuscript.md"
        checks = "No settling checks ran for this workflow or input."
        if not latest and manuscript:
            pipeline.check_blind_path("release review", manuscript)
        if settling.enabled(frozen) or upgrade_policy:
            if latest and preflight:
                if revision:
                    pipeline.check_blind_path("release review", revision)
                candidate = (candidate_bytes or revision.read_bytes()).decode() if revision else settling.source(latest)
                target = latest
                if not (latest / "disposition.json").exists() and frozen["version"] > 1:
                    target = versions[-2]
                    if candidate == settling.source(latest):
                        answers = {key: frozen[key] for key in ("candidate_rulings", "repair_locators") if key in frozen}
                settling.preflight(target, candidate, **answers, layout_limits=layout_limits,
                                   resume=resume_after_repair or frozen.get("resume_after_repair", False))
                print("Candidate SHA-256:", hashlib.sha256(candidate.encode()).hexdigest())
                checks = "Checked convergence, passage touches, citation disclosures and layout growth."
                if answers:
                    checks += " Candidate answers checked. Zero repair completeness gaps."
            elif not latest and manuscript and not preflight:
                raw = manuscript.read_bytes()
                settling.check_disclosures(raw.decode(), layout_limits)
                from manuscript_layout import check as check_layout
                for failure in check_layout(raw.decode(), layout_limits, include_release=False):
                    print(failure.blocker)
                checks = "Checked first manuscript for freehand citation disclosures and layout."
        if preflight:
            if latest and not (settling.enabled(frozen) or upgrade_policy):
                if revision:
                    pipeline.check_blind_path("release review", revision)
                candidate = revision.read_text() if revision else settling.source(latest)
                waived = review_layout.waivers(latest, include_current=True)
                if blockers := review_layout.release_blockers(candidate, layout_limits, waived):
                    raise PipelineError("Layout checks failed:\n" + "\n".join(blockers))
            elif not latest:
                candidate_path = manuscript or pipeline.config.folder("credits") / "assembled.md"
                if candidate_path.is_file():
                    pipeline.check_blind_path("preflight", candidate_path)
                    raw = candidate_path.read_bytes()
                    candidate = raw.decode()
                    from front_matter import citation_text, require
                    fields = pipeline.plan.get("front_matter")
                    structural = []
                    try:
                        require(fields, candidate)
                    except PipelineError as error:
                        structural.append(str(error))
                    layout_text = citation_text(candidate, fields)
                    layout_errors = review_layout.candidate_errors(layout_text, layout_limits,
                         legacy_concordance=not pipeline.uses_side_concordance())
                    review_layout.report_preflight(("Review state", structural), ("Layout checks failed", layout_errors),
                        citation_lines=settling.disclosure_lines(layout_text, (), layout_limits))
                    print("Candidate SHA-256:", hashlib.sha256(raw).hexdigest())
                    checks = "Checked the fresh draft for layout and checking disclosures."
            print(checks)
            return
        if retry_evidence:
            if not parking.enabled(pipeline.plan):
                raise PipelineError("--retry-evidence requires the evidence-retry workflow")
            if any((revision, manuscript, focus, credits_heading, owner_ruling, source_pdf, amend, import_reply,
                    attempt, attest, retry_citations, generate_credits, authorship)):
                raise PipelineError("--retry-evidence targets only the existing frozen manuscript")
            current = checked_disposition(root)
            if current:
                check_release_models(pipeline.config, read_record(root / "v1/round.json"))
            parking.retry(pipeline, root, current, review_attempts(pipeline, retry_editorial))
            return
        pipeline.check_write_path(root)
        root.mkdir(exist_ok=True)
        amendment = None
        if amend:
            if not owner.enabled(pipeline.plan) or owner_ruling or import_reply or retry_citations or retry_editorial:
                raise PipelineError("An amendment requires an owner-decisions freeze")
            if (root / "v1/round.json").exists():
                if not revision:
                    raise PipelineError("Submit --revision with the amendment")
            else:
                raw = amend.read_bytes()
                prior = owner.load(pipeline.run_dir, pipeline.plan["owner_decisions"])
                amendment = (raw, owner.prepare(raw, pipeline.plan["root"], prior))
        if generate_credits:
            if manuscript is None:
                raise PipelineError("--generate-credits requires --manuscript")
            if owner.enabled(pipeline.plan):
                snapshot = amendment[1] if amendment else owner.load(pipeline.run_dir, pipeline.plan["owner_decisions"])
                owner.credits(snapshot, authorship)
                # The opt-in credit renderer can also produce a pending notice.
                authorship = owner.wording(snapshot, "credits", "credits") or ""
            elif not authorship or not authorship.strip() or authorship.splitlines() != [authorship]:
                raise PipelineError("--generate-credits requires a nonempty, single-line --authorship supplied by the owner")
        elif authorship is not None:
            raise PipelineError("--authorship requires --generate-credits")
        directory = root / "v1"
        first = read_record(directory / "round.json") if directory.exists() else None
        paper = None
        if source_pdf:
            if import_reply or owner_ruling or (first is not None and not revision):
                raise PipelineError("Supply --source-pdf on the first review or with --revision FILE")
            pipeline.check_blind_path("release review", source_pdf)
            paper = SourcePaper.load(source_pdf)
        if first is not None and "citation_model_sha256" in first:
            check_release_models(pipeline.config, first)
        if import_reply is not None or attempt is not None or attest is not None:
            if not (import_reply and attempt and attest and attest.strip()):
                raise PipelineError("Reply import requires --import-reply LOG --attempt ID --attest TEXT")
            log = import_reply.resolve()
            directory = log.parent.parent
            if (log.parent.name not in {"adjudicate", "verify-citations"} or directory.parent != root
                    or not re.fullmatch(r"v[1-9][0-9]*", directory.name)):
                raise PipelineError("Import requires an adjudication or citation log from the named run")
            state = read_record(directory / "round.json")
            if directory.name != f"v{state.get('version')}" or not log.is_file():
                raise PipelineError("Missing import log or invalid round version")
            if log.parent.name == "verify-citations":
                if "citation_model_sha256" not in state:
                    raise PipelineError("Citation import requires frozen citation model settings")
                check_release_models(pipeline.config, state)
                provenance = verify_citations(directory, state, review_attempts(pipeline), pipeline.config,
                                              import_request=(log, attempt, attest))
                print(import_notice(provenance))
                return
            adjudicate(directory, state, review_attempts(pipeline), import_request=(log, attempt, attest))
            print(import_notice(read_record(log.parent / "result.json")["provenance"]))
            return
        if owner_ruling:
            if focus or credits_heading is not None:
                raise PipelineError("--owner-ruling targets the existing frozen version")
            pipeline.check_blind_path("owner ruling", owner_ruling)
            apply_owner_rulings(root, owner_ruling, review_attempts(pipeline, retry_editorial))
            return
        if manuscript and first is not None:
            raise PipelineError("Run already has a v1. Use --revision FILE.")
        if credits_heading is not None:
            if not manuscript and not revision:
                raise PipelineError("--credits-heading requires --manuscript or --revision")
            if not credits_heading.strip() or "\n" in credits_heading or "\r" in credits_heading:
                raise PipelineError("--credits-heading requires a nonempty single-line heading")
        focus_bytes = None
        if focus:
            pipeline.check_blind_path("release review", focus)
            focus_bytes = focus.read_bytes()
            if not focus_bytes.decode("utf-8").strip():
                raise PipelineError("Empty review focus")
        supplied = side = None
        side_changed = False
        if revision:
            pipeline.check_blind_path("release review", revision)
            supplied = candidate_bytes if candidate_bytes is not None else revision.read_bytes()
            side = (supplied_concordance(pipeline, revision, frozen) if revision_concordance is None
                    else revision_concordance)
            side_changed = side is not None and hashlib.sha256(side).hexdigest() != frozen.get("hashes", {}).get(CONCORDANCE)
            if not supplied.decode("utf-8").strip():
                raise PipelineError("Empty revision")
        inherited_heading = DEFAULT_CREDITS_HEADING
        if directory.exists() and (revision or focus):
            latest = max((p for p in root.glob("v*") if p.name[1:].isdigit()), key=lambda p: int(p.name[1:]))
            latest_state = read_record(latest / "round.json")
            if amend:
                raw = amend.read_bytes()
                prior = owner.load(pipeline.run_dir, latest_state["owner_decisions"])
                amendment = (raw, owner.prepare(raw, pipeline.plan["root"], prior))
            if paper and PDF in latest_state["hashes"]:
                if (hashlib.sha256(paper.data).hexdigest() != latest_state["hashes"][PDF]
                        or paper.url != (latest / "inputs" / URL).read_text()):
                    if not amendment or amendment[1]["answers"].get("source-edition") == prior["answers"].get("source-edition"):
                        raise PipelineError("Run already has a different pinned source paper")
                else:
                    paper = None
            inherited_heading = latest_state.get("credits_heading", DEFAULT_CREDITS_HEADING)
            if supplied is not None and owner.enabled(latest_state) and paper is None:
                snapshot = amendment[1] if amendment else owner.load(pipeline.run_dir, latest_state["owner_decisions"])
                owner.enforce(snapshot, supplied, latest / "inputs", credits_heading or inherited_heading)
            new_version = revision and (amendment or paper or upgrade_policy or final_read or publication_choices
                                        or side_changed or supplied != (latest / "inputs/manuscript.md").read_bytes())
            if credits_heading is not None and credits_heading != inherited_heading and not new_version:
                raise PipelineError("Round already frozen. Supply a new --revision FILE to change --credits-heading.")
            if focus and not new_version:
                frozen = latest / "inputs/focus.md"
                if not frozen.is_file() or frozen.read_bytes() != focus_bytes:
                    raise PipelineError("Round already frozen. Supply a new --revision FILE to change --focus.")
        if supplied is not None:
            manuscript_credits(supplied, credits_heading or inherited_heading)
        if first is None:
            first = freeze(pipeline, directory, manuscript, focus_bytes if not revision else None,
                           credits_heading if manuscript and credits_heading else DEFAULT_CREDITS_HEADING,
                           authorship=authorship, paper=paper if not revision else None, amendment=amendment)
            amendment = None
            if not revision:
                paper = None
        attempts = review_attempts(pipeline, retry_editorial)
        current = checked_disposition(root)
        if retry_citations and current and latest and not any((revision, final_read, amendment, paper, answers)):
            from review_citations import unreadable_citation_rows
            ledger = read_record(latest / "inputs" / CITATIONS)
            if current["version"] == frozen["version"] and unreadable_citation_rows(ledger):
                if not parking.enabled(pipeline.plan):
                    raise PipelineError("This saved review requires a fresh review version to retry frozen citation rows.")
                parking.retry(pipeline, root, current, attempts, unreadable=True)
                refreshed = parking.evidence_root(root, pipeline.plan)
                show_disposition(refreshed, checked_disposition(refreshed))
                return
        if current and not settling.enabled(frozen) and not upgrade_policy and parking.enabled(pipeline.plan) and parking.would_park(current):
            if revision or amend or source_pdf or focus or credits_heading:
                unused = [flag for flag, value in (("--revision", revision), ("--amend-owner-decisions", amend),
                          ("--source-pdf", source_pdf), ("--focus", focus), ("--credits-heading", credits_heading)) if value]
                raise PipelineError("Parked on this manuscript. Unconsumed inputs: " + ", ".join(unused))
            show_disposition(root, current)
            return
        auto_candidate = revision is not None and getattr(pipeline, "auto_verdict", None) is not None
        if current and not auto_candidate and not publication_choices and not final_read and not (upgrade_policy and revision) and not answers and not amendment and not paper and not side_changed and (
                supplied is None or supplied == (root / current["manuscript"]).read_bytes()):
            if "citation_upgrade" not in current and current != read_record(root / "current.json"):
                write_json(root / f"v{current['version']}/disposition.json", current)
                write_json(root / "current.json", current)
            show_disposition(root, current)
            return
        if "citation_model_sha256" not in first and first.get("provenance", {}).get("credits_generated"):
            raise PipelineError("Frozen v1 has generated credits but no pinned citation model configuration. "
                                "Start a new run to review this manuscript.")
        history = []
        if latest and (upgrade_policy or settling.enabled(frozen)):
            # Sealed parents already have a panel, adjudication and delta. Do not
            # resubmit or regenerate their reports when moving to a new version.
            for path in versions[:-1]:
                history.append((path, read_record(path / "round.json"), settling.rules(path)))
            directory = latest
            if current and (supplied is not None or final_read):
                limit = frozen.get("review_workflow", {}).get("max_rounds")
                if limit and frozen["version"] >= limit:
                    raise PipelineError(f"Review round limit ({limit}) reached.")
                history.append((latest, frozen, settling.rules(latest)))
                if candidate_ruling:
                    publish(pipeline.run_dir, pipeline.run_dir / "decisions" / form_hash, form_bytes, immutable=True)
                next_round(latest, frozen, supplied, focus_bytes, credits_heading, answers=answers, paper=paper, amendment=amendment,
                           auto_verdict=getattr(pipeline, "auto_verdict", None), attempts=attempts, upgrade_policy=upgrade_policy, final_read=final_read,
                           resume_after_repair=resume_after_repair, layout_limits=layout_limits, concordance=side,
                           concordance_not_located=concordance_not_located, publication_choices=publication_choices)
                side_changed = False
                directory = root / f"v{frozen['version']+1}"
                supplied = upgrade_policy = final_read = amendment = paper = None
            elif supplied is not None and (side_changed or supplied != settling.source(latest).encode()):
                raise PipelineError("Finish the pending frozen version before submitting a different revision")
        while True:
            state = read_record(directory / "round.json")
            version = len(history) + 1
            if state.get("version") != version:
                raise PipelineError(f"Invalid round version in {directory}")
            if history:
                previous = history[-1][1]
                variable = {"manuscript.md", "focus.md", CONCORDANCE, CITATIONS}
                edition_amended = (owner.enabled(state) and state["owner_decisions"] != previous["owner_decisions"])
                if (edition_amended or PDF not in previous["hashes"]) and PAPER_FILES <= state["hashes"].keys():
                    variable.update(PAPER_FILES)
                if (state.get("parent_sha256") != previous["manuscript_sha256"] or
                        {k: v for k, v in state["hashes"].items() if k not in variable} !=
                        {k: v for k, v in previous["hashes"].items() if k not in variable}):
                    raise PipelineError(f"Revision evidence differs from v{version-1}")
            if "review_workflow" in state:
                checkpoint()
            if state.get("review_policy", 0) >= 2:
                verify_citations(directory, state, attempts, pipeline.config,
                                 retry_failed=retry_citations and not (directory / "disposition.json").is_file())
            if "review_workflow" in state:
                checkpoint()
            collect_round(directory, state, attempts)
            rulings = adjudicate(directory, state, attempts)
            history.append((directory, state, rulings))
            delta_obligations = []
            delta_options = {"obligations": delta_obligations} if parking.enabled(state) else {}
            blockers, qualifications = check_delta(history, attempts, **delta_options) if version > 1 else ([], [])
            following = root / f"v{version+1}"
            if following.exists():
                directory = following
                continue
            manuscript = (directory / "inputs/manuscript.md").read_bytes()
            upgrade = supplied is not None and (amendment is not None or paper is not None or upgrade_policy or final_read)
            automatic = not settling.enabled(state) and version == 1 and any(report_keyword(r["decision"]) in {"accept", "partly"} for r in rulings)
            submitting = supplied is not None and (supplied != manuscript or side_changed or upgrade)
            limit = state.get("review_workflow", {}).get("max_rounds")
            if limit is not None and version >= limit and (automatic or submitting):
                if not current or current["version"] != version:
                    disposition(root, history, blockers, qualifications, attempts, delta_obligations=delta_obligations)
                if submitting:
                    raise PipelineError(f"Review round limit ({limit}) reached. Revision was not frozen.")
                print(f"Stopped at the plan's review round limit ({limit}).")
                return
            if (parking.enabled(state) and (automatic or submitting)
                    and (not current or current["version"] != version)):
                assessment = disposition(root, history, blockers, qualifications, attempts, preview=True,
                                         delta_obligations=delta_obligations)
                if parking.would_park(assessment):
                    save_disposition(root, directory, assessment)
                    if submitting:
                        raise PipelineError("Parked on this manuscript. The --revision and its attachments were not consumed.")
                    return
            revision_outcome = None
            generated = False
            if submitting:
                candidate = supplied
                supplied = None
            elif automatic:
                generated = True
                if override := getattr(pipeline, "reviser_slot", None):
                    state = dict(state, reviser_slot=revisers.selected(state, override))
                candidate = revise(directory, state, attempts, rulings)
                if "review_workflow" in state:
                    checkpoint()
                if (directory / "revise/outcome.json").exists():
                    revision_outcome = input_hash(directory / "revise/outcome.json", "partial revision")
            else:
                candidate = manuscript
            if candidate != manuscript or side_changed or upgrade:
                try:
                    next_round(directory, state, candidate, focus_bytes, credits_heading,
                               revision_outcome=revision_outcome, paper=paper, amendment=amendment,
                               attempts=attempts, generated=generated, upgrade_policy=upgrade_policy, final_read=final_read,
                               resume_after_repair=resume_after_repair, layout_limits=layout_limits, concordance=side,
                               concordance_not_located=concordance_not_located)
                except owner.DecisionHold as error:
                    if not generated:
                        raise
                    blockers.append(f"Governed revision held: {error}")
                    disposition(root, history, blockers, qualifications, attempts)
                    return
                side = None
                side_changed = False
                upgrade_policy = None
                final_read = False
                amendment = None
                paper = None
                directory = following
                continue
            disposition(root, history, blockers, qualifications, attempts, delta_obligations=delta_obligations)
            return
