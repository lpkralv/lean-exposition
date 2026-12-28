"""Package a portable run without rendering or changing the reviewed manuscript."""

from html import unescape
import hmac
import ipaddress
import os
import sys
import json
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

import owner_decisions as owner
from attempts import FAKE_LEDGER
from bundle import LEFTOVER_RE, MANIFEST, sha256, write_bundle
from release_review import CITATIONS, DEFAULT_CREDITS_HEADING, expected_slots, manuscript_credits, report_matches_manuscript
from review_revision import checked_disposition
from run_pipeline import AXIOM_LOG, CONCORDANCE, HERE, PipelineError, overlaps, read_record


def encoded(record):
    return (json.dumps(record, indent=2, ensure_ascii=False) + "\n").encode()


def checked_bytes(path, root, digest=None):
    if not path.is_relative_to(root) or path.resolve() != path or not path.is_file():
        raise PipelineError(f"Missing or linked export input: {path}")
    data = path.read_bytes()
    if digest is not None and sha256(data) != digest:
        raise PipelineError(f"SHA-256 mismatch: {path}")
    return data


# Access to an arbitrary repository or sharing link cannot be inferred from its host.
LINK = re.compile(r"""(?:\b[a-z][a-z0-9+.-]*://|(?<![:/\w])//(?=[\w\[])|\bmailto:|\bgit@)[^\s<>{}"'`\]]+""", re.I)
SECRET = re.compile(r"-----BEGIN [\w ]*PRIVATE KEY-----|\b(?:sk-[\w-]{16,}|gh[pousr]_[\w]{16,}|"
                    r"github_pat_\w+|AKIA[A-Z0-9]{16})\b|(?:api[_-]?key|access_token)[\"']?\s*[:=]\s*[\"']?\S+", re.I)


EMAIL = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+", re.I)


def public_url(url, approved):
    if url.lower().startswith("mailto:"):
        return url in approved and EMAIL.fullmatch(url[7:]) is not None
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme not in {"https", "http"} or parsed.username is not None or not host
            or "." not in host or host.endswith((".internal", ".local", ".localhost", ".lan"))
            or re.search(r"(?:^|[./_-])(?:private|intranet)(?:[./_?-]|$)", unquote(url), re.I)
            or re.search(r"[?&](?:[^=&]*(?:token|signature|credential)|key|password|auth)=", url, re.I)):
        return False
    try:
        if not ipaddress.ip_address(host).is_global:
            return False
    except ValueError:
        pass
    return url in approved or (parsed.netloc == host and not parsed.query and (
        host == "doi.org" and re.fullmatch(r"/10\.\d{4,9}/[^\s]+", parsed.path)
        or host == "arxiv.org" and re.fullmatch(r"/(?:abs|pdf)/[\w./-]+", parsed.path)))


def inspect_public(out, approved, private):
    for name, data in out.items():
        if name == "layout/paper.pdf":
            continue  # The public text is inspected in paper.tex.
        content = data.decode("utf-8")
        if name.endswith(".json"):
            # Inspect decoded strings as well (escaped slashes and Unicode in JSON).
            content = json.dumps(json.loads(content), ensure_ascii=False)
        content = unescape(content)
        for email in EMAIL.findall(content):
            contact = "mailto:" + email
            if contact not in approved or contact in private:
                raise PipelineError(f"Unconfirmed public email contact in {name}")
        for match in LINK.finditer(content):
            url = match[0].rstrip(".,;:!)")
            if any(url.startswith(link) for link in private) or not public_url(url, approved):
                line = content.count("\n", 0, match.start()) + 1
                raise PipelineError(f"Private or unconfirmed public URL in {name} at line {line}")
        if "\0" in content or SECRET.search(content) or LEFTOVER_RE.search(content):
            raise PipelineError(f"Suspect local path, private text or credential in {name}")


def generation_release_root(root, pointer):
    if root.name.startswith("review-evidence-") or pointer.get("evidence_generation") or (root / "active-evidence.json").exists():
        from review_parking import evidence_root
        active = evidence_root(root.parent / "release-review", read_record(root.parent / "plan.json"))
        if pointer != checked_disposition(active) or pointer["status"] != "ready for owner" or pointer["blockers"]:
            raise PipelineError("Release requires the checked active evidence generation")
        return active
    return root


