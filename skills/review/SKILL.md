---
name: review
description: Use when asked to review an existing Lean exposition for mathematical fidelity and readability, resume its release review, or resolve findings on a revision.
---

The example in [examples/triangular/](../../examples/triangular/README.md#6-run-the-review-and-answer-findings) shows how the owner reviews a draft and answers findings.

1. Read the run's SUMMARY.md and NOTES.md first when present. Use the saved run ID. Resolve the launcher and check the current version, disposition and calls spent.

   ```sh
   LX=$(command -v lean-exposition) || LX="${CLAUDE_PLUGIN_ROOT:?install lean-exposition on PATH}/bin/lean-exposition"
   "$LX" status "$run_id"
   ```

2. Obtain the owner's total call cap, including earlier attempts. Budget for citation verification, seven readers and the configured senior reader, adjudication, repairs and retries. Use the plan's frozen assignments.
3. From status, set `disposition` to the current result (pending until a disposition exists), `version` to its version and `max_rounds` to the printed version limit when present. Stop a completed held round at the cap and report that disposition and its findings. Keep the same plan. Start or resume pending review. When the exposition cites its source paper, pass `--source-pdf` on the first review. For external Markdown, changed text, credits or focus options, see [Adopt or revise a manuscript](../../docs/GUIDE.md#adopt-or-revise-a-manuscript).

   ```sh
   if [ "$disposition" = held ] && [ -n "${max_rounds:-}" ] && [ "$version" -ge "$max_rounds" ]; then
       printf 'Stopped at v%s with disposition held.\n' "$version"
       exit 0
   fi
   "$LX" review "$run_id" --call-cap "$call_cap"
   ```

4. Read SUMMARY.md before CONSOLIDATED.md, then read ADJUDICATION.md and DELTA.md where available. Match each post-review change in statements.json to a positive verdict. List missing or adverse verdicts. A release candidate needs the full panel on its frozen bytes, its citation evidence and all applicable delta and qualification checks. An edit opens a new candidate for review.
5. After each review, check the disposition and version again. Apply the cap stop in step 3 before considering a revision or retry. Stop on readiness or when only held non-mathematical findings remain. At a budget pause, report the same run ID. If the disposition says parked, keep the same manuscript SHA and report the listed evidence actions. With an approved budget, run `"$LX" review "$run_id" --retry-evidence --call-cap "$call_cap"` to repeat verification and full release review on those bytes. Report the resulting disposition before proposing another retry.
6. Take referred non-mathematical findings to the owner with their IDs and choices. Use AskUserQuestion in Claude Code or plain questions elsewhere, offer defaults, summarize and wait for confirmation. A ruling records the owner's own decision and reason. Use `owner-ruling-form` then `review --owner-ruling` as described in [Citations and edits](../../docs/GUIDE.md#citations-and-edits). For a new or changed paper decision, list open topics with `owner-questions RUN_ID`, reuse confirmed series answers, and record a dated amendment with `owner-answer RUN_ID`. Freeze it with the review submission. For every blocking mathematical judgment, name the failed check and its output or cite the specific accepted adjudication ID. Quote the frozen manuscript passage and the contradicted Lean declaration and identify the discrepancy. Record unsupported reader opinions as open questions. Report incomplete evidence as a failed evidence check.
7. Check `"$LX" status "$run_id"` again. Report the manuscript path, SHA-256, disposition, blockers, qualifications and calls left. A ready candidate goes to the owner for the release decision.

For a manual check or owner handoff the CLI could not observe, record it under the invocation's private annotation. See [Troubleshooting](../../docs/GUIDE.md#troubleshooting).

Only the owner runs `approve-release` in their own terminal.
