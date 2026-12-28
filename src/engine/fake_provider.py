"""Deterministic release rehearsal replies, derived from private packet inputs."""

import json
import os
import re
import unicodedata
from pathlib import Path

from manuscript_layout import ABSTRACT, Manuscript, check, sentences
from run_pipeline import PAPER_MARKDOWN, PipelineError, pandoc_markup
from text_match import AnchorResolver


REASON = "Synthetic verdict for the dispatch rehearsal."
CHECKS = ("statements", "fidelity", "citations", "collateral", "new_claims")


def record(packet, name):
    return json.loads((packet / name).read_bytes())


def quote(text, minimum=12):
    for line in text.splitlines():
        line = line.strip()
        if len(line) >= minimum:
            if len(line) > 500 and " " in line[:500]:
                return line[:500].rsplit(" ", 1)[0]
            return line
    return text.strip()


def prompt_json(prompt, marker):
    _, found, tail = prompt.partition(marker)
    if not found:
        raise PipelineError(f"Missing fake provider contract marker {marker!r}")
    return json.JSONDecoder().raw_decode(tail.lstrip())[0]


def repair_reply(job, packet):
    obligations = record(packet, "repairs.json")["obligations"]
    manuscript = (packet / "manuscript.md").read_text()
    lines = manuscript.splitlines()
    resolver = AnchorResolver(manuscript)
    edits = []
    answers = {}
    fixture = os.environ.get("LEAN_EXPOSITION_FAKE_EDITS")
    supplied = (json.loads(Path(fixture).read_bytes()).get(job.grader, {}) if fixture else {})
    if set(supplied) - {row["id"] for row in obligations}:
        raise PipelineError(f"Fake repair fixture includes IDs outside {job.grader}")
    for row in obligations:
        ids = []
        for line in row["lines"]:
            old = lines[line - 1] if 0 < line <= len(lines) else ""
            new = old
            if row["id"].startswith("layout/section/") and old.startswith("## "):
                new += "\n\n### Details"
            if row["id"].startswith("layout/paragraph/") and old.startswith("- "):
                # Change the list layout while preserving each item's content.
                new += "\n"
            if new != old and resolver.unique(old):
                edit = dict(old=old, new=new)
                if edit not in edits:
                    edits.append(edit)
                ids.append(edits.index(edit) + 1)
        for edit in supplied.get(row["id"], []):
            if set(edit) != {"old", "new"} or not resolver.unique(edit["old"]):
                raise PipelineError(f"Fake repair fixture has no unique packet anchor for {row['id']}")
            if edit not in edits:
                edits.append(edit)
            ids.append(edits.index(edit) + 1)
        answers[row["id"]] = dict(status="repaired" if ids else "verify", reason=REASON, edits=ids)
    return dict(edits=edits, answers=answers)


