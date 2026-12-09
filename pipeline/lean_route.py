"""Find a candidate route between Lean declarations without elaborating the archive."""

from collections import defaultdict, deque
from contextlib import closing, contextmanager
import fcntl
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from sys import intern
from tempfile import NamedTemporaryFile
from time import monotonic, sleep


IDENT = r"(?:«[^»\n]+»|[^\W\d][\w'!?]*)"
NAME = rf"{IDENT}(?:\.{IDENT})*"
MENTION = re.compile(NAME)
TRIVIA = re.compile(r'/\-|--[^\n]*|"(?:\\.|[^"\\])*"|«[^»\n]*»')
BLOCK_DELIMITER = re.compile(r"/-|-/")
NON_NEWLINE = re.compile(r"[^\n]")
COMMAND = re.compile(
    r"^[ \t]*(?:@\[[^\n]*?\][ \t]*)*"
    r"(?:(?:private|protected|noncomputable|unsafe|partial|scoped|local)[ \t]+)*"
    rf"(?:(?P<kind>theorem|lemma|def|abbrev|axiom|constant|opaque|inductive|structure|class|instance)"
    rf"[ \t]+(?P<declaration>{NAME})"
    rf"|namespace[ \t]+(?P<namespace>{NAME})"
    r"|open[ \t]+(?P<open>[^\n]+)"
    r"|variable[s]?[ \t]+(?P<variable>[^\n]+)"
    r"|(?P<section>section|end)\b"
    r"|(?:example|instance|export|set_option|attribute|include|omit|universe|syntax|macro|notation)\b"
    r"|#\w+|@\[)",
    re.MULTILINE,
)
BODY_START = re.compile(r":=|\bwhere\b|^[ \t]*\||[(){}\[\]⦃⦄]", re.MULTILINE)
SIGNATURE_TOKEN = re.compile(rf"{NAME}|[:(),{{}}\[\]⦃⦄→∀∃∧]|->")
INLINE_CONSTRUCTION = re.compile(rf"(?<![\w'!?.])({NAME})\s+⟨")
FIRST_ARGUMENT_TYPE = re.compile(rf"^\s*\(\s*{IDENT}\s*:\s*({NAME})\s*\)")
ASSIGNMENT_LABEL = re.compile(rf"(?m)(^[ \t]+|[({{,][ \t]*){NAME}[ \t]*(?=:=)")
TYPED_BINDER = re.compile(rf"[({{⦃\[]\s*({IDENT}(?:\s+{IDENT})*)\s*:(?![=:])")
LOCAL_BINDER = re.compile(
    rf"(?<![.\w'!?])(?:(?:have|let|suffices|haveI|letI)\s+(?P<single>{IDENT})"
    r"|(?:obtain|let)\s++(?P<pattern>[^:=\n]*+(?:\n[ \t]++[^:=\n]*+)*+)(?=\s*:)"
    r"|(?:fun|λ)\s++(?P<lambda>(?:(?!=>|⇒)[^\n])*+"
    r"(?:\n[ \t]++(?:(?!=>|⇒)[^\n])*+)*+)(?==>|⇒)"
    r"|(?:intro|rintro|rename_i)\b[ \t]+(?P<intro>[^\n;<>]+))"
)
NON_REFERENCES = frozenset("""
  at key this with from using by fun λ forall let in if then else match do return where
  funext have haveI letI show suffices obtain intro intros rintro rename_i rcases cases
  induction case next first all_goals any_goals repeat repeat' try focus fail skip
  exact exact? apply apply? refine refine' assumption specialize revert generalize
  change clear constructor left right use existsi exfalso contradiction trivial
  rw rwa rewrite erw nth_rw simp simpa simp_all dsimp simp_rw conv congr congrArg
  unfold unfold_let delta subst subst_vars push_neg contrapose by_contra by_cases
  calc rw? done guard_target aesop omega grind linarith nlinarith ring ring_nf
  field_simp norm_num positivity decide native_decide exact_mod_cast norm_cast
  classical set choose choose! sorry admit set_option open scoped only hiding renaming
  import namespace section end theorem lemma def abbrev example variable
""".split())
CACHE_VERSION = 8
LITERATURE_HYPOTHESIS = re.compile(r"\bLiterature[\w.']*Hypothes", re.IGNORECASE)


