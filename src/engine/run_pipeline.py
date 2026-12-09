#!/usr/bin/env python3
"""Stage and run the Lean exposition pipeline for one configured root."""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from difflib import SequenceMatcher, unified_diff
import fcntl
from functools import cached_property
import hashlib
from html import unescape
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from subprocess import run as run_subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic
import tomllib
from urllib.parse import urlsplit

from algorithm_cards import common_guarantees, format_preamble, parse_cards
from report_markup import report_keyword, report_lead, report_line
from standing import Standing
from root_axioms import AXIOM_LOG, NONSTANDARD_AXIOMS, STANDARD_AXIOM_RESULTS, classify_axioms
from lean_route import build_route
from model_backends import WEB_STEPS, run_claude, run_codex, run_template
from model_json import parse_model_json
from model_config import BACKEND_FAMILIES, Model, ModelConfig, PANEL_STEPS, PipelineError


HERE = Path(__file__).resolve().parent
TASKS = HERE.parents[1] / "prompts/tasks"
PLACEHOLDER = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z_0-9]*)\s*\}\}")
ASSEMBLY = re.compile(r"assembled-v([1-9][0-9]*)\.md")
LEAN_TOKEN = re.compile(
    r'/\-|--[^\n]*|"(?:\\.|[^"\\])*"|«[^»\n]*»'
    r"|^[ \t]*(?:@\[[^\n]*?\][ \t]*)*"
    r"(?:(?:private|protected|noncomputable|unsafe|partial|scoped|local)[ \t]+)*"
    r"(?:theorem|lemma|def|abbrev|axiom|opaque|instance|inductive|structure|class|constant)"
    r"\s+((?:«[^»\n]+»|[^\s.():{\[=«»]+)(?:\.(?:«[^»\n]+»|[^\s.():{\[=«»]+))*)"
    r"|^[ \t]*(?P<scope>namespace|section|end)\b(?:[ \t]+(?P<scope_name>[^\s]+))?",
    re.MULTILINE,
)
LEAN_BLOCK_DELIMITER = re.compile(r"/-|-/")
BATCHES = (
    ("build-and-plan",), ("status", "why", "related"), ("strategy",),
    ("writer",), ("digest",), ("lit",), ("v7",), ("scope",), ("supply",),
    ("skeleton",), ("chase",), ("audit",), ("review",), ("revise",),
    ("citecheck",), ("audit2",), ("gate",), ("gatefix",), ("citefinal",), ("citefinal-recheck",), ("credits",), ("grade",), ("grade-keys",),
    ("paper",), ("papercheck",), ("paperfix",),
)
ORDER = tuple(step for batch in BATCHES for step in batch)
GRADING_STEPS = {"grade", "grade-keys"}
ANSWER_KEY_FILES = ("key-insights.md", "sources.md")
REPORT_STEPS = {"audit", "audit2", "gate", "citefinal-recheck", "papercheck"} | GRADING_STEPS
DEFAULT_AUDIENCE = "an expert in the theorem's field who will not read Lean"
REVIEW_STEPS = {"review"} | REPORT_STEPS
MEASUREMENT_STEPS = REVIEW_STEPS | {"citecheck"}
PANELS = set(PANEL_STEPS)
GATE_STEPS = {"gate", "gatefix"}
VALIDATION_RETRY_STEPS = {"citecheck", "citefinal", "paperfix"}
GATE_ROUND = re.compile(r"(gate|gatefix)-r([1-9][0-9]*)")
ASSEMBLY_READERS = REVIEW_STEPS - {"citefinal-recheck"} | {"citecheck", "paper", "paperfix"}
DISALLOWED_HOSTS = ("scribd.com", "z-lib", "libgen", "annas-archive", "vk.com")
ROUTE_READERS = {"writer", "scope", "revise", "gate", "gatefix"}
ROUTE_TIMEOUT_SECONDS = 600
# Each revision starts at its historical version if the preceding revisions are omitted.
REVISIONS = {"v7": 7, "scope": 8, "supply": 9, "skeleton": 9, "chase": 8,
             "revise": 1, "gatefix": 1, "citefinal": 1}


class RunPaused(PipelineError):
    """A dispatch requirement needs attention before the run can continue."""


class PaperComparisonFailed(PipelineError):
    pass


@dataclass(frozen=True)
class Step:
    level: str
    outputs: tuple[str, ...]
    # A source followed by the names to copy from it. Special inputs are handled below.
    inputs: tuple[tuple[str, ...], ...] = ()


PAPER_FIELDS = ("title.md", "abstract.md", "POSTING.md")
PAPER_UPLOADS = ("paper.tex", "paper.pdf")
PAPER_FILE_LIST = "package-files.md"
PAPER_OUTPUTS = (*PAPER_FIELDS, *PAPER_UPLOADS, PAPER_FILE_LIST,
                 *(f"package/{name}" for name in PAPER_UPLOADS))
GATEFIX_IDEAS_REPORT = "gatefix-removed-ideas.md"
GATEFIX_LOSSES_REPORT = "gatefix-unrequested-losses.md"


STEPS = {
    "build-and-plan": Step("light", (
        "units4.json", "plan4.md", "spine.json", "slices/", "statements/",
        "statements/premises.lean.txt",
    )),
    "status": Step("light", ("status.json", "status.md", "reads.log"), (
        ("planner", "spine.json", "statements/premises.lean.txt"),
    )),
    "why": Step("deep", ("why5-a.json", "why5-a.md", "reads.log"), (
        ("planner", "slices", "plan4.md"),
    )),
    "related": Step("standard", ("related-work.md", "related-work.json")),
    "strategy": Step("intensive", ("strategy.json", "strategy.md", "reads.log"), (
        ("planner", "plan4.md", "slices"), ("why", "why5-a.json", "why5-a.md"),
        ("related", "related-work.md"),
    )),
    "writer": Step("deep", (
        "assembled.md|drafts/assembled.md", "drafts/00-overview.md",
        "drafts/50-routine-facts.md", "drafts/60-glossary.md", "drafts/99-notes.md",
        "drafts/concordance.md", "trace.json|drafts/trace.json", "reads.log",
    ), (
        ("planner", "plan4.md", "slices", "units4.json"), ("related", "related-work.md"),
        ("status", "status.json", "status.md"), ("strategy", "strategy.json", "strategy.md"),
        ("why", "why5-a.json", "why5-a.md"),
    )),
    "digest": Step("deep", ("digest.json", "digest.md"), (
        ("why", "why5-a.json"), ("strategy", "strategy.json"),
        ("planner", "units4.json"), ("related", "related-work.md"),
    )),
    "lit": Step("standard", ("lit.json", "lit.md"), (
        ("digest", "digest.json", "digest.md"), ("related", "related-work.md"),
        ("strategy", "strategy.json"),
    )),
    "v7": Step("intensive", ("digest-v7.md", "digest-v7.json"), (
        ("digest", "digest.json", "digest.md"), ("lit", "lit.json", "lit.md"),
        ("strategy", "strategy.json"), ("why", "why5-a.json"), ("related", "related-work.md"),
    )),
    "scope": Step("deep", ("scope.md", "scope.json", "scope-levels.json")),
    "supply": Step("deep", ("supply.md", "supply.json", "levels.json"), (
        ("scope", "scope.md", "scope.json", "scope-levels.json"),
    )),
    "skeleton": Step("deep", ("skeleton.md",), (
        ("lit", "lit.md"), ("v7", "digest-v7.md", "digest-v7.json"),
    )),
    "chase": Step("deep", ("chase.md", "chase.json"), (
        ("lit", "lit.md", "lit.json"), ("v7", "digest-v7.md", "digest-v7.json"), ("strategy", "strategy.json"),
    )),
    "audit": Step("deep", ("report.md",), (("planner", "units4.json"),)),
    "review": Step("intensive", ("r0.json", "r0.md"), (
        ("planner", "units4.json"), ("scope", "scope.json"), ("supply", "supply.json"),
        ("audit", "report.md"),
    )),
    "revise": Step("deep", ("revise-log.md",), (
        ("planner", "units4.json"), ("audit", "report.md"),
    )),
    "citecheck": Step("deep", ("citation-check.md",)),
    "audit2": Step("deep", ("report.md",), (("planner", "units4.json"),)),
    "gate": Step("intensive", ("report.md",), (("planner", "units4.json"),)),
    "gatefix": Step("deep", ("gatefix-log.md", GATEFIX_IDEAS_REPORT), (
        ("planner", "units4.json"), ("citecheck", "citation-check.md"),
    )),
    "citefinal": Step("deep", ("citations-final.md",)),
    "citefinal-recheck": Step("intensive", ("report.md",), (
        ("planner", "units4.json"), ("citefinal", "citations-final.md"),
    )),
    "credits": Step("deterministic", ("assembled.md",)),
    "grade": Step("intensive", ("report.md",), (
        ("planner", "units4.json"), ("v7", "digest-v7.md"), ("lit", "lit.md"),
    )),
    "grade-keys": Step("intensive", ("report.md",), (
        ("scope", "scope.json", "scope-levels.json"), ("supply", "supply.json", "levels.json"),
    )),
    "paper": Step("deep", PAPER_OUTPUTS, (
        ("templates", "paper-preamble.tex", "posting-skeleton.md"),
    )),
    "papercheck": Step("deep", ("report.md",), (
        ("paper", "paper.tex", "facts.md", "notice.tex", "POSTING.md", "pdflatex.log", PAPER_FILE_LIST),
    )),
    "paperfix": Step("deep", PAPER_OUTPUTS, (
        ("paper", "facts.md", "notice.tex", "disclosures.md", "paper-preamble.tex",
         "posting-skeleton.md"),
        ("papercheck", "report.md"),
    )),
}
LITERATURE_LINES = re.compile(r"[12][0-9]{3}|classical|precedent|literature|known|standard|due to|et al")
GATE_VERDICTS = ("PASS", "PASS WITH FIXES", "FAIL")
GATE_VERDICT = re.compile(r"(?:verdict[ \t]*:[ \t]*)?(PASS WITH FIXES|PASS|FAIL)", re.IGNORECASE)
GATE_LINE_PREFIX = re.compile(r"^(?:[\s#>*_`\"'“‘«(+\-]|\d+[.)])+")
GATE_FINDING = re.compile(r"^Finding\s+([a-z0-9_]+(?:-[a-z0-9_]+)*)(?!\w)(.*)$", re.IGNORECASE)
GATE_SEVERITY = re.compile(r"^(MINOR|BLOCKING|MATH[-_ \t]+(?:ERROR|FIX))\b", re.IGNORECASE)
GATE_MATH_ERROR = re.compile(r"\bMATH[-_ \t]+ERROR\b", re.IGNORECASE)
GATE_DRAFT_QUOTE = re.compile(
    r"\b(?:(?:draft|exposition)\s+(?:says|reads|states|claims)\s*:?|"
    r"(?:(?:draft|exposition)\s+)?(?:quote|quotation|excerpt)\s*:|draft text\s*:|"
    r"lines?\s+[\d–-]+\s*:)\s*"
    r"(?:\"[^\"]*\"|“[^”]*”|'[^']*'|‘[^’]*’|«[^»]*»|`[^`]*`)", re.IGNORECASE,
)
GATE_NO_FINDINGS = "BLOCKING: no parseable findings"
GATE_RECHECK_DIFF = "gate-recheck.diff"
LOSS_REPAIR_OUTPUT = "loss-repair.json"
CITEFINAL_DIFF = "citefinal-recheck.diff"
CITEFINAL_REVERTS = "recheck-reverts.md"
CITEFINAL_CONSUMERS = GRADING_STEPS | {"credits", "paper"}
RESIDUE_LOG = "residue-cleanup.md"
BEFORE_CLEANUP = "before-cleanup-"
GATE_RESOLUTION = re.compile(
    r"^\s*\|\s*`?([^|`\s]+)`?\s*\|\s*(NOT\s+RESOLVED|RESOLVED)\s*\|\s*(.+?)\s*\|\s*$",
    re.IGNORECASE,
)
GATE_UNCHANGED = re.compile(r"Scope\s*:\s*UNCHANGED", re.IGNORECASE)
GATE_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
GATE_DISCLOSURE = "The gate's blocking findings were not resolved."
EDITED_LINES = re.compile(r"(?:- )?Edited old lines: (\d+(?:-\d+)?(?:\s*,\s*\d+(?:-\d+)?)*)")
GATE_DRAFT_LINES = re.compile(
    r"\bDraft lines?\s*:?\s*(\d+(?:\s*[-–]\s*\d+)?(?:\s*,\s*\d+(?:\s*[-–]\s*\d+)?)*)", re.I
)
GATE_DRAFT_SENTENCE = re.compile(r"\bDraft sentence:\s*(.+)", re.I)
DEPENDENCY_REPAIR = re.compile(r"Dependency repair for (\S+):\s*(.+)", re.I)
PINPOINT_UNVERIFIED = "Pinpoint unverified"
FINAL_CITATION_STATUSES = ("Confirmed", "Replaced", "Removed", PINPOINT_UNVERIFIED, "Remaining unconfirmed")
FINAL_CITATION_COUNTS = {status: "Pinpoints unverified" if status == PINPOINT_UNVERIFIED else status
                         for status in FINAL_CITATION_STATUSES}
FINAL_CITATION_HEADER = "| Line | Status | Fetched URL | Citation and evidence |"
RELEASE_CITATION_HEADER = FINAL_CITATION_HEADER.replace("| Line |", "| Paper section |")
DRAFT_ASSEMBLY_REFERENCE = re.compile(r"(?<![\w/])(?:previous/)?assembled(?:-v\d+)?\.md\b")
INITIAL_CITATION_COLUMNS = (
    {"Line", "Assembly line"},
    {"Quotation", "Short quotation"},
    {"Reference", "Bibliographic reference and pinpoint", "Bibliographic reference and cited pinpoint",
     "Bibliographic reference and cited label"},
    {"Verdict"},
    {"Fetched URL"},
    {"Correction", "Finding and recommended wording or citation", "Finding and recommended wording or action",
     "Evidence and proposed wording or action", "Source finding and recommended wording or removal"},
)
PRESERVATION_STEPS = {"v7", "scope", "supply", "skeleton", "chase"}
INITIAL_CITATION_COUNTS = ("Confirmed", "Partly", "Wrong", "Could not fetch")
UNVERIFIED_BY_LOG = " (unverified by log)"
EXTERNAL_URL = re.compile(r"""https?://[^\s<>"'`|]+""", re.IGNORECASE)
REPORTED_COUNT = re.compile(r"(?:- )?([A-Za-z][A-Za-z ]+): ([0-9][0-9,]*)")


def render_template(template, values):
    def substitute(match):
        name = match[1]
        if name not in values:
            raise PipelineError(f"Unknown template placeholder: {name}")
        return str(values[name])

    rendered = PLACEHOLDER.sub(substitute, template)
    if PLACEHOLDER.search(rendered):
        raise PipelineError("Unresolved placeholder in rendered brief")
    return rendered


def findAsm(folder):
    """Locate the writer's assembly, including the historical drafts/ slip."""
    for name in ("assembled.md", "drafts/assembled.md"):
        if (folder / name).is_file():
            return folder / name
    raise PipelineError(f"No assembled.md under {folder} or its drafts/ folder")


def versions(folder):
    return [path for path in folder.glob("assembled-v*.md")
            if ASSEMBLY.fullmatch(path.name) and path.is_file()]


def version(path):
    match = ASSEMBLY.fullmatch(path.name)
    return int(match[1]) if match else 0


def read_record(path):
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def gate_verdict(report):
    first = next((line.strip() for line in report.splitlines() if line.strip()), "")
    match = GATE_VERDICT.fullmatch(report_keyword(first))
    if not match:
        raise PipelineError("gate report must start with PASS, PASS WITH FIXES, or FAIL")
    return match[1].upper()


def gate_prose_lines(report):
    fence = None
    for line in report.splitlines():
        marker = GATE_FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
            yield None
        elif marker:
            fence = marker[1]
            yield None
        else:
            yield line


def gate_severity(text):
    label = text.lstrip(" \t:-–—(*_`\"'“‘«")
    return GATE_SEVERITY.fullmatch(report_keyword(label))


def gate_resolution(line):
    # Normalize the reference and status cells. The last cell quotes evidence.
    cells = report_lead(line).split("|", 3)
    if len(cells) == 4:
        return GATE_RESOLUTION.fullmatch("|".join([*map(report_line, cells[:2]), report_keyword(cells[2]), cells[3]]))


def gate_assessment(report, *, round_number=None, model=None, previous=None, include_quotes=False,
                    finding_evidence=None):
    verdict = gate_verdict(report)
    findings = []
    locations = {}
    current_reference = None
    resolutions = {}
    references = {reference.casefold(): reference for reference in (previous or {})}
    resolution_warnings = []
    deferred = []
    warnings = []
    original_lines = report.splitlines()
    prose = list(gate_prose_lines(report))
    report_prose = GATE_DRAFT_QUOTE.sub(lambda quote: whitespace_mask(quote[0]),
                                      "\n".join(line or "" for line in prose))
    lines = [report_line(line) for line in report_prose.split("\n")]
    headers = [GATE_FINDING.match(GATE_LINE_PREFIX.sub("", line)) for line in lines]
    reserved_ids = {match[1].casefold() for match in headers if match}
    used_ids = set()
    for number, (unformatted, match) in enumerate(zip(lines, headers), 1):
        if prose[number - 1] is None:
            continue
        prefix = GATE_LINE_PREFIX.match(unformatted)
        if match:
            label = gate_severity(match[2])
            if label:
                label_start = len(match[2]) - len(match[2].lstrip(" \t:-–—(*_`\"'“‘«"))
                start = (prefix.end() if prefix else 0) + match.start(2) + label_start
                unformatted = unformatted[:start] + " " * label.end() + unformatted[start + label.end():]
            severity = label[1].upper() if label else "UNCLASSIFIED"
            if severity.startswith("MATH"):
                severity = "MATH-" + re.split(r"[-_ \t]+", severity)[-1]
            finding = match[1]
            if finding.casefold() in used_ids:
                suffix = 2
                while (candidate := f"{finding}-{suffix}".casefold()) in reserved_ids or candidate in used_ids:
                    suffix += 1
                finding = f"{finding}-{suffix}"
            used_ids.add(finding.casefold())
            scope_line = next((prose[i] for i in range(number, len(prose))
                               if prose[i] is None or prose[i].strip()), None)
            unchanged = scope_line and GATE_UNCHANGED.fullmatch(report_keyword(scope_line))
            if previous is not None and severity in {"BLOCKING", "MINOR"} and unchanged:
                deferred.append({"id": finding, "model": model, "severity": severity,
                                 "line": original_lines[number - 1].strip()})
                current_reference = None
            else:
                findings.append((finding, severity))
                current_reference = f"r{round_number}/{model}/{finding}"
                if finding_evidence is not None:
                    finding_evidence[current_reference].append(original_lines[number - 1].strip())
        elif prefix and ">" in prefix[0]:
            if finding_evidence is not None and current_reference:
                finding_evidence[current_reference].append(original_lines[number - 1].strip().lstrip("> "))
            # Referees use blockquotes for draft excerpts. Finding headers can also be quoted.
            if include_quotes and current_reference:
                excerpt = re.sub(r"^\s*(?:>\s*)+", "", original_lines[number - 1]).strip()
                if excerpt:
                    locations.setdefault(current_reference, []).append(f"Draft sentence: {excerpt}")
            continue
        elif previous is not None and unformatted.lstrip().startswith("|") and (
            row := gate_resolution(original_lines[number - 1])
        ):
            current_reference = None
            raw_reference, status, evidence = row.groups()
            reference = references.get(raw_reference.casefold())
            if reference is None:
                resolution_warnings.append(f"unexpected resolution for {raw_reference} (line {number})")
                continue
            if not evidence.strip():
                continue
            status = " ".join(status.upper().split())
            if reference in resolutions:
                resolution_warnings.append(f"duplicate resolution for {reference} (line {number})")
                if resolutions[reference]["status"] == "NOT RESOLVED" or status == "RESOLVED":
                    continue
            resolutions[reference] = {"status": status, "evidence": evidence}
            continue
        elif current_reference and round_number is not None:
            location = report_lead(original_lines[number - 1])
            if finding_evidence is not None:
                finding_evidence[current_reference].append(original_lines[number - 1].strip())
            if GATE_DRAFT_LINES.match(location) or GATE_DRAFT_SENTENCE.match(location):
                locations.setdefault(current_reference, []).append(location)
                continue
        for clause in re.split(r"[.!?;,:]", unformatted):
            if GATE_MATH_ERROR.search(clause) and not re.search(r"\b(?:no|not|none|without)\b", clause, re.IGNORECASE):
                warnings.append(f"line {number}: {original_lines[number - 1].strip()}")
                break
    open_findings = {f"r{round_number}/{model}/{finding}": severity for finding, severity in findings
                     if severity != "MINOR"}
    if previous is not None:
        for reference, severity in previous.items():
            if reference not in resolutions:
                resolutions[reference] = {"status": "NOT RESOLVED", "evidence": "no row"}
                resolution_warnings.append(f"missing resolution for {reference}")
            if resolutions[reference]["status"] == "NOT RESOLVED":
                open_findings[reference] = severity
                findings.append((reference, severity))
        if verdict != "FAIL" and (findings or deferred):
            verdict = "FAIL" if open_findings else "PASS WITH FIXES" if findings else "PASS"
    # A verdict that implies findings may leave them in prose with no reliable boundary or ID.
    no_findings = verdict == "PASS WITH FIXES" and not findings
    unexplained_fail = verdict == "FAIL" and not open_findings and not any(
        item["severity"] == "BLOCKING" for item in deferred
    )
    if no_findings or unexplained_fail:
        findings.append((None, "UNCLASSIFIED"))
    assessment = {"verdict": verdict, "findings": [severity for _, severity in findings],
                  "blocking_ids": [finding for finding, severity in findings if finding and severity != "MINOR"]}
    if round_number is not None:
        assessment["open_findings"] = open_findings
    if locations:
        assessment["draft_locations"] = locations
    if previous is not None:
        assessment["resolutions"] = resolutions
    if resolution_warnings:
        assessment["resolution_warnings"] = resolution_warnings
    if deferred:
        assessment["deferred"] = deferred
    if warnings:
        assessment["warnings"] = warnings
    if no_findings:
        assessment["blocking_reason"] = GATE_NO_FINDINGS
    return assessment


def gate_open_findings(panel):
    return {reference: severity for result in panel.values()
            for reference, severity in result["open_findings"].items()}


