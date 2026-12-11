"""The inbox contract between forge (writes items, applies answers) and agent-bridge (shows them, writes answers)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import write_profile

from agent_forge import inbox
from agent_forge.cli import Context, main
from agent_forge.inbox import ApplyFailed, InboxError, Item

NOW = datetime(2026, 12, 11, 2, 0, 5, 123456, tzinfo=UTC)
BOTH = ("approve", "reject")


def put(
    state: Path,
    key: str = "learn:eval-case:acme/shop#9",
    kind: inbox.Kind = "eval-case",
    title: str = "Add the case",
    body: str = "details",
    actions: tuple[str, ...] | None = None,
    source: str = "forge learn",
    now: datetime = NOW,
) -> Item:
    given = actions if actions is not None else () if kind in inbox.INFORMATIVE else BOTH
    return inbox.write_item(state, key, kind, title, body, given, source, now)


def answer(state: Path, item: Item, text: str) -> None:
    (inbox.directory(state) / f"{item.id}.answer").write_text(text + "\n", encoding="utf-8")


def test_an_item_is_one_json_file_named_by_a_hash_of_its_key(tmp_path: Path) -> None:
    item = put(tmp_path)

    assert item.id == inbox.item_id("learn:eval-case:acme/shop#9")
    assert len(item.id) == 16 and item.id == item.id.lower() and int(item.id, 16) >= 0
    assert inbox.item_id("learn:eval-case:acme/shop#10") != item.id
    assert sorted(p.name for p in inbox.directory(tmp_path).iterdir()) == [f"{item.id}.json"]  # no temporary file left
    assert json.loads((inbox.directory(tmp_path) / f"{item.id}.json").read_text(encoding="utf-8")) == {
        "version": 1,
        "id": item.id,
        "kind": "eval-case",
        "title": "Add the case",
        "body": "details",
        "actions": ["approve", "reject"],
        "source": "forge learn",
        "created_at": "2026-12-11T02:00:05Z",
    }


def test_an_unanswered_item_is_rewritten_and_an_answered_one_never(tmp_path: Path) -> None:
    first = put(tmp_path, body="first")
    assert put(tmp_path, body="second").id == first.id
    assert inbox.read_item(tmp_path, first.id).body == "second"

    answer(tmp_path, first, "approve")
    kept = put(tmp_path, body="third")

    assert kept.body == "second"  # what is on disk, not what was offered
    assert inbox.read_item(tmp_path, first.id).body == "second"


def test_a_settled_item_is_not_rewritten_either(tmp_path: Path) -> None:
    item = put(tmp_path)
    answer(tmp_path, item, "approve")
    inbox.apply(tmp_path, item.id, {"forge learn": lambda i, a: "done"}, NOW)

    assert put(tmp_path, body="again").body == "details"


@pytest.mark.parametrize(
    ("fields", "problem"),
    [
        ({"title": "two\nlines"}, "title"),
        ({"title": ""}, "title"),
        ({"title": "x" * 121}, "title"),
        ({"body": ""}, "body"),
        ({"body": "x" * 3501}, "body"),
        ({"source": ""}, "source"),
        ({"actions": ("approve",)}, "needs the actions"),
        ({"actions": ()}, "needs the actions"),
        ({"actions": ("approve", "delete")}, "actions must be drawn"),
        ({"actions": ("approve", "approve")}, "needs the actions"),
        ({"now": datetime(2026, 12, 11)}, "time zone"),
    ],
)
def test_an_item_that_breaks_the_contract_is_refused_and_nothing_is_written(
    tmp_path: Path, fields: dict[str, Any], problem: str
) -> None:
    with pytest.raises(InboxError, match=problem):
        put(tmp_path, **fields)

    assert list(inbox.directory(tmp_path).glob("*")) == []


def test_a_report_or_an_alert_has_no_actions(tmp_path: Path) -> None:
    for kind in ("report", "alert"):
        with pytest.raises(InboxError, match="has no actions"):
            put(tmp_path, key=kind, kind=kind, actions=BOTH)
        assert put(tmp_path, key=kind, kind=kind).actions == ()


def test_the_limits_are_met_by_fitting_not_by_failing() -> None:
    assert inbox.fit_title("a\nb  c") == "a b c"
    assert len(inbox.fit_title("w " * 200)) == 120 and inbox.fit_title("w " * 200).endswith("…")
    cut = inbox.fit_body("line\n" * 2000)
    assert len(cut) <= 3500 and cut.endswith("… (cut)")
    assert inbox.fit_body("short") == "short"


def test_apply_runs_the_handler_of_the_items_source_once(tmp_path: Path) -> None:
    item = put(tmp_path)
    answer(tmp_path, item, "approve")
    seen: list[tuple[str, str]] = []

    def learn(got: Item, choice: str) -> str:
        seen.append((got.id, choice))
        return "appended case acme-shop-1-9"

    def other(got: Item, choice: str) -> str:
        raise AssertionError("another source's handler")

    first = inbox.apply(tmp_path, item.id, {"forge learn": learn, "forge scout": other}, NOW)
    second = inbox.apply(tmp_path, item.id, {"forge learn": learn}, NOW + timedelta(minutes=5))

    assert seen == [(item.id, "approve")]  # a success is never repeated
    assert first == second and first.ok and first.message == "appended case acme-shop-1-9"
    stored = json.loads((inbox.directory(tmp_path) / f"{item.id}.result").read_text(encoding="utf-8"))
    assert stored == {"ok": True, "message": "appended case acme-shop-1-9", "at": "2026-12-11T02:00:05Z"}


def test_a_failed_effect_is_recorded_with_its_reason_and_tried_again(tmp_path: Path) -> None:
    item = put(tmp_path)
    answer(tmp_path, item, "approve")
    outcomes = iter(["render exited 1", None])

    def flaky(got: Item, choice: str) -> str:
        problem = next(outcomes)
        if problem:
            raise ApplyFailed(problem + "\nsecond line")
        return "rendered"

    failed = inbox.apply(tmp_path, item.id, {"forge learn": flaky}, NOW)
    assert (failed.ok, failed.message) == (False, "render exited 1 second line")  # one line
    assert inbox.entries(tmp_path)[0].state == "failed"

    retried = inbox.apply(tmp_path, item.id, {"forge learn": flaky}, NOW)
    assert (retried.ok, retried.message) == (True, "rendered")
    assert inbox.read_result(tmp_path, item.id) == retried


def test_a_handler_that_crashes_leaves_a_failure_the_bot_can_show(tmp_path: Path) -> None:
    item = put(tmp_path)
    answer(tmp_path, item, "approve")

    def broken(got: Item, choice: str) -> str:
        raise KeyError("cases")

    result = inbox.apply(tmp_path, item.id, {"forge learn": broken}, NOW)

    assert (result.ok, result.message) == (False, "KeyError: 'cases'")
    assert inbox.read_result(tmp_path, item.id) == result


def test_a_rejection_reaches_the_handler_so_the_producer_can_remember_it(tmp_path: Path) -> None:
    item = put(tmp_path)
    answer(tmp_path, item, "reject")
    seen: list[str] = []

    def learn(got: Item, choice: str) -> str:
        seen.append(choice)
        return "rejected: not proposed again"

    assert inbox.apply(tmp_path, item.id, {"forge learn": learn}, NOW).message == "rejected: not proposed again"
    assert seen == ["reject"]
    assert inbox.entries(tmp_path)[0].state == "rejected"


def test_an_unknown_source_fails_an_approval_and_still_records_a_rejection(tmp_path: Path) -> None:
    approved = put(tmp_path, key="a", source="forge elsewhere")
    rejected = put(tmp_path, key="b", source="forge elsewhere")
    answer(tmp_path, approved, "approve")
    answer(tmp_path, rejected, "reject")

    no = inbox.apply(tmp_path, approved.id, {}, NOW)
    yes = inbox.apply(tmp_path, rejected.id, {}, NOW)

    assert not no.ok and "no handler for items from 'forge elsewhere'" in no.message
    assert yes.ok and yes.message.startswith("rejected;")


def test_apply_refuses_what_cannot_be_applied(tmp_path: Path) -> None:
    waiting = put(tmp_path, key="w")
    report = put(tmp_path, key="r", kind="report")
    bad = put(tmp_path, key="b")
    answer(tmp_path, bad, "maybe")
    answer(tmp_path, report, "approve")

    with pytest.raises(InboxError, match="no item"):
        inbox.apply(tmp_path, "0" * 16, {}, NOW)
    with pytest.raises(InboxError, match="no answer yet"):
        inbox.apply(tmp_path, waiting.id, {}, NOW)
    with pytest.raises(InboxError, match="no actions"):
        inbox.apply(tmp_path, report.id, {}, NOW)
    with pytest.raises(InboxError, match="expected one of approve, reject"):
        inbox.apply(tmp_path, bad.id, {}, NOW)
    for text in ("../x", "ABCDEF0123456789", "short", "0" * 17):
        with pytest.raises(InboxError, match="not an item id"):
            inbox.read_item(tmp_path, text)


def test_a_symlink_is_refused_wherever_it_stands(tmp_path: Path) -> None:
    item = put(tmp_path)
    secret = tmp_path / "secret"
    secret.write_text("approve\n", encoding="utf-8")
    os.symlink(secret, inbox.directory(tmp_path) / f"{item.id}.answer")
    elsewhere = put(tmp_path, key="other")
    (inbox.directory(tmp_path) / f"{elsewhere.id}.json").unlink()
    os.symlink(tmp_path / "missing", inbox.directory(tmp_path) / f"{elsewhere.id}.json")  # dangling

    with pytest.raises(InboxError, match="refused"):
        inbox.apply(tmp_path, item.id, {"forge learn": lambda i, a: "done"}, NOW)
    states = {e.id: e for e in inbox.entries(tmp_path)}
    assert states[item.id].state == "invalid" and "refused" in str(states[item.id].problem)
    assert states[elsewhere.id].state == "invalid" and "refused" in str(states[elsewhere.id].problem)


def test_an_item_file_that_is_not_ours_is_listed_as_invalid_never_skipped(tmp_path: Path) -> None:
    good = put(tmp_path)
    inbox_dir = inbox.directory(tmp_path)
    (inbox_dir / ("1" * 16 + ".json")).write_text("{not json", encoding="utf-8")
    (inbox_dir / ("2" * 16 + ".json")).write_text(json.dumps({"version": 2}), encoding="utf-8")
    (inbox_dir / ("3" * 16 + ".json")).write_text(json.dumps({"version": 1, "id": "4" * 16}), encoding="utf-8")
    (inbox_dir / "notes.txt").write_text("not an item", encoding="utf-8")  # a stray file is not read at all
    (inbox_dir / f".{good.id}.json.tmp").write_text("{", encoding="utf-8")  # nor is a temporary file

    states = {e.id: e.state for e in inbox.entries(tmp_path)}

    assert states == {good.id: "waiting", "1" * 16: "invalid", "2" * 16: "invalid", "3" * 16: "invalid"}


def test_entries_say_where_each_item_stands_oldest_first(tmp_path: Path) -> None:
    waiting = put(tmp_path, key="1", now=NOW)
    answered = put(tmp_path, key="2", now=NOW + timedelta(minutes=1))
    applied = put(tmp_path, key="3", now=NOW + timedelta(minutes=2))
    posted = put(tmp_path, key="4", kind="report", now=NOW + timedelta(minutes=3))
    answer(tmp_path, answered, "approve")
    answer(tmp_path, applied, "approve")
    inbox.apply(tmp_path, applied.id, {"forge learn": lambda i, a: "ok"}, NOW)

    found = inbox.entries(tmp_path)

    assert [(e.id, e.state) for e in found] == [
        (waiting.id, "waiting"),
        (answered.id, "answered"),
        (applied.id, "applied"),
        (posted.id, "posted"),
    ]


def test_prune_removes_only_old_items_that_are_settled(tmp_path: Path) -> None:
    old = NOW - timedelta(days=31)
    done = put(tmp_path, key="done", now=old)
    rejected = put(tmp_path, key="rejected", now=old)
    failed = put(tmp_path, key="failed", now=old)
    report = put(tmp_path, key="report", kind="report", now=old)
    waiting = put(tmp_path, key="waiting", now=old)
    recent = put(tmp_path, key="recent", now=NOW - timedelta(days=29))
    for item in (done, failed, recent):
        answer(tmp_path, item, "approve")
    answer(tmp_path, rejected, "reject")
    for item in (done, rejected, recent):
        inbox.apply(tmp_path, item.id, {"forge learn": lambda i, a: "ok"}, NOW)

    def refuse(i: Item, a: str) -> str:
        raise ApplyFailed("no")

    inbox.apply(tmp_path, failed.id, {"forge learn": refuse}, NOW)  # approved, and the effect failed: it is not settled

    gone = inbox.prune(tmp_path, NOW)

    assert sorted(gone) == sorted([done.id, rejected.id, report.id])
    answered = ("json", "answer", "result")
    expected = {f"{failed.id}.{e}" for e in answered} | {f"{waiting.id}.json"} | {f"{recent.id}.{e}" for e in answered}
    assert {p.name for p in inbox.directory(tmp_path).iterdir()} == expected


def test_a_failed_approval_is_still_there_to_be_applied_again_and_goes_when_it_worked(tmp_path: Path) -> None:
    item = put(tmp_path, now=NOW - timedelta(days=90))
    answer(tmp_path, item, "approve")
    effects = iter([ApplyFailed("render exited 1"), "rendered"])

    def flaky(got: Item, choice: str) -> str:
        outcome = next(effects)
        if isinstance(outcome, ApplyFailed):
            raise outcome
        return outcome

    assert not inbox.apply(tmp_path, item.id, {"forge learn": flaky}, NOW).ok
    assert inbox.prune(tmp_path, NOW) == []  # 90 days on, the approval has still not happened: nothing may erase it

    assert inbox.apply(tmp_path, item.id, {"forge learn": flaky}, NOW).ok  # the owner fixed the render and applied it again
    assert inbox.prune(tmp_path, NOW) == [item.id]


def test_forge_inbox_list_and_apply(home: Path, ctx: tuple[Context, list[str]]) -> None:
    context, out = ctx
    state = home / ".local/state/forge"
    write_profile(home / ".config/forge/profile", {})
    assert main(["inbox", "list"], context) == 0
    assert out[-1].endswith("is empty.")

    item = put(state, title="Add case acme-shop-1-9", source="forge elsewhere")
    put(state, key="r", kind="report", title="Nightly report", now=NOW + timedelta(minutes=1))
    out.clear()
    assert main(["inbox", "list"], context) == 0
    assert [line.split()[:2] for line in out] == [[item.id, "waiting"], [inbox.item_id("r"), "posted"]]
    assert "eval-case" in out[0] and "Add case acme-shop-1-9" in out[0]

    assert main(["inbox", "apply", item.id], context) == 2  # no answer yet
    assert main(["inbox", "apply", "0" * 16], context) == 2  # unknown
    answer(state, item, "approve")
    out.clear()
    assert main(["inbox", "apply", item.id], context) == 1
    assert out == ["FAILED: forge has no handler for items from 'forge elsewhere'"]
    with pytest.raises(SystemExit) as bad:
        main(["inbox", "apply", "../etc/passwd"], context)
    assert bad.value.code == 2
