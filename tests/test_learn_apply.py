"""What an answer does: `forge inbox apply` on the items `forge learn` wrote."""

from __future__ import annotations

import json
import threading
from datetime import date
from pathlib import Path
from typing import cast

import pytest
from learn_world import CASES, CHECKLIST, NOW, World, fix_ok, label, missed, report, rule

from agent_forge import checklist, inbox, learn, profile

SINCE = date(2026, 12, 8)
BODY_RULE = "await-the-audit-write"


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def answer(world: World, item: inbox.Item, text: str) -> None:
    (inbox.directory(world.state) / f"{item.id}.answer").write_text(text + "\n", encoding="utf-8")


def apply(world: World, item: inbox.Item) -> inbox.Result:
    prof = profile.load(world.root / "profile")
    handlers = {learn.SOURCE: learn.handler(prof, world.state, world.spawn, {}, lambda: NOW)}
    return inbox.apply(world.state, item.id, handlers, NOW)


def cases(world: World) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], json.loads((world.root / "profile/bench/review/cases.json").read_text(encoding="utf-8")))


def propose(world: World, *numbers: int) -> None:
    """A run in which the review missed these fixes: an eval case each, and the same rule drafted for each."""
    world.report = report(*(fix_ok(n, intro=n - 4) for n in numbers))
    for n in numbers:
        world.asks[("label", f"acme/app#{n}")] = [label()]
        world.asks[("rule", f"acme/app#{n}")] = [rule()]
        world.replays[f"acme/app#{n}"] = [missed()]
    world.run(since=SINCE)


def card(world: World, kind: str, ref: str = "") -> inbox.Item:
    found = [i for i in world.of(kind) if ref in i.title]
    assert len(found) == 1, [i.title for i in found]
    return found[0]


# --- an eval case ----------------------------------------------------------------------------------


def test_approving_an_eval_case_appends_it_as_held_out_and_renders_the_suites(world: World) -> None:
    propose(world, 7)
    item = card(world, "eval-case")
    answer(world, item, "approve")

    result = apply(world, item)

    assert (result.ok, result.message) == (True, "case app-3-7 added as held-out to cases.json; suites rendered")
    appended = cases(world)[-1]
    assert cases(world)[:-1] == CASES and appended["id"] == "app-3-7" and appended["split"] == "held-out"
    assert list(appended)[:4] == ["id", "kind", "split", "repo"]  # the key order build.py writes
    assert appended["intro"] == {"pr": 3, "sha": f"{3 + 5000:040x}", "lines": 6}
    assert appended["clone"] == "~/clones/acme__app"  # home-relative, as the existing cases write theirs
    assert appended["label"] == {k: v for k, v in json.loads(label()).items() if k not in ("category", "visible_in_diff")}
    raw = (world.root / "profile/bench/review/cases.json").read_text(encoding="utf-8")
    assert raw == json.dumps(cases(world), indent=1, ensure_ascii=False) + "\n"  # the file's own format, byte for byte
    assert world.spawned == [["sh", "-c", f"cd {world.root / 'profile'} && render-suites"]]
    assert world.ledger().verdicts == {item.id: "approve"}

    assert apply(world, item) == result and len(world.spawned) == 1 and len(cases(world)) == 2  # a success is final


def test_a_render_that_fails_is_reported_and_the_retry_adds_nothing_twice(world: World) -> None:
    propose(world, 7)
    item = card(world, "eval-case")
    answer(world, item, "approve")
    world.render_code = 1

    failed = apply(world, item)

    assert not failed.ok and failed.message == "the render command exited 1: render failed: boom"
    assert len(cases(world)) == 2 and world.ledger().verdicts == {}  # the case is in, the verdict is not recorded yet
    world.render_code = 0

    retried = apply(world, item)

    assert retried.ok and retried.message == "case app-3-7 was already in cases.json; suites rendered"
    assert len(cases(world)) == 2 and len(world.spawned) == 2
    assert world.ledger().verdicts == {item.id: "approve"}


def test_rejecting_an_eval_case_adds_nothing_and_is_remembered(world: World) -> None:
    propose(world, 7)
    item = card(world, "eval-case")
    answer(world, item, "reject")

    result = apply(world, item)

    assert result.ok and result.message == "rejected: the case acme/app#7 is not added, and not proposed again"
    assert cases(world) == CASES and world.spawned == [] and world.ledger().verdicts == {item.id: "reject"}
    world.run(since=SINCE)  # the fix is settled in the ledger: it does not come back as a proposal
    assert inbox.read_answer(world.state, item.id) == "reject" and len(world.of("eval-case")) == 1


def test_an_item_the_ledger_does_not_know_is_refused_with_the_reason(world: World) -> None:
    propose(world, 7)
    stranger = inbox.write_item(world.state, "someone-else", "eval-case", "x", "y", inbox.ANSWERS, "forge learn", NOW)
    answer(world, stranger, "approve")

    result = apply(world, stranger)

    assert not result.ok and "the ledger does not know item" in result.message and cases(world) == CASES


