"""Measure one full Pass A cone in one-based, inclusive project-file intervals."""

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import subprocess

from model_config import PipelineError


def union(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def source_revision(project, copy, paths):
    """Identify the checkout only if the indexed source bytes match its commit."""
    def git(*args):
        return subprocess.check_output(["git", "-C", project, *args], stderr=subprocess.DEVNULL)

    try:
        revision = git("rev-parse", "--verify", "HEAD").decode().strip()
        prefix = git("rev-parse", "--show-prefix").decode().rstrip("\n")
        tree = git("ls-tree", "-r", "-z", revision, "--", ".")
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None, None
    blobs = {}
    for entry in tree.split(b"\0"):
        if entry:
            metadata, name = entry.split(b"\t", 1)
            blobs[name] = metadata.split()[-1].decode()
    for path in paths:
        content = (copy / path).read_bytes()
        digest = hashlib.new("sha256" if len(revision) == 64 else "sha1")
        digest.update(f"blob {len(content)}\0".encode())
        digest.update(content)
        if blobs.get(bytes(Path(path))) != digest.hexdigest():
            return None, prefix
    return revision, prefix


def measure(db, project, copy, root, roots=None):
    from inputs import source_interval

    roots = roots or [root]
    if {r[0] for r in db.execute("SELECT node FROM roots")} != set(roots):
        raise ValueError(f"Expected an extraction for {roots}")
    files = defaultdict(list)
    declarations = {}
    missing = 0
    for node, name, module, kind, representative, file, raw in db.execute("""
            SELECT id, nodes.name, module, kind, representative, source, source_range FROM nodes
            JOIN modules ON modules.name = nodes.module WHERE in_cone ORDER BY id"""):
        span = None
        if file and raw:
            start, end = source_interval(json.loads(raw))
            span = [start + 1, end]
            files[file].append(span)
        else:
            missing += 1
        declarations[node] = dict(name=name, module=module, kind=kind, representative=representative,
                                  file=file, lines=span)
    sources = [row[0] for row in db.execute("SELECT source FROM modules WHERE source IS NOT NULL")]
    revision, prefix = source_revision(project, copy, sources)
    return dict(version=1, root=root, **({"roots": roots} if len(roots) > 1 else {}), revision=revision, project_subdir=prefix,
                files={path: union(spans) for path, spans in sorted(files.items())},
                declarations=declarations, missing_ranges=missing)


def read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or type(data.get("version")) != int or data["version"] != 1:
            raise ValueError("expected a version 1 object")
        return data
    except (OSError, ValueError) as error:
        raise ValueError(f"{path}: {error}") from error


def manifest_files(manifest):
    files = manifest.get("files")
    if not isinstance(files, dict):
        raise ValueError("Coverage manifest requires per-file ranges")
    for name, ranges in files.items():
        if (not name or Path(name).is_absolute() or ".." in Path(name).parts or str(Path(name)) != name
                or not isinstance(ranges, list)):
            raise ValueError(f"Invalid coverage file: {name}")
        for span in ranges:
            if (not isinstance(span, list) or len(span) != 2 or not all(type(n) is int for n in span)
                    or not 1 <= span[0] <= span[1]):
                raise ValueError(f"Invalid inclusive interval for {name}: {span}")
    return files


def count(ranges):
    return sum(last - first + 1 for first, last in union(ranges))


def compare(candidate, index):
    from run_pipeline import read_interfaces

    files = manifest_files(candidate)
    total = sum(count(spans) for spans in files.values())
    result = dict(root=candidate["root"], total_lines=total, shared_lines=None, new_lines=None,
                  missing_ranges=candidate["missing_ranges"], suggested_interfaces=[])
    if index is None:
        return result | {"reason": "no release index supplied"}
    releases = read_json(index).get("releases")
    if not isinstance(releases, list):
        raise ValueError(f"{index}: releases must be a list")
    selected = set(candidate.get("roots", [candidate["root"]]))
    history = defaultdict(list)
    suggestions = {}
    reasons = []
    for entry in releases:
        if not isinstance(entry, dict) or not isinstance(entry.get("manifest"), str):
            raise ValueError(f"{index}: each release needs a local manifest path")
        manifest = index.parent / entry["manifest"]
        if not manifest.exists():
            reasons.append(f"missing release manifest: {manifest}")
            continue
        past = read_json(manifest)
        prior_files = manifest_files(past)
        if (not candidate["revision"] or candidate["revision"] != past["revision"]
                or candidate["project_subdir"] != past["project_subdir"]):
            reasons.append(f"{past['root']}: different or unknown source revision or project directory")
            continue
        for path, spans in prior_files.items():
            history[path].extend(spans)
        for node in past.get("roots", [past["root"]]):
            decl = candidate["declarations"].get(node)
            if (decl and decl["kind"] == "theorem" and node not in selected
                    and decl["representative"] not in selected):
                item = {key: entry[key] for key in ("exposition", "url", "propositions") if key in entry}
                item.update(root=decl["name"], module=decl["module"])
                suggestions.setdefault(node, read_interfaces([item])[0])
    result["suggested_interfaces"] = [suggestions[k] for k in sorted(suggestions)]
    if reasons:
        return result | {"reason": "; ".join(reasons)}
    # New lines extend the released union. Compute its growth independently in each file.
    new = sum(count(spans + history[path]) - count(history[path]) for path, spans in files.items())
    return result | {"shared_lines": total - new, "new_lines": new}


def main():
    parser = argparse.ArgumentParser(description="Compare candidate coverage manifests with released roots")
    parser.add_argument("candidates", nargs="+", type=Path, metavar="coverage.json")
    parser.add_argument("--coverage-index", type=Path)
    args = parser.parse_args()
    try:
        results = [compare(read_json(path), args.coverage_index) for path in args.candidates]
    except (ValueError, KeyError, PipelineError) as error:
        parser.exit(1, f"compare: {error}\n")
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
