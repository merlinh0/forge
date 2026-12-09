from __future__ import annotations

from pathlib import Path

from conftest import write_profile

from agent_forge.harness import Homes, desired
from agent_forge.profile import load
from agent_forge.sync import File, Link

HOMES = Homes(omp=Path("/h/.omp/agent"), claude=Path("/h/.claude"))


def test_core_layer_reaches_both_harnesses(tmp_path: Path) -> None:
    items = {str(i.path): i for i in desired(load(write_profile(tmp_path, {})), HOMES)}

    extension = items["/h/.omp/agent/extensions/forge-repo-rules.ts"]
    assert isinstance(extension, File) and "export default function forgeRepoRules" in extension.content
    for home in ("/h/.omp/agent", "/h/.claude"):
        skill = items[f"{home}/skills/preflight/SKILL.md"]
        assert isinstance(skill, File) and skill.content.startswith("---\nname: preflight\n")
    assert not any(p.startswith("/h/.claude/extensions") for p in items)


def test_profile_skill_replaces_the_core_skill_of_the_same_name(tmp_path: Path) -> None:
    profile = write_profile(tmp_path, {"skills/preflight/SKILL.md": "---\nname: preflight\n---\nmine"})

    items = {str(i.path): i for i in desired(load(profile), HOMES)}

    assert "/h/.omp/agent/skills/preflight/SKILL.md" not in items
    link = items["/h/.omp/agent/skills/preflight"]
    assert isinstance(link, Link) and link.target == profile.resolve() / "skills/preflight"
