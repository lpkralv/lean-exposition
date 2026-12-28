"""Render model-facing file inventories from the staged input paths."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
from tempfile import TemporaryDirectory


MANIFEST = "\n\n## Packet inputs\n"
ROLES = {
    "original.md": "original manuscript before the gate corrections",
    "repaired.md": "manuscript with the first gate corrections applied",
    "final.md": "manuscript after the follow-up gate corrections",
    "before-cut.md": "current manuscript before whole optional units are removed",
    "optional-units.json": "numbered optional units with their word counts, references and required evidence",
    "manuscript.md": "manuscript under review, with its original line coordinates",
    "candidate.md": "proposed manuscript after the repairs",
    "previous-proposal.md": "first candidate that failed verification",
    "findings.json": "findings indexed by ID, with their evidence or prescribed edits",
    "repairs.json": "open findings, accepted repairs, blockers and publication preferences",
    "statement-changes.json": "local comparison of numbered statements before and after repair",
    "layout.tex": "typeset candidate whose abstract and body must be checked",
    "focus.md": "editorial focus for the current review",
    "CITATION-NOTE.md": "generated source-access and metadata qualifications",
    "citation-verification.json": "citation evidence and verification ledger",
    "citation-index.json": "index of citation occurrences and ledger rows",
    "citations-final.md": "drafting citation checks and bibliography leads",
    "source-paper.pdf": "pinned primary-source paper",
    "source-paper.txt": "page-marked text of the pinned paper",
    "source-paper.url": "URL of the pinned paper",
    "ADJUDICATION.md": "editorial rulings and permitted repairs",
    "report.md": "reviewer's findings and supporting observations",
    "targets.json": "collateral claims and before-and-after passages to check",
    "proposals.json": "proposed edits and the rulings that might authorize them",
    "statements.json": "numbered statements and edits to verify",
    "inventory.json": "external citation occurrences requiring checks",
    "editions.json": "resolved editions and local sources for citation checks",
    "loss-candidates.md": "possible losses and the original sentences to recover",
    "gatefix-log.md": "record of gate corrections",
    "units4.json": "Lean units, their statements and proofs",
    "route.json": "root theorem and proof route",
    "main-statement.lean.txt": "exact Lean statement of the root theorem",
    "facts.md": "build and review facts for the release",
    "notice.tex": "approved publication notice",
    "exposition-literature-lines.txt": "numbered claims about the literature",
}


def file_role(name):
    path = PurePosixPath(name)
    if path.suffix == ".lean":
        return "Lean declaration and proof evidence"
    if path.name in ROLES:
        return ROLES[path.name]
    if path.name.startswith("assembled"):
        return "input exposition to read at this stage"
    if "report" in path.stem or "audit" in path.stem:
        return "review findings to consult"
    if path.parts[0] == "evidence":
        return "frozen verification or build evidence"
    return path.stem.replace("-", " ").replace("_", " ") + " evidence for this stage"


REPORT = "a Markdown report in the specified format"
STRUCTURED_REPORT = "a Markdown report with the structured recommendation and final numbered findings list (or NO FINDINGS)"
JSON_LIST = "a JSON list"
JSON_OBJECT = "a JSON object"
DELETION_LIST = 'a JSON object with a "drop" array of optional-unit IDs'
LATEX = "a complete LaTeX document"
OUTPUT_FILES = "the requested output files in the specified formats"
SUFFIX = "\nDeliver "


def with_manifest(prompt, files, *, reply=None, roles=None, preface="", inline=False):
    """File names are relative to the model's working directory."""
    roles = roles or {}
    entries = [f"- `{name}` — {roles.get(name) or file_role(name)}." for name in sorted(set(files))]
    if not entries:
        return prompt + (SUFFIX + reply + ".\n" if reply else "")
    access = ("Use the inline copies of the packet inputs below.\n" if inline else
              "Open these exact paths relative to your working directory.\n")
    return prompt + MANIFEST + access + preface + "\n".join(entries) + "\n" + (SUFFIX + reply + ".\n" if reply else "")


RETRY_NOTE = ("\nThe packet paths above are supplied by the runner. Open the named inputs "
              "and return the requested JSON value only.\n")


RETRY_MARKER = "\nThe packet paths above are supplied by the runner."
VALIDATION_MARKER = "\n\nThe previous reply failed validation. Correct this error:\n"


def retry_prompt(prompt, message=None, *, legacy=False):
    if message is not None:
        task, separator, inventory = prompt.partition(MANIFEST)
        if not separator:
            task, separator, inventory = prompt.partition(SUFFIX)
        prompt = task + VALIDATION_MARKER + message + ("" if legacy else RETRY_MARKER) + separator + inventory
    elif not legacy:
        task, separator, rest = prompt.rpartition(SUFFIX)
        prompt = task + RETRY_MARKER + separator + rest if separator else prompt + RETRY_MARKER + "\n"
    return prompt + RETRY_NOTE if legacy else prompt


def is_retry(prompt):
    return prompt.endswith(RETRY_NOTE) or RETRY_MARKER in prompt or VALIDATION_MARKER in prompt


