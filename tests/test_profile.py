from __future__ import annotations

from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from conftest import write_profile

from agent_forge.profile import ProfileError, Schedule, When, load

PONYTAIL = '[[plugin]]\nid = "ponytail@ponytail"\nmarketplace = "DietrichGebert/ponytail"\n'


def test_loads_every_part_and_expands_profile_placeholder(tmp_path: Path) -> None:
    root = write_profile(
        tmp_path,
        {
            "forge.toml": 'version = 1\n[claude.settings]\nmodel = "opus"\n'
            + '[omp.settings]\n"task.eager" = "preferred"\nmodelRoles = { fast = "haiku" }\n'
            + PONYTAIL,
            "context.md": "See {profile}/knowledge/stacks.md\n",
            "rules.md": "- rule\n",
            "skills/ship/SKILL.md": "---\nname: ship\n---\n",
            "skills/notes.txt": "not a skill",
            "skills/empty/README.md": "no SKILL.md, not a skill",
            "rules/no-silent-catch.md": "---\ncondition: x\n---\nbody",
        },
    )

    profile = load(root)

    assert profile.context == f"See {root.resolve()}/knowledge/stacks.md"
    assert profile.rules == "- rule"
    assert [s.name for s in profile.skills] == ["ship"]
    assert [r.name for r in profile.omp_rules] == ["no-silent-catch.md"]
    assert profile.claude_settings == {"model": "opus"}
    assert profile.omp_settings == {"task.eager": "preferred", "modelRoles": {"fast": "haiku"}}
    (plugin,) = profile.plugins
    assert (plugin.id, plugin.marketplace_name, plugin.harnesses, plugin.status) == (
        "ponytail@ponytail",
        "ponytail",
        ("omp", "claude"),
        "adopted",
    )


def test_blank_context_counts_as_absent(tmp_path: Path) -> None:
    assert load(write_profile(tmp_path, {"context.md": "\n  \n"})).context is None


@pytest.mark.parametrize(
    ("toml", "message"),
    [
        ("version = 2\n", "version must be 1"),
        ("version = 1\nplugins = []\n", "unknown key(s) plugins"),
        ('version = 1\n[[plugin]]\nid = "ponytail"\nmarketplace = "x/y"\n', "plugin@marketplace"),
        ('version = 1\n[[plugin]]\nid = "a@b"\n', "marketplace is required"),
        ('version = 1\n[[plugin]]\nid = "a@b"\nmarketplace = "x/b"\nstatus = "maybe"\n', "status must be one of"),
        ('version = 1\n[[plugin]]\nid = "a@b"\nmarketplace = "x/b"\nharnesses = ["cursor"]\n', "each harness must be one of"),
        ("version = 1\n" + PONYTAIL + PONYTAIL, "listed twice"),
        ('version = 1\n[claude]\nsettings = "x"\n', "expected a table"),
        ("version = 1\n[omp.settings]\nsince = 2026-01-01\n", "since must be a string, number, boolean, array or table"),
        ('version = 1\n[omp.settings]\n"a#b" = 1\n', "'a#b' is not an omp setting key"),
        ("version = 1\n[outcomes]\n", "accounts must be a list of non-empty strings"),
        ("version = 1\n[outcomes]\naccounts = []\n", "accounts must list at least one GitHub login"),
        ('version = 1\n[outcomes]\naccounts = ["me", "ME"]\n', "accounts lists a login twice"),
        ('version = 1\n[outcomes]\naccounts = ["me merged:2020"]\n', "is not a GitHub login"),
        ('version = 1\n[outcomes]\naccounts = ["me"]\ntimezone = "Mars/Olympus"\n', "timezone must be an IANA name"),
        ('version = 1\n[outcomes]\naccounts = ["me"]\ntimezone = 1\n', "timezone must be an IANA name"),
        ('version = 1\n[outcomes]\naccounts = ["me"]\nclones = "~/x"\n', "clones must be a list of non-empty strings"),
        ('version = 1\n[outcomes]\naccounts = ["me"]\nretries = 3\n', "unknown key.s. retries"),
        ("version = 1\noutcomes = 3\n", "expected a table"),
        ('version = 1\n[guards]\nverification = "strict"\n', "verification must be one of off, observe, enforce, got 'strict'"),
        ("version = 1\n[guards]\nprotected = true\n", "protected must be one of off, observe, enforce, got True"),
        ('version = 1\n[guards]\nmode = "observe"\n', "unknown key.s. mode"),
        ("version = 1\nguards = 3\n", "expected a table"),
        ("version = \n", "forge.toml"),
    ],
)
def test_rejects_invalid_profiles(tmp_path: Path, toml: str, message: str) -> None:
    with pytest.raises(ProfileError, match=message.replace("(", r"\(").replace(")", r"\)")):
        load(write_profile(tmp_path, {"forge.toml": toml}))


