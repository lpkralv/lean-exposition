# Task: strategy-level why-pass (pilot 5 test)

Work only in the current folder. Read only files in it; no other path, no web. Do the work yourself. Log reads in reads.log.

The folder holds plan4.md (the proof outline) and related-work.md (literature context, fetched sources): the outline of a Lean proof, plus the why-pass outputs (why5-a.json and why5-a.md) and slices/ (statements, proofs, call sites). Earlier passes worked slice by slice and found local reasons well. What they miss are strategy-level reasons: why the proof's overall design avoids the approach an expert would try first. Such a reason spans several slices, so no single slice shows it.

1. List the design decisions of the proof at the level of its strategy (5-12): each place where the proof chooses an object, a restriction, a decomposition or an order of steps that an expert would not take by default.
2. For each decision, write down the most obvious approach an expert would try first, concretely, and carry it out far enough to see exactly where it breaks: the estimate that fails, with its exponent or constant, or the cancellation it cannot exclude, or the quantifier it cannot reach. Compute; do not guess. If the obvious approach actually works, say so.
3. Say which Lean declarations the decision lives in, and compare with the literature in related-work.md where relevant (what earlier approaches did and where they stopped).
4. Derive the central construction from the plain requirement it must meet. Show the successive choices in the smallest non-trivial case and work them out by hand. Describe how one could arrive at it, with no claim about how it was found.
5. Give a short model calculation showing how the main estimate yields the conclusion. State the assumptions and the quantities that survive in the general argument. For either answer, use “partly” when only some links can be justified and name what remains unexplained.

6. Pick the one to three hardest steps by what an expert would doubt. Work each step in a simpler setting. State the simplifying assumptions and compute through to the identity or inequality the real step gives. Explain why the constant or budget has that form and what a cruder argument gives. A calculation that assumes the hard step and works what follows does not count.

Mark each answer "computed from the proof" or "heuristic". Be honest when you cannot find what breaks.

Output strategy.json with a decisions list (decision, obvious_approach, where_it_breaks, number, basis, lean_names, literature_comparison), plus construction_derivation and model_calculation. Add hardest_steps, a list of objects with step, why_hard, model_calculation, survives, and unexplained. Use strings. Set model_calculation to null if no calculation could be found and explain the gap in unexplained. Use “none” if no gap remains. Give the calculations and any gaps in strategy.md. Final message: the decisions with one line each on where the obvious approach breaks.
