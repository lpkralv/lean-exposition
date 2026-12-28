---
name: package
description: "Use when asked to typeset, export, bundle or share a Lean exposition: a reading copy of a draft, or the owner-approved reviewed version for release."
---

The example in [examples/triangular/](../../examples/triangular/README.md#7-approve-the-release-in-a-terminal) shows how the owner approves a release and takes a copy.

Read the run's SUMMARY.md and NOTES.md first when present. Set `run_id` to its ID and `dest` to the requested bundle directory. Set `state_dir` to the run's state directory when it differs from the default. Resolve the launcher once per shell.

```sh
LX=$(command -v lean-exposition) || LX="${CLAUDE_PLUGIN_ROOT:?install lean-exposition on PATH}/scripts/lean-exposition"
if [ -n "${state_dir:-}" ]; then export LEAN_EXPOSITION_STATE="$state_dir"; fi
```

1. For a local reading copy, run the following command. If a citation URL needs confirmation, the owner can supply its verified public address with `--public-url URL`.

   ```sh
   "$LX" export "$run_id" --dest "$dest"
   ```

2. For release, read status before requesting owner approval. If held only for
   release layout, show the estimate and resume `review RUN_ID`. New runs are uncapped. Add `--call-cap N` only for an owner-specified total. To submit supplied LaTeX, use `review RUN_ID --layout FILE`. Require either the
   checked PDF or the explicit opt-out in the disposition.
   [Layout before release](../../docs/GUIDE.md#layout-before-release)

   Have the owner inspect every included version, the credits, ISSUES.md, reports, licence and redistribution rights. The approval prompt shows verdicts and excerpts from the release-panel reports and links to the full saved replies. Scan the prospective public text for home paths, email addresses and private names. Show the owner any hits. If a prior round contains private material, start a fresh review history from public-safe text. Read `"$LX" status "$run_id"`. For the ready candidate set `version`, `digest` and `disposition_digest` from its frozen version, manuscript and disposition. Set `approval` from the Release approval line. Before the approval request, check the run directory's `preferences.json`. If it has unconfirmed rows, the owner fills `answer`, `owner` and `date` in each, then run `"$LX" auto "$run_id" --preferences FILE`; a changed answer goes back through repair and review. Never answer for the owner. If approval is required, give the owner this request and wait for them to run the command in their own terminal. See [Take a copy](../../docs/GUIDE.md#take-a-copy).

   ```sh
   if [ "${approval:-required}" != recorded ]; then
       printf 'Please approve v%s in your terminal: lean-exposition approve-release %s%s --version %s --sha256 %s --disposition-sha256 %s\n' "$version" "$run_id" "${state_dir:+ --state-dir \"$state_dir\"}" "$version" "$digest" "$disposition_digest"
       exit 0
   fi
   ```

3. After status confirms approval for those bytes, export the release.

   ```sh
   "$LX" export "$run_id" --purpose release --version "$version" --sha256 "$digest" --dest "$dest"
   ```

4. In new papers, verify that the PDF preserves the proof outline and its numbered handoffs. Use the credited reading copy, which omits the drafting markers. Check that the PDF preserves citations, any daggers, the early explanation and its reference from Sources and checking. Check the proof-ending squares in Markdown and the typeset copy. Verify the bundle from its directory with `shasum -a 256 -c MANIFEST.txt`. Return the README path, version, draft or release status and verified manuscript digest. Use `--replace` only when the owner requests replacement. Check that `ISSUES.md` travels with the package when present, and report its accepted limitations and any open findings. `concordance.md` (top level and `layout/`) is checking material: leave it out of the paper and anything posted. Publication is a separate decision.

For a manual check or owner handoff the CLI could not observe, record it under the invocation's private annotation. See [Troubleshooting](../../docs/GUIDE.md#troubleshooting).
