"""The parts of `forge learn` that talk to models, GitHub and the bench: replies are parsed, never trusted."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import write_profile

from agent_forge import bench, checklist, learn_model, outcomes, profile
from agent_forge.learn_model import (
    Gatherer,
    ModelError,
    OmpAsk,
    Replayer,
    ReplayError,
    ReplyError,
    Rule,
    check_rule,
    parse_label,
    parse_rule,
    parse_same_as,
    render_item,
)
from agent_forge.learn_state import LearnError

LABEL = {
    "category": "code-defect",
    "visible_in_diff": True,
    "defect": "The handler starts the audit write without awaiting it.",
    "location": ["app/route.ts: POST"],
    "trigger": "Any call on a serverless runtime.",
    "severity": "medium",
    "match": "The finding must say the write is fire-and-forget. Not counting: a remark about the catch.",
}
RULE = {
    "id": "await-the-audit-write",
    "title": "A write started in a handler is awaited before the response",
    "trigger": {"paths": ["**/route.ts"], "diff": [r"saveAuditLog\("]},
    "check": "Every promise a request handler starts is awaited, or handed to a waitUntil, before it returns.",
    "enforcement": "prose",
}
DIFF = (
    "diff --git a/app/route.ts b/app/route.ts\n--- a/app/route.ts\n+++ b/app/route.ts\n"
    "@@ -1,2 +1,3 @@\n a\n+  saveAuditLog(req)\n b\n"
)


def reply(data: object) -> str:
    return "Here is the answer:\n```json\n" + json.dumps(data) + "\n```\n"


# --- replies --------------------------------------------------------------------------------------


def test_the_json_object_is_found_inside_prose_and_fences() -> None:
    assert learn_model.json_object('ok {"a": {"b": 1}} done') == {"a": {"b": 1}}
    for text in ("no object here", "{not json}", "[1, 2]", '{"a": 1'):
        with pytest.raises(ReplyError):
            learn_model.json_object(text)


def test_a_label_is_read_field_by_field() -> None:
    label = parse_label(reply(LABEL))

    assert (label.category, label.visible_in_diff, label.severity) == ("code-defect", True, "medium")
    assert label.usable and label.as_json()["location"] == ["app/route.ts: POST"]
    assert not parse_label(reply({**LABEL, "category": "spec-change"})).usable
    assert not parse_label(reply({**LABEL, "visible_in_diff": False})).usable


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"category": "bug"}, "`category` must be one of"),
        ({"visible_in_diff": "yes"}, "`visible_in_diff` must be true or false"),
        ({"severity": "critical"}, "`severity` must be one of"),
        ({"defect": " "}, "`defect` must be a non-empty string"),
        ({"location": []}, "`location` must be a list"),
        ({"location": "app/route.ts"}, "`location` must be a list"),
        ({"match": None}, "`match` must be a non-empty string"),
    ],
)
def test_a_label_that_does_not_fit_the_schema_is_refused_with_the_reason(change: dict[str, object], problem: str) -> None:
    with pytest.raises(ReplyError, match=problem):
        parse_label(reply({**LABEL, **change}))


def test_a_rule_is_read_or_the_item_that_already_covers_it() -> None:
    rule = parse_rule(reply(RULE))

    assert isinstance(rule, Rule)
    assert (rule.id, rule.paths, rule.diff, rule.repos, rule.enforcement) == (
        RULE["id"],
        ("**/route.ts",),
        (r"saveAuditLog\(",),
        (),
        "prose",
    )
    assert parse_rule(reply({"covered_by": " no-fire-and-forget "})) == "no-fire-and-forget"
    assert Rule.from_json(rule.as_json()) == rule


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"id": "Await The Write"}, "kebab-case"),
        ({"enforcement": "vibes"}, "`enforcement` must be one of"),
        ({"trigger": {}}, "neither paths nor diff"),
        ({"trigger": "everything"}, "`trigger` must be an object"),
        ({"trigger": {"paths": "**/x"}}, "`trigger.paths` must be a list"),
        ({"check": ""}, "`check` must be a non-empty string"),
        ({"covered_by": ""}, "`covered_by` must be an item id"),
    ],
)
def test_a_rule_that_does_not_fit_the_schema_is_refused_with_the_reason(change: dict[str, object], problem: str) -> None:
    with pytest.raises(ReplyError, match=problem):
        parse_rule(reply({**RULE, **change}))


def test_a_same_rule_verdict_names_a_pending_rule_or_nothing() -> None:
    assert parse_same_as(reply({"same_as": None}), ["a", "b"]) is None
    assert parse_same_as(reply({"same_as": "b"}), ["a", "b"]) == "b"
    for text in (reply({"same_as": "c"}), reply({"same_as": 3}), reply({"other": 1})):
        with pytest.raises(ReplyError, match="same_as"):
            parse_same_as(text, ["a", "b"])


# --- the rule as YAML ----------------------------------------------------------------------------


def awkward_rule() -> Rule:
    return Rule(
        id="quote-it-all",
        title="Don't trust a user's 'quoted' value: it may hold # or a colon: here",
        check='Verify that `x: y` and "z" and a backslash \\ survive, as does a long sentence '
        + "word " * 40
        + "and é ü 日本語.",
        paths=("**/it's/*.ts", "src/[id]/**"),
        diff=(r"\bfoo\('it''s'\)", r"^\+?\s*#\s*TODO: (?:fix|remove)", "a: b"),
        repos=("acme/shop",),
        enforcement="test",
        guard="a test: it's checked 'there'",
    )


def test_a_rule_written_as_yaml_reads_back_as_the_same_item(tmp_path: Path) -> None:
    rule = awkward_rule()
    path = tmp_path / "checklist.yml"
    path.write_text("version: 1\nitems:\n" + render_item(rule, ["acme/shop#12", "acme/shop#30"]), encoding="utf-8")

    (item,) = checklist.load(path)

    assert (item.id, item.title, item.check) == (rule.id, rule.title, rule.check)
    assert tuple(g.source for g in item.paths) == rule.paths and tuple(r.pattern for r in item.diff) == rule.diff
    assert (item.repos, item.evidence, item.enforcement, item.guard) == (
        rule.repos,
        ("acme/shop#12", "acme/shop#30"),
        "test",
        rule.guard,
    )


def test_appending_a_rule_leaves_the_file_as_it_was_and_loads(tmp_path: Path) -> None:
    existing = "# the checklist\nversion: 1\nitems:\n  - id: first\n    title: First\n    trigger:\n      paths: ['**/x']\n"
    existing += "    check: c\n"
    existing += "    evidence: [acme/shop#1]\n    enforcement: prose\n\n# a closing comment\n"
    path = tmp_path / "checklist.yml"
    text = learn_model.appended(existing, render_item(awkward_rule(), ["acme/shop#12"]))
    path.write_text(text, encoding="utf-8")

    assert text.startswith(existing.rstrip("\n"))
    assert [i.id for i in checklist.load(path)] == ["first", "quote-it-all"]


def test_a_rule_is_checked_against_the_diff_that_introduced_the_bug() -> None:
    rule = parse_rule(reply(RULE))
    assert isinstance(rule, Rule)

    check_rule(rule, ["acme/app#7"], DIFF, "acme/app")  # fires: no error
    quiet = replace(rule, diff=(r"neverWritten\(",), paths=("**/*.py",))
    with pytest.raises(ReplyError, match="does not match the diff that introduced the bug"):
        check_rule(quiet, ["acme/app#7"], DIFF, "acme/app")
    elsewhere = replace(rule, repos=("acme/other",))
    with pytest.raises(ReplyError, match="does not match the diff"):
        check_rule(elsewhere, ["acme/app#7"], DIFF, "acme/app")
    broken = replace(rule, diff=("saveAuditLog(",))  # an unbalanced parenthesis
    with pytest.raises(ReplyError, match="not a valid checklist item"):
        check_rule(broken, ["acme/app#7"], DIFF, "acme/app")


# --- a model call ---------------------------------------------------------------------------------


class FakeOmp:
    """Plays omp for `OmpAsk`: records the call, writes a transcript with a cost, answers or fails."""

    def __init__(self, text: str = "ok", code: int = 0, cost: float = 0.25) -> None:
        self.text, self.code, self.cost = text, code, cost
        self.calls: list[tuple[list[str], Path]] = []

    def __call__(self, argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> tuple[int, str]:
        self.calls.append((list(argv), cwd))
        sessions = Path(argv[argv.index("--session-dir") + 1])
        usage = {"input": 10, "output": 5, "cost": {"total": self.cost}}
        line = {"type": "message", "id": "a1", "message": {"role": "assistant", "usage": usage}}
        (sessions / "main.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")
        return self.code, self.text


def test_a_model_call_is_tool_less_capped_and_costed_from_its_transcript(tmp_path: Path) -> None:
    omp = FakeOmp("the answer")
    ask = OmpAsk("anthropic/opus:low", tmp_path / "calls", {"PATH": "/usr/bin"}, omp)

    answer = ask("PROMPT", "label acme/app#7", 1.5)

    assert (answer.text, answer.cost) == ("the answer", 0.25)
    argv, _ = omp.calls[0]
    assert argv[1:3] == ["-p", "--no-tools"] and argv[-1] == "PROMPT"
    assert argv[argv.index("--model") + 1] == "anthropic/opus:low" and argv[argv.index("--max-cost") + 1] == "1.500000"
    assert {"--no-skills", "--no-rules", "--no-context-files", "--no-extensions"} <= set(argv)
    assert (tmp_path / "calls/001-label-acme-app-7/main.jsonl").is_file()  # the transcript stays, with the cost


def test_a_failed_model_call_still_reports_what_it_spent(tmp_path: Path) -> None:
    ask = OmpAsk("m", tmp_path, {}, FakeOmp("partial", code=bench.MAX_COST_EXIT, cost=0.4))

    with pytest.raises(ModelError, match="reached its spending cap") as capped:
        ask("p", "x", 0.4)
    assert capped.value.cost == 0.4
    with pytest.raises(ModelError, match=r"omp exited 1 .it failed.: boom") as failed:
        OmpAsk("m", tmp_path, {}, FakeOmp("boom", code=1, cost=0.1))("p", "x", 1)
    assert failed.value.cost == 0.1


def test_only_a_call_stopped_at_its_spending_cap_is_marked_capped(tmp_path: Path) -> None:
    """`OmpAsk` passes what is left of the run's budget as the cap: a call stopped there says the budget ran out."""
    for code, capped in ((bench.MAX_COST_EXIT, True), (1, False), (bench.TIMED_OUT, False)):
        with pytest.raises(ModelError) as error:
            OmpAsk("m", tmp_path, {}, FakeOmp("", code=code, cost=0.1))("p", "x", 1)
        assert (error.value.capped, error.value.cost) == (capped, 0.1), code


