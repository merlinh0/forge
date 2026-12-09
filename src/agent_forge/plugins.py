"""Third-party plugins, installed through each harness's own plugin manager.

forge never copies a plugin's files: it asks `omp plugin` or `claude plugin` to install it, so
upgrades, caches and uninstalls stay the harness's job. forge remembers which installs it made
and only ever uninstalls those.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal, cast

from .profile import HARNESSES, Harness, Plugin, Profile

Runner = Callable[[Sequence[str]], str]


class PluginError(Exception):
    """A harness plugin command failed; the message keeps its exit code and output."""


def run_command(argv: Sequence[str]) -> str:
    try:
        proc = subprocess.run(list(argv), capture_output=True, text=True, timeout=600, check=False)
    except FileNotFoundError as e:
        raise PluginError(f"{argv[0]} is not installed") from e
    if proc.returncode != 0:
        output = (proc.stderr.strip() or proc.stdout.strip())[-2000:]
        raise PluginError(f"`{' '.join(argv)}` exited with {proc.returncode}: {output}")
    return proc.stdout


@dataclass(frozen=True)
class Step:
    action: Literal["install", "uninstall"]
    harness: Harness
    plugin_id: str
    marketplace: str | None  # source to add first when the harness does not know the marketplace yet

    @property
    def key(self) -> str:
        return ownership_key(self.harness, self.plugin_id)


@dataclass(frozen=True)
class PluginPlan:
    steps: tuple[Step, ...]
    skipped: tuple[str, ...]  # harnesses whose CLI is not on PATH, with the reason
    # Installs forge made that are gone (uninstalled by hand): forget them, so a later install by the
    # user is never mistaken for forge's and uninstalled.
    forget: tuple[str, ...] = ()


def ownership_key(harness: Harness, plugin_id: str) -> str:
    return f"{harness}:{plugin_id}"


def available(harness: Harness) -> bool:
    return shutil.which(harness) is not None


def plan(profile: Profile, owned: set[str], run: Runner, has_cli: Callable[[Harness], bool] = available) -> PluginPlan:
    wanted: dict[str, tuple[Harness, Plugin]] = {ownership_key(h, p.id): (h, p) for p in profile.plugins for h in p.harnesses}
    owned_parsed = [_parse_key(key) for key in sorted(owned)]
    involved: set[Harness] = {h for h, _ in [*wanted.values(), *owned_parsed]}
    harnesses: list[Harness] = [h for h in HARNESSES if h in involved]
    skipped = tuple(f"{h}: `{h}` is not on PATH" for h in harnesses if not has_cli(h))
    installed = {h: installed_ids(h, run) for h in harnesses if has_cli(h)}

    steps: list[Step] = []
    for key, (harness, plugin) in wanted.items():
        if harness not in installed:
            continue
        present = plugin.id in installed[harness]
        if plugin.status == "adopted" and not present:
            steps.append(Step("install", harness, plugin.id, plugin.marketplace))
        elif plugin.status == "retired" and present and key in owned:
            steps.append(Step("uninstall", harness, plugin.id, None))
    forget: list[str] = []
    for harness, plugin_id in owned_parsed:
        key = ownership_key(harness, plugin_id)
        if harness not in installed:
            continue  # its CLI is missing: nothing can be checked, keep the record
        if plugin_id not in installed[harness]:
            forget.append(key)
        elif key not in wanted:
            steps.append(Step("uninstall", harness, plugin_id, None))
    return PluginPlan(tuple(steps), skipped, tuple(forget))


def _parse_key(key: str) -> tuple[Harness, str]:
    name, _, plugin_id = key.partition(":")
    for harness in HARNESSES:
        if harness == name and plugin_id:
            return harness, plugin_id
    raise PluginError(f"unrecognised plugin ownership record {key!r} in forge's manifest")


def apply(step: Step, run: Runner) -> None:
    if step.action == "uninstall":
        run([step.harness, "plugin", "uninstall", step.plugin_id])
        return
    marketplace_name = step.plugin_id.split("@", 1)[1]
    if step.marketplace and marketplace_name not in marketplace_names(step.harness, run):
        run([step.harness, "plugin", "marketplace", "add", step.marketplace])
    run([step.harness, "plugin", "install", step.plugin_id])


def installed_ids(harness: Harness, run: Runner) -> set[str]:
    """User-scope plugin ids the harness has installed (marketplace installs only)."""
    data = _json(run([harness, "plugin", "list", "--json"]), harness)
    if harness == "omp":  # {"npm": [...], "marketplace": [{"id", "scope", ...}]}
        if not isinstance(data, dict):
            raise PluginError(f"`omp plugin list --json` returned {type(data).__name__}, expected an object")
        data = cast(dict[str, object], data).get("marketplace", [])
    return {_field(p, "id", harness) for p in _objects(data, harness) if p.get("scope") == "user"}


def marketplace_names(harness: Harness, run: Runner) -> set[str]:
    if harness == "claude":
        output = run(["claude", "plugin", "marketplace", "list", "--json"])
        return {_field(m, "name", harness) for m in _objects(_json(output, harness), harness)}
    # omp ignores --json here and prints a table: a header line, a blank line, then "  <name>  <source>" rows.
    lines = run(["omp", "plugin", "marketplace", "list"]).strip().splitlines()
    if not lines or lines[0].startswith("No marketplaces configured"):
        return set()
    if lines[0].strip() != "Configured Marketplaces:":
        raise PluginError(f"unrecognised `omp plugin marketplace list` output: {lines[0]!r}")
    return {line.split()[0] for line in lines[1:] if line.strip()}


def _json(output: str, harness: Harness) -> object:
    try:
        return json.loads(output)
    except json.JSONDecodeError as e:
        raise PluginError(f"`{harness} plugin` printed non-JSON output: {output[:200]!r}") from e


def _objects(data: object, harness: Harness) -> list[dict[str, object]]:
    if not isinstance(data, list):
        raise PluginError(f"`{harness} plugin` returned {type(data).__name__}, expected a list")
    objects: list[dict[str, object]] = []
    for item in cast(list[object], data):
        if not isinstance(item, dict):
            raise PluginError(f"`{harness} plugin` returned a list entry that is not an object: {item!r}")
        objects.append(cast(dict[str, object], item))
    return objects


def _field(entry: dict[str, object], name: str, harness: Harness) -> str:
    if not isinstance(value := entry.get(name), str):
        raise PluginError(f"`{harness} plugin` returned an entry without a string {name!r}: {entry!r}")
    return value
