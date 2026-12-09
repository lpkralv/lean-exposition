"""Build the bundled extractor with the target project's Lean compiler."""

import fcntl
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from build_space import MIB, check_space, run_build
from inputs import ROOT


def cache_directory():
    default = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache")
    return Path(os.environ.get("XDG_CACHE_HOME") or default) / "lean-exposition"


EXTRACTOR_BUILD_ESTIMATE = 512 * MIB
EXTRACTOR_SOURCES = [ROOT / "extract" / name for name in
                     ("lakefile.lean", "lake-manifest.json", "Main.lean")]


def _extractor_location(project, cache):
    pin = project / "lean-toolchain"
    if not pin.is_file() or not (toolchain := pin.read_text().strip()):
        raise ValueError(f"Supply the project's pinned Lean toolchain in {pin}")
    command = ["elan", "run", toolchain]
    try:
        version = subprocess.check_output([*command, "lean", "--version"], text=True)
    except FileNotFoundError as exc:
        raise ValueError("Install elan and add it to PATH to build the extractor") from exc
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"Cannot use {pin}: run 'elan toolchain install {toolchain}'") from exc

    digest = sha256()
    for data in [toolchain.encode(), version.encode(), *(p.read_bytes() for p in EXTRACTOR_SOURCES)]:
        digest.update(sha256(data).digest())
    cache = cache or cache_directory()
    return toolchain, cache / digest.hexdigest() / "extract"


def extractor_path(project, cache=None):
    return _extractor_location(project, cache)[1]


def cached_extractor(project, cache=None):
    toolchain, binary = _extractor_location(project, cache)
    directory = binary.parent
    cache = directory.parent
    cache.mkdir(parents=True, exist_ok=True)
    pin = project / "lean-toolchain"
    command = ["elan", "run", toolchain]
    with directory.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not binary.is_file():
            check_space(cache, EXTRACTOR_BUILD_ESTIMATE)
            with TemporaryDirectory(dir=cache) as stage:
                for path in EXTRACTOR_SOURCES:
                    shutil.copyfile(path, Path(stage) / path.name)
                try:
                    args = [*command, "lake", "build", "extract"]
                    if code := run_build(args, stage, sys.stdout):
                        raise subprocess.CalledProcessError(code, args)
                except subprocess.CalledProcessError as exc:
                    raise ValueError(f"Extractor build failed with {toolchain} from {pin}. "
                                     "Check the Lake diagnostics and extractor compatibility "
                                     "with the project's Lean version.") from exc
                directory.mkdir(exist_ok=True)
                (Path(stage) / ".lake/build/bin/extract").replace(binary)
    return binary
