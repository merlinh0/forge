"""`forge schedule`: `forge learn` (daily) and `forge scout` (weekly) as macOS launchd user agents.

One plist per job in `~/Library/LaunchAgents`, named `<label>.<job>.plist`, with the label prefix and the times of `[schedule]`.
forge owns them the way `forge sync` owns files, through the same plan and apply code (sync.py) and a manifest of its own
(`<state>/schedule/manifest.json`, apart from sync's so that `forge sync` never sees a plist as a file to delete): a plist
that is there but not written by forge, or edited since, is left alone unless `--force`, and `remove` deletes only what forge
wrote.

launchd runs a calendar job on the Mac's clock, so `[schedule] timezone` must be the zone the Mac is set to: `install` refuses
otherwise. A job missed because the Mac slept or was off runs once when it wakes (launchd coalesces the missed starts into one);
one missed across a whole day is not made up day by day. Stdout and stderr of each job go to `<state>/schedule/<job>.log`.
"""

from __future__ import annotations

import os
import plistlib
import re
import shlex
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from . import outcomes, sync
from .profile import WEEKDAYS, Schedule, When

SPAWN_SECONDS = 60.0  # one launchctl call; unmeasured, it answers at once
JOBS = ("learn", "scout")
# The variables that move where forge, omp and claude keep their files. launchd starts a job with almost no environment, so
# a job installed from a shell that had one of these set would work in another directory than the one its log is in (the
# state directory is `XDG_STATE_HOME`'s) and read another profile or another omp. A plist is readable by every account: only
# names that hold a location are listed, never one that can hold a credential.
LOCATIONS = ("XDG_STATE_HOME", "XDG_CONFIG_HOME", "FORGE_PROFILE", "PI_CODING_AGENT_DIR", "CLAUDE_CONFIG_DIR")


class ScheduleError(Exception):
    """The jobs cannot be installed, removed or read. Nothing was changed past what the message says."""


def local_zone() -> str | None:
    """The IANA name the Mac is set to, read from /etc/localtime; None when it cannot be told."""
    try:
        target = os.readlink("/etc/localtime")
    except OSError:
        return None
    return target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else None


@dataclass(frozen=True)
class Machine:
    """What `forge schedule` asks of the machine, injected so that tests never touch the real launchd."""

    platform: str = sys.platform
    uid: int = field(default_factory=os.getuid)
    zone: Callable[[], str | None] = local_zone


@dataclass(frozen=True)
class Job:
    name: str
    label: str
    when: When
    argv: tuple[str, ...]
    plist: Path
    log: Path

    def describe(self, zone: str) -> str:
        day = "every day" if self.when.weekday is None else f"every {WEEKDAYS[self.when.weekday]}"
        return f"{day} at {self.when.hour:02d}:{self.when.minute:02d} {zone}"


