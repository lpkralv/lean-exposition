"""Persist editorial limitations without changing the checked manuscript."""

import fcntl
import json

from model_config import PipelineError


def record(run, trigger, detail, *, status=None):
    journal = run / "editorial-issues.jsonl"
    path = run / "ISSUES.md"
    if journal.is_symlink() or path.is_symlink():
        raise PipelineError("The editorial issue log is linked outside the run.")
    if status == "resolved" and not journal.is_file():
        return
    entry = dict(trigger=trigger, detail=" ".join(str(detail).split()))
    if status is not None:
        entry["status"] = status
    row = json.dumps(entry, ensure_ascii=True)
    with journal.open("a+", encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        history = stream.readlines()
        if status is None:
            changed = row + "\n" not in history
        else:
            previous = next((json.loads(line) for line in reversed(history)
                             if json.loads(line)["trigger"] == trigger), None)
            changed = (previous != entry and
                       (status != "resolved" or previous and previous.get("status") != "resolved"))
        if changed:
            stream.write(row + "\n")
            stream.flush()
        elif not history:
            return
    with journal.open(encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        from review_history import publish
        previous = path.read_text() if path.is_file() else "# Known issues\n"
        publish(run, path, (previous.split("\n## Editorial and tool issues\n", 1)[0].rstrip()
                            + section(run)).encode())


def section(run, *, trigger=None):
    journal = run / "editorial-issues.jsonl"
    if not journal.exists():
        return ""
    rows = [json.loads(line) for line in journal.read_text().splitlines()]
    latest = {row["trigger"]: index for index, row in enumerate(rows) if "status" in row}
    rows = [row for index, row in enumerate(rows) if latest.get(row["trigger"], index) == index]
    if trigger is not None:
        rows = [row for row in rows if row["trigger"] == trigger]
    if not rows:
        return ""
    return "\n\n## Editorial and tool issues\n\n" + "".join(
        f"- {row['detail']}\n" if row.get("status") == "resolved"
        else f"- {row['trigger']}. {row['detail']}\n" for row in rows)
