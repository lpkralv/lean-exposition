"""Verify worker-supplied interface signatures against the copied project's oleans."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "pipeline"))
from model_json import parse_model_json


# Only declaration identifiers from the compiled graph enter a Lean command.
IDENT = r"(?:[^\W\d][\w'!?]*|«[^«»\r\n]+»)"
LEAN_NAME = re.compile(rf"{IDENT}(?:\.{IDENT})*")


def verified_statements(db, project, file, interfaces, root):
    context = f"{file} (run root {root})"
    matched = ", ".join(sorted(interfaces)) or "none"
    expected_names = {
        row["name"] for row in db.execute("select id, name from nodes") if row["id"] in interfaces
    }
    try:
        supplied = parse_model_json(file.read_text(), expected_fields=expected_names)
    except (OSError, ValueError) as error:
        raise ValueError(f"{context}, interfaces {matched}: {error}") from error
    if not isinstance(supplied, dict):
        raise ValueError(f"{context}: expected an object keyed by interface root (matched: {matched})")
    statements = {}
    for node, name, printed in compiled_declarations(db, project, interfaces, context):
        if not re.match(re.escape(name) + r"(?=[.\s({\[])", printed):
            raise ValueError(f"{context}: no compiled signature for {name}")
        statement = "theorem " + printed
        if supplied.get(name) != statement:
            raise ValueError(f"{context}: missing or mismatched compiled signature for {name}")
        statements[node] = statement
    return statements


def compiled_declarations(db, project, nodes, context, *, bodies=False):
    by_module = {}
    for row in db.execute("select id, name, module from nodes"):
        if row["id"] in nodes:
            by_module.setdefault(row["module"], []).append((row["id"], row["name"]))

    project_root = project.resolve()
    for module, entries in by_module.items():
        names = [name for _, name in entries]
        location = f"{context}, {module} ({', '.join(names)})"
        if not all(LEAN_NAME.fullmatch(name) for name in [module, *names]):
            raise ValueError(f"{location}: invalid Lean declaration or module name")
        # Use the same project library Pass A indexed, before dependency search paths.
        relative, = db.execute("select olean from modules where name=?", (module,)).fetchone()
        suffix = Path(*module.split(".")).with_suffix(".olean")
        if not relative:
            raise ValueError(f"{location}: missing compiled module {relative}")
        olean = (project_root / relative).resolve()
        if not olean.is_relative_to(project_root):
            raise ValueError(f"{location}: compiled module {olean} is outside copied project {project_root}")
        if not olean.is_file() or olean.relative_to(project_root).parts[-len(suffix.parts):] != suffix.parts:
            raise ValueError(f"{location}: missing compiled module {relative}")
        library = olean.parents[len(suffix.parts) - 1]
        env = os.environ.copy()
        search = env.get("LEAN_PATH", "")
        try:
            if (project / "lakefile.toml").is_file():
                result = subprocess.run(["lake", "env", "printenv", "LEAN_PATH"], cwd=project,
                                        capture_output=True, text=True, check=True)
                search = result.stdout.strip()
            env["LEAN_PATH"] = os.pathsep.join(filter(None, [str(library), search]))
            commands = [f"import {module}", "set_option pp.maxSteps 1000000"]
            if bodies:
                commands.append("set_option pp.proofs true")
            first_line = len(commands) + 1
            directive = "#print" if bodies else "#check"
            commands.extend(f"{directive} {name}" for name in names)
            result = subprocess.run(["lean", "--json", "--stdin"], input="\n".join(commands) + "\n",
                                    cwd=project, env=env, capture_output=True, text=True, check=True)
        except subprocess.CalledProcessError as error:
            raise ValueError(f"{location}: Lean verification failed: {error.stderr or error.stdout}") from error
        except OSError as error:
            raise ValueError(f"{location}: {error}") from error
        messages = [json.loads(line) for line in result.stdout.splitlines()]
        for line, (node, name) in enumerate(entries, first_line):
            printed = [msg["data"] for msg in messages if msg["severity"] == "information"
                       and msg["pos"]["line"] == line]
            if len(printed) != 1:
                raise ValueError(f"{context}: missing Lean output for {name} in {module}")
            yield node, name, printed[0]