def require_current_release(root, pointer):
    from auto_release import publication_choices_pending, unconfirmed_preferences
    from portable_cli import FEATURES
    from release_review import REVIEW_POLICY, settling
    for number in range(1, pointer["version"] + 1):
        state = read_record(root / f"v{number}/round.json")
        workflow = state.get("review_workflow", {})
        if (state.get("review_policy") != (7 if settling.enabled(state) else REVIEW_POLICY) or state.get("findings_format") != 2
                or set(workflow.get("features", [])) != set(FEATURES)
                or ("max_rounds" not in workflow and not settling.converging(state))):
            raise PipelineError("Historical evidence is ineligible for current release. Review under a new plan.")
    if pointer != checked_disposition(root) or pointer["status"] != "ready for owner" or pointer["blockers"]:
        raise PipelineError("Current evidence holds release")
    if pending := unconfirmed_preferences(root.parent):
        raise PipelineError("Owner confirmation required for publication preferences: " + ", ".join(sorted(pending)))
    if pending := publication_choices_pending(root.parent, state):
        raise PipelineError("Confirmed publication preferences need repairs and review: " + ", ".join(sorted(pending)))
    if pointer.get("layout", {}).get("status") not in {"passed", "skipped"}:
        raise PipelineError("Release requires a verified layout or a recorded --skip-layout opt-out")


def release_files(root, pointer):
    """Only public review artifacts enter the bundle. Verify private evidence in place."""
    root = generation_release_root(root, pointer)
    require_current_release(root, pointer)
    hashes = pointer["hashes"]
    out = {}

    def take(name):
        if name not in hashes:
            raise PipelineError(f"Missing reviewed evidence digest: {name}")
        data = checked_bytes(root / name, root, hashes[name])
        out["review/" + name] = data
        return data

    previous = None
    external = False
    for number in range(1, pointer["version"] + 1):
        prefix = f"v{number}/"
        state = json.loads(take(prefix + "round.json"))
        if state.get("provenance", {}).get("type") == "external":
            external = True
            # The owner-approved disposition identifies the original, private round record.
            del out["review/" + prefix + "round.json"]
            del state["provenance"]["path"]
            out["review/" + prefix + "round-public.json"] = encoded(state)
        inputs = state["hashes"]
        assignments = expected_slots(inputs)
        if (state["version"] != number or state["round"] != number
                or state.get("parent_sha256") != previous
                or state["manuscript_sha256"] != inputs["manuscript.md"]
                or set(state["slots"]) != set(assignments)):
            raise PipelineError(f"Incomplete or mismatched review round v{number}")
        previous = state["manuscript_sha256"]
        for name, digest in inputs.items():
            if hashes.get(prefix + "inputs/" + name) != digest:
                raise PipelineError(f"Missing or inconsistent review evidence in v{number}: {name}")
        for slot, role in assignments.items():
            name = prefix + slot + "/report.md"
            reader = state["slots"][slot]
            if (reader["role"] != role or reader["status"] != "complete" or reader.get("unavailable")
                    or sha256(report := take(name)) != reader["report_sha256"]
                    or not report_matches_manuscript(report, state["manuscript_sha256"])):
                raise PipelineError(f"Incomplete reviewer record: {name}")
        for name in ("findings.json", "CONSOLIDATED.md", "ADJUDICATION.md", "inputs/manuscript.md",
                     "inputs/evidence/coverage.json",
                     "inputs/evidence/PROVENANCE.md", f"inputs/evidence/{AXIOM_LOG}"):
            take(prefix + name)
        if CONCORDANCE in inputs:
            take(prefix + "inputs/" + CONCORDANCE)
        if state.get("review_policy", 0) >= 2:
            take(prefix + "inputs/" + CITATIONS)
        if prefix + "disposition.json" in hashes:
            take(prefix + "disposition.json")
        if not external or "citations-final.md" in inputs:
            take(prefix + "inputs/citations-final.md")
        if "evidence/route.json" in inputs or (not external and state["main_theorem"]):
            take(prefix + "inputs/evidence/route.json")
        if number > 1:
            take(prefix + "statements.json")
            take(prefix + "DELTA.md")
    if state.get("settling_policy") == 7:
        out["CITATION-NOTE.md"] = take(prefix + "CITATION-NOTE.md")
    manuscript = out["review/" + pointer["manuscript"]]
    from front_matter import citation_text
    from review_layout import report_preflight, review_admission_errors, waivers
    report_preflight(("Checking and formal language", review_admission_errors(
        citation_text(manuscript.decode(), state.get("front_matter")), state.get("layout_limits", {}),
        waivers(root / f"v{pointer['version']}", include_current=True))))
    out["CREDITS.md"] = manuscript_credits(manuscript, state.get("credits_heading", DEFAULT_CREDITS_HEADING))
    return out


