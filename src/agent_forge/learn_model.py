"""What `forge learn` asks of models, GitHub and the bench: the prompts and their replies, the rule drafted from a miss, and the
production services behind the seams `learn.py` runs on (a test replaces each of them).

A model's reply is data, never trusted: each reply is parsed against its schema, and a reply that does not fit is a failed step
with the reason, not a guess.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import tempfile
import textwrap
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from . import bench, checklist, outcomes
from .learn_state import LearnError
from .profile import Learn, Profile

MODEL_SECONDS = 1800.0  # one model call; unmeasured: the review eval's judge calls took under a minute
DIFF_CHARS = (
    120_000  # characters of one diff sent to a model, unless [learn] diff_chars says otherwise; unmeasured, cuts are logged
)
BODY_CHARS = 6_000  # characters of a PR description sent to a model; unmeasured, cuts are logged
CATEGORIES = ("code-defect", "spec-change", "misattributed", "external")
SEVERITIES = ("low", "medium", "high")
ENFORCEMENTS = checklist.ENFORCEMENTS
RULE_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class ModelError(Exception):
    """A model call failed. `cost` is what it spent anyway: the budget counts it.

    `capped`: omp stopped it at the `--max-cost` it was given, which is what was left of the run's budget. The budget ran
    out, not the question: the fix is not to blame, and the step waits for a run with budget.
    """

    def __init__(self, reason: str, cost: float = 0.0, capped: bool = False) -> None:
        super().__init__(reason)
        self.cost = cost
        self.capped = capped


class ReplyError(Exception):
    """A model answered, but not with what was asked: the step fails with this reason."""


class ReplayError(Exception):
    """The replay of a review did not give a verdict. `cost` is what it spent anyway."""

    def __init__(self, reason: str, cost: float = 0.0) -> None:
        super().__init__(reason)
        self.cost = cost


@dataclass(frozen=True)
class Reply:
    text: str
    cost: float  # USD, read from the call's transcript


Ask = Callable[[str, str, float], Reply]  # prompt, what for, spending cap in USD; raises ModelError


@dataclass(frozen=True)
class Material:
    """What a model reads about one fix: both pull requests, and the size of the one that introduced the bug."""

    fix_title: str
    fix_body: str
    fix_diff: str
    intro_title: str
    intro_body: str
    intro_diff: str
    intro_lines: int  # added + deleted lines of the introducing PR, as GitHub counts them


@dataclass(frozen=True)
class Replayed:
    caught: bool
    cost: float  # the review and its judge
    finding: str | None  # the finding the judge matched to the defect
    run_dir: str


# --- replies ---------------------------------------------------------------------------------------


def json_object(text: str) -> dict[str, object]:
    """The JSON object in a reply: from the first `{` to the last `}`."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ReplyError(f"no JSON object in the reply: {text.strip()[-300:]!r}")
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError as e:
        raise ReplyError(f"the reply is not valid JSON ({e}): {text.strip()[-300:]!r}") from e
    if not isinstance(data, dict):
        raise ReplyError(f"expected a JSON object, got {data!r}"[:300])
    return cast(dict[str, object], data)


