"""The review checklist: `checklist.yml` in the profile, and the items that apply to a change.

An item is one check a reviewer makes, with the trigger that makes it relevant (changed paths, regexes on added
lines, repositories), the pull requests or incidents behind it, and where it is enforced today. `forge checklist
match` reads a diff and prints the items whose trigger matches, so a reviewer gets the few that apply instead of
all of them. Matching is plain code: no model decides which item applies.

Trigger semantics:
- `paths`: globs on the changed files, relative to the repository root. `*` and `?` stay inside one path segment,
  a whole `**` segment spans directories, `{a,b}` and `[abc]` work. A glob without `/` matches the file name at any
  depth (`*.sql`); one with `/` matches the whole path (`packages/*/src/**`).
- `diff`: Python regexes, each searched in every added line on its own.
- `repos`: `owner/name`; the item applies only there.
An item applies when any glob matches a changed file or any regex matches an added line, and the repository is
listed when `repos` is. An item with neither `paths` nor `diff` never matches.

forge has no dependencies, so `_Yaml` reads the small subset of YAML the checklist needs: block mappings and
sequences (a sequence may sit at its key's indentation), plain, 'single' and "double" quoted scalars, `[a, b]` lists
(over several lines too), `|` and `>` blocks (with `-`), comments. Anything else is refused with its line number
instead of guessed at. One leniency: a plain value may contain ': ', which strict YAML parsers reject, so quote such
values if another tool reads the file.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NoReturn, cast, get_args

from .profile import ProfileError

FILE = "checklist.yml"
SCHEMA_VERSION = 1
Enforcement = Literal["prose", "lint", "test", "hook"]
ENFORCEMENTS: tuple[Enforcement, ...] = get_args(Enforcement)
UNTRACKED_BYTES = 1_000_000  # shortcut: an untracked file over this size counts by path only; raise it if a real one is missed


class ChecklistError(ProfileError):
    """checklist.yml or the diff cannot be used. The message names the file and line, or the item id."""


@dataclass(frozen=True)
class Glob:
    source: str
    # One per `{a,b}` alternative: the pattern, and whether it matches the file name only (no `/` in it).
    alternatives: tuple[tuple[re.Pattern[str], bool], ...]

    def matches(self, path: str) -> bool:
        name = path.rsplit("/", 1)[-1]
        return any(rx.fullmatch(name if by_name else path) for rx, by_name in self.alternatives)


@dataclass(frozen=True)
class Item:
    id: str
    title: str
    check: str
    evidence: tuple[str, ...]
    enforcement: Enforcement
    guard: str | None
    paths: tuple[Glob, ...]
    diff: tuple[re.Pattern[str], ...]
    repos: tuple[str, ...]

    @property
    def has_trigger(self) -> bool:
        return bool(self.paths or self.diff)


@dataclass(frozen=True)
class Change:
    paths: tuple[str, ...]  # changed files, relative to the repository root
    added: tuple[str, ...]  # every added line, without its `+`


@dataclass(frozen=True)
class Match:
    item: Item
    paths: tuple[str, ...]  # the changed files that matched a glob
    diff: tuple[str, ...]  # the regexes that matched an added line


# --- loading -------------------------------------------------------------------------------------


def load(path: Path) -> tuple[Item, ...]:
    if not path.is_file():
        raise ChecklistError(f"{path} not found")
    return _items(read_yaml(path.read_text(encoding="utf-8"), str(path)), str(path))


def _items(data: object, where: str) -> tuple[Item, ...]:
    top = _mapping(data, where, ("version", "items"))
    version, raw = top.get("version"), top.get("items")
    if isinstance(version, bool) or version != SCHEMA_VERSION:
        raise ChecklistError(f"{where}: version must be {SCHEMA_VERSION}, got {version!r}")
    if not isinstance(raw, list):
        raise ChecklistError(f"{where}: items must be a list")
    items = tuple(_item(entry, n, where) for n, entry in enumerate(cast(list[object], raw), 1))
    ids = [i.id for i in items]
    if duplicate := next((i for i in ids if ids.count(i) > 1), None):
        raise ChecklistError(f"{where}: item {duplicate!r} is listed twice")
    return items


def _item(entry: object, n: int, where: str) -> Item:
    raw = _mapping(entry, f"{where}: item #{n}", ("id", "title", "trigger", "check", "evidence", "enforcement", "guard"))
    item_id = raw.get("id")
    at = f"{where}: item {item_id!r} (#{n})" if isinstance(item_id, str) else f"{where}: item #{n}"
    if not isinstance(item_id, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", item_id):
        raise ChecklistError(f"{at}: id must be kebab-case (lowercase letters, digits and '-'), got {item_id!r}")
    title = _text(raw.get("title"), f"{at}: title")
    if "\n" in title:
        raise ChecklistError(f"{at}: title must be one line")
    enforcement = raw.get("enforcement")
    if enforcement not in ENFORCEMENTS:
        raise ChecklistError(f"{at}: enforcement must be one of {', '.join(ENFORCEMENTS)}, got {enforcement!r}")
    guard, given = raw.get("guard"), raw.get("trigger")
    trigger = {} if given is None else _mapping(given, f"{at}: trigger", ("paths", "diff", "repos"))
    return Item(
        id=item_id,
        title=title,
        check=_text(raw.get("check"), f"{at}: check"),
        evidence=_strings(raw.get("evidence"), f"{at}: evidence", at_least=1),
        enforcement=enforcement,
        guard=None if guard is None else _text(guard, f"{at}: guard"),
        paths=tuple(
            _glob(g, f"{at}: trigger.paths[{k}]") for k, g in enumerate(_strings(trigger.get("paths"), f"{at}: trigger.paths"))
        ),
        diff=tuple(
            _regex(r, f"{at}: trigger.diff[{k}]") for k, r in enumerate(_strings(trigger.get("diff"), f"{at}: trigger.diff"))
        ),
        repos=_repos(_strings(trigger.get("repos"), f"{at}: trigger.repos"), f"{at}: trigger.repos"),
    )


def _mapping(value: object, where: str, allowed: tuple[str, ...]) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ChecklistError(f"{where}: expected a mapping with the keys {', '.join(allowed)}")
    table = cast(dict[str, object], value)
    if unknown := sorted(set(table) - set(allowed)):
        raise ChecklistError(f"{where}: unknown key(s) {', '.join(unknown)}; allowed: {', '.join(allowed)}")
    return table


def _text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ChecklistError(f"{where} must be a non-empty string (quote it if YAML reads it as another type), got {value!r}")
    return value.strip()


def _strings(value: object, where: str, at_least: int = 0) -> tuple[str, ...]:
    if value is None:
        value = []
    if not isinstance(value, list):
        raise ChecklistError(f"{where} must be a list of strings, got {value!r}")
    texts = tuple(_text(v, f"{where}[{k}]") for k, v in enumerate(cast(list[object], value)))
    if len(texts) < at_least:
        raise ChecklistError(f"{where} needs at least {at_least} entr{'y' if at_least == 1 else 'ies'}")
    return texts


def _regex(source: str, where: str) -> re.Pattern[str]:
    try:
        return re.compile(source)
    except re.error as e:
        raise ChecklistError(f"{where}: invalid regex {source!r}: {e}") from e


def _repos(repos: tuple[str, ...], where: str) -> tuple[str, ...]:
    if bad := next((r for r in repos if not re.fullmatch(r"[\w.-]+/[\w.-]+", r)), None):
        raise ChecklistError(f"{where}: {bad!r} is not 'owner/name'")
    return repos


def _glob(source: str, where: str) -> Glob:
    if source.startswith("/"):
        raise ChecklistError(f"{where}: {source!r} must be relative to the repository root, without a leading '/'")
    alternatives: list[tuple[re.Pattern[str], bool]] = []
    for pattern in _braces(source.removeprefix("./")):
        pattern += "**" if pattern.endswith("/") else ""  # `src/` means everything under it
        try:
            alternatives.append((re.compile(_glob_regex(pattern)), "/" not in pattern))
        except (re.error, ValueError) as e:
            raise ChecklistError(f"{where}: invalid glob {source!r}: {e}") from e
    return Glob(source, tuple(alternatives))


def _braces(pattern: str) -> list[str]:
    inner = re.search(r"\{([^{}]*)\}", pattern)
    if inner is None:
        return [pattern]
    head, tail = pattern[: inner.start()], pattern[inner.end() :]
    return [done for option in inner[1].split(",") for done in _braces(head + option + tail)]


def _glob_regex(pattern: str) -> str:
    segments = pattern.split("/")
    out: list[str] = []
    for n, segment in enumerate(segments):
        last = n == len(segments) - 1
        if segment == "**":
            out.append(".*" if last else "(?:[^/]+/)*")
        else:
            out.append(_segment_regex(segment) + ("" if last else "/"))
    return "".join(out)


def _segment_regex(segment: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(segment):
        c = segment[i]
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "\\" and i + 1 < len(segment):  # a backslash makes the next character literal: app/\[id\]/**
            i += 1
            out.append(re.escape(segment[i]))
        elif c == "[":
            negated = segment[i + 1 : i + 2] in ("!", "^")  # `[!x]` and `[^x]`, as in git's wildmatch
            start = i + (2 if negated else 1)
            end = segment.find("]", start + 1)  # a ']' right after the '[' or the '!' is a member, as in a shell
            if end == -1:
                raise ValueError("unterminated '[' (a literal bracket is written \\[)")
            members = segment[start:end].replace("\\", "\\\\").replace("[", "\\[")
            # `(?!/)`: a class never matches '/', not even as a negation or as a range that spans it
            out.append(f"(?!/)[{'^' if negated else ''}{members}]")
            i = end
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


# --- YAML subset -----------------------------------------------------------------------------------

_KEY = re.compile(r"([A-Za-z_][\w.-]*):(?:[ ]+(.*))?$")
_ESCAPES = {
    "0": "\0", "a": "\a", "b": "\b", "t": "\t", "\t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r", "e": "\x1b",
    " ": " ", '"': '"', "/": "/", "\\": "\\", "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029",
}  # fmt: skip
_HEX_ESCAPES = {"x": 2, "u": 4, "U": 8}


def _plain(text: str) -> object:
    if text in ("", "~", "null", "Null", "NULL"):
        return None
    if text in ("true", "True", "TRUE"):
        return True
    if text in ("false", "False", "FALSE"):
        return False
    return int(text) if re.fullmatch(r"[-+]?\d+", text) else text


def _comment_free(text: str) -> str:
    return re.split(r"\s#", text, maxsplit=1)[0].strip()


def _fold(lines: list[str]) -> str:
    """The text of a `>` block: a line break between two ordinary lines becomes a space, blank lines stay breaks."""
    text, previous, blanks = "", None, 0
    for line in lines:
        if not line:
            blanks += 1
            continue
        if previous is None:
            text = "\n" * blanks
        elif line[0] in " \t" or previous[0] in " \t":  # a more indented line keeps its line breaks
            text += "\n" * (blanks + 1)
        else:
            text += " " if not blanks else "\n" * blanks
        text, previous, blanks = text + line, line, 0
    return text


def read_yaml(text: str, where: str) -> object:
    """The value of a document in the YAML subset above; `where` names the file in error messages."""
    return _Yaml(text, where).load()


class _Yaml:
    def __init__(self, text: str, where: str) -> None:
        self.lines = re.split(r"\r\n|\r|\n", text.removeprefix("\ufeff"))
        self.where = where
        self.i = 0  # the next line to read

    def fail(self, message: str, line: int | None = None) -> NoReturn:
        raise ChecklistError(f"{self.where}:{(self.i if line is None else line) + 1}: {message}")

    def load(self) -> object:
        nxt = self.peek()
        if nxt and nxt[1] == "---":
            self.i += 1
            nxt = self.peek()
        if nxt is None:
            return None
        value = self.block(nxt[0], -1)
        if (extra := self.peek()) is not None:
            self.fail(f"unexpected {extra[1]!r}")
        return value

    def peek(self) -> tuple[int, str] | None:
        """The next line with content as (indent, text), skipping blank and comment lines; it is not consumed."""
        while self.i < len(self.lines):
            line = self.lines[self.i]
            text = line.lstrip(" ")
            if text.strip() and not text.startswith("#"):
                if text.startswith("\t"):
                    self.fail("tabs cannot indent YAML; use spaces")
                return len(line) - len(text), text.rstrip()
            self.i += 1
        return None

    def block(self, indent: int, parent: int) -> object:
        """The node that starts at the next line, indented `indent`, below a parent indented `parent`."""
        nxt = self.peek()
        assert nxt is not None
        text = nxt[1]
        if text == "-" or text.startswith("- "):
            return self.sequence(indent)
        if _KEY.match(text):
            return self.mapping(indent)
        return self.inline(text, parent)

    def mapping(self, indent: int) -> dict[str, object]:
        out: dict[str, object] = {}
        while (nxt := self.peek()) is not None and nxt[0] == indent:
            found = _KEY.match(nxt[1])
            if found is None:
                self.fail(f"expected 'key: value', found {nxt[1]!r}")
            key = found[1]
            if key in out:
                self.fail(f"duplicate key {key!r}")
            out[key] = self.value(indent, found[2] or "", compact=True)
        if nxt is not None and nxt[0] > indent:
            self.fail("unexpected indentation")
        return out

    def sequence(self, indent: int) -> list[object]:
        out: list[object] = []
        while (nxt := self.peek()) is not None and nxt[0] == indent and (nxt[1] == "-" or nxt[1].startswith("- ")):
            rest = nxt[1][1:].lstrip(" ")
            inner = indent + len(nxt[1]) - len(rest)  # where the item's own text starts
            if rest == "-" or rest.startswith("- ") or _KEY.match(rest):
                self.lines[self.i] = " " * inner + rest  # a block that starts on the dash line
                out.append(self.block(inner, indent))
            else:
                out.append(self.value(indent, rest, compact=False))
        if nxt is not None and nxt[0] > indent:
            self.fail("unexpected indentation")
        return out

    def value(self, parent: int, rest: str, compact: bool) -> object:
        """What follows `key:` or `- ` on the line at `self.i`, for a block indented `parent`."""
        rest = rest.strip()
        if rest and not rest.startswith("#"):
            return self.inline(rest, parent)
        self.i += 1
        nxt = self.peek()
        if nxt is None:
            return None
        if nxt[0] > parent:
            return self.block(nxt[0], parent)
        if compact and nxt[0] == parent and (nxt[1] == "-" or nxt[1].startswith("- ")):
            return self.sequence(parent)  # a list may sit at its key's indentation
        return None

    def inline(self, text: str, parent: int) -> object:
        """A scalar or flow list that starts with `text` on the line at `self.i`; consumes the lines it spans."""
        line = self.i
        self.i += 1
        first = text[0]
        if first in "|>":
            return self.block_scalar(text, parent, line)
        if first == "[":
            return self.flow(text, line)
        if first == "{":
            self.fail("flow mappings are not supported; write a block mapping", line)
        if first in "&*!%@`" or (first in "-?:" and text[1:2] in ("", " ")):
            self.fail(f"a value cannot start with {first!r}; put it in quotes", line)
        if first in "\"'":
            value, tail = self.quoted(text, line)
            if tail.strip() and not tail.lstrip().startswith("#"):
                self.fail(f"unexpected text after the closing quote: {tail.strip()!r}", line)
            return value
        parts = [_comment_free(text)]
        while self.i < len(self.lines):  # a plain value continues on the lines indented deeper than its parent
            raw = self.lines[self.i]
            more = raw.strip()
            if not more or more.startswith("#") or len(raw) - len(raw.lstrip(" ")) <= parent:
                break
            if _KEY.match(more):
                self.fail(f"{more!r} looks like a key inside a value: fix its indentation, or quote the value", self.i)
            parts.append(_comment_free(more))
            self.i += 1
        return _plain(" ".join(parts))

    def quoted(self, text: str, line: int) -> tuple[str, str]:
        """The string in the quotes that open `text`, and what follows the closing quote."""
        quote, i = text[0], 1
        out: list[str] = []
        while i < len(text):
            c = text[i]
            if c == quote:
                if quote == "'" and text[i + 1 : i + 2] == "'":
                    out.append("'")
                    i += 2
                    continue
                return "".join(out), text[i + 1 :]
            if c == "\\" and quote == '"':
                esc = text[i + 1 : i + 2]
                if esc in _ESCAPES:
                    out.append(_ESCAPES[esc])
                    i += 2
                    continue
                width = _HEX_ESCAPES.get(esc, 0)
                digits = text[i + 2 : i + 2 + width]
                if width and re.fullmatch(r"[0-9A-Fa-f]+", digits) and len(digits) == width and int(digits, 16) <= 0x10FFFF:
                    out.append(chr(int(digits, 16)))
                    i += 2 + width
                    continue
                self.fail(f"unsupported escape '\\{esc}' in a double-quoted string (a regex belongs in single quotes)", line)
            out.append(c)
            i += 1
        self.fail("a quoted string must end on the line where it starts", line)

    def flow(self, text: str, line: int) -> list[object]:
        """A `[a, 'b', "c"]` list that starts `text`, possibly continued on the next lines."""
        items: list[object] = []
        pos = 1

        def skip() -> None:  # whitespace, comments and line breaks; pulls the next line in when the text runs out
            nonlocal text, pos
            while True:
                if pos >= len(text):
                    if self.i >= len(self.lines):
                        self.fail("a '[' list is never closed", line)
                    text += "\n" + self.lines[self.i]
                    self.i += 1
                elif text[pos] in " \t\n":
                    pos += 1
                elif text[pos] == "#" and text[pos - 1] in " \t\n":
                    end = text.find("\n", pos)
                    pos = len(text) if end < 0 else end
                else:
                    return

        while True:
            skip()
            c = text[pos]
            if c == "]":
                break
            if c == ",":
                self.fail("empty entry in a list", line)
            if c in "[{":
                self.fail("nested lists and mappings are not supported", line)
            if c in "\"'":
                value, tail = self.quoted(text[pos:], line)
                pos = len(text) - len(tail)
            else:
                end = pos
                while end < len(text) and text[end] not in ",]\n" and not (text[end] == "#" and text[end - 1] in " \t"):
                    end += 1
                value, pos = _plain(text[pos:end].strip()), end
            items.append(value)
            skip()
            if text[pos] == ",":
                pos += 1
            elif text[pos] != "]":
                self.fail("expected ',' or ']' in a list", line)
        tail = text[pos + 1 :].strip()
        if tail and not tail.startswith("#"):
            self.fail(f"unexpected text after the list: {tail!r}", line)
        return items

    def block_scalar(self, header: str, parent: int, line: int) -> str:
        found = re.fullmatch(r"([|>])(-?)\s*(?:#.*)?", header)
        if found is None:
            self.fail(f"unsupported block scalar header {header!r}; use |, >, |- or >-", line)
        body: list[str] = []
        width: int | None = None
        while self.i < len(self.lines):
            raw = self.lines[self.i]
            if raw.strip():
                indent = len(raw) - len(raw.lstrip(" "))
                if width is None and indent > parent:
                    width = indent
                if width is None or indent < width:
                    break
                body.append(raw[width:].rstrip())
            else:
                body.append("")
            self.i += 1
        while body and not body[-1]:
            body.pop()
        text = "\n".join(body) if found[1] == "|" else _fold(body)
        broken = line + len(body) + 1 < len(self.lines)  # the last line is followed by a line break
        return text + ("\n" if body and broken and not found[2] else "")


# --- the change ------------------------------------------------------------------------------------

_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
_QUOTED = r'"(?:[^"\\]|\\.)*"'  # a name git quoted: no bare quote inside, a backslash escapes the next character
_QUOTED_NAMES = re.compile(f"{_QUOTED} ({_QUOTED})")


def _lines(text: str) -> list[str]:
    """The lines of `text`: a line feed, or a CR and a line feed, ends one; a lone CR, a form feed or U+2028 stays in it."""
    lines = re.split(r"\r?\n", text)
    if lines[-1] == "":  # the text ended with a line break, or is empty
        lines.pop()
    return lines


def _path(raw: str, prefixed: bool = True) -> str:
    """A path as a diff line spells it: quoted when odd, `a/` or `b/` in front on ---/+++ lines."""
    raw = raw.split("\t", 1)[0]  # git ends a path that contains spaces with a tab
    if len(raw) > 1 and raw[0] == raw[-1] == '"':  # C-style quoting: \t, \", \303\251 (the UTF-8 bytes, in octal)
        try:
            raw = bytes(raw[1:-1], "utf-8").decode("unicode_escape").encode("latin-1").decode("utf-8", "replace")
        except UnicodeError as e:  # git does not write this: the diff was edited by hand, or cut inside a path
            raise ChecklistError(f"cannot read the quoted path {raw}: {e}") from e
    return raw[2:] if prefixed and raw[:2] in ("a/", "b/") else raw


def _header_path(rest: str) -> str | None:
    """The path of `a/X b/X`, which is all a `diff --git` line holds unless the file was renamed or copied."""
    if rest.startswith('"'):  # git quotes a name with odd characters, each of the two on its own; the second is the file
        new = _QUOTED_NAMES.fullmatch(rest)  # no match: one name is quoted, the other not: a rename or copy, which names it
        return _path(new[1]) if new else None
    n = (len(rest) - 5) // 2
    if n > 0 and rest[:2] == "a/" and rest[2 + n : 5 + n] == " b/" and rest[2 : 2 + n] == rest[5 + n :]:
        return rest[2 : 2 + n]
    return None


def _opens_hunk(next_two: list[str]) -> bool:
    """A `--- old` line is a file header, not text, when `+++ new` and a hunk header follow it."""
    return len(next_two) == 2 and next_two[0].startswith("+++ ") and next_two[1].startswith("@@ ")


def parse_diff(text: str) -> Change:
    """Changed files and added lines of a git-style unified diff.

    A line is read only where the format has it: `rename to` and `copy to` in the header that follows `diff --git`, an `@@`
    line right after `+++` or another hunk. Any other text is skipped, so a commit message before a diff, or between the
    patches of a mailbox, can say anything.
    """
    paths: dict[str, None] = {}
    added: list[str] = []
    lines = _lines(text)
    old = new = 0  # lines the current hunk still has to give
    header: str | None = None  # from `diff --git` or `rename to`: the path, unless ---/+++ lines name it
    minus: str | None = None
    # "header": from `diff --git` to its --- line, where rename and copy lines are read. "hunks": from +++ on, where @@ is.
    where: Literal["text", "header", "hunks"] = "text"
    for k, line in enumerate(lines):
        if old > 0 or new > 0:
            if line.startswith("+"):
                added.append(line[1:])
                new -= 1
            elif line.startswith("-"):
                old -= 1
            elif not line.startswith("\\"):  # context: ' ', or an empty line whose space was trimmed
                old, new = old - 1, new - 1
        elif line.startswith("diff --git "):
            if header:
                paths[header] = None
            header, minus, where = _header_path(line[11:]), None, "header"
        elif where == "header" and line.startswith(("rename to ", "copy to ")):
            header = _path(line.split(" to ", 1)[1], prefixed=False)
        elif line.startswith("--- ") and _opens_hunk(lines[k + 1 : k + 3]):
            minus, where = _path(line[4:]), "text"
        elif line.startswith("+++ ") and minus is not None:
            plus = _path(line[4:])
            paths[minus if plus == "/dev/null" else plus] = None
            header = minus = None
            where = "hunks"
        elif where == "hunks" and (found := _HUNK.match(line)):
            old, new = (1 if n is None else int(n) for n in found.groups())
        elif (where == "hunks" and not line.startswith("\\")) or (where == "header" and not line):
            where = "text"  # the diff is over: a signature or the next mail follows (git's header lines are never blank)
    if header:
        paths[header] = None
    return Change(tuple(paths), tuple(added))


def _git(cwd: Path, *args: str) -> str:
    """Git's output as text, read as bytes first: text mode would turn a lone CR in a patch into a line break."""
    try:
        proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, check=False)
    except FileNotFoundError as e:
        raise ChecklistError("git is not installed") from e
    if proc.returncode != 0:
        said = (proc.stderr.strip() or proc.stdout.strip()).decode("utf-8", "replace")
        raise ChecklistError(f"`git {' '.join(args)}` failed: {said[-500:]}")
    return proc.stdout.decode("utf-8", "replace")


