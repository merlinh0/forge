"""Refuse a commit or a pull request that carries AI attribution, as a Claude Code PreToolUse hook.

Same check as the omp extension `forge-attribution.ts`: both read the patterns from
`core/omp/extensions/forge-attribution.json`, and both run the cases in tests/attribution-cases.json. Each shell word of the
command is read as a paragraph of its own, so `-m x -m "Co-authored-by: ..."`, `--trailer "..."` and `--body "..."` are caught.
"""

from __future__ import annotations

import importlib.resources
import json
import re
import shlex
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import cast

BLOCK = 2  # Claude Code's exit code for "refuse this tool call and show stderr to the model"
QUOTES = "\"' \t"  # shell quoting around a message line, trimmed from the quote in the reason


@dataclass(frozen=True)
class Patterns:
    commands: tuple[re.Pattern[str], ...]
    message_file: re.Pattern[str]
    line_break: re.Pattern[str]  # real newlines, and `\n` typed inside a quoted -m message
    attribution: tuple[re.Pattern[str], ...]
    option_prefixes: tuple[re.Pattern[str], ...]  # the option in front of an attached value: --trailer=x, -m"x", -am"x"


@cache
def patterns() -> Patterns:
    source = importlib.resources.files("agent_forge") / "core/omp/extensions/forge-attribution.json"
    data = cast(dict[str, object], json.loads(source.read_text(encoding="utf-8")))
    return Patterns(
        commands=tuple(re.compile(p, re.I) for p in cast(list[str], data["commands"])),
        message_file=re.compile(cast(str, data["messageFileFlag"]), re.I),
        line_break=re.compile(cast(str, data["lineBreak"])),
        attribution=tuple(re.compile(p, re.I) for p in cast(list[str], data["attribution"])),
        option_prefixes=tuple(re.compile(p) for p in cast(list[str], data["optionPrefixes"])),
    )


def violation(command: str, cwd: Path) -> str | None:
    """Why the command must not run, or None when it carries no AI attribution."""
    p = patterns()
    if not any(c.search(command) for c in p.commands):
        return None
    texts = [command]
    for match in p.message_file.finditer(command):
        file = cwd / match.group(1).strip("\"'")
        if file.is_file():
            texts.append(file.read_text(encoding="utf-8", errors="replace"))
    texts += [text for word in _words(command) for text in (word, *(r.sub("", word) for r in p.option_prefixes))]
    for line in (line for text in texts for line in p.line_break.split(text)):
        if any(a.search(line) for a in p.attribution):
            return (
                f'Blocked by forge: this commit or pull request carries AI attribution ("{line.strip().strip(QUOTES)[:120]}"). '
                "Remove that line, and any 'Generated with' footer, then run the command again."
            )
    return None


def _words(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:  # an unbalanced quote: the shell would refuse it too, and the command text itself is checked
        return command.split()


def claude_pre_tool_use(payload: str) -> tuple[int, str]:
    """(exit code, stderr) for one Claude Code PreToolUse event."""
    try:
        event = json.loads(payload)
    except json.JSONDecodeError as e:
        return 1, f"forge hook: unreadable PreToolUse payload ({e})"
    if not isinstance(event, dict):
        return 1, "forge hook: the PreToolUse payload is not a JSON object"
    event = cast(dict[str, object], event)
    tool_input = event.get("tool_input")
    if event.get("tool_name") != "Bash" or not isinstance(tool_input, dict):
        return 0, ""
    command = cast(dict[str, object], tool_input).get("command")
    if not isinstance(command, str):
        return 0, ""
    reason = violation(command, Path(str(event.get("cwd") or ".")))
    return (BLOCK, reason) if reason else (0, "")
