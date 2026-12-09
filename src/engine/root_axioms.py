"""Interpret raw Lean diagnostics for one selected declaration."""

import re

NONSTANDARD_AXIOMS = "completed (sorryAx or nonstandard axioms)"
STANDARD_AXIOM_RESULTS = {"completed (standard axioms only)", "completed (no axioms reported)"}
STANDARD_AXIOMS = {"propext", "Classical.choice", "Quot.sound"}
AXIOM_LOG = "root-axioms.log"


def classify_axioms(root_name, output, exit_status):
    # Match Lean's #print axioms diagnostic for this exact declaration.
    root = re.escape(root_name)
    matches = re.findall(
        rf"(?m)^(?:[^\n]*?:\d+:\d+: info: )?'{root}' "
        r"(?:depends on axioms:\s*\[((?:[^]\n]|\n[ \t]+|\](?![ \t]*$))*)\]"
        r"|does not depend on any axioms)[ \t]*$", output
    )
    axioms = {name.strip() for match in matches for name in match.split(",") if name.strip()}
    if unexpected := sorted(axioms - STANDARD_AXIOMS):
        return NONSTANDARD_AXIOMS, unexpected
    if exit_status not in (None, "0"):
        return "failed", []
    if len(matches) != 1 or re.search(r"(?m)^.*:\d+:\d+: error:", output):
        return "failed", []
    return ("completed (standard axioms only)" if axioms else "completed (no axioms reported)"), []
