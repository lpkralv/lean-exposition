"""Survey the compiled dependency graph without building the project."""

import argparse
from collections import defaultdict, deque
from contextlib import closing
from decimal import Decimal, InvalidOperation
from functools import cache
from graphlib import TopologicalSorter
from itertools import accumulate
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
import tomllib

from graph import adjacency, cycles, dominators, group_source_lines, invert, project_only, reachable
from inputs import source_interval
from lean_route import BLOCK_DELIMITER, TRIVIA
from pass_a import extract_project
from portable_build import write_json
from report import RANKINGS
from root_coverage import read_json


LIMIT = 10
NOVELTY = "This survey does not judge whether the mathematics is new."
RANKING_SCOPE = ("Each headline is a separate root. Support shared by independent headline paths "
                 "is credited to none of those headlines.")
WHITESPACE = re.compile(r"\s*")


def threshold(value):
    try:
        result = Decimal(value)
        if result.is_finite() and 0 < result <= 1:
            return result
    except InvalidOperation:
        pass
    raise argparse.ArgumentTypeError("expected a fraction greater than 0 and at most 1")


def add_command(commands):
    parser = commands.add_parser("survey", help="rank results in an already compiled project")
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--project", type=Path, help="already compiled Lake project")
    inputs.add_argument("--database", type=Path, help="existing Pass A graph.sqlite")
    parser.add_argument("--headline", action="append", default=[], help="headline theorem (repeatable)")
    parser.add_argument("--target", action="append", default=[], help="theorem to check (repeatable)")
    parser.add_argument("--library", action="append", help="project module prefix (repeatable)")
    parser.add_argument("--source-root", type=Path, help="module source directory relative to the project")
    parser.add_argument("--build-root", type=Path, help="compiled library directory relative to the project")
    parser.add_argument("--cache-dir", type=Path, help="override the extractor cache")
    parser.add_argument("--source-base", type=Path, help="base of paths recorded in an existing database")
    parser.add_argument("--coverage-index", type=Path, help="local release index for exposition status")
    parser.add_argument("--fold-threshold", type=threshold, default="0.8",
                        help="fraction of a parent's supporting lines needed to fold (default: 0.8)")
    parser.add_argument("--out-dir", type=Path, required=True, help="write survey.md and survey.json here")


def library_sources(args):
    config = args.project / "lakefile.toml"
    settings = tomllib.loads(config.read_text(encoding="utf-8")) if config.is_file() else {}
    libraries = settings.get("lean_lib", [])
    source = Path(settings.get("srcDir", "."))
    configured = [(root, source / lib.get("srcDir", "."))
                  for lib in libraries for root in lib.get("roots", [lib["name"]])]
    if not args.library and not configured:
        raise ValueError("Supply --library for each project module prefix")
    prefixes = args.library or [root for root, _ in configured]
    if args.source_root is not None:
        return [(prefix, args.source_root) for prefix in prefixes]
    if not args.library:
        return configured
    defaults = dict(configured)
    shared_sources = {path for _, path in configured}
    fallback = next(iter(shared_sources)) if len(shared_sources) == 1 else source
    return [(prefix, defaults.get(prefix, fallback)) for prefix in prefixes]


def run(args):
    if args.database is not None:
        if any((args.library, args.source_root, args.build_root, args.cache_dir)):
            raise ValueError("--library, --source-root, --build-root and --cache-dir require --project")
        base = args.source_base or args.database.resolve().parent
        data = read_survey(args.database, base, args)
    else:
        if args.source_base is not None:
            raise ValueError("--source-base requires --database")
        libraries = library_sources(args)
        build_root = args.build_root or Path(".lake/build/lib/lean")
        with TemporaryDirectory(prefix="lean-exposition-survey-") as temporary:
            output = Path(temporary)
            if extract_project(args.project, libraries, [], output, build_root, args.cache_dir):
                raise ValueError("Cycle in the folded compiled project graph")
            data = read_survey(output / "graph.sqlite", args.project, args)
    out = args.out_dir.resolve()
    out.mkdir(parents=True, exist_ok=True)
    (out / "survey.md").write_text(markdown(data), encoding="utf-8")
    write_json(out / "survey.json", data)
    print(f"See {args.out_dir / 'survey.md'} and {args.out_dir / 'survey.json'}.")


