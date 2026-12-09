from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import FakeHarnesses, write_profile

from agent_forge import omp_settings
from agent_forge.omp_settings import SettingsError, SettingsPlan, digest
from agent_forge.profile import load

SETTINGS = '"task.eager" = "preferred"\n"task.enableEffort" = true\n'
ROLES = 'modelRoles = { fast = "anthropic/claude-haiku-4-5" }\n'


def sync(tmp_path: Path, fake: FakeHarnesses, owned: dict[str, str], settings: str, force: bool = False) -> SettingsPlan:
    profile = load(write_profile(tmp_path / "profile", {"forge.toml": "version = 1\n[omp.settings]\n" + settings}))
    result = omp_settings.plan(profile, owned, fake.run, fake.has_cli)
    omp_settings.apply(result, owned, fake.run, force, tmp_path / "backup.json")
    return result


def test_sets_whole_keys_then_is_idempotent(tmp_path: Path, fake: FakeHarnesses) -> None:
    owned: dict[str, str] = {}

    sync(tmp_path, fake, owned, SETTINGS)

    assert fake.omp_config == {"task.eager": "preferred", "task.enableEffort": True}
    assert fake.mutations() == [
        ["omp", "config", "set", "task.eager", "preferred"],
        ["omp", "config", "set", "task.enableEffort", "true"],
    ]
    assert owned == {"omp:task.eager": digest("preferred"), "omp:task.enableEffort": digest(True)}
    again = sync(tmp_path, fake, owned, SETTINGS)
    assert again.steps == () and again.conflicts == ()


def test_record_entries_merge_into_the_users_record_as_it_is_at_write_time(tmp_path: Path, fake: FakeHarnesses) -> None:
    fake.omp_config["modelRoles"] = {"default": "mine"}
    profile = load(write_profile(tmp_path / "profile", {"forge.toml": "version = 1\n[omp.settings]\n" + ROLES}))
    owned: dict[str, str] = {}
    result = omp_settings.plan(profile, owned, fake.run, fake.has_cli)
    fake.omp_config["modelRoles"] = {"default": "mine", "slow": "added meanwhile"}

    omp_settings.apply(result, owned, fake.run, False, tmp_path / "backup.json")

    assert fake.omp_config["modelRoles"] == {"default": "mine", "slow": "added meanwhile", "fast": "anthropic/claude-haiku-4-5"}
    assert list(owned) == ["omp:modelRoles#fast"]

    sync(tmp_path, fake, owned, "")  # dropped from the profile: only forge's entry leaves
    assert fake.omp_config["modelRoles"] == {"default": "mine", "slow": "added meanwhile"}
    assert owned == {}


def test_a_record_forge_empties_is_reset(tmp_path: Path, fake: FakeHarnesses) -> None:
    owned: dict[str, str] = {}
    sync(tmp_path, fake, owned, ROLES)

    sync(tmp_path, fake, owned, "")

    assert "modelRoles" not in fake.omp_config
    assert fake.mutations()[-1] == ["omp", "config", "reset", "modelRoles"]


def test_hand_changed_value_is_a_conflict_until_forced(tmp_path: Path, fake: FakeHarnesses) -> None:
    owned: dict[str, str] = {}
    sync(tmp_path, fake, owned, SETTINGS)
    fake.omp_config["task.eager"] = "never"
    fake.omp_config["modelRoles"] = {"fast": "theirs", "default": "mine"}

    result = sync(tmp_path, fake, owned, SETTINGS + ROLES)

    assert [(c.step.address, c.reason) for c in result.conflicts] == [
        ("omp:modelRoles#fast", "already set, not by forge"),
        ("omp:task.eager", "changed since forge wrote it"),
    ]
    assert fake.omp_config["task.eager"] == "never" and fake.omp_config["modelRoles"] == {"fast": "theirs", "default": "mine"}

    sync(tmp_path, fake, owned, SETTINGS + ROLES, force=True)

    assert fake.omp_config["task.eager"] == "preferred"
    assert fake.omp_config["modelRoles"] == {"fast": "anthropic/claude-haiku-4-5", "default": "mine"}
    assert json.loads((tmp_path / "backup.json").read_text()) == {
        "modelRoles": {"fast": "theirs", "default": "mine"},
        "task.eager": "never",
    }
    assert sync(tmp_path, fake, owned, SETTINGS + ROLES).conflicts == ()


def test_removal_resets_only_values_unchanged_since_forge_wrote_them(tmp_path: Path, fake: FakeHarnesses) -> None:
    owned: dict[str, str] = {}
    sync(tmp_path, fake, owned, SETTINGS)
    fake.omp_config["task.enableEffort"] = False

    result = sync(tmp_path, fake, owned, "")

    assert [(s.action, s.address) for s in result.steps] == [("reset", "omp:task.eager"), ("forget", "omp:task.enableEffort")]
    assert fake.omp_config == {"task.enableEffort": False}
    assert owned == {}


def test_equal_value_is_claimed_without_writing(tmp_path: Path, fake: FakeHarnesses) -> None:
    fake.omp_config["task.eager"] = "preferred"
    owned: dict[str, str] = {}

    result = sync(tmp_path, fake, owned, '"task.eager" = "preferred"\n')

    assert result.pending == () and [s.action for s in result.steps] == ["record"]
    assert owned == {"omp:task.eager": digest("preferred")}
    assert fake.mutations() == []


def test_missing_omp_is_skipped_and_ownership_kept(tmp_path: Path, fake: FakeHarnesses) -> None:
    fake.missing.add("omp")
    owned = {"omp:task.eager": digest("preferred")}

    result = sync(tmp_path, fake, owned, SETTINGS)

    assert result.skipped == "`omp` is not on PATH" and result.steps == ()
    assert owned == {"omp:task.eager": digest("preferred")}
    assert fake.calls == []


def test_unquoted_dotted_key_is_refused_before_anything_is_written(tmp_path: Path, fake: FakeHarnesses) -> None:
    # TOML reads `task.eager = ...` as a table `task` holding `eager`.
    with pytest.raises(SettingsError, match=r'Unknown setting: task; a dotted setting key needs quotes in TOML: "task\.eager"'):
        sync(tmp_path, fake, {}, 'task.eager = "preferred"\n')
    assert fake.mutations() == []
