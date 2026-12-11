from __future__ import annotations

import dataclasses
import io
import json
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import write_profile

from agent_forge import checklist
from agent_forge.checklist import Change, ChecklistError, Item
from agent_forge.cli import Context, main

# The example of the shared contract, as written: a plain value holds ': ' and the comments trail the values.
CONTRACT_EXAMPLE = """\
version: 1
items:
  - id: kebab-case-unique
    title: one line
    trigger:               # the item applies when ANY path glob matches a changed file OR ANY diff regex matches an added line;
      paths: ["**/route.ts", "**/cron/**"]   # and, when repos is given, the repository (owner/name) is in it.
      diff: ['\\.limit\\(', 'toLocale\\w+\\(']   # an item with no paths and no diff never matches: principles stay in rules.md.
      repos: ["acme/shop"]     # optional
    check: Imperative, 1-3 sentences: what the reviewer verifies in the diff.
    evidence: ["acme/shop#465", "incident or PR reference"]   # at least one
    enforcement: prose      # prose | lint | test | hook: where it is enforced today
    guard: optional         # the lint rule / test / hook name when enforcement is not prose
"""


def one_item(**fields: str) -> str:
    """A checklist with one valid item; `fields` replace the lines of the item, keyed by field name ('' drops it)."""
    base = {
        "id": "id: some-item",
        "title": "title: A title",
        "trigger": "trigger:\n      paths: ['a/**']",
        "check": "check: Verify it.",
        "evidence": "evidence: ['acme/shop#1']",
        "enforcement": "enforcement: prose",
    }
    lines = [f"    {line}" for line in {**base, **fields}.values() if line]
    return "version: 1\nitems:\n  - " + "\n".join(lines).lstrip() + "\n"


def load_text(tmp_path: Path, text: str) -> tuple[Item, ...]:
    path = tmp_path / "checklist.yml"
    path.write_text(text, encoding="utf-8")
    return checklist.load(path)


def test_the_contract_example_loads(tmp_path: Path) -> None:
    (item,) = load_text(tmp_path, CONTRACT_EXAMPLE)

    assert item.id == "kebab-case-unique" and item.title == "one line"
    assert item.check == "Imperative, 1-3 sentences: what the reviewer verifies in the diff."
    assert [g.source for g in item.paths] == ["**/route.ts", "**/cron/**"]
    assert [rx.pattern for rx in item.diff] == [r"\.limit\(", r"toLocale\w+\("]
    assert item.repos == ("acme/shop",)
    assert item.evidence == ("acme/shop#465", "incident or PR reference")
    assert (item.enforcement, item.guard) == ("prose", "optional")


def test_items_written_with_blocks_and_lists(tmp_path: Path) -> None:
    text = """\
version: 1
items:
  - id: paginate-or-flag-truncation
    title: Every limit paginates or flags truncation
    trigger:
      paths:
        - "**/route.ts"
      diff:
        - '\\.limit\\('
    check: >-
      Every .limit() either paginates to the end
      or reads limit+1 and flags the truncation.
    evidence:
      - acme/shop#465
    enforcement: lint
    guard: no-unbounded-limit
  - id: principle
    title: A principle with no trigger
    check: Never matches.
    evidence: [acme/shop#1]
    enforcement: prose
"""
    first, second = load_text(tmp_path, text)

    assert first.check == "Every .limit() either paginates to the end or reads limit+1 and flags the truncation."
    assert (first.enforcement, first.guard, first.has_trigger) == ("lint", "no-unbounded-limit", True)
    assert (second.guard, second.paths, second.diff, second.repos, second.has_trigger) == (None, (), (), (), False)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("a: 1\nb: [x, 'y z', \"w\"]\n", {"a": 1, "b": ["x", "y z", "w"]}, id="flow-list"),
        pytest.param("a: [x,\n    'y',  # why\n  ]\nb: 2\n", {"a": ["x", "y"], "b": 2}, id="flow-list-over-lines"),
        pytest.param("a:\n- x\n- y: 1\n  z: 2\nb: 1\n", {"a": ["x", {"y": 1, "z": 2}], "b": 1}, id="sequence-at-key-indent"),
        pytest.param("- - a\n  - b\n-\n  - c\n", [["a", "b"], ["c"]], id="nested-sequences"),
        pytest.param("a: one\n  two\n  three\nb: 1\n", {"a": "one two three", "b": 1}, id="plain-over-lines"),
        pytest.param("a: >-\n  one\n  two\n\n  three\nb: 1\n", {"a": "one two\nthree", "b": 1}, id="folded-strip"),
        pytest.param("a: >\n  one\n    deep\n  two\n", {"a": "one\n  deep\ntwo\n"}, id="folded-keeps-indented-lines"),
        pytest.param("a: |\n  x\n   y\n\n  z\n\nb: 1\n", {"a": "x\n y\n\nz\n", "b": 1}, id="literal-clip"),
        pytest.param("a: |-\n  # kept\n  x\n", {"a": "# kept\nx"}, id="literal-keeps-hash"),
        pytest.param("a: |\n  x", {"a": "x"}, id="no-final-line-break"),
        pytest.param("a: 'it''s # x'\nb: \"t\\tq\\u00e9\\\"\"  # note\n", {"a": "it's # x", "b": 't\tqé"'}, id="quotes"),
        pytest.param("a: x # note\nb: x#y\nc: http://h/p#f\n", {"a": "x", "b": "x#y", "c": "http://h/p#f"}, id="comments"),
        pytest.param(
            "a: 12\nb: -3\nc: true\nd: ~\ne:\nf: 1.5\ng: 'true'\n",
            {"a": 12, "b": -3, "c": True, "d": None, "e": None, "f": "1.5", "g": "true"},
            id="types",
        ),
        pytest.param("---\n# c\na:   # c\n  b: 1\n\n  c: 2\n", {"a": {"b": 1, "c": 2}}, id="document-start-and-comments"),
        pytest.param("a: 1\r\nb:\r\n  - x\r\n", {"a": 1, "b": ["x"]}, id="crlf"),
        pytest.param("", None, id="empty"),
    ],
)  # fmt: skip
def test_yaml_subset_reads_like_yaml(text: str, expected: object) -> None:
    assert checklist.read_yaml(text, "t.yml") == expected


