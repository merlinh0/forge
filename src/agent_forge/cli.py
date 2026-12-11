"""Command line: `forge init | sync | doctor | outcomes | learn | scout | inbox | schedule | guards`, and more."""

from __future__ import annotations

import argparse
import importlib.resources
import json
import os
import re
import shlex
import shutil
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path

from . import (
    __version__,
    attribution,
    bench,
    checklist,
    guards,
    harness,
    inbox,
    learn,
    learn_state,
    omp_settings,
    outcomes,
    plugins,
    profile,
    repo,
    schedule,
    scout,
    sync,
)
from .harness import Homes
from .profile import Harness, ProfileError


@dataclass(frozen=True)
class Context:
    """Everything the commands read from the machine, injected so tests never touch the real one."""

    env: Mapping[str, str]
    home: Path
    run: plugins.Runner
    has_cli: Callable[[Harness], bool]
    out: Callable[[str], None]
    forge_command: str  # how installed hooks call this forge back: an absolute path, shell-quoted
    spawn: outcomes.Spawn = outcomes.spawn  # how `forge outcomes` runs gh and git
    sleep: Callable[[float], None] = time.sleep  # between retries of a transient GitHub error
    cwd: Path = field(default_factory=Path.cwd)  # the repository `forge checklist match --base` reads
    process: bench.Process = bench.run_process  # how `forge learn` runs omp, git and shell commands for the bench
    machine: schedule.Machine = field(default_factory=schedule.Machine)  # what `forge schedule` asks of the Mac

    @property
    def homes(self) -> Homes:
        return Homes.from_env(self.env, self.home)

    @property
    def state_dir(self) -> Path:
        return Path(self.env.get("XDG_STATE_HOME") or self.home / ".local/state") / "forge"

    def profile_dir(self, flag: Path | None) -> Path:
        if flag:
            return flag.expanduser()
        if self.env.get("FORGE_PROFILE"):
            return Path(self.env["FORGE_PROFILE"]).expanduser()
        return Path(self.env.get("XDG_CONFIG_HOME") or self.home / ".config") / "forge/profile"

    def show(self, path: Path | str) -> str:
        text, home = str(path), str(self.home)
        return "~" + text[len(home) :] if text == home or text.startswith(home + "/") else text


def main(argv: Sequence[str] | None = None, ctx: Context | None = None) -> int:
    args = _parser().parse_args(argv)
    ctx = ctx or Context(dict(os.environ), Path.home(), plugins.run_command, plugins.available, print, _forge_command())
    try:
        return args.handler(args, ctx)
    except (
        ProfileError,
        sync.SyncError,
        plugins.PluginError,
        omp_settings.SettingsError,
        bench.BenchError,
        inbox.InboxError,
        learn_state.LearnError,
        schedule.ScheduleError,
        outcomes.OutcomesError,
        scout.ScoutError,
        OSError,
    ) as e:
        print(f"forge: error: {e}", file=sys.stderr)
        return 2


def _forge_command() -> str:
    """This installation, by absolute path, so hooks keep working whatever PATH the harness has."""
    launcher = Path(sys.argv[0]).absolute()
    if launcher.name == "forge" and launcher.is_file():
        return shlex.quote(str(launcher))
    return shlex.join([sys.executable, "-m", "agent_forge"])


def _at_least_one(value: str) -> int:
    if not value.isdigit() or int(value) < 1:
        raise argparse.ArgumentTypeError(f"expected a whole number of at least 1, got {value!r}")
    return int(value)


def _model(value: str) -> str:
    if not bench.MODEL.fullmatch(value):
        raise argparse.ArgumentTypeError(f"expected a model such as provider/id or provider/id:thinking, got {value!r}")
    return value


def _repo_name(value: str) -> str:
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", value):
        raise argparse.ArgumentTypeError(f"expected owner/name, got {value!r}")
    return value


def _item_id(value: str) -> str:
    if not inbox.ID.fullmatch(value):
        raise argparse.ArgumentTypeError(f"expected an item id of 16 lowercase hex digits, got {value!r}")
    return value


def _suite_name(value: str) -> str:
    if not bench.SUITE_NAME.fullmatch(value):
        raise argparse.ArgumentTypeError(f"use letters, digits, '-' and '_' only, got {value!r}")
    return value


