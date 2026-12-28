# Where drafting and automatic review can stop

The parsed verdict and listed findings govern the draft gate. A PASS with no findings stands. A FAIL keeps every listed finding and records prose outside the findings as an additional finding of unknown kind. An explicit adverse overall release-reader verdict holds release even when its numbered findings are editorial. Automatic citation acceptance requires `problem: missing-evidence` from the checker or adjudicator. Source contradictions, wrong bindings and unclassified findings remain open. If the bounded retry still yields no parseable verdict, the raw reply remains open as a finding of unknown kind. ISSUES.md records “reader reply unreadable; gate not passed”. Other work continues while release remains held. A missing release report requires a full read in the next round. Malformed adjudication leaves the affected findings open, and a usable retry lets the review proceed.

This table follows the public `run` and `auto` commands from invocation through the draft, release panel, repair, and release handoff. A group covers the checks at the named boundary and the errors it receives from its helpers. `review --preflight`, `approve-release`, and `export --purpose release` have separate admission checks.

| Class | Location | Trigger and outcome |
| --- | --- | --- |
| c | `portable_cli.main`, `execute` | Invalid CLI arguments, unknown stage or run ID, or incompatible flags. Correct the invocation. |
| b | `portable_cli.load_run`, `review_history.validate`, `PortablePipeline.load_reader_reports` | Target paths, plan, workflow, owner snapshot, saved reports, or their recorded hashes differ or are missing. Restore the named input or supply the original flags. |
| c | `owner_decisions`, `owner_interview`, `auto_release.completed_preferences`, `preference_amendment` | An owner form is missing, unconfirmed, conflicting, or malformed. Provide the owner’s decision. |
| b | `Pipeline.check_blind_path`, `check_write_path`, `stage`, `readonly_snapshot`, `fingerprint` | An output overlaps protected inputs, a path escapes the run, a model changed staged files, or a saved input no longer matches. Retain the preceding checked input. |
| e | `Pipeline.stage` | Read-only staged copy. Replace the directory entry atomically and record the recovery. |
| d | `Pipeline.run_lock`, `PortablePipeline.run_lock`, `review_history.invocation`, `Attempts` | Other process holds the run, or a filesystem or ledger operation cannot complete. Resume once storage or the lock is available. |
| d | `PortablePipeline.run_batches`, `build_and_plan`, `root_coverage`, `root_axioms`, `plan_interfaces` | Build, planner, extractor, mandatory declaration, root coverage, or frozen evidence cannot be produced. Fix the local build and resume. |
| b | `PortablePipeline.upgrade_build`, `upgrade_draft_jobs`, `Pipeline.assembly` | The operator asked to begin after an incomplete or changed prerequisite. Restore it or start earlier. |
| c | `Attempts.admit`, `preflight`, `split_batch`, `FamilyBudgetPaused`, `auto_release.repair_budget` | Dispatch disabled or an explicit total, family or time limit. Restore dispatch or use the owner’s revised limit. Uncapped repair has no budget question. |
| d | `Attempts.required_login`, `provider_text`, `Pipeline.dispatch`, `run_job` | Missing provider, unusable login, subscription limit, transport command failure or timeout. Resume once available. |
| e | `assembly_edits.apply_edits`, `Pipeline.assemble_draft` | Insertion whitespace, malformed edits, or ambiguous anchors. Normalize harmless whitespace; retry invalid packets once and retain the previous assembly if needed. |
| e | `Pipeline.save_review`, `run_job`, `review_revision.editorial` | Unusable model reply, including ambiguous JSON. Retry with the diagnostic; retain the prior draft or available reports and record what remains unchecked. |
| d | `Pipeline.run_job` | The first writer cannot produce any manuscript, or a required evidence-producing step has no usable output and no previous input. The run cannot construct a successor. |
| e | `check_rewrite`, `Pipeline.run_job` | Rewrite outputs fail preservation or are missing. Restore a few changed statements mechanically when sufficient. Otherwise retry once from the rejected output with the diagnostic. If that retry fails, retain the revised draft and warn. If the targeted restore fails or loses text, retain the accepted rewrite. |
| e | `check_hardest_steps` | Retry an invalid strategy record once. The gate blocks an outline that leaves a supported hard step as an assertion. An explained gap is accepted when strategy found no calculation. |
| e | `claimcheck.run`, `claimcheck.run_late` | Check rewrite claims and required passages and worked examples. Check additions and changes after each gatefix and citefinal. Send unresolved gatefix claims to the next gate. After one citefinal repair pass and its recheck, log any remaining claims in ISSUES.md. Reuse completed checks after a pause. |
| e | `check_initial_citations`, `check_final_citations`, `run_citefinal_recheck` | Citation row, count, or bibliography-format problem. Retry and keep the input when needed, preserve unchecked citations as unchecked, and record the limitation. |
| b | `post_gate.require_preserved`, `CitationChanges`, `run_citefinal_recheck` | Proof text disappeared or the recheck refers to another manuscript. Restore attributable losses or stop with the protected input saved. |
| a | `Pipeline.run_gate_loop`, `check_release_gate`, `auto_gate.obligations`, `auto_release.failures` | Open proof gap, unsupported mathematical claim, inconsistent proof verdict or unverified mathematical repair. Hold the manuscript for mathematical work. |
| e | `run_gate_loop`, `close_gate`, `run_credits`, `draft_layout_repair` | Layout, disclosure, wording or length finding. Use gate repair when applicable; after citation recheck, offer a bounded paragraph-break repair. Report remaining findings in ISSUES.md. |
| c | `run_gate_loop`, `auto_release.drive`, `review_revision.review` | Explicit fix or review version limit. Keep the last checked draft. |
| b | `auto_release.reuse_checked_citations`, `release_review.freeze`, `reader_packet`, `review_parking` | Missing, stale, changed or unbound manuscript, citation ledger, source copy, gate report, concordance, round or generation. Keep verified artifacts and restore the missing evidence. |
| e | `review_citations.verify_citations`, `CitationReview.verify` | Unreadable citation reply or missing verdict rows. Use the bounded retry, mark remaining rows Not checked, and continue. |
| e | `release_review.collect_round`, `collect_batch`, `review_revision.adjudicate` | Malformed reader, repair or adjudication content. Retry within the stage, keep usable reports and the prior manuscript, and record missing coverage. Incomplete independent review cannot be approved. |
| b | `review_settling.preflight`, `release_review.next_round`, `review_revision.checked_disposition` | A candidate deletes protected content, differs from its verified edits, or changes a frozen record. Keep the current version. |
| e | `review_layout.review_admission_errors`, `release_review.freeze`, `package_export.release_files` | A duplicate Sources and checking heading or unwaived formal language holds admission and release. Repair the named lines before review. |
| a | `review_revision.check_delta`, `auto_release.repair` | Mathematical findings still open. Repair contradictions, unsupported abstract claims and source attributions through the ordinary repair checks. |
| a, e | `auto_release.converge`, `review_settling.not_converging` | Repair or review reaches two passes without a new lowest open count, or a finding returns a third time. Keep release held and list the remaining findings as open in ISSUES.md. |
| e | `review_settling.preflight`, `review_layout`, `auto_release.repair_merged_candidate`, `layout_stage.finish_review` | Editorial growth, layout, disclosures or nonmathematical wording remain. Record the issue, keep the checked manuscript, and leave the strict release check pending. |
| c | `auto_release.drive`, `write_preference_form` | A confirmed publication choice, owner release approval, or a new owner answer is needed. Keep the checked manuscript and print the next command. |
| d | `layout_stage.compile_latex`, `Pipeline.run_papercheck`, `run_paperfix` | Required typesetting or publication input is unavailable, or the external compiler cannot run. Reading copy remains saved. |
| b | `Pipeline.check_paper_assembly`, `verify_layout`, `verify_candidate` | Typesetting or front matter changes protected mathematical content. Keep the reviewed Markdown. |

