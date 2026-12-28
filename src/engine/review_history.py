"""Private, receipt-derived review handoffs. The coordinator owns the run lock."""
from bisect import bisect_right
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
from tempfile import NamedTemporaryFile
from uuid import uuid4

from text_match import AnchorResolver

from run_pipeline import PipelineError, RunPaused, read_record


ACTIVE = ContextVar("review_history", default=None)
NOTES = "# Review handoffs\n\n{entries}\n"
SUMMARY = """# {version} · {status}

Manuscript SHA-256: {digest}

## Blockers

{blockers}

## Changed blocks since parent

{changes}

## Fixed

{fixed}

## Unresolved

{unresolved}

## Owner decisions

{decisions}

## Qualifications

{qualifications}

{budget}

Next action: {action}
"""
WHOLE = ("For the following original observations, mark resolved only after checking the whole "
         "obligation including any declined part. Supply repair_quote (a unique, verbatim revised "
         "passage) and the evidence in reason. An edit alone leaves the observation open.\n")
RECONCILE = ("Optionally reconcile the listed cross-version observations. For each explicit link return "
             "a reconciliations row with old, new, relation (alias, split or contested) and inference "
             "(the specific common inference, or the point of disagreement). Consider each member "
             "independently. Leave uncertain links contested. Eligible observations follow.\n")
HANDOFF = "\nYour prior observations to recheck independently (may be incomplete):\n{rows}\n"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def editorial_step(state):
    step = f"release-v{state['version']}"
    if citation_pass := state.get("reader_citation_pass"):
        step += "-citations-" + citation_pass
    return step + "-evidence-" + state["evidence_generation"] if "evidence_generation" in state else step


def workflow(features=("review-history",), owner_digest=None, max_rounds=None, *, settling=False, accept_limitations=False, convergence=False):
    if "review-history" in features:
        templates = dict(notes=NOTES, summary=SUMMARY, reader=HANDOFF, whole_finding=WHOLE, reconcile=RECONCILE)
        manifest = dict(schema=1, features=["review-history"], ledger=1, events=1, anchors=1,
                        templates={k: sha(v.encode()) for k, v in templates.items()})
    else:
        manifest = dict(schema=1, features=[], templates={})
    if "owner-decisions" in features:
        from owner_decisions import FEATURE, FOCUS, form
        manifest["features"].append(FEATURE)
        manifest.update(owner_schema=1, initial_decisions=owner_digest)
        manifest["templates"].update(owner_form=sha(encoded(form())), owner_focus=sha(FOCUS.encode()))
    if "citation-inventory" in features:
        from citation_inventory import FEATURE, INSTRUCTION, RETRY
        manifest["features"].append(FEATURE)
        manifest.update(citation_inventory=1, citation_support=1, source_extraction=1)
        manifest["templates"].update(citation_check=sha(INSTRUCTION.encode()), citation_retry=sha(RETRY.encode()))
    if "stable-prefixes" in features:
        import review_prompt as rp
        manifest["features"].append(rp.FEATURE)
        manifest["stable_prefixes"] = 1
        manifest["templates"]["stable_reader"] = sha(encoded(
            [rp.REPORT, rp.FINDINGS, rp.CHECK, rp.CLASSIFY, rp.WARNING, rp.POINTER, rp.COLUMNS, rp.INDEX, rp.LIMIT]))
    if "collateral-check" in features:
        from review_collateral import FEATURE, INSTRUCTION
        manifest["features"].append(FEATURE)
        manifest["collateral_check"] = 1
        manifest["templates"]["collateral_check"] = sha(INSTRUCTION.encode())
    if "evidence-retry" in features:
        from review_parking import FEATURE, FULL_REVIEW, INSTRUCTION
        manifest["features"].append(FEATURE)
        manifest["evidence_retry"] = 1
        manifest["templates"].update(verifier_binding=sha(INSTRUCTION.encode()), full_review=sha(FULL_REVIEW.encode()))
    if max_rounds is not None:
        if type(max_rounds) != int or max_rounds < 1:
            raise PipelineError("Invalid review round limit")
        manifest["max_rounds"] = max_rounds
    if convergence:
        manifest["convergence"] = 1
    if settling:
        manifest["settling_policy"] = 7
    if accept_limitations:
        manifest["accept_limitations"] = 1
    return manifest


def has_history(record):
    return "review-history" in record.get("review_workflow", {}).get("features", [])


def converging(record):
    return record.get("review_workflow", {}).get("convergence") == 1


def packet_identity(state):
    if "review_workflow" in state:
        identity = {"review_workflow_sha256": sha(encoded(state["review_workflow"]))}
        if "evidence_generation" in state:
            identity["evidence_generation"] = state["evidence_generation"]
        if "owner_decisions" in state:
            identity["owner_decisions"] = state["owner_decisions"]
        return identity
    return {}


def contained(root, path):
    if path.resolve() != path or not path.is_relative_to(root):
        raise PipelineError(f"Review history path outside its location: {path}")
    return path


def publish(root, path, data, *, immutable=False):
    contained(root, path)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if path.exists() and path.read_bytes() == data:
        return
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            if immutable:
                tmp.chmod(0o400)
                os.link(tmp, path)
            else:
                tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def seal(run, plan):
    publish(run, run / "review-history/workflow.json", encoded(plan["review_workflow"]), immutable=True)


def redraft_boundary(run):
    history = contained(run, run / "draft-review-history")
    archives = sorted(history.glob("*/release-review/redraft.json"))
    return json.loads(archives[-1].read_bytes()) if archives else {}


CARRIED_REVIEW = "carried-review.md"
CARRIED_HEADING = "Carried over: check whether the new draft still has this"


