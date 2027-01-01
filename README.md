# Lean Exposition

Lean Exposition is a plugin for Claude Code and Codex. You name a theorem in a Lean 4 project on your computer. The plugin traces what the proof depends on, asks AI writers to explain the strategy and the hardest steps, and has AI reviewers compare the draft with the formal statements and the source. The result is a mathematical paper for a reader who knows the subject and does not read Lean. You can also bring a manuscript you already have for review.

Lean checks the formal proof. No part of this plugin certifies the English explanation. Treat the output as a draft that comes with a record of what was checked and what remains open.

**Status.** [Version 1.0.0](https://github.com/lpkralv/lean-exposition/releases/tag/v1.0.0) is available on GitHub. The public installation and planning example were tested on macOS. Every paper in the [companion repository of examples](https://github.com/lpkralv/lean-exposition-papers#readme) was written before this release.

[Ranked example papers](https://github.com/lpkralv/lean-exposition-papers#how-to-read-the-ranking) · [How it works](#how-it-works) · [Current status](#current-status) · [Strengths and limitations](#strengths-and-limitations) · [Install](#install) · [Try the example](#try-the-example) · [Common workflows](#common-workflows) · [User guide for installation and use](docs/GUIDE.md) · [Technical reference](#technical-reference)

## What a proof explanation adds

The example theorem in this repository says that twice the sum of the first $n$ positive integers is $n(n+1)$. In [Example.lean](examples/triangular/Example.lean) the induction step is one line.

```lean
rw [tri, Nat.mul_add, ih, product_step]
```

The rewrite names the facts Lean uses. Why is there a separate lemma called [`product_step`](examples/triangular/Example/Basic.lean)? Adding the next integer raises the doubled sum by $2(n+1)$. The induction hypothesis accounts for the old sum. What remains is the identity

$$
n(n+1) + 2(n+1) = (n+1)(n+2).
$$

Factoring out $n+1$ shows why the next product has the right shape. It also shows how the proof divides the work. Induction handles the sum and the lemma handles the arithmetic.

The [writing brief](prompts/tasks/writing-brief.md) asks for this kind of account at every hard step. In a long proof the question might be why two different cuts through a network must use the same terms. The aim is a paper from which a reader could reconstruct the choice.

## How it works

| Stage | What happens | What you can inspect |
| --- | --- | --- |
| 1. Choose a theorem | You give a qualified Lean name, or the [survey command](docs/GUIDE.md#survey-a-compiled-project) ranks the results that a project's main theorems depend on. This runs on your computer and makes no model calls. | `survey.md`, with up to ten ranked candidates and the source lines that support each one |
| 2. Plan | Lake builds the project. The planner reads the compiled proof terms, follows their dependencies, matches them to source lines and groups compiler-generated helpers with the declarations they serve. This step is also local. | A proof plan, a [record of the source lines covered](#compare-candidate-roots) and an estimate of the model calls that drafting and review would make. You can stop here. |
| 3. Draft | Writers receive the selected proof material. The brief asks for the obstacle, the reason the central construction gets past it, a worked calculation at each hardest step, the simpler approaches that fail and a worked example. A second pass can reorganize the whole paper. | The manuscript, `concordance.md` relating its results to Lean declarations, and `rewrite-log.md` |
| 4. Check the draft | Scripts compare protected statements, definitions and displayed formulas across the rewrite and look for lost proof steps. Model readers test new sentences, required passages and worked examples against the evidence. Citations are checked against retrieved sources. | `claimcheck.json`, the citation ledger and the open findings in `ISSUES.md`. See [the rewrite checks](docs/GUIDE.md#whole-paper-rewrite). |
| 5. Review a frozen version | The plugin saves a fixed copy of the manuscript and records its SHA-256 digest. Readers with different briefs look for mathematical errors, referee the exposition, read without the Lean source and read for prose. A model consolidates their findings and rules on each one. Every later edit needs its own check. | Each reader's `report.md`, the rulings, `SUMMARY.md`, `ISSUES.md` and `STOP.md`. See [review](docs/GUIDE.md#review). |
| 6. Export | Once a draft is available, you can export a reading copy. A release copy requires a finished review, a compiled PDF unless you opt out, and your approval of the exact version, typed in your own terminal. | A [bundle](docs/GUIDE.md#take-a-copy) with the manuscript, the review history, the Lean check records and a manifest of SHA-256 digests |

Three skills share one saved run. Use [explain](skills/explain/SKILL.md) to choose a theorem and draft a paper, [review](skills/review/SKILL.md) to check or revise a manuscript, and [package](skills/package/SKILL.md) to export a copy. The same steps are available from a terminal through the `lean-exposition` command.

## Current status

- **Release.** Version 1.0.0 is the tag `v1.0.0` at commit `c3160ab`. The default branch has expanded documentation. Its executable files match the tag.
- **Distribution.** The plugin is available from GitHub. Claude Code installs it from this repository's own marketplace file. Codex loads it from a checkout. Anthropic's plugin directory has no listing for it yet.
- **What was tested on the public release.** Installation on macOS, and the planning example in [Try the example](#try-the-example), which builds a Lean project and makes zero model calls.
- **What the examples show.** The [19 expositions and one retired draft](https://github.com/lpkralv/lean-exposition-papers#readme) in the companion repository were all written before 1.0.0, by earlier workflows. None has been rerun with this release.
- **Review of the examples.** AI models reviewed them. None has had human peer review.
- **Tests.** The [test suite](tests/README.md) uses local Lean fixtures and stand-ins for model providers. Passing those tests cannot establish the quality of a paper.

## Strengths and limitations

### Strengths

- **It finds the argument inside a large project.** Planning reads compiled proof terms, so it sees a lemma hidden behind a tactic or spread across files. In the example it selects `tri`, `product_step` and `tri_twice`, and it leaves out the neighboring theorem `unrelated`.
- **It asks for the hard step to be worked.** The [writing brief](prompts/tasks/writing-brief.md) requires an outline, the obstacle, a calculation at each hardest step and an account of the simpler approaches that fail. In the historical [tensor papers](https://github.com/lpkralv/lean-exposition-papers/tree/main/tensor-distances), readers of the draft that compressed the key calculation asked to see it worked.
- **It protects statements and displayed formulas during a rewrite.** In the [tensor Version 7 benchmark](https://github.com/lpkralv/lean-exposition-papers/blob/main/tensor-distances/v7/ISSUES.md), run before this release, a check of this kind rejected a proposed repair that changed a displayed identity.
- **It keeps a record.** Each reviewed version is fixed with its SHA-256 and its reviewer assignments. Open findings go to `ISSUES.md`. The reason a run stopped goes to `STOP.md`. Accepted gaps in citation evidence appear in the paper’s citation note.
- **It records stalled reviews.** The [reader procedure](skills/review/READER-CHECK.md) asks what evidence would settle a disagreement about clarity. Draft and release checks track the best open-finding count. Two attempts without improvement trigger a stop, with a final targeted recheck where applicable. Uncapped automatic repair and release review also stop if the same finding returns a third time after repair. A stop leaves unresolved issues on record. See [accepted limitations and convergence](docs/GUIDE.md#accepted-limitations-and-convergence).
- **It can use two model families.** The mixed profile pairs Claude and Codex readers. In the VP ≠ VNP series each family caught errors the other missed. The [editor's guide](docs/EDITOR.md#4-mix-model-families) gives the cases.

### Weaknesses and known failures

- **A false sentence can pass.** In [tensor Version 5](https://github.com/lpkralv/lean-exposition-papers/blob/main/tensor-distances/v5/ISSUES.md) three incorrect explanations passed the automatic check of that time. One required equal energies and omitted equal sizes. Version 1.0.0 extends the claim check to explanatory prose and worked examples. No test shows that it would catch those three errors.
- **There is no controlled comparison with the earlier workflows.** We have not rerun any example paper with 1.0.0. The [comparison page](https://github.com/lpkralv/lean-exposition-papers/blob/main/SKILL-COMPARISON.md) says which recurring problems have a check and which still need judgment.
- **The historical reviews were automated.** AI readers can share blind spots. None of the historical examples has had human peer review.
- **A dependency list does not explain a proof.** The planner reports what the proof used. Deciding which of those facts a reader needs explained takes judgment. Missing source ranges reduce what the planner can show. Reader comparisons of the four tensor accounts did not establish a best version.
- **Citations and history need a person.** The checker retrieves sources and flags missing support. It cannot settle priority or read a source it cannot reach. Such a gap can stay in the paper as a disclosed limitation. A false attribution has to be corrected.
- **Runs are long and use your model allowance.** New runs have no default call cap. The Version 7 benchmark took 56 model calls over 4 hours 36 minutes, before any independent publication review, with a workflow that predates this release. Ask for the estimate and set `--call-cap N` before you start. The cap counts attempts. The cost of each attempt varies.
- **Material leaves your computer.** Planning builds code from the project locally, so use a project you trust. Drafting and review can send the staged proof material, the manuscript and supporting evidence to Anthropic, OpenAI or both. Run files and caches remain on disk until removed. Literature and citation checks contact external sites. See [what leaves your computer](docs/GUIDE.md#what-leaves-your-computer).
- **Project requirements.** The root project needs a declarative `lakefile.toml`. Source papers can be pinned from GitHub only. Release review runs on Claude Code and Codex only. The release was tested on macOS.
- **The approval guard is local.** It prevents accidental writes to the release record. It assumes you control the machine and the local approval key.

## Example papers

[Lean Exposition Papers](https://github.com/lpkralv/lean-exposition-papers#readme) is the companion repository. It ranks **19 expositions and one retired draft** by completeness and evidence of correctness, with unresolved errors and incomplete drafts at the bottom. **All of them predate 1.0.0.** They come from earlier scripts, editorial revisions and automatic runs that had no numbered releases. The collection keeps the errors that led to later changes in the skill.

| Start here | What to look for |
| --- | --- |
| [OEIS A386660](https://github.com/lpkralv/lean-exposition-papers/tree/main/oeis/a386660/v2), rank 1 | An entropy crossing shows which of two bounds wins in each column of Pascal's triangle. The lower bound then singles out one column near the crossing. A separate calculation reproduced all 19 lines of the numerical example. |
| [Four accounts of one tensor theorem](https://github.com/lpkralv/lean-exposition-papers/tree/main/tensor-distances), ranks 12 and 17 to 19 | Version 4 works a crossing and midpoint calculation before the general argument. Version 5 compresses that step and contains three known errors. |
| [Six VP ≠ VNP companions and a retired rewrite](https://github.com/lpkralv/lean-exposition-papers/tree/main/vp-vnp), ranks 10, 11, 13 to 16 and 20 | The thin-trees paper follows one word through the argument. Its notes list three mathematical repairs that still await a final check. |

Each paper has a reading guide that says how it was produced, which passage to read first and what to be careful about. Its issue notes list corrections and open problems. [Which problems does Lean Exposition address?](https://github.com/lpkralv/lean-exposition-papers/blob/main/SKILL-COMPARISON.md) relates the recurring problems to the checks in 1.0.0.

One earlier exposition is published separately. [The Casimir exposition, Version 2](https://doi.org/10.5281/zenodo.24619939) explains Levent Alpöge's tableau Casimir bound. [Its repository](https://github.com/lpkralv/alpoge-lean-expositions) holds the full review record and a description of an early version of the method. Its notes say what review corrected in Version 1, including a false attribution.

## Install

You need Python 3.11 or later, elan, and a Lean 4 project whose root has a declarative `lakefile.toml`, with its pinned toolchain and dependencies. Planning makes no model calls. Drafting and review need a Claude Code login, a Codex login or both. By default the plugin works through those subscription logins and refuses API keys.

**Claude Code.** Install from this repository's marketplace.

```text
/plugin marketplace add https://github.com/lpkralv/lean-exposition
/plugin install lean-exposition@lean-exposition-local
```

Then open your Lean project in Claude Code and run `/lean-exposition:explain` with the theorem name. Ask for the estimate first.

**From a checkout, for Codex or terminal use.** Clone the repository and put the launcher on PATH.

```sh
git clone https://github.com/lpkralv/lean-exposition
export PLUGIN_DIR="$PWD/lean-exposition"
export PATH="$PLUGIN_DIR/scripts:$PATH"
```

For Codex, link each of the three directories in `$PLUGIN_DIR/skills` into `~/.agents/skills/`. For Claude Code, you can load the checkout with `claude --plugin-dir "$PLUGIN_DIR"`. To put the launcher in a separate bin directory, run `"$PLUGIN_DIR/install-launcher"` and keep the checkout in place. Run `lean-exposition backends` to check your provider logins without sending a prompt.

Some steps need further tools. Source retrieval uses Git and curl. Pinned source papers need Poppler's `pdftotext`. The PDF stage needs `pdflatex`. Verifying an exported bundle uses `shasum`. See the [user guide for installation and use](docs/GUIDE.md), especially [setup](docs/GUIDE.md#install) and [model profiles](docs/GUIDE.md#models-and-profiles).

## Try the example

From a checkout with the prerequisites installed, run this command in the repository root. It builds the small Lean project, stops with a plan and makes no model calls.

```sh
scripts/lean-exposition plan --project examples/triangular --root Example.tri_twice --profile mixed --backend claude --call-cap 0
```

In the macOS test of version 1.0.0 the plan found `Example.tri_twice` on line 5 of `Example.lean`, grouped 12 Lean entries into three project declarations and recorded zero provider attempts. The forecast started at 22 drafting calls, with an upper end that depends on repairs, and listed eight first-round readers for a separate mixed review. These figures estimate later calls. Planning writes no manuscript. A first plan may need to build the extractor in your user cache. Check [disk requirements](docs/GUIDE.md#troubleshooting) before planning a large project.

The [walkthrough](examples/triangular/README.md) starts a separate live run for drafting, review and export. Those steps use your model allowance.

## Common workflows

### Explain a theorem with the agent

1. Open the project's Lake root in Claude Code or Codex.
2. Ask for a plan and an estimate.

   > Explain the proof of `Example.tri_twice` with lean-exposition. Give me the estimate first and wait for my approval.

3. Read which providers will receive the proof material and how many calls the plan forecasts. State a total call cap if you want one.
4. Specify any audience or credit preferences. The [walkthrough](examples/triangular/README.md#4-answer-the-owner-questions) shows how to record them.
5. Read the draft, the Lean facts and the citation ledger.
6. Ask for a release review and rule on the findings referred to you.
7. Approve the exact version in your own terminal, then ask for the release copy.

### Run the stages separately from a terminal

From the checkout, run `cd "$PLUGIN_DIR/examples/triangular"` to use this example. These are separate commands to use as the run progresses. Substitute your run ID, call cap and output directory. Read the status before continuing after a stop. The last command exports a local reading copy.

```sh
lean-exposition backends
lean-exposition plan --project . --root Example.tri_twice --backend claude
lean-exposition estimate RUN_ID
lean-exposition run RUN_ID --call-cap N
lean-exposition review RUN_ID
lean-exposition status RUN_ID
lean-exposition export RUN_ID --dest DIR
```

`plan` prints the run ID. The cap `N` is a total for the run and includes retries and calls already made. The [walkthrough](examples/triangular/README.md) adds the owner questions, the rulings on findings and the [terminal approval](examples/triangular/README.md#7-approve-the-release-in-a-terminal) that a release copy requires.

### Other starting points

| Goal | Command | Section of the user guide |
| --- | --- | --- |
| Choose which theorem to explain | `lean-exposition survey --project PROJECT --out-dir DIR --headline Project.mainTheorem` | [Survey a compiled project](docs/GUIDE.md#survey-a-compiled-project) |
| Draft and review unattended | `lean-exposition auto RUN_ID --call-cap N`, then read `STOP.md` in the run directory | [Automatic release review](docs/GUIDE.md#automatic-release-review) |
| Review a manuscript you already have | `lean-exposition review RUN_ID --manuscript paper.md`, after planning its theorem | [Adopt or revise a manuscript](docs/GUIDE.md#adopt-or-revise-a-manuscript) |
| Send readers' reports back to the drafter | `lean-exposition run RUN_ID --from revise --reader-report report.md` | [Send a reader report to the drafter](docs/GUIDE.md#send-a-reader-report-to-the-drafter) |
| Prepare work without contacting a provider | `lean-exposition auto RUN_ID --no-dispatch` | [Automatic release review](docs/GUIDE.md#automatic-release-review) |

## Documentation

- The [user guide for installation and use](docs/GUIDE.md) takes you from installation to export.
- The [editor’s guide](docs/EDITOR.md) covers choosing the theorem, extending an earlier paper, ruling on findings and choosing reviewers.
- [Where drafting and automatic review can stop](docs/STOPS.md) lists each stopping condition and what to do next.
- The [documentation index](docs/README.md) links to individual tasks and defines the terms used in the guides.

## Credit and license

Louis P. Slothouber set the goal of building a tool to explain Lean proofs and publishes this repository. The theorems and formal proofs explained in the example papers belong to the authors and projects credited in each paper. The expositions are separate texts, written and reviewed by AI models.

The plugin is distributed under the [MIT license](LICENSE). To [report a problem](https://github.com/lpkralv/lean-exposition/issues), include the plugin version, Lean toolchain, command and a small example you can share. Remove private proof material and account details from logs.

## Technical reference

The remaining sections describe the dependency extractor, which the code calls Pass A, and the files it writes. Read them to audit the planner or to compare proof coverage across papers. For ordinary use, continue with the [user guide for installation and use](docs/GUIDE.md).

[Run the extractor](#run-pass-a) · [Output files](#outputs) · [Graph construction](#compiled-graph-and-folding) · [Source index format](#source-index-format) · [Measures](#measures) · [Coverage comparison](#compare-candidate-roots) · [Prior accounts](#standing-report-and-blind-draft) · [Repository layout](#layout) · [Typesetting](#typeset-a-reviewed-manuscript)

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
