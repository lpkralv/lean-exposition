# Lean exposition

Lean exposition plans, drafts, reviews and packages an explanation of a Lean proof.

## Example papers

[Browse 19 expositions and one retired draft, ranked by completeness and evidence of correctness](https://github.com/lpkralv/lean-exposition-papers#readme). Each guide identifies the writing process, a passage worth reading and known errors or gaps. All these examples predate Lean Exposition 1.0.0.

- [OEIS A386660](https://github.com/lpkralv/lean-exposition-papers/tree/main/oeis/a386660/v2) shows how one column of Pascal’s triangle controls a growth rate. The numerical example was checked separately.
- [Tensor distances, Version 4](https://github.com/lpkralv/lean-exposition-papers/tree/main/tensor-distances/v4) works through a crossing and midpoint calculation. The final manuscript still lacks a full technical review.
- [The VP ≠ VNP series](https://github.com/lpkralv/lean-exposition-papers/tree/main/vp-vnp) follows both branches of the proof and explains why a separate rewrite was retired.

## Install

Install Python 3.11 or later and elan. Follow the guide to put `lean-exposition` on PATH and load the skills in Claude Code or Codex. [Installation guide](docs/GUIDE.md#install)

For marketplace installation in Claude Code, run these commands.

```text
/plugin marketplace add https://github.com/lpkralv/lean-exposition
/plugin install lean-exposition@lean-exposition-local
```

After installation, open a Lean project in Claude Code and run `/lean-exposition:explain` with the theorem name. Ask for an estimate first. Planning uses the local Lean toolchain. Drafting and review use your configured model providers and can consume substantial subscription usage. To set a hard limit, specify a total call cap before starting.

The three skills are [explain](skills/explain/SKILL.md), [review](skills/review/SKILL.md) and [package](skills/package/SKILL.md). The plugin is distributed under the [MIT license](LICENSE).

## Try the example

The example follows `Example.tri_twice` from a local estimate to a reviewed copy. Open the walkthrough for what to ask the agent and what to check at each step. [The example in `examples/triangular/`](examples/triangular/README.md)

After planning, `lean-exposition auto RUN_ID --call-cap N` drives drafting, mathematical repair, review and PDF production. Read the run’s `STOP.md` for readiness or the next decision. [Automatic release review](docs/GUIDE.md#automatic-release-review)

To choose a theorem to explain, run `lean-exposition survey` on a compiled project or a Pass A database. It checks which results the headline theorems depend on and ranks those results by source lines. [Survey a compiled project](docs/GUIDE.md#survey-a-compiled-project)

## Run Pass A

For Pass A alone, build the project with Lake, then supply its path, library, theorem and a separate output directory.

~~~sh
./src/extract/run.sh --project /path/to/project --library Example --root Example.tri_twice --out-dir /path/to/run/graph
~~~

Pass A reads the module prefix named by `--library`, including its submodules.
Repeat the flag for other project libraries whose declarations belong in the
graph. The defaults for `--source-root` and `--build-root` are the project
directory and `.lake/build/lib/lean`. Both flags accept absolute paths or paths
relative to the project. For example, use `--source-root src --build-root
"../build copy/.lake/build/lib/lean"` to read source and artifacts separately.
Build the selected modules first in a work copy using the project's
`lean-toolchain`. Every selected source module needs a matching `.olean` and
every compiled module needs its `.ilean`. Compiled modules without source are
included in the graph and identified in the report.

The command writes directly to `--out-dir`. It builds the extractor in the
user cache with the project pin and reuses it for the same compiler version
and extractor sources. The cache lives under `$XDG_CACHE_HOME/lean-exposition`,
defaulting to `~/Library/Caches/lean-exposition` on macOS and
`~/.cache/lean-exposition` on Linux. Use `--cache-dir` to override it.
Keep both output and cache outside the input and tool directories.

## Outputs

| File in the output directory | Contents |
| --- | --- |
| `nodes.jsonl` | One record per constant emitted by a module, including kind, auxiliary flags, and Lean's mutual-block metadata. |
| `edges.jsonl` | Compiled edges with `src`, `src_module`, `dst`, and `part` equal to `type` or `value`. |
| `explicit_edges.jsonl` | Source-index edges with both declaration names, their modules, and source usage ranges. |
| `graph.sqlite` | All nodes, raw and folded edges, both sets of cone measures, roots, and an empty `oplog`. |
| `report.md` | Counts, roots, outside-cone nodes, cycle checks, ranked measures, chains, dominator trees, and external premises. |

An edge points from a declaration to a premise. SQLite `edges.stage` selects
`raw` or `folded`, and `edges.graph` selects `full` or `explicit`. A project
endpoint is a `nodes.id`. External endpoints are names and have no node row.
A raw node's `representative` is its folded ID. `in_cone` records membership
through that representative and `in_unfolded_cone` records reachability in the
raw compiled graph. `nodes.source_range` is JSON, or SQL `NULL` if the index
has no matching range.

## Compiled graph and folding

The extractor uses `Lean.readModuleData` for a single `.olean` and
`Lean.readModuleDataParts` for exported, server, and private parts in order.
Where a declaration occurs in more than one part, the richest available part
wins. `Expr.forEach` collects constant names and the inductive type name stored
in a kernel projection. Definition, theorem, and opaque bodies come from
`ConstantInfo.value? (allowOpaque := true)`. Recursor reduction-rule right-hand
sides are value edges. Other constants without expression bodies have type
edges only. References outside the selected project's declarations are
external leaves. Pass A uses the stored terms, including any unused local
bindings retained by Lean.

Lean can realize an equation theorem in several modules. Each emitted copy is
kept in the raw graph, with an ID of the form `module::name` for a repeated
name. A compiled reference to such a name uses the local copy if present,
then the first copy in the project's imports-first traversal. The report
counts cases with several visible copies. Source references use the module
recorded in the index.

The auxiliary flag marks names that are internal according to
`Name.isInternalDetail`, private-mangled names, recursors, common generated
suffixes such as `casesOn`, `noConfusion`, `eq_def`, and names below
generated matches or proof helpers. It also marks names with an `inst`
component followed by an uppercase letter, including helpers below that
component. The full suffix list is in `src/extract/Main.lean`. An indexed declaration
range takes precedence over these heuristics, preserving authored private
declarations and instances. An auxiliary without a range folds into the
closest declaration prefix in its module or a unique match in its import
closure. An instance can fold into the sole local inductive in its type.
A remaining auxiliary can fold into its sole local project user. Auxiliaries
without an assigned owner stay as project nodes. SQLite stores the original
flag, effective flag, owner, and ownership rule.

Both ends of an edge are mapped to their owners. Lean's `ConstantInfo.all`
identifies kernel mutual blocks, and constructors are grouped with their
owning inductive. Edges within one folded node disappear from the folded
graph. Raw edges preserve self-references and auxiliary dependencies.
Pass A condenses cyclic strongly connected components before computing cone
measures. The report lists each condensed unit and its folded members. SQLite
records the same mapping in `condensed_members`, and `nodes.representative`
maps every original declaration to its final unit.

## Source index format

Both toolchains emit `.ilean` version 5. The file is a JSON object with
`version`, `module`, `directImports`, `decls`, and `references`.
`decls` is keyed by kernel name. Its eight integers give the declaration
range and the selection range, each encoded as
`[startLine, startCharacter, endLine, endCharacter]`. Lines and UTF-16
characters are zero based, and the end is exclusive.

The keys of `references` are JSON strings containing a serialized identifier.
A constant is represented by `{"c":{"m":"module","n":"name"}}`. The value
has a nullable `definition` site and a list of `usages`. A site has four
range integers and may append the enclosing declaration name as a fifth
element. The extractor attributes usage sites to the innermost matched
declaration range. The supplied parent name resolves ties. Definition
sites, nonconstant entries, sites outside declarations, and unresolved
ties are skipped.

The source index represents references attached to original syntax.
It can conflate local aliases, and it can omit references Lean does not
index. A reference from an earlier command to a later, disjoint declaration
in the same file, with no compiled or mutual dependency, is excluded from
the explicit graph. Raw SQLite edges retain those entries with
`included = 0`, and `excluded_explicit` stores the usage ranges. The report
also compares accepted explicit pairs with direct compiled pairs. For
example, a written `simp` argument can be unused, an abbreviation can be
expanded, and field syntax can elaborate to a kernel projection or a
constructor application.

## Measures

Both measure sets use the same full cone. Project counts and paths are
restricted to its nodes, while external-premise counts use distinct outgoing
library names. Depth is the longest path in project edges, with depth zero
at a project leaf. Height is the shortest path from any selected root.
Roots served are computed separately for each graph.

Chains are maximal directed paths with one incoming and one outgoing project
edge at every interior node. A branching endpoint can belong to several
chains. Its measure selects the longest, breaking ties by source lines and then
by the sequence of IDs. Chain length counts nodes. The report lists every
chain of at least three nodes.

A virtual root points to the selected roots. Dominated size and source
weight include the node itself. Explicit cone nodes unreachable from the
virtual root have SQL `NULL` for height and dominance measures. Source
weight counts lines spanned by declaration ranges, counting overlapping
lines within the same folded node once per module. Missing ranges contribute
zero weight. Keyword counts scan copied source while skipping comments,
strings, and quoted identifiers. They provide a comparison with compiled
declaration counts.

## Compare candidate roots

Pass a local release index when planning a candidate.

```sh
scripts/lean-exposition plan --project /path/to/project --root Example.tri_twice \
  --coverage-index /path/to/releases.json
```

Each plan saves `build/coverage.json` and `build/comparison.json`. The coverage manifest lists every declaration in the full folded cone, including members of folded groups. Each declaration retains its module, project-relative file and indexed line span. Spans are one-based and inclusive. A null span contributes to the missing-range count. The total counts distinct indexed lines in each file.

Save a copy of the coverage manifest with each released account. The local index resolves manifest paths relative to itself. For example:

```json
{
  "version": 1,
  "releases": [
    {
      "manifest": "product-step/coverage.json",
      "exposition": "The product step",
      "url": "https://example.org/product-step",
      "propositions": "Proposition 2"
    }
  ]
}
```

Shared lines count the intersection with the union of all the released cones. New lines count the rest of the indexed candidate. An explicitly empty collection has zero shared lines. With no index, a missing manifest, or an unknown or differing Git commit or project subdirectory, overlap is unknown. Edited or untracked indexed source files have an unknown revision. Rebuild earlier roots at a common revision to compare them. To compare several saved candidates without building again, run:

```sh
python3 src/engine/root_coverage.py first/coverage.json second/coverage.json --coverage-index releases.json
```

The `suggested_interfaces` array contains target-config fields for each released theorem found inside the candidate cone on the same revision. To use one with the legacy runner, copy its fields into a `[[interfaces]]` table in the target TOML. The runner verifies the statement before pruning its proof. Planning with an index measures the full cone.

## Standing report and blind draft

Supply `--standing-report /path/to/standing.json` to `plan`, or set the top-level `standing_report` path in a target TOML. Keep this owner-reviewed file outside the source archive, staged inputs and job folders. The [version 1 schema](src/engine/standing-report.schema.json) records the root, queries and dates, prior accounts and their scope, and the intended treatment. Record searches for equivalent statements as well as the theorem name. Include `approved_status` only for a dated, sourced statement about the larger claim that the owner wants the writer to see.

```json
{
  "version": 1,
  "root": "Example.tri_twice",
  "treatment": "private study",
  "searches": [{"query": "twice the triangular number", "date": "2026-11-25", "outcome": "failed"}],
  "accounts": []
}
```

With no identified account, any failed search or an empty search log gives unknown standing. A completed search can establish only what it found. For a full account, the owner can read it, choose an uncovered step or proceed as a private method example.

Literature tasks receive the account URLs to exclude. The writer gets the treatment and any approved status. Staging stops if a writer input contains a recorded title or URL. After drafting, the deterministic credits stage adds the accounts with authorship, scope and access labels. Private accounts receive text credit without a clickable URL.

## Layout

- [.claude-plugin/](.claude-plugin/README.md) Claude Code reads the plugin manifest here to discover its skills, hooks and launcher.
- [scripts/](scripts/README.md) The installed lean-exposition launcher starts the engine from any project directory.
- [docs/](docs/README.md) The user and editor guides cover planning, drafting, release review and export.
- [examples/](examples/README.md) Start with the triangular-number project to follow one Lean theorem through planning and review.
- [examples/triangular/Example/](examples/triangular/Example/README.md) Basic.lean supplies the definitions and induction step used by Example.tri_twice.
- [examples/triangular/](examples/triangular/README.md) A Lake project and walkthrough for drafting and reviewing Example.tri_twice.
- [hooks/](hooks/README.md) Claude Code invokes the approval guard before edits to owner-controlled release records.
- [prompts/](prompts/README.md) The engine sends these prompts to model workers during drafting and review. Agent instructions for using the plugin live in skills/.
- [prompts/briefs/](prompts/briefs/README.md) Release review uses these reader briefs to check a frozen manuscript from independent perspectives.
- [prompts/tasks/](prompts/tasks/README.md) The engine renders these templates with the proof plan and staged evidence for each writing and checking task.
- [skills/](skills/README.md) Agent hosts load these skills to plan an exposition, review a draft and package the result.
- [skills/explain/](skills/explain/README.md) The explain skill guides the agent through choosing a theorem, estimating calls and starting the draft.
- [skills/package/](skills/package/README.md) The package skill guides export of a reading copy or an owner-approved release.
- [skills/review/](skills/review/README.md) The review skill guides the agent through reader reports, revisions and owner decisions.
- [src/](src/README.md) The engine uses the extractor to read compiled Lean declarations and the planner to group their dependencies into proof units.
- [src/engine/](src/engine/README.md) The CLI builds and resumes runs, stages proof material for writers and reviewers, and exports the resulting manuscript.
- [src/extract/](src/extract/README.md) Main.lean reads compiled declarations. The Python driver combines them with source locations and writes the dependency graph used by the planner.
- [src/plan/](src/plan/README.md) The planner groups the extracted graph into proof units and writes the statements, slices and plan that guide the writer.
- [tests/](tests/README.md) Run python3 -m pytest -q -p no:cacheprovider from the plugin root. The suite exercises extraction, planning, drafting and release with local fixtures.
- [tests/fixtures/](tests/fixtures/README.md) Tests use these Lean sources, provider stand-ins and saved review packets to exercise the theorem-to-exposition workflow offline.
- [tests/fixtures/folded-cycles/](tests/fixtures/folded-cycles/README.md) Graph tests compile this Lake project to check how mutually dependent Lean declarations are grouped before planning.
- [tests/fixtures/paper-case/](tests/fixtures/paper-case/README.md) Paper-stage tests use these manuscript and typesetting inputs to check the posting bundle.

## Typeset a reviewed manuscript

Release review runs the layout writer, checks the result against the reviewed Markdown and compiles the PDF before the version is ready. Use `review --layout FILE` to check supplied LaTeX or `plan --skip-layout` to record an opt-out. [Layout and release workflow](docs/GUIDE.md#layout-before-release)