def redraft_findings(run, plan):
    from review_parking import evidence_root
    from review_revision import checked_disposition
    from review_settling import rules

    root = evidence_root(run / "release-review", plan)
    rounds = sorted((p.parent for p in root.glob("v*/round.json") if p.parent.name[1:].isdecimal()),
                    key=lambda folder: int(folder.name[1:]))
    current = checked_disposition(root)
    if current is None:
        current = next((record for folder in reversed(rounds)
                        if (record := read_record(folder / "disposition.json"))), {})
    version = current.get("version", 0)
    blockers = current.get("blockers", [])
    open_issues = {}
    closed = set()
    for issue in current.get("issues", {}).values():
        if issue["state"] == "open":
            open_issues.update(dict.fromkeys(issue["ids"], issue))
        elif issue["state"] == "closed":
            closed.update(issue["ids"])
    blocked = {row.partition(": ")[0] for row in blockers}
    blocked.update(row.split(":", 1)[1].strip() for row in blockers
                   if row.startswith("Contested mathematics: "))
    selected = {row["id"] for row in current.get("obligations", []) if row.get("category") == "A"}
    for issue in open_issues.values():
        selected.update(issue.get("mathematical_ids", []))
    originals, decisions, unfinished = {}, {}, set()
    for directory in rounds:
        number = int(directory.name[1:])
        state = read_record(directory / "round.json")
        originals.update(read_record(directory / "findings.json"))
        for row in rules(directory):
            active = row["id"] in blocked or (number > version and row["decision"] in {"accept", "partly"})
            if (active and row.get("classification") == "mathematical-error") or (
                    row.get("contested") and (active or number > version)):
                selected.add(row["id"])
        disposition = current if number == version else read_record(directory / "disposition.json")
        rulings = (*state.get("candidate_rulings", []), *disposition.get("owner_rulings", []))
        decisions.update((row["id"], row) for row in rulings)
        if number > version:
            unfinished.update(row["id"] for row in rulings)

    required = {key: row["reason"] for key, row in decisions.items() if row["decision"] == "require-fix"
                and (key in unfinished or key not in closed and (key in blocked or key in open_issues))}
    rows = list(redraft_boundary(run).get("findings", ())) if not version else []
    seen = set()
    for key in sorted(selected | required.keys()):
        issue = open_issues.get(key, {})
        # A panel may have reported the same mathematical issue more than once.
        aliases = tuple(issue.get("ids", (key,)))
        if aliases in seen and key not in required:
            continue
        seen.add(aliases)
        report = originals.get(key, {})
        claim = issue.get("claim") or report.get("observation") or next(
            (row.partition(": ")[2] for row in blockers if row.startswith(key + ": ")), "")
        if report.get("carried_review") and not version:
            # Without a completed assessment, the original rows are still open.
            continue
        if claim or key in required:
            rows.append(dict(id=key, claim=claim, passage=issue.get("passage", ""), mathematical=key in selected,
                             require_fix=required.get(key, "")))
    return rows


def carried_review_text(rows):
    lines = [f"# {CARRIED_HEADING}"]
    for row in rows:
        lines.append(f"- {row['id']}: {' '.join(row['claim'].split())}")
        if row["passage"]:
            lines.append("  Earlier passage: " + " ".join(row["passage"].split()))
        if row["require_fix"]:
            lines.append("  Owner require-fix ruling: " + " ".join(row["require_fix"].split()))
    return "\n".join(lines) + "\n"


def archive_review_for_redraft(run, attempts, *, findings=None):
    root = contained(run, run / "release-review")
    if not (root / "v1/round.json").is_file():
        return
    session = ACTIVE.get()
    event_count = (len(session.events) if session and session.run == run
                   else len(list((run / "review-history/events").glob("*.json"))))
    history = contained(run, run / "draft-review-history")
    number = max((int(path.name) for path in history.glob("*") if path.name.isdecimal()), default=0) + 1
    destination = contained(run, history / f"{number:06d}")
    destination.mkdir(parents=True)
    cutoff = max((row["id"] for row in attempts.all_records()), default=0)
    if findings is None:
        findings = redraft_findings(run, read_record(run / "plan.json"))
    publish(run, root / "redraft.json", encoded(dict(events=event_count, attempts=cutoff, findings=findings)))
    root.rename(destination / "release-review")
    for name in ("STOP.md", "ISSUES.md", "SUMMARY.md", "NOTES.md", "findings-ledger.json", "auto/gate",
                 *(p.name for p in run.glob("review-evidence-*"))):
        path = contained(run, run / name)
        if path.exists():
            path.rename(destination / path.name)
    publish(run, run / "STOP.md", b"# Drafting resumed\n\nPrevious review archived. The new draft starts at review round 1.\n")


def validate(run, plan, *, shadow=False):
    if plan.get("history_shadow") and not shadow:
        raise PipelineError("Offline history shadow. Continue work in the original run.")
    pin = contained(run, run / "review-history/workflow.json")
    manifest = plan.get("review_workflow")
    if "review_workflow" in plan or pin.exists():
        features = manifest.get("features") if isinstance(manifest, dict) else None
        if not isinstance(features, list) or not features or not all(isinstance(f, str) for f in features):
            raise PipelineError("Invalid review workflow features")
        expected = workflow(features, manifest.get("initial_decisions"), manifest.get("max_rounds"),
                            settling=plan.get("settling_policy") == 7,
                            accept_limitations=manifest.get("accept_limitations") == 1,
                            convergence=converging(plan))
        if encoded(manifest) != encoded(expected) or not pin.exists() or pin.read_bytes() != encoded(manifest):
            raise PipelineError("Missing, changed or unsupported review workflow. Create a new plan.")
        import owner_decisions as owner
        current = None
        if owner.enabled(plan):
            current = plan.get("owner_decisions")
            owner.check(current == manifest["initial_decisions"], "changed plan snapshot")
            prior = owner.verify_snapshot(run, current, plan["root"])
        from review_parking import evidence_root
        root = evidence_root(run / "release-review", plan)
        for path in sorted(root.glob("v*/round.json"), key=lambda p: int(p.parent.name[1:])):
            frozen = json.loads(contained(run, path).read_bytes())
            if shadow and "review_workflow" not in frozen:
                continue
            if frozen.get("review_workflow") != manifest:
                raise PipelineError("Round workflow differs from plan")
            if frozen.get("release_layout") != plan.get("release_layout"):
                raise PipelineError("Round layout policy differs from plan")
            if current is not None:
                digest = frozen.get("owner_decisions")
                if digest != current:
                    prior = owner.verify_snapshot(run, digest, plan["root"], prior)
                    current = digest


def checkpoint():
    if session := ACTIVE.get():
        session.refresh()


def list_text(values):
    return "\n".join(f"- {v}" for v in values) or "None recorded."


