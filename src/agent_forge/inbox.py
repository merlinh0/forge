"""The forge inbox: what forge proposes or reports, and the answers that act on it.

forge writes items here, agent-bridge shows them on Telegram and writes the answer back. One directory, `<state>/inbox/`
(forge's state directory, `~/.local/state/forge` by default), and up to three files per item, all named by its id:

    <id>.json     the item: {"version": 1, "id", "kind", "title", "body", "actions", "source", "created_at"}
    <id>.answer   `approve` or `reject`, written by the bot
    <id>.result   {"ok", "message", "at"}, written by `forge inbox apply <id>`

The id is 16 lowercase hex digits taken from a hash of the item's idempotency key, so the same work always has the same id:
an unanswered item is rewritten in place, an answered one never. A `report` or an `alert` has no actions and needs no answer.
Every file name is checked against the id pattern and a symlink is refused: nothing else in the directory is read.

The effect of an answer lives with the producer: `apply` dispatches by the item's `source` to a handler that producers
register (`forge learn`, `forge scout`). A payload that does not fit the item's fields stays in the producer's own state,
keyed by the item id.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast, get_args

DIRECTORY = "inbox"
VERSION = 1
TITLE_CHARS = 120
BODY_CHARS = 3500
SOURCE_CHARS = 60
MESSAGE_CHARS = 400  # a result's one-line message as the bot shows it: a display bound, not a business rule
FILE_BYTES = 64 * 1024  # an item is a title and at most BODY_CHARS of body: a larger file is not one of ours
PRUNE_AFTER = timedelta(days=30)
CUT = "\n\n… (cut)"

Kind = Literal["checklist-item", "eval-case", "model-role", "report", "alert"]
KINDS: tuple[Kind, ...] = get_args(Kind)
INFORMATIVE: frozenset[Kind] = frozenset({"report", "alert"})  # posted once, never answered
Answer = Literal["approve", "reject"]
ANSWERS: tuple[Answer, ...] = get_args(Answer)
ID = re.compile(r"[0-9a-f]{16}")
ITEM_FILE = re.compile(r"([0-9a-f]{16})\.json")


def _kind(value: object) -> Kind | None:
    return next((k for k in KINDS if k == value), None)


def _answer(value: object) -> Answer | None:
    return next((a for a in ANSWERS if a == value), None)


def _answers(values: Sequence[object]) -> tuple[Answer, ...]:
    """The known answers among `values`, as they stand (an unknown one is dropped: callers compare the lengths)."""
    found: list[Answer] = []
    for value in values:
        if (answer := _answer(value)) is not None:
            found.append(answer)
    return tuple(found)


class InboxError(Exception):
    """An id, an item or an answer that cannot be used. Nothing was changed."""


class ApplyFailed(Exception):
    """A handler's effect did not happen. The message says why, in one line the bot shows."""


@dataclass(frozen=True)
class Item:
    id: str
    kind: Kind
    title: str
    body: str
    actions: tuple[Answer, ...]
    source: str
    created_at: datetime  # UTC


@dataclass(frozen=True)
class Result:
    ok: bool
    message: str
    at: datetime  # UTC


Handler = Callable[[Item, Answer], str]  # the one-line outcome, or raise ApplyFailed; called for approve and for reject


