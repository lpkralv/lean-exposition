from dataclasses import replace
import json
from pathlib import Path
import re
import subprocess
import sys
import tomllib

import pytest

import run_pipeline
from model_backends import claude_command, codex_command, run_claude
from model_config import Model, ModelConfig, PipelineError
from run_pipeline import Config, HERE, TASKS, Job, Pipeline, main


EXAMPLES = Path(__file__).resolve().parent / "fixtures"
CODEX_EXAMPLE = EXAMPLES / "codex-routing.toml"


def worker(tmp_path, step, backend, *, writable=False, command=()):
    return Job(step, tmp_path, tmp_path, "", Model(backend, "custom-v3", "high", "Test family", command),
               writable, (), ())


def test_cli_requires_models_file(tmp_path, capsys, monkeypatch):
    (tmp_path / "tasks").symlink_to(TASKS, target_is_directory=True)
    monkeypatch.setattr(run_pipeline, "HERE", tmp_path)
    target = tmp_path / "target.toml"
    target.write_text(f'''
target = "example"
root = "Demo.root"
module = "Demo.Module"
archive_source = "lean"
tool_dir = "tool"
work_dir = "{tmp_path / 'work'}"
steps = ["related"]
''')
    args = ["--config", str(target), "--dry-run"]
    assert main(args) == 1
    assert "A models file is required. Pass --models FILE" in capsys.readouterr().err
    assert main(args + ["--models", str(tmp_path / "missing.toml")]) == 1
    assert "Models file" in (error := capsys.readouterr().err)
    assert "missing.toml" in error
    assert main(args + ["--models", str(CODEX_EXAMPLE)]) == 0
    assert "backend codex model example-standard effort medium" in capsys.readouterr().out


@pytest.mark.parametrize(("old", "new", "error"), [
    ('deep = "analysis"', '', "Missing reasoning levels: deep"),
    ('backend = "codex"', 'backend = "other"', "Unknown backend for models.routine"),
    ('light = "routine"', 'light = "missing"', "levels.light must name a model entry"),
    ('grade = [{ entry = "intensive", label = "reader-a" }, { entry = "deep", label = "sol" }]',
     'grade = []', r"panels.grade must be a nonempty list"),
    ('label = "sol"', 'label = "READER-A"', r"duplicate label in panels.grade"),
])
def test_invalid_models_file(tmp_path, old, new, error):
    path = tmp_path / "models.toml"
    path.write_text(CODEX_EXAMPLE.read_text().replace(old, new, 1))
    with pytest.raises(PipelineError, match=error):
        ModelConfig.load(path)


def test_saved_target_resolves_relocated_bundled_routing(tmp_path, monkeypatch):
    tool = tmp_path / "lean-exposition"
    engine = tool / "src/engine"
    routing = tool / "pipeline/models/codex-routing.toml"
    replacement = engine / "models" / routing.name
    replacement.parent.mkdir(parents=True)
    replacement.write_bytes(CODEX_EXAMPLE.read_bytes())
    monkeypatch.setattr(run_pipeline, "HERE", engine)
    cfg = Config({"target": "demo", "root": "Demo.root", "module": "Demo.Module",
                  "steps": ["why"], "archive_source": "lean", "tool_dir": "tool",
                  "work_dir": str(tmp_path / "work"), "models_file": str(routing)}, tmp_path)
    assert cfg.settings("why").backend == "codex"


