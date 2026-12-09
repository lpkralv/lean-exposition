"""Template backend for the Markdown acceptance test. All content is local."""

import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src/engine"))
from run_pipeline import REVIEW_STEPS, REVISIONS, STEPS
from test_run_pipeline import EMPTY_CITATION_LEDGER, initial_ledger

step, reply = sys.argv[1:]
root = "Example.tri_twice"
proof = "# Twice the triangular sum\n\nThe new summand contributes twice the new index.\n"

if step == "release-citations":
    from run_pipeline import external_urls
    lines = Path("manuscript.md").read_text().splitlines()
    Path(reply).write_text(json.dumps([dict(checked=url, line=i, passage=url, url=url, quote="",
                                           status="UNVERIFIABLE", reason="Offline fixture")
                                      for i, line in enumerate(lines, 1) for url in external_urls(line)]))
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
    previous = Path("assembled.md") if step == "v7" else next(Path("previous").glob("assembled*.md"))
    match = re.search(r"-v(\d+)", previous.name)
    version = max(REVISIONS[step], int(match[1]) + 1 if match else 1)
    Path(f"assembled-v{version}.md").write_bytes(previous.read_bytes())

if step == "writer":
    Path("trace.json").write_text("[]")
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
