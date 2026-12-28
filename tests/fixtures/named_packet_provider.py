"""File-tool stand-in for the Claude stages in the offline auto run."""

from io import BytesIO, StringIO
from pathlib import Path
import re
import sys


def named_files(task):
    _, _, manifest = task.partition("\n\n## Packet inputs\n")
    return re.findall(r"^- `([^`\n]+)` — ", manifest, flags=re.M)


def logical_files(task):
    names = named_files(task)
    for name, original in re.findall(r"^- `([^`]+)` — .*?\(from `([^`]+)`, part \d+ of \d+\)\.$",
                                     task, re.M):
        names.remove(name)
        if original not in names:
            names.append(original)
    names.extend(re.findall(r"^The page-marked text for `([^`]+)` is supplied as ", task, re.M))
    return names


def named_packet(task):
    files = named_files(task)
    if Path(sys.argv[0]).name == "claude":
        allowed = {Path(name).resolve() for name in files}
        open_file = Path.open
        aliases = {}
        for name, original in re.findall(r"^- `([^`]+)` — .*?\(from `([^`]+)`, part \d+ of \d+\)\.$",
                                         task, re.M):
            aliases.setdefault(Path(original).resolve(), []).append(Path(name))
        for name in files:
            with open_file(Path(name), "rb") as stream:
                data = stream.read()
            assert len(data) <= 19_000, f"Read input too large: {name}"
            assert all(len(line) < 2000 for line in data.decode().splitlines()), name
        for name in ("glob", "rglob", "iterdir"):
            setattr(Path, name, no_listing)

        def read_exact(path, mode="r", *args, **kwargs):
            if mode.startswith("r") and path.resolve() in aliases:
                contents = []
                for part in aliases[path.resolve()]:
                    with open_file(part, "r", encoding="utf-8") as stream:
                        contents.append(stream.read())
                source = "".join(contents).replace("↩\n", "")
                return BytesIO(source.encode()) if "b" in mode else StringIO(source)
            if mode.startswith("r") and path.resolve() not in allowed:
                raise AssertionError(f"Read path absent from the task: {path}")
            return open_file(path, mode, *args, **kwargs)

        Path.open = read_exact
    return logical_files(task)


def no_listing(*args, **kwargs):
    raise AssertionError("The stand-in has no directory listing tool")