def split_paragraph(passage):
    lines = passage.splitlines()
    if len(lines) > 1 and all(line.startswith(("- ", "* ")) for line in lines):
        return "\n\n".join(lines)
    doc = Manuscript(passage)
    parts = list(sentences(passage, doc.visible))
    if len(parts) > 1:
        split = parts[len(parts) // 2][0]
        return passage[:split].rstrip() + "\n\n" + passage[split:]
    return passage


def merged_guard_reply(packet):
    targets = record(packet, "merged-guards.json")
    edits, answers = [], {}
    for key, row in targets.items():
        old = row["passage"]
        if row["check"] == "section":
            level = len(old) - len(old.lstrip("#"))
            paragraphs = re.split(r"\n\n+", old.strip())
            old = paragraphs[len(paragraphs) // 2]
            new = "#" * (level + 1) + " Further details\n\n" + old
        elif row["check"] == "checking-disclosure":
            if old.startswith("|"):
                label = old.split("|")[1].strip()
                new = f"| {label} | — | — | See the frozen evidence. |"
            else:
                new = old
                for fragment in row["quotes"]:
                    # Reflow an exact flagged fragment while preserving its words.
                    split = fragment.find(" ")
                    if split != -1:
                        new = new.replace(fragment, fragment[:split] + "\n" + fragment[split+1:])
        else:
            new = split_paragraph(old)
        if old == new:
            raise PipelineError(f"Fake provider could not split layout target {key}")
        edits.append(dict(old=old, new=new))
        answers[key] = dict(status="repaired", reason=REASON, edits=[len(edits)])
    return dict(edits=edits, answers=answers)


def verdict_reply(job, packet):
    marker = 'Reserve MATH-ERROR for a gap in the root statement or proof.'
    ids = prompt_json(job.prompt, marker)
    paths = sorted((packet / "evidence").rglob("*.lean"))
    evidence = {}
    if paths:
        evidence["lean"] = dict(file=paths[0].relative_to(packet).as_posix(),
                                quote=quote(paths[0].read_text(), 8))
    source = packet / "evidence/source-paper.txt"
    if source.is_file():
        evidence["source"] = dict(file="evidence/source-paper.txt", quote=quote(source.read_text(), 8))
    answers = packet / "answers.json"
    qualified = record(packet, "answers.json") if answers.is_file() else {}
    excerpts = packet / "candidate-excerpts.json"
    if excerpts.is_file():
        passages = record(packet, excerpts.name)
        disclosure = next((quote("\n".join(part["lines"])) for part in passages
                           if any(len(line.strip()) >= 12 for line in part["lines"])), "")
    else:
        disclosure = ""
    return {key: dict(verdict="verified", reason=REASON, **evidence,
                      **({"qualification": disclosure}
                         if qualified.get(key, {}).get("status") == "qualified" else {}))
            for key in ids}


def edition_reply(packet, row, *, media):
    from citation_inventory import edition_page_span
    from review_citations import numbered_results

    text = (packet / row["source"]).read_text()
    required = re.search(r"#page=(\d+)$", row["url"], re.I)
    pages = ([int(required[1])] if required else
             list(map(int, re.findall(r"^=== PDF page (\d+) ===$", text, re.M)))
             if media.lower().startswith("application/pdf") else [0])
    for page in pages:
        span = edition_page_span(text, {"media": media}, row["url"], page)
        if span is None:
            continue
        content = text[span[0]:span[1]]
        for line in content.splitlines():
            line = line.strip()
            if (not line or len(line) > 2048 or content.count(line) != 1
                    or row["kind"] in {"result", "plain-result"} and row["locator"] not in numbered_results(line)):
                continue
            if AnchorResolver(content).unique(line):
                return dict(status="VERIFIED", checked=REASON, supported_claim=row["claim"], quote=line, page=page,
                            **{key: row[key] for key in ("url", "locator", "source_sha256")})
    return dict(status="UNVERIFIABLE", checked=REASON, quote="")


def reader_reply(job, packet):
    from release_review import ASSESSMENT, CITATIONS

    role = job.grader.rsplit("-", 1)[0]
    manuscript = (packet / "manuscript.md").read_text()
    lines = ["PROOF CORRECT"] if role == "adversarial" else []
    lines.extend(["Recommendation: accept",
                  f"{ASSESSMENT[role]}: This synthetic assessment exercises the structured report contract.",
                  "Passage: " + quote(manuscript)])
    if role == "journal":
        citations = record(packet, CITATIONS)["citations"] if (packet / CITATIONS).exists() else []
        pairs = sorted({(row["line"], row["passage"]) for row in citations})
        lines.append("External citations: " + json.dumps(pairs, ensure_ascii=False))
    return "\n".join(lines + ["NO FINDINGS"])


def delta_reply(job, packet):
    ids = prompt_json(job.prompt, "Return findings only for these open IDs:")
    edits = record(packet, "statements.json")["edits"]
    manuscript = (packet / "manuscript.md").read_text()
    repair_quote = next(line.strip() for line in manuscript.splitlines()
                        if len(line.strip()) >= 12 and manuscript.count(line.strip()) == 1)
    return dict(checks={name: dict(passed=True, evidence=REASON) for name in CHECKS},
                findings=[dict(id=key, resolved=True, reason=REASON, qualification=None,
                               repair_quote=repair_quote) for key in ids],
                edit_verdicts=[dict(id=row["id"], confirmed=True, reason=REASON) for row in edits])


def layout_reply(job, packet):
    manuscript = (packet / "manuscript.md").read_text()
    fixed = job.prompt.partition("## Fixed front matter\n")[2].partition("\n\nPacket files")[0]
    snippets = re.findall(r"(?m)^\\(?:title\[|author\{|thanks\{).+", fixed)
    doc = Manuscript(manuscript)
    abstract_start, abstract_end = doc.abstract_start, doc.abstract_end
    if not abstract_end:
        raise PipelineError("Fake layout needs a manuscript abstract")
    start = manuscript.rfind("\n", 0, abstract_start) + 1 if ABSTRACT.search(manuscript) else abstract_start
    title = manuscript.splitlines()[0].removeprefix("# ")
    header = manuscript[:start]
    abstract = manuscript[abstract_start:abstract_end]
    body = manuscript[abstract_end:]
    if snippets:
        fixed_lines = fixed.splitlines()
        i = fixed_lines.index(snippets[-1])
        prose = [line for line in fixed_lines[i+1:] if line.strip()][:4]
        if len(prose) != 4:
            raise PipelineError("Missing protected prose in layout contract")
        header_tex = "\n\n".join(prose[:3])
        disclaimer = prose[3]
    else:
        snippets = [r"\title{" + pandoc_markup(title, PAPER_MARKDOWN, "latex").strip() + "}"]
        header_tex = pandoc_markup(header.partition("\n")[2], PAPER_MARKDOWN, "latex").strip()
        disclaimer = ""
    for issue in reversed(list(check(body))):
        if issue.check == "inline-math":
            passage = issue.passage
            inner = passage[1:-1] if passage.startswith("$") else passage[2:-2]
            body = body.replace(passage, "\n\n$$" + inner + "$$\n\n")
    abstract_tex = pandoc_markup(abstract, PAPER_MARKDOWN, "latex").strip()
    body = re.sub(r"(?m)^##(?=#+ | )", "#", body)
    body_tex, declarations = layout_body(body)
    if disclaimer:
        pattern = r"\s+".join(map(re.escape, disclaimer.split()))
        body_tex = re.sub(pattern, lambda _: disclaimer, body_tex, count=1)
    paragraph_words = int(re.search(r"Each prose paragraph may have at most (\d+) words", job.prompt)[1])
    body_tex = split_latex_paragraphs(body_tex, paragraph_words)
    return "\n".join([
        r"\documentclass{article}", r"\usepackage{amsmath,amssymb,amsthm,hyperref,longtable,booktabs,array,calc}",
        r"\let\rehearsalTitle\title",
        r"\renewcommand{\title}[2][]{\rehearsalTitle{#2}}",
        r"\makeatletter",
        r"\let\rehearsalThanks\thanks",
        r"\renewcommand{\thanks}[1]{\g@addto@macro\@author{\rehearsalThanks{#1}}}",
        r"\makeatother",
        r"\providecommand{\tightlist}{\setlength{\itemsep}{0pt}\setlength{\parskip}{0pt}}",
        r"\providecommand{\real}[1]{#1}", r"\newcounter{none}",
        *declarations,
        *unicode_declarations(manuscript), *snippets, r"\date{}", r"\begin{document}",
        r"\maketitle", r"\begin{center}\textbf{Synthetic rehearsal}\end{center}", header_tex,
        r"\begin{abstract}", abstract_tex, r"\end{abstract}", body_tex, r"\end{document}",
    ])


def split_latex_paragraphs(body, maximum):
    doc = Manuscript(r"\begin{document}" + "\n" + body)
    prefix = len("\\begin{document}\n")
    for start, end, tokens in reversed(doc.paragraphs):
        if len(tokens) <= maximum:
            continue
        # The layout parser masks footnotes, URLs and inline formulas. Only
        # use sentence starts outside TeX arguments as paragraph boundaries.
        passage = doc.text[start:end]
        visible = doc.prose[start:end]
        depth = 0
        outside = set()
        for token in re.finditer(r"\\.|[{}]|.", passage, re.S):
            if not depth:
                outside.add(token.start())
            depth += (token[0] == "{") - (token[0] == "}")
            depth = max(0, depth)
        splits = [i for i, _ in sentences(passage, visible) if i in outside and i]
        if splits:
            pos = min(splits, key=lambda i: abs(i - len(passage) // 2)) + start - prefix
            body = body[:pos].rstrip() + "\n\n" + body[pos:]
    return body


def layout_body(body):
    from statement_invariance import MARKDOWN_STATEMENT, markdown_statements, mask_spans
    from manuscript_layout import formulas, markup

    visible = markup(body)
    math = list(formulas(visible))
    statements = list(markdown_statements(body, mask_spans(visible, math), math))
    saved = []
    kinds = set()
    for index, (key, start, content) in reversed(list(enumerate(statements))):
        heading = MARKDOWN_STATEMENT.match(body, start)
        end = heading.end() + len(content)
        kind, number = key.split()
        kinds.add(kind)
        marker = f"LeanExpositionStatement{index}Marker"
        # Preserve un-delimited Lean-style subscripts as literal underscores.
        # Pandoc otherwise treats pairs such as )_{... h_{... as emphasis.
        parts = []
        end_math = 0
        for formula in formulas(content):
            parts.extend((content[end_math:formula.start].replace("_", "LeanExpositionUnderscore"),
                          content[formula.start:formula.end]))
            end_math = formula.end
        parts.append(content[end_math:].replace("_", "LeanExpositionUnderscore"))
        data = pandoc_markup("".join(parts), PAPER_MARKDOWN, "latex").strip()
        data = data.replace("LeanExpositionUnderscore", r"\_")
        block = "\n".join([r"\begin{" + kind + "}", r"\label{stmt:" + kind + ":" + number + "}",
                           re.sub(r"\n\n+", "\n", data), r"\end{" + kind + "}"])
        saved.append((marker, block))
        body = body[:start] + "\n\n" + marker + "\n\n" + body[end:]
    latex = pandoc_markup(body, PAPER_MARKDOWN, "latex")
    for marker, block in saved:
        latex = latex.replace(marker, block)
    declarations = [r"\newtheorem{" + kind + "}{" + kind.title() + "}" for kind in sorted(kinds)]
    return latex, declarations


def unicode_declarations(text):
    from statement_invariance import symbol

    extra = {"∎": r"\blacksquare", "⊔": r"\sqcup", "′": r"\prime",
             "⌈": r"\lceil", "⌉": r"\rceil", "⌊": r"\lfloor", "⌋": r"\rfloor",
             "⟨": r"\langle", "⟩": r"\rangle", "²": "{}^2", "³": "{}^3",
             "λ": r"\lambda", "Λ": r"\Lambda", "√": r"\surd"}
    for char in sorted(set(text)):
        if ord(char) < 768:
            continue
        name = unicodedata.name(char, "")
        tex = extra.get(char, symbol(char))
        if name.startswith("MATHEMATICAL ") and tex == char:
            font = "mathfrak" if "FRAKTUR" in name else "mathcal" if "SCRIPT" in name else "mathbb"
            tex = "\\" + font + "{" + unicodedata.normalize("NFKC", char) + "}"
        if tex.startswith(("^", "_")):
            tex = "{}" + tex
        if tex != char:
            yield r"\DeclareUnicodeCharacter{" + f"{ord(char):04X}" + r"}{\ensuremath{" + tex.strip() + "}}"


def reply(job):
    packet = job.cwd
    stage = job.grader or job.step
    if stage == "release-layout":
        return layout_reply(job, packet)
    if job.step == "release-citations":
        from citation_inventory import INSTRUCTION, RETRY
        from citation_problem import INSTRUCTION as PROBLEM_INSTRUCTION

        classified = PROBLEM_INSTRUCTION in job.prompt
        instruction = INSTRUCTION + (PROBLEM_INSTRUCTION if classified else "")
        rows = prompt_json(job.prompt, instruction + (RETRY if instruction + RETRY in job.prompt else ""))
        fields = {"problem": "other"} if classified else {}
        return [dict(id=row["id"], **fields, **edition_reply(
            packet, row, media="application/pdf" if "=== PDF page " in
            (packet / row["source"]).read_text() else "text/plain")) for row in rows]
    if (packet / "citation-requests.json").exists():
        sources = record(packet, "sources.json")
        return {key: edition_reply(packet, row, media=sources[row["url"].partition("#")[0]]["media"])
                for key, row in record(packet, "citation-requests.json").items()}
    if stage.startswith("auto-repair-batch-"):
        return repair_reply(job, packet)
    if stage == "auto-merged-guards":
        return merged_guard_reply(packet)
    if (packet / "reconciliation.json").exists():
        request = record(packet, "reconciliation.json")
        passage = request["passage"]
        return dict(edits=[dict(old=passage, new=passage)], answers={
            row["obligation"]["id"]: dict(status="repaired", reason=REASON, edits=[1])
            for row in request["obligations"]})
    if stage.startswith("collateral-"):
        candidate = (packet / "manuscript.md").read_text()
        targets = record(packet, "targets.json")["targets"]
        if stage.endswith("-quote-followup"):
            targets = {key: targets[key] for key in record(packet, "quote-failures.json")}
        return [dict(id=key, status="supported", reason=REASON,
                     anchor=quote(row.get("after") or row.get("before") or candidate))
                for key, row in targets.items()]
    if stage == "adjudicate":
        from citation_problem import INSTRUCTION as PROBLEM_INSTRUCTION

        fields = {"problem": "other"} if PROBLEM_INSTRUCTION in job.prompt else {}
        manuscript = (packet / "manuscript.md").read_text()
        line, passage = next((i, line.strip()) for i, line in enumerate(manuscript.splitlines(), 1)
                             if len(line.strip()) >= 12)
        return [dict(id=key, group=key, classification="style", decision="reject", reason=REASON,
                     evidence=passage, edit=REASON, contested=False, line=line, quote=passage, **fields)
                for key in record(packet, "findings.json")]
    if stage in {"delta", "delta-additional"}:
        return delta_reply(job, packet)
    if "Reserve MATH-ERROR for a gap in the root statement or proof." in job.prompt:
        return verdict_reply(job, packet)
    if "Recommendation: accept, revise or reject" in job.prompt and job.grader:
        return reader_reply(job, packet)
    raise PipelineError(f"Unsupported fake provider contract for {job.name}")


def run_fake(job, output):
    response = reply(job)
    if not isinstance(response, str):
        response = json.dumps(response, ensure_ascii=False)
    if job.engine.backend == "claude":
        events = [dict(type="system", subtype="init", apiKeySource="none"),
                  dict(type="result", subtype="success", is_error=False, result=response)]
    elif job.engine.backend == "codex":
        events = [dict(type="item.completed", item=dict(type="agent_message", text=response)),
                  dict(type="turn.completed")]
    else:
        raise PipelineError(f"No fake provider envelope for {job.engine.backend}")
    output.write_text("".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events), encoding="utf-8")
    return 0
