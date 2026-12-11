"""`forge learn`, the outer loop: each new merged fix becomes an eval case, and a defect that reviews keep missing becomes a
proposal for a checklist item. Nothing is adopted without an answer from the owner: forge writes inbox items (inbox.py) and
`forge inbox apply` acts on the answers (`handler` below).

Delivery contract, in the order a run goes:
- Source: `outcomes.collect` over the days [bookmark - overlap_days, today]. A source that fails (an OutcomesError, a repo whose
  fixes could not be attributed, a GitHub read that failed) is an `alert` item, and the bookmark does not move.
- Key: each fix is `<owner/repo>#<fix PR>`. The ledger (learn_state.py) records every step's result before the next step
  starts, so a rerun resumes where a run stopped and never repeats a step recorded as done.
- Steps for a fix whose introducing PR is one of the accounts': label the defect with a model; stop unless it is a code defect
  a reader of the introducing diff could have seen; replay the adopted review arm on the introducing PR and have it judged;
  emit an `eval-case` item; when the review missed it, draft a checklist rule, and when `min_occurrences` fixes have the same
  rule behind them, emit one `checklist-item` item citing them all.
- Budget: `[learn] max_cost` USD per run. A paid step starts only when what is left covers its own cap; the fixes that wait
  for the next run are listed in the report.
- Settled: the bookmark moves to the start of this run only when every fix of the window is done, skipped with its reason, or
  failed with its reason, and no source was unavailable. A failed step is tried again by the next runs while its fix is still
  inside the window.
- Every run ends with one `report` item (a heartbeat). A run that dies leaves a record that never finished: the next run
  alerts on it.
"""

from __future__ import annotations

import json
import shlex
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

from . import bench, checklist, inbox, outcomes
from .learn_model import (
    DIFF_CHARS,
    Ask,
    Gatherer,
    GatherError,
    Material,
    ModelError,
    OmpAsk,
    Replayed,
    Replayer,
    ReplayError,
    ReplyError,
    Rule,
    appended,
    check_rule,
    label_prompt,
    parse_label,
    parse_rule,
    parse_same_as,
    render_item,
    rule_prompt,
    same_prompt,
)
from .learn_state import (
    DIRECTORY,
    Answer,
    LearnError,
    Ledger,
    RunRecord,
    Status,
    locked,
    read_bookmark,
    read_run,
    replace_text,
    serialised,
    stamp,
    write_bookmark,
    write_run,
)
from .profile import Learn, Profile, ProfileError

SOURCE = "forge learn"
RENDER_SECONDS = 300.0  # the `render` command; unmeasured: build.py rewrites two suite files
LIST_LINES = 6  # lines of one kind in the report before "and N more": the card must fit the inbox's body limit
LINE_CHARS = 150
ATTRIBUTION_SKIPS = {
    "intro-other-author": "someone else's PR introduced the bug",
    "intro-direct-push": "no PR introduced the bug: a direct push",
    "no-old-lines": "the fix only adds lines, or touches only tests, docs and data",
}


@dataclass(frozen=True)
class Fix:
    pull: outcomes.Pull
    attribution: outcomes.Attribution

    @property
    def key(self) -> str:
        return f"{self.pull.repo}#{self.pull.number}"


@dataclass(frozen=True)
class Options:
    dry_run: bool = False
    since: date | None = None  # first day of the window, instead of the bookmark minus the overlap
    limit: int | None = None  # fixes to work on in this run, at most


@dataclass(frozen=True)
class Services:
    """What a run reads from the machine, injected so that tests use neither the network, nor a model, nor the real home."""

    collect: Callable[[date, date], outcomes.Report]
    clone_of: Callable[[str], Path]  # the clone `forge outcomes` blames a repository in
    gather: Callable[[outcomes.Pull, outcomes.Intro, Path], Material]
    ask: Ask
    replay: Callable[[Mapping[str, object], Path, str], Replayed]
    replay_cap: float  # USD one replayed review may cost at most
    spawn: outcomes.Spawn
    env: Mapping[str, str]
    home: Path
    log: Callable[[str], None]


@dataclass
class Tally:
    seen: int = 0
    known: int = 0  # settled by an earlier run
    handled: int = 0  # worked on in this run
    attribution_skips: int = 0  # skipped in this run because of who introduced the bug
    skipped: Counter[str] = field(default_factory=Counter[str])
    labelled: int = 0
    replayed: int = 0
    caught: int = 0
    missed: int = 0
    eval_cases: int = 0
    drafted: int = 0
    proposals: int = 0
    failed: list[str] = field(default_factory=list[str])
    waiting: list[str] = field(default_factory=list[str])
    gaps: list[str] = field(default_factory=list[str])


def _home_form(path: Path, home: Path) -> str:
    return "~/" + str(path.relative_to(home)) if path.is_relative_to(home) else str(path)


def _brief(text: str, limit: int = LINE_CHARS) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _object(value: object) -> dict[str, object]:
    return cast(dict[str, object], value)


def _strings(value: object) -> list[str]:
    return [str(v) for v in cast(list[object], value)]