def item_id(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def directory(state_dir: Path) -> Path:
    return state_dir / DIRECTORY


def check_id(value: str) -> str:
    if not ID.fullmatch(value):
        raise InboxError(f"{value!r} is not an item id: expected 16 lowercase hex digits")
    return value


def fit_title(text: str) -> str:
    """One line of at most TITLE_CHARS, cut with an ellipsis."""
    line = " ".join(text.split())
    return line if len(line) <= TITLE_CHARS else line[: TITLE_CHARS - 1].rstrip() + "…"


def fit_body(text: str) -> str:
    return text if len(text) <= BODY_CHARS else text[: BODY_CHARS - len(CUT)].rstrip() + CUT


def one_line(text: str) -> str:
    line = " ".join(text.split())
    return line if len(line) <= MESSAGE_CHARS else line[: MESSAGE_CHARS - 1].rstrip() + "…"


def _stamp(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- files ---------------------------------------------------------------------------------------


def _read(path: Path) -> str | None:
    """The text of a regular file; None when there is none. A symlink, a special file or a large one is refused."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as e:  # ELOOP: a symlink, even a dangling one
        raise InboxError(f"{path}: refused ({e.strerror})") from e
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise InboxError(f"{path} is not a regular file")
        data = f.read(FILE_BYTES + 1)
    if len(data) > FILE_BYTES:
        raise InboxError(f"{path} is over {FILE_BYTES} bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise InboxError(f"{path} is not UTF-8 ({e})") from e


def _write(path: Path, text: str) -> None:
    """Temporary file, then rename: a reader sees the old file or the whole new one."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")  # not an id: nobody reads it
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(text.encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())  # the bot acknowledges Telegram on what is on disk
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# --- items ---------------------------------------------------------------------------------------


def _checked(item: Item) -> Item:
    if item.kind not in KINDS:
        raise InboxError(f"kind must be one of {', '.join(KINDS)}, got {item.kind!r}")
    if not item.title.strip() or "\n" in item.title or "\r" in item.title or len(item.title) > TITLE_CHARS:
        raise InboxError(f"title must be one line of 1 to {TITLE_CHARS} characters, got {len(item.title)}: {item.title[:60]!r}")
    if not item.body.strip() or len(item.body) > BODY_CHARS:
        raise InboxError(f"body must hold 1 to {BODY_CHARS} characters, got {len(item.body)} (item {item.title[:60]!r})")
    if not item.source.strip() or "\n" in item.source or len(item.source) > SOURCE_CHARS:
        raise InboxError(f"source must be one line of 1 to {SOURCE_CHARS} characters, got {item.source[:60]!r}")
    if item.kind in INFORMATIVE:
        if item.actions:
            raise InboxError(f"a {item.kind} has no actions, got {list(item.actions)}")
    elif item.actions != ANSWERS:
        raise InboxError(f"a {item.kind} needs the actions {list(ANSWERS)}, got {list(item.actions)}")
    return item


def write_item(
    state_dir: Path,
    key: str,
    kind: Kind,
    title: str,
    body: str,
    actions: Sequence[str],
    source: str,
    now: datetime,
) -> Item:
    """Write the item for an idempotency key, atomically. An answered item is left as it is and returned from disk."""
    if now.tzinfo is None:
        raise InboxError("now needs a time zone")
    given = _answers(actions)
    if len(given) != len(actions):
        raise InboxError(f"actions must be drawn from {list(ANSWERS)}, got {list(actions)}")
    item = _checked(Item(item_id(key), kind, title, body, given, source, now.astimezone(UTC).replace(microsecond=0)))
    inbox = directory(state_dir)
    inbox.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.path.lexists(inbox / f"{item.id}.answer") or os.path.lexists(inbox / f"{item.id}.result"):
        return read_item(state_dir, item.id)
    document = {
        "version": VERSION,
        "id": item.id,
        "kind": item.kind,
        "title": item.title,
        "body": item.body,
        "actions": list(item.actions),
        "source": item.source,
        "created_at": _stamp(item.created_at),
    }
    _write(inbox / f"{item.id}.json", json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    return item


def _object(text: str, path: Path) -> dict[str, object]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise InboxError(f"{path} is not valid JSON ({e})") from e
    if not isinstance(data, dict):
        raise InboxError(f"{path} does not hold a JSON object")
    return cast(dict[str, object], data)


def _when(value: object, path: Path, field: str) -> datetime:
    try:
        when = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        when = None
    if when is None or when.tzinfo is None:
        raise InboxError(f"{path}: {field} must be an ISO 8601 time with its zone, got {value!r}")
    return when.astimezone(UTC)


def _parse_item(text: str, path: Path, wanted: str) -> Item:
    data = _object(text, path)
    allowed = {"version", "id", "kind", "title", "body", "actions", "source", "created_at"}
    if unknown := sorted(set(data) - allowed):
        raise InboxError(f"{path}: unknown key(s) {', '.join(unknown)}")
    if data.get("version") != VERSION:
        raise InboxError(f"{path}: version must be {VERSION}, got {data.get('version')!r}")
    if data.get("id") != wanted:
        raise InboxError(f"{path}: id is {data.get('id')!r}, the file name says {wanted}")
    kind = _kind(data.get("kind"))
    title, body, source, actions = data.get("title"), data.get("body"), data.get("source"), data.get("actions")
    if kind is None or not isinstance(title, str) or not isinstance(body, str) or not isinstance(source, str):
        raise InboxError(f"{path}: kind, title, body and source must be a known kind and strings")
    if not isinstance(actions, list):
        raise InboxError(f"{path}: actions must be a list")
    answers = _answers(cast(list[object], actions))
    if len(answers) != len(cast(list[object], actions)):
        raise InboxError(f"{path}: actions must be drawn from {list(ANSWERS)}, got {actions!r}")
    return _checked(Item(wanted, kind, title, body, answers, source, _when(data.get("created_at"), path, "created_at")))


def read_item(state_dir: Path, wanted: str) -> Item:
    path = directory(state_dir) / f"{check_id(wanted)}.json"
    text = _read(path)
    if text is None:
        raise InboxError(f"no item {wanted} in {directory(state_dir)}")
    return _parse_item(text, path, wanted)


def read_answer(state_dir: Path, wanted: str) -> Answer | None:
    path = directory(state_dir) / f"{check_id(wanted)}.answer"
    text = _read(path)
    if text is None:
        return None
    answer = _answer(text.strip())
    if answer is None:
        raise InboxError(f"{path} holds {text.strip()[:40]!r}: expected one of {', '.join(ANSWERS)}")
    return answer


def read_result(state_dir: Path, wanted: str) -> Result | None:
    path = directory(state_dir) / f"{check_id(wanted)}.result"
    text = _read(path)
    if text is None:
        return None
    data = _object(text, path)
    ok, message = data.get("ok"), data.get("message")
    if not isinstance(ok, bool) or not isinstance(message, str):
        raise InboxError(f"{path}: ok must be a boolean and message a string")
    return Result(ok, message, _when(data.get("at"), path, "at"))


# --- applying an answer -----------------------------------------------------------------------------


def apply(state_dir: Path, wanted: str, handlers: Mapping[str, Handler], now: datetime) -> Result:
    """Carry out the answer to an item, once. A recorded success is returned as it is; a recorded failure is tried again."""
    item = read_item(state_dir, wanted)
    if not item.actions:
        raise InboxError(f"{item.id} is a {item.kind}: it has no actions, so there is nothing to apply")
    answer = read_answer(state_dir, item.id)
    if answer is None:
        raise InboxError(f"{item.id} has no answer yet: {directory(state_dir) / (item.id + '.answer')} is missing")
    if (done := read_result(state_dir, item.id)) and done.ok:
        return done
    at = now.astimezone(UTC).replace(microsecond=0)
    handler = handlers.get(item.source)
    try:
        if handler is not None:
            message = handler(item, answer)
        elif answer == "reject":
            message = f"rejected; {item.source} has no handler, so nothing recorded it"
        else:
            raise ApplyFailed(f"forge has no handler for items from {item.source!r}")
        result = Result(True, one_line(message), at)
    except ApplyFailed as e:
        result = Result(False, one_line(str(e)), at)
    except Exception as e:  # a handler bug must leave a failure the bot can show, not a half-applied item with no trace
        result = Result(False, one_line(f"{type(e).__name__}: {e}"), at)
    document = {"ok": result.ok, "message": result.message, "at": _stamp(result.at)}
    _write(directory(state_dir) / f"{item.id}.result", json.dumps(document, ensure_ascii=False) + "\n")
    return result


# --- listing and pruning --------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    id: str
    item: Item | None  # None: the item file cannot be read, see `problem`
    problem: str | None
    answer: Answer | None
    result: Result | None

    @property
    def state(self) -> str:
        if self.item is None:
            return "invalid"
        if not self.item.actions:
            return "posted"
        if self.answer is None:
            return "waiting"
        if self.result is None:
            return "answered"
        if not self.result.ok:
            return "failed"
        return "applied" if self.answer == "approve" else "rejected"


def entries(state_dir: Path) -> list[Entry]:
    """Every item in the inbox, oldest first. A file that cannot be read is listed with the reason, never skipped."""
    inbox = directory(state_dir)
    if not inbox.is_dir():
        return []
    found: list[Entry] = []
    for path in inbox.iterdir():
        if not (named := ITEM_FILE.fullmatch(path.name)):
            continue
        wanted = named[1]
        try:
            item = read_item(state_dir, wanted)
            found.append(Entry(wanted, item, None, read_answer(state_dir, wanted), read_result(state_dir, wanted)))
        except InboxError as e:
            found.append(Entry(wanted, None, str(e), None, None))
    epoch = datetime.min.replace(tzinfo=UTC)
    return sorted(found, key=lambda e: (e.item.created_at if e.item else epoch, e.id))


def prune(state_dir: Path, now: datetime) -> list[str]:
    """Delete the items older than PRUNE_AFTER that are settled: their effect worked (or the answer was a rejection), or they
    need no answer. An approval whose effect failed is the only trace of what the owner asked for: it stays until applied."""
    gone: list[str] = []
    for entry in entries(state_dir):
        item = entry.item
        if item is None:
            continue
        settled = (entry.result is not None and entry.result.ok) or not item.actions
        if not settled or now - item.created_at <= PRUNE_AFTER:
            continue
        for suffix in ("json", "answer", "result"):
            (directory(state_dir) / f"{entry.id}.{suffix}").unlink(missing_ok=True)
        gone.append(entry.id)
    return gone