@dataclass(frozen=True)
class Scheduler:
    forge: str  # how to run this forge installation: an absolute path, shell-quoted (Context.forge_command)
    profile_dir: Path
    state_dir: Path
    agents_dir: Path  # ~/Library/LaunchAgents
    home: Path
    env: Mapping[str, str]  # the job runs with this PATH: the tools it calls (gh, git, omp) must be found there
    spawn: outcomes.Spawn
    machine: Machine
    out: Callable[[str], None]

    # --- the jobs ---

    def jobs(self, schedule: Schedule) -> list[Job]:
        found: list[Job] = []
        for name, when in (("learn", schedule.learn), ("scout", schedule.scout)):
            if when is not None:
                label = f"{schedule.label}.{name}"
                argv = (*shlex.split(self.forge), "--profile", str(self.profile_dir), name)
                log = self.state_dir / "schedule" / f"{name}.log"
                found.append(Job(name, label, when, argv, self.agents_dir / f"{label}.plist", log))
        return found

    def plist(self, job: Job) -> str:
        interval: dict[str, int] = {"Hour": job.when.hour, "Minute": job.when.minute}
        if job.when.weekday is not None:
            interval["Weekday"] = (job.when.weekday + 1) % 7  # launchd: 0 and 7 are Sunday, 1 is Monday
        environment = {"PATH": self.env.get("PATH", "/usr/bin:/bin"), "HOME": str(self.home)}
        environment |= {name: self.env[name] for name in LOCATIONS if self.env.get(name)}  # forge reads an empty one as unset
        document = {
            "Label": job.label,
            "ProgramArguments": list(job.argv),
            "StartCalendarInterval": interval,
            "StandardOutPath": str(job.log),
            "StandardErrorPath": str(job.log),
            "WorkingDirectory": str(self.home),
            # launchd gives a job almost no environment: carry what the job needs to find gh, git and omp, and its files
            "EnvironmentVariables": environment,
            "ProcessType": "Background",
            "RunAtLoad": False,
        }
        return plistlib.dumps(document, sort_keys=True).decode("utf-8")

    # --- launchctl ---

    def launchctl(self, *args: str) -> outcomes.Done:
        return self.spawn(["launchctl", *args], self.env, SPAWN_SECONDS)

    def _target(self, label: str) -> str:
        return f"gui/{self.machine.uid}/{label}"

    def loaded(self, label: str) -> outcomes.Done | None:
        done = self.launchctl("print", self._target(label))
        return done if done.code == 0 else None

    def _unload(self, label: str) -> None:
        if self.loaded(label) is not None and (done := self.launchctl("bootout", self._target(label))).code != 0:
            raise ScheduleError(f"launchctl bootout {label} failed ({done.code}): {_clip(done.err or done.out)}")

    def _load(self, job: Job) -> None:
        done = self.launchctl("bootstrap", f"gui/{self.machine.uid}", str(job.plist))
        if done.code != 0:
            raise ScheduleError(f"launchctl bootstrap {job.label} failed ({done.code}): {_clip(done.err or done.out)}")

    # --- commands ---

    def _check(self, schedule: Schedule) -> None:
        if self.machine.platform != "darwin":
            raise ScheduleError("forge schedule installs launchd agents, and only macOS has launchd")
        zone = self.machine.zone()
        if zone is not None and zone != schedule.timezone.key:
            raise ScheduleError(
                f"this Mac is set to {zone} and [schedule] timezone is {schedule.timezone.key}: launchd runs jobs on the Mac's "
                "clock, so the times would be wrong. Change one of them"
            )

    def _manifest(self) -> tuple[Path, sync.Manifest]:
        path = self.state_dir / "schedule" / "manifest.json"
        return path, sync.load_manifest(path)

    def install(self, schedule: Schedule, force: bool) -> int:
        self._check(schedule)
        jobs = self.jobs(schedule)
        manifest_path, manifest = self._manifest()
        files = [sync.File(job.plist, self.plist(job)) for job in jobs]
        plan = sync.plan(files, manifest.entries)
        if self.machine.zone() is None:
            self.out(f"warning: cannot tell which time zone this Mac is set to; the times are read as {schedule.timezone.key}")
        for change in plan.pending:
            self.out(f"  {change.action:<8} {change.address}")
        for conflict in plan.conflicts:
            self.out(f"  conflict {conflict.change.address}: {conflict.reason}")
        changed = {c.subject.path for c in plan.pending if isinstance(c.subject, sync.File)}
        if force:
            changed |= {c.change.subject.path for c in plan.conflicts if isinstance(c.change.subject, sync.File)}
        leaving = [c.subject.path.stem for c in plan.pending if isinstance(c.subject, sync.Entry) and c.action == "delete"]
        for job in jobs:
            if job.plist in changed:
                self._unload(job.label)
        for label in leaving:
            self._unload(label)
        for job in jobs:
            job.log.parent.mkdir(parents=True, exist_ok=True)  # launchd does not create the directory of a log
        owned = dict(manifest.entries)
        try:
            sync.apply(plan, owned, self.state_dir / "schedule" / "backups" / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"), force)
        finally:
            sync.save_manifest(manifest_path, sync.Manifest(owned, frozenset(), {}))
        blocked: set[Path] = set() if force else {c.change.subject.path for c in plan.conflicts}
        for job in jobs:
            if job.plist in blocked:
                continue
            if self.loaded(job.label) is None:
                self._load(job)
                self.out(f"  loaded   {job.label}: {job.describe(schedule.timezone.key)}")
        if blocked:
            self.out(f"{len(blocked)} plist(s) left untouched; review them, then run `forge schedule install --force`.")
            return 1
        if not plan.pending and not force:
            self.out("Nothing to change.")
        return 0

    def remove(self, force: bool) -> int:
        manifest_path, manifest = self._manifest()
        plan = sync.plan([], manifest.entries)
        if not plan.changes and not plan.conflicts:
            self.out("No scheduled job to remove.")
            return 0
        for change in plan.changes:
            if isinstance(change.subject, sync.Entry):
                self._unload(change.subject.path.stem)
                self.out(f"  {change.action:<8} {change.address}")
        for conflict in plan.conflicts:
            if force and isinstance(conflict.change.subject, sync.Entry):
                self._unload(conflict.change.subject.path.stem)
            self.out(f"  {'replaced' if force else 'conflict'} {conflict.change.address}: {conflict.reason}")
        owned = dict(manifest.entries)
        try:
            sync.apply(plan, owned, self.state_dir / "schedule" / "backups" / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ"), force)
        finally:
            sync.save_manifest(manifest_path, sync.Manifest(owned, frozenset(), {}))
        if plan.conflicts and not force:
            self.out(
                f"{len(plan.conflicts)} plist(s) were edited since forge wrote them: left alone, `--force` removes them too."
            )
            return 1
        return 0

    def status(self, schedule: Schedule) -> int:
        _, manifest = self._manifest()
        zone = self.machine.zone()
        ok = True
        if zone is not None and zone != schedule.timezone.key:
            self.out(f"warning: this Mac is set to {zone}, [schedule] timezone is {schedule.timezone.key}: the times are off")
            ok = False
        jobs = self.jobs(schedule)
        for job in jobs:
            self.out(f"{job.name}  {job.label}: {job.describe(schedule.timezone.key)}")
            plan = sync.plan(
                [sync.File(job.plist, self.plist(job))], {a: e for a, e in manifest.entries.items() if e.path == job.plist}
            )
            if plan.conflicts:
                file_state = "not written by forge, or edited since"
            elif any(c.action == "create" for c in plan.pending):
                file_state = "missing"
            else:
                file_state = "differs from what [schedule] says" if plan.pending else "up to date"
            self.out(f"  plist    {job.plist}: {file_state}")
            ok &= file_state == "up to date"
            service = self.loaded(job.label)
            if service is None:
                self.out("  launchd  not loaded")
                ok = False
            else:
                exited = re.search(r"last exit code = (-?\d+|\(never exited\))", service.out)
                runs = re.search(r"\bruns = (\d+)", service.out)
                code = exited[1] if exited else "unknown"
                self.out(f"  launchd  loaded; runs {runs[1] if runs else 'unknown'}; last exit code {code}")
                ok &= code in ("0", "(never exited)")  # the second: it has not run yet
            when = (
                datetime.fromtimestamp(job.log.stat().st_mtime, UTC).strftime("%Y-%m-%d %H:%M UTC")
                if job.log.is_file()
                else "never written"
            )
            self.out(f"  log      {job.log} ({when})")
        stale = [e.path for e in manifest.entries.values() if e.path not in {j.plist for j in jobs}]
        for path in stale:
            self.out(f"  {path} is forge's but [schedule] no longer lists it: `forge schedule install` removes it")
            ok = False
        return 0 if ok else 1


def _clip(text: str) -> str:
    return " ".join(text.split())[:300]