def _day(value: str) -> date:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {value!r}")
    try:
        return date.fromisoformat(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"{value!r} is not a calendar day") from e


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="forge", description="One profile of agent instructions, skills and plugins, synced into omp and Claude Code."
    )
    parser.add_argument("--version", action="version", version=f"forge {__version__}")
    parser.add_argument("--profile", type=Path, help="profile directory (default: $FORGE_PROFILE, else ~/.config/forge/profile)")
    commands = parser.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="create a profile from the starter template")
    init.add_argument("--import-claude", action="store_true", help="start from your ~/.claude/CLAUDE.md and ~/.claude/knowledge")
    init.set_defaults(handler=cmd_init)

    sync_cmd = commands.add_parser("sync", help="install the profile into every harness")
    sync_cmd.add_argument("--dry-run", action="store_true", help="show the plan without changing anything")
    sync_cmd.add_argument("--force", action="store_true", help="also replace conflicting paths, after backing them up")
    sync_cmd.set_defaults(handler=cmd_sync)

    doctor = commands.add_parser("doctor", help="check the profile, the harnesses and drift; exit 1 when out of sync")
    doctor.add_argument("--repo", type=Path, help="also list which of this repository's instruction files each harness loads")
    doctor.set_defaults(handler=cmd_doctor)

    hook = commands.add_parser("hook", help="entry points for harness hooks (installed by sync; not for direct use)")
    hook.add_argument("event", choices=["claude-pre-tool-use"])
    hook.set_defaults(handler=cmd_hook)

    checklist_cmd = commands.add_parser("checklist", help="the review checklist (checklist.yml in the profile)")
    checklist_sub = checklist_cmd.add_subparsers(dest="checklist_command", required=True)
    match = checklist_sub.add_parser("match", help="the items whose trigger matches a change, for a reviewer to focus on")
    source = match.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--diff", metavar="FILE", help="a unified diff to read; '-' is stdin. Text before the first file header is ignored"
    )
    source.add_argument(
        "--base",
        metavar="REF",
        help="the current repository's changes since it left REF: commits, uncommitted edits and untracked files",
    )
    match.add_argument(
        "--repo", type=_repo_name, metavar="OWNER/NAME", help="the repository (default: read from the origin remote)"
    )
    match.add_argument("--format", choices=["md", "json"], default="md", help="md for a reviewer (default), json for scripts")
    match.set_defaults(handler=cmd_checklist_match)

    bench_cmd = commands.add_parser("bench", help="measure what a tool changes: run tasks under several arms and compare")
    bench_sub = bench_cmd.add_subparsers(dest="bench_command", required=True)
    bench_sub.add_parser("init", help="create bench/ in the profile with a starter suite").set_defaults(handler=cmd_bench_init)
    bench_run = bench_sub.add_parser("run", help="run the suite; it calls models and costs money, see --dry-run")
    bench_run.add_argument(
        "--suite", type=_suite_name, default=bench.DEFAULT_SUITE, help="suite file bench/NAME.toml (default: bench)"
    )
    bench_run.add_argument("--task", action="append", help="only this task (repeatable)")
    bench_run.add_argument("--arm", action="append", help="only this arm (repeatable)")
    bench_run.add_argument(
        "--model", type=_model, help="run every arm on this model instead of the suite's (recorded in the results)"
    )
    bench_run.add_argument("--repeats", type=_at_least_one, help="runs per task and arm (default: the suite's)")
    bench_run.add_argument("--dry-run", action="store_true", help="list the runs and the spending cap, run nothing")
    bench_run.add_argument("--keep-work", action="store_true", help="keep each run's work copy (deleted after its checks)")
    bench_run.set_defaults(handler=cmd_bench_run)
    bench_report = bench_sub.add_parser("report", help="compare the arms of saved results (default: the latest run)")
    bench_report.add_argument(
        "--suite", type=_suite_name, default=bench.DEFAULT_SUITE, help="suite file bench/NAME.toml (default: bench)"
    )
    bench_report.add_argument("files", nargs="*", type=Path, help="results/*.jsonl files to combine")
    bench_report.set_defaults(handler=cmd_bench_report)

    outcomes_cmd = commands.add_parser(
        "outcomes", help="how often merged PRs needed a fix, and which PR introduced each fixed bug"
    )
    outcomes_cmd.add_argument(
        "--since", type=_day, help="first day, YYYY-MM-DD (default: the Monday 7 weeks before --until's week)"
    )
    outcomes_cmd.add_argument("--until", type=_day, help="last day, YYYY-MM-DD, included (default: today)")
    outcomes_cmd.add_argument("--format", choices=["md", "json"], default="md", help="markdown tables (default) or JSON")
    outcomes_cmd.set_defaults(handler=cmd_outcomes)

    learn_cmd = commands.add_parser(
        "learn", help="turn each new merged fix into an eval case, and what reviews keep missing into checklist proposals"
    )
    learn_cmd.add_argument("--dry-run", action="store_true", help="say what a run would do: no model call, nothing written")
    learn_cmd.add_argument(
        "--since",
        type=_day,
        help="first day of the window, YYYY-MM-DD (default: the bookmark minus [learn] overlap_days; the first run needs it)",
    )
    learn_cmd.add_argument("--limit", type=_at_least_one, help="work on at most this many fixes in this run")
    learn_cmd.set_defaults(handler=cmd_learn)

    schedule_cmd = commands.add_parser(
        "schedule", help="run forge learn (daily) and forge scout (weekly) as launchd jobs, at the times of [schedule]"
    )
    schedule_sub = schedule_cmd.add_subparsers(dest="schedule_command", required=True)
    for name, text in (
        ("install", "write the jobs' plists and load them into launchd (again: nothing changes)"),
        ("remove", "unload the jobs and delete the plists forge wrote"),
    ):
        job_cmd = schedule_sub.add_parser(name, help=text)
        job_cmd.add_argument(
            "--force", action="store_true", help="also replace or delete plists forge did not write, after backing them up"
        )
        job_cmd.set_defaults(handler=cmd_schedule_install if name == "install" else cmd_schedule_remove)
    schedule_sub.add_parser(
        "status", help="each job: its plist, whether launchd has it, its last exit code and its log"
    ).set_defaults(handler=cmd_schedule_status)

    inbox_cmd = commands.add_parser("inbox", help="what forge proposes and reports, and the answers that act on it")
    inbox_sub = inbox_cmd.add_subparsers(dest="inbox_command", required=True)
    inbox_sub.add_parser("list", help="the items in the inbox and where each stands").set_defaults(handler=cmd_inbox_list)
    inbox_apply = inbox_sub.add_parser(
        "apply", help="act on the answer to an item: its effect on approve, a record on reject; exit 1 when the effect failed"
    )
    inbox_apply.add_argument("id", type=_item_id, help="the item's id, 16 lowercase hex digits")
    inbox_apply.set_defaults(handler=cmd_inbox_apply)

    scout_cmd = commands.add_parser("scout", help="weekly: bench the models omp gained since the last run against a role's model")
    scout_cmd.add_argument("--dry-run", action="store_true", help="list the candidates and what would run; run and write nothing")
    scout_cmd.set_defaults(handler=cmd_scout)
    scout_sub = scout_cmd.add_subparsers(dest="scout_command")
    heldout = scout_sub.add_parser("heldout", help=argparse.SUPPRESS)  # started by an approval, see `forge inbox apply`
    heldout.add_argument("id")
    heldout.set_defaults(handler=cmd_scout_heldout)

    guards_cmd = commands.add_parser("guards", help="what the omp guard extensions logged ([guards] in forge.toml)")
    guards_sub = guards_cmd.add_subparsers(dest="guards_command", required=True)
    guards_report = guards_sub.add_parser(
        "report", help="commits with and without verification evidence, and writes to protected files, per mode"
    )
    guards_report.add_argument(
        "--since", type=_day, help="first day, YYYY-MM-DD, in the [outcomes] timezone, else UTC (default: everything logged)"
    )
    guards_report.set_defaults(handler=cmd_guards_report)
    return parser