class Document:
    def __init__(self, raw, version):
        from review_revision import manuscript_blocks
        self.version = version
        self.digest = sha(raw)
        self.text = raw.decode()
        self.lines = self.text.splitlines(keepends=True)
        self.physical = self.text.splitlines()
        self.offsets = []
        offset = 0
        for line in self.lines:
            self.offsets.append(offset)
            offset += len(line.encode())
        self.starts = []
        self.blocks = []
        section = []
        offset = 0
        for block in manuscript_blocks(raw.decode()):
            heading = re.match(r"^(#{1,6})\s+(.+)", block)
            if heading:
                level = len(heading[1])
                section = [(n, title) for n, title in section if n < level]
                section.append((level, heading[2].strip()))
            self.starts.append(offset)
            self.blocks.append((sha(block.encode()), [title for _, title in section]))
            offset += len(block.encode())

    def anchor(self, line, quote):
        a = dict(version=self.version, document_sha256=self.digest, line=line, quote=quote,
                 binding="unknown")
        if not isinstance(quote, str) or type(line) != int or not 1 <= line <= len(self.lines) or not quote:
            return a
        source = self.lines[line - 1]
        index = source.find(quote)
        if index < 0 or source.find(quote, index + 1) >= 0:
            return a
        start = self.offsets[line - 1] + len(source[:index].encode())
        block = bisect_right(self.starts, start) - 1
        digest, section = self.blocks[block]
        return dict(a, binding="located", column=index + 1, byte_interval=[start, start + len(quote.encode())],
                    block=block + 1, block_sha256=digest, section=section)


def reader_handoff(directory, state, name):
    """Only the immediately preceding report from this very slot is permitted."""
    from release_review import report_findings
    if state["version"] == 1:
        return ""
    prior = directory.parent / f"v{state['version'] - 1}"
    run = directory.parents[1]
    previous = json.loads(contained(run, prior / "round.json").read_bytes())
    report = contained(run, prior / name / "report.md").read_bytes()
    if (sha(report) != previous["slots"][name]["report_sha256"]
            or previous["manuscript_sha256"] != state["parent_sha256"]):
        raise PipelineError("Changed prior reader handoff")
    rows = report_findings(report.decode().split("\n", 5)[5], previous.get("findings_format"))
    return HANDOFF.format(rows="\n".join(f"{prior.name}/{name}/{key}: {text[:400]}"
                                         for _, key, text in rows[:12]))


def budget(run, cap):
    path = contained(run, run / "attempts.sqlite")
    spent = 0
    if path.exists():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            spent, = db.execute("select count(*) from starts").fetchone()
    return dict(spent=spent, left=max(0, cap-spent) if cap is not None else "uncapped")


