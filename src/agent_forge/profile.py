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
import os
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeVar, cast, get_args
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

Harness = Literal["omp", "claude"]
Status = Literal["trial", "adopted", "retired"]
GuardMode = Literal["off", "observe", "enforce"]
HARNESSES: tuple[Harness, ...] = get_args(Harness)
STATUSES: tuple[Status, ...] = get_args(Status)
GUARD_MODES: tuple[GuardMode, ...] = get_args(GuardMode)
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


WEEKDAYS = (
    "mon",
    "tue",
    "wed",
    "thu",
    "fri",
    "sat",
    "sun",
)  # as `[learn] weekday` and `[schedule]` spell them; index = date.weekday()


@dataclass(frozen=True)
class Learn:
    """`[learn]`: what `forge learn` asks, replays and writes. Every number is the profile's decision: none has a default."""

    model: str  # omp --model of the calls that label a fix and draft a rule; the thinking level goes after a colon
    max_cost: float  # USD per run: model calls, replays and judges together
    overlap_days: int  # days before the bookmark that each window reaches back, so late attributions are seen
    min_occurrences: int  # fixes behind a candidate rule before it is proposed
    weekday: int  # the day of the week the report also carries the outcomes summary, 0 = Monday
    suite: str  # the bench suite (bench/<suite>.toml) whose model, spending cap, time limit and arms the replay uses
    arm: str  # the adopted review arm, replayed on each introducing PR
    cases: Path  # the cases file a new eval case is appended to
    render: str | None  # shell command run in the profile after the cases file changes: renders the suite files
    setup: str  # shell command that lays the change next to the checkout: {clone}, {sha} and {repo}
    judge: str  # shell command that grades the review of one case: {case}
    diff_chars: int | None  # characters of one diff sent to a model; None: learn.DIFF_CHARS


@dataclass(frozen=True)
class When:
    """A time of day, on one weekday or every day, on the wall clock of `[schedule] timezone`."""

    hour: int
    minute: int
    weekday: int | None  # 0 = Monday ... 6 = Sunday; None: every day


@dataclass(frozen=True)
class Schedule:
    """`[schedule]`: the launchd jobs `forge schedule` installs."""

    label: str  # launchd label prefix: the jobs are `<label>.learn` and `<label>.scout`
    timezone: ZoneInfo  # whose wall clock the times are; the Mac must be set to it (launchd runs on local time)
    learn: When | None
    scout: When | None


@dataclass(frozen=True)
class Scout:
    """`[scout]`: what `forge scout` runs, and what it may spend. Every value is the owner's; forge has no defaults."""

    role: str  # the omp model role whose model new models are compared with
    suite: str  # the tune suite (bench/<suite>.toml)
    arm: str  # the arm of that suite every model runs
    max_models: int  # candidates benched per run
    max_cost: float  # USD, all bench runs of one `forge scout` together
    report_command: tuple[str, ...]  # prints a markdown table of an arm's metrics; the results files are appended
    heldout_command: tuple[str, ...]  # run on approval; `{model}` is the candidate; its output becomes the report
    heldout_timeout: float  # seconds the held-out command may take


@dataclass(frozen=True)
class Guards:
    """`[guards]`: how forge's omp guard extensions behave. `observe` only logs; `enforce` also blocks."""

    verification: GuardMode = "off"  # a commit with no verification evidence in the session
    protected: GuardMode = "off"  # a write to a rule file, CI config or lint/test config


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
    learn: Learn | None = None
    schedule: Schedule | None = None
    scout: Scout | None = None
    guards: Guards = Guards()


def load(root: Path) -> Profile:
    root = root.expanduser().resolve()
    manifest = root / PROFILE_FILE
    if not manifest.is_file():
        raise ProfileError(f"{manifest} not found; run `forge init` to create a profile")
    try:
        data = _table(tomllib.loads(manifest.read_text(encoding="utf-8")), str(manifest))
    except tomllib.TOMLDecodeError as e:
        raise ProfileError(f"{manifest}: {e}") from e

    _only_keys(data, {"version", "plugin", "claude", "omp", "outcomes", "learn", "schedule", "scout", "guards"}, str(manifest))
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
    learn = _learn(_table(data["learn"], f"{manifest} [learn]"), f"{manifest} [learn]", root) if "learn" in data else None
    schedule = (
        _schedule(_table(data["schedule"], f"{manifest} [schedule]"), f"{manifest} [schedule]") if "schedule" in data else None
    )

    scout = _scout(_table(data["scout"], f"{manifest} [scout]"), f"{manifest} [scout]") if "scout" in data else None

    guards = _guards(_table(data.get("guards", {}), f"{manifest} [guards]"), f"{manifest} [guards]")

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
        learn=learn,
        schedule=schedule,
        scout=scout,
        guards=guards,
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


def _guards(table: dict[str, object], where: str) -> Guards:
    _only_keys(table, {"verification", "protected"}, where)
    return Guards(
        verification=_one_of(table.get("verification", "off"), GUARD_MODES, f"{where}: verification"),
        protected=_one_of(table.get("protected", "off"), GUARD_MODES, f"{where}: protected"),
    )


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
    zone = _zone(table.get("timezone", "UTC"), where)
    return Outcomes(accounts=accounts, clones=_strings(table.get("clones", []), f"{where}: clones"), timezone=zone)


def _zone(value: object, where: str) -> ZoneInfo:
    try:
        zone = ZoneInfo(value) if isinstance(value, str) else None
    except (ZoneInfoNotFoundError, ValueError, OSError):
        zone = None
    if zone is None:
        raise ProfileError(f"{where}: timezone must be an IANA name such as Europe/Paris, got {value!r}")
    return zone


