"""Compare protected manuscript content across Markdown and LaTeX layouts."""

from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
import re
import unicodedata

from layout_tex import command_arguments, expand, group, preamble_macros
from manuscript_layout import (ENVIRONMENT, PROOF, STATEMENT_KIND, formulas, headings, latex_source,
                               markup, mask)
from run_pipeline import INLINE_CODE, LATEX_NON_PROSE, MARKDOWN_LINK_TARGET, MARKDOWN_NON_PROSE


SYMBOLS = {
    "≤": "le", "≥": "ge", "≠": "ne", "≈": "approx", "≡": "equiv", "∼": "sim",
    "≃": "simeq", "≅": "cong", "∈": "in", "∉": "notin", "⊂": "subset",
    "⊆": "subseteq", "⊃": "supset", "⊇": "supseteq", "⊊": "subsetneq",
    "⊋": "supsetneq", "∅": "emptyset", "∞": "infty", "∀": "forall", "∃": "exists",
    "×": "times", "·": "cdot", "⋅": "cdot", "±": "pm", "∓": "mp", "∑": "sum",
    "∏": "prod", "√": "sqrt", "→": "to", "←": "leftarrow", "↦": "mapsto",
    "⇒": "Rightarrow", "⇔": "Leftrightarrow", "↔": "leftrightarrow",
    "∪": "cup", "∩": "cap", "∖": "setminus", "∧": "wedge", "∨": "vee",
    "¬": "neg", "⊕": "oplus", "⊗": "otimes", "∥": "Vert", "‖": "Vert",
    "⟨": "langle", "⟩": "rangle", "…": "ldots", "⋯": "cdots", "∂": "partial",
    "∇": "nabla", "∫": "int", "∣": "mid", "⊥": "perp", "ℓ": "ell",
    "ϵ": "varepsilon", "ϑ": "vartheta", "ϕ": "varphi", "ϖ": "varpi", "ϱ": "varrho", "ϰ": "varkappa",
}
ALIASES = {"leq": "le", "leqslant": "le", "geq": "ge", "geqslant": "ge", "neq": "ne",
           "longrightarrow": "to", "rightarrow": "to", "varnothing": "emptyset",
           "lVert": "Vert", "rVert": "Vert", "|": "Vert", "dots": "ldots"}
STYLE = re.compile(r"\\(?:left|right|middle|[bB]igg?[lrm]?|displaystyle|textstyle|"
                   r"scriptstyle|scriptscriptstyle|quad|qquad|enspace|thinspace|medspace)(?![A-Za-z])|\\[,!;: ]")
TOKEN = re.compile(r"\\[A-Za-z]+|\\.|[^\s]")
TEX_FORMAT = r"textit|textbf|textsc|textrm|textup|textnormal|emph|texttt|lean|mbox"
LABEL = re.compile(r"\\label\{([^{}]+)\}")
TEX_CITE = re.compile(r"\\(?:[a-zA-Z]*cite[a-zA-Z]*)\*?\s*((?:\[[^\[\]]*\]\s*)*)\{([^{}]+)\}", re.I)
# Printed keyed references, including Pandoc citations and prose locators.
CITE_KEY = r"[A-Za-z0-9][\w.:-]*"
MD_CITE = re.compile(rf"\[(@{CITE_KEY}[^\[\]\n]*|{CITE_KEY}(?:[, :]\s*[^\[\]\n]+|§[^\[\]\n]+)?)\](?!:)")
BARE_CITE = re.compile(r"(?:[A-Z][A-Za-z]*\d+[\w.:-]*|[A-Z][A-Z0-9.-]*|\d+|Mathlib|Lean)\Z")
PINPOINT = re.compile(
    r"(?i)(?:§+|\b(?:pp?\.|pages?|section|sec\.|appendix|definition|lemma|theorem|"
    r"proposition|corollary|chapter|ch\.|figure|fig\.|table|steps?|equation|eq\.))\s*"
    r"(?=[\dA-Z])"
)
LINK_PINPOINT = re.compile(r"https?://[^\s<>{}\[\]()]+#(?:L\d+(?:-L?\d+)?|page=\d+|sec[^\s<>{}\[\]()]*)", re.I)


