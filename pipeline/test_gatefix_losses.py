from collections import defaultdict

import run_pipeline as pipeline




def test_gatefix_flags_weakened_clause_beside_a_targeted_quote():
    old = (
        r"Disjointness supplies a usable index, hence $\ell\ne g_i$ for irreducibility."
        "\n\nThe endpoint is strict.\n\nThe base is prime.\n\nThe bound pays for the search.\n"
    )
    edited = (
        "The bound pays for the search.\n\n"
        "Disjointness supplies a usable index.\n\nThe endpoint is strict.\n\nThe base is prime.\n"
    )
    findings = {"r1/referee/G1": [["Draft lines: 1", "Draft sentence: Disjointness supplies a usable index"]]}
    items = pipeline.gatefix_losses(old, edited, findings)
    assert [(item.sentence, item.dropped) for item in items if not item.reason] == [
        (old.splitlines()[0], ("hence", r"math:\ell", r"math:\ne", "math:g_i", "irreducibility"))
    ]
    assert [(item.sentence, item.reason) for item in items if item.reason] == [
        ("The bound pays for the search.", "present elsewhere")
    ]


def test_loss_triage_filters_sections_and_line_ranges_targeted_for_cuts(tmp_path):
    opening = "The factorization forces $x>0$."
    nested = "Hence $x$ lies in the positive component."
    ranged = "The gap forces $x>1$."
    kept = "Thus $x$ is a unit."
    old = (f"## Optional estimates\n\n{opening}\n\n### Details\n\n{nested}\n\n"
           f"## Proof\n\n{ranged}\n\n{kept}\n")
    path = tmp_path / "gate/referee/report.md"
    path.parent.mkdir(parents=True)
    path.write_text("FAIL\n"
                    "Finding G1: BLOCKING — Condense the Optional estimates section to a cross-reference.\n"
                    "Finding G2: BLOCKING\n"
                    f"Draft sentence: {ranged[:7]}\n"
                    "Cut the digression on draft line 11.\n")
    evidence = defaultdict(list)
    citations = pipeline.gatefix_citations(tmp_path, 1, include_quotes=True, evidence=evidence)
    groups = pipeline.triage_gatefix_losses(old, "", citations, evidence)
    assert [item.sentence for item in groups["Repair"].values()] == [kept]
    assert [(item.sentence, item.reason.rsplit(" ", 1)[-1]) for item in groups["Filtered"].values()] == [
        (opening, "r1/referee/G1"), (nested, "r1/referee/G1"), (ranged, "r1/referee/G2"),
    ]


def test_loss_triage_makes_padding_and_broad_finding_overlap_advisory():
    padding = "This overview is included because some readers enjoy a recap."
    broad = "The generator comparison gives $x>0$."
    heading_overlap = "Thus $r$ is absent."
    proof = "The factorization forces $y>1$."
    old = (f"## Proof\n\n{padding}\n\n{broad}\n\n{proof}\n\n"
           f"## Generator comparison\n\n{heading_overlap}\n")
    ref = "r1/referee/G1"
    groups = pipeline.triage_gatefix_losses(old, "", {ref: []}, {
        ref: ["The draft is too long, especially the generator comparison."]
    })
    assert [item.sentence for item in groups["Repair"].values()] == [proof]
    assert [(item.sentence, item.reason) for item in groups["Advisory"].values()] == [
        (padding, "no mathematical link"),
        (broad, f"overlaps broad cut finding {ref}"),
        (heading_overlap, f"overlaps broad cut finding {ref}"),
    ]


def test_loss_triage_caps_repairs_by_substantive_token_loss():
    old = "\n\n".join("Hence $x>0$ " + " ".join(["strictly"] * n) + "." for n in range(1, 15))
    groups = pipeline.triage_gatefix_losses(old, "", {}, {})
    assert list(groups["Repair"]) == list(range(14, 2, -1))
    assert list(groups["Advisory"]) == [1, 2]
    assert {item.reason for item in groups["Advisory"].values()} == {"outside the 12-item repair limit"}
