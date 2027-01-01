# The example

[Example.tri_twice](Example.lean) proves that twice the sum of the first
*n* positive integers is *n*(*n* + 1). The Lean project uses the toolchain pinned
in `lean-toolchain` and has no package dependencies.

## Check the installation without spending model calls

From the example directory, run the following command. It builds the local project and stops at a plan. Keep its run ID separate from the live walkthrough below.

```sh
lean-exposition plan --project . --root Example.tri_twice --profile mixed --backend claude --call-cap 0
```

In a clean macOS installation of version 1.0.0, this found the theorem on line 5 of `Example.lean`, counted three project declarations and recorded zero provider attempts. The forecast started at 22 drafting calls, with the upper end depending on repairs. It listed eight first-round readers for a separate mixed review. These figures are estimates. Planning did not generate a manuscript.

Stop here to keep usage at zero. The remaining steps show how to run a live draft and a separate review. They use real provider allowances. Use the same state directory throughout.

## 1. Open the project

Follow the setup steps in the [user guide for installation and use](../../docs/GUIDE.md#install). Choose Claude
Code or Codex and start it in `examples/triangular/`. The session should open
in the directory with `lakefile.toml` and `Example.lean`. Use this directory
for the whole walkthrough.

**From a terminal.** With `PLUGIN_DIR` set as in the user guide, use
one shell for steps 1 through 6 and keep it open for step 8. Choose a backend
that `backends` lists as available for the live steps. Use `backend=claude` if
you use Claude.

```sh
cd "$PLUGIN_DIR/examples/triangular"
work_dir="$(mktemp -d "${TMPDIR:-/tmp}/lean-exposition.XXXXXX")"
export LEAN_EXPOSITION_STATE="$work_dir/state"
lean-exposition backends
backend=codex
```

## 2. Ask for an explanation

> Explain the proof of `Example.tri_twice` with lean-exposition. Give me the
> estimate first and wait for my approval.

The `explain` skill plans locally with zero model calls to the configured
providers. Check that it found `tri_twice` in `Example.lean`. The plan counts
three project declarations after grouping generated helpers. The coverage
manifest names `Example.tri_twice`, `Example.tri` and `Example.product_step`.
Save the run ID and directory.

**From a terminal.** Set `run_id` to the printed ID after the plan finishes.

```sh
lean-exposition plan --project . --root Example.tri_twice --backend "$backend"
```

## 3. Read and approve the call estimate

Read which providers receive the staged proof material and how many calls the
plan quotes through the credited draft. Literature stages can search the web.
The plan quotes release review separately. Use `estimate RUN_ID` to see the
full forecast including layout. A total call cap, including retries, is optional and
has no default.

> Go ahead with the draft. Ask me the owner questions before you start
> drafting.

**From a terminal.** Refresh the estimate. To limit calls, add
`--call-cap N` to `run` in step 5.

```sh
lean-exposition estimate "$run_id"
```

## 4. Answer the owner questions

The agent asks who should be able to follow the proof and whether to include
specific credits. It may ask about other choices that affect the text. Decide
what wording the agent can use and where. Read its summary and confirm it.

> Write for students who know induction. Use that audience for drafting,
> review and revision. Omit specific credits.

The agent saves your answers in a private form and makes a new plan that
records them. Check the new run ID and estimate before going ahead.

**From a terminal.** Set `owner` to your name. These commands record the answers
above. Read the new plan's quote and set `run_id` to the new ID.

```sh
form="$work_dir/owner.json"
lean-exposition owner-questions --root Example.tri_twice --form "$form" \
  --question audience --question credits
lean-exposition owner-answer --root Example.tri_twice --form "$form" \
  --owner "$owner" --question audience --wording "Students who know induction" \
  --use draft --use review --use revision
lean-exposition owner-answer --root Example.tri_twice --form "$form" \
  --owner "$owner" --question credits --wording "Omit specific credits" --value omit
lean-exposition plan --project . --root Example.tri_twice --backend "$backend" \
  --owner-decisions "$form"
```

## 5. Read the draft

> Run the plan. Show me the draft, the Lean facts and the
> citation ledger.

Open the credited `assembled.md` at the path the agent gives you. Read the
induction step and check that it explains why adding the next summand gives
the next product. Read the Lean facts and check any citation warnings.
Decide whether the draft is ready for release review.

Run `lean-exposition estimate "$run_id"` again. The prior-attempt count now includes the draft and any retries.

**From a terminal.** Run the new plan. The
command prints the draft path, its SHA-256, and the evidence paths.

```sh
lean-exposition run "$run_id"
```

## 6. Run the review and answer findings

> Review this Lean exposition for release. Show me any findings that need my
> decision.

The `review` skill sets a total call cap only if you give one; a cap includes
the calls already spent on the draft. The review freezes a version of
the manuscript and checks it.
Read the review summary and look at the ID and quoted passage for each
finding referred to you. Choose a permitted ruling and give a reason.

> For finding [ID], require a fix. My reason is [reason].

Confirm the agent's summary of your ruling. After it applies the ruling, read the
new disposition. Continue with the same run ID while there is work you approve.
If review stops converging, or reaches a version limit the plan set, while
held, read the blockers and decide what to do.
Review checks and compiles the layout before status says `ready for owner`.
Use that status to move to release approval.

Check `ISSUES.md` for unresolved items before requesting another read. If the review has stopped, keep the current version and its findings together.

**From a terminal.** Read `SUMMARY.md` and `NOTES.md` in the run
directory for the disposition and outstanding work. To limit calls, add
`--call-cap N` to `review`.

```sh
lean-exposition status "$run_id"
lean-exposition review "$run_id"
lean-exposition status "$run_id"
```

If the review refers a finding to you and you require a fix, set `finding` and
`reason` from your decision and use a new form path for each ruling. See the
[owner rulings](../../docs/EDITOR.md#owner-rulings) for the other decisions.

```sh
ruling="$work_dir/ruling.json"
lean-exposition owner-ruling-form "$run_id" --form "$ruling" --owner "$owner" \
  --id "$finding" --decision require-fix --reason "$reason"
lean-exposition review "$run_id" --owner-ruling "$ruling"
```

## 7. Approve the release in a terminal

> Prepare to package the reviewed exposition for release. Show me the exact
> version and both digests for release approval.

Read the manuscript, credits and reports for every version the bundle will
include. Check for private details and decide whether you can share the copy.

Open your own interactive terminal outside the agent. Put the launcher
on PATH as in the user guide. Set `state_dir` to the parent of
the saved run directory and `run_id` to the ID from step 4. Run the status
command and check that it says `ready for owner`.

```sh
lean-exposition status "$run_id" --state-dir "$state_dir"
```

Set `version` to the ready version number without the `v`. Set
`manuscript_sha` and `disposition_sha` to the two full SHA-256 digests
for that version. Run the approval command yourself. If the details match
the copy you intend to share, retype the 12 characters the terminal shows.
The terminal prints the path to the approval record.

```sh
lean-exposition approve-release "$run_id" --state-dir "$state_dir" \
  --version "$version" --sha256 "$manuscript_sha" --disposition-sha256 "$disposition_sha"
```

## 8. Take the exported copy

> Package the owner-approved version for release. Export it to a new directory
> outside the checkout and run state, and verify the manifest.

The `package` skill checks for recorded approval and returns the bundle path
and its manuscript digest. Open the bundle README and `exposition.md`. Check
that the README names the version and digest you approved. Keep the whole
bundle so the manifest can verify it.

After verification, read `exposition.md` in the exported directory. Confirm that it contains the same argument you approved in step 7.

**From a terminal.** Use the saved state from step 1 and the approved
`version` and `manuscript_sha` from step 7. The export destination is a sibling
of the state directory.

```sh
dest="$work_dir/release"
lean-exposition status "$run_id"
lean-exposition export "$run_id" --purpose release --version "$version" \
  --sha256 "$manuscript_sha" --dest "$dest"
(cd "$dest" && shasum -a 256 -c MANIFEST.txt)
```