class _Run:
    def __init__(
        self, prof: Profile, learn: Learn, state_dir: Path, services: Services, now: datetime, ledger: Ledger, run_id: str
    ):
        self.prof, self.learn, self.state_dir, self.services, self.now = prof, learn, state_dir, services, now
        self.ledger, self.run_id, self.tally = ledger, run_id, Tally()
        self.spent = 0.0
        self.budget_reached = False  # omp stopped a call at the cap it was given: nothing paid starts again in this run
        self.materials: dict[str, Material] = {}
        self.unavailable: list[str] = []  # sources that failed: one alert, and the bookmark stays

    @property
    def remaining(self) -> float:
        """USD this run may still spend. None once omp says its cap was reached, whatever the transcripts add up to."""
        return (
            0.0 if self.budget_reached else round(self.learn.max_cost - self.spent, 6)
        )  # micro-dollars: float dust is not budget

    # --- the ledger's view of a fix ---

    def next_step(self, key: str) -> str:
        """The step a fix needs next: label, gate, replay, item, rule or candidate; or done, or skipped."""
        step = self.ledger.step
        if (attribution := step(key, "attribution")) is not None and attribution.status == "skipped":
            return "skipped"
        if (label := step(key, "label")) is None or label.status != "ok":
            return "label"
        if (gate := step(key, "gate")) is None:
            return "gate"
        if gate.status == "skipped":
            return "skipped"
        if (replay := step(key, "replay")) is None or replay.status != "ok":
            return "replay"
        if (item := step(key, "item")) is None or item.status != "ok":
            return "item"
        if replay.data.get("caught") is True:
            return "done"
        if (rule := step(key, "rule")) is None or rule.status in ("failed", "waiting"):
            return "rule"
        if rule.status == "skipped":
            return "done"
        candidate = step(key, "candidate")
        return "candidate" if candidate is None or candidate.status in ("failed", "waiting") else "done"

    def settled(self, key: str) -> bool:
        """Done, skipped with its reason, or failed with its reason: what the bookmark may move past."""
        phase = self.next_step(key)
        if phase in ("done", "skipped"):
            return True
        step = self.ledger.step(key, phase)
        return step is not None and step.status == "failed"

    def step_of(self, key: str, name: str) -> dict[str, object]:
        step = self.ledger.step(key, name)
        if step is None:
            raise LearnError(f"the ledger has no {name} step for {key}")
        return step.data

    # --- recording ---

    def record(
        self,
        key: str,
        name: str,
        status: Status,
        cost: float = 0.0,
        reason: str | None = None,
        data: dict[str, object] | None = None,
    ) -> None:
        self.spent = round(self.spent + cost, 6)
        self.ledger.record(key, name, status, self.run_id, self.now, cost, reason, data)

    def fail(self, fix: Fix, step: str, reason: str, cost: float = 0.0) -> bool:
        self.record(fix.key, step, "failed", cost, reason)
        self.tally.failed.append(f"{fix.key} {step}: {_brief(reason)}")
        self.services.log(f"  {step} failed: {_brief(reason)}")
        return False

    def wait(self, fix: Fix, why: str) -> bool:
        self.tally.waiting.append(f"{fix.key} ({why})")
        self.services.log(f"  waits for the next run: {why}")
        return False

    def call_failed(self, fix: Fix, step: str, error: ModelError) -> bool:
        """A model call that gave no answer. When omp stopped it at the cap of what was left, the budget ran out, not the
        fix: the step waits for the next run, its spend kept, and nothing paid starts again in this one."""
        if not error.capped:
            return self.fail(fix, step, str(error), error.cost)
        self.budget_reached = True
        self.record(fix.key, step, "waiting", error.cost, str(error))
        return self.wait(fix, f"budget: omp stopped the {step} call at the run's spending cap")

    # --- steps: each returns True when the next one can start ---

    def material(self, fix: Fix) -> Material:
        if fix.key not in self.materials:
            intro = fix.attribution.intro
            if intro is None:
                raise LearnError(f"{fix.key} is attributed `ok` without an introducing PR")
            self.materials[fix.key] = self.services.gather(fix.pull, intro, self.services.clone_of(fix.pull.repo))
        return self.materials[fix.key]

    def step_label(self, fix: Fix) -> bool:
        intro = fix.attribution.intro
        if intro is None or intro.merge_commit is None:  # nothing to replay the review on: say so before any spend
            return self.fail(
                fix,
                "label",
                f"GitHub names no merge commit for #{intro.number if intro else '?'}, the PR that introduced the bug",
            )
        if self.remaining <= 0:
            return self.wait(fix, "budget")
        material = self.material(fix)
        try:
            reply = self.services.ask(label_prompt(fix.pull.repo, material), f"label {fix.key}", self.remaining)
        except ModelError as e:
            return self.call_failed(fix, "label", e)
        try:
            label = parse_label(reply.text)
        except ReplyError as e:
            return self.fail(fix, "label", str(e), reply.cost)
        name = fix.pull.repo.split("/", 1)[1]
        case: dict[str, object] = {  # the entry the cases file will hold, in the order build.py writes its keys
            "id": f"{name}-{intro.number}-{fix.pull.number}",
            "kind": "bug",
            "split": "held-out",
            "repo": fix.pull.repo,
            "clone": _home_form(self.services.clone_of(fix.pull.repo), self.services.home),
            "intro": {"pr": intro.number, "sha": intro.merge_commit, "lines": material.intro_lines},
            "fix": {
                "pr": fix.pull.number,
                "sha": fix.pull.merge_commit,
                "days_later": (fix.pull.merged_at - intro.merged_at).days,
            },
            "blame_share": fix.attribution.share,
            "label": label.as_json(),
        }
        data: dict[str, object] = {"category": label.category, "visible_in_diff": label.visible_in_diff, "case": case}
        self.record(fix.key, "label", "ok", reply.cost, data=data)
        self.tally.labelled += 1
        seen = "visible" if label.visible_in_diff else "not visible"
        self.services.log(f"  labelled {label.category}, {seen} in the diff (${reply.cost:.2f})")
        return True

    def step_gate(self, fix: Fix) -> bool:
        data = self.step_of(fix.key, "label")
        category = data["category"]
        if category == "code-defect" and data["visible_in_diff"] is True:
            self.record(fix.key, "gate", "ok")
            return True
        reason = "a code defect, but not visible in the introducing diff" if category == "code-defect" else f"labelled {category}"
        self.record(fix.key, "gate", "skipped", reason=reason)
        self.tally.skipped["label: not visible in the diff" if category == "code-defect" else f"label: {category}"] += 1
        self.services.log(f"  skipped: {reason}")
        return False

    def step_replay(self, fix: Fix) -> bool:
        cap = self.services.replay_cap
        if self.remaining < cap:
            return self.wait(fix, f"budget: a review may cost up to ${cap:.2f}, ${max(self.remaining, 0):.2f} is left")
        case = _object(self.step_of(fix.key, "label")["case"])
        sha = str(_object(case["intro"])["sha"])
        try:
            played = self.services.replay(case, self.services.clone_of(fix.pull.repo), sha)
        except ReplayError as e:
            return self.fail(fix, "replay", str(e), e.cost)
        self.record(
            fix.key,
            "replay",
            "ok",
            played.cost,
            data={"caught": played.caught, "finding": played.finding, "run_dir": played.run_dir},
        )
        self.tally.replayed += 1
        self.tally.caught += played.caught
        self.tally.missed += not played.caught
        self.services.log(f"  the review {'caught' if played.caught else 'MISSED'} it (${played.cost:.2f})")
        return True

    def step_item(self, fix: Fix) -> bool:
        case = _object(self.step_of(fix.key, "label")["case"])
        caught = self.step_of(fix.key, "replay")["caught"] is True
        label, fixed, intro = _object(case["label"]), _object(case["fix"]), _object(case["intro"])
        verdict = "caught" if caught else "missed"
        tuned = " (as tune: a rule already drew on it)" if fix.key in self.ledger.shaped else ""
        body = (
            f"**{fix.pull.repo}** fix #{fixed['pr']}, {fixed['days_later']} day(s) after #{intro['pr']} introduced the bug "
            f"(severity {label['severity']}).\n\n**Defect.** {label['defect']}\n\n"
            f"**Where.** {'; '.join(_strings(label['location']))}\n\n**Fails when.** {label['trigger']}\n\n"
            f"Replay of `{self.learn.arm}` on #{intro['pr']}: the review **{verdict}** it.\n\n"
            f"Approve adds `{case['id']}` to `{self.learn.cases.name}` as a held-out case{tuned} and renders the suites. "
            "Read the label for client or person names first."
        )
        key = f"learn:eval-case:{fix.key}"
        # The payload is found by the item's id: the ledger learns it before the item exists.
        self.ledger.emit(inbox.item_id(key), "eval-case", fix.key, self.run_id, self.now)
        title = inbox.fit_title(f"Eval case {case['id']}: the review {verdict} it")
        item = inbox.write_item(self.state_dir, key, "eval-case", title, inbox.fit_body(body), inbox.ANSWERS, SOURCE, self.now)
        self.record(fix.key, "item", "ok", data={"item": item.id})
        self.tally.eval_cases += 1
        return True

    def existing_rules(self) -> list[tuple[str, str]]:
        path = self.prof.root / checklist.FILE
        return [(i.id, i.title) for i in checklist.load(path)] if path.is_file() else []

    def step_rule(self, fix: Fix) -> bool:
        """Draft the rule a reviewer should have had, and check that its trigger fires on the diff that introduced the bug."""
        if self.remaining <= 0:
            return self.wait(fix, "budget")
        try:
            existing = self.existing_rules()
        except checklist.ChecklistError as e:
            return self.fail(fix, "rule", f"checklist.yml cannot be read: {e}")
        material = self.material(fix)
        label = _object(_object(self.step_of(fix.key, "label")["case"])["label"])
        defect, where, trigger = str(label["defect"]), _strings(label["location"]), str(label["trigger"])
        try:
            reply = self.services.ask(
                rule_prompt(defect, where, trigger, material.intro_diff, existing), f"rule {fix.key}", self.remaining
            )
        except ModelError as e:
            return self.call_failed(fix, "rule", e)
        try:
            drafted = parse_rule(reply.text)
            if isinstance(drafted, str) or any(drafted.id == known for known, _ in existing):
                covering = drafted if isinstance(drafted, str) else drafted.id  # the same id is the same rule: not a new one
                self.record(fix.key, "rule", "skipped", reply.cost, f"the checklist item {covering} already checks it")
                self.tally.skipped["rule: already in the checklist"] += 1
                self.services.log(f"  no new rule: {covering} already checks it")
                return False
            check_rule(drafted, [fix.key], material.intro_diff, fix.pull.repo)
        except ReplyError as e:
            return self.fail(fix, "rule", str(e), reply.cost)
        self.tally.drafted += 1
        self.record(fix.key, "rule", "ok", reply.cost, data={"rule": drafted.as_json()})
        return True

    def step_candidate(self, fix: Fix) -> bool:
        """Put the drafted rule with the pending one it repeats, if any: the same id, or the model's word that it is the same."""
        drafted = Rule.from_json(_object(self.step_of(fix.key, "rule")["rule"]))
        group, cost = drafted.id, 0.0
        others = [g for g in self.ledger.groups.values() if g.id != drafted.id and g.state != "adopted"]
        if others and drafted.id not in self.ledger.groups:  # the same id is the same rule; any other id may still be
            if self.remaining <= 0:
                return self.wait(fix, "budget")
            pending = [Rule.from_json(g.rule) for g in others]
            try:
                same = self.services.ask(same_prompt(drafted, pending), f"compare {fix.key}", self.remaining)
            except ModelError as e:
                return self.call_failed(fix, "candidate", e)
            cost = same.cost
            try:
                group = parse_same_as(same.text, [g.id for g in others]) or drafted.id
            except ReplyError as e:
                return self.fail(fix, "candidate", str(e), cost)
        known = self.ledger.groups.get(group)
        if known is not None and known.state == "rejected":
            self.record(fix.key, "candidate", "skipped", cost, f"the rule {group} was rejected")
            self.tally.skipped["rule: rejected earlier"] += 1
            return False
        self.ledger.candidate(group, drafted.as_json(), fix.key, self.run_id, self.now)
        self.record(fix.key, "candidate", "ok", cost, data={"group": group})
        self.services.log(
            f"  candidate rule {group}: {len(self.ledger.groups[group].fixes)} of {self.learn.min_occurrences} fixes"
        )
        return True

    def work(self, fix: Fix) -> None:
        """Run the steps a fix still needs, in order, until it is done, skipped, failed or has to wait."""
        steps = {
            "label": self.step_label,
            "gate": self.step_gate,
            "replay": self.step_replay,
            "item": self.step_item,
            "rule": self.step_rule,
            "candidate": self.step_candidate,
        }
        for _ in range(len(steps) + 1):
            if (phase := self.next_step(fix.key)) in ("done", "skipped") or not steps[phase](fix):
                return

    # --- proposals and alerts ---

    def propose_rules(self) -> None:
        for group in self.ledger.groups.values():
            if group.state not in ("pending", "proposed") or len(group.fixes) < self.learn.min_occurrences:
                continue
            rule = Rule.from_json(group.rule)
            applies = [
                f"a changed file matches {', '.join(f'`{p}`' for p in rule.paths)}" if rule.paths else "",
                f"an added line matches {', '.join(f'`{d}`' for d in rule.diff)}" if rule.diff else "",
                f"the repository is {', '.join(rule.repos)}" if rule.repos else "",
            ]
            body = (
                f"**{rule.title}**\n\nChecks: {rule.check}\n\nApplies when {'; '.join(a for a in applies if a)}.\n\n"
                f"Enforcement: {rule.enforcement}.\n\nFixes whose review missed it:\n"
                + "\n".join(f"- {f}" for f in group.fixes)
                + "\n\nApprove appends it to `checklist.yml` (validated first) and marks those cases `tune`: they shaped it."
            )
            title = inbox.fit_title(f"Checklist item {rule.id}: {len(group.fixes)} fixes the review missed")
            key = f"learn:checklist-item:{group.id}"
            try:
                current = inbox.read_item(self.state_dir, inbox.item_id(key))
            except inbox.InboxError:
                current = None
            if current is not None and (current.title, current.body) == (title, inbox.fit_body(body)):
                continue  # nothing new since it was proposed
            self.ledger.emit(inbox.item_id(key), "checklist-item", group.id, self.run_id, self.now)
            inbox.write_item(self.state_dir, key, "checklist-item", title, inbox.fit_body(body), inbox.ANSWERS, SOURCE, self.now)
            self.tally.proposals += 1
            self.services.log(f"proposed the checklist item {group.id} ({len(group.fixes)} fixes)")

    def alert(self, kind: str, title: str, body: str) -> None:
        key = f"learn:alert:{kind}:{self.run_id}"
        inbox.write_item(self.state_dir, key, "alert", inbox.fit_title(title), inbox.fit_body(body), (), SOURCE, self.now)
        self.services.log(f"alert: {title}")


