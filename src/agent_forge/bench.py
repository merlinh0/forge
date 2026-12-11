"""`forge bench`: measure what a tool changes, before adopting it.

A suite runs every task under every arm, a few times each. An arm is a named set of omp flags
(and environment), e.g. a baseline with `--no-skills`, and the same plus `--skill <tool>`. Every run
starts from a fresh copy of the task, in its own git repository and session directory, on the same
model, so the only difference between arms is the arm.

Per run, forge records: whether the task's check passed, cost and tokens (from the session
transcripts, subagents and side calls included), wall time, and lines changed. `forge bench report`
compares each arm with the first one.

Layout, in the profile:
    bench/<suite>.toml        model, budgets, arms, tasks (`bench.toml` unless `--suite NAME`)
    bench/tasks/<name>/       fixtures copied into each run (or a `repo` + `ref` to export from git)
    bench/results/*.jsonl     one line per run (`bench/results/<suite>/` for a named suite)
"""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import signal
import statistics
import subprocess
import tarfile
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from .profile import ProfileError

TIMED_OUT = 124  # the exit code recorded when a run hits the time limit (omp's --max-time or the bench's own)
MAX_COST_EXIT = 3  # omp -p exits 3 when --max-cost stops it
GRACE_SECONDS = 60  # omp gets --max-time; the bench kills it only after this much longer
SETUP_SECONDS = 900  # a task's setup command, such as installing dependencies
CHECK_NAME = re.compile(r"[A-Za-z0-9_-]+")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/@:+-]*")  # an omp selector (provider/id, optional :thinking); it ends up in argv

Process = Callable[[Sequence[str], Path, Mapping[str, str], float], tuple[int, str]]  # argv, cwd, env, timeout → code, output


class BenchError(Exception):
    """A run could not be set up (fixture, git). The runs before it are already saved."""