def git_change(base: str, cwd: Path) -> Change:
    """What the repository at `cwd` changes since it left `base`: commits, uncommitted edits and untracked files."""
    top = Path(_git(cwd, "rev-parse", "--show-toplevel").strip())
    try:
        fork = _git(top, "merge-base", base, "HEAD").strip()
    except ChecklistError as e:  # git says nothing when the two share no history, as in a shallow clone
        raise ChecklistError(f"{e}; is {base!r} a branch or commit of this repository that shares history with HEAD?") from e
    patch = _git(
        top, "-c", "core.quotepath=false", "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--find-renames",
        "--src-prefix=a/", "--dst-prefix=b/", "--unified=0", fork,
    )  # fmt: skip
    change = parse_diff(patch)
    paths, added = dict.fromkeys(change.paths), list(change.added)
    for name in filter(None, _git(top, "ls-files", "--others", "--exclude-standard", "-z").split("\0")):
        paths[name] = None
        file = top / name
        if file.is_file() and file.stat().st_size <= UNTRACKED_BYTES:
            data = file.read_bytes()
            if b"\0" not in data[:8000]:
                added += _lines(data.decode("utf-8", "replace"))
    return Change(tuple(paths), tuple(added))


def detect_repo(cwd: Path) -> str | None:
    """`owner/name` from the origin remote of the repository at `cwd`, or None when there is none to read."""
    try:
        url = _git(cwd, "remote", "get-url", "origin").strip()
    except ChecklistError:
        return None
    found = re.search(r"^(?:[\w+.-]+://[^/]+/|[\w.-]+@[\w.-]+:)([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", url)
    return f"{found[1]}/{found[2]}" if found else None


