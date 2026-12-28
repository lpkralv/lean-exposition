"""Typeset and verify the frozen release manuscript."""

from collections import Counter
from hashlib import sha256
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

from manuscript_layout import (DAGGER_MARK, EXAMPLE_SETTING, PAPER_CONVENTION_CHECKS, SOURCES_ONLY_DAGGERS, Manuscript, check,
                               formal_language, paper_convention_findings, proof_ends, release_findings,
                               round_limits, substantive, worked_examples)
from review_layout import RELEASE_PREFIXES, blocker, is_waived, numbered, waivers
from review_history import encoded, publish
from run_pipeline import CONCORDANCE, HERE, Job, PipelineError, overlaps, read_record
import front_matter
from packet_prompt import LATEX, with_manifest
from statement_invariance import compare
from reply_policy import decide


class LayoutFindings(PipelineError):
    """Layout issues with their own manuscript coordinates."""


def verify_layout(before, after, limits, *, run=None, waived=(), fields=None, legacy_concordance=False):
    original, candidate = before, after
    if fields:
        from manuscript_layout import latex_source
        front_matter.require(fields, original)
        markdown = front_matter.protected_lines(fields)
        if latex_source(candidate):
            front_matter.require_latex(fields, candidate)
            protected = set(front_matter.latex(fields).values())
        else:
            front_matter.require(fields, candidate)
            protected = markdown
        before = front_matter.without_lines(original, markdown)
        after = front_matter.without_lines(candidate, protected)
    failures = []
    for row in compare(before, after):
        if row.cosmetic:
            decide(run, "layout", "cosmetic", row.category, "Review the terminal period in the typeset statement")
            continue
        line = f"{row.category} {row.change}: " + " → ".join(
            repr(value) for value in (row.before, row.after) if value)
        if row.location:
            print(f"Warning: {line} ({row.location})", file=sys.stderr)
        else:
            failures.append(line)
    from post_gate import preservation_errors
    failures.extend(preservation_errors(before, after, layout=True))
    if failures:
        raise PipelineError("Layout changed protected content:\n" + "\n".join(failures))
    source_findings = list(numbered(release_findings(original, limits)))
    if blockers := [blocker(key, row) for key, row in source_findings if not is_waived(key, row.message, waived)]:
        raise LayoutFindings("Manuscript layout checks failed:\n" + "\n".join(blockers))
    # LaTeX can wrap the approved line or represent its inline code differently.
    allowed = Counter(row.passage for _, row in source_findings)
    blockers = []
    for key, row in numbered(formal_language(candidate, limits)):
        if allowed[row.passage]:
            allowed[row.passage] -= 1
        else:
            blockers.append(blocker(key, row))
    blockers.extend(blocker(key, row) for key, row in numbered(worked_examples(candidate, limits))
                    if not is_waived(key, row.message, waived))
    blockers.extend(blocker(key, row) for key, row in numbered(paper_convention_findings(candidate, limits))
                    if row.check in PAPER_CONVENTION_CHECKS and not is_waived(key, row.message, waived))
    if limits.get(SOURCES_ONLY_DAGGERS):
        source_doc, candidate_doc = Manuscript(original), Manuscript(candidate)
        expected = sum(1 for _ in proof_ends(source_doc))
        actual = sum(1 for _ in proof_ends(candidate_doc))
        if actual != expected:
            blockers.append(f"proof-end: preserve all proof boundaries ({expected} source proofs, {actual} typeset).")
        if len(DAGGER_MARK.findall(source_doc.visible)) != len(DAGGER_MARK.findall(candidate_doc.visible)):
            blockers.append("Preserve each dagger when typesetting the manuscript.")
    if blockers:
        raise LayoutFindings("Candidate layout checks failed:\n" + "\n".join(blockers))
    findings = [row.blocker for row in substantive(check(after, limits, include_release=False, legacy_concordance=legacy_concordance), run, "layout")]
    if findings:
        raise LayoutFindings("Layout checks failed:\n" + "\n".join(findings))


