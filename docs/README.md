# Lean Exposition documentation

The user and editor guides cover planning, drafting, release review and export.

Start with the [project overview](../README.md) for what the plugin does, its current status and its limits. The documents in this directory tell you how to use it.

| Document | Read it when | What it covers |
| --- | --- | --- |
| [GUIDE.md](GUIDE.md), the user guide for installation and use | You install the plugin or run any command | Installation, choosing a theorem, planning and estimates, drafting, review, layout, export, model choice and troubleshooting |
| [EDITOR.md](EDITOR.md), the editor's guide | You are responsible for a paper | Choosing which theorem to explain, deciding whether new material extends an earlier paper, ruling on review findings and choosing reviewers |
| [STOPS.md](STOPS.md), the stopping conditions | A run has stopped | Every place drafting and automatic review can stop, what caused it and what happens next |

## A first run

If you already have a Lean theorem in mind, follow these steps in the user guide.

1. [Install](GUIDE.md#install)
2. [Find the name](GUIDE.md#find-the-name) of your theorem
3. [Plan and estimate](GUIDE.md#plan-and-estimate)
4. [Run the draft](GUIDE.md#run-the-draft)
5. [Review](GUIDE.md#review)
6. [Take a copy](GUIDE.md#take-a-copy)

The [triangular-number walkthrough](../examples/triangular/README.md) follows the same steps on a small theorem. Its first section checks the installation without model calls.

## Find a task

| Task | Where to read |
| --- | --- |
| Install in Claude Code or Codex | [Install](GUIDE.md#install) |
| Choose which theorem to explain | [Survey a compiled project](GUIDE.md#survey-a-compiled-project) and [Choose the root](EDITOR.md#1-choose-the-root) |
| See the estimate before sending a model request | [Plan and estimate](GUIDE.md#plan-and-estimate) |
| Record decisions about audience, credits and publication | [Record the owner's decisions](EDITOR.md#record-the-owners-decisions) |
| Understand the rewrite and the checks on new claims | [Whole-paper rewrite](GUIDE.md#whole-paper-rewrite) |
| Send a reader's report back to the drafter | [Send a reader report to the drafter](GUIDE.md#send-a-reader-report-to-the-drafter) |
| Draft and review unattended | [Automatic release review](GUIDE.md#automatic-release-review) |
| Review a manuscript you already have | [Adopt or revise a manuscript](GUIDE.md#adopt-or-revise-a-manuscript) |
| Extend or merge earlier papers | [Extend, merge, or write anew](EDITOR.md#2-extend-merge-or-write-anew) |
| Give reviewers the source paper | [Source paper](GUIDE.md#source-paper) |
| See how citations and later edits are checked | [Citations and edits](GUIDE.md#citations-and-edits) |
| Repair the saved copies of cited sources | [Repairing a sealed citation source pack](GUIDE.md#repairing-a-sealed-citation-source-pack) |
| Rule on a finding | [Adjudicate](EDITOR.md#3-adjudicate) and [Owner rulings](EDITOR.md#owner-rulings) |
| Answer findings on a later version | [Answering findings on a policy-7 revision](GUIDE.md#answering-findings-on-a-policy-7-revision) |
| Learn why review stopped and what stays open | [Accepted limitations and convergence](GUIDE.md#accepted-limitations-and-convergence) and [STOPS.md](STOPS.md) |
| Meet the layout rules and produce the PDF | [Layout before release](GUIDE.md#layout-before-release) |
| Fix the title, author line and credits in advance | [Fixed front matter](GUIDE.md#fixed-front-matter) |
| Export a reading copy or a release | [Take a copy](GUIDE.md#take-a-copy) |
| Choose models and reviewer families | [Models and profiles](GUIDE.md#models-and-profiles) and [Mix model families](EDITOR.md#4-mix-model-families) |
| Know what is sent to model providers | [What leaves your computer](GUIDE.md#what-leaves-your-computer) |
| Resolve a build, disk space or malformed reply problem | [Troubleshooting](GUIDE.md#troubleshooting) |

## Terms the guides use

| Term | Meaning |
| --- | --- |
| Root | The theorem a run explains. A run can have several roots. |
| Closure or cone | Every project declaration the proof of a root depends on |
| Run | The saved state for one plan, identified by a run ID |
| Owner | The person responsible for the paper, who records decisions and approves a release |
| Draft gate | The check a draft must pass before release review |
| Release review | Review of a fixed version of the manuscript by a panel of readers |
| Settling, or policy 7 | The release review procedure for new plans. The first panel reads the whole manuscript. Later panels read the changed passages and the open items. See [Settling release review](GUIDE.md#settling-release-review-policy-7). |
| Delta verdict | A check that an edit made after review did what its ruling asked |
| Disposition | The recorded outcome for a reviewed version, which is either held or ready |
| Concordance | The file relating the paper's results to Lean declarations and source lines |

## Elsewhere in the repository

- The [skills](../skills/README.md) are the instructions the agent follows for explain, review and package.
- The [reader check](../skills/review/READER-CHECK.md) is the procedure for optional reader comparisons outside the formal review.
- The [writing brief](../prompts/tasks/writing-brief.md) states what every draft must contain.
- The [algorithm cards](../src/engine/ALGORITHM.md) describe each stage of the engine.
- The [dependency extractor reference](../README.md#run-pass-a) documents the graph the planner reads.
- The [example papers](https://github.com/lpkralv/lean-exposition-papers#readme) are ranked by completeness and evidence of correctness. All of them predate version 1.0.0.