def symbol(character):
    if character in SYMBOLS:
        return "\\" + SYMBOLS[character] + " "
    name = unicodedata.name(character, "")
    if name.startswith("GREEK ") and " LETTER " in name:
        suffix = name.split(" LETTER ")[1].lower()
        if suffix == "final sigma":
            suffix = "varsigma"
        if "CAPITAL" in name:
            suffix = suffix.capitalize()
        return "\\" + suffix + " "
    if "DOUBLE-STRUCK " in name and len(unicodedata.normalize("NFKC", character)) == 1:
        return r"\mathbb{" + unicodedata.normalize("NFKC", character) + "}"
    if name.startswith(("SUPERSCRIPT ", "SUBSCRIPT ")):
        return ("^" if name.startswith("SUPER") else "_") + unicodedata.normalize("NFKC", character)
    return "-" if character == "−" else character


def normalize_math(body):
    body = "".join(map(symbol, unicodedata.normalize("NFC", body)))
    body = remove_commands(body, r"label|tag")
    body = re.sub(r"\\(?:qedhere|notag|nonumber)\b", "", body)
    body = STYLE.sub(" ", body).replace(r"\Bbbk", r"\mathbb{k}")
    body = re.sub(r"(?<=\\operatorname)\*", "", body)
    # Groups around single script/font arguments are optional in TeX.
    body = re.sub(r"(\^|_|\\(?:mathbb|mathbf|mathcal|mathrm|mathfrak|mathsf|sqrt))\s*\{\s*(\\[A-Za-z]+|[\w+-])\s*\}", r"\1 \2", body)
    tokens = TOKEN.findall(body)
    return tuple("\\" + ALIASES.get(t[1:], t[1:]) if t.startswith("\\") else t
                 for t in tokens if t not in {"&", r"\\"})


def replace_arguments(text, commands, replacement, arity=1, *, optional=False):
    args = list(command_arguments(text, commands, arity, optional=optional))
    end = len(text)
    parts = []
    for start, stop, values in reversed(args):
        if stop <= end:
            parts.extend((text[stop:end], replacement(values)))
            end = start
    return text[:end] + "".join(reversed(parts))


def remove_commands(text, commands):
    return replace_arguments(text, commands, lambda _: "")


def formula_parts(body, *, aligned=False):
    """Separate embedded prose from formula tokens, leaving punctuation in prose."""
    # Strip metadata before splitting text commands, including text inside a tag.
    body = remove_commands(body, r"label|tag")
    body = re.sub(r"\\(?:qedhere|notag|nonumber)\b", "", body)
    if aligned:
        # A new aligned equation normally starts with its left-hand side.
        # Rows that start with the alignment point continue the previous line.
        for row in re.split(r"\\\\(?:\[[^\]]*\])?(?!\s*&)", body):
            yield from formula_parts(row)
        return
    start = 0
    for left, right, (prose,) in command_arguments(body, r"text|mbox"):
        yield from math_and_punctuation(body[start:left])
        yield prose, False
        start = right
    yield from math_and_punctuation(body[start:])


def math_and_punctuation(body):
    tokens = normalize_math(body)
    # A final period/comma/semicolon is sentence punctuation. Keep the dot
    # inside decimal numbers and commas inside tuples or subscripts.
    punctuation = tokens[-1] if tokens and tokens[-1] in {".", ",", ";"} else ""
    if math := tokens[:-1] if punctuation else tokens:
        yield " ".join(math), True
    if punctuation:
        yield punctuation, False


def normalize_pinpoint(text):
    text = text.replace(r"\S", "§").replace(r"\,", " ").replace(r"\-", "").replace("~", " ")
    text = text.replace("–", "-").replace("—", "-").replace("--", "-")
    text = re.sub(r"\bpages?\b|\bpp?(?=\.)\.?", "p.", text, flags=re.I)
    text = re.sub(r"\bsections?\b|\bsec\.", "§", text, flags=re.I)
    return re.sub(r"\s+", "", text).strip(",.;:")