# --- the replay -----------------------------------------------------------------------------------


def git(repo: Path, *args: str) -> str:
    env = {"PATH": os.environ["PATH"], "HOME": str(repo.parent), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    flags = ["-c", "user.name=t", "-c", "user.email=t@t.invalid", "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main"]
    done = subprocess.run(["git", "-C", str(repo), *flags, *args], env=env, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def make_clone(tmp_path: Path) -> tuple[Path, str]:
    """A repository with two commits: the second is "the PR", and its diff against the first is what is reviewed."""
    clone = tmp_path / "clones/acme__app.git"
    clone.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(clone)], check=True, capture_output=True)
    (clone / "route.ts").write_text("export async function POST() {}\n", encoding="utf-8")
    git(clone, "add", "-A")
    git(clone, "commit", "-q", "-m", "base")
    (clone / "route.ts").write_text("export async function POST() { saveAuditLog() }\n", encoding="utf-8")
    git(clone, "commit", "-qam", "feat: audit log\n\nSaves every request.")
    return clone, git(clone, "rev-parse", "HEAD")


def learn_profile(tmp_path: Path) -> profile.Profile:
    bench_toml = (
        'model = "m-review"\nmax_cost = 2.0\ntimeout = 60\nrepeats = 1\n'
        '[[arm]]\nname = "bare"\nomp_args = ["--no-skills"]\n[[arm]]\nname = "triggered-v2"\nomp_args = ["--skill", "x"]\n'
        '[[task]]\nname = "t"\nfixture = "tasks/t"\nprompt = "Review this pull request."\ncheck = "true"\n'
    )
    learn_toml = (
        'version = 1\n[learn]\nmodel = "m-label"\nmax_cost = 5\noverlap_days = 2\nmin_occurrences = 2\nweekday = "mon"\n'
        'suite = "bench"\narm = "triggered-v2"\ncases = "bench/cases.json"\nrender = "echo rendered"\n'
        # The judge: prints the verdict the fake omp left in the run directory, and exits with the status it left.
        'setup = "git -C {clone} log -1 --format=%B {sha} > ../change.diff'
        ' && git -C {clone} diff {sha}^1 {sha} >> ../change.diff"\n'
        'judge = "test -f {case} && cat ../verdict.txt; exit $(cat ../exit.txt)"\n'
    )
    root = write_profile(
        tmp_path / "profile", {"forge.toml": learn_toml, "bench/bench.toml": bench_toml, "bench/tasks/t/x.txt": "x"}
    )
    return profile.load(root)


