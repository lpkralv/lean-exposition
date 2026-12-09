"""Parse the function cards in ALGORITHM.md."""

import re


FIELDS = ("level", "tools", "reads", "writes", "requires", "ensures", "aims",
          "judged_by", "on_fail", "body")
EDITORS = {"gatefix", "revise", "citefinal"}
UPSTREAM = ("writer", "why", "strategy")


def parse_cards(text):
    cards = {}
    for block in re.findall(r"(?ms)^```text\n(.*?)^```", text):
        function = re.match(r'(?s)^(?:intelligent )?def (\w+)\(.*?\n    """[^\n]*"""\n', block)
        if not function:
            continue
        name = function[1]
        name = name.replace("_", "-")
        if name in cards:
            raise ValueError(f"Duplicate intelligent function card: {name}")
        fields = re.findall(r"(?m)^    ([a-z_]+):[ \t]*(\S[^\n]*)$", block[function.end():])
        if tuple(key for key, _ in fields) != FIELDS:
            raise ValueError(f"Invalid intelligent function card fields: {name}")
        cards[name] = dict(fields)
    return cards


def common_guarantees(text):
    definitions = re.findall(r"(?m)^- `ensures: common` means (.+)$", text)
    if len(definitions) != 1:
        raise ValueError("ALGORITHM.md must define the common guarantees once")
    return definitions[0]


def format_preamble(cards, common, step):
    card = cards[step]
    lines = [
        "## Contract card",
        f"Guarantees: {card['ensures']}",
        f"Aims: {card['aims']}",
        f"Judged by: {card['judged_by']}",
    ]
    if card["ensures"].split(";", 1)[0] == "common":
        lines.append(f"Common guarantees: {common}")
    if step in EDITORS:
        lines.extend(("", "Upstream aims to preserve:"))
        lines.extend(f"- {name}: {cards[name]['aims']}" for name in UPSTREAM)
    return "\n".join(lines) + "\n\n"
