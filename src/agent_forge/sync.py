"""Plan, then apply: bring harness files to the state a profile describes.

forge only touches what it owns. The manifest records, for every path (or JSON key) forge wrote,
the digest of what it wrote. A path that exists but is not in the manifest, or that changed since
forge wrote it, is a conflict: forge reports it and leaves it alone unless `--force` is given, in
which case the previous content is moved to a timestamped backup first.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast, overload

MANIFEST_VERSION = 1


class SyncError(Exception):
    """forge cannot read the state it would change. Nothing was written for that path."""


@dataclass(frozen=True)
class File:
    path: Path
    content: str


@dataclass(frozen=True)
class Link:
    path: Path
    target: Path


@dataclass(frozen=True)
class JsonKey:
    """One top-level key of a JSON object file; forge never touches the file's other keys."""

    path: Path
    key: str
    value: object


@dataclass(frozen=True)
class JsonEntry:
    """One element of a JSON array reached through object keys (e.g. hooks.PreToolUse).

    forge adds or removes exactly this element and never touches the array's other elements, so
    entries the user or other tools put there stay as they are.
    """

    path: Path
    keys: tuple[str, ...]
    value: object


Item = File | Link | JsonKey | JsonEntry
Kind = Literal["file", "link", "json", "jsonentry"]


@dataclass(frozen=True)
class Entry:
    """What the manifest remembers about one owned address."""

    kind: Kind
    path: Path
    key: str | None
    digest: str


Action = Literal["create", "update", "delete", "record", "forget"]


@dataclass(frozen=True)
class Change:
    action: Action
    subject: Item | Entry  # the desired item (create, update, record) or the owned entry (delete, forget)

    @property
    def address(self) -> str:
        return address(self.subject)


@dataclass(frozen=True)
class Conflict:
    change: Change  # what --force would do
    reason: str


@dataclass(frozen=True)
class Plan:
    changes: tuple[Change, ...]
    conflicts: tuple[Conflict, ...]

    @property
    def pending(self) -> tuple[Change, ...]:
        """Changes that alter the disk; record and forget only update the manifest."""
        return tuple(c for c in self.changes if c.action in ("create", "update", "delete"))


def address(item: Item | Entry) -> str:
    if isinstance(item, JsonEntry):
        return f"{item.path}#{'/'.join(item.keys)}[{_json_digest(item.value)[5:17]}]"
    if isinstance(item, Entry) and item.kind == "jsonentry":
        return f"{item.path}#{item.key}[{item.digest[5:17]}]"
    key = item.key if isinstance(item, (JsonKey, Entry)) else None
    return f"{item.path}#{key}" if key is not None else str(item.path)


def entry_of(item: Item) -> Entry:
    if isinstance(item, File):
        return Entry("file", item.path, None, _file_digest(item.content.encode()))
    if isinstance(item, Link):
        return Entry("link", item.path, None, f"link:{item.target}")
    if isinstance(item, JsonEntry):
        return Entry("jsonentry", item.path, "/".join(item.keys), _json_digest(item.value))
    return Entry("json", item.path, item.key, _json_digest(item.value))


def current_digest(entry: Entry) -> str | None:
    """Digest of what is on disk now at the entry's address, comparable with Entry.digest; None when absent.

    A JSON array element has no identity besides its value, so it is either present (same digest) or absent.
    """
    path, key = entry.path, entry.key
    if entry.kind == "json":
        data = _read_json_object(path)
        return _json_digest(data[key]) if data is not None and key in data else None
    if entry.kind == "jsonentry":
        elements = _json_array(path, tuple((key or "").split("/")), create=False)
        return entry.digest if any(_json_digest(e) == entry.digest for e in elements or []) else None
    if path.is_symlink():
        return f"link:{os.readlink(path)}"
    if path.is_file():
        return _file_digest(path.read_bytes())
    if path.exists():
        return "dir" if path.is_dir() else "other"
    return None


