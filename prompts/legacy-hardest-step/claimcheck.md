# Check claims introduced by the rewrite

Read the numbered manuscript.md, claims.json and the staged evidence. Use no web. Use each item's lines to read it in context. Recompute numbers and test universal claims on small cases. Check bounds against exact values, index ranges and hypotheses, factors against their squares, and necessity or uniqueness against sufficiency. Check the scope of literature claims against the cited evidence.

Return a JSON object with a verdicts array. Give each ID one row with id, status and evidence. Use supported, false, unsupported, or no claim. Give the source, computation or counterexample, or identify the missing support. If an item makes several claims, assess each in evidence and use the least favorable applicable status.