def mask_trivia(source):
    parts = []
    end = 0
    while token := TRIVIA.search(source, end):
        if token[0].startswith("«"):
            # Keep quoted identifiers intact, including comment markers in their names.
            parts.append(source[end:token.end()])
            end = token.end()
            continue
        parts.append(source[end:token.start()])
        end = token.end()
        if token[0] == "/-":
            depth = 1
            for delimiter in BLOCK_DELIMITER.finditer(source, end):
                depth += 1 if delimiter[0] == "/-" else -1
                if depth == 0:
                    end = delimiter.end()
                    break
            else:
                end = len(source)
        parts.append(NON_NEWLINE.sub(" ", source[token.start():end]))
    parts.append(source[end:])
    return "".join(parts)


def body_boundary(source, start, end):
    depth = 0
    for token in BODY_START.finditer(source, start, end):
        text = token[0]
        if text in ("(", "[", "{", "⦃"):
            depth += 1
        elif text in (")", "]", "}", "⦄"):
            depth -= 1
        elif depth == 0:
            return token.start(), token.end()
    return end, end


def namespace_prefixes(namespace):
    while namespace:
        yield namespace
        namespace = namespace.rpartition(".")[0]
    yield ""


def open_names(clause, prefixes):
    if clause.startswith("scoped "):
        return
    restriction = re.search(r"\(|\s+(hiding|renaming)\s+", clause)
    if restriction:
        names = clause[:restriction.start()]
        kind = restriction[1] or "only"
        members = MENTION.findall(clause[restriction.end():])
        if kind == "renaming":
            members = [member for member in members if member != "to"]
    else:
        names, kind, members = clause, "", []
    for name in MENTION.findall(names):
        candidates = ((name.removeprefix("_root_."),) if name.startswith("_root_.") else
                      tuple(f"{prefix}.{name}" if prefix else name for prefix in prefixes))
        yield candidates, kind, tuple(members)


def body_references(header, body, variables, first_line):
    local_names = set(variables)
    for binder in TYPED_BINDER.findall(header):
        local_names.update(MENTION.findall(binder))
    for binder in LOCAL_BINDER.finditer(body):
        if binder["single"]:
            local_names.add(binder["single"])
        else:
            pattern = binder["pattern"] or binder["lambda"] or binder["intro"] or ""
            # In patterns such as (x : T), T is a reference.
            pattern = re.sub(r":[^)}\]]*(?=[)}\]])", "", pattern).partition(":")[0]
            local_names.update(MENTION.findall(pattern))
    body = ASSIGNMENT_LABEL.sub(r"\1", body)
    references = {}
    for line, text in enumerate(body.split("\n"), first_line):
        for reference in MENTION.findall(text):
            if reference not in NON_REFERENCES and reference.partition(".")[0] not in local_names:
                references.setdefault(intern(reference), line)
    return references


def declarations(source):
    # Use the next command as a text boundary. Indented proof syntax is left in the body.
    source = mask_trivia(source)
    scopes = [(("",), (), frozenset())]
    temporary_opens = ()
    previous = None
    offset, line = 0, 1
    for command in COMMAND.finditer(source):
        start = command.start()
        if previous is not None:
            yield declaration_references(source, start, *previous)
            previous = None
        prefixes, opens, variables = scopes[-1]
        if name := command["declaration"]:
            line += source.count("\n", offset, start)
            offset = start
            full = (name.removeprefix("_root_.") if name.startswith("_root_.") or not prefixes[0]
                    else prefixes[0] + "." + name)
            previous = (intern(full), command["kind"], line, command.end(),
                        prefixes, opens + temporary_opens, variables)
            temporary_opens = ()
        elif namespace := command["namespace"]:
            prefix = f"{prefixes[0]}.{namespace}" if prefixes[0] else namespace
            scopes.append((tuple(namespace_prefixes(prefix)), opens, variables))
        elif clause := command["open"]:
            clause = clause.rstrip()
            if clause.endswith(" in"):
                temporary_opens += tuple(open_names(clause[:-3], prefixes))
            else:
                scopes[-1] = prefixes, opens + tuple(open_names(clause, prefixes)), variables
        elif variable := command["variable"]:
            names = {name for binder in TYPED_BINDER.findall(variable) for name in MENTION.findall(binder)}
            scopes[-1] = prefixes, opens, variables | names
        elif command["section"] == "section":
            scopes.append(scopes[-1])
        elif command["section"] == "end" and len(scopes) > 1:
            scopes.pop()
        else:
            temporary_opens = ()
    if previous is not None:
        yield declaration_references(source, len(source), *previous)


