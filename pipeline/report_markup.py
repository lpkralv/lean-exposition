"""Line-local matching of structural labels in model reports."""

import re
import unicodedata


MAX_REVIEW_TEXT = 65536
HEADING = re.compile(r"^#{1,6}[ \t]+")
# Delimiters must surround text. A list bullet or a multiplication sign is
# significant, as are underscores inside an identifier.
EMPHASIS = re.compile(r"(?<!\w)(\*\*|__|\*|`+)(?=\S)(.+?)(?<=\S)\1(?!\w)")


def report_lead(line):
    """Unwrap a heading or leading label, preserving markup in the text after it."""
    line = line.strip()
    while True:
        line = HEADING.sub("", line)
        match = EMPHASIS.match(line)
        if not match:
            return line
        line = match[2] + line[match.end():]


def report_line(line):
    """Return a matching view of one structural line or table cell."""
    line = report_lead(line)
    while True:
        clean = EMPHASIS.sub(r"\2", line)
        if clean == line:
            return clean
        line = clean


def report_keyword(line):
    """Normalize a standalone value, allowing trailing punctuation and whitespace."""
    line = report_line(line)
    end = len(line)
    while end and (line[end - 1].isspace() or (line[end - 1] not in "?？" and
                                        unicodedata.category(line[end - 1]).startswith("P"))):
        end -= 1
    return line[:end]
