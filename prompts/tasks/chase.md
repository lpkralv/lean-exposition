# Task: one-hop citation chasing on a literature search

Work only in the current folder; write chase.md, chase.json and assembly-edits.json. Read lit.md / lit.json (a per-idea literature search for the key ideas of the Lean proof of {{statement}}), digest-v7.md / digest-v7.json, strategy.json and {{assembly_in}} (the exposition). Use the web. Do the work yourself.

{{exclusions}} Skip excluded results and list only their titles.

A per-idea search finds a relevant source, but not always the one the field credits for the technique: the original may be an earlier paper, a different publication by the same author, or the work a survey points to. For each idea and strategy decision whose verdict in lit.md cites a precedent or partial precedent:
1. Backward: open the cited precedent and find which works it credits for that technique (its references, "as in", "following"). For each cited survey or monograph, find the primary source it credits for the technique.
2. Forward, briefly: one search for later work citing the original for the same technique.
3. Fetch every source you cite and record author, title, venue, year, the section or theorem, and URL. Say whether the credited original differs from what lit.md cites, and how (earlier paper, different publication by the same author, different author).
4. Update the exposition's literature lines where the chase changes or adds an attribution: return only those changed lines in assembly-edits.json. List each change with old and new text in chase.md. Use an empty edit array when there are no changes.
chase.json: [{idea, litmd_citation, credited_original, how_found, differs, url, lean_names}]. Use the Lean declaration names from strategy.json or digest-v7.json for lean_names. Use an empty array if no precedent applies. chase.md: per idea, then the change list, then skipped.
Final message: per idea one line (lit.md citation -> credited original, or "no change").