class History:
    def __init__(self, run, plan, command, cap=None, *, shadow=False):
        if "review_workflow" not in plan:
            raise PipelineError("Review history requires an opted-in plan")
        validate(run, plan, shadow=shadow)
        self.run = run
        self.plan = plan
        self.cap = plan.get("call_cap") if cap is None else cap
        self.shadow = shadow
        self.command = command
        self.invocation = uuid4().hex
        self.folder = contained(run, run / "review-history/events")
        self.objects = contained(run, run / "review-history/objects")
        self.verified = set()
        self.events = []
        self.keys = set()
        self.cache = {}
        self.seen = {}
        self.previous = None
        self.checked_rebindings = {}
        for path in sorted(self.folder.glob("*.json")):
            data = contained(run, path).read_bytes()
            event = json.loads(data)
            digest = sha(data)
            if (path.name != self.filename(digest) or event["previous"] != self.previous
                    or event["run"] != run.name or event["schema"] != 1):
                raise PipelineError(f"Invalid review history event: {path}")
            for name, content_hash in event["evidence"].items():
                contained(run, run / name)
                if content_hash not in self.verified:
                    if (not re.fullmatch("[a-f0-9]{64}", content_hash)
                            or self.digest(self.objects / content_hash) != content_hash):
                        raise PipelineError(f"Changed archived evidence: {name}")
                    self.verified.add(content_hash)
            self.remember(event, digest)

    def filename(self, digest):
        return f"{len(self.events)+1:08d}-{digest}.json"

    def remember(self, event, digest):
        self.events.append(event)
        self.keys.add(event["key"])
        self.previous = digest

    def active_events(self):
        return self.events[redraft_boundary(self.run).get("events", 0):]

    def emit(self, version, stage, evidence, data, *, identity=None):
        binding = [self.run.name, version, stage, identity if identity is not None else evidence]
        if boundary := redraft_boundary(self.run):
            binding.append(boundary["events"])
        key = sha(encoded(binding))
        if key in self.keys:
            return
        for name, content_hash in evidence.items():
            if content_hash not in self.verified:
                raw = contained(self.run, self.run / name).read_bytes()
                if sha(raw) != content_hash:
                    raise PipelineError(f"Evidence changed during handoff: {name}")
                publish(self.run, self.objects / content_hash, raw, immutable=True)
                self.verified.add(content_hash)
        event = dict(schema=1, run=self.run.name, key=key, version=version, stage=stage,
                     evidence=evidence, data=data, invocation=self.invocation, command=self.command,
                     utc=datetime.now(timezone.utc).isoformat(), budget=budget(self.run, self.cap),
                     previous=self.previous)
        raw = encoded(event)
        digest = sha(raw)
        publish(self.run, self.folder / self.filename(digest), raw, immutable=True)
        # Render the same key order used when reading this event after restart.
        self.remember(json.loads(raw), digest)

    def digest(self, path):
        stat = contained(self.run, path).stat()
        stamp = stat.st_ino, stat.st_size, stat.st_ctime_ns
        if path not in self.cache or self.cache[path][0] != stamp:
            with path.open("rb") as f:
                self.cache[path] = stamp, hashlib.file_digest(f, "sha256").hexdigest()
        return self.cache[path][1]

    def refs(self, *paths):
        return {str(p.relative_to(self.run)): self.digest(p) for p in paths}

    def refresh(self):
        from release_review import CITATIONS
        plan = json.loads(contained(self.run, self.run / "plan.json").read_bytes())
        if plan.get("review_workflow") != self.plan["review_workflow"]:
            raise PipelineError("Plan workflow changed under the run lock")
        facts = {k: plan[k] for k in ("roots", "root", "audience", "statement", "main_theorem",
                                      "revision", "review_workflow") if k in plan}
        self.emit(0, "plan", self.refs(self.run / "plan.json"), facts, identity=facts)
        for path in sorted(self.run.glob("jobs/**/step-manifest.json")):
            if (path.parent / ".incomplete").exists() or self.seen.get(path) == self.digest(path):
                continue
            receipt = json.loads(path.read_bytes())
            self.emit(0, "draft/" + str(path.parent.relative_to(self.run / "jobs")),
                      self.refs(path), dict(execution=receipt.get("execution"), outputs=receipt.get("outputs")))
            self.seen[path] = self.digest(path)
        root = contained(self.run, self.run / "release-review")
        from review_parking import evidence_root
        root = evidence_root(root, plan)
        rounds = sorted((p for p in root.glob("v*/round.json") if re.fullmatch(r"v[1-9]\d*", p.parent.name)),
                        key=lambda p: int(p.parent.name[1:]))
        for path in rounds:
            state = json.loads(contained(self.run, path).read_bytes())
            directory = path.parent
            version = state["version"]
            if not self.shadow and state.get("review_workflow") != plan["review_workflow"]:
                raise PipelineError("Changed frozen round workflow")
            if directory.name != f"v{version}":
                raise PipelineError(f"Incorrect round identity: {directory}")
            inputs = {}
            for name, expected in state["hashes"].items():
                p = directory / "inputs" / name
                contained(directory / "inputs", p)
                if self.digest(p) != expected:
                    raise PipelineError(f"Changed frozen input: {name}")
                inputs.update(self.refs(p))
            manuscript = directory / "inputs/manuscript.md"
            if self.digest(manuscript) != state["manuscript_sha256"]:
                raise PipelineError("Changed manuscript digest")
            doc = Document(manuscript.read_bytes(), version)
            citation = directory / "inputs" / CITATIONS
            inputs.pop(str(citation.relative_to(self.run)), None)
            frozen = {k: v for k, v in state.items() if k not in ("hashes", "slots", "citation_manuscript", "pending_citation_coverage")}
            frozen["assignments"] = {s: r["engine"] for s, r in state["slots"].items()}
            frozen["dependencies"] = {name: val for name, val in state["hashes"].items() if name != CITATIONS}
            if version > 1:
                previous = json.loads(contained(self.run, root / f"v{version-1}/round.json").read_bytes())
                if frozen.get("parent_sha256") != previous["manuscript_sha256"]:
                    raise PipelineError("Unbound parent manuscript in review history")
            self.emit(version, "freeze", inputs | self.refs(path), frozen, identity=[inputs, frozen])
            if CITATIONS in state["hashes"]:
                from review_revision import citation_blockers
                ledger = json.loads(citation.read_bytes())
                holds = citation_blockers(directory)
                for row in ledger.get("citations", []):
                    if row["status"] in ("UNVERIFIABLE", "CORRECTED"):
                        local = row.get("locator_reference") or row.get("reference")
                        if local:
                            kind = "locator" if row.get("locator_reference") else "citation"
                            holds.setdefault(f"{directory.name}/{kind}/{local}", row.get("checked", row["status"]))
                self.emit(version, "citations", self.refs(citation), dict(ledger=ledger, holds=holds))
            if version > 1:
                self.rebind(directory, state, doc)
            self.readers(directory, state, doc)
            self.editorial(directory, state, doc)
        prior_versions = {e["version"] for e in self.active_events() if e["stage"] == "freeze"}
        if prior_versions != {int(p.parent.name[1:]) for p in rounds}:
            raise PipelineError("Previously frozen review round is missing")
        self.render()

    def rebind(self, directory, state, doc):
        import revisers
        prior = [e for e in self.active_events() if e["version"] < doc.version
                 and e["stage"] not in ("invocation", "invocation-start")]
        stamp = (prior[-1]["key"], dict(state["hashes"]))
        if self.checked_rebindings.get(directory) == stamp:
            return
        previous = reduce_events(prior, self.run.name)
        rows = {}
        refs = {}
        for key, issue in previous["issues"].items():
            if issue["status"] not in ("fixed", "qualified"):
                continue
            closure = issue["closure"]
            evidence = closure["evidence"]
            authenticated = all(self.digest(self.run / name) == digest for name, digest in evidence.items())
            # Keep the first closure and its complete evidence. This version binds the
            # full document as enclosing argument, including unchanged transitive users.
            prior_doc = previous["documents"][str(previous["version"])]
            current_inputs = {k: val for k, val in state["hashes"].items() if k != "evidence/citation-verification.json"}
            changed = (prior_doc["dependencies"] != current_inputs or state.get("review_policy") != prior_doc.get("review_policy")
                       or state.get("review_workflow") != prior_doc.get("review_workflow")
                       or state.get("owner_decisions") != prior_doc.get("owner_decisions"))
            old = closure["anchor"]
            anchor = doc.anchor(old["line"], old["quote"])
            same = (anchor.get("binding") == "located" and doc.text.count(old["quote"]) == 1
                    and anchor["document_sha256"] == old["document_sha256"]
                    and anchor["block_sha256"] == old["block_sha256"] and anchor["section"] == old["section"])
            dependencies = issue["dependencies"]
            matches = all(dependencies.get(name) == digest for name, digest in state["hashes"].items()
                          if not name.startswith("briefs/"))
            cited = "evidence/citation-verification.json"
            matches = matches and dependencies.get(cited) == state["hashes"].get(cited)
            writers = revisers.writers_for(state, key)
            if (authenticated and same and matches and not changed
                    and revisers.can_check(state, closure["signer"], writers)):
                rows[key] = dict(status=issue["status"], anchor=anchor, closure=closure, dependencies=dependencies)
                refs.update(evidence)
        if rows:
            self.emit(doc.version, "rebind", refs, dict(rows=rows), identity=[state["hashes"], rows])
        self.checked_rebindings[directory] = stamp

    def readers(self, directory, state, doc):
        from release_review import archived_reader_identity, reader_packet, report_findings, report_matches_manuscript
        from review_prompt import enabled as stable_prefixes
        from review_replies import matches_manifest
        from review_quotes import annotate_reader_quote
        for name, slot in sorted(state["slots"].items()):
            stage = "reader/" + name
            if slot["status"] != "complete":
                if slot.get("error"):
                    self.emit(doc.version, stage, self.refs(directory / "round.json"), dict(slot=slot, rows={}),
                              identity=[doc.digest, slot])
                continue
            report = directory / name / "report.md"
            refs = self.refs(report)
            if self.digest(report) != slot["report_sha256"] or not report_matches_manuscript(report.read_bytes(), doc.digest):
                raise PipelineError(f"Changed reader report: {report}")
            identity = [doc.digest, slot]
            if self.seen.get(report) == identity:
                continue
            rows = {}
            for attempt in slot.get("attempts", []):
                for suffix in ("json", "raw"):
                    artifact = report.parent / f"reply-{attempt['id']}.{suffix}"
                    if artifact.is_file():
                        refs.update(self.refs(artifact))
            attempts = [a for a in slot.get("attempts", []) if a["kind"] in ("initial", "retry")]
            binding = "unknown"
            if attempts:
                attempt = attempts[-1]["id"]
                manifest = report.parent / f"reply-{attempt}.json"
                if manifest.exists() and manifest.with_suffix(".raw").exists():
                    saved = json.loads(manifest.read_bytes())
                    if stable_prefixes(state):
                        packet, files, _ = reader_packet(name, directory, state)
                        packet = archived_reader_identity(packet, files, state, name, saved.get("packet", {}).get("prompt"),
                                                          retry=attempts[-1]["kind"] == "retry")
                        from review_parking import reader_step
                        step = reader_step(state)
                        if packet and matches_manifest(saved, self.run.name, f"{step}/{name}", attempt, packet, files):
                            binding = "manifest-verified"
                    elif (saved.get("run") == self.run.name and saved.get("attempt") == attempt
                            and saved.get("dispatch_inputs") == state["hashes"]
                            and saved.get("packet", {}).get("engine") == slot["engine"]
                            and (not packet_identity(state) or all(saved["packet"].get(k) == v
                                 for k, v in packet_identity(state).items()))):
                        binding = "manifest-verified"
            for n, local, observation in report_findings(report.read_text(encoding="utf-8").split("\n", 5)[5],
                                                         state.get("findings_format")):
                row = dict(observation=observation, report=next(iter(refs)), line=n+5, report_sha256=self.digest(report))
                annotate_reader_quote(row, doc.physical)
                row["anchor"] = doc.anchor(row.get("manuscript_line"), row.get("quote"))
                rows[f"{directory.name}/{name}/{local}"] = row
            self.emit(doc.version, stage, refs, dict(slot=slot, rows=rows, binding=binding), identity=identity)
            self.seen[report] = identity

    def editorial(self, directory, state, doc):
        from review_revision import protected_findings, round_rulings
        paths = ["adjudicate/result.json", "scope-check/result.json", "revise/result.json",
                 "scope-check-retry/result.json", "revise-retry/result.json", "revise/outcome.json",
                 "statements.json", "delta/result.json", "delta-additional/result.json"]
        paths += [f"{stage}-quote-followup/result.json" for stage in
                  ("adjudicate", "scope-check", "scope-check-retry", "delta")]
        paths.extend(str(p.relative_to(directory)) for p in sorted(directory.glob("qualifications-*/result.json")))
        paths.append("disposition.json")
        for name in paths:
            path = contained(self.run, directory / name)
            if not path.exists():
                continue
            refs = self.refs(path)
            if self.seen.get(path) == self.digest(path):
                continue
            receipt = json.loads(path.read_bytes())
            stage = name.partition("/")[0] if "/" in name else path.stem
            if name == "revise/outcome.json":
                stage = "revision-outcome"
            packet = receipt.get("packet", {})
            data = dict(result=receipt.get("result", receipt))
            if packet:
                attempt = receipt.get("attempt", receipt.get("provenance", {}).get("attempt"))
                data.update(actor=packet.get("engine"), inputs=packet.get("inputs", {}), packet_sha256=sha(encoded(packet)),
                            attempt=attempt, provenance=receipt.get("provenance"), binding="unknown")
                for ext in ("json", "raw"):
                    sidecar = path.parent / f"reply-{attempt}.{ext}"
                    if sidecar.is_file():
                        refs.update(self.refs(sidecar))
                manifest = path.parent / f"reply-{attempt}.json"
                if manifest.exists() and manifest.with_suffix(".raw").is_file():
                    m = json.loads(manifest.read_bytes())
                    if (packet.get("inputs", {}).get("manuscript.md") == doc.digest
                            and m.get("dispatch_inputs") == packet.get("inputs")
                            and m.get("prompt_sha256") == sha(packet["prompt"].encode())
                            and m.get("attempt") == attempt and m.get("packet") == packet and m.get("run") == self.run.name
                            and m.get("job") == f"{editorial_step(state)}/{stage}"):
                        data["binding"] = "manifest-verified"
            if stage in ("delta", "delta-additional") or stage.startswith("qualifications-"):
                proposals = {}
                if stage.startswith("qualifications-"):
                    proposals = {r["id"]: r["quote"] for r in json.JSONDecoder().raw_decode(
                        packet["prompt"].split("Proposals follow.\n", 1)[1])[0]}
                if stage == "delta" and RECONCILE in packet["prompt"]:
                    data["reconciliation_scope"] = json.JSONDecoder().raw_decode(
                        packet["prompt"].rsplit(RECONCILE, 1)[1])[0]
                if stage in ("delta", "delta-additional") and WHOLE in packet["prompt"]:
                    data["obligations"] = json.JSONDecoder().raw_decode(packet["prompt"].split(WHOLE, 1)[1])[0]
                rows = data["result"]["findings"] if stage in ("delta", "delta-additional") else data["result"]
                data["positive_anchors"] = {}
                if rows:
                    matcher = AnchorResolver(doc.text)
                    for row in rows:
                        quote = proposals.get(row["id"]) or row.get("repair_quote")
                        if span := matcher.unique(quote):
                            line = doc.text.count("\n", 0, span[0]) + 1
                            data["positive_anchors"][row["id"]] = doc.anchor(line, doc.text[slice(*span)])
            if stage in ("adjudicate", "adjudicate-quote-followup"):
                index = directory / "findings.json"
                refs.update(self.refs(index))
                rows = round_rulings(data["result"], doc.version)
                protected = protected_findings(rows, json.loads(index.read_bytes()))
                data["result"] = [dict(r, protected=r["id"] in protected,
                                       anchor=doc.anchor(r.get("line"), r.get("quote"))) for r in rows]
            if stage.startswith("scope-check"):
                proposals = directory / stage.removesuffix("-quote-followup") / "proposals.json"
                if proposals.exists():
                    refs.update(self.refs(proposals))
                    data["proposals"] = json.loads(proposals.read_bytes())
            if stage.endswith("-quote-followup"):
                refs.update(self.refs(directory / stage.removesuffix("-quote-followup") / "quote-failures.json"))
            if stage == "disposition" and (directory.parent / "current.json").is_file():
                current = json.loads(contained(self.run, directory.parent / "current.json").read_bytes())
                if current.get("version") == doc.version:
                    from review_revision import checked_disposition
                    data["result"] = checked_disposition(directory.parent)
            self.emit(doc.version, stage, refs, data)
            self.seen[path] = self.digest(path)

    def outcome(self, status, reason=""):
        version = max((e["version"] for e in self.active_events()), default=0)
        self.emit(version, "invocation", {}, dict(status=status, reason=reason), identity=self.invocation)
        self.render()

    def decision_summary(self, ledger):
        from owner_decisions import enabled, load, summary
        if not enabled(self.plan):
            return ""
        document = ledger["documents"].get(str(ledger["version"]), {})
        digest = document.get("owner_decisions", self.plan["owner_decisions"])
        return summary(load(self.run, digest))

    def render(self):
        active = self.active_events()
        ledger = reduce_events(active, self.run.name)
        publish(self.run, self.run / "findings-ledger.json", encoded(ledger))
        action = shlex.join(["lean-exposition", "review" if ledger["version"] else "run",
                             self.run.name, "--state-dir", str(self.run.parent)])
        if self.shadow:
            action = "Inspect the frozen reports and outstanding IDs in this offline copy."
        elif ledger["disposition"].get("status") == "held":
            from review_parking import would_park
            limit = self.plan.get("review_workflow", {}).get("max_rounds")
            from run_pipeline import read_record
            from review_settling import stalled
            from review_parking import evidence_root
            root = evidence_root(self.run / "release-review", self.plan)
            if stalled(ledger["disposition"] | {"version": ledger["version"]},
                       read_record(root / f"v{ledger['version']-1}/disposition.json"), root=root):
                action = "Convergence stopped. Qualify named items, submit an explicit repair, or stop."
            elif would_park(ledger["disposition"]):
                action += " --retry-evidence"
                if limit and ledger["version"] >= limit:
                    action = "Version limit reached. Stop here. For an owner-authorized same-byte evidence retry: " + action
            elif limit and ledger["version"] >= limit:
                action = ("Version limit reached. Stop with the held disposition. Report the blockers. "
                          "Take any referred editorial finding to the owner for a ruling.")
            else:
                action += " --revision FILE"
        elif ledger["disposition"].get("status") == "ready for owner":
            action = "Record the owner decision for these bytes before release export."
        automatic = "auto" in shlex.split(self.command)[:3] and not self.shadow
        if automatic:
            action = "See STOP.md for the release status and any publication choices."
        from release_review import reader_reply_summary
        from review_parking import evidence_root
        folder = evidence_root(self.run / "release-review", self.plan)
        summary = summary_text(ledger, self.events[-1]["budget"], action)
        summary += reader_reply_summary(folder / f"v{ledger['version']}", relative_to=self.run)
        if not automatic:
            summary += self.decision_summary(ledger)
        latest = self.events[-1]
        if latest["stage"] == "invocation" and latest["data"]["status"] != "completed":
            summary += f"\nLast command {latest['data']['status']}: {latest['data']['reason']}\n"
        from operational_issues import section
        from run_pipeline import REQUIRED_EXPOSITION_ISSUE
        summary += section(self.run, trigger=REQUIRED_EXPOSITION_ISSUE)
        publish(self.run, self.run / "SUMMARY.md", summary.encode())
        for version in sorted({e["version"] for e in active if e["stage"] in ("disposition", "delta", "adjudicate")}):
            if version == ledger["version"] and not ledger["disposition"]:
                continue
            boundary = max(i for i, e in enumerate(active) if e["version"] == version
                           and e["stage"] not in ("invocation", "invocation-start", "export"))
            events = [e for e in active[:boundary+1] if e["version"] <= version]
            old = reduce_events(events, self.run.name)
            archived = summary_text(old, events[-1]["budget"], action)
            archived += reader_reply_summary(folder / f"v{version}", relative_to=folder / f"v{version}")
            if not automatic:
                archived += self.decision_summary(old)
            publish(self.run, folder / f"v{version}/SUMMARY.md", archived.encode())
        changes = {}
        for key, row in ledger["issues"].items():
            for item in row["history"]:
                labels = changes.setdefault(item["event"], {})
                for field, label in (("invalidation", "Reopened"), ("closure", "Independently checked"),
                                     ("applied", "Awaiting independent check"), ("blocker", "Held")):
                    if field in item:
                        labels.setdefault(label, []).append(key)
        entries = []
        starts = {}
        for event in active:
            stage, data = event["stage"], event["data"]
            ids = list(data.get("rows", {}))
            if stage == "adjudicate":
                ids = [f"{r['id']} ({r['decision']})" for r in data["result"]]
            if stage in ("delta", "delta-additional"):
                ids = [r["id"] for r in data["result"]["findings"]]
            if stage == "citations":
                ids = list(data["holds"])
            if stage == "invocation-start":
                starts[event["invocation"]] = event["budget"]["spent"]
            details = data.get("reason") or data.get("status") or data.get("slot", {}).get("error") or ""
            item = (f"## {event['utc']} · {stage}\n\n{event['command']} · v{event['version']} · "
                    f"{ledger['documents'].get(str(event['version']), {}).get('manuscript_sha256', 'no manuscript')}\n\n"
                    f"{details}\n\nChecked or opened: {', '.join(ids) or 'none'}. "
                    f"Calls spent: {event['budget']['spent']}. Left: {event['budget']['left']}.")
            for label, keys in changes.get(event["key"], {}).items():
                item += f"\n\n{label}: {', '.join(keys)}."
            if stage == "invocation":
                used = event["budget"]["spent"] - starts.get(event["invocation"], event["budget"]["spent"])
                item += f"\n\nCalls in this invocation: {used}."
                annotation = contained(self.run, self.run / "review-history/annotations" / (event["invocation"] + ".md"))
                if annotation.is_file():
                    item += "\n\nManual annotation (unverified)\n\n" + annotation.read_text(encoding="utf-8")
            entries.append(item)
        entries.append("Closure requires the recorded passage, enclosing argument, evidence and independent "
                       "verdict to stay bound. See SUMMARY.md for outstanding work. Next action: " + action)
        publish(self.run, self.run / "NOTES.md", NOTES.format(entries="\n\n".join(entries)).encode())


