"""The pack, manuscript and repair policy share one versioned copy."""
from pathlib import Path
import json
from types import SimpleNamespace

import pytest

import citation_sources as pins
from citation_inventory import CitationReview
from review_history import sha
from run_pipeline import PipelineError


PDF_URL = "https://arxiv.org/html/2401.12345v2"
MANUSCRIPT = f"""# An exposition

We use the finite bound [Avery, 2024, Lemma 2]({PDF_URL}).[^edition]
The group argument relies on [Baker, 1989](https://example.org/missing.pdf).
A local theorem has a note.[^mathematics]

[^edition]: The linked text is the preprint edition. The published article is elsewhere.
[^mathematics]: The finite case needs the diagonal argument.

## References

- Alice Avery. *A finite bound*. arXiv:2401.12345v2, 2024.
- Bert Baker. *A group bound*. [Author copy](https://example.org/missing.pdf), 1989.
"""

HTML = b"""<!DOCTYPE html><title>A finite bound</title>
<h1>A finite bound</h1><p>Alice Avery</p>
<p>arXiv:2401.12345v2 [math.CO] 2 Feb 2024</p>
<p>Lemma 2. The bound holds for every finite set.</p>"""


def fixture_pack(tmp_path):
    path = tmp_path / "manuscript.md"
    path.write_text(MANUSCRIPT)

    def fetch(url):
        match url:
            case "https://arxiv.org/pdf/2401.12345v2":
                return 200, PDF_URL, {"Content-Type": "text/html"}, HTML
            case "https://example.org/missing.pdf":
                return 404, url, {}, b""
            case _:
                raise AssertionError(url)

    return pins.build(tmp_path, path, fetch=fetch)


def test_build_rewrite_and_verify_the_same_edition(tmp_path, monkeypatch):
    records = fixture_pack(tmp_path)
    fetched = next(record for record in records.values() if record["status"] == "fetched")
    assert fetched["url"] == PDF_URL
    assert fetched["version"] == "arXiv:2401.12345v2"
    assert (fetched["title"], fetched["authors"], fetched["year"]) == ("A finite bound", ["Alice Avery"], 2024)
    assert (tmp_path / "sources" / fetched["key"] / "copy").read_bytes() == HTML
    source = pins.rewrite(MANUSCRIPT, records)
    assert f"Alice Avery. *A finite bound* (2024). Cited from [arXiv:2401.12345v2]({PDF_URL})." in source
    assert "[^mathematics]: The finite case needs the diagonal argument." in source
    assert "[^edition]" not in source
    assert pins.rewrite(source, records) == source

    round_dir = tmp_path / "release-review/v1"
    round_dir.mkdir(parents=True)
    packet = tmp_path / "packet"
    packet.mkdir()
    state = {"version": 1, "settling_policy": 7, "citation_model_sha256": "test",
             "source_pack_sha256": pins.policy_digest(tmp_path)}

    def denied(*_args, **_kwargs):
        pytest.fail("Pinned verification attempted a web fetch")

    monkeypatch.setattr("review_citations.fetch_text", denied)
    verifier = CitationReview(round_dir, state, source, source, {}, None, (), [], [])
    verifier.stage(packet)
    edition = json.loads((packet / "editions.json").read_bytes())
    assert sorted(edition) == [PDF_URL]
    text = (tmp_path / "sources" / fetched["key"] / "copy.txt").read_text()
    assert (packet / (sha(text.encode()) + ".txt")).read_text() == text
    assert "Lemma 2. The bound holds for every finite set." in text
    assert "Bert Baker" in pins.citation_note(records)
    assert pins.citation_note(records).count("not checked against a copy") == 1
    assert list(pins.cut_candidates(source, records)) == []


def test_cached_build_checks_original_hash_and_does_not_retry_unavailable(tmp_path):
    records = fixture_pack(tmp_path)
    path = tmp_path / "manuscript.md"
    pack = pins.build(tmp_path, path, fetch=lambda url: pytest.fail(f"Fetched again: {url}"))
    assert pins.citation_note(pack).count("not checked against a copy") == 1
    key = next(k for k, record in records.items() if record["status"] == "fetched")
    copy = tmp_path / "sources" / key / "copy"
    copy.chmod(0o600)
    copy.write_bytes(b"Changed source")
    with pytest.raises(PipelineError, match="Changed"):
        pins.load(tmp_path)


def test_only_edition_demands_and_final_access_gaps_close(tmp_path):
    records = fixture_pack(tmp_path)
    assert pins.policy_ruling("Check the print pagination and publication metadata.") == "outside the pinned referent"
    assert pins.policy_ruling("Check the journal version and correct its attribution.") is None
    meta = dict(url=PDF_URL, claim="A finite bound", locator="", key="Avery", kind="bibliography")
    assert pins.residue_ruling(records, [], [meta]) == "outside the pinned referent"
    assert pins.residue_ruling(records, [], [dict(meta, kind="citation", locator="Lemma 2")]) is None
    assert pins.residue_ruling(records, [], [dict(meta, url="https://example.org/missing.pdf", claim="A group bound")]) == (
        "not checked against a copy"
    )