def compile_latex(text, build):
    if not re.search(r"(?m)^\s*\\documentclass\b", text) or not re.search(r"\\end\{document\}\s*$", text):
        raise LayoutFindings("Layout writer must return a complete LaTeX document")
    (build / "paper.tex").write_text(text, encoding="utf-8")
    command = ["pdflatex", "-no-shell-escape", "-interaction=nonstopmode", "-halt-on-error",
               "-file-line-error", "paper.tex"]
    env = dict(os.environ, openin_any="p", openout_any="p", TEXINPUTS=":")
    transcript = []
    for _ in range(2):
        result = subprocess.run(command, cwd=build, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=120, check=False)
        transcript.append(result.stdout)
        if result.returncode:
            raise LayoutFindings("Layout pdfLaTeX compilation failed:\n"
                                + result.stdout.decode(errors="replace")[-2400:])
    pdf = build / "paper.pdf"
    if not pdf.is_file():
        raise PipelineError("Layout pdfLaTeX compilation produced no PDF")
    return pdf.read_bytes(), b"\n".join(transcript)


def brief_for(settings, fields):
    from run_pipeline import TASKS, dagger_template, select_dagger_policy
    brief = select_dagger_policy(dagger_template(TASKS / "layout.md", settings), settings)
    brief += (f"\nThe abstract limit is {settings['abstract_words']} words. "
              f"Each prose paragraph may have at most {settings['paragraph_words']} words. "
              f"Display inline math longer than {settings['inline_math_chars']} characters or containing "
              f"{settings['inline_relations']} or more relations. A section without subsections may have "
              f"at most {settings['section_words']} words.\n")
    if settings.get(EXAMPLE_SETTING):
        brief += ("\nKeep each worked example together. Use a section heading containing Example, "
                  r"a \paragraph{Worked example} lead, or an emphasized lead such as \textbf{Example.} "
                  r"or \emph{Worked example 1.}. "
                  "Keep a run-in example in its own paragraph, any attached displays or tables, "
                  "and at most one following paragraph explaining the result.\n")
    return brief + front_matter.layout_instructions(fields)


def verify_candidate(original, candidate, settings, fields, *, run=None, waived=(), legacy_concordance=False):
    verify_layout(original, candidate, settings, fields=fields, run=run, waived=waived,
                  legacy_concordance=legacy_concordance)


def write_candidate(pipeline, prompt, original, *, concordance=None):
    from release_review import provider_text
    from review_revision import review_attempts

    attempts = review_attempts(pipeline)
    with TemporaryDirectory(prefix="layout-", dir=attempts.packet_directory()) as work:
        folder = Path(work)
        (folder / "manuscript.md").write_text(original, encoding="utf-8")
        roles = {"manuscript.md": "frozen manuscript to typeset"}
        if concordance is not None:
            (folder / CONCORDANCE).write_bytes(concordance)
            roles[CONCORDANCE] = "formal source locations for checking"
            prompt += f"\nUse {CONCORDANCE} for any source-location checks. Keep its contents out of the article.\n"
        prompt = with_manifest(prompt, roles, reply=LATEX, roles=roles)
        job = Job("release-layout", folder, folder, prompt, pipeline.config.settings("writer"),
                  False, (), ())
        login = attempts.admit([job])[job.engine]
        return provider_text(job, folder, prompt, attempts, login, read_files=True).strip() + "\n"