@pytest.mark.parametrize(
    ("text", "message"),
    [
        pytest.param("a:\n\tb: 1\n", "t.yml:2: tabs cannot indent", id="tab"),
        pytest.param("a: {b: 1}\n", "t.yml:1: flow mappings are not supported", id="flow-mapping"),
        pytest.param("a: [[x]]\n", "t.yml:1: nested lists and mappings are not supported", id="nested-list"),
        pytest.param("a: &x 1\n", "t.yml:1: a value cannot start with '&'", id="anchor"),
        pytest.param("a: - x\n", "t.yml:1: a value cannot start with '-'", id="dash-value"),
        pytest.param('a: "x\n  y"\n', "t.yml:1: a quoted string must end on the line where it starts", id="multiline-quote"),
        pytest.param('a: "\\d"\n', "t.yml:1: unsupported escape '\\d'", id="regex-in-double-quotes"),
        pytest.param("a: 'x' y\n", "t.yml:1: unexpected text after the closing quote", id="text-after-quote"),
        pytest.param("a: [x, y\n", "t.yml:1: a '[' list is never closed", id="open-list"),
        pytest.param("a: [x, , y]\n", "t.yml:1: empty entry in a list", id="empty-list-entry"),
        pytest.param("a: 1\na: 2\n", "t.yml:2: duplicate key 'a'", id="duplicate-key"),
        pytest.param("a:\n  b: 1\n   c: 2\n", "t.yml:3: 'c: 2' looks like a key inside a value", id="misindented-key"),
        pytest.param("a:\n  - x\n b: 1\n", "t.yml:3: unexpected indentation", id="dedent-between-levels"),
        pytest.param("a: 1\nstray\n", "t.yml:2: expected 'key: value', found 'stray'", id="stray-line"),
        pytest.param("a: |+\n  x\n", "t.yml:1: unsupported block scalar header '|+'", id="keep-chomping"),
        pytest.param("a: 1\n---\nb: 2\n", "t.yml:2: expected 'key: value', found '---'", id="second-document"),
    ],
)  # fmt: skip
def test_yaml_subset_refuses_the_rest_with_the_line(text: str, message: str) -> None:
    with pytest.raises(ChecklistError, match=re.escape(message)):
        checklist.read_yaml(text, "t.yml")


def trig(body: str) -> str:
    return f"trigger:\n      {body}"


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        pytest.param({"trigger": trig("diff: ['ok', '(x']")}, "(#1): trigger.diff[1]: invalid regex '(x'", id="regex"),
        pytest.param({"trigger": trig("paths: ['/abs/**']")}, "trigger.paths[0]: '/abs/**' must be relative", id="absolute-glob"),
        pytest.param({"trigger": trig("paths: ['[z-a]']")}, "trigger.paths[0]: invalid glob '[z-a]'", id="glob"),
        pytest.param({"trigger": trig("paths: ['src/[a-z']")}, "invalid glob 'src/[a-z': unterminated '['", id="glob-bracket"),
        pytest.param({"trigger": trig("path: ['a']")}, "item 'some-item' (#1): trigger: unknown key(s) path", id="trigger-typo"),
        pytest.param({"trigger": trig("diff: '\\.limit'")}, "trigger.diff must be a list of strings", id="regex-not-a-list"),
        pytest.param({"trigger": "trigger: []"}, "trigger: expected a mapping", id="trigger-not-a-mapping"),
        pytest.param({"trigger": trig("repos: [shop]")}, "trigger.repos: 'shop' is not 'owner/name'", id="repo-shape"),
        pytest.param({"evidence": "evidence: []"}, "item 'some-item' (#1): evidence needs at least 1 entry", id="no-evidence"),
        pytest.param({"evidence": ""}, "item 'some-item' (#1): evidence needs at least 1 entry", id="evidence-missing"),
        pytest.param({"enforcement": "enforcement: often"}, "enforcement must be one of prose, lint,", id="enforcement"),
        pytest.param({"check": "check: 42"}, "check must be a non-empty string", id="check-type"),
        pytest.param({"title": "title: ''"}, "title must be a non-empty string", id="title-empty"),
        pytest.param({"id": "id: Not_Kebab"}, "item 'Not_Kebab' (#1): id must be kebab-case", id="id"),
        pytest.param({"id": ""}, "item #1: id must be kebab-case", id="id-missing"),
        pytest.param({"extra": "extra: 1"}, "unknown key(s) extra", id="item-typo"),
    ],
)  # fmt: skip
def test_an_invalid_item_is_named_with_its_field(tmp_path: Path, fields: dict[str, str], message: str) -> None:
    with pytest.raises(ChecklistError) as raised:
        load_text(tmp_path, one_item(**fields))

    assert message in str(raised.value) and str(tmp_path / "checklist.yml") in str(raised.value)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        pytest.param(one_item().replace("version: 1", "version: 2"), "version must be 1, got 2", id="version"),
        pytest.param(one_item() + one_item().split("items:\n")[1], "item 'some-item' is listed twice", id="duplicate-id"),
        pytest.param("version: 1\nitems:\n  - just text\n", "item #1: expected a mapping", id="item-not-a-mapping"),
        pytest.param("version: 1\nitems: x\n", "items must be a list", id="items-not-a-list"),
        pytest.param("- a\n", "expected a mapping with the keys version, items", id="top-level-list"),
    ],
)
def test_an_invalid_checklist_says_why(tmp_path: Path, text: str, message: str) -> None:
    with pytest.raises(ChecklistError, match=re.escape(message)):
        load_text(tmp_path, text)


