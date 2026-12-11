"""`forge schedule` against a fake launchd and a temporary ~/Library: the real ones are never touched."""

from __future__ import annotations

import plistlib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

import pytest
from conftest import FORGE, FakeHarnesses, write_profile

from agent_forge import outcomes, schedule
from agent_forge.cli import Context, main

UID = 501
TOML = 'version = 1\n[schedule]\nlabel = "com.example.forge"\ntimezone = "Europe/Paris"\nlearn = "02:30"\nscout = "mon 03:30"\n'


class FakeLaunchd:
    """launchctl as macOS answers it, for the three verbs forge uses: a service is loaded or it is not."""

    def __init__(self) -> None:
        self.loaded: dict[str, str] = {}  # label -> the text `launchctl print` gives
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str], env: Mapping[str, str], timeout: float) -> outcomes.Done:
        assert argv[0] == "launchctl", argv
        self.calls.append(list(argv))
        verb, *rest = argv[1:]
        if verb == "print":
            label = rest[0].split("/", 2)[2]
            return (
                outcomes.Done(0, self.loaded[label], "")
                if label in self.loaded
                else outcomes.Done(113, "", "Could not find service")
            )
        if verb == "bootstrap":
            assert rest[0] == f"gui/{UID}"
            label = Path(rest[1]).name.removesuffix(".plist")
            if label in self.loaded:
                return outcomes.Done(5, "", "Bootstrap failed: 5: Input/output error")
            self.loaded[label] = "\truns = 0\n\tlast exit code = (never exited)\n"
            return outcomes.Done(0, "", "")
        assert verb == "bootout" and rest[0].startswith(f"gui/{UID}/"), argv
        label = rest[0].split("/", 2)[2]
        return outcomes.Done(0, "", "") if self.loaded.pop(label, None) is not None else outcomes.Done(3, "", "No such process")

    def verbs(self) -> list[str]:
        return [f"{c[1]} {c[-1].rsplit('/', 1)[-1]}" for c in self.calls if c[1] != "print"]


@pytest.fixture
def launchd() -> FakeLaunchd:
    return FakeLaunchd()


class Mac:
    """The machine's facts, and the context that carries them."""

    def __init__(self, home: Path, launchd: FakeLaunchd, zone: str | None = "Europe/Paris", platform: str = "darwin") -> None:
        self.home, self.launchd, self.lines = home, launchd, list[str]()
        self.machine = schedule.Machine(platform, UID, lambda: zone)
        self.agents = home / "Library/LaunchAgents"
        self.state = home / ".local/state/forge"
        write_profile(home / ".config/forge/profile", {"forge.toml": TOML})

    def forge(self, *args: str, env: Mapping[str, str] | None = None) -> int:
        """Run `forge schedule ...` from a shell whose environment is PATH and `env`."""
        env = {"PATH": "/opt/homebrew/bin:/usr/bin:/bin", **(env or {})}
        ctx = Context(
            env, self.home, FakeHarnesses().run, FakeHarnesses().has_cli, self.lines.append, FORGE,
            spawn=self.launchd, machine=self.machine,
        )  # fmt: skip
        return main(["schedule", *args], ctx)

    def plist(self, job: str) -> dict[str, object]:
        return plistlib.loads((self.agents / f"com.example.forge.{job}.plist").read_bytes())  # type: ignore[no-any-return]

    def toml(self, text: str) -> None:
        (self.home / ".config/forge/profile/forge.toml").write_text(text, encoding="utf-8")


@pytest.fixture
def mac(home: Path, launchd: FakeLaunchd) -> Mac:
    return Mac(home, launchd)


