"""Build an authenticated environment for a local provider CLI."""

import json
import os
import subprocess

from model_config import PipelineError


def claude_login(cwd, role, refuse_api_key=True):
    if refuse_api_key and os.environ.get("ANTHROPIC_API_KEY"):
        raise PipelineError(f"{role}: unset ANTHROPIC_API_KEY to use the Claude subscription login")
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_"))
           and key not in {"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDECODE", "CLAUDE_CODE_SIMPLE"}}
    if not refuse_api_key and os.environ.get("ANTHROPIC_API_KEY"):
        env["ANTHROPIC_API_KEY"] = os.environ["ANTHROPIC_API_KEY"]
    auth = subprocess.run(["claude", "auth", "status", "--json"], cwd=cwd, env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False)
    try:
        status = json.loads(auth.stdout)
    except (ValueError, TypeError):
        status = {}
    if (auth.returncode or not isinstance(status, dict) or status.get("loggedIn") is not True
            or (refuse_api_key and status.get("authMethod") != "claude.ai")):
        login = "subscription" if refuse_api_key else "provider"
        raise PipelineError(f"{role}: Claude requires a local {login} login. Run claude auth login.")
    return env


def codex_login(cwd, refuse_api_key=True):
    # Keep the same authentication environment for the probe and its admitted jobs.
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(("OPENAI_", "AZURE_OPENAI_"))
           and not name.upper().endswith(("API_KEY", "APIKEY", "AUTH_TOKEN", "ACCESS_TOKEN"))
           and not name.startswith("CODEX_API_KEY")}
    if not refuse_api_key:
        key = os.environ.get("CODEX_API_KEY") or os.environ.get("OPENAI_API_KEY")
        if key:
            env["CODEX_API_KEY"] = key
    auth = subprocess.run(["codex", "login", "status"], cwd=cwd, env=env, capture_output=True,
                          text=True, stdin=subprocess.DEVNULL, timeout=30)
    lines = (auth.stdout + "\n" + auth.stderr).lower().splitlines()
    prefixes = ("logged in using chatgpt",)
    if not refuse_api_key:
        prefixes += ("logged in using an api key", "logged in using api key", "api key configured")
        # login status inspects the credential store. exec also accepts an
        # explicit key without a stored login, validating it on the first call.
        if env.get("CODEX_API_KEY") and any(line.strip() == "not logged in" for line in lines):
            return env
    if auth.returncode or not any(line.strip().startswith(prefixes) for line in lines):
        login = "ChatGPT" if refuse_api_key else "Codex"
        raise PipelineError(f"Codex requires a local {login} login. Run codex login.")
    return env
