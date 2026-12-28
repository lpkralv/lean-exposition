---
name: review
description: Use when asked to review an existing Lean exposition for mathematical fidelity and readability, resume its release review, resolve findings on a revision, compare exposition drafts, or settle conflicting reader advice.
---

## Optional reader comparisons

Before any independent reader call, blind comparison or follow-up outside the formal panel, including on resume, use the [reader check](READER-CHECK.md). Read the paper's saved reader issues first. A stronger ranking or unanimous agreement is not a test for making another edit. Fix a demonstrable gap and check the changed passage. If advice reverses, no original gap closes after repair, or only preference remains, record the evidence in the comparison's ISSUES.md and stop that subgoal. Preserve unresolved technical findings in the formal review. Report the two outcomes separately.

## Formal review

Take `run_path` from the saved plan's run directory. Read SUMMARY.md and NOTES.md there when present. Start a fresh shell for each invocation and run this setup first.

```sh
run_id=$(basename "${run_path:?select the saved run directory}")
export LEAN_EXPOSITION_STATE="$(dirname "$run_path")"
LX=$(command -v lean-exposition) || LX="${CLAUDE_PLUGIN_ROOT:?install lean-exposition on PATH}/scripts/lean-exposition"
```

For a release-ready paper, use the automatic driver after planning. Show the estimate (`"$LX" estimate "$run_id"`) and run `"$LX" auto "$run_id"`. New runs are uncapped. Add `--call-cap N` for an owner-specified total, or `--no-call-cap` to clear a saved cap. On a saved run, read STOP.md and resume with the same ID. Ask about default preferences only at the release decision. Cost questions arise only when the owner set a cap; relay them with the expected calls and benefit. Send mathematical findings to automatic repair and verification. When the tool reports MATH-ERROR, report the release hold. When STOP.md says review is not converging, show the owner ISSUES.md and wait for the owner to choose qualification, repair or stop. Use the manual steps below for an explicitly staged workflow. [Automatic release review](../../docs/GUIDE.md#automatic-release-review)

The example in [examples/triangular/](../../examples/triangular/README.md#6-run-the-review-and-answer-findings) shows how the owner reviews a draft and answers findings. For owner-supplied reports, use the [explain skill](../explain/SKILL.md) after checking which comments require a revision.

If a sealed bibliography source pack contains pending records, pass the original pack manuscript to `review RUN_ID --pin-sources MANUSCRIPT --repin-pending --source-leads leads.json`. Map the pending keys from `sources/*/source.json` to lists of public URLs or absolute local paths. This uses no model calls. An accepted copy must match the work’s header and provide readable text. The successor records why any remaining source is unfetched, and the citation note keeps the attribution without its numbered locator. Resume automatic repair from the saved run ID. Earlier verdicts retain their frozen source policy. [Repairing a sealed citation source pack](../../docs/GUIDE.md#repairing-a-sealed-citation-source-pack)

1. After the setup above, show the estimate. If the owner gives a total call limit including prior starts, set `call_cap` to it. Read the frozen assignments for the readers and checks still pending.

   ```sh
   "$LX" estimate "$run_id" || exit 1
   review_status=$("$LX" status "$run_id") || exit 1
   printf '%s\n' "$review_status"
   version=$(printf '%s\n' "$review_status" | sed -n 's/^Release review v\([0-9]*\):.*/\1/p' | sort -n | tail -1)
   max_rounds=$(printf '%s\n' "$review_status" | sed -n 's/^Version limit: //p')
   disposition=pending
   case "$review_status" in *"Review held: "*) disposition=held ;; *"Review ready for owner: "*) disposition=ready ;; esac
   case "$review_status" in *"Release layout pending for this manuscript"*) disposition=layout ;; esac
   review_policy=legacy
   case "$review_status" in *"Settling review policy: 7"*) review_policy=7 ;; esac
   convergence=running
   case "$review_status" in *"Convergence stopped."*) convergence=stopped ;; esac
   ```

2. Choose one action for this invocation. In the fresh shell leave `revision`, `manuscript`, `source_pdf`, `amendment`, `quote`, `layout_file` and `credits_heading` unset until selected. Set `credits_heading` to name the manuscript's level-2 credits heading. A version held only for release layout resumes with `action=review`; set `layout_file` to submit supplied LaTeX. For ordinary resume use `action=review`. For first adoption set `manuscript` to the external Markdown. Set `source_pdf` on first submission or revision when pinning a [source paper](../../docs/GUIDE.md#source-paper). For repairs set `revision` to the edited file. After a convergence stop use `action=repair` only when the owner chose repair and supplied that revision; to qualify instead, use `action=ruling` with `decision=accept-as-qualification` and an exact `quote`. Use `upgrade` after a completed historical version on owner request, then refresh status. Signed release of an ineligible historical round requires adoption under a current plan. Use `final-read` for the owner's optional full read of a ready version.

   For a policy-7 revision, including the first revision after upgrade, show the owner the open finding and its surviving candidate passage. Use `action=candidate-ruling`, set `revision`, `line`, `form` and the owner answers below. For a replacement, show the previous signed decision for that ID and set `supersedes` to its form SHA-256 after confirmation. On the repair invocation set `candidate_form` to the signed form. For a repair elsewhere set `repair_locators` to a JSON list with the finding ID, candidate line and changed quote. The delta reader checks the whole finding.

   For a held referral, show the original finding ID, passage and choices to the owner. On settling runs other eligible editorial blockers also permit rulings. After the owner confirms the decision and reason, set `action=ruling`, `finding` to the selected ID from status, `owner`, `decision` and `reason` to the confirmed answers (`reject`, `require-fix` or `accept-as-qualification` for the decision) and `form` to a fresh private path outside state. Qualification requires the exact manuscript `quote` and independent confirmation. See [owner rulings](../../docs/EDITOR.md#owner-rulings). For parked evidence choose `retry-evidence` only with owner approval for the listed actions on the frozen SHA.

   Keep Lean names and mentions of Lean out of the prose, including the abstract and Sources and checking (write "a proof assistant" there), and source locations out of the manuscript. To correct the concordance, put `concordance.md` beside the revision file. A `layout/` hold for formal language or too few worked examples is repaired, or waived by an owner `reject` ruling.

   If the only fix needed is "Add the generated limitations", first check for a `## Citation note` section; if the manuscript has none, add one at the end (`auto` does this itself). Then copy the `### Limitations` block from the round's CITATION-NOTE.md exactly under `## Citation note` and submit that as the revision. That section is separate, tool-generated and intentionally placed after "Sources and checking". Do not repair or remove accepted items unless the owner asks.

   Preserve the fixed front matter from the target settings verbatim. Refer
   attribution changes to the owner. Review runs and checks the release
   layout before reporting a version ready. For a supplied LaTeX candidate,
   use `review RUN_ID --layout FILE`.

   Preserve the proof outline, section openings, failed-approach comparisons and role of the result during repairs. Correct false claims where they occur. [Writing brief](../../prompts/tasks/writing-brief.md)

   Place new hypotheses in statements, glosses at first use in one clause, and long formulas in displays. Put proof-checking disclosures under a single closing Sources and checking heading. Apply the run’s saved conventions. For new papers, follow the guide’s citation and dagger convention. Keep the early explanation and its reference from Sources and checking. Preserve the terminal ∎ on each proof. Reserve a line-anchored addition for one clause and edit the abstract only to change its result statement. If preflight rejects a fresh draft, repair the grouped findings in drafting or in a copy of the adopted manuscript, then rerun preflight as a first submission. Use `--revision` once a review round exists. [Layout limits and rulings](../../docs/GUIDE.md#layout-before-release)

3. Run the selected branch in the same shell as status. Before submitting an edited manuscript, inspect the preflight output locally with `"$LX" review "$run_id" --preflight --revision "$revision"` (add `--resume-after-repair` for acknowledged repair). On first adoption use `--preflight --manuscript "$manuscript"`. Check the candidate digest and locate each changed statement in its Lean declaration or cited source. Keep the inspected bytes for submission.

   ```sh
   action=${action:-review}
   review_run() {
       if [ -n "${call_cap:-}" ]; then set -- --call-cap "$call_cap" "$@"; fi
       "$LX" review "$run_id" "$@"
   }
   set --
   if [ -n "${quote:-}" ]; then set -- --quote "$quote"; fi
   case "$action" in
       candidate-ruling)
           set -- "$@" --candidate "$revision" --line "$line"
           if [ -n "${supersedes:-}" ]; then set -- "$@" --supersedes "$supersedes"; fi
           exec "$LX" owner-ruling-form "$run_id" --id "$finding" --owner "$owner" --decision "$decision" --reason "$reason" --form "$form" "$@" ;;
       ruling)
           "$LX" owner-ruling-form "$run_id" --id "$finding" --owner "$owner" --decision "$decision" --reason "$reason" --form "$form" "$@" || exit 1
           review_run --owner-ruling "$form"; exit $? ;;
       retry-evidence) review_run --retry-evidence; exit $? ;;
   esac
   if [ "$disposition" = layout ] && [ "$action" = review ] && [ -z "${revision:-}" ]; then
       set --
       if [ -n "${layout_file:-}" ]; then set -- --layout "$layout_file"; fi
       review_run "$@"; exit $?
   fi
   if [ "$disposition" != pending ] && [ -n "$max_rounds" ] && [ "$version" -ge "$max_rounds" ]; then
       printf 'Stopped at v%s with disposition %s.\n' "$version" "$disposition"
       exit 0
   fi
   case "$action" in
       upgrade) exec "$LX" review "$run_id" --upgrade-policy 7 ;;
       final-read) review_run --final-read; exit $? ;;
       review|repair) ;;
       *) exit 1 ;;
   esac
   set --
   if [ -n "${revision:-}" ]; then set -- "$@" --revision "$revision"; fi
   if [ -n "${manuscript:-}" ]; then set -- "$@" --manuscript "$manuscript"; fi
   if [ -n "${candidate_form:-}" ]; then set -- "$@" --candidate-ruling "$candidate_form"; fi
   if [ -n "${repair_locators:-}" ]; then set -- "$@" --repair-locators "$repair_locators"; fi
   if [ -n "${credits_heading:-}" ]; then set -- "$@" --credits-heading "$credits_heading"; fi
   if [ "$convergence" = stopped ]; then
       if [ "$action" != repair ] || [ -z "${revision:-}" ]; then
           printf 'Review stopped. Show the open issues to the owner for qualification, repair or stop.\n'
           exit 0
       fi
       set -- "$@" --resume-after-repair
   fi
   if [ "$review_policy" = 7 ] && { [ -n "${revision:-}" ] || [ "$disposition" = pending ]; }; then
       "$LX" review "$run_id" --preflight "$@" || exit 1
   fi
   if [ -n "${source_pdf:-}" ]; then set -- "$@" --source-pdf "$source_pdf"; fi
   if [ -n "${amendment:-}" ]; then set -- "$@" --amend-owner-decisions "$amendment"; fi
   review_run "$@"
   ```

4. Under settling policy 7 the first panel reads the full paper. Later panels usually receive changed passages, dependent uses and open issues. An unreadable reader receives the full manuscript next round. Use `--final-read` once on a ready candidate if the owner requests a final independent read. Record new observations on unchanged text as suggestions unless they identify a false statement, missing hypothesis or wrong dependency. Reuse a ruling only for the same claim and passage digest. A candidate ruling on a mathematical finding covers only its named ID. The same-version ruling command permits only `require-fix` for mathematics. Use CITATION-NOTE.md for citation limitations. Automatic acceptance requires `problem: missing-evidence`. Wrong bindings, false or misattributed claims, and unclassified citation findings stay open. Report concordance location failures as tool issues. [Acceptance rules](../../docs/GUIDE.md#accepted-limitations-and-convergence)

   Read SUMMARY.md before CONSOLIDATED.md, then read ADJUDICATION.md and DELTA.md where available. Match each post-review change in statements.json to a positive verdict. List missing or adverse verdicts. A release candidate needs the assigned panel reports for its frozen scope, citation evidence and applicable delta and qualification checks. An edit opens a new candidate for review.
5. After each review, reread STOP.md and check the disposition and version again. At a call-cap pause, report the same run ID. Same-version owner rulings and approved parked retries remain available at the version limit, if the plan set one. A retry preserves the frozen panel scope. Automatic repair can use a proposed preference default. Ask the owner to confirm or change it at the release decision.
6. For a new or changed paper decision, run `"$LX" owner-questions "$run_id"`. Confirm the topic, wording and owner name. Choose a fresh private amendment path outside state, then run `"$LX" owner-answer "$run_id" --form "$amendment" --owner "$owner" --question "$topic" --wording "$wording" --use review --use revision`. Set `revision` and `amendment` together for the submission above. For every blocking mathematical judgment, name the failed check and its output or cite the specific accepted adjudication ID. Quote the frozen manuscript passage and the contradicted Lean declaration and identify the discrepancy. Record unsupported reader opinions as open questions. Report incomplete evidence as a failed evidence check.
7. Check `"$LX" status "$run_id"` again. Report the manuscript path, SHA-256, disposition, blockers, qualifications, accepted limitations (ISSUES.md) and calls used. Include calls left when the run has a cap. After "Convergence stopped", report the reason and open items and wait for the owner to choose qualification, repair or stop. A ready candidate goes to the owner for the release decision.

For a manual check or owner handoff the CLI could not observe, record it under the invocation's private annotation. See [Troubleshooting](../../docs/GUIDE.md#troubleshooting).

Only the owner runs `approve-release` in their own terminal.