def _text(data: Mapping[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ReplyError(f"`{key}` must be a non-empty string, got {value!r}"[:300])
    return value.strip()


def _texts(value: object, key: str, at_least: int = 0) -> tuple[str, ...]:
    if value is None:
        value = []
    items = cast(list[object], value) if isinstance(value, list) else None
    if items is None or not all(isinstance(i, str) and i.strip() for i in items) or len(items) < at_least:
        raise ReplyError(f"`{key}` must be a list of {at_least or 0} or more non-empty strings, got {value!r}"[:300])
    return tuple(cast(str, i).strip() for i in items)


@dataclass(frozen=True)
class Label:
    category: str
    visible_in_diff: bool
    defect: str
    location: tuple[str, ...]
    trigger: str
    severity: str
    match: str

    @property
    def usable(self) -> bool:
        """A code defect a reader of the introducing diff could have seen: the only kind that makes an eval case."""
        return self.category == "code-defect" and self.visible_in_diff

    def as_json(self) -> dict[str, object]:
        return {
            "defect": self.defect,
            "location": list(self.location),
            "trigger": self.trigger,
            "severity": self.severity,
            "match": self.match,
        }


def parse_label(text: str) -> Label:
    data = json_object(text)
    category, visible = data.get("category"), data.get("visible_in_diff")
    if category not in CATEGORIES:
        raise ReplyError(f"`category` must be one of {', '.join(CATEGORIES)}, got {category!r}")
    if not isinstance(visible, bool):
        raise ReplyError(f"`visible_in_diff` must be true or false, got {visible!r}")
    severity = data.get("severity")
    if severity not in SEVERITIES:
        raise ReplyError(f"`severity` must be one of {', '.join(SEVERITIES)}, got {severity!r}")
    return Label(
        cast(str, category),
        visible,
        _text(data, "defect"),
        _texts(data.get("location"), "location", at_least=1),
        _text(data, "trigger"),
        cast(str, severity),
        _text(data, "match"),
    )


@dataclass(frozen=True)
class Rule:
    """A checklist item as a model drafts it: the fields of `checklist.yml` except the evidence, which is the fixes."""

    id: str
    title: str
    check: str
    paths: tuple[str, ...]
    diff: tuple[str, ...]
    repos: tuple[str, ...]
    enforcement: str
    guard: str | None

    def as_json(self) -> dict[str, object]:
        return {
            "id": self.id,
            "title": self.title,
            "check": self.check,
            "paths": list(self.paths),
            "diff": list(self.diff),
            "repos": list(self.repos),
            "enforcement": self.enforcement,
            "guard": self.guard,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, object]) -> Rule:
        guard = data.get("guard")
        return cls(
            _text(data, "id"),
            _text(data, "title"),
            _text(data, "check"),
            _texts(data.get("paths"), "paths"),
            _texts(data.get("diff"), "diff"),
            _texts(data.get("repos"), "repos"),
            _text(data, "enforcement"),
            guard if isinstance(guard, str) and guard.strip() else None,
        )


def parse_rule(text: str) -> Rule | str:
    """The drafted rule, or the id of the existing item that already checks the defect."""
    data = json_object(text)
    if (covered := data.get("covered_by")) is not None:
        if not isinstance(covered, str) or not covered.strip():
            raise ReplyError(f"`covered_by` must be an item id, got {covered!r}")
        return covered.strip()
    trigger = data.get("trigger")
    if not isinstance(trigger, dict):
        raise ReplyError(f"`trigger` must be an object with paths, diff and repos, got {trigger!r}"[:300])
    trigger = cast(dict[str, object], trigger)
    rule = Rule(
        _text(data, "id"),
        " ".join(_text(data, "title").split()),
        " ".join(_text(data, "check").split()),
        _texts(trigger.get("paths"), "trigger.paths"),
        _texts(trigger.get("diff"), "trigger.diff"),
        _texts(trigger.get("repos"), "trigger.repos"),
        _text(data, "enforcement"),
        None,
    )
    if not RULE_ID.fullmatch(rule.id):
        raise ReplyError(f"`id` must be kebab-case, got {rule.id!r}")
    if rule.enforcement not in ENFORCEMENTS:
        raise ReplyError(f"`enforcement` must be one of {', '.join(ENFORCEMENTS)}, got {rule.enforcement!r}")
    if not (rule.paths or rule.diff):
        raise ReplyError("the trigger has neither paths nor diff regexes, so it would never match")
    return rule


def parse_same_as(text: str, pending: Sequence[str]) -> str | None:
    data = json_object(text)
    if "same_as" not in data:
        raise ReplyError(f"the reply has no `same_as`: {text.strip()[-300:]!r}")
    answer = data["same_as"]
    if answer is None:
        return None
    if not isinstance(answer, str) or answer not in pending:
        raise ReplyError(f"`same_as` must be null or one of {', '.join(pending)}, got {answer!r}")
    return answer


# --- the rule as YAML ---------------------------------------------------------------------------------


def _quoted(text: str) -> str:
    if "\n" in text or "\r" in text:
        raise ReplyError(f"a line break where YAML needs one line: {text[:80]!r}")
    return "'" + text.replace("'", "''") + "'"


def render_item(rule: Rule, evidence: Sequence[str]) -> str:
    """The rule as the block `checklist.yml` holds an item in. Reading it back through `checklist.load` is the proof."""
    lines = [f"  - id: {rule.id}", f"    title: {_quoted(rule.title)}", "    trigger:"]
    for key, values in (("paths", rule.paths), ("diff", rule.diff), ("repos", rule.repos)):
        if values:
            lines += [f"      {key}:", *(f"        - {_quoted(v)}" for v in values)]
    lines += ["    check: >-", *(f"      {line}" for line in textwrap.wrap(rule.check, 116, break_long_words=False))]
    lines += ["    evidence:", *(f"      - {_quoted(e)}" for e in evidence)]
    lines.append(f"    enforcement: {rule.enforcement}")
    if rule.guard:
        lines.append(f"    guard: {_quoted(rule.guard)}")
    return "\n".join(lines) + "\n"


def appended(text: str, block: str) -> str:
    """The checklist text with one more item at the end of its list. An empty `items: []` becomes the list the item opens."""
    text = re.sub(r"^items:[ \t]*\[[ \t]*\][ \t]*$", "items:", text, flags=re.M)
    return text.rstrip("\n") + "\n\n" + block if text.strip() else block


def check_rule(rule: Rule, evidence: Sequence[str], diff: str, repo: str) -> None:
    """Raises ReplyError unless the rule loads as a checklist item and its trigger fires on the diff that introduced the bug."""
    document = "version: 1\nitems:\n" + render_item(rule, evidence)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / checklist.FILE
        path.write_text(document, encoding="utf-8")
        try:
            items = checklist.load(path)
        except checklist.ChecklistError as e:
            raise ReplyError(f"the drafted rule is not a valid checklist item: {e}") from e
    (item,) = items
    read_back = (item.id, item.title, item.check, tuple(g.source for g in item.paths), tuple(r.pattern for r in item.diff))
    if read_back != (rule.id, rule.title, rule.check, rule.paths, rule.diff) or item.repos != rule.repos:
        raise ReplyError("the drafted rule did not survive being written as YAML and read back")
    if not checklist.match(items, checklist.parse_diff(diff), repo):
        raise ReplyError("the drafted trigger does not match the diff that introduced the bug, so it would not have fired")


# --- prompts ---------------------------------------------------------------------------------------


def clip(text: str, limit: int, log: Callable[[str], None], what: str) -> str:
    if len(text) <= limit:
        return text
    log(f"  {what}: {len(text)} characters, cut to {limit}")
    return text[:limit] + f"\n[cut after {limit} characters]"


LABEL = """You label one defect for a code-review benchmark. Two pull requests of one repository follow: INTRODUCING, merged \
first, and FIX, merged later. `git blame` says FIX changed or deleted lines that INTRODUCING wrote. Decide what FIX repaired, \
and describe the defect so that a grader who reads only your description can tell whether a review found it.

Answer with one JSON object and nothing else, with these keys:
- "category": "code-defect" when INTRODUCING's code was wrong the day it merged: wrong logic, an unhandled edge case or error \
path, a broken contract with other code, a data, concurrency or security problem. "spec-change" when INTRODUCING did what \
was asked and the requirement changed afterwards. "misattributed" when FIX does not repair INTRODUCING's own work: the blame \
points at the wrong pull request, or INTRODUCING only moved, renamed or reformatted the lines. "external" when the cause is \
third-party behaviour or production data INTRODUCING could not have known.
- "visible_in_diff": true only when a careful reader of INTRODUCING's diff, with the code around it, could have seen the \
defect before merge. False when it shows only in running code, in data, or in files outside the diff.
- "defect": the mechanism in 2 to 4 sentences: what INTRODUCING does wrong, and what goes wrong because of it.
- "location": a list of "path: function or symbol", where INTRODUCING's code is wrong.
- "trigger": the input or situation that makes it fail, in one sentence.
- "severity": "low", "medium" or "high": the harm when it fails.
- "match": what a review finding must say to count as having found this defect (the mechanism, at the place), then what does \
NOT count (a generic remark about the same file, or a smaller issue next to it).

Write about the code, not the pull requests: no pull request numbers, no "INTRODUCING" or "FIX", no author names. Use no \
client, customer, partner, venue or person names: write "the customer" or "the venue". Fill every key even when the category \
is not "code-defect", briefly.

REPOSITORY
{repo}

INTRODUCING: {intro_title}
{intro_body}

DIFF OF INTRODUCING
{intro_diff}

FIX: {fix_title}
{fix_body}

DIFF OF FIX
{fix_diff}
"""

RULE = """A code review of the pull request below missed a defect that a later fix repaired. Write the checklist rule a \
reviewer should have had, so that the next change with this problem is checked.

A rule has an `id` (kebab-case), a one-line `title`, a `trigger` that makes it apply to a diff, and a `check`: what the \
reviewer verifies. Plain code reads the trigger, never a model. `paths` are globs on the changed files (`**/cron/**`, `*.sql`: \
`*` stays inside one directory, `**` spans directories). `diff` are Python regexes, each searched in every added line on its \
own. `repos` ("owner/name") restricts the rule to those repositories: leave it out unless the problem is specific to one. The \
rule applies when any glob matches a changed file or any regex matches an added line.

Write the rule for the CLASS of defect, not for this instance: the check names the mechanism and what to look for, in words that \
fit other code and other repositories. The trigger must fire on the diff below (that is verified) and on few ordinary changes: \
a regex for a very common token fires on every pull request and teaches the reviewer to skip the rule. Prefer a few exact \
regexes to many loose ones. `enforcement` says where the rule is enforced today: "prose" (nowhere but this checklist), unless \
a lint rule, test or hook already catches the class.

The checklist already holds {count} rules:
{existing}
When one of them already checks this defect, answer {{"covered_by": "<its id>"}} and nothing else.

Otherwise answer with one JSON object and nothing else:
{{"id": "...", "title": "...", "trigger": {{"paths": [...], "diff": [...]}}, "check": "...", "enforcement": "prose"}}
Leave out `paths`, `diff` or `repos` when you have none; one of `paths` and `diff` must be there. Use no client, customer, \
partner or person names.

THE DEFECT
{defect}
Where: {location}
Fails when: {trigger}

THE DIFF OF THE PULL REQUEST THAT SHIPPED IT (the trigger must match it)
{diff}
"""

SAME = """Two review rules are the same rule when a reviewer who followed one would catch what the other checks: they differ \
in wording, or in how much of the same ground they cover. These rules are pending:
{pending}

NEW RULE
id: {id}
title: {title}
check: {check}

Is the new rule the same rule as one of the pending ones? Answer with one JSON object and nothing else: \
{{"same_as": "<id of that pending rule>"}} when it is, {{"same_as": null}} when it is not.
"""


def label_prompt(repo: str, material: Material) -> str:
    return LABEL.format(
        repo=repo,
        intro_title=material.intro_title,
        intro_body=material.intro_body or "(no description)",
        intro_diff=material.intro_diff,
        fix_title=material.fix_title,
        fix_body=material.fix_body or "(no description)",
        fix_diff=material.fix_diff,
    )


def rule_prompt(defect: str, location: Sequence[str], trigger: str, diff: str, existing: Sequence[tuple[str, str]]) -> str:
    return RULE.format(
        count=len(existing),
        existing="\n".join(f"- {i}: {t}" for i, t in existing) or "(none)",
        defect=defect,
        location="; ".join(location),
        trigger=trigger,
        diff=diff,
    )


def same_prompt(rule: Rule, pending: Sequence[Rule]) -> str:
    listed = "\n".join(f"- id: {p.id}\n  title: {p.title}\n  check: {p.check}" for p in pending)
    return SAME.format(pending=listed, id=rule.id, title=rule.title, check=rule.check)


# --- production services --------------------------------------------------------------------------------


def slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-") or "x"


class OmpAsk:
    """One tool-less omp call per question, as the review judge makes them; the transcript is kept next to the ledger."""

    def __init__(self, model: str, root: Path, env: Mapping[str, str], process: bench.Process) -> None:
        self.model, self.root, self.env, self.process = model, root, env, process
        self.calls = 0

    def __call__(self, prompt: str, purpose: str, cap: float) -> Reply:
        self.calls += 1
        session = self.root / f"{self.calls:03d}-{slug(purpose)}"
        session.mkdir(parents=True, exist_ok=True)
        overlay = session / "config.yml"
        overlay.write_text("providers:\n  cacheRetention: none\n", encoding="utf-8")  # a one-shot call never reads its cache
        omp = shutil.which("omp", path=self.env.get("PATH")) or "omp"
        argv = [
            omp, "-p", "--no-tools", "--session-dir", str(session), "--config", str(overlay), "--no-skills", "--no-rules",
            "--no-context-files", "--no-extensions", "--no-title", "--model", self.model, "--max-cost", f"{cap:.6f}", prompt,
        ]  # fmt: skip
        try:
            code, output = self.process(argv, session, self.env, MODEL_SECONDS)
        except bench.BenchError as e:
            raise ModelError(str(e)) from e
        cost = bench.session_cost(session)
        if code != 0:
            why = {bench.MAX_COST_EXIT: "it reached its spending cap", bench.TIMED_OUT: "it timed out"}.get(code, "it failed")
            raise ModelError(f"omp exited {code} ({why}): {output.strip()[-300:]}", cost, capped=code == bench.MAX_COST_EXIT)
        return Reply(output.strip(), cost)


class GatherError(Exception):
    """What a model needs to read about a fix is not there, for good."""


class Gatherer:
    """Reads both pull requests of a fix: descriptions from GitHub, diffs from the clone. An OutcomesError is a source down."""

    def __init__(self, gh: outcomes.GitHub, diff_chars: int, log: Callable[[str], None]) -> None:
        self.gh, self.diff_chars, self.log = gh, diff_chars, log

    def __call__(self, fix: outcomes.Pull, intro: outcomes.Intro, clone: Path) -> Material:
        if intro.merge_commit is None:
            raise GatherError(f"GitHub names no merge commit for {fix.repo}#{intro.number}, the PR that introduced the bug")
        host = self.gh.host
        fix_title, fix_body = self.gh.pull_text(fix.account, fix.repo, fix.number)
        intro_title, intro_body = self.gh.pull_text(fix.account, fix.repo, intro.number)
        added, deleted = outcomes.diff_stat(host, clone, intro.merge_commit)
        return Material(
            fix_title or fix.title,
            clip(fix_body, BODY_CHARS, self.log, "fix description"),
            clip(outcomes.commit_diff(host, clone, fix.merge_commit), self.diff_chars, self.log, "fix diff"),
            intro_title or intro.title,
            clip(intro_body, BODY_CHARS, self.log, "introducing description"),
            clip(outcomes.commit_diff(host, clone, intro.merge_commit), self.diff_chars, self.log, "introducing diff"),
            added + deleted,
        )


def _fill(template: str, **values: str) -> str:
    for name, value in values.items():
        template = template.replace("{" + name + "}", shlex.quote(value))
    return template


class Replayer:
    """The adopted review arm on the PR that introduced a bug, exactly as the review suite runs it, graded by the judge."""

    def __init__(
        self,
        prof: Profile,
        learn: Learn,
        state_dir: Path,
        env: Mapping[str, str],
        process: bench.Process,
        log: Callable[[str], None],
    ) -> None:
        self.learn, self.root, self.env, self.process, self.log = learn, state_dir / "learn" / "replays", env, process, log
        self.suite = bench.load(prof.root, learn.suite)
        arm = next((a for a in self.suite.arms if a.name == learn.arm), None)
        if arm is None:
            raise LearnError(
                f"bench/{learn.suite}.toml has no arm {learn.arm!r}; it has {', '.join(a.name for a in self.suite.arms)}"
            )
        prompts = {t.prompt for t in self.suite.tasks}
        if len(prompts) != 1:
            raise LearnError(f"the tasks of bench/{learn.suite}.toml do not share one prompt, so there is none to replay with")
        self.arm, self.prompt = arm, prompts.pop()

    @property
    def cap(self) -> float:
        """USD one review may cost at most (the suite's cap, passed to omp); its judge comes on top."""
        return self.suite.max_cost

    def __call__(self, case: Mapping[str, object], clone: Path, sha: str) -> Replayed:
        case_id, repo = str(case["id"]), str(case["repo"])
        work = self.root / slug(case_id)
        shutil.rmtree(work, ignore_errors=True)  # a retry starts clean
        work.mkdir(parents=True)
        case_file = work / "case.json"
        case_file.write_text(json.dumps(case, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        task = bench.Task(
            name=case_id,
            prompt=self.prompt,
            check=_fill(self.learn.judge, case=str(case_file), case_id=case_id),
            setup=_fill(self.learn.setup, clone=str(clone), sha=sha, repo=repo),
            checks={},
            fixture=None,
            repo=clone,
            ref=sha,
        )
        try:
            results = bench.run(self.suite, [(task, self.arm, 1)], work, work / "results.jsonl", self.env, self.process, self.log)
        except bench.BenchError as e:
            raise ReplayError(str(e)) from e
        result, run_dir = results[0], work / f"001-{task.name}-{self.arm.name}-1"
        cost = result.cost + bench.session_cost(run_dir / "judge")
        if not bench.ran(result):
            raise ReplayError(f"omp exited with {result.omp_exit}; see {run_dir / 'omp.log'}", cost)
        if result.omp_exit != 0:
            limit = "its spending cap" if result.omp_exit == bench.MAX_COST_EXIT else "its time limit"
            raise ReplayError(f"the review stopped at {limit}, so a miss would prove nothing; see {run_dir / 'omp.log'}", cost)
        verdict = _verdict(run_dir / "check.log")
        if verdict is None:
            raise ReplayError(f"the judge gave no verdict ({_tail(run_dir / 'check.log')!r}); see {run_dir / 'check.log'}", cost)
        caught = verdict.get("caught")
        if not isinstance(caught, bool) or caught != result.solved:
            raise ReplayError(
                f"the judge's verdict {verdict!r} and its exit status disagree; see {run_dir / 'check.log'}"[:400], cost
            )
        finding = verdict.get("finding")
        return Replayed(caught, cost, finding if isinstance(finding, str) else None, str(run_dir))


def _tail(log: Path) -> str:
    return log.read_text(encoding="utf-8", errors="replace").strip()[-300:] if log.is_file() else ""


def _verdict(log: Path) -> dict[str, object] | None:
    """The judge prints its verdict as the last JSON line of the check log."""
    if not log.is_file():
        return None
    for line in reversed(log.read_text(encoding="utf-8", errors="replace").splitlines()):
        if line.startswith("{"):
            try:
                found = json.loads(line)
            except json.JSONDecodeError:
                return None
            return cast(dict[str, object], found) if isinstance(found, dict) else None
    return None
