"""Build a selected module in a fresh Lake project and plan one theorem locally."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tomllib
from tempfile import TemporaryDirectory

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "extract"))
from build_space import MIB, check_space, run_build
from extractor_cache import EXTRACTOR_BUILD_ESTIMATE, cached_extractor, cache_directory, extractor_path
from inputs import Module
from plan.build_units_v4 import build_plan
from plan.interface_statements import LEAN_NAME
from pipeline import extract_graph
from model_config import PipelineError
from root_coverage import compare, measure
from root_axioms import AXIOM_LOG, STANDARD_AXIOM_RESULTS, classify_axioms


def cache_paths(project):
    """Resolve source and compiled library paths without evaluating Lake configs."""
    manifest = project / "lake-manifest.json"
    lock = json.loads(manifest.read_text()) if manifest.exists() else {}
    packages = project / lock.get("packagesDir", ".lake/packages")
    source_dirs, libraries = [], []
    entries = lock.get("packages", [])
    for entry in entries:
        package = (project / entry["dir"] if entry["type"] == "path"
                   else packages / entry["name"] / (entry.get("subDir") or ""))
        dep_config = package / entry.get("configFile", "lakefile.toml")
        settings = {}
        if dep_config.suffix == ".toml" and dep_config.is_file():
            settings = tomllib.loads(dep_config.read_text(encoding="utf-8"))
        package_source = package / settings.get("srcDir", ".")
        for lib in settings.get("lean_lib") or [{}]:
            source_dirs.append((package_source / lib.get("srcDir", ".")).resolve())
        libraries.append(package.resolve() / ".lake/build/lib/lean")
    return source_dirs, libraries


def module_estimate(path):
    # Includes Lean indexes and IR. Tiny sources can import
    # Mathlib and produce large setup files independently of their own size.
    return max(32 * MIB, 256 * path.stat().st_size)


def source_imports(path, work, command, env):
    result = subprocess.run([*command, "lean", "--src-deps", path], cwd=work,
                            text=True, capture_output=True, env=env)
    if result.returncode:
        raise ValueError(f"Cannot resolve imports of {path}: {result.stderr or result.stdout}")
    return [Path(item) for item in result.stdout.splitlines()]


def copy_closure(modules, project, source_dirs, work, command, dependency_sources):
    """Ask the pinned compiler to parse import headers, including public/meta imports."""
    pending = [source.joinpath(*module.split(".")).with_suffix(".lean") for module, source in modules]
    copied = {}
    env = os.environ | {"LEAN_SRC_PATH": os.pathsep.join(map(str, [*source_dirs, *dependency_sources]))}
    external = set()
    while pending:
        path = pending.pop()
        if path in copied:
            continue
        source = next((d for d in source_dirs if path.resolve().is_relative_to(d)), None)
        if not path.is_file() or source is None:
            raise ValueError(f"Missing or out-of-project module source: {path}")
        relative = path.relative_to(project)
        destination = work / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        check_space(work, path.stat().st_size)
        shutil.copyfile(path, destination)
        name = ".".join(path.relative_to(source).with_suffix("").parts)
        copied[path] = (name, destination)
        for dep in source_imports(destination, work, command, env):
            if any(dep.is_relative_to(d) for d in dependency_sources):
                external.add(dep)
            elif any(dep.is_relative_to(d) for d in source_dirs):
                pending.append(dep)
    return dict(copied.values()), external


def verify_revisions(project):
    manifest = project / "lake-manifest.json"
    if not manifest.is_file():
        return
    lock = json.loads(manifest.read_text())
    for entry in lock["packages"]:
        if entry["type"] != "git":
            continue
        checkout = project / lock.get("packagesDir", ".lake/packages") / entry["name"]
        head = subprocess.run(["git", "-C", checkout, "rev-parse", "--show-toplevel", "HEAD"],
                              capture_output=True, text=True)
        lines = head.stdout.splitlines()
        if (head.returncode or len(lines) != 2 or Path(lines[0]).resolve() != checkout.resolve()
                or lines[1] != entry["rev"]):
            actual = lines[-1] if not head.returncode and lines else "unavailable"
            raise ValueError(f"Dependency revision mismatch for {entry['name']}: "
                             f"lake-manifest.json requires {entry['rev']}, checkout reports {actual}")


def link_trace_inputs(original, view):
    # Lake needs writable directories for new sidecars, including when the
    # original checkout is mounted read-only. Only the input files are shared.
    def link_directory(directory, destination, ancestors):
        resolved = directory.resolve()
        if resolved in ancestors:
            raise ValueError(f"Directory cycle in dependency: {directory}")
        children = list(directory.iterdir())
        check_space(destination.parent, 4096 * (1 + len(children)))
        destination.mkdir()
        for child in children:
            if child.name in {".git", ".lake"} or child.name.endswith((".hash", ".trace.nobuild", ".ltar")):
                continue
            if child.is_dir():
                link_directory(child, destination / child.name, ancestors | {resolved})
            else:
                (destination / child.name).symlink_to(child)

    link_directory(original, view, set())
    build = original / ".lake/build"
    if build.is_dir():
        (view / ".lake").mkdir()
        link_directory(build, view / ".lake/build", set())


def check_dependency_traces(project, lock, libraries, targets, work, command):
    if not targets:
        return
    # Lake can write .hash and .trace.nobuild even during a no-build check.
    # Give it private build directories with links to the existing artifacts.
    with TemporaryDirectory(dir=work, prefix=".trace-check-") as stage:
        directory = Path(stage)
        shutil.copyfile(project / "lakefile.toml", directory / "lakefile.toml")
        entries = []
        for i, (entry, library) in enumerate(zip(lock["packages"], libraries, strict=True)):
            original = library.parents[3]
            view = directory / ".deps" / str(i)
            view.parent.mkdir(exist_ok=True)
            link_trace_inputs(original, view)
            entries.append(dict(entry, type="path", dir=str(view.relative_to(directory))))
        (directory / "lake-manifest.json").write_text(json.dumps(dict(lock, packages=entries)))
        args = [*command, "lake", "--no-cache", "--rehash", "--no-build", "build", *sorted(targets)]
        env = os.environ | {"LAKE_ARTIFACT_CACHE": "false", "LAKE_CACHE_DIR": str(directory / ".cache")}
        env.pop("LEAN_GITHASH", None)
        log = work / "dependency-traces.log"
        with log.open("wb") as out:
            code = run_build(args, directory, out, env=env)
        if code:
            raise ValueError(f"Dependency trace check failed under {command[-1]} for "
                             f"{', '.join(sorted(targets))}. Prepare current artifacts "
                             f"before planning (Lake exit {code}, see {log}).")



def dependency_builds(imports, entries, libraries, source_dirs, work, command):
    """Walk missing imports for the private build. Lake validates cached closures."""
    env = os.environ | {"LEAN_SRC_PATH": os.pathsep.join(map(str, source_dirs))}
    needed = {}
    rebuild = set()
    cached_targets = set()
    expanded = set()
    pending = list(imports)
    while pending:
        src = pending.pop()
        root = max((d for d in source_dirs if src.is_relative_to(d)), key=lambda d: len(d.parts))
        idx = max((i for i, lib in enumerate(libraries) if root.is_relative_to(lib.parents[3])),
                  key=lambda i: len(libraries[i].parents[3].parts))
        needed.setdefault(idx, set()).add(src)
        relative = src.relative_to(root)
        olean = (libraries[idx] / relative).with_suffix(".olean")
        if olean.is_file():
            mod = ".".join(relative.with_suffix("").parts)
            cached_targets.add(f"@{entries[idx]['name']}/+{mod}:olean")
        elif idx not in rebuild:
            if entries[idx].get("configFile", "lakefile.toml").endswith(".lean"):
                raise ValueError(f"Prepare cached dependency {entries[idx]['name']}: {olean}")
            rebuild.add(idx)
            pending.extend(needed[idx] - {src})
        if idx in rebuild and src not in expanded:
            expanded.add(src)
            pending.extend(dep for dep in source_imports(src, work, command, env)
                           if any(dep.is_relative_to(d) for d in source_dirs))
    return {i: needed[i] for i in rebuild}, cached_targets


def planning_estimate(sources):
    # JSON extraction, graph.sqlite, and planner statement packs coexist.
    return sum(module_estimate(path) for path in sources)


def preflight(work, sources, rebuild, limit, allow, cache):
    jobs = sum(map(len, rebuild.values()))
    if jobs > limit and not allow:
        raise ValueError(f"Dependency build requires {jobs} module jobs (limit {limit}). "
                         "Prepare the package cache or pass --allow-dependency-build.")
    paths = [*sources, *(src for files in rebuild.values() for src in files)]
    estimate = sum(module_estimate(path) for path in paths)
    estimate += planning_estimate(sources)
    binary = extractor_path(work, cache)
    if not binary.is_file():
        cache_volume = next(parent for parent in binary.parents if parent.exists())
        if cache_volume.stat().st_dev == work.stat().st_dev:
            estimate += EXTRACTOR_BUILD_ESTIMATE
        else:
            check_space(cache_volume, EXTRACTOR_BUILD_ESTIMATE)
    check_space(work, estimate)
    print(f"Build estimate: {estimate // MIB} MiB, {jobs} dependency module jobs", flush=True)


def option_table(options):
    lines = []
    for key, value in options.items():
        if not isinstance(value, (bool, str, int)):
            raise ValueError(f"Unsupported Lean option {key} = {value!r}")
        lines.append(f"{json.dumps(key)} = {json.dumps(value, ensure_ascii=False)}")
    return lines


def build_and_plan(project, module, root, output, *, source_root=None, cache=None,
                   checked_release=False, coverage_index=None, additional_roots=(),
                   allow_dependency_build=False, dependency_job_limit=200):
    project, output = project.resolve(), output.resolve()
    if output.is_relative_to(project) or (cache or cache_directory()).resolve().is_relative_to(project):
        raise ValueError("Choose output and extractor cache directories outside the source project")
    selections = [(root, module), *additional_roots]
    for name, mod in selections:
        if not LEAN_NAME.fullmatch(name) or not all(p.isidentifier() for p in mod.split(".")):
            raise ValueError(f"Invalid declaration or module: {name}, {mod}")
    roots = [name for name, _ in selections]
    modules = list(dict.fromkeys(mod for _, mod in selections))
    if (project / "lakefile.lean").exists() or not (project / "lakefile.toml").is_file():
        raise ValueError("The isolated builder requires a declarative lakefile.toml")
    config = tomllib.loads((project / "lakefile.toml").read_text())
    libs = config.get("lean_lib", [])
    # Reject compiler flags, plugins and custom targets whose effects a generated config cannot reproduce.
    package_fields = {"name", "version", "description", "keywords", "homepage", "license",
                      "licenseFiles", "readmeFile", "defaultTargets", "leanOptions",
                      "require", "lean_lib", "srcDir", "lean_exe"}
    library_fields = {"name", "srcDir", "leanOptions", "roots", "globs"}
    for scope in [config, *libs]:
        if unsupported := scope.keys() - (package_fields if scope is config else library_fields):
            raise ValueError(f"Unsupported Lake configuration: {sorted(unsupported)}")
    srcdirs = {lib.get("srcDir", ".") for lib in libs} or {"."}
    if source_root is None and len(srcdirs) != 1:
        raise ValueError("Supply --source-root for a shared module source directory")
    source = (project / (source_root if source_root is not None else
                         Path(config.get("srcDir", ".")) / next(iter(srcdirs)))).resolve()
    if not source.is_relative_to(project):
        raise ValueError(f"Source root outside project: {source}")
    dependency_sources, dependencies = cache_paths(project)
    for library in dependencies:
        package = library.parents[3]
        if any(path.is_relative_to(package) for path in (output, (cache or cache_directory()).resolve())):
            raise ValueError(f"Choose output and cache directories outside dependency {package}")
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError(f"Choose an empty run directory: {output}")
    work = output / "project"
    work.mkdir()
    shutil.copyfile(project / "lean-toolchain", work / "lean-toolchain")
    command = ["elan", "run", (work / "lean-toolchain").read_text().strip()]
    source_dirs = [source]
    if additional_roots:
        source_dirs = sorted({(project / config.get("srcDir", ".") / d).resolve() for d in srcdirs},
                             key=lambda d: (-len(d.parts), str(d)))
        if any(not d.is_relative_to(project) for d in source_dirs):
            raise ValueError("Source directory outside project")
    module_paths = []
    for mod in modules:
        matches = [d for d in source_dirs if d.joinpath(*mod.split(".")).with_suffix(".lean").is_file()]
        if len(matches) != 1:
            raise ValueError(f"Missing or ambiguous source directory for {mod}")
        module_paths.append((mod, matches[0]))
    sources, imports = copy_closure(module_paths, project, source_dirs, work, command, dependency_sources)
    if additional_roots:
        source = project / config.get("srcDir", ".")
    lakefile = ['name = ' + json.dumps(config['name']), 'srcDir = ' + json.dumps(str(source.relative_to(project))),
                '[leanOptions]', *option_table(config.get("leanOptions", {}))]
    # A package with no build targets contributes its library to LEAN_PATH
    # without giving Lake a recipe that could rebuild it in the checkout.
    lock = json.loads((project / "lake-manifest.json").read_text()) if dependencies else {}
    verify_revisions(project)
    rebuild, cached_targets = dependency_builds(imports, lock.get("packages", []), dependencies,
                                dependency_sources, work, command)
    preflight(work, sources.values(), rebuild, dependency_job_limit, allow_dependency_build, cache)
    check_dependency_traces(project, lock, dependencies, cached_targets, work, command)
    if dependencies:
        for i, (entry, library) in enumerate(zip(lock["packages"], dependencies, strict=True)):
            package = work / ".deps" / f"dep{i}"
            package.mkdir(parents=True)
            relative = str(package.relative_to(work))
            if i in rebuild:
                original = library.parents[3]
                config_file = original / entry.get("configFile", "lakefile.toml")
                if config_file.suffix != ".toml":
                    raise ValueError(f"Prepare the missing compiled imports of {entry['name']} in {original}")
                settings = tomllib.loads(config_file.read_text())
                # Only declarative Lean libraries can be rebuilt within a known
                # module budget. Never execute package hooks or extra targets.
                for scope in [settings, *settings.get("lean_lib", [])]:
                    if scope.keys() - (package_fields if scope is settings else library_fields):
                        raise ValueError(f"Prepare cached dependency {entry['name']} in {original}")
                shutil.copyfile(config_file, package / "lakefile.toml")
                for src in rebuild[i]:
                    dest = package / src.relative_to(original)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, dest)
            else:
                (package / "lakefile.toml").write_text(
                    f'name = {json.dumps(entry["name"])}\nleanLibDir = {json.dumps(str(library))}\n')
            lakefile.extend(["[[require]]", "name = " + json.dumps(entry["name"]),
                             "path = " + json.dumps(relative)])
            entry.update(type="path", dir=relative, inherited=False, configFile="lakefile.toml", scope="")
        lock["packagesDir"] = ".lake/packages"
        (work / "lake-manifest.json").write_text(json.dumps(lock))
    # Mirror the library declarations so per-library options follow their modules.
    for lib in libs:
        lakefile.extend(["[[lean_lib]]", "name = " + json.dumps(lib["name"])])
        if additional_roots and "srcDir" in lib:
            lakefile.append("srcDir = " + json.dumps(lib["srcDir"]))
        for field in ("roots", "globs"):
            if field in lib:
                lakefile.append(f"{field} = {json.dumps(lib[field])}")
        lakefile.extend(["[lean_lib.leanOptions]", *option_table(lib.get("leanOptions", {}))])
    (work / "lakefile.toml").write_text("\n".join(lakefile) + "\n")

    records = {}

    def run(label, args, log, *, stdin=None):
        with (work / log).open("wb") as out:
            if label == "build":
                code = run_build([*command, *args], work, out)
            else:
                code = subprocess.run([*command, *args], cwd=work, input=stdin, stdout=out,
                                      stderr=subprocess.STDOUT).returncode
        records[label] = {"argv": [*command, *args], "exit": code}
        if stdin is not None:
            records[label]["stdin"] = stdin.decode()
        (work / "commands.json").write_text(json.dumps(records, indent=2) + "\n")
        return code

    build_exit = run("build", ["lake", *(["--no-cache"] if dependencies else []), "build", *("+" + mod for mod in modules)], "build.log")
    (work / AXIOM_LOG).touch()
    lines = [f"Root declaration: {', '.join(roots)}", "Root build: " + ("failed" if build_exit else "succeeded")]
    total = 0
    for path in sorted(sources.values()):
        contents = path.read_text().splitlines()
        total += len(contents)
        relative = path.relative_to(work)
        lines.append(f"- {relative} ({len(contents)} lines)")
        for number, line in enumerate(contents, 1):
            if re.search(r"\b(?:sorry|admit|axiom)\b", line):
                lines.append(f"  - Source scan {relative}:{number}: {line.strip()}")
    lines.append(f"Local import closure lines: {total}")
    axiom_errors = []
    if not build_exit:
        axiom_exit = run("axioms", ["lake", "env", "lean", "--stdin"], AXIOM_LOG,
                         stdin=("".join(f"import {mod}\n" for mod in modules) +
                                "".join(f"#print axioms {name}\n" for name in roots)).encode())
        transcript = (work / AXIOM_LOG).read_text()
        for name in roots:
            status, unexpected = classify_axioms(name, transcript, str(axiom_exit))
            if additional_roots:
                lines.append(f"Declaration: {name}")
            lines += [f"Root axiom command exit: {axiom_exit}", f"Root axiom check: {status}"]
            if unexpected:
                lines.append("Unexpected root axioms: " + ", ".join(unexpected))
            if axiom_exit or status == "failed" or (checked_release and status not in STANDARD_AXIOM_RESULTS):
                axiom_errors.append(f"Root axiom check for {name}: {status} ({work / AXIOM_LOG})")
    (work / "PROVENANCE.md").write_text("\n".join(lines) + "\n")
    if build_exit:
        raise ValueError(f"Root build failed: {work / 'build.log'}")
    if axiom_errors:
        raise ValueError("\n".join(axiom_errors))

    compiled = work / ".lake/build/lib/lean"
    modules = {name: Module(name, path, compiled.joinpath(*name.split(".")).with_suffix(".olean"))
               for name, path in sorted(sources.items())}
    for info in modules.values():
        if not info.olean.is_file() or not info.ilean.is_file():
            raise ValueError(f"Missing compiled module or source index for {info.name} in {compiled}")
    extracted = output / "extracted"
    extractor = cached_extractor(work, cache)
    output_budget = planning_estimate(sources.values())
    check_space(output, output_budget)
    if extract_graph(work, modules, roots, extractor, extracted, root):
        raise ValueError(f"Cycle in folded dependency graph: {extracted / 'report.md'}")
    graph = extracted / "graph.sqlite"
    with closing(sqlite3.connect(graph)) as db:
        coverage = measure(db, project, work, root, roots)
        for name, mod in selections:
            row = db.execute("select module from nodes where id=?", (name,)).fetchone()
            if row != (mod,):
                raise ValueError(f"{name} is defined in {row}, expected module {mod}")
    check_space(output, output_budget)
    build_plan(target_root=work, graph=graph, explicit_edges=extracted / "explicit_edges.jsonl",
               output=output / "planner", main_theorem=root, additional_roots=roots[1:])
    comparison = compare(coverage, coverage_index)
    for filename, data in (("coverage.json", coverage), ("comparison.json", comparison)):
        (output / filename).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, type=Path)
    parser.add_argument("--module", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--out-dir", dest="output", required=True, type=Path)
    parser.add_argument("--source-root", type=Path)
    parser.add_argument("--cache-dir", dest="cache", type=Path)
    parser.add_argument("--allow-dependency-build", action="store_true")
    parser.add_argument("--dependency-job-limit", type=int, default=200)
    parser.add_argument("--coverage-index", type=Path, help="Local JSON index of released coverage manifests")
    parser.add_argument("--checked-release", action="store_true",
                        help="Require a successful root check with only standard axioms")
    try:
        build_and_plan(**vars(parser.parse_args()))
    except (ValueError, OSError, KeyError, PipelineError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"build-and-plan: {error}\n")


if __name__ == "__main__":
    main()