def gate_draft_diff(previous, current):
    diff = unified_diff(previous.read_text(encoding="utf-8").splitlines(keepends=True),
                        current.read_text(encoding="utf-8").splitlines(keepends=True),
                        fromfile=previous.name, tofile=current.name)
    return "".join(line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n" for line in diff)


class CitationChanges:
    """Share the paragraph alignment between the referee diff and the reverts."""

    def __init__(self, previous, current, *, unchecked=None):
        self.before = previous.read_bytes().decode("utf-8")
        self.after = (unchecked or current).read_bytes().decode("utf-8")
        self.names = previous.name, current.name
        self.old_spans = list(paragraphs(self.before))
        self.old = [self.before[start:end] for start, end in self.old_spans]
        self.spans = list(paragraphs(self.after))
        self.new = [self.after[start:end] for start, end in self.spans]
        self.hunks = SequenceMatcher(None, self.old, self.new, autojunk=False).get_opcodes()
        self.edits = [hunk for hunk in self.hunks if hunk[0] != "equal"]

    def sentence_diff(self):
        if self.before == self.after:
            return ""

        def excerpts(group):
            for paragraph in group:
                for sentence in SENTENCE_BOUNDARY.split(paragraph):
                    yield sentence.replace("\r", r"\r").replace("\n", r"\n")
                yield ""

        blocks = []
        for _, i, j, k, end in self.edits:
            sentences = [list(excerpts(group)) for group in (self.old[i:j], self.new[k:end])]
            blocks.append(f"Old paragraphs {i + 1}–{j}, new paragraphs {k + 1}–{end}\n")
            blocks.extend(line + "\n" for line in unified_diff(
                *sentences, fromfile=self.names[0], tofile=self.names[1],
                n=max(map(len, sentences)), lineterm="",
            ))
        return "".join(blocks) or "Only paragraph separators changed.\n"

    def revert(self, rejected):
        chunks = []
        for hunk in self.hunks:
            _, i, j, k, end = hunk
            if hunk in rejected:
                text, spans, start, stop = self.before, self.old_spans, i, j
            else:
                text, spans, start, stop = self.after, self.spans, k, end
            if start == stop:
                continue
            first, last = spans[start][0], spans[stop - 1][1]
            if chunks:
                separator = text[spans[start - 1][1]:first] if start else (
                    "\r\n\r\n" if "\r\n" in text else "\n\n"
                )
                chunks.append(separator)
            chunks.append(text[first:last])
        return "".join(chunks)

    def fallback(self, rejected):
        old_ranges = list(reference_ranges(self.before))
        new_ranges = list(reference_ranges(self.after))

        def within(spans, start, stop, ranges):
            return start == stop or any(
                a <= spans[start][0] and spans[stop - 1][1] <= b for a, b in ranges
            )

        retained = {
            hunk for hunk in self.edits if hunk not in rejected
            and within(self.old_spans, hunk[1], hunk[2], old_ranges)
            and within(self.spans, hunk[3], hunk[4], new_ranges)
            and new_ranges
        }
        if retained:
            return self.revert(set(self.edits) - retained), "kept the separate final reference list"
        return self.before, "kept the gated assembly as is"


def citation_findings(report):
    """Yield each finding and its opening excerpt, excluding suggested rewrites."""
    finding = []
    for line in [*gate_prose_lines(report), "Finding end"]:
        heading = line and not line.lstrip().startswith(">") and GATE_FINDING.match(
            GATE_LINE_PREFIX.sub("", report_line(line))
        )
        if heading and finding:
            excerpt = []
            for part in finding[1:]:
                if part and (quote := re.match(r"^\s*>[ \t]?(.*)", part)):
                    excerpt.append(quote[1])
                elif excerpt:
                    break
            yield "\n".join(part or "" for part in finding).strip(), " ".join(excerpt)
            finding = []
        if heading or finding:
            finding.append(line)


def normalized_citation_quote(text):
    text = re.sub(r"(?<!\\)\\\\(?=[()\[\]A-Za-z])", lambda _: "\\", text)
    return " ".join(text.split())


def citation_recheck_result(changes, rejected_reports):
    log = ["# Final citation recheck reverts", ""]
    if not rejected_reports:
        return changes.after, "\n".join(log + ["No paragraphs reverted.", ""])

    changed = []
    for hunk in changes.edits:
        tag, i, j, start, end = hunk
        if tag == "delete":
            changed.extend((hunk, index, normalized_citation_quote(changes.old[index]))
                           for index in range(i, j))
        else:
            changed.extend((hunk, index, normalized_citation_quote(changes.new[index]))
                           for index in range(start, end))
    rejected = set()
    fallback = False
    # A referee may omit a trailing bracketed citation before the punctuation.
    citation_suffix = re.compile(r"\s+\[[^\[\]]*\](?=[.!?](?:\s|$))")
    for referee, report in rejected_reports:
        findings = list(citation_findings(report))
        if not findings:
            fallback = True
            log.extend((f"## {referee}", "", "No finding with a usable excerpt.", "", report.strip(), ""))
        for finding, excerpt in findings:
            quote = normalized_citation_quote(re.sub(r"\\[rn](?![A-Za-z])", " ", excerpt))
            matches = [(hunk, index) for hunk, index, paragraph in changed if quote and (
                quote in paragraph or quote in citation_suffix.sub("", paragraph)
            )]
            log.extend((f"## {referee}", "", finding, ""))
            if matches:
                rejected.update(hunk for hunk, _ in matches)
                for deleted in (False, True):
                    labels = sorted({index + 1 for hunk, index in matches if (hunk[0] == "delete") == deleted})
                    if labels:
                        source = "deleted gated" if deleted else "citation-checked"
                        log.extend((f"Matched {source} paragraphs {', '.join(map(str, labels))}.", ""))
            else:
                fallback = True
                log.extend(("Could not match the quoted excerpt to a changed paragraph.", ""))

    result = changes.revert(rejected) if not fallback else ""
    if not result.strip():
        if not fallback:
            log.extend(("The paragraph diff did not yield a valid targeted revert.", ""))
        result, detail = changes.fallback(rejected)
        log.extend((f"Reverted all changed prose paragraphs and {detail}.", ""))

    result_references = bibliography_keys(result)
    gated_references = bibliography_keys(changes.before)
    # A label known in either bibliography must be parsed consistently in both bodies.
    known = result_references | gated_references
    result_dangling = set(body_citation_keys(result, known)) - result_references
    gated_dangling = set(body_citation_keys(changes.before, known)) - gated_references
    if new_dangling := result_dangling - gated_dangling:
        log.append("Returned the gated assembly exactly because the revert introduced dangling citation markers: "
                   f"{', '.join(sorted(new_dangling))}.")
        result = changes.before
    for tag, i, j, k, end in SequenceMatcher(
        None, changes.new, [result[a:b] for a, b in paragraphs(result)], autojunk=False
    ).get_opcodes():
        if tag != "equal":
            if i < j:
                labels = str(i + 1) if i + 1 == j else f"{i + 1}–{j}"
                log.append(f"Reverted citation-checked paragraphs {labels}.")
            if k < end:
                labels = str(k + 1) if k + 1 == end else f"{k + 1}–{end}"
                log.append(f"Restored output paragraphs {labels}.")
    return result, "\n".join(log) + "\n"


def gate_accepts(panel):
    return all(result["verdict"] != "FAIL" and all(finding == "MINOR" for finding in result["findings"])
               and (result["verdict"] == "PASS" or result["findings"]) for result in panel.values())


def gate_disclosure(panel):
    ids = sorted({finding for result in panel.values() for finding in result.get("blocking_ids", ())})
    listing = f"Finding IDs: {', '.join(ids)}." if ids else "The gate supplied no blocking finding IDs."
    return f"{GATE_DISCLOSURE} {listing}"


def unlogged_edits(old_lines, new_lines, edit_log, *, allow_moves=False):
    edited = set()
    for line in edit_log.splitlines():
        if match := EDITED_LINES.fullmatch(report_line(line)):
            for span in match[1].split(","):
                start, _, end = span.strip().partition("-")
                edited.update(range(max(1, int(start)), min(len(old_lines), int(end or start)) + 1))
    required = [(number, line) for number, line in enumerate(old_lines, 1) if number not in edited]
    if allow_moves:
        remaining = Counter(new_lines)
        missing = []
        for number, line in required:
            if remaining[line]:
                remaining[line] -= 1
            else:
                missing.append(number)
        return missing
    required_text = [line for _, line in required]
    remaining = iter(new_lines)
    # Check the subsequence first so repeated lines cannot cause a spurious warning.
    if all(line in remaining for line in required_text):
        return []
    diff = SequenceMatcher(None, required_text, new_lines, autojunk=False)
    return [number for tag, begin, end, _, _ in diff.get_opcodes()
            if tag in {"replace", "delete"} for number, _ in required[begin:end]]


def trim_url_punctuation(url):
    # Keep balanced parentheses in URLs, including in Markdown destinations.
    pairs = {")": "(", "]": "[", "}": "{"}
    while url:
        url = url.rstrip(".,;:!?")
        closing = url[-1:]
        if closing not in pairs or url.count(closing) <= url.count(pairs[closing]):
            break
        url = url[:-1]
    return url


def external_urls(text):
    for match in EXTERNAL_URL.finditer(unescape(text)):
        yield trim_url_punctuation(match[0])


def citation_host(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme in {"http", "https"} and parsed.hostname and not re.search(r"\s", url):
            return parsed.hostname.rstrip(".") or None
    except ValueError:
        pass
    return None


def check_citation_host(path, host, disallowed_hosts):
    if any((host == blocked or host.endswith("." + blocked)) if "." in blocked
           else blocked in host.split(".") for blocked in disallowed_hosts):
        raise PipelineError(f"{path}: disallowed citation host {host}")


def logged_web_hosts(log):
    web_items = {"web_search", "web_search_call", "web_search_end", "webSearch"}
    hosts = set()
    # The companion's text mode can print the model's reply verbatim after this marker.
    events = re.split(r"(?im)^\[codex\] finished\b", log, maxsplit=1)[0]
    for event in log_events(events):
        event_type = event.get("type")
        if event_type == "item.completed":
            item = event.get("item")
        elif event_type in {"response_item", "event_msg"}:
            item = event.get("payload")
        elif event.get("method") == "item/completed" and isinstance(event.get("params"), dict):
            item = event["params"].get("item")
        else:
            item = event
        if not isinstance(item, dict) or item.get("type") not in web_items:
            continue
        action = item.get("action")
        if not isinstance(action, dict) or action.get("type") not in {"search", "open_page", "openPage"}:
            action = {}
        for entry in (item, action):
            urls = [entry.get("url")]
            if isinstance(entry.get("urls"), list):
                urls.extend(entry["urls"])
            if isinstance(entry.get("results"), list):
                urls.extend(result.get("url") for result in entry["results"] if isinstance(result, dict))
            for url in urls:
                if isinstance(url, str) and (host := citation_host(url)):
                    hosts.add(host)
    return hosts


def check_final_citations(path, assembly, disallowed_hosts, log, *, annotate=False):
    """Check ledger counts, log evidence, and external URLs in the final assembly."""
    # Only actual newline characters delimit Markdown rows; splitlines also splits vertical tabs.
    original = path.read_text(encoding="utf-8").split("\n")
    original = [line + "\n" for line in original[:-1]] + [original[-1]]
    lines = [line.strip() for line in original]
    labels = [report_line(line) for line in lines]
    header = next((line for line in labels if line in {FINAL_CITATION_HEADER, RELEASE_CITATION_HEADER}), None)
    if header is None:
        raise PipelineError(f"{path}: missing final citation table")
    if header == RELEASE_CITATION_HEADER and any(DRAFT_ASSEMBLY_REFERENCE.search(line) for line in lines):
        raise PipelineError(f"{path}: reference to an unshipped draft assembly")
    text = assembly.read_text(encoding="utf-8")
    paper_sections = {paper_section(heading) for heading in PROSE_HEADING.finditer(text)}
    paper_sections.add("Unsectioned body")
    rows = Counter()
    urls_in_ledger = set()
    fetched_hosts = logged_web_hosts(log)
    unverified = 0
    changed = False
    for index in range(labels.index(header) + 1, len(lines)):
        line = lines[index]
        if not line.startswith("|"):
            break
        fields = [field.strip() for field in line.strip("|").split("|", 3)]
        if re.fullmatch(r":?-+:?", fields[0]):
            continue
        if len(fields) != 4:
            raise PipelineError(f"{path}: invalid final citation row: {line}")
        location, status, url, evidence = fields
        status = report_keyword(status)
        if status not in FINAL_CITATION_STATUSES:
            raise PipelineError(f"{path}: invalid final citation row: {line}")
        valid_location = (location.isdigit() if header == FINAL_CITATION_HEADER
                          else location in paper_sections or (location == "—" and status == "Removed"))
        if not valid_location:
            raise PipelineError(f"{path}: invalid final citation row: {line}")
        rows[status] += 1
        if status != "Removed":
            urls_in_ledger.update(external_urls(evidence))
            if citation_host(url) is not None:
                urls_in_ledger.add(unescape(url))
        if status in {"Confirmed", "Replaced", PINPOINT_UNVERIFIED}:
            host = citation_host(url)
            if host is None:
                raise PipelineError(f"{path}: {status.lower()} citation needs a fetched URL: {line}")
            check_citation_host(path, host, disallowed_hosts)
            if fetched_hosts:
                marked = evidence.removesuffix(UNVERIFIED_BY_LOG)
                if host not in fetched_hosts:
                    unverified += 1
                    marked += UNVERIFIED_BY_LOG
                if marked != evidence:
                    original[index] = f"| {fields[0]} | {fields[1]} | {url} | {marked} |\n"
                    changed = True
    for status, label in FINAL_CITATION_COUNTS.items():
        counts = [int(line.removeprefix(label + ": ")) for line in labels
                  if re.fullmatch(re.escape(label) + r": [0-9]+", line)]
        if counts != [rows[status]]:
            raise PipelineError(f"{path}: {label} count must match the final citation table")
    assembly_urls = dict.fromkeys(external_urls(text))
    for url in assembly_urls:
        host = citation_host(url)
        if host is None:
            raise PipelineError(f"{assembly}: invalid external URL {url}")
        check_citation_host(assembly, host, disallowed_hosts)
    for url in assembly_urls:
        if url not in urls_in_ledger:
            raise PipelineError(f"{assembly}: URL missing from the final citation ledger: {url}")
    if annotate and changed:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            stream.writelines(original)
        Path(stream.name).replace(path)
    warnings = []
    if unverified:
        warnings.append(f"{unverified} citation row{'s' if unverified != 1 else ''} unverified by log")
    elif not fetched_hosts and (rows["Confirmed"] or rows["Replaced"] or rows[PINPOINT_UNVERIFIED]):
        warnings.append("codex.log has no web events with URLs to corroborate citation hosts")
    if rows[PINPOINT_UNVERIFIED] and not re.search(r"\bunverified\b", text, re.IGNORECASE):
        warnings.append(f"{assembly.name}: pinpoint marked unverified in the ledger needs an unverified label")
    if remaining := rows["Remaining unconfirmed"]:
        warnings.append(f"{remaining} unconfirmed citation{'s remain' if remaining != 1 else ' remains'}")
    return warnings + list(bibliography_warnings(assembly, text))


def check_initial_citations(path):
    def cells(line):
        return tuple(cell.strip() for cell in re.split(r"(?<!\\)\|", line[1:-1]))

    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    table = [line for line in lines if line.startswith("|") and line.endswith("|")]
    header = tuple(map(report_line, cells(table[0]))) if table else ()
    width = len(INITIAL_CITATION_COLUMNS)
    if (len(table) < 2 or len(header) != width
            or any(cell not in allowed for cell, allowed in zip(header, INITIAL_CITATION_COLUMNS))
            or len(cells(table[1])) != width
            or not all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells(table[1]))):
        raise PipelineError(f"{path}: missing or invalid initial citation table header")
    first_row = lines.index(table[0])
    if not any(re.match(r"^#{1,6}\s+.*\bcitations?\b", line, re.IGNORECASE) for line in lines[:first_row]):
        raise PipelineError(f"{path}: missing initial citation report heading")
    rows = Counter()
    last_row = first_row + len(table) - 1
    if lines[first_row:last_row + 1] != table or any(
        line.startswith("|") and not line.endswith("|") for line in lines
    ):
        raise PipelineError(f"{path}: invalid initial citation table")
    for line in table[2:]:
        fields = cells(line)
        if len(fields) != width or not all(fields):
            raise PipelineError(f"{path}: invalid initial citation row: {line}")
        verdict = report_keyword(fields[3])
        if verdict not in INITIAL_CITATION_COUNTS:
            raise PipelineError(f"{path}: invalid initial citation verdict: {verdict}")
        rows[verdict] += 1
    labels = [report_line(line) for line in lines]
    for label in INITIAL_CITATION_COUNTS:
        counts = [(index, line) for index, line in enumerate(labels) if line.startswith(label + ":")]
        if len(counts) != 1 or counts[0][0] <= last_row or counts[0][1] != f"{label}: {rows[label]}":
            raise PipelineError(f"{path}: {label} count must match the initial citation table")
        if counts[0][0] < len(lines) - len(INITIAL_CITATION_COUNTS):
            raise PipelineError(f"{path}: initial citation report must end with the four count lines")


LEVEL_FIELDS = {"level", "declarations_opened", "closure_lines_added", "unopened_dependencies",
                "name", "file", "line", "role", "why", "rule_says"}
OUTPUT_FIELDS = {
    "scope-levels.json": LEVEL_FIELDS,
    "levels.json": LEVEL_FIELDS,
    "scope.json": {"consumers", "variants", "conditions", "name", "file", "line", "statement",
                   "instantiation", "needs", "proved_by_or_null", "condition", "used_in", "purpose"},
    "supply.json": {"suppliers", "name", "file", "line", "statement", "mechanism", "inputs", "left_to_deeper"},
    "chase.json": {"idea", "litmd_citation", "credited_original", "how_found", "differs", "url", "lean_names"},
    "digest-v7.json": {"rank", "idea", "obvious_approach", "where_it_fails", "move", "heuristic",
                       "lean_names", "status", "source_refs"},
    "trace.json": {"source", "file", "line", "quote"},
    "why5-a.json": {"reasons", "id", "type", "claim", "evidence_lines", "basis", "importance",
                    "audience", "author_questions", "lean_convention_notes"},
    "strategy.json": {"decisions", "decision", "obvious_approach", "where_it_breaks", "number",
                      "basis", "lean_names", "literature_comparison"},
}


def checked_json(path):
    try:
        return parse_model_json(path.read_text(encoding="utf-8"), expected_fields=OUTPUT_FIELDS[path.name])
    except (UnicodeError, ValueError) as error:
        raise PipelineError(f"{path}: invalid JSON: {error}") from error


def proof_reason_ids(value):
    """Accept per-slice notes keyed by slice, or slice records with a slice/id field."""
    result = set()
    slices = value.get("slices", value) if isinstance(value, dict) else value
    if isinstance(slices, dict):
        slices = [dict(notes, slice=name) for name, notes in slices.items() if isinstance(notes, dict)]
    for notes in slices if isinstance(slices, list) else ():
        if not isinstance(notes, dict):
            continue
        name = notes.get("slice", notes.get("id", notes.get("slice_id")))
        reasons = notes.get("reasons")
        if isinstance(name, str) and isinstance(reasons, list):
            for index, reason in enumerate(reasons):
                if isinstance(reason, dict):
                    # Historical writers used zero-based indices. The task specifies one-based indices.
                    result.update((f"why5:a:{name}:{index}", f"why5:a:{name}:{index + 1}"))
                    if isinstance(reason.get("id"), str):
                        result.add(reason["id"])
    return result


def check_writer_trace(job, path):
    trace = checked_json(path)
    if not isinstance(trace, list):
        raise PipelineError(f"{path}: invalid trace structure: expected a list")
    if not trace:
        return [f"{path.name}: no reason references to validate"]
    sources = proof_reason_ids(checked_json(job.folder / "why5-a.json"))
    strategy = checked_json(job.folder / "strategy.json")
    if isinstance(strategy, dict):
        strategy = strategy.get("decisions")
    if isinstance(strategy, list):
        sources.update(f"strategy:{index}" for index, _ in enumerate(strategy, 1))
    draft_folder = job.folder / "drafts"
    warnings = []
    for index, entry in enumerate(trace, 1):
        if not isinstance(entry, dict):
            warnings.append(f"{path.name}: entry {index} is not a trace record")
            continue
        name = entry.get("file")
        if not isinstance(name, str):
            warnings.append(f"{path.name}: entry {index} has no draft file reference")
        else:
            file = Path(name)
            if not file.parts or file.is_absolute() or ".." in file.parts or "\x00" in name:
                raise PipelineError(f"{path}: entry {index} has an invalid draft file")
            draft = (job.folder if file.parts[0] == "drafts" else draft_folder) / file
            if (not draft.resolve().is_relative_to(draft_folder.resolve())
                    or draft_folder.is_symlink() or not draft.is_file()):
                raise PipelineError(f"{path}: entry {index} references missing draft file {name!r}")
        source = entry.get("source")
        if not isinstance(source, str) or source not in sources:
            warnings.append(f"{path.name}: entry {index} references unknown reason {source!r}")
    return warnings


def preservation_line_warnings(step, before, after):
    old = [line for line in before.splitlines() if line.strip()]
    new = [line for line in after.splitlines() if line.strip()]
    if step == "scope":
        role = re.compile(r'^[#*_"“‘ ]*role in the whole proof\b', re.IGNORECASE)
        prior = [before[start:end] for start, end in paragraphs(before)]
        for index, paragraph in enumerate(prior):
            if match := role.match(paragraph):
                only_heading = not paragraph[match.end():].strip(' :*_"”’')
                end = index + (2 if only_heading and index + 1 < len(prior)
                               and not prior[index + 1].lstrip().startswith("#") else 1)
                del prior[index:end]
                break
        old = [line for paragraph in prior for line in paragraph.splitlines() if line.strip()]
    removed = [line for tag, i, j, _, _ in SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
               if tag in {"delete", "replace"} for line in old[i:j]]
    if step in {"v7", "chase"}:
        if any(not LITERATURE_LINES.search(line.casefold()) for line in removed):
            yield "assembly preservation: check whether removed or replaced text is a literature claim"
    elif removed:
        yield f"assembly preservation: removed or reordered line {removed[0]!r}"


def reported_counts(path):
    if not path.is_file() or (path.parent / ".incomplete").exists():
        return {}
    counts = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if match := REPORTED_COUNT.fullmatch(report_line(line)):
            counts[match[1].casefold()] = int(match[2].replace(",", ""))
    return counts


def declaration_names(source, *, qualified=False):
    position = 0
    scopes = []
    while token := LEAN_TOKEN.search(source, position):
        position = token.end()
        if token[1] is not None:
            name = token[1]
            if not qualified:
                yield name
            elif name.startswith("_root_."):
                yield name.removeprefix("_root_.")
            else:
                yield ".".join([*(scope for scope in scopes if scope), name])
        elif qualified and token["scope"]:
            if token["scope"] == "end":
                if scopes:
                    scopes.pop()
            else:
                scopes.append(token["scope_name"] if token["scope"] == "namespace" else None)
        elif token[0] == "/-":
            depth = 1
            for delimiter in LEAN_BLOCK_DELIMITER.finditer(source, position):
                depth += 1 if delimiter[0] == "/-" else -1
                if depth == 0:
                    position = delimiter.end()
                    break
            else:
                return


def parse_steps(items):
    if not isinstance(items, (list, tuple)) or not all(isinstance(item, str) for item in items):
        raise PipelineError("Steps must be a list of step names")
    unknown = set(items) - set(ORDER)
    if unknown:
        raise PipelineError(f"Unknown steps: {', '.join(sorted(unknown))}")
    return [step for step in ORDER if step in items]


def todo_values(value, field=""):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from todo_values(item, f"{field}.{key}" if field else key)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from todo_values(item, f"{field}[{index}]")
    elif isinstance(value, str) and re.search(r"\bTODO\b", value):
        yield field


def read_provenance(data):
    if data is None:
        return None

    def single_line(value):
        return isinstance(value, str) and bool(value.strip()) and not any(ord(char) < 32 for char in value)

    def web_url(value):
        return (single_line(value) and bool(re.fullmatch(r"https?://[^/\s<>]+[^\s<>]*", value)))

    def account(value):
        return (isinstance(value, dict) and value.keys() == {"text", "url"}
                and single_line(value["text"]) and web_url(value["url"]))

    fields = dict.fromkeys(("prover", "lean_commit", "lean_file", "initiator"), single_line)
    fields.update(
        lean_repository=web_url,
        benchmark_or_source=account,
        human_accounts=lambda value: isinstance(value, list) and all(map(account, value)),
        method_example=lambda value: type(value) is bool,
        error_reports=lambda value: web_url(value) or (
            single_line(value) and bool(re.fullmatch(r"(?:mailto:)?[^\s@<>]+@[^\s@<>]+", value))
        ),
    )
    if not isinstance(data, dict):
        raise PipelineError("provenance must be a TOML table")
    for field, value in data.items():
        if field not in fields or not fields[field](value):
            raise PipelineError(f"Invalid provenance.{field}")
    return data


def render_credits(provenance, model_names, standing=None, *, authorship=None, evidence=()):
    template = (TASKS / "credits.md").read_text(encoding="utf-8")

    def escape(text):
        return re.sub(r"([\\\x60*_\[\]<>$])", r"\\\1", text.strip())

    def link(text, url):
        return f"[{escape(text)}](<{url}>)"

    scope = list(evidence)
    if provenance is not None:
        scope.extend(("## Scope and credits", ""))
        for key, label in (("prover", "Lean proof found by"), ("lean_repository", "Lean repository"),
                           ("lean_commit", "Lean commit"), ("lean_file", "Lean file"),
                           ("benchmark_or_source", "Benchmark or source"), ("initiator", "Initiated by"),
                           ("error_reports", "Report errors")):
            if not (value := provenance.get(key)):
                continue
            if key == "benchmark_or_source":
                display = link(value["text"], value["url"])
            elif key == "lean_repository":
                display = link("Repository", value)
            elif key == "error_reports":
                if value.startswith(("https://", "http://")):
                    display = link("Report an error", value)
                else:
                    display = link("Email corrections", "mailto:" + value.removeprefix("mailto:"))
            else:
                display = escape(value)
            scope.append(f"- {label}: {display}")
        if accounts := provenance.get("human_accounts"):
            scope.append("- Human accounts: " + ", ".join(link(item["text"], item["url"]) for item in accounts))
        if provenance.get("method_example"):
            example = "This text is an example of an automatic exposition method."
            if accounts:
                example += (" It was written without reading the human accounts. "
                            "Readers interested in the problem should read those accounts.")
            scope.extend(("", example))
    if standing:
        scope.extend(("## Prior accounts", "", f"Prior explanation: {standing.prior_explanation}."))
        for account in standing.accounts:
            title = escape(account["title"])
            if account["access"] == "public":
                title = link(account["title"], account["url"])
            scope.append(f"- {title} by {escape(account['author_or_system'])} "
                         f"({account['access']}, {account['authorship']}, {account['extent']}). "
                         + escape(account["scope"]))
    return render_template(template, {
        "authorship": (f"Authorship: {authorship}" if authorship is not None else
                       "This exposition was generated automatically and reviewed by AI models. No human checked it."),
        "model_label": "Release review panel" if authorship is not None else "Models configured for this run",
        "models": ", ".join(escape(name) for name in sorted(set(model_names))),
        "scope": "\n\n" + "\n".join(scope) if scope else "",
    }).rstrip() + "\n\n"


def read_interfaces(rows):
    if not isinstance(rows, list):
        raise PipelineError("interfaces must be an array of tables")
    interfaces = []
    roots = set()
    for row in rows:
        required = {"root", "exposition", "url"}
        if (not isinstance(row, dict) or not required <= row.keys() <= required | {"propositions", "module"}
                or not all(isinstance(v, str) and v.strip() and len(v.splitlines()) == 1 for v in row.values())):
            raise PipelineError("Each interface requires root, exposition and url, with optional propositions and module")
        item = {key: value.strip() for key, value in row.items()}
        if not re.fullmatch(r"https?://[^/\s]+(?:/[^\s]*)?", item["url"]):
            raise PipelineError("Interface url must be an HTTP(S) URL")
        if item["root"] in roots:
            raise PipelineError(f"Duplicate interface root: {item['root']}")
        roots.add(item["root"])
        interfaces.append(item)
    return interfaces


class Config:
    def __init__(self, data, folder, models_file=None, *, allow_worktree=False):
        def path(key, default=None):
            value = data.get(key, default)
            return (folder / Path(value).expanduser()).resolve() if value is not None else None

        if models_file is None:
            models_file = path("models_file")
            # Older target TOMLs may name the bundled routing table by absolute path.
            if models_file and not models_file.exists() and (
                models_file.parent == HERE.parents[1] / "pipeline" / "models"
                or models_file.parent.parts[-3:] == ("lean-exposition", "pipeline", "models")
            ):
                replacement = HERE / "models" / models_file.name
                if replacement.is_file():
                    models_file = replacement
        self.models = models_file if isinstance(models_file, ModelConfig) else ModelConfig.load(models_file)
        legacy_panels = data.keys() & {"review_models", "gate_models"}
        if legacy_panels:
            raise PipelineError(f"Move {', '.join(sorted(legacy_panels))} to [panels] in the models file")
        if "codex_companion" in data:
            raise PipelineError("Remove codex_companion from the target. The codex backend runs codex exec directly.")
        self.target = data["target"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", self.target):
            raise PipelineError("target must be a single filename component")
        self.contract_cards = data.get("contract_cards", False)
        if type(self.contract_cards) is not bool:
            raise PipelineError("contract_cards must be a boolean")
        self.root = data["root"]
        self.roots = data.get("roots", [self.root])
        self.interfaces = read_interfaces(data.get("interfaces", []))
        if any(item["root"] == self.root for item in self.interfaces):
            raise PipelineError(f"Required proof root {self.root} cannot be its own interface")
        self.module = data["module"]
        self.archive = path("archive_source")
        self.tool = path("tool_dir")
        self.work = path("work_dir")
        if None in (self.archive, self.tool, self.work):
            raise PipelineError("archive_source, tool_dir and work_dir are required")
        if not Path(data["work_dir"]).expanduser().is_absolute():
            raise PipelineError("work_dir must be an absolute path")
        for directory in (self.work, *self.work.parents):
            if not allow_worktree and (directory / ".git").exists():
                raise PipelineError(f"work_dir {self.work} is inside a Git repository at {directory}")
        self.todos = tuple(todo_values(data))
        self.keys = path("answer_key_dir")
        self.planner = path("planner_dir", self.tool / "out" / self.target / "planner")
        self.project = path("build_project", self.tool / "targets" / self.target)
        self.cache = path("build_cache")
        self.research_status = path("research_status")
        self.standing_path = path("standing_report")
        self.standing = Standing.load(self.standing_path, self.root) if self.standing_path else None
        self.statement_file = path("statement_file", None)
        self.statement = data.get("statement")
        self.audience = data.get("audience", DEFAULT_AUDIENCE)
        if not isinstance(self.audience, str) or not self.audience.strip():
            raise PipelineError("audience must describe the intended reader")
        self.main_theorem = data.get("main_theorem")
        if self.main_theorem is not None and (
            not isinstance(self.main_theorem, str) or not self.main_theorem.strip()
        ):
            raise PipelineError("main_theorem must be a nonempty declaration name")
        hosts = data.get("disallowed_hosts", list(DISALLOWED_HOSTS))
        if not isinstance(hosts, list) or not all(
            isinstance(host, str) and re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*", host)
            for host in hosts
        ):
            raise PipelineError("disallowed_hosts must be a list of hostnames or hostname labels")
        self.disallowed_hosts = tuple(host.lower() for host in hosts)
        self.scope_max_levels = data.get("scope_max_levels", 5)
        if type(self.scope_max_levels) is not int or self.scope_max_levels < 1:
            raise PipelineError("scope_max_levels must be a positive integer")
        self.supply_max_levels = data.get("supply_max_levels", 5)
        if type(self.supply_max_levels) is not int or self.supply_max_levels < 1:
            raise PipelineError("supply_max_levels must be a positive integer")
        self.max_gate_rounds = data.get("max_gate_rounds", 2)
        if type(self.max_gate_rounds) is not int or self.max_gate_rounds < 0:
            raise PipelineError("max_gate_rounds must be a nonnegative integer")
        self.full_review_every_round = data.get("full_review_every_round", False)
        if type(self.full_review_every_round) is not bool:
            raise PipelineError("full_review_every_round must be a boolean")
        self.max_gatefix_proof_shrink = data.get("max_gatefix_proof_shrink", 0.25)
        if (type(self.max_gatefix_proof_shrink) not in (int, float)
                or not 0 <= self.max_gatefix_proof_shrink <= 1):
            raise PipelineError("max_gatefix_proof_shrink must be a fraction from 0 to 1")
        self.exclusions = data.get("exclusions", {})
        if set(self.exclusions) - {"sites", "authors", "topics"} or not all(
            isinstance(values, list) and all(isinstance(value, str) for value in values)
            for values in self.exclusions.values()
        ):
            raise PipelineError("exclusions accepts lists of sites, authors and topics")
        self.key_names = data.get("grade_keys", [])
        if not isinstance(self.key_names, list) or not all(
            isinstance(key, str) and key.strip() for key in self.key_names
        ):
            raise PipelineError("grade_keys must be a list of names or identifiers")
        self.notice_text = data.get("notice_text")
        self.archive_reference = data.get("archive_reference")
        for key in ("notice_text", "archive_reference"):
            value = getattr(self, key)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise PipelineError(f"{key} must be a nonempty string")
        if self.notice_text and "model_families" not in PLACEHOLDER.findall(self.notice_text):
            print("WARNING: notice_text is missing {{model_families}}", file=sys.stderr)
        self.provenance = read_provenance(data.get("provenance"))
        self.provenance_allowlist = data.get("provenance_allowlist", [])
        if not isinstance(self.provenance_allowlist, list) or not all(
            isinstance(phrase, str) and phrase.strip() for phrase in self.provenance_allowlist
        ):
            raise PipelineError("provenance_allowlist must be a list of nonempty literal phrases")
        self.steps = parse_steps(data["steps"])
        if "citefinal-recheck" in self.steps:
            self.steps = parse_steps([*self.steps, "credits"])
        if "paper" in self.steps:
            self.steps = parse_steps([*self.steps, "papercheck", "paperfix"])
        self.overrides = data.get("overrides", {})
        if not isinstance(self.overrides, dict):
            raise PipelineError("overrides must be a table")
        valid_overrides = (set(ORDER) - {"credits"}) | {f"{step}.{label}" for step, panel in self.models.panels.items()
                                        for label in panel}
        for step, settings in self.overrides.items():
            if (step not in valid_overrides or not isinstance(settings, dict)
                    or set(settings) not in ({"level"}, {"entry"})):
                raise PipelineError(f"overrides.{step} must specify one level or model entry")
            field, reference = next(iter(settings.items()))
            entries = self.models.levels if field == "level" else self.models.models
            if not isinstance(reference, str) or reference not in entries:
                raise PipelineError(f"Unknown {field} in overrides.{step}: {reference!r}")
        if not self.project.is_relative_to(self.tool) or not self.planner.is_relative_to(self.tool):
            raise PipelineError("build_project and planner_dir must be under tool_dir")
        for path_to_write in (self.project, self.planner):
            if overlaps(path_to_write, self.archive):
                raise PipelineError("Build outputs must be separate from archive_source")

    @classmethod
    def load(cls, path, models_file=None, *, contract_cards=None):
        with path.open("rb") as stream:
            data = tomllib.load(stream)
        if contract_cards is not None:
            data["contract_cards"] = contract_cards
        return cls(data, path.resolve().parent, models_file)

    def folder(self, step):
        return self.work / f"{self.target}-{step}"

    def job_folders(self, step, gate_round=None):
        folder = self.folder(f"{step}-r{gate_round}" if gate_round is not None else step)
        if step in PANELS:
            return [(folder / label, label) for label in self.models.panels[step]]
        return [(folder, None)]

    def settings(self, step, member=None):
        override = self.overrides.get(f"{step}.{member}") or self.overrides.get(step)
        if override:
            return self.models.resolve(next(iter(override.values())))
        if member is not None:
            return self.models.panels[step][member]
        return self.models.resolve(STEPS[step].level)

    def exclusion_text(self):
        parts = []
        for field in ("sites", "authors", "topics"):
            if values := self.exclusions.get(field):
                parts.append(f"{field}: " + "; ".join(values))
        if not parts:
            return "Keep the comparison blind. Skip the original write-up and commentary on it."
        return ("Hard exclusions, to keep the test blind: do not open or use material matching "
                + " | ".join(parts) + ".")


@dataclass(frozen=True)
class Job:
    step: str
    folder: Path
    cwd: Path
    prompt: str
    engine: Model
    write: bool
    outputs: tuple[tuple[Path, ...], ...]
    inputs: tuple[tuple[Path, str], ...]
    literature_lines: Path | None = None
    grader: str | None = None
    generated: tuple[tuple[str, str], ...] = ()
    gate_round: int | None = None
    retry: bool = False
    gate_previous: dict[str, str] | None = None
    gatefix_baseline: Path | None = None
    contract_cards: bool = False
    format_repair: bool = False
    loss_repair: bool = False

    @property
    def role(self):
        return f"{self.step}/{self.grader}" if self.grader else self.step

    @property
    def name(self):
        step = f"{self.step}-r{self.gate_round}" if self.gate_round is not None else self.step
        if self.loss_repair:
            return f"{step}/loss-repair"
        return f"{step}/{self.grader}" if self.grader else step

    @property
    def log(self):
        if self.step.startswith("release-"):
            suffix = "-format-repair" if self.format_repair else ""
            suffix += "-retry" if self.retry else ""
            return self.folder / f"{self.engine.backend}{suffix}.log"
        return self.folder / ("codex-retry.log" if self.retry else "codex.log")

    @property
    def task(self):
        if self.format_repair:
            return self.folder / "TASK-format-repair.md"
        return self.folder / ("TASK-retry.md" if self.retry else "TASK.md")

    @property
    def marker(self):
        return self.folder / ".incomplete"

    @property
    def manifest(self):
        return self.folder / "step-manifest.json"

    @property
    def model(self):
        return self.engine.model

    @property
    def effort(self):
        return self.engine.effort

    @property
    def response(self):
        return self.folder / (".model-result-retry.txt" if self.retry else ".model-result.txt")


CLAUDE_LIMIT = re.compile(
    r"^\s*(?:you(?:['’]ve| have) (?:hit|reached) (?:your|the) (?:[\w-]+ )*limit\b"
    r"|(?:claude ai )?usage limit (?:reached|exceeded)\b"
    r"|(?:session|weekly|rate|\d+-hour) limit (?:reached|exceeded)\b|rate.limit.error\b)",
    re.IGNORECASE,
)
SHORT_CLAUDE_LIMIT = re.compile(r"\blimit\s+(?:reached|exceeded|resets)\b", re.IGNORECASE)


def log_events(log):
    # Claude's verbose JSON is an array. Also accept JSON lines and legacy Codex logs.
    if log.lstrip().startswith("["):
        try:
            events = json.loads(log)
        except ValueError:
            pass
        else:
            if isinstance(events, list):
                yield from (event for event in events if isinstance(event, dict))
                return
    for line in log.splitlines():
        message = line.removeprefix("[codex]").lstrip()
        if message.startswith(("{", "[")):
            try:
                events = json.loads(message)
            except ValueError:
                continue
            if isinstance(events, dict):
                yield events
            elif isinstance(events, list):
                yield from (event for event in events if isinstance(event, dict))


def claude_final(job, log):
    events = list(log_events(log))
    result = next((event for event in reversed(events) if event.get("type") == "result"), {})
    final = result.get("result")
    final = final if isinstance(final, str) else ""
    limit_event = any(event.get("type") == "rate_limit_event"
                      and event.get("rate_limit_info", {}).get("status") == "rejected"
                      for event in events)
    reply = final or log
    if CLAUDE_LIMIT.match(reply) or (len(reply) < 400 and SHORT_CLAUDE_LIMIT.search(reply)) or limit_event:
        raise PipelineError(f"{job.name}: Claude subscription usage limit; see {job.log}")
    init = next((event for event in events if event.get("subtype") == "init"), {})
    if job.engine.refuse_api_key and init.get("apiKeySource") != "none":
        raise PipelineError(f"{job.name}: could not verify Claude subscription login; see {job.log}")
    if result.get("is_error") or result.get("subtype") != "success" or not final.strip():
        raise PipelineError(f"{job.name}: Claude returned no successful result; see {job.log}")
    return final


TOKEN_FIELDS = {"input_tokens", "output_tokens", "total_tokens", "cached_input_tokens",
                "reasoning_output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"}
TEXT_TOKEN_TOTAL = re.compile(r"(?im)^[ \t]*(?:\[codex\][ \t]*)?tokens used\s*[:=]?\s*"
                              r"([0-9]+(?:,[0-9]{3})*)[ \t]*$")
CODEX_THREAD_READY = re.compile(r"(?m)^\[codex\] Thread ready "
                                r"\(([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})\)\.$")


def token_fields(usage):
    if not isinstance(usage, dict):
        return {}
    return {key: count for key, count in usage.items()
            if key in TOKEN_FIELDS and type(count) is int and count >= 0}


def codex_session_usage(log):
    threads = set(CODEX_THREAD_READY.findall(log))
    for event in log_events(log):
        thread = event.get("thread_id")
        if event.get("type") == "thread.started" and isinstance(thread, str) and re.fullmatch(
            r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", thread
        ):
            threads.add(thread)
    if len(threads) != 1:
        return {}
    thread = threads.pop()
    try:
        configured_home = os.environ.get("CODEX_HOME")
        home = Path(configured_home) if configured_home else Path.home() / ".codex"
        rollouts = list((home / "sessions").glob(f"*/*/*/rollout-*-{thread}.jsonl"))
        if len(rollouts) != 1:
            return {}
        latest = {}
        with rollouts[0].open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if '"token_count"' not in line:
                    continue
                for event in log_events(line):
                    payload = event.get("payload")
                    if event.get("type") != "event_msg" or not isinstance(payload, dict):
                        continue
                    info = payload.get("info")
                    if payload.get("type") == "token_count" and isinstance(info, dict):
                        # Each snapshot already includes the preceding requests in this thread.
                        latest = token_fields(info.get("total_token_usage")) or latest
        return latest
    except (OSError, RuntimeError):
        return {}


def token_usage(log, *, codex=False):
    turns = {}
    summary = {}
    for event in log_events(log):
        fields = token_fields(event.get("usage"))
        if event.get("type") == "turn.completed":
            for key, count in fields.items():
                turns[key] = turns.get(key, 0) + count
        elif fields:
            summary.update(fields)
    if matches := TEXT_TOKEN_TOTAL.findall(log):
        summary.setdefault("total_tokens", int(matches[-1].replace(",", "")))
    session = codex_session_usage(log) if codex else {}
    return (session | turns | summary) or "unknown"


# TeX writes the "ignored:" glue notice only to its transcript.
TEX_FINAL_DIAGNOSTIC = re.compile(
    r"^[ \t]*(?:(?:![ \t]*|[^\n]+:\d+:[ \t]*)?Infinite\s+glue\s+shrinkage\b"
    r"|Package\s+longtable\s+Warning\b)[^\n]*", re.MULTILINE | re.IGNORECASE,
)
TEX_OVERFULL_HBOX = re.compile(r"^Overfull \\hbox \((\d+(?:\.\d+)?)pt too wide\)[^\n]*", re.MULTILINE)
HUMAN_CHECK_WORDING = re.compile(
    r"(?<!\.)\b(?:by\s+hand|hand[\s\-‐‑–]*(?:check|verif)\w*|manually"
    r"|manual\s+(?:check\w*|verification|inspection)"
    r"|by\s+(?:an?\s+)?human(?![-‐‑–]\w)"
    r"|(?:check|verif|review|inspect|validat)\w*\s+by\s+the\s+author(?!\s+of\b)"
    r"|by\s+inspection|inspected)\b", re.IGNORECASE,
)
TEX_INLINE_CODE = r"\\(?:texttt|lean)\s*\{(?P<tex>(?:\\.|[^{}]|\{[^{}]*\})*)\}"
INLINE_CODE = re.compile(
    r"(?<!`)(?P<ticks>`+)(?!`)(?P<markdown>[^\n]+?)(?<!`)(?P=ticks)(?!`)"
    rf"|{TEX_INLINE_CODE}"
)
NON_PROSE_BLOCK_PATTERN = (
    r"<!--.*?(?:-->|\Z)"
    r"|^[ \t]{0,3}(?P<fence>(?P<mark>[`~])(?P=mark){2,})[^\n]*\n"
    r".*?(?:^[ \t]{0,3}(?P=fence)(?P=mark)*[ \t]*$|\Z)"
    r"|\\begin\{(?P<env>thebibliography|lstlisting|minted|[vV]erbatim\*?|comment)\}"
    r".*?(?:\\end\{(?P=env)\}|\Z)"
)
MARKDOWN_NON_PROSE = re.compile(
    NON_PROSE_BLOCK_PATTERN + r"|^(?:\t| {4})\S[^\n]*|^[ \t]{0,3}\[[^]\n]+\]:[^\n]*",
    re.MULTILINE | re.DOTALL,
)
LATEX_NON_PROSE = re.compile(
    NON_PROSE_BLOCK_PATTERN + r"|(?<!\\)(?:\\\\)*%[^\n]*"
    r"|\\verb\*?(?P<delimiter>[^\w\s])[^\n]*?(?P=delimiter)",
    re.MULTILINE | re.DOTALL,
)
TEX_CITATION_COMMAND = r"\\(?ai:(?:[A-Za-z]*cite[A-Za-z]*|bibliography|addbibresource)(?![A-Za-z]))\*?"
TEX_CITATION = re.compile(rf"(?P<tex_citation>{TEX_CITATION_COMMAND})")
TEX_ARGUMENT_START = re.compile(r"(?:\s|%[^\n]*\n)*([\[({])")
TEX_ARGUMENT_TOKEN = re.compile(r"\\.|%[^\n]*|[{}\])]")
CITATION_TITLE = re.compile(
    r'(?:“[^”\n]+”|``[^`\n]+\'\'|"[^"\n]+"|\*[^*\n]+\*|\\(?:emph|textit)\{[^{}\n]+\})'
    r"(?=\]?[\s~]*[,.;]?[\s~]*(?:\[[^\]\n]+\]|\((?:[^()\n]*\b\d{4}\b[^()\n]*|https?://[^()\n]+)\)"
    r"|\\cite\w*\b))"
)
MARKDOWN_LINK_TARGET = re.compile(
    r"""(?<=\])\(<?https?://[^\s)>]+>?(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'))?\)"""
)
LEAN_IDENTIFIER = re.compile(r"[^\W\d][\w']*(?:\.[^\W\d][\w']*)*")
LEAN_NAMESPACE_SEGMENTS = {"nat", "int", "rat", "real", "list", "array", "set", "finset", "multiset"}
FILE_EXTENSIONS = {
    "lean", "olean", "ilean", "tex", "bib", "pdf", "md", "txt", "html", "json", "jsonl", "toml",
    "yaml", "yml", "csv", "tsv", "log", "tar", "gz", "tgz", "bz2", "xz", "zip", "7z", "zst",
    "py", "sh", "js", "css", "png", "jpg", "jpeg", "svg",
}
VERDICT_WORDS = {"pass", "fail", "with", "fixes", "minor", "blocking", "math_error"}
HEADING_NUMBER_PATTERN = r"\(?\d+(?:\.\d+)*[.)]?(?:[ \t]+|$)"
PROSE_HEADING = re.compile(
    r"^[ \t]*(?:(#{1,6})[ \t]+(.+?)[ \t]*#*"
    r"|\\(part|chapter|section|subsection|subsubsection|paragraph|subparagraph)\*?\{([^{}]+)\}.*"
    r"|([^\n]+)\n([=-])+[ \t]*|(?:" + HEADING_NUMBER_PATTERN
    + r")?(?:\*\*|__)(.+?)(?:\*\*|__)[ \t]*)$", re.MULTILINE,
)
TEX_HEADING_LEVEL = {name: level for level, name in enumerate(
    ("part", "chapter", "section", "subsection", "subsubsection", "paragraph", "subparagraph"), -1
)}
HEADING_NUMBER = re.compile("^" + HEADING_NUMBER_PATTERN)
REFERENCE_HEADING = re.compile(r"(?:references|bibliography|works cited|literature cited)\b", re.IGNORECASE)
BIB_ENTRY = re.compile(r"(?m)^ {0,3}(?:[-+*]|\d+[.)]|\[[^]\n]+\]:?)[ \t]+")
BIB_YEAR = re.compile(r"\b[12]\d{3}\b")
BIB_TITLE = re.compile(r"(?<!\w)(?:\*{1,2}([^*\n]+)\*{1,2}|_([^_\n]+)_|[“\"]([^”\"\n]+)[”\"])")
BIB_SENTENCE = re.compile(r"(?<!\b[A-Z])\.\s+|;\s+")
BIB_VENUE = re.compile(r"\b(?:journal|proceedings|transactions|annals|press|publisher)\b", re.IGNORECASE)
PROOF_REFERENCES = re.compile(
    r"^[ \t]{0,3}\[[^]\n]+\]:[^\n]*"
    r"|\\begin\{thebibliography\}.*?(?:\\end\{thebibliography\}|\Z)"
    r"|^[ \t]*\\(?:bibliography|printbibliography)\b[^\n]*", re.MULTILINE | re.DOTALL,
)
PROOF_WORD = re.compile(r"\b\w+(?:['’-]\w+)*")
OPTIONAL_LABEL = re.compile(r"\([ \t]*not[ \t]+formali[sz]ed[ \t]*\)", re.IGNORECASE)
OPTIONAL_MARK = re.compile(r"†|" + OPTIONAL_LABEL.pattern, re.IGNORECASE)
OPTIONAL_TITLE = re.compile(
    r"(?:worked\s+)?examples?\b|alternatives?\b|related\s+estimates?\b", re.IGNORECASE
)
OPTIONAL_ENV = re.compile(r"\\(begin|end)\{([\w*]+)\}")
ROLE_HEADING = "role in the whole proof"
ROLE_LABEL = re.compile(
    r"(?im)^[ \t]*(?:\*\*|__)?role in the whole proof(?:\*\*|__)?[.:—–-]"
)
CONDITIONAL_ROUTE = re.compile(
    r"\b(?:assuming|conditional\s+on|under\s+(?:the\s+)?(?:\w+\s+){0,3}hypotheses)\b",
    re.IGNORECASE,
)
DISCHARGED_ROUTE = re.compile(
    r"\b(?:all\b[^.!?]{0,100}\b(?:are|were|have\s+been)\s+(?:discharged|supplied|proved|constructed)"
    r"|(?:discharges|supplies|proves|constructs)\s+all)\b", re.IGNORECASE,
)
SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?])\s+|\n\s*\n")
PIPE_TABLE = re.compile(
    r"(?m)^(?P<header>[^\n]*\|[^\n]*)\n"
    r"(?=[^\n]*\|)[ \t]*\|?[ \t]*:?-+:?(?:[ \t]*\|[ \t]*:?-+:?)*[ \t]*\|?[ \t]*(?=\n|$)"
    r"(?:\n[^\n]*\|[^\n]*)*"
)
DEFINITION_CUE = re.compile(
    r"\s*(?:(?:is|means|denotes|names|records|represents|defines|asserts|states|bounds|gives|says)\s+"
    r"(?!used\b|mentioned\b|cited\b)|,\s*(?:the|an?)\s+|[:—–]\s*)\w", re.IGNORECASE,
)
ROOT_CHECK_LABELS = ("Root build", "Root axiom check")
VERIFICATION_LABELS = (*ROOT_CHECK_LABELS, "Route axiom check")
NOT_REBUILT = "not rebuilt by this pipeline"
PROVENANCE_LINT_REPORT = "provenance-lint.txt"
PAPER_PREFLIGHT_REPORT = "assembly-provenance-lint.txt"
GATEFIX_DIFF = "gatefix-removed-sentences.diff"
GATEFIX_RETRY_DIFF = "gatefix-retry-removed-sentences.diff"
GATEFIX_SENTENCE_LIMIT = 15
IDEA_MARKERS = re.compile(
    r"\b(?:because|so that|fails|cannot|does not suffice|instead|follows|as in|classical|precedent)\b",
    re.IGNORECASE,
)
RELEASE_BLOCKED = "RELEASE-BLOCKED.md"
POSTING_BLOCK = "DO NOT POST: release blocked, see RELEASE-BLOCKED.md"