# --- matching and output ---------------------------------------------------------------------------


def match(items: Sequence[Item], change: Change, repo: str | None) -> list[Match]:
    """The items that apply to the change. With `repo` unknown, items restricted to some repositories are kept."""
    found: list[Match] = []
    for item in items:
        if item.repos and repo is not None and repo.lower() not in (r.lower() for r in item.repos):
            continue
        paths = tuple(p for p in change.paths if any(g.matches(p) for g in item.paths))
        diff = tuple(rx.pattern for rx in item.diff if any(rx.search(line) for line in change.added))
        if paths or diff:
            found.append(Match(item, paths, diff))
    return found


def _why(found: Match) -> str:
    shown = ", ".join(found.paths[:3]) + (f" (+{len(found.paths) - 3} more)" if len(found.paths) > 3 else "")
    return "; ".join([*([f"path {shown}"] if found.paths else []), *(f"diff `{rx}`" for rx in found.diff)])


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def render_md(found: Sequence[Match], change: Change, checked: int, repo: str | None) -> str:
    scope = f"{_count(len(change.paths), 'file')}, {_count(len(change.added), 'added line')}" + (f", repo {repo}" if repo else "")
    if not found:
        return f"No checklist item matches this change ({scope}; {checked} items checked)."
    lines = [f"{len(found)} of {checked} checklist items match this change ({scope}):", ""]
    for m in found:
        details = [f"evidence: {', '.join(m.item.evidence)}", f"matched: {_why(m)}"]
        if m.item.repos and repo is None:
            details.append(f"written for {', '.join(m.item.repos)}; the repository is unknown here")
        lines += [f"- [{m.item.id}] {' '.join(m.item.check.split())}", "  " + " · ".join(details)]
    return "\n".join(lines)


def render_json(found: Sequence[Match], change: Change, checked: int, repo: str | None) -> str:
    items = [
        {
            "id": m.item.id,
            "title": m.item.title,
            "check": m.item.check,
            "evidence": list(m.item.evidence),
            "enforcement": m.item.enforcement,
            "guard": m.item.guard,
            "repos": list(m.item.repos),
            "matched": {"paths": list(m.paths), "diff": list(m.diff)},
        }
        for m in found
    ]
    report = {"repo": repo, "files": len(change.paths), "added_lines": len(change.added), "checked": checked, "items": items}
    return json.dumps(report, indent=2)