def read_survey(database, base, args):
    try:
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return survey_database(db, base, args.headline, args.target, args.fold_threshold,
                                   args.coverage_index)
    except sqlite3.Error as exc:
        raise ValueError(f"Cannot read Pass A database {database}: {exc}") from exc


def resolve_names(names, theorems, nodes, label):
    resolved = []
    for name in names:
        name = name.removeprefix("_root_.")
        matches = [name] if name in theorems else [
            node for node in sorted(theorems) if nodes[node]["name"] == name
        ]
        if len(matches) != 1:
            if matches:
                raise ValueError(f"Ambiguous {label} theorem {name!r}. Use one of {', '.join(matches)}.")
            raise ValueError(f"No {label} theorem named {name!r} in the compiled graph")
        resolved.append(matches[0])
    return list(dict.fromkeys(resolved))


def headline_paths(graph, headline):
    """Map each reachable declaration to its predecessor on a shortest path."""
    predecessor = {headline: None}
    queue = deque([headline])
    while queue:
        node = queue.popleft()
        for premise in graph[node]:
            if premise not in predecessor:
                predecessor[premise] = node
                queue.append(premise)
    return predecessor


def support_masks(graph, nodes, ranges):
    """Represent indexed supporting source lines as bit sets, including across cycles."""
    limits = defaultdict(int)
    for node, (_, end) in ranges.items():
        module = nodes[node]["module"]
        limits[module] = max(limits[module], end)
    modules = sorted(limits)
    offsets = dict(zip(modules, accumulate((limits[m] for m in modules), initial=0)))
    own = {node: ((1 << (end - start)) - 1) << (offsets[nodes[node]["module"]] + start)
           for node, (start, end) in ranges.items()}
    groups = {node: node for node in graph}
    for component in cycles(graph):
        groups.update(dict.fromkeys(component, component[0]))
    condensed = {rep: set() for rep in groups.values()}
    closure = dict.fromkeys(condensed, 0)
    for node, premises in graph.items():
        rep = groups[node]
        closure[rep] |= own.get(node, 0)
        condensed[rep].update(groups[p] for p in premises if groups[p] != rep)
    for rep in TopologicalSorter(condensed).static_order():
        for premise in condensed[rep]:
            closure[rep] |= closure[premise]
    return {node: closure[rep] & ~own.get(node, 0) for node, rep in groups.items()}


def release_roots(index):
    if index is None:
        return None
    releases = read_json(index).get("releases")
    if not isinstance(releases, list):
        raise ValueError(f"{index} requires a releases list")
    roots = set()
    for release in releases:
        manifest = read_json(index.parent / release["manifest"])
        for root in manifest.get("roots", [manifest["root"]]):
            declaration = manifest["declarations"][root]
            roots.add((declaration["module"], declaration["name"]))
    return roots


@cache
def source_docs(path):
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return (), {}
    starts = [0, *(match.end() for match in re.finditer("\n", source))]
    docs = {}
    end = 0
    while token := TRIVIA.search(source, end):
        end = token.end()
        if token[0] != "/-":
            continue
        depth = 1
        for delimiter in BLOCK_DELIMITER.finditer(source, end):
            depth += 1 if delimiter[0] == "/-" else -1
            if not depth:
                end = delimiter.end()
                break
        else:
            break
        if source.startswith("/--", token.start()):
            doc = source[token.start() + 3:end - 2].strip()
            docs[token.start()] = doc
            docs[WHITESPACE.match(source, end).end()] = doc
    lines = source.split("\n")
    return tuple(zip(starts, lines, strict=True)), docs


def docstring(base, file, position):
    if file is None or position is None:
        return None
    lines, docs = source_docs((base / file).resolve())
    line, column = position[:2]
    if line < len(lines):
        offset, text = lines[line]
        prefix = text.encode("utf-16-le")[:column * 2].decode("utf-16-le", errors="replace")
        return docs.get(offset + len(prefix))
    return None