def plan(items: Iterable[Item], manifest: dict[str, Entry]) -> Plan:
    changes: list[Change] = []
    conflicts: list[Conflict] = []
    desired: dict[str, Item] = {}
    for item in items:
        if (addr := address(item)) in desired:
            raise SyncError(f"{addr} is produced twice; two profile entries map to the same place")
        desired[addr] = item

    for addr, owned in manifest.items():
        if addr in desired:
            continue
        have = current_digest(owned)
        if have is None:
            changes.append(Change("forget", owned))
        elif have == owned.digest:
            changes.append(Change("delete", owned))
        else:
            conflicts.append(Conflict(Change("delete", owned), "no longer in the profile, but changed since forge wrote it"))
    # Paths that the deletions above free up, so a new item may take a directory made only of them.
    leaving = {
        c.subject.path
        for c in changes
        if c.action == "delete" and isinstance(c.subject, Entry) and c.subject.kind in ("file", "link")
    }

    for addr, item in desired.items():
        want = entry_of(item)
        have = current_digest(want)
        owned = manifest.get(addr)
        if have == want.digest:
            if owned is None or owned.digest != want.digest:
                changes.append(Change("record", item))
        elif have is None or (have == "dir" and _only(item.path, leaving)):
            changes.append(Change("create", item))
        elif owned is not None and owned.digest == have:
            changes.append(Change("update", item))
        else:
            reason = "changed since forge wrote it" if owned else "exists and was not written by forge"
            conflicts.append(Conflict(Change("update", item), reason))

    return Plan(tuple(changes), tuple(conflicts))


def _only(directory: Path, paths: set[Path]) -> bool:
    """True when `directory` holds files or links, and every one of them is in `paths`."""
    found = False
    for root, dirs, files in os.walk(directory):
        entries = [Path(root, name) for name in files] + [Path(root, d) for d in dirs if Path(root, d).is_symlink()]
        if any(entry not in paths for entry in entries):
            return False
        found = found or bool(entries)
    return found


def apply(result: Plan, owned: dict[str, Entry], backup_dir: Path, force: bool) -> None:
    """Apply the plan, updating `owned` after each change so a failure midway still leaves it accurate.

    Deletions run first, so a path they free is empty by the time a new item takes it. Conflicts are
    skipped unless `force`; then the previous content is backed up before being replaced.
    """
    first = ("delete", "forget")
    todo = [(c, None) for c in result.changes] + ([(c.change, backup_dir) for c in result.conflicts] if force else [])
    for change, backup in sorted(todo, key=lambda pair: pair[0].action not in first):
        _apply_one(change, owned, backup)


def _apply_one(change: Change, owned: dict[str, Entry], backup: Path | None) -> None:
    subject = change.subject
    if backup and change.action in ("update", "delete"):
        _backup(subject.path, backup)
    if isinstance(subject, Entry):
        if change.action == "delete":
            _remove(subject)
        owned.pop(change.address, None)
        return
    if change.action != "record":
        _write(subject)
    owned[change.address] = entry_of(subject)


def _write(item: Item) -> None:
    item.path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(item, File):
        if item.path.is_dir() and not item.path.is_symlink():
            shutil.rmtree(item.path)  # planned only when forced, or when every file in it is forge's
        _atomic_write(item.path, item.content.encode())
    elif isinstance(item, Link):
        _replace_path(item.path)
        item.path.symlink_to(item.target)
    elif isinstance(item, JsonKey):
        data = _read_json_object(item.path) or {}
        data[item.key] = item.value
        _write_json(item.path, data)
    else:
        data = _read_json_object(item.path) or {}
        elements = _json_array(item.path, item.keys, create=True, data=data)
        if item.value not in elements:
            elements.append(item.value)
        _write_json(item.path, data)


def _remove(entry: Entry) -> None:
    if entry.kind in ("file", "link"):
        _replace_path(entry.path)
        with contextlib.suppress(OSError):  # leave no empty skill directory behind; keep a non-empty one
            entry.path.parent.rmdir()
        return
    data = _read_json_object(entry.path)
    if data is None:
        return
    if entry.kind == "json" and entry.key in data:
        del data[entry.key]
    elif entry.kind == "jsonentry":
        elements = _json_array(entry.path, tuple((entry.key or "").split("/")), create=False, data=data)
        if elements is not None:
            elements[:] = [e for e in elements if _json_digest(e) != entry.digest]
    _write_json(entry.path, data)


