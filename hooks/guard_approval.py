"""Keep owner approval on the digest-bound release CLI path."""
import json
from pathlib import Path
import sys

event = json.load(sys.stdin)
protected = {"owner-approval.json", ".approval-key"}
params = event["tool_input"]
if event.get("tool_name") == "Bash":
    denied = any(name in params["command"] for name in protected)
else:
    target = Path(event["cwd"]) / Path(params["file_path"]).expanduser()
    denied = target.name in protected or target.resolve().name in protected

if denied:
    print("Owner approval is set by the owner. Ask them to use approve-release.", file=sys.stderr)
    sys.exit(2)
