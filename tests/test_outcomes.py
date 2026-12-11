"""`forge outcomes` against a fake GitHub: `gh` is simulated, the git repositories are real ones built in a temp directory."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

import pytest
from conftest import FORGE, FakeHarnesses, write_profile

from agent_forge import outcomes
from agent_forge.cli import Context, main
from agent_forge.outcomes import Attribution, Done, Intro, Origin, OutcomesError, Pull

ACCOUNTS = ("me", "sasha")  # the profile's accounts; each has a gh login whose token reads `token-<account>`
Json = dict[str, object]
Files = Mapping[str, str | bytes | None]  # a commit's files by path: text, bytes, or None to delete


def listed(number: int, title: str, merged_at: str, author: str, base_repo: str, merge_commit: str | None = None) -> Json:
    """One merged PR as `commits/<sha>/pulls` lists it: `base.repo` is the repository the PR was opened in."""
    return {
        "number": number,
        "title": title,
        "merged_at": merged_at,
        "user": {"login": author},
        "base": {"repo": {"full_name": base_repo}},
        **({} if merge_commit is None else {"merge_commit_sha": merge_commit}),
    }


@dataclass(frozen=True)
class FakePull:
    author: str
    repo: str
    number: int
    title: str
    merged_at: str  # UTC, as GitHub prints it
    sha: str
    additions: int
    deletions: int

    def node(self) -> Json:
        repository, commit = {"nameWithOwner": self.repo}, {"oid": self.sha}
        return {
            "number": self.number,
            "title": self.title,
            "mergedAt": self.merged_at,
            "additions": self.additions,
            "deletions": self.deletions,
            "repository": repository,
            "mergeCommit": commit,
        }


class World:
    """GitHub in a temp directory: bare repositories that https://github.com/ URLs lead to, and a fake `gh`."""

    page = 2  # search results per page, small so that every run pages

    def __init__(self, root: Path) -> None:
        self.root = root
        self.hub = root / "hub"
        config = root / "gitconfig"
        config.write_text(
            f'[url "{self.hub}/"]\n\tinsteadOf = https://github.com/\n[user]\n\tname = t\n\temail = t@example.com\n'
            "[init]\n\tdefaultBranch = main\n[diff]\n\tnoprefix = true\n[color]\n\tui = always\n",  # as a user may have set them
            encoding="utf-8",
        )
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(root / "home"),
            "GIT_CONFIG_GLOBAL": str(config),
            "GIT_CONFIG_NOSYSTEM": "1",
            "LC_ALL": "C",  # git's messages, as the tests read them
        }
        self.pulls: list[FakePull] = []  # what the search returns
        self.commit_pulls: dict[tuple[str, str], list[Json]] = {}  # (repo, commit) -> the PRs GitHub lists for it
        self.failures: list[Done] = []  # answers to the next `gh api` calls, before the normal ones
        self.issue_count: int | None = None  # what the search claims to have found
        self.queries: list[tuple[str, str, str]] = []  # (author, first day, last day) of each search, first page only
        self.pages = 0
        self.rest_calls: list[tuple[str, str]] = []
        self.git_calls: list[list[str]] = []
        self.clone_tokens: list[str] = []
        self.sleeps: list[float] = []
        self.drop: set[str] = set()  # fields to leave out of every search result

    # --- real git ---------------------------------------------------------------------------------

    def git(self, cwd: Path, *args: str) -> str:
        done = subprocess.run(["git", *args], cwd=cwd, env=self.env, capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def repo(self, name: str, where: str = "dev") -> Path:
        """A new repository on the fake GitHub, and a developer's clone of it under `where`."""
        remote = self.hub / f"{name}.git"
        remote.parent.mkdir(parents=True, exist_ok=True)
        self.git(self.root, "init", "--quiet", "--bare", str(remote))
        clone = self.root / where / name
        clone.parent.mkdir(parents=True, exist_ok=True)
        self.git(self.root, "clone", "--quiet", f"https://github.com/{name}.git", str(clone))
        return clone

    def write(self, clone: Path, files: Files) -> None:
        """Writes the files (None deletes) and stages everything."""
        for name, content in files.items():
            path = clone / name
            if content is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content, encoding="utf-8")
        self.git(clone, "add", "--all")

    def commit(self, clone: Path, message: str, files: Files, branch: str = "main") -> str:
        """Writes the files (None deletes), commits and pushes to `branch` of the fake GitHub; the commit's sha."""
        self.write(clone, files)
        self.git(clone, "commit", "--quiet", "--message", message)
        self.git(clone, "push", "--quiet", "origin", f"HEAD:{branch}")
        return self.git(clone, "rev-parse", "HEAD")

    def merge(self, clone: Path, message: str, *steps: Files) -> str:
        """A PR merged with a merge commit: one commit per step on a branch, `merge --no-ff` into main, pushed.

        Returns the merge commit's sha, the one GitHub names as the PR's `mergeCommit`.
        """
        self.git(clone, "checkout", "--quiet", "-b", "topic")
        for number, files in enumerate(steps, 1):
            self.write(clone, files)
            self.git(clone, "commit", "--quiet", "--message", f"{message} ({number}/{len(steps)})")
        self.git(clone, "checkout", "--quiet", "main")
        self.git(clone, "merge", "--quiet", "--no-ff", "--message", message, "topic")
        self.git(clone, "branch", "--quiet", "--delete", "--force", "topic")
        self.git(clone, "push", "--quiet", "origin", "HEAD:main")
        return self.git(clone, "rev-parse", "HEAD")

    # --- the fake GitHub ----------------------------------------------------------------------------

    def pull(
        self,
        author: str,
        repo: str,
        number: int,
        title: str,
        merged_at: str,
        sha: str | None = None,
        stat: tuple[int, int] | None = None,
    ) -> None:
        """A merged PR the search returns.

        Its line counts are what GitHub counts for a PR that is exactly the commit `sha`: the commit's diff against its first
        parent. `stat` overrides them, for a PR that GitHub counts differently from the commit it names: a rebase merge, which
        names the last of the PR's commits, or a merge commit whose branch already had part of the PR.
        """
        sha = sha or f"{number:040x}"
        added, deleted = stat or self.counts(repo, sha)
        self.pulls.append(FakePull(author, repo, number, title, merged_at, sha, added, deleted))

    def counts(self, repo: str, sha: str) -> tuple[int, int]:
        """Lines a commit of the fake GitHub adds and deletes against its first parent; (0, 0) for a commit no repository has."""
        argv = ["git", "-C", str(self.hub / f"{repo}.git"), "diff", "--numstat", "--find-renames", f"{sha}^1", sha]
        done = subprocess.run(argv, env=self.env, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            return 0, 0
        rows = [line.split("\t")[:2] for line in done.stdout.splitlines()]
        return sum(int(a) for a, _ in rows if a != "-"), sum(int(d) for _, d in rows if d != "-")

    def answer(self, repo: str, sha: str, pr: tuple[int, str, str, str] | None = None, base_repo: str | None = None) -> None:
        """What `commits/<sha>/pulls` lists: one merged PR (number, title, merged_at, author) of `base_repo`, by default
        `repo` itself, or none for a direct push."""
        self.commit_pulls[(repo, sha)] = [listed(*pr, base_repo or repo)] if pr else []

    def spawn(self, argv: Sequence[str], env: Mapping[str, str], timeout: float) -> Done:
        if argv[0] == "git":
            self.git_calls.append(list(argv))
            if "clone" in argv:
                self.clone_tokens.append(env.get("GH_TOKEN", ""))
            done = subprocess.run(list(argv), env=dict(env), capture_output=True, text=True, check=False)
            return Done(done.returncode, done.stdout, done.stderr)
        assert argv[0] == "gh", argv
        match list(argv[1:]):
            case ["auth", "token", "-u", account]:
                return (
                    Done(0, f"token-{account}\n", "")
                    if account in ACCOUNTS
                    else Done(1, "", f"no oauth token found for {account}")
                )
            case ["api", *args]:
                return self.failures.pop(0) if self.failures else self.api(args, env["GH_TOKEN"])
            case _:
                raise AssertionError(f"unexpected gh call {list(argv)}")

    def api(self, args: list[str], token: str) -> Done:
        if args[0] == "graphql":
            fields = {key: value for key, _, value in (a.partition("=") for a in args[1:] if a != "-f")}
            return self.search(fields["q"], fields.get("c"), token)
        match = re.fullmatch(r"repos/(\S+)/commits/([0-9a-f]{40})/pulls\?per_page=100", args[0])
        assert match, args
        repo, sha = match.groups()
        assert token in {f"token-{p.author}" for p in self.pulls if p.repo == repo}, "asked as an account with no PR in the repo"
        self.rest_calls.append((repo, sha))
        found = self.commit_pulls.get((repo, sha))
        if found is None:
            return Done(1, '{"message":"Not Found","status":"404"}', "gh: Not Found (HTTP 404)")
        return Done(0, json.dumps(found), "")

    def search(self, query: str, cursor: str | None, token: str) -> Done:
        match = re.fullmatch(r"author:(\S+) is:pr is:merged merged:(\d{4}-\d\d-\d\d)\.\.(\d{4}-\d\d-\d\d)", query)
        assert match, query
        author, first, last = match.groups()
        assert token == f"token-{author}"
        self.pages += 1
        if cursor is None:
            self.queries.append((author, first, last))
        hits = [p for p in self.pulls if p.author == author and first <= p.merged_at[:10] <= last]  # UTC days, both included
        start = int(cursor or 0)
        nodes = [{k: v for k, v in p.node().items() if k not in self.drop} for p in hits[start : start + self.page]]
        end = start + len(nodes)
        page = {"hasNextPage": end < len(hits), "endCursor": str(end)}
        count = len(hits) if self.issue_count is None else self.issue_count
        return Done(0, json.dumps({"data": {"search": {"issueCount": count, "pageInfo": page, "nodes": nodes}}}), "")

    def host(self) -> outcomes.Host:
        return outcomes.Host(self.spawn, self.env, self.sleeps.append, lambda _: None)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def forge(
    world: World, home: Path, *args: str, clones: Sequence[str] = (), accounts: Sequence[str] = ACCOUNTS
) -> tuple[int, str]:
    """`forge outcomes` with a profile listing the accounts and clones: (exit code, what it printed)."""
    toml = f"version = 1\n[outcomes]\naccounts = {json.dumps(list(accounts))}\nclones = {json.dumps(list(clones))}\n"
    write_profile(home / ".config/forge/profile", {"forge.toml": toml + 'timezone = "Europe/Paris"\n'})
    lines: list[str] = []
    fake = FakeHarnesses()
    ctx = Context(world.env, home, fake.run, fake.has_cli, lines.append, FORGE, spawn=world.spawn, sleep=world.sleeps.append)
    return main(["outcomes", *args], ctx), "\n".join(lines)


def report(world: World, home: Path, *args: str, clones: Sequence[str] = ()) -> tuple[int, Json]:
    code, text = forge(world, home, "--format", "json", *args, clones=clones)
    return code, cast(Json, json.loads(text))


def numbered(prefix: str, changes: Mapping[int, str] | None = None) -> str:
    """Ten lines `prefix1` to `prefix10`, some replaced by number."""
    return "".join(f"{(changes or {}).get(i, f'{prefix}{i}')}\n" for i in range(1, 11))


def build_app(world: World) -> dict[str, str]:
    """acme/app: one commit per PR. Returns the commits by name."""
    app = world.repo("acme/app")
    app_ts = {9: "a9-direct"}
    commits = {"base": world.commit(app, "feat: base", {"src/app.ts": numbered("a"), "README.md": "docs\n"})}
    commits["direct"] = world.commit(app, "wip", {"src/app.ts": numbered("a", app_ts)})  # pushed without a PR
    commits["parser"] = world.commit(app, "feat: parser", {"src/parse.ts": numbered("p")})
    commits["lexer"] = world.commit(app, "feat: lexer", {"src/lex.ts": numbered("l")})
    commits["fix-lexer"] = world.commit(app, "fix: lexer crash", {"src/lex.ts": numbered("l", {4: "l4-fixed", 5: "l5-fixed"})})
    app_ts[5] = "a5-fixed"
    parse_ts = {2: "p2-fixed", 3: "p3-fixed"}
    commits["fix-parser"] = world.commit(
        app, "fix: parser crash", {"src/parse.ts": numbered("p", parse_ts), "src/app.ts": numbered("a", app_ts)}
    )
    app_ts[6] = "a6-fixed"
    commits["fix-default"] = world.commit(app, "fix: wrong default", {"src/app.ts": numbered("a", app_ts)})
    app_ts[9] = "a9-fixed"
    commits["fix-direct"] = world.commit(app, "Fix: direct push line", {"src/app.ts": numbered("a", app_ts)})
    commits["fix-docs"] = world.commit(app, "fix: docs", {"README.md": "docs v2\n"})
    guarded = numbered("p", parse_ts).splitlines(keepends=True)
    guarded.insert(7, "guard\n")  # between p7 and p8: a hunk that only inserts
    commits["fix-guard"] = world.commit(app, "fix: guard", {"src/parse.ts": "".join(guarded)})
    commits["later"] = world.commit(app, "feat: later", {"src/later.ts": "later\n"})
    commits["revert"] = world.commit(app, "Revert feat: later", {"src/later.ts": None})
    return commits


def build_world(world: World) -> dict[str, str]:
    """Window 2026-01-12 to 2026-01-25 in Europe/Paris (UTC+1): two weeks, three repos, every attribution status."""
    commits = build_app(world)
    pulls = [
        (3, "feat: lexer", "2026-01-13T09:00:00Z", "lexer"),
        (4, "fix: lexer crash", "2026-01-14T09:00:00Z", "fix-lexer"),
        (5, "fix: parser crash", "2026-01-15T09:00:00Z", "fix-parser"),
        (6, "fix: wrong default", "2026-01-16T09:00:00Z", "fix-default"),
        (7, "Fix: direct push line", "2026-01-19T09:00:00Z", "fix-direct"),
        (8, "fix: docs", "2026-01-20T09:00:00Z", "fix-docs"),
        (9, "fix: guard", "2026-01-21T09:00:00Z", "fix-guard"),
        (10, "feat: later", "2026-01-22T09:00:00Z", "later"),
        (11, 'Revert "feat: later"', "2026-01-23T09:00:00Z", "revert"),
        (2, "feat: parser", "2026-01-05T10:00:00Z", "parser"),  # before the window: the search never returns it
    ]
    for number, title, merged_at, name in pulls:
        world.pull("me", "acme/app", number, title, merged_at, commits[name])
    world.pull("me", "acme/app", 20, "chore: before", "2026-01-11T22:59:59Z")  # Sunday 23:59:59 in Paris: out
    world.pull("me", "acme/app", 21, "chore: first second", "2026-01-11T23:00:00Z")  # Monday 00:00:00: in
    world.pull("me", "acme/app", 22, "chore: last second", "2026-01-25T22:59:59Z")  # Sunday 23:59:59: in
    world.pull("me", "acme/app", 23, "chore: after", "2026-01-25T23:00:00Z")  # Monday 00:00:00: out
    world.answer("acme/app", commits["base"], (1, "feat: base", "2025-12-01T10:00:00Z", "alice"))
    world.answer("acme/app", commits["direct"])
    world.answer("acme/app", commits["parser"], (2, "feat: parser", "2026-01-05T10:00:00Z", "me"))

    lib = world.repo("acme/lib", where="scratch")  # the profile lists no clone of it: forge keeps its own
    first = world.commit(lib, "feat: lib", {"lib.ts": numbered("x")})
    fix = world.commit(lib, "fix: lib bug", {"lib.ts": numbered("x", {3: "x3-fixed", 4: "x4-fixed"})})
    world.pull("sasha", "acme/lib", 1, "feat: lib", "2026-01-14T10:00:00Z", first)
    world.pull("sasha", "acme/lib", 2, "fix: lib bug", "2026-01-20T10:00:00Z", fix)
    world.pull("me", "acme/gone", 1, "fix: gone", "2026-01-21T10:00:00Z")  # no repository behind it
    return commits


def table(data: Json, key: str, label: str) -> dict[str, Json]:
    return {str(row[label]): row for row in cast(list[Json], data[key])}


def attribution(row: Json) -> dict[str, int]:
    return {status: n for status, n in cast(dict[str, int], row["attribution"]).items() if n}


def outline(fix: Json) -> tuple[object, object, object, object]:
    """(status, introducing PR number, share of the blamed lines, hunks blamed)"""
    intro = cast(Json | None, fix["introduced_by"])
    return fix["status"], None if intro is None else intro["number"], fix["share"], fix["ranges"]


def local(world: World) -> list[str]:
    return [str(world.root / "dev/*/*")]


def bare_pull(repo: str, number: int, title: str, merged_at: datetime, merge_commit: str) -> Pull:
    """A PR for code under test that never reads its line counts."""
    return Pull(repo, number, title, merged_at, merge_commit, additions=0, deletions=0, account="me")


def test_weeks_repos_and_every_attribution_status(world: World, home: Path) -> None:
    commits = build_world(world)

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-25", clones=local(world))

    assert code == 1  # acme/gone could not be attributed: the report says so and the exit code too
    assert data["notes"] == []
    assert data["window"] == {"since": "2026-01-12", "until": "2026-01-25", "timezone": "Europe/Paris"}
    assert data["accounts"] == list(ACCOUNTS)
    totals = cast(Json, data["totals"])
    assert (totals["merged"], totals["fixes"], totals["fix_share"], totals["reverts"]) == (14, 8, 0.5714, 1)
    assert attribution(totals) == {"ok": 4, "intro-other-author": 1, "intro-direct-push": 1, "no-old-lines": 1, "no-clone": 1}
    weeks = table(data, "weeks", "week")
    assert list(weeks) == ["2026-W03", "2026-W04"]
    assert (weeks["2026-W03"]["merged"], weeks["2026-W03"]["fixes"], weeks["2026-W03"]["fix_share"]) == (6, 3, 0.5)
    assert attribution(weeks["2026-W03"]) == {"ok": 2, "intro-other-author": 1}
    assert (weeks["2026-W04"]["merged"], weeks["2026-W04"]["fixes"], weeks["2026-W04"]["reverts"]) == (8, 5, 1)
    assert attribution(weeks["2026-W04"]) == {"ok": 2, "intro-direct-push": 1, "no-old-lines": 1, "no-clone": 1}
    repos = table(data, "repos", "repo")
    assert [(r, repos[r]["merged"], repos[r]["fixes"]) for r in repos] == [
        ("acme/app", 11, 6),
        ("acme/lib", 2, 1),
        ("acme/gone", 1, 1),
    ]
    assert repos["acme/app"]["reverts"] == 1

    fixes = {(f["repo"], f["number"]): f for f in cast(list[Json], data["fixes"])}
    assert {k: outline(f) for k, f in fixes.items()} == {
        ("acme/app", 4): ("ok", 3, 1.0, 1),  # the suspect is PR 3's merge commit, known from the search
        ("acme/app", 5): ("ok", 2, 0.67, 2),  # 2 lines of PR 2, 1 of PR 1; PR 2 is outside the window: GitHub says who merged it
        ("acme/app", 6): ("intro-other-author", 1, 1.0, 1),
        ("acme/app", 7): ("intro-direct-push", None, 1.0, 1),
        ("acme/app", 8): ("no-old-lines", None, None, None),  # README only
        ("acme/app", 9): ("ok", 2, 1.0, 1),  # a pure insertion: its two neighbours share the blame
        ("acme/lib", 2): ("ok", 1, 1.0, 1),
        ("acme/gone", 1): ("no-clone", None, None, None),
    }
    assert fixes[("acme/app", 4)]["days_to_fix"] == 1
    assert fixes[("acme/app", 5)]["days_to_fix"] == 9
    assert fixes[("acme/app", 4)]["commit"] == commits["lexer"]
    assert fixes[("acme/app", 5)]["week"] == "2026-W03"

    # Half-month searches over the window plus a day each side, one set per account; every query paged to its end.
    assert world.queries == [
        (a, f, last) for a in ACCOUNTS for f, last in (("2026-01-10", "2026-01-15"), ("2026-01-16", "2026-01-26"))
    ]
    assert world.pages > len(world.queries)
    # One GitHub lookup per suspect commit that is not a PR of the window, however many fixes blame it.
    assert sorted(world.rest_calls) == sorted(("acme/app", commits[name]) for name in ("base", "direct", "parser"))
    # The local clone of acme/app was reused; acme/lib got a bare clone, made as its own account.
    assert (home / ".local/state/forge/outcomes/repos/acme__lib.git/HEAD").is_file()
    assert world.clone_tokens == [
        "token-me",
        "token-sasha",
    ]  # acme/gone (refused) then acme/lib, each as the account that merged there


def test_a_repo_that_cannot_be_cloned_is_listed_and_never_counted_as_zero(world: World, home: Path) -> None:
    world.pull("me", "acme/gone", 1, "feat: something", "2026-01-13T09:00:00Z")
    world.pull("me", "acme/gone", 2, "fix: something", "2026-01-14T09:00:00Z")

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-18")

    assert code == 1
    gone = table(data, "repos", "repo")["acme/gone"]
    assert (gone["merged"], gone["fixes"], attribution(gone)) == (2, 1, {"no-clone": 1})
    (entry,) = cast(list[Json], data["unavailable"])
    assert (entry["repo"], entry["fixes"]) == ("acme/gone", 1)
    assert str(entry["reason"]).startswith("no-clone: git clone of acme/gone failed: fatal: ")  # git's own words are kept
    text = forge(world, home, "--since", "2026-01-12", "--until", "2026-01-18")[1]
    assert "## Not attributed: a gap, not a zero" in text and "- acme/gone: 1 fix(es). no-clone:" in text


def test_markdown_tables(world: World, home: Path) -> None:
    build_world(world)

    code, text = forge(world, home, "--since", "2026-01-12", "--until", "2026-01-25", clones=local(world))

    assert code == 1
    lines = text.splitlines()
    assert lines[0] == "# Outcomes 2026-01-12 to 2026-01-25 (Europe/Paris)"
    assert "| all | 14 | 8 | 57.1% | 1 | 4 | 1 | 1 | 1 | 1 |" in lines
    assert "| 2026-W03 (2026-01-12) | 6 | 3 | 50.0% | 0 | 2 | 1 | 0 | 0 | 0 |" in lines
    assert "| 2026-W04 (2026-01-19) | 8 | 5 | 62.5% | 1 | 2 | 0 | 1 | 1 | 1 |" in lines
    assert "| acme/app | 11 | 6 | 54.5% | 1 | 3 | 1 | 1 | 1 | 0 |" in lines


def test_a_stale_local_clone_is_fetched_once_and_a_complete_one_never(world: World, home: Path) -> None:
    app = world.repo("acme/app")
    world.commit(app, "feat: base", {"src/a.ts": numbered("a")})
    feature = world.commit(app, "feat: a", {"src/b.ts": numbered("b")})
    world.git(world.root, "clone", "--quiet", "https://github.com/acme/app.git", str(world.root / "stale/acme/app"))
    fix = world.commit(app, "fix: b", {"src/b.ts": numbered("b", {2: "b2-fixed"})})  # the stale clone has not seen it
    world.pull("me", "acme/app", 1, "feat: a", "2026-01-13T09:00:00Z", feature)
    world.pull("me", "acme/app", 2, "fix: b", "2026-01-14T09:00:00Z", fix)

    def fetches() -> list[list[str]]:
        return [c for c in world.git_calls if "fetch" in c]

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-18", clones=[str(world.root / "stale/*/*")])

    assert code == 0
    assert attribution(cast(Json, data["totals"])) == {"ok": 1}
    assert len(fetches()) == 1 and str(world.root / "stale/acme/app") in fetches()[0]
    report(world, home, "--since", "2026-01-12", "--until", "2026-01-18", clones=[str(world.root / "stale/*/*")])
    assert len(fetches()) == 1
    assert not (home / ".local/state/forge/outcomes").exists()  # a local clone was used: nothing cloned


def shallow_history(world: World, depth: int) -> Path:
    """acme/app: PR 1 writes a.ts, PR 2 adds b.ts, PR 3 fixes a line of a.ts that PR 1 wrote. Returns a shallow clone of it.

    Depth 2 ends the history at PR 2's commit: git blames the line on that boundary, not on PR 1. Depth 1 lacks the fix's parent.
    """
    app = world.repo("acme/app")
    base = world.commit(app, "feat: base", {"src/a.ts": numbered("a")})
    other = world.commit(app, "feat: other", {"src/b.ts": numbered("b")})
    fix = world.commit(app, "fix: a", {"src/a.ts": numbered("a", {2: "a2-fixed"})})
    world.pull("me", "acme/app", 1, "feat: base", "2026-01-13T09:00:00Z", base)
    world.pull("me", "acme/app", 2, "feat: other", "2026-01-14T09:00:00Z", other)
    world.pull("me", "acme/app", 3, "fix: a", "2026-01-15T09:00:00Z", fix)
    shallow = world.root / "shallow/acme/app"
    world.git(world.root, "clone", "--quiet", "--depth", str(depth), f"file://{world.hub}/acme/app.git", str(shallow))
    world.git(shallow, "remote", "set-url", "origin", "https://github.com/acme/app.git")
    assert world.git(shallow, "rev-parse", "--is-shallow-repository") == "true"
    return shallow


def shallow_note(shallow: Path, used: Path) -> str:
    return f"acme/app: not blamed in {shallow}, a shallow clone (blame would stop at its boundary); blamed in {used} instead"


@pytest.mark.parametrize("depth", [1, 2])
def test_a_shallow_clone_is_not_blamed_in_forge_keeps_its_own_and_says_so(world: World, home: Path, depth: int) -> None:
    shallow = shallow_history(world, depth)
    own = home / ".local/state/forge/outcomes/repos/acme__app.git"
    args = ("--since", "2026-01-12", "--until", "2026-01-18")
    listed = [str(world.root / "shallow/*/*")]

    code, data = report(world, home, *args, clones=listed)

    assert code == 0
    assert [outline(f) for f in cast(list[Json], data["fixes"])] == [("ok", 1, 1.0, 1)]  # a depth-2 clone would name PR 2
    assert (own / "HEAD").is_file()
    assert data["notes"] == [shallow_note(shallow, own)]
    assert f"## Notes\n\n- {shallow_note(shallow, own)}" in forge(world, home, *args, clones=listed)[1]


def test_a_full_clone_listed_after_a_shallow_one_is_the_one_used(world: World, home: Path) -> None:
    shallow = shallow_history(world, 2)

    code, data = report(
        world, home, "--since", "2026-01-12", "--until", "2026-01-18", clones=[str(world.root / "shallow/*/*"), *local(world)]
    )

    assert code == 0
    assert [outline(f) for f in cast(list[Json], data["fixes"])] == [("ok", 1, 1.0, 1)]
    assert data["notes"] == [shallow_note(shallow, world.root / "dev/acme/app")]
    assert not (home / ".local/state/forge/outcomes").exists()  # nothing cloned: the developer's full clone served


def test_a_shallow_clone_listed_after_a_full_one_is_left_alone(world: World, home: Path) -> None:
    shallow_history(world, 2)

    code, data = report(
        world, home, "--since", "2026-01-12", "--until", "2026-01-18", clones=[*local(world), str(world.root / "shallow/*/*")]
    )

    assert code == 0 and data["notes"] == []  # the first usable clone won: nothing was passed over


def test_a_shallow_clone_in_forges_own_directory_is_refused(world: World, home: Path) -> None:
    shallow_history(world, 2)
    own = home / ".local/state/forge/outcomes/repos/acme__app.git"
    own.parent.mkdir(parents=True)
    world.git(world.root, "clone", "--quiet", "--bare", "--depth", "2", f"file://{world.hub}/acme/app.git", str(own))

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-18")

    assert code == 1
    (entry,) = cast(list[Json], data["unavailable"])
    assert entry["reason"] == f"no-clone: {own} is a shallow clone: remove it, and forge clones acme/app in full"


def test_a_fix_commit_missing_even_after_the_fetch_is_reported(world: World, home: Path) -> None:
    world.repo("acme/app")
    world.pull("me", "acme/app", 1, "fix: ghost", "2026-01-14T09:00:00Z", "9" * 40)

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-18", clones=local(world))

    assert code == 1
    (fix,) = cast(list[Json], data["fixes"])
    assert fix["status"] == "commit-missing" and "even after a fetch" in str(fix["detail"])


def test_a_lookup_github_refuses_is_a_failed_fix_not_a_dropped_one(world: World, home: Path) -> None:
    commits = build_world(world)
    del world.commit_pulls[("acme/app", commits["direct"])]  # GitHub now answers 404 for it

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-25", clones=local(world))

    assert code == 1
    fixes = {f["number"]: f for f in cast(list[Json], data["fixes"]) if f["repo"] == "acme/app"}
    assert (
        fixes[7]["status"] == "lookup-failed"
        and "HTTP 404" in str(fixes[7]["detail"])
        and fixes[7]["commit"] == commits["direct"]
    )
    assert fixes[4]["status"] == "ok"  # the rest is unharmed
    assert world.sleeps == []  # a 404 will not change: no retry
    assert {u["repo"] for u in cast(list[Json], data["unavailable"])} == {"acme/app", "acme/gone"}


def fork_history(world: World) -> str:
    """acme/fork: its first commit reached it from the repository it was forked from; PR 2 of the fork fixes a line of it.

    Returns the first commit, the suspect GitHub is asked about.
    """
    repo = world.repo("acme/fork")
    base = world.commit(repo, "feat: x", {"src/x.ts": numbered("x")})
    fix = world.commit(repo, "fix: x", {"src/x.ts": numbered("x", {2: "x2-fixed"})})
    world.pull("me", "acme/fork", 2, "fix: x", "2026-01-15T09:00:00Z", fix)
    return base


def test_a_pr_of_the_parent_repository_is_not_the_introducing_pr_of_a_fork(world: World, home: Path) -> None:
    base = fork_history(world)
    # GitHub lists the parent's PR 2, which brought the commit; the fork's own PR 2 is the fix.
    world.answer("acme/fork", base, (2, "feat: x", "2026-01-05T10:00:00Z", "me"), base_repo="acme/upstream")

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-18", clones=local(world))

    assert code == 0
    assert [outline(f) for f in cast(list[Json], data["fixes"])] == [("intro-direct-push", None, 1.0, 1)]


def test_the_pr_of_the_fork_wins_over_an_earlier_one_of_its_parent(world: World, home: Path) -> None:
    base = fork_history(world)
    world.commit_pulls[("acme/fork", base)] = [
        listed(9, "feat: x upstream", "2026-01-05T10:00:00Z", "me", "acme/upstream"),
        listed(1, "feat: x", "2026-01-10T10:00:00Z", "me", "Acme/Fork"),  # the name's case is GitHub's, not ours
    ]

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-18", clones=local(world))

    assert code == 0
    assert [outline(f) for f in cast(list[Json], data["fixes"])] == [("ok", 1, 1.0, 1)]


def test_a_listed_pr_without_its_base_repository_is_a_failed_lookup(world: World, home: Path) -> None:
    base = fork_history(world)
    unsaid: Json = {"number": 1, "title": "feat: x", "merged_at": "2026-01-10T10:00:00Z", "user": {"login": "me"}}
    world.commit_pulls[("acme/fork", base)] = [unsaid]

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-18", clones=local(world))

    assert code == 1
    (fix,) = cast(list[Json], data["fixes"])
    assert fix["status"] == "lookup-failed" and "expected an object" in str(fix["detail"])


def test_a_fetch_that_fails_leaves_the_fixes_missing_their_commit_with_git_error(world: World, home: Path) -> None:
    world.repo("acme/app")
    world.pull("me", "acme/app", 1, "fix: x", "2026-01-14T09:00:00Z", "9" * 40)
    shutil.rmtree(world.hub / "acme/app.git")  # the remote is gone

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-18", clones=local(world))

    assert code == 1
    (fix,) = cast(list[Json], data["fixes"])
    start = f"the parent of 9999999999 is not in {world.root / 'dev/acme/app'}, and git fetch failed: fatal: "
    assert fix["status"] == "commit-missing" and str(fix["detail"]).startswith(start)
    assert "\n" not in str(fix["detail"])  # one line, whatever git wrote


def test_a_fetch_that_fails_costs_only_the_fixes_whose_commit_is_missing(world: World, home: Path) -> None:
    app = world.repo("acme/app")
    world.commit(app, "feat: base", {"src/a.ts": numbered("a")})
    feature = world.commit(app, "feat: b", {"src/b.ts": numbered("b")})
    served = world.commit(app, "fix: b", {"src/b.ts": numbered("b", {2: "b2-fixed"})})
    stale = world.root / "stale/acme/app"
    world.git(world.root, "clone", "--quiet", "https://github.com/acme/app.git", str(stale))
    lacking = world.commit(app, "fix: a", {"src/a.ts": numbered("a", {3: "a3-fixed"})})  # pushed after the stale clone
    world.pull("me", "acme/app", 1, "feat: b", "2026-01-13T09:00:00Z", feature)
    world.pull("me", "acme/app", 2, "fix: b", "2026-01-14T09:00:00Z", served)
    world.pull("me", "acme/app", 3, "fix: a", "2026-01-15T09:00:00Z", lacking)
    shutil.rmtree(world.hub / "acme/app.git")  # the remote is gone: the fetch the stale clone needs fails

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-18", clones=[str(stale.parents[1] / "*/*")])

    assert code == 1
    fixes = {f["number"]: f for f in cast(list[Json], data["fixes"])}
    assert outline(fixes[2]) == ("ok", 1, 1.0, 1)  # the clone has this one: it is blamed
    detail = str(fixes[3]["detail"])
    assert fixes[3]["status"] == "commit-missing"
    assert detail.startswith(f"the parent of {lacking[:10]} is not in {stale}, and git fetch failed: fatal: ")
    assert attribution(cast(Json, data["totals"])) == {"ok": 1, "commit-missing": 1}  # not no-clone for both
    assert data["unavailable"] == [{"repo": "acme/app", "fixes": 1, "reason": f"commit-missing: {detail}"}]


def test_a_fix_commit_missing_from_a_fresh_clone_says_so(world: World, home: Path) -> None:
    app = world.repo("acme/app")
    world.commit(app, "feat: base", {"src/a.ts": numbered("a")})
    world.pull("me", "acme/app", 1, "fix: ghost", "2026-01-14T09:00:00Z", "9" * 40)

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-18")  # no clone listed: forge makes its own

    assert code == 1
    (fix,) = cast(list[Json], data["fixes"])
    assert fix["status"] == "commit-missing" and str(fix["detail"]).endswith(", although it was just cloned")


def test_an_interrupted_clone_is_discarded_not_mistaken_for_a_clone(world: World, home: Path) -> None:
    lib = world.repo("acme/lib", where="scratch")
    first = world.commit(lib, "feat: lib", {"lib.ts": numbered("x")})
    fix = world.commit(lib, "fix: lib bug", {"lib.ts": numbered("x", {3: "x3-fixed"})})
    world.pull("sasha", "acme/lib", 1, "feat: lib", "2026-01-13T09:00:00Z", first)
    world.pull("sasha", "acme/lib", 2, "fix: lib bug", "2026-01-14T09:00:00Z", fix)
    partial = home / ".local/state/forge/outcomes/repos/acme__lib.git.partial"
    partial.mkdir(parents=True)
    (partial / "junk").write_text("left by a clone that was killed")

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-18")

    assert code == 0 and attribution(cast(Json, data["totals"])) == {"ok": 1}
    assert not partial.exists() and (partial.with_suffix("") / "HEAD").is_file()


def test_a_git_failure_that_is_no_known_gap_stops_the_run(world: World) -> None:
    repo = world.repo("acme/broken")
    world.commit(repo, "feat: a", {"a.ts": "a\n"})
    pull = bare_pull("acme/broken", 1, "fix: x", datetime(2026, 1, 14, tzinfo=UTC), "9" * 40)

    with pytest.raises(OutcomesError, match=r"git diff of 9999999999 in .* failed: fatal: "):
        outcomes.blame_fix(world.host(), repo, pull)


def test_a_fix_that_only_fills_an_empty_file_has_nothing_to_blame(world: World) -> None:
    repo = world.repo("acme/empty")
    world.commit(repo, "feat: empty", {"src/empty.ts": ""})
    fix = world.commit(repo, "fix: fill", {"src/empty.ts": "x\n"})
    pull = bare_pull("acme/empty", 1, "fix: fill", datetime(2026, 1, 14, tzinfo=UTC), fix)

    result = outcomes.blame_fix(world.host(), repo, pull)

    assert isinstance(result, Attribution) and result.status == "blame-empty" and "has only 0 lines" in str(result.detail)


def test_a_pure_insertion_weighs_half_a_line_on_each_neighbour(world: World) -> None:
    repo = world.repo("acme/weights")
    first = world.commit(repo, "feat: a", {"src/a.ts": numbered("a")})
    second = world.commit(repo, "feat: b", {"src/b.ts": numbered("b")})
    fix = world.commit(
        repo,
        "fix: both",
        {"src/a.ts": numbered("a").replace("a2\n", "a2\ninserted\n"), "src/b.ts": numbered("b", {3: "b3-fixed", 4: "b4-fixed"})},
    )
    pull = bare_pull("acme/weights", 1, "fix: both", datetime(2026, 1, 14, tzinfo=UTC), fix)

    result = outcomes.blame_fix(world.host(), repo, pull)

    # The insertion gives its two neighbours half a line each, one line in all; the two modified lines of b.ts count two.
    assert result == outcomes.Blamed({first: 1.0, second: 2.0}, 2)


def five(prefix: str, count: int = 5, suffix: str = "") -> str:
    """Lines `prefix1` to `prefix<count>`, each followed by `suffix`."""
    return "".join(f"{prefix}{i}{suffix}\n" for i in range(1, count + 1))


def merge_history(world: World) -> dict[str, str]:
    """acme/merged: PR 1 writes lines 1-3 of src/x.ts and src/y.ts in three commits, PR 2 lines 4-5 in one commit.

    Every PR is a merge commit. PR 3 then rewrites x.ts and PR 4 y.ts, so that two fixes share their suspects. Plain blame
    credits PR 1's lines to three commits of one line each and PR 2's to one commit of two: by commit PR 2 owns the most, by PR
    it is PR 1 (three lines against two).
    """
    repo = world.repo("acme/merged")
    commits = {"base": world.commit(repo, "chore: init", {"README.md": "docs\n"})}
    steps: list[Files] = [{"src/x.ts": five("x", n), "src/y.ts": five("y", n)} for n in (1, 2, 3)]
    commits["one"] = world.merge(repo, "Merge pull request #1 from acme/one", *steps)
    commits["two"] = world.merge(repo, "Merge pull request #2 from acme/two", {"src/x.ts": five("x"), "src/y.ts": five("y")})
    commits["fix-x"] = world.merge(repo, "Merge pull request #3 from acme/fix-x", {"src/x.ts": five("x", suffix="-fixed")})
    commits["fix-y"] = world.merge(repo, "Merge pull request #4 from acme/fix-y", {"src/y.ts": five("y", suffix="-fixed")})
    return commits


def pr_commits(world: World, repo: Path, merge: str) -> list[str]:
    """The commits of a PR merged with a merge commit, oldest first."""
    return world.git(repo, "rev-list", "--reverse", f"{merge}^1..{merge}^2").split()


def test_blame_credits_each_line_to_the_commit_that_wrote_it_not_to_the_merge(world: World) -> None:
    commits = merge_history(world)
    repo = world.root / "dev/acme/merged"
    pull = bare_pull("acme/merged", 3, "fix: x", datetime(2026, 1, 15, tzinfo=UTC), commits["fix-x"])

    result = outcomes.blame_fix(world.host(), repo, pull)

    one, two = pr_commits(world, repo, commits["one"]), pr_commits(world, repo, commits["two"])
    assert len(one) == 3 and len(two) == 1
    assert result == outcomes.Blamed({**dict.fromkeys(one, 1.0), two[0]: 2.0}, 1)


@pytest.mark.parametrize("github_counts", [None, (99, 98)], ids=["counts agree", "the branch had part of the PR"])
def test_a_pr_merged_with_a_merge_commit_owns_its_lines_as_one_whatever_its_commits(
    world: World, home: Path, github_counts: tuple[int, int] | None
) -> None:
    commits = merge_history(world)
    repo = world.root / "dev/acme/merged"
    one, two = pr_commits(world, repo, commits["one"]), pr_commits(world, repo, commits["two"])
    world.pull("me", "acme/merged", 1, "feat: one", "2026-01-13T09:00:00Z", commits["one"])
    world.pull("me", "acme/merged", 2, "feat: two", "2026-01-14T09:00:00Z", commits["two"])
    world.pull("me", "acme/merged", 3, "fix: x", "2026-01-15T09:00:00Z", commits["fix-x"], stat=github_counts)
    world.pull("me", "acme/merged", 4, "fix: y", "2026-01-16T09:00:00Z", commits["fix-y"])
    for commit in one:
        world.answer("acme/merged", commit, (1, "feat: one", "2026-01-13T09:00:00Z", "me"))
    world.answer("acme/merged", two[0], (2, "feat: two", "2026-01-14T09:00:00Z", "me"))

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-18", clones=local(world))

    # By commit PR 2's two lines would win; by PR, PR 1 owns three of the five. A merge commit holds its PR whole: line counts
    # that differ from GitHub's (the branch already had part of the PR) do not make it a partial read.
    assert code == 0
    assert [outline(f) for f in cast(list[Json], data["fixes"])] == [("ok", 1, 0.6, 1), ("ok", 1, 0.6, 1)]
    # One lookup per commit, however many fixes blame it: PR 1's three and PR 2's one, not eight.
    assert sorted(world.rest_calls) == sorted(("acme/merged", c) for c in [*one, *two])


def test_a_release_merge_is_not_the_suspect_the_pr_that_wrote_the_line_is(world: World, home: Path) -> None:
    repo = world.repo("acme/flow")
    world.commit(repo, "chore: init", {"README.md": "docs\n"})  # main plays the release branch
    world.git(repo, "checkout", "--quiet", "-b", "dev")
    one = world.commit(repo, "feat: one (#1)", {"src/a.ts": numbered("a")}, branch="dev")  # mine, squashed into dev
    two = world.commit(repo, "feat: two (#7)", {"src/b.ts": numbered("b")}, branch="dev")  # someone else's
    world.git(repo, "checkout", "--quiet", "main")
    world.git(repo, "merge", "--quiet", "--no-ff", "--message", "chore: merge release flow 1.0.0 into master", "dev")
    world.git(repo, "push", "--quiet", "origin", "HEAD:main")
    release = world.git(repo, "rev-parse", "HEAD")
    fix_a = world.commit(repo, "fix: a (#2)", {"src/a.ts": numbered("a", {2: "a2-fixed"})})  # fixes on the release branch
    fix_b = world.commit(repo, "fix: b (#3)", {"src/b.ts": numbered("b", {3: "b3-fixed"})})
    world.pull("me", "acme/flow", 1, "feat: one", "2026-01-13T09:00:00Z", one)
    world.pull("me", "acme/flow", 2, "fix: a", "2026-01-15T09:00:00Z", fix_a)
    world.pull("me", "acme/flow", 3, "fix: b", "2026-01-16T09:00:00Z", fix_b)
    world.answer("acme/flow", two, (7, "feat: two", "2026-01-13T10:00:00Z", "alice"))
    # What `--first-parent` would have named: the merge that brought both lines into the release branch.
    world.answer("acme/flow", release, (9, "chore: merge release 1.0.0", "2026-01-14T09:00:00Z", "release-bot"))

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-18", clones=local(world))

    assert code == 0
    assert [outline(f) for f in cast(list[Json], data["fixes"])] == [("ok", 1, 1.0, 1), ("intro-other-author", 7, 1.0, 1)]
    # PR 1's commit is the merge commit of a PR of the window; the other is looked up once; the release merge never is.
    assert world.rest_calls == [("acme/flow", two)]


def test_a_commit_belongs_to_the_pr_that_merged_it_first_not_to_a_later_one_of_the_accounts(world: World, home: Path) -> None:
    repo = world.repo("acme/stack")
    base = world.commit(repo, "feat: x", {"src/x.ts": numbered("x")})
    fix = world.commit(repo, "fix: x", {"src/x.ts": numbered("x", {2: "x2-fixed"})})
    world.pull("me", "acme/stack", 3, "fix: x", "2026-01-15T09:00:00Z", fix)
    # Both PRs list the commit: alice's feature merged first, a release of mine merged later.
    world.commit_pulls[("acme/stack", base)] = [
        listed(9, "chore: release", "2026-01-10T10:00:00Z", "me", "acme/stack"),
        listed(7, "feat: x", "2026-01-05T10:00:00Z", "alice", "acme/stack"),
    ]

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-18", clones=local(world))

    assert code == 0
    assert [outline(f) for f in cast(list[Json], data["fixes"])] == [("intro-other-author", 7, 1.0, 1)]


def pr(number: int, days_before: int, author: str = "me") -> Intro:
    """A PR merged `days_before` days before 2026-01-15."""
    return Intro(number, f"feat: {number}", datetime(2026, 1, 15, tzinfo=UTC) - timedelta(days=days_before), author)


def test_settle_sums_the_lines_of_each_pr_not_of_each_commit() -> None:
    fix = bare_pull("acme/app", 9, "fix: x", datetime(2026, 1, 15, tzinfo=UTC), "f" * 40)
    one, two = pr(1, 5), pr(2, 4, "alice")
    a1, a2, a3, b = "1" * 40, "2" * 40, "3" * 40, "4" * 40
    blamed = outcomes.Blamed({a1: 1.0, a2: 1.0, a3: 1.0, b: 2.0}, 2)
    origins: dict[str, Origin] = {a1: one, a2: one, a3: one, b: two}

    result = outcomes.settle(fix, blamed, origins, frozenset({"me"}))

    # By commit PR 2's two lines would win; by PR, PR 1 owns three of five, and its heaviest commit is the first of its three.
    assert result == Attribution("ok", commit=a1, share=0.6, ranges=2, intro=one)


def test_settle_gives_a_tie_to_the_pr_merged_first_and_counts_a_direct_push_for_itself() -> None:
    fix = bare_pull("acme/app", 9, "fix: x", datetime(2026, 1, 15, tzinfo=UTC), "f" * 40)
    early, late = pr(1, 9), pr(2, 1)
    c1, c2, c3 = "1" * 40, "2" * 40, "3" * 40
    mine = frozenset({"me"})

    tie = outcomes.settle(fix, outcomes.Blamed({c1: 1.0, c2: 1.0}, 1), {c1: late, c2: early}, mine)
    direct = outcomes.settle(fix, outcomes.Blamed({c1: 3.0, c2: 2.0}, 1), {c1: None, c2: early}, mine)
    # Two direct pushes are two suspects, not one pool of four lines: the PR with three beats each of them.
    pushes = outcomes.settle(fix, outcomes.Blamed({c1: 2.0, c2: 2.0, c3: 3.0}, 1), {c1: None, c2: None, c3: early}, mine)

    assert tie.intro == early  # c1 sorts first, but its PR merged later
    assert (direct.status, direct.intro, direct.commit, direct.share) == ("intro-direct-push", None, c1, 0.6)
    assert (pushes.status, pushes.intro, pushes.commit) == ("ok", early, c3)


def test_settle_gives_up_on_a_fix_when_one_of_its_commits_cannot_be_placed() -> None:
    fix = bare_pull("acme/app", 9, "fix: x", datetime(2026, 1, 15, tzinfo=UTC), "f" * 40)
    c1, c2 = "1" * 40, "2" * 40
    origins: dict[str, Origin] = {c1: pr(1, 5), c2: "PRs of acme/app@2222222222: HTTP 502"}

    result = outcomes.settle(fix, outcomes.Blamed({c1: 3.0, c2: 1.0}, 2), origins, frozenset({"me"}))

    # Even the lighter commit: it could belong to a PR that outweighs the others.
    assert (result.status, result.commit, result.detail, result.intro) == ("lookup-failed", c2, origins[c2], None)


def rebase_history(world: World, last: Files) -> dict[str, str]:
    """acme/rebased: PR 1 is one commit writing src/r.ts. PR 2 is rebase-merged: its three commits land on main one by one.

    The first two change lines 2-3 and 6 of PR 1's file, the third is `last`. GitHub names the third as PR 2's `mergeCommit`.
    """
    repo = world.repo("acme/rebased")
    commits = {"base": world.commit(repo, "chore: init", {"README.md": "docs\n"})}
    commits["feature"] = world.commit(repo, "feat: r", {"src/r.ts": numbered("r")})
    world.commit(repo, "fix: r (1/3)", {"src/r.ts": numbered("r", {2: "r2-fixed", 3: "r3-fixed"})})
    world.commit(repo, "fix: r (2/3)", {"src/r.ts": numbered("r", {2: "r2-fixed", 3: "r3-fixed", 6: "r6-fixed"})})
    commits["fix"] = world.commit(repo, "fix: r (3/3)", last)
    return commits


@pytest.mark.parametrize(
    ("last", "last_counts", "pr_counts"),
    [
        pytest.param(
            {"src/r.ts": numbered("r", {2: "r2-fixed", 3: "r3-fixed", 6: "r6-fixed", 10: "r10-fixed"})},
            (1, 1),
            (4, 4),
            id="the last commit changes a line of PR 1: blame would say ok",
        ),
        pytest.param(
            {"src/new.ts": "n1\nn2\nn3\nn4\n"}, (4, 0), (7, 3), id="the last commit adds a file: blame would say no-old-lines"
        ),
        pytest.param(
            {"src/r.ts": numbered("r", {2: "r2-fixed", 3: "r3-fixed", 6: "r6-fixed", 10: "r10-fixed"})},
            (1, 1),
            (1, 4),
            id="only the deletions differ",
        ),
    ],
)
def test_a_rebase_merged_fix_is_not_attributed_from_its_last_commit(
    world: World, home: Path, last: Files, last_counts: tuple[int, int], pr_counts: tuple[int, int]
) -> None:
    commits = rebase_history(world, last)
    world.pull("me", "acme/rebased", 1, "feat: r", "2026-01-13T09:00:00Z", commits["feature"])
    world.pull("me", "acme/rebased", 2, "fix: r", "2026-01-15T09:00:00Z", commits["fix"], stat=pr_counts)

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-18", clones=local(world))

    assert code == 1
    (fix,) = cast(list[Json], data["fixes"])
    start = f"the merge commit {commits['fix'][:10]} changes +{last_counts[0]} -{last_counts[1]} lines, "
    assert str(fix["detail"]).startswith(
        start + f"GitHub counts +{pr_counts[0]} -{pr_counts[1]} for the PR: the commit is only part"
    )
    assert (fix["status"], fix["commit"], fix["share"], fix["introduced_by"]) == ("diff-mismatch", None, None, None)
    assert attribution(cast(Json, data["totals"])) == {"diff-mismatch": 1}
    assert data["unavailable"] == [{"repo": "acme/rebased", "fixes": 1, "reason": f"diff-mismatch: {fix['detail']}"}]
    assert world.rest_calls == []  # nothing was blamed, so nothing was looked up


def test_a_pr_never_introduces_the_bug_it_fixes() -> None:
    merged = datetime(2026, 1, 15, tzinfo=UTC)
    fix = bare_pull("acme/app", 7, "fix: x", merged, "f" * 40)
    a, b = "a" * 40, "b" * 40
    origins: dict[str, Origin] = {a: Intro(7, "fix: x", merged, "me"), b: pr(3, 2)}

    result = outcomes.settle(fix, outcomes.Blamed({a: 4.0, b: 1.0}, 3), origins, frozenset({"me", "sasha"}))

    assert (result.status, result.intro, result.commit, result.share, result.ranges) == ("diff-mismatch", None, a, 0.8, 3)
    assert "written by its own PR (#7)" in str(result.detail)


def test_diff_stat_follows_renames_and_counts_no_line_of_a_binary_file(world: World) -> None:
    repo = world.repo("acme/stat")
    world.commit(repo, "base", {"a.txt": "a1\na2\na3\n", "old/name.ts": numbered("n")})
    changes: Files = {
        "a.txt": "a1\na2-new\na3\na4\n",  # +2 -1
        "old/name.ts": None,
        "new/name.ts": numbered("n", {4: "n4-new"}),  # moved with one line changed: +1 -1, not +10 -10
        "blob.bin": bytes([0, 1, 2, 0, 255]),  # no line at all
    }
    commit = world.commit(repo, "change", changes)

    assert outcomes.diff_stat(world.host(), repo, commit) == (3, 2)


def test_a_search_result_without_line_counts_is_refused(world: World, home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world.pull("me", "acme/app", 1, "fix: a", "2026-01-13T09:00:00Z")
    world.drop = {"additions"}

    assert forge(world, home, "--since", "2026-01-12", "--until", "2026-01-18")[0] == 2

    assert "acme/app#1: `additions` should be a int" in capsys.readouterr().err


def test_a_renamed_file_is_blamed_for_the_lines_that_changed_not_for_all_of_them(world: World) -> None:
    repo = world.repo("acme/renames")
    first = "".join(f"o{i}\n" for i in range(1, 8))
    last = "".join(f"o{i}\n" for i in range(8, 11))
    world.commit(repo, "feat: first lines", {"src/old.ts": first, "src/pure.ts": numbered("p")})
    second = world.commit(repo, "feat: last lines", {"src/old.ts": first + last})
    moves: Files = {
        "src/old.ts": None,
        "src/new.ts": (first + last).replace("o9\n", "o9-fixed\n"),  # moved, one line changed
        "src/pure.ts": None,
        "src/pure2.ts": numbered("p"),  # moved, untouched
    }
    fix = world.commit(repo, "fix: move and fix", moves)
    pull = bare_pull("acme/renames", 1, "fix: move and fix", datetime(2026, 1, 14, tzinfo=UTC), fix)

    # The old name, where the first parent has the file, and nothing at all for the pure rename.
    assert outcomes.old_ranges(world.host(), repo, fix) == [("src/old.ts", 9, 1)]
    # Line 9 belongs to the second commit. Counting the whole moved files, the first commit's lines would outweigh it.
    assert outcomes.blame_fix(world.host(), repo, pull) == outcomes.Blamed({second: 1.0}, 1)


def test_old_ranges_survive_awkward_files(world: World) -> None:
    repo = world.repo("acme/ranges")
    sql = "-- drop me\nselect 1;\nselect 2;\nselect 3;\n"
    world.commit(
        repo,
        "base",
        {
            "db/query.sql": sql,
            "src/space name.ts": numbered("s"),
            "src/ünï.ts": numbered("u"),
            "src/gone.ts": numbered("g"),
            "src/ins.ts": numbered("i"),
            "src/a.test.ts": numbered("t"),
            "tests/helper.ts": numbered("h"),
            "README.md": "docs\n",
            "package.json": "{}\n",
        },
    )
    fix = world.commit(
        repo,
        "fix: all of it",
        {
            "db/query.sql": "select 1;\nselect 2;\nselect 4;\n",  # a removed `-- ` line reads `--- ` in the diff
            "src/space name.ts": numbered("s", {2: "s2-fixed"}),
            "src/ünï.ts": numbered("u", {3: "u3-fixed"}),
            "src/gone.ts": None,
            "src/ins.ts": numbered("i").replace("i2\n", "i2\ninserted\n"),
            "src/new.ts": "added\n",
            "src/a.test.ts": numbered("t", {1: "t1-fixed"}),
            "tests/helper.ts": numbered("h", {1: "h1-fixed"}),
            "README.md": "docs v2\n",
            "package.json": '{"a": 1}\n',
        },
    )

    assert outcomes.old_ranges(world.host(), repo, fix) == [
        ("db/query.sql", 1, 1),
        ("db/query.sql", 4, 1),
        ("src/gone.ts", 1, 10),
        ("src/ins.ts", 2, 0),
        ("src/space name.ts", 2, 1),
        ("src/ünï.ts", 3, 1),
    ]


def test_search_results_are_never_silently_cut(world: World, home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world.pull("me", "acme/app", 1, "feat: a", "2026-01-13T09:00:00Z")

    world.issue_count = 1000  # the API serves 1000 at most, so a count that high means results are missing
    assert forge(world, home, "--since", "2026-01-12", "--until", "2026-01-18")[0] == 2
    assert "1000 results" in capsys.readouterr().err

    world.issue_count = 2  # fewer nodes than the API counts: a result went missing
    assert forge(world, home, "--since", "2026-01-12", "--until", "2026-01-18")[0] == 2
    assert "1 results returned of 2" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("failures", "code", "sleeps", "message"),
    [
        ([Done(1, '{"message":"Bad Gateway"}', "gh: Bad Gateway (HTTP 502)")] * 2, 0, [3.0, 6.0], ""),
        ([Done(1, "", 'Get "https://api.github.com/graphql": net/http: TLS handshake timeout')], 0, [3.0], ""),
        (
            [Done(1, '{"message":"secondary rate limit"}', "gh: You have exceeded a secondary rate limit (HTTP 403)")],
            0,
            [3.0],
            "",
        ),
        (
            [Done(1, '{"message":"Bad Gateway"}', "gh: Bad Gateway (HTTP 502)")] * 4,
            2,
            [3.0, 6.0, 12.0],
            "after 4 attempt(s): gh: Bad Gateway (HTTP 502)",
        ),
        (
            [Done(1, '{"message":"Bad credentials"}', "gh: token-me is not valid (HTTP 401)")],
            2,
            [],
            "gh: *** is not valid (HTTP 401) {",
        ),
    ],
)
def test_transient_errors_are_retried_a_bounded_number_of_times(
    world: World,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    failures: list[Done],
    code: int,
    sleeps: list[float],
    message: str,
) -> None:
    world.pull("me", "acme/app", 1, "feat: a", "2026-01-13T09:00:00Z")
    world.failures = failures

    assert forge(world, home, "--since", "2026-01-12", "--until", "2026-01-18")[0] == code

    assert world.sleeps == sleeps
    assert message in capsys.readouterr().err  # the status and the body, with the token blanked


def test_an_account_without_a_gh_login_stops_the_run(world: World, home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert forge(world, home, accounts=["me", "ghost"])[0] == 2
    assert "gh has no token for ghost (no oauth token found for ghost)" in capsys.readouterr().err


def test_a_profile_without_outcomes_says_what_to_add(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write_profile(home / ".config/forge/profile", {})
    fake = FakeHarnesses()

    assert main(["outcomes"], Context({}, home, fake.run, fake.has_cli, lambda _: None, FORGE)) == 2

    assert "has no [outcomes] table" in capsys.readouterr().err


def test_the_window_follows_the_profile_timezone_not_utc(world: World, home: Path) -> None:
    for number, merged_at in enumerate(
        ["2026-03-01T22:30:00Z", "2026-03-01T23:30:00Z", "2026-03-08T22:30:00Z", "2026-03-08T23:30:00Z"], 1
    ):
        world.pull("me", "acme/app", number, "feat: x", merged_at)

    _, data = report(world, home, "--since", "2026-03-02", "--until", "2026-03-08")

    assert [(w["week"], w["merged"]) for w in cast(list[Json], data["weeks"])] == [
        ("2026-W10", 2)
    ]  # Mon 00:30 .. Sun 23:30 Paris


def test_an_empty_week_is_a_zero_without_a_share(world: World, home: Path) -> None:
    world.pull("me", "acme/app", 1, "feat: x", "2026-03-04T09:00:00Z")

    _, data = report(world, home, "--since", "2026-03-02", "--until", "2026-03-15")

    weeks = table(data, "weeks", "week")
    assert (weeks["2026-W11"]["merged"], weeks["2026-W11"]["fixes"], weeks["2026-W11"]["fix_share"]) == (0, 0, None)
    assert weeks["2026-W10"]["fix_share"] == 0.0


@pytest.mark.parametrize(
    ("merged_at", "monday", "label"),
    [
        ("2026-03-01T23:30:00Z", date(2026, 3, 2), "2026-W10"),  # Sunday evening in UTC, Monday in Paris
        ("2026-03-29T00:30:00Z", date(2026, 3, 23), "2026-W13"),  # before the clocks go forward
        ("2026-03-29T22:30:00Z", date(2026, 3, 30), "2026-W14"),  # UTC+2 after it: already Monday
        ("2026-10-25T22:30:00Z", date(2026, 10, 19), "2026-W43"),  # UTC+1 after the clocks go back: still Sunday
        ("2026-10-25T23:30:00Z", date(2026, 10, 26), "2026-W44"),
        ("2026-12-27T23:30:00Z", date(2026, 12, 28), "2026-W53"),
        ("2027-01-03T23:30:00Z", date(2027, 1, 4), "2027-W01"),  # the ISO year, not the calendar year
    ],
)
def test_weeks_are_iso_weeks_of_paris(merged_at: str, monday: date, label: str) -> None:
    pull = bare_pull("o/r", 1, "feat: x", datetime.fromisoformat(merged_at), "0" * 40)
    week = outcomes.monday(pull, ZoneInfo("Europe/Paris"))
    assert (week, outcomes.week_label(week)) == (monday, label)


@pytest.mark.parametrize(
    ("first", "last", "expected"),
    [
        (date(2026, 1, 10), date(2026, 1, 26), [(date(2026, 1, 10), date(2026, 1, 15)), (date(2026, 1, 16), date(2026, 1, 26))]),
        (
            date(2025, 12, 31),
            date(2026, 1, 16),
            [(date(2025, 12, 31),) * 2, (date(2026, 1, 1), date(2026, 1, 15)), (date(2026, 1, 16),) * 2],
        ),
        (
            date(2028, 2, 14),
            date(2028, 3, 1),
            [(date(2028, 2, 14), date(2028, 2, 15)), (date(2028, 2, 16), date(2028, 2, 29)), (date(2028, 3, 1),) * 2],
        ),
        (date(2026, 2, 16), date(2026, 3, 1), [(date(2026, 2, 16), date(2026, 2, 28)), (date(2026, 3, 1),) * 2]),
        (date(2026, 5, 7), date(2026, 5, 7), [(date(2026, 5, 7),) * 2]),
    ],
)
def test_half_months_cut_at_the_15th_and_month_ends(first: date, last: date, expected: list[tuple[date, date]]) -> None:
    assert list(outcomes.half_months(first, last)) == expected


def test_half_months_cover_every_day_once_in_searches_far_below_the_cap() -> None:
    chunks = list(outcomes.half_months(date(2026, 1, 1), date(2026, 12, 31)))
    assert sum((b - a).days + 1 for a, b in chunks) == 365 and all((b - a).days < 16 for a, b in chunks)
    assert all(start == end + timedelta(days=1) for (_, end), (start, _) in pairwise(chunks))


@pytest.mark.parametrize(
    ("since", "until", "today", "expected"),
    [
        (None, None, date(2026, 12, 11), (date(2026, 10, 19), date(2026, 12, 11))),  # eight ISO weeks, the last one running
        (None, date(2026, 12, 6), date(2026, 12, 11), (date(2026, 10, 12), date(2026, 12, 6))),
        (date(2026, 1, 1), date(2026, 12, 10), date(2026, 12, 11), (date(2026, 1, 1), date(2026, 12, 10))),
        (date(2026, 5, 7), None, date(2026, 5, 7), (date(2026, 5, 7), date(2026, 5, 7))),
    ],
)
def test_the_default_window_is_eight_iso_weeks(
    since: date | None, until: date | None, today: date, expected: tuple[date, date]
) -> None:
    assert outcomes.window(since, until, today) == expected


def test_a_window_that_ends_before_it_starts_is_refused() -> None:
    with pytest.raises(OutcomesError, match="--since 2026-02-01 is after --until 2026-01-31"):
        outcomes.window(date(2026, 2, 1), date(2026, 1, 31), date(2026, 3, 1))


@pytest.mark.parametrize(
    ("url", "repo"),
    [
        ("https://github.com/naboo-team/naboo", "naboo-team/naboo"),
        ("https://github.com/naboo-team/nabracadabra.git", "naboo-team/nabracadabra"),
        ("https://github.com/o/my.repo.git", "o/my.repo"),
        ("https://x-access-token:abc@github.com/o/r.git", "o/r"),
        ("git@github.com:merlinh0/forge.git", "merlinh0/forge"),
        ("ssh://git@github.com/merlinh0/forge.git", "merlinh0/forge"),
        ("https://github.com/o/r/\n", "o/r"),
        ("https://gitlab.com/o/r.git", None),
        ("/srv/git/r.git", None),
    ],
)
def test_a_clone_is_matched_to_its_repository_by_origin(url: str, repo: str | None) -> None:
    assert outcomes.origin_repo(url) == repo


def test_titles_that_count() -> None:
    assert [outcomes.is_fix(t) for t in ("fix: a", "Fix(b): c", "  fix a", "feat: fix a", "prefix")] == [
        True,
        True,
        True,
        False,
        False,
    ]
    assert [outcomes.is_revert(t) for t in ('Revert "x"', "revert: PR #1", "feat: revert x")] == [True, True, False]


def test_the_introducing_pr_carries_the_commit_that_holds_it_on_the_base_branch(world: World, home: Path) -> None:
    commits = build_world(world)
    parser_merge = "9" * 40
    world.commit_pulls[("acme/app", commits["parser"])] = [
        listed(2, "feat: parser", "2026-01-05T10:00:00Z", "me", "acme/app", parser_merge)
    ]

    _, data = report(
        world, home, "--since", "2026-01-12", "--until", "2026-01-25", clones=local(world)
    )  # acme/gone: a gap, exit 1

    fixes = {f["number"]: cast(Json, f["introduced_by"]) for f in cast(list[Json], data["fixes"]) if f["repo"] == "acme/app"}
    assert fixes[5]["merge_commit"] == parser_merge  # a PR before the window: GitHub says where it merged
    assert fixes[4]["merge_commit"] == commits["lexer"]  # a PR of the window: its own merge commit, no lookup needed


@pytest.mark.parametrize("named", [None, "", "not-a-sha", "ABCDEF" * 7])
def test_a_merge_commit_github_does_not_name_is_none_not_a_guess(world: World, home: Path, named: str | None) -> None:
    base = fork_history(world)
    pr = listed(1, "feat: x", "2026-01-10T10:00:00Z", "me", "acme/fork", named)
    world.commit_pulls[("acme/fork", base)] = [pr]

    code, data = report(world, home, "--since", "2026-01-12", "--until", "2026-01-18", clones=local(world))

    assert code == 0
    (fix,) = cast(list[Json], data["fixes"])
    assert fix["status"] == "ok" and cast(Json, fix["introduced_by"])["merge_commit"] is None


def test_a_commit_is_read_as_a_diff_against_its_first_parent_in_the_usual_form(world: World) -> None:
    repo = world.repo("acme/app")
    world.commit(repo, "feat: x", {"x.ts": "a\nb\n"})
    sha = world.commit(repo, "fix: x", {"x.ts": "a\nB\n"})  # the world's git config sets diff.noprefix

    diff = outcomes.commit_diff(world.host(), repo, sha)

    assert (
        diff.startswith("diff --git a/x.ts b/x.ts\n") and "\x1b[" not in diff
    )  # prefixes forced, colour off whatever git is set to
    assert "-b\n+B\n" in diff
    with pytest.raises(OutcomesError, match="git diff of 000000000000"[:20]):
        outcomes.commit_diff(world.host(), repo, "0" * 40)


def test_the_clone_a_repo_is_blamed_in_is_the_local_one_else_forges_own_bare_clone(tmp_path: Path) -> None:
    mine = tmp_path / "code/app"

    assert outcomes.clone_path(mine, tmp_path / "state", "acme/app") == mine
    assert outcomes.clone_path(None, tmp_path / "state", "acme/app") == tmp_path / "state/outcomes/repos/acme__app.git"
