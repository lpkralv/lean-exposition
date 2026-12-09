"""Discover target artifacts and read the Lean language server's source index."""

from collections import Counter, defaultdict
from dataclasses import dataclass
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]

SOURCE_KEYWORDS = ("theorem", "lemma", "def")
LEAN_TOKENS = re.compile(
    r'/-|-/|--|"|«[^»]*»|[\w\'!?]+(?:\.[\w\'!?]+)*'
)


@dataclass(frozen=True)
class Module:
    name: str
    source: Path | None
    olean: Path | None

    @property
    def ilean(self):
        return self.olean.with_suffix(".ilean") if self.olean else None


def discover_modules(source_root, build_root, library):
    def files(directory, suffix):
        path = directory.joinpath(*library.split("."))
        candidates = [path.with_suffix(suffix), *path.rglob(f"*{suffix}")]
        return {
            ".".join(p.relative_to(directory).with_suffix("").parts): p
            for p in candidates if p.is_file()
        }

    sources = files(source_root, ".lean")
    compiled = files(build_root, ".olean")
    if not compiled and not sources:
        raise ValueError(f"No modules for {library} in {source_root} or {build_root}")
    return {
        name: Module(name, sources.get(name), compiled.get(name))
        for name in sorted(sources.keys() | compiled.keys())
    }


def write_manifest(path, modules):
    with path.open("w", encoding="utf-8") as output:
        for module in modules.values():
            if module.olean is None:
                continue
            base = module.olean
            parts = [base]
            for suffix in (".server", ".private"):
                part = base.with_suffix(".olean" + suffix)
                if part.is_file():
                    parts.append(part)
            if len(parts) == 2 and parts[-1].suffix == ".private":
                raise ValueError(f"Missing .olean.server before {parts[-1]}")
            print(module.name, *parts, sep="\t", file=output)


def read_jsonl(path):
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            yield json.loads(line)


def write_jsonl(path, rows):
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            print(json.dumps(row, ensure_ascii=False, separators=(",", ":")), file=handle)


def keyword_counts(modules):
    counts = Counter()
    for module in modules.values():
        if module.source is None:
            continue
        source = module.source.read_text(encoding="utf-8")
        offset = depth = 0
        while match := LEAN_TOKENS.search(source, offset):
            token = match[0]
            offset = match.end()
            if token == "/-":
                depth += 1
            elif depth:
                depth -= token == "-/"
            elif token == "--":
                newline = source.find("\n", offset)
                offset = len(source) if newline == -1 else newline + 1
            elif token == '"':
                string_end = re.search(r'(?:[^"\\]|\\[\s\S])*"', source[offset:])
                offset = offset + string_end.end() if string_end else len(source)
            elif token in SOURCE_KEYWORDS:
                counts[token] += 1
    return counts


def bounds(position):
    return tuple(position[:2]), tuple(position[2:4])


def source_interval(declaration):
    start, end = bounds(declaration)
    return start[0], max(start[0] + 1, end[0] + bool(end[1]))


def read_source_index(modules, identities):
    """Return declaration ranges, attributed usages, and coverage counters."""
    declarations = {}
    sites = defaultdict(list)
    stats = Counter()
    for module in modules.values():
        if not module.olean or not module.ilean.is_file():
            stats["missing_ilean"] += bool(module.olean)
            continue
        try:
            index = json.loads(module.ilean.read_bytes())
        except ValueError as exc:
            raise ValueError(f"Cannot read source index {module.ilean}: {exc}") from exc
        if not isinstance(index, dict) or index.get("version") != 5 or index.get("module") != module.name:
            raise ValueError(f"Unexpected .ilean format or module in {module.ilean}")
        stats["indexed_modules"] += 1
        by_line = defaultdict(list)
        for name, position in index["decls"].items():
            node = identities.get((module.name, name))
            if node is None:
                stats["unmatched_decls"] += 1
                continue
            declarations[node] = position
            start, end = bounds(position)
            for line in range(start[0], end[0] + 1):
                by_line[line].append((start, end, name, node))

        for key, info in index["references"].items():
            constant = json.loads(key).get("c")
            if constant is None:
                continue
            dst = constant["n"]
            for location in info["usages"]:
                stats["constant_sites"] += 1
                start, end = bounds(location)
                hint = location[4] if len(location) == 5 else None
                enclosing = [item for item in by_line[start[0]]
                             if item[0] <= start and end <= item[1]]
                if not enclosing:
                    stats["outside_declaration_sites"] += 1
                    continue
                best_start = max(item[0] for item in enclosing)
                best_end = min(item[1] for item in enclosing if item[0] == best_start)
                owners = {name: node for a, b, name, node in enclosing
                          if (a, b) == (best_start, best_end)}
                if hint in owners:
                    src = owners[hint]
                elif len(owners) == 1:
                    src = next(iter(owners.values()))
                else:
                    stats["ambiguous_sites"] += 1
                    continue
                sites[src, dst, constant["m"]].append(location[:4])
    return declarations, sites, stats
