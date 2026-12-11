from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import write_profile

from agent_forge import bench, inbox, learn_state, profile, scout
from agent_forge.cli import main
from agent_forge.plugins import PluginError

SCOUT_TOML = """
[omp.settings]
modelRoles = { balanced = "anthropic/base:medium" }

[scout]
role = "balanced"
suite = "tune"
arm = "bare"
max_models = 2
max_cost = 10.0
report_command = ["report-cmd"]
heldout_command = ["heldout-cmd", "--model", "{model}"]
heldout_timeout = 600
"""

SUITE_TOML = """
model = "anthropic/suite-default"
max_cost = 1.0
timeout = 60
repeats = 1

[[arm]]
name = "bare"

[[arm]]
name = "other"

[[task]]
name = "t1"
prompt = "p"
check = "test -f solved"
fixture = "tasks/t1"

[[task]]
name = "t2"
prompt = "p"
check = "test -f solved"
fixture = "tasks/t2"
"""

NOW = datetime(2026, 12, 14, 6, 0, tzinfo=UTC)
ENV = {"PATH": "/usr/bin:/bin"}


def catalog(*models: tuple[str, list[str]]) -> str:
    return json.dumps({"models": [{"selector": s, "kind": "chat", "thinking": t or None} for s, t in models]})


BASE = ("anthropic/base", ["low", "medium", "high"])
NEW = ("anthropic/new", ["low", "medium"])
NEW2: tuple[str, list[str]] = ("openai/new2", [])


