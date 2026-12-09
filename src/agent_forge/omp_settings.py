"""omp settings, changed through omp's own `omp config` CLI.

omp keeps its settings in YAML (`config.yml` in its agent directory) and forge has no YAML parser,
so omp reads and writes them. forge owns either a whole setting key or single entries of a record
setting (one role in `modelRoles`, one agent in `task.agentModelOverrides`). The manifest keeps the
digest of every value forge wrote: a value set by hand is a conflict, and the user's own entries of
a record are never touched.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from .plugins import PluginError, Runner
from .profile import Harness, Profile

PREFIX = "omp:"


class SettingsError(Exception):
    """omp's settings cannot be read, or the profile asks for something omp cannot hold."""


@dataclass(frozen=True)
class Setting:
    type: str  # omp's setting type: "string", "enum", "boolean", "number", "array", "record", ...
    value: object


Action = Literal["set", "reset", "record", "forget"]


@dataclass(frozen=True)
class Step:
    # reset restores omp's default for a key and removes an entry from its record.
    # record and forget only change the manifest.
    action: Action
    key: str
    entry: str | None  # None: the whole key
    value: object = None  # what set and record hold

    @property
    def address(self) -> str:
        return address(self.key, self.entry)


@dataclass(frozen=True)
class Conflict:
    step: Step  # what --force would do
    reason: str


@dataclass(frozen=True)
class SettingsPlan:
    steps: tuple[Step, ...]
    conflicts: tuple[Conflict, ...]
    skipped: str | None = None  # why omp was not checked; its ownership records are kept

    @property
    def pending(self) -> tuple[Step, ...]:
        """Steps that change omp's settings; record and forget only update the manifest."""
        return tuple(s for s in self.steps if s.action in ("set", "reset"))


def address(key: str, entry: str | None) -> str:
    return f"{PREFIX}{key}" if entry is None else f"{PREFIX}{key}#{entry}"


def digest(value: object) -> str:
    return "json:" + hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def plan(profile: Profile, owned: dict[str, str], run: Runner, has_cli: Callable[[Harness], bool]) -> SettingsPlan:
    if not profile.omp_settings and not owned:
        return SettingsPlan((), ())
    if not has_cli("omp"):
        return SettingsPlan((), (), "`omp` is not on PATH")
    settings = read(run)
    desired = _desired(profile.omp_settings, settings, run)
    whole_keys = {key for key, entry, _ in desired.values() if entry is None}
    entry_keys = {key for key, entry, _ in desired.values() if entry is not None}

    steps: list[Step] = []
    conflicts: list[Conflict] = []
    for addr, mine in sorted(owned.items()):
        if addr in desired:
            continue
        key, entry = _parse(addr)
        other_form = key in (whole_keys if entry is not None else entry_keys)
        if _current(settings, key, entry) != mine or other_form:
            # Gone, changed by hand, or now owned the other way (whole key <-> entries): stop owning it, change nothing.
            steps.append(Step("forget", key, entry))
        else:
            steps.append(Step("reset", key, entry))
    for addr, (key, entry, value) in desired.items():
        want, have, mine = digest(value), _current(settings, key, entry), owned.get(addr)
        if have == want:
            if mine != want:
                steps.append(Step("record", key, entry, value))
        elif have is None or mine == have:
            steps.append(Step("set", key, entry, value))
        else:
            reason = "changed since forge wrote it" if mine else "already set, not by forge"
            conflicts.append(Conflict(Step("set", key, entry, value), reason))
    return SettingsPlan(tuple(steps), tuple(conflicts))


