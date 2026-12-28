"""Record the unit, value and call cost of a reply validation decision."""

import fcntl
import json

from model_config import PipelineError


class UnusableReply(PipelineError):
    """The transport completed but supplied no readable response."""


class UnresolvedReviewFinding(PipelineError):
    """Review raised a substantive objection that remains unresolved."""


def decide(run, stage, severity, unit, reason, *, calls=0, needed=True, exhausted=False, repaired=False):
    """Spend one call on an unusable reply or a targeted substantive check."""
    worth = int(needed and not repaired and severity in {"item", "structural"})
    dispatch = 0 < calls <= worth and not exhausted
    action = ("retry" if severity == "structural" else "targeted follow-up") if dispatch else (
        "recovered locally" if repaired else "cleanup" if severity == "cosmetic" else "retain unresolved")
    if run is not None:
        row = dict(stage=stage, severity=severity, unit=unit, reason=reason,
                   calls=calls, value_in_calls=worth, action=action, exhausted=exhausted)
        entry = json.dumps(row, ensure_ascii=True, sort_keys=True) + "\n"
        decisions = run / "validation-decisions.jsonl"
        cleanup = run / "CLEANUP.md"
        if decisions.is_symlink() or cleanup.is_symlink():
            raise PipelineError("Linked validation output")
        with decisions.open("a+", encoding="utf-8") as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            log.seek(0)
            if entry not in log:
                log.write(entry)
                log.flush()
                if action == "cleanup":
                    with cleanup.open("a", encoding="utf-8") as notes:
                        if notes.tell() == 0:
                            notes.write("# Cleanup for a later revision\n\n")
                        message = " ".join(reason.split())
                        notes.write(f"- {stage} ({unit}). {message}\n")
    return dispatch


def run_for(attempts):
    path = getattr(attempts, "path", None)
    return path.parent if path is not None else None


def word_cosmetic(count, limit):
    return limit < count and count * 10 <= limit * 11



def terminal_period_only(before, after):
    """Match a complete passage with or without one terminal prose period."""
    left, right = before.rstrip(), after.rstrip()
    return left != right and bool(left and right) and left.removesuffix(".").rstrip() == right.removesuffix(".").rstrip()