def cmd_hook(args: argparse.Namespace, ctx: Context) -> int:
    """Claude Code PreToolUse: refuse commits and pull requests that carry AI attribution."""
    code, message = attribution.claude_pre_tool_use(sys.stdin.read())
    if message:
        print(message, file=sys.stderr)
    return code


# --- checklist ------------------------------------------------------------------------------------


def cmd_checklist_match(args: argparse.Namespace, ctx: Context) -> int:
    items = checklist.load(ctx.profile_dir(args.profile) / checklist.FILE)
    if args.diff is None:
        change, source = checklist.git_change(args.base, ctx.cwd), f"the changes since {args.base}"
    else:
        # Bytes, not text: text mode turns a lone CR into a line break, and strict decoding dies on a stray byte.
        raw = sys.stdin.buffer.read() if args.diff == "-" else Path(args.diff).expanduser().read_bytes()
        change, source = checklist.parse_diff(raw.decode("utf-8", "replace")), "the diff"
    if not change.paths:  # an unreadable diff or a wrong base must not look like "nothing matches"
        raise checklist.ChecklistError(f"no changed file in {source}")
    repo = args.repo or checklist.detect_repo(ctx.cwd)
    render = checklist.render_json if args.format == "json" else checklist.render_md
    ctx.out(render(checklist.match(items, change, repo), change, len(items), repo))
    return 0


