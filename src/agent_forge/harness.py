"""Where each harness reads user-level configuration, and what a profile becomes there.

Both harnesses read these locations in every session, whatever directory it starts in; that is
what makes the profile apply everywhere.

forge also ships a built-in layer (`core/`), installed for every profile:
  core/skills/<name>/**   → both harnesses' skills/<name>/ (a profile skill of the same name replaces it)
  core/omp/**             → omp's agent directory (e.g. extensions/)
  core/claude/**          → Claude Code's configuration directory

The guard extensions read `extensions/forge-guards.json`, which is generated from the profile's `[guards]`.
"""

from __future__ import annotations

import importlib.resources
import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from importlib.resources.abc import Traversable
from pathlib import Path, PurePosixPath

from .profile import Profile
from .sync import File, Item, JsonEntry, JsonKey, Link


@dataclass(frozen=True)
class Homes:
    omp: Path  # omp's active agent directory
    claude: Path  # Claude Code's configuration directory

    @classmethod
    def from_env(cls, env: Mapping[str, str], home: Path) -> Homes:
        return cls(
            omp=Path(env.get("PI_CODING_AGENT_DIR") or home / ".omp/agent"),
            claude=Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude"),
        )


def desired(profile: Profile, homes: Homes, forge_command: str) -> list[Item]:
    """Everything forge installs. `forge_command` is how hooks call back into this forge (absolute path)."""
    return [*_omp(profile, homes.omp), *_claude(profile, homes.claude), *_core(profile, homes, forge_command)]


def _core(profile: Profile, homes: Homes, forge_command: str) -> list[Item]:
    # A profile skill or omp rule with the same name replaces the built-in one.
    own_skills = {s.name for s in profile.skills}
    own_rules = {r.name for r in profile.omp_rules}
    items: list[Item] = []
    for path, text in _files(importlib.resources.files("agent_forge") / "core", PurePosixPath()):
        top, rest = path.parts[0], PurePosixPath(*path.parts[1:])
        if top == "skills" and path.parts[1] not in own_skills:
            items += [File(homes.omp / path, text), File(homes.claude / path, text)]
        elif top == "omp" and not (rest.parts[0] == "rules" and rest.name in own_rules):
            items.append(File(homes.omp / rest, text))
        elif top == "claude":
            items.append(File(homes.claude / rest, text))
    # Claude Code runs hooks from settings.json; forge owns this one entry, not the user's other hooks.
    attribution_hook = {
        "matcher": "Bash",
        "hooks": [{"type": "command", "command": f"{forge_command} hook claude-pre-tool-use", "timeout": 10}],
    }
    items.append(JsonEntry(homes.claude / "settings.json", ("hooks", "PreToolUse"), attribution_hook))
    # The omp guard extensions (forge-verification.ts, forge-protected.ts) take their mode and the paths they
    # protect from here: the profile holds the rule files, the agent directory the installed copies.
    guards = {
        "version": 1,
        "verification": profile.guards.verification,
        "protected": profile.guards.protected,
        "profile": str(profile.root),
        "agentDir": str(homes.omp),
    }
    items.append(File(homes.omp / "extensions/forge-guards.json", json.dumps(guards, indent=2) + "\n"))
    return items


def _files(node: Traversable, path: PurePosixPath) -> Iterator[tuple[PurePosixPath, str]]:
    for child in sorted(node.iterdir(), key=lambda c: c.name):
        if child.name.startswith((".", "__")):
            continue
        if child.is_dir():
            yield from _files(child, path / child.name)
        else:
            yield path / child.name, child.read_text(encoding="utf-8")


def _omp(profile: Profile, home: Path) -> list[Item]:
    # One RULES.md, hard rules first, like CLAUDE.md. omp places RULES.md before its last system-prompt
    # cache breakpoint and AGENTS.md after it, so context in AGENTS.md is written to the prompt cache
    # again by every new session (at twice the input price), while RULES.md is read from it. RULES.md
    # also reaches task subagents, which drop AGENTS.md.
    items: list[Item] = []
    parts = [(text, name) for text, name in ((profile.rules, "rules.md"), (profile.context, "context.md")) if text]
    if parts:
        items.append(File(home / "RULES.md", _combined(profile, parts)))
    items += [Link(home / "skills" / s.name, s) for s in profile.skills]
    items += [Link(home / "rules" / r.name, r) for r in profile.omp_rules]
    return items


def _claude(profile: Profile, home: Path) -> list[Item]:
    # Claude Code has a single user-level instruction file; hard rules go first so they are read first.
    items: list[Item] = []
    parts = [(text, name) for text, name in ((profile.rules, "rules.md"), (profile.context, "context.md")) if text]
    if parts:
        items.append(File(home / "CLAUDE.md", _combined(profile, parts)))
    items += [Link(home / "skills" / s.name, s) for s in profile.skills]
    items += [JsonKey(home / "settings.json", key, value) for key, value in sorted(profile.claude_settings.items())]
    return items


def _combined(profile: Profile, parts: list[tuple[str, str]]) -> str:
    sources = " + ".join(str(profile.root / name) for _, name in parts)
    return _header(sources) + "\n\n".join(text for text, _ in parts) + "\n"


def _header(source: str) -> str:
    return f"<!-- Generated by forge from {source}. Edit the source, then run `forge sync`. -->\n\n"
