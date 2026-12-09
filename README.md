# Lean exposition

Plan, draft and review a Markdown explanation of a Lean 4 theorem. Start with the [installation and workflow guide](docs/GUIDE.md) and the [triangular-number fixture](pipeline/fixtures/triangular/README.md).

The six expositions of Claude's VP ≠ VNP proof in the series were generated with lean-exposition.

## Install in Claude Code

```text
/plugin marketplace add https://github.com/lpkralv/lean-exposition
/plugin install lean-exposition@lean-exposition-local
```

The plugin provides three skills:

- `explain` plans and drafts an exposition from a theorem in a local Lean project.
- `review` freezes the manuscript and collects independent reader reports.
- `package` exports a reading copy or an owner-approved release.

Lean exposition is distributed under the [MIT license](LICENSE).

## Compare candidate roots

Pass a local release index when planning a candidate.

```sh
bin/lean-exposition plan --project /path/to/project --root Example.tri_twice \
  --coverage-index /path/to/releases.json
```

Each plan saves `build/coverage.json` and `build/comparison.json`. The coverage manifest lists every declaration in the full folded cone, including members of folded groups. Each declaration retains its module, project-relative file and indexed line span. Spans are one-based and inclusive. A null span contributes to the missing-range count. The total counts distinct indexed lines in each file.

Save a copy of the coverage manifest with each released account. The local index resolves manifest paths relative to itself. For example:

```json
{
  "version": 1,
  "releases": [
    {
      "manifest": "product-step/coverage.json",
      "exposition": "The product step",
      "url": "https://example.org/product-step",
      "propositions": "Proposition 2"
    }
  ]
}
```

Shared lines count the intersection with the union of all the released cones. New lines count the rest of the indexed candidate. An explicitly empty collection has zero shared lines. With no index, a missing manifest, or an unknown or differing Git commit or project subdirectory, overlap is unknown. Edited or untracked indexed source files have an unknown revision. Rebuild earlier roots at a common revision to compare them. To compare several saved candidates without building again, run:

```sh
python3 pipeline/root_coverage.py first/coverage.json second/coverage.json --coverage-index releases.json
```

The `suggested_interfaces` array contains target-config fields for each released theorem found inside the candidate cone on the same revision. To use one with the legacy runner, copy its fields into a `[[interfaces]]` table in the target TOML. The runner verifies the statement before pruning its proof. Planning with an index measures the full cone.