def test_a_missing_checklist_is_an_error_not_an_empty_one(tmp_path: Path) -> None:
    with pytest.raises(ChecklistError, match=r"checklist\.yml not found"):
        checklist.load(tmp_path / "checklist.yml")


@pytest.mark.parametrize(
    ("glob", "path", "matches"),
    [
        ("**/route.ts", "route.ts", True),
        ("**/route.ts", "apps/api/orders/route.ts", True),
        ("**/route.ts", "apps/api/orders/my-route.ts", False),
        ("**/cron/**", "apps/api/cron/job.ts", True),
        ("**/cron/**", "cron/a/b/job.ts", True),
        ("**/cron/**", "apps/crontab/job.ts", False),
        ("src/**/route.ts", "src/route.ts", True),
        ("src/**/route.ts", "src/a/b/route.ts", True),
        ("src/**/route.ts", "lib/src/a/route.ts", False),
        ("packages/*/src/**", "packages/ui/src/button.tsx", True),
        ("packages/*/src/**", "packages/ui/lib/src/button.tsx", False),
        ("src/*.ts", "src/a.ts", True),
        ("src/*.ts", "src/deep/a.ts", False),
        ("*.sql", "db/migrations/001.sql", True),  # no '/': the file name, at any depth
        ("*.sql", "db/migrations/001.sql.bak", False),
        ("*.{ts,tsx}", "web/app/page.tsx", True),
        ("*.{ts,tsx}", "web/app/page.js", False),
        ("{apps,libs}/*/index.ts", "libs/core/index.ts", True),
        ("{apps,libs}/*/index.ts", "tools/core/index.ts", False),
        ("db/migrations/", "db/migrations/001.sql", True),  # a trailing '/' means everything below
        ("file?.ts", "file1.ts", True),
        ("file?.ts", "file12.ts", False),
        ("v[0-9].md", "docs/v2.md", True),
        ("v[!0-9].md", "docs/v2.md", False),
        (".github/workflows/*.yml", ".github/workflows/ci.yml", True),
        ("./src/**", "src/a.ts", True),
        ("src/a.b", "src/aXb", False),  # '.' is a dot, not a wildcard
        ("app/[id]/route.ts", "app/i/route.ts", True),  # [id] is a character class, as in a shell
        ("app/[id]/route.ts", "app/[id]/route.ts", False),
        ("app/\\[id\\]/route.ts", "app/[id]/route.ts", True),  # a backslash makes the next character literal
        ("app/\\[id\\]/route.ts", "app/i/route.ts", False),
        ("src[!x]lib/**", "srcylib/a.ts", True),
        ("src[!x]lib/**", "srcxlib/a.ts", False),
        ("src[!x]lib/**", "src/lib/a.ts", False),  # a negated class does not match '/' either
        ("src[^x]lib/**", "srcylib/a.ts", True),  # `[^x]` negates too, as in git
        ("src[^x]lib/**", "src/lib/a.ts", False),
        ("x/a[.-9]b", "x/a1b", True),
        ("x/a[.-9]b", "x/a/b", False),  # the range from '.' to '9' spans '/', which no class matches
        ("a[]x]b/c", "a]b/c", True),  # a ']' first in the class is a member
        ("a[!]x]b/c", "ayb/c", True),
        ("a[!]x]b/c", "a]b/c", False),
        ("a[!]x]b/c", "a/b/c", False),
        ("a[^]x]b/c", "ayb/c", True),
        ("a[^]x]b/c", "a]b/c", False),
    ],
)
def test_path_globs(tmp_path: Path, glob: str, path: str, matches: bool) -> None:
    (item,) = load_text(tmp_path, one_item(trigger=f"trigger:\n      paths: [{json.dumps(glob)}]"))

    assert item.paths[0].matches(path) is matches


DIFF = """\
fix: something

- bullet in the message
--- a dash line in the message
+++ and a plus line, no hunk after them

diff --git a/apps/api/route.ts b/apps/api/route.ts
index 1111111..2222222 100644
--- a/apps/api/route.ts
+++ b/apps/api/route.ts
@@ -3,3 +3,4 @@ export async function GET() {
 const kept = 1;
-const gone = await db.find();
+const rows = await db.find().limit(50);
+++ looks like a header but is an added line
 const tail = 2;
@@ -20 +21 @@ other
-removed only
+replaced
\\ No newline at end of file
diff --git a/lib/new file.ts b/lib/new file.ts
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/lib/new file.ts\t
@@ -0,0 +1,2 @@
+export const x = 1;
+export const y = 2;
diff --git a/old/removed.ts b/old/removed.ts
deleted file mode 100644
index 4444444..0000000
--- a/old/removed.ts
+++ /dev/null
@@ -1,2 +0,0 @@
-gone
-gone too
diff --git a/src/before.ts b/src/after.ts
similarity index 88%
rename from src/before.ts
rename to src/after.ts
index 5555555..6666666 100644
--- a/src/before.ts
+++ b/src/after.ts
@@ -1 +1 @@
-old name
+new name
diff --git a/src/moved-as-is.ts b/dest/moved-as-is.ts
similarity index 100%
rename from src/moved-as-is.ts
rename to dest/moved-as-is.ts
diff --git a/bin/tool b/bin/tool
old mode 100644
new mode 100755
diff --git a/img/logo.png b/img/logo.png
index 7777777..8888888 100644
Binary files a/img/logo.png and b/img/logo.png differ
diff --git "a/caf\\303\\251.ts" "b/caf\\303\\251.ts"
index 9999999..aaaaaaa 100644
--- "a/caf\\303\\251.ts"
+++ "b/caf\\303\\251.ts"
@@ -1 +1 @@
-a
+b
"""


