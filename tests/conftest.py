from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from agent_forge.cli import Context
from agent_forge.plugins import PluginError
from agent_forge.profile import Harness

FORGE = "/opt/forge/bin/forge"


def write_profile(root: Path, files: dict[str, str]) -> Path:
    for name, text in {"forge.toml": "version = 1\n", **files}.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


# The omp settings the tests use, with omp's type for each; `omp config` refuses any other key.
OMP_SETTING_TYPES = {
    "task.eager": "enum",
    "task.enableEffort": "boolean",
    "modelRoles": "record",
    "task.agentModelOverrides": "record",
    "task.agentMcp": "record",
}


class FakeHarnesses:
    """Stands in for the `omp plugin`, `omp config` and `claude plugin` CLIs, keeping their state in memory."""

    def __init__(self) -> None:
        self.installed: dict[str, set[str]] = {"omp": set(), "claude": set()}
        self.project_installed: dict[str, set[str]] = {"omp": set(), "claude": set()}
        self.marketplaces: dict[str, set[str]] = {"omp": set(), "claude": set()}
        self.calls: list[list[str]] = []
        self.missing: set[str] = set()
        self.omp_config: dict[str, object] = {}  # what omp's global config.yml sets

    def has_cli(self, harness: Harness) -> bool:
        return harness not in self.missing

    def run(self, argv: Sequence[str]) -> str:
        """Outputs copied from omp 2026.12 and Claude Code, including omp's table for `marketplace list`."""
        argv = list(argv)
        self.calls.append(argv)
        harness, action = argv[0], argv[2:]
        if argv[:2] == ["omp", "config"]:
            return self._omp_config(argv)
        match action:
            case ["list", "--json"]:
                entries = [{"id": i, "scope": "user"} for i in sorted(self.installed[harness])]
                entries += [{"id": i, "scope": "project"} for i in sorted(self.project_installed[harness])]
                return json.dumps(entries if harness == "claude" else {"npm": [], "marketplace": entries})
            case ["marketplace", "list", "--json"] if harness == "claude":
                return json.dumps([{"name": n} for n in sorted(self.marketplaces[harness])])
            case ["marketplace", "list"] if harness == "omp":
                if not self.marketplaces[harness]:
                    return "No marketplaces configured\n\nAdd one with: omp plugin marketplace add <source>\n"
                rows = "".join(f"  {n}  owner/{n}\n" for n in sorted(self.marketplaces[harness]))
                return f"Configured Marketplaces:\n\n{rows}"
            case ["marketplace", "add", source]:
                name = source.split("/")[-1]
                if name in self.marketplaces[harness]:
                    raise PluginError(f'Marketplace "{name}" already exists')
                self.marketplaces[harness].add(name)
            case ["install", plugin_id]:
                self.installed[harness].add(plugin_id)
            case ["uninstall", plugin_id]:
                self.installed[harness].discard(plugin_id)
            case _:
                raise AssertionError(f"unexpected command {argv}")
        return ""

    def _omp_config(self, argv: list[str]) -> str:
        """Mirrors omp 2026.12: strings are taken as they are, other types as JSON; a record is replaced whole."""
        key = argv[3] if len(argv) > 3 else ""
        if argv[2] != "list" and key not in OMP_SETTING_TYPES:
            raise PluginError(f"`{' '.join(argv)}` exited with 1: Unknown setting: {key}")
        match argv[2:]:
            case ["list", "--scope", "global", "--json"]:
                listed = {k: {"value": v, "type": OMP_SETTING_TYPES[k], "description": ""} for k, v in self.omp_config.items()}
                return json.dumps(listed)
            case ["get", _, "--json"]:
                setting = {"key": key, "value": self.omp_config.get(key), "type": OMP_SETTING_TYPES[key], "description": ""}
                return json.dumps(setting)
            case ["set", _, value]:
                self.omp_config[key] = value if OMP_SETTING_TYPES[key] in ("string", "enum") else json.loads(value)
                return f"✓ Set {key} = {value}\n"
            case ["reset", _]:
                self.omp_config.pop(key, None)
                return f"✓ Reset {key}\n"
            case _:
                raise AssertionError(f"unexpected command {argv}")

    def mutations(self) -> list[list[str]]:
        return [c for c in self.calls if "list" not in c and "get" not in c]


@pytest.fixture
def fake() -> FakeHarnesses:
    return FakeHarnesses()


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def ctx(home: Path, fake: FakeHarnesses) -> tuple[Context, list[str]]:
    lines: list[str] = []
    return Context(env={}, home=home, run=fake.run, has_cli=fake.has_cli, out=lines.append, forge_command=FORGE), lines