# --- one run ------------------------------------------------------------------------------------------


def _window(learn: Learn, bookmark: datetime | None, options: Options, now: datetime, zone: ZoneInfo) -> tuple[date, date]:
    last = now.astimezone(zone).date()
    if options.since is not None:
        first = options.since
    elif bookmark is not None:
        first = (bookmark - timedelta(days=learn.overlap_days)).astimezone(zone).date()
    else:
        raise LearnError("there is no bookmark yet: choose where to start with `forge learn --since YYYY-MM-DD`")
    if first > last:
        raise LearnError(f"the window would start on {first}, after today ({last})")
    return first, last


def _fixes(report: outcomes.Report) -> list[Fix]:
    return [Fix(p, report.attributions[p.id]) for p in report.pulls if p.id in report.attributions]


def not_started(state_dir: Path, now: datetime, error: Exception, log: Callable[[str], None]) -> None:
    """Tell the owner a run could not begin. A run that dies leaves a record and an alert; one that never starts (a profile
    that does not load, no bookmark yet, an unreadable ledger, another run holding the lock) leaves neither, and the job's own
    log is read by nobody. One `alert` per day and per error: the same failure the next night is told again, a repeat that
    day is not."""
    day = now.astimezone(UTC).date().isoformat()
    what = f"{type(error).__name__}: {error}"
    try:
        inbox.write_item(
            state_dir,
            f"learn:alert:not-started:{day}:{inbox.item_id(what)[:8]}",
            "alert",
            inbox.fit_title(f"forge learn did not run on {day}: {error}"),
            inbox.fit_body(
                f"`forge learn` stopped before it started a run, so no fix was read and the bookmark stays.\n\n{what}"
            ),
            (),
            SOURCE,
            now,
        )
    except (inbox.InboxError, OSError) as alert_failure:  # the error is the news: a failed alert must not replace it
        log(f"could not write the alert: {alert_failure}")