def test_a_diff_gives_changed_paths_and_added_lines() -> None:
    change = checklist.parse_diff(DIFF)

    assert change.paths == (
        "apps/api/route.ts",
        "lib/new file.ts",
        "old/removed.ts",
        "src/after.ts",
        "dest/moved-as-is.ts",
        "bin/tool",
        "img/logo.png",
        "café.ts",
    )
    assert change.added == (
        "const rows = await db.find().limit(50);",
        "++ looks like a header but is an added line",
        "replaced",
        "export const x = 1;",
        "export const y = 2;",
        "new name",
        "b",
    )


def test_a_diff_without_git_headers_or_with_crlf_is_read_too() -> None:
    plain = "--- old/a.txt\t2026-01-01\n+++ new/a.txt\t2026-01-02\n@@ -1 +1 @@\r\n-x\r\n+y\r\n"

    assert checklist.parse_diff(plain) == Change(("new/a.txt",), ("y",))


def test_text_that_is_not_a_diff_has_no_files() -> None:
    lookalike = "--- a dash line\n+++ a plus line, and no hunk after them\n- bullet\n+ bullet\n"

    assert checklist.parse_diff("just a commit message\n" + lookalike) == Change((), ())


def test_a_hunk_with_more_lines_than_its_header_says_does_not_swallow_the_next_file() -> None:
    edited = (
        "--- a/first.ts\n+++ b/first.ts\n@@ -1,2 +1,1 @@\n-line1\n-line2\n context\n"
        "diff --git a/second.ts b/second.ts\n--- a/second.ts\n+++ b/second.ts\n@@ -1 +1 @@\n-old\n+added\n"
    )

    assert checklist.parse_diff(edited) == Change(("first.ts", "second.ts"), ("added",))


MAILBOX = """\
From 1111111111111111111111111111111111111111 Mon Sep 17 00:00:00 2001
From: A U Thor <a@example.com>
Subject: [PATCH 1/3] feat: clipboard

copy to clipboard now works
rename to the new name
@@ -1 +1 @@
+a message line that looks added

---
 bin/tool    | 0
 src/copy.ts | 0
 2 files changed, 0 insertions(+), 0 deletions(-)

diff --git a/src/orig.ts b/src/copy.ts
similarity index 100%
copy from src/orig.ts
copy to src/copy.ts
diff --git a/bin/tool b/bin/tool
old mode 100644
new mode 100755
@@ -1 +1 @@
+a mode change has no hunk
--\x20
2.39.0

From 2222222222222222222222222222222222222222 Mon Sep 17 00:00:00 2001
From: A U Thor <a@example.com>
Subject: [PATCH 2/3] fix: clipboard again

copy to clipboard works again
rename to something else
@@ -5 +5 @@
+another message line that looks added

---
 app/clip.ts | 2 +-

diff --git a/app/clip.ts b/app/clip.ts
index 1111111..2222222 100644
--- a/app/clip.ts
+++ b/app/clip.ts
@@ -1 +1 @@
-old
+new
--\x20
2.39.0

From 3333333333333333333333333333333333333333 Mon Sep 17 00:00:00 2001
From: A U Thor <a@example.com>
Subject: [PATCH 3/3] fix: and again

copy to clipboard works once more
@@ -9 +9 @@
+a third message line that looks added

---
 app/second.ts | 2 +-

diff --git a/app/second.ts b/app/second.ts
index 3333333..4444444 100644
--- a/app/second.ts
+++ b/app/second.ts
@@ -2 +2 @@
-x
+y
--\x20
2.39.0

"""


def test_a_message_is_not_read_as_diff_lines_before_a_diff_or_between_the_patches_of_a_mailbox() -> None:
    change = checklist.parse_diff(MAILBOX)

    # `copy to` and `rename to` count in a file's header only, `@@` after a `+++` line or a hunk only. Message 2 follows a
    # header with no ---/+++ lines (where a blank line ends the header), message 3 follows a hunk (where other text ends it).
    assert change.paths == ("src/copy.ts", "bin/tool", "app/clip.ts", "app/second.ts")
    assert change.added == ("new", "y")


