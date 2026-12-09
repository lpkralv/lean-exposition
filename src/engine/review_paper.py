"""Pin a GitHub source paper and prepare its page-numbered review evidence."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re
import subprocess
from urllib.parse import quote

from run_pipeline import PipelineError

PDF = "evidence/source-paper.pdf"
TEXT = "evidence/source-paper.txt"
URL = "evidence/source-paper.url"
PAPER_FILES = {PDF, TEXT, URL}


def paper_urls(url):
    owner, repo, _, path = url.removeprefix("https://github.com/").split("/", 3)
    return {url, f"https://github.com/{owner}/{repo}/raw/{path}", f"https://raw.githubusercontent.com/{owner}/{repo}/{path}"}


@dataclass
class SourcePaper:
    data: bytes
    url: str

    @classmethod
    def load(cls, path):
        path = path.resolve()

        def git(*args):
            result = subprocess.run(["git", "-C", str(path.parent), *args], capture_output=True)
            if result.returncode:
                raise PipelineError("--source-pdf requires a PDF tracked at HEAD in a GitHub checkout")
            return result.stdout

        root = Path(git("rev-parse", "--show-toplevel").decode().strip())
        revision = git("rev-parse", "HEAD").decode().strip()
        origin = git("remote", "get-url", "origin").decode().strip().rstrip("/").removesuffix(".git")
        repo = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([\w.-]+/[\w.-]+)", origin)
        if not repo:
            raise PipelineError("--source-pdf requires a GitHub origin")
        relative = path.relative_to(root).as_posix()
        data = path.read_bytes()
        if git("cat-file", "blob", f"{revision}:{relative}") != data:
            raise PipelineError("--source-pdf differs from its pinned Git blob")
        return cls(data, f"https://github.com/{repo[1]}/blob/{revision}/{quote(relative)}")

    def freeze(self, inputs, hashes):
        try:
            converted = subprocess.run(["pdftotext", "-enc", "UTF-8", "-", "-"], input=self.data,
                                       capture_output=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise PipelineError(f"Cannot extract --source-pdf with pdftotext: {error}") from error
        if converted.returncode or not converted.stdout.strip():
            raise PipelineError("pdftotext could not extract readable text from --source-pdf")
        pages = converted.stdout.decode().removesuffix("\f").split("\f")
        text = "\n".join(f"=== PDF page {i} ===\n{page}" for i, page in enumerate(pages, 1))
        for name, content in ((PDF, self.data), (TEXT, text.encode()), (URL, self.url.encode())):
            dest = inputs / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
            dest.chmod(0o444)
            hashes[name] = sha256(content).hexdigest()