# --- a checklist rule -------------------------------------------------------------------------------


def test_approving_a_rule_appends_it_validated_and_marks_the_cases_that_shaped_it_tune(world: World) -> None:
    propose(world, 7, 8)
    for item in world.of("eval-case"):
        answer(world, item, "approve")
        assert apply(world, item).ok
    assert [c["split"] for c in cases(world)] == ["held-out", "held-out", "held-out"]
    rule_card = card(world, "checklist-item")
    answer(world, rule_card, "approve")

    result = apply(world, rule_card)

    assert (result.ok, result.message) == (True, f"rule {BODY_RULE} appended to checklist.yml; 2 case(s) marked tune")
    text = (world.root / "profile/checklist.yml").read_text(encoding="utf-8")
    assert text.startswith(CHECKLIST.rstrip("\n"))  # what was there is untouched
    items = {i.id: i for i in checklist.load(world.root / "profile/checklist.yml")}
    assert sorted(items) == [BODY_RULE, "existing-rule"]
    added = items[BODY_RULE]
    assert added.evidence == ("acme/app#7", "acme/app#8") and added.enforcement == "prose"
    assert [(c["id"], c["split"]) for c in cases(world)] == [("old-1-2", "held-out"), ("app-3-7", "tune"), ("app-4-8", "tune")]
    assert len(world.spawned) == 3  # two cases, and the suites again for the cases that changed split
    ledger = world.ledger()
    assert ledger.groups[BODY_RULE].state == "adopted" and ledger.shaped == {"acme/app#7", "acme/app#8"}


def test_a_case_approved_after_the_rule_it_shaped_goes_in_as_tune(world: World) -> None:
    propose(world, 7, 8)
    rule_card = card(world, "checklist-item")
    answer(world, rule_card, "approve")
    assert apply(world, rule_card).message == f"rule {BODY_RULE} appended to checklist.yml; 0 case(s) marked tune"
    late = card(world, "eval-case", "app-3-7")
    assert (
        "(as tune: a rule already drew on it)" not in late.body
    )  # the card was written before the rule: only the case's split follows
    answer(world, late, "approve")

    assert apply(world, late).message == "case app-3-7 added as tune to cases.json; suites rendered"

    assert [(c["id"], c["split"]) for c in cases(world)][-1] == ("app-3-7", "tune")


def test_a_rule_is_never_appended_to_a_checklist_that_does_not_load_or_that_already_has_the_id(world: World) -> None:
    propose(world, 7, 8)
    rule_card = card(world, "checklist-item")
    answer(world, rule_card, "approve")
    path = world.root / "profile/checklist.yml"

    path.write_text(CHECKLIST + "  - id: broken\n    title: no check here\n", encoding="utf-8")
    broken = apply(world, rule_card)
    assert not broken.ok and broken.message.startswith("checklist.yml is invalid, so nothing was appended:")
    assert path.read_text(encoding="utf-8") == CHECKLIST + "  - id: broken\n    title: no check here\n"

    path.write_text(CHECKLIST.replace("existing-rule", BODY_RULE), encoding="utf-8")  # an item with this id, and another meaning
    taken = apply(world, rule_card)
    assert not taken.ok and taken.message == f"checklist.yml already has an item '{BODY_RULE}' that is not this rule"
    assert path.read_text(encoding="utf-8") == CHECKLIST.replace("existing-rule", BODY_RULE)
    assert world.ledger().groups[BODY_RULE].state == "proposed"  # nothing was adopted

    path.write_text(CHECKLIST, encoding="utf-8")
    assert apply(world, rule_card).ok  # the owner fixed the file: the same answer applies now
    assert [i.id for i in checklist.load(path)] == ["existing-rule", BODY_RULE]


def test_a_profile_without_a_checklist_gets_one(world: World) -> None:
    world.profile(checklist=None)
    propose(world, 7, 8)
    rule_card = card(world, "checklist-item")
    answer(world, rule_card, "approve")

    assert apply(world, rule_card).ok

    assert [i.id for i in checklist.load(world.root / "profile/checklist.yml")] == [BODY_RULE]


def test_rejecting_a_rule_closes_it_for_good(world: World) -> None:
    propose(world, 7, 8)
    rule_card = card(world, "checklist-item")
    answer(world, rule_card, "reject")

    result = apply(world, rule_card)

    assert result.message == f"rejected: the rule {BODY_RULE} is not added, and not proposed again"
    assert world.ledger().groups[BODY_RULE].state == "rejected"
    assert (world.root / "profile/checklist.yml").read_text(encoding="utf-8") == CHECKLIST


