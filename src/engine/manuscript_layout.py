"""Local layout checks with source coordinates for Markdown and LaTeX."""

from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from hashlib import sha256
from reply_policy import decide, word_cosmetic
import re

# Keep the defaults in one place. Review rounds record the resolved table.
FORMAL_LANGUAGE = "formal-language"
FORMAL_LANGUAGE_SETTING = "reject_formal_language"
WORKED_EXAMPLES = "worked-examples"
EXAMPLE_SETTING = "sections_per_example"
FIRST_DAGGER = "require_first_dagger"
SOURCES_ONLY_DAGGERS = "sources_only_daggers"
UNCITED_ONLY_DAGGERS = "uncited_only_daggers"
DAGGER_SETTINGS = {SOURCES_ONLY_DAGGERS, UNCITED_ONLY_DAGGERS}
RELEASE_SETTINGS = {FORMAL_LANGUAGE_SETTING, EXAMPLE_SETTING, FIRST_DAGGER} | DAGGER_SETTINGS
CHECKING_SECTION = "checking-section"
PAPER_CONVENTION_CHECKS = {"dagger-notice", "example-dagger", "proof-end"}
REVIEW_ADMISSION_CHECKS = {FORMAL_LANGUAGE, CHECKING_SECTION} | PAPER_CONVENTION_CHECKS
RELEASE_CHECKS = REVIEW_ADMISSION_CHECKS | {WORKED_EXAMPLES}
PROVENANCE_SECTIONS = {"sources and checking", "build and revision record", "build record", "citation note", "notes"}
DEFAULTS = dict(abstract_words=250, paragraph_words=200, inline_math_chars=60,
                inline_relations=2, section_words=1500, abstract_added_sentences=2,
                reject_formal_language=True, sections_per_example=4, require_first_dagger=False)
PLACEMENT = """Place repairs structurally. Put a new hypothesis in the statement. Put qualifiers
in footnotes and the verification disclosure in the closing Sources and checking section.
Use a brief first-use footnote for the dagger convention if needed.
Give a gloss at first use in one clause. Set long formulas in displays. Edit the
abstract only to change the result statement. A line-anchored “Line N: add …”
instruction is permitted only for a single-clause change."""


def placement(table):
    if (table or {}).get(UNCITED_ONLY_DAGGERS):
        return PLACEMENT.replace(
            "Use a brief first-use footnote for the dagger convention if needed.",
            "Follow the manuscript’s citation and dagger convention. Keep its early explanation and "
            "the reference from Sources and checking. End every Markdown proof with ∎.")
    if (table or {}).get(SOURCES_ONLY_DAGGERS):
        return PLACEMENT.replace(
            "Use a brief first-use footnote for the dagger convention if needed.",
            "Use the dagger for claims from or compared with other work. Keep the short explanation "
            "in Notation or at the end of the first section, and refer back to it from Sources and checking. "
            "Keep examples, illustrations and motivation unmarked. End every Markdown proof with ∎.")
    return PLACEMENT

STATEMENT_KIND = r"theorem|proposition|lemma|corollary|definition|claim|remark|example|axiom|conjecture|fact|observation|assumption"
PROOF = re.compile(r"(?im)^ *(?:#{1,6} +)?(?:\*\*|__)?(?:end of proof|proof(?: of [^\n*.]+(?:\.\d+)*)?)[.:]?(?:\*\*|__|(?=\s*$)|(?<=[.:]))")
HEADING = re.compile(
    r"(?m)^ {0,3}(?:(?P<marks>#{1,6})[ \t]+(?P<md>.+?)[ \t]*#*[ \t]*$"
    r"|\\(?P<tex>(?:sub)*section)\*?\{(?P<title>[^{}]+)\}[^\n]*"
    r"|(?P<setext>[^\s#][^\n]*)\n(?P<underline>=+|-+)[ \t]*$)"
)
ABSTRACT = re.compile(r"(?im)^ *(?:> *)?(?:(?:\*\*|__)abstract[.:]?(?:\*\*|__)[.:]?|abstract[.:])[ \t]*")
ENVIRONMENT = re.compile(r"\\(?P<side>begin|end)\{(?P<env>[\w*-]+)\}")
TEX_PARAGRAPH = re.compile(r"(?m)^([ \t]*)\\item(?:\[[^\]\n]*\])?(?=\s|$)")
MARKDOWN_ITEM = re.compile(r"(?m)^[ \t]*(?:[-+*]|\d+[.)])[ \t]+")
TEX_PROSE_MARKUP = re.compile(r"\\(?:href|url|label)\{(?:\\.|[^{}])*\}|\\[a-zA-Z]+")
TABLE = re.compile(r"(?m)^ *\|[^\n]*\|[ \t]*$|\\begin\{(?P<table>tabular\*?|longtable|table\*?|array)\}.*?\\end\{(?P=table)\}", re.S)
PIPE_TABLE = re.compile(
    r"(?m)^[^\n]*\|[^\n]*\n[ \t]*\|?[ \t]*:?-+:?(?:[ \t]*\|[ \t]*:?-+:?)+"
    r"[ \t]*\|?[ \t]*(?:\n[^\n]*\|[^\n]*)*"
)
TEX_PROOF = re.compile(r"\\begin\{proof\}(?:\[[^\]\n]*\])?(.*?)(?:\\end\{proof\}|\Z)", re.S)
RELATION = re.compile(r"\\(?:leqslant|geqslant|leq?|geq?|ne(?:q)?|approx|equiv|sim|simeq|cong|in|notin|subset(?:eq|neq)?|supset(?:eq|neq)?|prec(?:eq)?|succ(?:eq)?|ll|gg|propto|mid|parallel|perp)(?![a-zA-Z])|[=<>≤≥≠≈≡∼≃≅∈∉⊂⊆⊊⊃⊇⊋≺≼≻≽≪≫∝∣∥⊥]")
PROVENANCE = re.compile(
    r"\b(?:citation (?:note|verification)|source-access qualifications?|"
    r"(?:Lean|the pipeline) (?:checked|verified|elaborated|compiled|built)|"
    r"(?:Lean |local |this )?build (?:log|record|checked|verified|completed|succeeded)|"
    r"(?:axiom|citation|metadata) check(?:s|ing)?|"
    r"(?:standard|nonstandard) axioms?|(?:no human|only (?:AI|models?)) (?:\w+ ){0,6}(?:check\w*|verif\w*|review\w*|read|wrote|edit\w*)|"
    r"(?:wrote|generated|drafted|checked) (?:\w+ ){0,5}(?:by|with|through) (?:AI|Claude|Codex|models?)|"
    r"(?:metadata|retrieval) (?:record|notes?|manifest)|no (?:saved|retained) copy)\b", re.I
)
PROOF_CHECKING = re.compile(
    r"\b(?:a proof assistant|the proof assistant|the formal checker)\s+(?:checked|verified)\b"
    r"|\b(?:checked|verified)\s+(?:by|with|using)\s+(?:a|the) proof assistant\b"
    r"|\b(?:Lean|the pipeline)\s+(?:checked|verified|elaborated|compiled|built)\b"
    r"|\b(?:a |the )?dagger\b[^.!?\n]{0,55}\b(?:marks|denotes|indicates|covers)\b"
    r"|†[) ]*\s*(?:marks|denotes|indicates)\b", re.I)