def run(prof: Profile, state_dir: Path, services: Services, now: datetime, options: Options) -> int:
    learn, config = prof.learn, prof.outcomes
    if learn is None or config is None:
        raise ProfileError(f"{prof.root / 'forge.toml'} needs both an [outcomes] and a [learn] table to run `forge learn`")
    root = state_dir / DIRECTORY
    if options.dry_run:
        return _dry_run(prof, learn, state_dir, services, now, options)
    with ExitStack() as stack:
        try:
            first, last = _window(learn, read_bookmark(root), options, now, config.timezone)  # a usage error writes nothing
            stack.enter_context(locked(root))
            if options.since is not None and read_bookmark(root) is None:
                # The day chosen for a first run is its bookmark: until a window settles, every run reads from it, so the
                # nightly run needs no `--since` once the first one has been made. The overlap is added back: the window
                # subtracts it.
                start = datetime.combine(options.since, time(), tzinfo=config.timezone).astimezone(UTC)
                write_bookmark(root, start + timedelta(days=learn.overlap_days))
            ledger = Ledger.load(root / "ledger.jsonl")
            run_id = now.strftime("%Y%m%dT%H%M%SZ")
            previous = read_run(root)
            work = _Run(prof, learn, state_dir, services, now, ledger, run_id)
            write_run(root, RunRecord(run_id, now, "running"))
        except Exception as e:  # no run record says that nothing ran, so an alert does
            not_started(state_dir, now, e, services.log)
            raise
        services.log(f"forge learn {run_id}")
        try:
            if previous is not None and previous.status == "running":
                work.alert(
                    f"crash:{previous.id}",
                    f"forge learn run {previous.id} never finished",
                    f"The run that started at {previous.started_at:%Y-%m-%d %H:%M} UTC left its record unfinished: it died or "
                    "was killed. The ledger keeps every step it completed, so this run resumes from it and repeats none of them.",
                )
            if ledger.repaired:
                work.alert(
                    "ledger",
                    "forge learn: the ledger had a torn last line",
                    "A partial last line was cut off the ledger: the write it belonged to never finished, so that step runs "
                    "again.",
                )
            code = _execute(work, root, first, last, config.timezone, options)
        except BaseException as e:
            write_run(root, RunRecord(run_id, now, "crashed"), error=f"{type(e).__name__}: {e}"[:500])
            try:
                work.alert("crashed", f"forge learn run {run_id} crashed", f"{type(e).__name__}: {e}"[:1500])
            except Exception as alert_failure:  # the crash is the news: a failed alert must not replace it
                services.log(f"could not write the crash alert: {alert_failure}")
            raise
        write_run(root, RunRecord(run_id, now, "done"), finished_at=stamp(datetime.now(UTC)), exit=code)
        return code


