"""Keep owner approval on the digest-bound release CLI path."""
import json
from pathlib import Path
import sys

event = json.load(sys.stdin)
target = Path(event["tool_input"]["file_path"]).expanduser()
if not target.is_absolute():
    target = Path(event["cwd"]) / target

if target.name == "owner-approval.json" or target.resolve().name == "owner-approval.json":
    print("Owner approval is set by the owner. Ask them to use approve-release.", file=sys.stderr)
    sys.exit(2)