NESTED_CITE = re.compile(r"^(?P<key>[A-Z][A-Za-z]*\d+)\s*,?\s*(?P<where>(?:Exercise|Appendix|§|[IVX]+\.).*)$")
NUMBERED_LOCATOR = re.compile(r"^(?:[IVX]+\.)?\d+(?:\.\d+)*(?:\([\w]+\))*$")
MARKDOWN_HREF = re.compile(r"(\[([^\[\]\n]+)\])(?=\(<?(https?://[^\s)>]+))")
PRINTED_LINK_LOCATOR = re.compile(
    r"(?:§\s*\w|\b(?i:pp?\.|pages?)\s*\d|"
    r"\b(?i:lemma|theorem|proposition|corollary|appendix|definition|section)\s+(?:[A-Z]?\.?\d|[A-Z]\b))"
)
LAYOUT_TEX_NON_PROSE = re.compile(LATEX_NON_PROSE.pattern.replace("thebibliography|", ""),
                                 LATEX_NON_PROSE.flags)


def citation_parts(text, *, latex=False):
    for m in TEX_CITE.finditer(text):
        pinpoint = ", ".join(re.findall(r"\[([^\[\]]+)\]", m[1]))
        for key in m[2].split(","):
            for part in pinpoint.split(";"):
                if normalized := normalize_pinpoint(part):
                    yield key.strip(), normalized
    if not latex or "{[}" in text:
        # Link labels and bracketed citations use the same opening delimiter.
        printed = text.replace("{[}", "[").replace("{]}", "]") if latex else text
        # A Markdown inline footnote opener is not a citation key.
        printed = printed.replace("^[", "  ")
        text_without_labels = MARKDOWN_HREF.sub(lambda m: mask(m[0]), printed)
        for m in MD_CITE.finditer(text_without_labels):
            for piece in re.split(r";\s*(?=@|" + CITE_KEY + r"(?=[,:]|\s*§|$))", m[1]):
                key = re.match(r"@?" + CITE_KEY, piece)
                if not key:
                    continue
                tail = piece[key.end():].strip(" ,:")
                locator, _, attribution = tail.partition(", citing ")
                if (PINPOINT.search(locator) or NUMBERED_LOCATOR.fullmatch(locator)
                        or locator[:1].isdigit() and ("," in piece or piece.startswith("@"))):
                    for part in locator.split(";"):
                        yield key[0].lstrip("@").rstrip(":"), normalize_pinpoint(part)
                if nested := NESTED_CITE.fullmatch(attribution):
                    yield nested["key"], normalize_pinpoint(nested["where"])
    if latex:
        links = ((url, label) for _, _, (url, label) in command_arguments(text, r"href", 2, optional=True))
    else:
        links = ((m[3], m[2]) for m in MARKDOWN_HREF.finditer(text))
    for url, label in links:
        if locator := PRINTED_LINK_LOCATOR.search(label.replace("~", " ")):
            yield unescape_url(url), normalize_pinpoint(label[locator.start():])
    for m in LINK_PINPOINT.finditer(unescape_url(text)):
        url, _, fragment = m[0].partition("#")
        yield url, fragment.rstrip(".,;")


def unescape_url(text):
    return re.sub(r"\\([#_%&])", r"\1", text)


PROSE_TOKEN = re.compile(r"<item>|[\w]+(?:['-][\w]+)*|\\[A-Za-z]+|[^\s]")
PROSE_MARKUP = re.compile(r"(?<!\w)(\*{1,2}|__|`)(?=\S)(.+?)(?<=\S)\1")
PUNCTUATION = str.maketrans({"’": "'", "“": '"', "”": '"', "–": "-", "—": "--"})


