# From a Lean theorem to a reading copy

## Install

In Claude Code, add the marketplace with `/plugin marketplace add https://github.com/lpkralv/lean-exposition` and install with `/plugin install lean-exposition@lean-exposition-local`.

From a checkout, set `PLUGIN_DIR` to the absolute path of the lean-exposition directory. Put the launcher on PATH and start Claude Code or Codex in the Lean project's Lake root.

```sh
export PATH="$PLUGIN_DIR/bin:$PATH"
```

In Claude Code, load the checkout with `claude --plugin-dir "$PLUGIN_DIR"`. For Codex, link each directory from `$PLUGIN_DIR/skills` into `~/.agents/skills/`. To install the launcher in a separate bin directory, run `"$PLUGIN_DIR/install-launcher"` and keep the checkout in place. Planning requires Python 3.11 or later, elan, the project's pinned Lean toolchain and local dependencies.

The root project must use a declarative `lakefile.toml`. A root `lakefile.lean` is unsupported even with a cached build. Prebuilt dependencies can use executable configurations.

Approval is a local trust boundary. Only the owner runs `approve-release` in an interactive terminal and retypes the displayed 12-character digest. The command refuses a nonempty `LEAN_EXPOSITION_AGENT`, `CLAUDECODE` or `CODEX_THREAD_ID`. An agent with shell access could still forge a local record. The Claude Code hook guards Write and Edit.

## Find the name

In the example, `theorem tri_twice` appears inside `namespace Example`, so its qualified name is `Example.tri_twice`. Hover over a declaration in your Lean editor to check its name and statement. You can also give your agent a file and choose from the statements it finds. [Example source](../pipeline/fixtures/triangular/Example.lean)

## Plan and estimate

From the Lake project, run the command below to do the same local planning yourself. Check the available backends with `lean-exposition backends`. It runs the local CLI login-status commands without submitting a prompt.

```sh
lean-exposition plan --project . --root Example.tri_twice
```

To keep runs and the shared extractor cache on another volume, set `LEAN_EXPOSITION_STATE` or pass `--state-dir DIR` to each command, including `status` and `run`. The flag takes precedence. Choose a directory outside the Lean project and tool installation.

```sh
export LEAN_EXPOSITION_STATE="$HOME/lean-exposition-state"
lean-exposition plan --project . --root Example.tri_twice
```

The theorem says that twice the sum of the first *n* positive integers equals *n*(*n* + 1). Its **proof closure** follows the declarations Lean used in the statement and proof, recursively. Here it contains three project declarations after generated helpers are grouped with their owners. They are the theorem, the sum `Example.tri`, and `Example.product_step`. In the induction step the next summand contributes 2(*n* + 1) to the doubled sum, changing *n*(*n* + 1) into (*n* + 1)(*n* + 2). The unrelated lemma in the same file as the helper falls outside the closure. The line count covers distinct indexed source lines. Entries without a source range contribute no lines.

Ask your agent to estimate the proof for the intended reader. The triangular-sum example has a planner quote of **21–35 calls** through the credited draft, including possible fixes and retries. This estimate awaits measurement on a live run. Planning is local. Drafting sends staged proof material to the selected providers, and literature stages can search the web. The plan quotes release review separately.

Before planning a paper, discuss the questions that affect its text. The agent suggests defaults, summarizes your answers and waits for confirmation. For a series it records shared wording once. You can use the same CLI from a script. For example, after confirming the audience and the stages allowed to use it, set `owner` to the respondent's name and run

```sh
lean-exposition owner-questions --root Example.tri_twice --form series.json --question audience
lean-exposition owner-answer --root Example.tri_twice --form series.json --series --owner "$owner" --question audience --wording "Graduate seminar" --use draft --use review --use revision
lean-exposition plan --root Example.tri_twice --owner-decisions series.json
```

Keep the form outside the run directory. Use the same file for the next paper. Without `--series`, an answer applies to its named root and overrides that series answer. The CLI dates each answer and freezes both the form and its effective answers at plan time. For a deferred answer, use `--unresolved` and add `--material` if it blocks release. For a factual credit or publication claim, pin its documentary receipt with `--receipt FILE`. The editor's guide describes the receipt format and source-edition fields. [Owner decisions](EDITOR.md#record-the-owners-decisions)

