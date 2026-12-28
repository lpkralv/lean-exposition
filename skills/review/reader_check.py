"""Keep one optional comparison's questions and stopping decision across sessions."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, text):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as f:
        f.write(text)
    os.replace(f.name, path)


def render(state):
    lines = ["# Reader comparison", "", f"Status: {state['status']}", "",
             "This record gives no formal clearance or publication approval.", ""]
    if state["reference"]:
        lines += ["Reference SHA-256: " + state["reference"], ""]
    if state["questions"]:
        lines += ["## Questions", ""]
    for key, question in state["questions"].items():
        mark = " " if key in state["open"] else "x"
        lines.append(f"- [{mark}] {key}. {question}")
    for item in state["history"]:
        lines += ["", f"## {item['scope']}", "", "Candidate SHA-256: " + item["digest"], "",
                  item["change"]]
        if "evidence" in item:
            lines += ["", item["evidence"], "", "Closed here: " + (", ".join(item["closed"]) or "none")]
    lines += ["", "## Next step", "", state["reason"], ""]
    return "\n".join(lines)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def update(state, args):
    if args.action == "status":
        require(state, "No comparison recorded.")
        return
    if args.action == "begin":
        candidate = digest(args.paper)
        ref = digest(args.reference) if args.reference else None
        require(candidate != ref, "The candidate and reference are identical.")
        if not state:
            questions = {str(i): q for i, q in enumerate(args.test, 1)}
            require(questions, "Define observable tests first, or park the comparison.")
            state.update(reference=ref, questions=questions, open=list(questions), history=[])
            scope = "Initial comparison"
        else:
            require(state["status"] == "repair", state["reason"])
            require(not args.test and state["reference"] == ref, "Keep the original questions and reference.")
            require(candidate not in {item["digest"] for item in state["history"]},
                    "Already reviewed these bytes. Reuse the saved evidence.")
            require(args.change, "Describe the repair to an open question before a targeted check.")
            scope = "Targeted check"
        state["history"].append(dict(scope=scope, digest=candidate, change=args.change or "Initial draft."))
        state.update(status="pending", reason="Collect the existing reports. Do not start another comparison.")
        return

    if args.action == "park":
        # Import a pre-existing stall without inventing retrospective tests or verdicts.
        ref = digest(args.reference) if args.reference else None
        if state:
            require(state["status"] == "repair", "Already recorded. Use status or finish the pending comparison.")
            require(state["reference"] == ref, "Keep the original reference.")
        else:
            state.update(reference=ref, questions={}, open=[], history=[])
        state["history"].append(dict(scope="Local assessment", digest=digest(args.paper), change=args.evidence))
        state.update(status="parked", reason=args.reason)
        return

    require(state and state["status"] == "pending", "No pending comparison.")
    item = state["history"][-1]
    require(item["digest"] == args.sha, "Report does not match the pending candidate SHA-256.")
    require(set(args.close) <= set(state["open"]), "Close only open questions from this comparison.")
    item.update(evidence=args.evidence, closed=sorted(set(args.close)))
    state["open"] = [key for key in state["open"] if key not in args.close]
    if args.stop:
        state.update(status="parked", reason=args.stop)
    elif not state["open"]:
        state.update(status="complete", reason="All listed questions closed. Stop optional reads.")
    elif len(state["history"]) > 1 and not args.close:
        state.update(status="parked", reason="The repair closed no original question. Stop optional reads.")
    else:
        state.update(status="repair", reason="Repair only the remaining questions. Check the changed passages.")


def nonempty(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("Supply nonempty text.")
    return value.strip()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("folder", type=Path, help="stable private folder for this comparison")
    actions = cli.add_subparsers(dest="action", required=True)
    actions.add_parser("status")
    begin = actions.add_parser("begin")
    park = actions.add_parser("park")
    for action in (begin, park):
        action.add_argument("paper", type=Path)
        action.add_argument("--reference", type=Path)
    begin.add_argument("--test", action="append", default=[], type=nonempty)
    begin.add_argument("--change", type=nonempty)
    park.add_argument("--reason", type=nonempty, required=True)
    finish = actions.add_parser("finish")
    finish.add_argument("sha")
    finish.add_argument("--close", action="append", default=[])
    finish.add_argument("--stop", type=nonempty, help="reason the remaining choice cannot be settled")
    for action in (finish, park):
        action.add_argument("--evidence", type=nonempty, required=True)
    args = cli.parse_args()
    folder = args.folder
    folder.mkdir(parents=True, exist_ok=True)
    record = folder / "comparison.json"
    report = folder / "ISSUES.md"
    with (folder / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        require(record.exists() or not report.exists(), "Existing issues without history. Reconcile before use.")
        state = json.loads(record.read_text()) if record.exists() else {}
        update(state, args)
        if args.action != "status":
            save(record, json.dumps(state, indent=2, ensure_ascii=False) + "\n")
        save(report, render(state))
        last = state["history"][-1]
        if args.action == "begin":
            print(f"Reserved {last['scope']} for {last['digest']}\nOpen questions: {', '.join(state['open'])}")
        elif args.action == "status":
            print(render(state))
        else:
            print(f"{state['status']} {last['digest']}\n{state['reason']}\n{report}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as error:
        sys.exit(f"Comparison stopped. {error}")
