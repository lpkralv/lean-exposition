"""Decode JSON supplied by model workers."""

import json
import re


MANUSCRIPT_CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\ud800-\udfff]")


def manuscript_edit_error(source, replacement, span=None):
    """Reject damaged manuscript text before applying a decoded JSON edit."""
    if match := MANUSCRIPT_CONTROL.search(replacement):
        return f"Invalid manuscript text: control character or surrogate U+{ord(match[0]):04X} in JSON text"
    if "\n" not in replacement:
        return None
    from manuscript_layout import formulas, markup

    start, end = (0, len(source)) if span is None else span
    updated = source[:start] + replacement + source[end:]

    def math_linebreaks(text, stop):
        # The regular inline scanner excludes whitespace next to a dollar.
        # Keep offsets while exposing an escaped newline at either edge.
        visible = markup(text).replace("\n", "↩")
        return sum(text[max(start, item.start):min(stop, item.end)].count("\n")
                   for item in formulas(visible) if item.start < stop and start < item.end)

    if math_linebreaks(updated, start + len(replacement)) > math_linebreaks(source, end):
        return "Invalid manuscript text: new newline inside math in JSON text"
    return None


def encodable_reply(value):
    """Keep serializable siblings when a JSON escape decodes to a lone surrogate."""
    try:
        json.dumps(value, ensure_ascii=False).encode("utf-8")
        return value
    except UnicodeEncodeError:
        pass

    def safe_row(row):
        try:
            json.dumps(row, ensure_ascii=False).encode("utf-8")
            return row
        except UnicodeEncodeError:
            # Preserve only identifiers that can themselves be recorded.
            held = {"reply_error": "Invalid UTF-8 string (lone surrogate)"}
            if isinstance(row, dict):
                for key in ("id", "group", "target"):
                    field = row.get(key)
                    if isinstance(field, str) and not re.search(r"[\ud800-\udfff]", field):
                        held[key] = field
            return held

    if isinstance(value, list):
        return [safe_row(row) for row in value]
    if isinstance(value, dict):
        result = value.copy()
        for field in ("findings", "edit_verdicts", "claim_verdicts", "verdicts", "edits"):
            if isinstance(result.get(field), list):
                result[field] = [safe_row(row) for row in result[field]]
        if isinstance(result.get("checks"), dict):
            result["checks"] = {key: safe_row(row) for key, row in result["checks"].items()}
        # An invalid envelope key cannot be attributed to one row.
        json.dumps(result, ensure_ascii=False).encode("utf-8")
        return result
    raise ValueError("Invalid UTF-8 string (lone surrogate)")


def _unique_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _contains_json_fragment(prose, expected_fields):
    if re.search(r'\{\s*"|\[\s*[{"]', prose):
        return True
    decoder = json.JSONDecoder()
    for opener in re.finditer(r"[{\[]", prose):
        try:
            decoder.raw_decode(prose, opener.start())
        except json.JSONDecodeError:
            continue
        return True

    # A truncated row can lose its opening brace but retain a field from the expected schema.
    # Quoted keys count anywhere; a bare key counts only at the start of a line or after { or ,
    # and only when a JSON value follows, so prose such as "Why each verdict:" is not a row.
    fields = re.finditer(r'"([^"\n]+)"\s*:|(?:^|[{,])[ \t]*([\w-]+)\s*:\s*(?=["\[{\d-]|true\b|false\b|null\b)',
                         prose, re.M)
    candidates = {match[1] or match[2] for match in fields}
    return bool(candidates and not candidates.isdisjoint(expected_fields))


def parse_model_json(text, *, expected_fields=(), repair_latex=False, citation_commentary=False):
    """Unwrap a single model response, keeping JSON syntax and schema checks separate."""
    text = text.strip()
    try:
        return json.loads(text, object_pairs_hook=_unique_keys)
    except json.JSONDecodeError:
        pass
    outside = ()
    match = None
    fence = re.compile(r"^```(?:json)?[ \t]*\r?\n(.*?)^```[ \t]*\r?$", re.I | re.M | re.S)
    if re.search(r"^```", text, re.M):
        matches = list(fence.finditer(text))
        if len(matches) != 1 or len(re.findall(r"^```", text, re.M)) != 2:
            raise ValueError("Expected one surrounding JSON fence")
        match, = matches
        outside = (text[:match.start()], text[match.end():])
        text = match[1]
    elif first := re.search(r"[{}\[\]]", text):
        last = max(text.rfind(char) for char in "{}[]")
        outside = (text[:first.start()], text[last + 1:])
        text = text[first.start():last + 1]
    try:
        payload = json.loads(text, object_pairs_hook=_unique_keys)
    except json.JSONDecodeError:
        if not repair_latex:
            raise
        # Consume valid escapes whole so the second backslash in a pair stays intact.
        repaired = re.sub(r'\\(["\\/bfnrt]|u[0-9a-fA-F]{4})?',
                          lambda match: match[0] if match[1] is not None else r"\\", text)
        payload = json.loads(repaired, object_pairs_hook=_unique_keys)
    # Repair writers cite required_evidence line ranges as inline Markdown.
    # Ignore only that notation in the commentary, never in the answer.
    if "edits" in expected_fields and "answers" in expected_fields:
        outside = (re.sub(r"`\[\[\d+, *\d+\]\]`", "", prose) for prose in outside)
    if citation_commentary and match:
        # Numbered references in accompanying prose are not additional verdicts.
        outside = (re.sub(r"(?<=\w) +\[\d+\](?!\s*:)|\(\[\d+\]\)", "", prose) for prose in outside)
    if any(_contains_json_fragment(prose, expected_fields) for prose in outside):
        raise ValueError("Unexpected JSON outside the fence")
    return payload
