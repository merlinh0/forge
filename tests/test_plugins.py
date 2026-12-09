from __future__ import annotations

from pathlib import Path

from conftest import FakeHarnesses, write_profile

from agent_forge import plugins
from agent_forge.profile import load


def plugin_profile(tmp_path: Path, status: str, harnesses: str = '["omp", "claude"]') -> Path:
    toml = (
        "version = 1\n[[plugin]]\n"
        f'id = "ponytail@ponytail"\nmarketplace = "DietrichGebert/ponytail"\nstatus = "{status}"\nharnesses = {harnesses}\n'
    )
    return write_profile(tmp_path, {"forge.toml": toml})


def sync(tmp_path: Path, fake: FakeHarnesses, owned: set[str]) -> plugins.PluginPlan:
    result = plugins.plan(load(tmp_path), owned, fake.run, fake.has_cli)
    for step in result.steps:
        plugins.apply(step, fake.run)
    return result


def test_installs_adopted_plugin_adding_its_marketplace_once(tmp_path: Path, fake: FakeHarnesses) -> None:
    plugin_profile(tmp_path, "adopted")
    fake.marketplaces["claude"].add("ponytail")

    result = sync(tmp_path, fake, set())

    assert [s.key for s in result.steps] == ["omp:ponytail@ponytail", "claude:ponytail@ponytail"]
    assert fake.mutations() == [
        ["omp", "plugin", "marketplace", "add", "DietrichGebert/ponytail"],
        ["omp", "plugin", "install", "ponytail@ponytail"],
        ["claude", "plugin", "install", "ponytail@ponytail"],
    ]
    assert sync(tmp_path, fake, {s.key for s in result.steps}).steps == ()


def test_second_plugin_from_a_known_omp_marketplace_does_not_re_add_it(tmp_path: Path, fake: FakeHarnesses) -> None:
    # omp prints a table for `marketplace list` and refuses to add a marketplace twice.
    plugin_profile(tmp_path, "adopted", '["omp"]')
    fake.marketplaces["omp"].update({"ponytail", "claude-plugins-official"})

    sync(tmp_path, fake, set())

    assert fake.mutations() == [["omp", "plugin", "install", "ponytail@ponytail"]]


def test_project_scoped_install_does_not_count_as_installed(tmp_path: Path, fake: FakeHarnesses) -> None:
    plugin_profile(tmp_path, "adopted", '["claude"]')
    fake.marketplaces["claude"].add("ponytail")
    fake.project_installed["claude"].add("ponytail@ponytail")

    assert [s.action for s in sync(tmp_path, fake, set()).steps] == ["install"]


def test_trial_plugin_is_not_installed(tmp_path: Path, fake: FakeHarnesses) -> None:
    plugin_profile(tmp_path, "trial")

    assert sync(tmp_path, fake, set()).steps == ()


def test_retired_plugin_is_uninstalled_only_if_forge_installed_it(tmp_path: Path, fake: FakeHarnesses) -> None:
    plugin_profile(tmp_path, "retired", '["omp"]')
    fake.installed["omp"].add("ponytail@ponytail")

    assert sync(tmp_path, fake, set()).steps == ()
    assert fake.installed["omp"] == {"ponytail@ponytail"}

    sync(tmp_path, fake, {"omp:ponytail@ponytail"})
    assert fake.installed["omp"] == set()


def test_plugin_dropped_from_profile_is_uninstalled_when_owned(tmp_path: Path, fake: FakeHarnesses) -> None:
    write_profile(tmp_path, {})
    fake.installed["claude"].update({"ponytail@ponytail", "user-installed@x"})

    sync(tmp_path, fake, {"claude:ponytail@ponytail"})

    assert fake.installed["claude"] == {"user-installed@x"}


def test_missing_harness_cli_is_reported_not_silently_ignored(tmp_path: Path, fake: FakeHarnesses) -> None:
    plugin_profile(tmp_path, "adopted")
    fake.missing.add("claude")

    result = sync(tmp_path, fake, set())

    assert [s.harness for s in result.steps] == ["omp"]
    assert result.skipped == ("claude: `claude` is not on PATH",)


def test_ownership_is_forgotten_when_the_plugin_was_uninstalled_by_hand(tmp_path: Path, fake: FakeHarnesses) -> None:
    write_profile(tmp_path, {})
    first = plugins.plan(load(tmp_path), {"omp:ponytail@ponytail"}, fake.run, fake.has_cli)
    assert first.forget == ("omp:ponytail@ponytail",) and first.steps == ()

    fake.installed["omp"].add("ponytail@ponytail")  # later the user installs it themselves
    assert plugins.plan(load(tmp_path), set(), fake.run, fake.has_cli).steps == ()