# --- bench ----------------------------------------------------------------------------------------


def cmd_bench_init(args: argparse.Namespace, ctx: Context) -> int:
    target = profile.load(ctx.profile_dir(args.profile)).root / "bench"
    if target.exists():
        raise ProfileError(f"{target} already exists; nothing was changed")
    template = importlib.resources.files("agent_forge") / "bench_template"
    with importlib.resources.as_file(template) as source:
        shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
    ctx.out(f"Created {ctx.show(target)}: a starter suite comparing a bare agent with your setup.")
    ctx.out("Edit bench.toml (model, arms, tasks), preview with `forge bench run --dry-run`, then `forge bench run`.")
    return 0


def cmd_bench_run(args: argparse.Namespace, ctx: Context) -> int:
    suite = bench.load(profile.load(ctx.profile_dir(args.profile)).root, args.suite)
    if args.model:
        suite = replace(suite, model=args.model)
    runs = bench.plan(suite, set(args.task or []) or None, set(args.arm or []) or None, args.repeats)
    for line in bench.describe(runs, suite):
        ctx.out(line)
    ctx.out(f"Spending is capped at ${len(runs) * suite.max_cost:g} in total.")
    if args.dry_run:
        return 0
    now = datetime.now(UTC)
    results_file = bench.results_path(suite, now)
    work = bench.work_dir(suite, ctx.state_dir, now)
    results = bench.run(suite, runs, work, results_file, ctx.env, log=ctx.out, keep_work=args.keep_work)
    ctx.out("")
    ctx.out(bench.report(results, [a.name for a in suite.arms]))
    kept = "work copy, transcripts and logs" if args.keep_work else "transcripts and logs"
    ctx.out(f"\nSaved {ctx.show(results_file)}. Each run's {kept}: {ctx.show(work)}.")
    return 0


def cmd_bench_report(args: argparse.Namespace, ctx: Context) -> int:
    suite = bench.load(profile.load(ctx.profile_dir(args.profile)).root, args.suite)
    results = bench.results_dir(suite)
    files = list(args.files) or sorted(results.glob("*.jsonl"))[-1:]
    if not files:
        flag = "" if args.suite == bench.DEFAULT_SUITE else f" --suite {args.suite}"
        raise bench.BenchError(f"no results in {results}; run `forge bench run{flag}` first")
    ctx.out(bench.report(bench.read_results(files), [a.name for a in suite.arms]))
    return 0


# --- scout ----------------------------------------------------------------------------------------


def _scout_context(prof: profile.Profile, ctx: Context) -> scout.Context:
    return scout.Context(
        state_dir=ctx.state_dir, profile_root=prof.root, home=ctx.home, env=ctx.env, run=ctx.run, out=ctx.out,
        forge_command=ctx.forge_command,
    )  # fmt: skip


def cmd_scout(args: argparse.Namespace, ctx: Context) -> int:
    loaded = profile.load(ctx.profile_dir(args.profile))
    return scout.run(_scout_context(loaded, ctx), loaded, args.dry_run)


def cmd_scout_heldout(args: argparse.Namespace, ctx: Context) -> int:
    loaded = profile.load(ctx.profile_dir(args.profile))
    return scout.run_heldout(_scout_context(loaded, ctx), loaded, args.id)


# --- outcomes -------------------------------------------------------------------------------------


def cmd_outcomes(args: argparse.Namespace, ctx: Context) -> int:
    prof = profile.load(ctx.profile_dir(args.profile))
    if prof.outcomes is None:
        raise ProfileError(
            f"{prof.root / profile.PROFILE_FILE} has no [outcomes] table: list the GitHub logins to read as `accounts = [...]`"
        )
    since, until = outcomes.window(args.since, args.until, datetime.now(prof.outcomes.timezone).date())
    report = outcomes.collect(outcomes.Host(ctx.spawn, ctx.env, ctx.sleep), prof.outcomes, ctx.home, ctx.state_dir, since, until)
    if args.format == "json":
        ctx.out(json.dumps(outcomes.as_json(report), indent=2, ensure_ascii=False))
    else:
        for line in outcomes.as_markdown(report):
            ctx.out(line)
    return 1 if report.failed else 0  # the report is printed either way: exit 1 says some fixes are unattributed


