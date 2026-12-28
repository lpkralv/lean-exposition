"""Read the literal TeX arguments and preamble macros used in layout files."""

from dataclasses import dataclass
import re

from run_pipeline import tex_argument_end


COMMAND = re.compile(r"\\(?:[A-Za-z]+|.)")
DECLARATION = re.compile(r"\\(newcommand|renewcommand|DeclareRobustCommand|DeclareMathOperator|def)\*?(?![A-Za-z])")
PARAMETER = re.compile(r"#([1-9])")
SPACE = re.compile(r"\s*")


def group(text, start, opening="{"):
    start = SPACE.match(text, start).end()
    if text.startswith(opening, start):
        if end := tex_argument_end(text, start + 1, opening):
            return text[start + 1:end - 1], end
    return None


def argument(text, start):
    if result := group(text, start):
        return result
    while start < len(text) and text[start].isspace():
        start += 1
    if match := COMMAND.match(text, start):
        return match[0], match.end()
    if start < len(text) and text[start] not in "{}":
        return text[start], start + 1
    return None


@dataclass(frozen=True)
class Macro:
    body: str
    arity: int
    default: str | None = None

    def apply(self, text, start):
        args = []
        if self.default is not None:
            value, start = group(text, start, "[") or (self.default, start)
            args.append(value)
        for _ in range(self.arity - len(args)):
            result = argument(text, start)
            if result is None:
                return None
            value, start = result
            args.append(value)
        return PARAMETER.sub(lambda m: args[int(m[1]) - 1], self.body), start


def preamble_macros(preamble):
    result = {}
    cursor = 0
    while match := DECLARATION.search(preamble, cursor):
        cursor = match.end()
        if not (name := argument(preamble, cursor)) or not COMMAND.fullmatch(name[0]):
            continue
        command, cursor = name
        kind = match[1]
        arity, default = 0, None
        if kind == "def":
            cursor = SPACE.match(preamble, cursor).end()
            parameters = re.match(r"(?:#[1-9])*", preamble[cursor:])[0]
            cursor += len(parameters)
            if parameters != "".join(f"#{n}" for n in range(1, len(parameters) // 2 + 1)):
                continue
            arity = len(parameters) // 2
        elif count := group(preamble, cursor, "["):
            if not count[0].isdigit() or not 0 <= int(count[0]) <= 9:
                continue
            arity, cursor = int(count[0]), count[1]
            if arity and (optional := group(preamble, cursor, "[")):
                default, cursor = optional
        if body := group(preamble, cursor):
            value, cursor = body
            if kind == "DeclareMathOperator":
                value = r"\operatorname{" + value + "}"
            if all(int(m[1]) <= arity for m in PARAMETER.finditer(value)):
                result[command] = Macro(value, arity, default)
    return result


def expand(text, macros):
    """Substitute literal macro bodies without executing TeX."""
    budget = 10_000

    def substitute(value, active):
        nonlocal budget
        pieces = []
        cursor = 0
        while match := COMMAND.search(value, cursor):
            if budget <= 0:
                break
            pieces.append(value[cursor:match.start()])
            cursor = match.end()
            command = match[0]
            macro = macros.get(command)
            aliases = set(active)
            while (macro and macro.arity == 0 and command not in aliases
                   and macro.body.strip() in macros):
                aliases.add(command)
                command = macro.body.strip()
                macro = macros[command]
            if macro is None or command in aliases or not (call := macro.apply(value, cursor)):
                pieces.append(match[0])
                continue
            budget -= 1
            body, cursor = call
            if macro.arity == 0 and command[1:].isalpha():
                while cursor < len(value) and value[cursor] in " \t":
                    cursor += 1
            pieces.append(substitute(body, aliases | {command}))
            # Preserve a control-word boundary when a substitution ends in one.
            if (cursor < len(value) and value[cursor].isascii() and value[cursor].isalpha()
                    and re.search(r"\\[A-Za-z]+$", pieces[-1])):
                pieces.append(" ")
        return "".join(pieces) + value[cursor:]

    return substitute(text, set())


def command_arguments(text, commands, arity=1, *, optional=False):
    """Yield complete commands with their braced arguments and offsets."""
    pattern = re.compile(r"\\(?:" + commands + r")\*?(?![A-Za-z])")
    for match in pattern.finditer(text):
        end = match.end()
        if optional and (option := group(text, end, "[")):
            end = option[1]
        values = []
        for _ in range(arity):
            if result := group(text, end):
                value, end = result
                values.append(value)
            else:
                break
        if len(values) == arity:
            yield match.start(), end, values