class World:
    """The machine around `forge scout`: omp's catalog and roles, the model runs, and the report command."""

    def __init__(self, tmp_path: Path, models: Sequence[tuple[str, list[str]]]) -> None:
        self.state = tmp_path / "state"
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.profile = write_profile(
            tmp_path / "profile", {"forge.toml": "version = 1\n" + SCOUT_TOML, "bench/tune.toml": SUITE_TOML}
        )
        for task in ("t1", "t2"):
            (self.profile / f"bench/tasks/{task}").mkdir(parents=True)
            (self.profile / f"bench/tasks/{task}/README").write_text("x", encoding="utf-8")
        self.models = list(models)
        self.solves: dict[str, int] = {}  # model -> how many tasks it solves (t1 first)
        self.cost: dict[str, float] = {}  # model -> USD per run
        self.clean: dict[str, tuple[int, int]] = {}
        self.omp_exit: dict[str, int] = {}
        self.judge: dict[str, float] = {}  # model -> USD the check's judge spends per run
        self.omp_models: list[str] = []  # the --model of each omp run
        self.report_calls: list[list[str]] = []
        self.heldout_calls: list[tuple[list[str], Path]] = []
        self.heldout_result: tuple[int, str] = (0, "held-out table")
        self.out: list[str] = []

    def run(self, argv: Sequence[str]) -> str:
        argv = list(argv)
        if argv == ["omp", "models", "--json"]:
            return catalog(*self.models)
        if argv[:3] == ["omp", "config", "list"]:
            roles = {"balanced": "anthropic/base:medium"}
            return json.dumps({"modelRoles": {"value": roles, "type": "record", "description": ""}})
        if argv[0] == "report-cmd":
            self.report_calls.append(argv)
            return self._report(Path(argv[-1]))
        raise AssertionError(f"unexpected command {argv}")

    def _report(self, file: Path) -> str:
        rows = [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines()]
        model = rows[0]["model"]
        if model not in self.solves and model != "anthropic/base:medium":
            raise PluginError("report-cmd exited with 1: boom")
        caught = sum(r["solved"] for r in rows if r["arm"] == "bare")
        cost = sum(r["cost"] for r in rows if r["arm"] == "bare")
        clean, controls = self.clean.get(model, (1, 2))
        per = f"${cost / caught:.2f}" if caught else "-"
        return "\n".join(
            [
                "Suite tune: x",
                "",
                "| arm | bugs caught | clean controls | cost | $ per caught | timeouts |",
                "| --- | --- | --- | --- | --- | --- |",
                "| other | 0/2 | - | $0.00 | - | 0 |",
                f"| bare | {caught}/{len(rows)} | {clean}/{controls} | ${cost:.2f} | {per} | 0 |",
            ]
        )

    def process(self, argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> tuple[int, str]:
        if Path(argv[0]).name == "heldout-cmd":
            self.heldout_calls.append((list(argv), cwd))
            return self.heldout_result
        if list(argv[:2]) == [
            "sh",
            "-c",
        ]:  # a check, right after the run of the last model: the review suite's judge calls a model
            judge = cwd.parent / "judge"
            judge.mkdir(exist_ok=True)
            usage = {"input": 1, "output": 1, "cost": {"total": self.judge.get(self.omp_models[-1], 0.0)}}
            (judge / "call.jsonl").write_text(
                json.dumps({"type": "model_usage", "id": "j", "usage": usage}) + "\n", encoding="utf-8"
            )
        if Path(argv[0]).name != "omp":
            return bench.run_process(argv, cwd, env, timeout)  # git and the checks run for real
        model = argv[argv.index("--model") + 1]
        self.omp_models.append(model)
        sessions = Path(argv[argv.index("--session-dir") + 1])
        usage = {"input": 1, "output": 1, "cacheRead": 0, "cacheWrite": 0, "cost": {"total": self.cost.get(model, 0.1)}}
        line = {"type": "message", "id": "a1", "message": {"role": "assistant", "usage": usage}}
        (sessions / "main.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")
        task = cwd.parent.name.split("-")[1]  # NNN-<task>-<arm>-<repeat>
        if (task == "t1" and self.solves.get(model, 0) >= 1) or (task == "t2" and self.solves.get(model, 0) >= 2):
            (cwd / "solved").write_text("1", encoding="utf-8")
        return self.omp_exit.get(model, 0), "done"

    def ctx(self) -> scout.Context:
        return scout.Context(
            state_dir=self.state, profile_root=self.profile, home=self.home, env=ENV, run=self.run, out=self.out.append,
            now=lambda: NOW, process=self.process, forge_command="/opt/forge",
        )  # fmt: skip

    def go(self, dry_run: bool = False) -> int:
        return scout.run(self.ctx(), profile.load(self.profile), dry_run)

    def items(self, kind: str | None = None) -> list[dict[str, object]]:
        found = [json.loads(p.read_text()) for p in sorted((self.state / "inbox").glob("*.json"))]
        return [i for i in found if kind is None or i["kind"] == kind]

    def seen(self) -> set[str] | None:
        return scout.read_seen(self.state)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path, [BASE, NEW])


def seed(world: World, *selectors: str) -> None:
    scout.write_seen(world.state, set(selectors))


def test_the_first_run_records_the_catalog_and_benches_nothing(world: World) -> None:
    assert world.go() == 0

    assert world.seen() == {"anthropic/base", "anthropic/new"}
    assert world.omp_models == []
    [report] = world.items()
    assert report["kind"] == "report" and "0 candidate(s)" in str(report["title"])
    assert "First run: 2 models" in str(report["body"])


