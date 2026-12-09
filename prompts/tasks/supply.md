# Task: where the root's hypothesis comes from

Work in the current folder; write supply.md, supply.json, levels.json and {{assembly_out}} here. You may read the files here and Lean source files under {{archive_path}} (read-only; open only .lean files there). Open no other path, no web. Do not run lake, lean or any script in the archive. Do it yourself; do not spawn agents.

{{exclusions}}

{{assembly_in}} is an exposition of the Lean theorem {{root}}. Its "Scope: what this theorem does not do" paragraph (from scope.md, scope.json) says how later code uses the root. An expert also needs to know where the root's hypothesis comes from: how the archive establishes what the root assumes. Work from the Lean:
1. Quote the root's hypothesis from the Lean. Find the declarations that prove an instance of it, or of an equivalent form named in scope.json, for the instances the archive actually uses on the route to its main results. Open those proofs at level 1, then open dependency proofs one level at a time. The maximum depth is {{supply_max_levels}}.
   After each level, list every unopened declaration the paragraph relies on. Mark each as "mechanism" if the explanation of how the hypothesis is established would be incomplete without it, or "supporting fact" if it is a standard estimate, definition or citable result. Continue while any mechanism item remains. Stop at the first level where no mechanism item remains, the next level would add more than ten times the total closure lines read so far, or the hard cap is reached. Record the decision at each level and state why you stopped.
2. For each supplier: its statement in plain mathematics; the mechanism: which argument yields the hypothesis, how it meets each quantifier and parameter constraint, and which inputs it consumes; and what it leaves to deeper code (name the declaration, mark "not traced").
3. Write supply.md: one paragraph of four to eight sentences for the exposition, headed "Where the hypothesis comes from", explaining in plain mathematics how the archive produces the root's hypothesis based on the levels you traced. Mark what you could not trace as "not traced". Then a table of the suppliers with file:line.
4. Insert the paragraph into {{assembly_in}} right after the Scope paragraph, before the next section heading; change nothing else. Output {{assembly_out}} and check by script that every line of {{assembly_in}} survives.
supply.json: suppliers [{name, file, line, statement, mechanism, inputs, left_to_deeper}].
levels.json: [{level, declarations_opened, closure_lines_added, unopened_dependencies: [{name, file, line, role: "mechanism" | "supporting fact", why}], rule_says: "continue" | "stop"}].
Final message: the paragraph, the supplier table, and why the trace stopped.
