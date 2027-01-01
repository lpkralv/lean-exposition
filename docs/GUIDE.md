# Lean Exposition user guide

This guide covers installation, choosing a theorem, estimating model usage, drafting, review and export. Choose the starting point that fits your project.

- **Trying the plugin for the first time?** [Install it](#install), then [plan the triangular-number example without making a model call](../examples/triangular/README.md#check-the-installation-without-spending-model-calls).
- **Working on a Lean proof?** [Find the declaration](#find-the-name) or [survey the project](#survey-a-compiled-project). [Plan and estimate](#plan-and-estimate) before you [start drafting](#run-the-draft). Check [what goes to providers](#what-leaves-your-computer).
- **Already have a draft?** [Adopt an existing manuscript](#adopt-or-revise-a-manuscript) or [resume review](#review). For a stopped run, read [the stop reasons](STOPS.md) and [troubleshooting](#troubleshooting).
- **Ready to share?** [Take a local reading copy](#take-a-copy) or follow the [owner approval and release steps](../examples/triangular/README.md#7-approve-the-release-in-a-terminal).

[Install](#install) · [Survey](#survey-a-compiled-project) · [Plan](#plan-and-estimate) · [Draft](#run-the-draft) · [Review](#review) · [Adopt or revise](#adopt-or-revise-a-manuscript) · [Settling](#settling-release-review-policy-7) · [Limitations](#accepted-limitations-and-convergence) · [Layout](#layout-before-release) · [Export](#take-a-copy) · [Troubleshooting](#troubleshooting)

## Install

In Claude Code, add the marketplace with `/plugin marketplace add https://github.com/lpkralv/lean-exposition` and install with `/plugin install lean-exposition@lean-exposition-local`.

From a checkout, set `PLUGIN_DIR` to the absolute path of the lean-exposition directory. Put the launcher on PATH and start Claude Code or Codex in the Lean project's Lake root.

```sh
export PATH="$PLUGIN_DIR/scripts:$PATH"
```

In Claude Code, load the checkout with `claude --plugin-dir "$PLUGIN_DIR"`. For Codex, link each directory from `$PLUGIN_DIR/skills` into `~/.agents/skills/`. To install the launcher in a separate bin directory, run `"$PLUGIN_DIR/install-launcher"` and keep the checkout in place. Install Git and curl for repository and source retrieval, Poppler’s `pdftotext` for pinned papers and `shasum` for bundle verification. Planning requires Python 3.11 or later, elan, the project's pinned Lean toolchain and local dependencies.

Planning requires a declarative `lakefile.toml` in the root project. The planner rejects a root with `lakefile.lean`. Prebuilt dependencies can use executable configurations.

Approval is a local trust boundary. Only the owner runs `approve-release` in an interactive terminal and retypes the displayed 12-character digest. The command refuses a nonempty `LEAN_EXPOSITION_AGENT`, `CLAUDECODE` or `CODEX_THREAD_ID`. The command authenticates the decision, public links and licence with a private per-run key bound to the version directory and both digests. Signed release requires every round to carry the current feature set, a frozen convergence policy or historical version limit, format-2 findings and either the settling marker with policy 7 or full-panel policy 8. Adopt historical manuscripts with ineligible rounds under a current plan. The Claude Code hook guards Write, Edit and Bash commands naming the approval file or key. These controls prevent accidental writes. A process with deliberate access to all the owner’s files can obtain the key.

## Find the name

Use the qualified Lean name of the theorem. Hover over the declaration in your Lean editor to check its name and statement. You can also give your agent a file and choose among the declarations it finds.

## Survey a compiled project

Use the survey before choosing a theorem to explain. It reads compiled Lean modules and makes no model calls.

~~~sh
lean-exposition survey --project /path/to/project --out-dir /path/to/survey \
  --headline Project.mainTheorem --headline Project.secondTheorem \
  --target Project.sideResult
~~~

Repeat `--headline` for each headline theorem and `--target` for each theorem you want to check. Use qualified Lean names. When you omit the headlines, the command lists guesses from theorems with no other project declaration using them, putting Solution-like modules first.

Survey expects existing `.olean` and `.ilean` files and reports missing files before extraction. It reads the libraries in `lakefile.toml` by default. If some project libraries are unbuilt, pass `--library PREFIX` once for each built library you want to survey. Repeat `--library` to supply prefixes for a project configured with `lakefile.lean`. Use `--source-root` and `--build-root` for nonstandard paths. The extractor may need a local build in its cache on first use.

To reuse an extracted graph, pass `--database /path/to/graph.sqlite` instead of `--project`. The survey covers the modules recorded in that graph. Supply `--source-base /path/to/project` if paths recorded in the database are relative to a directory other than the database's parent.

Read the ten ranked entries and the off-road list in `survey.md` or use `survey.json`. Road membership uses compiled dependencies. The ranking uses lines that support each result exclusively within the folded dependency graph reachable from the headlines, followed by its own indexed declaration length. Each headline is a separate root, even when it supports another headline. Support shared by independent headline paths is credited to none of those headlines. Shares use the total indexed lines on the road. Named off-road targets show their own indexed length and any shared supporting lines with the nearest on-road theorem.

The fold threshold defaults to `0.8`. Change it with `--fold-threshold FRACTION` to adjust how much on-road support a step must carry to be folded into its parent. Pass `--coverage-index FILE` to check for an existing exposition in a local release index. The survey does not judge whether the mathematics is new.

## Plan and estimate

Planning is local. The estimate shows which providers receive staged proof material during drafting and quotes release review separately. `estimate RUN_ID --source-editions N` also shows the policy-7 forecast by model and stage, including release layout. Use it before drafting for a fresh end-to-end estimate. Use `lean-exposition backends` to check local provider logins without submitting a prompt.

To move runs and the shared extractor cache to another volume, set `LEAN_EXPOSITION_STATE` or pass `--state-dir DIR` to each command. The flag takes precedence. Choose a directory outside the Lean project and tool installation.

Keep the private owner form outside the state directory. Reuse it for another paper in a series. An answer recorded with `owner-answer --series` applies to the series. A root-specific answer takes precedence. The CLI dates each answer and freezes both the form and its effective answers at plan time. To defer an answer, use `--unresolved`. Add `--material` if the open question blocks release. For a factual credit or publication claim, pin its documentary receipt with `--receipt FILE`. [Owner decisions](EDITOR.md#record-the-owners-decisions)

New plans enable review history, owner decisions, citation inventory, stable prompt prefixes, collateral checks and evidence retries. Planning without a form freezes an empty set of permissions. A saved run uses its original manifest. When reproducing an older plan, `plan --legacy-workflow` recreates the historical path. Add its original `--review-workflow FEATURE` selections if it used an earlier opt-in workflow.

New plans can accept citation findings about missing evidence as documented limitations. Pass `plan --no-accept-limitations` to keep eligible findings open too. The choice is frozen in the run. [Accepted limitations and convergence](#accepted-limitations-and-convergence)

## Automatic release review

Use `auto` for unattended drafting and release review. Plan with `--backend codex` to assign Codex the writing and revision roles, and confirm the routing and call estimate. Show the estimate and start the run. Set `--call-cap N` only when the owner specifies a total limit, including calls already used. Run the same command to resume.

```sh
lean-exposition auto RUN_ID --state-dir /path/to/state
```

Keep `--state-dir` on plan, estimate, and resume commands for a run in a nondefault state directory. Omit it when using the default directory.

New runs use convergence for the draft gate and release review. The driver resumes a completed draft gate at its last reader reports. It applies precise mathematical corrections and rechecks the changes against the evidence. Excess explicitly labelled optional material goes to the gate reviser. Any unmet 15 percent target is recorded in ISSUES.md. During release review it proposes revisions, submits them through settling preflight, and checks the abstract against the body. The layout pass compiles the PDF and checks the typeset abstract.

For a source paper, supply `--source-pdf /path/to/paper.pdf` on first submission. The edition must pass the ordinary Git pin check. For a plan without a draft, `--manuscript paper.md` starts automatic review from an existing paper.

Read `STOP.md` in the run directory. A cap stop gives calls used and the estimate to continue. An uncapped repair stops on convergence and records the remaining findings as open. Automatic repair can work with proposed defaults in `preferences.json`. At the release decision, the owner confirms or changes each proposed default and passes the completed file with `--preferences FILE`. A root-proof error holds release and records the tool's diagnosis. A convergence stop names the reason and points to `ISSUES.md`. See [accepted limitations and convergence](#accepted-limitations-and-convergence). At readiness, the owner can inspect the PDF and use the release approval command. The approval prompt and SUMMARY.md show each release reader’s verdict and up to 1,500 characters outside the listed findings, with a link to the full saved reply.

Use `--no-dispatch` on an offline copy to stop before login or provider admission. Local repairs and packet preparation can still write files in the copy.

Follow the example in [`examples/triangular/`](../examples/triangular/README.md) for the steps to draft, review and export `Example.tri_twice`.

## Run the draft

For a staged draft, use `lean-exposition run RUN_ID`. Add `--state-dir DIR` for a nondefault state directory. Resume with the same run ID. Read SUMMARY.md and NOTES.md when present for the latest disposition, outstanding work and earlier invocations.

### Whole-paper rewrite

New runs go from `revise` through `rewrite` and `claimcheck` to `citecheck`, `audit2` and the draft gate. The rewrite uses the revised paper and its strategy, proof, literature and review evidence. It can reorganize the whole argument while keeping statements and mathematical steps. The output includes the updated concordance and `rewrite-log.md`, which records where the strategy decisions, hardest-step calculations and important reasons appear.

The gate reads for a self-contained proof outline, purposeful section openings, concrete failed approaches and the verified role of the result. These passages are part of the proof for editorial budgets. Drafting comments identify them for the counters and disappear from the credited reading copy. The runner protects statements, definitions and displayed formulas. It restores a few changed statements mechanically when that resolves every hard failure. Otherwise it retries from the rejected rewrite. If that retry fails, the checks continue on the revised draft and the run reports the fallback.

Disappearing prose, table rows and inline math go to one targeted restore pass, then to audit2 with their original text. Audit2 records where each passage survives, why it is superseded, or what was lost. Lost proof content becomes a required gate repair. A marked share above 40% produces a warning. If required exposition remains open after the gate rounds, drafting continues and the release stays held. See ISSUES.md and SUMMARY.md.

`claimcheck` compares the revised and rewritten drafts. Each batch contains up to 100 new sentences, table rows or displays, with their IDs, lines and text. The first round also checks existing claims in required passages and worked examples. Readers compare each mathematical hypothesis and quantifier with the proved statement and test cases outside any omitted hypothesis. For literature claims they match each detail and its wording to the level of evidence in the staged notes and cite note lines. The runner retries missing IDs once and checks replacements once. `claimcheck.json` records unresolved findings for the gate.

Each gatefix checks the claims it adds or changes and sends unresolved items to the next gate. After citefinal the checker also reads `citations-final.md`, makes at most one repair pass, and checks only the affected items again. Any remaining claims go in `ISSUES.md`. Previously supported wording is reused and completed model replies are saved for resume. The draft gate keeps its convergence rule. A provider usage limit or login failure pauses the run.

New plans save `hardest_step_checks = true` in `target.toml`. Saved plans without this setting retain their previous prompts, claim scope and stages.

### Send a reader report to the drafter

Use one `--reader-report` per text or Markdown file. The reviser receives the reports alongside the original reviews and records a disposition for each substantive comment. If the reports use line numbers from a later draft, supply that draft as `--reviewed-manuscript`. The reviser uses it to locate comments and edits the manuscript selected by the normal drafting pipeline.

```sh
lean-exposition estimate RUN_ID --from revise --reader-report reader-a.md --reader-report reader-b.md
lean-exposition run RUN_ID --from revise --reader-report reader-a.md --reader-report reader-b.md
```

Add `--reviewed-manuscript reviewed.md` to both commands when needed. To edit that manuscript using only the supplied reports, add `--revise-from-reviewed`. The reviser preserves untouched text and reads `concordance.md` beside the reviewed manuscript when supplied. The run saves the reports and manuscript for resume. A new draft produced by rerunning from `revise` or an earlier stage starts release review at round 1. The previous rounds stay in `draft-review-history/`, and all prior calls count toward an explicit cap.

In the final citation ledger, “Pinpoints unverified” means the cited location still needs checking. In the Lean facts, `sorryAx` means the theorem depends on a placeholder proof. Inspect `build/project/root-axioms.log` in the run directory. A checked theorem assumes every hypothesis in its statement.

## Review

New runs have no default call cap or version limit. A call cap covers all provider calls for the run, including drafting and retries. The estimate includes citation verification, but the edition count is usually unknown at plan time. Empty or fully reused inventories need zero verifier calls. An explicit cap pauses before a batch that would exceed it. Earlier runs retain their saved budget and round settings. Use `--no-call-cap` to explicitly clear a saved call cap.

Set `plan --max-rounds N` to limit release review versions, or `plan --max-fix-rounds N` to limit draft gate repairs. The first panel reads the complete frozen manuscript. The later panel scope follows the settling policy below. A failed collateral check holds the proposed revision before the next version freezes. At the limit, stop with the saved disposition. A mathematical judgment can hold publication when a named check fails or an accepted adjudication identifies a contradiction. Cite the failed check and output or the accepted finding ID, quote the frozen manuscript and the Lean declaration it contradicts, and explain the discrepancy. An unsupported reader opinion belongs among the open questions. Bring referred editorial choices to the owner.

If status reports a parked version, follow its evidence instructions. Use `review RUN_ID --retry-evidence`. It keeps the manuscript digest and binds new evidence, the release panel with its frozen reading scope and a new disposition to it.

## Adopt or revise a manuscript

For an existing paper, plan its evidence and submit the Markdown directly. Release credits come from the nonempty `## About this document` section by default. If the paper uses another level-2 heading, pass its title to `--credits-heading`, as in the example below. For a merged paper, repeat `--root` to build the union of its proof closures. Each shared declaration and source line counts once.

```sh
lean-exposition plan --root Example.tri_twice --root Example.unrelated --profile mixed
lean-exposition review RUN_ID --manuscript paper.md --credits-heading "Verification and provenance" --focus new-sections.txt
```

The focus file reaches every reader verbatim. If the paper needs generated credits, confirm the owner's permitted credit line and its documentary basis in the plan. Pass `--generate-credits` with `--manuscript`. For a governed run, the CLI uses the frozen credit permissions. An explicit `--authorship` must agree with the permitted wording. Inspect the staged credits before proceeding.

For an adopted paper, `status RUN_ID` prints the source path and digest. Resume with `review RUN_ID`. Submit later edits with `review RUN_ID --revision edited.md`, adding `--focus FILE` to replace the inherited note for that version. The revision inherits the credits heading recorded in `round.json`. If the heading changes, pass the new title with `--revision edited.md --credits-heading "New title"`. Release export copies the selected attribution into `CREDITS.md` byte for byte.

When review raises a new question, discuss it with the owner, offer a default and summarize the proposed change for confirmation. Use a fresh private amendment file, for example

```sh
lean-exposition owner-questions RUN_ID --question literature
lean-exposition owner-answer RUN_ID --form amendment.json --owner "$owner" --question literature --wording "$confirmed_wording" --use review --use revision
lean-exposition review RUN_ID --revision paper.md --amend-owner-decisions amendment.json
```

The amendment identifies the preceding snapshot. The next successful freeze preserves both versions of the decisions. At the first review, you can supply the amendment with the initial manuscript.

## Source paper

Source-paper pinning supports GitHub origins only in v1.0. To include a pinned source paper, pass `--source-pdf /path/to/paper.pdf` on the first review. The file must match its committed bytes at HEAD in a checkout with a GitHub origin. The review uses local Git objects and Poppler’s `pdftotext`. Each reader gets `inputs/evidence/source-paper.pdf` and `source-paper.txt`, whose markers count physical PDF pages starting at 1. Use the PDF to check printed page numbers when the numbering differs. The verifier checks citations to the recorded GitHub blob or raw URL against the frozen text.

To add the paper to an existing run, use `lean-exposition review RUN_ID --revision manuscript.md --source-pdf /path/to/paper.pdf`. You can pass the current version’s frozen manuscript to review the same text with the added evidence. This opens a new version. Later revisions inherit the paper, and ordinary resume only needs the run ID.

## Citations and edits

The first invocation freezes the selected Markdown and its Lean evidence in `release-review/v1/` in the run directory. Read `round.json` there for the manuscript SHA-256, reviewer assignments and pending slots. Each completed slot has a `report.md`. Every post-review edit needs its own delta verdict, including edits to prose, headings and front matter. The reviewer sees changed blocks with claims first, followed by prose. A missing or negative verdict blocks readiness and release. Byte-identical text needs no edit verdict. Find the edits in `statements.json` and their verdicts in `DELTA.md`. If a run pauses at an explicit cap, the owner can set a higher total with `--call-cap N`. Repeat the command to retry pending slots against the frozen version, even if the working draft has since changed.

Each new version has a frozen `inputs/evidence/citation-verification.json` in its round directory. For a review completed under an earlier policy, submit the manuscript with `--revision` to apply the current checks. The literature model checks the manuscript's references and numbered results, including changed DOIs and page ranges. Each VERIFIED quotation matches independently retrieved text after whitespace normalization. A printed DOI or URL must also match the fetched source by DOI, URL or independently recorded redirect target. Web fetch records give the final URL, retrieval time and text hash. A frozen-paper record gives the pinned URL, packet path, PDF hash and extracted-text hash. A CORRECTED citation holds release until a reviewed revision supplies the correction at that reference. UNVERIFIABLE rows record why the check could not confirm the citation. The structured `problem` field distinguishes missing evidence from a wrong binding or a contradiction. All readers, adjudication and delta review use this evidence.

### Repairing a sealed citation source pack

Use the same Markdown that originally sealed the pack.

```sh
lean-exposition review RUN_ID --pin-sources MANUSCRIPT --repin-pending --source-leads leads.json
```

The leads file maps the keys in `sources/*/source.json` to ordered lists of HTTP(S) URLs or absolute local file paths. The command looks for matching title, byline and edition information in the copy. It records each attempt and accepts only a matching copy with readable text. Missing copies, mismatches and PDFs with no text layer become `unfetched` with a reason. For these works the citation note records the access gap, the manuscript keeps the attribution, and numbered locators are dropped. Substantive attribution and proof checks still apply.

The command makes no model calls. It saves the successor in `sources/.repinned/`, with its own policy, records and a hash of the previous policy. The original pack and all fetched and unfetched records are preserved. A held automatic review replays its completed first repair pass and starts the remaining citation and repair work in a new set of packets. Existing review versions keep their original source policy. The next manuscript version uses the successor when it is frozen. Run `auto --no-dispatch` with the run ID to see the remaining work without calling a provider. Fresh packs created with `--pin-sources`, including with `--cached-sources-only`, record unresolved copies as `unfetched`.

The entire old text of an automated v1 edit must fit on the ruling’s quoted line, and each change must overlap the quotation. When a ruling has no quotation, the edit must stay on the cited line. A rejected batch leaves the reviewed manuscript intact. A visibly disclosed, accurate limitation appears in `current.json` under `qualifications` and in the exported README. A mathematical error requires repair and review.

For a finding referred to the owner, show the finding ID, the passage and the available decisions. Confirm the decision and reason before recording it. For example, when the owner requests repair, use a new file for the ruling.

```sh
lean-exposition owner-ruling-form RUN_ID --form ruling.json --owner "$owner" --id "$finding" --decision require-fix --reason "$reason"
lean-exposition review RUN_ID --owner-ruling ruling.json
```

Full-panel rounds, the initial settling round and the optional final read send the complete manuscript. Subsequent settling readers receive excerpts and the corresponding ledger rows with original manuscript line numbers. The receipt establishes the text sent, the returned assessment and the verbatim passage it cites. It cannot establish that the reader understood every line. Journal readers also enumerate the external references for comparison with the citation ledger. A pending credit line holds release until the owner confirms documented wording or explicitly omits credits. Legacy reviews remain available for replay and reading copies. Start a current plan to release one of those manuscripts.

The [editor's guide](EDITOR.md#owner-rulings) gives the permitted decisions for each finding type. The disposition dates the ruling. An accepted qualification also needs an exact manuscript quote and independent confirmation.

## Settling release review (policy 7)

New plans use settling policy 7. The first panel reads the whole manuscript independently. Later panels get the changed passages, their dependent uses and the open items. Source line numbers in those packets still refer to the frozen manuscript. On unchanged passages, ordinary new style findings become suggestions. Mathematical objections, required repairs and findings subject to limitation review still receive a disposition. The disposition groups objections by passage and claim and lists the issues still open. A positive delta verdict confirms a repair.

Run `lean-exposition review RUN_ID --preflight --revision FILE` before submitting an edited candidate. This local command reports which checks ran and the candidate SHA-256 when it inspected a settling candidate. It selects possible mathematical edits heuristically and extracts recognizable locator text. Compare changed claims manually with the actual source, especially inequalities and hypotheses. On first adoption use `--preflight --manuscript FILE` for layout and disclosure checks, including the closing heading and formal language. A missing locator is printed explicitly. Resolve every listed accepted finding by editing its passage, recording an eligible owner ruling or confirming a qualification. Then submit the same file with `review RUN_ID --revision FILE`. Submission repeats the local checks.

New runs use the convergence rule below, including when limitations must be repaired. Earlier runs keep their frozen rule. After a convergence stop the owner can qualify named editorial items through the ruling form, stop review, or submit a repaired candidate with `--resume-after-repair --revision FILE`. The repair still has to pass preflight. A ruling binds the finding’s claim to its passage digest. Applying a ruling to a mathematical finding requires its exact ID. A require-fix decision keeps its repair open. A ready candidate can receive one optional `review RUN_ID --final-read` within the plan's version limit.

Keep descriptions of citation checking out of the manuscript, apart from the generated Limitations subsection described below. Each round generates CITATION-NOTE.md from its frozen ledger. The note discloses unavailable original-language sources, unpublished companions, blocked DOI resolution and paywalls or cookie walls. A wrong locator, contradicted attribution or missing check has its own disposition.

## Accepted limitations and convergence

A new plan can document a citation limitation only when the checker or adjudicator records `problem: missing-evidence`. This can cover a bibliography entry, locator, edition or source check. The other field values are `wrong-binding`, `false-or-misattributed` and `other`. These findings, missing checks and archived findings without the field stay open for repair or verification. Mathematical and owner-required repairs stay open. Concordance location failures are tool issues recorded in ISSUES.md.

Accepted items appear in a `## Limitations` subsection under `## Citation note`, a separate, tool-generated section of the manuscript that intentionally follows "Sources and checking", and in `ISSUES.md` in the run directory with any open items. `auto` inserts the subsection. With manual `review`, a version that lacks it is held with "Add the generated limitations to the manuscript". Copy the `## Limitations` block from that round's `CITATION-NOTE.md` exactly into the Citation note section and submit the file with `--revision`. Exports include `ISSUES.md`. A limitation stays in the note when a later reader omits it. Verification, a confirmed repair, or a change to the cited reference, URL or locator can clear it.

The draft gate, automatic repair and release review stop after two attempts that fail to beat their best open-finding count. For example, 5, 4, 5, 4 stops on the last 4. The release-review count starts again after a ready or documentation-only round with zero substantive findings. Repeated zero-count holds can still stop. The draft gate applies exact requested replacements and rechecks them, with a final exact edit and recheck at the plateau when applicable. A math error holds the gate immediately. Uncapped automatic repair and release review also stop when the same finding returns a third time after repair.

Each improving attempt strictly lowers a nonnegative integer. Between improvements, two flat attempts exhaust the allowance. The gate's final exact recheck adds at most one attempt per best count. An unreadable independent report leaves release held. Other available work can proceed, and that reader receives a full read next time. Repeated submissions that leave the same round unchanged stop after two attempts. Retry and timeout limits still apply to individual calls. This gives every automatic drafting and review cycle a stopping point without a call cap or a fixed version limit.

Read the stop reason and open findings in `ISSUES.md` and `STOP.md`. A ready paper or a pending owner decision ends the automatic review. After a convergence stop the owner can qualify named items, stop, or submit a repair with `review RUN_ID --resume-after-repair --revision FILE`.

## Answering findings on a policy-7 revision

After a recorded upgrade you can answer an open adjudicated finding on the next manuscript, including one the previous panel accepted without referral. Show the owner the finding and the candidate passage. Generate a form for the confirmed decision. Line numbers start at one.

```sh
lean-exposition owner-ruling-form RUN_ID --candidate next.md --line 12 --id "$finding" --owner "$owner" --decision reject --reason "$reason" --form decision.json
lean-exposition review RUN_ID --revision next.md --candidate-ruling decision.json --repair-locators repairs.json --preflight
```

For a supersession, add `--supersedes OLD_FORM_SHA256` to the form command. Read the digest from the previous signed entry for that ID (`owner_form_sha256`). The new entry records both values. The original decision file stays in the run. For a batch, combine the entries from forms with identical bindings and signer. Every entry binds the original adjudicated claim and a particular candidate passage. An unnamed mathematical finding still needs its own disposition. A qualification requires a verbatim disclosure and independent confirmation.

When the repair is elsewhere, give the operator’s locators as a JSON list, for example `[{"id":"v2/cold_read-2/F1","line":12,"quote":"Each defect is nonnegative"}]`. Quote changed text on that candidate line. For an evidence finding, point to the corresponding revised citation or passage and retain the evidence for the delta reader. An external note alone cannot supply a manuscript quote. Supply either or both files as needed. After preflight passes, submit the same revision with the same flags and any owner-specified call cap. Preflight checks the location. The delta reader must still confirm the repair against the original objection.

Historical runs keep their frozen workflow. To adopt settling, use `review RUN_ID --upgrade-policy 7` after a completed version. This records the transition for the next version. Supply the repaired candidate with `--revision FILE` in the same command or a subsequent submission. A policy number alone cannot distinguish the earlier full-panel workflow from settling. The new round also records its settling marker and its parent's digest.

## Layout before release

Policy-7 review checks layout in local preflight, the scoped settling review
and the final full read. The disposition and `DELTA.md` report layout holds
with IDs beginning `layout/`. A layout hold clears when the passage passes
or the owner signs a `reject` ruling for the named issue. Use `require-fix`
to keep the issue open. A layout ruling covers the printed passage and has no
effect on the mathematical disposition.

Add a `[layout]` table to the run's `target.toml` to override any of these defaults.
The next review round records the effective limits with its frozen inputs.

```toml
[layout]
abstract_words = 250
paragraph_words = 200
inline_math_chars = 60
inline_relations = 2
section_words = 1500
abstract_added_sentences = 2
reject_formal_language = true
sections_per_example = 4
```

Prose counts each inline formula as one word and excludes displays. Tables and reference lists are exempt from paragraph limits, as is the concordance appendix in a historical manuscript.
The section limit applies where there is no subsection. Put the
full proof-checking disclosure under one closing Sources and checking heading.
A sentence that cites a source reports that work and is outside the formal check.
Mark each claim taken from or compared with other work with † only when the
sentence has no citation. That claim is also outside the formal check. Examples, illustrations,
failed shortcuts and motivation are informal and unmarked. Explain this in one
short paragraph in Notation, or at the end of the first section if there is no
Notation section. Explain † there if the paper uses it.
Refer back to that paragraph in Sources and checking. End every Markdown proof
with ∎ and use the same placement throughout. In TeX use an amsthm proof
environment or a terminal `\qedsymbol`. The draft gate, release preflight and
layout validation apply the saved policy. New plans save `uncited_only_daggers`
alongside `sources_only_daggers`. Earlier runs use their original prompts and rules.
Preflight also checks
repair completeness and changes to the abstract. Put hypotheses in the
numbered statement, glosses at first use in one clause, and long formulas
in displays. Reserve line-anchored additions for a single clause. Edit the
abstract only to change the result.

The formal-language check holds each occurrence of a dotted or underscored
inline-code identifier or a mention of Lean in prose, including the abstract,
proofs and Sources and checking. Refer to “a proof assistant” and omit its
name and the names of its axioms in that section. The scanner skips mathematics, bibliography entries and footnotes. Standalone verification prose after the bibliography entries is checked. Keep source names in the concordance artifact. Admission and release reject a duplicate closing heading or an unwaived formal-language occurrence.
The first frozen review round sets the applicable formal-language policy.

New plans also require worked examples. The floor is one per four major sections,
rounded up, with a minimum of one. A major section is a top-level section
containing a labelled result or proof, outside front matter, notation, related
work, references, provenance and appendices. A worked example in a proof
appendix can still count toward the floor. Set `sections_per_example = 0` to
disable the floor. The first review round freezes the setting. Older plans and
review rounds keep their existing policy.

Label a worked example with a heading containing “Example” or a bold or italic
lead such as “Example.”, “Worked example.”, or “Example 1.” LaTeX also accepts
a paragraph heading or emphasized lead. A run-in example covers its own
paragraph, attached displays or tables, and at most one following paragraph.
A headed example covers its whole section.
The check looks for at least 25 word tokens and evidence of concrete work,
such as numeric arithmetic, evaluation at numeric arguments, or distinct
numeric tuples linked by an outcome. A symbolic bound or index alone does
not meet the check.
Readers and repair checkers verify the hypotheses, arithmetic, outcome and
connection to the proof. A qualifying section counts once even when it presents
several instances. Worked-example words count toward the manuscript total and
are exempt from the labelled optional share. The paper has one floor finding,
which the owner may waive using the ordinary layout ruling. A waiver covers
the recorded shortfall and any smaller shortfall. A larger shortfall calls for
a new decision.

New plans carry `concordance.md` beside the manuscript. It holds source
names and locations for checking. A “Draft line before cleanup” in the file
refers to the input of that cleanup pass. Release review freezes its own
copy and includes it in review exports. Invalid formal-source locators
hold release. To correct it, put a file named `concordance.md` in the same directory as the
revised manuscript you pass to `--revision`. The owner
can instead waive a hold on a specific entry. The concordance is never part of the paper
or the posting package. `export` does put it in the bundle as a separate `concordance.md`
(and `layout/concordance.md` beside a checked PDF), so leave those files out of anything you post. Earlier plans and frozen rounds
can still carry their original appendix.

Once the reader and evidence gates clear, `review RUN_ID` runs the configured
writer to typeset the frozen Markdown as a standalone article. It checks the
numbered statements, formulas and citation pinpoints, runs the layout checks
and compiles with local `pdflatex` before the disposition can become ready.
The writer uses the run's cumulative call cap and this invocation's dispatch
window. A failed or capped pass leaves the version held. Resume with
`review RUN_ID`, or supply a complete LaTeX candidate for local verification
and compilation with `review RUN_ID --layout proposed.tex`. A final read of
identical Markdown reuses the verified layout.

The owner approves a disposition that binds both the reviewed Markdown and
the checked layout. The release bundle includes the LaTeX source and PDF
under `layout/` and records the result in `BUILD-RECORD.json`. To release
without this stage, set `plan --skip-layout` explicitly. The disposition and
build record report that decision. Ordinary policy-7 layout holds still
require repair or a signed ruling on an opted-out run.

Use `layout RUN_ID --manuscript FILE --out DIR` to prepare a standalone brief.
Add `--write` to produce a candidate or `--check FILE` to compare a supplied
Markdown or LaTeX layout. Then pass the resulting LaTeX to `review --layout`
to bind it to a release disposition.

## Fixed front matter

Pass `--front-matter FILE.toml` to `plan` to freeze the target's
`[front_matter]` table. The [field list](../src/engine/front_matter.py) covers the title pattern, short title, releasing author and contact footnote,
model credit, companion and About text. Supply the source's own statement
about human checking in `source_disclaimer`, with its pages. Place it just
after the abstract or at the start of the introduction.

The writer receives the rendered Markdown header and disclaimer. Review
checks their literal content before freezing any version. Keep the header
together and copy the supplied LaTeX lines verbatim when typesetting. If
the attribution needs to change, make a new plan with corrected settings.

## Take a copy

Run `lean-exposition export RUN_ID --dest DIR` for a local reading copy. Its README records the draft status and manuscript SHA-256. Use `--version 1`, for example, to read an earlier frozen draft.

To take a release copy, follow the terminal approval and export steps in [the example](../examples/triangular/README.md#7-approve-the-release-in-a-terminal). Export strips the adopted manuscript's local provenance path. To publish a historical manuscript, adopt it in a current plan and complete its release review.

Approval can also record an output licence with `--output-license` and verified links with repeated `--public-url`. Use `--public-url mailto:editor@example.org` to approve that exact public contact.

The package includes the review history and Lean check records. Frozen Lean source, rendered tasks, provider logs and local configuration stay in the run directory. From the bundle directory, verify the files with `shasum -a 256 -c MANIFEST.txt`. Choose a new directory to keep earlier exports, or use `--replace` to update managed files. Release export refuses a destination containing an unmanaged entry.

## Models and profiles

The default `session` profile gives every role the calling session’s backend, model and effort. Pass `--backend`, `--model` and `--effort` at plan time or export `LEAN_EXPOSITION_BACKEND`, `LEAN_EXPOSITION_MODEL` and `LEAN_EXPOSITION_EFFORT`. Flags take precedence. Outside an identifiable session the planner selects the sole logged-in backend or asks you to name one. With no model or effort override it uses the backend’s configured settings. The planner saves the routing in the run directory. When the backend chooses a native default, the first live admission queries the CLI for its selection without sending a prompt and records the dispatch settings for resume. Older CLIs can leave a value unreported.

Use `--profile claude-only` or `--profile codex-only` for seven release readers on one backend. When both backends are available and you want cross-family review, choose `--profile mixed`. In `mixed`, Claude drafts and revises by default. Codex checks the delta, citations and disputed scope. The adversarial, journal and cold-read pairs each use both backends. The checker backend reads prose and the author backend supplies the senior reader. Use `--backend codex` to reverse the assignments. Set models and effort separately with `--claude-model`, `--claude-effort`, `--codex-model` and `--codex-effort`. Mixed review needs both logins.

Use the strongest available writing model for `rewrite`. This stage makes the decisions about how the whole paper fits together, so writing quality matters most here. It defaults to the configured `intensive` level. In the target TOML, use `[overrides.rewrite]` with `entry = "NAME"` to select a `[models.NAME]` entry from the saved models file, or `level = "intensive"` to route by level. The estimate includes the rewrite, a possible hard-check retry and a possible targeted restore pass.

`strategy` and `claimcheck` also default to `intensive` and have independent overrides. Strategy develops a possible derivation of the central construction and a model calculation showing why the main estimate suffices. It also records one to three hardest steps in `strategy.json`. The outline works each supported calculation, with assumptions, the resulting identity or inequality, and the constant or budget compared with a cruder argument. The gate treats an outline that merely states the step as blocking. When the strategy found no calculation, the outline names the gap.

The estimate includes a possible strategy validation retry and separate claim checks after each gatefix and citefinal. Each check costs one call per batch of up to 100 eligible items, plus one retry for missing rulings when needed. The first and final checks can also spend a repair call per adverse batch and check affected items in batches, with the same retry rule. The forecast leaves the upper bound open when the amount of changed text or repair work is unknown.

A custom models file is copied into the run and its digest is recorded with the estimate. Template commands require an explicit `refuse_api_key = false`. Their environment contains only PATH, HOME, locale and temporary-directory settings. Same-adapter model aliases cannot establish independence for strict checks.

Single-backend readers, citation verifiers and ordinary delta checks work in separate sessions within the same family. Exact edits within the adjudicated bounds can proceed. A proposal requiring a scope judgment stays held unless the verifier differs in both family and backend/model pair. Confirming a qualification requires a different model from the adjudicator.

The models TOML switch `refuse_api_key` defaults to `true`. Claude then refuses an Anthropic key and Codex uses its ChatGPT login with key variables removed. To permit key billing, set `refuse_api_key = false` at the top of a custom models file or pass `--no-refuse-api-key` when planning a built-in profile. Use the same flag with `backends` to probe that mode.

Named models in example files reflect the choices available when the file was written. If a provider reports an unavailable model, check the affected role, select an available model in a new plan and review its estimate.

## Troubleshooting

Planning checks each Git dependency against its locked revision and uses the project's pinned Lake to verify the traces of required cached modules. A mismatch stops the plan. An unused tool package can stay unbuilt. If a required import has no compiled artifact, the planner can build declarative Lean libraries privately. Prepare dependencies with executable Lake configurations in the original project first. The planner budgets space for compilation, extraction, SQLite databases and planning on the state volume and requires 512 MiB of additional free space. While Lake runs, the planner monitors the same volume and stops the build if free space drops below the reserve. A fresh extractor cache needs 1 GiB free. The default dependency build limit is 200 module jobs. Set `--dependency-job-limit N` to change it, or pass `--allow-dependency-build` to approve a larger build. The free-space check applies in either case.

If credits reports “provenance is missing,” the draft carries a minimal notice. Supply the missing attribution before sharing it. The internal gate verdict applies to the draft before the final citation and credit edits.

If a stage pauses after a malformed reply, resume with the saved ID. Check SUMMARY.md and NOTES.md for the last successful work, then read the diagnostic for the pending stage.

For a manual check or handoff, find the matching completed command in `review-history/events/` and take its `invocation` ID. Save a short note in `review-history/annotations/ID.md`. The next render includes it in NOTES.md. Keep confirmed owner decisions in the dated forms.

For stage details see the [algorithm cards](../src/engine/ALGORITHM.md). For choosing roots, extending earlier papers, ruling on review findings and mixing reviewer families see the [editor's guide](EDITOR.md).

## What leaves your computer

Planning builds the Lean project locally. Work with a project you trust. Drafting and review send the staged proof material, manuscript and evidence to the model providers you configure. Literature searches can use the web. Source discovery may query Crossref with bibliographic metadata and retrieve public editions, including from arXiv and the URLs in the bibliography. Keep private sources out of a run unless you have permission to share them with those providers.

Before commissioning a long run, inspect the estimate. A call cap limits the number of attempts, not the cost per call. Use `--no-dispatch` with `auto` to prepare work without sending model requests. For optional reader comparisons, [record the questions and stopping rule](../skills/review/READER-CHECK.md) before requesting another read.