def run_process(argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> tuple[int, str]:
    """Run in its own process group, so a timeout also stops whatever the command started."""
    try:
        proc = subprocess.Popen(
            list(argv), cwd=cwd, env=dict(env), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", start_new_session=True,
        )  # fmt: skip
    except FileNotFoundError as e:
        raise BenchError(f"{argv[0]} is not installed or not on PATH") from e
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        output, _ = proc.communicate()
        return TIMED_OUT, f"timed out after {timeout:.0f}s\n{output}"
    return proc.returncode, output


@dataclass(frozen=True)
class Arm:
    name: str
    omp_args: tuple[str, ...]
    env: dict[str, str]


@dataclass(frozen=True)
class Task:
    name: str
    prompt: str
    check: str  # shell command run in the work copy after the agent; exit 0 = solved
    setup: str | None  # shell command run in the fresh copy before the agent (dependencies)
    checks: dict[str, str]  # name -> shell command: quality bars reported beside `solved` (lint, repository rules)
    fixture: Path | None  # directory copied into the run
    repo: Path | None  # or: a git repository exported at `ref`
    ref: str


DEFAULT_SUITE = "bench"
SUITE_NAME = re.compile(r"[A-Za-z0-9_-]+")


@dataclass(frozen=True)
class Suite:
    root: Path
    model: str
    max_cost: float  # USD per run, passed to omp --max-cost
    timeout: float  # seconds per run
    repeats: int
    arms: tuple[Arm, ...]
    tasks: tuple[Task, ...]
    name: str = DEFAULT_SUITE


@dataclass(frozen=True)
class Result:
    task: str
    arm: str
    repeat: int
    model: str
    solved: bool
    omp_exit: int
    seconds: float
    cost: float
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    lines_added: int
    lines_removed: int
    files_changed: int
    started_at: str
    checks: dict[str, bool] = field(default_factory=dict[str, bool])  # name -> passed; absent from older results


# --- configuration ----------------------------------------------------------------------------


def load(profile_root: Path, name: str = DEFAULT_SUITE) -> Suite:
    if not SUITE_NAME.fullmatch(name):
        raise ProfileError(f"suite name {name!r}: use letters, digits, '-' and '_' only")
    root = profile_root / "bench"
    path = root / f"{name}.toml"
    if not path.is_file():
        hint = "run `forge bench init` to create a suite" if name == DEFAULT_SUITE else "create it next to the other suites"
        raise ProfileError(f"{path} not found; {hint}")
    try:
        data = cast(dict[str, object], tomllib.loads(path.read_text(encoding="utf-8")))
    except tomllib.TOMLDecodeError as e:
        raise ProfileError(f"{path}: {e}") from e
    _keys(data, {"model", "max_cost", "timeout", "repeats", "arm", "task"}, str(path))
    model = data.get("model")
    if not isinstance(model, str) or not model:
        raise ProfileError(f"{path}: model is required, so every arm runs on the same one")
    max_cost = _number(data.get("max_cost", 2.0), f"{path}: max_cost")
    timeout = _number(data.get("timeout", 900), f"{path}: timeout")
    repeats = _number(data.get("repeats", 3), f"{path}: repeats")
    if not repeats.is_integer() or repeats < 1:
        raise ProfileError(f"{path}: repeats must be a whole number of at least 1")
    arms = tuple(_arm(a, f"{path} [[arm]] #{i + 1}") for i, a in enumerate(_tables(data.get("arm"), f"{path} arm")))
    tasks = tuple(_task(t, root, f"{path} [[task]] #{i + 1}") for i, t in enumerate(_tables(data.get("task"), f"{path} task")))
    if len(arms) < 2 or not tasks:
        raise ProfileError(f"{path}: needs at least two [[arm]] (the first is the baseline) and one [[task]]")
    for kind, names in (("arm", [a.name for a in arms]), ("task", [t.name for t in tasks])):
        if len(set(names)) != len(names):
            raise ProfileError(f"{path}: two {kind}s share a name")
    return Suite(root, model, max_cost, timeout, int(repeats), arms, tasks, name)


def _arm(table: dict[str, object], where: str) -> Arm:
    _keys(table, {"name", "omp_args", "env"}, where)
    args, env = table.get("omp_args", []), table.get("env", {})
    if not isinstance(args, list) or not all(isinstance(a, str) for a in cast(list[object], args)):
        raise ProfileError(f"{where}: omp_args must be a list of strings")
    if not isinstance(env, dict) or not all(isinstance(v, str) for v in cast(dict[str, object], env).values()):
        raise ProfileError(f"{where}: env must be a table of strings")
    return Arm(_name(table, where), tuple(os.path.expanduser(a) for a in cast(list[str], args)), dict(cast(dict[str, str], env)))


def _task(table: dict[str, object], root: Path, where: str) -> Task:
    _keys(table, {"name", "prompt", "check", "checks", "setup", "fixture", "repo", "ref"}, where)
    prompt, check, setup, fixture, repo = (table.get(k) for k in ("prompt", "check", "setup", "fixture", "repo"))
    checks = table.get("checks", {})
    if not isinstance(checks, dict) or not all(
        isinstance(k, str) and CHECK_NAME.fullmatch(k) and isinstance(v, str) and v.strip()
        for k, v in cast(dict[object, object], checks).items()
    ):
        raise ProfileError(f"{where}: checks must map names (letters, digits, - or _) to shell commands")
    if not isinstance(prompt, str) or not isinstance(check, str) or not prompt.strip() or not check.strip():
        raise ProfileError(f"{where}: prompt and check are required")
    if (fixture is None) == (repo is None) or not isinstance(fixture or repo, str):
        raise ProfileError(f"{where}: set exactly one of fixture (a directory under bench/) or repo (a git repository)")
    fixture_path = (root / cast(str, fixture)).resolve() if fixture else None
    repo_path = (root / os.path.expanduser(cast(str, repo))).resolve() if repo else None  # relative to bench/, like fixture
    if fixture_path and not fixture_path.is_dir():
        raise ProfileError(f"{where}: fixture {fixture_path} is not a directory")
    ref = table.get("ref", "HEAD")
    if not isinstance(ref, str):
        raise ProfileError(f"{where}: ref must be a string")
    if setup is not None and not isinstance(setup, str):
        raise ProfileError(f"{where}: setup must be a shell command")
    if repo_path:
        # Checked now, so a typo stops `--dry-run` rather than a bench that has already spent money.
        found = subprocess.run(["git", "-C", str(repo_path), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                               capture_output=True, check=False)  # fmt: skip
        if found.returncode != 0:
            raise ProfileError(f"{where}: {ref!r} is not a commit of the git repository {repo_path}")
    return Task(
        _name(table, where), prompt, check, setup or None, dict(cast(dict[str, str], checks)), fixture_path, repo_path, ref
    )


def _name(table: dict[str, object], where: str) -> str:
    name = table.get("name")
    if not isinstance(name, str) or not name or "/" in name:
        raise ProfileError(f"{where}: name is required (no slashes)")
    return name


def _tables(value: object, where: str) -> list[dict[str, object]]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(t, dict) for t in cast(list[object], value)):
        raise ProfileError(f"{where}: expected an array of tables")
    return cast(list[dict[str, object]], value)


def _keys(table: dict[str, object], allowed: set[str], where: str) -> None:
    if unknown := sorted(set(table) - allowed):
        raise ProfileError(f"{where}: unknown key(s) {', '.join(unknown)}")


def _number(value: object, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        raise ProfileError(f"{where} must be a positive number")
    return float(value)


# --- running ------------------------------------------------------------------------------------


def plan(suite: Suite, tasks: set[str] | None, arms: set[str] | None, repeats: int | None) -> list[tuple[Task, Arm, int]]:
    """Every run, interleaved by repeat so a provider slowdown hits all arms alike."""
    chosen_tasks = [t for t in suite.tasks if not tasks or t.name in tasks]
    chosen_arms = [a for a in suite.arms if not arms or a.name in arms]
    if (tasks and len(chosen_tasks) != len(tasks)) or (arms and len(chosen_arms) != len(arms)):
        raise ProfileError("unknown task or arm name; `forge bench run --dry-run` lists them")
    n = repeats or suite.repeats
    return [(t, a, r) for r in range(1, n + 1) for t in chosen_tasks for a in chosen_arms]


def run(
    suite: Suite,
    runs: list[tuple[Task, Arm, int]],
    work_root: Path,
    results_file: Path,
    env: Mapping[str, str],
    process: Process = run_process,
    log: Callable[[str], None] = print,
    keep_work: bool = False,
    budget: float | None = None,
) -> list[Result]:
    """Runs each task under each arm. A run's work copy (a whole repository for repo tasks) is deleted once its
    checks are done unless `keep_work`: logs, transcripts and results stay.

    `budget` (USD, all runs together): a run starts only while what was spent plus the suite's per-run cap fits. What
    was spent is each finished run's omp spend plus its check's model calls (`check_cost`). Neither is capped ahead:
    omp lets in-flight requests finish past its own cap, and the check of the run that fits last is counted only once
    it has run, so the total can pass `budget` by those. The runs not started are left out of the returned list."""
    results: list[Result] = []
    spent = 0.0
    results_file.parent.mkdir(parents=True, exist_ok=True)
    # Found with the caller's PATH, so an arm's env (a wrapper on PATH) cannot hide omp itself.
    omp = shutil.which("omp", path=env.get("PATH")) or "omp"
    for i, (task, arm, repeat) in enumerate(runs, 1):
        if budget is not None and spent + suite.max_cost > budget:
            log(f"[{i}/{len(runs)}] stopped: ${spent:.2f} spent, another run could reach ${budget:g}")
            break
        log(f"[{i}/{len(runs)}] {task.name} · {arm.name} · #{repeat}")
        run_dir = work_root / f"{i:03d}-{task.name}-{arm.name}-{repeat}"
        result = _run_one(suite, omp, task, arm, repeat, run_dir, env, process)
        results.append(result)
        spent += result.cost + check_cost(run_dir)
        with results_file.open("a", encoding="utf-8") as f:  # one line per run: a crash keeps what finished
            f.write(json.dumps(asdict(result)) + "\n")
        if not keep_work:  # 30 runs of a large repository filled a disk with copies nobody reads again
            try:
                shutil.rmtree(run_dir / "work")
            except OSError as e:  # a read-only tree (a Go module cache): the result is saved, the copy stays
                log(f"    could not delete the work copy {run_dir / 'work'}: {e}")
        status = "solved" if result.solved else "NOT solved"
        failed = "" if ran(result) else f" · omp exited with {result.omp_exit}: left out of the medians, see omp.log"
        log(f"    {status} · ${result.cost:.3f} · {result.seconds:.0f}s{failed}")
    return results


def ran(result: Result) -> bool:
    """omp finished the attempt: it ended normally, hit the spending cap, or ran out of time."""
    return result.omp_exit in (0, MAX_COST_EXIT, TIMED_OUT)


def _run_one(
    suite: Suite, omp: str, task: Task, arm: Arm, repeat: int, run_dir: Path, env: Mapping[str, str], process: Process
) -> Result:
    work, sessions = run_dir / "work", run_dir / "sessions"
    sessions.mkdir(parents=True)
    start = _materialise(task, work, process)
    started, clock = datetime.now(UTC).isoformat(timespec="seconds"), time.monotonic()
    argv = [
        omp, "-p", "--model", suite.model, "--max-cost", str(suite.max_cost), "--max-time", str(int(suite.timeout)),
        "--session-dir", str(sessions), *arm.omp_args, task.prompt,
    ]  # fmt: skip
    arm_env = {key: expand_env(value, env) for key, value in arm.env.items()}
    omp_exit, output = process(argv, work, {**env, **arm_env}, suite.timeout + GRACE_SECONDS)
    (run_dir / "omp.log").write_text(output, encoding="utf-8")
    seconds = time.monotonic() - clock
    if omp_exit != 0 and seconds >= suite.timeout:  # omp's --max-time stopped it (omp exits 1): a timeout, not a failed start
        omp_exit = TIMED_OUT
    added, removed, files = _diff_stat(work, start, process)  # before the check, which may write files of its own
    check_exit, check_output = process(["sh", "-c", task.check], work, env, suite.timeout)
    (run_dir / "check.log").write_text(check_output, encoding="utf-8")
    passed: dict[str, bool] = {}
    for name, command in task.checks.items():  # FORGE_BENCH_START: the start commit, to find what the agent changed
        code, output = process(["sh", "-c", command], work, {**env, "FORGE_BENCH_START": start}, suite.timeout)
        (run_dir / f"check-{name}.log").write_text(output, encoding="utf-8")
        passed[name] = code == 0
    usage = _usage(sessions)
    return Result(
        task=task.name,
        arm=arm.name,
        repeat=repeat,
        model=suite.model,
        solved=check_exit == 0,
        omp_exit=omp_exit,
        seconds=round(seconds, 1),
        cost=round(usage["cost"], 6),
        input_tokens=int(usage["input"]),
        output_tokens=int(usage["output"]),
        cache_read_tokens=int(usage["cacheRead"]),
        cache_write_tokens=int(usage["cacheWrite"]),
        lines_added=added,
        lines_removed=removed,
        files_changed=files,
        started_at=started,
        checks=passed,
    )


def expand_env(value: str, env: Mapping[str, str]) -> str:
    """`$NAME` and `${NAME}` from the caller's environment, so a wrapper can be put in front of PATH."""
    return re.sub(r"\$(?:\{(\w+)\}|(\w+))", lambda m: env.get(m.group(1) or m.group(2), ""), value)


def _materialise(task: Task, work: Path, process: Process) -> str:
    """A fresh git repository holding the task's starting point; returns the start commit to diff against."""
    if task.fixture:
        shutil.copytree(task.fixture, work, ignore=shutil.ignore_patterns(".git"))
    elif task.repo:
        archive = subprocess.run(
            ["git", "-C", str(task.repo), "archive", "--format=tar", task.ref], capture_output=True, check=False
        )
        if archive.returncode != 0:
            raise BenchError(
                f"task {task.name}: git archive {task.ref} failed: {archive.stderr.decode(errors='replace').strip()}"
            )
        work.mkdir(parents=True)
        try:
            with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
                tar.extractall(work, filter="data")
        except tarfile.TarError as e:
            raise BenchError(f"task {task.name}: cannot unpack {task.ref}: {e}") from e
    if task.setup:  # before the start commit, so what it creates is not counted as the agent's change
        code, output = process(["sh", "-c", task.setup], work, os.environ, SETUP_SECONDS)
        if code != 0:
            raise BenchError(f"task {task.name}: setup failed ({code}): {output.strip()[-500:]}")
    # The user's global git config must not sign, hook or rename the bench's own commit.
    git = ["git", "-c", "user.name=forge-bench", "-c", "user.email=bench@forge.invalid", "-c", "commit.gpgsign=false"]
    output = ""
    for args in (
        ["init", "-q"],
        ["add", "-A"],
        ["commit", "-q", "--no-verify", "--allow-empty", "-m", "start"],
        ["rev-parse", "HEAD"],
    ):
        code, output = process([*git, *args], work, os.environ, 60)
        if code != 0:
            raise BenchError(f"task {task.name}: git {args[0]} failed: {output.strip()}")
    return output.strip()


NUMSTAT = re.compile(r"^(\d+|-)\t(\d+|-)\t")


def _diff_stat(work: Path, start: str, process: Process) -> tuple[int, int, int]:
    """Lines added and removed, and files changed, since the start commit: the agent's commits and new files included."""
    process(["git", "add", "-A"], work, os.environ, 60)
    code, output = process(["git", "diff", "--cached", "--numstat", start], work, os.environ, 60)
    if code != 0:
        raise BenchError(f"cannot measure the changes in {work}: {output.strip()}")
    added = removed = files = 0
    for match in filter(None, map(NUMSTAT.match, output.splitlines())):  # skips git warnings mixed into the output
        files += 1
        if match[1] != "-":  # binary files have no line counts
            added, removed = added + int(match[1]), removed + int(match[2])
    return added, removed, files


def _usage(sessions: Path) -> dict[str, float]:
    """Totals over every transcript the run wrote: the main session, subagents, and side calls."""
    totals = {"cost": 0.0, "input": 0.0, "output": 0.0, "cacheRead": 0.0, "cacheWrite": 0.0}
    for usage in _usages(sessions):
        totals["cost"] += _cost(usage)
        for key in ("input", "output", "cacheRead", "cacheWrite"):
            totals[key] += _float(usage.get(key))
    return totals


def _float(value: object) -> float:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def session_cost(sessions: Path) -> float:
    """USD the transcripts under `sessions` record, subagents and side calls included: one model call, or one whole run."""
    return _usage(sessions)["cost"]


def check_cost(run_dir: Path) -> float:
    """USD a run's check spent on model calls, which `Result.cost` (omp's own spend) leaves out. The review suite's judge
    keeps each call under `<run dir>/judge`; a check that calls no model has no such directory and spent nothing."""
    return session_cost(run_dir / "judge")


def checks_cost(work_root: Path) -> float:
    """`check_cost` of every run under `work_root`, the directory `run` was given."""
    return sum(check_cost(d) for d in work_root.iterdir() if d.is_dir()) if work_root.is_dir() else 0.0


def _usages(sessions: Path) -> Iterator[dict[str, object]]:
    """Usage records: one per assistant message, plus `model_usage` entries for side calls (titles, captions).

    A subagent forked from its parent starts with copies of the parent's entries, under the same id and
    with the cost zeroed, so each id counts once: the copy that carries the cost.
    """
    by_id: dict[str, dict[str, object]] = {}
    for path in sorted(sessions.rglob("*.jsonl")):
        for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines()):
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            entry = cast(dict[str, object], entry)
            message = entry.get("message")
            if entry.get("type") == "model_usage":
                usage = entry.get("usage")
            elif isinstance(message, dict) and cast(dict[str, object], message).get("role") == "assistant":
                usage = cast(dict[str, object], message).get("usage")
            else:
                continue
            if not isinstance(usage, dict):
                continue
            usage = cast(dict[str, object], usage)
            entry_id = entry.get("id")
            key = entry_id if isinstance(entry_id, str) else f"{path}:{n}"
            if key not in by_id or _cost(usage) > _cost(by_id[key]):
                by_id[key] = usage
    yield from by_id.values()


def _cost(usage: dict[str, object]) -> float:
    cost = usage.get("cost")
    return _float(cast(dict[str, object], cost).get("total") if isinstance(cost, dict) else None)


# --- reporting ----------------------------------------------------------------------------------

METRICS = (  # (field, label, lower is better)
    ("cost", "cost $", True),
    ("output_tokens", "output tokens", True),
    ("seconds", "time s", True),
    ("lines_added", "lines added", True),
)


def read_results(files: Sequence[Path]) -> list[Result]:
    results: list[Result] = []
    for path in files:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                results.append(Result(**json.loads(line)))
    return results


def report(results: Sequence[Result], arm_order: Sequence[str]) -> str:
    """A markdown table per task: solved rate and medians per arm, deltas against the first arm."""
    if not results:
        return "No results."
    out: list[str] = []
    for task in sorted({r.task for r in results}):
        rows = [r for r in results if r.task == task]
        arms = [a for a in arm_order if any(r.arm == a for r in rows)] + sorted({r.arm for r in rows} - set(arm_order))
        failed = [r for r in rows if not ran(r)]
        rows = [r for r in rows if ran(r)]  # a run omp could not start measures nothing
        baseline = {m: _median(rows, arms[0], m) for m, _, _ in METRICS}
        check_names = list(dict.fromkeys(name for r in rows for name in r.checks))
        out.append(f"### {task}\n")
        labels = [label for _, label, _ in METRICS] + check_names
        out.append("| arm | runs | solved | " + " | ".join(labels) + " |")
        out.append("|---|---|---|" + "---|" * len(labels))
        for arm in arms:
            mine = [r for r in rows if r.arm == arm]
            cells: list[str] = []
            for metric, _, _ in METRICS:
                value = _median(rows, arm, metric)
                delta = "" if arm == arms[0] or not baseline[metric] else f" ({(value / baseline[metric] - 1) * 100:+.0f}%)"
                cells.append(f"{value:.3f}{delta}" if metric == "cost" else f"{value:.0f}{delta}")
            solved = sum(r.solved for r in mine)
            for name in check_names:
                ran_check = [r for r in mine if name in r.checks]
                cells.append(f"{sum(r.checks[name] for r in ran_check)}/{len(ran_check)}")
            out.append(f"| {arm} | {len(mine)} | {solved}/{len(mine)} | " + " | ".join(cells) + " |")
        out.extend(f"\nLeft out: {r.arm} #{r.repeat}, omp exited with {r.omp_exit} (see its omp.log)." for r in failed)
        out.append("")
    out.append(
        "Medians over the runs omp completed; deltas compare with the first arm. Few runs per arm make deltas noisy: "
        "trust a difference only when it holds across repeats and tasks."
    )
    return "\n".join(out)


def _median(rows: Sequence[Result], arm: str, metric: str) -> float:
    values = [float(getattr(r, metric)) for r in rows if r.arm == arm]
    return statistics.median(values) if values else 0.0


def results_dir(suite: Suite) -> Path:
    """Named suites keep their results apart, so `report` never mixes suites."""
    return suite.root / "results" if suite.name == DEFAULT_SUITE else suite.root / "results" / suite.name


def results_path(suite: Suite, now: datetime) -> Path:
    return results_dir(suite) / f"{now.strftime('%Y%m%dT%H%M%SZ')}.jsonl"


def work_dir(suite: Suite, state_dir: Path, now: datetime) -> Path:
    base = state_dir / "bench"
    return (base if suite.name == DEFAULT_SUITE else base / suite.name) / now.strftime("%Y%m%dT%H%M%SZ")


def describe(runs: list[tuple[Task, Arm, int]], suite: Suite) -> list[str]:
    lines = [f"{len(runs)} run(s) on {suite.model}, at most ${suite.max_cost:g} and {suite.timeout:.0f}s each:"]
    for task, arm, repeat in runs:
        lines.append(f"  {task.name} · {arm.name} · #{repeat}: omp -p {shlex.join(arm.omp_args)}".rstrip())
    return lines
