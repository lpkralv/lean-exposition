"""Render the graph and its measures as a Markdown report."""

from collections import Counter, defaultdict

from graph import VIRTUAL_ROOT
from inputs import SOURCE_KEYWORDS

RANKINGS = {
    "depth": "Depth",
    "height": "Height below nearest root",
    "project_users": "Project users",
    "project_prerequisites": "Project prerequisites",
    "external_premises": "External premises",
    "chain_length": "Chain length in nodes",
    "chain_lines": "Chain source lines",
    "dominated_size": "Dominated project nodes",
    "dominated_lines": "Dominated source lines",
    "source_lines": "Declaration source lines",
    "root_count": "Roots served",
}


def write_report(path, target, modules, data, counts, configured_roots):
    ids = data["identities"]
    nodes = ids.nodes
    cone = data["cone"]
    representatives = data["representatives"]
    outside = representatives - cone
    compiled_only = [m for m in modules.values() if m.olean and not m.source]
    source_only = [m for m in modules.values() if m.source and not m.olean]
    source_reps = {n for n in representatives if modules[nodes[n]["module"]].source}
    stats = data["index_stats"]

    with path.open("w", encoding="utf-8") as handle:
        def line(text=""):
            print(text, file=handle)

        def heading(text, level=2):
            line(f"{'#' * level} {text}")
            line()

        heading(f"Pass A for {target}", 1)
        heading("Declarations and cone")
        line("| Item | Count |")
        line("| --- | ---: |")
        merged = sum(len(names) - 1 for names in data["condensed"].values())
        counts_table = [
            ("Compiled modules", sum(m.olean is not None for m in modules.values())),
            ("Copied source modules", sum(m.source is not None for m in modules.values())),
            ("Compiled modules without copied source", len(compiled_only)),
            ("Copied source modules without a compiled module", len(source_only)),
            ("All extracted declarations", len(nodes)),
            ("Extracted declarations from modules with copied source",
             sum(bool(modules[n["module"]].source) for n in nodes.values())),
            ("Declarations with .ilean ranges", len(data["declarations"])),
            ("Auxiliary declarations folded into an owner", len(data["owners"])),
            ("Auxiliary candidates kept because no owner was assigned",
             len(data["candidates"] - data["owners"].keys())),
            ("Further nodes merged by kernel blocks",
             len(nodes) - len(data["owners"]) - len(representatives) - merged),
            ("Further nodes merged by SCC condensation", merged),
            ("Project nodes after folding", len(representatives)),
            ("Folded project nodes in the full cone", len(cone)),
            ("Folded project nodes outside the full cone", len(outside)),
            ("Folded nodes with copied source in the full cone", len(cone & source_reps)),
            ("Folded nodes with copied source anywhere", len(source_reps)),
            ("Raw compiled declarations reachable before folding", len(data["raw_cone"])),
        ]
        for name, count in counts_table:
            line(f"| {name} | {count:,} |")
        line()
        percent = 100 * len(cone) / len(representatives)
        line(f"The full cone covers {percent:.1f}% of the folded project. It covers "
             f"{len(cone & source_reps)}/{len(source_reps)} folded nodes with copied source.")
        line()
        keywords = ", ".join(f"`{k}` {counts[k]:,}" for k in SOURCE_KEYWORDS)
        line(f"The copied sources contain {sum(counts.values()):,} keyword occurrences "
             f"({keywords}). The kernel also emits declarations for inductives, constructors, "
             "recursors, instances and proof and equation helpers.")
        line()
        line("| Raw kernel kind | Count |")
        line("| --- | ---: |")
        for kind, count in sorted(Counter(n["kind"] for n in nodes.values()).items()):
            line(f"| {kind} | {count:,} |")
        line()
        duplicate_names = sum(len(mods) > 1 for mods in ids.by_name.values())
        line(f"Repeated declaration names across modules total {duplicate_names:,}. "
             f"{ids.resolution['multiple_visible_copies']:,} term edges had multiple "
             f"visible copies, and {ids.resolution['no_visible_copy']:,} had no visible copy.")
        line()
        if compiled_only or source_only:
            heading("Modules with missing counterparts", 3)
            for module in compiled_only:
                line(f"- `{module.name}` has compiled data and no copied source.")
            for module in source_only:
                line(f"- `{module.name}` has copied source and no compiled data.")
            line()
        heading(f"Roots ({len(data['roots']):,})")
        if configured_roots is None:
            line("These theorems have zero project users after folding.")
            line()
        for node in data["roots"]:
            line(f"- `{node}`")
        line()
        heading(f"Outside the cone ({len(outside):,})")
        for node in sorted(outside):
            line(f"- `{node}`")
        line()
        heading("DAG check")
        for graph in ("full", "explicit"):
            for stage in ("raw", "folded"):
                components = data[f"{stage}_cycles"][graph]
                label = f"{stage.capitalize()} {graph} project graph"
                if not components:
                    line(f"- {label} is a DAG.")
                else:
                    line(f"- {label} has {len(components)} cyclic strongly connected "
                         f"component{'s' if len(components) != 1 else ''}.")
                    for component in components:
                        line("  - " + ", ".join(f"`{n}`" for n in component))
        line()
        if data["condensed"]:
            heading("Condensed folded components", 3)
            for rep, names in sorted(data["condensed"].items()):
                line(f"- `{rep}` contains " + ", ".join(f"`{n}`" for n in names))
            line()
        if data["mutual"]:
            line("Kernel mutual relationships grouped in the folded graph.")
            line()
            for a, b in sorted(data["mutual"]):
                line(f"- `{a}` and `{b}`")
            line()
        heading("Source reference coverage")
        line(f"The index contains {stats['constant_sites']:,} constant usage sites. "
             f"{stats['outside_declaration_sites']:,} fall outside matched declarations, "
             f"and {stats['ambiguous_sites']:,} have ambiguous ownership. "
             f"{stats['unmatched_decls']:,} declaration ranges have no matching constant. "
             f"{stats['missing_ilean']:,} compiled modules lack an index.")
        line()
        rejected = data["forward_rows"]
        if rejected:
            heading("Excluded forward source references", 3)
            line("These `.ilean` entries point from an earlier, disjoint command to "
                 "a later declaration without a kernel dependency. The raw SQLite graph "
                 "preserves them and their source positions.")
            line()
            for row in rejected:
                location = row["sites"][0]
                mod = modules[row["src_module"]]
                sample = ""
                if mod.source and location[0] == location[2]:
                    source_lines = mod.source.read_text().splitlines()
                    source = source_lines[location[0]] if location[0] < len(source_lines) else ""
                    sample = source.encode("utf-16-le")[location[1]*2:location[3]*2].decode(
                        "utf-16-le", errors="replace"
                    )
                detail = f" spans `{sample}`" if sample else ""
                line(f"- `{row['src']}` → `{row['dst']}`{detail} at "
                     f"`{row['src_module']}:{location[0] + 1}`.")
            line()
        missing = data["missing_full"]
        project_missing = sum(dst in nodes for _, dst in missing)
        line(f"{len(missing):,} of {len(data['accepted']):,} explicit pairs are absent "
             f"from the direct full graph ({project_missing:,} project destinations "
             f"and {len(missing)-project_missing:,} external). After folding, "
             f"{len(data['missing_full_folded']):,} explicit pairs are absent.")
        line()
        if missing:
            line("A tactic can name a premise without retaining it in the final term. "
                 "Elaboration can also replace an abbreviation or field projection with "
                 "a different constant or a kernel projection. The source index can "
                 "conflate identifier aliases. The direct comparison retains these differences.")
            line()
            for src, dst in sorted(missing, key=lambda e: (e[1] not in nodes, e))[:12]:
                line(f"- `{src}` → `{dst}`")
            line()
        for graph in ("explicit", "full"):
            heading(f"Measures on the {graph} cone graph")
            if graph not in data["results"]:
                line("Measures are unavailable because the cone contains a project cycle.")
                line()
                continue
            measures, chains, external = data["results"][graph]
            unreachable = sum(row["height"] is None for row in measures)
            line(f"{len(measures)-unreachable:,} nodes are reachable from the roots "
                 f"in this graph. {unreachable:,} cone nodes have undefined height and dominators.")
            line()
            line("| Folded kind | Nodes |")
            line("| --- | ---: |")
            for kind, count in sorted(Counter(m["kind"] for m in measures).items()):
                line(f"| {kind} | {count:,} |")
            line()
            for key, label in RANKINGS.items():
                heading(label, 3)
                line("| Node | Value |")
                line("| --- | ---: |")
                ranked = sorted((row for row in measures if row[key] is not None),
                                key=lambda row: (-row[key], row["node"]))
                for row in ranked[:20]:
                    line(f"| `{row['node']}` | {row[key]:,} |")
                line()
            heading("Chains with at least three nodes", 3)
            long_chains = [(members, weight) for members, weight in chains if len(members) >= 3]
            for members, weight in long_chains:
                names = " → ".join(f"`{n}`" for n in members)
                line(f"- {names} ({len(members)} nodes, {weight:,} source lines)")
            if not long_chains:
                line("None.")
            line()
            heading("Dominator tree, first three levels below the virtual root", 3)
            children = defaultdict(list)
            for row in measures:
                children[row["immediate_dominator"]].append(row)

            def branch(parent, level):
                for row in sorted(children[parent], key=lambda r: (-r["dominated_lines"], r["node"])):
                    line(f"{'  ' * (level - 1)}- `{row['node']}` "
                         f"({row['dominated_size']:,} nodes, {row['dominated_lines']:,} source lines)")
                    if level < 3:
                        branch(row["node"], level + 1)

            branch(VIRTUAL_ROOT, 1)
            line()
            heading("Most used external premises", 3)
            line("| Premise | Project users |")
            line("| --- | ---: |")
            for name, count in sorted(external.items(), key=lambda item: (-item[1], item[0]))[:30]:
                line(f"| `{name}` | {count:,} |")
            line()
