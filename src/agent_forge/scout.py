"""`forge scout`: weekly, bench the models omp gained since the last run against the model of one role.

omp's own `omp models --json` is the catalog: it lists only models omp can call (a provider that is not disabled and
is keyless or has credentials). A model is a candidate while it is not in the `seen` list (the state dir's
`scout/seen.json`). The first run only records the catalog as seen: nothing is old enough to call new. A run holds
`scout/lock` from start to end, so two runs never overlap; a dry run does not take it.

Each candidate (at most `max_models`) and, when it has no complete results yet, the role's current model run the
tune suite's arm through `forge bench`, inside `max_cost` USD for the whole run. A report command (the review
suite's `report.py`) summarises each model's results; a candidate at least as good on recall and better on cost per
caught bug or on clean controls becomes a `model-role` inbox item. Approving it runs the held-out command, detached,
and its output comes back as a `report` item. scout never changes omp's settings: adopting a model is a human edit.
Every run ends with one `report` item, and a failed run with an `alert`.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from . import bench, inbox, omp_settings
from .learn_state import locked
from .plugins import PluginError, Runner
from .profile import Profile, ProfileError, Scout

SOURCE = "forge scout"
THINKING = ("off", "minimal", "low", "medium", "high", "xhigh", "max", "auto", "inherit")  # omp's `:level` suffixes
COLUMNS = ("arm", "bugs caught", "clean controls", "cost", "$ per caught")  # what the report command's table must have


class ScoutError(Exception):
    """The run cannot be trusted: the message names what failed. An `alert` item carries it."""


Spawn = Callable[[Sequence[str]], None]  # start a command detached from this process


def spawn_detached(argv: Sequence[str]) -> None:
    subprocess.Popen(
        list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
    )


# --- catalog and state ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Model:
    selector: str  # provider/id
    thinking: tuple[str, ...]  # the levels omp offers for it; empty when it has no thinking


def read_catalog(run: Runner) -> dict[str, Model]:
    """The chat models omp can call now, in omp's order."""
    try:
        data = json.loads(run(["omp", "models", "--json"]))
    except json.JSONDecodeError as e:
        raise ScoutError(f"`omp models --json` did not print JSON: {e}") from e
    items = cast(dict[str, object], data).get("models") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        raise ScoutError("`omp models --json` listed no models: not reading that as 'nothing is new'")
    catalog: dict[str, Model] = {}
    for item in cast(list[object], items):
        entry = cast(dict[str, object], item) if isinstance(item, dict) else {}
        selector, levels = entry.get("selector"), entry.get("thinking")
        if not isinstance(selector, str) or not bench.MODEL.fullmatch(selector) or "/" not in selector:
            raise ScoutError(f"`omp models --json` has an entry without a usable selector: {item!r}")
        if levels is not None and not (isinstance(levels, list) and all(isinstance(v, str) for v in cast(list[object], levels))):
            raise ScoutError(f"`omp models --json`: thinking of {selector} is not a list of strings")
        catalog[selector] = Model(selector, tuple(cast(list[str], levels or [])))
    return catalog


def split_level(selector: str) -> tuple[str, str | None]:
    """`provider/id:medium` -> (`provider/id`, `medium`)."""
    base, _, level = selector.rpartition(":")
    return (base, level) if base and level in THINKING else (selector, None)


def current_model(run: Runner, role: str) -> str:
    """The role's selector as omp's global config has it, one model with an optional thinking level."""
    roles = omp_settings.read(run).get("modelRoles")
    raw: object = roles.value if roles else None
    value = cast(dict[str, object], raw).get(role) if isinstance(raw, dict) else None
    if not isinstance(value, str) or not bench.MODEL.fullmatch(value) or "/" not in value:
        raise ScoutError(f"omp modelRoles.{role} is {value!r}: expected one provider/id[:thinking] (no list, no @alias)")
    return value


def _scout_dir(state_dir: Path) -> Path:
    return state_dir / "scout"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def read_seen(state_dir: Path) -> set[str] | None:
    """None before the first run; a damaged file raises, because 'all new' or 'none new' would both be wrong."""
    path = _scout_dir(state_dir) / "seen.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        models = data["models"]
        if (
            data["version"] != 1
            or not isinstance(models, list)
            or not all(isinstance(m, str) for m in cast(list[object], models))
        ):
            raise ValueError("unexpected shape")
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ScoutError(f"{path} is unreadable ({e}); fix or delete it to start again from the current catalog") from e
    return set(cast(list[str], models))


