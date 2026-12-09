"""Which of a repository's instruction files each harness actually loads.

A rule an agent never sees is not a rule. This audit lists every instruction source found in a
repository and whether omp and Claude Code load it on their own, so gaps are visible before
they turn into review findings. Loading behaviour follows each harness's documentation
(omp: docs/context-files.md, docs/skills.md, docs/rulebook-matching-pipeline.md).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Source:
    pattern: str  # glob relative to the repository root
    omp: bool
    claude: bool
    note: str


SOURCES: tuple[Source, ...] = (
    Source("AGENTS.md", omp=True, claude=False, note="omp walks up from cwd; Claude Code reads CLAUDE.md only"),
    Source("**/AGENTS.md", omp=True, claude=False, note="nested: omp loads it only when a session starts below it"),
    Source("CLAUDE.md", omp=True, claude=True, note=""),
    Source(".claude/CLAUDE.md", omp=True, claude=True, note="omp reads it from the session's cwd only"),
    Source(".omp/AGENTS.md", omp=True, claude=False, note=""),
    Source(".omp/RULES.md", omp=True, claude=False, note="sticky: also reaches omp subagents"),
    Source(".omp/rules/*.md", omp=True, claude=False, note=""),
    Source(".claude/rules/**/*.md", omp=False, claude=True, note="omp does not load these: agents must read them"),
    Source(".claude/skills/*/SKILL.md", omp=True, claude=True, note=""),
    Source(".cursor/BUGBOT.md", omp=False, claude=False, note="Cursor Bugbot's review rules: feed them to the pre-push reviewer"),
    Source(".cursor/rules/*.mdc", omp=False, claude=False, note="Cursor only"),
)

_SKIP_DIRS = {"node_modules", ".git", ".venv", "dist", "build", ".turbo", ".next", ".worktrees"}


@dataclass(frozen=True)
class Found:
    source: Source
    paths: tuple[Path, ...]


def audit(root: Path) -> list[Found]:
    found: list[Found] = []
    for source in SOURCES:
        if source.pattern == "**/AGENTS.md":
            paths = _nested(root, "AGENTS.md")
        elif not any(c in source.pattern for c in "*?["):
            # Open the path like the harnesses do, so a case-insensitive filesystem matches `.claude/claude.md` too.
            paths = (root / source.pattern,) if (root / source.pattern).is_file() else ()
        else:  # every other pattern stays inside a small config directory
            paths = tuple(sorted(p for p in root.glob(source.pattern) if p.is_file()))
        if paths:
            found.append(Found(source, paths))
    return found


def _nested(root: Path, name: str) -> tuple[Path, ...]:
    """Files called `name` below the root, skipping dependency, build and hidden directories."""
    hits: list[Path] = []
    for directory, subdirs, files in os.walk(root):
        subdirs[:] = [d for d in subdirs if d not in _SKIP_DIRS and not d.startswith(".")]
        if name in files and Path(directory) != root:
            hits.append(Path(directory) / name)
    return tuple(sorted(hits))