def test_an_empty_items_list_becomes_the_list_the_rule_opens(world: World) -> None:
    world.profile(checklist="version: 1\nitems: []\n")
    propose(world, 7, 8)
    rule_card = card(world, "checklist-item")
    answer(world, rule_card, "approve")

    assert apply(world, rule_card).ok

    assert [i.id for i in checklist.load(world.root / "profile/checklist.yml")] == [BODY_RULE]


def test_a_rule_that_would_not_load_where_it_lands_is_never_written(world: World) -> None:
    items_first = (
        CHECKLIST.replace("version: 1\n", "") + "version: 1\n"
    )  # loads, but the end of the file is not the end of the list
    world.profile(checklist=items_first)
    propose(world, 7, 8)
    rule_card = card(world, "checklist-item")
    answer(world, rule_card, "approve")

    result = apply(world, rule_card)

    assert not result.ok and result.message.startswith("checklist.yml would not load with the rule appended:")
    assert (world.root / "profile/checklist.yml").read_text(encoding="utf-8") == items_first  # as it was
    assert not list((world.root / "profile").glob(".checklist.yml*"))  # and no staged copy left behind
    assert world.ledger().groups[BODY_RULE].state == "proposed"


def test_a_render_that_failed_after_a_rule_marked_cases_tune_runs_again_on_the_retry(world: World) -> None:
    propose(world, 7, 8)
    for item in world.of("eval-case"):
        answer(world, item, "approve")
        assert apply(world, item).ok
    rule_card = card(world, "checklist-item")
    answer(world, rule_card, "approve")
    world.render_code = 1
    renders = len(world.spawned)

    failed = apply(world, rule_card)

    assert not failed.ok and "the render command exited 1" in failed.message
    assert [c["split"] for c in cases(world)][1:] == ["tune", "tune"] and len(
        world.spawned
    ) == renders + 1  # the cases are marked
    world.render_code = 0

    retried = apply(world, rule_card)

    assert retried.ok and retried.message == f"rule {BODY_RULE} was already in checklist.yml; 0 case(s) marked tune"
    assert len(world.spawned) == renders + 2  # the suites were rendered after all
    assert [i.id for i in checklist.load(world.root / "profile/checklist.yml")].count(BODY_RULE) == 1


# --- approvals at once -----------------------------------------------------------------------------


def race(world: World, monkeypatch: pytest.MonkeyPatch, first: inbox.Item, second: inbox.Item) -> dict[str, inbox.Result]:
    """Two approvals applied at the same time, as the bot applies them (one `forge inbox apply` for each, in parallel).

    The first is held right before it writes the cases file, from what it read; the second is given time to run to its
    end. When nothing serialises them the second finishes first and the first then writes over its change.
    """
    paused, resume = threading.Event(), threading.Event()
    replace = learn.replace_text

    def slow_replace(path: Path, text: str) -> None:
        if threading.current_thread().name == "first" and path.name == "cases.json":
            paused.set()
            resume.wait(timeout=10)
        replace(path, text)

    monkeypatch.setattr(learn, "replace_text", slow_replace)
    results: dict[str, inbox.Result] = {}

    def approve(item: inbox.Item) -> None:
        results[item.id] = apply(world, item)

    threads = [threading.Thread(target=approve, args=(i,), name=n) for n, i in (("first", first), ("second", second))]
    threads[0].start()
    assert paused.wait(timeout=10)
    threads[1].start()
    threads[1].join(timeout=0.5)  # nothing in the way: it is done long before this. A lock holds it here until the first ends
    resume.set()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    return results


def test_two_case_approvals_at_once_both_land(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    propose(world, 7, 8)
    first, second = sorted(world.of("eval-case"), key=lambda i: i.title)
    for item in (first, second):
        answer(world, item, "approve")

    results = race(world, monkeypatch, first, second)

    assert all(r.ok for r in results.values()) and len(results) == 2
    assert [(c["id"], c["split"]) for c in cases(world)] == [
        ("old-1-2", "held-out"),
        ("app-3-7", "held-out"),
        ("app-4-8", "held-out"),
    ]


def test_a_rule_and_a_case_approved_at_once_both_land_and_the_case_follows_the_rule(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    propose(world, 7, 8)
    early = card(world, "eval-case", "app-3-7")
    answer(world, early, "approve")
    assert apply(world, early).ok  # the rule below will mark this case tune: it rewrites the cases file
    rule_card, late = card(world, "checklist-item"), card(world, "eval-case", "app-4-8")
    for item in (rule_card, late):
        answer(world, item, "approve")

    results = race(world, monkeypatch, rule_card, late)  # the rule holds the file first, from its read

    assert all(r.ok for r in results.values()) and len(results) == 2
    assert [i.id for i in checklist.load(world.root / "profile/checklist.yml")] == ["existing-rule", BODY_RULE]
    # The late case was approved after the rule: it enters as `tune`, because the rule's verdict is in the ledger it reads.
    assert [(c["id"], c["split"]) for c in cases(world)] == [("old-1-2", "held-out"), ("app-3-7", "tune"), ("app-4-8", "tune")]