def prose_tokens(text):
    text = TEX_CITE.sub("", text)
    text = MARKDOWN_LINK_TARGET.sub("", text)
    text = MD_CITE.sub(lambda m: "" if BARE_CITE.fullmatch(m[1]) or list(citation_parts(m[0])) else m[0], text)
    text = replace_arguments(text, r"href", lambda values: values[1], 2)
    text = replace_arguments(text, TEX_FORMAT, lambda values: values[0])
    text = PROSE_MARKUP.sub(r"\2", text)
    text = text.replace("{[}", "[").replace("{]}", "]").replace(r"\^{}", "^")
    text = re.sub(r"\\(textless|textgreater|textbar|textquotesingle|ldots)(?:\{\}|[ \t]+)?",
                  lambda m: {"textless": "<", "textgreater": ">", "textbar": "|",
                             "textquotesingle": "'", "ldots": "…"}[m[1]], text)
    text = re.sub(r"\\([%&#_{}$])", r"\1", text.replace("~", " ")).translate(PUNCTUATION)
    return PROSE_TOKEN.findall(re.sub(r"\s+([.,;:])", r"\1", text))


def normalize_statement(text):
    text = replace_arguments(text, r"footnote|footnotetext", lambda _: "", optional=True)
    text = remove_commands(re.sub(r"\[\^[^\]\n]+\]", "", text), r"label|tag")
    text = re.sub(r"\\(?:begin|end)\{(?:enumerate|itemize|description)\}(?:\[[^\]]*\])?", "", text)
    text = re.sub(r"(?m)^\s*(?:([0-9]+[.)]|[-+*])\s+)|\\item\b(?:\[([^\]]+)\])?",
                  lambda m: " <item> " + (m[2] or ""), text)
    tokens = []
    end = 0
    for span in formulas(text):
        tokens.extend(prose_tokens(text[end:span.start]))
        for part, math in formula_parts(span.body, aligned=is_aligned(text, span)):
            tokens.extend([f"<math {part}>"] if math else prose_tokens(part))
        end = span.end
    tokens.extend(prose_tokens(text[end:]))
    # A citation immediately after a statement heading often has its own
    # punctuation. After removing the citation, that punctuation is bare.
    start = next((i for i, token in enumerate(tokens) if token not in {".", ",", ";", ":"}), len(tokens))
    return tuple(tokens[start:])


def is_aligned(text, span):
    return text.startswith((r"\begin{align", r"\begin{gather"), span.start)


MARKDOWN_STATEMENT = re.compile(
    rf"(?im)^(?P<quote> {{0,3}}(?:>[ \t]?)+)? {{0,3}}(?:(?P<heading>#{{1,6}})[ \t]+)?"
    rf"(?P<bold>\*\*|__|\*|_)?(?:(?:the|main)[ \t]+(?=theorem\b))?(?P<kind>{STATEMENT_KIND})"
    r"(?:[ \t]+(?P<number>[A-Z]?\d+(?:\.\d+)*|[A-Z]))?(?:[ \t]*\([^\n]*?\))?"
    r"(?:[.:](?!\w)(?P=bold)?|(?P=bold)[.:]?|(?=[ \t]*(?:\n|$)))[ \t]*"
)
LIST_ITEM = re.compile(r"[ \t]*(?:[-+*]|\d+[.)])[ \t]+")


QUOTE_PREFIX = re.compile(r"(?m)^ {0,3}(?:>[ \t]?)+")
QUOTE_END = re.compile(r"(?m)^(?! {0,3}>)")


def unquote(text):
    return QUOTE_PREFIX.sub("", text)


@dataclass(frozen=True)
class MarkdownStatement:
    key: str
    start: int
    body_start: int
    end: int
    quoted: bool


@dataclass(frozen=True)
class StatementBody:
    tokens: tuple
    prefixes: tuple = ()


def statement_paragraph_ends(body):
    """Locate paragraph boundaries outside math in an unquoted statement."""
    math = list(formulas(body))
    for match in re.finditer(r"\r?\n[ \t]*\r?\n", body):
        offset = match.start()
        if body[:offset].strip() and not any(m.start < offset < m.end for m in math):
            yield offset


def statement_body(body, normalize, *, unquoted=False):
    prefixes = tuple(normalize(body[:end]) for end in statement_paragraph_ends(body)) if unquoted else ()
    return StatementBody(normalize(body), prefixes)


