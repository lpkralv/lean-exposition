## Contract card
Guarantees: word-loss cap and, from round 2, 15% sentence-change cap; the provenance lint must pass; warns about unlogged edits, out-of-scope sentences, unexplained Lean identifiers, labelled optional share above 15%, and candidate removed ideas
Aims: apply warranted fixes with MATH-FIX first; put root proof first and caller and supplier walkthroughs in Context; preserve supported motivations, attributions, and distinctions between what works and what fails; resolve notation and citation issues; preserve the proof outline and checked examples; use the dagger convention and confine Lean names and locations to concordance.md; from round 2 patch only cited sentences and necessary dependencies
Judged by: gate (next review), citefinal (external citations), grade

Upstream aims to preserve:
- writer: state the theorem and pivotal results exactly; give a complete proof in mathematical prose with a short introduction and an outline keyed to its results, a worked example, shared notation, and verified route and strategy connections; place Lean names and locations in the separate concordance.md file and mark additions with †; include and script-check every required reason and recheck the assembled trace
- why: explain normalizations, thresholds, cutoffs, failed shortcuts, detours, and exceptional cases; cite slice lines and tag basis, importance, and audience
- strategy: give five to twelve decisions spanning the proof; compute where each obvious alternative fails or succeeds; cite Lean declarations and compare earlier approaches
