"""`forge outcomes`: how often merged PRs needed a fix, and which earlier PR introduced each fixed bug.

Ported from the review-eval build (bench/review/build.md in the profile):
1. GitHub search lists the PRs the profile's accounts merged in the window, one GraphQL query per half-month so that none
   reaches the search API's 1000-result cap.
2. Per ISO week and per repo: merged PRs, `fix` PRs (title starts with `fix`) and reverts.
3. For each fix, `git blame` at the fix's first parent over the lines the fix changed or deleted (tests, docs, lock and data
   files left out). Each blamed commit is placed in the PR that brought it into the repository, the earliest merged one that
   contains it, and the PR that owns most of those lines is the introducing PR.

A repo that cannot be cloned or queried leaves its fixes unattributed, with the reason. Nothing is counted as zero.
"""

from __future__ import annotations

import calendar
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal, TypeVar, cast, get_args
from zoneinfo import ZoneInfo

from .profile import Outcomes

TIMED_OUT = 124  # the exit code recorded when a command hits its time limit, as `timeout(1)` does
SEARCH_CAP = 1000  # results the search API serves per query, however many match
PAGE = 100  # GraphQL's largest page: the `first:` of SEARCH
# One try plus three retries of a transient GitHub error. The review-eval build lost runs to a TLS handshake timeout and got
# through with four attempts 5 s apart; whether three retries cover a longer outage is unmeasured: the failure is reported.
RETRY_DELAYS = (3.0, 6.0, 12.0)  # seconds before each retry
API_SECONDS = 120.0  # one `gh` call; unmeasured, a search page took about 1 s in the build
BLAME_SECONDS = 600.0  # one `git` read of a clone; unmeasured
CLONE_SECONDS = 3600.0  # one clone or fetch; unmeasured, the largest repo is 1.7 GiB
WORKERS = 8  # blame processes at once, as in the build
LOOKUP_WORKERS = 4  # commit lookups at once: the build hit TLS handshake timeouts at 6 and passed at 4
DEFAULT_WEEKS = 7  # weeks before the last one that a report without --since adds: eight ISO weeks in all
MESSAGE = 300  # characters kept of each stream of a failed command

REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+")
SHA = re.compile(r"[0-9a-f]{40}")
ORIGIN = re.compile(
    r"(?:https?://(?:[^@/\s]+@)?github\.com/|ssh://git@github\.com/|git@github\.com:)([\w.-]+/[\w.-]+?)(?:\.git)?/?"
)
# Lines of these files say little about a bug: tests, docs, lock files, snapshots, images and data.
SKIP = re.compile(
    r"(^|/)(__tests__|tests?|e2e|fixtures?|__snapshots__)/|\.(test|spec)\.[jt]sx?$|_test\.py$"
    r"|\.(md|mdx|lock|snap|png|jpe?g|webp|svg|gif|json)$|(^|/)(pnpm-lock\.yaml|package-lock\.json|yarn\.lock|CHANGELOG|lessons-learned)",
    re.I,
)
HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@")
NUMSTAT = re.compile(r"(\d+|-)\t(\d+|-)\t")  # a line of `git diff --numstat`: lines added, lines deleted, path; `-` for binary
BLAMED = re.compile(r"[0-9a-f]{40} \d+ \d+")  # the header of each line in `git blame --porcelain`
HTTP_STATUS = re.compile(r"\bHTTP (\d{3})\b")  # gh: `<message> (HTTP 404)`, or just `HTTP 502` when the body is not JSON
TRANSIENT = re.compile(
    r"timeout|timed out|TLS|connection (?:reset|refused)|\bEOF\b|no such host|temporary failure|something went wrong|rate limit",
    re.I,
)
SEARCH = """query($q:String!,$c:String){search(query:$q,type:ISSUE,first:100,after:$c){issueCount pageInfo{hasNextPage endCursor}
 nodes{... on PullRequest{number title mergedAt additions deletions repository{nameWithOwner} mergeCommit{oid}}}}}"""

Status = Literal[
    "ok",  # the introducing PR is one of the accounts'
    "intro-other-author",  # ... someone else's
    "intro-direct-push",  # the suspect commit came from no merged PR
    "no-old-lines",  # the fix only adds lines, or touches only tests, docs, lock and data files
    "no-clone",  # no clone of the repo could be had
    "commit-missing",  # the clone lacks the fix's commit, and a fetch did not bring it, or could not run
    "blame-empty",  # git could not blame any line the fix changed
    "lookup-failed",  # GitHub could not say which PR brought in one of the commits the fix changed
    "diff-mismatch",  # the commit read is not the whole PR: a rebase merge names only the last of the PR's commits
]
STATUSES: tuple[Status, ...] = get_args(Status)
FAILED: frozenset[Status] = frozenset(
    {"no-clone", "commit-missing", "blame-empty", "lookup-failed", "diff-mismatch"}
)  # not attributed: a gap, not a result


class OutcomesError(Exception):
    """The report cannot be computed: gh or git failed for good, or an answer is not what GitHub documents."""