def whitespace_mask(text):
    return re.sub(r"[^\n]", " ", text)


def tex_argument_end(text, start, opening):
    closing = {"{": "}", "[": "]", "(": ")"}[opening]
    depth = 0
    for match in TEX_ARGUMENT_TOKEN.finditer(text, start):
        token = match[0]
        if token == closing and depth == 0:
            return match.end()
        if token == "{":
            depth += 1
        elif token == "}":
            if depth == 0:
                break
            depth -= 1
    return None


def tex_citation_end(text, start):
    # Multicites can start with parenthesized notes and repeat the optional
    # and braced arguments. Stop at the last brace so trailing prose stays editable.
    cursor = end = start
    while argument := TEX_ARGUMENT_START.match(text, cursor):
        opening = argument[1]
        if opening == "(" and end != start:
            break
        cursor = tex_argument_end(text, argument.end(), opening)
        if cursor is None:
            break
        if opening == "{":
            end = cursor
    return end


def replace_citation_aware_inlines(text, pattern, replacement):
    parts = []
    cursor = end = 0
    while match := pattern.search(text, end):
        end = match.end()
        if match["tex_citation"]:
            end = tex_citation_end(text, end)
            if end == match.end():
                continue
        parts.extend((text[cursor:match.start()], replacement(match, text[match.start():end])))
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def prose_heading(match):
    hashes, markdown, section, tex, setext, underline, bold = match.groups()
    if markdown:
        return len(hashes), markdown
    if tex:
        return TEX_HEADING_LEVEL[section], tex
    if bold:
        return 6, bold
    return (1 if underline == "=" else 2), setext


def heading_title(heading):
    return HEADING_NUMBER.sub("", prose_heading(heading)[1].strip(" \t*_")).strip(" \t*_").casefold()


def bibliography_entry_spans(text):
    for first, end in reference_ranges(text):
        heading = PROSE_HEADING.match(text, first)
        offset = heading.end()
        section = text[offset:end]
        entries = list(BIB_ENTRY.finditer(section))
        starts = [(match.start(), match.end()) for match in entries] or [
            (start + len(part) - len(part.lstrip()), start)
            for start, stop in paragraphs(section) if (part := section[start:stop]).strip()
        ]
        for (start, body), (stop, _) in zip(starts, starts[1:] + [(len(section), len(section))]):
            yield offset + start, offset + body, offset + stop


def bibliography_entries(text):
    for start, body, stop in bibliography_entry_spans(text):
        yield text.count("\n", 0, start) + 1, text[body:stop]


BIB_LABEL = re.compile(r"^\s*(?:[-+*]\s+)?(?:\[([^]\n]+)\]:?|(\d+)[.)]\s)")
BODY_BRACKETS = re.compile(
    r"(?<![\\!])\[([^]\n]+)\](?:\[([^]\n]*)\]|\(([^)\n]*)\))?"
)
CITE_KEY = re.compile(r"@([\w][\w:./+?-]*)")
AUTHOR_YEAR = re.compile(r"\b([^\W\d_][\w'’-]*)\s*\(?(?:,\s*)?([12]\d{3}[a-z]?)\b", re.I)


def citation_key(label):
    return " ".join(label.lstrip("@").casefold().split())


def bibliography_keys(text):
    keys = set()
    for start, body, stop in bibliography_entry_spans(text):
        entry = text[start:stop].rstrip("\r\n")
        keys.update(external_urls(entry))
        label = BIB_LABEL.match(entry)
        if label:
            keys.add(citation_key(label[1] or label[2]))
            body = max(body, start + label.end())
        content = text[body:stop].strip()
        if title := BIB_TITLE.search(content):
            authors = content[:title.start()]
            if (name := re.search(r"([^\W\d_][\w'’-]*)\s*[.,]?\s*$",
                                  re.split(r"\s+(?:and|&)\s+|;", authors, maxsplit=1)[0])):
                surname = citation_key(name[1])
                keys.add(surname)
                if year := BIB_YEAR.search(content[title.end():]):
                    keys.add(f"{surname} {year[0]}")
    return keys


def body_citation_keys(text, known):
    body = mask_reference_sections(text)
    for pattern in (MARKDOWN_NON_PROSE, INLINE_CODE):
        body = pattern.sub(lambda match: whitespace_mask(match[0]), body)
    # Brackets in inline and display math are often intervals or equivalence classes.
    body = re.sub(r"(?<!\\)\$\$.*?\$\$|(?<!\\)\$[^$\n]*\$|\\\(.*?\\\)|\\\[.*?\\\]",
                  lambda match: whitespace_mask(match[0]), body, flags=re.DOTALL)
    for match in BODY_BRACKETS.finditer(body):
        label, reference, link = match.groups()
        if link is not None:
            urls = list(external_urls(link))
            if urls and citation_key(label) not in known:
                yield from urls
                continue
            if not urls:
                continue
        label = reference or label
        if keys := CITE_KEY.findall(label):
            yield from map(citation_key, keys)
            continue
        for part in label.split(";"):
            key = citation_key(part)
            if key in known or key.isdigit():
                yield key
            elif re.fullmatch(r"\s*\d+(?:\s*,\s*\d+)+\s*", part):
                yield from (number.strip() for number in part.split(","))
            elif year := AUTHOR_YEAR.search(part):
                yield citation_key(f"{year[1]} {year[2]}")
            elif "," in part or re.fullmatch(r"\^?[A-Z][\w:-]*", part.strip()):
                yield citation_key(part.split(",", 1)[0])


def bibliography_warnings(path, text):
    for line, entry in bibliography_entries(text):
        entry = re.sub(r"\[([^]\n]+)\]\(https?://[^)\n]+\)", r"\1", entry)
        entry = EXTERNAL_URL.sub("", " ".join(entry.split()))
        entry = re.sub(r"^\[[^]]+\]\s*", "", entry)
        year = BIB_YEAR.search(entry)
        if title := BIB_TITLE.search(entry):
            authors, publication = entry[:title.start()], entry[title.end():]
            title_text = next(part for part in title.groups() if part)
        else:
            authors, title_text, publication = (BIB_SENTENCE.split(entry, maxsplit=2) + ["", ""])[:3]
            if not publication and BIB_VENUE.search(title_text):
                title_text, publication = "", title_text
        venue = re.split(r"(?i)\b(?:doi|isbn|arxiv|source link|available at|retrieved)\b", publication)[0]
        venue = re.sub(r"(?i)\b(?:pp?|pages?|vol(?:ume)?|no|issue|section|theorem|lemma|unverified)\b", "", venue)
        missing = []
        if len(re.findall(r"\b[^\W\d_]+\b", authors)) < 2:
            missing.append("author")
        if not re.search(r"[^\W\d_]", title_text):
            missing.append("title")
        if not re.search(r"[^\W\d_]", venue):
            missing.append("venue/publisher")
        if not year:
            missing.append("year")
        if missing:
            yield f"{path.name}:{line}: bibliography entry may be missing {', '.join(missing)}"


def paper_section(heading):
    return prose_heading(heading)[1].strip(" *").replace("|", "&#124;")


def release_citation_ledger(ledger, assembly):
    """Give historical ledger rows release locations using retained URLs."""
    lines = ledger.splitlines()
    header = next((index for index, line in enumerate(lines) if line.strip() == FINAL_CITATION_HEADER), None)
    if header is None:
        return ledger
    headings = list(PROSE_HEADING.finditer(assembly))
    locations = defaultdict(dict)
    start, section = 0, "Unsectioned body"
    for heading in [*headings, None]:
        end = heading.start() if heading else len(assembly)
        for url in external_urls(assembly[start:end]):
            locations[url][section] = None
        if heading:
            start = heading.end()
            section = paper_section(heading)

    released = ["# Final citation check", "",
                "Paper sections are listed where a retained URL identifies them.", "",
                RELEASE_CITATION_HEADER]
    for line in lines[header + 1:]:
        row = line.strip()
        fields = row.strip("|").split("|", 3)
        if row.startswith("|") and len(fields) == 4 and fields[0].strip().isdigit():
            _, status, url, evidence = (field.strip() for field in fields)
            sections = {} if status == "Removed" else dict.fromkeys(
                section for link in external_urls(url + " " + evidence) for section in locations.get(link, ())
            )
            evidence = re.sub(r"\brecorded at lines? \d+(?:\s*(?:,|and|[-–])\s*\d+)*",
                              "described in the ledger", evidence, flags=re.I)
            line = f"| {', '.join(sections) or '—'} | {status} | {url} | {evidence} |"
        released.append(DRAFT_ASSEMBLY_REFERENCE.sub("the earlier draft", line))
    return "\n".join(released) + "\n"


def statement_and_proof(text):
    """Return the proof text with references and notation tables masked."""
    return proof_extent(text)[0]


def paragraphs(text):
    start = 0
    for separator in re.finditer(r"\r?\n[ \t]*\r?\n(?:[ \t]*\r?\n)*", text):
        yield start, separator.start()
        start = separator.end()
    yield start, len(text)


def optional_ranges(text):
    headings = list(PROSE_HEADING.finditer(text))
    for index, heading in enumerate(headings):
        if OPTIONAL_TITLE.match(heading_title(heading)) or OPTIONAL_MARK.search(heading[0]):
            level, _ = prose_heading(heading)
            end = next((other.start() for other in headings[index + 1:]
                        if prose_heading(other)[0] <= level), len(text))
            yield heading.start(), end

    environments = {}
    markers = list(OPTIONAL_ENV.finditer(text))
    for marker in markers:
        direction, name = marker.groups()
        stack = environments.setdefault(name, [])
        if direction == "begin":
            stack.append(marker)
        elif stack:
            opening = stack.pop()
            first_paragraph = re.split(r"\n[ \t]*\n", text[opening.end():marker.start()], maxsplit=1)[0]
            opening_label = first_paragraph.split(r"\begin{", 1)[0]
            title = re.match(r"\s*\[([^]\n]+)\]", opening_label)
            if (OPTIONAL_TITLE.match(name.replace("*", "")) or name in {"workedexample", "alternativeproof"}
                    or (title and OPTIONAL_TITLE.match(title[1]))
                    or (name not in {"document", "minipage"} and OPTIONAL_MARK.search(opening_label))):
                yield opening.start(), marker.end()

    for start, end in paragraphs(text):
        paragraph = text[start:end]
        if (OPTIONAL_MARK.search(paragraph) and not re.search(
            r"(?i)\bdagger\b[^\n]*†", paragraph
        )) or OPTIONAL_TITLE.match(re.sub(
            r"^[\s>]*(?:(?:[-+*]|\d+[.)])\s+)?[*_]*", "", paragraph
        )):
            yield start, end


def without_optional_material(text):
    spans = sorted(optional_ranges(text))
    parts = []
    end = 0
    for start, stop in spans:
        if start > end:
            parts.append(text[end:start])
        if stop > end:
            parts.append(whitespace_mask(text[max(start, end):stop]))
            end = stop
    return "".join(parts) + text[end:]


def optional_material_counts(text, *, latex=False):
    text = release_prose(PROOF_REFERENCES.sub(lambda match: whitespace_mask(match[0]), text), latex=latex)
    required = without_optional_material(text)
    if latex:
        text, required = (OPTIONAL_ENV.sub("", part) for part in (text, required))
    total = len(PROOF_WORD.findall(text))
    return total - len(PROOF_WORD.findall(required)), total


def optional_material_summary(optional, total):
    return f"Labelled optional material: {optional}/{total} words ({optional / total:.1%}, excluding references)."


def optional_material_finding(text):
    optional, total = optional_material_counts(text)
    if optional * 5 > total:
        return (optional_material_summary(optional, total)
                + " The share exceeds the 20% blocking threshold. Cut optional material to about 15% or less.")
    return None


def route_paragraph_problems(text, route, *, latex=False):
    prose = release_prose(text, latex=latex)
    headings = list(PROSE_HEADING.finditer(prose))
    sections = []
    heading_starts = set()
    for index, heading in enumerate(headings):
        if heading_title(heading).startswith(ROLE_HEADING):
            heading_starts.add(heading.start())
            end = headings[index + 1].start() if index + 1 < len(headings) else len(prose)
            body = prose[heading.end():end].lstrip()
            sections.append(heading[0] + "\n" + body[:next(paragraphs(body))[1]])
    sections.extend(
        prose[match.start():match.start() + next(paragraphs(prose[match.start():]))[1]]
        for match in ROLE_LABEL.finditer(prose)
        if match.start() not in heading_starts
    )
    if route.get("status") in {"not_found", "timed_out", "unavailable"} and (
        not sections or any(not re.search(r"\bstops\b", section, re.IGNORECASE) for section in sections)
    ):
        yield '“Role in the whole proof” must say where the trace stops when the route cannot be verified'
    inputs = route.get("hypothesis_inputs", ())
    sections = [" ".join(section.replace(r"\_", "_").replace("~", " ").split()) for section in sections]
    if any(entry["status"] == "assumed" for entry in inputs):
        if not sections or any(not CONDITIONAL_ROUTE.search(section) or
                               re.search(r"\bunconditionally\b", section, re.I) for section in sections):
            yield ('“Role in the whole proof” must use conditional wording for inputs assumed by the main theorem')
    elif inputs and all(entry["status"] == "discharged" for entry in inputs):
        if not sections or any(not DISCHARGED_ROUTE.search(section) for section in sections):
            yield '“Role in the whole proof” must say the archive discharges all recorded route inputs'


def proof_extent(text):
    text = PROOF_REFERENCES.sub(lambda match: whitespace_mask(match[0]), text)
    heading_text = MARKDOWN_NON_PROSE.sub(lambda match: whitespace_mask(match[0]), text)
    headings = PROSE_HEADING.finditer(heading_text)
    start = 0
    notation = False
    sections = []
    for heading in [*headings, None]:
        end = heading.start() if heading else len(text)
        section = text[start:end]
        for table in reversed(list(PIPE_TABLE.finditer(section))):
            if notation or re.search(r"\b(?:notation|symbol)\b", table["header"], re.IGNORECASE):
                section = section[:table.start()] + whitespace_mask(table[0]) + section[table.end():]
        sections.append(section)
        if heading is None:
            break
        title = heading_title(heading)
        if (title.startswith(("context", "role in the whole proof")) or REFERENCE_HEADING.match(title)
                or re.match(r"notes\b", title)):
            break
        sections.append(text[end:heading.end()])
        start = heading.end()
        notation = title.startswith("notation")
    return "".join(sections), prose_heading(heading)[1].strip() if heading else None


def gatefix_word_extent(text, *, proof_only):
    if proof_only:
        proof, heading = proof_extent(text)
        return without_optional_material(proof), heading
    return mask_reference_sections(PROOF_REFERENCES.sub(lambda match: whitespace_mask(match[0]), text)), None


def gatefix_length_diff(previous, old_text, assembly, new_text, limit, *, proof_only):
    before, old_heading = gatefix_word_extent(old_text, proof_only=proof_only)
    after, new_heading = gatefix_word_extent(new_text, proof_only=proof_only)
    old_count, new_count = (len(PROOF_WORD.findall(part)) for part in (before, after))
    if old_count == 0 or (old_count - new_count) / old_count <= limit:
        return None
    scope = "statement and proof" if proof_only else "whole draft excluding references"
    summary = f"{scope} shrank from {old_count} to {new_count} words (limit {limit * 100:g}%)"
    if old_heading or new_heading:
        summary += f"; proof boundaries: {old_heading or 'end of draft'} → {new_heading or 'end of draft'}"
    sentences = [[" ".join(sentence.split()) for sentence in SENTENCE_BOUNDARY.split(part) if sentence.strip()]
                 for part in (before, after)]
    diff = unified_diff(*sentences, fromfile=previous.name, tofile=assembly.name, n=0, lineterm="")
    return summary, "\n".join(diff) + "\n"


def draft_sentence_spans(text, *, contiguous=False):
    """Locate prose sentences in the original Markdown."""
    prose = MARKDOWN_NON_PROSE.sub(lambda match: whitespace_mask(match[0]), text)
    prose = PROSE_HEADING.sub(lambda match: whitespace_mask(match[0]), prose)
    prose = PIPE_TABLE.sub(lambda match: whitespace_mask(match[0]), prose)
    boundaries = MARKDOWN_LINK_TARGET.sub(lambda match: re.sub(r"\S", "x", match[0]), prose)
    boundaries = INLINE_CODE.sub(lambda match: re.sub(r"\S", "x", match[0]), boundaries)
    start = 0
    for boundary in [*SENTENCE_BOUNDARY.finditer(boundaries), None]:
        end = boundary.start() if boundary else len(text)
        part = prose[start:end]
        if part.strip():
            first = start + len(part) - len(part.lstrip())
            last = start + len(part.rstrip())
            if not contiguous or text[first:last] == prose[first:last]:
                yield first, last
        if boundary:
            start = boundary.end()


def draft_sentences(text):
    """Split prose into sentences and retain their inclusive draft line ranges."""
    newlines = [match.start() for match in re.finditer("\n", text)]
    return [(" ".join(text[first:end].split()),
             bisect_right(newlines, first) + 1, bisect_right(newlines, end - 1) + 1)
            for first, end in draft_sentence_spans(text)]


def removed_idea_sentences(previous, revised, ledger):
    """Flag removed prose by wording, checked quotations, or fetched URLs."""
    quotes, urls = set(), set()
    for line in gate_prose_lines(ledger):
        if line is None or not line.strip().startswith("|"):
            continue
        fields = re.split(r"(?<!\\)\|", line.strip().strip("|"), maxsplit=5)
        if len(fields) != 6 or report_keyword(fields[3]).casefold() != "confirmed":
            continue
        quote = " ".join(fields[1].replace(r"\|", "|").split()).strip(" \"'“”‘’`…")
        if quote:
            quotes.add(quote)
        urls.update(external_urls(fields[4]))

    # Ledger line numbers refer to the pre-gatefix draft. Match content across rounds.
    retained = {sentence for sentence, _, _ in draft_sentences(mask_reference_sections(revised))}
    return [(sentence, first, last)
            for sentence, first, last in draft_sentences(mask_reference_sections(previous))
            if sentence not in retained and (IDEA_MARKERS.search(sentence)
                                              or any(quote in sentence for quote in quotes)
                                              or urls.intersection(external_urls(sentence)))]


def gatefix_citations(folder, round_number, previous=None, *, paths=None, include_quotes=False,
                      evidence=None):
    citations = {}
    if paths is None:
        paths = sorted(path.relative_to(folder).as_posix()
                       for pattern in ("gate/*/report.md", "original-gate/*/*/report.md")
                       for path in folder.glob(pattern))
    for dest in paths:
        if not dest.startswith("gate/"):
            continue
        _, model, _ = dest.split("/")
        report = (folder / dest).read_text(encoding="utf-8")
        result = gate_assessment(report, round_number=round_number, model=model, previous=previous,
                                 include_quotes=include_quotes, finding_evidence=evidence)
        for reference, locations in result.get("draft_locations", {}).items():
            citations.setdefault(reference, []).append(locations)
        for reference in result["open_findings"]:
            citations.setdefault(reference, [])
        if include_quotes and evidence is not None:
            for reference, details in evidence.items():
                if reference.startswith(f"r{round_number}/{model}/"):
                    locations = citations.setdefault(reference, [])
                    if ranges := loss_cut_locations(details):
                        locations.append(ranges)
        for reference, row in result.get("resolutions", {}).items():
            if row["status"] == "NOT RESOLVED":
                detail = row["evidence"].replace(r"\|", "|")
                if evidence is not None:
                    evidence[reference].append(detail)
                if GATE_DRAFT_LINES.search(detail) or GATE_DRAFT_SENTENCE.search(detail):
                    citations[reference].append([detail])
                if include_quotes and (ranges := loss_cut_locations([detail])):
                    citations[reference].append(ranges)
    for dest in paths:
        if not dest.startswith("original-gate/"):
            continue
        _, round_label, model, _ = dest.split("/")
        report = (folder / dest).read_text(encoding="utf-8")
        origin = gate_assessment(report, round_number=int(round_label[1:]), model=model,
                                 include_quotes=include_quotes, finding_evidence=evidence)
        for reference, locations in origin.get("draft_locations", {}).items():
            if reference in citations and not citations[reference]:
                # An old sentence can still identify the target after its line numbers have shifted.
                quotes = [location for location in locations if GATE_DRAFT_SENTENCE.match(location)]
                if quotes:
                    citations[reference].append(quotes)
    return citations


@dataclass(frozen=True)
class GatefixLoss:
    sentence: str
    first: int
    last: int
    reason: str = ""
    match: str = ""
    dropped: tuple[str, ...] = ()


LOSS_STOPWORDS = frozenset("""
    a an and are as at be been being by for from had has have in is it its of on or that the
    here their them then there these they this those to was we were which who will with would
""".split())
LOSS_TOKENS = re.compile(
    r"\$\$.*?\$\$|\$(?:\\.|[^$\\])+\$|\\\(.*?\\\)|\\\[.*?\\\]"
    r"|[\w]+(?:[-’'][\w]+)*|[=<>≠≤≥∈∉∣∤⇒→±×÷]", re.S,
)
LOSS_PINPOINT = re.compile(r"`[^\n`]*?\.lean(?::[^\n`]*)?`|\b[\w./-]+\.lean:\d+(?:[-–]\d+)?")
LOSS_LABEL = re.compile(r"^(?:(?:\*\*)?(?:Heuristic|Proof|Decision \d+)[.:](?:\*\*)?\s+)+", re.I)
LOSS_QUOTE = re.compile(r'^["“«](.*)["”»]$')


def loss_tokens(sentence):
    sentence = LOSS_LABEL.sub("", MARKDOWN_LINK_TARGET.sub("", LOSS_PINPOINT.sub("", sentence)))
    tokens = []
    for match in LOSS_TOKENS.finditer(sentence):
        token = match[0]
        if token.startswith(("$", "\\(", "\\[")):
            math = token.strip("$") if token.startswith("$") else token[2:-2]
            # Keep symbols and operators, ignoring TeX spacing and math delimiters.
            tokens.extend("math:" + part for part in re.findall(
                r"\\[A-Za-z]+|[\w]+|[^\s]", re.sub(r"\\(?:[,;! ]|quad\b|qquad\b)", "", math)
            ))
        else:
            word = re.sub(r"['’]s$", "", token.casefold()).replace("’", "'")
            tokens.extend(part for part in word.split("-") if part not in LOSS_STOPWORDS)
    return Counter(tokens)


def loss_targets(sentences, citations):
    by_line = Counter(line for _, first, last in sentences for line in range(first, last + 1))
    targets = defaultdict(set)
    range_targets = defaultdict(set)
    quoted_lines = set()
    for reference, reports in citations.items():
        for locations in reports:
            quotes, ranges = [], []
            for location in locations:
                if location.startswith(LOSS_CUT_LOCATION):
                    continue
                quote = GATE_DRAFT_SENTENCE.search(location)
                if quote:
                    excerpt = " ".join(quote[1].split())
                    wrapped = LOSS_QUOTE.fullmatch(excerpt)
                    quotes.append(wrapped[1] if wrapped else excerpt)
                if match := GATE_DRAFT_LINES.search(location, 0, quote.start() if quote else len(location)):
                    for span in re.split(r"\s*,\s*", match[1]):
                        ends = re.split(r"\s*[-–]\s*", span)
                        ranges.append((int(ends[0]), int(ends[-1])))
            for i, (sentence, first, last) in enumerate(sentences):
                in_range = not ranges or any(low <= first and last <= high for low, high in ranges)
                if not in_range:
                    continue
                if quotes:
                    for quote in quotes:
                        if quote and (quote in sentence or sentence in quote):
                            quoted_lines.update(range(first, last + 1))
                            targets[i].add((reference, quote if quote in sentence else sentence))
                elif any(low <= first and last <= high for low, high in ranges):
                    range_targets[i].add(reference)
    for i, references in range_targets.items():
        sentence, first, last = sentences[i]
        # A range across a mixed paragraph does not override a precise target on the same line.
        if any(line not in quoted_lines or by_line[line] == 1 for line in range(first, last + 1)):
            targets[i].update((reference, sentence) for reference in references)
    return targets


