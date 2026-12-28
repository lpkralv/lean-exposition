# The Lean exposition algorithm

Worker template names in the function cards are relative to the plugin’s `prompts/` directory.

## Stage cards

- [Build and plan](#build-and-plan) · [Status](#status) · [Why](#why) · [Related work](#related-work)
- [Strategy](#strategy) · [Writer](#writer) · [Digest](#digest) · [Per-idea literature](#per-idea-literature)
- [Thesis and revised digest](#thesis-and-revised-digest) · [Scope](#scope) · [Supply](#supply) · [Classical skeleton](#classical-skeleton)
- [Citation chase](#citation-chase) · [Local logic audit](#local-logic-audit) · [Independent review](#independent-review) · [Revision](#revision)
- [Initial citation check](#initial-citation-check) · [Second logic audit](#second-logic-audit) · [Release gate](#release-gate) · [Release fix](#release-fix)
- [Final citation check](#final-citation-check) · [Final citation mathematical recheck](#final-citation-mathematical-recheck) · [Credits](#credits) · [Full grading](#full-grading)
- [Selected-key grading](#selected-key-grading) · [Paper](#paper-1) · [Paper comparison](#paper-comparison) · [Paper repair](#paper-repair)

## 1. Notation

Most of the pipeline is ordinary code. Some steps are *intelligent functions*. The body of an intelligent function is a prompt. The same prompt and inputs can give different results. The runner checks the guarantees in `ensures` after each call. The requests in `aims` describe the mathematical or editorial work that later intelligent functions judge.

- `intelligent def` names the step and gives its input and return types. The docstring says what it returns.
- `level` gives the default reasoning level.
- `tools` lists the worker's read, write, and web permissions.
- `reads` lists the inputs the runner sets out for the worker.
- `writes` lists the outputs the step must produce.
- `requires` gives the conditions the runner checks before the call.
- `ensures` gives the conditions the runner checks after the call.
- `ensures: common` means the worker must finish successfully and produce every required output.
- `aims` says what the prompt asks the worker to do.
- `judged_by` names the later steps that assess those aims.
- `on_fail` says whether the runner stops, retries, or warns.
- `body` identifies the prompt.

Each call runs one worker. `panel(f, members)(args)` runs one independent call per member in parallel. Ordinary code combines their reports when the algorithm needs a decision. A loop with `N` rounds has a fixed upper bound. A plain `def` denotes deterministic code, apart from time limits (the route search can time out).

## 2. Types

- `Target` specifies the Lean result to explain and the settings for the run.
- `Archive` is the read-only Lean source tree.
- `Units` are the root statement, its premises, the main chain of intermediate results, and the proof slices that explain how those results are used.
- `Route` is a candidate chain of uses from the root to the main theorem, with evidence for the links and possible sources of its hypotheses.
- `Notes` is a record. Understanding sets `statuses: StatusClassifications`, `reasons: ProofReasons`, `context: LiteratureContext`, and `decisions: StrategyDecisions`. Drafting and assembly fills the initially empty `ideas: IdeaDigest`, `precedents: PrecedentFindings`, `consumers: ConsumerTrace`, and `suppliers: SupplierTrace` while retaining the earlier fields.
- `Drafts` are the pieces of the exposition, with a concordance to Lean and a trace from reasons to prose.
- `Assembly` is the whole exposition at one point in the run.
- `Report` is a reader's findings, supporting evidence, and any recommendation.
- `GateRecheckContext` holds prior gate findings, the fix log, and the draft diff for a recheck.
- `Verdict` is the runner's decision from the referees' reports.
- `CitationLedger` records what the sources support and what needs to change.
- `AnswerKey` holds the reference insights and sources for grading.
- `RunFacts` record the evidence behind the build, citation, and disclosure claims.
- `Paper` is the compiled manuscript and its posting materials.

## 3. Top-level algorithm

The pseudocode shows a full run, and the [runner appendix](#appendix-runner-details) covers selective runs, resume, dry runs, and when the runner computes the route.

The pipeline turns a Lean proof into an exposition that explains why the argument works. It reads the proof for the reasons behind its choices and uses the literature to put those choices in context as it develops the draft. A local audit checks the logic, independent referees look for errors and missing ideas, and a stricter release gate checks the revised proof. Finally the pipeline verifies the citations that remain and grades the exposition against a key kept hidden during writing and review.

```text
def expose(target: Target) -> Assembly | Paper:
    units, notes, route = understanding(target)
    draft, notes = drafting_and_assembly(target, units, notes, route)
    draft = audit_review_revise(target, draft, units, notes, route)
    if target.uses_strategy_writing:
        revised = draft
        draft, _ = rewrite(draft, units, notes, route, review_reports(target))
        if target.checks_new_claims:
            draft, _ = claimcheck(revised, draft, units, notes)
    citations, fresh_audit = citation_checks(target, draft, units)
    draft, verdict = gate_loop(target, draft, units, route, citations, fresh_audit)
    draft, ledger = final_citations(target, draft, verdict, units)
    release_draft = credits(target, draft)
    grading(target, draft, units, notes)
    if producing_a_paper(target):
        return make_paper(target, release_draft, ledger, verdict)
    return release_draft
```

## 4. Stage algorithms

### Understanding

Start with what Lean proves and what the proof assumes. Read the proof for local reasons, use the early literature search for context, then ask which choices make the argument work as a whole.

```text
def understanding(target: Target) -> tuple[Units, Notes, Route]:
    units = build_and_plan(target, target.archive)
    statuses, reasons, context = parallel(
        status(units), why(units), related(root_statement(units), target))
    decisions = strategy(units, reasons, context)
    route = source_route(target.archive, target.root, target.main_theorem)
    return units, Notes(statuses=statuses, reasons=reasons, context=context,
                        decisions=decisions), route

def source_route(archive: Archive, root: str, main: str | None) -> Route:
    chain = follow_uses_of_root_toward_main(archive, root, main)
    return chain_with_hypothesis_evidence(chain)
```

### Literature

The early search starts from the theorem statement. Once the first draft and digest name the moves that drive the proof, search for precedents for each move and check the attributions the draft already makes.

```text
def literature(statement: str, ideas: IdeaDigest, notes: Notes, draft: Assembly) -> PrecedentFindings:
    return lit(statement, ideas, notes.decisions, notes.context, possible_attributions(draft))
```

### Drafting and assembly

Write out the proof in full before ranking its ideas or distilling them into a thesis. Then show how the root fits into the larger proof, where its hypotheses come from, and which classical arguments it follows.

```text
def drafting_and_assembly(target: Target, units: Units, notes: Notes,
                          route: Route) -> tuple[Assembly, Notes]:
    _, draft = writer(units, notes, route, target.archive)
    ideas = digest(units, notes.reasons, notes.decisions, notes.context)
    precedents = literature(root_statement(units), ideas, notes, draft)
    draft, ideas = v7(draft, ideas, precedents, notes.decisions, notes.reasons, notes.context)
    draft, consumers = scope(draft, route, target.archive, target.scope_max_levels)
    draft, suppliers = supply(draft, consumers, target.archive, target.supply_max_levels)
    draft, _ = skeleton(draft, precedents, ideas)
    draft, _ = chase(draft, precedents, ideas, notes.decisions)
    return draft, replace(notes, ideas=ideas, precedents=precedents,
                          consumers=consumers, suppliers=suppliers)
```

### Audit, review, and revision

First check the local logic. Then let several referees independently ask whether the proof is faithful and whether its main ideas come through, and revise where their evidence warrants a change.

```text
def audit_review_revise(target: Target, draft: Assembly, units: Units,
                        notes: Notes, route: Route) -> Assembly:
    local = audit(draft, units)
    reviews = panel(review, members.review)(draft, units, notes.consumers,
                                             notes.suppliers, local, target.archive)
    draft, _ = revise(draft, units, local, reviews, route, target.archive)
    return draft
```

### Checks before the gate

Check whether each citation supports the claim it accompanies. Audit the revised proof again so the release fixer has evidence about the text that the gate will actually read.

```text
def citation_checks(target: Target, draft: Assembly, units: Units) -> tuple[CitationLedger, Report]:
    citations = citecheck(draft, target)
    fresh_audit = audit2(draft, units)
    return citations, fresh_audit
```

### Gate loop

The release referees look for errors that would make the exposition unfit to publish. In this loop, each fix goes back to the panel to check both the old findings and the effects of the edits.

The loop below shows the default behavior, and the [runner appendix](#gate-loop-and-release-fixes) describes how `--continue-on-gate-fail` can apply one unchecked fix.

```text
def gate_loop(target: Target, draft: Assembly, units: Units, route: Route,
              citations: CitationLedger, fresh_audit: Report) -> tuple[Assembly, Verdict]:
    facts = root_verification_facts(target)
    N = review_limit(target)
    for round in 1..N:
        reports = panel(gate, members.gate)(draft, units, route, facts, target.archive)
        if any_referee_reports_math_error(reports):
            stop()
        if all_referees_accept(reports):
            return draft, accepted
        if round < N:
            draft, _ = gatefix(draft, units, route, facts, target.archive,
                               reports, fresh_audit, citations)
    return draft, unresolved
```

The limit counts panel reviews. If the last review leaves findings open, the loop returns the draft it just checked.

### Final citations

Resolve the citations in the text that comes out of the gate, including any it added. The result records which claims the fetched sources support and which citations or claims needed a change.

```text
def final_citations(target: Target, draft: Assembly, verdict: Verdict, units: Units) -> tuple[Assembly, CitationLedger]:
    check_release_gate(verdict)
    revised, ledger = citefinal(draft, target)
    diff = CitationChanges(draft, revised).sentence_diff()
    if diff:
        reports = panel(citefinal_recheck, members.citefinal_recheck)(diff, units, ledger)
        revised = restore_rejected_paragraphs(draft, revised, reports)
    else:
        record_skip("citefinal-recheck")
    return clean_exposition(revised), ledger
```

### Grading

Use the hidden key to measure how much of the proof's insight survived in the checked exposition. Graders receive the assembly before credits. Full grading also assesses the digest, while selected-key grading examines particular insights and the account of how the archive supplies the hypothesis.

```text
def grading(target: Target, draft: Assembly, units: Units, notes: Notes) -> tuple[Report, ...]:
    key = answer_key(target)
    full = panel(grade, members.grade)(draft, units, notes.ideas, notes.precedents,
                                      key, notes.consumers)
    focused = grade_keys(draft, notes.consumers, notes.suppliers, key, target)
    return full + (focused,)
```

### Paper

Turn the exposition into a manuscript and posting handoff. Compare them with the exposition and run record, and recheck any repair before clearing the handoff.

```text
def make_paper(target: Target, draft: Assembly, ledger: CitationLedger, verdict: Verdict) -> Paper:
    check_release_gate(verdict, paper=True)
    facts = paper_facts(draft)
    result = paper(draft, facts, ledger, target)
    comparison = papercheck(result, draft, facts, ledger)
    if repairable(comparison):
        result = paperfix(result, draft, facts, ledger, comparison)
        comparison = papercheck(result, draft, facts, ledger)
    require_acceptance(comparison)
    return result
```

## 5. Function cards

### Build and plan

```text
intelligent def build_and_plan(target: Target, archive: Archive) -> Units:
    """Return the extracted proof and its dependency plan."""
    level: light
    tools: read, write
    reads: none
    writes: units4.json, plan4.md, spine.json, slices/, statements/, statements/premises.lean.txt + build_project/PROVENANCE.md, build_project/root-axioms.log
    requires: build project and planner under the tool directory, separate from the archive; archive and optional cache pass the blind path check
    ensures: root statement file exists, or declaration lookup finds an unambiguous root statement
    aims: copy the import closure; preserve Lean options; scan for sorry, admit, and axioms; build the copy; record the raw root axiom diagnostic; run Pass A; check its operation log
    judged_by: audit, review, gate, grade (extracted mathematics), papercheck (reported build facts)
    on_fail: stop
    body: tasks/build-and-plan.md
```

The planner lays out the dependencies of the root proof and keeps the Lean needed to see how each result is used. A list of theorem statements would hide the proof steps that explain those uses. The copied build also records the evidence for later claims about verification and axioms.

### Status

```text
intelligent def status(units: Units, research_status: str | None = None) -> StatusClassifications:
    """Return classifications of the premises and spine results."""
    level: light
    tools: read, write
    reads: planner/spine.json, planner/statements/premises.lean.txt + research-status.md (if configured)
    writes: status.json, status.md, reads.log
    requires: common
    ensures: common
    aims: classify each premise and spine result; state the theorem's conditionality; prefer supplied dated research status; label remembered sources and the strength of the match
    judged_by: audit, review, gate, grade (claims carried into the exposition)
    on_fail: stop
    body: tasks/status.md
```

A theorem stated with hypotheses may depend on an open conjecture or on a result already proved elsewhere. The status pass distinguishes those cases so the exposition can state the theorem's conditionality. It records uncertainty when it has no supported match.

### Why

```text
intelligent def why(units: Units) -> ProofReasons:
    """Return reasons for local choices in the proof."""
    level: deep
    tools: read, write
    reads: planner/slices, planner/plan4.md
    writes: why5-a.json, why5-a.md, reads.log
    requires: common
    ensures: common
    aims: explain normalizations, thresholds, cutoffs, failed shortcuts, detours, and exceptional cases; cite slice lines and tag basis, importance, and audience
    judged_by: writer (reason trace), audit, review, gate, grade (reasons retained in prose)
    on_fail: stop
    body: tasks/why.md
```

A theorem statement gives the cutoff but may leave its origin obscure. Reading the proof can reveal which inequality forces it or where a simpler argument breaks down. The pass records reasons the writer can explain and questions the evidence leaves open.

### Related work

```text
intelligent def related(statement: str, target: Target) -> LiteratureContext:
    """Return the literature context for the theorem."""
    level: standard
    tools: read, write, web
    reads: none + main-statement.lean.txt
    writes: related-work.md, related-work.json
    requires: configured or unambiguously matched statement file
    ensures: common
    aims: trace partial results and their obstructions; compare standard approaches; identify classical ingredients with fetched evidence; label memory and respect exclusions
    judged_by: lit, citecheck, citefinal (claims used in the draft)
    on_fail: stop
    body: tasks/related.md
```

Earlier results give the reader a starting point for understanding what this proof achieves. The search asks where standard approaches stopped and which classical ingredients they share with this theorem. Without that context, the draft can state the result without explaining the obstacle it addresses.

### Strategy

```text
intelligent def strategy(units: Units, reasons: ProofReasons, context: LiteratureContext) -> StrategyDecisions:
    """Return proof-wide decisions and the alternatives they avoid."""
    level: intensive
    tools: read, write
    reads: planner/plan4.md, planner/slices, why/why5-a.json, why/why5-a.md, related/related-work.md
    writes: strategy.json, strategy.md, reads.log
    requires: common
    ensures: common
    aims: give five to twelve decisions spanning the proof; compute where each obvious alternative fails or succeeds; cite Lean declarations and compare earlier approaches
    judged_by: writer (reason trace), audit, review, gate, grade (retained decisions)
    on_fail: stop
    body: tasks/strategy.md
```

The reason for choosing a construction may appear several lemmas later, where an estimate or cancellation finally uses it. This pass follows those dependencies across the proof. It asks for the calculation that decides whether a plausible alternative would work, so the exposition can explain the choice.

With `hardest_step_checks`, strategy ranks one to three steps by what an expert would doubt and records them in `hardest_steps`. Each calculation works the step under simpler assumptions and explains the identity or bound, its constant or budget, the weaker result of a cruder argument, and what transfers. A null calculation records the remaining gap. The runner validates the entries and retries an invalid strategy output once. The rewrite works the supported calculations in the outline and locates them or their gaps in `rewrite-log.md`. The original `model_calculation` still explains how the pieces yield the theorem.

### Writer

```text
intelligent def writer(units: Units, notes: Notes, route: Route, archive: Archive) -> tuple[Drafts, Assembly]:
    """Return a complete first exposition and its trace."""
    level: deep
    tools: read, write
    reads: planner/plan4.md, planner/slices, planner/units4.json, related/related-work.md, status/status.json, status/status.md, strategy/strategy.json, strategy/strategy.md, why/why5-a.json, why/why5-a.md + route.json
    writes: assembled.md|drafts/assembled.md, drafts/00-overview.md, drafts/50-routine-facts.md, drafts/60-glossary.md, drafts/99-notes.md, drafts/concordance.md, trace.json|drafts/trace.json, reads.log
    requires: archive passes the blind path check
    ensures: common; trace.json parses and draft references resolve under drafts/; warn about unmatched reasons or missing trace details
    aims: state the theorem and pivotal results exactly; give a complete proof in mathematical prose with a short introduction and an outline keyed to its results, a worked example, shared notation, and verified route and strategy connections; place Lean names and locations in the separate concordance.md file and {{#uncited_only_daggers}}follow the writing brief’s citation and dagger convention{{else}}mark additions with †{{/uncited_only_daggers}}; include and script-check every required reason and recheck the assembled trace
    judged_by: runner (trace references), audit, review, gate, grade
    on_fail: stop on unparseable JSON or invalid draft references; warn on unmatched reasons and incomplete trace records
    body: tasks/writer.md
```

The first draft puts the exact statements and the whole proof in readable order. It connects the reasons for the proof's choices to the sentences that explain them. Without that trace, a draft can retain every lemma and still drop the explanation of why a step is needed.

### Digest

```text
intelligent def digest(units: Units, reasons: ProofReasons, decisions: StrategyDecisions,
                       context: LiteratureContext) -> IdeaDigest:
    """Return an ordered digest of the proof's insights."""
    level: deep
    tools: read, write
    reads: why/why5-a.json, strategy/strategy.json, planner/units4.json, related/related-work.md
    writes: digest.json, digest.md
    requires: common
    ensures: common
    aims: cluster reasons and decisions; rank at most ten ideas by dependence of the strategy, then importance, then dominated source lines; make entries self-contained and traceable
    judged_by: v7 (rewrites the digest), grade (judges the v7 digest)
    on_fail: stop
    body: tasks/digest.md
```

The digest ranks ideas by how much of the strategy depends on them. A short construction can come first even when a long estimate takes up most of the proof. That order tells the reader which ideas to understand first.

### Per-idea literature

```text
intelligent def lit(statement: str, digest_notes: IdeaDigest, decisions: StrategyDecisions,
                    context: LiteratureContext, excerpt: str) -> PrecedentFindings:
    """Return precedent verdicts and proposed attribution changes."""
    level: standard
    tools: read, write, web
    reads: digest/digest.json, digest/digest.md, related/related-work.md, strategy/strategy.json + main-statement.lean.txt, exposition-literature-lines.txt
    writes: lit.json, lit.md
    requires: statement file and writer assembly available to generate the excerpt
    ensures: common
    aims: search for each idea and decision with at least three technique-specific queries and standard references; give sourced verdicts or search terms; correct the excerpt's claims
    judged_by: chase, citecheck, citefinal (attributions), grade (literature claims)
    on_fail: stop
    body: tasks/lit.md
```

A search for the theorem's topic can miss the same technique in a different setting. This pass searches by proof move and checks the draft's attributions against the sources it finds. The results give the thesis and later citation checks specific claims to work with.

### Thesis and revised digest

```text
intelligent def v7(draft: Assembly, ideas: IdeaDigest, precedents: PrecedentFindings,
                   decisions: StrategyDecisions, reasons: ProofReasons,
                   context: LiteratureContext) -> tuple[Assembly, IdeaDigest]:
    """Return the draft with a thesis and a standalone digest."""
    level: intensive
    tools: read, write
    reads: digest/digest.json, digest/digest.md, lit/lit.json, lit/lit.md, strategy/strategy.json, why/why5-a.json, related/related-work.md + D
    writes: digest-v7.md, digest-v7.json + assembly-edits.json, V (runner)
    requires: common
    ensures: common; report files parse and are nonblank; warn about missing or unknown Lean names and apparent unexpected line loss
    aims: explain the central construction and its alternatives; update literature claims and remove unsupported status claims; return anchored changes for verified assembly; rewrite a self-contained digest
    judged_by: runner (output and preservation checks), audit, review, gate, citecheck, citefinal, grade
    on_fail: stop on unparseable or blank outputs; warn on advisory findings
    body: tasks/v7.md
```

The thesis explains what the central construction does and which obstacle it avoids. The revised digest spells out the definitions and inputs needed to follow each idea on its own. A list of moves leaves the reader to reconstruct how they solve the problem.

### Scope

```text
intelligent def scope(draft: Assembly, route: Route, archive: Archive,
                      max_levels: int) -> tuple[Assembly, ConsumerTrace]:
    """Return the draft with its downstream scope and role."""
    level: deep
    tools: read, write
    reads: none + route.json, previous/D
    writes: scope.md, scope.json, scope-levels.json + assembly-edits.json, V (runner)
    requires: positive configured depth and archive passes the blind path check
    ensures: common; reports parse and are nonblank; warn about incomplete trace data, unknown Lean names and line loss outside the prior role paragraph
    aims: trace downstream uses of each condition and quantity; record variants, open obligations, and stopping decisions; include verified route contributions in the scope paragraph
    judged_by: runner (output and preservation checks), review, revise, gate, grade-keys
    on_fail: stop on unparseable or blank outputs; warn on advisory findings
    body: tasks/scope.md
```

Following the callers shows why the root's conclusion has its stated form and where each condition matters. A reader who sees only the statement may miss which parts of it the larger proof uses. The trace identifies remaining obligations and marks where the evidence ends.

### Supply

```text
intelligent def supply(draft: Assembly, consumers: ConsumerTrace, archive: Archive,
                       max_levels: int) -> tuple[Assembly, SupplierTrace]:
    """Return the draft with an account of how the archive supplies the hypothesis."""
    level: deep
    tools: read, write
    reads: scope/scope.md, scope/scope.json, scope/scope-levels.json + previous/D
    writes: supply.md, supply.json, levels.json + assembly-edits.json, V (runner)
    requires: positive configured depth and archive passes the blind path check
    ensures: common; reports parse and are nonblank; warn about incomplete trace data, unknown Lean names and line loss
    aims: trace suppliers for the actual instances used; check quantifiers, inputs and what remains untraced; record budget decisions; return the supply paragraph and its insertion anchor
    judged_by: runner (output and preservation checks), review, revise, gate, grade-keys
    on_fail: stop on unparseable or blank outputs; warn on advisory findings
    body: tasks/supply.md
```

The supply trace asks how the archive establishes the root's hypotheses in the cases where it uses them. Merely naming a lemma can hide the mechanism or the inputs that make it apply. The paragraph explains that mechanism and states where the trace stops.

### Classical skeleton

```text
intelligent def skeleton(draft: Assembly, precedents: PrecedentFindings,
                         ideas: IdeaDigest) -> tuple[Assembly, Report]:
    """Return the draft with a sourced description of its classical structure."""
    level: deep
    tools: read, write, web
    reads: lit/lit.md, v7/digest-v7.md, v7/digest-v7.json + previous/D
    writes: skeleton.md + assembly-edits.json, V (runner)
    requires: common
    ensures: common; Markdown report and assembly are nonblank; warn about a missing Units line, unknown Lean names and line loss
    aims: identify the classical argument with the same global structure; fetch at least two references; return one or two thesis sentences and their insertion anchor
    judged_by: runner (output and preservation checks), review, citecheck, gate, citefinal
    on_fail: stop on unparseable or blank outputs; warn on advisory findings
    body: tasks/skeleton.md
```

Citations to individual estimates can leave the ancestry of the overall argument unclear. This pass identifies a classical proof with the same structure and asks the thesis to explain where the present argument departs from it.

### Citation chase

```text
intelligent def chase(draft: Assembly, precedents: PrecedentFindings, ideas: IdeaDigest,
                      decisions: StrategyDecisions) -> tuple[Assembly, Report]:
    """Return the draft with corrected attributions from one-hop searches."""
    level: deep
    tools: read, write, web
    reads: lit/lit.md, lit/lit.json, v7/digest-v7.md, v7/digest-v7.json, strategy/strategy.json + previous/D
    writes: chase.md, chase.json + assembly-edits.json, V (runner)
    requires: common
    ensures: common; reports parse and are nonblank; warn about missing or unknown Lean names and apparent unexpected line loss
    aims: follow each credited precedent one hop backward and search once forward; fetch cited evidence; return anchored replacements for the affected literature lines
    judged_by: runner (output and preservation checks), review, citecheck, gate, citefinal
    on_fail: stop on unparseable or blank outputs; warn on advisory findings
    body: tasks/chase.md
```

The nearest precedent may itself credit an earlier source for the technique. The backward search checks that attribution and the forward search looks for later uses. The exposition can then credit the source its specific claim calls for.

### Local logic audit

```text
intelligent def audit(draft: Assembly, units: Units) -> Report:
    """Return an audit of local mathematical claims."""
    level: deep
    tools: read
    reads: planner/units4.json + D
    writes: report.md
    requires: common
    ensures: common; no undeclared job-folder changes during the worker call
    aims: verify quantifiers, necessity and sufficiency, signs and vanishing; quote each demonstrated error and give Lean evidence or a calculation, severity, and counts
    judged_by: review, revise
    on_fail: stop
    body: tasks/audit.md
```

A reversed implication or a lost quantifier can change what the proof establishes. The auditor checks such claims one by one and reports a fault only when it can show the error from Lean or a calculation. That gives the referees evidence they can verify.

### Independent review

```text
intelligent def review(draft: Assembly, units: Units, consumers: ConsumerTrace, suppliers: SupplierTrace,
                       local: Report, archive: Archive) -> Report:
    """Return a referee's findings and account of the proof's central ideas."""
    level: intensive
    tools: read
    reads: planner/units4.json, scope/scope.json, supply/supply.json, audit/report.md + D
    writes: r0.json, r0.md
    requires: archive passes the blind path check and each configured member has its own job
    ensures: final reply parses as a JSON object with findings and heart lists and a nonblank markdown string; no undeclared job-folder changes during the worker call
    aims: check audit claims; locate and substantiate false, overstated, missing or unsupported claims; identify three to six central ideas and judge their coverage
    judged_by: revise
    on_fail: stop
    body: tasks/review.md
```

Each referee supplies an account of the central ideas as well as findings about the draft. A draft can pass the local logic checks and still omit the argument that makes the proof intelligible. Independent readings give the reviser several accounts to check against the proof.

### Revision

```text
intelligent def revise(draft: Assembly, units: Units, local: Report, reviews: tuple[Report, ...],
                       route: Route, archive: Archive) -> tuple[Assembly, Report]:
    """Return an evidence-checked revision and the disposition of each finding."""
    level: deep
    tools: read, write
    reads: planner/units4.json, audit/report.md + strategy.json, scope.json, supply.json, route.json, review/<member>/r0.json (each member), previous/D
    writes: revise-log.md + V
    requires: all configured review reports; archive passes the blind path check
    ensures: checks line edits against the log in input order; warns about uncovered changes and labelled optional material above 15%
    aims: verify and dispose of every finding from Lean or computation; make supported edits only; preserve the proof outline, checked examples, and dagger convention and update the side concordance; verify the route; keep untouched lines verbatim and in order; log exact edits, evidence and counts
    judged_by: rewrite, audit2, citecheck, gate, grade
    on_fail: warn (edit and optional-material lints), stop (job failure)
    body: tasks/revise.md
```

The reviser checks the evidence behind each finding before editing. Treating every report as an instruction risks replacing a correct claim with an unsupported one. The edit log records what changed and why, as well as the disposition of findings that led to no edit.

### Whole-paper rewrite

```text
intelligent def rewrite(draft: Assembly, units: Units, notes: Notes, route: Route,
                        reviews: tuple[Report, ...]) -> tuple[Assembly, Report]:
    """Connect the revised proof into a paper organized around its mathematical ideas."""
    level: intensive
    tools: read, write
    reads: strategy/strategy.json, scope/scope.json, supply/supply.json, why/why5-a.json, planner/units4.json, digest/digest.json, digest/digest.md, v7/digest-v7.json, v7/digest-v7.md, skeleton/skeleton.md, related/related-work.md, lit/lit.json, lit/lit.md, revise/revise-log.md + revised draft and concordance, review packets, route.json and facts.md
    writes: rewrite-log.md, rewrite-loss-candidates.json + updated concordance and V
    requires: the revised draft and its evidence packet
    ensures: numbered statements and the main theorem stay fixed; definitions and displayed formulas remain; prose and inline differences are audit candidates
    aims: follow the shared writing brief, connect proof stages, explain failed approaches and give the result's verified role; log locations of strategy decisions and important reasons
    judged_by: citecheck, audit2 and gate
    on_fail: restore up to three changed statements mechanically when that resolves every hard check; otherwise retry from the rejected draft once, then keep the revision with a warning
    body: tasks/rewrite.md
```

On an accepted rewrite, the runner offers one targeted restore pass for possible losses in prose, table rows and inline math. Audit2 rules on the remaining candidates with their original text. Lost proof content becomes a gate repair. Plans saved before this step retain their original stages and prompts.

### Claim checking

```text
intelligent def claimcheck(revised: Assembly, rewritten: Assembly, units: Units,
                          notes: Notes) -> tuple[Assembly, Report]:
    """Check sentences, tables and displays introduced by the rewrite."""
    level: intensive
    tools: read, compute
    reads: strategy/strategy.json, scope/scope.json, supply/supply.json, why/why5-a.json, planner/units4.json, related/related-work.md, lit/lit.json, lit/lit.md + revised and rewritten drafts
    writes: claimcheck.json + next assembly and unchanged source concordance
    requires: the rewrite or its retained revision
    ensures: every new item has a check packet with its draft lines and paragraph; replacements target adverse rulings
    aims: recompute numeric claims, test small cases, verify mathematical and literature claims, and recheck repaired passages
    judged_by: gate, citecheck, audit2
    on_fail: pass outstanding or unchecked claims to the gate
    body: tasks/claimcheck.md | tasks/claimcheck-repair.md
```

Citation checking, audit2 and the gate use the assembly produced by claim checking. Older plans without claim checking use the accepted rewrite or retained revision.

With `hardest_step_checks`, the initial check includes all items in required passages and worked examples and recognizes dagger-terminated sentences. The checker compares hypotheses and quantifiers to the source, exercises any omitted hypothesis, and rules on each claim in a multi-claim item. Literature verdicts match individual details and the strength of the wording to lines in the staged notes. Unversioned saved plans use their original scope, splitter and prompts.

### Initial citation check

```text
intelligent def citecheck(draft: Assembly, target: Target) -> CitationLedger:
    """Return a report on citation occurrences in the draft after rewriting."""
    level: deep
    tools: read, write, web
    reads: none + D
    writes: citation-check.md
    requires: common
    ensures: common; report heading, citation table and a closing block of four unique counts that agree with its verdict rows
    aims: fetch permitted sources; check bibliographic details, pinpoints and support in context; report exclusions, verdicts, corrections and four counts; leave the draft intact
    judged_by: runner (ledger structure and counts), gatefix (proposed corrections), citefinal (independent fetch of retained citations)
    on_fail: retry(1, with the error) for missing or invalid ledger; stop on other failures or failed retry
    body: tasks/citecheck.md
```

A source may support one claim and fail to support another claim attached to the same citation. The checker reads each occurrence in context and gives the release fixer a specific correction to consider.

### Second logic audit

```text
intelligent def audit2(draft: Assembly, units: Units) -> Report:
    """Return a local logic audit of the post-revision draft."""
    level: deep
    tools: read
    reads: planner/units4.json + D
    writes: report.md
    requires: common
    ensures: common; no undeclared job-folder changes during the worker call
    aims: repeat the local checks of quantifiers, necessity and sufficiency, signs and vanishing on the revised text, with evidence and counts
    judged_by: gatefix
    on_fail: stop
    body: tasks/audit.md
```

A revision can change the logic of a sentence the first audit already checked. Repeating the audit gives the release fixer evidence about the revised proof.

### Release gate

```text
intelligent def gate(draft: Assembly, units: Units, route: Route, facts: RunFacts,
                     archive: Archive, recheck_context: GateRecheckContext | None = None) -> Report:
    """Return a release referee report or a recheck of required findings."""
    level: intensive
    tools: read
    reads: planner/units4.json + strategy.json, scope.json, supply.json, route.json, facts.md, D, citation-check.md (if completed), previous-gate/<member>/report.md and gatefix-log.md (later rounds), previous-gatefix-removed-ideas.md (if present in later rounds), original-gate/<round>/<member>/report.md (carried findings as needed), gate-recheck.diff (recheck)
    writes: report.md
    requires: archive passes the blind path check; later-round reports and fix log available when staged
    ensures: parses verdict and findings, adding FAIL and blocking findings for formal language, unsupported route claims, internal run-file citations, or labelled optional material above 20%; reconciles recheck dispositions and warns about unlabelled MATH-ERROR mentions; no undeclared job-folder changes during the worker call
    aims: check statement, proof, computations, first-use notation, sources, attribution of classical antecedents at the proof steps, whether the paper alone explains the proof and its connections, the correctness of worked examples, Context and optional budgets, hypothesis and conclusion explanations, route evidence and axiom status; on recheck, resolve each carried finding and examine edits and their consequences
    judged_by: gatefix, gate (later rounds)
    on_fail: stop (invalid report or MATH-ERROR), warn (unlabelled MATH-ERROR mention)
    body: tasks/gate.md | tasks/gate-recheck.md
```

The gate asks whether the draft is ready to publish. Undefined notation, a wrong statement, and a missing argument can each stop a reader who tries to check the proof. On a recheck, referees verify the repairs and look for errors caused by the edits. With `hardest_step_checks`, each gate reads `hardest_steps` and blocks on an outline that omits the worked mechanism or fails to name an unexplained gap.

### Release fix

```text
intelligent def gatefix(draft: Assembly, units: Units, route: Route, facts: RunFacts,
                        archive: Archive, reports: tuple[Report, ...], fresh_audit: Report,
                        citations: CitationLedger) -> tuple[Assembly, Report]:
    """Return a release revision with logged dispositions."""
    level: deep
    tools: read, write
    reads: planner/units4.json, citecheck/citation-check.md + strategy.json, scope.json, supply.json, route.json, facts.md, audit2-report.md, gate/<member>/report.md (each member), previous/D, previous-gatefix-removed-ideas.md (if present in later rounds), original-gate/<round>/<member>/report.md (carried findings as needed), gatefix-removed-sentences.diff (retry)
    writes: gatefix-log.md, gatefix-removed-ideas.md + V, gatefix-removed-sentences.diff (guard retry), gatefix-retry-removed-sentences.diff (second guard failure)
    requires: fresh gate reports for this draft and audit2 and citecheck for the original gate draft; archive and referenced lint paths pass the blind path check
    ensures: word-loss cap and, from round 2, 15% sentence-change cap; the provenance lint must pass; warns about unlogged edits, out-of-scope sentences, unexplained Lean identifiers, labelled optional share above 15%, and candidate removed ideas
    aims: apply warranted fixes with MATH-FIX first; write missing required exposition and preserve its position and extent; preserve supported motivations, attributions, and distinctions between what works and what fails; resolve notation and citation issues; preserve the proof outline and checked examples; use the dagger convention and confine Lean names and locations to concordance.md; from round 2 patch only cited sentences and necessary dependencies
    judged_by: gate (next review), citefinal (external citations), grade
    on_fail: retry(1, with guard diff) for excessive shrink or sentence changes; keep the validated fix if loss repair fails; warn for advisory findings; stop on other failures or failed retry
    body: tasks/gatefix.md
```

The fix resolves supported objections and leaves the required exposition in place. The writing brief protects marked passages from the Context, optional and paragraph budgets. Cutting context can also delete the sole explanation of a motivation or failed shortcut. The fixer keeps those explanations beside the steps they justify and gives referees an account of the changes. The runner compares the draft before and after each fix and writes repair, advisory and filtered items with their reasons to the optional `gatefix-unrequested-losses.md` report. It filters moves, equivalent wording and explicit finding targets. Broad cut overlaps and sentences without a mathematical link go to the advisory list. The runner attempts one validated repair for up to 12 items ranked by substantive token loss. Any exception to restoration needs a finding quotation and an item-specific reason.

With `hardest_step_checks`, each completed fix runs a delta claim check. Unresolved results are staged as blocking findings for the next gate round. Successful prior rulings on unchanged text are reused. These checks run inside the existing schedule and convergence stop.

### Final citation check

```text
intelligent def citefinal(draft: Assembly, target: Target) -> tuple[Assembly, CitationLedger]:
    """Return the citation-checked draft and the final ledger."""
    level: deep
    tools: read, write, web
    reads: none + previous/D
    writes: citations-final.md + V, residue-cleanup.md, before-cleanup-V (when cleanup changes the draft)
    requires: release gate permits downstream work
    ensures: table header, row status and location, counts, required fetched URLs and allowed hosts, retained URL coverage and allowed hosts; warns on missing host corroboration, pinpoint label, bibliography fields or remaining unconfirmed citations; moves remaining prose Lean line markers to concordance.md and {{#uncited_only_daggers}}removes parenthetical formalization tags outside math and citations{{else}}replaces parenthetical formalization tags with † outside math and citations{{/uncited_only_daggers}}; logs the edits and warns about residue and missing headings
    aims: fetch every external citation including release additions; check bibliographic details, support and pinpoints; replace, narrow or remove unsupported material; trim the bibliography; record outcomes by paper section
    judged_by: citefinal-recheck (mathematics affected by edits), grade (literature claims), papercheck (ledger locations and disclosure)
    on_fail: retry(1, with the error) for missing outputs or citation validation errors; warn on advisory findings; stop on other failures or failed retry
    body: tasks/citefinal.md
```

Release edits can add citations or change what an old citation is meant to support. The final pass fetches sources for the resulting claims and narrows or removes claims the sources cannot support. The ledger distinguishes an unverified pinpoint from an unconfirmed citation. With `hardest_step_checks`, a delta check also reads the completed ledger, attempts one batch repair pass for adverse claims, rechecks affected items, and records remaining findings in `ISSUES.md`. Saved replies let an interrupted check resume after its producer and previously completed calls.

### Final citation mathematical recheck

```text
intelligent def citefinal_recheck(diff: str, units: Units, ledger: CitationLedger) -> Report:
    """Return a focused panel verdict on the mathematical effects of the citation edits."""
    level: intensive
    tools: read
    reads: planner/units4.json, citefinal/citations-final.md + citefinal-recheck.diff
    writes: report.md + assembled-vN.md and recheck-reverts.md (runner), residue-cleanup.md (if incorporating cleanup after recheck)
    requires: completed final citation revision and its gated input
    ensures: no undeclared job-folder changes; review the citation edits before cleanup; publish the checked and cleaned assembly and a revert log for downstream steps; record unchanged citation text as skipped
    aims: flag unsupported or contradicted claims about this proof and descriptions of cited works unsupported by both the quoted source evidence and the Lean units
    judged_by: runner (matches findings to changed paragraphs), grade, grade-keys, credits (consume the checked assembly)
    on_fail: restore the quoted paragraphs to their gated versions and log each finding and referee; if a quote cannot be matched or applied, restore the gated assembly and keep a separable final reference list; stop if a valid assembly cannot be produced
    body: tasks/citefinal-recheck.md
```

### Credits

```text
def credits(target: Target, draft: Assembly) -> Assembly:
    """Prepend an automatic process notice and the configured scope and credits."""
    level: deterministic
    tools: read, write
    reads: none + checked assembly, target provenance, models file, credits template
    writes: assembled.md + step-manifest.json
    requires: final citation recheck has produced a checked assembly
    ensures: release assembly contains the original draft verbatim after the introductory notice; no model call; grading uses the checked assembly without the notice
    aims: disclose the automated process, models configured for the run, and available credits; reject formal language in the exposition and warn about prose residue or a shortfall in configured worked examples
    judged_by: papercheck
    on_fail: warn and use the minimal notice when provenance is absent; warn and omit references to human accounts when method_example is true and no accounts are listed; stop on invalid configuration or I/O failure
    body: tasks/credits.md
```

### Full grading

```text
intelligent def grade(draft: Assembly, units: Units, ideas: IdeaDigest, precedents: PrecedentFindings,
                      key: AnswerKey, consumers: ConsumerTrace | None = None) -> Report:
    """Return one grader's comparison with the reference insights."""
    level: intensive
    tools: read
    reads: planner/units4.json, v7/digest-v7.md, lit/lit.md + D, key-insights.md, sources.md, scope.json and scope-levels.json (if scope is available), recheck-reverts.md (if final citations were checked)
    writes: report.md
    requires: answer key configured; release gate permits downstream work
    ensures: common; staged key files removed on success or failure; no undeclared job-folder changes during the worker call
    aims: mark each insight captured, buried, missed or wrong; compute digest precision and recall and assess ranking; check mathematical fidelity, unsupported attributions and signs of exposure to excluded sources
    judged_by: none
    on_fail: stop
    body: tasks/grade.md
```

The key comes from a separate reading of the author's write-up. Each grader uses it to see whether the exposition and digest explain the ideas that make the proof work. A correct proof can still bury an idea, so the grader gives the lines and wording that support each mark.

### Selected-key grading

```text
intelligent def grade_keys(draft: Assembly, consumers: ConsumerTrace, suppliers: SupplierTrace,
                           key: AnswerKey, target: Target) -> Report:
    """Return a check of selected insights and the supply paragraph."""
    level: intensive
    tools: read
    reads: scope/scope.json, scope/scope-levels.json, supply/supply.json, supply/levels.json + D, key-insights.md
    writes: report.md
    requires: answer key and a nonempty list of insights configured
    ensures: common; staged key files removed on success or failure; no undeclared job-folder changes during the worker call
    aims: grade only the selected insights; compare each supply sentence with the traced Lean; flag imprecision, errors or signs of reliance on a write-up
    judged_by: none
    on_fail: stop
    body: tasks/grade-keys.md
```

This pass checks particular insights and reads the supply paragraph against the proof that establishes the hypothesis. A paragraph can point to the right lemma while misstating what it requires. The grader checks the sentences against the trace.

### Paper

```text
intelligent def paper(draft: Assembly, facts: RunFacts, ledger: CitationLedger | None,
                      target: Target) -> Paper:
    """Return the compiled paper and posting handoff."""
    level: deep
    tools: read, write
    reads: templates/paper-preamble.tex, templates/posting-skeleton.md + D, facts.md, notice.tex, disclosures.md, citations-final.md (if available and complete)
    writes: title.md, abstract.md, POSTING.md, paper.tex, paper.pdf, package-files.md, package/paper.tex, package/paper.pdf + paper-assembly.md, pdflatex.log, package/citations-final.md (if staged)
    requires: notice_text with lean_build_check placeholder; release gate and citation count permit paper; preflight rejects prohibited provenance, internal citations, labelled optional share above 20%, and identified nonstandard root axioms
    ensures: staged hashes unchanged; only process-account spans editable; no run-file citations in the paper assembly; one-line title, required disclosure paragraphs, matching posting title and abstract; notice slot and build sentence; conversion preserves citation positions, labels and paragraph-final lists; provenance and route lints; successful three-pass compilation and final layout checks; posting package built
    aims: ground title, abstract and posting in the mathematics and run record; preserve all hypotheses and caveats; state both citation stages and verification statuses; use the owner notice and handoff fields
    judged_by: papercheck
    on_fail: stop; warn for identifier and optional-material advisories and for paragraph-final citation lists following a named proof
    body: tasks/paper.md
```

The paper turns the checked exposition into a manuscript with a title, abstract, and account of its verification. The shorter front matter can lose a hypothesis or overstate a build result. The brief asks the worker to preserve those qualifications in both the manuscript and its posting text.

### Paper comparison

```text
intelligent def papercheck(result: Paper, draft: Assembly, facts: RunFacts,
                           ledger: CitationLedger | None) -> Report:
    """Return the paper comparison verdict and located findings."""
    level: deep
    tools: read
    reads: paper/paper.tex, paper/facts.md, paper/notice.tex, paper/POSTING.md, paper/pdflatex.log, paper/package-files.md + D, citations-final.md (if present in paper)
    writes: report.md + RELEASE-BLOCKED.md and posting banner (on failure, in paper folder)
    requires: current paper and packaged TeX and PDF exist; paper assembly matches outside the process account and converted body passes content check
    ensures: parsed verdict passes gate_accepts; failure records a release block and posting banner, passing check clears an existing block; no undeclared job-folder changes during the worker call
    aims: compare mathematical claims and formulas, notice, citation counts and scope, verification status and disclosures against the assembly and facts; locate each discrepancy and check ledger locations
    judged_by: paperfix (repairable findings), papercheck (once after repair)
    on_fail: stop or trigger paperfix for repairable comparison findings
    body: tasks/papercheck.md
```

A compiled paper can still change the meaning of a formula or make an unsupported claim in the abstract. This pass compares the package to the exposition and checks its verification and citation claims against the run record. It locates the discrepancies for a possible repair.

### Paper repair

```text
intelligent def paperfix(result: Paper, draft: Assembly, facts: RunFacts,
                         ledger: CitationLedger | None, comparison: Report) -> Paper:
    """Return a repaired and rechecked posting package."""
    level: deep
    tools: read, write
    reads: paper/facts.md, paper/notice.tex, paper/disclosures.md, paper/paper-preamble.tex, paper/posting-skeleton.md, papercheck/report.md + D, previous-paper-assembly.md, previous-title.md, previous-abstract.md, previous-POSTING.md, previous-paper.tex, citations-final.md (if present in paper)
    writes: title.md, abstract.md, POSTING.md, paper.tex, paper.pdf, package-files.md, package/paper.tex, package/paper.pdf + paper-assembly.md, pdflatex.log, package/citations-final.md (if staged)
    requires: papercheck failed its comparison; every non-minor finding has explicit locations inside editable regions
    ensures: paper's staged-input, protected-body, front-matter, notice, conversion, lint, compilation and package checks; runner copies successful repairs to paper and runs papercheck once
    aims: correct flagged title, abstract, process account or handoff fields; preserve unaffected text and theorem conditions; keep the disclosures, citation counts and verification status grounded in the run record
    judged_by: papercheck
    on_fail: retry(1, with the error) for front-matter validation only; warn for identifier and optional-material advisories; stop on other failures or failed retry or recheck
    body: tasks/paperfix.md
```

A discrepancy confined to the front matter or process account can be fixed while keeping the proof intact. The repair uses the comparison's locations to correct the claim. A second comparison checks that the correction still agrees with the exposition and the evidence.

## 6. Related formalisms

DSPy composes modules with signatures for inputs and outputs and compiles the resulting program against a metric. [Khattab et al., DSPy, ICLR 2024](https://proceedings.iclr.cc/paper_files/paper/2024/file/f1cf02ce09757f57c3b93c0db83181e0-Paper-Conference.pdf)

Schlag et al. embed model calls in a program that specifies the procedure. [Schlag et al., Large Language Model Programs, 2023](https://arxiv.org/abs/2305.05364)

LMQL combines prompts with scripted control flow and constraints on generated output. [Beurer-Kellner, Fischer and Vechev, Prompting Is Programming, PLDI 2023](https://arxiv.org/abs/2212.06094)

Magentic uses Python decorators to bind arguments into a prompt template and read the response as the declared return type. [Magentic documentation, Chat Prompting](https://magentic.dev/chat-prompting/)

Here a function call runs an agent with explicit tool permissions and staged files. The contract separates postconditions the runner checks from mathematical and editorial aims later calls judge.

## Appendix: runner details

### Scheduling, staging, and resume

- `Pipeline.run` locks each live run by target and work directory. `Pipeline.run_batches` follows `BATCHES`. A selective run takes the inputs of omitted jobs from their expected locations. A dry run plans jobs and revisions without running workers. `Config.folder` and `Config.job_folders` name job directories by target, step, gate round where applicable, and panel member where applicable.
- `Pipeline.job`, `Pipeline.inline_inputs`, and `Pipeline.stage` bind parameters into the prompt, prepare any generated inputs, and copy inputs into the job workspace. A card name with underscores maps to the registry key with hyphens. In `reads`, a registered `source/path` is staged by basename. The entries after `+` are additional staged inputs. An archive path in the signature can be passed directly to the prompt. In `writes`, `|` joins alternatives and `+` adds outputs outside the registry. In `body`, `|` lists alternative prompts. `D` stands for the selected assembly's basename and `V` for the new `assembled-vN.md`.
- `Pipeline.job` and `Pipeline.stage` implement `requires: common`. The prompt must render and the staged inputs must exist. `Pipeline.check_blind_path` rejects overlaps with the answer key outside grading, and `Pipeline.check_write_path` protects the archive and key from writes. Reruns clean old managed inputs and outputs in the reused job directory. The build works in the tool directory.
- `Pipeline.run_job`, `Pipeline.existing`, and `output_exists` implement `ensures: common`. A successful job exits successfully and produces each required output. `slices/` and `statements/` are directories. The runner checks for nonblank text in `report.md`, `citation-check.md`, `citations-final.md`, `gatefix-log.md`, `paper.tex`, and `POSTING.md`. A warning lets the job finish. A stop leaves it incomplete.
- `Config.settings` resolves the registry level through the models file. Panel members have their own settings, and target overrides can change the step or member settings. `Pipeline.run_jobs` runs the batch in parallel when it has multiple jobs. In `model_backends`, `run_command` sets a 5,400-second worker timeout and `run_template` passes the write and web flags to the configured command. The template command is responsible for network limits and sandboxing. The runner takes a before-and-after snapshot of each read-only job folder on every backend, hashing file contents and checking entry types, modes and link targets. Declared outputs and the backend log and reply files are allowed. Any other net difference fails the step. The snapshots cover the job folder and compare only its state at the two boundaries.
- The target option `contract_cards` is false if absent. `--contract-cards` and `--no-contract-cards` override it. When enabled, the runner prepends the card's `ensures`, `aims`, and `judged_by` to the task for steps that create or edit material. Read-only reviews and the initial citation check use the same prompt in both modes. For `gatefix`, `revise`, and `citefinal`, it also includes the aims of `writer`, `why`, and `strategy`. The runner and the consistency test share the parser in `algorithm_cards.py`. The flag is part of the step fingerprint and appears in the step manifest and both cost summaries.
- `Pipeline.skipped` reuses a successful job with the required outputs, no incomplete marker, and a matching `Pipeline.fingerprint` over the staged inputs, rendered prompt, and worker settings. Build, gatefix, and final citations also check their stage-specific reuse conditions. `Pipeline.run_jobs`, `Pipeline.stale_steps`, and `Pipeline.mark_stale` invalidate dependent jobs when their inputs are rerun.
- `Pipeline.assembly` chooses the highest numbered completed preceding revision. Ties go to the later step. It falls back to `findAsm` for the writer's assembly. `lit` and `v7` always use that writer's assembly. `Pipeline.job` numbers the next revision one above its input, with a step-specific minimum for runs that omit prior revisions.

### Understanding and the source route

- `Pipeline.main_statement` uses a configured statement file if provided. Declaration lookup prefers a qualified match to a short-name match, and an ambiguous match requires an explicit file. `Pipeline.root_check_facts` and `Pipeline.root_axioms` interpret the copied build and the raw axiom diagnostic recorded in `PROVENANCE.md` and `root-axioms.log`.
- `Pipeline.run_batches` first prepares the route when it reaches a selected route reader. `Pipeline.prepare_route` calls `lean_route.build_route`, which can reuse a matching checkpoint or archive graph. `lean_route.search_route` follows reverse references using resolved links first and short-name fallback links if needed. It returns a candidate chain and proposed sources or remaining assumptions for its inputs. The source scan has a 600-second budget. On timeout the runner supplies the timeout record in place of the route file.

### Literature, drafting, and assembly

- `Pipeline.inline_inputs` builds the literature excerpt by matching lines of the writer's assembly and preserving their line numbers. The literature worker uses these to locate the existing claims.
- `Config.__init__` sets separate scope and supply depth limits, each five by default. The prompts ask the worker to stop when there is no unopened proof needed to explain the mechanism, when the next level would add more than ten times the Lean lines already read, or at the depth limit. The worker records its decision at each level.
- `check_writer_trace` parses the writer's JSON, resolves each referenced file under `drafts/`, and looks up reasons by slice and either zero-based or one-based position. Strategy positions are one-based. Unmatched reasons are warnings. The brief asks the writer to give exact text and locations for every required reason.
- `Pipeline.preservation_warnings` requires parseable, nonblank reports and a nonblank assembly. It warns about incomplete report data and checks any declaration references against Lean source names. For v7, scope, supply, skeleton and chase, the runner applies the exact anchors in assembly-edits.json and preserves every line outside explicit replacements. The advisory comparison also checks older assemblies. The runner records these warnings in the step manifest and pipeline log. Placement and the meaning of added or edited text remain worker checks.

### Audit, review, revision, and checks before the gate

- `Pipeline.run_job` saves audit replies as reports. `Pipeline.save_review` parses the reply from each referee and saves the findings, central ideas, and report text. `Pipeline.job` gives the reviser all configured referee reports.
- `unlogged_edits` compares the revision with its edit log in input order. `Pipeline.run_job` warns if the log misses a change. `Pipeline.lint_job_outputs` also warns about route wording and labelled optional material.
- `Pipeline.run_batches` schedules the initial citation check and second audit in that order on the same draft. `Pipeline.job` reuses the first audit's prompt for the second audit. `Pipeline.check_gatefix_reports` checks that the two reports are fresh for the original gate draft and that the referee reports are fresh for the draft being fixed. `check_initial_citations` validates the report heading, table header (including historical labels), separator, rows and closing counts at completion. A missing or invalid ledger gets one retry with the validation error. `reported_counts` reads the validated counts later for the paper.

### Gate loop and release fixes

- `Pipeline.run_gate_loop` allows two fixes by default. The review limit is one more than the fix budget. Starting at `gatefix` in the loop requires a fresh cached first panel and applies a fix if the budget permits, even after an accepting panel. `Pipeline.run_batches` can also schedule a standalone historical gatefix using unnumbered reports when there is no round-one directory or saved loop status.
- `Pipeline.gate_recheck_findings` uses a full review on the first round, when `full_review_every_round` is set, or when a rejecting referee has no trackable finding. Otherwise it passes the open findings and the draft diff to the recheck. `gate_assessment` ignores fenced examples and gives repeated finding IDs suffixes. Missing dispositions remain open, and the less favourable disposition wins when rows conflict. The parser defers new presentation findings marked `Scope: UNCHANGED` during rechecks.
- `Pipeline.gate_panels` reads the reports by round, and `Pipeline.run_gate_loop` records the worst member verdict. `gate_accepts` requires every member to report `PASS` or `PASS WITH FIXES` with only minor findings. For `PASS WITH FIXES` it requires at least one such finding. `gate_verdict` accepts verdicts with prefixes or formatting as well as bare verdicts. `MATH-ERROR` stops the loop.
- `optional_material_counts` counts labelled optional material against the draft excluding references. `Pipeline.lint_job_outputs` warns above 15%, and `optional_material_finding` adds a gate blocker or fails paper preflight above 20%. The gate prompt also asks the referees to count unlabelled optional material and report a blocker above about 15%.
- `Pipeline.run_gate_loop` with `--continue-on-gate-fail` can apply one unchecked fix within the budget on `FAIL` when there is no `MATH-FIX`, optional-material blocker, or internal run-file citation. A gate-only run with fixes still configured can finish as `needs-fixes` or `overridden`. At the cap, `max-rounds` permits downstream measurement on the last reviewed draft. `Pipeline.check_release_gate` requires the override for paper production with an unaccepted gate, and `gate_disclosure` supplies the unresolved-findings disclosure.
- `gatefix_length_diff` uses a 25% word-loss cap by default. The first fix compares whole drafts excluding references. Later fixes compare the statement and proof cumulatively with the first fix's output. `gatefix_sentence_diff` also limits sentence changes to 15% on later fixes. `Pipeline.run_job` saves a guard diff and retries once. It can resume the retry if the saved round, fingerprint, and diff still match.
- `removed_idea_sentences` flags sentences removed outside the references if they have idea markers, confirmed quotations, or fetched URLs from confirmed citations. It matches content because the ledger's line numbers refer to the original gate draft. `Pipeline.run_job` writes the advisory even if nothing matched, and `Pipeline.job` asks the next referee round to check any flagged loss. It also tells the fixer where to find saved provenance-lint reports.

### Final citations

- `check_final_citations` accepts the current section-based ledger and the legacy line-based ledger. It validates locations, status counts, fetched URLs for positive outcomes, and coverage of all external URLs left in the draft by nonremoved rows. `logged_web_hosts` corroborates hosts from the worker log. A missing host can mark a row as unverified by log when other hosts appear. The prompt asks the worker to check the cited passage itself.
- `Pipeline.run_job` retries a missing or invalid final citation output once with the error. The runner cleans prose after validation, keeps the uncleaned version for the citation diff when it changed, and applies the same cleanup after any reverts. `Pipeline.run_batches` retains the outputs and saves paper facts when citations remain unconfirmed. Paper generation then requires `--allow-unconfirmed-citations`.
- `Pipeline.run_citefinal_recheck` compares the gated input with the completed citation revision using a paragraph diff with sentence excerpts. The read-only workers receive the diff, `units4.json`, and `citations-final.md`. The gate panel is the default unless `panels.citefinal-recheck` is set. Unchanged text records a skip. On rejection the runner matches findings' quoted excerpts to changed paragraphs and restores their gated versions. If a quote cannot be matched, a report is unusable, or the paragraph alignment cannot safely apply a targeted revert, the runner restores the gated body and keeps a separable final reference list when available. The step manifest records the checked assembly and `recheck-reverts.md` as outputs. Grading uses the checked assembly and full grade also fingerprints the revert log. Credits prepends the notice and target provenance to a separate release copy for paper.

### Grading

- `Pipeline.run_batches` runs each grading form when selected. It checks the release gate before full grading. A saved paper block also blocks either form unless `papercheck` is selected. `Pipeline.job` stages reference sources for full grading and includes the scope trace if available. The selected-key job requires a configured list of insights and may open Lean directly at locations from the trace.
- `Pipeline.remove_staged_keys` removes temporary key files at live-run startup and in `Pipeline.run_job` on success or failure. Grading writes reports and leaves the draft and gate verdict as they were.

### Paper and posting

- `Config.__init__` adds comparison and repair when the target configuration selects `paper`. An explicit step selection can omit them. `Pipeline.run_batches` adds `papercheck` when `paperfix` is selected. An existing release block prevents a new paper run unless `papercheck` is selected.
- `Pipeline.paper_facts` collects the run evidence. `Pipeline.check_paper_inputs` checks provenance, internal citations, optional material, and unexpected root axioms. `paper_front_matter` and `check_paper_assembly` validate the front matter and limit changes to the assembly's process account. `render_release_paper` inserts the owner notice and converts the body. A citation-only cluster originally following a complete sentence becomes its own paragraph. Inline citations and descriptive link labels retain their original locations and wording. `verify_paper_conversion` checks the converted content and source paragraph boundaries.
- `_compile_paper` compiles an 11-point `amsart` manuscript in three passes with a 300-second timeout per pass. It rejects flagged glue or longtable diagnostics and final-pass overfull boxes wider than 10 points. `Pipeline.package_paper` collects the upload files.
- `Pipeline.run_papercheck` records a release block and marks the posting text if comparison fails. `repairable_paper_findings` requires explicit locations in editable regions for every non-minor finding. `Pipeline.run_paperfix` keeps the original blocked package if rendering or compilation fails. It installs a successful repair and runs comparison once more. A passing comparison clears the block. The owner decides whether to post.
