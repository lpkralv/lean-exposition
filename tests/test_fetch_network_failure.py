from pathlib import Path
from types import SimpleNamespace

import pytest

import citation_sources
import review_citations
from run_pipeline import PipelineError


@pytest.fixture
def offline(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(citation_sources.time, "sleep", lambda delay: None)
    monkeypatch.setattr(review_citations.socket, "getaddrinfo",
                        lambda *a, **kw: [(None, None, None, None, ("1.1.1.1", 443))])
    calls = []

    def response(args, **kwargs):
        url = args[-1]
        calls.append(url)
        if url.endswith("/slow"):
            return SimpleNamespace(returncode=22, stdout=b"429\n")
        if url.endswith("/down"):
            return SimpleNamespace(returncode=28, stdout=b"")
        if url.endswith("/redirect"):
            return SimpleNamespace(returncode=0, stdout=b"302\nhttps://example.org/redirect\n\nhttps://other.example.org/doc")
        Path(args[args.index("--output")+1]).write_bytes(b'{"message":{}}')
        return SimpleNamespace(returncode=0, stdout=f"200\n{url}\napplication/json\n".encode())

    monkeypatch.setattr(review_citations.subprocess, "run", response)
    return calls


def test_network_failure_marks_one_url_unfetched(offline):
    status, _, _, data = citation_sources.polite_fetch("https://example.org/down")
    assert status == 0 and data == b""


def test_throttle_still_stops_the_pin(offline):
    with pytest.raises(PipelineError, match="429"):
        citation_sources.polite_fetch("https://example.org/slow")


def test_source_pack_opens_without_separate_helper_and_reuses_bytes(offline):
    request = citation_sources.source_request(citation_sources.polite_fetch, ())
    url = "https://example.org/copy"
    assert request(url) == (200, url, {"Content-Type": "application/json"}, b'{"message":{}}')
    assert request(url)[0] == 200
    assert offline == [url]


def test_redirect_respects_excluded_hosts(offline):
    request = citation_sources.source_request(citation_sources.polite_fetch, ("other.example.org",))
    with pytest.raises(PipelineError, match="disallowed citation host"):
        request("https://example.org/redirect")
    assert offline == ["https://example.org/redirect"]