def gatefix_losses(previous, revised, citations):
    """Find old prose whose best match no longer carries all its substantive tokens."""
    old = draft_sentences(mask_reference_sections(previous))
    new = [sentence for sentence, _, _ in draft_sentences(mask_reference_sections(revised))]
    after = set(new)
    old_texts = [sentence for sentence, _, _ in old]
    unchanged = {i for block in SequenceMatcher(None, old_texts, new, autojunk=False).get_matching_blocks()
                 for i in range(block.a, block.a + block.size)}
    tokens = [loss_tokens(sentence) for sentence in new]
    totals = [bag.total() for bag in tokens]
    by_token = defaultdict(list)
    for i, bag in enumerate(tokens):
        for token in bag:
            by_token[token].append(i)
    targets = loss_targets(old, citations)
    items = []
    for i, (sentence, first, last) in enumerate(old):
        if i in unchanged:
            continue
        if sentence in after:
            items.append(GatefixLoss(sentence, first, last, "present elsewhere"))
            continue
        # Bare section labels and incomplete Markdown fragments are not prose sentences.
        if not re.search(r"""[.!?](?:['"’”*_\])]|\s|$)""", sentence):
            continue
        before = loss_tokens(sentence)
        if not before:
            continue
        candidates = {j for token in before for j in by_token[token]}
        best = None
        if candidates:
            size = before.total()
            scored = {}
            for j in candidates:
                overlap = sum(min(count, tokens[j][token]) for token, count in before.items())
                scored[j] = (overlap == size, 2 * overlap / (size + totals[j]))
            top = max(scored.values())
            best = max((j for j in sorted(candidates) if scored[j] == top),
                       key=lambda j: SequenceMatcher(None, sentence.split(), new[j].split()).ratio())
        missing = before - tokens[best] if best is not None else before
        reason = ("same substantive tokens" if not missing else ", ".join(sorted({
            reference for reference, quote in targets[i]
            if quote == sentence or missing <= loss_tokens(quote)
        })))
        items.append(GatefixLoss(sentence, first, last, reason,
                                 new[best] if best is not None else "", tuple(missing.elements())))
    return items


LOSS_CONNECTIVE = re.compile(
    r"\b(?:hence|so|because|forc(?:e|es|ed|ing)|impl(?:y|ies|ied|ying)|giv(?:e|es|ing)|"
    r"therefore|thus|by|since|which means|contradiction)\b", re.I,
)
LOSS_MATH = re.compile(
    r"[=<>≠≤≥∈∉∣∤⇒→±×÷∀∃∞∑∏∫α-ωΑ-Ω]|\b[B-HJ-Zb-z](?:_\w+)?\b"
    r"|\b(?i:inequalit(?:y|ies)|(?:theorem|lemma|proposition|corollary|identity|equation|"
    r"claim|result)\s+\(?\d+(?:\.\d+)*)\b"
    r"|\b[A-Z][\w’'-]+(?:[ -][A-Z][\w’'-]+)*\s+(?:theorem|lemma|formula|identity)\b"
    r"|`(?:[A-Za-z]\w*\.)+[A-Za-z]\w*`|`[A-Za-z]\w*_\w+`"
    r"|`[A-Za-z][a-z]+[A-Z]\w*`",
)
LOSS_CUT_VERB = r"(?:cut|condense|shorten|trim|prune|compress|remove|drop|delete)"
LOSS_CUT_REQUEST = re.compile(
    rf"(?:^\s*(?:[-*]\s+)?(?:please\s+)?{LOSS_CUT_VERB}\b|\b(?:can|should|must|needs? to)\s+(?:be\s+)?"
    r"(?:cut|condensed|shortened|trimmed|pruned|compressed|removed|dropped|deleted)\b)", re.I,
)
LOSS_BROAD_CUT = re.compile(r"\b(?:padding|too long|overlong|too verbose|word budget|redundant)\b", re.I)
LOSS_CUT_REGION = re.compile(
    rf"\b{LOSS_CUT_VERB}\s+(?:these|those|the cited|the indicated)\s+(?:lines|paragraphs|passages)\b",
    re.I,
)
LOSS_CUT_CAVEAT = re.compile(r"\b(?:keep|retain|preserve|except|excluding)\b", re.I)
LOSS_LINE_RANGE = re.compile(GATE_DRAFT_LINES.pattern.replace("Draft lines?", "(?:Draft )?lines?"), re.I)
LOSS_CUT_LOCATION = "Cut draft lines: "
LOSS_REPAIR_LIMIT = 12


def loss_heading_spans(text):
    prose = MARKDOWN_NON_PROSE.sub(lambda match: whitespace_mask(match[0]), text)
    headings = [(text.count("\n", 0, match.start()) + 1, prose_heading(match)[0], heading_title(match))
                for match in PROSE_HEADING.finditer(prose)]
    last = text.count("\n") + 2
    for index, (start, level, title) in enumerate(headings):
        end = next((line for line, depth, _ in headings[index + 1:] if depth <= level), last)
        yield start, end, title


def loss_mentions(text, title):
    return bool(title and re.search(rf"(?<!\w){re.escape(title)}(?!\w)", text, re.I))


def loss_cut_heading(text, title):
    if not title:
        return False
    clean = re.sub(r"[*_`“”\"«»]", "", text).casefold()
    # A named section must be the object of the instruction. "Cut examples in
    # Section X" only targets the examples, even when X is an exact title.
    label = r"(?:section|subsection|chapter|appendix)"
    heading = rf"(?<!\w){re.escape(title)}(?!\w)"
    return bool(re.search(
        rf"\b{LOSS_CUT_VERB}\s+(?:down\s+)?(?:the\s+)?(?:entire\s+|whole\s+)?"
        rf"(?:{label}\s+(?:(?:on|titled|called)\s+)?)?{heading}"
        rf"(?=\s*(?:$|[.,;:!]|{label}\b|\b(?:to|into|entirely|and)\b))"
        rf"|{heading}\s+(?:{label}\s+)?(?:should|must|can)\s+be\s+"
        r"(?:cut|condensed|shortened|trimmed|pruned|compressed|removed|dropped|deleted)\b", clean,
    ))


def loss_line_ranges(pattern, text):
    for match in pattern.finditer(text):
        for span in re.split(r"\s*,\s*", match[1]):
            ends = re.split(r"\s*[-–]\s*", span)
            yield int(ends[0]), int(ends[-1])


def loss_finding_clauses(details):
    for detail in details:
        detail = report_line(detail)
        if GATE_DRAFT_SENTENCE.match(detail):
            continue
        # Match directives in either a finding heading or its body.
        if match := GATE_FINDING.match(detail):
            detail = GATE_SEVERITY.sub("", match[2].lstrip(" :–—-")).lstrip(" :–—-")
        yield from re.split(r"(?<=[.!?;])\s+", detail.strip())


def loss_cut_locations(details):
    return [f"{LOSS_CUT_LOCATION}{low}-{high}"
            for clause in loss_finding_clauses(details) if LOSS_CUT_REQUEST.search(clause)
            for low, high in loss_line_ranges(LOSS_LINE_RANGE, LOSS_CUT_CAVEAT.split(clause, 1)[0])]


def loss_distinctive_terms(text):
    return {word for word in loss_tokens(text) if word.isalpha() and len(word) >= 5
            and word not in {"draft", "sentence", "section", "should", "would", "material", "padding", "finding"}}


def triage_gatefix_losses(previous, revised, citations, evidence):
    """Group loss candidates before any repair is attempted."""
    items = gatefix_losses(previous, revised, citations)
    headings = list(loss_heading_spans(previous))
    term_frequency = Counter(word for sentence, _, _ in draft_sentences(previous)
                             for word in loss_distinctive_terms(sentence))
    cuts, broad = {}, {}
    for reference, reports in citations.items():
        details = evidence.get(reference, ())
        clauses = list(loss_finding_clauses(details))
        requests = [clause for clause in clauses if LOSS_CUT_REQUEST.search(clause)]
        titles = {title for _, _, title in headings if any(loss_cut_heading(line, title) for line in requests)}
        locations = [location for report in reports for location in report]
        ranges, explicit = set(), set()
        for location in locations:
            lead = GATE_DRAFT_SENTENCE.split(location, 1)[0]
            spans = loss_line_ranges(GATE_DRAFT_LINES, lead)
            (explicit if location.startswith(LOSS_CUT_LOCATION) else ranges).update(spans)
        # A finding can cite a mixed region while explicitly preserving the core
        # argument there. Only its specific cut locations are authoritative.
        quoted = any(GATE_DRAFT_SENTENCE.search(location) for location in locations)
        cuts_cited_region = requests and (not quoted or any(LOSS_CUT_REGION.search(line) for line in requests))
        if cuts_cited_region and not titles and not any(LOSS_CUT_CAVEAT.search(line) for line in clauses):
            explicit.update(ranges)
        if titles or explicit:
            cuts[reference] = titles, explicit
        if not any(reports) and not titles:
            concerns = [line for line in clauses if LOSS_BROAD_CUT.search(line) or line in requests]
            if concerns:
                concern = " ".join(concerns)
                broad[reference] = concern, loss_distinctive_terms(concern)

    groups = {name: {} for name in ("Repair", "Advisory", "Filtered")}
    eligible = {}
    for number, item in enumerate(items, 1):
        sections = {title for start, end, title in headings if start < item.first < end}
        targets = [reference for reference, (titles, ranges) in cuts.items()
                   if sections & titles or any(low <= item.last and item.first <= high for low, high in ranges)]
        if item.reason or targets:
            reason = item.reason or f"section or line range targeted for cutting by {', '.join(targets)}"
            groups["Filtered"][number] = replace(item, reason=reason)
            continue
        terms = loss_distinctive_terms(item.sentence)
        for reference, (concern, concern_terms) in broad.items():
            shared = terms & concern_terms
            if (any(loss_mentions(concern, title) for title in sections) or len(shared) >= 2
                    or any(len(word) >= 7 and term_frequency[word] <= 2 for word in shared)):
                groups["Advisory"][number] = replace(item, reason=f"overlaps broad cut finding {reference}")
                break
        else:
            prose = MARKDOWN_LINK_TARGET.sub("", LOSS_PINPOINT.sub("", item.sentence))
            has_math = any(token.startswith("math:") for token in loss_tokens(prose)) or LOSS_MATH.search(prose)
            if LOSS_CONNECTIVE.search(prose) and has_math:
                eligible[number] = item
            else:
                groups["Advisory"][number] = replace(item, reason="no mathematical link")

    def substantive_loss(number):
        return sum(token not in {"math:{", "math:}", "math:[", "math:]", "math:(", "math:)",
                                 "math:^", "math:_", "math:,", "math::"}
                   for token in eligible[number].dropped)

    ranked = sorted(eligible, key=lambda number: (-substantive_loss(number), number))
    for number in ranked[:LOSS_REPAIR_LIMIT]:
        groups["Repair"][number] = eligible[number]
    for number in sorted(ranked[LOSS_REPAIR_LIMIT:]):
        groups["Advisory"][number] = replace(eligible[number], reason="outside the 12-item repair limit")
    return groups


def loss_exception_reason(item, quote, reason, headings):
    if len(quote) < 30 or len(re.findall(r"\w+", reason)) < 4 or " ".join(reason.split()) == quote:
        return False
    sections = [title for start, end, title in headings if start < item.first < end]
    sentence_words = re.findall(r"\w+", item.sentence.casefold())
    quote_words = re.findall(r"\w+", quote.casefold())
    overlap = SequenceMatcher(None, sentence_words, quote_words, autojunk=False).find_longest_match()
    matched = " ".join(sentence_words[overlap.a:overlap.a + overlap.size])
    shared = loss_tokens(item.sentence).keys() & loss_tokens(reason).keys()
    identifies_math = any(token.startswith("math:") and any(char.isalnum() for char in token[5:])
                          for token in shared)
    overlaps_sentence = len(loss_distinctive_terms(matched)) >= 2 or len(matched) >= 30
    return ((overlaps_sentence or any(loss_mentions(quote, title) for title in sections))
            and (identifies_math or loss_distinctive_terms(item.sentence) & loss_distinctive_terms(reason)
                 or any(loss_mentions(reason, title) for title in sections)))


def gatefix_loss_repair_prompt(folder, assembly_name, archive, exclusions, candidates):
    template = (TASKS / "gatefix-loss-repair.md").read_text(encoding="utf-8")
    return render_template(template, {
        "folder": folder, "assembly_out": assembly_name, "archive_path": archive,
        "exclusions": exclusions, "candidates": candidates.rstrip("\n"), "repair_output": LOSS_REPAIR_OUTPUT,
    })


def render_gatefix_loss_repairs(text, replacements, insertions):
    for first, end in sorted(replacements.keys() | insertions.keys(), reverse=True):
        sentence = replacements.get((first, end), text[first:end])
        additions = insertions.get((first, end), ())
        if additions:
            separator = " " if SENTENCE_BOUNDARY.match(sentence + " ", len(sentence)) else "\n\n"
            sentence += separator + " ".join(additions)
        text = text[:first] + sentence + text[end:]
    return text


def apply_gatefix_loss_repairs(text, response, pending, citations, evidence, previous_text, *, validate=None):
    if not isinstance(response, list):
        raise PipelineError("repair response must be a JSON array")
    by_item = defaultdict(list)
    decisions, edits, warnings = {}, [], []
    for position, entry in enumerate(response, 1):
        number = entry.get("item") if isinstance(entry, dict) else None
        if type(number) is not int or number not in pending:
            warnings.append(f"repair decision {position} ignored: invalid item ID")
            continue
        by_item[number].append(entry)

    def reject(number, reason):
        decisions[number] = f"still missing ({reason})"
        warnings.append(f"loss {number} still missing: {reason}")

    anchors = defaultdict(list)
    for first, end in draft_sentence_spans(text, contiguous=True):
        anchors[text[first:end]].append((first, end))
    headings = list(loss_heading_spans(previous_text))
    replacements, insertions = {}, {}
    repaired = text
    for number, item in pending.items():
        entries = by_item[number]
        if len(entries) != 1:
            reject(number, "duplicate decisions" if entries else "no repair decision")
            continue
        entry, = entries
        action = entry.get("action")
        if action == "keep_removed":
            finding, reason = entry.get("finding"), entry.get("reason")
            if not isinstance(finding, str) or not isinstance(reason, str):
                reject(number, "invalid exception: requires a finding quotation and reason")
                continue
            quote = " ".join(finding.split())
            reference = next((ref for ref in citations if any(
                quote in " ".join(paragraph.split()) for paragraph in
                "\n".join(evidence.get(ref, ())).split("\n\n")
            )), None)
            if not reference or not loss_exception_reason(item, quote, reason, headings):
                reject(number, "invalid exception: invalid finding quotation or item-specific reason")
                continue
            try:
                reason.encode("utf-8")
            except UnicodeEncodeError:
                reject(number, "invalid exception: reason must be valid Unicode")
                continue
            decisions[number] = f"kept removed ({reference}: {quote}) — {' '.join(reason.split())}"
            continue

        proposed, anchor, mode = entry.get("text"), entry.get("anchor"), entry.get("mode")
        if (action != "restore" or not isinstance(proposed, str) or not isinstance(anchor, str)
                or mode not in ("insert_after", "replace_anchor")):
            reject(number, "invalid restore: expected restore action, text, anchor, and mode")
            continue
        matches = anchors.get(anchor, ())
        if len(matches) != 1:
            reject(number, "anchor did not match exactly one sentence")
            continue
        sentences = list(draft_sentence_spans(proposed, contiguous=True))
        if (not 1 <= len(sentences) <= 3 or sentences[0][0] != 0
                or sentences[-1][1] != len(proposed)
                or any(proposed[end:start].strip() for (_, end), (start, _) in zip(sentences, sentences[1:]))
                or not SENTENCE_BOUNDARY.match(proposed + " ", len(proposed))):
            reject(number, "invalid restore: text must contain one to three prose sentences")
            continue
        span = matches[0]
        next_replacements, next_insertions = replacements, insertions
        if mode == "replace_anchor" and " ".join(anchor.split()) == item.match and span not in replacements:
            next_replacements = replacements | {span: proposed}
            operation = "Replaced anchor"
        else:
            next_insertions = insertions | {span: (*insertions.get(span, ()), proposed)}
            operation = "Inserted after anchor"
        edit = (f"- Loss {number} (old lines {item.first}-{item.last}). {operation}: {anchor}\n"
                f"  New text: {proposed}\n")
        proposed_draft = render_gatefix_loss_repairs(text, next_replacements, next_insertions)
        try:
            proposed.encode("utf-8")
            if validate is not None:
                validate(proposed_draft, [*edits, edit])
        except UnicodeEncodeError:
            reject(number, "invalid restore: text must be valid Unicode")
            continue
        except PipelineError as error:
            reject(number, f"invalid restore: {' '.join(str(error).split())}")
            continue
        replacements, insertions = next_replacements, next_insertions
        repaired = proposed_draft
        decisions[number] = "restored"
        edits.append(edit)
    return repaired, edits, decisions, warnings


def cited_sentences(sentences, citations, edit_log):
    authorized = set()
    for locations in (locations for reports in citations.values() for locations in reports):
        ranges = []
        quotes = set()
        for location in locations:
            quote = GATE_DRAFT_SENTENCE.search(location)
            if match := GATE_DRAFT_LINES.search(location, 0, quote.start() if quote else len(location)):
                for span in match[1].replace("–", "-").split(","):
                    first, _, last = span.partition("-")
                    ranges.append((int(first), int(last or first)))
            if quote:
                quotes.add(" ".join(quote[1].split()))
        for index, (sentence, first, last) in enumerate(sentences):
            if (not quotes or sentence in quotes) and (
                any(low <= last and first <= high for low, high in ranges) or (quotes and not ranges)
            ):
                authorized.add(index)
    findings = {reference.casefold() for reference in citations}
    for line in gate_prose_lines(edit_log):
        if line and (repair := DEPENDENCY_REPAIR.fullmatch(report_lead(line))) and repair[1].casefold() in findings:
            quote = " ".join(repair[2].split())
            matches = [index for index, (sentence, _, _) in enumerate(sentences) if sentence == quote]
            if len(matches) == 1:
                authorized.add(matches[0])
    return authorized


def gatefix_sentence_diff(previous, old_sentences, assembly, new_text, citations, edit_log):
    new_sentences = draft_sentences(new_text)
    before = [text for text, _, _ in old_sentences]
    after = [text for text, _, _ in new_sentences]
    authorized = cited_sentences(old_sentences, citations, edit_log)
    changed = 0
    uncited = []
    for tag, start, end, added, stop in SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        changed += max(end - start, stop - added)
        for index in range(start, end):
            if index not in authorized:
                sentence, first, last = old_sentences[index]
                lines = f"line {first}" if first == last else f"lines {first}-{last}"
                uncited.append(f"old {lines}: {sentence}")
        if tag == "insert" and not ({start - 1, start} & authorized):
            for sentence, first, _ in new_sentences[added:stop]:
                uncited.append(f"new line {first}: {sentence}")
    warning = ("gatefix changed sentences outside cited findings or logged dependency repairs: "
               + " | ".join(uncited)) if uncited else ""
    if changed * 100 <= len(before) * GATEFIX_SENTENCE_LIMIT:
        return warning, None
    proportion = f"{changed / len(before):.1%}" if before else "no input sentences"
    summary = f"{changed} of {len(before)} sentences changed ({proportion}; limit {GATEFIX_SENTENCE_LIMIT}%)"
    diff = unified_diff(before, after, fromfile=previous.name, tofile=assembly.name, n=0, lineterm="")
    return warning, (summary, "\n".join(diff) + "\n")


def release_prose(text, *, latex):
    """Mask non-prose while preserving offsets and line numbers."""
    non_prose = LATEX_NON_PROSE if latex else MARKDOWN_NON_PROSE
    text = non_prose.sub(lambda match: whitespace_mask(match[0]), text)
    if latex:
        # A bare bibitem can also occur outside a thebibliography environment.
        text = re.sub(r"\\bibitem\b.*?(?=\\(?:end\{|(?:sub)*section\b)|\Z)",
                      lambda match: whitespace_mask(match[0]), text, flags=re.DOTALL)
    text = CITATION_TITLE.sub(lambda match: whitespace_mask(match[0]), text)
    if latex:
        text = replace_citation_aware_inlines(text, TEX_CITATION, lambda _, span: whitespace_mask(span))
    else:
        text = MARKDOWN_LINK_TARGET.sub(lambda match: whitespace_mask(match[0]), text)
    return mask_reference_sections(text)


def reference_ranges(text):
    references = None
    for heading in PROSE_HEADING.finditer(text):
        level, _ = prose_heading(heading)
        if references and level <= references[0]:
            yield references[1], heading.start()
            references = None
        if references is None and REFERENCE_HEADING.match(heading_title(heading)):
            references = (level, heading.start())
    if references:
        yield references[1], len(text)


def mask_reference_sections(text):
    for start, end in reversed(list(reference_ranges(text))):
        text = text[:start] + whitespace_mask(text[start:end]) + text[end:]
    return text


RUN_FILE_NAMES = {
    Path(name).name.casefold()
    for step in STEPS.values()
    for output in step.outputs if not output.endswith("/")
    for name in output.split("|")
} | {
    "facts.md", "route.json", "task.md", "provenance.md", "step-manifest.json",
    "gate-recheck.diff", "paper-assembly.md", "pipeline-log.md", RESIDUE_LOG,
}
RUN_FILE_FINDING = "RunFileCitation-L"
FILE_REFERENCE = re.compile(
    r"(?<![\w@./\\-])(?P<path>[\w./\\-]*[\w-]\.[a-zA-Z][\w-]*)"
    r"(?P<line>:\d+(?:[-–]\d+)?|#L\d+(?:-L\d+)?)?(?![\w/\\-]|\.[\w/])"
)
RELEASE_NON_PROSE = re.compile(NON_PROSE_BLOCK_PATTERN, re.MULTILINE | re.DOTALL)


def run_file_citations(text):
    """Find local artifact references in the assembly, including Markdown link targets."""
    prose = RELEASE_NON_PROSE.sub(lambda m: whitespace_mask(m[0]), text)
    prose = mask_reference_sections(prose)
    prose = CITATION_TITLE.sub(lambda m: whitespace_mask(m[0]), prose)
    prose = EXTERNAL_URL.sub(lambda m: whitespace_mask(m[0]), prose)
    findings = {}
    for number, line in enumerate(prose.splitlines(), 1):
        for match in FILE_REFERENCE.finditer(line):
            name = re.split(r"[/\\]", match["path"])[-1].casefold()
            if name.endswith(".lean"):
                continue
            if (name in RUN_FILE_NAMES or name.endswith((".log", ".json", "-pipeline-log.md"))
                    or ASSEMBLY.fullmatch(name)):
                findings.setdefault(number, []).append(match[0])
    return findings


def run_file_gate_findings(draft, text):
    findings = run_file_citations(text)
    if not findings:
        return
    sentences = draft_sentences(text)
    for number, references in findings.items():
        names = ", ".join(references)
        locations = "".join(
            f"Draft sentence: {sentence}\n"
            for sentence, first, last in sentences
            if first <= number <= last and any(reference in sentence for reference in references)
        )
        yield (f"Finding {RUN_FILE_FINDING}{number}: BLOCKING\n"
               f"Draft lines: {number}\n{locations}"
               f"{draft.name}:{number} cites internal files: {names}. "
               "Keep the supported statement and remove the run-file references. "
               "Use the concordance for Lean file:line locations and the bibliography for literature citations.")


def prose_identifiers(prose, declarations):
    for match in INLINE_CODE.finditer(prose):
        name = (match["markdown"] or match["tex"]).strip().replace(r"\_", "_")
        if (not LEAN_IDENTIFIER.fullmatch(name) or name.isupper()
                or name.casefold() in VERDICT_WORDS):
            continue
        *namespace, last = name.split(".")
        if namespace and last.casefold() in FILE_EXTENSIONS:
            continue
        if name in declarations or any(
            segment[0].isupper() or segment in LEAN_NAMESPACE_SEGMENTS for segment in namespace
        ):
            yield match, name


LEAN_LINE = r"(?:res|source):\d+(?:(?:[-–]|\.\.)\d+)?"
LEAN_SPAN = rf"{LEAN_LINE}(?:[ \t]*(?:–| - )[ \t]*{LEAN_LINE})?"
LEAN_GROUP = rf"{LEAN_SPAN}(?:[ \t]*[,;][ \t]*{LEAN_SPAN})*"
LEAN_LINE_RE = re.compile(rf"(?<![\w:/.-]){LEAN_LINE}(?![\w:/-])", re.I)
LEAN_NOTE = re.compile(
    rf"[ \t]*(?:\([ \t]*{LEAN_GROUP}[ \t]*\)|\[[ \t]*(?:read:[ \t]*)?{LEAN_GROUP}[ \t]*\]"
    rf"|(?<![\w:/.-]){LEAN_GROUP}(?![\w:/-]))", re.I
)
DAGGER_CONVENTION = "A dagger (†) marks a claim outside the Lean formalization."
CONCORDANCE_TITLE = re.compile(r"(?:appendix\s*[:.–—-]?\s*)?(?:lean\s+)?concordance\b", re.I)
INLINE_MATH = (
    r"\\\[.*?\\\]|\\\(.*?\\\)"
    r"|\\begin\{(?P<math_env>equation\*?|align\*?|alignat\*?|gather\*?|multline\*?|displaymath|math)\}"
    r".*?\\end\{(?P=math_env)\}"
    r"|(?<!\\)\$\$.*?(?<!\\)\$\$|(?<![\\$])\$(?!\$|\s)(?:\\.|[^$\\])*?(?<!\s)\$(?!\$)"
)
LINK_LABEL = r"\[(?:\\.|[^\[\]\n]|\[[^\[\]\n]*\])+\]"
LINK_DESTINATION = r'\((?:\\.|[^()\n]|\([^()\n]*\))*\)|\[[^\]\n]*\]'
LINK_DEFINITION = re.compile(r"(?m)^ {0,3}\[([^\]\n]+)\]:")
READ_MARKER = re.compile(r"\[read\s*:", re.I)
QUOTE_PREFIX = r"[ \t]{0,3}(?:>[ \t]{0,3})+"
EXPOSITION_BLOCK = re.compile(
    rf"^{QUOTE_PREFIX}(?P<quoted_fence>(?P<quoted_mark>[`~])(?P=quoted_mark){{2,}})[^\n]*"
    rf"(?:\n{QUOTE_PREFIX}[^\n]*)*?(?:\n{QUOTE_PREFIX}(?P=quoted_fence)(?P=quoted_mark)*[ \t]*\r?$"
    rf"|(?=\n(?!{QUOTE_PREFIX})|\Z))|{MARKDOWN_NON_PROSE.pattern}",
    re.MULTILINE | re.DOTALL,
)
# Match protected inlines in source order. A delimiter inside a code span, link,
# or citation must stay inside that span.
EXPOSITION_INLINE = re.compile(
    rf"(?P<code>(?<![`\\])(?P<delimiter>`+)(?!`)(?:[^\n]|\n(?![ \t]*\r?\n))+?"
    rf"(?<!`)(?P=delimiter)(?!`)|{TEX_INLINE_CODE})"
    rf"|{INLINE_MATH}|{TEX_CITATION.pattern}"
    rf"|(?P<label>{LINK_LABEL})(?P<destination>{LINK_DESTINATION})?"
    r"|(?:\b[a-z][a-z0-9+.-]*://|\bmailto:|\bwww\.)[^\s<>\"'`|]+",
    re.IGNORECASE | re.DOTALL,
)
FORMALIZATION_RESIDUE = re.compile(r"\([ \t]*not[ \t]+formali[sz]ed\b", re.I)
WORKFLOW_WORDING = re.compile(
    r"\b(?:the archive|this pipeline|the (?:current |assembled )?draft|"
    r"run artifact|step output|template placeholder)\b|\{\{[^{}\n]*\}\}", re.I
)


def concordance_span(text):
    headings = list(PROSE_HEADING.finditer(text))
    for index, heading in enumerate(headings):
        if CONCORDANCE_TITLE.match(heading_title(heading)):
            level, _ = prose_heading(heading)
            end = next((h.start() for h in headings[index + 1:] if prose_heading(h)[0] <= level), len(text))
            return heading.start(), end
    return None


def exposition_prose(text):
    """Mask protected spans without changing their offsets."""
    def mask(span):
        return re.sub(r"[^\n]", "\0", span)

    known = bibliography_keys(text)
    known.update(citation_key(key) for key in LINK_DEFINITION.findall(text))

    def mask_inline(match, span):
        if match["label"] and match["destination"] is None and citation_key(match["label"][1:-1]) not in known:
            if LEAN_NOTE.fullmatch(span):
                return span
            if marker := READ_MARKER.match(span):
                return marker[0] + mask(span[marker.end():])
        return mask(span)

    text = EXPOSITION_BLOCK.sub(lambda m: mask(m[0]), text)
    return replace_citation_aware_inlines(text, EXPOSITION_INLINE, mask_inline)


def final_draft_prose(text):
    text = exposition_prose(text)
    if span := concordance_span(text):
        start, end = span
        text = text[:start] + whitespace_mask(text[start:end]) + text[end:]
    return mask_reference_sections(text)


def clean_exposition(text):
    """Move explicit Lean location markers and abbreviate status tags."""
    prose = final_draft_prose(text)
    edits = []
    locations = []
    labels = 0
    for match in re.finditer(rf"{LEAN_NOTE.pattern}|(?:(?<=\S)[ \t]+)?{OPTIONAL_LABEL.pattern}", prose, re.I):
        start, end = match.span()
        original = text[start:end].strip()
        refs = re.findall(LEAN_SPAN, original, re.I)
        if refs:
            line = text.count("\n", 0, start) + 1
            locations.append((line, ", ".join(refs)))
            # A location inside a longer parenthetical can have its own comma.
            if start and text[start - 1] in ",;" and re.match(r"[ \t]*[),;\]]", text[end:]):
                start -= 1
            replacement = " " if start and end < len(text) and text[start - 1].isalnum() and text[end].isalnum() else ""
        else:
            replacement = "†"
            labels += 1
        edits.append((start, end, replacement))
    if not edits:
        return text, "Moved Lean references: 0\nReplaced formalization tags: 0\n"
    for start, end, replacement in reversed(edits):
        text = text[:start] + replacement + text[end:]
    if labels:
        cleaned_prose = final_draft_prose(text)
        first = cleaned_prose.find("†")
        if first >= 0 and not re.search(r"(?im)\bdagger\b[^\n]*†|†[) ]*\s*(?:marks|denotes|indicates)\b", cleaned_prose):
            start = next(start for start, end in paragraphs(text) if start <= first < end)
            # Blank lines inside a fenced block are part of the block.
            start = next((m.start() for m in EXPOSITION_BLOCK.finditer(text) if m.start() < start < m.end()), start)
            text = text[:start] + DAGGER_CONVENTION + "\n\n" + text[start:]
    if locations:
        span = concordance_span(exposition_prose(text))
        end = span[1] if span else next((start for start, _ in reference_ranges(text)), len(text))
        heading = "" if span else "## Appendix: concordance\n\n"
        table = "| Draft line before cleanup | Lean location |\n| --- | --- |\n"
        table += "".join(f"| Line {line} | `{refs}` |\n" for line, refs in locations)
        text = text[:end].rstrip() + "\n\n" + heading + table + ("\n" + text[end:] if end < len(text) else "")
    log = (f"Moved Lean references: {sum(len(LEAN_LINE_RE.findall(refs)) for _, refs in locations)}\n"
           f"Replaced formalization tags: {labels}\n"
           + "".join(f"- Line {line}: {refs}\n" for line, refs in locations))
    return text, log


def exposition_warnings(text):
    prose = final_draft_prose(text)
    for label, pattern in (("Lean line references", LEAN_LINE_RE), ("formalization tags", FORMALIZATION_RESIDUE),
                           ("[read: ...] markers", READ_MARKER), ("workflow phrases", WORKFLOW_WORDING)):
        if count := len(pattern.findall(prose)):
            yield f"{count} remaining {label} in the final draft"
    titles = [heading_title(h) for h in PROSE_HEADING.finditer(prose)]
    for title, pattern in (("Overview", r"(?:proof |argument )?overview\b"),
                           ("Worked example", r"worked examples?\b")):
        if not any(re.match(pattern, heading) for heading in titles):
            yield f"final draft is missing the {title} heading"