def apply(result: SettingsPlan, owned: dict[str, str], run: Runner, force: bool, backup: Path) -> None:
    """Apply the plan, updating `owned` after each write so a failure midway still leaves it accurate.

    Entries are merged into the record as omp holds it right before the write, so entries that are
    not forge's stay. Conflicts are skipped unless `force`; then the values they replace are saved
    to `backup` (a JSON object, by key) first.
    """
    for step in result.steps:
        if step.action == "record":
            owned[step.address] = digest(step.value)
        elif step.action == "forget":
            owned.pop(step.address, None)
    forced = [c.step for c in result.conflicts] if force else []
    by_key: dict[str, list[Step]] = {}
    for step in [*result.pending, *forced]:
        by_key.setdefault(step.key, []).append(step)
    replaced: dict[str, object] = {}
    for key, steps in by_key.items():
        whole = steps[0].entry is None  # plan never mixes the two forms for one key
        replacing = any(s in forced for s in steps)
        current = read(run).get(key) if replacing or not whole else None
        if current is not None and replacing:
            replaced[key] = current.value
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.write_text(json.dumps(replaced, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if whole:
            _write_key(steps[0], run)
        else:
            _write_entries(key, steps, current, run)
        for step in steps:
            if step.action == "set":
                owned[step.address] = digest(step.value)
            else:
                owned.pop(step.address, None)


def _write_key(step: Step, run: Runner) -> None:
    if step.action == "reset":
        run(["omp", "config", "reset", step.key])
    else:
        # omp takes strings as they are and every other type as JSON.
        value = step.value if isinstance(step.value, str) else json.dumps(step.value)
        run(["omp", "config", "set", step.key, value])


def _write_entries(key: str, steps: list[Step], current: Setting | None, run: Runner) -> None:
    record = dict(_record(key, current.value)) if current is not None else {}
    for step in steps:
        if step.action == "set":
            record[cast(str, step.entry)] = step.value
        else:
            record.pop(cast(str, step.entry), None)
    if record:
        run(["omp", "config", "set", key, json.dumps(record)])
    elif current is not None:
        run(["omp", "config", "reset", key])  # an emptied record goes back to omp's default


def read(run: Runner) -> dict[str, Setting]:
    """The settings omp's global config sets, as written there (defaults are not listed)."""
    output = run(["omp", "config", "list", "--scope", "global", "--json"])
    data = _object(output, "omp config list")
    settings: dict[str, Setting] = {}
    for key, item in data.items():
        if not isinstance(item, dict) or "value" not in item:
            raise SettingsError(f"`omp config list` returned {key!r} without a value: {item!r}")
        fields = cast(dict[str, object], item)
        settings[key] = Setting(str(fields.get("type")), fields["value"])
    return settings


def _desired(wanted: dict[str, object], settings: dict[str, Setting], run: Runner) -> dict[str, tuple[str, str | None, object]]:
    """Profile settings by address. Each key's type comes from omp, so a key omp does not know fails here, not mid-apply."""
    desired: dict[str, tuple[str, str | None, object]] = {}
    for key, value in sorted(wanted.items()):
        is_table = isinstance(value, dict)
        # An unquoted dotted TOML key (task.eager = ...) arrives as a table under its first part.
        hint = '; a dotted setting key needs quotes in TOML: "task.eager" = ...' if is_table else ""
        try:
            kind = settings[key].type if key in settings else _type(key, run)
        except PluginError as e:
            raise SettingsError(f"[omp.settings] {key}: {e}{hint}") from e
        if not is_table:
            desired[address(key, None)] = (key, None, value)
            continue
        if kind != "record":
            raise SettingsError(f"[omp.settings] {key}: a table sets entries of a record setting, but {key} is a {kind}{hint}")
        for entry, entry_value in sorted(cast(dict[str, object], value).items()):
            desired[address(key, entry)] = (key, entry, entry_value)
    return desired


def _type(key: str, run: Runner) -> str:
    return str(_object(run(["omp", "config", "get", key, "--json"]), "omp config get").get("type"))


def _current(settings: dict[str, Setting], key: str, entry: str | None) -> str | None:
    """Digest of the value at the address in omp's global config, comparable with the manifest's; None when absent."""
    if key not in settings:
        return None
    value = settings[key].value
    if entry is None:
        return digest(value)
    record = _record(key, value)
    return digest(record[entry]) if entry in record else None


def _record(key: str, value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise SettingsError(f"omp setting {key} is not a record ({value!r}); forge only merges entries into a record")
    return cast(dict[str, object], value)


def _parse(addr: str) -> tuple[str, str | None]:
    if not addr.startswith(PREFIX) or len(addr) == len(PREFIX):
        raise SettingsError(f"unrecognised omp setting record {addr!r} in forge's manifest")
    key, sep, entry = addr[len(PREFIX) :].partition("#")
    return key, entry if sep else None


def _object(output: str, command: str) -> dict[str, object]:
    try:
        data = json.loads(output)
    except json.JSONDecodeError as e:
        raise SettingsError(f"`{command}` printed non-JSON output: {output[:200]!r}") from e
    if not isinstance(data, dict):
        raise SettingsError(f"`{command}` returned {type(data).__name__}, expected an object")
    return cast(dict[str, object], data)
