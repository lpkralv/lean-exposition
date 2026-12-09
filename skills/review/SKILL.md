---
name: review
description: Use when asked to review an existing Lean exposition for mathematical fidelity and readability, resume its release review, or resolve findings on a revision.
---

1. Read the run's SUMMARY.md and NOTES.md first when present. Use the saved run ID. Resolve the launcher and check the current version, disposition and calls spent.

   ```sh
   LX=$(command -v lean-exposition) || LX="${CLAUDE_PLUGIN_ROOT:?install lean-exposition on PATH}/bin/lean-exposition"
   "$LX" status "$run_id"
   ```

2. Obtain the owner's total call cap, including earlier attempts. Budget for citation verification, seven readers and the configured senior reader, adjudication, repairs and retries. Use the plan's frozen assignments. For a new plan, use the session profile by default or mixed when both backends are available and the user requests cross-family review.
3. Start or resume review. When the exposition cites its source paper, pass `--source-pdf` on the first review. For external Markdown, changed text, credits or focus options, see [Adopt or revise a manuscript](../../docs/GUIDE.md#adopt-or-revise-a-manuscript).

   ```sh
   "$LX" review "$run_id" --call-cap "$call_cap"
   ```

4. Read SUMMARY.md before CONSOLIDATED.md, then read ADJUDICATION.md and DELTA.md where available. Match each post-review change in statements.json to a positive verdict. List missing or adverse verdicts. A release candidate needs the full panel on its frozen bytes, its citation evidence and all applicable delta and qualification checks. An edit opens a new candidate for review.
5. Stop at the plan's round limit (three manuscript versions by default), on readiness, or when only held non-mathematical findings remain. At a budget pause, report the same run ID. If the disposition says parked, keep the same manuscript SHA and report the listed evidence actions. With an approved budget, run `"$LX" review "$run_id" --retry-evidence --call-cap "$call_cap"` to repeat verification and full release review on those bytes. Report the resulting disposition before proposing another retry.
6. Take referred non-mathematical findings to the owner with their IDs and choices. Use AskUserQuestion in Claude Code or plain questions elsewhere, offer defaults, summarize and wait for confirmation. A ruling records the owner's own decision and reason. Use `owner-ruling-form` then `review --owner-ruling` as described in [Citations and edits](../../docs/GUIDE.md#citations-and-edits). For a new or changed paper decision, list open topics with `owner-questions RUN_ID`, reuse confirmed series answers, and record a dated amendment with `owner-answer RUN_ID`. Freeze it with the review submission. Mathematical errors remain blockers at the limit.
7. Check `"$LX" status "$run_id"` again. Report the manuscript path, SHA-256, disposition, blockers, qualifications and calls left. A ready candidate goes to the owner for the release decision.

For a manual check or owner handoff the CLI could not observe, record it under the invocation's private annotation. See [Troubleshooting](../../docs/GUIDE.md#troubleshooting).

Only the owner runs `approve-release` in their own terminal.
