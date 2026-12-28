"""Check hard rewrite invariants and prepare possible losses for human-style review."""

from collections import Counter
from dataclasses import dataclass
import re

from manuscript_layout import formulas, markup
from post_gate import name_tokens
from run_pipeline import REWRITE_CANDIDATES as CANDIDATES
from statement_invariance import (QUOTE_PREFIX, formula_parts, markdown_statement_spans, mask_spans,
                                  normalize_math, normalize_statement, statement_body, statement_paragraph_ends,
                                  unmatched_statements, unquote)

DISPLAY_LAYOUT = re.compile(r"\\(?:begin|end)\{(?:aligned|alignedat|gathered|split)\}")
DISPLAY_BREAK = re.compile(r"\\\\(?:\[[^]\n]+\])?")
MATRIX = re.compile(r"(\\begin\{(?P<env>[pbBvV]?matrix|smallmatrix|array|cases)\}.*?"
                    r"\\end\{(?P=env)\})", re.S)
AUDIT_LINE = re.compile(r"(?i)^Loss (R\d+):\s*(PRESENT|SUPERSEDED|LOST)\s*\|\s*(\S.*)$")


@dataclass(frozen=True)
class RewriteCheck:
    errors: tuple[str, ...]
    statement_repairs: tuple[tuple[int, int, str], ...]


BOLD_NAME = re.compile(r"\*\*(?P<name>[^*\n]+)\*\*")
DEFINE_TAIL = re.compile(r"[ \t]*(?:(?:over|on|of|for)\b[^.!?\n*]{0,65}?[ \t]+)?"
                         r"(?:is|are|means|denotes|if|has|assigns|compares)\b", re.I)
PLAIN_DEFINITION = re.compile(
    r"(?im)(?:^|[.!?][ \t]+)[ \t]*(?:a|an) (?P<name>[a-z][\w-]*(?: [a-z][\w-]*){0,3}) "
    r"is (?:a|an) (?:(?:ordered|unordered|finite|nonnegative) )?"
    r"(?:pair|tuple|set|function|map|sequence|family|relation|operator)\b"
    r"(?! of (?:such|these|those)\b)"
)
SYMBOL_LEAD = re.compile(r"\b(?:define|write|put|set)\s*$", re.I)
SYMBOL_TAIL = re.compile(r"\s*(?:as|by|for|to denote)\b", re.I)


def definitions(text):
    visible = markup(text)
    math = list(formulas(visible))
    prose = mask_spans(visible, math)
    for match in BOLD_NAME.finditer(prose):
        name = match["name"].strip()
        if name.endswith((":", ".")) or not DEFINE_TAIL.match(prose, match.end()):
            continue
        name = re.sub(r"\s+(?:over|on|of(?: size)?|for)$", "", name).strip()
        if name:
            yield ("name", name_tokens(name)), name, match.start(), ()
    for match in PLAIN_DEFINITION.finditer(prose):
        name = match["name"]
        yield ("name", name_tokens(name)), name, match.start("name"), ()
    for span in math:
        if not span.inline or not SYMBOL_LEAD.search(prose[max(0, span.start - 18):span.start]):
            continue
        name, equal, value = span.body.partition("=")
        if not equal and not SYMBOL_TAIL.match(prose, span.end):
            continue
        # A function can be introduced with its argument written explicitly
        # or suppressed. Keep the symbol and subscript as the identifier.
        name = name.split("(", 1)[0].strip()
        if name:
            yield ("symbol", normalize_math(name)), name, span.start, normalize_math(value)


def statements(text):
    visible = markup(text)
    math = list(formulas(visible))
    return list(markdown_statement_spans(text, mask_spans(visible, math), math))


def display_style(text):
    parts = []
    offset = 0
    for matrix in MATRIX.finditer(text):
        parts.append(DISPLAY_BREAK.sub(" ", text[offset:matrix.start()]))
        parts.append(DISPLAY_BREAK.sub(lambda _: r"\cr ", matrix[0]).replace("&", r"\amp "))
        offset = matrix.end()
    parts.append(DISPLAY_BREAK.sub(" ", text[offset:]))
    text = DISPLAY_LAYOUT.sub(" ", "".join(parts))
    return re.sub(r"\\(?:tfrac|dfrac)\b", r"\\frac", text)


def rewrite_statement_tokens(body):
    tokens = normalize_statement(display_style(body))
    # The same expressions can share a display after reflow. Preserve math
    # and prose in order without depending on the number of delimiters.
    return tuple(part for token in tokens for part in
                 (tuple(("math", atom) for atom in token[6:-1].split())
                  if token.startswith("<math ") else (("prose", token),)))


def math_rows(text):
    visible = QUOTE_PREFIX.sub(lambda m: " " * len(m[0]), markup(text))
    for span in formulas(visible):
        # Row boundaries and numbering are presentation. Keep separators
        # between mathematical expressions and rejoin wrapped display rows.
        tokens = tuple(token for part, is_math in formula_parts(display_style(span.body))
                       if is_math for token in part.split())
        if tokens:
            yield span, tokens


def contains(tokens, part):
    return any(tokens[i:i + len(part)] == part
               for i, value in enumerate(tokens) if value == part[0])


