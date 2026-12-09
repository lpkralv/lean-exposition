"""Bound the Pass A declaration graph before the v4 planner folds proof units."""

from collections import defaultdict
from itertools import groupby
import json


def bounded_graph(db, root, interfaces):
    nodes = {row["id"]: dict(row) for row in db.execute("select * from nodes")}
    edges = defaultdict(list)
    for src, dst, part in db.execute(
        "select src,dst,part from edges where stage='raw' and graph='full' and included=1 and external=0"
    ):
        edges[src].append((dst, part))
    # Constructors belong to the kernel's inductive family, including when the
    # type has no expression edge back to its constructors.
    for name, row in nodes.items():
        if row["constructor_of"]:
            edges[row["constructor_of"]].append((name, "value"))

    groups = defaultdict(list)
    for name, row in nodes.items():
        groups[row["representative"]].append(name)

    def reachable(cuts):
        # Pass A treats ordinary folded groups as units (e.g. an inductive
        # family). Inside a group with a cut, follow actual declaration edges
        # so an owned proof helper cannot bypass the cut.
        split = {nodes[name]["representative"] for name in cuts if name in nodes}
        expanded = set()
        seen, pending = set(), [root]
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            rep = nodes[name]["representative"]
            if rep not in split and rep not in expanded:
                expanded.add(rep)
                pending.extend(groups[rep])
            pending.extend(dst for dst, part in edges[name] if name not in cuts or part == "type")
        return seen

    if root not in nodes:
        raise ValueError(f"Missing project root in Pass A graph: {root}")
    original = reachable(set())
    required = {root, *(nodes[r[0]]["representative"] for r in db.execute("select node from roots"))}
    for node in interfaces:
        row = nodes[node]
        if node in original and (node in required or row["representative"] in required):
            raise ValueError(f"Required proof root {node} cannot be an interface for {root}")
        if row["kind"] != "theorem":
            raise ValueError(f"Interface {node} in {row['module']} is a {row['kind']}, expected a theorem")
    kept = reachable(interfaces)
    # Fold only after cutting: an auxiliary used only in a proof can have
    # its own type edges. They are not dependencies of the theorem statement.
    representatives = {}
    root_group = nodes[root]["representative"]
    for name in kept:
        rep = nodes[name]["representative"]
        if rep not in kept or rep in interfaces or name in interfaces:
            representatives[name] = name
        elif rep == root_group:
            representatives[name] = root
        else:
            representatives[name] = rep
    labels = set(representatives.values())
    full = {n: set() for n in labels}
    types = {n: set() for n in labels}
    for name, src in representatives.items():
        for dep, part in edges[name]:
            if name in interfaces and part != "type":
                continue
            dst = representatives[dep]
            if src != dst:
                full[src].add(dst)
                if part == "type":
                    types[src].add(dst)

    def lines(names):
        result = set()
        for name in names:
            row = nodes[name]
            if row["source_range"]:
                start, _, end, column = json.loads(row["source_range"])[:4]
                result.update((row["module"], i + 1) for i in range(start, max(start + 1, end + bool(column))))
        return result

    before = lines(original)
    after = lines(kept - interfaces)
    removed = before - after
    modules = dict(db.execute("select name,source from modules"))
    report = ["## Interface closure", "",
              f"Closure lines: {len(before)} full, {len(removed)} removed, {len(after)} remaining.",
              "", "Removed source lines (one-based):"]
    for module, entries in groupby(sorted(removed), key=lambda entry: entry[0]):
        ranges = []
        for _, run in groupby(enumerate(line for _, line in entries), key=lambda pair: pair[1] - pair[0]):
            span = [line for _, line in run]
            ranges.append(str(span[0]) if len(span) == 1 else f"{span[0]}-{span[-1]}")
        report.append(f"- {modules[module] or module}: {', '.join(ranges)}")
    if not removed:
        report.append("- None")
    plan_nodes = {name: nodes[name] for name in sorted(labels)}
    for name in labels & interfaces:
        plan_nodes[name]["source_lines"] = 0
    return plan_nodes, full, types, representatives, report