def write_seen(state_dir: Path, seen: set[str]) -> None:
    _atomic_write(_scout_dir(state_dir) / "seen.json", json.dumps({"version": 1, "models": sorted(seen)}, indent=1) + "\n")


# --- metrics -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Metrics:
    caught: int
    bugs: int
    clean: int
    controls: int
    cost: float  # USD, the arm's whole spend
    per_caught: float | None  # USD per bug caught; None when it caught none

    @property
    def recall(self) -> float | None:
        return self.caught / self.bugs if self.bugs else None

    @property
    def clean_rate(self) -> float | None:
        return self.clean / self.controls if self.controls else None


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _fraction(text: str, what: str) -> tuple[int, int]:
    if text == "-":
        return 0, 0
    found = re.fullmatch(r"(\d+)/(\d+)", text)
    if not found:
        raise ScoutError(f"report: {what} is {text!r}, expected n/m or -")
    return int(found[1]), int(found[2])


def _dollars(text: str, what: str) -> float | None:
    if text == "-":
        return None
    found = re.fullmatch(r"\$(\d+(?:\.\d+)?)", text)
    if not found:
        raise ScoutError(f"report: {what} is {text!r}, expected $n.nn or -")
    return float(found[1])


def parse_metrics(table: str, arm: str) -> Metrics:
    """The `arm` row of the first markdown table of the report command's output."""
    lines = [ln for ln in table.splitlines() if ln.lstrip().startswith("|")]
    for i, line in enumerate(lines):
        head = _cells(line)
        if head[:1] != ["arm"]:
            continue
        missing = [c for c in COLUMNS if c not in head]
        if missing:
            raise ScoutError(f"report: the table has no column {', '.join(missing)}")
        for row in lines[i + 1 :]:
            cells = _cells(row)
            if len(cells) != len(head):
                continue
            if cells[0] == arm:
                at = dict(zip(head, cells, strict=True))
                caught, bugs = _fraction(at["bugs caught"], "bugs caught")
                clean, controls = _fraction(at["clean controls"], "clean controls")
                cost = _dollars(at["cost"], "cost")
                if cost is None:
                    raise ScoutError("report: cost is '-'")
                return Metrics(caught, bugs, clean, controls, cost, _dollars(at["$ per caught"], "$ per caught"))
        raise ScoutError(f"report: no row for arm {arm!r}")
    raise ScoutError("report: no markdown table with an `arm` column in the output")


def better(candidate: Metrics, current: Metrics) -> tuple[bool, str]:
    """At least as good on recall, and better on cost per caught bug or on clean controls. The reason is one line."""
    if candidate.recall is None or current.recall is None:
        return False, "no bug case judged for one of them: nothing to compare recall on"
    if candidate.recall < current.recall:
        return False, f"recall {candidate.caught}/{candidate.bugs} is below {current.caught}/{current.bugs}"
    cheaper = candidate.per_caught is not None and (current.per_caught is None or candidate.per_caught < current.per_caught)
    cleaner = candidate.clean_rate is not None and current.clean_rate is not None and candidate.clean_rate > current.clean_rate
    if cheaper or cleaner:
        return True, " and ".join(w for w, ok in (("cheaper per caught bug", cheaper), ("more clean controls", cleaner)) if ok)
    return False, "recall holds but neither cost per caught bug nor clean controls is better"


# --- running -------------------------------------------------------------------------------------


def complete(results: Sequence[bench.Result], suite: bench.Suite, arm: str, model: str) -> bool:
    """Every task of the suite, every repeat, ran for this model and arm."""
    done = {(r.task, r.repeat) for r in results if r.arm == arm and r.model == model and bench.ran(r)}
    return all((t.name, n) in done for t in suite.tasks for n in range(1, suite.repeats + 1))


