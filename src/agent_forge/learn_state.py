"""What `forge learn` keeps between runs, under `<state>/learn/`.

    ledger.jsonl   append-only, one event per line: each step of each fix with its result and cost, the candidate rules, the
                   inbox items emitted and the verdicts on them. A run resumes from it, repeating no step recorded as done.
    bookmark.json  where the last fully settled window ended
    run.json       the run in progress, or the last one: a record that never finished is a crash
    lock           held for the length of a run
    apply.lock     held by one `forge inbox apply` at a time, for the length of its handler

Every event is written and flushed before the step after it starts, so a crash loses at most the step in flight.
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Literal, cast

DIRECTORY = "learn"
# `waiting`: the run's budget ran out during the step. Not a result: nothing is settled, and the next run does the step again.
Status = Literal["ok", "skipped", "failed", "waiting"]
GroupState = Literal["pending", "proposed", "adopted", "rejected"]
ItemKind = Literal["eval-case", "checklist-item"]
Answer = Literal["approve", "reject"]


class LearnError(Exception):
    """`forge learn` cannot go on: the state it keeps is unreadable, another run holds the lock, or the request is wrong."""


def stamp(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_stamp(value: object, where: str) -> datetime:
    try:
        when = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        when = None
    if when is None or when.tzinfo is None:
        raise LearnError(f"{where}: expected an ISO 8601 time with its zone, got {value!r}")
    return when.astimezone(UTC)


def replace_text(path: Path, text: str) -> None:
    """Temporary file, then rename; an existing file keeps its permissions. (inbox.py does the same: it is shared with forge
    scout and left as it is, so its helper is not imported.)"""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else None
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(text.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def read_object(path: Path) -> dict[str, object] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise LearnError(f"{path} is not valid JSON ({e}); fix or remove it") from e
    if not isinstance(data, dict):
        raise LearnError(f"{path} does not hold a JSON object")
    return cast(dict[str, object], data)


def _flock(f: IO[str], wait: bool) -> bool:
    """Take the exclusive lock on an open file. False when `wait` is off and another holds it."""
    try:
        fcntl.flock(f, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


@contextmanager
def locked(directory: Path, who: str = "forge learn", error: type[Exception] = LearnError) -> Generator[None]:
    """One run at a time: a second run fails at once, raising `error`, instead of waiting behind a long one. `forge scout`
    takes the same lock in its own directory."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "lock").open("a") as f:
        if not _flock(f, wait=False):
            raise error(f"another {who} run holds {directory / 'lock'}")
        yield  # the lock goes with the file descriptor: a crashed run never leaves it behind


