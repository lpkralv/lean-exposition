"""Publish managed bundle files under a destination lock."""
import fcntl
import hashlib
import os
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

MANIFEST = "MANIFEST.txt"

# Session labels use a lowercase agent ID and a capitalized name.
SESSION_NAME = r"(?<![\w-])[a-z][a-z0-9_-]*-[A-Z][A-Za-z0-9_-]*"
LEFTOVER_RE = re.compile(
    r"/(?i:volumes|users|private|tmp|home|mnt|media|root)(?![\w.-])"
    r"|(?<![\w.-])(?i:_scratch|\.wt)(?![\w.-])"
    r"|(?<![\w.-])(?i:scratch|worktrees?)/"
    r"|\bpipeline-work-"
    r"|" + SESSION_NAME
)

def fail(message):
    raise SystemExit(f"bundle: {message}")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def read_manifest(dest):
    """Return {relative path: sha256} from dest/MANIFEST.txt, validated."""
    entries = {}
    mf = dest / MANIFEST
    for line in mf.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, sep, rel = line.partition("  ")
        if not sep or not re.fullmatch(r"[0-9a-f]{64}", digest):
            fail(f"malformed line in {mf}: {line!r}")
        parts = Path(rel).parts
        if Path(rel).is_absolute() or ".." in parts or ".git" in parts or not parts:
            fail(f"unsafe path in {mf}: {rel!r}")
        if rel == MANIFEST or str(Path(rel)) != rel or rel in entries:
            fail(f"invalid or duplicate managed path in {mf}: {rel!r}")
        entries[rel] = digest
    if "exposition.md" not in entries:
        fail(f"{mf} does not identify an exposition bundle")
    return entries


def check_destination_path(dest, rel):
    path = dest / rel
    if path.is_symlink() or (path.exists() and not path.is_file()):
        fail(f"not a regular destination file: {path}")
    for parent in Path(rel).parents:
        directory = dest / parent
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            fail(f"not a regular destination directory: {directory}")


def prepare_dest(dest, replace, new_rels):
    """Check the destination and return the files to delete (checks only, deletes nothing)."""
    if dest.exists() and not dest.is_dir():
        fail(f"--dest is not a directory: {dest}")
    if dest.is_symlink():
        fail(f"refusing symlink destination: {dest}")
    for name in [MANIFEST, *new_rels]:
        check_destination_path(dest, name)
    existing = [p for p in dest.rglob("*") if p.is_file() or p.is_symlink()] if dest.exists() else []
    if not existing:
        return []
    if not replace:
        fail(f"--dest is not empty: {dest} (use --replace to redo an export)")
    managed = {}
    if (dest / MANIFEST).is_file():
        managed = read_manifest(dest)
    else:
        print(f"note: no {MANIFEST} in {dest}; nothing will be deleted", file=sys.stderr)
    to_delete = []
    for rel, digest in sorted(managed.items()):
        check_destination_path(dest, rel)
        p = dest / rel
        if not p.exists():
            continue
        if p.is_symlink() or not p.is_file():
            fail(f"manifest entry is not a regular file: {rel}")
        if sha256(p.read_bytes()) != digest:
            fail(f"{rel} changed since it was exported; refusing to delete it")
        to_delete.append(p)
    deleting = {p.resolve() for p in to_delete} | {(dest / MANIFEST).resolve()}
    for rel in new_rels:
        p = dest / rel
        if (p.exists() or p.is_symlink()) and p.resolve() not in deleting:
            fail(f"{rel} exists in --dest and is not an exported file; refusing to overwrite")
    return to_delete


def write_bundle(dest, out, replace, *, exact=False):
    """Preflight collisions and keep managed backups until the manifest is installed."""
    dest.mkdir(parents=True, exist_ok=True)
    directory = os.open(dest, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        managed = prepare_dest(dest, replace, out)
        manifest = dest / MANIFEST
        if exact:
            allowed = {*managed, manifest}
            directories = {parent for path in {*allowed, *(dest / name for name in out)} for parent in path.parents}
            for path in dest.rglob("*"):
                if path.is_symlink() or (path not in allowed and not (path.is_dir() and path in directories)):
                    fail(f"Unmanaged release destination entry: {path}")
        deleted = len(managed)
        if manifest.exists():
            managed.append(manifest)
        checksums = "".join(f"{sha256(data)}  {name}\n" for name, data in sorted(out.items()))
        with TemporaryDirectory(dir=dest) as temporary:
            stage = Path(temporary)
            moved, installed = [], []
            try:
                for old in managed:
                    backup = stage / "old" / old.relative_to(dest)
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    old.rename(backup)
                    moved.append((old, backup))
                for name, data in (out | {MANIFEST: checksums.encode()}).items():
                    target = dest / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with target.open("xb") as stream:
                        installed.append(target)
                        stream.write(data)
            except BaseException:
                for target in reversed(installed):
                    target.unlink()
                for old, backup in reversed(moved):
                    backup.rename(old)
                raise
        for path in managed:
            parent = path.parent
            while parent != dest:
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
        return deleted
    finally:
        os.close(directory)
