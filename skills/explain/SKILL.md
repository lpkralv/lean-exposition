---
name: explain
description: Use when asked to explain or write up the proof of a Lean 4 theorem from a local Lake project, to compare which lemma to explain, to estimate a run's cost first, or to resume a saved exposition run.
---

The example in [examples/triangular/](../../examples/triangular/README.md) walks through estimating and drafting `Example.tri_twice`.

On resume, read the run's SUMMARY.md and NOTES.md first if present. Use the saved run ID and proceed to step 3. Resolve the launcher once per shell.

```sh
LX=$(command -v lean-exposition) || LX="${CLAUDE_PLUGIN_ROOT:?install lean-exposition on PATH}/bin/lean-exposition"
```

1. In the project's Lake root, identify the qualified theorem name. If a file contains several candidates, show their statements and let the user choose. For a comparison, make a separate plan for each candidate. For a merged paper, repeat `--root` in one plan. Consult [the editor's guide](../../docs/EDITOR.md) for overlap with prior papers.
2. Set `root` to the primary qualified name. Before planning, settle the decisions that affect this paper.

   - Start with the intended reader. Discuss credit wording, a public version label, source editions or companion papers when applicable. For an estimate alone, defer publication questions.
   - Use AskUserQuestion in Claude Code or plain questions in other agents. Offer concrete defaults such as the requested seminar audience or leaving a companion unlinked. Ask series-wide questions once. Reuse the series form and check relevant open topics with `"$LX" owner-questions --root "$root" --form "$form" --question "$topic"`.
   - Show a short summary of the scope, permitted wording, uses and anything deferred. Wait for confirmation, then use `owner-answer` for each answer. Set `form` to the resulting file, or leave it unset for an estimate with no answers. See the [guide](../../docs/GUIDE.md#plan-and-estimate) for the commands and evidence options.

   Run `"$LX" backends`. Use the session profile by default. Export LEAN_EXPOSITION_BACKEND, LEAN_EXPOSITION_MODEL and LEAN_EXPOSITION_EFFORT when known, leaving unreported values to backend defaults. Use `--profile mixed` when both backends are available and the user wants cross-family review. Honor a requested models file.

   ```sh
   set -- plan --project . --root "$root"
   if [ -n "${form:-}" ]; then set -- "$@" --owner-decisions "$form"; fi
   if [ -n "${models:-}" ]; then set -- "$@" --models "$models"
   elif [ -n "${profile:-}" ]; then set -- "$@" --profile "$profile"; fi
   "$LX" "$@"
   ```

3. On resume, refresh the estimate after reading the handoffs.

   ```sh
   "$LX" estimate "$run_id"
   ```

   Show the reader, theorem statement and location, proof closure and overlap, routing, call estimate, caps and unknowns. Say which providers receive proof material and which stages search the web. Give the run ID, directory and next command. Stop here for an estimate or comparison.
4. Obtain the owner's approval of a total call cap and set `call_cap` to that number. The CLI enforces the cap. Run the approved plan.

   ```sh
   "$LX" run "$run_id" --call-cap "$call_cap"
   ```

   Return the credited Markdown path and SHA-256, Lean facts, citation ledger, gate outcome and warnings. For a pause, return the diagnostic and run ID.

For a manual check or owner handoff the CLI could not observe, record it under the invocation's private annotation. See [Troubleshooting](../../docs/GUIDE.md#troubleshooting).

## Gotchas

- Resume a malformed reply with the same run ID so the CLI can recover completed work.
- Supply the pinned source paper with `--source-pdf` at review for page and theorem locators.
- The draft estimate ends at credits. Release review has a separate quote. For the evidence behind a stage, read its [algorithm card](../../src/engine/ALGORITHM.md).

Only the owner runs `approve-release` in their own terminal.