WORD = re.compile(r"[^\W_]+(?:[’'-][^\W_]+)*")
SENTENCE_END = re.compile(r"[.!?]+[\"”’')\]]*(?=\s|$)|\n[ \t]*\n")
ABBREVIATION = re.compile(r"\b(?:(?i:pp?|vol|no|fig|eq|sec|cf|e\.g|i\.e)|[A-Z])\.$")
FOOTNOTE = re.compile(r"\\footnote\{(?:\\.|[^{}]|\{[^{}]*\})*\}|\[\^[^\]\n]+\]")
FOOTNOTE_DEFINITION = re.compile(r"(?m)^ {0,3}\[\^[^\]\n]+\]:[^\n]*(?:\n(?:[ \t]*\n)*(?: {4}|\t)[^\n]*)*")
ASSISTANT_NAME = re.compile(r"(?<!\\)\bLean\b(?:[^\S\n]+4\b|~+4\b)?")
UNDERSCORE_EMPHASIS = re.compile(r"(?<![\w\\])(?P<mark>_{1,3})(?![\s_])(?P<body>[^\n]+?)(?<![\s_])(?P=mark)(?!\w)")


def limits(table=None):
    if table is None:
        return DEFAULTS.copy()
    if not isinstance(table, dict) or table.keys() - (DEFAULTS.keys() | DAGGER_SETTINGS):
        raise ValueError("Invalid [layout] limits in target TOML")
    boolean_settings = {FORMAL_LANGUAGE_SETTING, FIRST_DAGGER} | DAGGER_SETTINGS
    if any(type(table[key]) is not bool for key in table.keys() & boolean_settings):
        raise ValueError("[layout] language and dagger switches must be booleans")
    if any(type(value) is not int or value < (0 if key in {"abstract_added_sentences", EXAMPLE_SETTING} else 1)
           for key, value in table.items() if key not in boolean_settings):
        raise ValueError("[layout] limits must be positive integers (abstract_added_sentences and sections_per_example may be zero)")
    return DEFAULTS | table


def round_limits(configured, state, *, plan=None):
    """Keep the prose policy frozen where callers otherwise use live limits."""
    if state is None:
        if plan is not None and not plan.get("worked_examples"):
            return {key: value for key, value in configured.items() if key != EXAMPLE_SETTING}
        return configured
    frozen = state.get("layout_limits", {})
    return ({key: value for key, value in configured.items() if key not in RELEASE_SETTINGS}
            | {key: frozen[key] for key in RELEASE_SETTINGS if key in frozen})


def mask(text):
    return re.sub(r"[^\n]", " ", text)


def latex_source(text):
    return bool(re.search(rf"\\(?:documentclass\b|begin\{{(?:document|abstract|proof|{STATEMENT_KIND})\}}|newtheorem\b|section\*?\{{)", text))


def markup(text):
    """Mask comments, code and link destinations while retaining source offsets."""
    from run_pipeline import INLINE_CODE, LATEX_NON_PROSE, MARKDOWN_LINK_TARGET, MARKDOWN_NON_PROSE
    latex = latex_source(text)
    pattern = LATEX_NON_PROSE if latex else MARKDOWN_NON_PROSE
    visible = pattern.sub(lambda m: mask(m[0]), text)
    if not latex:
        visible = INLINE_CODE.sub(lambda m: mask(m[0]), visible)
    return MARKDOWN_LINK_TARGET.sub(lambda m: mask(m[0]), visible)


@dataclass(frozen=True)
class Formula:
    start: int
    end: int
    body: str
    inline: bool


def formulas(text):
    from run_pipeline import INLINE_MATH
    for match in re.finditer(INLINE_MATH, text, re.S):
        value = match[0]
        if value.startswith((r"\(", r"\[", "$$")):
            yield Formula(match.start(), match.end(), value[2:-2], value.startswith(r"\("))
        elif value.startswith("$"):
            yield Formula(match.start(), match.end(), value[1:-1], True)
        elif match["math_env"]:
            yield Formula(match.start(), match.end(), value.split("}", 1)[1].rsplit(r"\end", 1)[0],
                          match["math_env"] == "math")


def headings(text):
    for match in HEADING.finditer(text):
        if match["marks"]:
            yield match.start(), match.end(), len(match["marks"]), match["md"]
        elif match["tex"]:
            yield match.start(), match.end(), 2 + match["tex"].count("sub"), match["title"]
        else:
            yield match.start(), match.end(), 1 if match["underline"][0] == "=" else 2, match["setext"]


def provenance_ranges(headers, length, *, include_checking=True):
    for i, (start, _, level, title) in enumerate(headers):
        title = title.casefold().strip()
        if title in PROVENANCE_SECTIONS and (include_checking or title != "sources and checking"):
            yield start, next((pos for pos, _, depth, _ in headers[i+1:] if depth <= level), length)


EXAMPLE_TITLE = re.compile(r"\bexamples?\b", re.I)
EXAMPLE_LABEL = r"(?:worked[ \t]+)?example(?:[ \t]+[A-Z]?\d+(?:\.\d+)*)?[ \t]*†?[ \t]*"
EXAMPLE_LEAD = re.compile(
    rf"(?i)[ \t]*(?:>[ \t]*)?(?:(?P<mark>\*{{1,2}}|_{{1,2}}){EXAMPLE_LABEL}"
    rf"(?:\.(?P=mark)|(?P=mark)\.)|(?:\\noindent[ \t]*)?"
    rf"(?:\\paragraph\*?\{{{EXAMPLE_LABEL}\.?\}}|"
    rf"\\(?:textbf|textit|emph)\{{{EXAMPLE_LABEL}(?:\.\}}|\}}\.)))[ \t]*")
RUN_IN_LEAD = re.compile(
    r"(?i)[ \t]*(?:>[ \t]*)?(?:(?P<mark>\*{1,2}|_{1,2})[^\n*]{1,80}?[.:](?P=mark)"
    r"|(?:\\noindent[ \t]*)?\\(?:paragraph\*?|textbf|textit|emph)\{[^{}\n]+\})")
RESULT_KIND = r"theorem|proposition|lemma|corollary|claim|conjecture|fact"
RESULT_TITLE = re.compile(rf"(?i)(?:main )?(?:{RESULT_KIND})(?=[ \t]+(?:[A-Z]\b|\d|\()|[.:]|$)")
RESULT_LEAD = re.compile(
    rf"(?i)[ \t]*(?:>[ \t]*)?(?P<mark>\*\*|__)(?:main )?(?:{RESULT_KIND})\b"
    r"(?:[ \t]+(?:[A-Z]\.?\d+|\d+|[A-Z])(?:\.\d+)*)?(?:[ \t]*\([^\n)]*\))?"
    r"[.:]?[ \t]*(?P=mark)")
