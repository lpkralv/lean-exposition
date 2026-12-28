"""Template backend for the Markdown acceptance test. All content is local."""

import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/engine"))
from run_pipeline import EDITS, PRESERVATION_STEPS, REVIEW_STEPS, REVISIONS, STEPS
from test_run_pipeline import EMPTY_CITATION_LEDGER, initial_ledger

step, reply, *named = sys.argv[1:]
root = "Example.tri_twice"
proof = "# Twice the triangular sum\n\nThe new summand contributes twice the new index.\n"

if step == "release-citations":
    from run_pipeline import external_urls
    lines = Path("manuscript.md").read_text().splitlines()
    Path(reply).write_text(json.dumps([dict(checked=url, line=i, passage=url, url=url, quote="",
                                           status="UNVERIFIABLE", reason="Offline fixture")
                                      for i, line in enumerate(lines, 1) for url in external_urls(line)]))
    sys.exit()

if step == "claimcheck":
    items = json.loads(Path("claims.json").read_bytes())
    Path(reply).write_text(json.dumps({"verdicts": [
        dict(id=item["id"], status="supported", evidence="The fixture supports this claim.") for item in items]}))
    sys.exit()

if step in REVIEW_STEPS:
    response = "PASS\nThe proof checks out."
    if step == "review":
        response = json.dumps({"findings": [], "heart": [], "markdown": "Stub review."})
    Path(reply).write_text(response)
    sys.exit()

for names in STEPS[step].outputs:
    path = Path(names.split("|")[0])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}" if path.suffix == ".json" else proof)

if step in REVISIONS:
    if step == "v7":
        previous = Path("assembled.md")
    elif named:
        previous = Path(named[0])
    else:
        previous = next(Path("previous").glob("assembled*.md"))
    if step in PRESERVATION_STEPS:
        inserts = {
            "v7": "**The idea in brief.** Use the inductive hypothesis.",
            "scope": "### Scope: what this theorem does not do\n\nThis proves the sum formula.\n\n"
                     "**Role in the whole proof.** The induction proves the formula.",
            "supply": "**Where the hypothesis comes from.** Induction supplies the preceding case.",
            "skeleton": "Induction gives the classical argument.",
        }
        lines = previous.read_text().splitlines()
        edits = [] if step == "chase" else [{"line": len(lines), "after": lines[-1], "insert": inserts[step]}]
        Path(EDITS).write_text(json.dumps(edits))
    else:
        match = re.search(r"-v(\d+)", previous.name)
        version = max(REVISIONS[step], int(match[1]) + 1 if match else 1)
        Path(f"assembled-v{version}.md").write_bytes(previous.read_bytes())

if step == "writer":
    Path("trace.json").write_text("[]")
    with Path("assembled.md").open("a") as draft:
        draft.write("\n**Example.** Start with the sum of the first two positive integers, $1+2=3$. "
                    "After doubling, adding the next term contributes $2\\cdot3=6$, bringing the total "
                    "to $6+6=12$. This is the increment used in the induction.\n")
        task = Path("TASK.md").read_text() if not named and Path("TASK.md").is_file() else ""
        if "a sentence citing a source reports that work" in task:
            draft.write("\n## Notation\n\nA sentence that cites a source reports that work and is outside "
                        "the formal check. Examples and motivation are informal and unmarked.\n\n"
                        "## Sources and checking\n\nAs explained in Notation, reports of other work are "
                        "outside the formal check.\n")
        elif "Reserve † for individual claims" in task:
            draft.write("\n## Notation\n\nA dagger marks claims from other work outside the formal check. "
                        "Examples, illustrations and motivating remarks are informal and outside the checked argument.\n\n"
                        "## Sources and checking\n\nAs explained in Notation, daggers mark source claims outside "
                        "the formal check.\n")
elif step == "strategy":
    Path("strategy.json").write_text(json.dumps({"decisions": [], "hardest_steps": [{
        "step": "Advance the induction", "why_hard": "The new term must be counted twice",
        "model_calculation": "The second partial sum is 1 + 2, which doubles to 6.",
        "survives": "Each new term enters twice", "unexplained": "none",
    }]}))
elif step in {"v7", "chase"}:
    name = "digest-v7" if step == "v7" else step
    Path(f"{name}.json").write_text(json.dumps([{"lean_names": [root]}]))
elif step in {"scope", "supply"}:
    field = "consumers" if step == "scope" else "suppliers"
    Path(f"{step}.json").write_text(json.dumps({field: [{"name": root}], "variants": [], "conditions": []}))
    levels = "scope-levels.json" if step == "scope" else "levels.json"
    level = {"level": 1, "declarations_opened": [root], "closure_lines_added": 11,
             "unopened_dependencies": [], "rule_says": "stop"}
    Path(levels).write_text(json.dumps([level]))
elif step == "skeleton":
    Path("skeleton.md").write_text(f"Units: {root}\n")
elif step == "citecheck":
    Path("citation-check.md").write_text(initial_ledger())
elif step == "citefinal":
    Path("citations-final.md").write_text(EMPTY_CITATION_LEDGER)