def test_install_writes_one_plist_per_job_and_loads_it(mac: Mac, home: Path) -> None:
    assert mac.forge("install") == 0

    learn, scout = mac.plist("learn"), mac.plist("scout")
    profile_dir = str((home / ".config/forge/profile").resolve())
    assert learn["Label"] == "com.example.forge.learn"
    assert learn["ProgramArguments"] == [FORGE, "--profile", profile_dir, "learn"]
    assert scout["ProgramArguments"] == [FORGE, "--profile", profile_dir, "scout"]
    assert learn["StartCalendarInterval"] == {"Hour": 2, "Minute": 30}  # every day
    assert scout["StartCalendarInterval"] == {"Hour": 3, "Minute": 30, "Weekday": 1}  # Monday: launchd counts Sunday as 0
    log = home / ".local/state/forge/schedule/learn.log"
    assert (learn["StandardOutPath"], learn["StandardErrorPath"]) == (str(log), str(log)) and log.parent.is_dir()
    assert learn["EnvironmentVariables"] == {
        "PATH": "/opt/homebrew/bin:/usr/bin:/bin",
        "HOME": str(home),
    }  # gh, git, omp must be found
    assert learn["RunAtLoad"] is False and learn["WorkingDirectory"] == str(home)
    assert mac.launchd.verbs() == ["bootstrap com.example.forge.learn.plist", "bootstrap com.example.forge.scout.plist"]
    assert "  loaded   com.example.forge.learn: every day at 02:30 Europe/Paris" in mac.lines
    assert "  loaded   com.example.forge.scout: every mon at 03:30 Europe/Paris" in mac.lines


def test_the_plist_carries_the_variables_that_move_forges_files_and_never_a_secret(mac: Mac, home: Path) -> None:
    state = home / "xdg-state"
    where = {
        "XDG_STATE_HOME": str(state),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "FORGE_PROFILE": str(home / ".config/forge/profile"),
        "PI_CODING_AGENT_DIR": str(home / "omp-agent"),
        "CLAUDE_CONFIG_DIR": str(home / "claude"),
    }
    secrets = {
        "GH_TOKEN": "ghp_secret",
        "ANTHROPIC_API_KEY": "sk-secret",
        "OPENAI_API_KEY": "sk-other",
        "AWS_SECRET_ACCESS_KEY": "aws",
    }
    shell = {**where, **secrets, "EDITOR": "vim"}

    assert mac.forge("install", env=shell) == 0

    learn = mac.plist("learn")
    environment = cast(dict[str, str], learn["EnvironmentVariables"])
    assert environment == {"PATH": "/opt/homebrew/bin:/usr/bin:/bin", "HOME": str(home), **where}
    text = (mac.agents / "com.example.forge.learn.plist").read_text(encoding="utf-8")
    assert not any(value in text for value in secrets.values()) and "EDITOR" not in text  # a plist is world-readable
    # The job keeps its state where the log is: the variable it will start with and the log's directory are the same place.
    assert Path(environment["XDG_STATE_HOME"]) / "forge/schedule/learn.log" == Path(str(learn["StandardOutPath"]))
    assert (state / "forge/schedule/manifest.json").is_file()
    assert (
        mac.forge("status", env=shell) == 0
        and "  plist    " + str(mac.agents / "com.example.forge.learn.plist") + ": up to date" in mac.lines
    )


def test_a_location_variable_that_is_empty_is_not_carried(mac: Mac, home: Path) -> None:
    assert mac.forge("install", env={"XDG_STATE_HOME": "", "XDG_CONFIG_HOME": "", "FORGE_PROFILE": ""}) == 0

    assert mac.plist("learn")["EnvironmentVariables"] == {"PATH": "/opt/homebrew/bin:/usr/bin:/bin", "HOME": str(home)}
    assert (home / ".local/state/forge/schedule/learn.log").parent.is_dir()  # forge reads an empty variable as unset too


def test_installing_again_changes_nothing(mac: Mac) -> None:
    mac.forge("install")
    before = (mac.agents / "com.example.forge.learn.plist").read_bytes()
    mac.lines.clear()
    mac.launchd.calls.clear()

    assert mac.forge("install") == 0

    assert mac.lines == ["Nothing to change."] and mac.launchd.verbs() == []
    assert (mac.agents / "com.example.forge.learn.plist").read_bytes() == before


def test_a_job_that_launchd_lost_is_loaded_again_without_rewriting_its_plist(mac: Mac) -> None:
    mac.forge("install")
    del mac.launchd.loaded["com.example.forge.learn"]  # a reboot, a `launchctl bootout` by hand
    mac.launchd.calls.clear()

    assert mac.forge("install") == 0

    assert mac.launchd.verbs() == ["bootstrap com.example.forge.learn.plist"]