def declaration_references(source, end, name, kind, row, header_start, prefixes, opens, variables):
    header_end, body = body_boundary(source, header_start, end)
    header = source[header_start:header_end]
    body_line = row + source.count("\n", header_start, body)
    proof = source[body:end]
    references = body_references(header, proof, variables, body_line)
    inline = {match[1]: body_line + proof.count("\n", 0, match.start())
              for match in INLINE_CONSTRUCTION.finditer(proof) if match[1] in references}
    return (name, kind, row, prefixes, opens,
            references, header.rstrip(), variables, inline)


def signature_parts(header):
    """Split source binders and leading arrows from the result type."""
    depth = 0
    separator = None
    start = None
    quantified = False
    for token in SIGNATURE_TOKEN.finditer(header):
        word = token[0]
        if word in ("(", "[", "{", "⦃"):
            depth += 1
        elif word in (")", "]", "}", "⦄"):
            depth -= 1
        elif depth == 0:
            if separator is None:
                if word == ":":
                    separator = start = token.end()
            elif word == "∃":
                break
            elif word in ("∀", "forall"):
                quantified = True
            elif (word == "," and quantified) or (word in ("→", "->") and not quantified):
                start = token.end()
                quantified = False
    if start is None:
        return header, ""
    return header[:separator - 1] + " " + header[separator:start], header[start:].strip()


def result_heads(result):
    if result.startswith("∃"):
        # An existential witness, such as ∃ C, LemmaK C.
        _, _, result = result.partition(",")
    # A single result or a pair of separately supplied propositions. A
    # conjunction inside an argument to another type is not itself a result.
    depth = 0
    starts = [0]
    for token in SIGNATURE_TOKEN.finditer(result):
        if token[0] in ("(", "[", "{", "⦃"):
            depth += 1
        elif token[0] in (")", "]", "}", "⦄"):
            depth -= 1
        elif depth == 0 and token[0] == "∧":
            starts.append(token.end())
    for start in starts:
        if match := MENTION.match(result[start:].lstrip(" (\n\t")):
            yield match[0]


def lean_files(archive, check_time):
    def unreadable(error):
        raise error

    for folder, dirs, files in os.walk(archive, onerror=unreadable):
        check_time()
        dirs.sort()
        for name in sorted(files):
            if name.endswith(".lean"):
                path = Path(folder) / name
                if not path.is_symlink():
                    yield path