def test_a_quoted_diff_git_line_names_a_file_that_has_no_other_line_to_name_it() -> None:
    # As git writes them: both names quoted, \" and \\ escaped, UTF-8 as octal; a rename quotes only the name that needs it.
    quoted = (
        'diff --git "a/caf\\303\\251/\\303\\274n\\303\\257.png" "b/caf\\303\\251/\\303\\274n\\303\\257.png"\n'
        "new file mode 100644\n"
        'Binary files /dev/null and "b/caf\\303\\251/\\303\\274n\\303\\257.png" differ\n'
        'diff --git "a/say \\"hi\\".txt" "b/say \\"hi\\".txt"\n'
        "new file mode 100644\n"
        'diff --git "a/back\\\\slash.txt" "b/back\\\\slash.txt"\n'
        "old mode 100644\n"
        "new mode 100755\n"
        "diff --git a/my file.bin b/my file.bin\n"
        "new file mode 100644\n"
        'diff --git a/keep.txt "b/caf\\303\\251.ts"\n'
        "similarity index 100%\n"
        "rename from keep.txt\n"
        'rename to "caf\\303\\251.ts"\n'
        'diff --git "a/caf\\303\\251.js" b/cafe.js\n'
        "similarity index 100%\n"
        'rename from "caf\\303\\251.js"\n'
        "rename to cafe.js\n"
        'diff --git "a/caf\\303\\251.css" "b/caf\\303\\251e.css"\n'
        "similarity index 100%\n"
        'rename from "caf\\303\\251.css"\n'
        'rename to "caf\\303\\251e.css"\n'
        'diff --git "a/caf\\303\\251.bin" "b/caf\\303\\251e.bin"\n'  # as `git diff --no-index` writes two files: no rename line
        'Binary files "a/caf\\303\\251.bin" and "b/caf\\303\\251e.bin" differ\n'
    )

    assert checklist.parse_diff(quoted).paths == (
        *["café/ünï.png", 'say "hi".txt', "back\\slash.txt", "my file.bin"],
        *["café.ts", "cafe.js", "cafée.css", "cafée.bin"],
    )


@pytest.mark.parametrize(
    "diff",
    [
        pytest.param('diff --git "a/x\\u12" "b/x\\u12"\nnew file mode 100644\n', id="diff-git-line"),
        pytest.param('--- "a/x\\u1234"\n+++ "b/x\\u1234"\n@@ -1 +1 @@\n-a\n+b\n', id="file-header"),
        pytest.param('diff --git a/x "b/y"\nrename to "y\\u12"\n', id="rename-to"),
    ],
)
def test_a_quoted_path_git_could_not_have_written_is_an_error_not_a_traceback(diff: str) -> None:
    with pytest.raises(ChecklistError, match="cannot read the quoted path"):
        checklist.parse_diff(diff)


@pytest.fixture
def rule(tmp_path: Path) -> Callable[..., Item]:
    def make(item_id: str, paths: list[str] | None = None, diff: list[str] | None = None, repos: list[str] | None = None) -> Item:
        given = (("paths", paths), ("diff", diff), ("repos", repos))
        trigger = "".join(f"\n      {key}: {json.dumps(value)}" for key, value in given if value is not None)
        return load_text(tmp_path, one_item(id=f"id: {item_id}", trigger=f"trigger:{trigger}" if trigger else ""))[0]

    return make


CHANGE = Change(("apps/api/route.ts", "README.md"), ("const rows = db.find().limit(50);", "await save(order)"))


def matched(items: list[Item], repo: str | None = "acme/shop") -> dict[str, checklist.Match]:
    return {m.item.id: m for m in checklist.match(items, CHANGE, repo)}


def test_a_path_glob_or_a_diff_regex_selects_an_item(rule: Callable[..., Item]) -> None:
    found = matched(
        [
            rule("by-path", paths=["**/route.ts", "docs/**"]),
            rule("by-diff", diff=[r"\.limit\(\d+\)", "never-appears"]),
            rule("by-both", paths=["**/*.ts"], diff=[r"await save\("]),
            rule("neither", paths=["docs/**"], diff=["nowhere"]),
        ]
    )

    assert sorted(found) == ["by-both", "by-diff", "by-path"]
    assert (found["by-path"].paths, found["by-path"].diff) == (("apps/api/route.ts",), ())
    assert (found["by-diff"].paths, found["by-diff"].diff) == ((), (r"\.limit\(\d+\)",))
    assert (found["by-both"].paths, found["by-both"].diff) == (("apps/api/route.ts",), (r"await save\(",))


def test_an_item_with_no_trigger_never_matches(rule: Callable[..., Item]) -> None:
    assert matched([rule("principle"), rule("also-empty", paths=[], diff=[])]) == {}


def test_a_regex_looks_at_one_added_line_at_a_time(rule: Callable[..., Item]) -> None:
    change = Change(("a.ts",), ("first half", "second half"))
    items = [rule("across-lines", diff=["first half\\nsecond"]), rule("each-line", diff=["^second"])]

    assert [m.item.id for m in checklist.match(items, change, None)] == ["each-line"]


def test_a_removed_or_context_line_does_not_trigger_a_diff_regex(rule: Callable[..., Item]) -> None:
    change = checklist.parse_diff(
        "--- a/x.ts\n+++ b/x.ts\n@@ -1,2 +1,2 @@\n context toLocaleString(\n-removed toLocaleDateString(\n+added fine\n"
    )
    items = [rule("tz", diff=[r"toLocale\w+\("]), rule("added", diff=["added fine"])]

    assert [m.item.id for m in checklist.match(items, change, None)] == ["added"]


def test_repos_restrict_an_item_to_the_repositories_it_names(rule: Callable[..., Item]) -> None:
    items = [rule("here", paths=["**/*.ts"], repos=["Acme/Shop"]), rule("elsewhere", paths=["**/*.ts"], repos=["acme/other"])]

    assert sorted(matched(items, "acme/shop")) == ["here"]  # owner/name is not case sensitive
    assert sorted(matched(items, None)) == ["elsewhere", "here"]  # unknown repository: kept, and said so in the output


