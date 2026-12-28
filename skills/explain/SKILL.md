---
name: explain
description: Use when asked to explain or write up the proof of a Lean 4 theorem from a local Lake project, to survey a project or compare theorems before choosing one to explain, to estimate a run's cost first, or to resume a saved exposition run.
---

For comparisons of drafts, extra readers or follow-up edits from reader feedback, follow the [review skill's reader check](../review/READER-CHECK.md) before dispatch and on resume. Keep a stalled comparison in its own ISSUES.md. Do not restart drafting or release review for a change of preference.

Use `auto` by default for a release-ready paper. Show the estimate and use the automatic driver in step 4. On a saved run, read STOP.md and resume with the same ID. Ask about default preferences only at the release decision. Cost questions arise only when the owner set a cap; relay them with the expected calls and benefit. When the tool reports MATH-ERROR, report the release hold. Uncapped repair and release review stop after two passes without a new lowest open count or when the same finding returns a third time after repair. At a convergence stop, show the owner ISSUES.md and wait for a decision to qualify, repair or stop, and carry it out with the [review skill](../review/SKILL.md). [Automatic release review](../../docs/GUIDE.md#automatic-release-review)

The example in [examples/triangular/](../../examples/triangular/README.md) walks through estimating and drafting `Example.tri_twice`.

On resume, read the run's SUMMARY.md and NOTES.md first if present. Use the saved run ID and proceed to step 3. Resolve the launcher once per shell. Set `state_dir` to the run's state directory when it differs from the default.

```sh
LX=$(command -v lean-exposition) || LX="${CLAUDE_PLUGIN_ROOT:?install lean-exposition on PATH}/scripts/lean-exposition"
lx() {
  if [ -n "${state_dir:-}" ]; then
    "$LX" --state-dir "$state_dir" "$@"
  else
    "$LX" "$@"
  fi
}
```

1. In the project's Lake root, identify the qualified theorem name. If a file contains several candidates, show their statements and let the user choose. For a comparison, or when the user has not chosen a theorem, first run `lx survey --project . --out-dir "$out"` (add `--target NAME` per candidate; `$out` is a fresh directory outside the project). Omit `--headline` to get guessed headlines, and add it (repeatable) only for names the user gave. It needs compiled libraries and makes no model calls. If some libraries are unbuilt, pass `--library PREFIX` once for each built library you want to survey. If survey reports missing `.olean` or `.ilean` files, ask the owner before running `lake build`. Show the ranking in `survey.md`, then plan only the chosen candidates. [Survey](../../docs/GUIDE.md#survey-a-compiled-project) Make one plan per chosen candidate. Consult [the editor's guide](../../docs/EDITOR.md) for overlap with prior papers.
2. Set `root` to the primary qualified name. Before planning, settle the decisions that determine what proof and evidence to use.

   - Start with the intended reader. Confirm which source editions or companion papers to use when they affect drafting. Defer publication choices such as proposed credit wording and a public version label to the release decision.
   - Use AskUserQuestion in Claude Code or plain questions in other agents. Offer concrete defaults such as the requested seminar audience or leaving a companion unlinked. Ask series-wide questions once. Reuse the series form and check relevant open topics with `lx owner-questions --root "$root" --form "$form" --question "$topic"`.
   - Show a short summary of the scope, permitted wording, uses and anything deferred. Wait for confirmation, then use `owner-answer` for each answer. Set `form` to the resulting file, or leave it unset for an estimate with no answers. See [step 4 of the example](../../examples/triangular/README.md#4-answer-the-owner-questions) for the commands and the [guide](../../docs/GUIDE.md#plan-and-estimate) for evidence options.

   Run `lx backends`. For unattended plans, set `backend=codex` so Codex writes the draft and revisions. Use the session profile by default or set `profile=mixed` for cross-family review with both backends. For a staged plan, use the session profile and leave `backend` unset to use its default. Honor a requested models file. Automatic citation limitations require the checker or adjudicator to mark `problem: missing-evidence`. Keep source contradictions and unclassified findings open. Use `plan --no-accept-limitations` if the owner wants the eligible gaps repaired too. [Acceptance rules](../../docs/GUIDE.md#accepted-limitations-and-convergence)

   ```sh
   set -- plan --project . --root "$root"
   if [ -n "${form:-}" ]; then set -- "$@" --owner-decisions "$form"; fi
   if [ -n "${models:-}" ]; then
     set -- "$@" --models "$models"
   else
     if [ -n "${profile:-}" ]; then set -- "$@" --profile "$profile"; fi
     if [ -n "${backend:-}" ]; then set -- "$@" --backend "$backend"; fi
   fi
   if [ -n "${no_accept:-}" ]; then set -- "$@" --no-accept-limitations; fi
   if [ -n "${front_matter:-}" ]; then set -- "$@" --front-matter "$front_matter"; fi
   lx "$@"
   ```

When the owner supplies reader reports for a saved draft, use the [reader-report drafting workflow](../../docs/GUIDE.md#send-a-reader-report-to-the-drafter). For steps 3 and 4, run `lx estimate "$run_id" --from revise --reader-report FILE`, then `lx run "$run_id" --from revise --reader-report FILE`, then `lx auto "$run_id"` for release review of the new draft, which restarts at round 1.

3. On resume, refresh the estimate after reading the handoffs.

   ```sh
   lx estimate "$run_id"
   ```

   Show the reader, theorem statement and location, proof closure and overlap, routing, call estimate, caps and unknowns. Say which providers receive proof material and which stages search the web. Give the run ID, directory and next command. Stop here for an estimate or comparison.
4. Start or resume the plan after showing the estimate. New runs are uncapped. Set `call_cap` only for an owner-specified total. Use `--no-call-cap` when clearing a saved cap. Set `draft_only=1` when the owner requests a staged draft.

   ```sh
   set --
   if [ -n "${call_cap:-}" ]; then set -- --call-cap "$call_cap"; fi
   if [ "${draft_only:-0}" = 1 ]; then
     lx run "$run_id" "$@"
   else
     lx auto "$run_id" "$@"
   fi
   ```

   New plans run `revise → rewrite → claimcheck → citecheck → audit2 → gate`. Use the strongest configured writer for the rewrite. Check `rewrite-log.md` for the rewrite or its fallback and `claimcheck.json` for findings sent to the gate. Resume older plans with their saved stages. [Whole-paper rewrite](../../docs/GUIDE.md#whole-paper-rewrite)

   For new papers, check the early explanation of citations, any daggers and informal examples against the run’s saved convention. Check that Sources and checking refers back to it. End each proof with ∎. [Manuscript conventions](../../docs/GUIDE.md#layout-before-release)

   Return the reviewed or drafted Markdown path and SHA-256, Lean facts, citation ledger, gate outcome and warnings. For a pause, return the diagnostic and run ID.

For a manual check or owner handoff the CLI could not observe, record it under the invocation's private annotation. See [Troubleshooting](../../docs/GUIDE.md#troubleshooting).

## Gotchas

- Resume a malformed reply with the same run ID so the CLI can recover completed work.
- Supply the pinned source paper with `--source-pdf` at review for page and theorem locators.
- Use `lx estimate "$run_id" --source-editions N` for the separate policy-7 breakdown through release layout. If the owner supplied a fixed front-matter TOML, pass it to `plan --front-matter FILE`. For the evidence behind a stage, read its [algorithm card](../../src/engine/ALGORITHM.md).

Only the owner runs `approve-release` in their own terminal.
