"""Apply anchored Markdown edits while retaining all unedited lines verbatim."""

import re
from model_json import manuscript_edit_error
from text_match import AnchorResolver, same_passage


EDITS = "assembly-edits.json"
ROLE = re.compile(r'^[#*_"“‘ ]*role in the whole proof\b', re.IGNORECASE)
SCOPE = re.compile(r'^[#*_"“‘ ]*scope: what this theorem does not do\b', re.IGNORECASE)
SUPPLY = re.compile(r'^[#*_"“‘ ]*where the hypothesis comes from\b', re.IGNORECASE)
HEADING = re.compile(r"^ {0,3}#{1,6}\s")


def apply_edits(before, edits, step, *, role_spans=(), refused=None, normalized=None):
    if not before.strip() or not isinstance(edits, list):
        raise ValueError("expected a nonempty manuscript and an array of edits")
    lines = before.splitlines(keepends=True)
    offsets = [0]
    for part in lines:
        offsets.append(offsets[-1] + len(part))
    bodies = [line.rstrip("\r\n") for line in lines]
    newline = "\r\n" if lines[0].endswith("\r\n") else "\n"
    changes = []
    insertions = 0
    removed_roles = set()
    for number, edit in enumerate(edits, 1):
        try:
            if not isinstance(edit, dict) or set(edit) not in (
                {"line", "old", "new"}, {"line", "after", "insert"}
            ):
                raise ValueError("each edit needs line and either old/new or after/insert")
            insertion = "after" in edit
            anchor, new = (edit["after"], edit["insert"]) if insertion else (edit["old"], edit["new"])
            line = edit["line"]
            if type(line) is not int or line < 1 or not isinstance(anchor, str) or not anchor.strip() or not isinstance(new, str):
                raise ValueError("expected a positive line number, an exact anchor and Markdown text")
            if insertion and new != new.strip("\n") and normalized:
                normalized(number, f"Normalized blank lines around the insertion at line {line}.")
            match = anchor.split("\n")
            start = line - 1
            end = start + len(match)
            passage = "\n".join(bodies[start:end])
            if end > len(lines) or not same_passage(passage, anchor):
                raise ValueError(AnchorResolver(passage).diagnostic(f"assembly line {line}", anchor, label="anchor does not match"))
            span = (offsets[end] if insertion else offsets[start], offsets[end])
            if error := manuscript_edit_error(before, new, span):
                raise ValueError(error)
            if insertion:
                new = new.strip("\n")
                if not new.strip() or step == "chase":
                    raise ValueError(f"invalid insertion at line {line}")
                if step == "scope" and not (SCOPE.match(new) and sum(bool(ROLE.match(s)) for s in new.splitlines()) <= 1):
                    raise ValueError("scope insertion needs a Scope paragraph and at most one Role paragraph")
                if step == "supply" and not SUPPLY.match(new):
                    raise ValueError("supply insertion needs the hypothesis paragraph")
                # Keep the original line ending and blank lines. Supply an ending
                # for an unterminated anchor and a paragraph break at the splice.
                prefix = newline if lines[end - 1].endswith(("\n", "\r")) else newline * 2
                suffix = newline if end == len(lines) or not bodies[end].strip() else newline * 2
                changes.append((start, end, lines[start:end] + [
                    prefix + new.replace("\n", newline) + suffix
                ], True))
            else:
                if step in {"supply", "skeleton"} or (step == "scope" and (start, end) not in role_spans):
                    raise ValueError(f"replacement is outside the allowed section at line {line}")
                if step == "scope":
                    if new:
                        raise ValueError("move the updated Role paragraph into the Scope insertion")
                    removed_roles.add((start, end))
                replacement = new.replace("\n", newline)
                if replacement and lines[end - 1].endswith(("\n", "\r")):
                    replacement += newline
                changes.append((start, end, [replacement] if replacement else [], False))
            insertions += int(insertion)
        except ValueError as error:
            if refused is None:
                raise
            refused(number, str(error))
    if insertions != (0 if step == "chase" else 1):
        raise ValueError(f"{step} has the wrong number of insertions")
    if step == "scope" and removed_roles != set(role_spans):
        raise ValueError("scope must remove the previous Role paragraph from its old location")

    result = []
    preserved = []
    cursor = 0
    for start, end, replacement, insertion in sorted(changes):
        if start < cursor:
            message = f"overlapping edits at line {start + 1}"
            if step != "chase" or refused is None:
                raise ValueError(message)
            refused(start + 1, message)
            continue
        result.extend(lines[cursor:start])
        result.extend(replacement)
        preserved.extend(lines[cursor:end if insertion else start])
        cursor = end
    result.extend(lines[cursor:])
    preserved.extend(lines[cursor:])
    after = "".join(result)
    # Compare complete lines, including repetitions and empty lines. The final
    # source line may acquire a newline if a paragraph is appended after it.
    remaining = iter(after.splitlines())
    if not all(any(old.rstrip("\r\n") == new for new in remaining) for old in preserved):
        raise ValueError("assembly lost or reordered an unedited manuscript line")
    return after


def legacy_supply_edit(before, report):
    """Use the paragraph and placement from the pre-edit-protocol supply task."""
    lines = before.splitlines()
    scopes = [i for i, line in enumerate(lines) if SCOPE.match(line)]
    roles = [i for i, line in enumerate(lines) if ROLE.match(line)]
    paragraph = report.partition("\n\n")[0].strip()
    if len(scopes) != 1 or len(roles) != 1 or not SUPPLY.match(paragraph) or "\n" in paragraph:
        raise ValueError("legacy supply requires one Scope, Role and hypothesis paragraph")
    scope, = scopes
    role, = roles
    boundary = next((i for i in range(scope + 1, len(lines)) if HEADING.match(lines[i])), len(lines))
    if not scope < role < boundary or role + 1 >= len(lines) or lines[role + 1].strip():
        raise ValueError("legacy supply could not locate the end of the Scope and Role paragraphs")
    return [{"line": role + 1, "after": lines[role], "insert": paragraph}]