TEX_RESULT = re.compile(rf"\\begin\{{(?:{RESULT_KIND})\*?\}}")
NON_BODY_SECTION = re.compile(
    r"^(?:abstract|notation|scope and credits|acknowledg\w*|credits|about this document|formal verification|"
    r"how this text was produced|checks of the proof|lean concordance|concordance|appendix.*(?:notation|concordance))\b|\brelated work\b", re.I)
# Match whole numeric operands, so constants in a symbolic bound cannot supply a calculation.
NUMBER = r"[+-]?\d+(?:\.\d+)?"
NUMERIC_EXPRESSION = re.compile(r"[\d\s.,+*/×÷·^−(){}\[\]-]+")
NUMERIC_TUPLE = re.compile(rf"\(\s*{NUMBER}(?:\s*,\s*{NUMBER})+\s*\)")
NUMERIC_ARGUMENT = re.compile(rf"(?:[a-zA-Z]+|\\[a-zA-Z]+)\(\s*{NUMBER}(?:\s*,\s*{NUMBER})*\s*\)")
NUMERIC_OPERATOR = re.compile(r"[+*/×÷·^−-]|\\(?:cdot|times|sqrt|d?frac|binom|bmod)(?![a-zA-Z])")
SCRIPT = re.compile(r"[_^]\s*(?:\{(?:[^{}]|\{[^{}]*\})*\}|\\[a-zA-Z]+|[^\s])")
CALCULATION_RESULT = re.compile(
    r"\b(?:give[sn]?|yield(?:s|ed)?|obtain(?:s|ed)?|produce[sd]?|become[sd]?|so|thus|therefore)\b", re.I)


def numeric_operand(text):
    simplified = re.sub(r"\\(?:left|right)\b", "", text)
    simplified = re.sub(r"\\(?:cdot|times|sqrt|d?frac)\b|\\(?:binom|bmod)(?![a-zA-Z])|\\sqrt(?=\d)",
                        "*", simplified)
    return bool(re.search(r"\d", simplified) and NUMERIC_EXPRESSION.fullmatch(simplified))


def numeric_calculation(text):
    math = []
    for formula in formulas(text):
        body = formula.body.strip().replace(r"\,", "")
        nested = re.fullmatch(r"\\begin\{aligned\}(.*?)\\end\{aligned\}", body, re.S)
        if nested or text.startswith(r"\begin{align", formula.start):
            body = nested[1] if nested else body
            math.extend(re.split(r"\\\\(?:\[[^\]]*\])?", body.replace("&", "")))
        else:
            math.append(body)
    # Also accept a standalone arithmetic equation written without math markup.
    math.extend(row.strip().rstrip(".") for row in text.splitlines()
                if "=" in row and all(numeric_operand(side) for side in row.rstrip(".").split("=")))
    outcome = CALCULATION_RESULT.search(text)
    tuples = set()
    for body in math:
        body = re.sub(r"\\pmod\s*(?:\{\s*\d+\s*\}|\d+)\s*$", "", body.strip().rstrip("."))
        operands = RELATION.split(body)
        if any(numeric_operand(left) and numeric_operand(right)
               for left, right in zip(operands, operands[1:])):
            return True
        operands = body.split("=")
        if any(NUMERIC_ARGUMENT.fullmatch(left.strip()) and numeric_operand(right)
               for left, right in zip(operands, operands[1:])):
            return True
        if outcome and numeric_operand(body) and NUMERIC_OPERATOR.search(body.lstrip("+-−")):
            return True
        tuples.update(re.sub(r"\s+", "", value) for value in NUMERIC_TUPLE.findall(SCRIPT.sub("", body)))
    return bool(outcome and len(tuples) >= 2)


def run_in_end(text, body, boundary, attachments):
    from run_pipeline import paragraphs

    _, end = next(paragraphs(text[body:boundary]))
    end += body
    if not text[body:end].strip():
        return body
    for start, stop in attachments:
        if start < body or stop <= end:
            continue
        if start >= boundary or text[end:start].strip():
            break
        end = min(stop, boundary)
    # The first prose block after the setup and displays can explain the outcome.
    following = text[end:boundary].lstrip()
    _, prose_end = next(paragraphs(following))
    return boundary - len(following) + prose_end


def example_inventory(text, *, require_calculation=True):
    """Return major section coordinates and worked-example spans."""
    from run_pipeline import HEADING_NUMBER, REFERENCE_HEADING, paragraphs

    visible = markup(FOOTNOTE_DEFINITION.sub(lambda m: mask(m[0]), text))
    if latex_source(text) and (document := re.search(r"\\begin\{document\}", visible)):
        visible = mask(visible[:document.end()]) + visible[document.end():]
    headers = list(headings(visible))
    abstract = abstract_range(visible, headers)
    # The title can follow a generated credit block. Keep it as a boundary.
    title_start = next((start for start, _, level, _ in headers if level == 1), -1)
    top = min((level for start, _, level, _ in headers if start != title_start), default=2)
    ignored = [abstract]
    sections = []
    results = set()
    candidates = []
    for i, (start, body, level, title) in enumerate(headers):
        end = next((pos for pos, _, depth, _ in headers[i+1:] if depth <= level), len(text))
        name = HEADING_NUMBER.sub("", title.strip("*_ †")).strip("*_ †").casefold()
        if (name in PROVENANCE_SECTIONS or NON_BODY_SECTION.search(name) or REFERENCE_HEADING.match(name)):
            ignored.append((start, end))
        if RESULT_TITLE.match(name) or PROOF.match(name):
            results.add(start)
        if level == top and not re.match(r"appendix\b", name):
            sections.append((start, end, text[start:body].strip().lstrip("#").strip()))
        if start != title_start and EXAMPLE_TITLE.search(title):
            candidates.append((start, body, end))
    block_starts = {start for start, _ in paragraphs(visible)} | {body for _, body, _, _ in headers}
    boundaries = {start for start, _, _, _ in headers}
    display_spans = [(f.start, f.end) for f in formulas(visible) if not f.inline]
    leads = []
    whitespace = re.compile(r"\s*")
    for start in sorted({whitespace.match(visible, offset).end() for offset in block_starts}):
        if any(a <= start < b for a, b in display_spans):
            continue
        if RESULT_LEAD.match(visible, start) or PROOF.match(visible, start):
            results.add(start)
        if lead := EXAMPLE_LEAD.match(visible, start):
            leads.append((start, lead.end()))
            boundaries.add(start)
        if RUN_IN_LEAD.match(visible, start):
            boundaries.add(start)
    boundaries.update(results)
    results.update(m.start() for pattern in (TEX_RESULT, TEX_PROOF) for m in pattern.finditer(visible))
    boundaries.update(results)
    for env in re.finditer(r"\\begin\{(?P<name>workedexample|example)\*?\}(?:\[[^]\n]*\])?"
                           r"(?P<body>.*?)\\end\{(?P=name)\*?\}", visible, re.S):
        candidates.append((env.start(), env.start("body"), env.end()))
        boundaries.add(env.start())
    attachments = sorted([*display_spans, *(m.span() for pattern in (TABLE, PIPE_TABLE)
                                            for m in pattern.finditer(visible))])
    for start, body in leads:
        boundary = min((position for position in boundaries if position > start), default=len(text))
        candidates.append((start, body, run_in_end(visible, body, boundary, attachments)))
    body_text = visible
    for start, end in ignored:
        body_text = body_text[:start] + mask(body_text[start:end]) + body_text[end:]
    results = {pos for pos in results if not any(a <= pos < b for a, b in ignored)}
    major = [(start, end, title) for start, end, title in sections
             if any(start <= pos < end for pos in results)]
    examples = []
    # Count nested examples separately only when each has work of its own.
    for start, body, end in sorted(candidates, reverse=True):
        if any(a <= start < b for a, b in ignored):
            continue
        content = body_text[body:end]
        if not require_calculation or (len(words(content)) >= 25 and numeric_calculation(content)):
            examples.append((start, end))
            body_text = body_text[:start] + mask(body_text[start:end]) + body_text[end:]
    return major, sorted(examples)