New plans enable review history, owner decisions, citation inventory, stable prompt prefixes, collateral checks and evidence retries. Planning without a form freezes an empty set of permissions. A saved run uses its original manifest. When reproducing an older plan, `plan --legacy-workflow` recreates the historical path. Add its original `--review-workflow FEATURE` selections if it used an earlier opt-in workflow.

## Run the draft

Approve the quoted providers and a total number of calls, including retries. For example, if you approve 35 calls, run

```sh
lean-exposition run RUN_ID --call-cap 35
```

Resume under the same run ID. Open SUMMARY.md and NOTES.md in its directory first when they exist. They record the latest disposition, outstanding work and earlier invocations.

Open the credited `assembled.md` at the path printed on completion. Keep its SHA-256 and run ID with any comments. The run also prints paths to the Lean facts and final citation ledger. In the ledger, “Pinpoints unverified” means the cited location still needs checking. In the facts, `sorryAx` means the theorem depends on a placeholder proof. Inspect `build/project/root-axioms.log` in the run directory. Even a fully checked theorem assumes every hypothesis in its statement.

## Review

To start release review, run `lean-exposition review RUN_ID --call-cap 40` if you approve 40 provider calls in total. If drafting and retries used 25, that leaves 15. Budget one initial citation call per uncached source edition and up to one retry per edition. The edition count is unknown at plan time. Empty and fully reused inventories cost zero verifier calls. A revision also needs a pre-freeze collateral review. One review command can collect a panel, adjudicate findings, revise the manuscript and start another round. Every live dispatch, including a legacy-workflow review or retry, requires an approved cap. Review pauses before a batch that exceeds the remaining allowance.

A new plan allows three manuscript versions by default. Set `plan --max-rounds N` to choose the limit before review. On a release candidate, the full panel reviews the frozen manuscript. A failed collateral check holds the proposed revision before the next version freezes. At the limit, mathematical findings still require repair. Bring referred editorial choices to the owner.

If status reports a parked version, follow its evidence instructions. With an approved call cap, use `review RUN_ID --retry-evidence --call-cap N`. It keeps the manuscript digest and binds new evidence, a full release panel and a new disposition to it.

## Adopt or revise a manuscript

For an existing paper, plan its evidence and submit the Markdown directly. Release credits come from the nonempty `## About this document` section by default. If the paper uses another level-2 heading, pass its title to `--credits-heading`, as in the example below. For a merged paper, repeat `--root` to build the union of its proof closures. Each shared declaration and source line counts once.

```sh
lean-exposition plan --root Example.tri_twice --root Example.unrelated --profile mixed
lean-exposition review RUN_ID --manuscript paper.md --credits-heading "Verification and provenance" --focus new-sections.txt --call-cap 40
```

The focus file reaches every reader verbatim. If the paper needs generated credits, confirm the owner's permitted credit line and its documentary basis in the plan. Pass `--generate-credits` with `--manuscript`. For a governed run, the CLI uses the frozen credit permissions. An explicit `--authorship` must agree with the permitted wording. Inspect the staged credits before proceeding.

For an adopted paper, `status RUN_ID` prints the source path and digest. Resume with `review RUN_ID`. Submit later edits with `review RUN_ID --revision edited.md`, adding `--focus FILE` to replace the inherited note for that version. The revision inherits the credits heading recorded in `round.json`. If the heading changes, pass the new title with `--revision edited.md --credits-heading "New title"`. Release export copies the selected attribution into `CREDITS.md` byte for byte.

When review raises a new question, discuss it with the owner, offer a default and summarize the proposed change for confirmation. Use a fresh private amendment file, for example

```sh
lean-exposition owner-questions RUN_ID --question literature
lean-exposition owner-answer RUN_ID --form amendment.json --owner "$owner" --question literature --wording "$confirmed_wording" --use review --use revision
lean-exposition review RUN_ID --revision paper.md --amend-owner-decisions amendment.json --call-cap "$approved_cap"
```

The amendment identifies the preceding snapshot. The next successful freeze preserves both versions of the decisions. At the first review, you can supply the amendment with the initial manuscript.

## Source paper