@contextmanager
def serialised(path: Path) -> Generator[None]:
    """Wait for the lock on `path`, then hold it. For what reads a shared file, changes it and writes it back: two of them at
    once each write from the same read, and the second write drops the first one's change."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        _flock(f, wait=True)
        yield  # released with the file descriptor, so a holder that dies frees the next one


# --- bookmark and run record ---------------------------------------------------------------------


def read_bookmark(directory: Path) -> datetime | None:
    data = read_object(directory / "bookmark.json")
    return None if data is None else parse_stamp(data.get("at"), str(directory / "bookmark.json"))


def write_bookmark(directory: Path, when: datetime) -> None:
    replace_text(directory / "bookmark.json", json.dumps({"at": stamp(when)}) + "\n")


@dataclass(frozen=True)
class RunRecord:
    id: str
    started_at: datetime
    status: Literal["running", "done", "crashed"]


def read_run(directory: Path) -> RunRecord | None:
    path = directory / "run.json"
    data = read_object(path)
    if data is None:
        return None
    run_id, status = data.get("id"), data.get("status")
    if not isinstance(run_id, str) or status not in ("running", "done", "crashed"):
        raise LearnError(f"{path}: expected an id and a status of running, done or crashed")
    return RunRecord(run_id, parse_stamp(data.get("started_at"), str(path)), status)


def write_run(directory: Path, record: RunRecord, **extra: object) -> None:
    document = {"id": record.id, "started_at": stamp(record.started_at), "status": record.status, **extra}
    replace_text(directory / "run.json", json.dumps(document, ensure_ascii=False) + "\n")


# --- ledger -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Step:
    status: Status
    run: str
    at: str
    cost: float  # USD this attempt spent
    reason: str | None  # why it was skipped or failed
    data: dict[str, object]


@dataclass
class Group:
    """A candidate checklist item and the fixes whose review missed what it would have checked."""

    id: str
    rule: dict[str, object]  # as first drafted: title, trigger, check, enforcement, guard
    fixes: list[str] = field(default_factory=list[str])
    state: GroupState = "pending"
    item: str | None = None  # the inbox item that proposes it


@dataclass(frozen=True)
class Emitted:
    """What an inbox item proposes: the eval case of a fix, or the checklist item of a group."""

    kind: ItemKind
    ref: str  # the fix key, or the group id


class Ledger:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.steps: dict[tuple[str, str], Step] = {}
        self.groups: dict[str, Group] = {}
        self.emitted: dict[str, Emitted] = {}  # inbox item id -> what it proposes
        self.verdicts: dict[str, Answer] = {}  # inbox item id -> the answer applied
        self.shaped: set[str] = set()  # fixes that shaped an adopted rule: their cases are tuning data, not held-out
        self.spent: dict[str, float] = {}  # run id -> USD
        self.repaired = 0  # torn lines cut off the end when the ledger was read
        self._tail_checked = False

    @classmethod
    def load(cls, path: Path) -> Ledger:
        ledger = cls(path)
        if not path.exists():
            return ledger
        data = path.read_bytes()
        lines = data.split(b"\n")
        tail = lines.pop()  # what follows the last newline: nothing, or a write that never finished
        for n, line in enumerate(lines, 1):
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError) as e:
                raise LearnError(f"{path}, line {n}: not valid JSON ({e}); a corrupt ledger is never skipped") from e
            if not isinstance(event, dict):
                raise LearnError(f"{path}, line {n}: expected an object")
            ledger._fold(cast(dict[str, object], event), f"{path}, line {n}")
        if tail:
            try:
                complete = json.loads(tail)
            except (json.JSONDecodeError, UnicodeDecodeError):
                complete = None
            if isinstance(complete, dict):  # a whole event that only lacks its newline
                ledger._fold(cast(dict[str, object], complete), f"{path}, last line")
            else:
                ledger.repaired = 1
        return ledger

    def repair(self) -> None:
        """Cut a torn last line off the file, so that the next event does not stick to it."""
        data = self.path.read_bytes()
        end = data.rfind(b"\n") + 1
        if end < len(data):
            try:
                json.loads(data[end:])
            except (json.JSONDecodeError, UnicodeDecodeError):
                with self.path.open("r+b") as f:
                    f.truncate(end)
            else:
                with self.path.open("ab") as f:
                    f.write(b"\n")

    def _append(self, event: dict[str, object], run: str, now: datetime) -> None:
        event = {"at": stamp(now), "run": run, **event}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self._tail_checked:
            self._tail_checked = True
            if self.path.exists():
                self.repair()  # a torn last line must not stick to the event written after it
        line = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
        self._fold(event, str(self.path))

    def _fold(self, event: dict[str, object], where: str) -> None:
        kind, run = event.get("kind"), str(event.get("run", ""))
        if kind == "step":
            fix, name, status = event.get("fix"), event.get("step"), event.get("status")
            cost, data, reason = event.get("cost", 0.0), event.get("data", {}), event.get("reason")
            if (
                not isinstance(fix, str)
                or not isinstance(name, str)
                or status not in ("ok", "skipped", "failed", "waiting")
                or not isinstance(cost, int | float)
                or not isinstance(data, dict)
            ):
                raise LearnError(f"{where}: a step event needs fix, step, status, cost and data")
            self.steps[(fix, name)] = Step(
                status,
                run,
                str(event.get("at")),
                float(cost),
                reason if isinstance(reason, str) else None,
                cast(dict[str, object], data),
            )
            self.spent[run] = self.spent.get(run, 0.0) + float(cost)
        elif kind == "candidate":
            group, rule, fix = event.get("group"), event.get("rule"), event.get("fix")
            if not isinstance(group, str) or not isinstance(rule, dict) or not isinstance(fix, str):
                raise LearnError(f"{where}: a candidate event needs group, rule and fix")
            known = self.groups.setdefault(group, Group(group, cast(dict[str, object], rule)))
            if fix not in known.fixes:
                known.fixes.append(fix)
        elif kind == "emitted":
            item, what, ref = event.get("item"), event.get("type"), event.get("ref")
            if not isinstance(item, str) or what not in ("eval-case", "checklist-item") or not isinstance(ref, str):
                raise LearnError(f"{where}: an emitted event needs item, type and ref")
            self.emitted[item] = Emitted(what, ref)
            if what == "checklist-item" and ref in self.groups and self.groups[ref].state in ("pending", "proposed"):
                self.groups[ref].state, self.groups[ref].item = "proposed", item
        elif kind == "verdict":
            item, answer = event.get("item"), event.get("answer")
            if not isinstance(item, str) or answer not in ("approve", "reject") or item not in self.emitted:
                raise LearnError(f"{where}: a verdict event needs an emitted item and an answer")
            self.verdicts[item] = answer
            if (what := self.emitted[item]).kind == "checklist-item" and what.ref in self.groups:
                self.groups[what.ref].state = "adopted" if answer == "approve" else "rejected"
        elif kind == "shaped":
            fixes = event.get("fixes")
            if not isinstance(fixes, list) or not all(isinstance(f, str) for f in cast(list[object], fixes)):
                raise LearnError(f"{where}: a shaped event needs a list of fixes")
            self.shaped.update(cast(list[str], fixes))
        else:
            raise LearnError(f"{where}: unknown event kind {kind!r}")

    # --- events ---

    def step(self, fix: str, name: str) -> Step | None:
        return self.steps.get((fix, name))

    def record(
        self,
        fix: str,
        name: str,
        status: Status,
        run: str,
        now: datetime,
        cost: float = 0.0,
        reason: str | None = None,
        data: dict[str, object] | None = None,
    ) -> None:
        self._append(
            {
                "kind": "step",
                "fix": fix,
                "step": name,
                "status": status,
                "cost": round(cost, 6),
                "reason": reason,
                "data": data or {},
            },
            run,
            now,
        )

    def candidate(self, group: str, rule: dict[str, object], fix: str, run: str, now: datetime) -> None:
        self._append({"kind": "candidate", "group": group, "rule": rule, "fix": fix}, run, now)

    def emit(self, item: str, kind: ItemKind, ref: str, run: str, now: datetime) -> None:
        self._append({"kind": "emitted", "item": item, "type": kind, "ref": ref}, run, now)

    def verdict(self, item: str, answer: Answer, now: datetime) -> None:
        self._append({"kind": "verdict", "item": item, "answer": answer}, "apply", now)

    def shape(self, fixes: list[str], now: datetime) -> None:
        self._append({"kind": "shaped", "fixes": fixes}, "apply", now)