def survey_database(db, base, headlines, targets, fold_threshold, coverage_index):
    nodes = {row["id"]: row for row in db.execute("""
        SELECT nodes.*, modules.source FROM nodes JOIN modules ON nodes.module = modules.name
        ORDER BY id""")}
    # Compiler-made proof steps carry lines and edges but are not results to explain.
    theorems = {node for node, row in nodes.items() if row["kind"] == "theorem" and not row["auxiliary"]}
    named_headlines = resolve_names(headlines, theorems, nodes, "headline")
    targets = resolve_names(targets, theorems, nodes, "target")
    edges = defaultdict(list)
    for stage, src, dst, part in db.execute("""
            SELECT stage, src, dst, part FROM edges WHERE graph = 'full' AND included = 1"""):
        edges[stage].append((src, dst, part))
    raw = project_only(adjacency(nodes, edges["raw"]), nodes.keys())
    users = invert(raw)
    headlines = named_headlines or sorted(
        (node for node in theorems if not (users[node] - {node})),
        key=lambda n: (not re.search(r"(?:^|\.)solutions?", nodes[n]["module"], re.I), n),
    )
    ordered = {node: sorted(premises) for node, premises in raw.items()}
    routes = {headline: headline_paths(ordered, headline) for headline in headlines}
    road = set().union(*routes.values())

    groups = {node: row["representative"] for node, row in nodes.items()}
    reps = set(groups.values())
    compiled = adjacency(reps, edges["folded"])
    roots = {groups[headline] for headline in headlines}
    folded_project = project_only(compiled, reps)
    folded_road = set()
    for root in roots:
        reachable(folded_project, root, already_seen=folded_road)
    folded = project_only(folded_project, folded_road)
    order = list(reversed(tuple(TopologicalSorter(folded).static_order())))
    positions = {node: json.loads(row["source_range"]) for node, row in nodes.items()
                 if row["source_range"] is not None}
    lines = group_source_lines(groups, nodes, {node: pos for node, pos in positions.items()
                                               if groups[node] in folded_road})
    idom, _, dominated = dominators(order, invert(folded), folded_road, roots, lines)
    total = sum(lines.values())
    releases = release_roots(coverage_index)

    def rank(node):
        own = nodes[node]["source_lines"]
        return (-dominated[groups[node]], -own if own is not None else 1, node)

    on_road = sorted(theorems & road, key=rank)
    representative = {}
    for node in on_road:
        representative.setdefault(groups[node], node)
    children = defaultdict(list)
    numerator, denominator = fold_threshold.as_integer_ratio()
    for child, parent in idom.items():
        if child in representative and parent in representative:
            children[parent].append(child)
    folded_into = {}
    for parent, steps in children.items():
        child = min(steps, key=lambda n: rank(representative[n]))
        beneath = dominated[parent] - lines[parent]
        if beneath and dominated[child] * denominator >= beneath * numerator:
            folded_into[child] = parent
    entry = {}
    for node in order:
        entry[node] = entry[folded_into[node]] if node in folded_into else node
    members = defaultdict(list)
    for node in on_road:
        members[entry[groups[node]]].append(node)

    ranges = {node: source_interval(position) for node, position in positions.items()}
    off_road = sorted(theorems - road)
    masks = support_masks(raw, nodes, ranges) if off_road and on_road else {}
    neighbors = sorted(on_road, key=lambda n: (masks.get(n, 0).bit_count(), n))

    def nearest(node):
        if not on_road:
            return dict(nearest_on_road=None, shared_source_lines=0)
        closest = max(neighbors, key=lambda n: (masks[node] & masks[n]).bit_count())
        shared = (masks[node] & masks[closest]).bit_count()
        return dict(nearest_on_road=closest if shared else None, shared_source_lines=shared)

    off_rows = {node: dict(theorem=node, on_road=False, **nearest(node)) for node in off_road}

    def details(node):
        row = nodes[node]
        paths = {}
        for headline, predecessors in routes.items():
            if node not in predecessors:
                continue
            path = [node]
            while path[-1] != headline:
                path.append(predecessors[path[-1]])
            paths[headline] = path[::-1]
        rep = groups[node]
        status = None if releases is None else (row["module"], row["name"]) in releases
        result = dict(theorem=node, module=row["module"], file=row["source"],
                      docstring=docstring(base, row["source"], positions.get(node)),
                      on_road=node in road, paths=paths, own_lines=row["source_lines"],
                      external_premises=len(compiled[rep] - reps), exposition_in_index=status)
        if node not in road:
            return result
        supporting = dominated[rep]
        steps = [representative[child] for child in sorted(children[rep], key=lambda n: rank(representative[n]))
                 if child not in folded_into]
        share = supporting / total if total else None
        percent = f" ({share:.1%})" if share is not None else ""
        reason = f"{supporting:,} of {total:,} indexed lines on the road{percent} support this result exclusively."
        if steps:
            reason += " Separate branches start at " + ", ".join(steps[:3]) + "."
        return result | dict(dominated_lines=supporting, share=share, reason=reason)

    tops = sorted((representative[rep] for rep in members), key=rank)
    return dict(version=1, novelty=NOVELTY, ranking_scope=RANKING_SCOPE,
                guessed_headlines=not bool(named_headlines), headlines=headlines,
                fold_threshold=str(fold_threshold), road_source_lines=total,
                ranked_count=len(tops), on_road_count=len(on_road), off_road=list(off_rows.values()),
                ranked=[details(node) | {"folded_theorems": [n for n in members[groups[node]] if n != node]}
                        for node in tops[:LIMIT]],
                targets=[details(node) | (off_rows[node] if node in off_rows else {
                    "ranked_under": representative[entry[groups[node]]]
                }) for node in targets])