def unmatched_statements(old, new, *, allow_old_suffix=False):
    """Use exact matches first, then allow prose beyond an ambiguous Markdown boundary."""
    old, new = list(old), list(new)
    for exact in (True, False):
        missing = []
        for row in old:
            match = next((index for index, peer in enumerate(new) if (
                row.tokens == peer.tokens if exact else row.tokens in peer.prefixes
                or allow_old_suffix and peer.tokens in row.prefixes)), None)
            if match is None:
                missing.append(row)
            else:
                new.pop(match)
        old = missing
    return old, new


PARAGRAPH_END = re.compile(r"\n(?=\S)")
NUMBERED_LIST_ITEM = re.compile(r"(?m)^ {0,3}\d+[.)][ \t]+")


def unquoted_statement_end(text, start, end, math):
    # Plain paragraphs belong to the labelled block up to its next structural
    # boundary. For enumerated conclusions, dedented prose after the list is
    # outside the statement, even when it immediately follows a display.
    item = NUMBERED_LIST_ITEM.search(text, start, end)
    if not item:
        return end
    for boundary in PARAGRAPH_END.finditer(text, item.end(), end):
        following = boundary.end()
        if LIST_ITEM.match(text, following) or any(span.start <= following < span.end
                                                    for span in math if not span.inline):
            continue
        return following
    return end


def markdown_statement_spans(text, visible, math):
    labels = list(MARKDOWN_STATEMENT.finditer(visible))
    starts = [m for m in labels
              if m["number"] or (m["kind"].casefold() == "theorem"
                                  and (m["heading"] != "#" or m["bold"] or m["quote"]))]
    structure = QUOTE_PREFIX.sub(lambda m: mask(m[0]), visible)
    unquoted = QUOTE_PREFIX.sub(lambda m: mask(m[0]), text)
    boundaries = sorted({m.start() for m in labels} | {m.start() for m in PROOF.finditer(structure)}
                        | {start for start, _, _, _ in headings(visible)} | {len(text)})
    quoted_boundaries = [m.start() for m in starts if m["quote"]] + [len(text)]
    for m in starts:
        if m["quote"]:
            end = quoted_boundaries[bisect_right(quoted_boundaries, m.start())]
            if stop := QUOTE_END.search(text, m.end(), end):
                end = stop.start()
        else:
            end = boundaries[bisect_right(boundaries, m.start())]
            end = unquoted_statement_end(unquoted, m.end(), end, math)
        key = " ".join(part for part in (m["kind"].lower(), m["number"]) if part)
        stop = m.end() + len(text[m.end():end].rstrip())
        yield MarkdownStatement(key, m.start(), m.end(), stop, bool(m["quote"]))


def markdown_statements(text, visible, math):
    for row in markdown_statement_spans(text, visible, math):
        yield row.key, row.start, text[row.body_start:row.end]


NEW_THEOREM = re.compile(r"\\newtheorem\s*(?P<star>\*)?\s*\{(?P<env>[\w*-]+)\}"
                         r"(?:\[(?P<counter>[^\]]+)\])?\{(?P<kind>[^{}]+)\}(?:\[(?P<within>[^\]]+)\])?")
CANONICAL_KIND = re.compile(rf"^(?:{STATEMENT_KIND})$", re.I)
STMT_ID = re.compile(r"stmt:(?P<kind>\w+):(?P<number>[\w.]+)\Z")


