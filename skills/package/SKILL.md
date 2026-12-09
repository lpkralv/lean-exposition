---
name: package
description: "Use when asked to export, bundle or share a Lean exposition: a reading copy of a draft, or the owner-approved reviewed version for release."
---

The example in [examples/triangular/](../../examples/triangular/README.md#7-approve-the-release-in-a-terminal) shows how the owner approves a release and takes a copy.

Read the run's SUMMARY.md and NOTES.md first when present. Set `run_id` to its ID and `dest` to the requested bundle directory. Resolve the launcher once per shell.

```sh
LX=$(command -v lean-exposition) || LX="${CLAUDE_PLUGIN_ROOT:?install lean-exposition on PATH}/bin/lean-exposition"
```

1. For a local reading copy, run the following command. If a citation URL needs confirmation, the owner can supply its verified public address with `--public-url URL`.

   ```sh
   "$LX" export "$run_id" --dest "$dest"
   ```

2. For release, have the owner inspect every included version, the credits, reports, licence and redistribution rights. Scan the prospective public text for home paths, email addresses and private names. Show the owner any hits. If a prior round contains private material, start a fresh review history from public-safe text. Read `"$LX" status "$run_id"`. For the ready candidate set `version`, `digest` and `disposition_digest` from its frozen version, manuscript and disposition. Set `approval` from the Release approval line. If approval is required, give the owner this request and wait for them to run the command in their own terminal. See [Take a copy](../../docs/GUIDE.md#take-a-copy).

   ```sh
   if [ "${approval:-required}" != recorded ]; then
       printf 'Please approve v%s in your terminal: lean-exposition approve-release %s --version %s --sha256 %s --disposition-sha256 %s\n' "$version" "$run_id" "$version" "$digest" "$disposition_digest"
       exit 0
   fi
   ```

3. After status confirms approval for those bytes, export the release.

   ```sh
   "$LX" export "$run_id" --purpose release --version "$version" --sha256 "$digest" --dest "$dest"
   ```

4. Verify the bundle from its directory with `shasum -a 256 -c MANIFEST.txt`. Return the README path, version, draft or release status and verified manuscript digest. Use `--replace` only when the owner requests replacement. Publication is a separate decision.

For a manual check or owner handoff the CLI could not observe, record it under the invocation's private annotation. See [Troubleshooting](../../docs/GUIDE.md#troubleshooting).
