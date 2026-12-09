"""Project graph construction and DAG measures. Edges point from user to premise."""

from collections import Counter, defaultdict, deque
from functools import cache
from graphlib import TopologicalSorter

from inputs import source_interval

VIRTUAL_ROOT = "<virtual root>"


class Identities:
    """Keep module-local copies of lazily emitted declarations distinct."""

    def __init__(self, rows, imports):
        by_name = defaultdict(list)
        self.nodes = {}
        self.ids = {}
        self.imports = imports
        self.resolution = Counter()
        for row in rows:
            by_name[row["name"]].append(row["module"])
        self.by_name = dict(by_name)
        for row in rows:
            name, module = row["name"], row["module"]
            node = name if len(by_name[name]) == 1 else f"{module}::{name}"
            if node in self.nodes or node == VIRTUAL_ROOT:
                raise ValueError(f"Duplicate or reserved declaration ID {node}")
            self.nodes[node] = row
            self.ids[module, name] = node

    @cache
    def imported_modules(self, module):
        """Project portion of Lean's imports-first, declaration-order traversal."""
        seen = set()
        order = []
        stack = [(module, False)]
        while stack:
            current, expanded = stack.pop()
            if expanded:
                order.append(current)
            elif current in self.imports and current not in seen:
                seen.add(current)
                stack.append((current, True))
                stack.extend((dep, False) for dep in reversed(self.imports[current]))
        return tuple(order[:-1])

    def full_dst(self, src_module, name):
        candidates = self.by_name.get(name)
        if candidates is None:
            return name
        if len(candidates) == 1:
            return self.ids[candidates[0], name]
        local = self.ids.get((src_module, name))
        if local is not None:
            return local
        visible = [m for m in self.imported_modules(src_module) if m in candidates]
        if visible:
            self.resolution["multiple_visible_copies"] += len(visible) > 1
            return self.ids[visible[0], name]
        self.resolution["no_visible_copy"] += 1
        return name

    def explicit_dst(self, module, name):
        node = self.ids.get((module, name))
        if node is not None:
            return node
        return f"{module}::{name}" if name in self.nodes else name


def adjacency(nodes, edges):
    result = {node: set() for node in nodes}
    for src, dst, _ in edges:
        result[src].add(dst)
    return result


def project_only(adjacencies, members):
    return {node: adjacencies[node] & members for node in members}


def invert(graph):
    users = {node: set() for node in graph}
    for src, destinations in graph.items():
        for dst in destinations:
            users[dst].add(src)
    return users


def cycles(graph):
    """Return nontrivial strongly connected components, plus self-loops."""
    seen = set()
    finish = []
    for node in graph:
        if node in seen:
            continue
        seen.add(node)
        stack = [(node, iter(graph[node]))]
        while stack:
            current, remaining = stack[-1]
            if (dst := next(remaining, None)) is None:
                finish.append(current)
                stack.pop()
            elif dst not in seen:
                seen.add(dst)
                stack.append((dst, iter(graph[dst])))
    reverse = invert(graph)
    seen.clear()
    components = []
    for node in reversed(finish):
        if node in seen:
            continue
        component = reachable(reverse, node, already_seen=seen)
        if len(component) > 1 or node in graph[node]:
            components.append(tuple(sorted(component)))
    return sorted(components)


def reachable(graph, root, already_seen=None):
    visited = set()
    seen = visited if already_seen is None else already_seen
    todo = [root]
    while todo:
        node = todo.pop()
        if node in seen:
            continue
        seen.add(node)
        visited.add(node)
        todo.extend(graph[node] - seen)
    return visited


def auxiliary_owners(identities, declarations, full_project, type_project):
    nodes = identities.nodes
    # A source declaration can itself be a private helper or an anonymous instance.
    candidates = {
        node for node, row in nodes.items() if row["auxiliary"] and node not in declarations
    }
    users = invert(full_project)
    owners = {}
    reasons = {}
    for node in sorted(candidates):
        row = nodes[node]
        module = row["module"]
        local = [identities.ids[module, p] for p in row["parent_names"]
                 if (module, p) in identities.ids]
        if local:
            owners[node], reasons[node] = local[0], "name prefix in module"
            continue
        # Lazy equations and private simp auxiliaries can be emitted in a user's module.
        visible = set(identities.imported_modules(module))
        for parent_name in row["parent_names"]:
            matches = [identities.ids[m, parent_name]
                       for m in identities.by_name.get(parent_name, ()) if m in visible]
            if len(matches) == 1:
                owners[node], reasons[node] = matches[0], "name prefix in import closure"
                break
        if node not in owners and row["instance_name"]:
            inductives = [dep for dep in type_project[node]
                          if nodes[dep]["kind"] == "inductive" and nodes[dep]["module"] == module]
            if len(inductives) == 1:
                owners[node], reasons[node] = inductives[0], "local inductive in instance type"
        if node not in owners:
            local_users = {u for u in users[node] - {node} if nodes[u]["module"] == module}
            if len(local_users) == 1 and len(users[node] - {node}) == 1:
                owners[node], reasons[node] = next(iter(local_users)), "sole local user"

    # A generated family can contain both a prefix edge and a sole-user edge in
    # opposite directions. Keep the member whose ownership has stronger evidence.
    owner_graph = {node: ({owners[node]} if node in owners else set()) for node in nodes}
    confidence = {"name prefix in module": 2, "name prefix in import closure": 1,
                  "local inductive in instance type": 1, "sole local user": 0}
    for group in cycles(owner_graph):
        keeper = min(group, key=lambda n: (confidence[reasons[n]], n))
        del owners[keeper]
        del reasons[keeper]
    return owners, reasons, candidates


