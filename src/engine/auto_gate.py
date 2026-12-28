"""Terminal draft gate. Only patches anchored in the last readers' obligations are eligible."""
import re

from model_json import manuscript_edit_error
from text_match import AnchorResolver
from run_pipeline import (FORMAL_GATE_FINDING, LAYOUT_GATE_FINDING, ROUTE_FINDING, PipelineError,
                          gate_assessment, gate_open_findings)


def needs_gate_repair(key, severity):
    return severity == "MATH-FIX" or (
        severity == "BLOCKING" and key.rsplit("/", 1)[-1].startswith(
            (ROUTE_FINDING, FORMAL_GATE_FINDING, LAYOUT_GATE_FINDING)))


def obligations(panel, reports):
    items = {}
    for assessment in panel.values():
        for key, severity in assessment["open_findings"].items():
            if severity == "MATH-ERROR":
                raise PipelineError(f"MATH-ERROR in {key}. The tool cannot certify the root proof.")
            if not needs_gate_repair(key, severity):
                continue
            number, origin, ident = key.split("/")
            resolution = assessment.get("resolutions", {}).get(key, {})
            if (resolution and resolution["evidence"].strip() != "no row"
                    and (severity == "MATH-FIX" or "Draft sentence: " in resolution["evidence"])):
                evidence = resolution["evidence"]
                quotation = re.search(r"Draft sentence: (.+)$", evidence)
                correction = re.search(r'Use [“"](.+?)[”"]', evidence)
            else:
                report = reports[number, origin]
                heading = re.search(rf"(?im)^(?:#+\s*)?Finding {re.escape(ident)}:\s*{severity}\s*$", report)
                if not heading:
                    raise PipelineError(f"Missing finding in gate report: {key}")
                evidence = re.split(r"(?im)^(?:#+\s*)?Finding\s+\S+:", report[heading.end():], maxsplit=1)[0]
                quotation = re.search(r"(?m)^Draft sentence: (.+)$", evidence)
                correction = re.search(r"(?m)^> (.+)$", evidence)
            old = quotation[1].strip() if quotation else ""
            new = correction[1].strip() if correction else ""
            items[key] = dict(evidence=evidence, old=old, new=new)
    return items


def apply_prescriptions(source, items):
    spans = {}
    matcher = AnchorResolver(source)
    for key, item in items.items():
        old, new = item["old"], item["new"]
        span = matcher.unique(old)
        if span is None or not new or old == new or source[slice(*span)] == new:
            raise PipelineError(matcher.diagnostic(key, old, label="gate repair requires a unique anchor and correction"))
        if error := manuscript_edit_error(source, new, span):
            raise PipelineError(f"{key}: {error}")
        if span in spans and spans[span] != new:
            raise PipelineError(f"Conflicting gate repairs at {key}")
        spans[span] = new
    boundary = len(source)
    for (start, end), new in sorted(spans.items(), reverse=True):
        if end > boundary:
            raise PipelineError("Overlapping gate corrections")
        source = source[:start] + new + source[end:]
        boundary = start
    return source


def exact_replacements(config, panel, text):
    from collections import defaultdict

    def pair(evidence):
        change = re.search(r"(?im)^Draft sentence: (.+?)\s+Replacement sentence: (.+)$", evidence)
        if change:
            return dict(old=change[1].strip(), new=change[2].strip())
        return None

    reports, patches = {}, {}
    for key, severity in gate_open_findings(panel).items():
        if severity not in {"BLOCKING", "MATH-FIX"}:
            return None
        version, reader, _ = key.split("/")
        evidence = next((result["resolutions"][key]["evidence"] for result in panel.values()
                         if key in result.get("resolutions", {}) and "Replacement sentence:" in
                         result["resolutions"][key]["evidence"]), "")
        patch = pair(evidence)
        if patch is None:
            if (version, reader) not in reports:
                path = next(folder for folder, model in config.job_folders("gate", int(version[1:]))
                            if model == reader) / "report.md"
                findings = defaultdict(list)
                gate_assessment(path.read_text(encoding="utf-8"), round_number=int(version[1:]),
                                model=reader, finding_evidence=findings)
                reports[version, reader] = findings
            patch = pair("\n".join(reports[version, reader].get(key, ())))
        if patch is None:
            return None
        patches[key] = patch
    try:
        return apply_prescriptions(text, patches)
    except PipelineError:
        return None
