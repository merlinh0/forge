from __future__ import annotations

import json
import os
import shutil
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import write_profile

from agent_forge import bench
from agent_forge.cli import Context, main
from agent_forge.profile import ProfileError

FIXED = (
    "def fizzbuzz(n: int) -> str:\n"
    '    return "FizzBuzz" if n % 15 == 0 else "Fizz" if n % 3 == 0 else "Buzz" if n % 5 == 0 else str(n)\n'
)


def suite_profile(tmp_path: Path, toml: str | None = None) -> Path:
    profile = write_profile(tmp_path / "profile", {})
    shutil.copytree(
        Path(bench.__file__).parent / "bench_template", profile / "bench", ignore=shutil.ignore_patterns("__pycache__")
    )
    if toml is not None:
        (profile / "bench/bench.toml").write_text(toml, encoding="utf-8")
    return profile


class FakeOmp:
    """Plays omp: writes a transcript with usage, and fixes the code only in the `my-setup` arm."""

    def __init__(self) -> None:
        self.argvs: list[list[str]] = []

    def __call__(self, argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> tuple[int, str]:
        if Path(argv[0]).name != "omp":
            return bench.run_process(argv, cwd, env, timeout)  # git and the check run for real
        self.argvs.append(list(argv))
        sessions = Path(argv[argv.index("--session-dir") + 1])
        fixes = "--no-skills" not in argv
        usage = {"input": 10, "output": 300 if fixes else 100, "cacheRead": 50, "cacheWrite": 5, "cost": {"total": 0.02}}
        lines = [
            {"type": "session", "cwd": str(cwd)},
            {"type": "message", "message": {"role": "user", "content": "x"}},
            {"type": "message", "id": "a1", "message": {"role": "assistant", "usage": usage}},
            {"type": "model_usage", "id": "u1", "usage": {"input": 1, "output": 1, "cost": {"total": 0.001}}},
        ]
        (sessions / "main.jsonl").write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
        (sessions / "sub").mkdir()
        forked_copy = {**lines[2], "message": {"role": "assistant", "usage": {**usage, "cost": {"total": 0}}}}
        own = {"type": "message", "id": "s1", "message": {"role": "assistant", "usage": usage}}
        (sessions / "sub/task.jsonl").write_text("\n".join(json.dumps(line) for line in (forked_copy, own)) + "\n")
        if fixes:  # and commits it, which must not hide the change from the line count
            (cwd / "fizzbuzz.py").write_text(FIXED, encoding="utf-8")
            git = ["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid", "-c", "commit.gpgsign=false"]
            bench.run_process([*git, "commit", "-qam", "fix"], cwd, env, 30)
        return 0, "done"


class JudgingOmp(FakeOmp):
    """FakeOmp whose check also calls a model, as the review suite's judge does: its calls are kept in <run dir>/judge."""

    def __init__(self, judge_cost: float) -> None:
        super().__init__()
        self.judge_cost = judge_cost

    def __call__(self, argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> tuple[int, str]:
        if list(argv[:2]) == ["sh", "-c"]:  # a check; it runs in <run dir>/work
            judge = cwd.parent / "judge"
            judge.mkdir(exist_ok=True)
            usage = {"input": 1, "output": 1, "cost": {"total": self.judge_cost}}
            (judge / "call.jsonl").write_text(
                json.dumps({"type": "model_usage", "id": "j", "usage": usage}) + "\n", encoding="utf-8"
            )
        return super().__call__(argv, cwd, env, timeout)


def test_runs_every_arm_from_a_fresh_copy_and_records_the_outcome(tmp_path: Path) -> None:
    suite = bench.load(suite_profile(tmp_path))
    runs = bench.plan(suite, None, None, repeats=2)
    fake, results_file = FakeOmp(), tmp_path / "results.jsonl"

    results = bench.run(suite, runs, tmp_path / "work", results_file, {"PATH": "/usr/bin:/bin"}, fake, log=lambda _: None)

    assert [(r.arm, r.repeat) for r in results] == [("bare", 1), ("my-setup", 1), ("bare", 2), ("my-setup", 2)]
    bare, mine = results[0], results[1]
    assert (bare.solved, mine.solved) == (False, True)
    assert mine.cost == pytest.approx(0.041) and mine.output_tokens == 601  # main + subagent + side call
    assert (mine.lines_added, mine.lines_removed, mine.files_changed) == (1, 7, 1)
    assert (bare.lines_added, bare.files_changed) == (0, 0)
    assert all("--model" in argv and argv[argv.index("--model") + 1] == suite.model for argv in fake.argvs)
    assert len(results_file.read_text().splitlines()) == 4
    assert bench.read_results([results_file]) == results
    runs_dirs = sorted((tmp_path / "work").iterdir())
    assert len(runs_dirs) == 4 and not any((d / "work").exists() for d in runs_dirs)  # copies deleted after the checks
    assert all((d / "omp.log").is_file() and (d / "check.log").is_file() for d in runs_dirs)


def test_keep_work_leaves_each_work_copy(tmp_path: Path) -> None:
    suite = bench.load(suite_profile(tmp_path))
    runs = bench.plan(suite, None, None, repeats=1)
    bench.run(suite, runs, tmp_path / "work", tmp_path / "r.jsonl", {"PATH": "/usr/bin:/bin"}, FakeOmp(),
              log=lambda _: None, keep_work=True)  # fmt: skip
    assert all((d / "work").is_dir() for d in (tmp_path / "work").iterdir())


def test_report_compares_with_the_first_arm(tmp_path: Path) -> None:
    def result(arm: str, cost: float, solved: bool, omp_exit: int = 0) -> bench.Result:
        return bench.Result("fizzbuzz", arm, 1, "m", solved, omp_exit, 10.0, cost, 1, 100, 0, 0, 4, 1, 1, "t")

    results = [result("bare", 0.10, False), result("my-setup", 0.05, True), result("my-setup", 0.0, False, omp_exit=1)]
    table = bench.report(results, ["bare", "my-setup"])

    assert "| bare | 1 | 0/1 | 0.100 | 100 | 10 | 4 |" in table
    assert "| my-setup | 1 | 1/1 | 0.050 (-50%) | 100 (+0%) | 10 (+0%) | 4 (+0%) |" in table
    assert "Left out: my-setup #1, omp exited with 1" in table


def test_a_timeout_stops_everything_the_command_started(tmp_path: Path) -> None:
    code, output = bench.run_process(["sh", "-c", "sleep 30 & echo $! > child; wait"], tmp_path, {"PATH": "/usr/bin:/bin"}, 1)

    assert code == bench.TIMED_OUT and "timed out" in output
    with pytest.raises(ProcessLookupError):
        os.kill(int((tmp_path / "child").read_text()), 0)


def test_arm_env_can_extend_the_callers_path() -> None:
    assert bench.expand_env("$HOME/bin:${PATH}", {"HOME": "/h", "PATH": "/usr/bin"}) == "/h/bin:/usr/bin"


def test_plan_filters_and_rejects_unknown_names(tmp_path: Path) -> None:
    suite = bench.load(suite_profile(tmp_path))

    assert [a.name for _, a, _ in bench.plan(suite, None, {"bare"}, 1)] == ["bare"]
    with pytest.raises(ProfileError, match="unknown task or arm"):
        bench.plan(suite, {"nope"}, None, 1)


@pytest.mark.parametrize(
    ("toml", "message"),
    [
        (
            'model = "m"\n[[arm]]\nname = "a"\n[[task]]\nname = "t"\nfixture = "tasks/fizzbuzz"\nprompt = "p"\ncheck = "c"\n',
            "at least two",
        ),
        ('[[arm]]\nname = "a"\n', "model is required"),
        ('model = "m"\nrepeats = 0\n', "repeats must be a positive number"),
        ('model = "m"\nrepeats = 0.5\n', "repeats must be a whole number"),
        (
            'model = "m"\n[[arm]]\nname = "a"\n[[arm]]\nname = "b"\n'
            '[[task]]\nname = "t"\nrepo = "."\nref = "no-such-ref"\nprompt = "p"\ncheck = "c"\n',
            "is not a commit",
        ),
        (
            'model = "m"\n[[arm]]\nname = "a"\n[[arm]]\nname = "b"\n[[task]]\nname = "t"\nprompt = "p"\ncheck = "c"\n',
            "exactly one of fixture",
        ),
        ('model = "m"\n[[arm]]\nname = "a"\nomp_args = "--no-skills"\n', "omp_args must be a list"),
    ],
)
def test_rejects_invalid_suites(tmp_path: Path, toml: str, message: str) -> None:
    with pytest.raises(ProfileError, match=message):
        bench.load(suite_profile(tmp_path, toml))


def test_cli_init_and_dry_run(home: Path, ctx: tuple[Context, list[str]]) -> None:
    context, out = ctx
    main(["init"], context)

    assert main(["bench", "init"], context) == 0
    assert main(["bench", "init"], context) == 2
    out.clear()
    assert main(["bench", "run", "--dry-run", "--repeats", "1"], context) == 0

    assert out[0] == "2 run(s) on anthropic/claude-sonnet-4-6, at most $1 and 600s each:"
    assert out[-1] == "Spending is capped at $2 in total."
    assert not (home / ".config/forge/profile/bench/results").exists()


def test_a_repo_task_is_exported_at_its_ref_and_set_up_before_the_start_commit(tmp_path: Path) -> None:
    repo, env = tmp_path / "app", {"PATH": "/usr/bin:/bin"}
    repo.mkdir()
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid", "-c", "commit.gpgsign=false"]
    bench.run_process([*git, "init", "-q"], repo, env, 30)
    for version in ("v1", "v2"):  # the task starts at v1, one commit behind
        (repo / "a.txt").write_text(version)
        bench.run_process([*git, "add", "a.txt"], repo, env, 30)
        bench.run_process([*git, "commit", "-qm", version], repo, env, 30)
    toml = (
        'model = "m"\n[[arm]]\nname = "a"\n[[arm]]\nname = "b"\n'
        f'[[task]]\nname = "t"\nrepo = "{repo}"\nref = "HEAD~1"\nprompt = "p"\n'
        'setup = "echo installed > deps.txt"\ncheck = "grep -q installed deps.txt && grep -q v1 a.txt"\n'
    )
    suite = bench.load(suite_profile(tmp_path, toml))

    def omp_does_nothing(argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> tuple[int, str]:
        return (0, "") if Path(argv[0]).name == "omp" else bench.run_process(argv, cwd, env, timeout)

    [result] = bench.run(
        suite, bench.plan(suite, None, {"a"}, 1), tmp_path / "w", tmp_path / "r.jsonl", env, omp_does_nothing, log=lambda _: None
    )

    assert result.solved and (result.lines_added, result.files_changed) == (0, 0)  # the setup's file is not the agent's


def test_named_checks_are_recorded_per_run_and_reported_as_pass_rates(tmp_path: Path) -> None:
    toml = (
        'model = "m"\n[[arm]]\nname = "bare"\nomp_args = ["--no-skills"]\n[[arm]]\nname = "my-setup"\n'
        '[[task]]\nname = "fizzbuzz"\nfixture = "tasks/fizzbuzz"\nprompt = "p"\ncheck = "python3 -m unittest -q"\n'
        # Sees only the agent's change: the start commit comes in FORGE_BENCH_START.
        'checks = { touched = "git diff --quiet $FORGE_BENCH_START -- fizzbuzz.py && exit 1 || exit 0", always = "true" }\n'
    )
    suite = bench.load(suite_profile(tmp_path, toml))
    results = bench.run(
        suite,
        bench.plan(suite, None, None, 1),
        tmp_path / "w",
        tmp_path / "r.jsonl",
        {"PATH": "/usr/bin:/bin"},
        FakeOmp(),
        log=lambda _: None,
    )

    assert [r.checks for r in results] == [{"touched": False, "always": True}, {"touched": True, "always": True}]
    assert bench.read_results([tmp_path / "r.jsonl"]) == results
    table = bench.report(results, ["bare", "my-setup"])
    assert "| arm | runs | solved | cost $ | output tokens | time s | lines added | touched | always |" in table
    assert table.count("| 0/1 | 1/1 |") == 1 and table.count("| 1/1 | 1/1 |") == 1


def test_results_written_before_checks_existed_still_load(tmp_path: Path) -> None:
    old = {"task": "t", "arm": "a", "repeat": 1, "model": "m", "solved": True, "omp_exit": 0, "seconds": 1.0, "cost": 0.1,
           "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0, "lines_added": 1,
           "lines_removed": 0, "files_changed": 1, "started_at": "t"}  # fmt: skip
    (tmp_path / "old.jsonl").write_text(json.dumps(old) + "\n")

    assert bench.read_results([tmp_path / "old.jsonl"])[0].checks == {}


def test_a_run_stopped_by_omps_deadline_counts_as_timed_out_not_as_a_failed_start(tmp_path: Path) -> None:
    suite = bench.load(suite_profile(tmp_path, None))
    suite = bench.Suite(suite.root, suite.model, suite.max_cost, 0.0, 1, suite.arms, suite.tasks)  # any run reaches the limit

    def omp_deadline(argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> tuple[int, str]:
        return (1, "Deadline exceeded") if Path(argv[0]).name == "omp" else bench.run_process(argv, cwd, env, timeout)

    [result] = bench.run(
        suite,
        bench.plan(suite, None, {"bare"}, 1),
        tmp_path / "w",
        tmp_path / "r.jsonl",
        {"PATH": "/usr/bin:/bin"},
        omp_deadline,
        log=lambda _: None,
    )

    assert result.omp_exit == bench.TIMED_OUT and bench.ran(result)


def test_named_suite_loads_its_own_file_and_keeps_results_apart(tmp_path: Path) -> None:
    profile = suite_profile(tmp_path)
    shutil.copy(profile / "bench/bench.toml", profile / "bench/review.toml")
    default, review = bench.load(profile), bench.load(profile, "review")
    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

    assert (default.name, review.name) == ("bench", "review")
    assert bench.results_path(default, now) == profile / "bench/results/20260102T030405Z.jsonl"
    assert bench.results_path(review, now) == profile / "bench/results/review/20260102T030405Z.jsonl"
    assert bench.work_dir(review, tmp_path / "state", now) == tmp_path / "state/bench/review/20260102T030405Z"
    assert bench.work_dir(default, tmp_path / "state", now) == tmp_path / "state/bench/20260102T030405Z"


def test_suite_name_is_validated_and_missing_suite_names_its_file(tmp_path: Path) -> None:
    profile = suite_profile(tmp_path)
    for bad in ("../x", "a/b", "", "a b"):
        with pytest.raises(ProfileError, match="suite name"):
            bench.load(profile, bad)
    with pytest.raises(ProfileError, match=r"bench/nope\.toml not found"):
        bench.load(profile, "nope")


def test_cli_report_defaults_to_the_latest_file_of_its_own_suite(home: Path, ctx: tuple[Context, list[str]]) -> None:
    context, out = ctx
    main(["init"], context)
    main(["bench", "init"], context)
    bench_dir = home / ".config/forge/profile/bench"
    shutil.copy(bench_dir / "bench.toml", bench_dir / "review.toml")
    row = bench.Result("fizzbuzz", "bare", 1, "m", True, 0, 10.0, 0.1, 1, 100, 0, 0, 4, 1, 1, "t")

    def save(path: Path, task: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**row.__dict__, "task": task}) + "\n", encoding="utf-8")

    save(bench_dir / "results/20260101T000000Z.jsonl", "main-task")
    save(bench_dir / "results/review/20260101T000000Z.jsonl", "old-review")
    save(bench_dir / "results/review/20260102T000000Z.jsonl", "new-review")
    out.clear()

    assert main(["bench", "report", "--suite", "review"], context) == 0
    assert "new-review" in out[0] and "old-review" not in out[0] and "main-task" not in out[0]
    out.clear()
    assert main(["bench", "report"], context) == 0
    assert "main-task" in out[0] and "review" not in out[0]
    with pytest.raises(SystemExit):
        main(["bench", "report", "--suite", "a/b"], context)


def test_a_work_copy_that_cannot_be_deleted_keeps_the_result(tmp_path: Path) -> None:
    suite = bench.load(suite_profile(tmp_path))
    runs = bench.plan(suite, None, None, repeats=1)
    results_file, logged = tmp_path / "r.jsonl", list[str]()

    def stuck_rmtree(path: object) -> None:
        raise PermissionError(13, "Permission denied", str(path))

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(bench.shutil, "rmtree", stuck_rmtree)
        results = bench.run(suite, runs, tmp_path / "work", results_file, {"PATH": "/usr/bin:/bin"}, FakeOmp(), log=logged.append)

    assert bench.read_results([results_file]) == results and len(results) == len(runs)
    assert sum("could not delete the work copy" in line for line in logged) == len(runs)


def test_a_budget_starts_a_run_only_while_the_suite_cap_still_fits(tmp_path: Path) -> None:
    suite = bench.load(suite_profile(tmp_path))  # at most $1 per run, $0.041 spent per run by FakeOmp
    runs = bench.plan(suite, None, None, repeats=1)
    lines: list[str] = []

    results = bench.run(suite, runs, tmp_path / "work", tmp_path / "r.jsonl", {"PATH": "/usr/bin:/bin"}, FakeOmp(),
                        log=lines.append, budget=1.03)  # fmt: skip

    # The first run fits ($0 + the $1 cap); the second does not ($0.041 + $1 > $1.03).
    assert len(results) == 1 and results[0].cost == pytest.approx(0.041)
    assert "stopped" in lines[-1]


def test_a_budget_counts_what_the_checks_spent_on_model_calls_too(tmp_path: Path) -> None:
    suite = bench.load(suite_profile(tmp_path))  # at most $1 per run; FakeOmp spends $0.041 of it, the judge $0.50 more
    runs = bench.plan(suite, None, None, repeats=2)
    lines: list[str] = []

    results = bench.run(suite, runs, tmp_path / "work", tmp_path / "r.jsonl", {"PATH": "/usr/bin:/bin"}, JudgingOmp(0.5),
                        log=lines.append, budget=2.0)  # fmt: skip

    # Two runs have spent $1.08 and a third could reach $2.08. Counting only omp's own $0.082 it would have started.
    assert len(results) == 2 and "$1.08 spent" in lines[-1]
    assert bench.checks_cost(tmp_path / "work") == pytest.approx(1.0)
    assert bench.checks_cost(tmp_path / "never-run") == 0.0  # no work directory: the checks spent nothing


def test_cli_model_overrides_the_suites_model_and_is_validated(home: Path, ctx: tuple[Context, list[str]]) -> None:
    context, out = ctx
    main(["init"], context)
    main(["bench", "init"], context)
    out.clear()

    assert main(["bench", "run", "--dry-run", "--repeats", "1", "--model", "anthropic/other:high"], context) == 0
    assert out[0].startswith("2 run(s) on anthropic/other:high, ")
    with pytest.raises(SystemExit):
        main(["bench", "run", "--dry-run", "--model", "bad model"], context)
