"""Exercise portable role selection, status-only discovery and dispatch accounting."""

import sys

import pytest

from test_portable_cli import FIXTURE, TOOL, invoke, planned


@pytest.fixture(autouse=True)
def isolated_defaults(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(TOOL / "src/engine"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    for name in ("ANTHROPIC_MODEL", "CLAUDE_CODE_EFFORT_LEVEL", "ANTHROPIC_API_KEY",
                 "LEAN_EXPOSITION_MODEL", "LEAN_EXPOSITION_BACKEND", "LEAN_EXPOSITION_EFFORT"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(("profile", "author", "checker"), [
    ("session", "codex", "codex"),
    ("claude-only", "claude", "claude"),
    ("codex-only", "codex", "codex"),
    ("mixed", "claude", "codex"),
    ("mixed", "codex", "claude"),
])
def test_plan_roles(tmp_path, profile, author, checker):
    from portable_cli import load_run
    from review_revision import independent_reader
    from release_review import panel

    flags = [] if profile == "session" else ["--profile", profile]
    if profile == "mixed":
        flags += ["--backend", author, f"--{checker}-model", "reader", f"--{checker}-effort", "high"]
    result = invoke(TOOL / "scripts/lean-exposition", FIXTURE, tmp_path / "state", "plan",
                    "--root", "tri_twice", *flags, "--effort", "low",
                    LEAN_EXPOSITION_BACKEND=author, LEAN_EXPOSITION_EFFORT="high",
                    LEAN_EXPOSITION_MODEL="caller")
    plan, pipeline = load_run(planned(result))
    cfg = pipeline.config
    writer = cfg.settings("writer")
    assert (plan["profile"], writer.backend, writer.effort) == (profile, author, "low")
    if profile == "session":
        assert writer.model == "caller"
    for stage in ("revise", "gatefix"):
        assert cfg.settings(stage) == writer
    for stage in ("scope", "citecheck", "citefinal", "lit"):
        assert cfg.settings(stage).backend == checker
    for readers in cfg.models.panels.values():
        assert [e.backend for e in readers.values()] == [author, checker]
    slots = panel(cfg)
    wanted = [(role + suffix, backend) for role in ("adversarial", "journal", "cold_read")
              for suffix, backend in (("-1", author), ("-2", checker))]
    wanted += [("prose-1", checker)]
    if profile == "mixed":
        wanted += [("senior-1", author)]
        assert (cfg.settings("lit").model, cfg.settings("lit").effort) == ("reader", "high")
        assert independent_reader({"slots": slots}) == "adversarial-2"
    else:
        assert independent_reader({"slots": slots}) is None
        assert all((slot["model"], slot["effort"]) == (writer.model, "low") for slot in slots.values())
    assert {key: value["backend"] for key, value in slots.items()} == dict(wanted)


def test_discovery_status_only(tmp_path, monkeypatch, capsys):
    from portable_cli import main

    monkeypatch.setenv("PATH", str(tmp_path))
    for backend, argv, result in (
        ("claude", ["auth", "status", "--json"], '{"loggedIn":true,"authMethod":"claude.ai"}'),
        ("codex", ["login", "status"], "Not logged in"),
    ):
        binary = tmp_path / backend
        binary.write_text(f"#!{sys.executable}\nimport sys\nassert sys.argv[1:] == {argv!r}\nprint({result!r})\n")
        binary.chmod(0o755)
    assert main(["backends"]) == 0
    report = capsys.readouterr().out
    assert "claude: available" in report and "codex: unavailable" in report
    (tmp_path / "claude").unlink()
    main(["backends"])
    assert "missing claude executable" in capsys.readouterr().out


@pytest.mark.parametrize("backend", ["claude", "codex"])
def test_key_billing_and_call_record(tmp_path, monkeypatch, backend):
    from attempts import Attempts
    from model_config import ModelConfig
    from model_backends import review_command, run_command
    from run_pipeline import Job, RunPaused, claude_final

    credential = "ANTHROPIC_API_KEY" if backend == "claude" else "CODEX_API_KEY"
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv(credential, "fixture-key")
    binary = tmp_path / backend
    event = (dict(type="system", subtype="init", model="served-model", effort="high", apiKeySource="env")
             if backend == "claude" else dict(type="turn.started", model="served-model", reasoning_effort="high"))
    binary.write_text(f"""#!{sys.executable}
import json, os, sys
if sys.argv[1] == "auth":
    print('{{"loggedIn":true,"authMethod":"api_key"}}')
elif sys.argv[1] == "login":
    print("API key configured - redacted")
else:
    assert os.environ[{credential!r}] == "fixture-key"
    assert "--model" not in sys.argv and "--effort" not in sys.argv
    assert not any("model_reasoning_effort" in value for value in sys.argv)
    print(json.dumps({event!r}))
    print('{{"type":"result","subtype":"success","result":"ok"}}')
""")
    binary.chmod(0o755)
    settings = {"models": {"user": {"backend": backend}}, "levels": dict.fromkeys(
        ("light", "standard", "deep", "intensive"), "user"),
        "panels": {k: ["user"] for k in ("review", "gate", "grade")}}
    attempts = Attempts(tmp_path, 3, 1)
    for refuse in (True, False):
        config = ModelConfig(settings if refuse else settings | {"refuse_api_key": False})
        job = Job("release-review", tmp_path, tmp_path, "", config.resolve("deep"), False, (), (), grader="journal-1")
        if refuse:
            with pytest.raises(RunPaused):
                attempts.admit([job])
        else:
            env = attempts.admit([job])[job.engine]
            job.task.write_text("Check the packet.")
            assert attempts.invoke(job, lambda: run_command(job, review_command(job, read_files=True),
                                                           read_prompt=True, env=env)) == 0
            if backend == "claude":
                assert claude_final(job, job.log.read_text()) == "ok"
    record, = attempts.records()
    assert (record["role"], record["backend"], record["actual_model"], record["actual_effort"],
            record["model_source"]) == ("release-review/journal-1", backend, "served-model", "high", "reported")


def test_backend_config_is_frozen_and_flags_win(tmp_path, monkeypatch):
    from portable_cli import load_run
    from model_backends import review_command
    from run_pipeline import Job

    for name in ("claude", "codex"):
        (tmp_path / name).mkdir()
    (tmp_path / "claude/settings.json").write_text('{"model":"local-author","effortLevel":"low"}')
    config = tmp_path / "codex/config.toml"
    config.write_text('model = "local-reader"\nmodel_reasoning_effort = "low"\n')
    directory = planned(invoke(TOOL / "scripts/lean-exposition", FIXTURE, tmp_path / "state",
                               "plan", "--root", "tri_twice", "--profile", "mixed", "--codex-effort", "high"))
    config.write_text('model = "changed"')
    _, pipeline = load_run(directory)
    author = pipeline.config.settings("writer")
    assert (author.model, author.effort) == ("local-author", "low")
    checker = pipeline.config.settings("lit")
    job = Job("release-citations", directory, directory, "", checker, False, (), ())
    argv = review_command(job, read_files=True)
    assert argv[argv.index("--model") + 1] == "local-reader"
    assert 'model_reasoning_effort="high"' in argv


@pytest.mark.parametrize("backend", ["claude", "codex"])
def test_release_dispatch_pins_native_defaults_from_control_protocol(tmp_path, monkeypatch, backend):
    from attempts import Attempts
    from model_config import BACKEND_DEFAULT, Model
    from release_review import provider_text
    from run_pipeline import Job

    binary = tmp_path / backend
    binary.write_text(f"#!{sys.executable}\n" + '''
import json, sys
if sys.argv[1] == "login":
    print("Logged in using ChatGPT")
elif sys.argv[1] == "auth":
    print('{"loggedIn":true,"authMethod":"claude.ai"}')
elif "--input-format" in sys.argv:
    for line in sys.stdin:
        control = json.loads(line)
        assert control["type"] == "control_request"
        kind = control["request"]["subtype"]
        assert kind in ("initialize", "get_settings")
        print(json.dumps({"response":{"request_id":kind,"response":{
            "applied":{"model":"native-model","effort":"medium"}}}}))
elif sys.argv[1] == "app-server":
    for line in sys.stdin:
        request = json.loads(line)
        assert request["method"] in ("initialize", "model/list")
        print(json.dumps({"id":request["id"],"result":{"data":[
            {"id":"other","isDefault":False,"defaultReasoningEffort":"high"},
            {"id":"native-model","isDefault":True,"defaultReasoningEffort":"medium"}]}}), flush=True)
else:
    assert sys.argv[sys.argv.index("--model") + 1] == "native-model"
    if sys.argv[1] == "exec":
        assert 'model_reasoning_effort="medium"' in sys.argv
        print('{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}')
    else:
        assert sys.argv[sys.argv.index("--effort") + 1] == "medium"
        print('[{"subtype":"init","apiKeySource":"none"},{"type":"result","subtype":"success","result":"ok"}]')
''')
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    attempts = Attempts(tmp_path, 2, 1)
    engine = Model(backend, BACKEND_DEFAULT, BACKEND_DEFAULT, backend)
    job = Job("release-review", tmp_path, tmp_path, "", engine, False, (), (), grader="journal-1")
    login = attempts.admit([job])[engine]
    assert provider_text(job, tmp_path, "Review this.", attempts, login, read_files=True) == "ok"
    record, = attempts.records()
    assert (record["actual_model"], record["actual_effort"], record["model_source"],
            record["effort_source"]) == ("native-model", "medium", "native", "native")
    # A fresh process must keep the first admitted defaults even if the
    # backend's catalog changes between rounds.
    binary.write_text(binary.read_text().replace('"model":"native-model"', '"model":"new-default"')
                      .replace('"id":"native-model"', '"id":"new-default"'))
    resumed = Attempts(tmp_path, 2, 2)
    login = resumed.admit([job])[engine]
    assert provider_text(job, tmp_path, "Second round.", resumed, login, read_files=True) == "ok"
    assert [r["dispatch_model"] for r in resumed.records()] == ["native-model", "native-model"]
