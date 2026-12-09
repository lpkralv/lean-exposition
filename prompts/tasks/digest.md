# Task: key-insights digest (blind)

Work only in the current folder; read only the files here (why5-a.json: reasons for the proof's form found from the Lean proofs, with importance, type and evidence lines; strategy.json: strategy-level decisions with where the obvious approach breaks; units4.json: the packaged Lean with the dependency structure, dominator data and source lengths; related-work.md: the literature context with fetched sources). No other path, no web. Do the work yourself.

Write digest.md: the key insights of this proof for an expert who wants to know what makes it work, in at most about 1,500 words. Steps:
1. Cluster the reasons and strategy decisions into ideas (one idea may span several slices).
2. Rank ideas by how much the proof's design depends on them: strategy decisions first (an idea without which the strategy fails outranks a technical estimate, however long its Lean), then importance scores; use dominated source lines only to break ties. Keep the top 10 at most; say how you ranked.
3. For each idea: the obvious approach and where it fails (with the number where known); the move that replaces it; a one-line heuristic labelled "Heuristic:"; the Lean declarations where it lives; and its status against related-work.md: "earlier version in the literature" (cite it), "not found in the literature checked", or "cannot tell"; never "new".
Every claim must trace to a reason or decision in the inputs; anything uncertain becomes a question. Also write digest.json (rank, idea, obvious_approach, where_it_fails, move, heuristic, lean_names, status, source_refs). Final message: the ranked list, one line each.

Each item must stand alone: define every object and constant it uses, state the classical inputs with sources, give the obvious approach and where it fails with the number, the move, a labelled heuristic, the Lean declarations. Put the central move first.
