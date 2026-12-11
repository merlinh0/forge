from __future__ import annotations

import json
from pathlib import Path

from conftest import write_profile

from agent_forge.harness import Homes, desired
from agent_forge.profile import load
from agent_forge.sync import File, JsonEntry, Link

HOMES = Homes(omp=Path("/h/.omp/agent"), claude=Path("/h/.claude"))


def test_core_layer_reaches_both_harnesses(tmp_path: Path) -> None:
    items = {str(i.path): i for i in desired(load(write_profile(tmp_path, {})), HOMES, "/opt/forge")}

    extension = items["/h/.omp/agent/extensions/forge-repo-rules.ts"]
    assert isinstance(extension, File) and "export default function forgeRepoRules" in extension.content
    for home in ("/h/.omp/agent", "/h/.claude"):
        skill = items[f"{home}/skills/preflight/SKILL.md"]
        assert isinstance(skill, File) and skill.content.startswith("---\nname: preflight\n")
    assert not any(p.startswith("/h/.claude/extensions") for p in items)


def test_profile_skill_replaces_the_core_skill_of_the_same_name(tmp_path: Path) -> None:
    profile = write_profile(tmp_path, {"skills/preflight/SKILL.md": "---\nname: preflight\n---\nmine"})

    items = {str(i.path): i for i in desired(load(profile), HOMES, "/opt/forge")}

    assert "/h/.omp/agent/skills/preflight/SKILL.md" not in items
    link = items["/h/.omp/agent/skills/preflight"]
    assert isinstance(link, Link) and link.target == profile.resolve() / "skills/preflight"


def test_core_installs_rules_and_the_claude_hook(tmp_path: Path) -> None:
    items = {str(i.path): i for i in desired(load(write_profile(tmp_path, {})), HOMES, "/opt/forge")}

    assert "/h/.omp/agent/rules/no-swallowed-errors.md" in items
    assert "/h/.omp/agent/extensions/forge-attribution.json" in items
    hook = items["/h/.claude/settings.json"]
    assert isinstance(hook, JsonEntry) and hook.keys == ("hooks", "PreToolUse")
    assert hook.value == {
        "matcher": "Bash",
        "hooks": [{"type": "command", "command": "/opt/forge hook claude-pre-tool-use", "timeout": 10}],
    }


def test_profile_rule_replaces_the_core_rule_of_the_same_name(tmp_path: Path) -> None:
    profile = write_profile(tmp_path, {"rules/no-swallowed-errors.md": "---\ncondition: x\n---\nmine"})

    items = {str(i.path): i for i in desired(load(profile), HOMES, "/opt/forge")}

    assert isinstance(items["/h/.omp/agent/rules/no-swallowed-errors.md"], Link)


def test_core_installs_the_guard_extensions_with_their_shared_code(tmp_path: Path) -> None:
    items = {str(i.path): i for i in desired(load(write_profile(tmp_path, {})), HOMES, "/opt/forge")}

    for name in (
        "forge-verification.ts",
        "forge-verification.json",
        "forge-protected.ts",
        "forge-protected.json",
        "forge-lib/guards.ts",
        "forge-lib/shell.ts",
    ):
        assert isinstance(items[f"/h/.omp/agent/extensions/{name}"], File), name


def test_every_module_directly_in_extensions_is_an_extension(tmp_path: Path) -> None:
    # omp loads each .ts file directly in extensions/ and reports one with no default export as failed to load. Code the
    # extensions share lives in a subdirectory, which omp does not scan.
    items = desired(load(write_profile(tmp_path, {})), HOMES, "/opt/forge")

    modules = [i for i in items if isinstance(i, File) and i.path.parent.name == "extensions" and i.path.suffix == ".ts"]

    assert {m.path.name for m in modules} >= {
        "forge-verification.ts",
        "forge-protected.ts",
        "forge-repo-rules.ts",
        "forge-attribution.ts",
    }
    for module in modules:
        assert "export default function" in module.content, module.path


def test_the_guard_config_is_generated_from_the_profile(tmp_path: Path) -> None:
    toml = 'version = 1\n[guards]\nverification = "observe"\nprotected = "enforce"\n'
    root = write_profile(tmp_path / "on", {"forge.toml": toml})
    items = {str(i.path): i for i in desired(load(root), HOMES, "/opt/forge")}
    off = {str(i.path): i for i in desired(load(write_profile(tmp_path / "off", {})), HOMES, "/opt/forge")}

    on_config, off_config = items["/h/.omp/agent/extensions/forge-guards.json"], off["/h/.omp/agent/extensions/forge-guards.json"]

    assert isinstance(on_config, File) and isinstance(off_config, File)
    assert json.loads(on_config.content) == {
        "version": 1,
        "verification": "observe",
        "protected": "enforce",
        "profile": str(root.resolve()),
        "agentDir": "/h/.omp/agent",
    }
    assert json.loads(off_config.content)["verification"] == json.loads(off_config.content)["protected"] == "off"