Class (a) means unresolved mathematics. Class (b) protects text and evidence. Class (c) reserves decisions and limits for the owner. Class (d) is a failure to obtain a necessary external resource or first artifact. Class (e) is a recoverable editorial or reply problem. A handoff with an incomplete independent check records that fact and cannot substitute for release approval.

Missing required exposition holds release after the gate rounds. Drafting continues and the run records open findings in ISSUES.md and SUMMARY.md. Marker corrections, marked-share warnings and style preferences are advisory.

## Regression coverage

| Recoverable boundary | Test |
| --- | --- |
| Read-only staging, insertion whitespace, malformed edit JSON, overlong opening paragraph | `test_operational_stop_examples_finish_with_an_issue` |
| Successful paragraph repair before credits | `test_credits_uses_the_editorial_repair_for_a_long_paragraph` |
| Unusable final citation table | `test_unusable_citefinal_table_retains_the_draft_and_unchecked_urls` |
| Unreadable citation reply with other batches available | `test_failed_citation_envelope_retries_and_keeps_other_batches` |
| Citation qualification returned to a verification follow-up | `test_run9_citation_quote_followup_stays_a_repair` |
| Duplicate checking heading and formal-language admission | `test_run9_checking_sections_hold_preflight_and_release` |
| Unreadable independent reader or adjudicator response | `test_unreadable_reader_report_is_saved_as_unavailable`, `test_failed_adjudication_saves_the_manuscript_and_diagnostic` |
| Review layout and wording checks | `test_automatic_preflight_records_layout_and_disclosures_without_dropping_text` |