def _execute(work: _Run, root: Path, first: date, last: date, zone: ZoneInfo, options: Options) -> int:
    services, now, tally = work.services, work.now, work.tally
    services.log(f"window {first} to {last} ({zone.key})")
    fixes: list[Fix] = []
    try:
        report = services.collect(first, last)
    except outcomes.OutcomesError as e:
        work.unavailable.append(f"`forge outcomes` failed for {first} to {last}, so no fix was read: {_brief(str(e), 600)}")
    else:
        fixes = _fixes(report)
        for note in report.notes:
            services.log(f"note: {note}")
    tally.seen = len(fixes)
    for fix in fixes:
        status = fix.attribution.status
        if status in outcomes.FAILED:
            tally.gaps.append(f"{fix.key}: {status}: {_brief(fix.attribution.detail or '')}")
            work.unavailable.append(f"{fix.key} could not be attributed ({status}): {_brief(fix.attribution.detail or '')}")
            continue
        skipped = work.ledger.step(fix.key, "attribution")
        if status != "ok":
            if skipped is None or skipped.status != "skipped":
                work.record(fix.key, "attribution", "skipped", reason=f"{status}: {ATTRIBUTION_SKIPS[status]}")
                tally.skipped[f"attribution: {status}"] += 1
                tally.attribution_skips += 1
                continue
        elif skipped is not None and skipped.status == "skipped":
            work.record(fix.key, "attribution", "ok")  # attributed late: an earlier run could not use it
        if work.next_step(fix.key) in ("done", "skipped"):
            tally.known += 1
            continue
        if options.limit is not None and tally.handled >= options.limit:
            tally.waiting.append(f"{fix.key} (--limit {options.limit})")
            continue
        tally.handled += 1
        services.log(f"{fix.key}: {_brief(fix.pull.title, 90)}")
        try:
            work.work(fix)
        except GatherError as e:
            work.fail(fix, "label", str(e))
        except outcomes.OutcomesError as e:  # GitHub or the clone could not be read: the fix is not settled
            work.unavailable.append(f"{fix.key}: {_brief(str(e), 400)}")
            tally.waiting.append(f"{fix.key} (a source could not be read)")
            services.log(f"  could not be read: {_brief(str(e))}")
    work.propose_rules()
    unsettled = [f.key for f in fixes if f.attribution.status in outcomes.FAILED or not work.settled(f.key)]
    if work.unavailable:
        work.alert(
            "unavailable",
            "forge learn: a source was unavailable, the bookmark stays",
            "\n".join(f"- {u}" for u in work.unavailable[: LIST_LINES * 2]),
        )
    moved = not unsettled and not work.unavailable
    if moved:
        write_bookmark(root, now)
    outcomes_lines = _weekly(work, zone)
    title, body = _summary(work, first, last, zone, moved, unsettled, outcomes_lines)
    if pruned := inbox.prune(work.state_dir, now):
        services.log(f"pruned {len(pruned)} settled inbox item(s) older than 30 days")
    inbox.write_item(work.state_dir, f"learn:report:{work.run_id}", "report", title, body, (), SOURCE, now)
    services.log(title)
    for line in body.splitlines():
        services.log(f"  {line}" if line else "")
    return 1 if (work.unavailable or tally.failed) else 0