@dataclass(frozen=True)
class Done:
    code: int
    out: str
    err: str


Spawn = Callable[[Sequence[str], Mapping[str, str], float], Done]  # argv, environment, time limit in seconds


def spawn(argv: Sequence[str], env: Mapping[str, str], timeout: float) -> Done:
    try:
        proc = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=dict(env),
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as e:
        raise OutcomesError(f"{argv[0]} is not installed or not on PATH") from e
    except subprocess.TimeoutExpired:
        return Done(TIMED_OUT, "", f"timed out after {timeout:.0f}s")
    return Done(proc.returncode, proc.stdout, proc.stderr)


def _stderr(message: str) -> None:
    print(message, file=sys.stderr)


@dataclass(frozen=True)
class Host:
    """What a run reads from the machine, injected so tests use neither the network nor the real home."""

    spawn: Spawn
    env: Mapping[str, str]
    sleep: Callable[[float], None] = time.sleep
    log: Callable[[str], None] = _stderr


def _reason(done: Done, secrets: Iterable[str] = ()) -> str:
    """What a failed command said, status and body included, with tokens blanked before the text is cut."""

    def clip(text: str) -> str:
        for secret in secrets:
            text = text.replace(secret, "***")
        return " ".join(text.split())[:MESSAGE]  # one line: git's errors run over several, and these end up in a list

    return " ".join(part for part in (clip(done.err), clip(done.out)) if part) or f"exit code {done.code}"


def _transient(done: Done) -> bool:
    """Worth retrying: a timeout, a 408/429/5xx, a rate limit or a dropped connection. Any other 4xx will not change."""
    if status := HTTP_STATUS.search(done.err):
        code = int(status[1])
        return code in (408, 429) or code >= 500 or (code == 403 and "rate limit" in (done.err + done.out).lower())
    return done.code == TIMED_OUT or bool(TRANSIENT.search(done.err + done.out))


# --- GitHub answers ---------------------------------------------------------------------------------

_T = TypeVar("_T")


def _json(text: str, where: str) -> object:
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise OutcomesError(f"{where}: the answer is not JSON ({e}): {text[:MESSAGE]!r}") from e