def latest_complete(suite: bench.Suite, arm: str, model: str) -> Path | None:
    files = sorted(bench.results_dir(suite).glob("*.jsonl"), reverse=True)
    for file in files:
        results = [r for r in bench.read_results([file]) if r.model == model]
        if results and complete(results, suite, arm, model):
            return file
    return None


@dataclass
class Outcome:
    model: str  # the selector the runs used
    status: str  # proposed | not better | not evaluated | not run
    note: str
    metrics: Metrics | None = None
    cost: float = 0.0
    item: str | None = None  # the inbox item id of a proposal


@dataclass
class Context:
    """What `scout.run` reads from the machine, so tests inject all of it."""

    state_dir: Path
    profile_root: Path
    home: Path  # where the held-out command starts
    env: Mapping[str, str]
    run: Runner
    out: Callable[[str], None]
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    process: bench.Process = bench.run_process
    forge_command: str = "forge"
    notes: list[str] = field(default_factory=lambda: cast(list[str], []))


def candidate_arg(candidate: Model, level: str | None) -> str:
    """The candidate runs at the role's thinking level when omp offers it for that model, else at omp's default."""
    return f"{candidate.selector}:{level}" if level and level in candidate.thinking else candidate.selector


def run(ctx: Context, profile: Profile, dry_run: bool) -> int:
    """0 when every step finished; 1 when a report says something failed. An error raised here is also an `alert` item."""
    cfg = profile.scout
    if cfg is None:
        raise ProfileError(f"{profile.root / 'forge.toml'}: no [scout] table; see README, 'Model scout'")
    try:
        if dry_run:  # it writes nothing and calls nothing, so it has no reason to wait for a run
            return _run(ctx, cfg, dry_run)
        # One run at a time: two would each pay for the baseline and the candidates, and each write its own seen list.
        with locked(_scout_dir(ctx.state_dir), "forge scout", ScoutError):
            return _run(ctx, cfg, dry_run)
    except (ScoutError, bench.BenchError, PluginError, omp_settings.SettingsError, ProfileError, inbox.InboxError, OSError) as e:
        if not dry_run:
            now = ctx.now()
            try:
                inbox.write_item(
                    ctx.state_dir,
                    f"scout-alert:{now.isoformat()}",
                    "alert",
                    inbox.fit_title(f"forge scout failed: {e}"),
                    inbox.fit_body(
                        f"`forge scout` stopped at {now.isoformat(timespec='seconds')}.\n\n{e}\n\n"
                        "A model is marked seen only after its runs were judged."
                    ),
                    [],
                    SOURCE,
                    now,
                )
            except (inbox.InboxError, OSError) as alert_error:
                raise ScoutError(f"{e}; and the alert for it could not be written: {alert_error}") from e
        if isinstance(e, inbox.InboxError):
            raise ScoutError(str(e)) from e
        raise