def markdown(data):
    def code(s):
        ticks = "`" * (1 + max((len(m[0]) for m in re.finditer(r"`+", s)), default=0))
        return f"{ticks} {s} {ticks}" if "`" in s else f"{ticks}{s}{ticks}"

    def names(items):
        return ", ".join(map(code, items))

    def entry(row):
        where = code(row["file"]) if row["file"] else f"{code(row['module'])} (source file unavailable)"
        own = f"{row['own_lines']:,}" if row["own_lines"] is not None else "unavailable"
        exposure = {None: "unknown", False: "no match in release index", True: "listed in release index"}
        lines = [f"- {code(row['theorem'])} in {where}. Own lines **{own}**. "
                 f"Exposition {exposure[row['exposition_in_index']]}. "
                 f"Direct external premises {row['external_premises']:,}."]
        if row["on_road"]:
            lines.append(f"  {row['reason']}")
            paths = list(row["paths"].values())
            route = " → ".join(map(code, paths[0]))
            if len(paths) > 1:
                route += f" (also reached by {names(path[0] for path in paths[1:])})"
            lines.append(f"  On the road via {route}.")
        else:
            lines.append(f"  Off the road. {overlap(row)}.")
        if row.get("folded_theorems"):
            lines.append(f"  Folded steps {names(row['folded_theorems'])}.")
        if row.get("ranked_under") and row["ranked_under"] != row["theorem"]:
            lines.append(f"  Folded under {code(row['ranked_under'])}.")
        if row["docstring"]:
            doc = " ".join(row["docstring"].split())
            if len(doc) > 200:
                doc = doc[:197].rstrip() + "…"
            lines.append(f"  Docstring {doc}.")
        return lines

    def overlap(row):
        if row["nearest_on_road"] is None:
            return "No indexed supporting lines shared with an on-road theorem"
        return (f"Nearest on-road theorem {code(row['nearest_on_road'])} "
                f"({row['shared_source_lines']:,} shared supporting lines)")

    label = "Guessed headlines" if data["guessed_headlines"] else "Headlines"
    headlines = data["headlines"]
    lines = ["# Exposition survey", "", data["novelty"], "",
             f"{label} ({len(headlines):,})", "",
             names(headlines[:LIMIT]) if headlines else "None found.", ""]
    if len(headlines) > LIMIT:
        lines.extend(["<details>", "<summary>More headlines</summary>", "", names(headlines[LIMIT:]),
                      "", "</details>", ""])
    lines.extend([f"## On the road ({data['on_road_count']:,} theorems)", "",
                  f"Showing {len(data['ranked'])} of {data['ranked_count']:,} entries. "
                  f"Ranked by {RANKINGS['dominated_lines'].lower()}, then own lines. "
                  f"Fold threshold {Decimal(data['fold_threshold']):%}.", "",
                  data["ranking_scope"], ""])
    for row in data["ranked"]:
        lines.extend([*entry(row), ""])
    if data["targets"]:
        lines.extend(["## Named targets", ""])
        for row in data["targets"]:
            lines.extend([*entry(row), ""])
    off_road = data["off_road"]
    lines.extend([f"## Off the road ({len(off_road):,} theorems)", ""])
    if off_road:
        lines.extend(["<details>", "<summary>Show off-road theorems and their nearest results</summary>", ""])
        lines.extend(f"- {code(row['theorem'])}. {overlap(row)}." for row in off_road)
        lines.extend(["", "</details>", ""])
    return "\n".join(lines)
