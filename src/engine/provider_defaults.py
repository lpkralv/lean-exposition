"""Read native CLI model defaults without submitting a user turn."""

import asyncio
from dataclasses import replace
import json
import subprocess

from model_config import BACKEND_DEFAULT


async def codex_defaults(engine, cwd, env):
    process = await asyncio.create_subprocess_exec(
        "codex", "app-server", cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024)

    async def request(number, method, params):
        process.stdin.write(json.dumps(dict(id=number, method=method, params=params)).encode() + b"\n")
        await process.stdin.drain()
        while line := await process.stdout.readline():
            reply = json.loads(line)
            if reply.get("id") == number:
                return reply.get("result", {})
        return {}

    try:
        async with asyncio.timeout(8):
            await request(1, "initialize", {"clientInfo": {"name": "lean_exposition", "version": "1"}})
            catalog = await request(2, "model/list", {})
            for model in catalog.get("data", []):
                if model.get("id") == engine.model or (engine.model == BACKEND_DEFAULT and model.get("isDefault")):
                    return model["id"], model.get("defaultReasoningEffort")
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()
    return None, None


def claude_defaults(engine, cwd, env):
    argv = ["claude", "-p", "--no-session-persistence", "--setting-sources", "",
            "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands",
            "--tools", "", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
    if engine.model != BACKEND_DEFAULT:
        argv += ["--model", engine.model]
    controls = [dict(type="control_request", request_id=kind, request=dict(subtype=kind))
                for kind in ("initialize", "get_settings")]
    result = subprocess.run(argv, cwd=cwd, env=env, input="".join(json.dumps(c) + "\n" for c in controls),
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=8)
    for line in result.stdout.splitlines():
        response = json.loads(line).get("response", {})
        if response.get("request_id") == "get_settings":
            applied = response.get("response", {}).get("applied", {})
            return applied.get("model"), applied.get("effort")
    return None, None


def native_engine(engine, cwd, env):
    if BACKEND_DEFAULT not in (engine.model, engine.effort):
        return engine
    try:
        if engine.backend == "claude":
            model, effort = claude_defaults(engine, cwd, env)
        elif engine.backend == "codex":
            model, effort = asyncio.run(codex_defaults(engine, cwd, env))
        else:
            return engine
    except (OSError, TimeoutError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError, AttributeError):
        # Older CLIs can execute prompts without providing a settings protocol.
        return engine
    updates = {field: value for field, value in (("model", model), ("effort", effort))
               if getattr(engine, field) == BACKEND_DEFAULT and isinstance(value, str) and value.strip()}
    return replace(engine, **updates)
