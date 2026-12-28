"""Structured classification for source problems in review replies."""

MISSING_EVIDENCE = "missing-evidence"
SOURCE_DISPUTES = frozenset({"wrong-binding", "false-or-misattributed"})
PROBLEMS = SOURCE_DISPUTES | {MISSING_EVIDENCE, "other"}
INSTRUCTION = (
    "\nFor every row include the required problem field. Use missing-evidence only when the "
    "entire source problem is unavailable or insufficient evidence to check the stated citation, "
    "edition, locator, metadata, or attribution. Use wrong-binding when the evidence shows the "
    "wrong source, edition or locator, false-or-misattributed when the evidence contradicts "
    "the cited assertion or credit, and other for all remaining cases, including no source problem. "
    "Do not use missing-evidence to report a contradiction or an unperformed check.\n"
)


def problem(row):
    value = row.get("problem")
    return value if isinstance(value, str) and value in PROBLEMS else None


def classified_prompt(folder, archived=None):
    """Keep the original prompt when resuming a dispatched packet."""
    from run_pipeline import read_record

    if archived is not None:
        return INSTRUCTION in archived
    for path in sorted(folder.glob("reply-*.json")):
        if prompt := read_record(path).get("packet", {}).get("prompt"):
            return INSTRUCTION in prompt
    return True
