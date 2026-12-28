"""One normal editorial pass for paragraph breaks after citation review."""

from dataclasses import asdict

from manuscript_layout import candidate_findings, Manuscript
from model_config import PipelineError
from model_json import manuscript_edit_error
from review_revision import editorial, review_attempts, ValidationFailure
from run_pipeline import paragraphs
from review_history import encoded, publish


def findings_for(draft, limits):
    return [row for row in candidate_findings(draft, limits) if row.check == "paragraph"]


def repair(pipeline, draft, limits):
    findings = findings_for(draft, limits)
    if not findings:
        return draft
    positions = {row.line for row in findings}
    spans = {draft.count("\n", 0, a) + 1: (a, b) for a, b in paragraphs(draft)
             if draft.count("\n", 0, a) + 1 in positions}
    # The layout diagnostic may start partway through a Markdown block.
    if positions != spans.keys():
        return draft
    hook = pipeline.run_dir / "auto" / "pre-credits-repair"
    hook.mkdir(parents=True, exist_ok=True)
    manuscript = hook / "manuscript.md"
    requests = hook / "findings.json"
    publish(pipeline.run_dir, manuscript, draft.encode())
    publish(pipeline.run_dir, requests, encoded([dict(line=row.line, message=row.message) for row in findings]))
    engine = pipeline.config.settings("gatefix")
    state = dict(version=0, review_policy=7, slots={"editor": {"engine": asdict(engine)}})
    attempts = review_attempts(pipeline)
    attempts.retry_validation = True

    def validate(rows):
        if not isinstance(rows, list) or not all(isinstance(r, dict) and
                                                  set(r) == {"line", "paragraph"} and
                                                  type(r["line"]) is int and isinstance(r["paragraph"], str)
                                                  for r in rows):
            raise PipelineError("Return a list of line and paragraph pairs.")
        edits = {row["line"]: row["paragraph"].strip("\n") for row in rows}
        if len(rows) != len(edits) or edits.keys() != spans.keys():
            raise PipelineError("Return one replacement paragraph for each listed line.")
        candidate = draft
        for line, (start, end) in sorted(spans.items(), reverse=True):
            update = edits[line]
            if error := manuscript_edit_error(draft, update, (start, end)):
                raise PipelineError(f"Line {line}: {error}")
            if draft[start:end].split() != update.split():
                raise PipelineError(f"Line {line} changed wording. Add paragraph breaks only.")
            old = Manuscript(draft[start:end])
            new = Manuscript(update)
            if [(m.body, m.inline) for m in old.math] != [(m.body, m.inline) for m in new.math]:
                raise PipelineError(f"Line {line} changed a formula.")
            if any(row.check == "paragraph" for row in candidate_findings(update, limits)):
                raise PipelineError(f"Line {line} still exceeds the paragraph word limit.")
            candidate = candidate[:start] + update + candidate[end:]
        return candidate

    prompt = ("Split the overlong paragraphs listed in findings.json at natural sentence boundaries. "
              "Keep every word, citation, formula and Markdown label. Use a blank line for each paragraph break. "
              "For each finding return an object with line and paragraph. Line is the original starting line, "
              "and paragraph contains the full replacement including the new paragraph breaks.")
    try:
        rows = editorial(hook, state, attempts, "draft-layout-repair", "editor", prompt,
                         {"manuscript.md": manuscript, "findings.json": requests}, validate, {"line", "paragraph"})
    except ValidationFailure as error:
        from operational_issues import record
        record(pipeline.run_dir, "Unreadable layout repair", error)
        return draft
    return validate(rows)