# Match input-access failures, leaving ordinary malformed JSON to its usual validation path.
INPUT_REQUEST = re.compile(
    r"\b(?:could(?:\s+not|n['’]t)|can(?:\s*not|['’]t)|unable to|failed to|did(?:\s+not|n['’]t))"
    r"\s+(?:find|locate|access|open|read)\b.{0,100}"
    r"(?:\b(?:file|path|manuscript|document|input|packet|directory)\b|\.(?:md|json|txt|lean|tex|pdf)\b)"
    r"|\b(?:no such file|file not found|path not found|enoent)\b"
    r"|\b(?:files?|paths?|manuscript|document|inputs?|packet)\b.{0,60}\b(?:is|are|was|were)\s+"
    r"(?:missing|unavailable|not\s+(?:found|provided|present|accessible|in the packet))\b"
    r"|\b(?:need|require|provide|send|share|upload|paste|point me to|tell me)\b.{0,100}"
    r"\b(?:file(?:name)?s?|path|manuscript|document|input|packet|source text)\b"
    r"|\.(?:md|json|txt|lean|tex|pdf)`?\s+(?:is missing|not found|does not exist)\b"
    r"|\b(?:what is|what['’]s) the (?:exact |relative |full )?(?:file |input )?path\b"
    r"|\b(?:where (?:is|are|can i find)|which file)\b.{0,100}\b(?:file|manuscript|document|input|read|use)\b",
    re.I | re.S,
)


# One byte per token is a conservative ceiling for the UTF-8 text we send to Read.
READ_BYTES = 19_000
READ_LINE = 1_999
READ_WRAP = 1_500
READ_LINES = 1_800
ENTRY = re.compile(r"^- `([^`\n]+)` — (.*)$", re.M)


def readable_parts(data):
    """Return ordered UTF-8 parts, with reversible wraps for long physical lines."""
    pieces = []
    pending = []
    size = 0
    for line in data.splitlines(keepends=True):
        while len(line.rstrip("\r\n")) > READ_LINE:
            pending.append(line[:READ_WRAP] + "↩\n")
            line = line[READ_WRAP:]
        pending.append(line)
    part = []
    for line in pending:
        length = len(line.encode())
        if size + length > READ_BYTES or len(part) >= READ_LINES:
            pieces.append("".join(part))
            part, size = [], 0
        part.append(line)
        size += length
    if part:
        pieces.append("".join(part))
    return pieces or [""]


READ_VIEW = ContextVar("claude_read_view", default=None)


@dataclass(frozen=True)
class ReadView:
    prompt: str
    inputs: dict


@contextmanager
def read_packet(cwd, prompt):
    """Render the final Claude manifest from the bytes staged for this invocation."""
    task, separator, inventory = prompt.rpartition(MANIFEST)
    if not separator:
        yield ReadView(prompt, {})
        return
    with TemporaryDirectory(dir=cwd, prefix=".read-packet-") as scratch:
        root = Path(scratch)
        inputs = {}

        def project(entry):
            name, role = entry.groups()
            source = cwd / name
            data = source.read_bytes()
            if source.suffix.lower() == ".pdf":
                # Read imposes page limits on PDFs. Dispatch page-marked text.
                text_path = source.with_suffix(".txt")
                text_name = Path(name).with_suffix(".txt").as_posix()
                if text_name in named and text_path.is_file():
                    return f"The page-marked text for `{name}` is supplied as `{text_name}`."
                result = subprocess.run(["pdftotext", "-enc", "UTF-8", "-layout", str(source), "-"],
                                        capture_output=True, check=True, timeout=120)
                text = "\n".join(f"=== PDF page {n} ===\n{page}"
                                 for n, page in enumerate(result.stdout.decode().split("\f"), 1) if page.strip())
                suffix = ".txt"
            else:
                text = data.decode("utf-8")
                suffix = source.suffix
                lines = text.splitlines()
                if (len(data) <= READ_BYTES and len(lines) <= READ_LINES
                        and all(len(line) <= READ_LINE for line in lines)):
                    return entry[0]
                if suffix in {".json", ".jsonl"}:
                    try:
                        text = json.dumps(json.loads(text), ensure_ascii=False, indent=2) + "\n"
                    except (ValueError, RecursionError):
                        pass
            parts = readable_parts(text)
            paths = []
            for n, part in enumerate(parts, 1):
                label = source.name if len(parts) == 1 and suffix == source.suffix and "↩\n" not in part else (
                    f"{source.stem}.part-{n:03d}.txt")
                dest = root / str(len(inputs)) / label
                dest.parent.mkdir()
                content = part.encode()
                dest.write_bytes(content)
                path = dest.relative_to(cwd).as_posix()
                paths.append(f"- `{path}` — {role.rstrip('.')} (from `{name}`, part {n} of {len(parts)}).")
                inputs[path] = hashlib.sha256(content).hexdigest()
            return "\n".join(paths)

        named = {entry[1] for entry in ENTRY.finditer(inventory)}
        inventory = ENTRY.sub(project, inventory)
        if inputs:
            inventory = ("For any input listed in parts, read these parts in order. Join the parts directly. "
                         "When a line ends with ↩, remove that marker and its newline to recover the "
                         "original line. Use the original manuscript line numbers and exact words in your reply.\n"
                         + inventory)
        yield ReadView(task + separator + inventory, inputs)