# --- git ----------------------------------------------------------------------------------------


@pytest.fixture
def hermetic_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for key, value in {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "HOME": str(tmp_path / "nohome")}.items():
        monkeypatch.setenv(key, value)


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.invalid", "-c", "commit.gpgsign=false", *args],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return proc.stdout


def put(repo: Path, name: str, text: str | bytes) -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode())


@pytest.fixture
def repo(tmp_path: Path, hermetic_git: None) -> Path:
    """On branch `work`, forked from `main`, which moved on afterwards."""
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    put(root, "app/keep.ts", "export const keep = 1;\n")
    put(root, "app/edit.ts", "one\ntwo\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "base")
    git(root, "switch", "-qc", "work")
    put(root, "app/edit.ts", "one\ntwo changed\nthree\n")
    put(root, "app/route.ts", "export const rows = db.find().limit(5);\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "work")
    git(root, "switch", "-q", "main")
    put(root, "app/only-on-main.ts", "after the fork\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "main moved on")
    git(root, "switch", "-q", "work")
    return root


def test_git_change_is_the_branch_since_the_fork_with_uncommitted_and_untracked_files(repo: Path) -> None:
    put(repo, "app/keep.ts", "export const keep = 2;\n")  # uncommitted edit
    put(repo, "notes/todo.md", "first\nsecond\n")  # untracked
    put(repo, "notes/blob.bin", b"\0binary")  # untracked and binary: its path only
    put(repo, "ignored.log", "x\n")
    put(repo, ".gitignore", "*.log\n")

    change = checklist.git_change("main", repo / "app")  # from a subdirectory: paths stay relative to the root

    assert sorted(change.paths) == [".gitignore", "app/edit.ts", "app/keep.ts", "app/route.ts", "notes/blob.bin", "notes/todo.md"]
    assert sorted(change.added) == sorted(
        ["two changed", "three", "export const rows = db.find().limit(5);", "export const keep = 2;", "first", "second", "*.log"]
    )  # nothing from app/only-on-main.ts: it came after the fork


def test_git_change_reads_the_diff_whatever_the_users_git_config_says(repo: Path) -> None:
    for key, value in {
        "diff.noprefix": "true",
        "diff.mnemonicPrefix": "true",
        "core.quotepath": "true",
        "color.ui": "always",
    }.items():
        git(repo, "config", key, value)
    put(repo, "a/x.ts", "dir named a\n")  # with prefixes dropped, this would read as `x.ts`
    put(repo, "café/ünï.bin", b"\0binary")  # a binary file has no ---/+++ lines: only its `diff --git` line names it
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "paths git spells oddly")

    change = checklist.git_change("main", repo)

    assert sorted(change.paths) == ["a/x.ts", "app/edit.ts", "app/route.ts", "café/ünï.bin"]
    assert "dir named a" in change.added


def test_git_change_keeps_a_lone_cr_and_other_separators_inside_their_line(repo: Path) -> None:
    put(
        repo, "app/keep.ts", b"export const keep = 1;\none\rCR\nawait fetch(url)\n"
    )  # tracked and edited: git prints the CR as is
    put(repo, "notes/odd.txt", b"u1\rCR\nu2\x0cFF\nu3\xe2\x80\xa8LS\nu4\r\nu5\n")  # untracked: CR, form feed, U+2028, CR LF
    put(repo, "notes/odd\rname.txt", b"in a name with a CR\n")  # `ls-files -z` lists it as is

    change = checklist.git_change("main", repo)

    assert "notes/odd\rname.txt" in change.paths
    assert sorted(change.added) == sorted(
        [
            *["two changed", "three", "export const rows = db.find().limit(5);"],  # the branch's own commit
            *["one\rCR", "await fetch(url)"],
            *["u1\rCR", "u2\x0cFF", "u3\u2028LS", "u4", "u5"],  # a CR LF ends a line and leaves no CR behind
            "in a name with a CR",
        ]
    )


def test_a_mailbox_made_by_git_is_read_for_its_diffs_and_not_its_messages(repo: Path) -> None:
    message = "feat: x\n\ncopy to clipboard now works\nrename to the new name\n@@ -1 +1 @@\n+a message line that looks added\n"
    git(repo, "mv", "app/edit.ts", "app/renamed.ts")  # a rename with no change: a header and nothing else
    put(repo, "img/logo.png", b"\x89PNG\0\0binary")  # a binary file: a header and nothing else
    put(repo, "app/keep.ts", "export const keep = 1;\nexport const keep2 = 2;\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    put(repo, "app/route.ts", "export const rows = db.find().limit(5);\nexport const more = 1;\n")
    git(repo, "commit", "-qam", message)

    change = checklist.parse_diff(git(repo, "format-patch", "--stdout", "HEAD~2"))

    assert sorted(change.paths) == ["app/keep.ts", "app/renamed.ts", "app/route.ts", "img/logo.png"]
    assert sorted(change.added) == ["export const keep2 = 2;", "export const more = 1;"]


def test_a_diff_quoted_by_git_still_names_every_file(repo: Path) -> None:
    put(repo, "café/ünï.png", b"\x89PNG\0\0bin")  # binary: a header and nothing else
    put(repo, 'say "hi".txt', b"")  # empty: a header and nothing else
    put(repo, "tab\there.bin", b"\0bin")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "odd names")

    change = checklist.parse_diff(git(repo, "diff", "HEAD~1", "HEAD"))  # git's default: odd names are quoted

    assert sorted(change.paths) == ["café/ünï.png", 'say "hi".txt', "tab\there.bin"]


def test_git_change_names_a_binary_file_whose_quoted_name_keeps_its_utf8_as_it_is(repo: Path) -> None:
    # `git_change` reads UTF-8 raw (core.quotepath=false), but a quote and a tab still make git quote the name
    put(repo, 'café "q"\tx.bin', b"\0bin")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a name git quotes around raw UTF-8")

    assert 'café "q"\tx.bin' in checklist.git_change("main", repo).paths


def test_git_change_with_an_unknown_base_says_what_git_said(repo: Path) -> None:
    with pytest.raises(ChecklistError, match=r"merge-base.*no-such-branch"):
        checklist.git_change("no-such-branch", repo)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:acme/shop.git", "acme/shop"),
        ("https://github.com/acme/shop.git", "acme/shop"),
        ("https://github.com/acme/shop", "acme/shop"),
        ("https://x-access-token:abc@github.com/acme/shop.git/", "acme/shop"),
        ("ssh://git@github.com:22/acme/shop.git", "acme/shop"),
        ("https://github.com/acme/my.repo-2", "acme/my.repo-2"),
        ("/srv/local/shop", None),  # a path is not a GitHub repository
    ],
)
def test_the_repository_comes_from_the_origin_remote(repo: Path, url: str, expected: str | None) -> None:
    git(repo, "remote", "add", "origin", url)

    assert checklist.detect_repo(repo) == expected


