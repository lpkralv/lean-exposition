"""Translate confirmed conversational answers into the existing private form format."""

from contextlib import nullcontext
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re

import owner_decisions as owner
from review_history import contained, encoded, publish, sha
from review_parking import evidence_root
from run_pipeline import PipelineError, read_record

COMMANDS = {"owner-questions", "owner-answer", "owner-ruling-form"}


def add_commands(commands):
    questions = commands.add_parser("owner-questions", help="list unanswered questions for a paper")
    questions.add_argument("--question", choices=owner.QUESTIONS, action="append",
                           help="limit to a relevant topic (repeatable)")
    answer = commands.add_parser("owner-answer", help="record a confirmed answer in a private form or amendment")
    for sub in (questions, answer):
        subject = sub.add_mutually_exclusive_group(required=True)
        subject.add_argument("run_id", nargs="?")
        subject.add_argument("--root", help="qualified primary root before planning")
        sub.add_argument("--form", type=Path, required=sub is answer, help="private working JSON outside the run")
    answer.add_argument("--question", required=True, choices=owner.QUESTIONS)
    answer.add_argument("--series", action="store_true", help="apply to the whole series")
    answer.add_argument("--owner", required=True)
    answer.add_argument("--date", help="ISO date for a previously recorded decision (default: now)")
    answer.add_argument("--basis", default="Confirmed by the owner in conversation")
    choice = answer.add_mutually_exclusive_group(required=True)
    choice.add_argument("--wording", help="confirmed wording")
    choice.add_argument("--unresolved", action="store_true")
    answer.add_argument("--value", help="structured choice, e.g. omit or title-only (default: wording)")
    answer.add_argument("--use", action="append", choices=owner.ROLES, default=[])
    answer.add_argument("--title", action="append", help="exact companion title")
    answer.add_argument("--receipt", type=Path, help="pin existing documentary receipt")
    answer.add_argument("--pdf-sha256")
    for flag in ("required", "forbidden"):
        answer.add_argument("--" + flag, action="append", default=[])
    answer.add_argument("--material", action="store_true", help="open question blocks release")
    ruling = commands.add_parser("owner-ruling-form", help="write a confirmed finding ruling for review --owner-ruling")
    ruling.add_argument("run_id", help="held run ID")
    for flag in ("owner", "id", "reason"):
        ruling.add_argument("--" + flag, required=True)
    ruling.add_argument("--decision", required=True, choices=("accept-as-qualification", "reject", "require-fix"))
    ruling.add_argument("--candidate", type=Path, help="policy-7 candidate manuscript")
    ruling.add_argument("--line", type=int, help="candidate line carrying this claim")
    ruling.add_argument("--supersedes", help="previous signed form SHA-256 for the same ID")
    ruling.add_argument("--quote")
    ruling.add_argument("--form", required=True, type=Path, help="new JSON file")


def row_from(args):
    row = owner.blank(args.question)
    now = datetime.now().astimezone()
    if not args.date:
        row["confirmed_at"] = now.isoformat()
    row.update(owner=args.owner, date=args.date or now.date().isoformat(), basis=args.basis, material=args.material,
               uses=args.use, required=args.required, forbidden=args.forbidden)
    if args.wording is not None:
        row.update(status="answered", wording=args.wording, value=args.value or args.wording)
    elif args.value:
        raise PipelineError("--value requires --wording")
    if args.receipt:
        row["receipt"] = dict(path=str(args.receipt.resolve()), sha256=sha(args.receipt.read_bytes()))
    if args.pdf_sha256:
        row["pdf_sha256"] = args.pdf_sha256
    if args.title:
        row["titles"] = args.title
    return row


def working_form(args, root, prior, path):
    if path and path.exists():
        data = json.loads(path.read_bytes(), object_pairs_hook=owner.unique)
        owner.prepare(encoded(data), root, prior)
    else:
        data = dict(schema=1, series=[], papers={})
        if prior is not None:
            data["supersedes"] = sha(encoded(prior))

    if args.command == "owner-questions":
        snapshot = owner.prepare(encoded(data), root, prior) if not prior or path and path.exists() else prior
        for q in args.question or owner.QUESTIONS:
            row = snapshot["answers"].get(q, {})
            if row.get("status") != "answered":
                print(f"{q}: {owner.QUESTIONS[q]}")
        return

    entries = data["series"] if args.series else data["papers"].setdefault(root, [])
    row = row_from(args)
    entries[:] = [r for r in entries if r["id"] != args.question] + [row]
    raw = encoded(data)
    owner.prepare(raw, root, prior)
    publish(path.parent, path, raw)
    print(f"Recorded {args.question} in {path}")


def execute(args, state, load_run):
    path = None
    if args.form:
        path = args.form.parent.resolve() / args.form.name
        contained(path.parent, path)
        if path.is_relative_to(state) or path.name == "owner-approval.json":
            raise PipelineError("Choose a private working form outside run state")
    if args.command == "owner-ruling-form":
        row = dict(id=args.id, reason=args.reason, decision=args.decision)
        if args.quote:
            row["quote"] = args.quote
        if args.decision == "accept-as-qualification" and not args.quote:
            raise PipelineError("A qualification requires the exact manuscript --quote")
        if not args.run_id or not re.fullmatch("[0-9a-f]{32}", args.run_id):
            raise PipelineError("Select the held run by ID")
        from review_revision import checked_disposition, ruling_binding
        run = state / args.run_id
        plan, pipeline = load_run(run)
        with pipeline.run_lock():
            root = evidence_root(run / "release-review", plan)
            current = checked_disposition(root)
            if getattr(args, "candidate", None):
                from review_candidate import candidate_binding, prepare_entry
                if not current:
                    raise PipelineError("Candidate ruling requires a completed parent")
                parent = root / f"v{current['version']}"
                candidate = args.candidate.read_bytes()
                prepare_entry(parent, current, candidate, row, args.line, args.supersedes)
                binding = candidate_binding(parent, candidate)
            else:
                if getattr(args, "line", None) is not None or getattr(args, "supersedes", None):
                    raise PipelineError("--line and --supersedes require --candidate")
                binding = ruling_binding(root, current, [row])
            publish(path.parent, path, encoded(dict(owner=args.owner, binding=binding, entries=[row])), immutable=True)
        print(path)
        return
    prior = None
    root = args.root
    lock = nullcontext()
    if args.run_id:
        if not re.fullmatch("[0-9a-f]{32}", args.run_id):
            raise PipelineError("Invalid run ID")
        run = state / args.run_id
        plan, pipeline = load_run(run)
        owner.check(owner.enabled(plan), "run has no frozen owner form")
        lock = pipeline.run_lock()
    with lock:
        if args.run_id:
            directory = evidence_root(run / "release-review", plan)
            latest = max(directory.glob("v*/round.json"), key=lambda p: int(p.parent.name[1:]), default=None)
            record = read_record(latest) if latest else plan
            root = plan["root"]
            prior = owner.load(run, record["owner_decisions"])
        if args.command == "owner-answer":
            # Serialize read/modify/replace even across runs sharing a series form.
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                working_form(args, root, prior, path)
            finally:
                os.close(fd)
        else:
            working_form(args, root, prior, path)