def check_rewrite(before, after):
    old, new = statements(before), statements(after)
    old_counts = Counter(row.key for row in old)
    new_counts = Counter(row.key for row in new)
    peers = {row.key: row for row in new if new_counts[row.key] == 1}
    errors, repairs = [], []
    for key in old_counts:
        expected = [statement_body(unquote(before[row.body_start:row.end]), rewrite_statement_tokens)
                    for row in old if row.key == key]
        received = [statement_body(unquote(after[row.body_start:row.end]), rewrite_statement_tokens,
                                   unquoted=not row.quoted) for row in new if row.key == key]
        if not unmatched_statements(expected, received)[0]:
            continue
        errors.append(f"Statement {key} changed or is missing")
        if old_counts[key] == new_counts[key] == 1:
            row = next(row for row in old if row.key == key)
            peer = peers[key]
            end = peer.end
            old_breaks = list(statement_paragraph_ends(unquote(before[row.body_start:row.end])))
            if not peer.quoted:
                # A multi-paragraph run-in statement has no reliable replacement
                # boundary after a substantive edit. Let the writer repair it.
                if old_breaks:
                    continue
                offset = next(statement_paragraph_ends(after[peer.body_start:peer.end]), end - peer.body_start)
                end = peer.body_start + offset
            elif len(list(statement_paragraph_ends(unquote(after[peer.body_start:peer.end])))) != len(old_breaks):
                continue
            repairs.append((peer.start, end, before[row.start:row.end]))

    fresh_definitions = list(definitions(after))
    new_definitions = {key for key, _, _, _ in fresh_definitions}
    new_values = {value for _, _, _, value in fresh_definitions if value}
    new_equations = set()
    for span in formulas(markup(after)):
        name, equal, value = span.body.partition("=")
        if equal:
            new_equations.add((normalize_math(name.split("(", 1)[0].strip()), normalize_math(value)))
    new_names = [term for (kind, term), _, _, _ in fresh_definitions if kind == "name"]
    visible = markup(after)
    printed = " ".join(mask_spans(visible, list(formulas(visible))).replace("*", "").split())
    plain_names = {name_tokens(m["name"]) for m in PLAIN_DEFINITION.finditer(before)}
    displays = [tokens for _, tokens in math_rows(after)]
    for key, name, start, value in definitions(before):
        if (key in new_definitions or value in new_values
                or key[0] == "symbol" and (key[1], value) in new_equations):
            continue
        if key[0] == "name":
            # Permit unmarked and run-in formulations with a defining verb.
            term = re.escape(name)
            defining = (rf"(?i)\b(?:a|an) {term}(?![\w-]) (?:is|are|takes|means|denotes|has|if)\b"
                        rf"|\b(?:call|define|term)\b[^.!?]{{0,160}}(?<!\w){term}(?![\w-])")
            if key[1] not in plain_names and (re.search(defining, printed)
                    or any(term[-len(key[1]):] == key[1] for term in new_names)):
                continue
        errors.append(f"Missing definition of {name!r} at line {before.count(chr(10), 0, start) + 1}")
    for span, tokens in math_rows(before):
        if not span.inline and not any(contains(display, tokens) for display in displays):
            old_text = before[span.start:span.end]
            errors.append(f"Displayed formula missing at line {before.count(chr(10), 0, span.start) + 1}: {old_text}")
    return RewriteCheck(tuple(dict.fromkeys(errors)), tuple(repairs))


def loss_candidates(before, after):
    from run_pipeline import draft_sentences, mask_reference_sections
    from claimcheck import table_rows

    before, after = map(mask_reference_sections, (before, after))
    # A verbatim sentence or formula can move anywhere. Exact matching is
    # only a way to propose candidates. The audit decides whether meaning was lost.
    new_text = " " + " ".join(unquote(markup(after)).split()) + " "
    new_sentences = {text for text, _, _ in draft_sentences(after)}
    sentences = [(first, last, "prose", text) for text, first, last in draft_sentences(before)
                 if re.search(r"\w", text)]
    old_rows = [(1 + before.count("\n", 0, first), 1 + before.count("\n", 0, end - 1),
                 "table row", before[first:end]) for first, end in table_rows(before)]
    new_rows = {" ".join(after[first:end].split()) for first, end in table_rows(after)}
    math = [tokens for _, tokens in math_rows(after)]
    old_inline = [(1 + before.count("\n", 0, span.start), 1 + before.count("\n", 0, span.end),
                   "inline formula", before[span.start:span.end], tokens)
                  for span, tokens in math_rows(before) if span.inline]
    rows, seen = [], set()
    for i, (first, last, kind, old, *key) in enumerate([*sentences, *old_inline, *old_rows], 1):
        if (kind, old) in seen:
            continue
        seen.add((kind, old))
        if key:
            if any(contains(tokens, key[0]) for tokens in math):
                continue
        elif kind == "table row" and " ".join(old.split()) in new_rows:
            continue
        elif old in new_sentences or " " + " ".join(unquote(markup(old)).split()) + " " in new_text:
            continue
        rows.append(dict(id=f"R{i}", first=first, last=last, kind=kind, old=old))
    return rows


def audit_ruling(line):
    line = re.sub(r"^\s*(?:[-+*]\s+|\d+[.)]\s+)?", "", line).strip()
    line = re.sub(r"\*\*([^*]+)\*\*|__([^_]+)__", lambda m: m[1] or m[2], line)
    if match := AUDIT_LINE.fullmatch(line):
        ident, verdict, reason = match.groups()
        return ident.upper(), verdict.upper(), reason
    return None


def audit_verdicts(report):
    from run_pipeline import gate_prose_lines

    rows = {}
    for line in gate_prose_lines(report):
        if line and (ruling := audit_ruling(line)):
            ident, verdict, reason = ruling
            row = verdict, reason
            rows[ident] = ("UNRESOLVED", "Audit supplied conflicting dispositions.") if (
                ident in rows and rows[ident] != row) else row
    return rows
