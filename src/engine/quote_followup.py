"""Keep bound batch replies and send quote failures through one capped dispatch."""


from reply_policy import decide, run_for
from portable_build import write_json
from run_pipeline import PipelineError, input_hash, read_record


def resolve(directory, stage, accepted, rejected, followup, *, check_budget=None, attempts=None):
    """Replace only rejected items. Keep the initial reply as dispatch evidence."""
    if not rejected:
        return accepted
    if not decide(run_for(attempts), stage, "item", ", ".join(sorted(rejected)),
                  "Missing or unbound substantive evidence", calls=1):
        return accepted
    folder = directory / stage
    path = folder / "quote-failures.json"
    write_json(path, rejected)
    if check_budget is not None:
        check_budget()
    from review_revision import ValidationFailure
    try:
        corrected = followup(path, tuple(sorted(rejected)))
    except ValidationFailure as error:
        decide(run_for(attempts), stage, "item", ", ".join(sorted(rejected)), str(error), exhausted=True)
        return accepted
    return accepted | corrected


def require_quotes(rejected):
    if rejected:
        raise PipelineError("\n".join(rejected.values()))


def effective_rows(directory, stage, rows):
    path = directory / f"{stage}-quote-followup/result.json"
    if not path.is_file():
        return rows
    published = read_record(directory / "disposition.json")
    if published:
        expected = published.get("hashes", {}).get(str(path.relative_to(directory.parent)))
        if expected is None:
            return rows
        if input_hash(path, "quote follow-up") != expected:
            raise PipelineError(f"Changed quote follow-up: {path}")
    replacements = {row["id"]: row for row in read_record(path).get("result", [])}
    return [replacements.get(row["id"], row) for row in rows]
