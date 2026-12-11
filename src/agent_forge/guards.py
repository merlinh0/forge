"""`forge guards report`: what the omp guard extensions logged, so you can decide when to enforce them.

forge-verification.ts appends one line per commit to verification.jsonl, forge-protected.ts one per protected write to
protected.jsonl, both in forge's state directory. A guard that crashes logs a line with `error` in the same file.
Lines are read strictly: one that cannot be read is listed in the report (and the exit code says so), never skipped.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import cast

from .profile import Guards

VERIFICATION_LOG = "verification.jsonl"
PROTECTED_LOG = "protected.jsonl"
MODES = ("observe", "enforce")  # `off` logs nothing
SHOWN_PATHS = 3  # most written paths listed per class


class _Unreadable(Exception):
    """A log line that is not a record the extensions write."""


@dataclass(frozen=True)
class Commit:
    at: datetime
    repo: str | None  # owner/name of the origin remote
    mode: str
    evidence: tuple[str, ...]
    outcome: str  # committed, not-committed, unknown or blocked
    opted_out: bool  # the message said `Verification: none (<reason>)`
    allowed_by: str | None  # enforce mode: opt-out, or block-limit (let through after the blocks of a session)


@dataclass(frozen=True)
class Write:
    at: datetime
    mode: str
    path: str
    path_class: str
    decision: str  # observed (observe mode), allowed (enforce mode, FORGE_ALLOW_RULE_EDITS=1) or blocked


@dataclass(frozen=True)
class Failure:
    at: datetime
    log: str
    mode: str
    phase: str
    error: str


@dataclass(frozen=True)
class Report:
    since: datetime | None
    commits: tuple[Commit, ...]
    writes: tuple[Write, ...]
    failures: tuple[Failure, ...]  # bugs in a guard: it let the call through and said so here
    problems: tuple[str, ...]  # log lines that could not be read, with file and line number
    missing: tuple[str, ...]  # logs that do not exist

    @property
    def sound(self) -> bool:
        return not self.problems and not self.failures


def collect(state_dir: Path, since: datetime | None) -> Report:
    commits: list[Commit] = []
    writes: list[Write] = []
    failures: list[Failure] = []
    problems: list[str] = []
    missing: list[str] = []
    for name, parse in ((VERIFICATION_LOG, _commit), (PROTECTED_LOG, _write)):
        path = state_dir / name
        if not path.is_file():
            missing.append(name)
            continue
        for number, line in _lines(path):
            try:
                record = _record(line)
                at = _at(record)
                found = _failure(record, at, name) if "error" in record else parse(record, at)
            except _Unreadable as e:
                problems.append(f"{name}:{number}: {e}")
                continue
            if since is not None and at < since:
                continue
            if isinstance(found, Failure):
                failures.append(found)
            elif isinstance(found, Commit):
                commits.append(found)
            else:
                writes.append(found)
    return Report(since, tuple(commits), tuple(writes), tuple(failures), tuple(problems), tuple(missing))


def _lines(path: Path) -> Iterator[tuple[int, str]]:
    # `split("\n")`, not `splitlines()`: JSON.stringify leaves U+2028 and U+2029 inside a line, and splitlines() would cut there.
    for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").split("\n"), 1):
        if line.strip():
            yield number, line


def _record(line: str) -> dict[str, object]:
    try:
        value = cast(object, json.loads(line))
    except json.JSONDecodeError as e:
        raise _Unreadable(f"not JSON ({e.msg})") from e
    if not isinstance(value, dict):
        raise _Unreadable("not a JSON object")
    return cast(dict[str, object], value)


def _str(record: dict[str, object], key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str):
        raise _Unreadable(f"{key} must be a string, got {value!r}")
    return value


def _opt_str(record: dict[str, object], key: str) -> str | None:
    return None if record.get(key) is None else _str(record, key)


def _at(record: dict[str, object]) -> datetime:
    text = _str(record, "at")
    try:
        at = datetime.fromisoformat(text)
    except ValueError as e:
        raise _Unreadable(f"at is not an ISO 8601 time: {text!r}") from e
    if at.tzinfo is None:
        raise _Unreadable(f"at has no time zone: {text!r}")
    return at


def _failure(record: dict[str, object], at: datetime, log: str) -> Failure:
    return Failure(at, log, _str(record, "mode"), _str(record, "phase"), _str(record, "error"))


def _commit(record: dict[str, object], at: datetime) -> Commit:
    evidence = record.get("evidence")
    if not isinstance(evidence, list) or not all(isinstance(e, str) for e in cast(list[object], evidence)):
        raise _Unreadable(f"evidence must be a list of strings, got {evidence!r}")
    return Commit(
        at=at,
        repo=_opt_str(record, "repo"),
        mode=_str(record, "mode"),
        evidence=tuple(cast(list[str], evidence)),
        outcome=_str(record, "outcome"),
        opted_out="optOut" in record,
        allowed_by=_opt_str(record, "allowedBy"),
    )


def _write(record: dict[str, object], at: datetime) -> Write:
    return Write(at, _str(record, "mode"), _str(record, "path"), _str(record, "class"), _str(record, "decision"))


# --- markdown -------------------------------------------------------------------------------------


def as_markdown(report: Report, configured: Guards, show: Callable[[str], str] = str) -> list[str]:
    window = f"since {report.since:%Y-%m-%d %H:%M} {report.since.tzinfo}" if report.since else "everything logged"
    modes = f"verification={configured.verification}, protected={configured.protected}"
    lines = ["# Guards report", "", f"Window: {window}. Configured now: {modes}.", ""]
    lines += _commit_table(report, VERIFICATION_LOG in report.missing)
    lines += _write_table(report, PROTECTED_LOG in report.missing, show)
    if report.failures:
        lines += [
            "## Guard errors",
            "",
            "A guard crashed, let the call through and logged why. Fix these before you trust the counts.",
            "",
        ]
        counts = Counter((f.log, f.mode, f.phase, f.error) for f in report.failures)
        lines += [f"- {n}x {log} ({mode}, {phase}): {error}" for (log, mode, phase, error), n in counts.most_common()]
        lines.append("")
    if report.problems:
        lines += ["## Unreadable log lines", "", "These lines are not in the counts above.", ""]
        lines += [f"- {problem}" for problem in report.problems]
        lines.append("")
    return lines


def _commit_table(report: Report, missing: bool) -> list[str]:
    lines = ["## Verification: commits and the evidence behind them", ""]
    if not report.commits:
        reason = (
            f" {VERIFICATION_LOG} does not exist: the guard is off, or no commit ran since it was turned on." if missing else ""
        )
        return [*lines, f"No commit was logged.{reason}", ""]
    rows: dict[tuple[int, str, str], list[Commit]] = {}
    for c in report.commits:
        rows.setdefault((_order(c.mode), c.mode, c.repo or "(no origin)"), []).append(c)
    lines += [
        "| mode | repo | commits | with evidence | without | declared none | let through after blocks | blocked | no commit |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for (_, mode, repo), group in sorted(rows.items()):
        made = [c for c in group if c.outcome == "committed"]
        bare = [c for c in made if not c.evidence]
        lines.append(
            f"| {mode} | {repo} | {len(made)} | {len(made) - len(bare)} | {len(bare)} | {sum(c.opted_out for c in bare)}"
            f" | {sum(c.allowed_by == 'block-limit' for c in made)} | {sum(c.outcome == 'blocked' for c in group)}"
            f" | {sum(c.outcome in ('not-committed', 'unknown') for c in group)} |"
        )
    kinds = Counter(kind for c in report.commits if c.outcome == "committed" for kind in c.evidence)
    lines += ["", "Evidence on commits: " + (", ".join(f"{kind} {n}" for kind, n in kinds.most_common()) or "none") + ".", ""]
    return lines


def _write_table(report: Report, missing: bool, show: Callable[[str], str]) -> list[str]:
    lines = ["## Protected checks: writes to rule files and config", ""]
    if not report.writes:
        reason = (
            f" {PROTECTED_LOG} does not exist: the guard is off, or no protected file was written since it was turned on."
            if missing
            else ""
        )
        return [*lines, f"No protected write was logged.{reason}", ""]
    rows: dict[tuple[int, str, str], list[Write]] = {}
    for w in report.writes:
        rows.setdefault((_order(w.mode), w.mode, w.path_class), []).append(w)
    lines += [
        "| mode | class | writes | blocked | allowed by FORGE_ALLOW_RULE_EDITS | most written |",
        "|---|---|---|---|---|---|",
    ]
    for (_, mode, path_class), group in sorted(rows.items()):
        top = ", ".join(f"{show(path)} x{n}" for path, n in Counter(w.path for w in group).most_common(SHOWN_PATHS))
        blocked, allowed = sum(w.decision == "blocked" for w in group), sum(w.decision == "allowed" for w in group)
        lines.append(f"| {mode} | {path_class} | {len(group)} | {blocked} | {allowed} | {top} |")
    return [*lines, ""]


def _order(mode: str) -> int:
    return MODES.index(mode) if mode in MODES else len(MODES)
