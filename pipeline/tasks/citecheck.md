# Citation fetch-check

Work in {{folder}}. Use the web to fetch each permitted literature citation in {{assembly_in}}. Do the checks yourself. Read the staged exposition and the sources needed to resolve and verify its citations.

{{exclusions}} For an excluded citation, record “Could not fetch” with the exclusion as the reason. Recommend removing it or marking the claim unverified.

Disallowed hosts: {{disallowed_hosts}}. A fetched source from a listed domain or its subdomains, or a hostname containing a listed single label, never counts as confirmation. Seek a permitted source.

Check author, title, venue, year, and every pinpoint (theorem, lemma, equation, or page). Read the cited passage and compare what it supports with the claim in the exposition. Check repeated citations in context when they support different claims.

Start citation-check.md with the heading `# Citation fetch-check`. Include one table row per citation occurrence. Record the assembly line, short quotation, bibliographic reference, verdict, fetched URL, and corrected wording or recommended removal. Use these verdicts:

- Confirmed. The source supports the claim and its pinpoint.
- Partly. State which part is supported and give a narrower claim or corrected pinpoint.
- Wrong. State what the source says and propose a correction or removal.
- Could not fetch. Record what you tried and recommend marking the pinpoint unverified or removing it.

Use this table, including the header and separator when there are no citation occurrences:

| Line | Quotation | Reference | Verdict | Fetched URL | Correction |
| --- | --- | --- | --- | --- | --- |

Escape pipes inside cells and use a dash for an inapplicable field.

End with four separate count lines in the form "Confirmed: N", "Partly: N", "Wrong: N", and "Could not fetch: N". Use actual whole numbers. Leave the exposition intact.