def latex_statements(text, visible, math):
    declarations = {m["env"]: m for m in NEW_THEOREM.finditer(visible)}
    counts = Counter()
    section = Counter()
    headers = iter(headings(visible))
    heading = next(headers, None)
    events = list(ENVIRONMENT.finditer(visible))
    for index, m in enumerate(events):
        while heading and heading[0] < m.start():
            if heading[2] == 2 and visible.startswith(r"\section{", heading[0]):
                section["section"] += 1
                section["subsection"] = 0
            if heading[2] == 3 and visible.startswith(r"\subsection{", heading[0]):
                section["subsection"] += 1
            heading = next(headers, None)
        if m["side"] != "begin":
            continue
        env = m["env"]
        declaration = declarations.get(env)
        kind = (declaration["kind"] if declaration else env.removesuffix("*")).strip().lower()
        if re.fullmatch(r"(?:the|main)\s+theorem", kind):
            kind = "theorem"
        if not (declaration or CANONICAL_KIND.fullmatch(kind)):
            continue
        title, start = group(text, m.end(), "[") or ("", m.end())
        depth = 1
        end = len(text)
        for event in events[index + 1:]:
            if event["env"] != env:
                continue
            depth += 1 if event["side"] == "begin" else -1
            if not depth:
                end = event.start()
                break
        body = text[start:end]
        if (declaration and declaration["star"]) or env.endswith("*"):
            yield (kind if kind == "theorem" else (kind, title.split(";", 1)[0])), m.start(), body
            continue
        counter = declaration["counter"] or env if declaration else env
        counter_decl = declarations.get(counter)
        within = counter_decl["within"] if counter_decl else None
        prefix = (str(section["section"]), str(section["subsection"])) if within == "subsection" else (
            (str(section["section"]),) if within == "section" else ())
        counts[counter, prefix] += 1
        number = ".".join((*prefix, str(counts[counter, prefix])))
        if (label := LABEL.search(body)) and (explicit := STMT_ID.fullmatch(label[1])):
            if explicit["kind"].lower() == kind:
                number = explicit["number"]
        yield f"{kind} {number}", m.start(), body


@dataclass(frozen=True)
class Difference:
    category: str
    change: str
    before: str = ""
    after: str = ""
    location: str = ""

    @property
    def cosmetic(self):
        # Canonical statement strings represent each formula as one opaque token.
        # A lone terminal period outside that token does not change the statement.
        return (self.category.startswith("statement ") and self.change == "changed"
                and self.before.removesuffix(" .") == self.after.removesuffix(" ."))


def mask_spans(text, spans):
    parts = []
    end = 0
    for span in spans:
        parts.extend((text[end:span.start], mask(text[span.start:span.end])))
        end = span.end
    return "".join(parts) + text[end:]


def passages(text, macros):
    latex = latex_source(text)
    visible = markup(text)
    math = list(formulas(visible))
    structure = mask_spans(visible, math)
    statements = defaultdict(list)
    destinations = []
    entries = ((key, start, body, False) for key, start, body in latex_statements(text, structure, math)) if latex else (
        (row.key, row.start, unquote(text[row.body_start:row.end]), not row.quoted)
        for row in markdown_statement_spans(text, structure, math))
    for key, start, body, unquoted in entries:
        value = statement_body(body, lambda part: normalize_statement(expand(part, macros)), unquoted=unquoted)
        tokens = value.tokens
        if isinstance(key, str):
            statements[key].append(value)
        if (isinstance(key, tuple) and key[0] == "definition"
                or isinstance(key, str) and key.startswith("definition ")):
            description = f"definition {key[1]!r}" if isinstance(key, tuple) else key
            destinations.append((tokens, f"{description} at line {text.count(chr(10), 0, start) + 1}"))

    if latex:
        notes = ((start, body) for start, _, (body,) in
                 command_arguments(visible, r"footnote|footnotetext", optional=True))
    else:
        notes = ((m.start(), m[1]) for m in re.finditer(r"(?m)^ *\[\^[^\]\n]+\]: *(.*(?:\n {4}[^\n]*)*)", text))
    for start, body in notes:
        destinations.append((normalize_statement(expand(body, macros)),
                             f"footnote at line {text.count(chr(10), 0, start) + 1}"))
    return statements, destinations


def inventories(text, macros):
    latex = latex_source(text)
    if latex and (start := re.search(r"\\begin\{document\}", text)):
        text = text[start.end():]
    if not latex:
        # Keep a footnote's actual prose and citations. Ordinary link
        # definitions remain metadata and stay masked.
        text = re.sub(r"(?m)^([ \t]{0,3}\[\^[^]\n]+\]:)[ \t]*", lambda m: mask(m[0]), text)
    cited = (LAYOUT_TEX_NON_PROSE if latex else MARKDOWN_NON_PROSE).sub(lambda m: mask(m[0]), text)
    cited = expand(cited, macros)
    # Preserve math in bibliography entries while masking inline code.
    if not latex:
        cited = QUOTE_PREFIX.sub(lambda m: mask(m[0]), cited)
    math = list(formulas(INLINE_CODE.sub(lambda m: mask(m[0]), cited)))
    math_inventory = [part for span in math
                      for part, is_math in formula_parts(span.body, aligned=is_aligned(cited, span)) if is_math]
    prose = mask_spans(cited, math)
    # A printed Unicode relation in a title can be set in TeX inline math.
    math_inventory.extend(symbol(c).strip() for c in prose if c in "≤≥≠≈≡∈∉⊆⊇")
    cites = defaultdict(list)
    for key, pinpoint in citation_parts(prose, latex=latex):
        cites[key].append(pinpoint)
    return math_inventory, cites


