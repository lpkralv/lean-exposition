"""Resolve references against frozen inputs and audit their packet coverage."""

from collections import defaultdict
import re

from run_pipeline import CONCORDANCE, PipelineError, input_hash

LEAN = re.compile(r"(?P<file>(?:[\w.-]+/)*[\w.-]+\.lean)"
                  r"(?:(?:[:#]L?|\s+(?:at\s+)?lines?\s+)(?P<start>\d+)"
                  r"(?:\s*(?:[-–—:]|\.\.)\s*L?(?P<end>\d+))?)?", re.I)
ARTIFACT = re.compile(r"\b(?:evidence|supplements)/[\w./-]+")
MANUSCRIPT = re.compile(r"\b(?:(original|candidate|manuscript|reference)\s+)?(?:lines?|rows?)\s+(\d+)"
                        r"((?:\s*(?:[-–—]|,|and)\s*\d+)*)", re.I)
CONCORDANCE_LOCATION = re.compile(
    rf"\b{re.escape(CONCORDANCE)}`?(?::|#L|\s+(?:at\s+)?(?:lines?|rows?)\s+)(\d+)(?:[-–—]L?(\d+))?", re.I)
SUPPLEMENT = re.compile(r"\[([^\[\]\n]+)\]\((?:\./)?(supplements/[\w./-]+)\)")


def concordance_lines(text):
    for first, last in CONCORDANCE_LOCATION.findall(text):
        yield from range(int(first), min(int(last or first), int(first) + 10000) + 1)


def manuscript_lines(text, mapping=None):
    text = CONCORDANCE_LOCATION.sub("", text)
    for match in MANUSCRIPT.finditer(text):
        kind, first, rest = match.groups()
        # Unqualified 'Frozen Lean line' and PDF/text coordinates belong to evidence.
        if not kind and re.search(r"(?:frozen lean|frozen paper text|\.lean|source-paper\.txt)\s*$",
                                  text[max(0, match.start()-45):match.start()], re.I):
            continue
        numbers = [int(first)]
        for delimiter, end in re.findall(r"([-–—,]|and)\s*(\d+)", rest):
            end = int(end)
            if delimiter in "-–—":
                numbers.extend(range(numbers[-1]+1, min(end, numbers[-1]+10000)+1))
            else:
                numbers.append(end)
        for n in numbers:
            if mapping is not None and (kind or "").lower() == "original":
                yield from mapping.get(n, ())
            else:
                yield n



def prose_lean_locations(text, lean):
    """Bind declaration line numbers when the finding names a single Lean file."""
    paths = {name for match in LEAN.finditer(text) for name in lean
             if match["file"] == name or name.endswith("/" + match["file"])}
    if len(paths) == 1:
        name, = paths
        return [f"{name}:{match[1]}" for match in re.finditer(
            r"\b(?:declaration|definition|lemma|theorem) (?:is )?at (?:Lean )?line (\d+)", text, re.I)]
    return []


def collect(state, obligation_text, clues, lean, inferred, sources):
    from repair_batches import line_excerpt

    wanted = defaultdict(list, {name: list(spans) for name, spans in inferred.items()})
    missing = set()
    explicit = list(LEAN.finditer(obligation_text))
    names = {m["file"] for m in explicit if not m["start"]}
    references = [*explicit, *(m for m in LEAN.finditer(clues) if m["start"])]
    for match in references:
        path, start, end = match.group("file", "start", "end")
        matches = [name for name in lean if path == name or path.endswith("/" + name)
                   or name.endswith("/" + path)]
        if len(matches) != 1:
            missing.add(match[0])
            continue
        name, = matches
        if not start:
            # A bare mention needs the full file unless a narrower citation identifies its evidence.
            if path in names and not any(m.group("start") and (
                    m["file"] == path or m["file"].endswith("/" + path)) for m in references):
                wanted[name].append((1, len(lean[name])))
            continue
        a, b = int(start), int(end or start)
        if not 1 <= a <= b <= len(lean[name]):
            missing.add(match[0])
        else:
            wanted[name].append((a, b))

    required = {}
    for name, spans in sorted(wanted.items()):
        parts = line_excerpt(lean[name], spans)
        key = "evidence/source/" + name
        sources[key] = "\n\n".join(f"-- Frozen Lean line {part['line']}\n" + "\n".join(part["lines"])
                                   for part in parts) + "\n"
        required[key] = [[part["line"], part["line"] + len(part["lines"])-1] for part in parts]

    hashes = state.get("hashes", {})
    for name in sorted(set(ARTIFACT.findall(obligation_text))):
        name = name.rstrip(".")
        if (name.endswith("/") or name in required or name.endswith(".lean") and name.startswith("evidence/source/")
                or any(path.startswith(name + "/") for path in hashes)):
            continue
        if name in hashes:
            required[name] = None
        else:
            missing.add(name)
    if re.search(r"(?<![\w/])source-paper\.txt\b", obligation_text):
        name = "evidence/source-paper.txt"
        if name in state.get("hashes", {}):
            required[name] = None
        else:
            missing.add(name)
    if "evidence/source-paper.txt" in sources and "evidence/source-paper.txt" in required:
        # An explicit file reference takes precedence over the inferred excerpt.
        del sources["evidence/source-paper.txt"]
    return sources, dict(files=required, unavailable=sorted(missing))


def bind(directory, state, requirements, files):
    """Check available evidence before any writer or verifier can read the packet."""
    if requirements is None:
        return files
    for name, ranges in requirements["files"].items():
        frozen = directory / "inputs" / name
        if input_hash(frozen, "repair evidence") != state["hashes"][name]:
            raise PipelineError(f"Changed frozen repair evidence: {name}")
        if ranges is None:
            files[name] = frozen
            continue
        lines = frozen.read_text().splitlines()
        expected = "\n\n".join(f"-- Frozen Lean line {a}\n" + "\n".join(lines[a-1:b])
                               for a, b in ranges) + "\n"
        if name not in files or files[name].read_text() != expected:
            raise PipelineError(f"Incomplete repair evidence packet: {name}")
    return files



def check_candidate_references(directory, state, source, archive):
    """Re-run release citation coverage on the candidate's frozen Lean references."""
    from front_matter import citation_text
    from review_citations import external_manuscript
    from review_lean_refs import LeanReferences
    from review_paper import URL, paper_urls

    hashes = state.get("hashes", {})
    if not {"evidence/coverage.json", "evidence/PROVENANCE.md"} <= hashes.keys():
        return [], []
    inputs = directory / "inputs"
    refs = LeanReferences(inputs, hashes, state.get("lean_repository", ""), archive)
    pinned = paper_urls((inputs / URL).read_text()) if URL in hashes else ()
    findings = []
    _, references = external_manuscript(citation_text(source, state.get("front_matter")), refs,
                                        findings=findings, local_sources=pinned,
                                        coordinates=True, scoped=True)
    return references, findings


def prune_supplements(text, shipped):
    """Keep captions as prose when the release has no corresponding artifact."""
    removed = sorted({match[2] for match in SUPPLEMENT.finditer(text) if match[2] not in shipped})
    return SUPPLEMENT.sub(lambda m: m[0] if m[2] in shipped else m[1], text), removed