def closure_authority(issue, data, verdict, anchor, document, stage):
    from review_revision import different_model

    ruling = issue.get("ruling", {})
    actor = data.get("actor")
    inputs = data.get("inputs", {})
    if (issue.get("observation_binding") != "manifest-verified" or data.get("binding") != "manifest-verified" or issue.get("ruling_binding") != "manifest-verified"
            or not actor or not issue.get("ruling_actor") or not different_model(actor, issue["ruling_actor"])
            or not verdict.get("reason") or ruling.get("contested") or issue.get("protected", True)
            or anchor.get("binding") != "located" or ruling.get("anchor", {}).get("binding") != "located"
            or any(inputs.get(k) != v for k, v in document["dependencies"].items() if not k.startswith("briefs/"))):
        return None
    authors = document.get("repair_writers", [document.get("reviser_slot", "journal-2")])
    writers = document.get("finding_writers", {}).get(verdict["id"], authors)
    revisers = [document["assignments"].get(slot) for slot in writers]
    if not revisers or not all(r and different_model(actor, r) for r in revisers):
        return None
    if stage.startswith("qualifications-"):
        if verdict.get("confirmed") is True and ruling["decision"] == "qualification" and ruling["quote"] == anchor["quote"]:
            return "qualified", "verbatim qualification"
        return None
    # Only wording can be checked against a manuscript quote alone.
    result = data["result"]
    if (issue["category"] == "C"
            and ruling["decision"] in ("accept", "partly") and verdict.get("resolved") is True
            and verdict.get("qualification") is None and ruling["anchor"]["document_sha256"] != anchor["document_sha256"]
            and data.get("obligations", {}).get(verdict["id"]) == issue["observation"]
            and all(result.get("checks", {}).get(k, {}).get("passed") is True
                    for k in ("statements", "fidelity", "citations", "collateral", "new_claims"))
            and all(e.get("confirmed") is True for e in result.get("edit_verdicts", []))):
        return "fixed", "complete wording observation"
    return None