def _run(ctx: Context, cfg: Scout, dry_run: bool) -> int:
    suite = bench.load(ctx.profile_root, cfg.suite)
    if cfg.arm not in {a.name for a in suite.arms}:
        raise ProfileError(f"[scout] arm {cfg.arm!r} is not an arm of suite {cfg.suite}")
    started = ctx.now()
    role_value = current_model(ctx.run, cfg.role)
    role_base, role_level = split_level(role_value)
    catalog = read_catalog(ctx.run)
    seen = read_seen(ctx.state_dir)
    lines = [
        f"Role `{cfg.role}`: {role_value}. Suite {cfg.suite}, arm {cfg.arm}, budget ${cfg.max_cost:g} for omp's runs and "
        "the judge's calls (a run starts only while the spend so far plus its cap fits)."
    ]

    if seen is None:
        lines.append(
            f"First run: {len(catalog)} models available now. None is new yet; the next run compares what omp adds after this."
        )
        if dry_run:
            lines.append("(dry run: seen list not written)")
        else:
            write_seen(ctx.state_dir, set(catalog))
        return _finish(ctx, cfg, lines, [], started, dry_run, failed=False)

    fresh = [m for s, m in catalog.items() if s not in seen and s != role_base]
    chosen, deferred = fresh[: cfg.max_models], fresh[cfg.max_models :]
    lines.append(f"Catalog: {len(catalog)} models available, {len(seen)} seen, {len(fresh)} new.")
    if role_base not in catalog:
        raise ScoutError(f"the role's model {role_base} is not in omp's available models: nothing to compare with")

    runs = bench.plan(suite, None, {cfg.arm}, None)
    if dry_run:
        baseline = latest_complete(suite, cfg.arm, role_value)
        lines.append(f"Baseline {role_value}: " + (f"reuse {baseline.name}" if baseline else f"would run {len(runs)} run(s)"))
        for m in chosen:
            arg = candidate_arg(m, role_level)
            lines.append(
                f"Would run {len(runs)} run(s) of arm {cfg.arm} on {arg}, "
                f"up to ${len(runs) * suite.max_cost:g} of omp spend "
                "(the per-run cap, not a forecast; the judge's calls come on top)"
            )
        lines += [f"Deferred (over max_models={cfg.max_models}): {m.selector}" for m in deferred]
        lines.append("(dry run: nothing run, nothing written)")
        for line in lines:
            ctx.out(line)
        return 0

    outcomes: list[Outcome] = []
    failed = False
    spent = 0.0
    if chosen:
        baseline_file = latest_complete(suite, cfg.arm, role_value)
        if baseline_file:
            lines.append(f"Baseline {role_value}: results of {baseline_file.name}, not rerun.")
        else:
            file, results, cost = _bench(ctx, suite, cfg, role_value, cfg.max_cost)
            spent += cost
            lines.append(f"Baseline {role_value}: ran {len(results)}/{len(runs)} runs, ${spent:.2f}.")
            baseline_file = file if complete(results, suite, cfg.arm, role_value) else None
        baseline = _metrics(ctx, cfg, baseline_file) if baseline_file else None
        if baseline is None:
            failed = True
            lines.append(
                "The baseline has no complete results (budget or failed runs): no candidate can be compared. They stay unseen."
            )
            outcomes = [Outcome(candidate_arg(m, role_level), "not run", "no baseline") for m in chosen]
        else:
            for m in chosen:
                outcome = _candidate(ctx, cfg, suite, m, role_value, role_level, baseline, cfg.max_cost - spent, seen)
                spent += outcome.cost
                outcomes.append(outcome)
                failed = failed or outcome.status == "not evaluated"
    lines.append(f"Spent ${spent:.2f} of ${cfg.max_cost:g}.")
    lines += [f"Deferred to a later run (over max_models={cfg.max_models}): {m.selector}" for m in deferred]
    return _finish(ctx, cfg, lines, outcomes, started, dry_run, failed)


def _bench(ctx: Context, suite: bench.Suite, cfg: Scout, model: str, budget: float) -> tuple[Path, list[bench.Result], float]:
    """`forge bench run --suite S --arm A --model M`, in this process, inside the budget left. The last value is what it
    spent in USD: omp's runs and the judge's calls."""
    suite = replace(suite, model=model)
    runs = bench.plan(suite, None, {cfg.arm}, None)
    now = ctx.now()
    while bench.results_path(suite, now).exists() or bench.work_dir(suite, ctx.state_dir, now).exists():
        now += timedelta(seconds=1)  # one results file and one work directory per model: the report matches them by stamp
    results_file, work = bench.results_path(suite, now), bench.work_dir(suite, ctx.state_dir, now)
    results = bench.run(suite, runs, work, results_file, ctx.env, ctx.process, ctx.out, budget=budget)
    return results_file, results, sum(r.cost for r in results) + bench.checks_cost(work)


def _metrics(ctx: Context, cfg: Scout, file: Path) -> Metrics:
    return parse_metrics(ctx.run([*cfg.report_command, str(file)]), cfg.arm)


