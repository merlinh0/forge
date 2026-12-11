"""A profile: the instructions, skills, rules and plugins forge installs into every agent harness.

Layout (fixed by convention, so there is nothing to configure for the common case):

    <profile>/
      forge.toml            plugins and harness settings
      context.md            long background
      rules.md              short hard rules, placed before the background
      skills/<name>/SKILL.md
      rules/<name>.md       omp rules (rulebook or TTSR triggers)

`{profile}` inside context.md and rules.md expands to the profile's absolute path, so the
text can point at files kept next to it (for example a knowledge/ directory).
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeVar, cast, get_args
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

Harness = Literal["omp", "claude"]
Status = Literal["trial", "adopted", "retired"]
HARNESSES: tuple[Harness, ...] = get_args(Harness)
STATUSES: tuple[Status, ...] = get_args(Status)
PROFILE_FILE = "forge.toml"
SCHEMA_VERSION = 1
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")  # a GitHub login: it ends up inside a search query


class ProfileError(Exception):
    """The profile is missing or invalid. The message names the file and the offending field."""


@dataclass(frozen=True)
class Plugin:
    id: str  # "<plugin>@<marketplace>", as both harnesses spell it
    marketplace: str  # source passed to `<harness> plugin marketplace add`
    harnesses: tuple[Harness, ...]
    status: Status
    evidence: str | None  # why it is adopted or retired: a bench result, a PR, a link

    @property
    def marketplace_name(self) -> str:
        return self.id.split("@", 1)[1]


@dataclass(frozen=True)
class Outcomes:
    """`[outcomes]`: what `forge outcomes` reads."""

    accounts: tuple[str, ...]  # GitHub logins whose merged pull requests it counts; each is logged in to `gh`
    clones: tuple[str, ...]  # local clones to reuse, as paths or globs; each is matched to its repository by `origin`
    timezone: ZoneInfo  # where days and ISO weeks begin


@dataclass(frozen=True)
class Profile:
    root: Path
    context: str | None
    rules: str | None
    skills: tuple[Path, ...]
    omp_rules: tuple[Path, ...]
    plugins: tuple[Plugin, ...]
    claude_settings: dict[str, object]
    # omp setting keys forge owns. A table value owns only its entries of that record setting, not the whole record.
    omp_settings: dict[str, object]
    outcomes: Outcomes | None = None


def load(root: Path) -> Profile:
    root = root.expanduser().resolve()
    manifest = root / PROFILE_FILE
    if not manifest.is_file():
        raise ProfileError(f"{manifest} not found; run `forge init` to create a profile")
    try:
        data = _table(tomllib.loads(manifest.read_text(encoding="utf-8")), str(manifest))
    except tomllib.TOMLDecodeError as e:
        raise ProfileError(f"{manifest}: {e}") from e

    _only_keys(data, {"version", "plugin", "claude", "omp", "outcomes"}, str(manifest))
    if data.get("version") != SCHEMA_VERSION:
        raise ProfileError(f"{manifest}: version must be {SCHEMA_VERSION}, got {data.get('version')!r}")
    claude = _table(data.get("claude", {}), f"{manifest} [claude]")
    _only_keys(claude, {"settings"}, f"{manifest} [claude]")
    settings = _table(claude.get("settings", {}), f"{manifest} [claude.settings]")
    if "hooks" in settings:
        # forge adds its own entries inside `hooks`; owning the whole key would fight them on every sync.
        raise ProfileError(f"{manifest} [claude.settings]: `hooks` cannot be set here; keep your hooks in settings.json")
    omp = _table(data.get("omp", {}), f"{manifest} [omp]")
    _only_keys(omp, {"settings"}, f"{manifest} [omp]")
    omp_settings = _omp_settings(_table(omp.get("settings", {}), f"{manifest} [omp.settings]"), f"{manifest} [omp.settings]")
    outcomes = None
    if "outcomes" in data:
        outcomes = _outcomes(_table(data["outcomes"], f"{manifest} [outcomes]"), f"{manifest} [outcomes]")

    entries = data.get("plugin", [])
    if not isinstance(entries, list):
        raise ProfileError(f"{manifest}: plugin must be an array of tables ([[plugin]])")
    plugins = tuple(
        _plugin(_table(entry, f"{manifest} [[plugin]] #{i + 1}"), f"{manifest} [[plugin]] #{i + 1}")
        for i, entry in enumerate(cast(list[object], entries))
    )
    ids = [p.id for p in plugins]
    if duplicate := next((i for i in ids if ids.count(i) > 1), None):
        raise ProfileError(f"{manifest}: plugin {duplicate} is listed twice")

    return Profile(
        root=root,
        context=_text(root / "context.md", root),
        rules=_text(root / "rules.md", root),
        skills=_children(root / "skills", lambda p: p.is_dir() and (p / "SKILL.md").is_file()),
        omp_rules=_children(root / "rules", lambda p: p.is_file() and p.suffix == ".md"),
        plugins=plugins,
        claude_settings=settings,
        omp_settings=omp_settings,
        outcomes=outcomes,
    )


def _omp_settings(settings: dict[str, object], where: str) -> dict[str, object]:
    for key, value in settings.items():
        if not key or "#" in key:
            raise ProfileError(f"{where}: {key!r} is not an omp setting key")
        try:
            json.dumps(value)  # omp takes records, arrays, booleans and numbers as JSON
        except TypeError as e:
            raise ProfileError(f"{where}: {key} must be a string, number, boolean, array or table") from e
    return settings


def _plugin(entry: dict[str, object], where: str) -> Plugin:
    _only_keys(entry, {"id", "marketplace", "harnesses", "status", "evidence"}, where)
    plugin_id, marketplace, evidence = entry.get("id"), entry.get("marketplace"), entry.get("evidence")
    if not isinstance(plugin_id, str) or plugin_id.count("@") != 1 or plugin_id.startswith("@") or plugin_id.endswith("@"):
        raise ProfileError(f"{where}: id must look like 'plugin@marketplace', got {plugin_id!r}")
    if not isinstance(marketplace, str) or not marketplace:
        raise ProfileError(f"{where}: marketplace is required (e.g. 'owner/repo')")
    if evidence is not None and not isinstance(evidence, str):
        raise ProfileError(f"{where}: evidence must be a string")
    status: Status = _one_of(entry.get("status", "adopted"), STATUSES, f"{where}: status")
    names = entry.get("harnesses", list(HARNESSES))
    if not isinstance(names, list) or not names:
        raise ProfileError(f"{where}: harnesses must be a non-empty list of {', '.join(HARNESSES)}")
    harnesses: tuple[Harness, ...] = tuple(_one_of(n, HARNESSES, f"{where}: each harness") for n in cast(list[object], names))
    return Plugin(id=plugin_id, marketplace=marketplace, harnesses=harnesses, status=status, evidence=evidence)


_Choice = TypeVar("_Choice", bound=str)


def _one_of(value: object, choices: tuple[_Choice, ...], what: str) -> _Choice:
    for choice in choices:
        if value == choice:
            return choice
    raise ProfileError(f"{what} must be one of {', '.join(choices)}, got {value!r}")


def _table(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ProfileError(f"{where}: expected a table")
    return cast(dict[str, object], value)


def _only_keys(table: dict[str, object], allowed: set[str], where: str) -> None:
    if unknown := sorted(set(table) - allowed):
        raise ProfileError(f"{where}: unknown key(s) {', '.join(unknown)}; allowed: {', '.join(sorted(allowed))}")


def _text(path: Path, root: Path) -> str | None:
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8").strip()
    return text.replace("{profile}", str(root)) if text else None


def _children(directory: Path, keep: Callable[[Path], bool]) -> tuple[Path, ...]:
    if not directory.is_dir():
        return ()
    return tuple(sorted(p for p in directory.iterdir() if not p.name.startswith(".") and keep(p)))


def _strings(value: object, where: str) -> tuple[str, ...]:
    items = cast(list[object], value) if isinstance(value, list) else None
    if items is None or not all(isinstance(item, str) and item for item in items):
        raise ProfileError(f"{where} must be a list of non-empty strings, got {value!r}")
    return tuple(cast(list[str], items))


def _outcomes(table: dict[str, object], where: str) -> Outcomes:
    _only_keys(table, {"accounts", "clones", "timezone"}, where)
    accounts = _strings(table.get("accounts"), f"{where}: accounts")
    if not accounts:
        raise ProfileError(f"{where}: accounts must list at least one GitHub login")
    if bad := next((a for a in accounts if not LOGIN.fullmatch(a)), None):
        raise ProfileError(f"{where}: accounts: {bad!r} is not a GitHub login")
    if len({a.lower() for a in accounts}) != len(accounts):
        raise ProfileError(f"{where}: accounts lists a login twice")
    name = table.get("timezone", "UTC")
    try:
        zone = ZoneInfo(name) if isinstance(name, str) else None
    except (ZoneInfoNotFoundError, ValueError, OSError):
        zone = None
    if zone is None:
        raise ProfileError(f"{where}: timezone must be an IANA name such as Europe/Paris, got {name!r}")
    return Outcomes(accounts=accounts, clones=_strings(table.get("clones", []), f"{where}: clones"), timezone=zone)