def reconcile_observations(issues, data, receipt):
    """Keep memberships and disagreements. A link never transfers a verdict."""
    from review_revision import different_model
    if data.get("binding") != "manifest-verified" or not data.get("actor"):
        return
    scope = data.get("reconciliation_scope", {})
    rows = data["result"].get("reconciliations")
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        old, new = row.get("old"), row.get("new")
        inference = row.get("inference")
        if (not isinstance(old, str) or not isinstance(new, str) or old not in issues or new not in issues
                or old not in scope or new not in scope or old.startswith(f"v{receipt['version']}/")
                or not new.startswith(f"v{receipt['version']}/") or row.get("relation") not in ("alias", "split", "contested")
                or not isinstance(inference, str) or not inference.strip() or len(inference) > 2048):
            continue
        members = [issues[old], issues[new]]
        if any(scope[k] != issues[k].get("observation") for k in (old, new)):
            continue
        if any(r.get("observation_binding") != "manifest-verified" or r.get("ruling_binding") != "manifest-verified"
               or r["ruling"]["anchor"]["binding"] != "located" or not different_model(r["ruling_actor"], data["actor"])
               for r in members):
            continue
        for r in members:
            r.setdefault("reconciliations", []).append(dict(receipt, old=old, new=new,
                                                          relation=row["relation"], inference=inference))