def _weekly(work: _Run, zone: ZoneInfo) -> list[str]:
    """On the configured weekday, the `forge outcomes` summary of the last 8 ISO weeks; a gap says why, never nothing."""
    today = work.now.astimezone(zone).date()
    if today.weekday() != work.learn.weekday:
        return []
    since, until = outcomes.window(None, None, today)
    try:
        data = outcomes.as_json(work.services.collect(since, until))
    except outcomes.OutcomesError as e:
        return [f"Outcomes summary unavailable: {_brief(str(e), 300)}"]
    totals = _object(data["totals"])

    def row(label: str, counts: Mapping[str, object]) -> str:
        share = counts["fix_share"]
        shown = "-" if share is None else f"{float(cast(float, share)):.0%}"
        return f"{label:<9} {counts['merged']!s:>6} {counts['fixes']!s:>5} {shown:>5} {counts['reverts']!s:>7}"

    weeks = cast(list[dict[str, object]], data["weeks"])
    attribution = {k: v for k, v in _object(totals["attribution"]).items() if v}
    lines = [
        f"Outcomes {since} to {until}, last 8 ISO weeks:",
        "```",
        f"{'week':<9} {'merged':>6} {'fixes':>5} {'fix%':>5} {'reverts':>7}",
        *(row(str(w["week"]), w) for w in weeks),
        row("all", totals),
        "```",
        "Attribution of the fixes: " + (", ".join(f"{k} {v}" for k, v in attribution.items()) or "none"),
    ]
    for gap in cast(list[dict[str, object]], data["unavailable"]):
        lines.append(f"Not attributed: {gap['repo']}, {gap['fixes']} fix(es): {_brief(str(gap['reason']), 100)}")
    return lines


def _pack(sections: Sequence[Sequence[str]]) -> str:
    """Sections in order of importance, cut at the inbox's body limit with the number of lines left out."""
    out: list[str] = []
    left, size = sum(len(s) for s in sections), 0
    for section in sections:
        for line in section:
            if size + len(line) + 1 > inbox.BODY_CHARS - 60:
                return "\n".join([*out, f"… and {left} more line(s), cut"])
            out.append(line)
            size += len(line) + 1
            left -= 1
        if section:
            out.append("")
            size += 1
    return "\n".join(out).rstrip()


def _list(title: str, entries: Sequence[str]) -> list[str]:
    if not entries:
        return []
    more = [f"- … and {len(entries) - LIST_LINES} more"] if len(entries) > LIST_LINES else []
    return [f"**{title} ({len(entries)})**", *(f"- {_brief(e)}" for e in entries[:LIST_LINES]), *more]


def _summary(
    work: _Run, first: date, last: date, zone: ZoneInfo, moved: bool, unsettled: Sequence[str], outcomes_lines: Sequence[str]
) -> tuple[str, str]:
    t, learn = work.tally, work.learn
    skipped = ", ".join(f"{n} {why}" for why, n in sorted(t.skipped.items())) or "none"
    bookmark = (
        "moved"
        if moved
        else "NOT moved: " + ("a source was unavailable" if work.unavailable else f"{len(unsettled)} fix(es) are not settled")
    )
    pending = sum(1 for g in work.ledger.groups.values() if g.state == "pending")
    head = [
        f"Window {first} to {last} ({zone.key}). Bookmark {bookmark}.",
        f"Fixes seen {t.seen}: {t.known} already learned, {t.attribution_skips} skipped on attribution, {t.handled} worked on, "
        f"{len(t.waiting)} waiting, {len(t.gaps)} not attributed.",
        f"Labelled {t.labelled}. Skipped: {skipped}.",
        f"Replayed {t.replayed} (arm `{learn.arm}`): caught {t.caught}, missed {t.missed}.",
        f"Proposed: {t.eval_cases} eval case(s), {t.proposals} checklist item(s). Rules drafted {t.drafted}; "
        f"{pending} candidate(s) pending, each needs {learn.min_occurrences} fixes.",
        f"Spend ${work.spent:.2f} of ${learn.max_cost:.2f}.",
    ]
    body = _pack(
        [
            head,
            _list("Failed", t.failed),
            _list("Sources unavailable", work.unavailable),
            _list("Waiting for the next run", t.waiting),
            outcomes_lines,
        ]
    )
    title = f"forge learn {last}: {t.seen} fix(es), {t.eval_cases + t.proposals} proposal(s), ${work.spent:.2f}"
    return inbox.fit_title(title + (", needs attention" if work.unavailable or t.failed else "")), body


