# Triangular numbers

Run `lake build` in this directory to compile the two modules. The project
uses Lean core and has no package dependencies. In `Example.lean`,
`Example.tri_twice` proves `2 * tri n = n * (n + 1)` by induction.
The inductive step uses `Example.product_step` from `Example/Basic.lean`.

From this fixture directory, build and check the theorem using an empty run directory:

```sh
python3 ../../build_and_plan.py --project . --module Example --root Example.tri_twice \
    --out-dir /path/to/run --checked-release
```

The builder reads declarative Lake TOML, uses the pinned toolchain to resolve
imports, and writes a fresh Lake project under the run directory. For ordinary
cached dependencies it reads the lock file and uses the packages' compiled
libraries. Custom Lake build settings require separate support. Use
`--source-root` to specify a shared module source directory and `--cache-dir`
to choose where the toolchain-specific extractor is built.

## Run artifacts

- The build copy under `project/` records source paths and import-closure line counts in
  `PROVENANCE.md`, build and axiom commands with exit statuses, a separate
  build log, and Lean's raw output for `#print axioms Example.tri_twice` in
  `root-axioms.log`.
- Pass A writes its extraction under `extracted/`. It produces `nodes.jsonl`, `edges.jsonl`, `explicit_edges.jsonl`,
  `graph.sqlite`, and `report.md`. The project-local cone includes
  `Example.tri_twice`, `Example.tri`, and `Example.product_step`. It excludes
  `Example.unrelated` even though that declaration shares the helper's module.
- Under `planner/`, the planner produces `units4.json`, `plan4.md`, `spine.json`, proof slices
  in `slices/`, the root statement and `statements/premises.lean.txt` in
  `statements/`, and `oplog.sqlite` with exactly one row per folded cone node
  and no other nodes in its operation log.

The checked-release option checks the selected root's Lean evidence. Replacing
the helper's proof with `sorry` still builds, but the root's axiom log then
reports `sorryAx` and the command exits unsuccessfully.