# --- learn ----------------------------------------------------------------------------------------


def cmd_learn(args: argparse.Namespace, ctx: Context) -> int:
    now = datetime.now(UTC)
    try:
        prof = profile.load(ctx.profile_dir(args.profile))
        host = outcomes.Host(ctx.spawn, ctx.env, ctx.sleep, log=ctx.out)
        services = learn.production(prof, host, ctx.process, ctx.state_dir, ctx.home, now)
    except Exception as e:  # `learn.run` tells about what fails after this; a dry run only says
        if not args.dry_run:
            learn.not_started(ctx.state_dir, now, e, ctx.out)
        raise
    return learn.run(prof, ctx.state_dir, services, now, learn.Options(args.dry_run, args.since, args.limit))


# --- schedule -------------------------------------------------------------------------------------


def _scheduler(prof: profile.Profile, ctx: Context) -> schedule.Scheduler:
    agents = ctx.home / "Library/LaunchAgents"
    return schedule.Scheduler(
        ctx.forge_command, prof.root, ctx.state_dir, agents, ctx.home, ctx.env, ctx.spawn, ctx.machine, ctx.out
    )


def _schedule_table(prof: profile.Profile) -> profile.Schedule:
    if prof.schedule is None:
        raise ProfileError(f"{prof.root / profile.PROFILE_FILE} has no [schedule] table: set label, timezone, learn and scout")
    return prof.schedule


def cmd_schedule_install(args: argparse.Namespace, ctx: Context) -> int:
    prof = profile.load(ctx.profile_dir(args.profile))
    return _scheduler(prof, ctx).install(_schedule_table(prof), args.force)


def cmd_schedule_remove(args: argparse.Namespace, ctx: Context) -> int:
    return _scheduler(profile.load(ctx.profile_dir(args.profile)), ctx).remove(args.force)


def cmd_schedule_status(args: argparse.Namespace, ctx: Context) -> int:
    prof = profile.load(ctx.profile_dir(args.profile))
    return _scheduler(prof, ctx).status(_schedule_table(prof))


# --- inbox ----------------------------------------------------------------------------------------


def _inbox_handlers(prof: profile.Profile, ctx: Context) -> dict[str, inbox.Handler]:
    """The effect of an answer, by the `source` of the item. Each producer of items registers its own."""

    def clock() -> datetime:
        return datetime.now(UTC)

    return {
        learn.SOURCE: learn.handler(prof, ctx.state_dir, ctx.spawn, ctx.env, clock),
        scout.SOURCE: scout.make_handler(_scout_context(prof, ctx)),
    }


def cmd_inbox_list(args: argparse.Namespace, ctx: Context) -> int:
    found = inbox.entries(ctx.state_dir)
    if not found:
        ctx.out(f"The inbox {ctx.show(inbox.directory(ctx.state_dir))} is empty.")
    for entry in found:
        item = entry.item
        when = item.created_at.strftime("%Y-%m-%d %H:%M") if item else "-"
        what = f"{item.kind:<14} {item.title}" if item else f"unreadable: {entry.problem}"
        ctx.out(f"{entry.id}  {entry.state:<8}  {when}  {what}")
    return 0


def cmd_inbox_apply(args: argparse.Namespace, ctx: Context) -> int:
    prof = profile.load(ctx.profile_dir(args.profile))
    result = inbox.apply(ctx.state_dir, args.id, _inbox_handlers(prof, ctx), datetime.now(UTC))
    ctx.out(f"{'ok' if result.ok else 'FAILED'}: {result.message}")
    return 0 if result.ok else 1


# --- guards ---------------------------------------------------------------------------------------


def cmd_guards_report(args: argparse.Namespace, ctx: Context) -> int:
    prof = profile.load(ctx.profile_dir(args.profile))
    zone = prof.outcomes.timezone if prof.outcomes else UTC  # the zone `forge outcomes` reads days in
    since = datetime.combine(args.since, datetime.min.time(), zone) if args.since else None
    report = guards.collect(ctx.state_dir, since)
    for line in guards.as_markdown(report, prof.guards, ctx.show):
        ctx.out(line)
    return 0 if report.sound else 1  # the report is printed either way: exit 1 says a guard crashed or a line was unreadable


