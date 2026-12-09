"""Resolve manuscript references using the frozen Lean build's source coordinates."""

import os
import re
import subprocess
from urllib.parse import unquote, urlsplit

from run_pipeline import PipelineError, input_hash, read_record


def repository_origin(config):
    url = (config.provenance or {}).get("lean_repository")
    if not url:
        try:
            origin = subprocess.run(["git", "-C", config.archive, "remote", "get-url", "origin"],
                                    capture_output=True, text=True)
        except FileNotFoundError:
            return ""
        url = re.sub(r"^git@([^:]+):", r"https://\1/", origin.stdout.strip())
    # Freeze only public repository coordinates. Remotes can contain credentials.
    parsed = urlsplit(url)
    if parsed.scheme not in {"https", "http", "ssh"} or not parsed.hostname:
        return ""
    host = parsed.hostname
    if parsed.port and parsed.scheme != "ssh":
        host += f":{parsed.port}"
    return f"https://{host}{parsed.path.rstrip('/').removesuffix('.git')}"


class LeanReferences:
    def __init__(self, inputs, hashes, repository, archive):
        def frozen(name):
            path = inputs / name
            if name not in hashes or input_hash(path, "citation verification") != hashes[name]:
                raise PipelineError(f"Changed frozen input: {name}")
            return path

        coverage = read_record(frozen("evidence/coverage.json"))
        provenance = frozen("evidence/PROVENANCE.md").read_text()
        self.files = {p: int(n) for p, n in re.findall(r"^- (.+\.lean) \((\d+) lines\)$", provenance, re.M)}
        self.declarations = coverage["declarations"]
        self.namespaces = {name.split(".")[0] for name in self.declarations if "." in name}
        self.revision = coverage.get("revision")
        self.prefix = coverage.get("project_subdir") or ""
        self.repository = urlsplit(repository)
        self.archive = archive

    def target(self, url):
        if not self.revision or not self.repository.netloc:
            return None
        link = urlsplit(url)
        repo = self.repository.path.rstrip("/") + "/"
        if link.netloc.lower() == self.repository.netloc.lower():
            if not link.path.startswith(repo):
                return None
            route = re.match(r"(?:-/)?(?:blob|raw|tree)/", link.path[len(repo):])
            if not route:
                return None
            prefix = repo + route[0]
        elif self.repository.hostname == "github.com" and link.netloc.lower() == "raw.githubusercontent.com":
            prefix = repo
        else:
            return None
        if link.path.startswith(prefix):
            rev, _, path = link.path[len(prefix):].partition("/")
            if re.fullmatch("[a-fA-F0-9]{7,64}", rev) and self.revision.startswith(rev):
                return unquote(path), link.fragment
        return None

    def check_url(self, url):
        target = self.target(url)
        if target is None:
            return False
        path, fragment = target
        if any(part in {"", ".", ".."} for part in path.split("/")):
            raise PipelineError(f"Invalid pinned repository path: {path}")
        if path.endswith(".lean"):
            if not path.startswith(self.prefix):
                raise PipelineError(f"Lean citation outside frozen build closure: {path}")
            self.check_file_anchor(path[len(self.prefix):], fragment)
        else:
            # Project documentation can be cited alongside the formalization.
            # Resolve its blob in the immutable local Git tree at the build revision.
            command = ["git", "-C", self.archive, "cat-file"]
            obj = f"{self.revision}:{path}"
            env = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
            blob = subprocess.run([*command, "-t", obj], capture_output=True, env=env)
            if blob.returncode or blob.stdout.strip() != b"blob":
                raise PipelineError(f"Missing pinned repository file: {path}")
            if fragment.startswith("L"):
                body = subprocess.run([*command, "blob", obj], capture_output=True, env=env, check=True)
                self.check_lines(path, self.line_fragment(fragment), len(body.stdout.splitlines()))
        return True

    @staticmethod
    def line_fragment(fragment):
        match = re.fullmatch(r"L\d+(?:-L?\d+)?(?:,L?\d+(?:-L?\d+)?)*", fragment)
        if not match:
            raise PipelineError(f"Invalid frozen Lean line anchor: {fragment}")
        return fragment.replace("L", "")

    def check_file_anchor(self, path, fragment):
        self.check_file(path, self.line_fragment(fragment) if fragment else "")

    def check_file(self, path, lines):
        if path not in self.files:
            raise PipelineError(f"Lean citation outside frozen build closure: {path}")
        if lines:
            self.check_lines(path, lines, self.files[path])

    @staticmethod
    def check_lines(path, lines, count):
        for item in lines.split(","):
            span = re.fullmatch(r"(\d{1,12})(?:\s*[-–—]\s*(\d{1,12}))?", item.strip())
            if not span or not 1 <= int(span[1]) <= int(span[2] or span[1]) <= count:
                raise PipelineError(f"Invalid frozen Lean line: {path}:{item.strip()}")

    def check_key(self, key, bibliography):
        key = key.removeprefix("@").strip("`")
        if key in bibliography:
            return False
        if re.match(r"(?:https?:)?//", key, re.I):
            return False
        path = re.fullmatch(r"([^\s:#]+\.lean)(?::(.+)|#(L.+))?", key)
        if path:
            self.check_file(path[1], self.line_fragment(path[3]) if path[3] else path[2])
            return True
        if key in self.declarations:
            decl = self.declarations[key]
            if not decl.get("file") or not decl.get("lines"):
                raise PipelineError(f"Missing frozen Lean declaration location: {key}")
            start, end = decl["lines"]
            self.check_file(decl["file"], f"{start}-{end}")
            return True
        if re.fullmatch(r"[\w']+(?:\.[\w']+)+", key) and key.split(".")[0] in self.namespaces:
            raise PipelineError(f"Unknown frozen Lean declaration: {key}")
        return False