def _candidate(
    ctx: Context, cfg: Scout, suite: bench.Suite, model: Model, current: str, level: str | None,
    baseline: Metrics, budget: float, seen: set[str],
) -> Outcome:  # fmt: skip
    arg = candidate_arg(model, level)
    file, results, cost = _bench(ctx, suite, cfg, arg, budget)
    outcome = Outcome(arg, "not run", "", cost=cost)
    planned = len(bench.plan(suite, None, {cfg.arm}, None))
    if len(results) < planned:
        outcome.note = f"cut off by the budget after {len(results)}/{planned} runs; it stays unseen and runs again next time"
        return outcome
    if not complete(results, suite, cfg.arm, arg):
        # No verdict, so not seen: an outage or an expired login would otherwise hide the model for good.
        codes = sorted({r.omp_exit for r in results if not bench.ran(r)})
        outcome.status, outcome.note = (
            "not evaluated",
            f"{sum(not bench.ran(r) for r in results)}/{planned} runs did not run (omp exit {codes}); "
            "see omp.log in the work directories; it stays unseen and runs again next time",
        )
        return outcome
    try:
        outcome.metrics = _metrics(ctx, cfg, file)
    except (ScoutError, PluginError) as e:
        outcome.status, outcome.note = "not evaluated", f"report command failed: {e}; it stays unseen and runs again next time"
        return outcome
    seen.add(model.selector)  # judged: from here a crash reruns the model and the item id is the same
    good, why = better(outcome.metrics, baseline)
    if not good:
        outcome.status, outcome.note = "not better", why
        write_seen(ctx.state_dir, seen)
        return outcome
    outcome.status, outcome.note = "proposed", why
    outcome.item = _propose(ctx, cfg, current, arg, baseline, outcome.metrics, why)
    write_seen(ctx.state_dir, seen)  # after the item is on disk: a crash in between reruns, and the item id is the same
    return outcome


# --- items ---------------------------------------------------------------------------------------


def _row(name: str, m: Metrics) -> str:
    per = f"${m.per_caught:.2f}" if m.per_caught is not None else "-"
    return f"| {name} | {m.caught}/{m.bugs} | {m.clean}/{m.controls} | ${m.cost:.2f} | {per} |"


def table(current: tuple[str, Metrics], others: Sequence[tuple[str, Metrics]]) -> list[str]:
    head = ["| model | bugs caught | clean controls | cost | $ per caught |", "| --- | --- | --- | --- | --- |"]
    return [*head, _row(*current), *(_row(n, m) for n, m in others)]


def proposal_path(state_dir: Path, item_id: str) -> Path:
    return _scout_dir(state_dir) / "proposals" / f"{item_id}.json"


def _propose(ctx: Context, cfg: Scout, current: str, candidate: str, base: Metrics, cand: Metrics, why: str) -> str:
    key = f"scout:{cfg.role}:{current}->{candidate}:{cfg.suite}:{cfg.arm}"
    item_id = inbox.item_id(key)
    # The payload the handler needs lives here, not in the item: the item holds only the contract's fields.
    _atomic_write(
        proposal_path(ctx.state_dir, item_id),
        json.dumps({"version": 1, "role": cfg.role, "current": current, "candidate": candidate, "suite": cfg.suite}, indent=1)
        + "\n",
    )
    heldout = shlex.join(a.replace("{model}", candidate) for a in cfg.heldout_command)
    body = "\n".join(
        [
            f"`{candidate}` vs `{current}` on suite {cfg.suite}, arm {cfg.arm}: {why}.",
            "",
            *table((current, base), [(candidate, cand)]),
            "",
            "Caveat: the tune suite is small, so one more or fewer caught bug moves these numbers; "
            "they justify a held-out run, not a role change.",
            "",
            f"Approve: runs `{heldout}` in the background (its cost and time are the held-out suite's own) and posts "
            "the result as a report. Reject: records it, nothing runs.",
            "Neither changes omp: a role change stays your edit.",
        ]
    )
    item = inbox.write_item(
        ctx.state_dir,
        key,
        "model-role",
        inbox.fit_title(f"{cfg.role}: {current} → {candidate}"),
        inbox.fit_body(body),
        ["approve", "reject"],
        SOURCE,
        ctx.now(),
    )
    return item.id


