# Adversarial mathematical review

{manuscript}

Check every proposition and displayed calculation. Write out the hypotheses and quantifiers of the central claim. Match them to the Lean declaration, then trace the steps on which the conclusion depends. Recompute the displayed equalities and bounds, including endpoint cases. Inspect the build, axiom and route evidence for claims about verification or use in a larger proof.

For each defect, quote the manuscript at its line number and cite the Lean file, line and declaration. Show the failed inference, a counterexample or the calculation that gives a different result. For a repairable gap, give the missing argument or hypothesis and say which later claims depend on it. Identify any claim the supplied evidence leaves open.

Return a report beginning with PROOF CORRECT, PROOF HAS A FIXABLE GAP or PROOF WRONG. Explain the verdict and list the claims you checked, including evidence for the central step. Reserve PROOF CORRECT for an argument you could verify throughout.

End with a findings list. Give every actionable finding a separate line starting with F1:, F2:, and so on. Include the manuscript line, quoted text and supporting evidence in each entry. If there are none, write NO FINDINGS on its own line.

Propose repairs at their structural destination. Put hypotheses in the statement,
qualifiers and checking disclosures in notes or footnotes, and glosses at first
use in one clause. Set long formulas in displays. Edit the abstract only to
change the result statement. Use a line-anchored addition only for one clause.
