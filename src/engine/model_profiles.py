"""Build portable role assignments and freeze the caller's model selections."""

import json
import os
from pathlib import Path
import tomllib

from attempts import backend_status
from model_config import BACKEND_FAMILIES, LEVELS, PANEL_STEPS, PipelineError


PROFILES = ("session", "claude-only", "codex-only", "mixed")


def configured_defaults(backend):
    # Release packets disable provider settings for isolation. Carry only these
    # two scalars across that boundary, never tools, hooks or instructions.
    if backend == "codex":
        path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
        data = tomllib.loads(path.read_text()) if path.is_file() else {}
        profile = data.get("profile")
        if isinstance(profile, str):
            legacy = data.get("profiles", {}).get(profile, {})
            overlay = path.parent / f"{profile}.config.toml"
            if overlay.parent == path.parent and overlay.is_file():
                data.update(tomllib.loads(overlay.read_text()))
            else:
                data.update(legacy)
        return data.get("model"), data.get("model_reasoning_effort")
    path = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"
    data = json.loads(path.read_text()) if path.is_file() else {}
    if not isinstance(data, dict):
        raise PipelineError(f"Expected a settings object in {path}")
    return (os.environ.get("ANTHROPIC_MODEL") or data.get("model"),
            os.environ.get("CLAUDE_CODE_EFFORT_LEVEL") or data.get("effortLevel"))


def session_backend(args):
    backend = args.backend or os.environ.get("LEAN_EXPOSITION_BACKEND")
    if backend:
        if backend not in BACKEND_FAMILIES:
            raise PipelineError(f"Unknown session backend {backend!r}")
        return backend
    if os.environ.get("CODEX_THREAD_ID"):
        return "codex"
    if os.environ.get("CLAUDECODE"):
        return "claude"
    available = [name for name, reason in backend_status(args.project, args.refuse_api_key).items()
                 if reason is None]
    if len(available) == 1:
        return available[0]
    raise PipelineError("Pass --backend claude or --backend codex to select the session backend. "
                        "Use lean-exposition backends to inspect local logins.")


def profile_toml(args):
    profile = args.profile or "session"
    if profile == "session":
        author = session_backend(args)
    elif profile == "mixed":
        author = args.backend or "claude"
    else:
        author = profile.removesuffix("-only")
        if args.backend and args.backend != author:
            raise PipelineError(f"--backend {args.backend} conflicts with --profile {profile}")
    checker = author
    if profile == "mixed":
        checker = "codex" if author == "claude" else "claude"
    lines = [f"refuse_api_key = {str(args.refuse_api_key).lower()}"]
    for backend in dict.fromkeys((author, checker)):
        defaults = configured_defaults(backend)
        lines += [f"[models.{backend}]", f'backend = "{backend}"']
        for field, default in zip(("model", "effort"), defaults):
            choice = getattr(args, f"{backend}_{field}")
            if backend == author:
                choice = choice or getattr(args, field)
                if profile == "session":
                    choice = choice or os.environ.get("LEAN_EXPOSITION_" + field.upper())
            if (value := choice or default) is not None:
                lines.append(f"{field} = {json.dumps(value, ensure_ascii=False)}")

    lines += ["[levels]", *(f'{level} = "{checker if level == "standard" else author}"' for level in LEVELS)]
    pair = json.dumps([author, checker])
    members = f'[{{entry = "{author}", label = "reader-1"}}, {{entry = "{checker}", label = "reader-2"}}]'
    lines += ["[panels]", *(f"{step} = {members}" for step in PANEL_STEPS)]
    lines += ["[release]", *(f"{role} = {pair}" for role in ("adversarial", "journal", "cold_read")),
              f'prose = ["{checker}"]']
    if profile == "mixed":
        lines.append(f'senior = ["{author}"]')
    return "\n".join(lines) + "\n"