def build_graph(archive, paths, check_time):
    locations = {}
    short_names = {}
    input_types = set()
    constructors = {}
    headers = {}
    first_argument_types = {}
    bodies = deque()
    for path in paths:
        check_time()
        relative = path.relative_to(archive).as_posix()
        for name, kind, line, prefixes, opens, references, signature, variables, inline in declarations(
            path.read_text(encoding="utf-8")
        ):
            if name not in locations:
                locations[name] = f"{relative}:{line}"
                short = name.rsplit(".", 1)[-1]
                short_names[short] = None if short in short_names else name
            if kind in {"structure", "class"}:
                input_types.add(name)
                constructors[name + ".mk"] = name
            elif kind in {"def", "abbrev"} and re.search(r":\s*Prop\s*$", signature):
                input_types.add(name)
            headers[name] = name + signature
            bodies.append((name, kind, relative, prefixes, opens, references, signature, variables, line, inline))

    for constructor, structure in constructors.items():
        locations.setdefault(constructor, locations[structure])
    if constructors:
        short_names.setdefault("mk", None)

    namespaces = {name.rpartition(".")[0] for name in locations}
    for namespace in tuple(namespaces):
        namespaces.update(namespace_prefixes(namespace))

    @lru_cache(maxsize=4096)
    def resolved_opens(opens):
        active = []
        aliases = set()
        for candidates, kind, members in opens:
            namespace = next((ns for ns in candidates if ns in namespaces), None)
            if namespace is not None:
                active.append((namespace, kind, members))
                if kind == "renaming":
                    aliases.update(members[1::2])
        return tuple(active), frozenset(aliases)

    @lru_cache(maxsize=65536)
    def resolve(reference, prefixes, opens, aliases):
        bare = "." not in reference
        if reference.startswith("_root_."):
            reference = reference.removeprefix("_root_.")
            prefixes, opens, aliases = ("",), (), frozenset()
        short = reference.rsplit(".", 1)[-1]
        while reference:
            head, dot, tail = reference.partition(".")
            if short in short_names or head in aliases:
                for prefix in prefixes:
                    candidate = f"{prefix}.{reference}" if prefix else reference
                    if candidate in locations:
                        return candidate, True
                opened = set()
                for namespace, kind, members in opens:
                    if (kind == "only" and head not in members) or (
                        kind == "hiding" and head in members
                    ):
                        continue
                    if kind == "renaming":
                        renames = dict(zip(members[1::2], members[::2]))
                        if head in renames:
                            candidate = f"{namespace}.{renames[head]}{dot}{tail}"
                        elif head in renames.values():
                            continue
                        else:
                            candidate = f"{namespace}.{reference}"
                    else:
                        candidate = f"{namespace}.{reference}"
                    if candidate in locations:
                        opened.add(candidate)
                if opened:
                    return (opened.pop(), True) if len(opened) == 1 else (None, False)
            if "." not in reference:
                return short_names.get(reference) if bare else None, False
            # A qualified declaration can be followed by dot notation.
            reference, _, _ = reference.rpartition(".")
            if reference in NON_REFERENCES:
                break
            short = reference.rsplit(".", 1)[-1]
        return None, False

    resolved = defaultdict(dict)
    fallback = defaultdict(dict)
    signatures = defaultdict(dict)
    producers = defaultdict(list)
    inline_uses = []
    for constructor, structure in constructors.items():
        producers[structure].append(constructor)
    while bodies:
        check_time()
        name, kind, relative, prefixes, opens, references, header, variables, row, inline = bodies.popleft()
        opens, aliases = resolved_opens(opens)
        if argument := FIRST_ARGUMENT_TYPE.match(header):
            match, _ = resolve(argument[1], prefixes, opens, aliases)
            if match is not None and match + ".mk" in constructors:
                first_argument_types[name] = match + ".mk"
        for reference, line in references.items():
            if "." not in reference and reference not in short_names and reference not in aliases:
                continue
            match, qualified = resolve(reference, prefixes, opens, aliases)
            if match is not None and match != name:
                edges = resolved if qualified else fallback
                edges[match].setdefault(name, f"{relative}:{line}")
                if reference in inline:
                    inline_uses.append((match, name, f"{relative}:{inline[reference]}", qualified))
        premises, result = signature_parts(header)
        if kind in {"def", "abbrev", "theorem", "lemma", "instance", "opaque"}:
            result_types = {resolve(ref, prefixes, opens, aliases)[0] for ref in result_heads(result)}
            for match in result_types:
                if match in input_types:
                    producers[match].append(name)
        for reference, line in body_references(header, premises, variables, row).items():
            match, _ = resolve(reference, prefixes, opens, aliases)
            if match in input_types and match != name:
                signatures[name].setdefault(match, {
                    "name": match, "evidence": f"{relative}:{line}", "location": locations[match],
                    "literature_hypothesis": bool(LITERATURE_HYPOTHESIS.search(match)),
                })
    for consumer, caller, evidence, qualified in inline_uses:
        if constructor := first_argument_types.get(consumer):
            edges = resolved if qualified else fallback
            edges[constructor].setdefault(caller, evidence)
    return locations, short_names, resolved, fallback, signatures, headers, producers