def stage(pipeline, args):
    pipeline.check_blind_path("layout manuscript", args.manuscript)
    original = args.manuscript.read_text(encoding="utf-8")
    out = args.out.resolve()
    pipeline.check_write_path(out)
    if (overlaps(out, pipeline.run_dir.parent)
            or overlaps(out, HERE.parents[1]) or ".git" in out.parts):
        raise PipelineError("Choose a separate layout output directory")

    from review_parking import evidence_root
    root = evidence_root(pipeline.run_dir / "release-review", pipeline.plan)
    rounds = [p for p in root.glob("v*/round.json") if p.parent.name[1:].isdigit()]
    frozen = max(rounds, key=lambda p: int(p.parent.name[1:]), default=None)
    state = read_record(frozen) if frozen else None
    settings = round_limits(pipeline.config.layout_limits, state, plan=pipeline.plan)
    legacy = "concordance" not in (state if state is not None else pipeline.plan)
    waived = ()
    side = None
    if frozen and original == (frozen.parent / "inputs/manuscript.md").read_text(encoding="utf-8"):
        from release_review import frozen_concordance
        waived = waivers(frozen.parent, include_current=True)
        side = frozen_concordance(frozen.parent, state)
    elif pipeline.plan.get("concordance"):
        side = pipeline.manuscript_concordance(args.manuscript, "layout manuscript")
    concordance = side.read_bytes() if side else None
    fields = pipeline.config.front_matter
    prompt = brief_for(settings, fields)
    out.mkdir(parents=True, exist_ok=True)
    if concordance is not None:
        prompt += f"\nRead {CONCORDANCE} for source locations. Keep them out of the article.\n"
        publish(out, out / CONCORDANCE, concordance, immutable=True)
    publish(out, out / "LAYOUT-BRIEF.md",
            (prompt + "\n## Manuscript\n\n" + original).encode(), immutable=True)
    if args.check:
        pipeline.check_blind_path("layout candidate", args.check)
        verify_candidate(original, args.check.read_text(encoding="utf-8"), settings, fields, waived=waived, legacy_concordance=legacy)
        print("Statement, formula, citation pinpoint and layout checks passed.")
    if args.write:
        if any((out / name).exists() for name in ("paper.tex", "paper.pdf", "pdflatex.log")):
            raise PipelineError("Choose a new layout output directory for another writer pass")
        candidate = write_candidate(pipeline, prompt, original, concordance=concordance)
        verify_candidate(original, candidate, settings, fields, waived=waived, legacy_concordance=legacy)
        with TemporaryDirectory(prefix="layout-") as work:
            pdf, log = compile_latex(candidate, Path(work))
        publish(out, out / "paper.tex", candidate.encode(), immutable=True)
        publish(out, out / "paper.pdf", pdf, immutable=True)
        publish(out, out / "pdflatex.log", log, immutable=True)
        print(f"Layout checked and compiled: {out / 'paper.pdf'}")
    else:
        print(f"Layout brief: {out / 'LAYOUT-BRIEF.md'}")


PENDING = "Release layout pending for this manuscript"
ARTIFACTS = ("paper.tex", "paper.pdf", "pdflatex.log")
RECEIPT = "layout-check.json"


def evidence_directory(root, state, pointer):
    settings = sha256(encoded(state["layout_limits"])).hexdigest()[:12]
    suffix = f"-{digest}" if (digest := state.get("concordance_layout_sha256")) else ""
    return root / f"layout-{pointer['manuscript_sha256']}-{settings}{suffix}"


def gate(root, state, pointer, *, bind=False):
    """Apply the layout requirement to this exact reviewed manuscript."""
    policy = state.get("release_layout")
    if policy is None:
        return pointer  # Historical replay.
    previous = pointer.get("layout")
    blockers = [b for b in pointer["blockers"] if b != PENDING]
    hashes = dict(pointer["hashes"])
    layout = {"status": "skipped", "flag": "--skip-layout"}
    if policy != "skipped":
        folder = evidence_directory(root, state, pointer)
        paths = [folder / name for name in ARTIFACTS]
        if state.get("concordance"):
            paths.append(folder / CONCORDANCE)
        names = [str(path.relative_to(root)) for path in paths]
        layout = {"status": "pending"}
        if (bind and folder.exists()) or (previous and previous.get("status") == "passed"):
            receipt = folder / RECEIPT
            if any(path.resolve() != path or not path.is_file() for path in [*paths, receipt]):
                raise PipelineError("Missing or linked release layout evidence")
            data = [path.read_bytes() for path in paths]
            digests = dict(zip(names, (sha256(raw).hexdigest() for raw in data)))
            if state.get("concordance") and digests[names[-1]] != state["hashes"][CONCORDANCE]:
                raise PipelineError("Layout concordance differs from frozen evidence")
            layout = {"status": "passed", "manuscript_sha256": pointer["manuscript_sha256"],
                      "statement_invariance": "passed", "artifacts": dict(digests)}
            if state.get("auto_review"):
                verdict_path = folder / "abstract-verdict.json"
                result = read_record(verdict_path)
                if (verdict_path.resolve() != verdict_path
                        or result.get("result", {}).get("abstract", {}).get("verdict") != "verified"
                        or result.get("packet", {}).get("inputs", {}).get("layout.tex") != digests[names[0]]
                        or result["packet"]["inputs"].get("manuscript.md") != pointer["manuscript_sha256"]):
                    raise PipelineError("Missing abstract verification for the compiled layout")
                layout["abstract_verdict_sha256"] = sha256(verdict_path.read_bytes()).hexdigest()
                digests[str(verdict_path.relative_to(root))] = layout["abstract_verdict_sha256"]
            if read_record(receipt) != layout:
                raise PipelineError("Release layout artifacts differ from their verified compilation")
            digests[receipt.relative_to(root).as_posix()] = sha256(receipt.read_bytes()).hexdigest()
            if not bind and any(hashes.get(name) != digest for name, digest in digests.items()):
                raise PipelineError("Release layout evidence differs from the disposition")
            if not data[1].startswith(b"%PDF-") or not data[2]:
                raise PipelineError("Incomplete release layout compilation")
            original = (root / pointer["manuscript"]).read_text(encoding="utf-8")
            directory = root / f"v{pointer['version']}"
            verify_candidate(original, data[0].decode(), state["layout_limits"], state.get("front_matter"),
                             waived=waivers(directory, include_current=True),
                             legacy_concordance="concordance" not in state)
            hashes.update(digests)
        elif not blockers:
            blockers.append(PENDING)
    if layout["status"] == "passed":
        blockers = [b for b in blockers if b.startswith(RELEASE_PREFIXES) or not b.startswith("layout/")
                    or b.partition(": ")[0] in state.get("repair_holds", {})]
    status = "held" if blockers or pointer.get("owner_items") else "ready for owner"
    result = dict(pointer, status=status, blockers=blockers, hashes=hashes, layout=layout)
    if "obligations" in pointer:
        from review_parking import reconcile
        result["obligations"] = reconcile(pointer["obligations"], blockers)
    return result