def test_a_new_time_replaces_the_plist_and_reloads_the_job(mac: Mac) -> None:
    mac.forge("install")
    mac.toml(TOML.replace('learn = "02:30"', 'learn = "04:15"'))
    mac.launchd.calls.clear()

    assert mac.forge("install") == 0

    assert mac.plist("learn")["StartCalendarInterval"] == {"Hour": 4, "Minute": 15}
    assert mac.launchd.verbs() == [
        "bootout com.example.forge.learn",
        "bootstrap com.example.forge.learn.plist",
    ]  # scout untouched


def test_a_job_dropped_from_the_profile_is_unloaded_and_its_plist_deleted(mac: Mac) -> None:
    mac.forge("install")
    mac.toml(TOML.replace('scout = "mon 03:30"\n', ""))
    mac.launchd.calls.clear()

    assert mac.forge("install") == 0

    assert not (mac.agents / "com.example.forge.scout.plist").exists() and (mac.agents / "com.example.forge.learn.plist").exists()
    assert mac.launchd.verbs() == ["bootout com.example.forge.scout"] and "com.example.forge.scout" not in mac.launchd.loaded


def test_a_plist_forge_did_not_write_is_left_alone_until_forced_and_then_backed_up(mac: Mac) -> None:
    mac.agents.mkdir(parents=True)
    foreign = mac.agents / "com.example.forge.learn.plist"
    foreign.write_bytes(plistlib.dumps({"Label": "com.example.forge.learn", "Program": "/usr/bin/true"}))

    assert mac.forge("install") == 1

    assert plistlib.loads(foreign.read_bytes())["Program"] == "/usr/bin/true"  # untouched
    assert any("conflict" in line and "exists and was not written by forge" in line for line in mac.lines)
    assert (
        "com.example.forge.learn" not in mac.launchd.loaded and "com.example.forge.scout" in mac.launchd.loaded
    )  # the other job went in
    assert mac.lines[-1].startswith("1 plist(s) left untouched; review them, then run `forge schedule install --force`")

    assert mac.forge("install", "--force") == 0

    assert mac.plist("learn")["Label"] == "com.example.forge.learn" and "Program" not in mac.plist("learn")
    saved = list((mac.state / "schedule/backups").rglob("com.example.forge.learn.plist"))
    assert [plistlib.loads(p.read_bytes())["Program"] for p in saved] == ["/usr/bin/true"]


def test_a_plist_edited_since_forge_wrote_it_is_a_conflict(mac: Mac) -> None:
    mac.forge("install")
    path = mac.agents / "com.example.forge.learn.plist"
    edited = plistlib.loads(path.read_bytes()) | {"StartInterval": 60}
    path.write_bytes(plistlib.dumps(edited))
    mac.lines.clear()

    assert mac.forge("install") == 1

    assert any("changed since forge wrote it" in line for line in mac.lines)
    assert plistlib.loads(path.read_bytes())["StartInterval"] == 60


def test_remove_unloads_and_deletes_only_what_forge_wrote(mac: Mac) -> None:
    other = mac.agents / "com.example.other.plist"
    mac.agents.mkdir(parents=True)
    other.write_bytes(plistlib.dumps({"Label": "com.example.other"}))
    mac.forge("install")
    mac.launchd.calls.clear()

    assert mac.forge("remove") == 0

    assert sorted(p.name for p in mac.agents.iterdir()) == ["com.example.other.plist"]
    assert sorted(mac.launchd.verbs()) == ["bootout com.example.forge.learn", "bootout com.example.forge.scout"]
    assert mac.launchd.loaded == {}
    mac.lines.clear()
    assert mac.forge("remove") == 0 and mac.lines == ["No scheduled job to remove."]


def test_remove_leaves_an_edited_plist_alone_unless_forced(mac: Mac) -> None:
    mac.forge("install")
    path = mac.agents / "com.example.forge.scout.plist"
    path.write_bytes(path.read_bytes() + b"<!-- mine -->")

    assert mac.forge("remove") == 1

    assert path.exists() and not (mac.agents / "com.example.forge.learn.plist").exists()
    assert mac.forge("remove", "--force") == 0 and not path.exists()