Source-paper pinning supports GitHub origins only in v1.0. To include a pinned source paper, pass `--source-pdf /path/to/paper.pdf` on the first review. The file must match its committed bytes at HEAD in a checkout with a GitHub origin. The review uses local Git objects and Poppler’s `pdftotext`. Each reader gets `inputs/evidence/source-paper.pdf` and `source-paper.txt`, whose markers count physical PDF pages starting at 1. Use the PDF to check printed page numbers when the numbering differs. The verifier checks citations to the recorded GitHub blob or raw URL against the frozen text.

To add the paper to an existing run, use `lean-exposition review RUN_ID --revision manuscript.md --source-pdf /path/to/paper.pdf`. You can pass the current version’s frozen manuscript to review the same text with the added evidence. This opens a new version. Later revisions inherit the paper, and ordinary resume only needs the run ID.

## Citations and edits

The first invocation freezes the selected Markdown and its Lean evidence in `release-review/v1/` in the run directory. Read `round.json` there for the manuscript SHA-256, reviewer assignments and pending slots. Each completed slot has a `report.md`. Every post-review edit needs its own delta verdict, including edits to prose, headings and front matter. The reviewer sees changed blocks with claims first, followed by prose. A missing or negative verdict blocks readiness and release. Byte-identical text needs no verdict. Find the edits in `statements.json` and their verdicts in `DELTA.md`. Raise the total cap on resume if you approve more calls. Repeat the command to retry pending slots against the frozen version, even if the working draft has since changed.

Each new version has a frozen `inputs/evidence/citation-verification.json` in its round directory. For a review completed under an earlier policy, submit the manuscript with `--revision` to apply the current checks. The literature model checks the manuscript's references and numbered results, including changed DOIs and page ranges. Each VERIFIED quotation matches independently retrieved text after whitespace normalization. A printed DOI or URL must also match the fetched source by DOI, URL or independently recorded redirect target. Web fetch records give the final URL, retrieval time and text hash. A frozen-paper record gives the pinned URL, packet path, PDF hash and extracted-text hash. A CORRECTED citation holds release until a reviewed revision supplies the correction at that reference. UNVERIFIABLE rows record the fetch limitation. All readers, adjudication and delta review use this evidence.

The entire old text of an automated v1 edit must fit on the ruling’s quoted line, and each change must overlap the quotation. When a ruling has no quotation, the edit must stay on the cited line. A rejected batch leaves the reviewed manuscript intact. A visibly disclosed, accurate limitation appears in `current.json` under `qualifications` and in the exported README. A mathematical error requires repair and review.

For a finding referred to the owner, show the finding ID, the passage and the available decisions. Confirm the decision and reason before recording it. For example, when the owner requests repair, use a new file for the ruling.

```sh
lean-exposition owner-ruling-form RUN_ID --form ruling.json --owner "$owner" --id "$finding" --decision require-fix --reason "$reason"
lean-exposition review RUN_ID --owner-ruling ruling.json --call-cap "$approved_cap"
```

The release packet includes the complete manuscript text in every reader prompt. The receipt establishes the text sent, the returned assessment and the verbatim passage it cites. It cannot establish that the reader understood every line. Journal readers also enumerate the external references for comparison with the citation ledger. A pending credit line holds release until the owner confirms documented wording or explicitly omits credits. Legacy reviews remain available for replay and reading copies. Start a current plan to release one of those manuscripts.

