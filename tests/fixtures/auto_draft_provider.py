"""Drafting half of the local Claude/Codex stand-in used by the auto driver test."""
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

if "jobs" in Path.cwd().parts:
    folder = next(p for p in (Path.cwd(), *Path.cwd().parents) if p.parent.name == "jobs")
    step = re.sub(r"-r[0-9]+$", "", folder.name.split("-", 1)[1])
    task = sys.stdin.read()
    files = logical_files(task)
    if "claims.json" in files:
        step = "claimcheck"
    stub = Path(os.environ["STUB_PATH"])
    fixture = compile(stub.read_bytes(), str(stub), "exec")
    seed = Path(os.environ["SEED_PAPER"]).read_bytes() if step == "writer" else None
    claude = Path(sys.argv[0]).name == "claude"
    named_packet(task)
    with TemporaryDirectory() as temp:
        response = Path(temp) / "reply"
        previous = next((name for name in files if name.startswith("previous/assembled")), "")
        sys.argv[1:] = [step, str(response), previous]
        try:
            exec(fixture, {"__file__": str(stub)})
        except SystemExit as error:
            assert error.code in (0, None)
        # This is the harness transporting its own output, outside the model's file tool.
        with open(response) if response.exists() else open(os.devnull) as stream:
            message = stream.read() or "Done."
    if claude and step == "review" and "The packet paths above are supplied by the runner." not in task:
        message = "I couldn't read the manuscript file."
    if seed is not None:
        Path("assembled.md").write_bytes(seed)
    if not claude:
        print(json.dumps(dict(type="item.completed", item=dict(type="agent_message", text=message))))
    else:
        print(json.dumps([dict(subtype="init", apiKeySource="none"),
                          dict(type="result", subtype="success", result=message)]))
    sys.exit()