def test_without_an_origin_remote_the_repository_is_unknown(repo: Path, tmp_path: Path) -> None:
    assert checklist.detect_repo(repo) is None
    assert checklist.detect_repo(tmp_path) is None  # not a repository at all


# --- the command --------------------------------------------------------------------------------

CHECKLIST = """\
version: 1
items:
  - id: paginate
    title: Limits paginate
    trigger:
      paths: ["**/route.ts"]
      diff: ['\\.limit\\(']
    check: Every .limit() paginates to the end or flags the truncation.
    evidence: ["acme/shop#465", "acme/shop#1522"]
    enforcement: prose
  - id: shop-only
    title: Shop rule
    trigger:
      paths: ["app/**"]
      repos: ["acme/shop"]
    check: Use the shop service.
    evidence: ["acme/shop#2"]
    enforcement: test
    guard: shop-service.test.ts
  - id: elsewhere
    title: Rule for another repository
    trigger:
      paths: ["app/**"]
      repos: ["acme/other"]
    check: Not for the shop.
    evidence: ["acme/other#3"]
    enforcement: prose
  - id: never
    title: Never
    check: A principle.
    evidence: ["acme/shop#4"]
    enforcement: prose
"""


@pytest.fixture
def profile(home: Path) -> Path:
    return write_profile(home / ".config/forge/profile", {"checklist.yml": CHECKLIST})


@pytest.fixture
def fetch_profile(home: Path) -> Path:
    """A profile whose one item fires on an added line `await fetch(`."""
    text = one_item(id="id: fetches", trigger=trig("diff: ['await fetch\\(']"))
    return write_profile(home / ".config/forge/profile", {"checklist.yml": text})


def run(ctx: tuple[Context, list[str]], *argv: str, cwd: Path | None = None) -> tuple[int, str]:
    """Runs forge with `cwd` as its working directory (the home, which is no repository, by default)."""
    context, out = ctx
    out.clear()
    code = main(list(argv), dataclasses.replace(context, cwd=cwd or context.home))
    return code, "\n".join(out)


def stdin_of(monkeypatch: pytest.MonkeyPatch, raw: bytes) -> None:
    """Makes `raw` what forge finds on stdin: a text wrapper over the bytes, as a pipe gives it."""
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8"))


def test_match_prints_the_checklist_for_a_diff_file(profile: Path, tmp_path: Path, ctx: tuple[Context, list[str]]) -> None:
    diff = tmp_path / "change.diff"
    diff.write_text(DIFF, encoding="utf-8")

    code, text = run(ctx, "checklist", "match", "--diff", str(diff), "--repo", "acme/shop")

    assert code == 0
    assert text == (
        "1 of 4 checklist items match this change (8 files, 7 added lines, repo acme/shop):\n\n"
        "- [paginate] Every .limit() paginates to the end or flags the truncation.\n"
        "  evidence: acme/shop#465, acme/shop#1522 · matched: path apps/api/route.ts; diff `\\.limit\\(`"
    )


def test_match_says_when_the_repository_is_unknown(profile: Path, tmp_path: Path, ctx: tuple[Context, list[str]]) -> None:
    diff = tmp_path / "change.diff"
    diff.write_text("--- a/app/x.ts\n+++ b/app/x.ts\n@@ -1 +1 @@\n-a\n+b\n", encoding="utf-8")

    code, text = run(ctx, "checklist", "match", "--diff", str(diff))

    assert code == 0
    assert text.splitlines()[0] == "2 of 4 checklist items match this change (1 file, 1 added line):"
    assert (
        "- [shop-only] Use the shop service.\n"
        "  evidence: acme/shop#2 · matched: path app/x.ts · written for acme/shop; the repository is unknown here"
    ) in text
    assert "[elsewhere]" in text and "[never]" not in text


