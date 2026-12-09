"""SQLite output for analysis and later exposition operations."""

import json
import os
import sqlite3

from inputs import source_interval

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE modules (
    name TEXT PRIMARY KEY,
    source TEXT,
    olean TEXT,
    ilean TEXT,
    imports TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE nodes (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    module TEXT NOT NULL REFERENCES modules(name),
    kind TEXT NOT NULL,
    lean_auxiliary INTEGER NOT NULL,
    auxiliary INTEGER NOT NULL,
    auxiliary_owner TEXT REFERENCES nodes(id) DEFERRABLE INITIALLY DEFERRED,
    ownership_rule TEXT,
    constructor_of TEXT REFERENCES nodes(id) DEFERRABLE INITIALLY DEFERRED,
    mutual_names TEXT NOT NULL,
    representative TEXT NOT NULL REFERENCES nodes(id) DEFERRABLE INITIALLY DEFERRED,
    in_cone INTEGER NOT NULL,
    in_unfolded_cone INTEGER NOT NULL,
    source_range TEXT,
    source_lines INTEGER,
    UNIQUE (module, name)
) WITHOUT ROWID;

CREATE TABLE condensed_members (
    representative TEXT NOT NULL REFERENCES nodes(id),
    member TEXT PRIMARY KEY REFERENCES nodes(id)
) WITHOUT ROWID;

CREATE TABLE edges (
    stage TEXT NOT NULL CHECK (stage IN ('raw', 'folded')),
    graph TEXT NOT NULL CHECK (graph IN ('full', 'explicit')),
    src TEXT NOT NULL REFERENCES nodes(id),
    dst TEXT NOT NULL,
    part TEXT NOT NULL CHECK (part IN ('type', 'value', 'source')),
    external INTEGER NOT NULL,
    included INTEGER NOT NULL,
    PRIMARY KEY (stage, graph, src, dst, part)
) WITHOUT ROWID;

CREATE TABLE excluded_explicit (
    src_module TEXT NOT NULL,
    src TEXT NOT NULL,
    dst_module TEXT NOT NULL,
    dst TEXT NOT NULL,
    sites TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (src_module, src, dst_module, dst)
) WITHOUT ROWID;

CREATE TABLE roots (
    node TEXT PRIMARY KEY REFERENCES nodes(id)
) WITHOUT ROWID;

CREATE TABLE measures (
    graph TEXT NOT NULL CHECK (graph IN ('full', 'explicit')),
    node TEXT NOT NULL REFERENCES nodes(id),
    kind TEXT NOT NULL,
    source_lines INTEGER NOT NULL,
    depth INTEGER NOT NULL,
    height INTEGER,
    project_users INTEGER NOT NULL,
    project_prerequisites INTEGER NOT NULL,
    external_premises INTEGER NOT NULL,
    chain TEXT NOT NULL,
    chain_length INTEGER NOT NULL,
    chain_lines INTEGER NOT NULL,
    immediate_dominator TEXT,
    dominated_size INTEGER,
    dominated_lines INTEGER,
    roots_served TEXT NOT NULL,
    root_count INTEGER NOT NULL,
    PRIMARY KEY (graph, node)
) WITHOUT ROWID;

CREATE TABLE oplog (
    seq INTEGER PRIMARY KEY,
    op TEXT NOT NULL CHECK (op IN ('prune', 'replace', 'explain')),
    node TEXT NOT NULL,
    replacement TEXT,
    note TEXT,
    timestamp TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX project_edges_by_dst ON edges(stage, graph, dst) WHERE external = 0;
CREATE INDEX nodes_by_representative ON nodes(representative);
"""

MEASURE_FIELDS = (
    "node", "kind", "source_lines", "depth", "height", "project_users", "project_prerequisites",
    "external_premises", "chain", "chain_length", "chain_lines", "immediate_dominator",
    "dominated_size", "dominated_lines", "roots_served", "root_count",
)


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def write_database(path, base, modules, data):
    ids = data["identities"]
    declarations = data["declarations"]

    def relative(path):
        return os.path.relpath(path, base) if path and path.is_file() else None

    def module_rows():
        for name, mod in modules.items():
            yield (name, relative(mod.source), relative(mod.olean), relative(mod.ilean),
                   json_text(ids.imports.get(name, [])))

    def node_rows():
        for node, row in ids.nodes.items():
            decl = declarations.get(node)
            lines = None
            if decl is not None:
                a, b = source_interval(decl)
                lines = b - a
            group = data["groups"][node]
            ctor_of = ids.ids.get((row["module"], row["constructor_of"]))
            yield (node, row["name"], row["module"], row["kind"], row["auxiliary"],
                   node in data["candidates"], data["owners"].get(node),
                   data["reasons"].get(node), ctor_of, json_text(row["mutual"]), group,
                   group in data["cone"], node in data["raw_cone"],
                   json_text(decl) if decl is not None else None, lines)

    def edge_rows():
        for stage, layers in (("raw", data["edges"]), ("folded", data["folded"])):
            for graph, edges in layers.items():
                for src, dst, part in sorted(edges):
                    included = stage != "raw" or graph != "explicit" or (
                        src, dst, part) in data["accepted"]
                    yield stage, graph, src, dst, part, dst not in ids.nodes, included

    def measure_rows():
        for graph, (measures, _, _) in data["results"].items():
            for row in measures:
                yield (graph, *(json_text(row[f]) if f in {"chain", "roots_served"} else row[f]
                                for f in MEASURE_FIELDS))

    connection = sqlite3.connect(path)
    try:
        with connection:
            connection.executescript(SCHEMA)
            connection.executemany("INSERT INTO modules VALUES (?,?,?,?,?)", module_rows())
            connection.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                   node_rows())
            connection.executemany("INSERT INTO condensed_members VALUES (?,?)", (
                (rep, member) for rep, members in data["condensed"].items() for member in members
            ))
            connection.executemany("INSERT INTO edges VALUES (?,?,?,?,?,?,?)", edge_rows())
            connection.executemany("INSERT INTO excluded_explicit VALUES (?,?,?,?,?,?)", (
                (r["src_module"], r["src"], r["dst_module"], r["dst"], json_text(r["sites"]),
                 "later disjoint source declaration with no compiled or mutual dependency")
                for r in data["forward_rows"]
            ))
            connection.executemany("INSERT INTO roots VALUES (?)", ((r,) for r in data["roots"]))
            placeholders = ",".join("?" for _ in range(1 + len(MEASURE_FIELDS)))
            connection.executemany(f"INSERT INTO measures VALUES ({placeholders})", measure_rows())
    finally:
        connection.close()
