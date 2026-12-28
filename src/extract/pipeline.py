"""Run Pass A for one target and publish its JSONL, SQLite database and report."""

from collections import Counter, defaultdict
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from graph import (
    Identities, adjacency, auxiliary_owners, condense_folded, cycles, group_nodes,
    group_source_lines, invert, measure, project_only, reachable,
)
from inputs import (
    bounds, keyword_counts, read_jsonl, read_source_index,
    write_jsonl, write_manifest,
)
from report import write_report
from storage import write_database


def build_graph(directory, modules, configured_roots):
    imports = {row["module"]: row["imports"] for row in read_jsonl(directory / "modules.jsonl")}
    identities = Identities(list(read_jsonl(directory / "nodes.jsonl")), imports)
    nodes = identities.nodes
    declarations, sites, index_stats = read_source_index(modules, identities.ids)
    edges = {"full": set(), "explicit": set()}
    for row in read_jsonl(directory / "edges.jsonl"):
        mod = row["src_module"]
        src = identities.ids[mod, row["src"]]
        dst = identities.full_dst(mod, row["dst"])
        edges["full"].add((src, dst, row["part"]))

    full_pairs = {(src, dst) for src, dst, _ in edges["full"]}
    explicit_rows = []
    forward_rows = []
    for (src, name, mod), positions in sorted(sites.items()):
        dst = identities.explicit_dst(mod, name)
        row = {"src": nodes[src]["name"], "src_module": nodes[src]["module"],
               "dst": name, "dst_module": mod, "sites": sorted(set(map(tuple, positions)))}
        edges["explicit"].add((src, dst, "source"))
        # A later, disjoint command cannot be a premise. Keep the original
        # reference in the raw graph and exclude the index artifact from measures.
        if (src in declarations and dst in declarations and nodes[src]["module"] == mod
                and bounds(declarations[src])[1] <= bounds(declarations[dst])[0]
                and (src, dst) not in full_pairs and name not in nodes[src]["mutual"]):
            forward_rows.append(row)
        else:
            explicit_rows.append(row)
    write_jsonl(directory / "explicit_edges.jsonl", explicit_rows)
    accepted = {(identities.ids[row["src_module"], row["src"]],
                 identities.explicit_dst(row["dst_module"], row["dst"]), "source")
                for row in explicit_rows}

    raw_project = {
        name: project_only(adjacency(nodes, items), nodes.keys()) for name, items in edges.items()
    }
    type_project = project_only(adjacency(nodes, (e for e in edges["full"] if e[2] == "type")),
                                nodes.keys())
    owners, reasons, candidates = auxiliary_owners(
        identities, declarations, raw_project["full"], type_project
    )
    groups, mutual = group_nodes(identities, owners)
    preferred = configured_roots if isinstance(configured_roots, (list, tuple)) else ()
    groups, folded, condensed = condense_folded(
        groups, {"full": edges["full"], "explicit": accepted}, preferred)
    representatives = set(groups.values())
    folded_adj = {name: adjacency(representatives, items) for name, items in folded.items()}
    folded_project = {
        name: project_only(adj, representatives) for name, adj in folded_adj.items()
    }
    raw_cycles = {name: cycles(graph) for name, graph in raw_project.items()}
    folded_cycles = {name: cycles(graph) for name, graph in folded_project.items()}
    if any(folded_cycles.values()):
        for name, components in folded_cycles.items():
            for component in components:
                print(f"{name} folded cycle: {' | '.join(component)}", file=sys.stderr)

    group_kinds = defaultdict(set)
    for node, representative in groups.items():
        if node not in owners and not nodes[node]["constructor_of"]:
            group_kinds[representative].add(nodes[node]["kind"])
    kinds = {node: ", ".join(sorted(values)) for node, values in group_kinds.items()}
    lines = group_source_lines(groups, nodes, declarations)

    users = invert(folded_project["full"])
    if configured_roots is None:
        roots = sorted(node for node in representatives
                       if "theorem" in group_kinds[node] and node not in candidates
                       and not users[node])
    else:
        missing = set(configured_roots) - nodes.keys()
        if missing:
            raise ValueError(f"Configured roots are absent or ambiguous: {sorted(missing)}")
        roots = sorted({groups[node] for node in configured_roots})
    # An explicitly empty root list requests a project inventory for survey.
    if not roots and configured_roots != []:
        raise ValueError("No theorem roots found in the selected modules.")

    cone = set().union(*(reachable(folded_project["full"], root) for root in roots))
    raw_roots = roots if configured_roots is None else configured_roots
    root_names = defaultdict(list)
    for node in sorted(set(raw_roots)):
        root_names[groups[node]].append(node)
    raw_cone = set().union(*(reachable(raw_project["full"], root) for root in raw_roots))
    results = {}
    cone_cycles = {}
    for name in ("explicit", "full"):
        cone_cycles[name] = cycles(project_only(folded_adj[name], cone))
        if not cone_cycles[name]:
            results[name] = measure(folded_adj[name], cone, representatives, root_names, lines, kinds)

    folded_full_pairs = {(src, dst) for src, dst, _ in folded["full"]}
    return {
        "forward_rows": forward_rows, "accepted": accepted,
        "missing_full": sorted((a, b) for a, b, _ in accepted if (a, b) not in full_pairs),
        "missing_full_folded": sorted((a, b) for a, b, _ in folded["explicit"]
                                     if (a, b) not in folded_full_pairs),
        "identities": identities, "declarations": declarations, "index_stats": index_stats,
        "edges": edges, "folded": folded, "raw_cycles": raw_cycles,
        "condensed": condensed, "folded_cycles": folded_cycles, "cone_cycles": cone_cycles, "owners": owners,
        "reasons": reasons, "candidates": candidates, "groups": groups, "mutual": mutual,
        "representatives": representatives, "roots": sorted(set(raw_roots)), "cone": cone, "raw_cone": raw_cone,
        "results": results, "lines": lines,
    }


def extract_graph(base, modules, roots, executable, output, target):
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".pass-a-", dir=output) as stage:
        directory = Path(stage)
        manifest = directory / "modules.tsv"
        write_manifest(manifest, modules)
        artifacts = ["nodes.jsonl", "edges.jsonl", "explicit_edges.jsonl", "graph.sqlite"]
        subprocess.run([executable, manifest, directory / "modules.jsonl",
                        directory / "nodes.jsonl", directory / "edges.jsonl"], check=True)
        graph = build_graph(directory, modules, roots)
        write_database(directory / "graph.sqlite", base, modules, graph)
        if roots != []:
            write_report(directory / "report.md", target, modules, graph, keyword_counts(modules), roots)
            artifacts.append("report.md")
        for artifact in artifacts:
            (directory / artifact).replace(output / artifact)
    if roots != []:
        print(f"{target}: {len(graph['identities'].nodes):,} declarations, "
              f"{len(graph['cone']):,}/{len(graph['representatives']):,} in cone. "
              f"See {output / 'report.md'}.")
    return int(bool(graph["folded_cycles"]["full"]))
