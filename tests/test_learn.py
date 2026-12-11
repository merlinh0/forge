"""`forge learn` against a scripted world: the delivery contract, step by step."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from learn_world import (
    LABEL,
    NOW,
    RULE,
    ScriptedOmp,
    World,
    attribution,
    caught,
    fix_ok,
    label,
    missed,
    pull,
    report,
    rule,
)

from agent_forge import inbox, learn, learn_state
from agent_forge.learn_model import ModelError, ReplayError
from agent_forge.learn_state import LearnError

KEY = "acme/app#7"
ANCHOR = datetime(2026, 12, 9, 23, 0, tzinfo=UTC)  # --since 2026-12-08: midnight in Paris, plus the 2 days of overlap


def happy(world: World, number: int = 7, intro: int = 3, caught_it: bool = False, with_rule: bool = True) -> str:
    """A fix of acme/app whose label is a visible code defect; the review misses it (or catches it)."""
    key = f"acme/app#{number}"
    world.asks[("label", key)] = [label()]
    world.replays[key] = [caught() if caught_it else missed()]
    if with_rule:
        world.asks[("rule", key)] = [rule()]
    return key


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_the_first_run_needs_a_starting_day_and_does_not_invent_one(world: World) -> None:
    world.report = report(fix_ok())

    with pytest.raises(LearnError, match=r"no bookmark yet: choose where to start with `forge learn --since YYYY-MM-DD`"):
        world.run()

    assert not (world.state / "learn").exists() and world.windows == []  # nothing was read, no run was started


def alerts(world: World) -> list[inbox.Item]:
    return sorted(world.of("alert"), key=lambda i: i.title)


def test_a_run_that_cannot_start_leaves_an_alert_for_each_day_it_does_not_run(world: World) -> None:
    world.report = report(fix_ok())

    for now in (NOW, NOW + timedelta(hours=6), NOW + timedelta(days=1)):  # twice the first day, once the next
        with pytest.raises(LearnError, match="no bookmark yet"):
            world.run(now=now)

    first, second = alerts(world)  # one a day, however many tries
    assert first.kind == "alert" and first.actions == () and first.source == "forge learn"
    assert first.title.startswith("forge learn did not run on 2026-12-11: there is no bookmark yet")
    assert second.title.startswith("forge learn did not run on 2026-12-12: there is no bookmark yet")
    assert "no fix was read" in first.body and "LearnError: there is no bookmark yet" in first.body
    assert not (world.state / "learn").exists() and world.of("report") == []  # no run record: no heartbeat either


def test_an_unreadable_ledger_stops_every_night_and_every_night_says_so(world: World) -> None:
    world.report = report(fix_ok())
    happy(world)
    world.run(since=date(2026, 12, 8))
    ledger = world.state / "learn" / "ledger.jsonl"
    lines = ledger.read_text(encoding="utf-8").splitlines(keepends=True)
    ledger.write_text("{not json\n" + "".join(lines[1:]), encoding="utf-8")
    before = {i.id for i in alerts(world)}

    for night in (1, 2):
        with pytest.raises(LearnError, match="line 1: not valid JSON"):
            world.run(now=NOW + timedelta(days=night))

    new = [a for a in alerts(world) if a.id not in before]
    days = ["forge learn did not run on 2026-12-12", "forge learn did not run on 2026-12-13"]
    assert [a.title.split(":")[0] for a in new] == days  # the day is in the key: each night has an alert of its own
    assert all("not valid JSON" in a.body for a in new)
    record = learn_state.read_run(world.state / "learn")
    assert record is not None and record.status == "done"  # the failed nights started no run


def test_an_unreadable_run_record_and_a_run_already_in_progress_are_alerts_too(world: World) -> None:
    world.report = report()
    world.run(since=date(2026, 12, 8))
    (world.state / "learn" / "run.json").write_text("{nope", encoding="utf-8")
    with pytest.raises(LearnError, match="not valid JSON"):
        world.run(now=NOW + timedelta(days=1))
    learn_state.write_run(world.state / "learn", learn_state.RunRecord("r", NOW, "done"))

    with learn_state.locked(world.state / "learn"), pytest.raises(LearnError, match="another forge learn run holds"):
        world.run(now=NOW + timedelta(days=2))

    by_day = {a.title.split(":")[0]: a for a in alerts(world)}
    assert sorted(by_day) == ["forge learn did not run on 2026-12-12", "forge learn did not run on 2026-12-13"]
    assert "run.json is not valid JSON" in by_day["forge learn did not run on 2026-12-12"].body
    assert "another forge learn run holds" in by_day["forge learn did not run on 2026-12-13"].body


def test_a_dry_run_that_cannot_start_writes_nothing(world: World) -> None:
    world.report = report(fix_ok())

    with pytest.raises(LearnError, match="no bookmark yet"):
        world.run(dry_run=True)

    assert not world.state.exists()  # no alert, no state: a dry run only says


def test_a_run_that_dies_after_it_started_leaves_one_alert_not_two(world: World) -> None:
    world.report = report(fix_ok())
    key = happy(world)
    world.replays[key] = [RuntimeError("the machine fell over")]

    with pytest.raises(RuntimeError, match="fell over"):
        world.run(since=date(2026, 12, 8))

    (alert,) = alerts(world)
    assert "crashed" in alert.title and "did not run" not in alert.title


def test_a_fix_goes_through_every_step_and_the_run_ends_with_a_report(world: World) -> None:
    world.report = report(fix_ok())
    happy(world)

    code = world.run(since=date(2026, 12, 8))

    assert code == 0 and world.windows == [(date(2026, 12, 8), date(2026, 12, 11))]
    ledger = world.ledger()
    assert [world.status(KEY, s) for s in ("label", "gate", "replay", "item", "rule", "candidate")] == ["ok"] * 6
    assert (KEY, "attribution") not in ledger.steps
    assert [(kind, cap) for kind, _, cap in world.prompts] == [
        ("label", 5.0),
        ("rule", pytest.approx(4.3)),
    ]  # a call may spend what is left
    assert world.replayed == [("app-3-7", f"{3 + 5000:040x}")]

    (card,) = world.of("eval-case")
    assert card.actions == ("approve", "reject") and card.source == "forge learn"
    assert card.title == "Eval case app-3-7: the review missed it"
    assert "**Defect.** The handler starts the audit write without awaiting it." in card.body and "missed" in card.body
    assert ledger.emitted[card.id] == learn_state.Emitted("eval-case", KEY)
    assert world.of("checklist-item") == []  # one fix is not a pattern: min_occurrences is 2

    (heartbeat,) = world.of("report")
    assert heartbeat.actions == () and heartbeat.title == "forge learn 2026-12-11: 1 fix(es), 1 proposal(s), $1.00"
    assert (
        "Fixes seen 1: 0 already learned, 0 skipped on attribution, 1 worked on, 0 waiting, 0 not attributed." in heartbeat.body
    )
    assert "Replayed 1 (arm `triggered-v2`): caught 0, missed 1." in heartbeat.body
    assert "1 candidate(s) pending, each needs 2 fixes." in heartbeat.body and "Spend $1.00 of $5.00." in heartbeat.body
    assert learn_state.read_bookmark(world.state / "learn") == NOW  # every fix is settled
    record = learn_state.read_run(world.state / "learn")
    assert record is not None and record.status == "done"


def test_a_review_that_caught_the_bug_still_makes_an_eval_case_but_no_rule(world: World) -> None:
    world.report = report(fix_ok())
    key = happy(world, caught_it=True, with_rule=False)

    world.run(since=date(2026, 12, 8))

    (card,) = world.of("eval-case")
    assert card.title.endswith("the review caught it") and [k for k, *_ in world.prompts] == ["label"]
    assert world.ledger().step(key, "candidate") is None
    assert "caught 1, missed 0" in world.of("report")[0].body


def test_a_rerun_over_the_same_window_repeats_nothing(world: World) -> None:
    world.report = report(fix_ok())
    happy(world)
    world.run(since=date(2026, 12, 8))
    asked, replayed = list(world.prompts), list(world.replayed)

    code = world.run(now=NOW + timedelta(days=1))  # the window is the bookmark minus 2 days: the fix is in it again

    assert code == 0 and world.prompts == asked and world.replayed == replayed  # no paid step twice
    assert world.windows[-1] == (date(2026, 12, 9), date(2026, 12, 12))  # bookmark 2026-12-11 02:30 Paris, minus 2 days
    assert len(world.of("eval-case")) == 1 and len(world.of("report")) == 2  # a new heartbeat, no new proposal
    assert (
        "1 already learned, 0 skipped on attribution, 0 worked on"
        in sorted(world.of("report"), key=lambda i: i.created_at)[-1].body
    )


def test_a_run_that_dies_resumes_where_it_stopped_and_alerts_on_the_next_run(world: World) -> None:
    world.report = report(fix_ok())
    key = happy(world)
    world.replays[key] = [RuntimeError("the machine fell over"), missed()]

    with pytest.raises(RuntimeError, match="fell over"):
        world.run(since=date(2026, 12, 8))

    ledger = world.ledger()
    assert ledger.step(key, "label") is not None and ledger.step(key, "replay") is None  # the paid label is kept
    record = learn_state.read_run(world.state / "learn")
    assert record is not None and record.status == "crashed"
    (alert,) = world.of("alert")
    assert "crashed" in alert.title and "RuntimeError: the machine fell over" in alert.body
    assert learn_state.read_bookmark(world.state / "learn") == ANCHOR

    assert world.run(now=NOW + timedelta(hours=1), since=date(2026, 12, 8)) == 0
    assert [k for k, *_ in world.prompts] == ["label", "rule"]  # the label was not asked again
    assert len(world.replayed) == 2 and len(world.of("eval-case")) == 1
    assert learn_state.read_bookmark(world.state / "learn") == NOW + timedelta(hours=1)


def test_a_record_that_never_finished_is_an_alert_on_the_next_run(world: World) -> None:
    world.report = report()
    root = world.state / "learn"
    learn_state.write_run(
        root, learn_state.RunRecord("20261210T013000Z", NOW - timedelta(days=1), "running")
    )  # killed: no one wrote "crashed"

    world.run(since=date(2026, 12, 8))

    (alert,) = world.of("alert")
    assert alert.title == "forge learn run 20261210T013000Z never finished"
    assert "died or was killed" in alert.body and "repeats none of them" in alert.body
    assert learn_state.read_run(root) == learn_state.RunRecord("20261211T013000Z", NOW, "done")


def test_two_runs_at_once_are_refused(world: World) -> None:
    world.report = report()
    with learn_state.locked(world.state / "learn"), pytest.raises(LearnError, match="another forge learn run holds"):
        world.run(since=date(2026, 12, 8))


def test_a_torn_ledger_is_repaired_and_said(world: World) -> None:
    world.report = report()
    ledger = world.state / "learn" / "ledger.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_text('{"kind": "step", "fix": "a#1", "ste', encoding="utf-8")

    world.run(since=date(2026, 12, 8))

    assert [a.title for a in world.of("alert")] == ["forge learn: the ledger had a torn last line"]


# --- what is skipped, and why ---------------------------------------------------------------------


def test_fixes_that_do_not_make_a_case_are_skipped_with_their_reason_and_settle(world: World) -> None:
    world.report = report(
        (pull(1), attribution("intro-other-author")),
        (pull(2), attribution("intro-direct-push")),
        (pull(3), attribution("no-old-lines")),
        fix_ok(4),
        fix_ok(5),
        fix_ok(6),
    )
    world.asks[("label", "acme/app#4")] = [label(category="spec-change")]
    world.asks[("label", "acme/app#5")] = [label(visible_in_diff=False)]
    world.asks[("label", "acme/app#6")] = [label(category="misattributed")]

    code = world.run(since=date(2026, 12, 8))

    ledger = world.ledger()
    reasons = {fix: s.reason for (fix, _), s in ledger.steps.items() if s.status == "skipped"}
    assert reasons == {
        "acme/app#1": "intro-other-author: someone else's PR introduced the bug",
        "acme/app#2": "intro-direct-push: no PR introduced the bug: a direct push",
        "acme/app#3": "no-old-lines: the fix only adds lines, or touches only tests, docs and data",
        "acme/app#4": "labelled spec-change",
        "acme/app#5": "a code defect, but not visible in the introducing diff",
        "acme/app#6": "labelled misattributed",
    }
    assert code == 0 and world.replayed == [] and world.of("eval-case") == []  # no replay was paid for
    body = world.of("report")[0].body
    assert "attribution: intro-other-author" in body and "label: spec-change" in body and "label: not visible in the diff" in body
    assert learn_state.read_bookmark(world.state / "learn") == NOW


def test_a_fix_attributed_late_is_picked_up_when_it_becomes_usable(world: World) -> None:
    world.report = report((pull(7), attribution("intro-other-author")))
    world.run(since=date(2026, 12, 8))
    assert world.status(KEY, "attribution") == "skipped"

    world.report = report(fix_ok())  # the accounts changed, or the attribution was refined
    happy(world)
    world.run(now=NOW + timedelta(days=1))

    assert world.status(KEY, "attribution") == "ok"
    assert len(world.of("eval-case")) == 1


# --- sources that fail ----------------------------------------------------------------------------


def test_an_unavailable_source_is_an_alert_never_no_fixes(world: World) -> None:
    world.down = "gh has no token for me (exit code 1); run `gh auth login`"

    code = world.run(since=date(2026, 12, 8))

    assert code == 1
    (alert,) = world.of("alert")
    assert alert.title == "forge learn: a source was unavailable, the bookmark stays"
    assert "no fix was read" in alert.body and "run `gh auth login`" in alert.body
    assert learn_state.read_bookmark(world.state / "learn") == ANCHOR
    (heartbeat,) = world.of("report")
    assert "Bookmark NOT moved: a source was unavailable" in heartbeat.body and "needs attention" in heartbeat.title
    assert world.prompts == []


def test_a_fix_that_could_not_be_attributed_holds_the_bookmark_and_the_others_go_on(world: World) -> None:
    world.report = report(
        fix_ok(), (pull(8, "acme/lib"), attribution("no-clone", detail="git clone of acme/lib failed: not found"))
    )
    happy(world)

    code = world.run(since=date(2026, 12, 8))

    assert code == 1
    assert len(world.of("eval-case")) == 1  # the attributed fix was learned from
    (alert,) = world.of("alert")
    assert "acme/lib#8 could not be attributed (no-clone): git clone of acme/lib failed: not found" in alert.body
    assert learn_state.read_bookmark(world.state / "learn") == ANCHOR
    assert "1 not attributed" in world.of("report")[0].body
    assert world.ledger().step("acme/lib#8", "attribution") is None  # not recorded: it is not a skip, it is a gap


def test_a_github_read_that_fails_leaves_the_fix_unsettled_and_unrecorded(world: World) -> None:
    from agent_forge import outcomes

    world.report = report(fix_ok())
    world.gather_fails[KEY] = outcomes.OutcomesError("repos/acme/app/pulls/7, after 4 attempt(s): HTTP 502")

    assert world.run(since=date(2026, 12, 8)) == 1

    assert world.ledger().steps == {} and world.prompts == []
    assert "HTTP 502" in world.of("alert")[0].body
    assert learn_state.read_bookmark(world.state / "learn") == ANCHOR
    assert "acme/app#7 (a source could not be read)" in world.of("report")[0].body

    happy(world)  # the next night GitHub answers
    world.gather_fails.clear()
    assert world.run(now=NOW + timedelta(days=1)) == 0  # no --since: the first run's day is its bookmark
    assert world.windows[-1][0] == date(2026, 12, 8) and len(world.of("eval-case")) == 1


# --- steps that fail ------------------------------------------------------------------------------


def test_a_failed_step_is_settled_with_its_reason_counted_and_tried_again_next_run(world: World) -> None:
    world.report = report(fix_ok())
    world.asks[("label", KEY)] = [ModelError("omp exited 3 (it reached its spending cap): ", 0.9), "no json at all", label()]
    world.replays[KEY] = [missed()]
    world.asks[("rule", KEY)] = [rule()]

    assert world.run(since=date(2026, 12, 8)) == 1  # the failure needs attention
    failed = world.ledger().step(KEY, "label")
    assert failed is not None and failed.status == "failed" and failed.cost == 0.9 and "spending cap" in str(failed.reason)
    assert learn_state.read_bookmark(world.state / "learn") == NOW  # failed with its reason is settled
    assert "Failed (1)" in world.of("report")[0].body and "acme/app#7 label: omp exited 3" in world.of("report")[0].body
    assert "Spend $0.90" in world.of("report")[0].body  # a failed call is money spent

    assert world.run(now=NOW + timedelta(hours=1)) == 1  # the reply was not JSON: the reason is recorded, the cost counted
    again = world.ledger().step(KEY, "label")
    assert (
        again is not None
        and again.status == "failed"
        and "no JSON object in the reply" in str(again.reason)
        and again.cost == 0.3
    )

    assert world.run(now=NOW + timedelta(hours=2)) == 0  # the third try works; the whole fix goes through
    assert len(world.of("eval-case")) == 1


def test_a_replay_that_proves_nothing_is_a_failure_and_makes_no_case(world: World) -> None:
    world.report = report(fix_ok())
    happy(world)
    world.replays[KEY] = [ReplayError("the review stopped at its time limit, so a miss would prove nothing", 0.7)]

    assert world.run(since=date(2026, 12, 8)) == 1

    assert world.of("eval-case") == [] and world.status(KEY, "replay") == "failed"
    assert world.ledger().spent[NOW.strftime("%Y%m%dT%H%M%SZ")] == pytest.approx(1.0)


# --- the budget -----------------------------------------------------------------------------------


def test_a_paid_step_starts_only_when_what_is_left_covers_its_cap_and_the_rest_waits(world: World) -> None:
    world.report = report(fix_ok(7), fix_ok(8, intro=4))
    world.asks[("label", KEY)] = [(label(), 3.5)]  # 3.5 of the 5.0 budget: 1.5 is left, and a replay may cost 2.0
    world.asks[("label", "acme/app#8")] = [label()]

    code = world.run(since=date(2026, 12, 8))

    assert code == 0  # waiting for budget is not a failure
    assert world.replayed == [] and [(k, key) for k, key, _ in world.prompts] == [("label", KEY), ("label", "acme/app#8")]
    body = world.of("report")[0].body
    assert "Waiting for the next run (2)" in body and "$1.50 is left" in body and "$1.20 is left" in body
    assert learn_state.read_bookmark(world.state / "learn") == ANCHOR  # two fixes are not settled: it did not move

    world.replays[KEY] = [missed()]
    world.asks[("rule", KEY)] = [rule()]
    world.replays["acme/app#8"] = [caught()]
    assert world.run(now=NOW + timedelta(days=1)) == 0
    assert [(k, key) for k, key, _ in world.prompts if k == "label"] == [
        ("label", KEY),
        ("label", "acme/app#8"),
    ]  # not labelled twice
    assert len(world.of("eval-case")) == 2 and learn_state.read_bookmark(world.state / "learn") == NOW + timedelta(days=1)


def test_a_model_call_may_spend_what_is_left_and_nothing_starts_once_it_is_gone(world: World) -> None:
    world.report = report(fix_ok(7), fix_ok(8, intro=4), fix_ok(9, intro=5))
    world.asks[("label", KEY)] = [(label(category="spec-change"), 4.9)]
    world.asks[("label", "acme/app#8")] = [(label(category="spec-change"), 0.1)]

    world.run(since=date(2026, 12, 8))

    assert [(key, cap) for _, key, cap in world.prompts] == [(KEY, 5.0), ("acme/app#8", pytest.approx(0.1))]
    assert "acme/app#9 (budget)" in world.of("report")[0].body  # nothing is left: no third call


# --- a call omp stops at the run's cap -------------------------------------------------------------------

CUT = "an omp call that hit the cap it was given: exit 3, no reply, and what it had spent"


@pytest.mark.parametrize("spent", [0.05, 0.01])  # all of what was left, or less: the accounting must not be trusted to reach zero
def test_a_label_call_omp_stops_at_the_runs_cap_waits_and_the_fix_is_not_left_behind(world: World, spent: float) -> None:
    backlog = (pull(8, merged="2026-11-20T09:00:00Z"), attribution("ok", 4))  # merged weeks ago: only this window sees it
    world.report = report(
        fix_ok(7), backlog, (pull(9, merged="2026-11-21T09:00:00Z"), attribution("ok", 5)), since=date(2026, 11, 15)
    )
    world.omp = ScriptedOmp((0, label(category="spec-change"), 4.95), (3, "", spent))  # #8 is cut at the $0.05 that was left
    anchor = datetime(2026, 11, 16, 23, 0, tzinfo=UTC)  # --since 2026-11-15: midnight in Paris, plus the 2 days of overlap

    code = world.run(since=date(2026, 11, 15))

    assert code == 0  # waiting for the budget is not a failure
    step = world.ledger().step("acme/app#8", "label")
    assert step is not None and step.status == "waiting" and step.cost == pytest.approx(spent), CUT
    assert "spending cap" in str(step.reason)
    assert world.omp.caps() == [pytest.approx(5.0), pytest.approx(0.05)]  # no third call: omp said the budget is reached
    assert world.status("acme/app#9", "label") is None
    assert learn_state.read_bookmark(world.state / "learn") == anchor  # the window still reaches #8 next night
    body = world.of("report")[0].body
    assert "Waiting for the next run (2)" in body and "acme/app#8 (budget: omp stopped the label call" in body
    assert "acme/app#9 (budget)" in body and f"Spend ${4.95 + spent:.2f} of $5.00" in body and "Failed" not in body

    world.omp.calls += [(0, label(), 0.3), (0, label(), 0.3)]  # the next night has its own budget
    world.replays["acme/app#8"] = [caught()]
    world.replays["acme/app#9"] = [caught()]
    assert world.run(now=NOW + timedelta(days=1)) == 0

    assert world.omp.kinds() == ["label"] * 4 and world.status("acme/app#8", "label") == "ok"
    assert learn_state.read_bookmark(world.state / "learn") == NOW + timedelta(days=1)
    assert len(world.of("eval-case")) == 2


def test_a_rule_call_omp_stops_at_the_runs_cap_waits_and_keeps_the_label_and_the_replay_it_paid_for(world: World) -> None:
    world.report = report(fix_ok())
    world.replays[KEY] = [missed()]
    world.omp = ScriptedOmp((0, label(), 0.3), (3, "", 0.2))  # the rule call is cut

    assert world.run(since=date(2026, 12, 8)) == 0

    assert [world.status(KEY, s) for s in ("label", "gate", "replay", "item", "rule")] == ["ok", "ok", "ok", "ok", "waiting"]
    assert world.status(KEY, "candidate") is None and len(world.of("eval-case")) == 1  # the case is proposed: it needs no rule
    assert learn_state.read_bookmark(world.state / "learn") == ANCHOR  # the fix is not settled
    assert f"{KEY} (budget: omp stopped the rule call" in world.of("report")[0].body

    world.omp.calls.append((0, rule(), 0.2))
    assert world.run(now=NOW + timedelta(days=1)) == 0

    assert world.omp.kinds() == ["label", "rule", "rule"] and len(world.replayed) == 1  # nothing paid for is paid twice
    assert world.status(KEY, "rule") == "ok" and world.status(KEY, "candidate") == "ok"
    assert learn_state.read_bookmark(world.state / "learn") == NOW + timedelta(days=1)


def test_a_comparison_call_omp_stops_at_the_runs_cap_waits_and_keeps_the_draft_it_paid_for(world: World) -> None:
    world.report = report(fix_ok(7), fix_ok(8, intro=4))
    world.replays[KEY] = [missed()]
    world.replays["acme/app#8"] = [missed()]
    other = rule(id="do-not-fire-and-forget", title="Do not fire and forget")
    world.omp = ScriptedOmp(
        (0, label(), 0.3), (0, rule(), 0.3),  # #7: its draft starts the first candidate
        (0, label(), 0.3), (0, other, 0.3), (3, "", 0.05),  # #8: a draft with another id, and the comparison is cut
    )  # fmt: skip

    assert world.run(since=date(2026, 12, 8)) == 0

    assert world.status("acme/app#8", "rule") == "ok" and world.status("acme/app#8", "candidate") == "waiting"
    assert learn_state.read_bookmark(world.state / "learn") == ANCHOR
    assert world.of("checklist-item") == []

    world.omp.calls.append((0, reply_same("await-the-audit-write"), 0.1))
    assert world.run(now=NOW + timedelta(days=1)) == 0

    assert world.omp.kinds() == ["label", "rule", "label", "rule", "compare", "compare"]  # the draft was not asked for again
    assert world.ledger().groups["await-the-audit-write"].fixes == [KEY, "acme/app#8"]
    assert [c.title for c in world.of("checklist-item")] == ["Checklist item await-the-audit-write: 2 fixes the review missed"]


def test_limit_works_on_that_many_fixes_and_names_the_rest(world: World) -> None:
    world.report = report(fix_ok(7), fix_ok(8, intro=4), fix_ok(9, intro=5))
    happy(world, 7)
    happy(world, 8, intro=4)

    world.run(since=date(2026, 12, 8), limit=2)

    assert len(world.of("eval-case")) == 2
    body = world.of("report")[0].body
    assert "acme/app#9 (--limit 2)" in body and "Bookmark NOT moved: 1 fix(es) are not settled" in body


# --- candidate rules ------------------------------------------------------------------------------


def test_two_fixes_behind_one_rule_make_one_proposal_citing_both(world: World) -> None:
    world.report = report(fix_ok(7), fix_ok(8, intro=4))
    happy(world, 7)
    happy(world, 8, intro=4)

    world.run(since=date(2026, 12, 8))

    (card,) = world.of("checklist-item")
    assert card.title == "Checklist item await-the-audit-write: 2 fixes the review missed"
    assert "- acme/app#7\n- acme/app#8" in card.body and "`**/route.ts`" in card.body and "saveAuditLog" in card.body
    group = world.ledger().groups["await-the-audit-write"]
    assert (group.fixes, group.state, group.item) == ([KEY, "acme/app#8"], "proposed", card.id)
    assert [k for k, *_ in world.prompts].count("compare") == 0  # the same id is the same rule: no model needed
    assert "1 checklist item(s)" in world.of("report")[0].body


def test_a_proposal_is_not_rewritten_when_nothing_changed_and_grows_with_a_third_fix(world: World) -> None:
    world.report = report(fix_ok(7), fix_ok(8, intro=4))
    happy(world, 7)
    happy(world, 8, intro=4)
    world.run(since=date(2026, 12, 8))
    first = world.of("checklist-item")[0]

    world.run(now=NOW + timedelta(hours=1))
    assert world.of("checklist-item")[0].created_at == first.created_at  # nothing new: left alone

    world.report = report(fix_ok(7), fix_ok(8, intro=4), fix_ok(9, intro=5))
    happy(world, 9, intro=5)
    world.run(now=NOW + timedelta(hours=2))
    (card,) = world.of("checklist-item")
    assert card.id == first.id and card.title.endswith("3 fixes the review missed") and "- acme/app#9" in card.body


def test_the_model_decides_when_two_drafts_with_different_ids_are_one_rule(world: World) -> None:
    world.report = report(fix_ok(7), fix_ok(8, intro=4), fix_ok(9, intro=5))
    happy(world, 7)
    happy(world, 8, intro=4, with_rule=False)
    happy(world, 9, intro=5, with_rule=False)
    other = {**RULE, "id": "do-not-fire-and-forget", "title": "Do not fire and forget"}
    world.asks[("rule", "acme/app#8")] = [rule(**other)]
    world.asks[("rule", "acme/app#9")] = [rule(**{**other, "id": "another-rule"})]
    world.asks[("compare", "acme/app#8")] = [reply_same("await-the-audit-write")]
    world.asks[("compare", "acme/app#9")] = [reply_same(None)]

    world.run(since=date(2026, 12, 8))

    groups = world.ledger().groups
    assert sorted(groups) == ["another-rule", "await-the-audit-write"]
    assert groups["await-the-audit-write"].fixes == [KEY, "acme/app#8"]  # judged the same rule; the first draft stays
    assert groups["another-rule"].fixes == ["acme/app#9"]
    assert [k for k, *_ in world.prompts].count("compare") == 2
    assert [c.title for c in world.of("checklist-item")] == ["Checklist item await-the-audit-write: 2 fixes the review missed"]


def reply_same(answer: str | None) -> str:
    return json.dumps({"same_as": answer})


def test_a_rule_the_checklist_already_has_makes_no_candidate(world: World) -> None:
    world.report = report(fix_ok())
    key = happy(world, with_rule=False)
    world.asks[("rule", key)] = [json.dumps({"covered_by": "existing-rule"})]

    world.run(since=date(2026, 12, 8))

    step = world.ledger().step(key, "rule")
    assert step is not None and step.status == "skipped" and step.reason == "the checklist item existing-rule already checks it"
    assert world.ledger().groups == {} and "rule: already in the checklist" in world.of("report")[0].body
    assert world.status(key, "candidate") is None and learn_state.read_bookmark(world.state / "learn") == NOW  # settled


def test_a_drafted_rule_that_reuses_an_id_of_the_checklist_is_not_a_new_rule(world: World) -> None:
    world.report = report(fix_ok())
    key = happy(world, with_rule=False)
    world.asks[("rule", key)] = [rule(id="existing-rule")]  # the model forgot to say `covered_by`

    world.run(since=date(2026, 12, 8))

    step = world.ledger().step(key, "rule")
    assert step is not None and step.status == "skipped" and "existing-rule already checks it" in str(step.reason)
    assert world.ledger().groups == {}


def test_a_checklist_that_cannot_be_read_fails_the_rule_step_and_not_the_run(world: World) -> None:
    world.profile(checklist="version: 1\nitems:\n  - id: broken\n")
    world.report = report(fix_ok(7), fix_ok(8, intro=4))
    happy(world, 7, with_rule=False)
    happy(world, 8, intro=4, with_rule=False)

    assert world.run(since=date(2026, 12, 8)) == 1

    assert world.status(KEY, "rule") == "failed" and world.status("acme/app#8", "rule") == "failed"  # both: the run went on
    assert len(world.of("eval-case")) == 2 and "checklist.yml cannot be read" in world.of("report")[0].body
    assert world.prompts and all(kind == "label" for kind, *_ in world.prompts)  # no model was asked for a rule


def test_a_draft_that_was_paid_for_is_kept_when_the_comparison_dies(world: World) -> None:
    world.report = report(fix_ok(7), fix_ok(8, intro=4))
    happy(world, 7)
    happy(world, 8, intro=4, with_rule=False)
    other = rule(id="do-not-fire-and-forget", title="Do not fire and forget")
    world.asks[("rule", "acme/app#8")] = [other]
    world.asks[("compare", "acme/app#8")] = [RuntimeError("the machine fell over"), reply_same("await-the-audit-write")]

    with pytest.raises(RuntimeError, match="fell over"):
        world.run(since=date(2026, 12, 8))
    assert world.status("acme/app#8", "rule") == "ok" and world.status("acme/app#8", "candidate") is None

    assert world.run(now=NOW + timedelta(hours=1)) == 0

    assert [k for k, key, _ in world.prompts if key == "acme/app#8"] == [
        "label",
        "rule",
        "compare",
        "compare",
    ]  # one draft, two tries
    assert world.ledger().groups["await-the-audit-write"].fixes == [KEY, "acme/app#8"]


def test_a_drafted_rule_that_would_not_have_fired_on_the_bug_is_a_failure(world: World) -> None:
    world.report = report(fix_ok())
    key = happy(world, with_rule=False)
    world.asks[("rule", key)] = [rule(trigger={"diff": ["neverWritten\\("]})]

    assert world.run(since=date(2026, 12, 8)) == 1

    step = world.ledger().step(key, "rule")
    assert step is not None and step.status == "failed" and "does not match the diff that introduced the bug" in str(step.reason)
    assert world.ledger().groups == {} and len(world.of("eval-case")) == 1  # the eval case is still proposed


def test_a_rejected_rule_is_not_proposed_again(world: World) -> None:
    world.report = report(fix_ok(7), fix_ok(8, intro=4))
    happy(world, 7)
    happy(world, 8, intro=4)
    world.run(since=date(2026, 12, 8))
    (card,) = world.of("checklist-item")
    ledger = world.ledger()
    ledger.verdict(card.id, "reject", NOW)  # what `forge inbox apply` records

    world.report = report(fix_ok(7), fix_ok(8, intro=4), fix_ok(9, intro=5))
    happy(world, 9, intro=5)
    world.run(now=NOW + timedelta(days=1))

    step = world.ledger().step("acme/app#9", "candidate")
    assert step is not None and step.status == "skipped" and step.reason == "the rule await-the-audit-write was rejected"
    assert len(world.of("checklist-item")) == 1


# --- the weekly summary ---------------------------------------------------------------------------


def test_on_the_configured_weekday_the_report_carries_the_eight_week_outcomes_summary(world: World) -> None:
    world.report = report(fix_ok())
    happy(world)
    monday = datetime(2026, 12, 14, 1, 30, tzinfo=UTC)  # 02:30 in Paris on a Monday

    world.run(now=NOW, since=date(2026, 12, 8))
    assert len(world.windows) == 1 and "Outcomes" not in world.of("report")[0].body  # Friday: no summary

    world.run(now=monday)

    assert world.windows[-1] == (date(2026, 10, 26), date(2026, 12, 14))  # eight ISO weeks: Monday 26 Oct to today
    body = sorted(world.of("report"), key=lambda i: i.created_at)[-1].body
    assert "Outcomes 2026-10-26 to 2026-12-14, last 8 ISO weeks:" in body
    assert "week      merged fixes  fix% reverts" in body and "2026-W51" not in body and "all" in body


def test_a_weekly_summary_that_cannot_be_read_says_so(world: World) -> None:
    from agent_forge import outcomes

    world.report = report()
    original = world.collect

    def collect(first: date, last: date) -> outcomes.Report:
        if (last - first).days > 30:
            raise outcomes.OutcomesError("the search failed: HTTP 502")
        return original(first, last)

    services = world.services()
    services = replace(services, collect=collect)
    prof = world.profile()
    monday = datetime(2026, 12, 14, 1, 30, tzinfo=UTC)

    learn.run(prof, world.state, services, monday, learn.Options(since=date(2026, 12, 10)))

    assert "Outcomes summary unavailable: the search failed: HTTP 502" in world.of("report")[0].body


# --- the report -----------------------------------------------------------------------------------


def test_the_report_always_fits_the_inbox_whatever_goes_wrong(world: World) -> None:
    fixes = [fix_ok(n, intro=n + 100) for n in range(1, 31)]
    world.report = report(*fixes)
    for n in range(1, 31):
        world.asks[("label", f"acme/app#{n}")] = [ModelError("omp exited 1 (it failed): " + "boom " * 100, 0.01)]
    world.down = None

    world.run(since=date(2026, 12, 8))

    (heartbeat,) = world.of("report")
    assert len(heartbeat.body) <= inbox.BODY_CHARS and "Failed (30)" in heartbeat.body and "and 24 more" in heartbeat.body
    assert len(heartbeat.title) <= inbox.TITLE_CHARS and heartbeat.title.endswith("needs attention")


# --- the dry run ----------------------------------------------------------------------------------


def test_a_dry_run_says_what_it_would_do_and_writes_and_asks_nothing(world: World) -> None:
    world.report = report(
        fix_ok(7),
        (pull(8), attribution("intro-other-author")),
        (pull(9, "acme/lib"), attribution("lookup-failed", detail="GitHub could not say")),
    )

    code = world.run(since=date(2026, 12, 8), dry_run=True)

    assert code == 1  # a gap: the real run would alert
    text = "\n".join(world.logs)
    assert "forge learn (dry run): window 2026-12-08 to 2026-12-11 (Europe/Paris); nothing is written" in text
    assert "acme/app#7  fix: bug 7\n      introduced by #3 (80% of the lines): would label it, replay the review" in text
    assert "acme/app#8  fix: bug 8\n      would be skipped: someone else's PR introduced the bug" in text
    assert "NOT ATTRIBUTED (lookup-failed): GitHub could not say; a run alerts, the bookmark stays" in text
    assert "1 fix(es) to work on. A run spends at most $5.00" in text and "a replay starts only while $2.00 is left" in text
    assert not world.state.exists()  # no lock, no ledger, no bookmark, no inbox
    assert world.prompts == [] and world.replayed == [] and world.gathered == []


def test_a_dry_run_resumes_from_the_ledger_like_a_run_does(world: World) -> None:
    world.report = report(fix_ok(7), fix_ok(8, intro=4))
    happy(world, 7)
    world.run(since=date(2026, 12, 8), limit=1)
    world.logs.clear()

    world.run(dry_run=True, since=date(2026, 12, 8))

    text = "\n".join(world.logs)
    assert "acme/app#7  fix: bug 7\n      introduced by #3 (80% of the lines): already learned" in text
    assert (
        "acme/app#8  fix: bug 8\n      introduced by #4 (80% of the lines): would label it" in text
        and "1 fix(es) to work on" in text
    )


def test_a_dry_run_with_an_unreadable_source_says_so(world: World) -> None:
    world.down = "gh has no token for me"

    assert world.run(since=date(2026, 12, 8), dry_run=True) == 1
    assert any("the fixes could not be read, so a run would only raise an alert" in line for line in world.logs)
    assert LABEL and RULE  # the shared fixtures are what the other tests script


def test_float_dust_is_not_budget(world: World) -> None:
    world.report = report(fix_ok(7), fix_ok(8, intro=4))
    world.asks[("label", KEY)] = [(label(category="spec-change"), 4.9)]
    world.asks[("label", "acme/app#8")] = [(label(category="spec-change"), 0.1)]  # 5.0 - 4.9 - 0.1 is 3.6e-16 in floats

    world.run(since=date(2026, 12, 8))

    assert [(key, cap) for _, key, cap in world.prompts] == [(KEY, 5.0), ("acme/app#8", pytest.approx(0.1))]
    assert "Spend $5.00 of $5.00" in world.of("report")[0].body
