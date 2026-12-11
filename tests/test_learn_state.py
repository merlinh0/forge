"""What `forge learn` keeps between runs: the ledger, the bookmark, the run record and the lock."""

from __future__ import annotations

import json
import os
import stat
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_forge import learn_state
from agent_forge.learn_state import LearnError, Ledger, RunRecord

T0 = datetime(2026, 12, 11, 1, 0, 0, tzinfo=UTC)


def test_the_latest_result_of_a_step_wins_and_every_cost_is_counted(tmp_path: Path) -> None:
    ledger = Ledger.load(tmp_path / "ledger.jsonl")
    ledger.record("acme/app#7", "label", "failed", "r1", T0, cost=0.25, reason="omp exited 3")
    ledger.record("acme/app#7", "label", "ok", "r2", T0, cost=0.5, data={"category": "code-defect"})
    ledger.record("acme/app#8", "attribution", "skipped", "r2", T0, reason="intro-other-author")

    again = Ledger.load(tmp_path / "ledger.jsonl")

    step = again.step("acme/app#7", "label")
    assert step is not None and (step.status, step.run, step.data) == ("ok", "r2", {"category": "code-defect"})
    assert again.step("acme/app#8", "attribution") is not None and again.step("acme/app#8", "label") is None
    assert again.spent == {"r1": 0.25, "r2": 0.5}  # the failed attempt cost money too
    assert again.steps == ledger.steps


def test_a_step_that_waited_keeps_its_cost_and_the_next_attempt_replaces_it(tmp_path: Path) -> None:
    ledger = Ledger.load(tmp_path / "ledger.jsonl")
    ledger.record("acme/app#7", "label", "waiting", "r1", T0, cost=0.05, reason="omp stopped the call at the run's spending cap")

    waiting = Ledger.load(tmp_path / "ledger.jsonl")
    step = waiting.step("acme/app#7", "label")
    assert step is not None and (step.status, step.cost, step.reason) == (
        "waiting", 0.05, "omp stopped the call at the run's spending cap"
    )  # fmt: skip
    ledger.record("acme/app#7", "label", "ok", "r2", T0, cost=0.5)

    assert Ledger.load(tmp_path / "ledger.jsonl").spent == {"r1": 0.05, "r2": 0.5}


def test_a_candidate_rule_collects_its_fixes_and_follows_its_item_to_a_verdict(tmp_path: Path) -> None:
    ledger = Ledger.load(tmp_path / "ledger.jsonl")
    rule: dict[str, object] = {"id": "await-audit-write", "title": "t"}
    ledger.candidate("await-audit-write", rule, "acme/app#7", "r1", T0)
    ledger.candidate("await-audit-write", {"id": "other-draft"}, "acme/app#9", "r1", T0)  # the first draft stays the rule's
    ledger.candidate("await-audit-write", rule, "acme/app#9", "r1", T0)  # the same fix twice counts once
    group = ledger.groups["await-audit-write"]
    assert (group.fixes, group.rule, group.state) == (["acme/app#7", "acme/app#9"], rule, "pending")

    ledger.emit("a" * 16, "checklist-item", "await-audit-write", "r1", T0)
    assert (group.state, group.item) == ("proposed", "a" * 16)
    ledger.verdict("a" * 16, "approve", T0)
    ledger.shape(["acme/app#7", "acme/app#9"], T0)

    again = Ledger.load(tmp_path / "ledger.jsonl")
    assert again.groups["await-audit-write"].state == "adopted"
    assert again.verdicts == {"a" * 16: "approve"} and again.shaped == {"acme/app#7", "acme/app#9"}
    assert again.emitted["a" * 16] == learn_state.Emitted("checklist-item", "await-audit-write")


def test_a_rejected_rule_stays_rejected(tmp_path: Path) -> None:
    ledger = Ledger.load(tmp_path / "ledger.jsonl")
    ledger.candidate("g", {"id": "g"}, "acme/app#7", "r1", T0)
    ledger.emit("b" * 16, "checklist-item", "g", "r1", T0)
    ledger.verdict("b" * 16, "reject", T0)
    ledger.candidate("g", {"id": "g"}, "acme/app#9", "r2", T0)

    assert Ledger.load(tmp_path / "ledger.jsonl").groups["g"].state == "rejected"