def approval_target(root, pointer):
    root = generation_release_root(root, pointer)
    folder = root / f"v{pointer['version']}"
    disposition = checked_bytes(folder / "disposition.json", root)
    if json.loads(disposition) != pointer:
        raise PipelineError("Review disposition changed during export")
    identity = dict(version=pointer["version"], manuscript_sha256=pointer["manuscript_sha256"],
                    disposition_sha256=sha256(disposition))
    path = folder / "owner-approval.json"
    return path, identity, disposition


def approval_signature(run, path, record, *, create=False):
    """Bind the private decision, including licence and links, to its frozen location."""
    from review_history import contained, publish
    key = contained(run, run / ".approval-key")
    if create and not key.exists():
        publish(run, key, os.urandom(32), immutable=True)
    if not key.is_file():
        return None
    message = json.dumps([run.name, str(path.relative_to(run)), record],
                         ensure_ascii=False, sort_keys=True).encode()
    return hmac.digest(checked_bytes(key, run), message, "sha256").hex()


def approve_release(pipeline, args):
    from release_review import reader_reply_summary
    from review_history import publish
    if (pipeline.run_dir / FAKE_LEDGER).exists():
        raise PipelineError("Synthetic rehearsal results cannot be approved for release")
    from review_parking import evidence_root
    root = evidence_root(pipeline.run_dir / "release-review", pipeline.plan)
    pointer = checked_disposition(root)
    if not pointer or pointer["status"] != "ready for owner" or pointer["blockers"]:
        raise PipelineError("A ready disposition is required for release approval")
    path, identity, _ = approval_target(root, pointer)
    if identity != dict(version=args.version, manuscript_sha256=args.sha256, disposition_sha256=args.disposition_sha256):
        raise PipelineError("Owner approval names a different manuscript or disposition")
    if not sys.stdin.isatty() or any(os.environ.get(k) for k in ("LEAN_EXPOSITION_AGENT", "CLAUDECODE", "CODEX_THREAD_ID")):
        raise PipelineError("Owner approval requires an interactive terminal outside an agent session")
    release_files(root, pointer)
    if summary := reader_reply_summary(path.parent):
        print(summary, end="", flush=True)
    short = identity["disposition_sha256"][:12]
    if input(f"Retype disposition digest {short} to approve this release: ").strip() != short:
        raise PipelineError("Disposition digest confirmation differs")
    record = dict(identity, owner_approved=True, public_urls=args.public_url, output_license=args.output_license)
    record["signature"] = approval_signature(pipeline.run_dir, path, record, create=True)
    publish(pipeline.run_dir, path, encoded(record))
    print(f"Owner approval recorded in {path}")


def owner_decision(root, pointer):
    path, identity, disposition = approval_target(root, pointer)
    if not path.exists():
        raise PipelineError("Missing owner approval. Ask the owner to run approve-release.")
    try:
        record = json.loads(checked_bytes(path, path.parent))
    except (UnicodeDecodeError, ValueError) as error:
        raise PipelineError(f"Unreadable owner approval: {path}") from error
    if (not isinstance(record, dict) or record.get("owner_approved") is not True or type(record.get("version")) is not int
            or any(record.get(k) != v for k, v in identity.items())):
        raise PipelineError(f"Missing or stale owner approval: {path}")
    signature = record.pop("signature", None)
    expected = approval_signature(path.parents[2], path, record)
    if not expected or not isinstance(signature, str) or signature != expected:
        # Explain historical ineligibility before asking the owner to sign again.
        require_current_release(root, pointer)
        raise PipelineError(f"Missing or stale owner approval. Ask the owner to run approve-release: {path}")
    urls = record.get("public_urls", [])
    output_license = record.get("output_license")
    if not isinstance(urls, list) or not all(isinstance(u, str) for u in urls):
        raise PipelineError(f"Invalid public_urls in {path}")
    if output_license is not None and not isinstance(output_license, str):
        raise PipelineError(f"Invalid output_license in {path}")
    return dict(identity, owner_approved=True, output_license=output_license), urls, disposition