def moved_passages(category, before, after, destinations):
    """Match whole sentences and asides to exact text at a new destination."""
    residual = list(before)
    moves = []
    for target, location in destinations:
        target = tuple(target)
        if not target:
            continue
        if any(after[k:k + len(target)] == target for k in range(len(after) - len(target) + 1)):
            continue
        aside = target[:-1] if target[-1] in {".", "!", "?"} else target
        for start in range(len(residual)):
            end = start + len(target)
            if tuple(residual[start:start+len(aside)+2]) == ("(", *aside, ")"):
                end = start + len(aside) + 2
            elif not (tuple(residual[start:end]) == target
                      and (start == 0 or residual[start-1] in {".", "!", "?"})
                      and target[-1] in {".", "!", "?"}):
                continue
            del residual[start:end]
            moves.append(Difference(category, "moved out of statement", render(target), location=location))
            break
    return tuple(residual), moves


def render(tokens):
    return " ".join(tokens).replace("> ,", ">,").replace("> ;", ">;")



def compare(before, after):
    """Compare numbered statements, formulas and citation pinpoints."""
    def extract(text):
        macros = {}
        if latex_source(text) and (start := re.search(r"\\begin\{document\}", text)):
            macros = preamble_macros(markup(text[:start.start()]))
        return (*passages(text, macros), *inventories(text, macros))

    old, old_destinations, old_math, old_cites = extract(before)
    new, destinations, new_math, new_cites = extract(after)
    old_notes = {tokens for tokens, _ in old_destinations}
    destinations = [(tokens, location) for tokens, location in destinations if tokens not in old_notes]
    moved_destinations = set()
    explicit_target = latex_source(after)
    for key in old:
        if len(old[key]) == len(new[key]) == 1 and unmatched_statements(
                old[key], new[key], allow_old_suffix=explicit_target)[0]:
            residual, moves = moved_passages(f"statement {key}", old[key][0].tokens, new[key][0].tokens, destinations)
            old[key] = [replace(old[key][0], tokens=residual)]
            moved_destinations.update(move.location for move in moves)
            yield from moves
    for key in dict.fromkeys([*old, *new]):
        if not old[key] and any(location.startswith(f"{key} at line ") and location in moved_destinations
                                for _, location in destinations):
            continue
        missing, added = unmatched_statements(old[key], new[key], allow_old_suffix=explicit_target)
        yield from differences(f"statement {key}", (render(row.tokens) for row in missing),
                               (render(row.tokens) for row in added))
    # Outside statements the writer may consolidate repeated formulas or add
    # reminders. Protect the expressions, while statement comparison protects
    # every occurrence and the surrounding hypotheses.
    yield from differences("formula", dict.fromkeys(old_math), dict.fromkeys(new_math))
    for key in dict.fromkeys([*old_cites, *new_cites]):
        yield from differences(f"citation pinpoint {key}", old_cites[key], new_cites[key])


def differences(category, before, after):
    before, after = list(before), list(after)
    common = Counter(before) & Counter(after)

    def unmatched(values):
        remaining = common.copy()
        for value in values:
            if remaining[value]:
                remaining[value] -= 1
            else:
                yield value

    old, new = list(unmatched(before)), list(unmatched(after))
    if len(old) == len(new) == 1:
        yield Difference(category, "changed", old[0], new[0])
        return
    for value in old:
        yield Difference(category, "disappeared", before=value)
    for value in new:
        yield Difference(category, "appeared", after=value)