def archive_snapshot(archive, check_time):
    archive_id = hashlib.sha256(os.fsencode(archive.resolve())).hexdigest()
    fingerprint = hashlib.sha256(f"{CACHE_VERSION}\0{archive_id}\0".encode())
    paths = []
    for path in lean_files(archive, check_time):
        check_time()
        stat = path.stat()
        fingerprint.update(os.fsencode(path.relative_to(archive)))
        fingerprint.update(f"\0{stat.st_size}\0{stat.st_mtime_ns}\0".encode())
        paths.append(path)
    return archive_id, fingerprint.hexdigest(), paths


def legacy_rows(stream, check_time):
    """Read the seven legacy objects one entry at a time, even on a single line."""
    decoder = json.JSONDecoder()
    chunk = 64 * 1024
    whitespace = re.compile(r"\s*")
    buffer, pos = "", 0

    def peek():
        nonlocal buffer, pos
        while True:
            pos = whitespace.match(buffer, pos).end()
            if pos < len(buffer):
                return buffer[pos]
            check_time()
            buffer, pos = stream.read(chunk), 0
            if not buffer:
                return ""

    def expect(token):
        nonlocal pos
        if peek() != token:
            raise ValueError(f"Expected {token!r} in legacy route graph")
        pos += len(token)

    def value():
        nonlocal buffer, pos
        peek()
        size = chunk
        while True:
            check_time()
            try:
                decoded, end = decoder.raw_decode(buffer, pos)
            except json.JSONDecodeError:
                more = stream.read(size)
                if not more:
                    raise
                buffer, pos = buffer[pos:] + more, 0
                size *= 2
            else:
                check_time()
                raw = buffer[pos:end]
                pos = end
                return decoded, raw

    expect("[")
    for section in range(7):
        if section:
            expect(",")
        expect("{")
        if peek() != "}":
            while True:
                if peek() != '"':
                    raise ValueError("Expected a declaration name in legacy route graph")
                name, _ = value()
                expect(":")
                # Legacy entries are self-delimiting strings, null, objects or arrays.
                if peek() not in ('"', "n", "{", "["):
                    raise ValueError("Invalid entry in legacy route graph")
                _, raw = value()
                yield section, name, raw
                if peek() != ",":
                    break
                expect(",")
        expect("}")
    expect("]")
    expect("")