def _command(table: dict[str, object], key: str, where: str, *placeholders: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ProfileError(f"{where}: {key} must be a shell command, got {value!r}")
    if missing := [p for p in placeholders if p not in value]:
        raise ProfileError(f"{where}: {key} must contain {', '.join(missing)}: {value!r}")
    return value


def _count(table: dict[str, object], key: str, least: int, where: str) -> int:
    value = table.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < least:
        raise ProfileError(f"{where}: {key} must be a whole number of at least {least}, got {value!r}")
    return value


def _word(table: dict[str, object], key: str, where: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.@:/-]+", value):
        raise ProfileError(f"{where}: {key} must be a name without spaces, got {value!r}")
    return value


def _learn(table: dict[str, object], where: str, root: Path) -> Learn:
    keys = {"model", "max_cost", "overlap_days", "min_occurrences", "weekday", "suite", "arm", "cases"}
    _only_keys(table, keys | {"render", "setup", "judge", "diff_chars"}, where)
    max_cost = table.get("max_cost")
    if isinstance(max_cost, bool) or not isinstance(max_cost, int | float) or max_cost <= 0:
        raise ProfileError(f"{where}: max_cost is required: the USD a run may spend, a positive number, got {max_cost!r}")
    weekday = table.get("weekday")
    if weekday not in WEEKDAYS:
        raise ProfileError(f"{where}: weekday must be one of {', '.join(WEEKDAYS)}, got {weekday!r}")
    cases = table.get("cases")
    if not isinstance(cases, str) or not cases:
        raise ProfileError(f"{where}: cases must be the path of the cases file, got {cases!r}")
    render = table.get("render")
    if render is not None and (not isinstance(render, str) or not render.strip()):
        raise ProfileError(f"{where}: render must be a shell command, got {render!r}")
    diff_chars = table.get("diff_chars")
    if diff_chars is not None and (isinstance(diff_chars, bool) or not isinstance(diff_chars, int) or diff_chars < 1000):
        raise ProfileError(f"{where}: diff_chars must be a whole number of at least 1000, got {diff_chars!r}")
    return Learn(
        model=_word(table, "model", where),
        max_cost=float(max_cost),
        overlap_days=_count(table, "overlap_days", 0, where),
        min_occurrences=_count(table, "min_occurrences", 1, where),
        weekday=WEEKDAYS.index(cast(str, weekday)),
        suite=_word(table, "suite", where),
        arm=_word(table, "arm", where),
        cases=(root / Path(cases).expanduser()).resolve(),
        render=render,
        setup=_command(table, "setup", where, "{clone}", "{sha}"),
        judge=_command(table, "judge", where, "{case}"),
        diff_chars=diff_chars,
    )


def _when(value: object, where: str) -> When | None:
    if value is None:
        return None
    found = (
        re.fullmatch(r"(?:(mon|tue|wed|thu|fri|sat|sun) )?([01]\d|2[0-3]):([0-5]\d)", value) if isinstance(value, str) else None
    )
    if found is None:
        raise ProfileError(f"{where} must look like '02:30' (every day) or 'mon 03:30' (weekly), got {value!r}")
    return When(int(found[2]), int(found[3]), None if found[1] is None else WEEKDAYS.index(found[1]))


def _schedule(table: dict[str, object], where: str) -> Schedule:
    _only_keys(table, {"label", "timezone", "learn", "scout"}, where)
    label = table.get("label")
    if not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", label):
        raise ProfileError(f"{where}: label must be a launchd label prefix such as 'com.example.forge', got {label!r}")
    learn, scout = _when(table.get("learn"), f"{where}: learn"), _when(table.get("scout"), f"{where}: scout")
    if learn is None and scout is None:
        raise ProfileError(f"{where}: set learn, scout or both: the jobs forge schedule installs")
    return Schedule(label=label, timezone=_zone(table.get("timezone"), where), learn=learn, scout=scout)


def _scout(table: dict[str, object], where: str) -> Scout:
    keys = {"role", "suite", "arm", "max_models", "max_cost", "report_command", "heldout_command", "heldout_timeout"}
    _only_keys(table, keys, where)
    if missing := sorted(keys - set(table)):
        raise ProfileError(f"{where}: {', '.join(missing)} required (forge has no default for what scout may spend or run)")
    names = {k: table[k] for k in ("role", "suite", "arm")}
    for key, value in names.items():
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
            raise ProfileError(f"{where}: {key} must be a name of letters, digits, '-' and '_', got {value!r}")
    models, cost, timeout = table["max_models"], table["max_cost"], table["heldout_timeout"]
    if isinstance(models, bool) or not isinstance(models, int) or models < 1:
        raise ProfileError(f"{where}: max_models must be a whole number of at least 1, got {models!r}")
    for key, value in (("max_cost", cost), ("heldout_timeout", timeout)):
        if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
            raise ProfileError(f"{where}: {key} must be a positive number, got {value!r}")
    report = tuple(os.path.expanduser(a) for a in _strings(table["report_command"], f"{where}: report_command"))
    heldout = tuple(os.path.expanduser(a) for a in _strings(table["heldout_command"], f"{where}: heldout_command"))
    if not report or not heldout:
        raise ProfileError(f"{where}: report_command and heldout_command need at least the program")
    if not any("{model}" in a for a in heldout):
        raise ProfileError(f"{where}: heldout_command must contain {{model}}, which is replaced by the candidate")
    return Scout(
        role=cast(str, names["role"]),
        suite=cast(str, names["suite"]),
        arm=cast(str, names["arm"]),
        max_models=models,
        max_cost=float(cast(float, cost)),
        report_command=report,
        heldout_command=heldout,
        heldout_timeout=float(cast(float, timeout)),
    )
