---
name: package
description: "Use when asked to export, bundle or share a Lean exposition: a reading copy of a draft, or the owner-approved reviewed version for release."
---

Read the run's SUMMARY.md and NOTES.md first when present. Set `run_id` to its ID and `dest` to the requested bundle directory. Resolve the launcher once per shell.

```sh
LX=$(command -v lean-exposition) || LX="${CLAUDE_PLUGIN_ROOT:?install lean-exposition on PATH}/bin/lean-exposition"
```

1. For a local reading copy, run the following command. If a citation URL needs confirmation, the owner can supply its verified public address with `--public-url URL`.

   ```sh
   "$LX" export "$run_id" --dest "$dest"
   ```

2. For release, have the owner inspect every included version, the credits, reports, licence and redistribution rights. Scan the prospective public text for home paths, email addresses and private names. Show the owner any hits. If a prior round contains private material, start a fresh review history from public-safe text. The owner personally runs `approve-release` for the exact version, manuscript and disposition digests. The plugin hook blocks Write and Edit on owner-approval.json. Leave approval to the owner. See [Take a copy](../../docs/GUIDE.md#take-a-copy).

   ```sh
   "$LX" export "$run_id" --purpose release --version "$version" --sha256 "$digest" --dest "$dest"
   ```

3. Verify the bundle from its directory with `shasum -a 256 -c MANIFEST.txt`. Return the README path, version, draft or release status and verified manuscript digest. Use `--replace` only when the owner requests replacement. Publication is a separate decision.

For a manual check or owner handoff the CLI could not observe, record it under the invocation's private annotation. See [Troubleshooting](../../docs/GUIDE.md#troubleshooting).