The [editor's guide](EDITOR.md#owner-rulings) gives the permitted decisions for each finding type. The disposition dates the ruling. An accepted qualification also needs an exact manuscript quote and independent confirmation.

## Take a copy

Run `lean-exposition export RUN_ID --dest DIR` for a local reading copy. Its README records the draft status and manuscript SHA-256. Use `--version 1`, for example, to read an earlier frozen draft.

For distribution, inspect the text, credits, citations and reports in every included version. Check these for private paths, names and addresses. Export strips the adopted manuscript's local provenance path. Review `status RUN_ID` for the current ready version and digests. To publish a historical manuscript, adopt it in a current plan and complete its release review. When you approve sharing that exact review, record the decision yourself and export the bundle.

```sh
lean-exposition approve-release RUN_ID --version N --sha256 DIGEST --disposition-sha256 DISPOSITION_DIGEST
lean-exposition export RUN_ID --purpose release --version N --sha256 DIGEST --dest DIR
```

Approval can also record an output licence with `--output-license` and verified links with repeated `--public-url`. Use `--public-url mailto:editor@example.org` to approve that exact public contact.

The package includes the review history and Lean check records. Frozen Lean source, rendered tasks, provider logs and local configuration stay in the run directory. From the bundle directory, verify the files with `shasum -a 256 -c MANIFEST.txt`. Choose a new directory to keep earlier exports, or use `--replace` to update managed files. Release export refuses a destination containing an unmanaged entry.

## Models and profiles

The default `session` profile gives every role the calling session’s backend, model and effort. Pass `--backend`, `--model` and `--effort` at plan time or export `LEAN_EXPOSITION_BACKEND`, `LEAN_EXPOSITION_MODEL` and `LEAN_EXPOSITION_EFFORT`. Flags take precedence. Outside an identifiable session the planner selects the sole logged-in backend or asks you to name one. With no model or effort override it uses the backend’s configured settings. The planner saves the routing in the run directory. When the backend chooses a native default, the first live admission queries the CLI for its selection without sending a prompt and records the dispatch settings for resume. Older CLIs can leave a value unreported.

Use `--profile claude-only` or `--profile codex-only` for seven release readers on one backend. When both backends are available and you want cross-family review, choose `--profile mixed`. In `mixed`, Claude drafts and revises by default. Codex checks the delta, citations and disputed scope. The adversarial, journal and cold-read pairs each use both backends. The checker backend reads prose and the author backend supplies the senior reader. Use `--backend codex` to reverse the assignments. Set models and effort separately with `--claude-model`, `--claude-effort`, `--codex-model` and `--codex-effort`. Mixed review needs both logins.

A custom models file is copied into the run and its digest is recorded with the estimate. Template commands require an explicit `refuse_api_key = false`. Their environment contains only PATH, HOME, locale and temporary-directory settings. Same-adapter model aliases cannot establish independence for strict checks.

Single-backend readers, citation verifiers and ordinary delta checks work in separate sessions within the same family. Exact edits within the adjudicated bounds can proceed. A proposal requiring a scope judgment stays held unless the verifier differs in both family and backend/model pair. Confirming a qualification requires a different model from the adjudicator.

The models TOML switch `refuse_api_key` defaults to `true`. Claude then refuses an Anthropic key and Codex uses its ChatGPT login with key variables removed. To permit key billing, set `refuse_api_key = false` at the top of a custom models file or pass `--no-refuse-api-key` when planning a built-in profile. Use the same flag with `backends` to probe that mode.

Named models in example files reflect the choices available when the file was written. If a provider reports an unavailable model, check the affected role, select an available model in a new plan and review its estimate.

## Troubleshooting

Planning checks each Git dependency against its locked revision and uses the project's pinned Lake to verify the traces of required cached modules. A mismatch stops the plan. An unused tool package can stay unbuilt. If a required import has no compiled artifact, the planner can build declarative Lean libraries privately. Prepare dependencies with executable Lake configurations in the original project first. The planner budgets space for compilation, extraction, SQLite databases and planning on the state volume and requires 512 MiB of additional free space. While Lake runs, the planner monitors the same volume and stops the build if free space drops below the reserve. A fresh extractor cache needs 1 GiB free. The default dependency build limit is 200 module jobs. Set `--dependency-job-limit N` to change it, or pass `--allow-dependency-build` to approve a larger build. The free-space check applies in either case.

If credits reports “provenance is missing,” the draft carries a minimal notice. Supply the missing attribution before sharing it. The internal gate verdict applies to the draft before the final citation and credit edits.

If a stage pauses after a malformed reply, resume with the saved ID. Check SUMMARY.md and NOTES.md for the last successful work, then read the diagnostic for the pending stage.

For a manual check or handoff, find the matching completed command in `review-history/events/` and take its `invocation` ID. Save a short note in `review-history/annotations/ID.md`. The next render includes it in NOTES.md. Keep confirmed owner decisions in the dated forms.

For stage details see the [algorithm cards](../pipeline/ALGORITHM.md). For choosing roots, extending earlier papers, ruling on review findings and mixing reviewer families see the [editor's guide](EDITOR.md).