def test_missing_profile_points_to_init(tmp_path: Path) -> None:
    with pytest.raises(ProfileError, match="forge init"):
        load(tmp_path)


def test_hooks_cannot_be_owned_through_claude_settings(tmp_path: Path) -> None:
    with pytest.raises(ProfileError, match="`hooks` cannot be set here"):
        load(write_profile(tmp_path, {"forge.toml": "version = 1\n[claude.settings]\nhooks = { Stop = [] }\n"}))


def test_loads_the_outcomes_table(tmp_path: Path) -> None:
    toml = 'version = 1\n[outcomes]\naccounts = ["me", "sasha"]\nclones = ["~/code/*"]\ntimezone = "Europe/Paris"\n'
    outcomes = load(write_profile(tmp_path, {"forge.toml": toml})).outcomes
    assert outcomes is not None
    assert (outcomes.accounts, outcomes.clones, outcomes.timezone.key) == (("me", "sasha"), ("~/code/*",), "Europe/Paris")


def test_outcomes_default_to_utc_and_are_absent_without_their_table(tmp_path: Path) -> None:
    assert load(write_profile(tmp_path / "bare", {})).outcomes is None
    outcomes = load(write_profile(tmp_path / "accounts", {"forge.toml": 'version = 1\n[outcomes]\naccounts = ["me"]\n'})).outcomes
    assert outcomes is not None and (outcomes.clones, outcomes.timezone.key) == ((), "UTC")


LEARN = (
    'model = "anthropic/claude-opus-5-5:low"\nmax_cost = 3\noverlap_days = 3\nmin_occurrences = 2\nweekday = "mon"\n'
    'suite = "review"\narm = "triggered-v2"\ncases = "bench/review/cases.json"\n'
    'setup = "git -C {clone} diff {sha}^1 {sha} > ../change.diff"\njudge = "python3 judge.py {case}"\n'
)


def test_loads_the_learn_table_with_its_paths_resolved_against_the_profile(tmp_path: Path) -> None:
    toml = f'version = 1\n[learn]\n{LEARN}render = "make suites"\ndiff_chars = 5000\n'
    learn = load(write_profile(tmp_path, {"forge.toml": toml})).learn

    assert learn is not None
    assert (learn.model, learn.max_cost, learn.overlap_days, learn.min_occurrences) == (
        "anthropic/claude-opus-5-5:low",
        3.0,
        3,
        2,
    )
    assert (learn.weekday, learn.suite, learn.arm, learn.render, learn.diff_chars) == (
        0,
        "review",
        "triggered-v2",
        "make suites",
        5000,
    )
    assert learn.cases == (tmp_path / "bench/review/cases.json").resolve()
    assert load(write_profile(tmp_path / "bare", {})).learn is None


def test_a_learn_table_without_render_or_diff_chars_leaves_them_unset(tmp_path: Path) -> None:
    learn = load(write_profile(tmp_path, {"forge.toml": f"version = 1\n[learn]\n{LEARN}"})).learn
    assert learn is not None and (learn.render, learn.diff_chars) == (None, None)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("max_cost = 3\n", "max_cost is required"),  # replaced below: a table without it
        ("overlap_days = 3\n", "overlap_days must be a whole number of at least 0"),
        ("min_occurrences = 2\n", "min_occurrences must be a whole number of at least 1"),
        ('weekday = "mon"\n', "weekday must be one of mon, tue"),
        ('model = "anthropic/claude-opus-5-5:low"\n', "model must be a name without spaces"),
        ('suite = "review"\n', "suite must be a name without spaces"),
        ('arm = "triggered-v2"\n', "arm must be a name without spaces"),
        ('cases = "bench/review/cases.json"\n', "cases must be the path of the cases file"),
        ('setup = "git -C {clone} diff {sha}^1 {sha} > ../change.diff"\n', "setup must be a shell command"),
        ('judge = "python3 judge.py {case}"\n', "judge must be a shell command"),
    ],
)
def test_every_number_and_name_of_the_learn_table_is_required(tmp_path: Path, change: str, message: str) -> None:
    assert change in LEARN
    toml = "version = 1\n[learn]\n" + LEARN.replace(change, "")

    with pytest.raises(ProfileError, match=message):
        load(write_profile(tmp_path, {"forge.toml": toml}))


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("max_cost = 3", "max_cost = 0", "max_cost is required"),
        ("max_cost = 3", 'max_cost = "3"', "max_cost is required"),
        ("overlap_days = 3", "overlap_days = -1", "overlap_days must be a whole number of at least 0"),
        ("overlap_days = 3", "overlap_days = 1.5", "overlap_days must be a whole number"),
        ("min_occurrences = 2", "min_occurrences = 0", "min_occurrences must be a whole number of at least 1"),
        ('weekday = "mon"', 'weekday = "monday"', "weekday must be one of"),
        ('model = "anthropic/claude-opus-5-5:low"', 'model = "opus please"', "model must be a name without spaces"),
        ("{case}", "case", "judge must contain {case}"),
        ("{sha}^1 {sha}", "x", "setup must contain {sha}"),
        ('arm = "triggered-v2"', 'arm = "triggered-v2"\ncolour = "red"', "unknown key.s. colour"),
    ],
)
def test_a_learn_table_with_a_wrong_value_names_the_key(tmp_path: Path, old: str, new: str, message: str) -> None:
    assert old in LEARN
    toml = "version = 1\n[learn]\n" + LEARN.replace(old, new)

    with pytest.raises(ProfileError, match=message.replace("{", r"\{").replace("}", r"\}")):
        load(write_profile(tmp_path, {"forge.toml": toml}))


