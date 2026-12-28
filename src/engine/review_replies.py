"""Bind archived and pending release replies to the packet and attempt that produced them."""

from dataclasses import replace
import getpass
import hashlib

from attempts import effective_settings
from model_config import BACKEND_DEFAULT
from portable_build import write_json
from run_pipeline import PipelineError, log_events, read_record


def matches_manifest(saved, run, job, attempt, packet, dispatch_inputs):
    return (saved.get("run") == run and saved.get("job") == job and saved.get("attempt") == attempt
            and saved.get("packet") == packet and saved.get("dispatch_inputs") == dispatch_inputs
            and saved.get("prompt_sha256") == hashlib.sha256(packet["prompt"].encode()).hexdigest())


def imported_reply(job, records, request, identity, compatible, dispatch_inputs, *, use_manifest_prompt=False):
    path, attempt, attestation = request
    record = next((r for r in records if r["id"] == attempt), None)
    if not record or record["job"] != job.name or record["kind"] not in {"initial", "retry"}:
        raise PipelineError(f"Attempt {attempt} does not identify {job.name}")
    if record["outcome"] != "exit 0" or any(record[k] != getattr(job.engine, k)
                                             for k in ("backend", "model", "effort")):
        raise PipelineError(f"Attempt {attempt} outcome or engine differs from {job.name}")
    logged = replace(job, retry=record["kind"] == "retry")
    if path.resolve() != logged.log.resolve() or any(
            r["kind"] == record["kind"] and r["id"] > attempt for r in records):
        raise PipelineError(f"Log does not identify attempt {attempt} for {job.name}")
    prompt = None
    if logged.task.exists():
        prompt = logged.task.read_bytes().decode("utf-8")
        if prompt not in compatible:
            raise PipelineError(f"Changed prompt for {job.name}")
    raw = path.read_bytes()
    manifest = job.folder / f"reply-{attempt}.json"
    binding = "operator-attested"
    manifest_prompt = None
    if manifest.exists():
        saved = read_record(manifest)
        packet = saved.get("packet")
        manifest_prompt = packet.get("prompt") if isinstance(packet, dict) else None
        if (not isinstance(manifest_prompt, str) or manifest_prompt not in compatible or (prompt is not None and manifest_prompt != prompt)
                or saved.get("prompt_sha256") != hashlib.sha256(manifest_prompt.encode()).hexdigest()):
            raise PipelineError(f"Prompt differs from the manifest for attempt {attempt}")
        bound_packet = dict(identity, prompt=manifest_prompt)
        raw_path = manifest.with_suffix(".raw")
        if (saved.get("run") != job.folder.parents[2].name or saved.get("job") != job.name
                or saved.get("attempt") != attempt
                or saved.get("packet") != bound_packet or saved.get("dispatch_inputs") != dispatch_inputs
                or not raw_path.is_file() or raw_path.read_bytes() != raw):
            raise PipelineError(f"Log or packet differs from the manifest for attempt {attempt}")
        binding = "manifest-verified"
    log = raw.decode("utf-8")
    actual_model, _, actual_effort, _ = effective_settings(job, log)
    for field, value in (("model", actual_model), ("effort", actual_effort)):
        if record.get(field + "_source") == "reported" and record["actual_" + field] != value:
            raise PipelineError(f"Log {field} differs from attempt {attempt} for {job.name}")
    dispatched = record.get("dispatch_model") or job.model
    if record.get("model_source") != "reported" and dispatched != BACKEND_DEFAULT:
        # Older ledgers can contain a short provider alias in place of the full ID.
        for event in log_events(log):
            model = event.get("model")
            if event.get("subtype") == "init" and model and model != dispatched:
                if not isinstance(model, str) or not model.startswith(f"{job.engine.backend}-{dispatched}-"):
                    raise PipelineError(f"Log model {model} differs from attempt model {dispatched}")
    provenance = dict(imported=True, dispatched_by_this_run=False, job=job.name, attempt=attempt,
                      run=job.folder.parents[2].name, log=str(logged.log.relative_to(job.folder.parents[2])),
                      log_sha256=hashlib.sha256(raw).hexdigest(), operator=getpass.getuser(),
                      attestation=attestation, task_present=prompt is not None,
                      binding=binding)
    if use_manifest_prompt and prompt is None and binding == "manifest-verified":
        provenance["prompt_source"] = "manifest"
        prompt = manifest_prompt
    return raw, prompt, provenance


def saved_replies(job, records, identity, compatible, dispatch_inputs, *, include_stops=False):
    # Attempt-number order is independent of filesystem timestamp precision.
    # Older reply.json files can originate in the former automatic legacy-log
    # recovery path. Their manifest was not necessarily captured at dispatch.
    for record in reversed(records):
        pending = job.folder / f"reply-{record['id']}.json"
        saved = read_record(pending)
        packet = saved.get("packet", {})
        historical = packet.get("prompt") if isinstance(packet, dict) else None
        if (not isinstance(historical, str) or historical not in compatible or packet != dict(identity, prompt=historical)
                or saved.get("prompt_sha256") != hashlib.sha256(historical.encode()).hexdigest()):
            continue
        if (saved.get("run") != job.folder.parents[2].name or saved.get("dispatch_inputs") != dispatch_inputs
                or saved.get("job") != job.name or saved.get("attempt") != record["id"]
                or any(record[k] != getattr(job.engine, k) for k in ("backend", "model", "effort"))):
            continue
        raw_path = pending.with_suffix(".raw")
        if not raw_path.is_file():
            continue
        raw = raw_path.read_bytes()
        if record["outcome"] not in {None, "error", "exit 0"}:
            # Failure evidence only. Never reuse a nonzero exit as an answer.
            if not (include_stops and job.engine.backend == "claude" and record["outcome"].startswith("exit ")
                    and classifier_stop(raw.decode("utf-8", errors="replace"))):
                continue
        if not raw and record["outcome"] in {None, "error"}:
            continue  # Interrupted before producing a response. Try the preceding bound attempt.
        # Without a recorded exit, Codex needs its terminal success event.
        # claude_final already requires a successful result envelope.
        if record["outcome"] != "exit 0" and job.engine.backend == "codex":
            events = list(log_events(raw.decode("utf-8", errors="replace")))
            if not events or events[-1].get("type") != "turn.completed":
                continue
        yield raw, historical, record["id"]


def prepare_reply(job, attempt, identity, dispatch_inputs):
    manifest = job.folder / f"reply-{attempt}.json"
    raw_path = manifest.with_suffix(".raw")
    raw_path.touch(exist_ok=False)
    from packet_prompt import READ_VIEW
    view = READ_VIEW.get()
    projected = {"read_view": dict(prompt=view.prompt, inputs=view.inputs)} if view else {}
    write_json(manifest, dict(run=job.folder.parents[2].name, job=job.name, attempt=attempt, packet=identity,
                              dispatch_inputs=dispatch_inputs, prompt_sha256=hashlib.sha256(identity["prompt"].encode()).hexdigest(), **projected))
    # The subprocess writes straight to this attempt's raw sidecar.
    return raw_path


def classifier_stop(log):
    """Only harness events count. Manuscript text and assistant/tool output cannot opt in."""
    return any(event.get("type") == "user" and event.get("isSynthetic") is True
               and event.get("refusal_retry") is True
               and isinstance(event.get("refused_message_id"), str) and event["refused_message_id"].strip()
               for event in log_events(log))
