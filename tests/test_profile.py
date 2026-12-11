from __future__ import annotations

from pathlib import Path

import pytest
from conftest import write_profile

from agent_forge.profile import ProfileError, load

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