def test_a_candidate_as_good_on_recall_and_cheaper_becomes_a_model_role_item(world: World) -> None:
    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 1, "anthropic/new:medium": 1}
    world.cost = {"anthropic/base:medium": 0.5, "anthropic/new:medium": 0.2}

    assert world.go() == 0

    # The baseline had no results, so it ran too; both at the role's thinking level, which `new` offers.
    assert sorted(world.omp_models) == ["anthropic/base:medium"] * 2 + ["anthropic/new:medium"] * 2
    [proposal] = world.items("model-role")
    assert proposal["title"] == "balanced: anthropic/base:medium → anthropic/new:medium"
    assert proposal["actions"] == ["approve", "reject"] and proposal["source"] == "forge scout"
    body = str(proposal["body"])
    assert "| anthropic/base:medium | 1/2 | 1/2 | $1.00 | $1.00 |" in body
    assert "| anthropic/new:medium | 1/2 | 1/2 | $0.40 | $0.40 |" in body
    assert (
        "cheaper per caught bug" in body and "tune suite is small" in body and "heldout-cmd --model anthropic/new:medium" in body
    )
    assert world.seen() == {"anthropic/base", "anthropic/new"}
    [report] = world.items("report")
    assert "1 candidate(s), 1 proposal(s)" in str(report["title"]) and "Spent $1.40 of $10" in str(report["body"])
    stored = json.loads(scout.proposal_path(world.state, str(proposal["id"])).read_text())
    assert stored["candidate"] == "anthropic/new:medium" and stored["role"] == "balanced"

    # The same week's work again: same ids, nothing duplicated (the baseline's results are reused, the model is seen).
    world.omp_models.clear()
    assert world.go() == 0
    assert world.omp_models == [] and len(world.items("model-role")) == 1


def test_a_candidate_without_the_roles_thinking_level_runs_at_its_default(tmp_path: Path) -> None:
    world = World(tmp_path, [BASE, NEW2])
    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 0, "openai/new2": 0}

    world.go()

    assert "openai/new2" in world.omp_models and "openai/new2:medium" not in world.omp_models


@pytest.mark.parametrize(
    ("candidate", "reason"),
    [
        (1, "recall 1/2 is below 2/2"),
        (2, "neither cost per caught bug nor clean controls is better"),
    ],
)
def test_a_candidate_that_is_not_better_gets_no_proposal(world: World, candidate: int, reason: str) -> None:
    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 2, "anthropic/new:medium": candidate}
    world.cost = {"anthropic/base:medium": 0.1, "anthropic/new:medium": 0.1 if candidate == 2 else 0.01}
    world.clean = {"anthropic/base:medium": (1, 2), "anthropic/new:medium": (1, 2)}

    assert world.go() == 0

    assert world.items("model-role") == []
    assert reason in str(world.items("report")[0]["body"])
    assert world.seen() == {"anthropic/base", "anthropic/new"}  # judged: not a candidate again next week


def test_more_clean_controls_alone_is_enough(world: World) -> None:
    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 1, "anthropic/new:medium": 1}
    world.clean = {"anthropic/base:medium": (1, 5), "anthropic/new:medium": (4, 5)}
    world.cost = {"anthropic/base:medium": 0.1, "anthropic/new:medium": 0.1}

    world.go()

    assert "more clean controls" in str(world.items("model-role")[0]["body"])


def test_max_models_defers_the_rest_to_the_next_run(tmp_path: Path) -> None:
    world = World(tmp_path, [BASE, NEW, NEW2])
    world.profile.joinpath("forge.toml").write_text("version = 1\n" + SCOUT_TOML.replace("max_models = 2", "max_models = 1"))
    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 1, "anthropic/new:medium": 1}

    world.go()

    assert world.seen() == {"anthropic/base", "anthropic/new"}
    assert "Deferred to a later run (over max_models=1): openai/new2" in str(world.items("report")[0]["body"])


@pytest.mark.parametrize(("max_cost", "ran_of_candidate"), [("2.5", 0), ("3.5", 1)])
def test_the_budget_stops_runs_and_leaves_the_candidate_unseen(world: World, max_cost: str, ran_of_candidate: int) -> None:
    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 1, "anthropic/new:medium": 1}
    world.cost = {"anthropic/base:medium": 1.0, "anthropic/new:medium": 1.0}  # the suite caps a run at $1
    world.profile.joinpath("forge.toml").write_text(
        "version = 1\n" + SCOUT_TOML.replace("max_cost = 10.0", f"max_cost = {max_cost}")
    )

    assert world.go() == 0

    # A run starts only if the spend so far plus its $1 cap fits: the baseline's 2 runs, then the candidate's.
    assert world.omp_models == ["anthropic/base:medium"] * 2 + ["anthropic/new:medium"] * ran_of_candidate
    assert world.seen() == {"anthropic/base"}
    assert f"cut off by the budget after {ran_of_candidate}/2 runs" in str(world.items("report")[0]["body"])
    assert world.items("model-role") == []