# --- dry run ------------------------------------------------------------------------------------------


def _dry_run(prof: Profile, learn: Learn, state_dir: Path, services: Services, now: datetime, options: Options) -> int:
    """What a run would do, without a model call, a lock, a ledger write, a bookmark move or an inbox item."""
    config = prof.outcomes
    if config is None:
        raise ProfileError(f"{prof.root / 'forge.toml'} has no [outcomes] table")
    root = state_dir / DIRECTORY
    ledger = Ledger.load(root / "ledger.jsonl")
    first, last = _window(learn, read_bookmark(root), options, now, config.timezone)
    out = services.log
    out(f"forge learn (dry run): window {first} to {last} ({config.timezone.key}); nothing is written")
    try:
        report = services.collect(first, last)
    except outcomes.OutcomesError as e:
        out(f"the fixes could not be read, so a run would only raise an alert and keep the bookmark: {e}")
        return 1
    fixes = _fixes(report)
    probe = _Run(prof, learn, state_dir, services, now, ledger, "dry-run")
    todo = gaps = 0
    steps = {
        "label": "label it, replay the review on the introducing PR, propose its eval case, draft a rule if the review missed it",
        "gate": "check its label, then replay the review",
        "replay": "replay the review on the introducing PR, then propose its eval case",
        "item": "propose its eval case",
        "candidate": "draft a rule from the miss",
    }
    for fix in fixes:
        status, intro = fix.attribution.status, fix.attribution.intro
        out(f"  {fix.key}  {_brief(fix.pull.title, 70)}")
        if status in outcomes.FAILED:
            gaps += 1
            out(f"      NOT ATTRIBUTED ({status}): {_brief(fix.attribution.detail or '')}; a run alerts, the bookmark stays")
        elif status != "ok":
            known = ledger.step(fix.key, "attribution")
            out(f"      {'skipped before' if known else 'would be skipped'}: {ATTRIBUTION_SKIPS[status]}")
        else:
            phase = probe.next_step(fix.key)
            share = f"{fix.attribution.share:.0%}" if fix.attribution.share is not None else "?"
            what = {"done": "already learned", "skipped": "already skipped"}.get(phase) or f"would {steps[phase]}"
            todo += phase not in ("done", "skipped")
            out(f"      introduced by #{intro.number if intro else '?'} ({share} of the lines): {what}")
    out(
        f"{todo} fix(es) to work on. A run spends at most ${learn.max_cost:.2f}: a model call may spend what is left, a replay "
        f"starts only while ${services.replay_cap:.2f} is left (its judge comes on top); per-step costs are unmeasured."
    )
    if now.astimezone(config.timezone).weekday() == learn.weekday:
        out("today the report would also carry the outcomes summary of the last 8 ISO weeks")
    return 1 if gaps else 0


# --- the effect of an answer ---------------------------------------------------------------------------


def _render(learn: Learn, root: Path, spawn: outcomes.Spawn, env: Mapping[str, str]) -> None:
    if learn.render is None:
        return
    done = spawn(["sh", "-c", f"cd {shlex.quote(str(root))} && {learn.render}"], env, RENDER_SECONDS)
    if done.code != 0:
        raise inbox.ApplyFailed(f"the render command exited {done.code}: {_brief(done.err or done.out, 300)}")