def test_loads_the_schedule_table(tmp_path: Path) -> None:
    toml = (
        'version = 1\n[schedule]\nlabel = "com.example.forge"\ntimezone = "Europe/Paris"\nlearn = "02:30"\nscout = "sun 23:05"\n'
    )
    schedule = load(write_profile(tmp_path, {"forge.toml": toml})).schedule

    assert schedule is not None and (schedule.label, schedule.timezone.key) == ("com.example.forge", "Europe/Paris")
    assert (schedule.learn, schedule.scout) == (When(2, 30, None), When(23, 5, 6))
    only_learn = 'version = 1\n[schedule]\nlabel = "x"\ntimezone = "UTC"\nlearn = "00:00"\n'
    assert load(write_profile(tmp_path / "one", {"forge.toml": only_learn})).schedule == Schedule(
        "x", ZoneInfo("UTC"), When(0, 0, None), None
    )


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ('timezone = "UTC"\nlearn = "02:30"\n', "label must be a launchd label prefix"),
        ('label = "com example"\ntimezone = "UTC"\nlearn = "02:30"\n', "label must be a launchd label prefix"),
        ('label = "x"\nlearn = "02:30"\n', "timezone must be an IANA name"),
        ('label = "x"\ntimezone = "Mars/Olympus"\nlearn = "02:30"\n', "timezone must be an IANA name"),
        ('label = "x"\ntimezone = "UTC"\n', "set learn, scout or both"),
        ('label = "x"\ntimezone = "UTC"\nlearn = "2:30"\n', "learn must look like '02:30'"),
        ('label = "x"\ntimezone = "UTC"\nlearn = "24:00"\n', "learn must look like '02:30'"),
        ('label = "x"\ntimezone = "UTC"\nlearn = "02:60"\n', "learn must look like '02:30'"),
        ('label = "x"\ntimezone = "UTC"\nscout = "monday 03:00"\n', "scout must look like '02:30'"),
        ('label = "x"\ntimezone = "UTC"\nlearn = 230\n', "learn must look like '02:30'"),
        ('label = "x"\ntimezone = "UTC"\nlearn = "02:30"\nnightly = true\n', "unknown key.s. nightly"),
    ],
)
def test_a_schedule_table_with_a_wrong_value_names_the_key(tmp_path: Path, body: str, message: str) -> None:
    with pytest.raises(ProfileError, match=message):
        load(write_profile(tmp_path, {"forge.toml": f"version = 1\n[schedule]\n{body}"}))


def test_loads_the_guards_table(tmp_path: Path) -> None:
    toml = 'version = 1\n[guards]\nverification = "observe"\nprotected = "enforce"\n'
    guards = load(write_profile(tmp_path, {"forge.toml": toml})).guards
    assert (guards.verification, guards.protected) == ("observe", "enforce")


def test_guards_are_off_unless_the_profile_turns_them_on(tmp_path: Path) -> None:
    bare = load(write_profile(tmp_path / "bare", {})).guards
    half = load(write_profile(tmp_path / "half", {"forge.toml": 'version = 1\n[guards]\nprotected = "observe"\n'})).guards
    assert (bare.verification, bare.protected) == ("off", "off")
    assert (half.verification, half.protected) == ("off", "observe")