def test_confirmed_claim_reuses_only_the_selected_bytes_and_locator(tmp_path):
    records = fixture_pack(tmp_path)
    chosen = next(r for r in records.values() if r["status"] == "fetched")
    request = dict(url=PDF_URL, claim="The bound holds for every finite set.", locator="Lemma 2", kind="citation")
    answer = dict(status="VERIFIED", request=request)
    evidence = [(answer, {"original": chosen["sha256"]}, Path("copy.txt"))]
    assert pins.residue_ruling(records, evidence, [request]) == "confirmed against the pinned copy"
    assert pins.residue_ruling(records, evidence, [dict(request, locator="Lemma 3")]) is None
    assert pins.residue_ruling(records, [(answer, {"original": "other"}, Path("copy.txt"))], [request]) is None


def test_edition_closure_survives_a_later_reader_and_changed_passage(tmp_path):
    from test_review_settling import finding, put, round_data
    from review_settling import project

    fixture_pack(tmp_path)
    root = tmp_path / "release-review"
    objection = "Check the print pagination."
    before = "The finite bound has an arXiv citation."
    after = "The finite bound carries a citation to the arXiv study."

    def read(n, sentence):
        row = finding(n, "journal", 1, sentence, objection)
        directory = round_data(root, n, sentence + "\n", [row])
        put(directory / "round.json", {"version": n, "source_pack_sha256": pins.policy_digest(tmp_path)})
        return directory, {**json.loads((directory / "disposition.json").read_text())}

    directory, original = read(1, before)
    first = project(directory, original)
    issue = next(iter(first["issues"].values()))
    assert (first["status"], issue["resolution"]) == ("ready for owner", "outside the pinned referent")
    directory, original = read(2, after)
    second = project(directory, original, first)
    assert second["blockers"] == []
    assert all(item["resolution"] == "outside the pinned referent" and
               not any(event["state"] == "reopened" for event in item["events"])
               for item in second["issues"].values())


def test_doi_routes_to_arxiv_before_an_author_mirror(tmp_path):
    manuscript = tmp_path / "input.md"
    manuscript.write_text("## References\n\n- Alice Avery. *A finite bound*. https://doi.org/10.1000/finite\n")
    [[key, *_]] = list(pins.bibliography(manuscript.read_text()))

    def fetch(url):
        if url == "https://api.crossref.org/works/10.1000/finite":
            result = {"message": {"relation": {"has-preprint": [{"id": "10.48550/arXiv.2401.12345v2"}]}}}
            return 200, url, {}, json.dumps(result).encode()
        if url == "https://arxiv.org/pdf/2401.12345v2":
            return 200, PDF_URL, {"Content-Type": "text/html"}, HTML
        pytest.fail(f"The DOI route already supplied the copy, but requested {url}")

    records = pins.build(tmp_path, manuscript, fetch=fetch, leads={key: ["https://example.org/author.pdf"]})
    assert records[key]["version"] == "arXiv:2401.12345v2"
    assert records[key]["sha256"] == sha(HTML)


def legacy_pending_pack(run):
    manuscript = run / "manuscript.md"
    manuscript.write_text(MANUSCRIPT)
    records = fixture_pack(run)
    key = next(key for key, row in records.items() if row["status"] == "unfetched")
    path = run / "sources" / key / "source.json"
    row = dict(records[key], status="pending")
    manifest = run / "sources/policy.json"
    from review_history import encoded
    policy = json.loads(manifest.read_bytes())
    policy["records"][key] = sha(encoded(row))
    for target, value in ((path, row), (manifest, policy)):
        target.chmod(0o600)
        target.write_bytes(encoded(value))
    return manuscript, key, manifest