def _read_cases(path: Path) -> list[dict[str, object]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise inbox.ApplyFailed(f"cannot read the cases file {path}: {e}") from e
    if not isinstance(data, list) or not all(isinstance(c, dict) for c in cast(list[object], data)):
        raise inbox.ApplyFailed(f"{path} does not hold a list of cases")
    return cast(list[dict[str, object]], data)


def _write_cases(path: Path, cases: list[dict[str, object]]) -> None:
    replace_text(path, json.dumps(cases, indent=1, ensure_ascii=False) + "\n")  # as build.py writes it


def handler(
    prof: Profile, state_dir: Path, spawn: outcomes.Spawn, env: Mapping[str, str], clock: Callable[[], datetime]
) -> inbox.Handler:
    """`forge inbox apply` for the items of `forge learn`: append the case or the rule on approve, remember a rejection."""

    def apply(item: inbox.Item, answer: Answer) -> str:
        if prof.learn is None:
            raise inbox.ApplyFailed(f"{prof.root / 'forge.toml'} has no [learn] table")
        # The bot applies items in parallel, and every approval reads the cases file or checklist.yml, changes it and writes it
        # back: two at once would each write from the same read, and the second would drop what the first added. The ledger is
        # read under the lock too, so a case approved after a rule knows the rule was adopted.
        with serialised(state_dir / DIRECTORY / "apply.lock"):
            ledger = Ledger.load(state_dir / DIRECTORY / "ledger.jsonl")
            if (found := ledger.emitted.get(item.id)) is None:
                raise inbox.ApplyFailed(f"the ledger does not know item {item.id}: forge learn did not write it")
            if answer == "reject":
                ledger.verdict(item.id, "reject", clock())
                what = "the case" if found.kind == "eval-case" else "the rule"
                return f"rejected: {what} {found.ref} is not added, and not proposed again"
            if found.kind == "eval-case":
                return _approve_case(prof, prof.learn, ledger, item, found.ref, spawn, env, clock)
            return _approve_rule(prof, prof.learn, ledger, item, found.ref, spawn, env, clock)

    return apply


def _approve_case(
    prof: Profile,
    learn: Learn,
    ledger: Ledger,
    item: inbox.Item,
    fix: str,
    spawn: outcomes.Spawn,
    env: Mapping[str, str],
    clock: Callable[[], datetime],
) -> str:
    step = ledger.step(fix, "label")
    if step is None:
        raise inbox.ApplyFailed(f"the ledger has no label for {fix}")
    case = _object(step.data["case"])
    split = "tune" if fix in ledger.shaped else "held-out"
    cases = _read_cases(learn.cases)
    if any(c.get("id") == case["id"] for c in cases):
        note = "was already in"
    else:
        cases.append({**case, "split": split})
        _write_cases(learn.cases, cases)
        note = f"added as {split} to"
    _render(learn, prof.root, spawn, env)
    ledger.verdict(item.id, "approve", clock())
    return f"case {case['id']} {note} {learn.cases.name}" + ("; suites rendered" if learn.render else "")


def _approve_rule(
    prof: Profile,
    learn: Learn,
    ledger: Ledger,
    item: inbox.Item,
    group_id: str,
    spawn: outcomes.Spawn,
    env: Mapping[str, str],
    clock: Callable[[], datetime],
) -> str:
    group = ledger.groups.get(group_id)
    if group is None:
        raise inbox.ApplyFailed(f"the ledger has no candidate rule {group_id}")
    try:
        rule = Rule.from_json(group.rule)
    except ReplyError as e:
        raise inbox.ApplyFailed(f"the stored rule {group_id} is unreadable: {e}") from e
    path = prof.root / checklist.FILE
    try:
        current = checklist.load(path) if path.is_file() else ()
    except checklist.ChecklistError as e:
        raise inbox.ApplyFailed(f"{path.name} is invalid, so nothing was appended: {e}") from e
    present = next((i for i in current if i.id == rule.id), None)
    if present is not None and (present.title, present.check) != (rule.title, rule.check):
        raise inbox.ApplyFailed(f"{path.name} already has an item {rule.id!r} that is not this rule")
    if present is None:
        text = path.read_text(encoding="utf-8") if path.is_file() else "version: 1\nitems:\n"
        candidate = appended(text, render_item(rule, group.fixes))
        staged = path.with_name(f".{path.name}.forge-new")
        staged.write_text(candidate, encoding="utf-8")
        try:
            checklist.load(staged)  # what `forge doctor` runs: nothing that would not load is ever installed
        except checklist.ChecklistError as e:
            raise inbox.ApplyFailed(f"{path.name} would not load with the rule appended: {e}") from e
        finally:
            staged.unlink(missing_ok=True)
        replace_text(path, candidate)
    cited = {
        str(_object(_object(ledger.steps[(f, "label")].data)["case"])["id"]) for f in group.fixes if (f, "label") in ledger.steps
    }
    changed = 0
    if learn.cases.is_file() and cited:
        cases = _read_cases(learn.cases)
        mine = [c for c in cases if c.get("id") in cited]
        for c in mine:
            changed += c.get("split") != "tune"
            c["split"] = "tune"
        if changed:
            _write_cases(learn.cases, cases)
        if mine:
            _render(learn, prof.root, spawn, env)  # also when only an earlier attempt's render failed: the suites must follow
    ledger.shape(list(group.fixes), clock())
    ledger.verdict(item.id, "approve", clock())
    return f"rule {rule.id} {'was already in' if present else 'appended to'} {path.name}; {changed} case(s) marked tune"


# --- the services of a real run ---------------------------------------------------------------------------


def production(
    prof: Profile, host: outcomes.Host, process: bench.Process, state_dir: Path, home: Path, now: datetime
) -> Services:
    """Real GitHub, git, omp and bench, reached through `host` and `process`; GitHub and clones only when a step needs them."""
    learn, config = prof.learn, prof.outcomes
    if learn is None or config is None:
        raise ProfileError(f"{prof.root / 'forge.toml'} needs both an [outcomes] and a [learn] table to run `forge learn`")
    replayer = Replayer(
        prof, learn, state_dir, host.env, process, host.log
    )  # loads the suite: a wrong arm fails before any spend
    calls = state_dir / DIRECTORY / "calls" / now.strftime("%Y%m%dT%H%M%SZ")
    cached: dict[str, object] = {}

    def clone_of(repo: str) -> Path:
        if "local" not in cached:
            cached["local"] = outcomes.local_clones(host, home, config.clones)[0]
        return outcomes.clone_path(cast(dict[str, Path], cached["local"]).get(repo.lower()), state_dir, repo)

    def gather(fix: outcomes.Pull, intro: outcomes.Intro, clone: Path) -> Material:
        if "gather" not in cached:
            cached["gather"] = Gatherer(outcomes.GitHub(host, config.accounts), learn.diff_chars or DIFF_CHARS, host.log)
        return cast(Gatherer, cached["gather"])(fix, intro, clone)

    return Services(
        collect=lambda since, until: outcomes.collect(host, config, home, state_dir, since, until),
        clone_of=clone_of,
        gather=gather,
        ask=OmpAsk(learn.model, calls, host.env, process),
        replay=replayer,
        replay_cap=replayer.cap,
        spawn=host.spawn,
        env=host.env,
        home=home,
        log=host.log,
    )