def test_custom_routing_assigns_steps_and_panel_labels(tmp_path):
    cfg = Config({"target": "demo", "root": "Demo.root", "module": "Demo.Module", "steps": ["why"],
                  "archive_source": "lean", "tool_dir": "tool", "work_dir": str(tmp_path / "work")},
                 tmp_path, CODEX_EXAMPLE)
    expected = {
        ("example-light", "medium"): "build-and-plan status",
        ("example-standard", "medium"): "related lit",
        ("example-deep", "high"): "strategy v7 grade-keys",
        ("example-standard", "high"): (
            "why writer digest scope supply skeleton chase audit revise citecheck audit2 gatefix "
            "citefinal paper papercheck paperfix"
        ),
    }
    for (model, effort), steps in expected.items():
        for step in steps.split():
            engine = cfg.settings(step)
            assert (engine.backend, engine.model, engine.effort) == ("codex", model, effort)
    panel = {"example-deep": ("example-deep", "high"), "example-standard": ("example-standard", "high")}
    for step, members in (("review", panel), ("gate", panel),
                          ("grade", {"reader-a": ("example-deep", "high"), "sol": ("example-standard", "high")})):
        folders = cfg.job_folders(step)
        assert [label for _, label in folders] == list(members)
        assert [folder.name for folder, _ in folders] == list(members)
        assert {label: (cfg.settings(step, label).model, cfg.settings(step, label).effort)
                for _, label in folders} == members


def test_mixed_panels_resolve_levels_and_entries():
    cfg = ModelConfig.load(EXAMPLES / "mixed-routing.toml")
    for step in ("review", "gate", "grade"):
        assert [(label, model.backend, model.model) for label, model in cfg.panels[step].items()] == [
            ("referee", "codex", "example-deep"), ("independent", "claude", "example-intensive"),
        ]
    claude = ModelConfig.load(EXAMPLES / "claude-routing.toml")
    assert [(label, model.backend, model.model) for label, model in claude.panels["grade"].items()] == [
        ("referee", "claude", "example-intensive"), ("analysis", "claude", "example-medium"),
    ]


def test_senior_model_override_and_slot_validation(tmp_path):
    path = tmp_path / "models.toml"
    example = (EXAMPLES / "mixed-routing.toml").read_text()
    settings = example.replace('[models.senior_reader]\nbackend = "claude"\nmodel = "example-intensive"',
                               '[models.senior_reader]\nbackend = "claude"\nmodel = "example-extra"')
    path.write_text(settings)
    cfg = ModelConfig.load(path)
    senior, = cfg.release["senior"]
    assert (senior.backend, senior.model) == ("claude", "example-extra")
    assert {reader.model for reader in cfg.release["journal"]} == {"example-intensive", "example-deep"}
    path.write_text(settings.replace('senior = ["senior_reader"]', 'senior = ["senior_reader", "referee"]'))
    with pytest.raises(PipelineError, match="release.senior requires 1 model"):
        ModelConfig.load(path)


def test_codex_command_switches_sandbox_and_web_access(tmp_path):
    job = worker(tmp_path / "tool with spaces", "citefinal", "codex", writable=True)
    expected = [
        "codex", "exec", "--skip-git-repo-check", "--json",
        "--cd", str(tmp_path / "tool with spaces"), "--model", "custom-v3", "--sandbox", "workspace-write",
        "-c", 'approval_policy="never"', "-c", 'model_reasoning_effort="high"',
        "-c", 'web_search="live"', "-c", "sandbox_workspace_write.network_access=true", "-",
    ]
    assert codex_command(job) == expected
    expected[expected.index("--sandbox") + 1] = "read-only"
    expected[-4] = 'web_search="disabled"'
    expected[-2] = "sandbox_workspace_write.network_access=false"
    assert codex_command(replace(job, step="audit", write=False)) == expected


def test_claude_command_limits_tools_to_step_needs(tmp_path):
    job = worker(tmp_path, "citefinal", "claude", writable=True)
    archive = tmp_path.parent / "archive"
    command = claude_command(job, [], [archive])
    assert command[:-1] == [
        "claude", "-p", "--model", "custom-v3", "--effort", "high",
        "--output-format", "json", "--verbose", "--no-session-persistence",
        "--setting-sources", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--disable-slash-commands", "--permission-mode", "dontAsk",
        "--tools", "Read,Grep,Glob,Bash,Edit,Write,WebSearch,WebFetch",
        "--allowedTools", f"Read,Grep,Glob,Bash(rg *),Bash(jq *),Bash(sed *),Bash(cat *),Edit(/{tmp_path}/**),WebSearch,WebFetch",
        "--settings",
    ]
    settings = json.loads(command[-1])
    assert settings["sandbox"]["filesystem"] == {"denyRead": [], "denyWrite": [str(archive)]}
    assert settings["sandbox"]["network"] == {"allowedDomains": [], "strictAllowlist": True}
    assert settings["permissions"]["deny"] == [f"Edit(/{archive}/**)"]

    readonly = claude_command(replace(job, step="audit", write=False), [archive], [])
    assert readonly[readonly.index("--tools") + 1] == "Read,Grep,Glob,Bash"
    assert json.loads(readonly[-1])["sandbox"]["filesystem"] == {
        "denyRead": [str(archive)], "denyWrite": [str(tmp_path)],
    }
    build = claude_command(replace(job, step="build-and-plan"), [], [archive])
    assert build[build.index("--allowedTools") + 1] == f"Read,Grep,Glob,Bash,Edit(/{tmp_path}/**)"