def test_repin_selects_a_matching_local_pdf_and_preserves_frozen_round(tmp_path, monkeypatch):
    manuscript, key, manifest = legacy_pending_pack(tmp_path)
    before = manifest.read_bytes()
    old_digest = pins.policy_digest(tmp_path)
    original = pins.load(tmp_path)
    local = tmp_path / "local.pdf"
    local.write_bytes(b"%PDF-test")
    monkeypatch.setattr(pins.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        returncode=0, stdout=b"A group bound\nBert Baker\nPublished 1988\n\f"))

    def no_network(url):
        pytest.fail(f"Unexpected network request for {url}")

    updated = pins.repin(tmp_path, manuscript, leads={key: [str(local)]}, fetch=no_network)
    assert manifest.read_bytes() == before
    assert pins.policy_digest(tmp_path) != old_digest
    assert pins.round_pack(tmp_path / "release-review/v1", {"source_pack_sha256": old_digest}) == original
    assert updated == pins.load(tmp_path)
    assert updated[key]["status"] == "fetched"
    assert updated[key]["sha256"] == sha(local.read_bytes())
    assert all(updated[k] == row for k, row in original.items() if k != key)
    assert pins.repin(tmp_path, manuscript, leads={}, fetch=no_network) == updated
    candidate = pins.rewrite("Baker (1989) established the bound.\n\n" + MANUSCRIPT, updated)
    state = {"version": 1, "settling_policy": 7, "citation_model_sha256": "test",
             "source_pack_sha256": pins.policy_digest(tmp_path)}
    review = CitationReview(tmp_path / "release-review/v1", state, candidate, candidate, {}, None, (), [], [])
    narrative = next(row for row in review.rows if row["key"] == "Baker, 1989")
    assert narrative["urls"] == [local.as_uri()]
    assert narrative["hold"] == ""
    assert review.resolve(local.as_uri())


def test_repin_records_why_a_scan_is_unavailable(tmp_path, monkeypatch):
    manuscript, key, _ = legacy_pending_pack(tmp_path)
    local = tmp_path / "scan.pdf"
    local.write_bytes(b"%PDF-scan")
    monkeypatch.setattr(pins.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        returncode=0, stdout=b"\n\f\n\f"))
    records = pins.repin(tmp_path, manuscript, leads={key: [str(local)]})
    assert records[key]["status"] == "unfetched"
    assert "no text layer" in records[key]["reason"]
    request = dict(url="https://example.org/missing.pdf", claim="A group bound",
                   kind="citation", locator="Lemma 4")
    assert pins.residue_ruling(records, [], [request]) == pins.UNAVAILABLE
    candidate = MANUSCRIPT.replace(
        "[Baker, 1989](https://example.org/missing.pdf)",
        "[Baker, 1989, Lemma 4](https://example.org/missing.pdf#page=3)"
        " and Baker (1989, Theorem 7)",
    )
    rewritten = pins.rewrite(candidate, records)
    assert "[Baker, 1989](https://example.org/missing.pdf) and Baker (1989)" in rewritten
    assert "Avery, 2024, Lemma 2" in rewritten
    assert pins.rewrite(rewritten, records) == rewritten


def test_fresh_cached_build_seals_missing_sources_as_unfetched(tmp_path):
    path = tmp_path / "manuscript.md"
    path.write_text(MANUSCRIPT)
    records = pins.build(tmp_path, path, offline=True)
    assert {row["status"] for row in records.values()} == {"unfetched"}
    assert all(row["reason"] for row in records.values())
    assert pins.load(tmp_path) == records


def test_repin_records_a_mismatch_and_keeps_both_pack_digests(tmp_path, monkeypatch):
    from review_history import encoded

    manuscript, key, manifest = legacy_pending_pack(tmp_path)
    directory = tmp_path / "release-review/v1"
    directory.mkdir(parents=True)
    (directory.parent / "current.json").write_bytes(encoded({"version": 1}))
    prior = pins.policy_digest(tmp_path)
    state = {"version": 1, "source_pack_sha256": prior}
    url = "https://example.org/wrong.pdf"
    monkeypatch.setattr(pins, "extract_copy", lambda *args: ("application/pdf", "Another work\nBert Baker"))
    records = pins.repin(tmp_path, manuscript, leads={key: [url]},
                        fetch=lambda lead: (200, lead, {}, b"%PDF-other"))
    assert "did not pass" in records[key]["reason"]
    active = pins.policy_digest(tmp_path)
    assert pins.repair_repin_digest(directory, state) == active
    assert pins.repair_repin_digest(directory, dict(state, source_pack_sha256=active)) is None
    assert pins.repair_repin_digest(directory, dict(state, version=2)) is None
    assert pins.round_pack(directory, state)[key]["status"] == "pending"
    assert pins.round_pack(directory, dict(state, source_pack_sha256=active)) == records
    assert json.loads(manifest.read_bytes())["records"][key] != sha(encoded(records[key]))

    from repair_batches import Batch
    from repair_routing import classify
    item = dict(url="", key="Baker, 1989", claim="A claim cites Baker", locator="Theorem 7", line=2,
                reason="No source URL or DOI for Baker, 1989")
    row = dict(id="citation/locator", blocker="Check Theorem 7", lines=[2])
    batch = Batch(1, [row], {}, dict(by_obligation={row["id"]: [1]}, citation_rows={1: item}), "", {})
    old = classify(row, batch, "", "", None)
    new = classify(row, batch, "", "", None, repinned=records)
    assert old.requests == ()
    assert new.requests[0]["kind"] == "citation"
    assert pins.residue_ruling(records, [], new.requests) == pins.UNAVAILABLE
