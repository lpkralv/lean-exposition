# Reader check

Use this for optional reads outside the formal panel, even when the instruction is “keep iterating until it matches.” The formal driver has its own convergence checks. Keep its ISSUES.md, mandatory evidence, technical holds and owner rulings intact.

## Before spending a call

Read existing reports and the handoff. Keep one private directory per comparison beside the archived reader reports, outside the blind packets. Record its path in the handoff. Keep it across edits, renamed drafts, model changes and new sessions. Never create a fresh history to escape a stop.

Set `check` to the absolute path of [reader_check.py](reader_check.py) beside this file, and `issues` to that directory. The helper uses local files and makes no model calls. Keep comparison.json and ISSUES.md together. On resume run `python3 "$check" "$issues" status` first. If history is missing on a resumed task, recover it from the reports before considering any calls. A pending reservation calls for collecting the existing reports. An interrupted or inconclusive panel can be closed with `finish --stop`.

Define what the intended reader should be able to do and what evidence would settle each question. Use a source passage, a worked example or a specific inference. A reference draft illustrates a quality goal. Its ranking cannot establish a defect. If the existing evidence answers the question, use it. If there is no test, or earlier reports already show a stall, record the problem without ordering a read.

```sh
python3 "$check" "$issues" park "$paper" --reference "$reference" \
  --evidence "$reports_and_attempts" --reason "$unresolved_choice_and_what_would_settle_it"
```

## A testable gap

When an independent comparison is warranted, reserve the planned panel **once** before dispatch. Only a successful `begin` for this invocation permits it. Respect the owner's budget and any pauses. Omit `--reference` throughout for a single paper. Keep both papers frozen during the read.

```sh
python3 "$check" "$issues" begin "$paper" --reference "$reference" \
  --test "Can a reader derive the joint bound from the two cuts in the outline?" \
  --test "Does the cover proof explain why every retraction uses the same summands?" || exit 1
```

Use questions specific to the paper. Save the returned digest, the reader assignments and the reports. Give blind readers neutral labels. Collect the panel together. For each original question cite the passage and the evidence for closure or the precise remaining difficulty. Record attempted changes, conflicting advice and new preferences in the evidence. Send concrete errors, missing assumptions and source discrepancies to formal review immediately.

```sh
python3 "$check" "$issues" finish "$digest" --evidence "$findings_and_report_paths" --close 1
```

Use the digest of the bytes actually read. Repeat `--close` for each supported closure, omit it if none. Add `--stop "$reason"` immediately for contradictory advice with no deciding evidence, a returning issue, an untestable preference or an exhausted budget. State what would settle the issue. Do not count a new suggestion, a renamed issue or a vote as progress.

Only `repair` permits a follow-up. Batch the concrete fixes. Check them locally first. If that suffices, use `park` to record the local result and any remaining uncertainty. If independent confirmation is necessary, send only the changed passages and dependencies for the remaining questions. Reserve that check with the same directory and reference, replacing the tests with the actual change.

```sh
python3 "$check" "$issues" begin "$paper" --reference "$reference" --change "$passages_and_fix" || exit 1
```

Record the result with `finish`. A follow-up that closes no original question parks the comparison. A partial success reduces a fixed list. New preferences never enlarge it. Show the open issues and the best supported draft to the owner. Continue independent technical work. Leave a parked goal closed to further calls until the owner supplies a new criterion or deciding evidence. Link any genuinely new assessment to the prior record.

Completion covers only the listed questions on the recorded passages. Report a split ranking as split. Never infer whole-paper parity on new bytes from old verdicts or use a reader check as release approval.
