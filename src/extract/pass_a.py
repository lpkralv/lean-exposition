"""Extract one declaration's Pass A graph from a compiled Lake project."""

import argparse
from pathlib import Path
import subprocess
import sys

# A directly invoked script must also work from a read-only installation.
if __name__ == "__main__":
    sys.dont_write_bytecode = True

from extractor_cache import cache_directory, cached_extractor
from inputs import ROOT, discover_modules
from pipeline import extract_graph


def run_project(project, libraries, root, output, source_root=Path("."),
                build_root=Path(".lake/build/lib/lean"), cache=None):
    project = project.resolve()
    source_root = (project / source_root).resolve()
    build_root = (project / build_root).resolve()
    cache = (cache or cache_directory()).resolve()
    output = output.resolve()
    for dest in (output, cache):
        for tree in (project, source_root, build_root, ROOT):
            if dest.is_relative_to(tree):
                raise ValueError(f"Choose output and cache directories outside {tree}: {dest}")
    modules = {}
    hint = (f"Run 'lake build' in a work copy using {project / 'lean-toolchain'} "
            f"and point --build-root at its compiled library directory.")
    if not source_root.is_dir():
        raise ValueError(f"Missing source directory {source_root}. Check --source-root.")
    for library in libraries:
        if any(not part or "/" in part for part in library.split(".")):
            raise ValueError(f"Expected a dotted Lean module name for --library: {library!r}")
        try:
            modules.update(discover_modules(source_root, build_root, library))
        except ValueError as exc:
            raise ValueError(f"{exc}. {hint}") from exc
    for module in modules.values():
        if module.olean is None:
            expected = build_root.joinpath(*module.name.split(".")).with_suffix(".olean")
            raise ValueError(f"Missing {expected} for {module.name}. {hint}")
        if not module.ilean.is_file():
            raise ValueError(f"Missing {module.ilean} for {module.name}. {hint}")
    executable = cached_extractor(project, cache)
    try:
        return extract_graph(project, dict(sorted(modules.items())), [root], executable, output, root)
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"Extractor could not read the compiled modules in {build_root}. "
                         f"{hint}") from exc
    except ValueError as exc:
        raise ValueError(f"{exc}. Check --root and --library. Searched {source_root} "
                         f"and {build_root}. {hint}") from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, type=Path)
    parser.add_argument("--library", required=True, action="append",
                        help="Module prefix to index, e.g. Example (repeatable)")
    parser.add_argument("--root", required=True, help="Qualified declaration name")
    parser.add_argument("--source-root", type=Path, default=Path("."),
                        help="Module source directory relative to project (default: .)")
    parser.add_argument("--build-root", type=Path, default=Path(".lake/build/lib/lean"),
                        help="Compiled module directory relative to project (default: .lake/build/lib/lean)")
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--cache-dir", type=Path, help="Override the user's extractor cache")
    args = parser.parse_args()
    try:
        return run_project(args.project, args.library, args.root, args.out_dir, args.source_root,
                           args.build_root, args.cache_dir)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Pass A: {exc}\n")


if __name__ == "__main__":
    sys.exit(main())