def test_status_shows_each_jobs_plist_launchd_state_last_exit_and_log(mac: Mac) -> None:
    mac.forge("install")
    mac.launchd.loaded["com.example.forge.learn"] = "\truns = 12\n\tlast exit code = 0\n"
    mac.launchd.loaded["com.example.forge.scout"] = "\truns = 1\n\tlast exit code = (never exited)\n"
    log = mac.state / "schedule/learn.log"
    log.write_text("forge learn ...\n", encoding="utf-8")
    mac.lines.clear()

    assert mac.forge("status") == 0

    assert mac.lines[0] == "learn  com.example.forge.learn: every day at 02:30 Europe/Paris"
    assert f"  plist    {mac.agents / 'com.example.forge.learn.plist'}: up to date" in mac.lines
    assert "  launchd  loaded; runs 12; last exit code 0" in mac.lines
    assert any(line.startswith(f"  log      {log} (20") for line in mac.lines)
    assert "  launchd  loaded; runs 1; last exit code (never exited)" in mac.lines
    assert any(line.endswith("scout.log (never written)") for line in mac.lines)


def test_status_exits_1_for_a_failed_last_run_an_unloaded_job_or_a_plist_that_drifted(mac: Mac) -> None:
    mac.forge("install")
    mac.launchd.loaded["com.example.forge.learn"] = "\truns = 3\n\tlast exit code = 1\n"
    assert mac.forge("status") == 1 and "  launchd  loaded; runs 3; last exit code 1" in mac.lines
    mac.launchd.loaded["com.example.forge.learn"] = "\truns = 3\n\tlast exit code = 0\n"
    assert mac.forge("status") == 0

    del mac.launchd.loaded["com.example.forge.scout"]
    mac.lines.clear()
    assert mac.forge("status") == 1 and "  launchd  not loaded" in mac.lines

    (mac.agents / "com.example.forge.learn.plist").unlink()
    mac.lines.clear()
    assert mac.forge("status") == 1 and any(line.endswith(": missing") for line in mac.lines)


def test_status_names_a_job_forge_owns_that_the_profile_no_longer_lists(mac: Mac) -> None:
    mac.forge("install")
    for label in mac.launchd.loaded:
        mac.launchd.loaded[label] = "\truns = 1\n\tlast exit code = 0\n"
    mac.toml(TOML.replace('scout = "mon 03:30"\n', ""))
    mac.lines.clear()

    assert mac.forge("status") == 1

    assert any("com.example.forge.scout.plist is forge's but [schedule] no longer lists it" in line for line in mac.lines)


def test_the_jobs_run_on_the_macs_clock_so_a_mac_in_another_zone_is_refused(home: Path, launchd: FakeLaunchd) -> None:
    abroad = Mac(home, launchd, zone="America/New_York")

    assert abroad.forge("install") == 2

    assert not abroad.agents.exists() and launchd.calls == []  # nothing was written, nothing loaded
    unknown = Mac(home, launchd, zone=None)
    assert unknown.forge("install") == 0
    assert any("cannot tell which time zone this Mac is set to" in line for line in unknown.lines)


def test_only_macos_has_launchd(home: Path, launchd: FakeLaunchd, capsys: pytest.CaptureFixture[str]) -> None:
    linux = Mac(home, launchd, platform="linux")

    assert linux.forge("install") == 2

    assert "only macOS has launchd" in capsys.readouterr().err and not linux.agents.exists()


def test_a_profile_without_a_schedule_table_says_what_to_add(
    home: Path, launchd: FakeLaunchd, capsys: pytest.CaptureFixture[str]
) -> None:
    quiet = Mac(home, launchd)
    quiet.toml("version = 1\n")

    assert quiet.forge("install") == 2 and "has no [schedule] table" in capsys.readouterr().err
    assert quiet.forge("remove") == 0  # taking the jobs away needs no config


def test_forge_sync_never_takes_a_schedule_plist_for_a_file_to_delete(mac: Mac, home: Path, fake: FakeHarnesses) -> None:
    mac.forge("install")
    ctx = Context({}, home, fake.run, fake.has_cli, lambda _: None, FORGE)

    assert main(["sync"], ctx) == 0

    assert (mac.agents / "com.example.forge.learn.plist").exists() and (mac.agents / "com.example.forge.scout.plist").exists()