def lint_release_text(paths, job_name, report, allowlist=(), *, check_identifiers=True, declarations=()):
    findings = []
    warnings = []
    for path in paths:
        text = path.read_text(encoding="utf-8")
        prose = release_prose(text, latex=path.suffix == ".tex")
        wording = INLINE_CODE.sub(lambda match: whitespace_mask(match[0]), prose)
        if path.suffix == ".tex" and PAPER_ASSEMBLY_START in text:
            # The body already passed the Markdown provenance lint. Scan the
            # new title and abstract, leaving the supplied notice intact.
            start = text.index(r"\begin{document}")
            end = text.index(PAPER_ASSEMBLY_START)
            wording = whitespace_mask(wording[:start]) + wording[start:end] + whitespace_mask(wording[end:])
        wording = re.sub(r"(?<!\\)~|\\[ ~]", lambda match: " " * len(match[0]), wording)
        for phrase in allowlist:
            wording = re.sub(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)",
                             lambda match: whitespace_mask(match[0]), wording, flags=re.IGNORECASE)
        original_lines = text.splitlines()
        for match in HUMAN_CHECK_WORDING.finditer(wording):
            first = text.count("\n", 0, match.start()) + 1
            last = text.count("\n", 0, match.end()) + 1
            header = f"{path.name}:{first}: prohibited provenance wording {match[0]!r}"
            context = "\n".join(f"{n}: {original_lines[n - 1]}" for n in range(first, last + 1))
            findings.append(f"{header}\n{context}")
        if check_identifiers:
            warnings.extend(identifier_warnings(path, prose, declarations))

    if findings:
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("\n\n".join(findings) + "\n", encoding="utf-8")
        raise PipelineError(f"{job_name}: {findings[0].splitlines()[0]}; see {report}")
    report.unlink(missing_ok=True)
    return "".join(warnings)


def identifier_warnings(path, prose, declarations):
    # The referee checks explanations that need mathematical judgment.
    in_notation = False
    defined = {
        name for table in PIPE_TABLE.finditer(prose)
        if re.search(r"\b(?:notation|symbol)\b", table["header"], re.IGNORECASE)
        for _, name in prose_identifiers(table[0], declarations)
    }
    offset = 0
    for heading in [*PROSE_HEADING.finditer(prose), None]:
        if in_notation:
            section = prose[offset:heading.start() if heading else len(prose)]
            for line in section.splitlines():
                if "|" in line or "&" in line:
                    defined.update(name for _, name in prose_identifiers(line, declarations))
        if heading:
            in_notation = heading_title(heading).startswith("notation")
            offset = heading.end()

    offset = 0
    for boundary in [*SENTENCE_BOUNDARY.finditer(prose), None]:
        sentence = prose[offset:boundary.start() if boundary else len(prose)]
        parentheticals = [match.span(1) for match in re.finditer(
            r"\b\w+\s+\w+\s*\(([^()]+)\)", sentence
        ) if all(INLINE_CODE.fullmatch(part.strip()) for part in match[1].split(","))]
        for match, name in prose_identifiers(sentence, declarations):
            explained = name in defined or DEFINITION_CUE.match(sentence[match.end():]) or any(
                start <= match.start() and match.end() <= end for start, end in parentheticals
            )
            if not explained:
                line = prose.count("\n", 0, offset + match.start()) + 1
                yield f" | WARNING: {path.name}:{line}: Lean identifier {name!r} needs an explanation"
        if boundary:
            offset = boundary.end()


def paper_body(manuscript):
    body = release_prose(manuscript, latex=True)
    return body.partition(r"\begin{document}")[2].partition(r"\end{document}")[0]


def normalize_paper_prose(body):
    body = INLINE_CODE.sub("", body)
    body = re.sub(r"\\(?:textbf|textit|emph|textrm|textnormal|textsc)\s*\{([^{}]*)\}", r"\1", body)
    return " ".join(body.replace("~", " ").split())


def verification_status_lines(facts, labels=VERIFICATION_LABELS):
    statuses = {}
    for label in labels:
        lines = re.findall(rf"(?m)^[ \t]*-[ \t]+({label}:[^\n]*)$", facts)
        if len(lines) != 1:
            raise PipelineError(f"facts.md must contain exactly one {label} status line")
        statuses[label.casefold()] = lines[0].rstrip()
    return statuses


def lean_build_check_notice(facts):
    statuses = {label: line.partition(": ")[2].removesuffix(".")
                for label, line in verification_status_lines(facts, ROOT_CHECK_LABELS).items()}
    build = statuses["root build"]
    axioms = statuses["root axiom check"]
    if build == "succeeded":
        if axioms in STANDARD_AXIOM_RESULTS:
            return "The pipeline completed a Lean build and axiom check of the root."
        if axioms == NONSTANDARD_AXIOMS:
            return ("The pipeline built the root in Lean, and the axiom check found sorryAx or "
                    "nonstandard axioms (see the process account).")
        if axioms == "failed":
            return "The pipeline built the root in Lean, and the axiom check failed."
        if axioms == "not run by this pipeline":
            return "The pipeline built the root in Lean. No completed axiom check was recorded."
    if build == "build failed" and axioms == "not run by this pipeline":
        return "The Lean build of the root failed. The axiom check was not run."
    if build == NOT_REBUILT and axioms == "not run by this pipeline":
        return "The pipeline did not rebuild the root or run a root axiom check."
    raise PipelineError(f"facts.md has unparseable or inconsistent root statuses: {build!r}, {axioms!r}")


PAPER_MARKDOWN = "markdown+tex_math_single_backslash-smart-raw_tex"
PAPER_ASSEMBLY_START = "% Begin converted assembly\n"
NOTICE_SLOT = "% Replace this comment with the complete body from notice.tex."


PAPER_CITATION = (
    rf"(?:{LINK_LABEL}(?:{LINK_DESTINATION})?"
    rf"|{TEX_CITATION_COMMAND}(?:\s*\[[^\]]*\])*\s*\{{[^{{}}]*\}})"
)
FINAL_CITATION_LIST = re.compile(
    rf"(?<!\S)(?:{PAPER_CITATION}(?:(?:\s*[,;]\s*(?:and\s+)?|\s+and\s+){PAPER_CITATION})+"
    r"|\[@[^\]\n]+;\s*-?@[^\]\n]+\]|\\cite\w*\{[^{}]+,[^{}]+\})[.!?]?\s*\Z"
)
NAME_WORD = r"[^\W\d_][\w.-]*"
NAMED_PROOF = re.compile(
    rf"\bLean(?:[- ]formali[sz]ed)?\s+proof\b|"
    rf"\b(?P<possessive>{NAME_WORD})['’]s?(?:\s+[\w-]+){{0,3}}\s+proof\b|"
    rf"\b[Pp]roof\s+by\s+(?P<author>{NAME_WORD})\b"
)


def citation_placement_warnings(text):
    """Flag ambiguous citation lists in the source for a human attribution check."""
    prose = EXPOSITION_BLOCK.sub(lambda m: whitespace_mask(m[0]), text)
    prose = replace_citation_aware_inlines(
        prose, EXPOSITION_INLINE,
        lambda match, span: span if match["label"] or match["tex_citation"] else whitespace_mask(span),
    )
    prose = mask_reference_sections(prose)
    for start, end in paragraphs(text):
        paragraph = prose[start:end]
        if citations := FINAL_CITATION_LIST.search(paragraph):
            preceding = paragraph[:citations.start()].rstrip()
            sentence = SENTENCE_BOUNDARY.split(preceding)[-1]
            if any((m["possessive"] or m["author"] or "Lean")[0].isupper()
                   for m in NAMED_PROOF.finditer(sentence)):
                line = text.count("\n", 0, start + citations.start()) + 1
                yield f"{line}: paragraph-final citation list after a named proof; check attribution"


def pandoc_markup(text, reader, writer):
    command = ["pandoc", "--sandbox", "--from", reader, "--to", writer, "--wrap=none", "--no-highlight"]
    try:
        completed = run_subprocess(command, input=text, capture_output=True, text=True,
                                   timeout=60, check=False)
    except FileNotFoundError as error:
        raise PipelineError("paper: pandoc is required") from error
    if completed.returncode:
        raise PipelineError(f"paper: pandoc {reader} to {writer} failed: {completed.stderr.strip()}")
    return completed.stdout


def paper_content(node):
    """Yield ordered text and protected inline content from a Pandoc AST."""
    if isinstance(node, list):
        for child in node:
            yield from paper_content(child)
    elif isinstance(node, dict):
        kind, content = node.get("t"), node.get("c")
        if kind == "Str":
            yield content.replace("``", "“").replace("‘", "`")
        elif kind in {"Space", "SoftBreak", "LineBreak"}:
            yield " "
        elif kind in {"Para", "Plain", "Header"}:
            yield " "
            yield from paper_content(content)
            yield " "
        elif kind == "Math":
            yield f"<{content[0]['t']}>{content[1].strip()}</Math>"
        elif kind in {"RawInline", "RawBlock"} and content[0] == "html" and content[1].startswith("<!--"):
            return
        elif kind in {"Code", "CodeBlock", "RawInline", "RawBlock"}:
            yield f"<{kind}>{content[1]}</{kind}>"
        elif kind in {"Link", "Image"}:
            yield from paper_content(content[1])
            yield f"<{kind}>{content[2][0]}</{kind}>"
        else:
            yield from paper_content(content)


def verify_paper_conversion(markdown, latex, label):
    # Compare the ordered content of the body, including complete sentences across
    # formatting spans, rather than searching for isolated substrings.
    before = json.loads(pandoc_markup(markdown, PAPER_MARKDOWN, "json"))["blocks"]
    after = json.loads(pandoc_markup(latex, "latex-smart", "json"))["blocks"]
    if label == "assembly body":
        # Preserve the paragraph boundary around each final citation list as well as inline order.
        def citation_paragraphs(blocks, *, include_latex_cites=False):
            for block in blocks:
                if block["t"] != "Para":
                    continue
                inlines = []
                for inline in block["c"]:
                    if inline["t"] == "Link":
                        inline = dict(t="Str", c="[link]")
                    elif include_latex_cites and inline["t"] == "Cite":
                        inline = dict(t="Str", c=", ".join(["[cite]"] * len(inline["c"][0])))
                    inlines.append(inline)
                text = "".join(paper_content(inlines))
                if citations := FINAL_CITATION_LIST.search(text):
                    prefix = " ".join(text[:citations.start()].split())
                    paragraph = " ".join("".join(paper_content(block)).split())
                    yield prefix, paragraph

        original = list(citation_paragraphs(before))
        converted = list(citation_paragraphs(after))
        if original != converted:
            # The Markdown links may have been replaced with native LaTeX cites.
            for (expected_prefix, _), (actual_prefix, _) in zip(
                original, citation_paragraphs(after, include_latex_cites=True)
            ):
                if expected_prefix.endswith(".") and expected_prefix[:-1] == actual_prefix:
                    raise PipelineError("paper: assembly body conversion dropped a full stop before a citation list")
            raise PipelineError("paper: assembly body conversion changed a citation paragraph")
    expected, actual = (" ".join("".join(paper_content(nodes)).split()) for nodes in (before, after))
    if expected != actual:
        offset = next((i for i, (a, b) in enumerate(zip(expected, actual)) if a != b),
                      min(len(expected), len(actual)))
        raise PipelineError(f"paper: {label} conversion changed or lost content near "
                            f"{expected[max(0, offset - 20):offset + 50]!r}")


def paper_disclosures(facts, notice):
    def entries(heading):
        return facts.split(heading + "\n", 1)[1].split("\n\n", 1)[0].splitlines()

    def single(prefix):
        return next(line[2:] for line in facts.splitlines() if line.startswith("- " + prefix))

    # The configured notices use a standalone human-involvement sentence.
    # The brief also covers disclosures whose wording differs from that form.
    human = re.search(r"(?:^|\s)(No human [^.]+\.)", " ".join(notice.split()), re.IGNORECASE)
    generation = single("An automated pipeline")
    if human:
        generation += f' The supplied notice states, “{human[1]}”'
    gate = single("Gate verdict:").partition(": ")[2]
    checks = f"The release gate verdict for the assembled draft was {gate}."
    gate_detail = next((line[2:] for line in facts.splitlines() if line.startswith("- Gate loop ") and not line.startswith("- Gate loop status:")), None)
    if gate_detail:
        checks += " " + gate_detail
    if f"- {GATE_DISCLOSURE}" in facts:
        checks += " " + single(GATE_DISCLOSURE)
    checks += " " + " ".join(single(prefix) for prefix in (
        "Automated reviewers", "The checks concern", "The pipeline uses automated checks."
    ))
    for stage in ("Citation fetch-check", "Final citation check"):
        fields = [line[2:].partition(": ") for line in entries(f"**{stage}**")]
        counts = ", ".join(f"{label.lower()} {value}" for label, _, value in fields)
        checks += f" {stage}: {counts}."
        scope = "Initial citation check" if stage == "Citation fetch-check" else "Final bibliography"
        checks += " " + single(scope)
    checks += " " + single("Final citation ledger outcome tally:")
    statuses = " ".join(verification_status_lines(facts).values())
    return f"{generation}\n\n{checks} {statuses}\n"


def paper_front_matter(job):
    def read(name):
        path = job.folder / name
        if not output_exists(path):
            raise PipelineError(f"{job.name}: missing expected output: {name}")
        return path.read_text(encoding="utf-8").strip()

    def normalize(text):
        return " ".join(text.split())

    title, abstract, posting = map(read, PAPER_FIELDS)
    if "\n" in title:
        raise PipelineError(f"{job.name}: title.md must contain a single line")
    paragraphs = {normalize(paragraph) for paragraph in re.split(r"\n[ \t]*\n", abstract)}
    for disclosure in read("disclosures.md").split("\n\n"):
        if normalize(disclosure) not in paragraphs:
            raise PipelineError(f"{job.name}: abstract.md is missing a required paragraph from disclosures.md")
    posting_title = re.search(r"(?m)^\|\s*Title\s*\|([^\n]+)\|[ \t]*$", posting)
    posting_abstract = re.search(r"(?ms)^#{1,6} Abstract[ \t]*\n(.*?)(?=^#{1,6} |\Z)", posting)
    for field, match, expected in (("title", posting_title, title), ("abstract", posting_abstract, abstract)):
        if not match or normalize(match[1]) != normalize(expected):
            raise PipelineError(f"{job.name}: POSTING.md must copy the paper {field}")
    return title, abstract


def render_release_paper(job, assembly, facts, notice, preamble):
    title, abstract = paper_front_matter(job)
    title_tex = pandoc_markup(title, PAPER_MARKDOWN, "latex").strip()
    abstract_tex = pandoc_markup(abstract, PAPER_MARKDOWN, "latex").strip()
    verify_paper_conversion(title, title_tex, "title")
    verify_paper_conversion(abstract, abstract_tex, "abstract")
    visible_notice = normalize_paper_prose(release_prose(notice, latex=True))
    if preamble.count(NOTICE_SLOT) != 1 or lean_build_check_notice(facts) not in visible_notice:
        raise PipelineError(f"{job.name}: notice must include the rendered build and axiom-check sentence")
    preamble = preamble.replace(NOTICE_SLOT, notice.rstrip())
    body = pandoc_markup(assembly, PAPER_MARKDOWN, "latex")
    source = job.folder / "paper.tex"
    source.write_text(
        preamble.rstrip() + "\n\n" + r"\begin{document}" + "\n"
        + r"\title{" + title_tex + "}\n"
        + r"\begin{abstract}" + "\n" + abstract_tex + "\n" + r"\end{abstract}" + "\n"
        + r"\maketitle" + "\n\n" + PAPER_ASSEMBLY_START + body.rstrip() + "\n"
        + r"\end{document}" + "\n",
        encoding="utf-8",
    )
    verify_release_body(source, assembly)


def verify_release_body(source, assembly):
    _, boundary, body = source.read_text(encoding="utf-8").partition(PAPER_ASSEMBLY_START)
    body, end, trailing = body.rpartition(r"\end{document}")
    if not boundary or not end or trailing.strip():
        raise PipelineError("paper: missing converted assembly in paper.tex")
    verify_paper_conversion(assembly, body, "assembly body")


PROCESS_HEADING = re.compile(r"(?im)^(#{1,6})[ \t]+(?:how this document was produced|process|provenance)[^\n]*\n")
PROCESS_TEX = re.compile(r"(?im)^\\(section|subsection|subsubsection)\*?\{(?:how this document was produced|process|provenance)[^}]*\}[^\n]*$")
PAPER_TEX_HEADING = re.compile(r"(?m)^\\(section|subsection|subsubsection)\*?\{")


def process_spans(text):
    spans = []
    for match in PROCESS_HEADING.finditer(text):
        following = re.search(r"(?m)^#{1,6}[ \t]+", text[match.end():])
        end = match.end() + following.start() if following else len(text)
        spans.append((match.end(), end))
    return spans


def protected_assembly(text):
    spans = process_spans(text)
    for start, end in reversed(spans):
        text = text[:start] + "<process-section>\n" + text[end:]
    return text


def check_paper_assembly(original, edited):
    if protected_assembly(original) != protected_assembly(edited):
        raise PipelineError("paper: changes outside the process account are prohibited")


def repairable_paper_findings(report, manuscript, posting):
    """Require explicit editable locations for every non-minor finding."""
    title = re.search(r"(?m)^\\title\{[^\n]+\}$", manuscript)
    abstract = re.search(r"(?ms)^\\begin\{abstract\}\n.+?^\\end\{abstract\}$", manuscript)
    if not title or not abstract:
        return False
    ranges = {
        "paper.tex": [(manuscript.count("\n", 0, match.start()) + 1,
                       manuscript.count("\n", 0, match.end()) + 1) for match in (title, abstract)],
        "POSTING.md": [(1, len(posting.splitlines()))],
    }
    for match in PROCESS_TEX.finditer(manuscript):
        start = manuscript.count("\n", 0, match.end()) + 2
        end_offset = next(
            (heading.start() for heading in PAPER_TEX_HEADING.finditer(manuscript, match.end())),
            manuscript.rindex(r"\end{document}"),
        )
        end = manuscript.count("\n", 0, end_offset)
        ranges["paper.tex"].append((start, end))
    sections = [report_line(line) for line in gate_prose_lines(report)
                if line and line.strip() and not line.lstrip().startswith(">")]
    findings = []
    for index, line in enumerate(sections):
        match = GATE_FINDING.match(GATE_LINE_PREFIX.sub("", line))
        if match:
            severity = gate_severity(match[2])
            if not severity:
                return False
            findings.append((severity[1].upper() == "MINOR",
                             sections[index + 1] if index + 1 < len(sections) else ""))
    if not findings or len(findings) != len(gate_assessment(report)["findings"]):
        return False
    for minor, location in findings:
        if minor:
            continue
        if not location.startswith("Location: "):
            return False
        for part in location.removeprefix("Location: ").split(","):
            match = re.fullmatch(r"(paper\.tex|POSTING\.md):(\d+)(?:-(\d+))?", part.strip())
            if not match:
                return False
            start, end = int(match[2]), int(match[3] or match[2])
            if not any(low <= start <= end <= high for low, high in ranges[match[1]]):
                return False
    return True


def compile_paper(job):
    try:
        _compile_paper(job)
    except Exception as error:
        (job.folder / "package" / "paper.pdf").unlink(missing_ok=True)
        inventory = job.folder / PAPER_FILE_LIST
        if inventory.is_file():
            inventory.write_text(inventory.read_text(encoding="utf-8").replace("- `paper.pdf`\n", ""), encoding="utf-8")
        (job.folder / RELEASE_BLOCKED).write_text(f"# Release blocked\n\nPaper compilation failed: {error}\n", encoding="utf-8")
        raise


def _compile_paper(job):
    pdf = job.folder / "paper.pdf"
    pdf.unlink(missing_ok=True)
    for filename in ("paper.tex", "POSTING.md"):
        if not (job.folder / filename).is_file():
            raise PipelineError(f"{job.name}: missing expected output: {filename}")
    source = job.folder / "paper.tex"
    manuscript = source.read_text(encoding="utf-8")
    document_class = re.search(r"(?m)^\s*\\documentclass\s*\[([^]]+)\]\s*\{amsart\}", manuscript)
    if not document_class or "11pt" not in {option.strip() for option in document_class[1].split(",")}:
        raise PipelineError(f"{job.name}: paper.tex must use 11pt amsart")
    with TemporaryDirectory(prefix="latex-", dir=job.folder) as directory:
        build = Path(directory)
        shutil.copyfile(source, build / "paper.tex")
        with (job.folder / "pdflatex.log").open("w", encoding="utf-8") as log:
            for pass_number in range(1, 4):
                log.write(f"Pass {pass_number}\n")
                log.flush()
                pass_start = log.tell()
                completed = subprocess.run(
                    ["pdflatex", "-no-shell-escape", "-interaction=nonstopmode", "-halt-on-error",
                     "-file-line-error", "paper.tex"], cwd=build, stdout=log,
                    stderr=subprocess.STDOUT, timeout=300, check=False,
                )
                if completed.returncode:
                    raise PipelineError(f"{job.name}: pdflatex failed on pass {pass_number}; see {log.name}")
            final_log = (build / "paper.log").read_text(encoding="utf-8", errors="replace")
            if diagnostic := TEX_FINAL_DIAGNOSTIC.search(final_log):
                log.write(f"\nFinal pass diagnostic from paper.log:\n{diagnostic[0]}\n")
                raise PipelineError(f"{job.name}: glue or longtable warning; see {log.name}")
            log.flush()
            with Path(log.name).open(encoding="utf-8", errors="replace") as transcript:
                transcript.seek(pass_start)
                final_transcript = transcript.read()
            overfull = dict.fromkeys(
                match[0] for match in TEX_OVERFULL_HBOX.finditer(final_transcript + "\n" + final_log)
                if float(match[1]) > 10
            )
            if overfull:
                raise PipelineError(f"{job.name}: {'; '.join(overfull)}; see {log.name}")
        shutil.copyfile(build / "paper.pdf", pdf)


def overlaps(left, right):
    left = left.resolve()
    right = right.resolve()
    return left.is_relative_to(right) or right.is_relative_to(left)


def output_exists(path):
    if path.name in {"report.md", "citation-check.md", "citations-final.md", "gatefix-log.md",
                     "paper.tex", "POSTING.md"}:
        return path.is_file() and bool(path.read_text(encoding="utf-8").strip())
    if path.name in {"slices", "statements"}:
        return path.is_dir()
    return path.is_file()


def posting_body(path):
    return path.read_bytes().removeprefix((POSTING_BLOCK + "\n\n").encode())


def input_hash(path, job_name):
    def digest(file):
        with file.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    if path.is_file():
        return digest(path)
    if not path.is_dir():
        raise PipelineError(f"{job_name}: staged input is not a file or directory: {path}")
    entries = {}
    for entry in sorted(path.rglob("*")):
        if entry.is_symlink() or not (entry.is_file() or entry.is_dir()):
            raise PipelineError(f"{job_name}: unsupported entry in staged directory: {entry}")
        entries[entry.relative_to(path).as_posix()] = None if entry.is_dir() else digest(entry)
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode("utf-8")).hexdigest()


def readonly_snapshot(job):
    """Hash the job tree excluding declared outputs and backend transport files."""
    allowed = {job.log, *sum(job.outputs, ())}
    if job.engine.backend == "template":
        allowed.add(job.response)
    # The claude CLI keeps its own state under <job>/.claude; that is not job output.
    cli_state = job.folder / ".claude" if job.engine.backend == "claude" else None
    entries = {}
    for path in job.folder.rglob("*"):
        if cli_state is not None and (path == cli_state or cli_state in path.parents):
            continue
        mode = path.lstat().st_mode
        if path in allowed and stat.S_ISREG(mode):
            continue
        if stat.S_ISLNK(mode):
            content = os.readlink(path)
        elif stat.S_ISREG(mode):
            content = input_hash(path, job.name)
        else:
            content = None
        entries[path.relative_to(job.folder)] = (mode, content)
    return entries


def codex_final(log):
    for event in reversed(list(log_events(log))):
        item = event.get("item")
        if event.get("type") == "item.completed" and isinstance(item, dict):
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                return item["text"].rstrip("\n") + "\n"
    lines = []
    for line in TEXT_TOKEN_TOTAL.sub("", log).splitlines(keepends=True):
        if line.startswith("[codex]"):
            lines.clear()
        else:
            lines.append(line)
    return "".join(lines)


