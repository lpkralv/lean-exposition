from contextlib import ExitStack, closing
import argparse
import sqlite3, json, pathlib, re, collections, shutil, sys
def build_plan(*, target_root, graph, explicit_edges, output, main_theorem,
               workspace=".", additional_roots=(), key_count=25, interfaces=(), interface_statements=None):
    """Write v4 artifacts for a Pass A extraction and its matching source tree."""
    with ExitStack() as files:
        base = pathlib.Path(target_root)
        out = pathlib.Path(workspace) / output
        graph = pathlib.Path(workspace) / graph
        index = pathlib.Path(workspace) / explicit_edges
        c = files.enter_context(closing(sqlite3.connect(graph.resolve().as_uri() + "?mode=ro", uri=True)))
        out.mkdir(parents=True, exist_ok=True)
        _write_plan(c, main_theorem, base, out, graph, index, key_count,
                    interfaces, interface_statements, files, additional_roots)


def _write_plan(c, root, base, OUT, graph, index, key_count, configured_interfaces, interface_statements, files, additional_roots):
    requested = [root, *additional_roots]
    configured = {item["root"]: item for item in configured_interfaces}
    interfaces = {}
    c.row_factory = sqlite3.Row
    mods = {r["name"]: r["source"] for r in c.execute("select name,source from modules")}
    def strip(s):
     # Preserve newlines and token separation; Lean supports nested block comments.
     out=[]; i=0; depth=0; string=False; quoted=False
     while i<len(s):
      if depth:
       if s.startswith('/-',i): depth+=1; i+=2
       elif s.startswith('-/',i): depth-=1; i+=2
       else:
        if s[i]=='\n': out.append('\n')
        i+=1
      elif string:
       out.append(s[i])
       if s[i]=='\\' and i+1<len(s): i+=1; out.append(s[i])
       elif s[i]=='"': string=False
       i+=1
      elif quoted:
       out.append(s[i]); quoted=s[i]!='»'; i+=1
      elif s.startswith('--',i):
       out.append(' '); j=s.find('\n',i); i=len(s) if j<0 else j
      elif s.startswith('/-',i): out.append(' '); depth=1; i+=2
      else:
       ch=s[i]; out.append(ch); string=ch=='"'; quoted=ch=='«'; i+=1
     assert not depth
     return ''.join(out).strip()
    def source_path(module):
        path = base / mods[module]
        if configured and not path.resolve().is_relative_to(base.resolve()):
            raise ValueError(f"Source outside copied project: {module}")
        return path

    def slice_range(r):
     rg=json.loads(r['source_range']) if r['source_range'] else None
     if not rg or not mods[r['module']]:return None
     s=source_path(r["module"]).read_text().splitlines(keepends=True)
     a,b,z,w=rg[:4]
     def cut(line,units):return line.encode('utf-16-le')[:units*2].decode('utf-16-le')
     if a==z: txt=cut(s[a],w)[len(cut(s[a],b)):]
     else: txt=s[a][len(cut(s[a],b)):] + ''.join(s[a+1:z]) + (cut(s[z],w) if w else '')
     return strip(txt)
    if configured:
        if __package__:
            from .interface_closure import bounded_graph
            from .interface_statements import verified_statements
        else:
            from interface_closure import bounded_graph
            from interface_statements import verified_statements

        # Pass A qualifies IDs by module when Lean emits local copies of a name.
        candidates = collections.defaultdict(dict)
        for node, name, module in c.execute("select id,name,module from nodes"):
            if name in configured:
                candidates[name][module] = node
        for name, matches in candidates.items():
            item = configured[name]
            module = item.get("module")
            if module is None:
                if len(matches) > 1:
                    modules = ", ".join(sorted(matches))
                    raise ValueError(f"Ambiguous interface {name} is defined in {modules}. Set 'module' to its defining module.")
                module = next(iter(matches))
            if module not in matches:
                raise ValueError(f"Interface {name} is not defined in configured module {module}")
            interfaces[matches[module]] = item
        N, full, types, representative, closure_report = bounded_graph(c, root, interfaces.keys())
        ALL = N
        file = pathlib.Path(interface_statements or OUT / "interface-statements.json")
        statements = verified_statements(c, base, file, interfaces, root)
    else:
        roots = [row[0] for row in c.execute("select node from roots")]
        if set(roots) != set(requested):
            raise ValueError(f"Expected a graph extracted for {root}, found roots {roots}")
        N = {r["id"]: dict(r) for r in c.execute("select * from nodes where in_cone=1 and id=representative")}
        ALL = {r["id"]: dict(r) for r in c.execute("select * from nodes where id=representative")}
        representative = {r['id']:r['representative'] for r in c.execute('select id,representative from nodes')}
        full = {n: set() for n in ALL}
        types = {n: set() for n in ALL}
        for src, dst, part in c.execute(
            "select src,dst,part from edges where stage='folded' and graph='full' and included=1 and external=0"
        ):
            full[src].add(dst)
            if part == 'type': types[src].add(dst)
    library = {n: set() for n in N}
    edge_stage = 'raw' if configured else 'folded'
    for src, dst in c.execute(
        "select src,dst from edges where stage=? and graph='explicit' and included=1 and external=1", (edge_stage,)
    ):
        caller = representative.get(src)
        if caller in N and caller not in interfaces:
            library[caller].add(dst)
    if configured:
        for src, dst in c.execute("select src,dst from edges where stage='raw' and graph='full' "
                                  "and part='type' and included=1 and external=1"):
            if src in N and src in interfaces:
                library[src].add(dst)

    indexed_ids = {(module, name): node for node, module, name in c.execute("select id,module,name from nodes")}
    project_names = {name for _, name in indexed_ids}

    def indexed_rep(row, endpoint):
        module, name = row[endpoint + '_module'], row[endpoint]
        node = indexed_ids.get((module, name))
        if node is None:
            return f"{module}::{name}" if name in project_names else name
        return representative.get(node, node)

    covered = collections.defaultdict(list)
    for name in requested:
        covered[representative[name]].append(name)
    selected = list(covered)
    condensed = collections.defaultdict(list)
    sources = {n: statements[n] if n in interfaces else slice_range(row) for n, row in N.items()}
    # Older Pass A databases predate SCC condensation.
    if c.execute("select 1 from sqlite_master where type='table' and name='condensed_members'").fetchone():
        for row in c.execute("select nodes.* from condensed_members join nodes on nodes.id=member order by member"):
            name = row["id"]
            rep = representative.get(name)
            if rep in N and rep not in interfaces and name not in interfaces:
                condensed[rep].append(name)
                if name not in sources:
                    sources[name] = slice_range(row)
    condensed = {rep: names for rep, names in condensed.items() if len(names) > 1}
    missing = {n for names in condensed.values() for n in names if sources[n] is None}
    if missing:
        if __package__:
            from .interface_statements import compiled_declarations
        else:
            from interface_statements import compiled_declarations
        for n, _, declaration in compiled_declarations(c, base, missing, root, bodies=True):
            sources[n] = declaration
    # A theorem in a type is transparent for this test: follow its type, never its proof.
    def statement_definitions(n):
        seen, defs, todo = set(), set(), list(types[n])
        while todo:
            d = todo.pop()
            if d in seen: continue
            seen.add(d)
            if ALL[d]['kind'] == 'theorem': todo.extend(types[d])
            else: defs.add(d)
        return defs
    stmtdefs = {n: statement_definitions(n) for n in N}
    classical = {n for n in N if N[n]['kind']=='theorem' and not stmtdefs[n]}
    # Count actual compiled users within the cone, including uses through definitions.
    E = {n: full[n] & N.keys() for n in N}
    users = {n:set() for n in N}
    for s, ds in E.items():
        for d in ds: users[d].add(s)
    parent = {n: next(iter(users[n])) for n in N
              if N[n]['kind']=='theorem' and len(users[n]) == 1 and n not in selected
              and n not in interfaces and users[n].isdisjoint(interfaces)}
    def owner_of(n):
        seen=set()
        while n in parent:
            assert n not in seen, ('absorption cycle', n)
            seen.add(n); n=parent[n]
        return n
    owner = {n:owner_of(n) for n in N}
    groups = collections.defaultdict(list)
    for n, k in owner.items(): groups[k].append(n)
    def signature(n):
        s = sources[n]
        if n in interfaces: return s
        if s is None: return None
        # A top-level `let` in the type has its own :=; it is part of the
        # statement, not the separator between the declaration and its proof.
        depth=0; in_string=False; i=0; last_assignment=-1
        while i < len(s)-1:
            ch=s[i]
            if ch=='"' and (i==0 or s[i-1]!='\\'): in_string=not in_string
            if not in_string:
                if ch in '([{': depth+=1
                elif ch in ')]}': depth-=1
                elif ch==':' and s[i+1]=='=' and depth==0:
                    line = s[max(s.rfind('\n', 0, i)+1, last_assignment+2):i]
                    if not re.search(r'\blet\b', line): return s[:i].strip()
                    last_assignment=i
            i+=1
        return s
    sigs={n:signature(n) for n in sources}
    def prooflines(n):
        s=sources[n]; sig=sigs[n]
        return None if s is None or sig==s else s[len(sig):].count('\n')+1
    def category(n):
        if n in selected: return 'spine'
        if n in interfaces: return 'standard_inputs'
        if N[n]['kind']=='definition': return 'glossary'
        if n in classical: return 'standard_inputs'
        if len(users[n])>1 and prooflines(n) is not None and prooflines(n)<=5: return 'project_facts'
        return 'spine'
    categories={k:category(k) for k in groups}
    assert all(categories[n]=='spine' for n in selected)
    # Source sites provide token order, including private names and folded helpers.
    sites = collections.defaultdict(dict)
    for line in files.enter_context(index.open()):
        row=json.loads(line); s=indexed_rep(row, 'src'); d=indexed_rep(row, 'dst')
        if s in N and s not in interfaces and d in N and d != s and row['sites']:
            pos=min(tuple(x[:2]) for x in row['sites'])
            if d not in sites[s] or pos < sites[s][d]: sites[s][d]=pos
    # Within each owner visit the primary first, then absorbed declarations in their first-reference order.
    def ordered_members(k):
        result=[]; seen=set()
        def visit(n):
            if n in seen: return
            seen.add(n); result.append(n)
            for d in sorted((d for d in E[n] if owner[d]==k), key=lambda d:(sites[n].get(d,(10**9,10**9)), d)): visit(d)
        visit(k)
        for n in sorted(groups[k]): visit(n)
        return result
    members={k:ordered_members(k) for k in groups}
    deps={k:[] for k in groups}; edge_kind={}
    for k in groups:
        found={}
        for i,n in enumerate(members[k]):
            for d in E[n]:
                target=owner[d]
                if target==k: continue
                key=(i, *sites[n].get(d,(10**9,10**9)), d)
                if target not in found or key<found[target]: found[target]=key
                if d in sites[n]: edge_kind[(k,target)]='explicit'
        deps[k]=sorted(found,key=lambda x:found[x])
    # Preorder through facts and definitions as well, associating their first use with the
    # current spine unit. Source-less or implicit dependencies follow explicit references.
    order=[]; visited=set(); first={}; uses=collections.defaultdict(set)
    def walk(k, current=None):
        if categories[k]=='spine':
            if k in visited: return
            current=k; order.append(k)
        elif current is not None:
            first.setdefault(k,current); uses[k].add(current)
        if k in visited: return
        visited.add(k)
        for d in deps[k]: walk(d,current)
    for name in selected: walk(name)
    # Account for implicit or disconnected nodes without fabricating a first user.
    unreachable=sorted(set(groups)-visited)
    for k in unreachable: walk(k)
    # Calculate all spine users of glossary definitions, including dependencies of inputs.
    for sp in order:
        seen=set()
        def collect(k):
            if k in seen: return
            seen.add(k)
            if k != sp and categories[k]=='spine': return
            if categories[k]=='glossary': uses[k].add(sp)
            for d in deps[k]: collect(d)
        collect(sp)
    # Project the graph through non-spine nodes, then compute standard dominators.
    spdeps={}
    for sp in order:
        reached=set(); seen=set()
        def project(k):
            for d in deps[k]:
                if categories[d]=='spine':
                    if d != sp: reached.add(d)
                elif d not in seen:
                    seen.add(d); project(d)
        project(sp); spdeps[sp]=reached
    reachable=set()
    def reach(k):
        if k in reachable:return
        reachable.add(k)
        for d in spdeps[k]:reach(d)
    for name in selected: reach(name)
    preds={n:set() for n in reachable}
    for n in reachable:
        for d in spdeps[n] & reachable: preds[d].add(n)
    dom={n:({n} if n in selected else set(reachable)) for n in reachable}
    while True:
        new={n:{n} for n in selected}
        for n in reachable-set(selected):
            new[n]={n} | (set.intersection(*(dom[p] for p in preds[n])) if preds[n] else set())
        if new==dom:break
        dom=new
    idom=dict.fromkeys(selected)
    for n in reachable-set(selected):
        candidates=dom[n]-{n}
        idom[n]=max(candidates,key=lambda x:len(dom[x])) if candidates else None
    def domdepth(n):
        if n not in idom:return None
        depth=0
        while idom[n] is not None: n=idom[n]; depth+=1
        return depth
    # Extract explicit binder groups; preserve the complete signature for implicit section variables.
    def hypotheses(n):
        s=sigs[n]
        if s is None:return None
        m=re.search(r'\b(?:theorem|lemma)\s+[^\s(:{\[]+',s)
        if not m:return []
        rest=s[m.end():]; out=[]; i=0
        while i<len(rest):
            if rest[i]==':' and not rest.startswith(':=',i):break
            if rest[i] not in '([{': i+=1; continue
            start=i; stack=[rest[i]]; i+=1
            while i<len(rest) and stack:
                if rest[i] in '([{':stack.append(rest[i])
                elif rest[i] in ')]}':stack.pop()
                i+=1
            group=rest[start:i]; inner=group[1:-1]; level=0; split=None
            for j,ch in enumerate(inner):
                if ch in '([{':level+=1
                elif ch in ')]}':level-=1
                elif ch==':' and level==0:split=j;break
            if split is not None:
                out.append({'names':inner[:split].strip(), 'type':inner[split+1:].strip(), 'binder':group[0]+group[-1], 'lean':group})
            elif group.startswith('['):out.append({'names':None,'type':inner.strip(),'binder':'[]','lean':group})
        return out
    def private(n):return n.startswith('_private.') or '._private.' in n
    main_defs=set().union(*(stmtdefs[n] for n in selected))
    def size(ns):return sum(N[n]['source_lines'] or 0 for n in ns)
    def component_slices(n):
        return [{'id': d, 'statement': sigs[d], 'proof': definition_body(d),
                 'origin': 'compiled' if d in missing else 'source'} for d in condensed[n]]

    def record(k):
        ns=members[k]; sig=sigs[k]; s=sources[k]
        result={'id':k,'private':private(k),'category':categories[k], 'statement':sig,
                'absorbed_members':[{'id':n,'private':private(n),'lean':sources[n],'classical':n in classical,'source_line_count':N[n]['source_lines']} for n in ns[1:]],
                'source_line_count':size(ns),'primary_source_line_count':N[k]['source_lines'],
                'citations':deps[k], 'library_citations':sorted(set().union(*(library[n] for n in ns)))}
        if k in covered:
            result['covered_roots'] = covered[k]
        if k in condensed:
            result['condensed_members'] = component_slices(k)
        for absorbed in result['absorbed_members']:
            n = absorbed['id']
            if n in condensed:
                absorbed['condensed_members'] = component_slices(n)
        if k in interfaces:
            result['interface'] = interfaces[k]
            result['interface_verified'] = True
        if categories[k]=='spine':
            result.update(lean=s,signature_hypotheses=hypotheses(k), statement_project_definitions=sorted(stmtdefs[k]),
              auxiliary_object=bool(stmtdefs[k]-main_defs), auxiliary_definitions=sorted(stmtdefs[k]-main_defs),
              dominator_parent=idom.get(k),dominator_depth=domdepth(k))
        else: result['first_spine_unit']=first.get(k)
        if categories[k]=='glossary':
            result['lean_body']=None if s is None or sig==s else s[len(sig):].lstrip()[2:].strip()
            result['spine_units_using_definition']=[sp for sp in order if sp in uses[k]]
        return result
    # Direct unit citations include references made by absorbed members, as in v2.
    # Dominator scores include each dominated spine unit's absorbed source lines once.
    dominated_lines = {k: sum(size(groups[d]) for d in reachable if k in dom[d])
                       if k in reachable else size(groups[k]) for k in order}
    direct_spine = {k: [d for d in deps[k] if categories[d] == 'spine'] for k in order}
    mandatory = set(selected).union(*(direct_spine[n] for n in selected))
    ranked = sorted((k for k in order if k not in mandatory),
                    key=lambda k: (-dominated_lines[k], -size(groups[k]), k))
    keys = mandatory | set(ranked[:max(0, key_count - len(mandatory))])

    def definition_body(n):
        s, sig = sources.get(n), sigs.get(n)
        return None if s is None or sig == s else s[len(sig):].lstrip()[2:].strip()

    # Resolve each simple named binder against actual compiled type edges, not spelling alone.
    premises = []
    for selected_root in selected:
        for h in hypotheses(selected_root) or []:
            matches = [d for d in types[selected_root] if ALL[d]['kind'] == 'definition'
                       and d.split('.')[-1] == h['type']]
            if len(matches) == 1:
                d = matches[0]
                # Only Prop-valued declarations qualify.
                if re.search(r':\s*Prop\s*$', sigs[d] or ''):
                    premises.append({'name': d, 'binder': h['names'], 'statement': h['lean'],
                                     'definition_statement': sigs[d], 'definition_body': definition_body(d)})
            elif not matches and re.fullmatch(r'[\w.]+', h['type']):
                # External named hypotheses are recorded explicitly, with unavailable bodies.
                external = c.execute("select 1 from edges where stage='folded' and graph='full' and src=? and dst=? and part='type' and external=1 and included=1", (selected_root, h['type'])).fetchone()
                if external:
                    premises.append({'name': h['type'], 'binder': h['names'], 'statement': h['lean'],
                                     'definition_statement': None, 'definition_body': None, 'external': True})
            else:
                assert len(matches) <= 1, (h, matches)

    # Start with definitions directly present in the statement's compiled type; then
    # follow definition dependencies only, never traversing a theorem proof or type.
    def pack_definitions(k):
        seen, todo = set(), [d for d in types[k] if ALL[d]['kind'] == 'definition']
        while todo:
            d = todo.pop()
            if d in seen: continue
            seen.add(d)
            todo.extend(x for x in full[d] if ALL[x]['kind'] == 'definition' and x not in seen)
        return sorted(seen)

    for k in order:
        # Mutate the generated record below through an enrichment wrapper.
        assert all(d in N for d in pack_definitions(k)), k

    # The member traversal follows each proof's first indexed reference recursively.
    # Local `let` expressions in signatures stay in the signature itself. Definitions
    # referenced by a signature are expanded just as they are in the parent pack.
    internal = {}
    for k in keys:
        parent_defs = set(pack_definitions(k))
        steps = []
        for n in members[k][1:]:
            if N[n]['kind'] != 'theorem':
                continue
            defs = pack_definitions(n)
            if (N[n]['source_lines'] or 0) < 15 and not defs:
                continue
            assert all(d in N for d in defs), n
            number = len(steps) + 1
            steps.append({'name': n, 'order': number, 'lines': N[n]['source_lines'],
                          'file': f'statements/internal/{order.index(k)+1}-{number}.lean.txt',
                          '_definitions': [d for d in defs if d not in parent_defs]})
        internal[k] = steps
    old_record = record
    def record(k):
        result = old_record(k)
        if categories[k] == 'spine':
            result.update(key=k in keys, key_score={'dominated_source_lines': dominated_lines[k],
                          'own_source_lines': size(groups[k])},
                          direct_spine_units=direct_spine[k])
            if k in keys:
                result['statement_pack'] = f'statements/{order.index(k)+1}.lean.txt'
                result['statement_pack_definitions'] = pack_definitions(k)
                result['internal_steps'] = [{key: value for key, value in step.items() if key != '_definitions'}
                                            for step in internal[k]]
        else:
            result.update(key=False)
        return result

    pack_dir = OUT / 'statements'
    pack_dir.mkdir(exist_ok=True)
    for old in pack_dir.glob('*.lean.txt'): old.unlink()
    internal_dir = pack_dir / 'internal'
    internal_dir.mkdir(exist_ok=True)
    for old in internal_dir.glob('*.lean.txt'): old.unlink()
    def show(n, value):
        return f'-- {n}\n{value if value is not None else "-- Source unavailable"}\n'
    for i,k in enumerate(order, 1):
        if k not in keys: continue
        chunks = [f'-- Key result {i}: {k}\n', show('Statement', sigs[k])]
        for name in condensed.get(k, ()):
            if name != k:
                chunks.append(show(f"Component member {name}", sigs[name]))
        chunks.append('-- Project definitions in statement (transitive through definitions only)\n')
        for d in pack_definitions(k):
            chunks.append(show(d, sources[d]))
        chunks.append('-- Direct spine-unit statements\n')
        for d in direct_spine[k]: chunks.append(show(d, sigs[d]))
        (pack_dir / f'{i}.lean.txt').write_text('\n'.join(chunks))
        for step in internal[k]:
            n = step['name']
            chunks = [f'-- Internal step {step["order"]} of key result {i}: {n}\n',
                      f'-- Source lines: {step["lines"]}\n', show('Statement', sigs[n]),
                      '-- Additional project definitions in statement (transitive through definitions only)\n']
            for d in step['_definitions']:
                chunks.append(show(d, sources[d]))
            (OUT / step['file']).write_text('\n'.join(chunks))
    chunks = ['-- Named premises of the main theorem\n']
    for p in premises:
        chunks.append(show(p['name'] + ' hypothesis', p['statement']))
        if p['definition_statement'] is None:
            chunks.append('-- External definition; source body unavailable in the project graph.\n')
        else:
            chunks.append(show(p['name'] + ' definition', p['definition_statement'] + ' :=\n' + p['definition_body']))
    (pack_dir / 'premises.lean.txt').write_text('\n'.join(chunks))
    # Exact indexed references, including all occurrences (the ordering index above keeps
    # only the first one). Positions are zero-based UTF-16 source coordinates.
    references = collections.defaultdict(list)
    for line in files.enter_context(index.open()):
        row = json.loads(line)
        src, dst = indexed_rep(row, 'src'), indexed_rep(row, 'dst')
        if src in N and src not in interfaces:
            for site in row['sites']:
                references[src].append((dst or row['dst'], site))
    module_lines = {}
    for module in {v['module'] for v in N.values() if v['source_range'] and mods[v['module']]}:
        raw = source_path(module).read_text()
        # Sentinels stop strip() from removing leading or trailing newlines.
        module_lines[module] = strip('SENTINEL\n' + raw + '\nSENTINEL').splitlines()[1:-1]
    def line_text(n, line):
        lines = module_lines[N[n]['module']]
        return lines[line] if 0 <= line < len(lines) else ''
    def source_bounds(n):
        return json.loads(N[n]['source_range'])[:4] if sources[n] is not None and N[n]['source_range'] else None
    def utf16_index(s, column):
        return len(s.encode('utf-16-le')[:column * 2].decode('utf-16-le'))
    def source_uses(target):
        found = []
        for caller in sorted(N):
            if caller == target: continue
            bounds = source_bounds(caller)
            if not bounds: continue
            for dst, site in sorted(references[caller], key=lambda x: x[1]):
                if dst != target: continue
                a, b = max(bounds[0], site[0] - 4), min(bounds[2], site[2] + 4)
                context = []
                for line in range(a, b + 1):
                    text = line_text(caller, line)
                    if line == bounds[2]: text = text[:utf16_index(text, bounds[3])]
                    if line == bounds[0]: text = text[utf16_index(text, bounds[1]):]
                    context.append(f'-- {line + 1}: {text}')
                found.append({'caller': caller, 'line': site[0] + 1, 'site': site,
                              'context': '\n'.join(context)})
        return found
    def mentioned_definitions(n):
        # Compiled edges include notation and implicit dependencies; keep only project
        # definitions for which the cone has source, and expand their dependencies.
        seen, todo = set(), [d for d in full[n] if d in N and N[d]['kind'] == 'definition']
        while todo:
            d = todo.pop()
            if d in seen: continue
            seen.add(d)
            todo.extend(x for x in full[d] if x in N and N[x]['kind'] == 'definition' and x not in seen)
        return sorted(seen)
    def facts_for(n, definitions, calls):
        bounds = source_bounds(n)
        numeric, constants, splits, subtract = [], [], [], []
        if bounds:
            raw_lines = module_lines[N[n]['module']][bounds[0]:bounds[2] + 1]
            leading = next((i for i, text in enumerate(raw_lines) if text.strip()), 0)
            statement_last_line = bounds[0] + leading + (sigs[n] or '').count('\n')
            for line in range(bounds[0], bounds[2] + 1):
                text = line_text(n, line)
                if line == bounds[2]: text = text[:utf16_index(text, bounds[3])]
                if line == bounds[0]: text = text[utf16_index(text, bounds[1]):]
                part = 'statement' if line <= statement_last_line else 'proof'
                for m in re.finditer(r'(?<![\w.])\d+(?:\.\d+)?(?![\w])', text):
                    numeric.append({'value': m.group(), 'line': line + 1, 'part': part})
                for m in re.finditer(r'\bby_cases\b\s*(?:[\w₀-₉]+\s*:\s*)?([^\n]+)|\brcases\b([^\n]+)|\bif\b\s+(.+?)\s+\bthen\b', text):
                    if m.group(2) and not re.search(r'=|≤|≥|<|>|\ble\b|\blt\b', m.group(2)): continue
                    splits.append({'kind': 'by_cases' if m.group(1) else 'rcases' if m.group(2) else 'if',
                                   'condition': (m.group(1) or m.group(2) or m.group(3)).strip(), 'line': line + 1, 'part': part})
            for dst, site in references[n]:
                if bounds[0] <= site[0] <= bounds[2]:
                    constants.append({'name': dst, 'line': site[0] + 1,
                                      'part': 'statement' if site[0] <= statement_last_line else 'proof'})
        for d in definitions:
            db = source_bounds(d)
            if not db: continue
            names = {x.split('.')[-1] for x in full[d] if x in N and N[x]['kind'] == 'definition'}
            for line in range(db[0], db[2] + 1):
                text = line_text(d, line)
                for m in re.finditer(r'(?:-|\+\s*-)\s*\(?\s*([\w.]+)', text):
                    if m.group(1).split('.')[-1] in names:
                        subtract.append({'definition': d, 'line': line + 1, 'expression': text.strip(), 'subtracted': m.group(1)})
        params = []
        for h in hypotheses(n) or []:
            if h['names'] and h['binder'] in ('()', '{}', '⦃⦄'):
                for name in h['names'].split():
                    if re.fullmatch(r'[\w₀-₉]+', name): params.append({'parameter': name, 'binder': h['binder'], 'values': []})
        # Quantifiers in the proposition are parameters too, though applications of
        # the theorem do not in general instantiate those bound variables directly.
        for m in re.finditer(r'[∀]\s*([^,:(){}]+)\s*:', sigs[n] or ''):
            for name in m.group(1).split():
                if re.fullmatch(r'[\w₀-₉]+', name) and not any(p['parameter'] == name for p in params):
                    params.append({'parameter': name, 'binder': '∀', 'values': []})
        # Only record unambiguous named arguments and consecutive simple positional
        # arguments. Unobserved and implicit applications are deliberately left empty.
        explicit_params = [p for p in params if p['binder'] == '()']
        simple = r'(?:-?\d+|[A-Za-z_][\w.₀-₉]*|\([^()\n]+\))'
        for call in calls:
            site = call['site']; text = line_text(call['caller'], site[2]); tail = text[utf16_index(text, site[3]):]
            for p in params:
                for m in re.finditer(r'\(\s*' + re.escape(p['parameter']) + r'\s*:=\s*(' + simple + r')\s*\)', tail):
                    p['values'].append({'value': m.group(1), 'caller': call['caller'], 'line': call['line'], 'form': 'named'})
            # Named arguments or punctuation at the beginning make positional mapping uncertain.
            rest = tail
            for p in explicit_params:
                m = re.match(r'\s+(' + simple + r')(?=\s|$|[),;])', rest)
                if not m or ':=' in m.group(1): break
                p['values'].append({'value': m.group(1), 'caller': call['caller'], 'line': call['line'], 'form': 'positional'})
                rest = rest[m.end():]
        return {'declaration': n, 'numeric_literals': numeric, 'named_constants': constants,
                'case_splits': splits, 'definition_subtractions': subtract, 'parameters': params}
    slice_dir = OUT / 'slices'
    slice_dir.mkdir(exist_ok=True)
    for old in slice_dir.glob('*.lean.txt'):
        old.unlink()
    for old in slice_dir.glob('*.facts.json'):
        if old.is_file(): old.unlink()
    slice_entries = []
    for i, k in enumerate(order, 1):
        if k not in keys: continue
        targets = [(str(i), k)] + [(f'{i}-{step["order"]}', step['name']) for step in internal[k] if (step['lines'] or 0) >= 20]
        for ident, n in targets:
            definitions, calls = mentioned_definitions(n), source_uses(n)
            chunks = [f'-- Slice {ident}: {n}\n', show('Statement', sigs[n]), show('Proof', definition_body(n))]
            for member in condensed.get(n, ()):
                if member != n:
                    chunks.append(show(f"Component member {member}", sources[member]))
            chunks.append('-- Project definitions mentioned in statement or proof (including definition dependencies)\n')
            for d in definitions: chunks.append(show(d, sources[d]))
            chunks.append('-- Call sites (source lines, one-based; up to four lines of context on each side)\n')
            for call in calls:
                chunks.append(f'-- Caller: {call["caller"]}; use at line {call["line"]}\n{call["context"]}\n')
            path = slice_dir / f'{ident}.lean.txt'
            path.write_text('\n'.join(chunks))
            facts = facts_for(n, definitions, calls)
            (slice_dir / f'{ident}.facts.json').write_text(json.dumps(facts, indent=2, ensure_ascii=False) + '\n')
            slice_entries.append({'id': ident, 'declaration': n, 'slice': str(path.relative_to(OUT)),
                                  'facts': f'slices/{ident}.facts.json', 'call_sites': len(calls)})
    output={'main_theorem':root,'premises':premises,'main_statement_project_definitions':sorted(main_defs),
     'glossary':[record(k) for k in sorted(groups) if categories[k]=='glossary'],
     'standard_inputs':[record(k) for k in sorted(groups) if categories[k]=='standard_inputs'],
     'project_facts':[record(k) for k in sorted(groups) if categories[k]=='project_facts'],
     'spine_units':[record(k) for k in order],
     'citation_graph':{k:[{'target':d,'source_reference':edge_kind.get((k,d))=='explicit'} for d in deps[k]] for k in groups},
     'unreachable_from_main':unreachable, 'slices':slice_entries}
    if condensed:
        output["condensed_components"] = condensed
    if additional_roots:
        output["roots"] = requested
    (OUT/'units4.json').write_text(json.dumps(output,indent=2,ensure_ascii=False)+'\n')
    shutil.copy2(graph,OUT/'oplog.sqlite')
    d=files.enter_context(closing(sqlite3.connect(OUT/'oplog.sqlite'))); d.execute('delete from oplog')
    for k in groups:
        for n in members[k]:
            d.execute('insert into oplog(op,node,note) values(?,?,?)',('explain' if categories[k] in ('spine','glossary') else 'prune',n,('absorbed into '+k if n!=k else categories[k])))
    d.commit()
    rows=d.execute('select count(*),count(distinct node) from oplog').fetchone()
    if rows != (len(N), len(N)) or {row[0] for row in d.execute("select node from oplog")} != set(N):
        raise ValueError(f"Operation log does not exactly cover the cone for {root}")
    counts=collections.Counter(categories.values())
    classlines=sum(N[n]['source_lines'] or 0 for n in classical)
    spinelines=sum(size(groups[k]) for k in groups if categories[k]=='spine')
    total=size(N)
    title = f"# {', '.join(requested)} planner v4"
    lines=[title,'','## Counts','']
    for cat in ('glossary','standard_inputs','project_facts','spine'):lines.append(f'- {cat.replace("_"," ").capitalize()}: {counts[cat]}')
    lines += [f'- Absorbed theorem declarations: {sum(len(ns)-1 for ns in groups.values())}',f'- Cone nodes: {len(N)}',f'- Classical theorem source lines: {classlines} / {total} ({(100*classlines/total if total else 0):.1f}%)',f'- Source lines in spine units, including absorbed members: {spinelines} / {total} ({(100*spinelines/total if total else 0):.1f}%)','','Classical source lines and spine-unit lines can overlap when a classical theorem is absorbed into a spine unit. Line counts are indexed source spans; source-less declarations contribute zero.','','## Spine outline','']
    for i,k in enumerate(order,1):
     lines.append(f'{i}. `{k}` — {size(groups[k])} lines; {len(groups[k])-1} absorbed; dominator depth {domdepth(k) if domdepth(k) is not None else "unavailable"}')
    lines += ['', '## Key results', '', 'Score: dominated spine-unit source lines, then own unit source lines. The main theorem and its direct spine citations are mandatory.', '']
    for i,k in enumerate(order, 1):
     if k in keys: lines.append(f'{i}. `{k}` — score ({dominated_lines[k]}, {size(groups[k])})')
    sliced_keys = len(keys - interfaces.keys())
    lines += ['', '## Proof slices', '', f'- Slices: {len(slice_entries)} ({sliced_keys} key results; {len(slice_entries)-sliced_keys} internal steps of at least 20 source lines).', f'- Call sites: {sum(x["call_sites"] for x in slice_entries)}.', '', 'Facts are lexical and indexed: explicit source references identify named constants and callers; simple argument extraction is conservative and does not elaborate Lean or recover implicit arguments. Source lines are one-based. Case-split and subtraction patterns are approximate.', '', '## Operation log check','',f'PASS: {len(N)} cone nodes, {rows[0]} rows, {rows[1]} distinct nodes; exact node-set equality. See `oplog.sqlite`.','','## Method and limitations','', 'Classification follows folded compiled type edges recursively through theorem types; any reachable project non-theorem makes the statement project-specific. Compiled cone users drive absorption, including users that are definitions. Source references order dependencies, with compiled-only references sorted after indexed references. Traversal passes through facts and definitions; a spine unit appears at its first visit. Dominators are calculated on the compiled citation graph projected onto spine units. Auxiliary flags compare folded compiled statement definitions with those of the main theorem.', '', 'Signatures and binder groups come from stripped indexed source, so implicit section variables are not reconstructed; the full stripped signature is retained. Statements and definition bodies can be null when source is unavailable. Inputs and project facts are statements only; absorbed declarations carry their source for accounting, but do not imply their proofs should be printed. A first spine unit can be null for disconnected declarations. The compiled graph includes implicit dependencies and may therefore add edges absent from the source.', '',f'Groups not reached from the main theorem before fallback: {len(unreachable)}.', '']
    spine = [{'name': item['id'], 'statement': item['statement']}
             for item in output['spine_units'] + output['project_facts']]
    (OUT / 'spine.json').write_text(json.dumps(spine, indent=2, ensure_ascii=False) + '\n')
    if configured:
        lines.extend(closure_report)
        lines.extend(["", "Interface statements retained:"])
        for n in sorted(N.keys() & interfaces.keys()):
            lines.append(f"- `{n}` — {interfaces[n]['exposition']} ({interfaces[n]['url']})")
        if N.keys().isdisjoint(interfaces):
            lines.append("- None")
        lines.append('')
    (OUT/'plan4.md').write_text('\n'.join(lines))
    print(counts,'absorbed',sum(len(ns)-1 for ns in groups.values()),'lines',classlines,spinelines,total,'unreachable',unreachable)


def main():
    if sys.argv[1:] == ["--pipeline-config"]:
        build_plan(**(json.load(sys.stdin)))
    else:
        parser = argparse.ArgumentParser(description=build_plan.__doc__)
        parser.add_argument("--project", dest="target_root", required=True)
        parser.add_argument("--graph", required=True)
        parser.add_argument("--explicit-edges", required=True)
        parser.add_argument("--out-dir", dest="output", required=True)
        parser.add_argument("--root", dest="main_theorem", required=True)
        parser.add_argument("--key-count", type=int, default=25)
        build_plan(**vars(parser.parse_args()))


if __name__ == "__main__":
    main()
