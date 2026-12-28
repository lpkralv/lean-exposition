"""Explicit reasoning-level and panel routing for the pipeline."""

from dataclasses import dataclass
from pathlib import Path
import re
from string import Formatter
import tomllib


class PipelineError(Exception):
    pass


class RunPaused(PipelineError):
    """A dispatch requirement needs attention before the run can continue."""


class ProviderAccessPaused(RunPaused):
    """A dispatched provider reported an authentication or usage limit."""


BACKEND_DEFAULT = "<backend default>"

LEVELS = {
    "light": "Routine extraction and classification.",
    "standard": "Focused literature search and comparison.",
    "deep": "Sustained mathematical analysis, verification, or writing.",
    "intensive": "Proof-wide synthesis or independent adjudication.",
}
RELEASE_READERS = {"adversarial": 2, "journal": 2, "cold_read": 2, "prose": 1}
PANEL_STEPS = ("review", "gate", "grade", "citefinal-recheck")
BACKEND_FAMILIES = {"codex": "OpenAI models via Codex", "claude": "Anthropic Claude models"}
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")
TEMPLATE_FIELDS = {
    "prompt_file", "cwd", "model", "effort", "writable", "web", "output_file", "job_dir", "step",
}


def template_command(command, values):
    argv = []
    for argument in command:
        for _, field, spec, conversion in Formatter().parse(argument):
            if field is not None and (field not in TEMPLATE_FIELDS or spec or conversion):
                raise ValueError(f"invalid command placeholder {{{field}}}")
        argv.append(argument.format_map(values))
    return argv


@dataclass(frozen=True)
class Model:
    backend: str
    model: str
    effort: str
    family: str
    command: tuple[str, ...] = ()
    refuse_api_key: bool = True

    def __post_init__(self):
        # Settings round-tripped through JSON arrive with a list here; keep Model hashable.
        object.__setattr__(self, "command", tuple(self.command))


class ModelConfig:
    @classmethod
    def load(cls, path):
        if path is None:
            raise PipelineError("A models file is required. Pass --models FILE or set models_file in the target.")
        try:
            with Path(path).expanduser().open("rb") as stream:
                return cls(tomllib.load(stream))
        except (OSError, ValueError, PipelineError) as error:
            raise PipelineError(f"Models file {path}: {error}") from error

    def __init__(self, data):
        if extra := data.keys() - {"models", "levels", "panels", "release", "refuse_api_key"}:
            raise PipelineError(f"Unknown models file sections: {', '.join(sorted(extra))}")
        self.refuse_api_key = data.get("refuse_api_key", True)
        if type(self.refuse_api_key) is not bool:
            raise PipelineError("refuse_api_key must be a boolean")
        self.models = {}
        for name, settings in self.table(data, "models").items():
            if not NAME.fullmatch(name) or name in LEVELS:
                raise PipelineError(f"Invalid or reserved model entry name: {name!r}")
            self.models[name] = self.parse_model(name, settings)
        self.levels = self.table(data, "levels")
        if missing := LEVELS.keys() - self.levels.keys():
            raise PipelineError(f"Missing reasoning levels: {', '.join(sorted(missing))}")
        if extra := self.levels.keys() - LEVELS.keys():
            raise PipelineError(f"Unknown reasoning levels: {', '.join(sorted(extra))}")
        for level, entry in self.levels.items():
            if not isinstance(entry, str) or entry not in self.models:
                raise PipelineError(f"levels.{level} must name a model entry, got {entry!r}")

        panels = self.table(data, "panels")
        if extra := panels.keys() - set(PANEL_STEPS):
            raise PipelineError(f"Unknown panels: {', '.join(sorted(extra))}")
        self.panels = {}
        for step in PANEL_STEPS:
            members = panels.get(step, panels.get("gate") if step == "citefinal-recheck" else None)
            if not isinstance(members, list) or not members:
                raise PipelineError(f"panels.{step} must be a nonempty list")
            panel = {}
            labels = set()
            for member in members:
                if isinstance(member, str):
                    entry, label = member, self.levels.get(member, member)
                elif isinstance(member, dict) and member.keys() == {"entry", "label"}:
                    entry, label = member["entry"], member["label"]
                else:
                    raise PipelineError(f"Invalid member in panels.{step}: {member!r}")
                if not isinstance(label, str) or not NAME.fullmatch(label) or label.casefold() in labels:
                    raise PipelineError(f"Invalid or duplicate label in panels.{step}: {label!r}")
                labels.add(label.casefold())
                panel[label] = self.resolve(entry)
            self.panels[step] = panel

        release = self.table(data, "release")
        if extra := release.keys() - RELEASE_READERS.keys() - {"senior"}:
            raise PipelineError(f"Unknown release roles: {', '.join(sorted(extra))}")
        readers = list(self.panels["review"].values())
        pair = (readers[0], readers[min(1, len(readers) - 1)])
        self.release = {}
        counts = dict(RELEASE_READERS)
        if "senior" in release:
            counts["senior"] = 1
        for role, count in counts.items():
            if role in release:
                entries = release[role]
                if not isinstance(entries, list) or len(entries) != count:
                    raise PipelineError(f"release.{role} requires {count} model entries")
                self.release[role] = tuple(self.resolve(entry) for entry in entries)
            else:
                self.release[role] = pair if count == 2 else (pair[-1],)

    @staticmethod
    def table(data, name):
        table = data.get(name, {})
        if not isinstance(table, dict):
            raise PipelineError(f"{name} must be a TOML table")
        return table

    def parse_model(self, name, settings):
        if not isinstance(settings, dict) or settings.keys() - {"backend", "model", "effort", "family", "command"}:
            raise PipelineError(f"Invalid model entry: {name}")
        backend = settings.get("backend")
        if backend not in ("codex", "claude", "template"):
            raise PipelineError(f"Unknown backend for models.{name}: {backend!r}")
        default = None if backend == "template" else BACKEND_DEFAULT
        model, effort = settings.get("model", default), settings.get("effort", default)
        family = BACKEND_FAMILIES.get(backend, settings.get("family"))
        for field, value in (("model", model), ("effort", effort), ("family", family)):
            if not isinstance(value, str) or not value.strip() or any(ord(char) < 32 for char in value):
                raise PipelineError(f"models.{name}.{field} must be a nonempty single-line string")
        command = ()
        if backend == "template":
            args = settings.get("command")
            if (not isinstance(args, list) or not args or not all(
                isinstance(arg, str) and "\x00" not in arg for arg in args
            ) or not args[0].strip()):
                raise PipelineError(f"models.{name}.command must be a nonempty argv array")
            try:
                template_command(args, dict.fromkeys(TEMPLATE_FIELDS, "value"))
            except ValueError as error:
                raise PipelineError(f"models.{name}.command: {error}") from error
            command = tuple(args)
        elif "command" in settings:
            raise PipelineError(f"models.{name}.command is only valid for the template backend")
        return Model(backend, model, effort, family, command, self.refuse_api_key)

    def resolve(self, reference):
        if isinstance(reference, str):
            entry = self.levels.get(reference, reference)
            if entry in self.models:
                return self.models[entry]
        raise PipelineError(f"Unknown reasoning level or model entry: {reference!r}")
