"""Run model jobs through local CLI processes."""

import json
import os
import subprocess

from model_config import BACKEND_DEFAULT, PipelineError, template_command
from provider_login import claude_login, codex_login


TIMEOUT = 5400
WEB_STEPS = {"related", "lit", "skeleton", "chase", "citecheck", "citefinal", "release-citations"}


def model_option(job):
    return [] if job.model == BACKEND_DEFAULT else ["--model", job.model]


def effort_option(job):
    if job.effort == BACKEND_DEFAULT:
        return []
    if job.engine.backend == "codex":
        return ["-c", f"model_reasoning_effort={json.dumps(job.effort)}"]
    return ["--effort", job.effort]


def codex_command(job):
    web = job.step in WEB_STEPS
    return [
        "codex", "exec", "--skip-git-repo-check", "--json",
        "--cd", str(job.cwd), *model_option(job),
        "--sandbox", "workspace-write" if job.write else "read-only",
        "-c", 'approval_policy="never"',
        *effort_option(job),
        "-c", 'web_search="live"' if web else 'web_search="disabled"',
        "-c", f"sandbox_workspace_write.network_access={str(web).lower()}",
        "-",
    ]


def isolated_codex_command(job, blocked_paths, readonly_paths):
    web = job.step in WEB_STEPS
    permissions = {":root": "deny", ":minimal": "read",
                   ":workspace_roots": "write" if job.write else "read"}
    permissions.update({str(path): "read" for path in readonly_paths
                        if not any(path == deny or deny in path.parents for deny in blocked_paths)})
    permissions.update({str(path): "deny" for path in blocked_paths})
    files = ",".join(json.dumps(k) + "=" + json.dumps(v) for k, v in permissions.items())
    profile = "permissions.packet={filesystem={" + files + "},network={enabled=" + str(web).lower() + "}}"
    return codex_packet_command(job, web, True, profile)


def run_codex(job, blocked_paths=None, readonly_paths=(), *, env=None):
    if env is None:
        env = codex_login(job.cwd, job.engine.refuse_api_key)
    command = codex_command(job) if blocked_paths is None else isolated_codex_command(job, blocked_paths, readonly_paths)
    return run_command(job, command, read_prompt=True, env=env)


def claude_command(job, blocked_paths, readonly_paths):
    tools = ["Read", "Grep", "Glob"]
    allowed = tools.copy()
    if job.write:
        tools += ["Edit", "Write"]
        allowed += ["Edit(/" + str(job.cwd) + "/**)"]
    if job.step in WEB_STEPS:
        tools += ["WebSearch", "WebFetch"]
        allowed += ["WebSearch", "WebFetch"]

    deny_write = [str(path) for path in readonly_paths]
    if not job.write:
        deny_write.append(str(job.cwd))
    def permission_path(path):
        return f"/{path}" if os.path.isfile(path) else f"/{path}/**"

    settings = {
        "permissions": {"deny": (
            [f"Read({permission_path(path)})" for path in blocked_paths]
            + [f"Edit({permission_path(path)})" for path in deny_write]
        )},
        "sandbox": {
            "enabled": True, "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": False, "allowUnsandboxedCommands": False,
            "network": {"allowedDomains": [], "strictAllowlist": True},
            "filesystem": {"denyWrite": deny_write, "denyRead": [str(path) for path in blocked_paths]},
        },
    }
    return [
        "claude", "-p", *model_option(job), *effort_option(job),
        "--output-format", "json", "--verbose", "--no-session-persistence",
        "--setting-sources", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--disable-slash-commands", "--permission-mode", "dontAsk",
        "--tools", ",".join(tools), "--allowedTools", ",".join(allowed),
        "--settings", json.dumps(settings),
    ]


def run_claude(job, blocked_paths, readonly_paths, *, env=None):
    if env is None:
        env = claude_login(job.cwd, job.name, job.engine.refuse_api_key)
    from packet_prompt import read_packet

    prompt = job.task.read_text(encoding="utf-8")
    with read_packet(job.cwd, prompt) as view:
        return run_command(job, claude_command(job, blocked_paths, readonly_paths), read_prompt=True, env=env,
                           prompt_bytes=view.prompt.encode() if view.prompt != prompt else None)


def run_template(job):
    values = {
        "prompt_file": str(job.task), "cwd": str(job.cwd), "model": job.model, "effort": job.effort,
        "writable": str(job.write).lower(), "web": str(job.step in WEB_STEPS).lower(),
        "output_file": str(job.response), "job_dir": str(job.folder), "step": job.step,
    }
    if job.engine.refuse_api_key:
        raise PipelineError("Template billing requires explicit refuse_api_key = false")
    environment = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR") if k in os.environ}
    return run_command(job, template_command(job.engine.command, values), env=environment)


def run_command(job, command, *, read_prompt=False, env=None, output=None, prompt_bytes=None):
    if prompt_bytes is not None:
        with (output or job.log).open("w", encoding="utf-8") as log:
            return subprocess.run(command, cwd=job.cwd, input=prompt_bytes, stdout=log, stderr=subprocess.STDOUT,
                                  env=env, timeout=TIMEOUT, check=False).returncode
    with ((output or job.log).open("w", encoding="utf-8") as log,
          open(job.task if read_prompt else os.devnull, "rb") as stdin):
        return subprocess.run(command, cwd=job.cwd, stdin=stdin, stdout=log, stderr=subprocess.STDOUT,
                              env=env, timeout=TIMEOUT, check=False).returncode


def review_command(job, *, read_files):
    """A fresh reviewer may consult only the material in its private packet."""
    web = job.step == "release-citations"
    allowed = "Read,WebSearch,WebFetch" if web else "Read" if read_files else ""
    if job.engine.backend == "claude":
        return [
            "claude", "-p", *model_option(job), *effort_option(job),
            "--output-format", "json", "--verbose", "--no-session-persistence",
            "--restricted", "--safe-mode", "--setting-sources", "", "--strict-mcp-config",
            "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands",
            "--permission-mode", "dontAsk", "--tools", allowed,
            *(["--allowedTools", allowed] if read_files else []),
        ]
    if job.engine.backend == "codex":
        network = "true" if web else "false"
        profile = ('permissions.packet={filesystem={":root"="deny",":minimal"="read",'
                   '":workspace_roots"="read"},network={enabled=' + network + "}}")
        return codex_packet_command(job, web, read_files, profile)
    raise PipelineError(f"{job.name}: select a direct subscription adapter for release review")


def codex_packet_command(job, web, read_files, profile):
    return [
        "codex", "exec", "--ephemeral", "--ignore-user-config", "--strict-config",
        "--skip-git-repo-check", "--json", "--cd", str(job.cwd), *model_option(job),
        *effort_option(job),
        "-c", 'approval_policy="never"', "-c", 'web_search="live"' if web else 'web_search="disabled"',
        "-c", 'default_permissions="packet"',
        "-c", profile,
        "-c", "project_doc_max_bytes=0", "-c", "plugins._default.enabled=false",
        "--disable", "apps", "--disable", "multi_agent",
        "--disable", "hooks", "--disable", "computer_use", "--disable", "in_app_browser",
        *([] if read_files else ["--disable", "shell_tool", "--disable", "view_image"]), "-",
    ]