def _finish(
    ctx: Context, cfg: Scout, lines: list[str], outcomes: Sequence[Outcome], started: datetime, dry_run: bool, failed: bool
) -> int:
    detail: list[str] = []
    for o in outcomes:
        detail.append(f"- `{o.model}`: {o.status}" + (f" ({o.note})" if o.note else "") + f", ${o.cost:.2f}")
    proposals = sum(o.status == "proposed" for o in outcomes)
    if not outcomes and not failed:
        detail.append("- No new model to bench.")
    body = "\n".join([f"Model scout {started.date().isoformat()}.", "", *lines, "", *detail])
    if dry_run:
        for line in [*lines, *detail]:
            ctx.out(line)
        return 0
    title = f"forge scout: {len(outcomes)} candidate(s), {proposals} proposal(s)" + (", FAILED" if failed else "")
    inbox.write_item(
        ctx.state_dir,
        f"scout-report:{started.isoformat()}",
        "report",
        inbox.fit_title(title),
        inbox.fit_body(body),
        [],
        SOURCE,
        ctx.now(),
    )
    inbox.prune(ctx.state_dir, ctx.now())
    ctx.out(body)
    return 1 if failed else 0


# --- approval: the held-out run ------------------------------------------------------------------


def make_handler(ctx: Context, spawn: Spawn = spawn_detached) -> inbox.Handler:
    """`forge inbox apply` for items of source `forge scout`. Approve starts `forge scout heldout <id>` detached: the
    held-out suite outlasts the bot's 600 s limit on apply, and its outcome arrives as an inbox item."""

    def handle(item: inbox.Item, answer: inbox.Answer) -> str:
        if answer == "reject":
            return f"rejected: {item.title}; no held-out run"
        path = proposal_path(ctx.state_dir, item.id)
        if not path.is_file():
            raise inbox.ApplyFailed(f"{path} is missing: nothing says which model to run")
        try:
            spawn([*shlex.split(ctx.forge_command), "scout", "heldout", item.id])
        except OSError as e:
            raise inbox.ApplyFailed(f"could not start the held-out run: {e}") from e
        return "held-out run started in the background; its report arrives as an item"

    return handle


def run_heldout(ctx: Context, profile: Profile, item_id: str) -> int:
    """The detached half of an approval: run the configured command, then post a `report` (or an `alert`)."""
    cfg = profile.scout
    if cfg is None or not inbox.ID.fullmatch(item_id):
        raise ProfileError("scout heldout needs a [scout] table and the id of a model-role item")
    try:
        proposal = json.loads(proposal_path(ctx.state_dir, item_id).read_text(encoding="utf-8"))
        candidate, current, role = (proposal[k] for k in ("candidate", "current", "role"))
        if not all(isinstance(v, str) for v in (candidate, current, role)) or not bench.MODEL.fullmatch(candidate):
            raise ValueError("unexpected shape")
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ScoutError(f"proposal {item_id} is unreadable: {e}") from e
    argv = [a.replace("{model}", candidate) for a in cfg.heldout_command]
    now = ctx.now()
    alert_key = f"scout-heldout-alert:{item_id}"  # not the report's key: both can exist for one approval
    try:
        code, output = ctx.process(argv, ctx.home, ctx.env, cfg.heldout_timeout)
    except bench.BenchError as e:  # the command is not installed: nobody watches this detached process
        title = inbox.fit_title(f"held-out {role}: {current} → {candidate}: could not start")
        inbox.write_item(ctx.state_dir, alert_key, "alert", title, inbox.fit_body(str(e)), [], SOURCE, now)
        return 1
    title = f"held-out {role}: {current} → {candidate}"
    tail = output.strip()[-2400:]
    if code != 0:
        inbox.write_item(
            ctx.state_dir, alert_key, "alert", inbox.fit_title(f"{title}: command failed (exit {code})"),
            inbox.fit_body(f"`{shlex.join(argv)}` exited with {code}. Last output:\n\n{tail}"), [], SOURCE, now,
        )  # fmt: skip
        return 1
    forge_toml = ctx.profile_root / "forge.toml"
    adopt = (
        f"To adopt it, once these numbers hold against `{current}`'s held-out results: in `{forge_toml}`, under "
        f'`[omp.settings]`, set `modelRoles` entry `{role} = "{candidate}"`, then run `forge sync`. scout changed nothing.'
    )
    body = f"Held-out run of `{candidate}`: `{shlex.join(argv)}`.\n\n{adopt}\n\nOutput (last part):\n\n{tail}"
    inbox.write_item(
        ctx.state_dir, f"scout-heldout:{item_id}", "report", inbox.fit_title(title), inbox.fit_body(body), [], SOURCE, now
    )
    return 0