def test_claude_refuses_anthropic_key_before_launch(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "injected-test-key")

    def unexpected(*args, **kwargs):
        pytest.fail("Claude subprocess started with an API key in the environment")

    monkeypatch.setattr(subprocess, "run", unexpected)
    with pytest.raises(PipelineError, match="unset ANTHROPIC_API_KEY"):
        run_claude(worker(tmp_path, "related", "claude", writable=True), [], [])


def test_claude_rejects_non_subscription_auth_status(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    def api_key_status(argv, **kwargs):
        assert argv == ["claude", "auth", "status", "--json"]
        assert kwargs["stdin"] == subprocess.DEVNULL
        return subprocess.CompletedProcess(argv, 0, '{"loggedIn":true,"authMethod":"api_key_helper"}')

    monkeypatch.setattr(subprocess, "run", api_key_status)
    with pytest.raises(PipelineError, match="requires a local subscription login"):
        run_claude(worker(tmp_path, "related", "claude", writable=True), [], [])


def test_template_argv_outputs_log_and_usage_through_pipeline(tmp_path):
    data = tomllib.loads(CODEX_EXAMPLE.read_text())
    script = tmp_path / "local worker.py"
    script.write_text('''
import sys
from pathlib import Path
prompt, work, model, effort, writable, web, response, job, step, braces = sys.argv[1:]
assert Path.cwd() == Path(work) == Path(job)
assert "use the web" in Path(prompt).read_text()
assert (model, effort, writable, web, step, braces) == ("local/test-model", "low", "true", "true", "related", "{ok}")
Path(response).write_text("Literature comparison complete.")
Path("related-work.md").write_text("Found one source.")
Path("related-work.json").write_text("[]")
print('{"usage": {"input_tokens": 42}}')
''')
    data["refuse_api_key"] = False
    data["models"]["local"] = {
        "backend": "template", "model": "local/test-model", "effort": "low", "family": "Local test",
        "command": [sys.executable, str(script), "{prompt_file}", "{cwd}", "{model}", "{effort}",
                    "{writable}", "{web}", "{output_file}", "{job_dir}", "{step}", "{{ok}}"],
    }
    (tmp_path / "root.lean.txt").write_text("theorem Demo.root : True := trivial\n")
    cfg = Config({"target": "demo", "root": "Demo.root", "module": "Demo.Module", "steps": ["related"],
                  "statement_file": "root.lean.txt",
                  "archive_source": "lean", "tool_dir": "tool", "work_dir": str(tmp_path / "job area"),
                  "overrides": {"related": {"entry": "local"}}}, tmp_path, ModelConfig(data))
    runner = Pipeline(cfg)
    runner.run(["related"])
    folder = cfg.folder("related")
    assert (folder / "related-work.md").read_text() == "Found one source."
    assert (folder / ".model-result.txt").read_text() == "Literature comparison complete."
    assert (folder / "codex.log").read_text() == '{"usage": {"input_tokens": 42}}\n'
    execution = json.loads((folder / "step-manifest.json").read_text())["execution"]
    assert {key: execution[key] for key in ("backend", "family", "status", "exit", "tokens")} == {
        "backend": "template", "family": "Local test", "status": "ok", "exit": 0, "tokens": {"input_tokens": 42},
    }
    # Changing template argv invalidates a successful job with the same model and effort.
    data["models"]["local"]["command"][-1] = "invalid"
    cfg.models = ModelConfig(data)
    with pytest.raises(PipelineError, match="Template exited 1"):
        runner.run(["related"])


def test_template_rejects_unknown_placeholder():
    data = tomllib.loads(CODEX_EXAMPLE.read_text())
    data["refuse_api_key"] = False
    data["models"]["local"] = {
        "backend": "template", "model": "local/test-model", "effort": "low", "family": "Local test",
        "command": ["worker", "{prompt_filename}"],
    }
    with pytest.raises(PipelineError, match=r"models.local.command: invalid command placeholder \{prompt_filename\}"):
        ModelConfig(data)


def test_pipeline_modules_and_tasks_contain_no_model_names():
    sources = [HERE / name for name in ("run_pipeline.py", "model_backends.py", "model_config.py")]
    sources.extend(sorted(path for path in TASKS.rglob("*") if path.is_file()))
    model_id = re.compile(
        r"(?<![a-z0-9])(?:claude(?:[-:]|[ \t]+(?=\d))|"
        r"(?:gpt\d*|chatgpt|o\d+|gemini\d*|opus|sonnet|haiku|fable|astra|sol|terra|luna|"
        r"deepseek|llama\d*|mistral|mixtral|qwen\d*|grok|command-r)(?![a-z0-9]))",
        re.IGNORECASE,
    )
    examples = ("gpt-", "GPT-6.2-astra", "claude:", "claude-sonnet", "o1", "o3-mini", "o4_legacy",
                "gemini-2.5-pro", "opus", "sonnet", "haiku", "fable", "astra", "sol", "terra", "luna")
    assert all(model_id.search(f'model = "{name}"') for name in examples)
    assert not model_id.search('backend = "claude"; label = "consolidation"; note = "solely"')
    violations = [
        f"{path.relative_to(HERE.parents[1])}:{number}: {match.group()!r}"
        for path in sources
        for number, line in enumerate(path.read_text().splitlines(), 1)
        for match in model_id.finditer(line)
    ]
    assert not violations, violations


def test_template_gate_requires_fresh_reply_and_uses_panel_label(tmp_path):
    data = tomllib.loads(CODEX_EXAMPLE.read_text())
    script = tmp_path / "referee.py"
    script.write_text("""
from pathlib import Path
import sys

response, writable, web = sys.argv[1:]
assert (writable, web) == ("false", "false")
Path(response).write_text("FAIL\\n\\nFinding G1: BLOCKING\\nState the missing premise.\\n")
""")
    data["refuse_api_key"] = False
    data["models"]["local"] = {
        "backend": "template", "model": "review-provider/referee-v2", "effort": "high", "family": "Local test",
        "command": [sys.executable, str(script), "{output_file}", "{writable}", "{web}"],
    }
    data["panels"]["gate"] = [{"entry": "local", "label": "outside-referee"}]
    cfg = Config({"target": "demo", "root": "Demo.root", "module": "Demo.Module", "steps": ["gate"],
                  "archive_source": "lean", "tool_dir": "tool", "work_dir": str(tmp_path / "work")},
                 tmp_path, ModelConfig(data))
    cfg.folder("writer").mkdir(parents=True)
    (cfg.folder("writer") / "assembled.md").write_text("Original draft.\n")
    cfg.planner.mkdir(parents=True)
    (cfg.planner / "units4.json").write_text("{}")
    runner = Pipeline(cfg)
    runner.run(["gate"], continue_on_gate_fail=True)
    folder = cfg.folder("gate-r1") / "outside-referee"
    assert (folder / "report.md").read_text() == "FAIL\n\nFinding G1: BLOCKING\nState the missing premise.\n"
    execution = json.loads((folder / "step-manifest.json").read_text())["execution"]
    assert execution["open_findings"] == {"r1/outside-referee/G1": "BLOCKING"}
    script.write_text("print('Exited with no reply')\n")
    with pytest.raises(PipelineError, match="template must write a final reply"):
        runner.run(["gate"], force=["gate"], continue_on_gate_fail=True)