@contextmanager
def target_lock(work, target):
    work.mkdir(parents=True, exist_ok=True)
    with (work / f".{target}-pipeline.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise PipelineError(f"A pipeline for {target} is already running in {work}") from error
        yield


class Pipeline:
    def __init__(self, config):
        self.config = config
        self.planned_versions = {}
        self.gate_facts = None
        self.route_timeout = None

    @cached_property
    def algorithm_contracts(self):
        text = (HERE / "ALGORITHM.md").read_text(encoding="utf-8")
        cards = parse_cards(text)
        if cards.keys() != STEPS.keys():
            raise PipelineError("ALGORITHM.md cards must match the step registry")
        return cards, common_guarantees(text)

    def prepare_route(self, *, force=False):
        cfg = self.config
        if cfg.main_theorem is not None:
            self.check_blind_path("route", cfg.archive)
            for step in GRADING_STEPS:
                if overlaps(cfg.archive, cfg.folder(step)):
                    raise PipelineError("route: archive_source overlaps a grading folder")
        destination = cfg.folder("route") / "route.json"
        self.check_write_path(destination)
        cache_dir = cfg.work / ".route-cache"
        if cfg.main_theorem is not None:
            self.check_write_path(cache_dir)
            self.check_write_path(destination.with_suffix(".key"))
        record = build_route(cfg.archive, cfg.root, cfg.main_theorem,
                             timeout=ROUTE_TIMEOUT_SECONDS, cache_dir=cache_dir,
                             checkpoint=destination, force=force)
        self.route_timeout = record if record["status"] == "timed_out" else None
        print(f"Route: {record['status']} ({destination})", flush=True)

    def main_statement(self, required=False, planning=False):
        cfg = self.config
        if cfg.statement_file is not None:
            self.check_blind_path("build/statement lookup", cfg.statement_file)
            if required and not cfg.statement_file.is_file():
                raise PipelineError(f"Missing root statement: {cfg.statement_file}")
            return cfg.statement_file
        folder = cfg.planner / "statements"
        self.check_blind_path("build/statement lookup", folder)
        unresolved = folder / f"*.lean.txt (match {cfg.root})"
        if planning:
            return unresolved
        short = cfg.root.rsplit(".", 1)[-1]
        matches = {cfg.root: [], short: []}
        for path in sorted(folder.glob("*.lean.txt")):
            self.check_blind_path("build/statement lookup", path)
            if path.name == "premises.lean.txt":
                continue
            names = set(declaration_names(path.read_text(encoding="utf-8")))
            for name in names & matches.keys():
                matches[name].append(path)
        candidates = matches[cfg.root] or matches[short]
        if len(candidates) > 1:
            filenames = ", ".join(path.name for path in candidates)
            raise PipelineError(f"Ambiguous statement for {cfg.root} in {folder}: {filenames}; set statement_file")
        if candidates:
            return candidates[0]
        if required:
            raise PipelineError(f"No statement for {cfg.root} found in {folder}; set statement_file")
        return unresolved

    def assembly(self, step):
        cfg = self.config
        candidates = []
        if step not in {"lit", "v7"}:
            for earlier in ORDER[:ORDER.index(step)]:
                if earlier in REVISIONS:
                    folder = cfg.folder(earlier)
                    if earlier in self.planned_versions:
                        planned = self.planned_versions[earlier]
                        paths = [planned] if planned is not None else []
                    elif earlier == "gatefix" and (gate := self.gate_status()):
                        fixed = self.fixed_assembly(gate)
                        paths = [fixed] if fixed is not None else []
                    elif (folder / ".incomplete").exists():
                        paths = []
                    else:
                        paths = versions(folder)
                    candidates.extend((version(p), ORDER.index(earlier), p) for p in paths)
        if step in {"paper", "papercheck", "paperfix"} and "credits" in self.planned_versions:
            return cfg.folder("credits") / "assembled.md"
        if candidates:
            source = max(candidates)[2]
            if step in {"paper", "papercheck", "paperfix"} and source.parent == cfg.folder("citefinal"):
                folder = cfg.folder("credits")
                output = folder / "assembled.md"
                if output.is_file() and not (folder / ".incomplete").exists():
                    record = read_record(folder / "step-manifest.json")
                    if record.get("source") == input_hash(self.assembly("credits"), "credits"):
                        return output
            if step in CITEFINAL_CONSUMERS and source.parent == cfg.folder("citefinal"):
                folder = cfg.folder("citefinal-recheck")
                checked = folder / source.name
                if "citefinal-recheck" in self.planned_versions:
                    return checked
                if checked.is_file() and not (folder / ".incomplete").exists():
                    return checked
            return source
        try:
            return findAsm(cfg.folder("writer"))
        except PipelineError:
            return cfg.folder("writer") / "assembled.md"

    def job(self, step, folder, grader=None, planning=False, *, gate_round=None, assembly=None,
            gate_previous=None, recheck_diff=None, citation_diff=None):
        cfg = self.config
        spec = STEPS[step]
        if step in ROUTE_READERS | {"build-and-plan", "supply", "review"}:
            self.check_blind_path(step, cfg.archive)
        if step == "build-and-plan" and cfg.cache is not None:
            self.check_blind_path(step, cfg.cache)
        root = cfg.planner if step == "build-and-plan" else folder
        inputs = []
        extras = {}
        ideas_input = None
        output_specs = list(spec.outputs)
        for origin, *names in spec.inputs:
            if origin == "planner":
                source = cfg.planner
            elif origin == "templates":
                source = TASKS
            else:
                source = cfg.folder(origin)
            inputs.extend((source / name, Path(name).name) for name in names)
        route_timeout = self.route_timeout if step in ROUTE_READERS and not planning else None
        if step in ROUTE_READERS and route_timeout is None:
            inputs.append((cfg.folder("route") / "route.json", "route.json"))
        if step == "revise":
            reports = [(folder / "r0.json", f"review/{model}/r0.json")
                       for folder, model in cfg.job_folders("review")]
            inputs.extend(reports)
            extras["review_reports"] = "\n".join(f"- `{dest}`" for _, dest in reports)
        if step == "gate":
            citation_check = cfg.folder("citecheck") / "citation-check.md"
            if citation_check.is_file() and not (citation_check.parent / ".incomplete").exists():
                inputs.append((citation_check, citation_check.name))
        if step in GATE_STEPS and gate_round is not None and gate_round > 1:
            report = cfg.folder(f"gatefix-r{gate_round - 1}") / GATEFIX_IDEAS_REPORT
            if planning or report.is_file():
                ideas_input = f"previous-{report.name}"
                inputs.append((report, ideas_input))
        if step == "gate" and gate_round is not None and gate_round > 1:
            reports = [(folder / "report.md", f"previous-gate/{model}/report.md")
                       for folder, model in cfg.job_folders("gate", gate_round - 1)]
            inputs.extend(reports)
            inputs.append((cfg.folder(f"gatefix-r{gate_round - 1}") / "gatefix-log.md", "gatefix-log.md"))
            extras["gate_reports"] = "\n".join(f"- `{dest}`" for _, dest in reports)
            extras["previous_round"] = gate_round - 1
            extras["gate_diff"] = GATE_RECHECK_DIFF
        if step == "gatefix":
            reports = [(folder / "report.md", f"gate/{model}/report.md")
                       for folder, model in cfg.job_folders("gate", gate_round)]
            inputs.extend(reports)
            inputs.append((cfg.folder("audit2") / "report.md", "audit2-report.md"))
            paper = cfg.folder("paper")
            lint_reports = (folder / PROVENANCE_LINT_REPORT, paper / PAPER_PREFLIGHT_REPORT,
                            paper / PROVENANCE_LINT_REPORT)
            for path in lint_reports:
                self.check_blind_path(step, path)
            extras["lint_reports"] = ", ".join(f"`{path}`" for path in lint_reports)
            extras["gate_reports"] = "\n".join(f"- `{dest}`" for _, dest in reports)
            extras["proof_shrink_limit"] = f"{cfg.max_gatefix_proof_shrink * 100:g}%"
            extras["gatefix_round"] = gate_round or 1
            extras["sentence_change_limit"] = f"{GATEFIX_SENTENCE_LIMIT}%"
            extras["release_checks_note"] = (
                "The audit and citation check describe the original draft before release fixes. "
                "Check whether each finding still applies to this draft before acting on it."
                if gate_round is not None and gate_round > 1 else ""
            )
        if step in {"related", "lit"}:
            inputs.append((self.main_statement(planning=planning), "main-statement.lean.txt"))
        if step == "status" and cfg.research_status is not None:
            inputs.append((cfg.research_status, "research-status.md"))
        if step == "grade":
            scope = cfg.folder("scope") / "scope.json"
            include_scope = scope.is_file() or self.planned_versions.get("scope") is not None
            if include_scope:
                inputs.append((scope, "scope.json"))
                inputs.append((scope.with_name("scope-levels.json"), "scope-levels.json"))
            extras["scope_context"] = (
                "; scope.json traces how the archive uses the root and scope-levels.json records where the trace stopped"
                if include_scope else ""
            )
        if step in GRADING_STEPS:
            if cfg.keys is None:
                raise PipelineError(f"{step} requires answer_key_dir")
            inputs.append((cfg.keys / "key-insights.md", "key-insights.md"))
            if step == "grade":
                inputs.append((cfg.keys / "sources.md", "sources.md"))
            else:
                if not cfg.key_names:
                    raise PipelineError("grade-keys requires a nonempty grade_keys list")
                extras["key_names"] = ", ".join(str(key) for key in cfg.key_names)
        if gate_previous is not None:
            origins = {reference.rsplit("/", 1)[0] for reference in gate_previous}
            origin_paths = {}
            for origin in sorted(origins):
                origin_round, origin_model = origin.split("/")
                if step == "gate" and origin_round == f"r{gate_round - 1}":
                    dest = f"previous-gate/{origin_model}/report.md"
                else:
                    dest = f"original-gate/{origin}/report.md"
                    inputs.append((cfg.folder(f"gate-{origin_round}") / origin_model / "report.md", dest))
                origin_paths[origin] = dest
            extras["required_findings"] = "\n".join(
                f"- `{reference}` ({severity}) in `{origin_paths[reference.rsplit('/', 1)[0]]}`"
                for reference, severity in gate_previous.items()
            ) or "- None"
        excerpt = None
        if step == "lit":
            excerpt = self.assembly(step)
        if step in REVISIONS or step in ASSEMBLY_READERS:
            source = assembly if assembly is not None else self.assembly(step)
            dest = f"previous/{source.name}" if step in REVISIONS and step != "v7" else source.name
            inputs.append((source, dest))
            extras["assembly_in"] = dest
            if step == "grade" and source.parent == cfg.folder("citefinal-recheck"):
                inputs.insert(-1, (source.parent / CITEFINAL_REVERTS, CITEFINAL_REVERTS))
            if step in REVISIONS:
                filename = f"assembled-v{max(REVISIONS[step], version(source) + 1)}.md"
                output_specs.append(filename)
                extras["assembly_out"] = filename
        statement = "the theorem stated in the exposition" if step == "chase" else "the theorem in main-statement.lean.txt"
        values = {
            "root": cfg.root, "root_short": cfg.root.rsplit(".", 1)[-1], "module": cfg.module,
            "audience": cfg.audience,
            "archive_path": str(cfg.archive) + "/", "folder": str(folder) + "/",
            "exclusions": cfg.exclusion_text(), "statement": cfg.statement or statement,
            "disallowed_hosts": ", ".join(cfg.disallowed_hosts) or "(none configured)",
            "tool_folder": cfg.tool, "build_project": cfg.project, "planner_folder": cfg.planner,
            "scope_max_levels": cfg.scope_max_levels, "supply_max_levels": cfg.supply_max_levels,
            "build_cache_note": (
                f"Reuse cached dependencies from {cfg.cache} read-only." if cfg.cache else ""
            ),
        } | extras
        template_name = "audit" if step == "audit2" else step
        generated = ()
        if step == "citefinal-recheck":
            generated = ((CITEFINAL_DIFF, citation_diff or ""),)
        if recheck_diff is not None:
            template_name = "gate-recheck"
            generated = ((GATE_RECHECK_DIFF, recheck_diff),)
        if route_timeout is not None:
            generated += (("route.json", json.dumps(route_timeout, ensure_ascii=False, indent=2) + "\n"),)
        if step in {"gate", "gatefix"}:
            if self.gate_facts is None:
                self.gate_facts = self.axiom_facts()
            generated += (("facts.md", self.gate_facts),)
        if step == "build-and-plan" and cfg.interfaces:
            values["extracted_folder"] = cfg.tool / "out" / cfg.target
            output_specs.extend(("interface-statements.json", "oplog.sqlite"))
        template = (TASKS / f"{template_name}.md").read_text(encoding="utf-8")
        if step == "build-and-plan":
            plan_brief = "plan-interfaces" if cfg.interfaces else "plan-units"
            fragment = (TASKS / f"{plan_brief}.md").read_text(encoding="utf-8")
            template = template.replace("{{plan_task}}", fragment.rstrip("\n"))
        prompt = render_template(template, values)
        if cfg.standing and step in WEB_STEPS:
            if exclusions := cfg.standing.search_exclusions():
                prompt += ("\nSkip these accounts. Omit their titles, URLs and contents from downstream "
                           "reports and drafts.\n" + exclusions + "\n")
        if cfg.standing and step in {"status", "related", "strategy", "writer", "lit", *REVISIONS}:
            prompt += "\n" + cfg.standing.handoff() + "\n"
        if cfg.interfaces and step in {
            "build-and-plan", "status", "why", "strategy", "writer", "scope", "supply", "skeleton",
            "review", "revise", "audit", "audit2", "gate", "gatefix", "grade", "grade-keys", "citefinal-recheck",
        }:
            candidates = step in {"build-and-plan", "scope", "supply"}
            if candidates:
                items = [(item, None) for item in cfg.interfaces]
            else:
                units = cfg.planner / "units4.json"
                self.check_blind_path(step, units)
                items = []
                if units.exists() or not planning:
                    plan = json.loads(units.read_text())
                    if plan["main_theorem"] != cfg.root:
                        raise PipelineError(f"{units}: expected plan for {cfg.root}, rerun build-and-plan")
                    for unit in plan["standard_inputs"]:
                        if "interface" in unit:
                            if unit.get("interface_verified") is not True or unit["interface"] not in cfg.interfaces:
                                raise PipelineError(f"{units}: rerun build-and-plan to verify {unit['id']}")
                            items.append((unit["interface"], unit["statement"]))
            if items:
                prompt += "\nReleased exposition interfaces\n\n"
                for item, statement_text in items:
                    pointer = f", {item['propositions']}" if "propositions" in item else ""
                    defining_module = f" (defining module {item['module']})" if "module" in item else ""
                    prompt += f"- {item['root']}{defining_module} — {item['exposition']} ({item['url']}){pointer}\n"
                    if statement_text:
                        prompt += f"```lean\n{statement_text}\n```\n"
                if step != "build-and-plan":
                    if candidates:
                        prompt += "Check the declaration in the archive before using a candidate. "
                    prompt += (
                        "Cite the named exposition with its URL and pointer in place of reproving the theorem. "
                        "At each call site, check that every hypothesis holds and explain the argument "
                        "from its conclusion to the claim. Flag any undischarged hypothesis, stronger "
                        "conclusion, or missing intervening argument as a gap.\n"
                    )
        if ideas_input:
            prompt += (f"\nRead the advisory warning in `{ideas_input}`. Check whether any listed sentence was "
                       "the only statement of an idea. Compare with the current draft and verify the evidence. "
                       "Treat any verified loss as a consequence of the preceding edit.\n")
        if step == "gatefix" and gate_previous is not None:
            prompt += (
                "\nTreat each NOT RESOLVED row in a gate report as an actionable finding when it refers to "
                "a listed finding and appears outside a code fence. Use its evidence to verify the requested "
                "correction. In gatefix-log.md, identify the reporting referee and "
                "quote the row's full finding reference. A RESOLVED row records that referee's disposition. "
                "Address any remaining objection from the other referees. Skip new presentation findings marked "
                "Scope: UNCHANGED. Treat a missing disposition as NOT RESOLVED. If rows conflict, use the "
                "NOT RESOLVED disposition. Use the original reports below when a row is missing.\n\n"
                + values["required_findings"] + "\n"
            )
        if cfg.contract_cards and step not in MEASUREMENT_STEPS:
            cards, common = self.algorithm_contracts
            prompt = format_preamble(cards, common, step) + prompt
        engine = cfg.settings(step, grader)
        if step == "paper":
            if cfg.notice_text is None:
                raise PipelineError("paper requires notice_text in the target config")
            facts = self.paper_facts(planning=planning, assembly=source)
            notice = self.paper_notice(engine, facts)
            generated = (("facts.md", facts), ("notice.tex", notice),
                         ("disclosures.md", paper_disclosures(facts, notice)))
            ledger = cfg.folder("citefinal") / "citations-final.md"
            if ledger.is_file() and not (ledger.parent / ".incomplete").exists():
                self.check_blind_path(step, ledger)
                self.check_blind_path(step, source)
                assembly_text = source.read_text(encoding="utf-8") if source.is_file() else ""
                generated += (("citations-final.md", release_citation_ledger(
                    ledger.read_text(encoding="utf-8"), assembly_text
                )),)
        if step in {"papercheck", "paperfix"} and (ledger := cfg.folder("paper") / "citations-final.md").is_file():
            inputs.insert(0, (ledger, "citations-final.md"))
        if step == "paperfix":
            inputs.append((cfg.folder("paper") / "paper-assembly.md", "previous-paper-assembly.md"))
            inputs.extend((cfg.folder("paper") / name, "previous-" + name) for name in (*PAPER_FIELDS, "paper.tex"))
        outputs = tuple(tuple(root / name for name in group.split("|")) for group in output_specs)
        if step == "build-and-plan":
            outputs += ((cfg.project / "PROVENANCE.md",), (cfg.project / AXIOM_LOG,))
            if cfg.interfaces:
                extracted = cfg.tool / "out" / cfg.target
                outputs += ((extracted / "graph.sqlite",), (extracted / "explicit_edges.jsonl",))
        cwd = cfg.tool if step == "build-and-plan" else folder
        return Job(step, folder, cwd, prompt, engine, step not in REVIEW_STEPS,
                   outputs, tuple(inputs), excerpt, grader, generated, gate_round, gate_previous=gate_previous,
                   contract_cards=cfg.contract_cards)

    def gate_recheck_findings(self, round_number, prior_panel):
        if round_number is None or round_number <= 1 or self.config.full_review_every_round:
            return None
        if prior_panel is None:
            return {}  # The dry plan cannot predict the previous round's results.
        if any(not result["open_findings"] and not gate_accepts({model: result})
               for model, result in prior_panel.items()):
            return None
        # The runner reevaluates these citations on the current draft.
        return {reference: severity for reference, severity in gate_open_findings(prior_panel).items()
                if not reference.rsplit("/", 1)[-1].startswith(RUN_FILE_FINDING)}

    def jobs(self, step, planning=False, *, gate_round=None, assembly=None, previous_draft=None, prior_panel=None,
             citation_diff=None):
        gate_previous = self.gate_recheck_findings(gate_round, prior_panel) if step in GATE_STEPS else None
        recheck_diff = None
        if step == "gate" and gate_previous is not None:
            if planning:
                recheck_diff = ""
            else:
                self.check_blind_path(step, previous_draft)
                self.check_blind_path(step, assembly)
                recheck_diff = gate_draft_diff(previous_draft, assembly)
        if step == "credits":
            return []
        return [self.job(step, folder, grader, planning, gate_round=gate_round, assembly=assembly,
                         gate_previous=gate_previous, recheck_diff=recheck_diff, citation_diff=citation_diff)
                for folder, grader in self.config.job_folders(step, gate_round)]

    def check_blind_path(self, step, source):
        if self.config.standing_path and overlaps(source, self.config.standing_path):
            raise PipelineError(f"{step}: blind input or working path overlaps standing_report")
        keys = self.config.keys
        if step not in GRADING_STEPS and keys is not None and overlaps(source, keys):
            raise PipelineError(f"{step}: blind input or working path overlaps answer_key_dir")

    def check_write_path(self, path):
        for read_only in (self.config.archive, self.config.keys, self.config.standing_path):
            if read_only is not None and overlaps(path, read_only):
                raise PipelineError(f"Output path overlaps read-only input: {path}")

    def gate_assessments(self, gate_round=None):
        assessments = {}
        for panel in self.gate_panels(gate_round):
            assessments = panel
        return assessments

    def gate_panels(self, gate_round):
        if gate_round is None and not self.config.folder("gate").exists():
            return  # A selective run may have no legacy release gate at all.
        prior_panel = None
        for round_number in (None,) if gate_round is None else range(1, gate_round + 1):
            previous = self.gate_recheck_findings(round_number, prior_panel)
            assessments = {}
            for folder, model in self.config.job_folders("gate", round_number):
                report = folder / "report.md"
                self.check_blind_path("gate", report)
                if not output_exists(report) or (folder / ".incomplete").exists():
                    raise PipelineError(f"{folder.parent.name}: missing or incomplete gate report for {model}; "
                                        "rerun the gate")
                if round_number is not None:
                    manifest = folder / "step-manifest.json"
                    self.check_blind_path("gate", manifest)
                    staged_inputs = read_record(manifest).get("inputs")
                    if isinstance(staged_inputs, dict) and (GATE_RECHECK_DIFF in staged_inputs) != (previous is not None):
                        raise PipelineError(f"{manifest}: gate mode disagrees with round and config; rerun the gate")
                try:
                    assessments[model] = gate_assessment(report.read_text(encoding="utf-8"),
                                                         round_number=round_number, model=model,
                                                         previous=previous)
                except (OSError, ValueError, PipelineError) as error:
                    raise PipelineError(f"{report}: {error}") from error
            yield assessments
            prior_panel = assessments

    def stage_folders(self, step):
        cfg = self.config
        yield step, cfg.folder(step)
        if step in GATE_STEPS:
            for folder in sorted(cfg.work.glob(f"{cfg.target}-{step}-r*")):
                name = folder.name.removeprefix(f"{cfg.target}-")
                if GATE_ROUND.fullmatch(name) and folder.is_dir():
                    yield name, folder

    def gate_status_path(self):
        cfg = self.config
        return cfg.work / f"{cfg.target}-gate-status.json"

    def gate_status(self):
        path = self.gate_status_path()
        self.check_blind_path("gate", path)
        return read_record(path)

    def save_gate_status(self, status):
        path = self.gate_status_path()
        self.check_write_path(path)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temporary:
            json.dump(status, temporary, indent=2)
            temporary.write("\n")
        Path(temporary.name).replace(path)

    def fixed_assembly(self, status):
        if (round_number := status.get("fix_round")) is None:
            return None
        folder, _ = self.config.job_folders("gatefix", round_number)[0]
        filename = status.get("assembly", "")
        if ASSEMBLY.fullmatch(filename) and not (folder / ".incomplete").exists():
            path = folder / filename
            if path.is_file():
                return path
        return None

    def root_check_facts(self, provenance):
        fields = {}
        if provenance.is_file():
            for line in provenance.read_text(encoding="utf-8").splitlines():
                line = re.sub(r"^\s*(?:[-+*]\s+|\d+[.)]\s+)", "", line)
                line = re.sub(r"(\*\*|__|`+)(.+?)\1", r"\2", line.strip())
                label, colon, value = line.partition(":")
                label = label.strip()
                if label in {"Root declaration", "Root build", "Root axiom command exit"} and colon:
                    fields[label] = value.strip().removesuffix(".").rstrip()
                elif re.match(r"^Root build\b", line):
                    fields["Root build"] = ""
        if fields.get("Root declaration") != ", ".join(self.config.roots):
            fields.clear()

        build = fields.get("Root build", NOT_REBUILT)
        if "Root build" in fields and build not in {"succeeded", "failed", "not run"}:
            print(f"WARNING: unparseable Root build in {provenance}: {build!r}", file=sys.stderr)
            build = NOT_REBUILT
        if build == "not run":
            build = NOT_REBUILT

        axioms = "not run by this pipeline"
        unexpected = []
        if build == "failed":
            build, axioms = "build failed", "not run by this pipeline"
        elif build == "succeeded":
            axioms, unexpected = self.root_axioms(provenance.with_name(AXIOM_LOG), fields)

        lines = [f"- Root build: {build}.", f"- Root axiom check: {axioms}."]
        if unexpected:
            lines.append(f"- Unexpected root axioms: {', '.join(unexpected)}.")
        return lines

    def axiom_facts(self):
        provenance = self.config.project / "PROVENANCE.md"
        self.check_blind_path("paper", provenance)
        return "\n".join([*self.root_check_facts(provenance),
                          "- Route axiom check: not run by this pipeline."]) + "\n"

    def root_axioms(self, transcript, fields):
        self.check_blind_path("paper", transcript)
        exit_status = fields.get("Root axiom command exit")
        if not transcript.is_file():
            return ("failed" if exit_status not in (None, "0") else "not run by this pipeline"), []
        manifest_path = self.config.folder("build-and-plan") / "step-manifest.json"
        self.check_blind_path("paper", manifest_path)
        manifest = read_record(manifest_path)
        started_ns = manifest.get("axiom_log_after_ns")
        if (manifest.get("execution", {}).get("status") != "ok"
                or not isinstance(started_ns, int) or transcript.stat().st_mtime_ns <= started_ns):
            print(f"WARNING: missing or stale root axiom log: {transcript}", file=sys.stderr)
            return "failed", []
        output = transcript.read_text(encoding="utf-8")
        if not output.strip() and exit_status is None:
            return "not run by this pipeline", []
        results = [classify_axioms(root, output, exit_status) for root in self.config.roots]
        status, unexpected = results[0]
        if len(results) > 1:
            unexpected = sorted({axiom for _, names in results for axiom in names})
            status = next((value for value, _ in results if value not in STANDARD_AXIOM_RESULTS),
                          "completed (standard axioms only)")
        if status == "failed" and exit_status in (None, "0"):
            print(f"WARNING: no unambiguous #print axioms result for {self.config.root} in {transcript}",
                  file=sys.stderr)
        return status, unexpected

    def execution_manifests(self, steps):
        for step in steps:
            for name, base in self.stage_folders(step):
                yield name, base / "step-manifest.json"
                if step in PANELS and base.is_dir():
                    for folder in sorted(base.iterdir()):
                        if folder.is_dir():
                            yield f"{name}/{folder.name}", folder / "step-manifest.json"

    @staticmethod
    def base_step(name):
        stage = name.partition("/")[0]
        match = GATE_ROUND.fullmatch(stage)
        return match[1] if match else stage

    def execution_records(self, steps, *, for_notice=False):
        cfg = self.config
        costs_path = cfg.work / f"{cfg.target}-costs.json"
        if for_notice:
            self.check_blind_path("paper", costs_path)
        costs = read_record(costs_path)
        prior = {}
        if costs.get("target") == cfg.target and isinstance(costs.get("jobs"), list):
            prior = {row["step"]: {"backend": "unknown"} | row for row in costs["jobs"]
                     if isinstance(row, dict) and isinstance(row.get("step"), str)
                     and row.get("status") in ("ok", "failed", "skipped")}

        recheck_skipped = False
        for name, manifest in self.execution_manifests(steps):
            fallback = prior.pop(name, None)
            if recheck_skipped and name.startswith("citefinal-recheck/"):
                continue
            if for_notice and name == "credits":
                continue
            if for_notice:
                self.check_blind_path("paper", manifest)
            execution = read_record(manifest).get("execution")
            status = execution.get("status") if isinstance(execution, dict) else None
            if name == "citefinal-recheck":
                recheck_skipped = status == "skipped"
                if recheck_skipped and not for_notice:
                    yield name, execution, False
                continue
            if status in ("ok", "failed") and "model" in execution:
                yield name, {"backend": "unknown"} | execution, False
                continue
            step = self.base_step(name)
            output_root = cfg.planner if step == "build-and-plan" else manifest.parent
            outputs = STEPS[step].outputs
            if "/" not in name and step in PANELS:
                outputs = ()
            has_outputs = False
            if for_notice:
                has_outputs = (
                    any((output_root / path).exists() for group in outputs for path in group.split("|"))
                    or (step in REVISIONS and bool(versions(output_root)))
                    or (step == "build-and-plan" and (cfg.project / "PROVENANCE.md").is_file())
                )
            if fallback is not None or has_outputs:
                yield name, fallback, True
        for name, execution in sorted(prior.items()):
            if (self.base_step(name) in steps
                    and not (recheck_skipped and name.startswith("citefinal-recheck/"))):
                yield name, execution, True

    def paper_notice(self, engine, facts):
        families = {engine.family}
        incomplete_history = False
        for name, execution, missing in self.execution_records(ORDER[:ORDER.index("paper")], for_notice=True):
            if missing:
                print(f"WARNING: {name}: missing or unreadable execution manifest", file=sys.stderr)
                incomplete_history = True
            if execution and execution.get("status") == "ok":
                family = execution.get("family") or BACKEND_FAMILIES.get(execution["backend"], "unknown")
                families.add(family)
        ordered = [family for family in BACKEND_FAMILIES.values() if family in families]
        ordered += sorted(families - set(ordered))
        wording = " and ".join(ordered)
        template = self.config.notice_text
        if "lean_build_check" not in PLACEHOLDER.findall(template):
            raise PipelineError("paper: notice_text must include {{lean_build_check}}")
        notice = render_template(template, {"model_families": wording,
                                            "lean_build_check": lean_build_check_notice(facts)})
        if "model_families" not in PLACEHOLDER.findall(template):
            notice += f"\n\nThe recorded model families were {wording}."
        if incomplete_history:
            notice += ("\n\nSome job manifests were missing or unreadable. "
                       "The model list reflects the available records.")
        return notice

    def paper_facts(self, *, planning=False, assembly=None):
        cfg = self.config
        provenance = cfg.project / "PROVENANCE.md"
        verification = self.axiom_facts()
        if self.gate_facts is not None and verification_status_lines(verification) != verification_status_lines(self.gate_facts):
            raise PipelineError("paper: verification statuses differ from the gate record")

        def counts(path, labels):
            reported = {}
            if path is not None:
                self.check_blind_path("paper", path)
                reported = reported_counts(path)
            return "\n".join(f"- {label}: {reported.get(label.casefold(), 'unknown')}" for label in labels)

        initial_report = cfg.folder("citecheck") / "citation-check.md"
        self.check_blind_path("paper", initial_report)
        initial_counts = reported_counts(initial_report)
        outcomes = [initial_counts.get(label.casefold()) for label in INITIAL_CITATION_COUNTS]
        initial_total = sum(outcomes) if None not in outcomes else None
        final_counts = reported_counts(cfg.folder("citefinal") / "citations-final.md")
        final_outcomes = [final_counts.get(label.casefold()) for label in FINAL_CITATION_COUNTS.values()]
        ledger_total = sum(final_outcomes[:3]) if None not in final_outcomes[:3] else None
        assembly = assembly if assembly is not None else self.assembly("paper")
        self.check_blind_path("paper", assembly)
        final_total = (sum(1 for _ in bibliography_entries(assembly.read_text(encoding="utf-8")))
                       if assembly.is_file() else None)

        lines = [
            "# Facts for the paper", "",
            f"- Theorem: `{cfg.root}`",
            f"- Lean module: `{cfg.module}`",
            f"- Archive: {cfg.archive_reference or 'public reference unknown'}",
            f"- Archive source (local path): `{cfg.archive}`",
            counts(provenance, ("Local import closure lines",)),
            verification.rstrip(),
            "", "## Completed jobs recorded by the runner", "",
            "| Step | Model | Effort | Jobs |", "| --- | --- | --- | ---: |",
        ]
        models = Counter()
        for name, manifest in self.execution_manifests(ORDER[:ORDER.index("paper")]):
            self.check_blind_path("paper", manifest)
            if name == "credits" or (manifest.parent / ".incomplete").exists():
                continue
            metadata = read_record(manifest).get("execution", {})
            # Grading manifests supply execution metadata only. Reports stay in grading folders.
            if isinstance(metadata, dict) and metadata.get("status") == "ok" and isinstance(
                metadata.get("model"), str
            ):
                models[name.partition("/")[0], metadata["model"], metadata.get("effort", "unknown")] += 1
        for (step, model, effort), count in models.items():
            lines.append(f"| {step} | {model} | {effort} | {count} |")
        gate = self.gate_status()
        assessments = gate.get("panel", {}) if planning else self.gate_assessments(gate.get("round"))
        verdicts = {model: result["verdict"] for model, result in assessments.items()}
        lines += ["", "## Release gate", "",
                  f"- Gate verdict: {max(verdicts.values(), key=GATE_VERDICTS.index, default='unknown')}"]
        lines.extend(f"- {model}: {verdict}" for model, verdict in verdicts.items())
        if gate:
            lines.append(f"- Gate loop status: {gate['status']}")
            detail = f"Gate loop {gate['status']} after round {gate.get('round', 'unknown')}"
            if verdicts:
                detail += "; " + ", ".join(f"{model} {verdict}" for model, verdict in verdicts.items())
            lines.append(f"- {detail}.")
        if not gate_accepts(assessments):
            lines.append(f"- {gate_disclosure(assessments)}")
        fixed = self.fixed_assembly(gate)
        fix_log = fixed.with_name("gatefix-log.md") if fixed is not None else None
        if not gate:
            fix_log = cfg.folder("gatefix") / "gatefix-log.md"
        lines += [
            "", "## Counts from the job logs", "",
            "**Evidence-checked revision**",
            counts(cfg.folder("revise") / "revise-log.md", ("Applied", "Rejected", "Inapplicable")),
            "", "**Release fixes**",
            counts(fix_log, ("Applied", "Rejected", "Inapplicable", "Citations corrected", "Citations removed")),
            "", "**Citation fetch-check**",
            counts(initial_report, INITIAL_CITATION_COUNTS),
            "", "**Final citation check**",
            counts(cfg.folder("citefinal") / "citations-final.md", FINAL_CITATION_COUNTS.values()),
            "", "**Citation stage scope**",
            (f"- Final citation ledger outcome tally: {ledger_total} rows (body citations and bibliography records, including removed records)."
             if ledger_total is not None else "- Final citation ledger outcome tally: unknown."),
            (f"- Initial citation check covered {initial_total} citation occurrences in an earlier draft."
             if initial_total is not None else "- Initial citation check coverage in the earlier draft is unknown."),
            (f"- Final bibliography has {final_total} {'entry' if final_total == 1 else 'entries'}."
             if final_total is not None else "- Final bibliography entry count is unknown."),
            "", "## Limitations to disclose", "",
            "- An automated pipeline used Lean dependency extraction, scripted checks, and AI work "
            "to produce the exposition.",
            "- Automated reviewers and graders can share blind spots.",
            "- Describe literature verification at the level supported by the recorded counts.",
            "- The checks concern this theorem and the claims about its uses covered by the exposition.",
            "- The pipeline uses automated checks. Publication decisions and wider claims about the archive fall outside the scope of the automated run record.",
            "",
        ]
        return "\n".join(lines)

    def inline_inputs(self, job):
        generated = dict(job.generated)
        if job.literature_lines is not None:
            self.check_blind_path(job.step, job.literature_lines)
            lines = job.literature_lines.read_text(encoding="utf-8").splitlines()
            generated["exposition-literature-lines.txt"] = "".join(
                f"{n}:{line}\n" for n, line in enumerate(lines, 1) if LITERATURE_LINES.search(line)
            )
        return generated

    def fingerprint(self, job, *, staged=False):
        hashes = {}
        self.check_blind_path(job.step, job.cwd)
        for source, dest in job.inputs:
            path = job.folder / dest if staged else source
            self.check_blind_path(job.step, path)
            if not path.exists():
                hint = " (or drafts/assembled.md)" if path.name == "assembled.md" else ""
                raise PipelineError(f"{job.name}: missing input {path}{hint}")
            if dest in {"POSTING.md", "previous-POSTING.md"}:
                hashes[dest] = hashlib.sha256(posting_body(path)).hexdigest()
            else:
                hashes[dest] = input_hash(path, job.name)
        inline = dict(job.generated) if staged else self.inline_inputs(job)
        if staged and job.literature_lines is not None:
            inline["exposition-literature-lines.txt"] = ""
        for dest, content in inline.items():
            path = job.folder / dest
            self.check_blind_path(job.step, path)
            hashes[dest] = (input_hash(path, job.name) if staged else
                            hashlib.sha256(content.encode("utf-8")).hexdigest())
        prompt = (job.folder / "TASK.md").read_bytes() if staged else job.prompt.encode("utf-8")
        record = {"inputs": hashes, "task_sha256": hashlib.sha256(prompt).hexdigest(),
                  "model": job.model, "effort": job.effort, "write": job.write,
                  "backend": job.engine.backend, "family": job.engine.family,
                  "contract_cards": job.contract_cards}
        if job.step in PRESERVATION_STEPS | {"writer", "citecheck"} or not job.write:
            record["output_validation"] = 1
        if job.engine.command:
            record["command"] = job.engine.command
        if job.step == "gatefix":
            record["max_gatefix_proof_shrink"] = self.config.max_gatefix_proof_shrink
            if job.gatefix_baseline is not None:
                self.check_blind_path(job.step, job.gatefix_baseline)
                record["gatefix_baseline_sha256"] = input_hash(job.gatefix_baseline, job.name)
        record["fingerprint"] = hashlib.sha256(json.dumps(record, sort_keys=True).encode("utf-8")).hexdigest()
        return record

    def check_gatefix_reports(self, job):
        assembly, _ = job.inputs[-1]
        self.check_blind_path(job.step, assembly)
        if not assembly.is_file():
            return  # Staging will report the missing assembly.
        original = self.assembly("gate") if (job.gate_round or 1) > 1 else assembly
        self.check_blind_path(job.step, original)
        for source, dest in job.inputs:
            if dest not in {"audit2-report.md", "citation-check.md"} and not dest.startswith("gate/"):
                continue
            manifest = source.parent / "step-manifest.json"
            self.check_blind_path(job.step, manifest)
            record = read_record(manifest)
            if not isinstance(record.get("inputs"), dict):
                raise PipelineError(f"{job.name}: missing or invalid manifest {manifest}; rerun the check for {source}")
            checked = assembly if dest.startswith("gate/") else original
            if ((source.parent / ".incomplete").exists()
                    or record["inputs"].get(checked.name) != input_hash(checked, job.name)):
                raise PipelineError(f"{job.name}: {source} is stale for {checked.name}; rerun its check")

    def stage(self, job, previous_inputs):
        def copy_file(source, dest):
            source, dest = Path(source), Path(dest)
            self.check_blind_path(job.step, source)
            self.check_write_path(dest)
            if job.step == "writer" and self.config.standing:
                self.config.standing.check_writer_text(source.read_bytes(), source)
            return shutil.copy2(source, dest)

        self.check_write_path(job.folder)
        self.check_blind_path(job.step, job.cwd)
        if job.step == "gatefix":
            self.check_gatefix_reports(job)
        job.folder.mkdir(parents=True, exist_ok=True)
        generated = self.inline_inputs(job)
        previous = job.folder / "previous"
        if previous.is_symlink():
            raise PipelineError(f"{job.name}: symlink staging destination {previous}")
        for folder in (job.folder, previous):
            for path in folder.glob("assembled-v*.md"):
                self.check_write_path(path)
                path.unlink()
        current = set(generated) | {dest for _, dest in job.inputs}
        for dest in previous_inputs.keys() - current:
            stale = job.folder / dest
            if not stale.resolve().is_relative_to(job.folder.resolve()) or stale == job.folder:
                raise PipelineError(f"{job.name}: invalid staged input in manifest: {dest}")
            self.check_write_path(stale)
            if stale.is_dir():
                shutil.rmtree(stale)
            else:
                stale.unlink(missing_ok=True)
        for source, dest in job.inputs:
            target = job.folder / dest
            if not source.exists():
                hint = " (or drafts/assembled.md)" if source.name == "assembled.md" else ""
                raise PipelineError(f"{job.name}: missing input {source}{hint}")
            self.check_blind_path(job.step, source)
            self.check_write_path(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                # Refuse symlinked directory trees without traversing them.
                if any(entry.is_symlink() for entry in source.rglob("*")):
                    raise PipelineError(f"{job.name}: symlink in staged directory {source}")
                if target.is_symlink():
                    raise PipelineError(f"{job.name}: symlink staging destination {target}")
                if target.exists():
                    shutil.rmtree(target)
                shutil.copytree(source, target, copy_function=copy_file)
            elif dest in {"POSTING.md", "previous-POSTING.md"}:
                target.write_bytes(posting_body(source))
            else:
                copy_file(source, target)
        if job.step == "writer" and self.config.standing:
            for name, content in {"TASK.md": job.prompt, **generated}.items():
                self.config.standing.check_writer_text(content.encode("utf-8"), name)
        for dest, content in generated.items():
            destination = job.folder / dest
            self.check_write_path(destination)
            destination.write_text(content, encoding="utf-8")
        prompt = job.folder / "TASK.md"
        self.check_write_path(prompt)
        prompt.write_text(job.prompt, encoding="utf-8")

    def existing(self, job):
        return [next((p for p in group if output_exists(p)), None) for group in job.outputs]

    def final_citation_warnings(self, job, log=None, *, annotate=False, resume=False):
        ledger = job.folder / "citations-final.md"
        assembly = job.outputs[-1][0]
        if resume:
            original = assembly.with_name(BEFORE_CLEANUP + assembly.name)
            self.check_blind_path(job.step, original)
            if original.is_file():
                assembly = original
        for path in (ledger, assembly, job.log):
            self.check_blind_path(job.step, path)
        if annotate:
            self.check_write_path(ledger)
        if log is None:
            retry_log = replace(job, retry=True).log
            selected_log = retry_log if retry_log.is_file() else job.log
            self.check_blind_path(job.step, selected_log)
            log = selected_log.read_text(encoding="utf-8", errors="replace") if selected_log.is_file() else ""
        warnings = check_final_citations(ledger, assembly, self.config.disallowed_hosts, log, annotate=annotate)
        return "".join(f" | WARNING: {message}" for message in warnings)

    def write_residue_log(self, folder, log):
        path = folder / RESIDUE_LOG
        self.check_write_path(path)
        path.write_text(log, encoding="utf-8")

    def clean_citefinal(self, job, *, resume=False):
        output = job.outputs[-1][0]
        unchecked = output.with_name(BEFORE_CLEANUP + output.name)
        self.check_write_path(unchecked)
        if resume and unchecked.is_file():
            original = unchecked.read_bytes()
        else:
            original = output.read_bytes()
        cleaned, log = clean_exposition(original.decode("utf-8"))
        if cleaned.encode("utf-8") != original:
            unchecked.write_bytes(original)
            output.write_bytes(cleaned.encode("utf-8"))
        elif not resume:
            unchecked.unlink(missing_ok=True)
        self.write_residue_log(job.folder, log)
        return "".join(f" | WARNING: {warning}" for warning in exposition_warnings(cleaned))

    def remaining_unconfirmed(self):
        return self.final_citation_counts().get("remaining unconfirmed")

    def final_citation_counts(self):
        ledger = self.config.folder("citefinal") / "citations-final.md"
        self.check_blind_path("citefinal", ledger)
        return reported_counts(ledger)

    def save_paper_facts(self, content=None):
        facts = self.config.folder("paper") / "facts.md"
        self.check_write_path(facts)
        facts.parent.mkdir(parents=True, exist_ok=True)
        facts.write_text(self.paper_facts() if content is None else content, encoding="utf-8")

    def package_paper(self, folder):
        ledger = "citations-final.md"
        package = folder / "package"
        self.check_write_path(package)
        if package.exists():
            shutil.rmtree(package)
        package.mkdir()
        names = [*PAPER_UPLOADS]
        for name in (*PAPER_UPLOADS, ledger):
            source, target = folder / name, package / name
            self.check_blind_path("paper", source)
            self.check_write_path(target)
            if name == ledger:
                if not source.is_file():
                    target.unlink(missing_ok=True)
                    continue
                names.append(name)
            shutil.copyfile(source, target)
        inventory = folder / PAPER_FILE_LIST
        self.check_write_path(inventory)
        inventory.write_text("# Posting package files\n\n" + "".join(f"- `{name}`\n" for name in names),
                             encoding="utf-8")

    def check_paper_inputs(self, job):
        assembly = job.inputs[-1][0]
        self.check_blind_path(job.step, assembly)
        job_report = job.folder / PAPER_PREFLIGHT_REPORT
        self.check_write_path(job_report)
        facts = dict(job.generated)["facts.md"]
        try:
            if assembly.is_file():
                lint_release_text([assembly], job.name, job_report,
                                  self.config.provenance_allowlist, check_identifiers=False)
                text = assembly.read_text(encoding="utf-8")
                if citations := list(run_file_gate_findings(assembly, text)):
                    raise PipelineError(f"{job.name}: {citations[0]}\nRerun gate and gatefix.")
                if finding := optional_material_finding(text):
                    raise PipelineError(f"{job.name}: BLOCKING: {finding}")
                for warning in citation_placement_warnings(text):
                    self.log_gate(f"{job.name}: WARNING: {assembly.name}:{warning}")
            if detail := next((line[2:] for line in facts.splitlines()
                               if line.startswith("- Unexpected root axioms:")), None):
                raise PipelineError(f"{job.name}: {detail} See facts.md.")
        except PipelineError:
            self.check_write_path(job.marker)
            self.save_paper_facts(facts)
            notice = job.folder / "notice.tex"
            self.check_write_path(notice)
            notice.write_text(dict(job.generated)["notice.tex"], encoding="utf-8")
            job.marker.touch()
            raise

    @cached_property
    def archive_declarations(self):
        cfg = self.config
        self.check_blind_path("release lint", cfg.archive)
        declarations = {cfg.root, cfg.root.rsplit(".", 1)[-1]}
        if cfg.main_theorem:
            declarations.update((cfg.main_theorem, cfg.main_theorem.rsplit(".", 1)[-1]))
        for module in cfg.archive.rglob("*.lean"):
            if module.is_symlink() or not module.is_file():
                continue
            try:
                for name in declaration_names(module.read_text(encoding="utf-8"), qualified=True):
                    declarations.update((name, name.rsplit(".", 1)[-1]))
            except (OSError, UnicodeError):
                continue
        return frozenset(declarations)

    def lint_job_outputs(self, job, paths):
        warning = ""
        if job.step != "revise":
            report = job.folder / PROVENANCE_LINT_REPORT
            self.check_write_path(report)
            warning = lint_release_text(paths, job.name, report, self.config.provenance_allowlist,
                                        declarations=self.archive_declarations)
        route_path = job.folder / "route.json"
        if job.step in {"paper", "paperfix"}:
            route_path = self.config.folder("route") / "route.json"
        self.check_blind_path(job.step, route_path)
        route = (self.route_timeout if job.step in {"paper", "paperfix"} and self.route_timeout is not None
                 else read_record(route_path))
        for path in paths:
            if path.name == "POSTING.md":
                continue
            text = path.read_text(encoding="utf-8")
            latex = path.suffix == ".tex"
            if latex:
                text = paper_body(text)
            problems = list(route_paragraph_problems(text, route, latex=latex))
            if problems and job.step != "revise":
                raise PipelineError(f"{job.name}: " + ". ".join(problems))
            warning += "".join(f" | WARNING: {message}" for message in problems)
            optional, total = optional_material_counts(text, latex=latex)
            if optional * 100 > total * 15:
                warning += f" | WARNING: {optional_material_summary(optional, total)} The target is about 15%."
        return warning

    def preservation_warnings(self, job, outputs):
        step = job.step
        warnings = []
        names = []

        def report_list(value, label, *, nonempty=False):
            if not isinstance(value, list) or (nonempty and not value):
                expected = "a nonempty list" if nonempty else "a list"
                warnings.append(f"{label}: expected {expected}")
                return []
            return value

        def records(value, label, *, nonempty=False):
            for row in report_list(value, label, nonempty=nonempty):
                if isinstance(row, dict):
                    yield row
                else:
                    warnings.append(f"{label}: expected an object for each record")

        for path in outputs[:-1]:
            if path.suffix == ".md":
                text = path.read_text(encoding="utf-8")
                if not text.strip():
                    raise PipelineError(f"{path}: empty preservation report")
                if step == "skeleton":
                    entries = re.findall(r"(?m)^Units:[ \t]*(\S.*)$", text)
                    if len(entries) != 1:
                        warnings.append(f"{path.name}: expected one Units line")
                    for entry in entries:
                        names.extend(name.strip().strip("`") for name in entry.split(","))
                continue
            value = checked_json(path)
            if path.name in {"scope-levels.json", "levels.json"}:
                for row in records(value, path.name, nonempty=True):
                    names.extend(report_list(row.get("declarations_opened"), f"{path.name}: declarations_opened"))
                    dependencies = records(row.get("unopened_dependencies"), f"{path.name}: unopened_dependencies")
                    names.extend(dep.get("name") for dep in dependencies)
            elif step in {"scope", "supply"}:
                if not isinstance(value, dict):
                    warnings.append(f"{path.name}: expected an object")
                    continue
                fields = ("consumers", "variants", "conditions") if step == "scope" else ("suppliers",)
                for field in fields:
                    for row in records(value.get(field), f"{path.name}: {field}"):
                        if field == "conditions":
                            uses = records(row.get("used_in"), f"{path.name}: used_in")
                            names.extend(item.get("name") for item in uses)
                        else:
                            names.append(row.get("name"))
            else:
                for row in records(value, path.name, nonempty=step == "v7"):
                    names.extend(report_list(row.get("lean_names"), f"{path.name}: lean_names", nonempty=True))
        for name in names:
            if not isinstance(name, str) or name not in self.archive_declarations:
                warnings.append(f"unknown Lean unit {name!r}")
        if not names:
            warnings.append("preservation report records no traced Lean units")
        source, _ = job.inputs[-1]
        self.check_blind_path(step, source)
        before = source.read_text(encoding="utf-8")
        after = outputs[-1].read_text(encoding="utf-8")
        if not after.strip():
            raise PipelineError(f"{job.name}: empty assembly")
        warnings.extend(preservation_line_warnings(step, before, after))
        return warnings

    def skipped(self, job, force):
        if job.step in force or job.marker.exists():
            return False
        self.check_write_path(job.manifest)
        manifest = read_record(job.manifest)
        try:
            outputs = self.existing(job)
            if manifest.get("execution", {}).get("status") != "ok" or not all(outputs):
                return False
            if job.step == "writer":
                check_writer_trace(job, next(path for path in outputs if path.name == "trace.json"))
            if job.step in PRESERVATION_STEPS:
                self.preservation_warnings(job, outputs)
            if job.step == "gatefix":
                self.check_gatefix_reports(job)
            if job.step == "citefinal":
                self.final_citation_warnings(job, resume=True)
            if job.step == "citefinal-recheck":
                assessment = gate_assessment(outputs[0].read_text(encoding="utf-8"))
                if assessment["verdict"] != "PASS" or assessment["findings"]:
                    return False
            if job.step == "citecheck":
                check_initial_citations(job.outputs[0][0])
            return manifest.get("fingerprint") == self.fingerprint(job)["fingerprint"] and (
                job.step != "build-and-plan" or self.main_statement().is_file()
            )
        except (OSError, UnicodeError, PipelineError):
            return False

    def remove_staged_keys(self, folder):
        for name in ANSWER_KEY_FILES:
            path = folder / name
            self.check_write_path(path)
            path.unlink(missing_ok=True)

    def repair_gatefix_losses(self, job, previous, previous_text, assembly, fixed_text,
                              baseline, baseline_text, citations, evidence, blocked, readonly, usage):
        groups = triage_gatefix_losses(previous_text, fixed_text, citations, evidence)
        pending = groups["Repair"]
        decisions = {}
        warnings = []
        replacement = None
        if pending:
            try:
                replacement, decisions, warnings = self.try_gatefix_loss_repair(
                    job, previous, previous_text, assembly, fixed_text, baseline, baseline_text,
                    pending, citations, evidence, blocked, readonly, usage,
                )
            except RunPaused:
                raise
            except Exception as error:
                reason = " ".join(str(error).split())
                decisions = {i: f"still missing (repair rejected: {reason})" for i in pending}
                warnings.append(f"gatefix loss repair rejected: {reason}")
        counts = ", ".join(f"{len(entries)} {name.lower()}" for name, entries in groups.items())
        report = job.folder / GATEFIX_LOSSES_REPORT
        self.check_write_path(report)
        sections = []
        for name, entries in groups.items():
            sections.append(f"## {name} items\n\n" + "".join(
                f"- {i}. Old lines {item.first}-{item.last}: {item.sentence}\n"
                f"  - Reason: {item.reason or 'mathematical link with substantive token loss'}\n"
                + (f"  - Decision: {decisions[i]}\n" if i in decisions else "")
                for i, item in entries.items()
            ))
        report.write_text(f"# Gatefix unrequested losses\n\n{counts}.\n\n" + "\n".join(sections),
                          encoding="utf-8")
        warning = "".join(f" | WARNING: {message}" for message in warnings)
        status = f" | {report.name}: {counts}"
        # Publish only after the optional report is safely written.
        if replacement:
            candidate, candidate_log, text = replacement
            edit_log = job.folder / "gatefix-log.md"
            old_edits = edit_log.read_bytes()
            candidate_log.replace(edit_log)
            try:
                candidate.replace(assembly)
            except Exception:
                edit_log.write_bytes(old_edits)
                raise
            return text, warning, status
        return fixed_text, warning, status

    def try_gatefix_loss_repair(self, job, previous, previous_text, assembly, fixed_text,
                               baseline, baseline_text, pending, citations, evidence,
                               blocked, readonly, usage):
        folder = job.folder / "loss-repair"
        edit_log = job.folder / "gatefix-log.md"
        candidate, candidate_log = folder / assembly.name, folder / edit_log.name
        response = folder / LOSS_REPAIR_OUTPUT
        repair = replace(job, folder=folder, cwd=folder, retry=False, loss_repair=True,
                         outputs=((response,),))
        self.check_write_path(folder)
        folder.mkdir()
        for dest in [*(dest for _, dest in job.inputs), *self.inline_inputs(job)]:
            source, target = job.folder / dest, folder / dest
            self.check_blind_path(job.step, source)
            self.check_write_path(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        for source, target in ((assembly, candidate), (edit_log, candidate_log)):
            shutil.copyfile(source, target)
        candidates = "".join(
            f"- {i}. Old lines {item.first}-{item.last}: {item.sentence}\n"
            + (f"  - Best match: {item.match}\n" if item.match else "")
            + f"  - Missing tokens: {', '.join(item.dropped)}\n"
            for i, item in pending.items()
        )
        (folder / "loss-candidates.md").write_text(candidates, encoding="utf-8")
        prompt = gatefix_loss_repair_prompt(folder, assembly.name, self.config.archive,
                                            self.config.exclusion_text(), candidates)
        repair = replace(repair, prompt=prompt)
        repair.task.write_text(prompt, encoding="utf-8")
        snapshot = readonly_snapshot(repair)
        try:
            backend = job.engine.backend
            code = self.dispatch(repair, blocked, readonly)
        finally:
            if repair.log.is_file():
                log = repair.log.read_text(encoding="utf-8", errors="replace")
                tokens = token_usage(log, codex=job.engine.backend == "codex")
                if tokens != "unknown":
                    usage.update(tokens)
        if code:
            raise PipelineError(f"repair model exited {code}")
        if backend == "claude":
            claude_final(repair, log)
        if snapshot != readonly_snapshot(repair):
            raise PipelineError("repair changed staged inputs or wrote undeclared files")
        if not output_exists(response):
            raise PipelineError(f"repair did not produce {response.name}")
        recheck = (job.gate_round or 1) > 1
        old_sentences = draft_sentences(previous_text) if recheck else []
        edit_prefix = candidate_log.read_bytes().decode("utf-8") + "\n\n## Gatefix loss repairs\n\n"
        fixed_exceeds_optional_limit = bool(optional_material_finding(fixed_text))

        def validate(text, added_edits):
            if shrink := gatefix_length_diff(baseline, baseline_text, candidate, text,
                                            self.config.max_gatefix_proof_shrink, proof_only=recheck):
                raise PipelineError(shrink[0])
            if recheck:
                _, failure = gatefix_sentence_diff(previous, old_sentences, candidate,
                                                    text, citations, edit_prefix + "".join(added_edits))
                if failure:
                    raise PipelineError(failure[0])
            if list(run_file_gate_findings(candidate, text)):
                raise PipelineError("repair draft cites internal run files")
            if not fixed_exceeds_optional_limit and optional_material_finding(text):
                raise PipelineError("repair draft exceeds the optional-material limit")
            with TemporaryDirectory(prefix="validation-", dir=folder) as directory:
                draft = Path(directory) / candidate.name
                draft.write_bytes(text.encode("utf-8"))
                self.lint_job_outputs(repair, [draft])

        text, added_edits, decisions, warnings = apply_gatefix_loss_repairs(
            candidate.read_bytes().decode("utf-8"), parse_model_json(
                response.read_text(encoding="utf-8"),
                expected_fields={"item", "action", "finding", "reason", "text", "anchor", "mode"}),
            pending, citations, evidence, previous_text, validate=validate,
        )
        if not added_edits:
            return None, decisions, warnings
        candidate.write_bytes(text.encode("utf-8"))
        candidate_log.write_bytes((edit_prefix + "".join(added_edits)).encode("utf-8"))
        return (candidate, candidate_log, text), decisions, warnings

    def plan_with_interfaces(self):
        cfg = self.config
        extracted = cfg.tool / "out" / cfg.target
        for source in (extracted / "graph.sqlite", extracted / "explicit_edges.jsonl",
                       cfg.planner / "interface-statements.json"):
            self.check_blind_path("build-and-plan", source)
            if not source.is_file():
                raise PipelineError(f"build-and-plan ({cfg.root}): missing planner input {source}")
        # Publish only artifacts generated from this extraction. A failed plan
        # leaves the build job incomplete and cannot be staged downstream.
        with TemporaryDirectory(dir=cfg.planner) as scratch:
            settings = {
                "workspace": str(cfg.tool), "target_root": str(cfg.project), "output": scratch,
                "main_theorem": cfg.root, "interfaces": cfg.interfaces,
                "interface_statements": str(cfg.planner / "interface-statements.json"),
                "graph": str(extracted / "graph.sqlite"), "explicit_edges": str(extracted / "explicit_edges.jsonl"),
            }
            output = Path(scratch)
            result = subprocess.run(
                [sys.executable, "-B", HERE.parent / "plan/build_units_v4.py", "--pipeline-config"],
                input=json.dumps(settings), capture_output=True, text=True,
            )
            if result.returncode:
                raise PipelineError(f"build-and-plan: interface planner failed\n{result.stderr}")
            for name in ("units4.json", "plan4.md", "slices", "statements", "spine.json", "oplog.sqlite"):
                destination = cfg.planner / name
                self.check_write_path(destination)
                if destination.is_dir() and not destination.is_symlink():
                    shutil.rmtree(destination)
                (output / name).replace(destination)

    @staticmethod
    def resumes_gatefix(job, checkpoint, fingerprint):
        diff = job.folder / GATEFIX_DIFF
        return (checkpoint.get("round") == job.gate_round and checkpoint.get("attempt") == 2
                and checkpoint.get("fingerprint") == fingerprint
                and checkpoint.get("diff") == diff.name and diff.is_file())

    def dispatch(self, job, blocked, readonly):
        if job.engine.backend == "claude":
            return run_claude(job, blocked, readonly)
        if job.engine.backend == "codex":
            return run_codex(job)
        return run_template(job)

    def admit_batch(self, pending):
        """Portable runs check available backends and budgets before dispatch."""

    def run_job(self, job, skip, *, gate_state=None):
        start = datetime.now(timezone.utc).isoformat()
        started = monotonic()
        code = "error"
        result = "failed"
        log = ""
        usage = Counter()
        manifest = None
        warning = ""
        validation_warnings = []
        loss_count = ""
        assessment = {}
        backend = job.engine.backend
        provider = {"claude": "Claude", "codex": "Codex", "template": "Template"}[backend]
        try:
            if skip:
                if job.step in {"gate", "gatefix"}:
                    path = job.folder / "facts.md"
                    self.check_write_path(path)
                    path.write_text(dict(job.generated)["facts.md"], encoding="utf-8")
                if job.step == "citefinal":
                    warning = self.final_citation_warnings(job, annotate=True, resume=True)
                    warning += self.clean_citefinal(job, resume=True)
                code = "skipped"
                result = "skipped"
                return
            for managed in (job.folder, job.log, job.marker, job.manifest, *sum(job.outputs, ())):
                self.check_write_path(managed)
            job.folder.mkdir(parents=True, exist_ok=True)
            job.marker.touch()
            manifest = read_record(job.manifest)
            self.stage(job, manifest.get("inputs", {}))
            if job.step in {"paper", "paperfix"}:
                original = next(job.folder / dest for _, dest in job.inputs
                                if dest == "assembled.md" or ASSEMBLY.fullmatch(dest))
                initial = job.folder / "previous-paper-assembly.md" if job.step == "paperfix" else original
                shutil.copyfile(initial, job.folder / "paper-assembly.md")
            manifest = self.fingerprint(job, staged=True)
            job.manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            if job.step == "build-and-plan":
                manifest["axiom_log_after_ns"] = job.manifest.stat().st_mtime_ns
            cleanup = {path for group in job.outputs for path in group}
            if job.step in {"paper", "paperfix"}:
                cleanup.add(job.folder / "pdflatex.log")
            attempts = [job]
            if job.step == "gatefix":
                retry_job = replace(job, retry=True)
                first_diff = job.folder / GATEFIX_DIFF
                retry_diff = job.folder / GATEFIX_RETRY_DIFF
                checkpoint = (gate_state or {}).get("gatefix_retry", {})
                self.check_write_path(first_diff)
                if self.resumes_gatefix(job, checkpoint, manifest["fingerprint"]):
                    attempts = [retry_job]
                    usage.update(checkpoint.get("tokens", {}))
                    warning += f" | Resumed attempt 2 with {first_diff.name}"
                else:
                    attempts.append(retry_job)
                    cleanup.update((job.log, first_diff))
                cleanup.update((retry_job.task, retry_job.log, retry_diff))
            if job.step in VALIDATION_RETRY_STEPS:
                retry_job = replace(job, retry=True)
                attempts.append(retry_job)
                cleanup.update((retry_job.task, retry_job.log))
            for path in sorted(cleanup, key=lambda p: -len(p.parts)):
                self.check_write_path(path)
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
            print(f"Running {job.name}", flush=True)
            if job.step != "gatefix":
                job.log.unlink(missing_ok=True)
            check_edits = job.step in {"revise", "gatefix"}
            allow_moves = job.step == "gatefix"
            recheck_fix = allow_moves and (job.gate_round or 1) > 1
            if check_edits:
                previous = job.folder / job.inputs[-1][1]
                old_lines = previous.read_bytes().splitlines(keepends=not allow_moves)
            if allow_moves:
                baseline = job.gatefix_baseline if recheck_fix else previous
                baseline_text = baseline.read_text(encoding="utf-8")
                previous_text = previous.read_text(encoding="utf-8") if recheck_fix else baseline_text
                assembly = job.outputs[-1][0]
            if allow_moves:
                report_paths = [dest for _, dest in job.inputs]
                if recheck_fix:
                    old_sentences = draft_sentences(previous_text)
                    citations = gatefix_citations(job.folder, job.gate_round, job.gate_previous, paths=report_paths)
            blocked = [self.config.folder(step) for step in sorted(GRADING_STEPS - {job.step})]
            if job.step == "grade":
                blocked.extend(folder for folder, _ in self.config.job_folders("grade") if folder != job.folder)
            if job.step not in {"paper", "papercheck", "paperfix"}:
                blocked.append(self.config.folder("credits"))
            if self.config.keys is not None:
                blocked.append(self.config.keys)
            if self.config.standing_path:
                blocked.append(self.config.standing_path)
            readonly = [path for path in (self.config.archive, self.config.cache, self.config.keys,
                                          self.config.standing_path)
                        if path is not None]
            final = ""
            for attempt in attempts:
                if attempt.retry and job.step == "paperfix":
                    attempt.task.write_text(f"{job.prompt.rstrip()}\n\nThe previous output failed validation: {paperfix_error}\nCopy disclosure paragraphs as fixed text; correct only fields flagged by papercheck.\n", encoding="utf-8")
                elif attempt.retry and job.step in {"citecheck", "citefinal"}:
                    self.check_write_path(attempt.task)
                    attempt.task.write_text(f"{job.prompt.rstrip()}\n\nThe previous output failed validation: {citation_error}\nCorrect the outputs and check them again.\n", encoding="utf-8")
                elif attempt.retry:
                    self.check_write_path(attempt.task)
                    patch_note = ("For excessive sentence changes, restore sentences outside the smallest necessary "
                                  "patch and recheck its Lean evidence. " if recheck_fix else "")
                    attempt.task.write_text(
                        f"{job.prompt.rstrip()}\n\n"
                        f"The first attempt failed a gatefix guard. Read {first_diff.name} for the findings and diff. "
                        f"For excessive word loss, restore the explanations that were cut. {patch_note}"
                        "Use the staged assembly and reports to produce the complete revised assembly and edit log.\n",
                        encoding="utf-8",
                    )
                self.check_write_path(attempt.log)
                attempt.log.unlink(missing_ok=True)
                if backend == "template":
                    self.check_write_path(attempt.response)
                    attempt.response.unlink(missing_ok=True)
                snapshot = readonly_snapshot(attempt) if not attempt.write else None
                try:
                    code = self.dispatch(attempt, blocked, readonly)
                except (OSError, PipelineError) as error:
                    if not attempt.log.exists():
                        attempt.log.write_text(f"{error}\n", encoding="utf-8")
                    raise
                finally:
                    if snapshot is not None:
                        after = readonly_snapshot(attempt)
                        changed = sorted(path for path in snapshot.keys() | after.keys()
                                         if snapshot.get(path) != after.get(path))
                        if changed:
                            raise PipelineError(f"{job.name}: read-only job changed undeclared paths: "
                                                + ", ".join(map(str, changed)))
                    log = attempt.log.read_text(encoding="utf-8", errors="replace") if attempt.log.is_file() else ""
                    tokens = token_usage(log, codex=backend == "codex")
                    if tokens != "unknown":
                        usage.update(tokens)
                if backend == "claude" and code == 0:
                    # Check even file-writing jobs before their outputs can trigger a retry.
                    final = claude_final(attempt, log).rstrip("\n") + "\n"
                elif backend == "codex" and job.step in REVIEW_STEPS:
                    final = codex_final(log)
                elif backend == "template" and code == 0 and job.step in REVIEW_STEPS:
                    if not attempt.response.is_file() or not (final := attempt.response.read_text(encoding="utf-8")).strip():
                        raise PipelineError(f"{job.name}: template must write a final reply to {attempt.response}")
                    final = final.rstrip("\n") + "\n"
                if job.step == "paperfix" and not code:
                    try:
                        paper_front_matter(job)
                    except PipelineError as error:
                        if attempt.retry:
                            raise
                        paperfix_error = str(error)
                        print(f"{job.name}: {paperfix_error}; retrying", flush=True)
                        continue
                    break
                if job.step in {"citecheck", "citefinal"} and not code:
                    try:
                        missing = [str(group[0]) for group, found in zip(job.outputs, self.existing(job)) if found is None]
                        if missing:
                            raise PipelineError("missing expected outputs: " + ", ".join(missing))
                        if job.step == "citecheck":
                            check_initial_citations(job.outputs[0][0])
                        else:
                            warning = self.final_citation_warnings(job, log, annotate=True)
                    except (PipelineError, UnicodeError) as error:
                        if attempt.retry:
                            raise PipelineError(str(error)) from error
                        citation_error = str(error)
                        print(f"{job.name}: {citation_error}; retrying", flush=True)
                        for path in sum(job.outputs, ()):
                            self.check_write_path(path)
                            path.unlink(missing_ok=True)
                        continue
                    break
                if code or not allow_moves or not assembly.is_file():
                    break
                new_text = assembly.read_text(encoding="utf-8")
                shrink = gatefix_length_diff(baseline, baseline_text, assembly, new_text,
                                             self.config.max_gatefix_proof_shrink, proof_only=recheck_fix)
                failures = [shrink] if shrink else []
                if recheck_fix:
                    edit_log = job.folder / "gatefix-log.md"
                    edits = edit_log.read_text(encoding="utf-8") if edit_log.is_file() else ""
                    scope_warning, sentence_failure = gatefix_sentence_diff(
                        previous, old_sentences, assembly, new_text, citations, edits
                    )
                    if scope_warning:
                        warning += f" | WARNING: {scope_warning}"
                    if sentence_failure:
                        failures.append(sentence_failure)
                if not failures:
                    break
                summary = " | ".join(message for message, _ in failures)
                report = retry_diff if attempt.retry else first_diff
                self.check_write_path(report)
                details = "\n".join(f"{message}\n\n{diff}" for message, diff in failures)
                if recheck_fix and scope_warning:
                    details += f"\nWARNING: {scope_warning}\n"
                report.write_text(details, encoding="utf-8")
                if attempt.retry:
                    raise PipelineError(f"{job.name}: {summary} after retry; see {report}")
                if gate_state is not None:
                    gate_state["gatefix_retry"] = {
                        "round": job.gate_round, "attempt": 2, "diff": report.name,
                        "fingerprint": manifest["fingerprint"], "tokens": dict(usage),
                    }
                    self.save_gate_status(gate_state)
                warning += f" | WARNING: {summary}; retried with {report.name}"
                print(f"{job.name}: {summary}; retrying with {report.name}", flush=True)
                for path in sum(job.outputs, ()):
                    self.check_write_path(path)
                    path.unlink(missing_ok=True)
            if code == 0 or backend == "codex":
                if job.step == "review":
                    if code == 0:
                        self.save_review(job, final)
                elif job.step in REPORT_STEPS:
                    if job.step == "gate" and code == 0:
                        draft = job.folder / job.inputs[-1][1]
                        draft_text = draft.read_text(encoding="utf-8")
                        additions = list(run_file_gate_findings(draft, draft_text))
                        if finding := optional_material_finding(draft_text):
                            verdict = gate_verdict(final)
                            additions.append("Finding OptionalMaterial: BLOCKING\n"
                                             f"Runner word count (referee verdict {verdict}). {finding}")
                            warning += f" | BLOCKING: {finding}"
                        if additions:
                            final = "FAIL\n\n" + "\n\n".join(additions) + "\n\n" + final.lstrip().partition("\n")[2].lstrip("\n")
                    (job.folder / "report.md").write_text(final, encoding="utf-8")
            if code:
                raise PipelineError(f"{job.name}: {provider} exited {code}; see {attempt.log}")
            if job.step == "build-and-plan" and self.config.interfaces:
                self.plan_with_interfaces()
            if job.step in {"paper", "paperfix"}:
                paths = [job.folder / name for name in ("paper.tex", "POSTING.md")]
                for name in PAPER_OUTPUTS:
                    self.check_write_path(job.folder / name)
                if self.fingerprint(job, staged=True)["fingerprint"] != manifest["fingerprint"]:
                    raise PipelineError(f"{job.name}: a staged input changed during front-matter editing")
                assembly = job.folder / next(dest for _, dest in job.inputs
                                             if dest == "assembled.md" or ASSEMBLY.fullmatch(dest))
                facts, notice, preamble = ((job.folder / name).read_text(encoding="utf-8")
                                           for name in ("facts.md", "notice.tex", "paper-preamble.tex"))
                edited = (job.folder / "paper-assembly.md").read_text(encoding="utf-8")
                check_paper_assembly(assembly.read_text(encoding="utf-8"), edited)
                if citations := list(run_file_gate_findings(assembly, edited)):
                    raise PipelineError(f"{job.name}: {citations[0]}")
                render_release_paper(job, edited, facts, notice, preamble)
                warning += self.lint_job_outputs(job, paths)
                compile_paper(job)
                self.package_paper(job.folder)
            if allow_moves and output_exists(assembly) and output_exists(job.folder / "gatefix-log.md"):
                warning += self.lint_job_outputs(job, [assembly])
                try:
                    report = job.folder / GATEFIX_LOSSES_REPORT
                    self.check_write_path(report)
                    report.unlink(missing_ok=True)
                    repair_folder = job.folder / "loss-repair"
                    self.check_write_path(repair_folder)
                    if repair_folder.is_dir() and not repair_folder.is_symlink():
                        shutil.rmtree(repair_folder)
                    else:
                        repair_folder.unlink(missing_ok=True)
                    loss_evidence = defaultdict(list)
                    loss_citations = gatefix_citations(
                        job.folder, job.gate_round or 1, job.gate_previous, paths=report_paths,
                        include_quotes=True, evidence=loss_evidence,
                    )
                    new_text, repair_warning, loss_count = self.repair_gatefix_losses(
                        job, previous, previous_text, assembly, new_text, baseline, baseline_text,
                        loss_citations, loss_evidence, blocked, readonly, usage,
                    )
                    warning += repair_warning
                except RunPaused:
                    raise
                except Exception as error:
                    # Loss detection, reporting and repair are optional once gatefix is accepted.
                    warning += f" | WARNING: gatefix loss repair rejected: {' '.join(str(error).split())}"
                ledger = (job.folder / "citation-check.md").read_text(encoding="utf-8")
                removed = removed_idea_sentences(previous_text, new_text, ledger)
                report = job.folder / GATEFIX_IDEAS_REPORT
                if removed:
                    entries = "".join(f"- Old lines {first}-{last}: {sentence}\n"
                                      for sentence, first, last in removed)
                    report.write_text(
                        f"WARNING: Check whether any removed sentence from {previous.name} "
                        f"was the only statement of an idea.\n\n{entries}", encoding="utf-8",
                    )
                    warning += f" | WARNING: {len(removed)} removed sentences to review in {report.name}"
                else:
                    report.write_text("No removed sentences matched the advisory check.\n", encoding="utf-8")
            missing = [" or ".join(str(p) for p in group)
                       for group, found in zip(job.outputs, self.existing(job)) if found is None]
            if missing:
                raise PipelineError(f"{job.name}: missing expected outputs: " + ", ".join(missing))
            if job.step == "citefinal":
                warning += self.clean_citefinal(job)
            if job.step == "writer":
                trace = next(path for path in self.existing(job) if path.name == "trace.json")
                validation_warnings = check_writer_trace(job, trace)
            if job.step in PRESERVATION_STEPS:
                validation_warnings = self.preservation_warnings(job, self.existing(job))
            warning += "".join(f" | WARNING: {item}" for item in validation_warnings)
            if job.step == "revise":
                warning += self.lint_job_outputs(job, [job.outputs[-1][0]])
            if job.step in {"gate", "citefinal-recheck", "papercheck"}:
                try:
                    assessment = gate_assessment(final, round_number=job.gate_round, model=job.grader or job.model,
                                                 previous=job.gate_previous)
                    for item in assessment.get("warnings", ()):
                        warning += f" | WARNING: unlabelled MATH-ERROR mention at {item}"
                except PipelineError as error:
                    raise PipelineError(f"{job.name}: {error}; see {job.log}") from error
                if job.step == "papercheck" and not gate_accepts({job.model: assessment}):
                    findings = ", ".join(assessment["blocking_ids"])
                    detail = f" ({findings})" if findings else ""
                    raise PaperComparisonFailed(f"{job.name}: comparison failed{detail}; see {job.folder / 'report.md'}")
            if check_edits:
                assembly = job.outputs[-1][0]
                edit_log = job.folder / f"{job.step}-log.md"
                new_lines = assembly.read_bytes().splitlines(keepends=not allow_moves)
                lines = unlogged_edits(old_lines, new_lines, edit_log.read_text(encoding="utf-8"),
                                       allow_moves=allow_moves)
                if lines:
                    locations = ", ".join(map(str, lines))
                    warning += f" | WARNING: unlogged changes to {previous.name} lines {locations}"
            if job.step == "build-and-plan":
                self.main_statement(required=True)
            result = "ok"
        except subprocess.TimeoutExpired as error:
            code = "timeout"
            executable = error.cmd[0] if isinstance(error.cmd, list) else error.cmd
            raise PipelineError(f"{job.name}: {executable} timed out; see {job.folder}") from error
        finally:
            if job.step in GRADING_STEPS:
                self.remove_staged_keys(job.folder)
            end = datetime.now(timezone.utc).isoformat()
            execution = {"step": job.name, "start": start, "end": end,
                         "duration_seconds": round(monotonic() - started, 6),
                         "model": job.model, "effort": job.effort, "exit": code,
                         "backend": backend, "family": job.engine.family,
                         "status": result, "tokens": dict(usage) or "unknown",
                         "contract_cards": job.contract_cards} | assessment
            if validation_warnings:
                execution["warnings"] = validation_warnings
            if manifest is not None:
                manifest["execution"] = execution
                job.manifest.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            if result == "ok":
                job.marker.unlink()
            found = self.existing(job)
            outputs = ", ".join(str(p) for p in found if p is not None) or "none"
            print(f"{job.name}: {result} (exit {code}){warning}{loss_count}", flush=True)
            return_log = self.config.work / f"{self.config.target}-pipeline-log.md"
            # A single append per job keeps records from the parallel workers together.
            with return_log.open("a", encoding="utf-8") as stream:
                stream.write(f"- {job.name} | start {start} | end {end} | exit {code} | "
                             f"{result} | outputs {outputs}{warning}{loss_count}\n")

    @staticmethod
    def save_review(job, final):
        try:
            review = parse_model_json(final, repair_latex=True, expected_fields={
                "findings", "heart", "markdown", "id", "type", "line", "quote", "claim", "evidence",
                "severity", "idea", "conveyed", "where"})
        except ValueError as error:
            raise PipelineError(f"{job.name}: invalid review JSON; see {job.log}") from error
        if not isinstance(review, dict) or not all(
            isinstance(review.get(key), list) for key in ("findings", "heart")
        ) or not isinstance(review.get("markdown"), str) or not review["markdown"].strip():
            raise PipelineError(f"{job.name}: review requires findings, heart, and markdown; see {job.log}")
        report = {key: review[key] for key in ("findings", "heart")}
        (job.folder / "r0.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                                            encoding="utf-8")
        (job.folder / "r0.md").write_text(review["markdown"].rstrip() + "\n", encoding="utf-8")

    def dry_job(self, job, force):
        dry_folder = HERE / "dry-run" / self.config.target / job.folder.relative_to(self.config.work)
        dry_folder.mkdir(parents=True, exist_ok=True)
        (dry_folder / "TASK.md").write_text(job.prompt, encoding="utf-8")
        if job.step == "paperfix":
            state = "conditional on repairable papercheck findings"
        elif job.step == "citefinal-recheck":
            state = "conditional on final citation edits"
            self.planned_versions[job.step] = None
        elif job.step == "build-and-plan" and job.step not in force:
            state = "check planner outputs at runtime"
        else:
            state = "skip" if self.skipped(job, force) else "run"
        print(f"{job.name} [{state}]\n  folder {job.folder}\n  cwd {job.cwd}\n"
              f"  backend {job.engine.backend} model {job.model} effort {job.effort} write={str(job.write).lower()}\n"
              f"  brief {dry_folder / 'TASK.md'}")
        for source, dest in job.inputs:
            print(f"  {source} -> {dest}")
        print("  expected " + ", ".join(" or ".join(str(path) for path in group)
                                        for group in job.outputs))
        if job.literature_lines is not None:
            print(f"  {job.literature_lines} -> exposition-literature-lines.txt (matching lines)")
        if job.step == "build-and-plan":
            print(f"  read-only archive {self.config.archive}")
            if self.config.cache:
                print(f"  read-only build cache {self.config.cache}")
        if job.step in ROUTE_READERS | {"supply", "review", "grade-keys"}:
            print(f"  read-only Lean sources {self.config.archive}")
        for dest, _ in job.generated:
            print(f"  generated {dest}")
        if job.step in REVISIONS:
            self.planned_versions[job.step] = job.outputs[-1][0]
        return state == "run" or job.step == "citefinal-recheck"

    def run_jobs(self, jobs, force, *, gate_state=None):
        schedule = [(job, self.skipped(job, force)) for job in jobs]
        self.admit_batch([job for job, skip in schedule if not skip])
        pending = {job.step for job, skip in schedule if not skip}
        stale = self.stale_steps(pending) - pending
        round_number = jobs[0].gate_round
        if pending and round_number is not None:
            self.mark_stale(stale - GATE_STEPS)
            for step in sorted(GATE_STEPS):
                for name, folder in self.stage_folders(step):
                    match = GATE_ROUND.fullmatch(name)
                    if match and (int(match[2]) > round_number or
                                  (int(match[2]) == round_number and step in stale)):
                        self.mark_stage_stale(step, folder)
        else:
            self.mark_stale(stale)
        if len(schedule) == 1:
            self.run_job(*schedule[0], gate_state=gate_state)
        else:
            with ThreadPoolExecutor(max_workers=len(schedule)) as pool:
                futures = [pool.submit(self.run_job, job, skip) for job, skip in schedule]
                for future in futures:
                    future.result()

    def log_gate(self, message):
        cfg = self.config
        print(message, flush=True)
        with (cfg.work / f"{cfg.target}-pipeline-log.md").open("a", encoding="utf-8") as stream:
            stream.write(f"- {message}\n")

    def mark_posting_blocked(self):
        posting = self.config.folder("paper") / "POSTING.md"
        self.check_write_path(posting)
        if posting.is_file():
            content = posting.read_bytes()
            banner = (POSTING_BLOCK + "\n\n").encode()
            if not content.startswith(banner):
                posting.write_bytes(banner + content)

    def run_papercheck(self, job, force, *, after_fix=False):
        paper = self.config.folder("paper")
        block = paper / RELEASE_BLOCKED
        posting = paper / "POSTING.md"
        for path in (block, posting):
            self.check_write_path(path)
        try:
            assembly = job.inputs[-1][0]
            self.check_blind_path(job.step, assembly)
            edited = (paper / "paper-assembly.md").read_text(encoding="utf-8")
            check_paper_assembly(assembly.read_text(encoding="utf-8"), edited)
            verify_release_body(paper / "paper.tex", edited)
            for name in PAPER_UPLOADS:
                path = paper / "package" / name
                self.check_blind_path(job.step, path)
                if not output_exists(path):
                    raise PipelineError(f"{job.name}: missing package/{name}; rerun paper")
            if after_fix:
                self.admit_batch([job])
                self.run_job(job, skip=False)
            else:
                self.run_jobs([job], {*force, "papercheck"} if block.exists() else force)
        except (PipelineError, OSError, ValueError) as error:
            report = job.folder / "report.md"
            self.check_blind_path(job.step, report)
            findings = report.read_text(encoding="utf-8") if report.is_file() else ""
            block.write_text(f"# Release blocked\n\n{error}\n\n{findings}", encoding="utf-8")
            self.mark_posting_blocked()
            raise
        if block.exists():
            posting.write_bytes(posting_body(posting))
            block.unlink()

    def run_paperfix(self, check, failure, force):
        report = check.folder / "report.md"
        if not repairable_paper_findings(report.read_text(encoding="utf-8"),
                                         (check.folder / "paper.tex").read_text(encoding="utf-8"),
                                         (check.folder / "POSTING.md").read_text(encoding="utf-8")):
            raise failure
        job, = self.jobs("paperfix")
        paper = self.config.folder("paper")
        for name in (*PAPER_OUTPUTS, "paper-assembly.md", "pdflatex.log", ".incomplete"):
            self.check_write_path(paper / name)
        self.run_jobs([job], force | {"paperfix"})
        # Keep the original blocked artifacts if rendering or compiling the fix failed.
        # If publishing the new files is interrupted, require paper to regenerate them.
        marker = paper / ".incomplete"
        marker.touch()
        for name in (*PAPER_FIELDS, *PAPER_UPLOADS, "paper-assembly.md", "pdflatex.log"):
            shutil.copyfile(job.folder / name, paper / name)
        self.package_paper(paper)
        self.mark_posting_blocked()
        marker.unlink()
        self.run_papercheck(self.jobs("papercheck")[0], force, after_fix=True)


    def check_release_gate(self, continue_on_gate_fail, *, paper=False):
        gate = self.gate_status()
        status = gate.get("status")
        if status == "math-error":
            raise PipelineError("Gate MATH-ERROR; correct the mathematics and rerun the gate")
        if status == "running" or (
            gate.get("fix_round") is not None and self.fixed_assembly(gate) is None
        ):
            raise PipelineError("Release gate is incomplete or stale; resume the gate loop")
        panel = {}
        for panel in self.gate_panels(gate.get("round", 1) if gate else None):
            if any("MATH-ERROR" in result["findings"] for result in panel.values()):
                raise PipelineError("Gate MATH-ERROR; correct the mathematics and rerun the gate")
        if paper and not gate_accepts(panel) and not continue_on_gate_fail:
            raise PipelineError(f"paper: {gate_disclosure(panel)} Use --continue-on-gate-fail to proceed")
        if status == "needs-fixes" and not (continue_on_gate_fail and (paper or gate["verdict"] == "FAIL")):
            raise PipelineError("Gate has unresolved findings; run gate and gatefix")
        if not continue_on_gate_fail and (status == "overridden" or (not gate and any(
            result["verdict"] == "FAIL" for result in panel.values()
        ))):
            raise PipelineError("Gate verdict FAIL; use --continue-on-gate-fail to proceed")

    def run_gate_loop(self, steps, force, *, dry, continue_on_gate_fail):
        max_fixes = self.config.max_gate_rounds if "gatefix" in steps else 0
        draft = self.assembly("gate")
        first_fixed_draft = None
        previous_draft = None
        prior_panel = None
        previous = {} if dry else self.gate_status()
        state = {"status": "running"}
        if dry:
            self.planned_versions["gatefix"] = None
            print(f"Gate plan shows up to {max_fixes} conditional fix round(s).")
        else:
            if previous:
                state["previous"] = previous.get("previous", previous)
            if previous.get("status") == "running" and "gatefix" not in force:
                if checkpoint := previous.get("gatefix_retry"):
                    state["gatefix_retry"] = checkpoint
            running = previous | state
            if "gatefix_retry" not in state:
                running.pop("gatefix_retry", None)
            self.save_gate_status(running)
        for round_number in range(1, max_fixes + 2):
            panel_jobs = self.jobs("gate", dry, gate_round=round_number, assembly=draft,
                                   previous_draft=previous_draft, prior_panel=prior_panel)
            cached_first_gate = round_number == 1 and "gate" not in steps
            if dry:
                if not cached_first_gate:
                    for job in panel_jobs:
                        self.dry_job(job, force)
            else:
                if cached_first_gate:
                    panel = self.gate_assessments(round_number)
                    if not all(self.skipped(job, ()) for job in panel_jobs):
                        raise PipelineError("gatefix: round 1 gate is stale or incomplete; select gate to rerun it")
                self.run_jobs(panel_jobs, () if cached_first_gate else force)
                if not cached_first_gate:
                    panel = self.gate_assessments(round_number)
                verdict = max((result["verdict"] for result in panel.values()), key=GATE_VERDICTS.index)
                state.update(round=round_number, verdict=verdict, panel=panel)
                details = []
                for model, result in panel.items():
                    findings = result.get("blocking_reason") or ", ".join(result["findings"])
                    details.append(f"{model}: {result['verdict']}" + (f" [{findings}]" if findings else ""))
                self.log_gate(f"gate-r{round_number}: Gate verdict: {verdict} ({', '.join(details)})")
                for model, result in panel.items():
                    for warning in result.get("resolution_warnings", ()):
                        self.log_gate(f"gate-r{round_number}/{model}: WARNING: {warning}")
                    for item in result.get("deferred", ()):
                        self.log_gate(f"gate-r{round_number}/{model}: deferred {item['id']}: {item['line']}")
                    if "resolutions" in result:
                        rows = [f"gate-r{round_number}/{model} resolutions", "",
                                "  | Previous finding | Resolution | Evidence |",
                                "  | --- | --- | --- |"]
                        rows.extend(f"  | {reference} | {row['status']} | {row['evidence']} |"
                                    for reference, row in result["resolutions"].items())
                        self.log_gate("\n".join(rows))
                errors = [model for model, result in panel.items() if "MATH-ERROR" in result["findings"]]
                if errors:
                    state["status"] = "math-error"
                    state.pop("previous", None)
                    state.pop("gatefix_retry", None)
                    self.save_gate_status(state)
                    self.log_gate(f"Gate loop status: math-error after gate-r{round_number} ({draft.name})")
                    raise PipelineError(f"gate-r{round_number}: MATH-ERROR reported by {', '.join(errors)}; "
                                        "correct the mathematics and rerun the gate")
                has_math_fix = any("MATH-FIX" in result["findings"] for result in panel.values())
                draft_text = draft.read_text(encoding="utf-8")
                optional_finding = optional_material_finding(draft_text)
                if optional_finding:
                    self.log_gate(f"gate-r{round_number}: BLOCKING: {optional_finding}")
                internal_citations = run_file_citations(draft_text)
                if internal_citations:
                    lines = ", ".join(map(str, internal_citations))
                    self.log_gate(f"gate-r{round_number}: BLOCKING: internal file citations in {draft.name} at lines {lines}")
                override = (continue_on_gate_fail and verdict == "FAIL"
                            and not has_math_fix and not optional_finding and not internal_citations)
                if gate_accepts(panel) and not (cached_first_gate and max_fixes):
                    state["status"] = "passed"
                    break
                if round_number > max_fixes:
                    if "gatefix" in steps or self.config.max_gate_rounds == 0:
                        state["status"] = "max-rounds"
                    else:
                        state["status"] = "overridden" if override else "needs-fixes"
                    break
                self.save_gate_status(state)
            if round_number > max_fixes:
                break
            fix, = self.jobs("gatefix", dry, gate_round=round_number, assembly=draft, prior_panel=prior_panel)
            fix = replace(fix, gatefix_baseline=first_fixed_draft)
            if dry:
                self.dry_job(fix, force)
            else:
                if round_number == 1:
                    self.check_blind_path("gatefix", draft)
                    document, _ = gatefix_word_extent(draft.read_text(encoding="utf-8"), proof_only=False)
                    state["baseline_document_words"] = len(PROOF_WORD.findall(document))
                    self.save_gate_status(state)
                self.run_jobs([fix], force, gate_state=state)
                if state.get("gatefix_retry", {}).get("round") == round_number:
                    state.pop("gatefix_retry")
            previous_draft, draft = draft, fix.outputs[-1][0]
            if round_number == 1:
                first_fixed_draft = draft
            if not dry:
                if round_number == 1:
                    proof, _ = gatefix_word_extent(draft.read_text(encoding="utf-8"), proof_only=True)
                    state["baseline_proof_words"] = len(PROOF_WORD.findall(proof))
                prior_panel = panel
                state.update(fix_round=round_number, assembly=draft.name)
                if override:
                    state["status"] = "overridden"
                    break
                self.save_gate_status(state)
        if dry:
            return
        prior_fix = previous if "fix_round" in previous else previous.get("previous", previous)
        if any(prior_fix.get(key) != state.get(key) for key in ("fix_round", "assembly")):
            self.mark_stale(self.stale_steps({"gatefix"}) - GATE_STEPS)
        state.pop("previous", None)
        state.pop("gatefix_retry", None)
        self.save_gate_status(state)
        self.log_gate(f"Gate loop status: {state['status']} after gate-r{state['round']} ({draft.name})")
        self.check_release_gate(continue_on_gate_fail)

    def run_citefinal_recheck(self, force, *, required):
        final_folder = self.config.folder("citefinal")
        self.check_blind_path("citefinal-recheck", final_folder)
        revisions = versions(final_folder) if not (final_folder / ".incomplete").exists() else []
        if not revisions:
            if required:
                raise PipelineError("citefinal-recheck: run citefinal first")
            return
        final = max(revisions, key=version)
        before = self.assembly("citefinal")
        for source in (before, final):
            self.check_blind_path("citefinal-recheck", source)
        recorded = read_record(final_folder / "step-manifest.json").get("inputs", {})
        if recorded and recorded.get(f"previous/{before.name}") != input_hash(before, "citefinal-recheck"):
            raise PipelineError("citefinal-recheck: gated assembly changed; rerun citefinal")
        unchecked = final.with_name(BEFORE_CLEANUP + final.name)
        self.check_blind_path("citefinal-recheck", unchecked)
        changes = CitationChanges(before, final, unchecked=unchecked if unchecked.is_file() else None)
        diff = changes.sentence_diff()
        folder = self.config.folder("citefinal-recheck")
        manifest = folder / "step-manifest.json"
        marker = folder / ".incomplete"
        assembly = folder / final.name
        reverts = folder / CITEFINAL_REVERTS
        for path in (manifest, marker, assembly, reverts):
            self.check_write_path(path)
        folder.mkdir(parents=True, exist_ok=True)
        marker.touch()
        rejected = []
        record = {"contract_cards": self.config.contract_cards}
        if diff:
            jobs = self.jobs("citefinal-recheck", citation_diff=diff)
            try:
                self.run_jobs(jobs, force)
            except RunPaused:
                raise
            except (PipelineError, OSError, UnicodeError) as error:
                self.log_gate(f"citefinal-recheck: {error}; falling back to the gated body")
            for job in jobs:
                report_path = job.outputs[0][0]
                self.check_blind_path(job.step, report_path)
                execution = read_record(job.manifest).get("execution", {})
                report = ""
                try:
                    if not job.marker.exists() and execution.get("status") == "ok":
                        report = report_path.read_text(encoding="utf-8")
                    verdict = gate_assessment(report)
                except (PipelineError, OSError, UnicodeError):
                    rejected.append((job.grader, "No valid report. See the referee's step folder."))
                    continue
                if verdict["verdict"] != "PASS" or verdict["findings"]:
                    rejected.append((job.grader, report))
        else:
            now = datetime.now(timezone.utc).isoformat()
            record["execution"] = {"start": now, "end": now, "duration_seconds": 0, "model": "—",
                                   "effort": "—", "exit": "skipped", "status": "skipped",
                                   "reason": "citefinal left the assembly unchanged",
                                   "contract_cards": self.config.contract_cards}
            self.log_gate("citefinal-recheck: skipped (citefinal left the assembly unchanged)")

        result, log = citation_recheck_result(changes, rejected)
        cleaned, edits = clean_exposition(result)
        if cleaned != result and cleaned.encode("utf-8") != final.read_bytes():
            self.write_residue_log(folder, edits)
        else:
            cleanup_log = folder / RESIDUE_LOG
            self.check_write_path(cleanup_log)
            cleanup_log.unlink(missing_ok=True)
        result = cleaned
        if not result.strip():
            raise PipelineError("citefinal-recheck: could not produce a nonempty assembly")
        for path, content in ((assembly, result), (reverts, log)):
            data = content.encode("utf-8")
            if not path.is_file() or path.read_bytes() != data:
                path.write_bytes(data)
        record["outputs"] = {path.name: input_hash(path, "citefinal-recheck") for path in (assembly, reverts)}
        manifest.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        marker.unlink()
        if rejected:
            self.log_gate(f"citefinal-recheck: restored gated paragraphs; see {reverts}")

    def credit_section(self, model_names):
        return render_credits(self.config.provenance, model_names, self.config.standing)

    def run_credits(self, source):
        cfg = self.config
        folder = cfg.folder("credits")
        output = folder / "assembled.md"
        manifest = folder / "step-manifest.json"
        marker = folder / ".incomplete"
        for path in (folder, output, manifest, marker):
            self.check_write_path(path)
        self.check_blind_path("credits", source)
        original = source.read_bytes()
        draft = original.decode("utf-8")
        model_names = (engine.model for engine in cfg.models.models.values())
        content = self.credit_section(model_names).encode("utf-8") + original
        if cfg.provenance is None and cfg.standing is None:
            self.log_gate("credits: WARNING: [provenance] is missing; using the minimal notice")
        elif cfg.provenance and cfg.provenance.get("method_example") and not cfg.provenance.get("human_accounts"):
            self.log_gate("credits: WARNING: provenance.method_example requires at least one human_accounts entry")
        for message in exposition_warnings(draft):
            self.log_gate(f"credits: WARNING: {message}")
        source_hash = hashlib.sha256(original).hexdigest()
        if (not marker.exists() and output.is_file() and output.read_bytes() == content
                and read_record(manifest).get("source") == source_hash):
            return
        started = datetime.now(timezone.utc).isoformat()
        start = monotonic()
        folder.mkdir(parents=True, exist_ok=True)
        marker.touch()
        output.write_bytes(content)
        record = {
            "source": source_hash,
            "execution": {"start": started, "end": datetime.now(timezone.utc).isoformat(),
                          "duration_seconds": round(monotonic() - start, 6), "model": "—",
                          "backend": "deterministic", "effort": "—", "exit": 0, "status": "ok",
                          "contract_cards": cfg.contract_cards},
        }
        manifest.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        marker.unlink()
        self.log_gate(f"credits: wrote {output}")

    def scheduled_steps(self, steps, *, preview):
        cfg = self.config
        if "paperfix" in steps and "papercheck" not in steps:
            steps = [*steps, "papercheck"]
        has_final = "citefinal" in steps or (
            not (cfg.folder("citefinal") / ".incomplete").exists()
            and bool(versions(cfg.folder("citefinal")))
        )
        if "paper" in steps and has_final and "credits" not in steps:
            steps = [*steps, "credits"]
        if (preview and CITEFINAL_CONSUMERS.intersection(steps) and "citefinal-recheck" not in steps
                and ("citefinal" in steps or versions(cfg.folder("citefinal")))):
            steps = [*steps, "citefinal-recheck"]
        return steps

    def gate_loop_entry(self, steps):
        if "gate" in steps:
            return ("gate",)
        if "gatefix" in steps and (self.gate_status_path().exists() or self.config.folder("gate-r1").is_dir()):
            return ("gatefix",)
        return None

    def run_batches(self, steps, force, *, dry=False, force_route=False, continue_on_gate_fail=False,
                    allow_unconfirmed_citations=False):
        cfg = self.config
        steps = self.scheduled_steps(steps, preview=dry)
        failed_check = None
        loop_entry = self.gate_loop_entry(steps)
        route_ready = False
        for batch in BATCHES:
            if not dry and not route_ready and ROUTE_READERS.intersection(batch).intersection(steps):
                self.prepare_route(force=force_route)
                route_ready = True
            if batch == loop_entry:
                self.run_gate_loop(steps, force, dry=dry, continue_on_gate_fail=continue_on_gate_fail)
            if loop_entry and GATE_STEPS.intersection(batch):
                continue
            if not dry and batch[0] in {"gatefix", "citefinal", "grade", "paper"} and batch[0] in steps:
                self.check_release_gate(continue_on_gate_fail, paper=batch == ("paper",))
            if not dry and batch == ("citefinal-recheck",):
                if "citefinal-recheck" in steps or CITEFINAL_CONSUMERS.intersection(steps):
                    self.run_citefinal_recheck(force, required=bool({"credits", "citefinal-recheck"}.intersection(steps)))
                continue
            if batch == ("credits",):
                if "credits" in steps:
                    source = self.assembly("credits")
                    if dry:
                        print(f"credits [deterministic]\n  {source} -> {cfg.folder('credits') / 'assembled.md'}")
                        self.planned_versions["credits"] = None
                    else:
                        self.run_credits(source)
                continue
            block = cfg.folder("paper") / RELEASE_BLOCKED
            if (not dry and batch[0] in {"grade", "grade-keys", "paper"} and batch[0] in steps
                    and "papercheck" not in steps and block.exists()):
                raise PipelineError(f"Release blocked; see {block}. Run papercheck to clear the block")
            if not dry and batch == ("paper",) and "paper" in steps and not allow_unconfirmed_citations:
                if remaining := self.remaining_unconfirmed():
                    self.save_paper_facts()
                    raise PipelineError(f"paper: {remaining} unconfirmed citation(s); "
                                        "use --allow-unconfirmed-citations to proceed")
            if not dry and batch == ("papercheck",) and "papercheck" in steps:
                paper = cfg.folder("paper")
                if not (paper / "paper.tex").is_file():
                    raise PipelineError("papercheck: run paper first")
                if (paper / ".incomplete").exists():
                    raise PipelineError("papercheck: paper is incomplete or stale; rerun paper")
            if not dry and batch == ("paperfix",):
                if failed_check is not None:
                    self.run_paperfix(*failed_check, force)
                continue
            jobs = [job for step in batch if step in steps and (step != "gatefix" or cfg.max_gate_rounds)
                    for job in self.jobs(step, planning=dry)]
            if dry:
                for job in jobs:
                    if self.dry_job(job, force):
                        force.update(self.stale_steps({job.step}) - {job.step})
            elif jobs:
                if batch == ("paper",):
                    self.check_paper_inputs(jobs[0])
                    try:
                        self.run_jobs(jobs, force)
                    finally:
                        if block.exists():
                            self.mark_posting_blocked()
                elif batch == ("papercheck",):
                    check = jobs[0]
                    try:
                        self.run_papercheck(check, force)
                    except PaperComparisonFailed as failure:
                        if "paperfix" not in steps:
                            raise
                        failed_check = check, failure
                else:
                    self.run_jobs(jobs, force)
                if batch == ("citefinal",) and self.remaining_unconfirmed():
                    self.save_paper_facts()

    @staticmethod
    def stale_steps(force):
        stale = set(force)
        for step in ORDER:
            sources = {origin for origin, *_ in STEPS[step].inputs}
            if "planner" in sources or step in {"related", "lit"}:
                sources.add("build-and-plan")
            if step == "lit" or step in REVISIONS or step in ASSEMBLY_READERS:
                sources.add("writer")
                if step not in {"lit", "v7"}:
                    sources.update(revision for revision in REVISIONS
                                   if ORDER.index(revision) < ORDER.index(step))
            if step == "citefinal-recheck":
                sources.add("citefinal")
            if step in CITEFINAL_CONSUMERS:
                sources.add("citefinal-recheck")
            if step == "grade":
                sources.add("scope")
            if step == "revise":
                sources.add("review")
            if step == "gatefix":
                sources.update(("gate", "audit2"))
            if step == "paper":
                sources.update(ORDER[:ORDER.index("paper")])
            if stale & sources:
                stale.add(step)
        return stale

    def mark_stale(self, steps):
        for step in steps:
            for name, folder in self.stage_folders(step):
                self.mark_stage_stale(step, folder)

    def mark_stage_stale(self, step, folder):
        folders = (
            (entry for entry in folder.iterdir() if entry.is_dir())
            if step in PANELS and folder.is_dir() else (folder,)
        )
        if step == "citefinal-recheck" and folder.is_dir():
            folders = (folder, *folders)
        for job_folder in folders:
            if job_folder.is_dir():
                marker = job_folder / ".incomplete"
                self.check_write_path(marker)
                marker.touch()

    def save_costs(self):
        cfg = self.config
        records = [{"contract_cards": False} | execution | {"step": name}
                   for name, execution, _ in self.execution_records(ORDER) if execution]
        records.sort(key=lambda record: (str(record.get("start", "")), record["step"]))
        rows = [
            f"# Pipeline costs for {cfg.target}", "",
            "| Step | Start (UTC) | End (UTC) | Seconds | Model | Effort | Exit | Status | Tokens | Gate verdict | Contract cards |",
            "| --- | --- | --- | ---: | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for record in records:
            tokens = record.get("tokens")
            duration = record.get("duration_seconds")
            row = dict.fromkeys(("start", "end", "model", "effort", "exit"), "unknown") | record | {
                "tokens": ", ".join(f"{key}={value}" for key, value in tokens.items())
                          if isinstance(tokens, dict) else "unknown",
                "duration_seconds": f"{duration:.3f}" if isinstance(duration, (int, float)) else "unknown",
                "verdict": record.get("verdict", ""),
                "contract_cards": str(record["contract_cards"]).lower(),
            }
            rows.append("| {step} | {start} | {end} | {duration_seconds} | {model} | {effort} | "
                        "{exit} | {status} | {tokens} | {verdict} | {contract_cards} |".format_map(row))
        summary = {"target": cfg.target, "jobs": records}
        if gate := self.gate_status():
            summary["gate"] = gate
            rows.extend(("", f"Gate loop status: {gate['status']}"))
        counts = self.final_citation_counts()
        for label in ("Pinpoints unverified", "Remaining unconfirmed"):
            if (count := counts.get(label.casefold())) is not None:
                summary[label.lower().replace(" ", "_")] = count
                rows.extend(("", f"{label}: {count}"))
        for name, content in ((f"{cfg.target}-costs.md", "\n".join(rows) + "\n"),
                              (f"{cfg.target}-costs.json", json.dumps(summary, indent=2) + "\n")):
            destination = cfg.work / name
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=cfg.work, delete=False) as temporary:
                temporary.write(content)
            Path(temporary.name).replace(destination)

    @contextmanager
    def run_lock(self):
        cfg = self.config
        lock_path = cfg.work / f".{cfg.target}-pipeline.lock"
        self.check_write_path(lock_path)
        with target_lock(cfg.work, cfg.target):
            yield

    def run(self, steps, *, force=(), dry=False, force_route=False, continue_on_gate_fail=False,
            allow_unconfirmed_citations=False):
        self.planned_versions.clear()
        self.__dict__.pop("archive_declarations", None)
        self.__dict__.pop("algorithm_contracts", None)
        self.gate_facts = None
        self.route_timeout = None
        stale = self.stale_steps(force)
        if dry:
            self.planned_versions.update(dict.fromkeys(stale & REVISIONS.keys()))
            self.run_batches(steps, stale, dry=True)
            return
        cfg = self.config
        if cfg.todos:
            raise PipelineError("Resolve TODO config values before a live run: " + ", ".join(cfg.todos))
        for path in (cfg.work / f"{cfg.target}-pipeline-log.md", cfg.work / f"{cfg.target}-costs.md",
                     cfg.work / f"{cfg.target}-costs.json", self.gate_status_path()):
            self.check_write_path(path)
        with self.run_lock():
            try:
                for step in sorted(GRADING_STEPS):
                    for folder, _ in cfg.job_folders(step):
                        self.remove_staged_keys(folder)
                self.mark_stale(stale)
                self.run_batches(steps, stale, force_route=force_route, continue_on_gate_fail=continue_on_gate_fail,
                                 allow_unconfirmed_citations=allow_unconfirmed_citations)
            finally:
                self.save_costs()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--models", type=Path, help="models TOML, overriding the target's models_file")
    parser.add_argument("--steps", help="comma-separated steps to run")
    parser.add_argument("--from", dest="start", choices=ORDER)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--contract-cards", action=argparse.BooleanOptionalAction,
                        help="Enable or disable contract cards in worker prompts, overriding the target")
    parser.add_argument("--force", action="append", choices=ORDER, default=[])
    parser.add_argument("--force-route", action="store_true",
                        help="Recompute the route when a selected step uses it")
    parser.add_argument("--continue-on-gate-fail", action="store_true",
                        help="Allow paper with unresolved gate findings. On FAIL without MATH-FIX, apply at most "
                             "one selected fix within the budget and skip rechecking. MATH-ERROR always stops.")
    parser.add_argument("--allow-unconfirmed-citations", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = Config.load(args.config, args.models, contract_cards=args.contract_cards)
        steps = parse_steps([part.strip() for part in args.steps.split(",")]) if args.steps else config.steps
        if args.start:
            steps = [step for step in steps if ORDER.index(step) >= ORDER.index(args.start)]
        if set(args.force) - set(steps):
            raise PipelineError("--force must name a selected step")
        if not steps:
            raise PipelineError("No steps selected")
        Pipeline(config).run(steps, force=args.force, dry=args.dry_run, force_route=args.force_route,
                             continue_on_gate_fail=args.continue_on_gate_fail,
                             allow_unconfirmed_citations=args.allow_unconfirmed_citations)
    except (PipelineError, OSError, ValueError, KeyError, TypeError) as error:
        print(f"Pipeline error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