def test_the_budget_counts_the_judges_calls_as_well_as_the_runs(world: World) -> None:
    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 1, "anthropic/new:medium": 1}
    world.judge = {"anthropic/base:medium": 0.6, "anthropic/new:medium": 0.6}  # a run costs $0.10 and its judge $0.60
    world.profile.joinpath("forge.toml").write_text("version = 1\n" + SCOUT_TOML.replace("max_cost = 10.0", "max_cost = 3.0"))

    assert world.go() == 0

    # The baseline spent 2 x $0.70. That leaves $1.60: the candidate's first run fits ($1 cap), its second ($0.70 + $1) does not.
    # Counting only omp's own $0.10 a run, all four would have started.
    assert world.omp_models == ["anthropic/base:medium"] * 2 + ["anthropic/new:medium"]
    body = str(world.items("report")[0]["body"])
    assert "Baseline anthropic/base:medium: ran 2/2 runs, $1.40." in body
    assert "cut off by the budget after 1/2 runs" in body and "it stays unseen" in body and ", $0.70" in body
    assert "Spent $2.10 of $3." in body
    assert world.seen() == {"anthropic/base"}


def test_runs_omp_could_not_start_are_reported_not_judged(world: World) -> None:
    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 1}
    world.omp_exit = {"anthropic/new:medium": 1}

    assert world.go() == 1

    [report] = world.items("report")
    assert "FAILED" in str(report["title"]) and "2/2 runs did not run (omp exit [1])" in str(report["body"])
    assert "it stays unseen and runs again next time" in str(report["body"])
    assert world.items("model-role") == []
    assert world.seen() == {"anthropic/base"}  # no verdict, so not seen: a provider outage must not hide a model for good


def test_a_model_omp_could_not_start_is_tried_again_by_the_next_run(world: World) -> None:
    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 1, "anthropic/new:medium": 1}
    world.cost = {"anthropic/new:medium": 0.05}  # half the baseline's $0.10 a run: worth a proposal once it is judged
    world.omp_exit = {"anthropic/new:medium": 1}
    assert world.go() == 1
    first = list(world.omp_models)

    world.omp_exit = {}  # the credentials were renewed
    assert world.go() == 0

    assert first == ["anthropic/base:medium"] * 2 + ["anthropic/new:medium"] * 2
    assert world.omp_models[len(first) :] == ["anthropic/new:medium"] * 2  # the baseline is reused, the candidate runs again
    assert world.seen() == {"anthropic/base", "anthropic/new"}  # judged this time
    assert [i["title"] for i in world.items("model-role")] == ["balanced: anthropic/base:medium → anthropic/new:medium"]


def test_a_second_run_stops_at_the_lock_before_it_runs_or_writes_anything(world: World) -> None:
    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 1, "anthropic/new:medium": 1}

    with learn_state.locked(world.state / "scout"):  # another `forge scout`: a manual run beside the weekly one
        with pytest.raises(scout.ScoutError, match="another forge scout run holds"):
            world.go()
        assert world.go(dry_run=True) == 0  # a dry run writes nothing, so it has no reason to wait for anyone

    assert world.omp_models == [] and world.report_calls == []  # two runs would each pay for the baseline and the candidate
    assert world.seen() == {"anthropic/base"} and world.items("report") == []
    [alert] = world.items("alert")  # the weekly job's own log is read by nobody
    assert "another forge scout run holds" in str(alert["title"])

    assert world.go() == 0  # the lock went with the other run's file descriptor
    assert world.omp_models != []


