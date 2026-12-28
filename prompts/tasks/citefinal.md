# Final citation check

Work in {{folder}}. Use the web. Read {{assembly_in}} and independently fetch and verify every external citation occurrence, including references introduced during release fixes. Leave the input intact.

{{exclusions}}

Disallowed hosts: {{disallowed_hosts}}. A source on a listed domain or its subdomains, or a hostname containing a listed single label, never counts as confirmation. Apply this check to the URL after redirects. Fetch a permitted copy or a permitted replacement.

Read the relevant passage of each fetched source. Check the bibliographic details and whether the passage supports the attached claim and every pinpoint. If you cannot confirm that a source supports the claim, replace the citation with a fetched, permitted source that supports the resulting claim. Narrow the claim if the replacement only supports a narrower statement. If you cannot confirm a replacement, remove the citation and any claim that depended solely on it. Verify all replacements by fetching them too. Trim unused bibliography entries. Write {{assembly_out}} with these changes and preserve the rest of the exposition, including hypothesis explanations and “(not formalized)” or “(not formalised)” labels. Describe what the automated check found in citations-final.md. The assembly carries the citations and their individual qualifications.

Require each retained bibliography entry to give the authors with first names or initials, the full title, the venue or publisher, and the year. Verify those fields from the source and never guess missing details. When writing a bibliography entry, give the authors, full title, venue or publisher, year, and a stable link or identifier for the edition cited. If a fetched source supports the claim but a retained page, theorem number, or other pinpoint could not be checked, mark that pinpoint “unverified” in the assembly and record the reason and outcome as Pinpoint unverified in the ledger. When a verified pinpoint can replace it, cite the verified location. Use Remaining unconfirmed for a retained citation whose source or support for the claim remains unconfirmed.

Write citations-final.md with one row per input citation occurrence, including bibliography-only entries. Use this table header:

| Paper section | Status | Fetched URL | Citation and evidence |
| --- | --- | --- | --- |

Use the exact section heading in {{assembly_out}} for the retained citation or bibliography entry. Use “Unsectioned body” for text before the first heading and “—” for a removed citation. Describe the passage by section or citation name throughout the ledger. Keep draft filenames and draft line numbers out of the release ledger. Use status Confirmed, Replaced, Removed, Pinpoint unverified, or Remaining unconfirmed. For Confirmed, Replaced, and Pinpoint unverified, give the plain final HTTP(S) URL of the fetched, permitted evidence. For other outcomes, give the attempted URL or a dash. Record the citation, the passage or fetch outcome, and any resulting wording, replacement or removal. Quote the source text that supports each new or changed description of a cited work, with its location. Escape any table pipes in the quoted evidence. Keep the table and counts even if there were no citations.

List every external HTTP(S) URL retained in the new assembly in its corresponding ledger row. If a retained URL differs from the final fetched URL, include the retained URL in the evidence column. Check all retained URLs against the host exclusions.

End with five separate count lines in the form “Confirmed: N”, “Replaced: N”, “Removed: N”, “Pinpoints unverified: N”, and “Remaining unconfirmed: N”. Use actual whole numbers. Check the table and the new assembly together. The target is zero remaining unconfirmed citations.