def test_match_json_from_stdin(profile: Path, ctx: tuple[Context, list[str]], monkeypatch: pytest.MonkeyPatch) -> None:
    stdin_of(monkeypatch, DIFF.encode())

    code, text = run(ctx, "checklist", "match", "--diff", "-", "--format", "json", "--repo", "acme/shop")

    report = json.loads(text)
    assert code == 0
    assert (report["repo"], report["files"], report["added_lines"], report["checked"]) == ("acme/shop", 8, 7, 4)
    (item,) = report["items"]
    assert item["id"] == "paginate" and item["enforcement"] == "prose" and item["guard"] is None
    assert item["matched"] == {"paths": ["apps/api/route.ts"], "diff": ["\\.limit\\("]}


DIFFS_AS_BYTES = {  # two added lines each: the second is the one the item looks for
    "lone-cr": b"--- a/x.ts\n+++ b/x.ts\n@@ -0,0 +1,2 @@\n+one\rCR\n+await fetch(url)\n",
    "crlf-line-ends": b"--- a/x.ts\r\n+++ b/x.ts\r\n@@ -0,0 +1,2 @@\r\n+one\r\n+await fetch(url)\r\n",
    "not-utf-8": b"--- a/x.ts\n+++ b/x.ts\n@@ -0,0 +1,2 @@\n+caf\xe9 \xff\xfe\n+await fetch(url)\n",
}


@pytest.mark.parametrize("raw", DIFFS_AS_BYTES.values(), ids=DIFFS_AS_BYTES)
@pytest.mark.parametrize("source", ["file", "stdin"])
def test_match_reads_a_diff_as_bytes(
    fetch_profile: Path, tmp_path: Path, ctx: tuple[Context, list[str]], monkeypatch: pytest.MonkeyPatch, source: str, raw: bytes
) -> None:
    name = "-"
    if source == "stdin":
        stdin_of(monkeypatch, raw)
    else:
        name = str(tmp_path / "change.diff")
        (tmp_path / "change.diff").write_bytes(raw)

    code, text = run(ctx, "checklist", "match", "--diff", name, "--format", "json")

    report = json.loads(text)
    assert code == 0
    assert (report["files"], report["added_lines"]) == (
        1,
        2,
    )  # a lone CR does not end a line, a stray byte does not stop the read
    assert [item["id"] for item in report["items"]] == ["fetches"]


def test_match_base_reads_the_repository_it_runs_in(profile: Path, repo: Path, ctx: tuple[Context, list[str]]) -> None:
    git(repo, "remote", "add", "origin", "git@github.com:acme/shop.git")

    code, text = run(ctx, "checklist", "match", "--base", "main", cwd=repo)

    assert code == 0
    assert text.splitlines()[0] == "2 of 4 checklist items match this change (2 files, 3 added lines, repo acme/shop):"
    assert "[paginate]" in text and "[shop-only]" in text and "[elsewhere]" not in text


def test_match_refuses_a_diff_with_a_quoted_path_it_cannot_read(
    tmp_path: Path, profile: Path, ctx: tuple[Context, list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "bad.diff").write_text('diff --git "a/x\\u12" "b/x\\u12"\nnew file mode 100644\n', encoding="utf-8")

    assert run(ctx, "checklist", "match", "--diff", str(tmp_path / "bad.diff"))[0] == 2
    assert "forge: error: cannot read the quoted path" in capsys.readouterr().err


def test_match_refuses_an_empty_change(profile: Path, tmp_path: Path, repo: Path, ctx: tuple[Context, list[str]]) -> None:
    (tmp_path / "empty.diff").write_text("not a diff\n", encoding="utf-8")

    assert run(ctx, "checklist", "match", "--diff", str(tmp_path / "empty.diff"))[0] == 2
    assert run(ctx, "checklist", "match", "--base", "work", cwd=repo)[0] == 2  # nothing changed since `work` itself


def test_match_without_a_checklist_or_with_a_broken_one_fails(
    home: Path, tmp_path: Path, ctx: tuple[Context, list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    diff = tmp_path / "change.diff"
    diff.write_text(DIFF, encoding="utf-8")
    profile_dir = write_profile(home / ".config/forge/profile", {})

    assert run(ctx, "checklist", "match", "--diff", str(diff))[0] == 2
    assert "checklist.yml not found" in capsys.readouterr().err

    (profile_dir / "checklist.yml").write_text(one_item(trigger="trigger:\n      diff: ['(']"), encoding="utf-8")
    assert run(ctx, "checklist", "match", "--diff", str(diff))[0] == 2
    assert "item 'some-item' (#1): trigger.diff[0]: invalid regex '('" in capsys.readouterr().err


def test_match_needs_one_source_and_a_well_formed_repository(
    profile: Path, ctx: tuple[Context, list[str]], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        run(ctx, "checklist", "match")
    assert "one of the arguments --diff --base is required" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        run(ctx, "checklist", "match", "--diff", "x", "--repo", "not-a-repo")
    assert "expected owner/name" in capsys.readouterr().err


def test_doctor_reports_the_checklist(home: Path, ctx: tuple[Context, list[str]]) -> None:
    context, out = ctx
    main(["init"], context)
    main(["sync"], context)
    checklist_file = home / ".config/forge/profile/checklist.yml"

    out.clear()
    assert main(["doctor"], context) == 0
    assert "  checklist   none" in out

    checklist_file.write_text(CHECKLIST, encoding="utf-8")
    out.clear()
    assert main(["doctor"], context) == 0
    assert "  checklist   4 items" in out
    assert "  warning: no trigger, so it never matches: never" in out

    checklist_file.write_text(one_item(trigger="trigger:\n      diff: ['(']"), encoding="utf-8")
    out.clear()
    assert main(["doctor"], context) == 1
    assert any(line.startswith("  checklist   INVALID: ") and "item 'some-item' (#1)" in line for line in out)
