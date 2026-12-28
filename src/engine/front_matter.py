"""Render owner-supplied front matter and check its literal passages."""

from collections import Counter
import re

from run_pipeline import PipelineError

FIELDS = {
    "title", "short_title", "byline", "footnote", "written_by", "companion", "about",
    "source_disclaimer", "part", "proof_author", "proof_phrase", "releasing_author",
    "orcid", "email", "source_title", "date", "source_author", "source_repo_phrase", "commit8",
}
TEMPLATES = ("title", "short_title", "byline", "footnote", "written_by", "companion", "about",
             "source_disclaimer")
INTRO = re.compile(r"(?im)^## Introduction[ \t]*$")


def render(table, lean_root):
    if table is None:
        return None
    if not isinstance(table, dict) or table.keys() != FIELDS or any(
            not isinstance(value, str) or not value.strip() or len(value.splitlines()) != 1
            for value in table.values()):
        raise PipelineError("[front_matter] requires nonempty single-line values for " + ", ".join(sorted(FIELDS)))
    try:
        return {name: table[name].format_map(table | {"lean_root": lean_root}) for name in TEMPLATES}
    except (KeyError, ValueError, IndexError, AttributeError) as error:
        raise PipelineError(f"Invalid [front_matter] template: {error}") from error


def heading(fields):
    return "\n\n".join((
        "# " + fields["title"],
        "<!-- Short title: " + fields["short_title"] + " -->",
        fields["byline"] + "[^releasing-author]",
        "[^releasing-author]: " + fields["footnote"],
        fields["written_by"],
        fields["companion"],
        "**About this document.** " + fields["about"],
    ))


def require(fields, source):
    if not fields:
        return
    from run_pipeline import NON_PROSE_BLOCK_PATTERN
    # The short title is Markdown metadata. Every other line must also be
    # present in the visible manuscript, outside comments and code fences.
    whole = Counter(source.splitlines())
    visible = Counter(re.sub(NON_PROSE_BLOCK_PATTERN, "", source, flags=re.M | re.S).splitlines())
    for line in (*heading(fields).splitlines(), fields["source_disclaimer"]):
        if line and (whole if line.startswith("<!-- Short title: ") else visible)[line] != 1:
            raise PipelineError(f"Protected front matter changed or missing: {line[:90]}")
    from manuscript_layout import abstract_range, headings
    headers = list(headings(source))
    _, abstract_end = abstract_range(source, headers)
    intro = INTRO.search(source)
    following = source[intro.end():].lstrip() if intro else ""
    # Heading-style abstracts end at the next heading. An immediately following
    # disclaimer is unambiguous for inline abstracts or under Introduction.
    if not (following.startswith(fields["source_disclaimer"]) or
            (abstract_end and source[abstract_end:].lstrip().startswith(fields["source_disclaimer"]))):
        raise PipelineError("Place the protected source disclaimer after the abstract or at the start of the introduction")
    if heading(fields) not in source or (abstract_end and source.index(heading(fields)) > abstract_end):
        raise PipelineError("Protected front matter must remain together in the manuscript header")


def latex(fields):
    from run_pipeline import PAPER_MARKDOWN, pandoc_markup

    def convert(value):
        return " ".join(pandoc_markup(value, PAPER_MARKDOWN, "latex").split())

    return {
        "title": r"\title[" + convert(fields["short_title"]) + "]{" + convert(fields["title"]) + "}",
        "byline": r"\author{" + convert(fields["byline"]) + "}",
        "footnote": r"\thanks{" + convert(fields["footnote"]) + "}",
        "written_by": convert(fields["written_by"]),
        "companion": convert(fields["companion"]),
        "about": convert("**About this document.** " + fields["about"]),
        "source_disclaimer": convert(fields["source_disclaimer"]),
    }


def layout_instructions(fields):
    if not fields:
        return ""
    snippets = latex(fields)
    return ("\n## Fixed front matter\n\nCopy each line below verbatim. Put the title, author and "
            "thanks in the title metadata. Load hyperref for the contact links. "
            "Put the next three lines between the title and abstract "
            "in the rendered document, each in its own paragraph. Put the last line immediately "
            "after the abstract or as the first paragraph of the introduction.\n\n"
            + "\n\n".join(snippets.values()) + "\n")


def require_latex(fields, source):
    if not fields:
        return
    from run_pipeline import LATEX_NON_PROSE
    visible = Counter(LATEX_NON_PROSE.sub("", source).splitlines())
    snippets = latex(fields)
    for name, line in snippets.items():
        if visible[line] != 1:
            raise PipelineError(f"Protected front matter changed or missing in layout: {name}")
    before_abstract = source.partition(r"\begin{abstract}")[0]
    after_abstract = source.partition(r"\end{abstract}")[2]
    disclaimer = re.escape(snippets["source_disclaimer"])
    intro = re.search(r"(?m)^\\section\*?\{Introduction\}[^\n]*\n\s*" + disclaimer, after_abstract)
    # amsart prints the abstract through \maketitle.
    after_abstract = re.sub(r"^\s*\\maketitle\b", "", after_abstract)
    if (not all(line in before_abstract for key, line in snippets.items() if key != "source_disclaimer")
            or not (after_abstract.lstrip().startswith(snippets["source_disclaimer"]) or intro)):
        raise PipelineError("Place the protected LaTeX front matter in the title and the source disclaimer after the abstract or at the start of the introduction")


def without_lines(source, protected):
    """Mask fixed lines when comparing the mathematical body across formats."""
    return "".join("\n" if line.rstrip("\r\n") in protected else line
                   for line in source.splitlines(keepends=True))


def protected_lines(fields):
    if not fields:
        return set()
    return set(heading(fields).splitlines()) - {""} | {fields["source_disclaimer"]}


def citation_text(source, fields):
    protected = protected_lines(fields)
    return "".join(" " * len(line.rstrip("\r\n")) + line[len(line.rstrip("\r\n")):]
                   if line.rstrip("\r\n") in protected else line
                   for line in source.splitlines(keepends=True))