def _obj(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise OutcomesError(f"{where}: expected an object, got {value!r}"[:MESSAGE])
    return cast(dict[str, object], value)


def _list(value: object, where: str) -> list[object]:
    if not isinstance(value, list):
        raise OutcomesError(f"{where}: expected a list, got {value!r}"[:MESSAGE])
    return cast(list[object], value)


def _get(obj: Mapping[str, object], key: str, kind: type[_T], where: str) -> _T:
    value = obj.get(key)
    if not isinstance(value, kind):
        raise OutcomesError(f"{where}: `{key}` should be a {kind.__name__}, got {value!r}"[:MESSAGE])
    return value


def _when(value: object, where: str) -> datetime:
    try:
        when = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        when = None
    if when is None or when.tzinfo is None:
        raise OutcomesError(f"{where}: expected an ISO 8601 time with its zone, got {value!r}")
    return when.astimezone(UTC)


@dataclass(frozen=True)
class Pull:
    repo: str  # owner/name
    number: int
    title: str
    merged_at: datetime  # UTC
    merge_commit: str
    additions: int  # lines the PR adds, as GitHub counts them
    deletions: int
    account: str  # the profile account that authored it

    @property
    def id(self) -> tuple[str, int]:
        return self.repo, self.number


@dataclass(frozen=True)
class Intro:
    """A PR a commit came in with."""

    number: int
    title: str
    merged_at: datetime
    author: str
    merge_commit: str | None = None  # where the PR sits on the base branch, when GitHub names one


Origin = Intro | None | str  # where a commit came from: a PR, no PR (a direct push), or why GitHub could not say


def _pull(node: object, account: str) -> Pull:
    where = f"a search result of {account}"
    pr = _obj(node, where)
    repo = _get(_obj(pr.get("repository"), where), "nameWithOwner", str, where)
    number = _get(pr, "number", int, where)
    where = f"{repo}#{number}"
    commit = _get(_obj(pr.get("mergeCommit"), where), "oid", str, where)
    if not REPO.fullmatch(repo) or not SHA.fullmatch(commit):
        raise OutcomesError(f"{where}: unexpected repository name or merge commit {commit!r}")
    additions, deletions = _get(pr, "additions", int, where), _get(pr, "deletions", int, where)
    title, merged_at = _get(pr, "title", str, where), _when(pr.get("mergedAt"), where)
    return Pull(repo, number, title, merged_at, commit, additions, deletions, account)


class GitHub:
    """`gh` acting as one account at a time. The token travels in GH_TOKEN, never in a command line or a message."""

    def __init__(self, host: Host, accounts: Sequence[str]) -> None:
        self.host = host
        self.tokens: dict[str, str] = {}
        for account in accounts:
            done = host.spawn(["gh", "auth", "token", "-u", account], host.env, API_SECONDS)
            if done.code != 0 or not done.out.strip():
                raise OutcomesError(f"gh has no token for {account} ({_reason(done)}); run `gh auth login`")
            self.tokens[account] = done.out.strip()

    def env(self, account: str) -> dict[str, str]:
        return {**self.host.env, "GH_TOKEN": self.tokens[account], "GIT_TERMINAL_PROMPT": "0"}

    def reason(self, done: Done) -> str:
        return _reason(done, self.tokens.values())

    def api(self, account: str, what: str, *args: str) -> str:
        """`gh api`, retried while the error is transient; fails with the status and body once the retries are spent."""
        attempt = 0
        while True:
            done = self.host.spawn(["gh", "api", *args], self.env(account), API_SECONDS)
            if done.code == 0:
                return done.out
            if attempt == len(RETRY_DELAYS) or not _transient(done):
                raise OutcomesError(f"{what}, after {attempt + 1} attempt(s): {self.reason(done)}")
            self.host.sleep(RETRY_DELAYS[attempt])
            attempt += 1

    def search(self, account: str, query: str) -> list[object]:
        """Every PR matching the query, all pages. Fails rather than return fewer than the API counts."""
        where = f"search `{query}`"
        total, nodes, cursor = 0, list[object](), None
        for _ in range(SEARCH_CAP // PAGE):
            args = ["graphql", "-f", f"query={SEARCH}", "-f", f"q={query}", *(["-f", f"c={cursor}"] if cursor else [])]
            answer = _obj(_json(self.api(account, where, *args), where), where)
            data = _obj(_obj(answer.get("data"), where).get("search"), where)
            total = _get(data, "issueCount", int, where)
            if total >= SEARCH_CAP:
                raise OutcomesError(
                    f"{where}: {total} results, and the API serves {SEARCH_CAP} per query at most: some would be missing"
                )
            nodes += _list(data.get("nodes"), where)
            page = _obj(data.get("pageInfo"), where)
            if not _get(page, "hasNextPage", bool, where):
                break
            cursor = _get(page, "endCursor", str, where)
        else:
            raise OutcomesError(f"{where}: still more pages after {SEARCH_CAP // PAGE}")
        if len(nodes) != total:
            raise OutcomesError(f"{where}: {len(nodes)} results returned of {total}")
        return nodes

    def pull_text(self, account: str, repo: str, number: int) -> tuple[str, str]:
        """(title, description) of a PR; an empty description is an empty string."""
        what = f"{repo}#{number}"
        answer = _obj(_json(self.api(account, what, f"repos/{repo}/pulls/{number}"), what), what)
        title, body = answer.get("title"), answer.get("body")
        return title if isinstance(title, str) else "", body if isinstance(body, str) else ""

    def origin_of(self, account: str, repo: str, commit: str) -> Origin:
        """The PR that brought the commit into `repo`: the earliest merged one that contains it (None: a direct push).

        Or why GitHub could not say. A commit can be in several merged PRs, a release PR carrying the commits of the feature
        PRs it merges, stacked PRs sharing theirs: the first to merge brought it in. The endpoint answers for the whole fork
        network too: asked about a fork, it also lists the PRs of the repository it was forked from, numbered in that
        repository. Those are not PRs of `repo`, and a number alone would identify the wrong one.
        """
        what = f"PRs of {repo}@{commit[:10]}"
        try:
            items = _list(_json(self.api(account, what, f"repos/{repo}/commits/{commit}/pulls?per_page=100"), what), what)
            found: list[Intro] = []
            for item in items:
                pr = _obj(item, what)
                if pr.get("merged_at") is None:
                    continue
                if _get(_obj(_obj(pr.get("base"), what).get("repo"), what), "full_name", str, what).lower() != repo.lower():
                    continue
                login = _get(_obj(pr.get("user"), what), "login", str, what)
                merge_commit = pr.get("merge_commit_sha")
                found.append(
                    Intro(
                        _get(pr, "number", int, what),
                        _get(pr, "title", str, what),
                        _when(pr["merged_at"], what),
                        login,
                        merge_commit if isinstance(merge_commit, str) and SHA.fullmatch(merge_commit) else None,
                    )
                )
            return min(found, key=lambda intro: intro.merged_at, default=None)
        except OutcomesError as e:
            return str(e)


def half_months(first: date, last: date) -> Iterator[tuple[date, date]]:
    """The days first..last, both included, cut at the 15th and at month ends: each cut is a search small enough to page fully."""
    day = first
    while day <= last:
        month_end = day.replace(day=calendar.monthrange(day.year, day.month)[1])
        end = min(day.replace(day=15) if day.day <= 15 else month_end, last)
        yield day, end
        day = end + timedelta(days=1)


def _midnight(day: date, zone: ZoneInfo) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=zone)


def fetch_pulls(gh: GitHub, accounts: Sequence[str], since: date, until: date, zone: ZoneInfo) -> list[Pull]:
    """The PRs the accounts merged from `since` to `until` (both included, in `zone`), oldest first."""
    start, end = _midnight(since, zone), _midnight(until + timedelta(days=1), zone)
    # A day of slack on each side: GitHub does not document the time zone of a date qualifier. The exact cut is made below.
    first, last = start.astimezone(UTC).date() - timedelta(days=1), end.astimezone(UTC).date() + timedelta(days=1)
    found: dict[tuple[str, int], Pull] = {}
    for account in accounts:
        gh.host.log(f"searching the PRs {account} merged")
        for a, b in half_months(first, last):
            for node in gh.search(account, f"author:{account} is:pr is:merged merged:{a.isoformat()}..{b.isoformat()}"):
                pull = _pull(node, account)
                if start <= pull.merged_at < end:
                    found[pull.id] = pull
    return sorted(found.values(), key=lambda p: (p.merged_at, p.repo, p.number))


def is_fix(title: str) -> bool:
    return title.lstrip().lower().startswith("fix")


def is_revert(title: str) -> bool:
    return title.lstrip().lower().startswith("revert")


# --- clones and blame -------------------------------------------------------------------------------


def git(host: Host, repo: Path, *args: str, env: Mapping[str, str] | None = None, timeout: float = BLAME_SECONDS) -> Done:
    return host.spawn(["git", "-C", str(repo), *args], env or {**host.env, "GIT_TERMINAL_PROMPT": "0"}, timeout)


def origin_repo(url: str) -> str | None:
    """owner/name of a GitHub remote URL (https, ssh or scp-like), else None."""
    match = ORIGIN.fullmatch(url.strip())
    return match[1] if match else None


def shallow_reason(host: Host, clone: Path) -> str | None:
    """Why blame in this clone cannot be trusted, or None when it holds the whole history.

    A shallow clone ends its history at boundary commits and git blames every older line on them: a plausible, wrong suspect.
    """
    done = git(host, clone, "rev-parse", "--is-shallow-repository")
    answer = done.out.strip()
    if answer == "false":
        return None
    return "a shallow clone" if answer == "true" else f"a clone that git cannot tell is shallow ({_reason(done)})"


def local_clones(host: Host, home: Path, patterns: Sequence[str]) -> tuple[dict[str, Path], dict[str, list[str]]]:
    """The local clones the profile lists, by the lower-cased owner/name of their `origin`, and the ones passed over.

    The first usable clone of a repo wins. A shallow clone is never usable: forge takes the next clone listed or keeps its own
    full clone. The second dict says, per repo, which clones were passed over and why, for the report's notes.
    """
    found: dict[str, Path] = {}
    skipped: dict[str, list[str]] = {}
    for pattern in patterns:
        for candidate in sorted(glob.glob(str(home / pattern[2:]) if pattern.startswith("~/") else pattern)):
            path = Path(candidate)
            if not ((path / ".git").exists() or ((path / "HEAD").is_file() and (path / "objects").is_dir())):
                continue
            done = git(host, path, "config", "--get", "remote.origin.url")
            if done.code != 0 or not (repo := origin_repo(done.out)) or repo.lower() in found:
                continue
            if why := shallow_reason(host, path):
                skipped.setdefault(repo.lower(), []).append(f"{path}, {why}")
            else:
                found[repo.lower()] = path
    return found, skipped


def has_parent(host: Host, clone: Path, commit: str) -> bool:
    return git(host, clone, "rev-parse", "--verify", "--quiet", f"{commit}^1^{{commit}}").code == 0


@dataclass(frozen=True)
class Clone:
    path: Path
    missing: Mapping[str, str]  # merge commit -> why the clone lacks its parent, for the fixes it cannot serve


def clone_path(local: Path | None, state: Path, repo: str) -> Path:
    """The clone a repo is blamed in: the local one, else forge's own bare clone under the state directory."""
    return local or state / "outcomes" / "repos" / f"{repo.replace('/', '__')}.git"


def prepare(gh: GitHub, repo: str, fixes: Sequence[Pull], local: Path | None, state: Path) -> Clone:
    """The clone to blame in, and why it cannot serve the fixes whose commit it lacks.

    Reuses the local clone when there is one, else keeps a bare clone under the state directory. A clone is fetched only
    when a fix's parent is missing, and a fetch that fails costs only the fixes it would have served: the others are blamed.
    Raises OutcomesError when no clone can be had.
    """
    host, env = gh.host, gh.env(fixes[0].account)
    auth = ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential")  # the account's token, not a prompt
    path = clone_path(local, state, repo)
    cloned = not path.exists()
    if cloned:
        host.log(f"cloning {repo}")
        partial = path.with_name(path.name + ".partial")  # an interrupted clone must never look like a clone
        shutil.rmtree(partial, ignore_errors=True)
        partial.parent.mkdir(parents=True, exist_ok=True)
        done = host.spawn(
            ["git", *auth, "clone", "--quiet", "--bare", f"https://github.com/{repo}.git", str(partial)], env, CLONE_SECONDS
        )
        if done.code != 0:
            raise OutcomesError(f"git clone of {repo} failed: {gh.reason(done)}")
        os.replace(partial, path)
    elif local is None and (why := shallow_reason(host, path)):  # a clone of forge's own, found shallow
        raise OutcomesError(f"{path} is {why}: remove it, and forge clones {repo} in full")
    missing = [f for f in fixes if not has_parent(host, path, f.merge_commit)]
    why = "although it was just cloned"
    if missing and not cloned:
        host.log(f"fetching {repo} into {path}")
        refspec = "+refs/heads/*:refs/remotes/origin/*"
        done = git(host, path, *auth, "fetch", "--quiet", "--no-tags", "origin", refspec, env=env, timeout=CLONE_SECONDS)
        why = "even after a fetch" if done.code == 0 else f"and git fetch failed: {gh.reason(done)}"
        missing = [f for f in missing if not has_parent(host, path, f.merge_commit)]  # a fetch that failed may have brought some
    return Clone(path, {f.merge_commit: why for f in missing})


def old_ranges(host: Host, clone: Path, commit: str) -> list[tuple[str, int, int]]:
    """(file, first line, count) in the commit's first parent for each hunk the commit changed or deleted.

    A hunk that only inserts has count 0: it is blamed on its two neighbours. Files SKIP names are left out. A renamed file is
    read under its old name, which is where the first parent has it, and only for the lines that changed: a pure rename has
    no hunk. Without rename detection the old file would read as deleted, and every one of its lines as changed.
    """
    flags = ("-c", "core.quotePath=false", "diff", "-U0", "--no-color", "--no-ext-diff", "--find-renames", "--diff-filter=MDR")
    # Explicit prefixes: diff.noprefix and diff.mnemonicPrefix would break the `--- a/` parse below.
    done = git(host, clone, *flags, "--src-prefix=a/", "--dst-prefix=b/", f"{commit}^1", commit)
    if done.code != 0:
        raise OutcomesError(f"git diff of {commit[:10]} in {clone} failed: {_reason(done)}")
    ranges: list[tuple[str, int, int]] = []
    file: str | None = None
    in_header = False  # a removed line that reads `-- x` also starts with `--- `: only a file header names the file
    for line in done.out.splitlines():
        if line.startswith("diff --git "):
            file, in_header = None, True
        elif in_header and line.startswith("--- "):
            file = line[6:].rstrip("\t") if line.startswith("--- a/") else None  # git ends a name containing a space with a tab
        elif line.startswith("@@"):
            in_header = False
            if file and not SKIP.search(file) and (hunk := HUNK.match(line)):
                ranges.append((file, int(hunk[1]), int(hunk[2]) if hunk[2] is not None else 1))
    return ranges


@dataclass(frozen=True)
class Blamed:
    weights: dict[str, float]  # commit -> lines of the fix it last wrote (an insertion weighs half a line on each neighbour)
    ranges: int  # hunks blamed


@dataclass(frozen=True)
class Attribution:
    status: Status
    detail: str | None = None  # why, for a status in FAILED
    commit: str | None = None  # the commit that wrote most of the lines of the PR that owns most of them
    share: float | None = None
    ranges: int | None = None
    intro: Intro | None = None


def diff_stat(host: Host, clone: Path, commit: str) -> tuple[int, int]:
    """(lines added, lines deleted) by the commit against its first parent, counted as GitHub counts a PR's.

    GitHub follows renames and counts no line of a binary file, as `git diff --numstat --find-renames` does: on 2026 data it
    agrees with GitHub for 378 of the 383 fixes, and for 375 with renames left out.
    """
    flags = ("diff", "--numstat", "--no-color", "--no-ext-diff", "--find-renames")
    done = git(host, clone, *flags, f"{commit}^1", commit)
    if done.code != 0:
        raise OutcomesError(f"git diff --numstat of {commit[:10]} in {clone} failed: {_reason(done)}")
    added = deleted = 0
    for line in done.out.splitlines():
        if not (counts := NUMSTAT.match(line)):
            raise OutcomesError(f"git diff --numstat of {commit[:10]} in {clone}: unexpected line {line[:MESSAGE]!r}")
        added += 0 if counts[1] == "-" else int(counts[1])
        deleted += 0 if counts[2] == "-" else int(counts[2])
    return added, deleted


def commit_diff(host: Host, clone: Path, commit: str) -> str:
    """The commit's changes against its first parent, in git's a/ b/ form whatever the user's diff settings say."""
    flags = ("diff", "--no-color", "--no-ext-diff", "--find-renames", "--src-prefix=a/", "--dst-prefix=b/")
    done = git(host, clone, *flags, f"{commit}^1", commit)
    if done.code != 0:
        raise OutcomesError(f"git diff of {commit[:10]} in {clone} failed: {_reason(done)}")
    return done.out


def partial_read(host: Host, clone: Path, fix: Pull) -> Attribution | None:
    """`diff-mismatch` when the fix's merge commit is only part of its PR, else None.

    A rebase merge puts the PR's commits on the branch one by one and GitHub names the last as `mergeCommit`: against its
    parent that commit shows a fraction of the fix, and blame would read that fraction alone. The PR's own line counts give it
    away. A merge commit holds its PR whole, its second parent being the PR's head, and its numbers differ from GitHub's only
    when the branch already had some of the PR's changes: it is not compared.
    """
    done = git(host, clone, "rev-list", "--parents", "-n", "1", fix.merge_commit)
    if done.code != 0:
        raise OutcomesError(f"git rev-list of {fix.merge_commit[:10]} in {clone} failed: {_reason(done)}")
    if len(done.out.split()) != 2:  # the commit and its one parent: a squash or a rebase merge
        return None
    added, deleted = diff_stat(host, clone, fix.merge_commit)
    if (added, deleted) == (fix.additions, fix.deletions):
        return None
    return Attribution(
        "diff-mismatch",
        detail=(
            f"the merge commit {fix.merge_commit[:10]} changes +{added} -{deleted} lines, GitHub counts +{fix.additions} "
            f"-{fix.deletions} for the PR: the commit is only part of it (a rebase merge leaves the PR's commits on the "
            "branch one by one and names the last)"
        ),
    )


def blame_fix(host: Host, clone: Path, fix: Pull) -> Attribution | Blamed:
    """The commits that last wrote the lines the fix changed or deleted, with their line counts, or why there are none.

    Plain blame: a line belongs to the commit that wrote it, whatever merge brought it in. `--first-parent` would credit the
    merge commit that brought it into the branch, which on a branch fed by release merges and back-merges is the release,
    not the PR whose commit it carries. `settle` puts the commits in their PRs.
    """
    ranges = old_ranges(host, clone, fix.merge_commit)
    if not ranges:
        return Attribution("no-old-lines")
    weights: defaultdict[str, float] = defaultdict(float)
    error: str | None = None
    for file, first, count in ranges:
        insertion = count == 0  # its neighbours each carry half a line
        low, high = (max(1, first), first + 1) if insertion else (first, first + count - 1)
        done = git(host, clone, "blame", "-w", "--porcelain", "-L", f"{low},{high}", f"{fix.merge_commit}^1", "--", file)
        if done.code != 0:  # an empty file, a submodule: nothing to blame there
            error = error or _reason(done)
            continue
        for line in done.out.splitlines():
            if BLAMED.match(line):
                weights[line[:40]] += 0.5 if insertion else 1.0
    if not weights:
        return Attribution("blame-empty", detail=error or "git blame returned no line")
    return Blamed(dict(weights), len(ranges))


@dataclass
class _Tally:
    pr: Intro | None  # None: a commit no PR brought in, which stands for itself
    commit: str  # its heaviest commit
    lines: float = 0.0


def settle(fix: Pull, blamed: Blamed, origins: Mapping[str, Origin], mine: frozenset[str]) -> Attribution:
    """The PR that owns most of the lines the fix changed: line counts summed per PR, not per commit.

    A PR merged with a merge commit is several commits, and each line belongs to the one that wrote it: a PR spread over three
    commits of one line each would lose to a one-commit PR that wrote two. A commit no PR brought in (a direct push) stands
    for itself. A tie goes to the PR merged first.
    """
    tallies: dict[str, _Tally] = {}
    for commit, lines in sorted(blamed.weights.items(), key=lambda item: (-item[1], item[0])):  # heaviest first
        origin = origins[commit]
        if isinstance(origin, str):
            return Attribution("lookup-failed", detail=origin, commit=commit, ranges=blamed.ranges)
        tally = tallies.setdefault(commit if origin is None else f"#{origin.number}", _Tally(origin, commit))
        tally.lines += lines
    never = datetime.max.replace(tzinfo=UTC)
    top = min(tallies.values(), key=lambda t: (-t.lines, t.pr.merged_at if t.pr else never, t.commit))
    share = round(top.lines / sum(blamed.weights.values()), 2)
    if top.pr is None:
        return Attribution("intro-direct-push", commit=top.commit, share=share, ranges=blamed.ranges)
    if top.pr.number == fix.number:
        # A PR cannot introduce the bug it fixes: the commit read is not the whole PR, and its other commits were blamed.
        detail = (
            f"the lines the fix changed were last written by its own PR (#{fix.number}), so the commit read is only part of it"
        )
        return Attribution("diff-mismatch", detail=detail, commit=top.commit, share=share, ranges=blamed.ranges)
    status: Status = "ok" if top.pr.author.lower() in mine else "intro-other-author"
    return Attribution(status, commit=top.commit, share=share, ranges=blamed.ranges, intro=top.pr)


def attribute(
    gh: GitHub, patterns: Sequence[str], home: Path, state: Path, pulls: Sequence[Pull]
) -> tuple[dict[tuple[str, int], Attribution], list[str]]:
    """An Attribution for every fix among the pulls, and notes on how the clones were chosen."""
    host = gh.host
    by_repo: dict[str, list[Pull]] = {}
    for pull in pulls:
        if is_fix(pull.title):
            by_repo.setdefault(pull.repo, []).append(pull)
    local, skipped = local_clones(host, home, patterns)
    result: dict[tuple[str, int], Attribution] = {}
    notes: list[str] = []
    work: list[tuple[Pull, Path]] = []
    for repo, fixes in sorted(by_repo.items()):
        try:
            clone = prepare(gh, repo, fixes, local.get(repo.lower()), state)
        except OutcomesError as e:
            result.update({f.id: Attribution("no-clone", detail=str(e)) for f in fixes})
            continue
        notes += [
            f"{repo}: not blamed in {why} (blame would stop at its boundary); blamed in {clone.path} instead"
            for why in skipped.get(repo.lower(), ())
        ]
        for fix in fixes:
            if why := clone.missing.get(fix.merge_commit):
                detail = f"the parent of {fix.merge_commit[:10]} is not in {clone.path}, {why}"
                result[fix.id] = Attribution("commit-missing", detail=detail)
            else:
                work.append((fix, clone.path))
    host.log(f"blaming {len(work)} fixes in {len(by_repo)} repos")

    def blame(item: tuple[Pull, Path]) -> Attribution | Blamed:
        fix, clone = item
        return partial_read(host, clone, fix) or blame_fix(host, clone, fix)  # a partial read must not reach blame

    with ThreadPoolExecutor(WORKERS) as pool:
        blamed = list(pool.map(blame, work))
    merged = {(p.repo, p.merge_commit): p for p in pulls}  # a commit that is one of these PRs' merge commits needs no lookup
    asks: dict[tuple[str, str], str] = {}  # (repo, commit) -> the account to ask as: one lookup per commit, whatever the fixes
    for (fix, _), outcome in zip(work, blamed, strict=True):
        if isinstance(outcome, Blamed):
            for commit in outcome.weights:
                if (fix.repo, commit) not in merged:
                    asks.setdefault((fix.repo, commit), fix.account)
    host.log(f"asking GitHub which PR brought in {len(asks)} commits")

    def lookup(key: tuple[str, str]) -> Origin:
        return gh.origin_of(asks[key], *key)

    with ThreadPoolExecutor(LOOKUP_WORKERS) as pool:
        answers = dict(zip(asks, pool.map(lookup, asks), strict=True))

    def origin(repo: str, commit: str) -> Origin:
        if known := merged.get((repo, commit)):
            return Intro(known.number, known.title, known.merged_at, known.account, known.merge_commit)
        return answers[(repo, commit)]

    mine = frozenset(account.lower() for account in gh.tokens)
    for (fix, _), outcome in zip(work, blamed, strict=True):
        if isinstance(outcome, Attribution):
            result[fix.id] = outcome
        else:
            result[fix.id] = settle(fix, outcome, {c: origin(fix.repo, c) for c in outcome.weights}, mine)
    return result, notes


# --- the report -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Report:
    since: date
    until: date
    zone: ZoneInfo
    accounts: tuple[str, ...]
    pulls: tuple[Pull, ...]  # every PR merged in the window, oldest first
    attributions: Mapping[tuple[str, int], Attribution]  # one per fix
    notes: tuple[str, ...] = ()  # how the numbers were made, where the reader should know: clones passed over

    @property
    def failed(self) -> bool:
        return any(a.status in FAILED for a in self.attributions.values())


def window(since: date | None, until: date | None, today: date) -> tuple[date, date]:
    """The days to report, both included. `until` defaults to today, `since` to the Monday DEFAULT_WEEKS weeks before its week."""
    last = until or today
    first = since or last - timedelta(days=last.weekday() + 7 * DEFAULT_WEEKS)
    if first > last:
        raise OutcomesError(f"--since {first} is after --until {last}")
    return first, last


def collect(host: Host, config: Outcomes, home: Path, state: Path, since: date, until: date) -> Report:
    gh = GitHub(host, config.accounts)
    pulls = fetch_pulls(gh, config.accounts, since, until, config.timezone)
    host.log(f"{len(pulls)} merged PRs, {sum(is_fix(p.title) for p in pulls)} of them fixes")
    attributions, notes = attribute(gh, config.clones, home, state, pulls)
    return Report(since, until, config.timezone, config.accounts, tuple(pulls), attributions, tuple(notes))


@dataclass
class Tally:
    merged: int = 0
    fixes: int = 0
    reverts: int = 0
    statuses: Counter[Status] = field(default_factory=Counter[Status])

    @property
    def fix_share(self) -> float | None:  # None, not 0, when nothing was merged
        return self.fixes / self.merged if self.merged else None

    @property
    def failed(self) -> int:
        return sum(self.statuses[s] for s in FAILED)


def monday(pull: Pull, zone: ZoneInfo) -> date:
    """The Monday of the ISO week the PR was merged in, by the calendar of `zone`."""
    day = pull.merged_at.astimezone(zone).date()
    return day - timedelta(days=day.weekday())


def week_label(day: date) -> str:
    iso = day.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def tally(report: Report, key: Callable[[Pull], _T]) -> dict[_T, Tally]:
    rows: dict[_T, Tally] = {}
    for pull in report.pulls:
        row = rows.setdefault(key(pull), Tally())
        row.merged += 1
        row.reverts += is_revert(pull.title)
        if attribution := report.attributions.get(pull.id):
            row.fixes += 1
            row.statuses[attribution.status] += 1
    return rows


def _total(report: Report) -> Tally:
    return tally(report, lambda _: "").get("", Tally())


def _weeks(report: Report) -> dict[date, Tally]:
    rows = tally(report, lambda p: monday(p, report.zone))
    first = report.since - timedelta(days=report.since.weekday())
    for week in range((report.until - first).days // 7 + 1):
        rows.setdefault(first + timedelta(days=7 * week), Tally())  # a week without a merge is a real zero
    return dict(sorted(rows.items()))


def _repos(report: Report) -> list[tuple[str, Tally]]:
    return sorted(tally(report, lambda p: p.repo).items(), key=lambda item: (-item[1].merged, item[0]))


def _unavailable(report: Report) -> list[dict[str, object]]:
    """Repos with a fix that could not be attributed, and the first reason: those fixes are gaps, never zeros."""
    reasons: dict[str, list[str]] = {}
    for pull in report.pulls:
        attribution = report.attributions.get(pull.id)
        if attribution and attribution.status in FAILED:
            reasons.setdefault(pull.repo, []).append(f"{attribution.status}: {attribution.detail}")
    return [{"repo": repo, "fixes": len(found), "reason": found[0]} for repo, found in sorted(reasons.items())]


def _stamp(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _counts(row: Tally) -> dict[str, object]:
    status_counts = {s: row.statuses[s] for s in STATUSES}
    return {
        "merged": row.merged,
        "fixes": row.fixes,
        "fix_share": None if row.fix_share is None else round(row.fix_share, 4),
        "reverts": row.reverts,
        "attribution": status_counts,
    }


def _intro(intro: Intro) -> dict[str, object]:
    return {
        "number": intro.number,
        "title": intro.title,
        "author": intro.author,
        "merged_at": _stamp(intro.merged_at),
        "merge_commit": intro.merge_commit,
    }


def _fix(pull: Pull, a: Attribution, zone: ZoneInfo) -> dict[str, object]:
    return {
        "repo": pull.repo,
        "number": pull.number,
        "title": pull.title,
        "merged_at": _stamp(pull.merged_at),
        "week": week_label(monday(pull, zone)),
        "account": pull.account,
        "status": a.status,
        "detail": a.detail,
        "commit": a.commit,
        "share": a.share,
        "ranges": a.ranges,
        "introduced_by": None if a.intro is None else _intro(a.intro),
        "days_to_fix": None if a.intro is None else (pull.merged_at - a.intro.merged_at).days,
    }


def as_json(report: Report) -> dict[str, object]:
    return {
        "window": {"since": report.since.isoformat(), "until": report.until.isoformat(), "timezone": report.zone.key},
        "accounts": list(report.accounts),
        "totals": _counts(_total(report)),
        "weeks": [{"week": week_label(d), "monday": d.isoformat(), **_counts(t)} for d, t in _weeks(report).items()],
        "repos": [{"repo": r, **_counts(t)} for r, t in _repos(report)],
        "fixes": [_fix(p, report.attributions[p.id], report.zone) for p in report.pulls if p.id in report.attributions],
        "unavailable": _unavailable(report),
        "notes": list(report.notes),
    }


def _table(title: str, rows: Iterable[tuple[str, Tally]]) -> list[str]:
    lines = [
        f"| {title} | Merged | Fixes | Fix % | Reverts | ok | other author | direct push | no old lines | not attributed |",
        "|---|" + "--:|" * 9,
    ]
    for label, t in rows:
        share = "-" if t.fix_share is None else f"{t.fix_share:.1%}"
        s = t.statuses
        cells = (
            label,
            t.merged,
            t.fixes,
            share,
            t.reverts,
            s["ok"],
            s["intro-other-author"],
            s["intro-direct-push"],
            s["no-old-lines"],
            t.failed,
        )
        lines.append("| " + " | ".join(str(c) for c in cells) + " |")
    return [*lines, ""]


def as_markdown(report: Report) -> list[str]:
    lines = [
        f"# Outcomes {report.since} to {report.until} ({report.zone.key})",
        "",
        f"Accounts: {', '.join(report.accounts)}.",
        "",
    ]
    lines += _table("Total", [("all", _total(report))])
    lines += _table("ISO week", [(f"{week_label(d)} ({d})", t) for d, t in _weeks(report).items()])
    lines += _table("Repo", _repos(report))
    if unavailable := _unavailable(report):
        lines += ["## Not attributed: a gap, not a zero", ""]
        lines += [f"- {u['repo']}: {u['fixes']} fix(es). {u['reason']}" for u in unavailable]
        lines.append("")
    if report.notes:
        lines += ["## Notes", ""]
        lines += [f"- {note}" for note in report.notes]
    return lines