def worked_examples(text, table):
    if not (per_example := (table or {}).get(EXAMPLE_SETTING)):
        return
    major, examples = example_inventory(text)
    required = max(1, (len(major) + per_example - 1) // per_example)
    if len(examples) >= required:
        return
    missing = [(start, end, title) for start, end, title in major
               if not any(start <= example < end for example, _ in examples)]
    lines = [text.count("\n", 0, start) + 1 for start, _, _ in missing]
    locations = ", ".join(f"{title} (line {line})" for (_, _, title), line in zip(missing, lines))
    message = (f"Worked examples: {required} required, {len(examples)} found. "
               f"Major sections without an example: {locations or 'none'}. "
               "Add a worked example with explicit numeric inputs, a calculation and its outcome, "
               "and explain what it shows about the proof.")
    start = missing[0][0] if missing else 0
    yield Finding(WORKED_EXAMPLES, text.count("\n", 0, start) + 1, "", message,
                  identity=f"paper worked-example floor: {required} required, {len(examples)} found")


def checking_sections(text):
    sections = [(a, b) for a, b, _, title in headings(markup(text))
                if " ".join(title.casefold().split()) == "sources and checking"]
    for start, end in sections[1:]:
        yield Finding(CHECKING_SECTION, text.count("\n", 0, start) + 1, text[start:end],
                      "duplicate Sources and checking section. Consolidate the verification prose under one heading.",
                      identity="duplicate Sources and checking", offset=start)


def release_findings(text, table):
    yield from checking_sections(text)
    yield from formal_language(text, table)
    yield from worked_examples(text, table)
    yield from paper_convention_findings(text, table or {})


def formal_language(text, table, *, draft=False):
    # A supplied table may be an old frozen table. Only Config resolves defaults.
    if not (DEFAULTS[FORMAL_LANGUAGE_SETTING] if table is None else table.get(FORMAL_LANGUAGE_SETTING)):
        return
    from layout_tex import command_arguments
    from run_pipeline import (BIB_ENTRY, EXPOSITION_BLOCK, LATEX_NON_PROSE, concordance_spans,
                              mask_reference_sections, paragraphs, reference_ranges)

    latex = latex_source(text)
    visible = (LATEX_NON_PROSE if latex else EXPOSITION_BLOCK).sub(lambda m: mask(m[0]),
                                                                 FOOTNOTE_DEFINITION.sub(lambda m: mask(m[0]), text))
    if latex:
        if document := re.search(r"\\begin\{document\}", visible):
            visible = mask(visible[:document.end()]) + visible[document.end():]
    for start, end, _ in reversed(list(command_arguments(visible, r"footnote|footnotetext|url|label", optional=True))):
        visible = visible[:start] + mask(visible[start:end]) + visible[end:]
    for start, end, args in reversed(list(command_arguments(visible, "href", arity=2))):
        # Keep the printed link label.
        position = end - len(args[-1]) - 1
        visible = visible[:start] + mask(visible[start:position]) + visible[position:]
    prose = visible
    visible = mask_reference_sections(prose)
    # A standalone verification paragraph after the entries is still exposition.
    for start, end in reference_ranges(prose):
        section = prose[start:end]
        for a, b in paragraphs(section):
            paragraph = section[a:b]
            if (not BIB_ENTRY.match(paragraph) and not paragraph.startswith(("    ", "\t"))
                    and PROVENANCE.search(paragraph) and ASSISTANT_NAME.search(paragraph)):
                first, last = start + a, start + b
                visible = visible[:first] + paragraph + visible[last:]
    excluded = concordance_spans(text) if draft else provenance_ranges(
        list(headings(prose)), len(visible), include_checking=False)
    for start, end in reversed(list(excluded)):
        visible = visible[:start] + mask(visible[start:end]) + visible[end:]
    yield from formal_inlines(text, visible)


def formal_inlines(text, visible, offset=0):
    from run_pipeline import EXPOSITION_INLINE, LEAN_IDENTIFIER, tex_citation_end

    cursor = 0
    while match := EXPOSITION_INLINE.search(visible, cursor):
        yield from assistant_mentions(text, visible, cursor, match.start(), offset)
        cursor = match.end()
        if match["code"]:
            if match["tex"] is not None:
                start, end = match.span("tex")
            else:
                width = len(match["delimiter"])
                start, end = match.start() + width, match.end() - width
            body = visible[start:end]
            name = body.strip().replace(r"\_", "_")
            if LEAN_IDENTIFIER.fullmatch(name) and ("." in name or "_" in name):
                source = text[offset + match.start():offset + match.end()]
                start += len(body) - len(body.lstrip())
                yield formal_finding(text, offset + start, name, " ".join(source.split()) if "\n" in source else source)
            else:
                yield from assistant_mentions(text, visible, start, end, offset)
        elif match["label"]:
            yield from formal_inlines(text, match["label"][1:-1], offset + match.start() + 1)
        elif match["tex_citation"]:
            cursor = tex_citation_end(visible, cursor)
    yield from assistant_mentions(text, visible, cursor, len(visible), offset)


def assistant_mentions(text, visible, start, end, offset):
    prose = UNDERSCORE_EMPHASIS.sub(lambda m: mask(m["mark"]) + m["body"] + mask(m["mark"]), visible[start:end])
    for match in ASSISTANT_NAME.finditer(prose):
        yield formal_finding(text, offset + start + match.start(), " ".join(match[0].replace("~", " ").split()), match[0])


def formal_finding(text, start, name, source):
    line_start = text.rfind("\n", 0, start) + 1
    line = text[line_start:].split("\n", 1)[0]
    return Finding(FORMAL_LANGUAGE, text.count("\n", 0, start) + 1, name,
                   f"{source} in body prose. Say the thing in mathematics and leave the source name to the concordance.",
                   identity=f"{name}\n{line}", offset=start)


def abstract_range(text, headers):
    if match := re.search(r"\\begin\{abstract\}(.*?)\\end\{abstract\}", text, re.S):
        return match.span(1)
    if match := ABSTRACT.search(text):
        end = re.search(r"\n[ \t]*\n", text[match.end():])
        return match.end(), match.end() + end.start() if end else len(text)
    for i, (_, end, level, title) in enumerate(headers):
        if title.strip("*_ .").casefold() == "abstract":
            return end, next((start for start, _, depth, _ in headers[i+1:] if depth <= level), len(text))
    return 0, 0


def words(text):
    return WORD.findall(text)


def sentences(text, visible):
    start = 0
    for end in SENTENCE_END.finditer(visible):
        if ABBREVIATION.search(visible[start:end.end()]) and end.group().startswith("."):
            continue
        raw = text[start:end.end()]
        if sentence := " ".join(raw.split()):
            yield start + len(raw) - len(raw.lstrip()), sentence
        start = end.end()
    raw = text[start:]
    if sentence := " ".join(raw.split()):
        yield start + len(raw) - len(raw.lstrip()), sentence


@dataclass(frozen=True)
class Finding:
    check: str
    line: int
    passage: str
    message: str
    cosmetic: bool = False
    identity: str = ""
    offset: int = 0

    @property
    def id(self):
        digest = sha256(" ".join((self.identity or self.passage).split()).encode()).hexdigest()[:20]
        return f"layout/{self.check}/{digest}"

    @property
    def blocker(self):
        return f"{self.id}: Line {self.line}: {self.message}"


class Manuscript:
    def __init__(self, text, *, legacy_concordance=False):
        self.text = text
        visible = markup(text)
        latex = latex_source(text)
        if latex and (document := re.search(r"\\begin\{document\}", visible)):
            visible = mask(visible[:document.end()]) + visible[document.end():]
        self.math = list(formulas(visible))
        for formula in reversed(self.math):
            token = "x" if formula.inline else ""
            visible = visible[:formula.start] + token + mask(visible[formula.start+len(token):formula.end]) + visible[formula.end:]
        self.headings = list(headings(visible))
        self.abstract_start, self.abstract_end = abstract_range(visible, self.headings)
        self.visible = visible
        prose = TABLE.sub(lambda m: mask(m[0]), PIPE_TABLE.sub(lambda m: mask(m[0]), visible))
        from run_pipeline import HEADING_NUMBER, REFERENCE_HEADING, concordance_boundaries, is_concordance_title
        boundaries = [] if legacy_concordance else concordance_boundaries(text)
        for i, (start, _, level, title) in reversed(list(enumerate(self.headings))):
            title = re.sub(r"^\d+(?:\.\d+)*\.?\s+", "", title.strip("*_ "))
            reference = REFERENCE_HEADING.match(title)
            concordance = title if legacy_concordance else HEADING_NUMBER.sub("", title).strip()
            if reference or is_concordance_title(concordance, legacy=legacy_concordance):
                end = next((pos for pos, _, depth, _ in self.headings[i+1:] if depth <= level), len(prose))
                if not reference:
                    end = next((stop for stop in boundaries if start < stop < end), end)
                prose = prose[:start] + mask(prose[start:end]) + prose[end:]
        prose = ABSTRACT.sub(lambda m: mask(m[0]), prose)
        for start, end, _, _ in reversed(self.headings):
            prose = prose[:start] + mask(prose[start:end]) + prose[end:]
        self.prose = ENVIRONMENT.sub(lambda m: mask(m[0]), prose)
        if latex:
            from layout_tex import command_arguments
            for start, end, _ in reversed(list(command_arguments(self.prose, r"footnote|footnotetext", optional=True))):
                self.prose = self.prose[:start] + mask(self.prose[start:end]) + self.prose[end:]
            self.prose = TEX_PROSE_MARKUP.sub(lambda m: mask(m[0]), self.prose)
        # A list item starts a paragraph even when adjacent items share a block.
        items = TEX_PARAGRAPH if latex else MARKDOWN_ITEM
        starts = [0, *(m.start() for m in items.finditer(text if latex else self.prose))]
        spans = zip(starts, [*starts[1:], len(text)])
        self.paragraphs = [(a + m.start(), a + m.end(), words(m[0])) for a, b in spans
                           for m in re.finditer(r"(?m)^[ \t]*\S[^\n]*(?:\n[^\S\n]*\S[^\n]*)*", self.prose[a:b])]
        from run_pipeline import required_passages
        self.required_passages = required_passages(text)
        self.proofs = list(self.proof_ranges())

    def proof_ranges(self):
        explicit = list(TEX_PROOF.finditer(self.visible))
        yield from (proof.span(1) for proof in explicit)
        events = [(start, False) for start, _, _, _ in self.headings]
        if not latex_source(self.text):
            from statement_invariance import markdown_statement_spans, mask_spans
            events.extend((row.start, False) for row in markdown_statement_spans(
                self.text, mask_spans(markup(self.text), self.math), self.math))
        events.extend((m.start(), not m[0].lstrip("# *_").casefold().startswith("end of"))
                      for m in PROOF.finditer(self.visible))
        events.extend((proof.start(), False) for proof in explicit)
        events.extend((m.start(), False) for m in re.finditer(r"□|∎|\\qed(?:here)?\b", self.visible))
        events.extend((m.start, False) for m in self.math if m.body.strip() in {r"\square", r"\blacksquare", "□", "∎"})
        events = sorted(set(events))
        for i, (start, inside) in enumerate(events):
            if inside and not any(proof.start() <= start < proof.end() for proof in explicit):
                yield start, events[i+1][0] if i+1 < len(events) else len(self.text)

    def abstract_sentences(self):
        start, end = self.abstract_start, self.abstract_end
        return list(sentences(self.text[start:end], self.visible[start:end]))

    def disclosures(self, table):
        from review_settling import CHECK_CLAIM, LIMITATIONS
        from run_pipeline import REFERENCE_HEADING
        sources_only_daggers = table.get(SOURCES_ONLY_DAGGERS, False)
        trailing = PROVENANCE_SECTIONS | {"about this document", "acknowledgments", "acknowledgements"}
        last_body = max((start for start, _, level, title in self.headings
                         if level <= 2 and title.strip().casefold() not in trailing
                         and not title.strip().casefold().startswith("appendix") and not REFERENCE_HEADING.match(title)),
                        default=-1)
        closing = [(start, next((a for a, _, depth, _ in self.headings[i+1:] if depth <= level), len(self.text)))
                   for i, (start, _, level, title) in enumerate(self.headings)
                   if title.strip().casefold() == "sources and checking" and start > last_body
                   and (level == 2 or (sources_only_daggers and level == 1))]
        closing = closing[-1:]
        visible = FOOTNOTE_DEFINITION.sub(lambda m: mask(m[0]), self.prose)
        visible = FOOTNOTE.sub(lambda m: mask(m[0]), visible)
        for start, end in reversed(closing):
            visible = visible[:start] + mask(visible[start:end]) + visible[end:]
        if sources_only_daggers:
            if notice := early_dagger_notice(self, uncited_only=table.get(UNCITED_ONLY_DAGGERS, False))[1]:
                a, b = notice
                visible = visible[:a] + mask(visible[a:b]) + visible[b:]
        elif DAGGER_MARK.search(self.visible):
            _, _, notice = first_dagger_notice(self.text)
            if notice and len(words(self.text[slice(*notice)])) <= 24:
                a, b = notice
                visible = visible[:a] + mask(visible[a:b]) + visible[b:]
        checking = set()
        for start, end, _ in self.paragraphs:
            body = visible[start:end]
            if not PROOF_CHECKING.search(body):
                continue
            for offset, sentence in sentences(self.text[start:end], body):
                if PROOF_CHECKING.search(sentence):
                    checking.add(start + offset)
                    yield "checking", self.finding("disclosure", start + offset, sentence,
                        "move the checking disclosure to the closing Sources and checking section")
        regions = [(self.abstract_start, self.abstract_end), *self.proofs]
        for index, (start, end) in enumerate(regions):
            text = FOOTNOTE.sub(lambda m: mask(m[0]), self.text[start:end])
            body = self.prose[start:end]
            for m in FOOTNOTE.finditer(self.text, start, end):
                left, right = m.start() - start, m.end() - start
                body = body[:left] + mask(body[left:right]) + body[right:]
            for offset, sentence in sentences(text, body):
                if start + offset in checking:
                    continue
                if (CHECK_CLAIM.search(sentence) or PROVENANCE.search(sentence)
                        or any(label.casefold() in sentence.casefold() or re.search(pattern, sentence, re.I)
                               for label, pattern in LIMITATIONS)):
                    yield ("abstract" if index == 0 else "proof"), self.finding(
                        "disclosure", start + offset, sentence, "move to notes — checking disclosure or provenance")

    def finding(self, check, start, passage, message, *, cosmetic=False):
        leading = len(passage) - len(passage.lstrip())
        return Finding(check, self.text.count("\n", 0, start + leading) + 1, passage, message, cosmetic,
                       offset=start + leading)


def check(text, table=None, *, include_release=True, legacy_concordance=False):
    cfg = limits(table)
    doc = Manuscript(text, legacy_concordance=legacy_concordance)
    start, end = doc.abstract_start, doc.abstract_end
    if (count := len(words(doc.prose[start:end]))) > cfg["abstract_words"]:
        yield doc.finding("abstract", start, text[start:end], f"abstract has {count} words (limit {cfg['abstract_words']})",
                          cosmetic=word_cosmetic(count, cfg["abstract_words"]))
    for start, end, tokens in doc.paragraphs:
        if len(tokens) > cfg["paragraph_words"] and not any(
                a <= start < b for a, b in doc.required_passages):
            yield doc.finding("paragraph", start, text[start:end], f"paragraph has {len(tokens)} words (limit {cfg['paragraph_words']})",
                              cosmetic=word_cosmetic(len(tokens), cfg["paragraph_words"]))
    for formula in doc.math:
        if formula.inline and (len(formula.body.strip()) > cfg["inline_math_chars"]
                               or len(RELATION.findall(formula.body)) >= cfg["inline_relations"]):
            yield doc.finding("inline-math", formula.start, text[formula.start:formula.end], "display this — long inline math or relation chain", cosmetic=True)
    for i, (start, end, level, title) in enumerate(doc.headings):
        if level < 2:
            continue
        following = doc.headings[i+1] if i+1 < len(doc.headings) else (len(text), 0, 0, "")
        if following[2] <= level and (count := len(words(doc.prose[end:following[0]]))) > cfg["section_words"]:
            yield doc.finding("section", start, text[start:following[0]], f"section {title.strip()!r} has {count} words without a subsection (limit {cfg['section_words']})",
                              cosmetic=word_cosmetic(count, cfg["section_words"]))
    yield from sorted((finding for _, finding in doc.disclosures(cfg)), key=lambda finding: finding.offset)
    if include_release:
        yield from release_findings(text, table)


DAGGER_MARK = re.compile(r"†|\\textdagger(?:\{\})?|\\dagger\b")
DAGGER_NOTICE = re.compile(
    r"(?i)(?:a |the )?dagger(?: +\(†\))? +(marks|denotes|indicates) +"
    r"[^.!?\n]{0,85}(?:unchecked|not (?:been )?(?:machine-)?checked|outside the checked (?:proof|argument))[^.!?\n]*[.!?]"
)


def first_dagger_notice(text):
    """Locate the first reader-facing mark and its optional short explanation."""
    from run_pipeline import paragraphs as paragraph_ranges
    doc = Manuscript(text)
    visibility = FOOTNOTE_DEFINITION.sub(lambda m: mask(m[0]), doc.visible)
    visibility = DAGGER_NOTICE.sub(lambda m: mask(m[0]), visibility)
    mark = DAGGER_MARK.search(visibility)
    if mark is None:
        return doc, -1, None
    first = mark.start()
    para = next(((a, b) for a, b in paragraph_ranges(text) if a <= first < b), (first, first + 1))
    a, b = para
    if b - first > 360:
        b = first + 360
    if (m := DAGGER_NOTICE.search(text, max(a, first - 160), b)) and len(words(m[0])) <= 24:
        return doc, first, m.span()
    if footnote := re.match(r"\s*\\footnote\{([^{}]+)\}", text[mark.end():]):
        if DAGGER_NOTICE.fullmatch(footnote[1].strip()) and len(words(footnote[1])) <= 24:
            return doc, first, (mark.end() + footnote.start(), mark.end() + footnote.end())
    if link := re.match(r"\s*\[\^([^\]\n]+)\]", text[mark.end():]):
        if footnote := re.search(r"(?m)^ {0,3}\[\^" + re.escape(link[1]) + r"\]:[ \t]*(.+)$", text):
            if DAGGER_NOTICE.fullmatch(footnote[1].strip()) and len(words(footnote[1])) <= 24:
                return doc, first, footnote.span()
    return doc, first, None


def paper_convention_findings(text, table):
    if table.get(SOURCES_ONLY_DAGGERS):
        doc = Manuscript(text)
        uncited_only = table.get(UNCITED_ONLY_DAGGERS, False)
        yield from early_dagger_findings(doc, uncited_only=uncited_only)
        yield from example_dagger_findings(doc, uncited_only=uncited_only)
        yield from proof_end_findings(doc)
    elif table.get(FIRST_DAGGER) and not latex_source(text):
        doc, first, notice = first_dagger_notice(text)
        if first >= 0 and notice is None:
            yield doc.finding("first-dagger", first, "†",
                              "explain the dagger at first use in one short sentence or a linked footnote")


def named_sections(doc):
    from run_pipeline import HEADING_NUMBER

    headers = doc.headings
    if latex_source(doc.text):
        headers = [(m.start(), m.end(), 2 + m[1].count("sub"), m[2]) for m in
                   re.finditer(r"\\((?:sub)*section)\*?\{([^{}]+)\}", doc.visible)]
    for i, (start, body, level, title) in enumerate(headers):
        name = HEADING_NUMBER.sub("", title.strip().strip("*_ ")).strip("*_ ").casefold()
        end = next((pos for pos, _, depth, _ in headers[i+1:] if depth <= level), len(doc.text))
        yield start, body, end, name, level


DAGGER_MEANING = re.compile(
    rf"(?:\bdagger\b|{DAGGER_MARK.pattern})[^.!?]*\b(?:marks|denotes|indicates|identifies|means)\b"
    r"[^.!?]*\b(?:other work|literature|(?:other|external|published|cited) sources?)\b", re.I)
INFORMAL_EXAMPLES = re.compile(r"\b(?:examples?\b[^.!?]*\binformal|informal\b[^.!?]*\bexamples?)\b", re.I)
CITATION_MEANING = re.compile(r"\b(?:citations?|cites?|citing|cited (?:claims?|sentences?|sources?|work))\b", re.I)


def early_dagger_notice(doc, *, uncited_only=False):
    from run_pipeline import REFERENCE_HEADING, paragraphs

    sections = list(named_sections(doc))
    # A lone level-one heading above lower-level sections serves as the title.
    if len(sections) > 1 and sections[0][4] == 1 and all(row[4] > 1 for row in sections[1:]):
        sections = sections[1:]
    notation = next((row for row in sections if row[3] == "notation"), None)
    first = next((row for row in sections if row[3] not in PROVENANCE_SECTIONS
                  and not REFERENCE_HEADING.match(row[3]) and row[3] != "abstract"), None)
    section = notation or first
    start, body, end, _, _ = section or (0, 0, len(doc.text), "", 0)
    if section is None:
        body = next((stop for pos, stop, _, _ in doc.headings if pos == 0), 0)
        end = next((row[0] for row in sections if row[0] >= body), end)
    spans = [(body + a, body + b) for a, b in paragraphs(doc.visible[body:end])
             if doc.visible[body + a:body + b].strip()]
    has_dagger = uncited_only and DAGGER_MARK.search(doc.visible)
    for a, b in (spans if notation else spans[-1:]):
        passage = " ".join(doc.visible[a:b].split())
        explains_dagger = DAGGER_MEANING.search(passage)
        explains_sources = (CITATION_MEANING.search(passage) and (explains_dagger or not has_dagger)
                            if uncited_only else explains_dagger)
        if (len(words(passage)) <= 75
                and explains_sources
                and INFORMAL_EXAMPLES.search(passage)):
            return start, (a, b)
    return start, None


def early_dagger_findings(doc, *, uncited_only=False):
    start, notice = early_dagger_notice(doc, uncited_only=uncited_only)
    if notice is None:
        explanation = ("Explain cited claims, any dagger used, and the scope of informal examples, "
                       if uncited_only else "Explain the source-only dagger and the scope of informal examples, ")
        yield doc.finding("dagger-notice", start, doc.text[start:].split("\n", 1)[0],
                          explanation + "illustrations "
                          "and motivation in one short paragraph in Notation or at the end of the first section.")
        return
    closing = next((row for row in named_sections(doc) if row[3] == "sources and checking"), None)
    early_section = next((row[3] for row in named_sections(doc) if row[0] == start), "")
    back_reference = r"notation|(?:first|opening) section|earlier explanation|convention (?:above|introduced)|explained (?:above|earlier)"
    if early_section:
        back_reference += r"|(?:in|under) (?:the )?" + re.escape(early_section)
    if closing is None or not re.search(
            rf"\b(?:{back_reference})\b", " ".join(doc.visible[closing[1]:closing[2]].split()), re.I):
        start = closing[0] if closing else notice[0]
        explanation = "early explanation" if uncited_only else "early dagger explanation"
        yield doc.finding("dagger-notice", start, doc.text[start:].split("\n", 1)[0],
                          f"Give the full scope in Sources and checking and refer back to the {explanation}.")


INFORMAL_LABEL = r"(?:(?:worked |degenerate )?(?:example|illustration)|motivation|failed shortcut)"
INFORMAL_DAGGER = re.compile(
    rf"(?im)^[ \t]*(?:>[ \t]*)?(?:#{{1,6}}[ \t]+|[*_]+|\\(?:textbf|textit|emph|paragraph)\*?\{{)?"
    rf"(?P<prefix>{DAGGER_MARK.pattern})?[ \t]*{INFORMAL_LABEL}\b"
    rf"(?:[ \t]+[A-Z]?\d+(?:\.\d+)*)?[ \t.:*_}}]*(?P<suffix>{DAGGER_MARK.pattern})?")


def example_dagger_findings(doc, *, uncited_only=False):
    message = ("Remove the dagger from this informal label." if uncited_only
               else "Attach the dagger to the claim from other work. Leave the informal label unmarked.")
    for match in INFORMAL_DAGGER.finditer(doc.visible):
        for position in ("prefix", "suffix"):
            if match[position]:
                yield doc.finding("example-dagger", match.start(position), match[position], message)


PROOF_OPEN = re.compile(
    r"(?im)^ {0,3}(?:(?P<em>\*{1,2}|_{1,2})proof(?: of [^\n*_]+)?[.:]?(?P=em)"
    r"|\\(?:textbf|textit|emph|paragraph)\*?\{proof(?: of [^}\n]+)?[.:]?\})")
PROOF_TITLE = re.compile(r"proof(?: of .+)?[.:]?", re.I)
MD_QED = re.compile(r"∎(?=[ \t]*\r?$)", re.M)
TEX_QED_MARK = r"(?:\\qed(?:symbol)?\b(?:\{\})?|∎)"
TEX_QED = re.compile(TEX_QED_MARK + r"(?=[ \t]*(?:\r?$|\\par\b|\\end\{document\}))", re.M)
TEX_EXTRA_QED = re.compile(TEX_QED_MARK + "|□")
TEX_PROOF_END = re.compile(r"\\(?:begin|end)\{proof\}")


def proof_ends(doc):
    """Yield each visible proof opener and the mark or environment that closes it."""
    latex = latex_source(doc.text)
    environments = list(TEX_PROOF_END.finditer(doc.visible)) if latex else []
    explicit = [(m.start(), m[0].startswith(r"\begin"), "environment") for m in environments]
    openers = [(m.start(), True, "prose") for m in PROOF_OPEN.finditer(doc.visible)]
    openers.extend((start, True, "prose") for start, _, _, title in doc.headings
                   if PROOF_TITLE.fullmatch(title.strip().strip("*_").strip()))
    # Subheadings may divide a long proof. A new major section or statement closes its span.
    major = min((depth for _, _, depth, _ in doc.headings if depth >= 2), default=1)
    boundaries = [(start, False, "boundary") for start, _, depth, _ in doc.headings if depth <= major]
    for match in re.finditer(r"(?m)^[ \t]*(?:>[ \t]*)?(?=\*\*|__)", doc.visible):
        if RESULT_LEAD.match(doc.visible, match.start()):
            boundaries.append((match.start(), False, "boundary"))
    boundaries.extend((m.start(), False, "boundary") for m in TEX_RESULT.finditer(doc.visible))
    marks = [(m.start(), False, "square") for m in (TEX_QED if latex else MD_QED).finditer(doc.visible)]
    opened = None
    for offset, starts, kind in sorted({*explicit, *openers, *boundaries, *marks}):
        if opened:
            start, mode = opened
            if mode == "environment" and kind != "environment":
                continue
            matched = not starts and (kind == "environment" if mode == "environment" else kind == "square")
            yield start, offset if matched else None
            opened = None
            if matched:
                continue
        if starts:
            opened = offset, kind
        elif kind == "square":
            # An argument may have an implicit opening, for example under a
            # subsection describing the second part of a proposition.
            yield offset, offset
    if opened:
        yield opened[0], None


def proof_end_findings(doc):
    own_line = None
    latex = latex_source(doc.text)
    if latex:
        # amsthm supplies the square itself. \qedhere only positions that square.
        visible = markup(doc.text)
        square_formulas = [formula for formula in doc.math if formula.body.strip() in {r"\square", r"\blacksquare"}]
        for proof in TEX_PROOF.finditer(doc.visible):
            body_start, body_end = proof.span(1)
            marks = [(mark.start(), mark[0]) for mark in TEX_EXTRA_QED.finditer(visible, body_start, body_end)]
            marks.extend((formula.start, doc.text[formula.start:formula.end]) for formula in square_formulas
                         if body_start <= formula.start < body_end)
            for offset, mark in sorted(marks):
                yield doc.finding("proof-end", offset, mark,
                                  "Remove this extra QED mark. The proof environment supplies the square.")
    for start, end in proof_ends(doc):
        if end is None:
            yield doc.finding("proof-end", start, doc.text[start:].split("\n", 1)[0],
                              "End this proof with a QED square (∎ in Markdown, a proof environment or "
                              r"\qedsymbol in TeX).")
        elif not latex:
            separate = not doc.visible[doc.visible.rfind("\n", 0, end) + 1:end].strip()
            if own_line is not None and own_line != separate:
                yield doc.finding("proof-end", end, "∎", "Place proof squares consistently within the manuscript.")
            own_line = separate if own_line is None else own_line


def candidate_findings(text, table, *, legacy_concordance=False):
    """The admission checks shared by the draft gate and review preflight."""
    yield from checking_sections(text)
    yield from formal_language(text, table, draft=True)
    yield from worked_examples(text, table)
    yield from paper_convention_findings(text, table)
    yield from (row for row in check(text, table, include_release=False, legacy_concordance=legacy_concordance)
                if row.check != "inline-math")


def generated_ranges(doc):
    """Spans of sections the pipeline regenerates, which no repair can reshape."""
    for i, (start, _, level, title) in enumerate(doc.headings):
        if title.casefold().strip() == "citation note":
            yield start, next((pos for pos, _, depth, _ in doc.headings[i+1:] if depth <= level), len(doc.text))


def growth(before, after, table=None, *, legacy_concordance=False):
    """Reject new overlong paragraphs and growth in protected passages."""
    cfg = limits(table)
    old = Manuscript(before, legacy_concordance=legacy_concordance)
    new = Manuscript(after, legacy_concordance=legacy_concordance)
    # The citation note is re-emitted from the ledger on every run, so its one
    # tight list is never a repair's growth. freehand_lines exempts it as well.
    generated = list(generated_ranges(new))
    old_text = [" ".join(before[a:b].split()) for a, b, _ in old.paragraphs]
    new_text = [" ".join(after[a:b].split()) for a, b, _ in new.paragraphs]
    # Pair remaining adjacent paragraphs to distinguish shrinking an existing
    # over-limit paragraph from raising a paragraph above the limit.
    edits = SequenceMatcher(None, old_text, new_text, autojunk=False).get_opcodes()
    removed = Counter(old_text[i] for tag, a, b, _, _ in edits if tag != "equal" for i in range(a, b))
    for tag, a, b, c, d in edits:
        if tag == "equal":
            continue
        for i in range(c, d):
            if removed[new_text[i]]:
                removed[new_text[i]] -= 1
                continue
            start, end, tokens = new.paragraphs[i]
            if len(tokens) <= cfg["paragraph_words"] or any(a <= start < b for a, b in (*generated, *new.required_passages)):
                continue
            original = a+i-c
            if (b-a == d-c and len(old.paragraphs[original][2]) >= len(tokens)
                    and SequenceMatcher(None, old.paragraphs[original][2], tokens, autojunk=False).ratio() >= .6):
                continue
            yield new.finding("paragraph-growth", start, after[start:end],
                              f"repair grows a paragraph to {len(tokens)} words; use a new paragraph or a footnote",
                              cosmetic=word_cosmetic(len(tokens), cfg["paragraph_words"]))
    start, end = new.abstract_start, new.abstract_end
    count = len(words(new.prose[start:end]))
    if count > cfg["abstract_words"] and count > len(words(old.prose[old.abstract_start:old.abstract_end])):
        yield new.finding("abstract-growth", start, after[start:end],
                          f"repair grows the abstract to {count} words; use a new paragraph or Sources and checking",
                          cosmetic=word_cosmetic(count, cfg["abstract_words"]))
    old_sentences = [sentence for _, sentence in old.abstract_sentences()]
    new_sentences = [sentence for _, sentence in new.abstract_sentences()]
    changes = SequenceMatcher(None, old_sentences, new_sentences, autojunk=False).get_opcodes()
    added = sum(max(0, (d-c) - (b-a)) for _, a, b, c, d in changes)
    if added > cfg["abstract_added_sentences"]:
        yield new.finding("abstract-sentences", start, after[start:end],
                          f"repair adds {added} sentences to the abstract; use a new paragraph or Sources and checking")
    old_disclosures = Counter((scope, f.passage) for scope, f in old.disclosures(cfg))
    for scope, finding in new.disclosures(cfg):
        key = scope, finding.passage
        if old_disclosures[key]:
            old_disclosures[key] -= 1
        else:
            yield Finding("disclosure-growth", finding.line, finding.passage,
                          "repair adds a checking disclosure; use the closing Sources and checking section")


def substantive(findings, run, stage):
    for finding in findings:
        if finding.cosmetic:
            decide(run, stage, "cosmetic", finding.id, f"Line {finding.line}. {finding.message}")
        else:
            yield finding