def test_a_torn_last_line_is_cut_off_and_the_next_event_does_not_stick_to_it(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    Ledger.load(path).record("acme/app#7", "label", "ok", "r1", T0, cost=0.5)
    with path.open("ab") as f:
        f.write(b'{"kind": "step", "fix": "acme/app#8", "st')  # the power went out in the middle of a write

    ledger = Ledger.load(path)
    assert ledger.repaired == 1 and ledger.step("acme/app#8", "label") is None
    ledger.record("acme/app#8", "label", "ok", "r2", T0, cost=0.5)

    clean = Ledger.load(path)
    assert clean.repaired == 0 and clean.step("acme/app#8", "label") is not None and clean.step("acme/app#7", "label") is not None
    assert all(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines())


def test_a_whole_event_that_only_lacks_its_newline_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    event: dict[str, object] = {
        "kind": "step",
        "fix": "acme/app#7",
        "step": "label",
        "status": "ok",
        "cost": 0.5,
        "data": {},
        "run": "r1",
    }
    path.write_text(json.dumps(event), encoding="utf-8")  # no newline

    ledger = Ledger.load(path)
    assert ledger.repaired == 0 and ledger.step("acme/app#7", "label") is not None
    ledger.record("acme/app#8", "label", "ok", "r2", T0)

    assert sorted(Ledger.load(path).steps) == [("acme/app#7", "label"), ("acme/app#8", "label")]


@pytest.mark.parametrize(
    ("lines", "problem"),
    [
        (['{"kind": "step"', '{"kind": "shaped", "fixes": []}'], "line 1: not valid JSON"),
        (["[1]", '{"kind": "shaped", "fixes": []}'], "line 1: expected an object"),
        (['{"kind": "nope"}', '{"kind": "shaped", "fixes": []}'], "unknown event kind 'nope'"),
        (['{"kind": "step", "fix": "a#1"}', '{"kind": "shaped", "fixes": []}'], "a step event needs"),
        (['{"kind": "verdict", "item": "x", "answer": "approve"}', '{"kind": "shaped", "fixes": []}'], "a verdict event needs"),
    ],
)
def test_a_corrupt_line_that_is_not_the_last_stops_the_run_and_is_never_skipped(
    tmp_path: Path, lines: list[str], problem: str
) -> None:
    path = tmp_path / "ledger.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    with pytest.raises(LearnError, match=problem):
        Ledger.load(path)


def test_the_bookmark_and_the_run_record_round_trip_and_refuse_nonsense(tmp_path: Path) -> None:
    assert learn_state.read_bookmark(tmp_path) is None and learn_state.read_run(tmp_path) is None
    learn_state.write_bookmark(tmp_path, T0)
    learn_state.write_run(tmp_path, RunRecord("r1", T0, "running"), note="x")

    assert learn_state.read_bookmark(tmp_path) == T0
    assert learn_state.read_run(tmp_path) == RunRecord("r1", T0, "running")
    (tmp_path / "bookmark.json").write_text('{"at": "yesterday"}', encoding="utf-8")
    with pytest.raises(LearnError, match="ISO 8601 time with its zone"):
        learn_state.read_bookmark(tmp_path)
    (tmp_path / "run.json").write_text(
        json.dumps({"id": "r1", "started_at": "2026-12-11T01:00:00Z", "status": "paused"}), encoding="utf-8"
    )
    with pytest.raises(LearnError, match="running, done or crashed"):
        learn_state.read_run(tmp_path)
    (tmp_path / "run.json").write_text("{nope", encoding="utf-8")
    with pytest.raises(LearnError, match="not valid JSON"):
        learn_state.read_run(tmp_path)


def test_only_one_run_holds_the_lock_and_a_crash_leaves_none_behind(tmp_path: Path) -> None:
    with (
        learn_state.locked(tmp_path),
        pytest.raises(LearnError, match="another forge learn run holds"),
        learn_state.locked(tmp_path),
    ):
        raise AssertionError("two runs at once")
    with learn_state.locked(tmp_path):  # released with the first run's file descriptor
        pass


def test_the_lock_names_who_holds_it_and_raises_the_error_it_is_given(tmp_path: Path) -> None:
    with (
        learn_state.locked(tmp_path),
        pytest.raises(RuntimeError, match=r"another forge scout run holds .*/lock"),
        learn_state.locked(tmp_path, "forge scout", RuntimeError),
    ):
        raise AssertionError("two runs at once")


def test_replace_text_keeps_the_mode_of_the_file_it_replaces(tmp_path: Path) -> None:
    path = tmp_path / "cases.json"
    path.write_text("[]\n", encoding="utf-8")
    os.chmod(path, 0o644)

    learn_state.replace_text(path, "[1]\n")

    assert path.read_text(encoding="utf-8") == "[1]\n" and stat.S_IMODE(path.stat().st_mode) == 0o644
    assert [p.name for p in tmp_path.iterdir()] == ["cases.json"]  # no temporary file left


def test_serialised_makes_the_second_caller_wait_where_locked_refuses(tmp_path: Path) -> None:
    path = tmp_path / "apply.lock"
    order: list[str] = []
    held, release = threading.Event(), threading.Event()

    def holder() -> None:
        with learn_state.serialised(path):
            order.append("holder in")
            held.set()
            release.wait(timeout=10)
            order.append("holder out")

    def waiter() -> None:
        with learn_state.serialised(path):
            order.append("waiter in")

    first = threading.Thread(target=holder)
    first.start()
    assert held.wait(timeout=10)
    second = threading.Thread(target=waiter)
    second.start()
    second.join(timeout=0.3)

    assert second.is_alive() and order == ["holder in"]  # it waits, it does not fail
    release.set()
    first.join(timeout=10)
    second.join(timeout=10)
    assert order == ["holder in", "holder out", "waiter in"]