def finish_review(pipeline, supplied):
    from review_parking import evidence_root
    from review_revision import checked_disposition, save_disposition

    with pipeline.run_lock():
        root = evidence_root(pipeline.run_dir / "release-review", pipeline.plan)
        pointer = checked_disposition(root)
        if (not pointer or pointer.get("layout", {}).get("status") != "pending"
                or any(b != PENDING and (not b.startswith("layout/") or b.startswith(RELEASE_PREFIXES))
                       for b in pointer["blockers"])):
            if supplied:
                raise PipelineError("--layout requires a manuscript held only for release layout")
            return
        directory = root / f"v{pointer['version']}"
        state = read_record(directory / "round.json")
        folder = evidence_directory(root, state, pointer)
        if not folder.exists():
            original = (root / pointer["manuscript"]).read_text(encoding="utf-8")
            from release_review import frozen_concordance
            side = frozen_concordance(directory, state)
            concordance = side.read_bytes() if side else None
            limits = state["layout_limits"]
            fields = state.get("front_matter")
            verdict_path = None
            if supplied:
                pipeline.check_blind_path("release layout", supplied)
                candidate = supplied.read_text(encoding="utf-8")
            if state.get("auto_review"):
                from auto_release import layout_candidate
                candidate, verdict_path = layout_candidate(pipeline, directory, state, brief_for(limits, fields),
                                                           candidate if supplied else None)
            elif not supplied:
                candidate = write_candidate(pipeline, brief_for(limits, fields), original, concordance=concordance)
            verify_candidate(original, candidate, limits, fields, run=pipeline.run_dir,
                             waived=waivers(directory, include_current=True),
                             legacy_concordance="concordance" not in state)
            with TemporaryDirectory(prefix=".layout-", dir=root) as temporary:
                build = Path(temporary)
                pdf, log = compile_latex(candidate, build)
                staged = build / "evidence"
                staged.mkdir()
                artifacts = {}
                for name, data in zip(ARTIFACTS, (candidate.encode(), pdf, log)):
                    publish(staged, staged / name, data, immutable=True)
                    artifacts[str((folder / name).relative_to(root))] = sha256(data).hexdigest()
                if concordance is not None:
                    publish(staged, staged / CONCORDANCE, concordance, immutable=True)
                    artifacts[str((folder / CONCORDANCE).relative_to(root))] = sha256(concordance).hexdigest()
                receipt = dict(status="passed", manuscript_sha256=pointer["manuscript_sha256"],
                               statement_invariance="passed", artifacts=artifacts)
                if verdict_path:
                    verdict = verdict_path.read_bytes()
                    publish(staged, staged / "abstract-verdict.json", verdict, immutable=True)
                    receipt["abstract_verdict_sha256"] = sha256(verdict).hexdigest()
                publish(staged, staged / RECEIPT, encoded(receipt), immutable=True)
                staged.rename(folder)
        save_disposition(root, directory, gate(root, state, pointer, bind=True))