def test_a_failing_report_command_is_visible_and_the_model_stays_unseen(world: World) -> None:
    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 1}  # `new` is unknown to the fake report: it raises

    assert world.go() == 1

    assert "report command failed" in str(world.items("report")[0]["body"])
    assert world.seen() == {"anthropic/base"}


def test_an_existing_complete_baseline_is_reused(world: World) -> None:
    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 1, "anthropic/new:medium": 1}
    suite = bench.load(world.profile, "tune")
    rows = [
        {**_row("t1", True), "model": "anthropic/base:medium"},
        {**_row("t2", False), "model": "anthropic/base:medium"},
    ]
    file = bench.results_dir(suite) / "20261201T000000Z.jsonl"
    file.parent.mkdir(parents=True)
    file.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    world.go()

    assert world.omp_models == ["anthropic/new:medium"] * 2
    assert world.report_calls[0][-1] == str(file)


def _row(task: str, solved: bool) -> dict[str, object]:
    return {
        "task": task, "arm": "bare", "repeat": 1, "solved": solved, "omp_exit": 0, "seconds": 1.0, "cost": 0.5,
        "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0, "cache_write_tokens": 0, "lines_added": 0,
        "lines_removed": 0, "files_changed": 0, "started_at": "2026-12-01T00:00:00+00:00", "checks": {},
    }  # fmt: skip


def test_dry_run_lists_what_would_run_and_writes_nothing(world: World) -> None:
    seed(world, "anthropic/base")

    assert world.go(dry_run=True) == 0

    assert world.omp_models == [] and world.items() == []
    assert world.seen() == {"anthropic/base"}
    text = "\n".join(world.out)
    assert (
        "Would run 2 run(s) of arm bare on anthropic/new:medium" in text and "Baseline anthropic/base:medium: would run 2" in text
    )


def test_an_unusable_catalog_raises_and_leaves_an_alert(world: World) -> None:
    world.models = []

    with pytest.raises(scout.ScoutError, match="listed no models"):
        world.go()

    [alert] = world.items("alert")
    assert "listed no models" in str(alert["title"]) and world.seen() is None


def test_a_damaged_seen_file_is_an_error_not_an_empty_list(world: World) -> None:
    (world.state / "scout").mkdir(parents=True)
    (world.state / "scout/seen.json").write_text("{", encoding="utf-8")

    with pytest.raises(scout.ScoutError, match=r"seen\.json is unreadable"):
        world.go()


@pytest.mark.parametrize("role", ['"a, b"', '"@smol"', "7"])
def test_a_role_that_is_not_one_model_is_refused(world: World, role: str) -> None:
    run = world.run

    def roles(argv: Sequence[str]) -> str:
        if list(argv)[:3] == ["omp", "config", "list"]:
            return json.dumps({"modelRoles": {"value": {"balanced": json.loads(role)}, "type": "record"}})
        return run(argv)

    ctx = world.ctx()
    ctx.run = roles
    with pytest.raises(scout.ScoutError, match="expected one provider/id"):
        scout.run(ctx, profile.load(world.profile), True)


TABLE = """Suite tune: 3 runs

| arm | bugs caught | clean controls | findings | cost | $ per caught |
| --- | --- | --- | --- | --- | --- |
| bare | 3/11 | 4/5 | 4.5 | $12.30 | $4.10 |
| lean | - | - | 1.0 | $1.00 | - |
"""


def test_parse_metrics_reads_the_arms_row_by_column_name() -> None:
    assert scout.parse_metrics(TABLE, "bare") == scout.Metrics(3, 11, 4, 5, 12.30, 4.10)
    assert scout.parse_metrics(TABLE, "lean") == scout.Metrics(0, 0, 0, 0, 1.0, None)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("no table", "no markdown table"),
        (TABLE.replace("clean controls", "clean"), "no column clean controls"),
        (TABLE.replace("| bare |", "| baree |"), "no row for arm 'bare'"),
        (TABLE.replace("3/11", "3 of 11"), "expected n/m"),
        (TABLE.replace("$12.30", "12.30"), r"expected \$n\.nn"),
    ],
)
def test_parse_metrics_refuses_what_it_cannot_read(text: str, message: str) -> None:
    with pytest.raises(scout.ScoutError, match=message):
        scout.parse_metrics(text, "bare")