class FakeReview:
    """Plays omp reviewing a PR, and leaves the judge's verdict where the profile's judge command prints it."""

    def __init__(self, verdict: str, exit_status: int = 0, omp_exit: int = 0, cost: float = 0.6) -> None:
        self.verdict, self.exit_status, self.omp_exit, self.cost = verdict, exit_status, omp_exit, cost
        self.argvs: list[list[str]] = []

    @staticmethod
    def transcript(entry: str, cost: float) -> str:
        message = {"role": "assistant", "usage": {"input": 1, "output": 1, "cost": {"total": cost}}}
        return json.dumps({"type": "message", "id": entry, "message": message}) + "\n"

    def __call__(self, argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> tuple[int, str]:
        if Path(argv[0]).name != "omp":
            return bench.run_process(argv, cwd, env, timeout)
        self.argvs.append(list(argv))
        assert (cwd.parent / "change.diff").read_text(encoding="utf-8").startswith("feat: audit log")  # the setup ran
        sessions = Path(argv[argv.index("--session-dir") + 1])
        (sessions / "main.jsonl").write_text(self.transcript("a1", self.cost), encoding="utf-8")
        judge = cwd.parent / "judge"
        judge.mkdir()
        (judge / "j.jsonl").write_text(self.transcript("j1", 0.05), encoding="utf-8")
        (cwd.parent / "verdict.txt").write_text(self.verdict + "\n", encoding="utf-8")
        (cwd.parent / "exit.txt").write_text(str(self.exit_status), encoding="utf-8")
        return self.omp_exit, "reviewed"


def replayer(tmp_path: Path, review: FakeReview) -> tuple[Replayer, Path, str]:
    clone, sha = make_clone(tmp_path)
    prof = learn_profile(tmp_path)
    assert prof.learn is not None
    return Replayer(prof, prof.learn, tmp_path / "state", {"PATH": os.environ["PATH"]}, review, lambda _: None), clone, sha


CASE = {"id": "app-3-7", "kind": "bug", "repo": "acme/app", "label": LABEL}


def test_a_replay_runs_the_adopted_arm_and_the_judge_on_the_introducing_pr(tmp_path: Path) -> None:
    review = FakeReview('{"case": "app-3-7", "caught": true, "finding": "the write is not awaited", "findings": 3}')
    replay, clone, sha = replayer(tmp_path, review)

    played = replay(CASE, clone, sha)

    assert (played.caught, played.finding) == (True, "the write is not awaited")
    assert played.cost == pytest.approx(0.65)  # the review and its judge
    (argv,) = review.argvs
    assert (
        argv[argv.index("--model") + 1] == "m-review" and argv[argv.index("--max-cost") + 1] == "2.0"
    )  # the suite's, not [learn]'s
    assert argv[-1] == "Review this pull request." and argv[argv.index("--skill") + 1] == "x"  # the adopted arm
    assert replay.cap == 2.0
    case_file = tmp_path / "state/learn/replays/app-3-7/case.json"
    assert json.loads(case_file.read_text(encoding="utf-8")) == CASE  # what `{case}` points the judge at
    assert not list((tmp_path / "state/learn/replays/app-3-7").glob("*/work"))  # the work copy is gone, the logs stay
    assert (tmp_path / "state/learn/replays/app-3-7/results.jsonl").is_file()


def test_a_missed_bug_is_a_miss_only_when_the_judge_says_so(tmp_path: Path) -> None:
    replay, clone, sha = replayer(tmp_path, FakeReview('{"case": "app-3-7", "caught": false, "finding": null, "findings": 5}', 1))

    played = replay(CASE, clone, sha)

    assert (played.caught, played.finding) == (False, None)


@pytest.mark.parametrize(
    ("review", "problem"),
    [
        (FakeReview("JUDGE ERROR: JudgeError: exit 1, output: boom", 2), "the judge gave no verdict"),
        (FakeReview('{"caught": true}', 1), "verdict .* and its exit status disagree"),
        (FakeReview("not even json", 0), "the judge gave no verdict"),
        (
            FakeReview('{"caught": false}', 1, omp_exit=bench.MAX_COST_EXIT),
            "stopped at its spending cap, so a miss would prove nothing",
        ),
        (FakeReview('{"caught": false}', 1, omp_exit=bench.TIMED_OUT), "stopped at its time limit"),
        (FakeReview('{"caught": true}', 0, omp_exit=1), "omp exited with 1"),
    ],
)
def test_a_replay_without_a_trustworthy_verdict_fails_with_its_reason_and_cost(
    tmp_path: Path, review: FakeReview, problem: str
) -> None:
    replay, clone, sha = replayer(tmp_path, review)

    with pytest.raises(ReplayError, match=problem) as failed:
        replay(CASE, clone, sha)

    assert failed.value.cost == pytest.approx(0.65)  # a review that proved nothing was still paid for


def test_a_replay_that_cannot_set_the_pr_up_fails_before_any_spend(tmp_path: Path) -> None:
    review = FakeReview("{}")
    replay, clone, _ = replayer(tmp_path, review)

    with pytest.raises(ReplayError, match="git archive") as failed:
        replay(CASE, clone, "0" * 40)

    assert failed.value.cost == 0 and not review.argvs


def test_a_suite_the_replay_cannot_use_is_refused_up_front(tmp_path: Path) -> None:
    prof = learn_profile(tmp_path)
    assert prof.learn is not None
    wrong_arm = replace(prof.learn, arm="nope")
    with pytest.raises(LearnError, match=r"has no arm 'nope'; it has bare, triggered-v2"):
        Replayer(prof, wrong_arm, tmp_path, {}, FakeReview("{}"), print)
    (prof.root / "bench/bench.toml").write_text(
        (prof.root / "bench/bench.toml").read_text(encoding="utf-8")
        + '[[task]]\nname = "u"\nfixture = "tasks/t"\nprompt = "Another prompt."\ncheck = "true"\n',
        encoding="utf-8",
    )
    with pytest.raises(LearnError, match="do not share one prompt"):
        Replayer(profile.load(prof.root), prof.learn, tmp_path, {}, FakeReview("{}"), print)


# --- reading both pull requests -----------------------------------------------------------------------


class FakeGh:
    """`gh` for the Gatherer: PR descriptions from a table, `git` for real."""

    def __init__(self, pulls: Mapping[int, tuple[str, str | None]]) -> None:
        self.pulls = pulls

    def __call__(self, argv: Sequence[str], env: Mapping[str, str], timeout: float) -> outcomes.Done:
        if argv[0] == "git":
            done = subprocess.run(list(argv), env=dict(env), capture_output=True, text=True, check=False)
            return outcomes.Done(done.returncode, done.stdout, done.stderr)
        if argv[1:3] == ["auth", "token"]:
            return outcomes.Done(0, "tok\n", "")
        number = int(argv[2].rsplit("/", 1)[1])
        title, body = self.pulls[number]
        return outcomes.Done(0, json.dumps({"title": title, "body": body}), "")


def test_both_pull_requests_are_read_with_their_diffs_and_the_introducing_size(tmp_path: Path) -> None:
    clone, sha = make_clone(tmp_path)
    parent = git(clone, "rev-parse", "HEAD^")
    host = outcomes.Host(
        FakeGh({3: ("feat: audit log", "Saves every request."), 7: ("fix: await it", None)}), {"PATH": os.environ["PATH"]}
    )
    logs: list[str] = []
    fix = outcomes.Pull("acme/app", 7, "fix: await it", datetime(2026, 12, 2, tzinfo=UTC), sha, 1, 1, "me")
    intro = outcomes.Intro(3, "feat: audit log", datetime(2026, 12, 1, tzinfo=UTC), "me", sha)

    material = Gatherer(outcomes.GitHub(host, ["me"]), 40, logs.append)(fix, intro, clone)

    assert (material.intro_title, material.intro_body) == ("feat: audit log", "Saves every request.")
    assert (material.fix_title, material.fix_body) == ("fix: await it", "")  # no description is an empty one
    assert material.intro_lines == 2 and parent != sha  # one line added, one deleted
    assert material.intro_diff.startswith("diff --git a/route.ts b/route.ts") and "cut after 40 characters" in material.intro_diff
    assert any("introducing diff: " in line and "cut to 40" in line for line in logs)  # a cut is said, never silent


def test_an_introducing_pr_without_a_merge_commit_cannot_be_read(tmp_path: Path) -> None:
    clone, sha = make_clone(tmp_path)
    host = outcomes.Host(FakeGh({}), {"PATH": os.environ["PATH"]})
    fix = outcomes.Pull("acme/app", 7, "fix: x", datetime(2026, 12, 2, tzinfo=UTC), sha, 1, 1, "me")
    intro = outcomes.Intro(3, "feat", datetime(2026, 12, 1, tzinfo=UTC), "me", None)

    with pytest.raises(learn_model.GatherError, match="names no merge commit"):
        Gatherer(outcomes.GitHub(host, ["me"]), 1000, print)(fix, intro, clone)