# --- init -----------------------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace, ctx: Context) -> int:
    target = ctx.profile_dir(args.profile)
    if target.exists() and any(target.iterdir()):
        raise ProfileError(f"{target} already exists and is not empty; nothing was changed")
    if args.import_claude and not (ctx.homes.claude / "CLAUDE.md").is_file():
        raise ProfileError(f"--import-claude: {ctx.homes.claude / 'CLAUDE.md'} not found; nothing was changed")
    template = importlib.resources.files("agent_forge") / "template"
    with importlib.resources.as_file(template) as source:
        shutil.copytree(source, target, dirs_exist_ok=True)
    if args.import_claude:
        _import_claude(ctx.homes.claude, target, ctx)
    ctx.out(f"Created the profile in {ctx.show(target)}.")
    ctx.out("Next: edit it (version it with git if you like), preview with `forge sync --dry-run`, then run `forge sync`.")
    return 0


def _import_claude(claude_home: Path, target: Path, ctx: Context) -> None:
    instructions = claude_home / "CLAUDE.md"
    if not instructions.is_file():
        raise ProfileError(f"--import-claude: {instructions} not found")
    text = instructions.read_text(encoding="utf-8")
    knowledge = claude_home / "knowledge"
    if knowledge.is_dir():
        shutil.copytree(knowledge, target / "knowledge")
        spellings = [str(knowledge)]
        if knowledge.is_relative_to(ctx.home):
            spellings.append("~/" + str(knowledge.relative_to(ctx.home)))
        for spelling in spellings:
            text = text.replace(spelling, "{profile}/knowledge")
        ctx.out(f"Copied {ctx.show(knowledge)} into the profile; context.md now points at the copy.")
    (target / "context.md").write_text(text, encoding="utf-8")
    ctx.out(f"Imported {ctx.show(instructions)} as context.md.")


# --- sync -----------------------------------------------------------------------------------------


def cmd_sync(args: argparse.Namespace, ctx: Context) -> int:
    prof = profile.load(ctx.profile_dir(args.profile))
    manifest_path = ctx.state_dir / "manifest.json"
    manifest = sync.load_manifest(manifest_path)
    files = sync.plan(harness.desired(prof, ctx.homes, ctx.forge_command), manifest.entries)
    plugin_plan = plugins.plan(prof, set(manifest.plugins), ctx.run, ctx.has_cli)
    settings_plan = omp_settings.plan(prof, manifest.omp_settings, ctx.run, ctx.has_cli)
    _print_plan(files, plugin_plan, settings_plan, ctx)

    if args.dry_run:
        return 0
    owned, owned_plugins = dict(manifest.entries), set(manifest.plugins) - set(plugin_plan.forget)
    owned_settings = dict(manifest.omp_settings)
    backup_dir = ctx.state_dir / "backups" / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    try:
        sync.apply(files, owned, backup_dir, force=args.force)
        for step in plugin_plan.steps:
            plugins.apply(step, ctx.run)
            (owned_plugins.add if step.action == "install" else owned_plugins.discard)(step.key)
        omp_settings.apply(settings_plan, owned_settings, ctx.run, args.force, backup_dir / "omp-settings.json")
    finally:
        sync.save_manifest(manifest_path, sync.Manifest(owned, frozenset(owned_plugins), owned_settings))

    conflicts = len(files.conflicts) + len(settings_plan.conflicts)
    if conflicts and not args.force:
        backups = ctx.show(ctx.state_dir / "backups")
        ctx.out(f"{conflicts} conflict(s) left untouched; review them, then run `forge sync --force` (backups: {backups}).")
        return 1
    if args.force and conflicts:
        ctx.out(f"Replaced {conflicts} conflict(s); previous versions are in {ctx.show(backup_dir)}.")
    ctx.out("In sync.")
    return 0