def observation_category(classification, observation):
    if classification == "mathematical-error" or observation.lower().startswith("[mathematical-error]"):
        return "A"
    if classification == "style":
        return "C"
    return "unknown"


def reduce_events(events, run):
    issues = {}
    documents = {}
    disposition = {}
    changes = []
    slots = {}
    version = 0
    def issue(key, stage):
        return issues.setdefault(key, dict(id="issue/"+key, origin=stage, status="open", category="unknown",
                                           dependencies="unknown", anchors=[], history=[]))

    def reopen(r, receipt, reason):
        r["status"] = "open"
        r["dependencies"] = "unknown"
        r["history"].append(dict(receipt, invalidation=reason))

    primary_deltas = {}
    # Imports or crash reconciliation may append a parent receipt later. Apply
    # parents first and keep the committed sequence within each version.
    for e in sorted(events, key=lambda event: event["version"]):
        stage, data, v = e["stage"], e["data"], e["version"]
        result = data.get("result")
        receipt = dict(event=e["key"], version=v, stage=stage)
        if stage == "freeze":
            for r in issues.values():
                if r["status"] in ("fixed", "qualified", "owner-decided", "rejected"):
                    # This schema binds the whole argument and all frozen premises.
                    # A changed document requires a fresh independent check.
                    reopen(r, receipt, "new freeze requires revalidation of context, dependencies and authority")
            version = v
            documents[str(v)] = data
            disposition, changes = {}, []
            slots = dict.fromkeys(data["assignments"], "pending")
        elif stage == "rebind":
            for key, row in data["rows"].items():
                r = issues[key]
                r.update(status=row["status"], closure=row["closure"], dependencies=row["dependencies"])
                r["anchors"].append(row["anchor"])
                r["history"].append(dict(receipt, revalidated=row["closure"]["event"]))
        elif stage == "integrity":
            disposition = dict(status="held", blockers=[data["reason"]])
            for r in issues.values():
                reopen(r, receipt, data["reason"])
        elif stage.startswith("reader/"):
            name = stage.split("/")[1]
            slots[name] = data["slot"]["status"]
            for key, row in data["rows"].items():
                r = issue(key, stage)
                r.update(observation=row["observation"], report=row["report"], report_sha256=row["report_sha256"],
                         report_line=row["line"], slot=name, assignment=data["slot"]["engine"],
                         observation_binding=data.get("binding", "unknown"))
                r["anchors"].append(row["anchor"])
                r["history"].append(receipt)
        elif stage == "citations":
            for key, reason in data["holds"].items():
                r = issue(key, stage)
                r.update(observation=reason, category="unknown")
                r["history"].append(receipt)
        elif stage in ("adjudicate", "adjudicate-quote-followup"):
            for row in result:
                r = issue(row["id"], stage)
                r["status"] = "open"
                r["ruling"] = row
                r["anchors"].append(row["anchor"])
                r["history"].append(dict(receipt, ruling=row, actor=data.get("actor")))
                r["protected"] = row["protected"]
                r["ruling_binding"] = data.get("binding")
                if row.get("origin") == "adjudicator":
                    r["observation_binding"] = data.get("binding")
                r["ruling_actor"] = data.get("actor")
                r["assignment"] = r.get("assignment") or data.get("actor")
                r["observation"] = r.get("observation") or row["reason"]
                category = observation_category(row["classification"], r["observation"])
                if category != "unknown":
                    r["category"] = category
                if (row["decision"] == "reject" and not row["protected"] and not row.get("contested")
                        and r.get("observation_binding") == "manifest-verified" and row["anchor"]["binding"] == "located"
                        and data["binding"] == "manifest-verified"):
                    r["dependencies"] = data["inputs"]
                    r["status"] = "rejected"
        elif stage.startswith("scope-check"):
            verdicts = {row["id"]: row for row in result}
            for p in data.get("proposals", []):
                if not stage.endswith("-quote-followup") or p["id"] in verdicts:
                    issue(p["ruling"]["id"], stage)["history"].append(dict(receipt, proposal=p, verdict=verdicts.get(p["id"])))
        elif stage == "delta-quote-followup":
            for row in result:
                r = issue(row["id"], stage)
                r["history"].append(dict(receipt, verdict=row, actor=data.get("actor"), binding=data.get("binding")))
        elif stage in ("revise", "revise-retry") and isinstance(result, list):
            for edit in result:
                if isinstance(edit, dict) and isinstance(edit.get("id"), str):
                    issue(edit["id"], stage)["history"].append(dict(receipt, proposal=edit, actor=data.get("actor")))
        elif stage == "revision-outcome":
            for edit in result.get("applied", []):
                r = issue(edit["id"], stage)
                r["history"].append(dict(receipt, applied=edit))
                r["status"] = "awaiting independent check"
                r["dependencies"] = "unknown"
            for edit in result.get("rejected", []):
                issue(edit.get("ruling") or f"v{v}/revision/{edit['target']}", stage)["history"].append(dict(receipt, rejected=edit))
        elif stage == "statements":
            changes = [r["id"] for r in result.get("edits", []) if r["id"].startswith(f"v{v-1}-v{v}/")]
        elif stage in ("delta", "delta-additional") or stage.startswith("qualifications-"):
            if stage == "delta":
                primary_deltas[v] = {row["id"]: row for row in result["findings"]}
                reconcile_observations(issues, data, receipt)
            for row in result["findings"] if stage in ("delta", "delta-additional") else result:
                r = issue(row["id"], stage)
                r["history"].append(dict(receipt, verdict=row, actor=data.get("actor"), binding=data.get("binding"),
                                         attempt=data.get("attempt"), packet_sha256=data.get("packet_sha256")))
                if stage == "delta-additional" and row.get("resolved"):
                    # Dissent always reopens. A second positive cannot erase a
                    # veto or displace the first independent signature.
                    if (not primary_deltas.get(v, {}).get(row["id"], {}).get("resolved")
                            or r["status"] == "fixed"):
                        continue
                anchor = data.get("positive_anchors", {}).get(row["id"], {})
                authority = closure_authority(r, data, row, anchor, documents[str(v)], stage)
                if authority:
                    r["status"], scope = authority
                    r["dependencies"] = data["inputs"]
                    r["closure"] = dict(receipt, scope=scope, anchor=anchor, signer=data["actor"],
                                         reason=row["reason"], evidence=e["evidence"])
                    r["history"].append(dict(receipt, closure=r["closure"]))
                elif row.get("resolved", row.get("confirmed")) is False:
                    reopen(r, receipt, row.get("reason", "independent check failed"))
                elif r["status"] in ("qualified", "fixed"):
                    reopen(r, receipt, "subsequent verdict requires independent rebinding")
        elif stage == "disposition":
            disposition = result
            for row in result.get("owner_rulings", []):
                r = issue(row["id"], stage)
                r["history"].append(dict(receipt, owner_decision=row))
                if (row["decision"] == "reject" and r.get("ruling_binding") == "manifest-verified"
                        and not r.get("protected", True) and not r["ruling"].get("contested")):
                    if r.get("observation_binding") == "manifest-verified" and r["ruling"]["anchor"]["binding"] == "located":
                        r["status"] = "owner-decided"
                        r["dependencies"] = result["hashes"]
            # Allocate a first-occurrence ID for gate messages lacking an originating ID.
            # Changes in blocker order after an owner decision cannot repurpose one.
            allocated = {r["observation"]: k for k, r in issues.items()
                         if k.startswith(f"v{v}/disposition/check-") and "observation" in r}
            typed = result.get("obligations", [])
            for i, blocker in enumerate(result["blockers"]):
                key = blocker.partition(": ")[0]
                if key not in issues:
                    if blocker not in allocated:
                        allocated[blocker] = f"v{v}/disposition/check-{len(allocated)+1}"
                    key = allocated[blocker]
                    issue(key, stage)["observation"] = blocker
                r = issue(key, stage)
                if r.get("closure"):
                    reopen(r, receipt, blocker)
                else:
                    r["status"] = "open"
                detail = {}
                if i < len(typed) and typed[i]["blocker"] == blocker:
                    detail["obligation"] = typed[i]
                    if typed[i]["category"] != "unknown":
                        r["category"] = typed[i]["category"]
                r["history"].append(dict(receipt, blocker=blocker, **detail))
    return dict(schema=1, run=run, version=version, documents=documents, disposition=disposition,
                changed_blocks=changes, slots=slots, issues=issues)