def m(caught: int, bugs: int, clean: int, controls: int, per: float | None) -> scout.Metrics:
    return scout.Metrics(caught, bugs, clean, controls, 1.0, per)


@pytest.mark.parametrize(
    ("candidate", "current", "verdict"),
    [
        (m(3, 11, 3, 5, 2.0), m(3, 11, 3, 5, 3.0), True),  # equal recall, cheaper
        (m(3, 11, 4, 5, 3.0), m(3, 11, 3, 5, 3.0), True),  # equal recall, cleaner
        (m(3, 11, 3, 5, 3.0), m(3, 11, 3, 5, 3.0), False),  # equal everything
        (m(2, 11, 5, 5, 1.0), m(3, 11, 3, 5, 3.0), False),  # cheaper but finds less
        (m(4, 11, 3, 5, 5.0), m(3, 11, 3, 5, 3.0), False),  # finds more but costs more and is not cleaner
        (m(1, 11, 3, 5, 3.0), m(0, 11, 3, 5, None), True),  # the current one caught nothing
        (m(0, 11, 3, 5, None), m(0, 11, 3, 5, None), False),
        (m(0, 0, 0, 0, None), m(3, 11, 3, 5, 3.0), False),  # no bug case judged
    ],
)
def test_better_needs_recall_and_a_gain_on_cost_or_clean_controls(
    candidate: scout.Metrics, current: scout.Metrics, verdict: bool
) -> None:
    assert scout.better(candidate, current)[0] is verdict


def test_approving_starts_the_held_out_run_detached_and_rejecting_runs_nothing(world: World) -> None:
    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 1, "anthropic/new:medium": 1}
    world.cost = {"anthropic/new:medium": 0.01}
    world.go()
    item = inbox.write_item(world.state, "x", "report", "t", "b", [], "forge scout", NOW)  # no proposal behind it
    spawned: list[list[str]] = []
    handle = scout.make_handler(world.ctx(), lambda argv: spawned.append(list(argv)))
    [stored] = world.items("model-role")
    proposal = inbox.Item(str(stored["id"]), "model-role", "t", "b", ("approve", "reject"), "forge scout", NOW)

    assert "no held-out run" in handle(proposal, "reject") and spawned == []
    assert "started" in handle(proposal, "approve")
    assert spawned == [["/opt/forge", "scout", "heldout", proposal.id]]
    with pytest.raises(inbox.ApplyFailed, match="missing"):
        handle(item, "approve")
    spawned.clear()
    failing = scout.make_handler(world.ctx(), lambda _: (_ for _ in ()).throw(OSError("no fork")))
    with pytest.raises(inbox.ApplyFailed, match="could not start"):
        failing(proposal, "approve")


def test_the_held_out_run_posts_a_report_with_the_adoption_step_and_nothing_changes(world: World) -> None:
    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 1, "anthropic/new:medium": 1}
    world.cost = {"anthropic/new:medium": 0.01}
    world.go()
    [proposal] = world.items("model-role")

    assert scout.run_heldout(world.ctx(), profile.load(world.profile), str(proposal["id"])) == 0

    assert world.heldout_calls == [(["heldout-cmd", "--model", "anthropic/new:medium"], world.home)]
    held = [i for i in world.items("report") if str(i["title"]).startswith("held-out")]
    [held_report] = held
    body = str(held_report["body"])
    assert "held-out table" in body and 'balanced = "anthropic/new:medium"' in body and "forge sync" in body
    assert "scout changed nothing" in body