def _print_plan(
    files: sync.Plan, plugin_plan: plugins.PluginPlan, settings_plan: omp_settings.SettingsPlan, ctx: Context
) -> None:
    settings_changes = settings_plan.pending or settings_plan.conflicts or settings_plan.skipped
    if not (files.pending or files.conflicts or plugin_plan.steps or plugin_plan.skipped or settings_changes):
        ctx.out("Nothing to change.")
        return
    for change in files.pending:
        ctx.out(f"  {change.action:<8} {ctx.show(change.address)}")
    for conflict in files.conflicts:
        ctx.out(f"  conflict {ctx.show(conflict.change.address)}: {conflict.reason}")
    for step in plugin_plan.steps:
        ctx.out(f"  {step.action:<8} plugin {step.plugin_id} ({step.harness})")
    for reason in plugin_plan.skipped:
        ctx.out(f"  skipped  plugins for {reason}")
    for setting in settings_plan.pending:
        ctx.out(f"  {setting.action:<8} {setting.address}")
    for setting_conflict in settings_plan.conflicts:
        ctx.out(f"  conflict {setting_conflict.step.address}: {setting_conflict.reason}")
    if settings_plan.skipped:
        ctx.out(f"  skipped  omp settings: {settings_plan.skipped}")


# --- doctor ---------------------------------------------------------------------------------------

RULES_LINE_BUDGET = 60  # rules.md comes first in every instruction file; past this, the hard rules get lost


def cmd_doctor(args: argparse.Namespace, ctx: Context) -> int:
    prof = profile.load(ctx.profile_dir(args.profile))
    ok = True
    ctx.out(f"profile  {ctx.show(prof.root)}")
    for name, text in (("context.md", prof.context), ("rules.md", prof.rules)):
        ctx.out(f"  {name:<11} {len(text.splitlines()) if text else 0} lines")
    if prof.rules and len(prof.rules.splitlines()) > RULES_LINE_BUDGET:
        warning = f"rules.md is over {RULES_LINE_BUDGET} lines; keep it to hard rules and move background to context.md"
        ctx.out(f"  warning: {warning}")
    ctx.out(f"  skills      {', '.join(s.name for s in prof.skills) or 'none'}")
    ctx.out(f"  omp rules   {', '.join(r.stem for r in prof.omp_rules) or 'none'}")
    ctx.out(f"  omp config  {', '.join(prof.omp_settings) or 'none'}")
    ctx.out(f"  guards      verification={prof.guards.verification} protected={prof.guards.protected}")
    ok &= _print_checklist(prof.root, ctx)
    for status in profile.STATUSES:
        ids = [p.id for p in prof.plugins if p.status == status]
        ctx.out(f"  {status:<11} {', '.join(ids) or 'none'}")

    for name in profile.HARNESSES:
        found = ctx.has_cli(name)
        ok &= found
        ctx.out(f"harness  {name:<6} {'found' if found else 'NOT on PATH'}")

    manifest = sync.load_manifest(ctx.state_dir / "manifest.json")
    files = sync.plan(harness.desired(prof, ctx.homes, ctx.forge_command), manifest.entries)
    plugin_plan = plugins.plan(prof, set(manifest.plugins), ctx.run, ctx.has_cli)
    settings_plan = omp_settings.plan(prof, manifest.omp_settings, ctx.run, ctx.has_cli)
    drift = bool(files.pending or files.conflicts or plugin_plan.steps or settings_plan.pending or settings_plan.conflicts)
    ok &= not drift
    ctx.out("sync     " + ("out of sync; `forge sync --dry-run` shows the changes" if drift else "in sync"))

    if args.repo:
        _print_repo_audit(args.repo.expanduser().resolve(), ctx)
    return 0 if ok else 1


def _print_checklist(root: Path, ctx: Context) -> bool:
    path = root / checklist.FILE
    if not path.is_file():
        ctx.out(f"  {'checklist':<11} none")
        return True
    try:
        items = checklist.load(path)
    except checklist.ChecklistError as e:
        ctx.out(f"  {'checklist':<11} INVALID: {e}")
        return False
    ctx.out(f"  {'checklist':<11} {len(items)} items")
    if dead := [i.id for i in items if not i.has_trigger]:
        ctx.out(f"  warning: no trigger, so it never matches: {', '.join(dead)}")
    return True


def _print_repo_audit(root: Path, ctx: Context) -> None:
    ctx.out(f"repo     {ctx.show(root)}")
    found = repo.audit(root)
    if not found:
        ctx.out("  no instruction files found")
    for item in found:
        loaded = ", ".join(h for h, on in (("omp", item.source.omp), ("claude", item.source.claude)) if on) or "neither harness"
        ctx.out(f"  {item.source.pattern:<26} {len(item.paths):>3} file(s)  loaded by {loaded}")
        if item.source.note:
            ctx.out(f"  {'':<26} {item.source.note}")