def group_nodes(identities, owners):
    """Return a quotient map for ownership followed by kernel-declared mutual blocks."""
    nodes = identities.nodes
    parent = {node: node for node in nodes}

    def find(node):
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for node, owner in owners.items():
        parent[find(node)] = find(owner)
    mutual = set()
    for node, row in nodes.items():
        for name in row["mutual"]:
            other = identities.ids.get((row["module"], name))
            if other and other != node:
                mutual.add(tuple(sorted((node, other))))
                first, second = sorted((find(node), find(other)))
                parent[second] = first
        if row["constructor_of"]:
            inductive = identities.ids[row["module"], row["constructor_of"]]
            parent[find(node)] = find(inductive)
    return {node: find(node) for node in nodes}, mutual


def fold_edges(edges, groups):
    folded = set()
    for src, dst, part in edges:
        a, b = groups[src], groups.get(dst, dst)
        if a != b:
            folded.add((a, b, part))
    return folded


def condense_folded(groups, layers, preferred=()):
    """Condense the compiled dependency graph and project all layers onto its units."""
    representatives = set(groups.values())
    folded = {name: fold_edges(edges, groups) for name, edges in layers.items()}
    compiled = project_only(adjacency(representatives, folded["full"]), representatives)
    quotient = {node: node for node in representatives}
    priority = {node: i for i, node in enumerate(preferred)}
    condensed = {}
    for component in cycles(compiled):
        rep = min(component, key=lambda n: (priority.get(n, len(preferred)), n))
        quotient.update(dict.fromkeys(component, rep))
        condensed[rep] = list(component)
    return ({node: quotient[rep] for node, rep in groups.items()},
            {name: fold_edges(edges, quotient) for name, edges in folded.items()}, condensed)


def group_source_lines(groups, nodes, declarations):
    by_node = defaultdict(list)
    for node, position in declarations.items():
        by_node[groups[node], nodes[node]["module"]].append(source_interval(position))
    result = Counter()
    for (node, _), intervals in by_node.items():
        last_end = 0
        for start, end in sorted(intervals):
            result[node] += max(0, end - max(start, last_end))
            last_end = max(end, last_end)
    return result


def distances(graph, roots):
    height = dict.fromkeys(roots, 0)
    queue = deque(roots)
    while queue:
        src = queue.popleft()
        for dst in graph[src]:
            if dst not in height:
                height[dst] = height[src] + 1
                queue.append(dst)
    return height


def dominators(order, users, reachable_nodes, roots, lines):
    """Intersect already-computed predecessor dominator paths in topological order."""
    position = {node: index for index, node in enumerate(order, 1)}
    position[VIRTUAL_ROOT] = 0
    idom = {VIRTUAL_ROOT: VIRTUAL_ROOT}
    sizes, weights = Counter(), Counter()

    def intersect(a, b):
        while a != b:
            if position[a] > position[b]:
                a = idom[a]
            else:
                b = idom[b]
        return a

    for node in order:
        if node not in reachable_nodes:
            continue
        if node in roots:
            idom[node] = VIRTUAL_ROOT
        else:
            predecessors = iter(users[node] & reachable_nodes)
            common = next(predecessors)
            for other in predecessors:
                common = intersect(common, other)
            idom[node] = common
        sizes[node] = 1
        weights[node] = lines[node]

    for node in reversed(order):
        if node in idom:
            sizes[idom[node]] += sizes[node]
            weights[idom[node]] += weights[node]
    del idom[VIRTUAL_ROOT]
    return idom, sizes, weights


def chains(graph, users, lines):
    linear = {node for node in graph if len(users[node]) == len(graph[node]) == 1}
    paths = []
    for node in sorted(graph.keys() - linear):
        if not (graph[node] or users[node]):
            paths.append((node,))
        for dst in sorted(graph[node]):
            path = [node, dst]
            while path[-1] in linear:
                path.append(next(iter(graph[path[-1]])))
            paths.append(tuple(path))
    ranked = sorted(((path, sum(lines[n] for n in path)) for path in paths),
                    key=lambda item: (-len(item[0]), -item[1], item[0]))
    best = {}
    for path, weight in ranked:
        for node in path:
            best.setdefault(node, (path, weight))
    return ranked, best


def measure(adjacencies, cone, all_nodes, roots, lines, kinds):
    graph = project_only(adjacencies, cone)
    users = invert(graph)
    # graphlib emits prerequisites first. We need users before their prerequisites.
    order = list(reversed(tuple(TopologicalSorter(graph).static_order())))
    height = distances(graph, roots)
    idom, sizes, weights = dominators(order, users, height.keys(), set(roots), lines)
    membership = {node: set() for node in graph}
    for root in roots:
        membership[root].update(roots[root])
    for src in order:
        for dst in graph[src]:
            membership[dst].update(membership[src])

    depth = {}
    for node in reversed(order):
        depth[node] = max((1 + depth[dst] for dst in graph[node]), default=0)

    all_chains, best = chains(graph, users, lines)
    external = {node: adjacencies[node] - all_nodes for node in cone}
    measures = []
    for node in sorted(cone):
        path, chain_lines = best[node]
        measures.append({
            "node": node, "kind": kinds[node], "source_lines": lines[node],
            "depth": depth[node], "height": height.get(node), "project_users": len(users[node]),
            "project_prerequisites": len(graph[node]), "external_premises": len(external[node]),
            "chain": path, "chain_length": len(path), "chain_lines": chain_lines,
            "immediate_dominator": idom.get(node),
            "dominated_size": sizes.get(node), "dominated_lines": weights.get(node),
            "roots_served": sorted(membership[node]), "root_count": len(membership[node]),
        })
    return measures, all_chains, Counter(dst for destinations in external.values()
                                        for dst in destinations)