@overload
def _json_array(path: Path, keys: tuple[str, ...], create: Literal[True], data: dict[str, object]) -> list[object]: ...
@overload
def _json_array(
    path: Path, keys: tuple[str, ...], create: Literal[False], data: dict[str, object] | None = None
) -> list[object] | None: ...
def _json_array(path: Path, keys: tuple[str, ...], create: bool, data: dict[str, object] | None = None) -> list[object] | None:
    """The array at `keys` inside the JSON object (read from `path` unless given); None when absent and not created."""
    current = data if data is not None else _read_json_object(path)
    if current is None:
        return None
    for i, key in enumerate(keys):
        last = i == len(keys) - 1
        if key not in current:
            if not create:
                return None
            current[key] = [] if last else {}
        child = current[key]
        if last:
            if not isinstance(child, list):
                raise SyncError(f"{path}: {'.'.join(keys)} is not a JSON array; forge will not rewrite it")
            return cast(list[object], child)
        if not isinstance(child, dict):
            raise SyncError(f"{path}: {'.'.join(keys[: i + 1])} is not a JSON object; forge will not rewrite it")
        current = cast(dict[str, object], child)
    raise SyncError(f"{path}: no keys given for a JSON array entry")


def _write_json(path: Path, data: dict[str, object]) -> None:
    # Through a symlink (settings kept in a dotfiles repository), not over it.
    _atomic_write(path.resolve(), (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode())


def _replace_path(path: Path) -> None:
    """Make room for a write. A directory reaching this point was already backed up by a forced conflict."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _backup(path: Path, backup_dir: Path) -> None:
    target = backup_dir / str(path.absolute()).lstrip("/")
    if not (path.exists() or path.is_symlink()) or target.exists() or target.is_symlink():
        return  # nothing to save, or saved earlier in this run: the first copy is the original
    target.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        target.symlink_to(os.readlink(path))
    elif path.is_dir():
        shutil.copytree(path, target, symlinks=True)
    else:
        shutil.copy2(path, target)


def _atomic_write(path: Path, data: bytes) -> None:
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".forge-tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _read_json_object(path: Path) -> dict[str, object] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SyncError(f"{path} is not valid JSON ({e}); fix it before running forge") from e
    if not isinstance(data, dict):
        raise SyncError(f"{path} does not hold a JSON object; forge only manages keys of an object")
    return cast(dict[str, object], data)


def _file_digest(data: bytes) -> str:
    return "file:" + hashlib.sha256(data).hexdigest()


def _json_digest(value: object) -> str:
    return "json:" + hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


# --- manifest persistence ---------------------------------------------------------------------


@dataclass(frozen=True)
class Manifest:
    entries: dict[str, Entry]  # owned files, links and JSON keys, by address
    plugins: frozenset[str]  # plugin installs forge made, as "<harness>:<plugin id>"
    omp_settings: dict[str, str]  # omp settings forge wrote, "omp:<key>" or "omp:<key>#<entry>" -> digest of the value


def load_manifest(path: Path) -> Manifest:
    if not path.exists():
        return Manifest({}, frozenset(), {})
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("version") != MANIFEST_VERSION:
            raise SyncError(f"{path}: unsupported manifest version {data.get('version')!r}")
        entries = {
            addr: Entry(_kind(e["kind"]), Path(e["path"]), e.get("key"), e["digest"]) for addr, e in data["entries"].items()
        }
        plugins = frozenset(str(p) for p in data["plugins"])
        omp_settings = {str(addr): str(digest) for addr, digest in data.get("omp_settings", {}).items()}
    except (json.JSONDecodeError, KeyError, TypeError, AttributeError) as e:
        raise SyncError(
            f"{path} is corrupt ({e!r}); restore it from a backup or remove it and resolve conflicts with --force"
        ) from e
    return Manifest(entries, plugins, omp_settings)


def save_manifest(path: Path, manifest: Manifest) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "version": MANIFEST_VERSION,
        "entries": {
            addr: {"kind": e.kind, "path": str(e.path), "key": e.key, "digest": e.digest}
            for addr, e in sorted(manifest.entries.items())
        },
        "plugins": sorted(manifest.plugins),
        "omp_settings": dict(sorted(manifest.omp_settings.items())),
    }
    _atomic_write(path, (json.dumps(data, indent=2) + "\n").encode())


def _kind(value: object) -> Kind:
    if value in ("file", "link", "json", "jsonentry"):
        return value
    raise KeyError(f"unknown entry kind {value!r}")