def export_bundle(pipeline, args):
    run = pipeline.run_dir
    if args.purpose == "release" and (run / FAKE_LEDGER).exists():
        raise PipelineError("Synthetic rehearsal results cannot be exported for release")
    root = run / "release-review"
    from review_parking import evidence_root
    root = evidence_root(root, pipeline.plan)
    if root.is_symlink():
        raise PipelineError(f"Linked review directory: {root}")
    dest = args.dest.absolute()
    pipeline.check_write_path(dest)
    if (overlaps(dest, run.parent) or overlaps(dest, HERE.parents[1]) or ".git" in dest.resolve().parts
            or dest.is_symlink()):
        raise PipelineError(f"Choose a separate bundle directory: {dest}")
    pointer = checked_disposition(root)
    release = args.purpose == "release"
    out, urls = {}, args.public_url
    if release:
        if urls:
            raise PipelineError("For release, the owner records verified public URLs in owner-approval.json")
        if not pointer or pointer["status"] != "ready for owner" or pointer["blockers"] != []:
            reasons = "; ".join(pointer["blockers"]) if pointer else "Review pending"
            raise PipelineError(f"Release requires a completed review ready for owner approval. {reasons}")
        if args.version is not None and args.version != pointer["version"]:
            raise PipelineError("Requested version differs from current reviewed version")
        decision, urls, disposition = owner_decision(root, pointer)
        out = release_files(root, pointer)
        manuscript = out["review/" + pointer["manuscript"]]
        version = pointer["version"]
        if (name := f"review/v{version}/inputs/{CONCORDANCE}") in out:
            out[CONCORDANCE] = out[name]
        out["review/current.json"] = disposition
        out["owner-approval.json"] = encoded(decision)
        layout = pointer["layout"]
        state = read_record(root / f"v{version}/round.json")
        if layout["status"] == "passed":
            from layout_stage import ARTIFACTS, evidence_directory
            folder = evidence_directory(root, state, pointer)
            for name in (*ARTIFACTS[:2], *((CONCORDANCE,) if state.get("concordance") else ())):
                source = folder / name
                out["layout/" + name] = checked_bytes(source, root, layout["artifacts"][str(source.relative_to(root))])
        out["BUILD-RECORD.json"] = encoded(dict(root=state["root"], lean_revision=state["lean_revision"],
                                                manuscript_sha256=pointer["manuscript_sha256"], layout=layout))
        cleanup = run / "CLEANUP.md"
        if cleanup.is_file():
            out["RELEASE-NOTES.md"] = checked_bytes(cleanup, run)
        status = "Owner-approved release"
        status += ("\n\nVerified layout: layout/paper.pdf." if layout["status"] == "passed"
                   else "\n\nRelease layout skipped by explicit `--skip-layout` opt-out.")
    else:
        rounds = [int(p.name[1:]) for p in root.glob("v*") if re.fullmatch(r"v[1-9]\d*", p.name)]
        version = args.version if args.version is not None else max(rounds, default=None)
        if version is None:
            credits = pipeline.config.folder("credits")
            record = read_record(credits / "step-manifest.json")
            if record.get("execution", {}).get("status") != "ok" or (credits / ".incomplete").exists():
                raise PipelineError("Complete the credited draft before exporting a reading copy")
            manuscript = checked_bytes(credits / "assembled.md", run)
            if side := record.get("concordance"):
                out[CONCORDANCE] = checked_bytes(credits / CONCORDANCE, run, side["sha256"])
            gate = pipeline.gate_status()
            status = f"Draft reading copy. Internal gate {gate.get('verdict', 'unknown')}. Release review pending."
        else:
            directory = root / f"v{version}"
            state = json.loads(checked_bytes(directory / "round.json", run))
            if state["version"] != version or not re.fullmatch("[0-9a-f]{64}", str(state["manuscript_sha256"])):
                raise PipelineError(f"Invalid frozen version or digest in {directory}")
            manuscript = checked_bytes(directory / "inputs/manuscript.md", run, state["manuscript_sha256"])
            if CONCORDANCE in state["hashes"]:
                out[CONCORDANCE] = checked_bytes(directory / "inputs" / CONCORDANCE, run, state["hashes"][CONCORDANCE])
            if state.get("settling_policy") == 7 and CITATIONS in state["hashes"]:
                from review_settling import citation_note
                ledger = json.loads(checked_bytes(directory / "inputs" / CITATIONS, run, state["hashes"][CITATIONS]))
                accepted = read_record(directory / "disposition.json").get("accepted", [])
                out["CITATION-NOTE.md"] = citation_note(ledger["citations"], state.get("auto_review"), accepted).encode()
            status = "Draft reading copy. Release review pending."
            if gate := state.get("internal_gate"):
                status += f" Internal gate {gate.get('verdict', 'unknown')} ({gate.get('status', 'unknown')})."
            if rounds and version < max(rounds):
                status = f"Draft reading copy. Superseded by v{max(rounds)}."
            if pointer and version == pointer["version"]:
                status = "Draft reading copy. Release review " + pointer["status"] + "."
                status += "".join("\n- " + reason for reason in pointer["blockers"])
    if pointer and version == pointer["version"] and pointer.get("qualifications"):
        notes = [q for q in pointer["qualifications"] if "CITATION-NOTE.md" not in out or not q.startswith("citation/")]
        if notes:
            status += "\n\n## Qualifications\n\n" + "\n".join("- " + q for q in notes)
    if "CITATION-NOTE.md" in out:
        status += "\n\nSee CITATION-NOTE.md for the source-access qualifications."
    if owner.enabled(pipeline.plan):
        inputs = root / f"v{version}/inputs" if version else None
        state = read_record(inputs.parent / "round.json") if inputs else pipeline.plan
        owner.enforce(owner.load(run, state["owner_decisions"]), manuscript, inputs,
                      state.get("credits_heading", DEFAULT_CREDITS_HEADING))
    digest = sha256(manuscript)
    if args.sha256 is not None and digest != args.sha256:
        raise PipelineError("Requested SHA-256 differs from the selected manuscript")
    if version is not None and (release or getattr(args, "check_layout", None)):
        from review_layout import release_blockers, waivers
        waived = waivers(root / f"v{version}", include_current=True)
        if release and (blockers := release_blockers(manuscript.decode(), state.get("layout_limits", {}), waived)):
            raise PipelineError("Release layout checks failed:\n" + "\n".join(blockers))
    else:
        waived = ()
    if layout := getattr(args, "check_layout", None):
        from layout_stage import verify_candidate
        from manuscript_layout import round_limits
        pipeline.check_blind_path("export layout", layout)
        settings = round_limits(pipeline.config.layout_limits, state if version is not None else None,
                                plan=pipeline.plan)
        verify_candidate(manuscript.decode(), layout.read_text(encoding="utf-8"), settings,
                         pipeline.config.front_matter, waived=waived,
                         legacy_concordance="concordance" not in (state if version is not None else pipeline.plan))
    if CONCORDANCE in out:
        status += f"\n\nFormal source locations are in {CONCORDANCE}."
    if version is not None:
        from review_settling import accepting, issues_md, not_converging
        if release or accepting(state) or (run / "editorial-issues.jsonl").exists():
            reviewed = pointer if pointer and version == pointer["version"] else read_record(root / f"v{version}/disposition.json")
            reviewed = reviewed or dict(version=version, manuscript=f"v{version}/inputs/manuscript.md")
            out["ISSUES.md"] = issues_md(root, reviewed, not_converging(root, version, reviewed)).encode()
            if "layout/paper.pdf" in out:
                out["layout/ISSUES.md"] = out["ISSUES.md"]
    elif (run / "ISSUES.md").is_file():
        out["ISSUES.md"] = checked_bytes(run / "ISSUES.md", run)
    out["exposition.md"] = manuscript
    label = f"v{version}" if version is not None else "credited draft"
    out["README.md"] = (f"# {pipeline.plan['root']}\n\n{status}\n\nManuscript: exposition.md ({label})\n\n"
                        f"SHA-256: {digest}\n\nVerify this directory with `shasum -a 256 -c {MANIFEST}`.\n"
                        + ("\nSee review/current.json for the review disposition and owner-approval.json "
                           "for the decision on those bytes. Each review/v*/ directory contains the "
                           "manuscript, reports and rulings for that round.\n" if release else "")).encode()
    accounts = pipeline.config.standing.accounts if pipeline.config.standing else []
    public = {account["url"] for account in accounts if account["access"] == "public"}
    private = {account["url"] for account in accounts if account["access"] == "private"}
    inspect_public(out, public.union(urls), private)
    write_bundle(dest, out, args.replace, exact=release)
    if "review_workflow" in pipeline.plan:
        from review_history import ACTIVE
        if session := ACTIVE.get():
            session.emit(version or 0, "export", {}, dict(purpose=args.purpose, version=version,
                         manuscript_sha256=digest, manifest_sha256=sha256((dest / MANIFEST).read_bytes()),
                         result="published"), identity=session.invocation)
            session.render()
    print(f"{status}\n{label}: {dest / 'exposition.md'}\nSHA-256: {digest}\nREADME: {dest / 'README.md'}"
          f"\nManifest: {dest / MANIFEST}")