def graph_rows(graph):
    for section, entries in enumerate(graph):
        for name, value in entries.items():
            yield section, name, json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def write_graph_index(cache, key, rows, check_time):
    def checked_rows():
        for row in rows:
            check_time()
            yield row

    with NamedTemporaryFile(dir=cache.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with closing(sqlite3.connect(temporary)) as db, db:
            db.execute("CREATE TABLE graph (section INTEGER, name TEXT, value TEXT, "
                       "PRIMARY KEY (section, name)) WITHOUT ROWID")
            db.executemany("INSERT INTO graph VALUES (?, ?, ?)", checked_rows())
            check_time()
            # Commit the completion marker with the rows, then publish the database atomically.
            db.execute("CREATE TABLE fingerprint (key TEXT)")
            db.execute("INSERT INTO fingerprint VALUES (?)", (key,))
        check_time()
        temporary.replace(cache)
    finally:
        temporary.unlink(missing_ok=True)


def open_graph_index(cache, key):
    if cache.is_symlink():
        return None
    try:
        db = sqlite3.connect(cache.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        if db.execute("SELECT key FROM fingerprint").fetchone() == (key,):
            db.execute("SELECT section, name, value FROM graph LIMIT 0")
            return db
    except sqlite3.Error:
        pass
    db.close()
    return None


class GraphSection:
    """Look up a single declaration or adjacency list without loading the graph."""

    def __init__(self, db, section):
        self.db = db
        self.section = section

    def get(self, name, default=None):
        row = self.db.execute("SELECT value FROM graph WHERE section = ? AND name = ?",
                              (self.section, name)).fetchone()
        return json.loads(row[0]) if row is not None else default

    def __getitem__(self, name):
        missing = object()
        value = self.get(name, missing)
        if value is missing:
            raise KeyError(name)
        return value

    def __contains__(self, name):
        return self.db.execute("SELECT 1 FROM graph WHERE section = ? AND name = ?",
                               (self.section, name)).fetchone() is not None

    def __bool__(self):
        return self.db.execute("SELECT 1 FROM graph WHERE section = ? LIMIT 1",
                               (self.section,)).fetchone() is not None


@contextmanager
def route_graph_lock(cache_dir, check_time):
    if cache_dir is None:
        yield
        return
    cache_dir.mkdir(parents=True, exist_ok=True)
    lock_path = cache_dir / ".route-graph.lock"
    with os.fdopen(os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+") as lock:
        while True:
            check_time()
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                sleep(0.1)
        yield


@contextmanager
def archive_graph(archive, cache_dir, check_time, snapshot):
    archive_id, key, paths = snapshot
    if cache_dir is None:
        yield build_graph(archive, paths, check_time)
        return
    cache = cache_dir / f"route-graph-{archive_id}.sqlite3"
    legacy = cache.with_suffix(".json")
    db = open_graph_index(cache, key)
    if db is None and not legacy.is_symlink():
        try:
            with legacy.open(encoding="utf-8") as stream:
                if stream.readline(128).strip() == key:
                    write_graph_index(cache, key, legacy_rows(stream, check_time), check_time)
                    db = open_graph_index(cache, key)
        except TimeoutError:
            raise
        except (OSError, ValueError, sqlite3.Error):
            pass
    if db is not None:
        with closing(db):
            yield tuple(GraphSection(db, section) for section in range(7))
        return
    graph = build_graph(archive, paths, check_time)
    try:
        write_graph_index(cache, key, graph_rows(graph), check_time)
    except TimeoutError:
        raise
    except (OSError, sqlite3.Error):
        # A cache write failure does not prevent using the graph already in memory.
        pass
    yield graph


def reverse_path(start, target, resolved, fallback, check_time):
    parents = {start: None}
    queue = deque([start])
    while queue and target not in parents:
        check_time()
        name = queue.popleft()
        for edges in (resolved, fallback):
            for consumer in edges.get(name, ()):
                if consumer not in parents:
                    parents[consumer] = name
                    queue.append(consumer)
    return parents


def route_inputs(chain, locations, signatures, producers, resolved, fallback, check_time):
    inputs = {}
    main = chain[-1]
    for name in chain:
        for ref in signatures.get(name, {}).values():
            entry = inputs.setdefault(ref["name"], dict(ref, required_by=[]))
            entry["required_by"].append(name)
    if not inputs:
        return []

    route_positions = {name: index for index, name in enumerate(chain)}
    for name, entry in inputs.items():
        if main in entry["required_by"]:
            entry.update(status="assumed", discharge=f"not discharged (assumption of {main})")
            continue
        last_requirement = route_positions[entry["required_by"][-1]]
        supplied = find_supplier(name, producers.get(name, ()), signatures, route_positions,
                                 last_requirement, resolved, fallback, check_time)
        if supplied is None:
            entry.update(status="unresolved", discharge="source scan found no named discharge")
            continue
        producer, caller, evidence = supplied
        location = locations[producer]
        entry.update(status="discharged", discharge=f"discharged at {producer} {location}",
                     producer=producer, producer_location=location, used_by=caller, use_evidence=evidence)
    return list(inputs.values())


def find_supplier(name, candidates, signatures, route_positions, last_requirement,
                  resolved, fallback, check_time):
    # Find the shortest reference path from a named producer to a caller beyond
    # the last signature requiring the input. Carry the producer's first use.
    queue = deque((candidate, candidate, None, None) for candidate in candidates
                  if name not in signatures.get(candidate, ()))
    seen = {candidate for _, candidate, _, _ in queue}
    while queue:
        check_time()
        declaration, producer, first_caller, first_use = queue.popleft()
        for edges in (resolved, fallback):
            for caller, evidence in edges.get(declaration, {}).items():
                if caller in route_positions:
                    if route_positions[caller] > last_requirement:
                        return producer, first_caller or caller, first_use or evidence
                elif caller not in seen:
                    seen.add(caller)
                    queue.append((caller, producer, first_caller or caller, first_use or evidence))
    return None


def search_route(record, graph, check_time):
    locations, short_names, resolved, fallback, signatures, headers, producers = graph
    root, main_theorem = record["root"], record["main_theorem"]
    endpoints = []
    for name in (root, main_theorem):
        if name in locations:
            endpoints.append(name)
        elif "." not in name and (full := short_names.get(name)):
            endpoints.append(full)
        else:
            return record | {"status": "not_found", "reason": f"Declaration unavailable or ambiguous: {name}"}
    start, target = endpoints
    if target in headers:
        record["main_signature"] = headers[target]
    parents = reverse_path(start, target, resolved, {}, check_time)
    if target not in parents and fallback:
        parents = reverse_path(start, target, resolved, fallback, check_time)
    if target in parents:
        chain, links = [], []
        while target is not None:
            chain.append({"name": target, "location": locations[target]})
            dependency = parents[target]
            if dependency is not None:
                resolved_evidence = resolved.get(dependency, {}).get(target)
                evidence = resolved_evidence or fallback[dependency][target]
                link = {
                    "from": dependency, "to": target,
                    "evidence": evidence,
                    "resolution": "resolved" if resolved_evidence else "short_name_fallback",
                }
                if target in signatures:
                    link["signature_refs"] = list(signatures[target].values())
                links.append(link)
            target = dependency
        chain.reverse()
        inputs = route_inputs([node["name"] for node in chain], locations, signatures, producers,
                              resolved, fallback, check_time)
        return record | {"status": "found", "chain": chain, "links": links[::-1], "hypothesis_inputs": inputs}
    return record | {"status": "not_found", "reason": "No reverse-reference path"}



def read_route_checkpoint(path, key, root, main_theorem):
    try:
        stored_key, digest = path.with_suffix(".key").read_text(encoding="utf-8").split()
        if stored_key != key:
            return None
        contents = path.read_bytes()
        if hashlib.sha256(contents).hexdigest() != digest:
            return None
        record = json.loads(contents)
    except (OSError, ValueError):
        return None
    if (isinstance(record, dict) and record.get("root") == root
            and record.get("main_theorem") == main_theorem
            and record.get("status") in ("found", "not_found", "timed_out")
            and isinstance(record.get("chain"), list) and isinstance(record.get("links"), list)):
        return record
    return None


def write_route_file(path, contents):
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(contents)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def build_route(archive, root, main_theorem, *, timeout, cache_dir=None, checkpoint=None, force=False):
    record = {"root": root, "main_theorem": main_theorem, "chain": [], "links": []}
    key = None
    if main_theorem is None:
        record["status"] = "not_configured"
    else:
        deadline = monotonic() + timeout

        def check_time():
            if monotonic() >= deadline:
                raise TimeoutError

        def saved_route(key):
            if checkpoint is not None and not force:
                previous = read_route_checkpoint(checkpoint, key, root, main_theorem)
                check_time()
                return previous
            return None

        try:
            snapshot = archive_snapshot(archive, check_time)
            if previous := saved_route(snapshot[1]):
                return previous
            with route_graph_lock(cache_dir, check_time):
                if cache_dir is not None:
                    snapshot = archive_snapshot(archive, check_time)
                while True:
                    _, key, _ = snapshot
                    if previous := saved_route(key):
                        return previous
                    with archive_graph(archive, cache_dir, check_time, snapshot) as graph:
                        check_time()
                        attempt = record.copy()
                        try:
                            result = search_route(attempt, graph, check_time)
                            check_time()
                        except TimeoutError:
                            record = attempt | {"status": "timed_out"}
                            break
                    snapshot = archive_snapshot(archive, check_time)
                    check_time()
                    if snapshot[1] == key:
                        record = result
                        break
                    del graph  # Release a cold graph before rebuilding for the new snapshot.
        except TimeoutError:
            return record | {"status": "timed_out"}
        except (OSError, UnicodeError, sqlite3.Error) as error:
            record.update(status="unavailable", reason=str(error))
    if checkpoint is not None:
        contents = (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        checkpoint.parent.mkdir(parents=True, exist_ok=True)
        write_route_file(checkpoint, contents)
        if key is not None and record["status"] in ("found", "not_found", "timed_out"):
            # Keep metadata out of the staged route. Hash the record so interrupted writes
            # cannot pair a route with the fingerprint of a different archive snapshot.
            write_route_file(checkpoint.with_suffix(".key"),
                             f"{key} {hashlib.sha256(contents).hexdigest()}\n".encode())
    return record