def summary_text(ledger, budget_info, action):
    d = ledger["disposition"]
    v = ledger["version"]
    pending = [slot for slot, status in ledger["slots"].items() if status != "complete"]
    outstanding = (d["blockers"] if "issues" in d else
                   [f"{k} · {r['status']}" for k, r in ledger["issues"].items()
                    if r["status"] not in ("fixed", "qualified", "rejected", "owner-decided")])
    return SUMMARY.format(version=f"v{v}" if v else "Plan", status=d.get("status", "in progress"),
                          digest=ledger["documents"].get(str(v), {}).get("manuscript_sha256", "pending"),
                          blockers=list_text(d.get("blockers", []) + [f"Pending reader: {s}" for s in pending]),
                          changes=list_text(ledger["changed_blocks"]), fixed=list_text(
                              k for k, r in ledger["issues"].items() if r["status"] == "fixed"),
                          unresolved=list_text(outstanding),
                          decisions=list_text(d.get("owner_rulings", [])), qualifications=list_text(d.get("qualifications", [])),
                          budget=f"Calls spent: {budget_info['spent']}. Left: {budget_info['left']}.", action=action)


@contextmanager
def invocation(run, plan, lock, command, cap=None, *, shadow=False, uncapped=False):
    with lock:
        session = History(run, plan, command, cap, shadow=shadow)
        if uncapped:
            session.cap = None
        # An unpaired start means the process died while it owned this lock.
        starts = {e["invocation"]: e for e in session.events if e["stage"] == "invocation-start"}
        finished = {e["invocation"] for e in session.events if e["stage"] == "invocation"}
        for identifier in sorted(starts.keys() - finished):
            original = session.invocation, session.command
            session.invocation, session.command = identifier, starts[identifier]["command"]
            session.outcome("interrupted", "run lock recovered before an exit was recorded")
            session.invocation, session.command = original
        version = max((e["version"] for e in session.events), default=0)
        session.emit(version, "invocation-start", {}, {}, identity=session.invocation)
        token = ACTIVE.set(session)
        try:
            session.refresh()
            yield session
        except BaseException as error:
            try:
                session.refresh()
            except (PipelineError, OSError, ValueError, KeyError) as integrity:
                version = max(e["version"] for e in session.events)
                session.emit(version, "integrity", {}, dict(reason=str(integrity)), identity=session.invocation)
            finally:
                session.outcome("paused" if isinstance(error, RunPaused) else "failed", str(error))
            raise
        else:
            session.refresh()
            session.outcome("completed")
        finally:
            ACTIVE.reset(token)