def test_a_failing_held_out_command_posts_an_alert(world: World) -> None:
    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 1, "anthropic/new:medium": 1}
    world.cost = {"anthropic/new:medium": 0.01}
    world.go()
    [proposal] = world.items("model-role")
    world.heldout_result = (2, "Traceback: no key")

    assert scout.run_heldout(world.ctx(), profile.load(world.profile), str(proposal["id"])) == 1

    [alert] = world.items("alert")
    assert "exit 2" in str(alert["title"]) and "Traceback: no key" in str(alert["body"])


def test_scout_table_in_profile_is_validated(tmp_path: Path) -> None:
    for bad, message in [
        (SCOUT_TOML.replace("max_cost = 10.0\n", ""), "max_cost required"),
        (SCOUT_TOML.replace("max_models = 2", "max_models = 0"), "max_models must be a whole number"),
        (SCOUT_TOML.replace('"{model}"', '"x"'), "must contain {model}"),
        (SCOUT_TOML.replace('arm = "bare"', 'arm = "a/b"'), "arm must be a name"),
    ]:
        root = write_profile(tmp_path / "p", {"forge.toml": "version = 1\n" + bad})
        with pytest.raises(profile.ProfileError, match=message):
            profile.load(root)


def test_cli_dry_run_reaches_scout(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    from conftest import FORGE, FakeHarnesses

    fake = FakeHarnesses()
    fake.omp_config = {"modelRoles": {"balanced": "anthropic/base:medium"}}

    def run(argv: Sequence[str]) -> str:
        return world.run(argv) if list(argv)[:2] == ["omp", "models"] or argv[0] == "report-cmd" else fake.run(argv)

    from agent_forge.cli import Context

    lines: list[str] = []
    ctx = Context(env={}, home=world.home, run=run, has_cli=fake.has_cli, out=lines.append, forge_command=FORGE)
    scout.write_seen(ctx.state_dir, {"anthropic/base"})

    assert main(["--profile", str(world.profile), "scout", "--dry-run"], ctx) == 0
    assert any(line.startswith("Would run 2 run(s)") for line in lines)


def test_a_held_out_command_that_cannot_start_posts_an_alert(world: World) -> None:
    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 1, "anthropic/new:medium": 1}
    world.cost = {"anthropic/new:medium": 0.01}
    world.go()
    [proposal] = world.items("model-role")
    ctx = world.ctx()

    def missing(argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> tuple[int, str]:
        raise bench.BenchError(f"{argv[0]} is not installed or not on PATH")

    ctx.process = missing

    assert scout.run_heldout(ctx, profile.load(world.profile), str(proposal["id"])) == 1
    assert "heldout-cmd is not installed" in str(world.items("alert")[0]["body"])


def test_forge_inbox_apply_approves_a_proposal_through_the_scout_handler(world: World) -> None:
    from conftest import FORGE, FakeHarnesses

    from agent_forge.cli import Context

    seed(world, "anthropic/base")
    world.solves = {"anthropic/base:medium": 1, "anthropic/new:medium": 1}
    world.cost = {"anthropic/new:medium": 0.01}
    world.go()
    [proposal] = world.items("model-role")
    item_id = str(proposal["id"])
    (world.state / "inbox" / f"{item_id}.answer").write_text("reject", encoding="utf-8")
    fake = FakeHarnesses()
    lines: list[str] = []
    ctx = Context(env={}, home=world.home, run=fake.run, has_cli=fake.has_cli, out=lines.append, forge_command=FORGE)
    # The bot's answer lands in the state dir the context derives from the injected home.
    inbox_dir = ctx.state_dir / "inbox"
    inbox_dir.mkdir(parents=True)
    for name in (f"{item_id}.json", f"{item_id}.answer"):
        (inbox_dir / name).write_text((world.state / "inbox" / name).read_text(encoding="utf-8"), encoding="utf-8")

    assert main(["--profile", str(world.profile), "inbox", "apply", item_id], ctx) == 0

    assert lines == [f"ok: rejected: {proposal['title']}; no held-out run"]
