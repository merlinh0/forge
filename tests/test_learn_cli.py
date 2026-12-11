"""`forge learn` and `forge inbox apply` from the command line, over the fake GitHub of test_outcomes and real git."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from conftest import FORGE, FakeHarnesses, write_profile
from test_outcomes import World, numbered

from agent_forge import bench, inbox, outcomes
from agent_forge.cli import Context, main
from agent_forge.outcomes import Done

LABEL = {
    "category": "code-defect",
    "visible_in_diff": True,
    "defect": "The handler starts the audit write without awaiting it.",
    "location": ["app/route.ts: POST"],
    "trigger": "Any call on a serverless runtime.",
    "severity": "medium",
    "match": "The finding must say the write is fire-and-forget. Not counting: a remark about the catch.",
}
RULE = {
    "id": "await-the-audit-write",
    "title": "A write started in a handler is awaited before the response",
    "trigger": {"paths": ["**/route.ts"]},
    "check": "Every promise a request handler starts is awaited before it returns.",
    "enforcement": "prose",
}
LEARN = (
    '[learn]\nmodel = "m-label"\nmax_cost = 5\noverlap_days = 2\nmin_occurrences = 2\nweekday = "mon"\nsuite = "review"\n'
    'arm = "triggered-v2"\ncases = "bench/review/cases.json"\nrender = "echo rendered > rendered.txt"\n'
    'setup = "git -C {clone} log -1 --format=%B {sha} > ../change.diff && git -C {clone} diff {sha}^1 {sha} >> ../change.diff"\n'
    'judge = "test -f {case} && cat ../verdict.txt; exit $(cat ../exit.txt)"\n'
)
SUITE = (
    'model = "m-review"\nmax_cost = 2.0\ntimeout = 60\nrepeats = 1\n[[arm]]\nname = "bare"\n[[arm]]\nname = "triggered-v2"\n'
    'omp_args = ["--skill", "x"]\n[[task]]\nname = "t"\nfixture = "tasks/t"\nprompt = "Review this pull request."\n'
    'check = "true"\n'
)


class GhWorld(World):
    """The fake GitHub of test_outcomes, which also serves a PR's description."""

    def api(self, args: list[str], token: str) -> Done:
        if found := re.fullmatch(r"repos/(\S+)/pulls/(\d+)", args[0]):
            return Done(0, json.dumps({"title": f"PR {found[2]}", "body": f"Description of PR {found[2]} in {found[1]}."}), "")
        return super().api(args, token)

    def run_anything(self, argv: Sequence[str], env: Mapping[str, str], timeout: float) -> Done:
        """git and gh as the world has them; `sh` (the render command) for real."""
        if argv[0] in ("git", "gh"):
            return self.spawn(argv, env, timeout)
        done = subprocess.run(list(argv), env=dict(env), capture_output=True, text=True, check=False)
        return Done(done.returncode, done.stdout, done.stderr)


class FakeOmp:
    """omp for `forge learn`: answers the tool-less questions, and plays the review whose verdict the profile's judge prints."""

    def __init__(self, caught: bool = False) -> None:
        self.caught = caught
        self.asked: list[str] = []

    def __call__(self, argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> tuple[int, str]:
        if Path(argv[0]).name != "omp":
            return bench.run_process(argv, cwd, env, timeout)
        sessions = Path(argv[argv.index("--session-dir") + 1])
        usage = {"input": 1, "output": 1, "cost": {"total": 0.25}}
        line = {"type": "message", "id": "a1", "message": {"role": "assistant", "usage": usage}}
        (sessions / "main.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")
        if "--no-tools" in argv:  # a question: what did it ask?
            prompt = argv[-1]
            self.asked.append("label" if prompt.startswith("You label one defect") else "rule")
            return 0, json.dumps(LABEL if self.asked[-1] == "label" else RULE)
        assert argv[argv.index("--model") + 1] == "m-review" and "--skill" in argv  # the suite's model, the adopted arm
        (cwd.parent / "verdict.txt").write_text(json.dumps({"caught": self.caught, "finding": None, "findings": 2}) + "\n")
        (cwd.parent / "exit.txt").write_text("0" if self.caught else "1")
        return 0, "reviewed"


def history(world: World) -> tuple[str, str]:
    """acme/app: PR 2 adds a route, PR 3 fixes one of its lines. Both are the profile's accounts', merged in January."""
    app = world.repo("acme/app")
    world.commit(app, "chore: base", {"README.md": "docs\n"})
    feat = world.commit(app, "feat: audit log", {"app/route.ts": numbered("r")})
    fix = world.commit(app, "fix: await the audit write", {"app/route.ts": numbered("r", {3: "r3-fixed"})})
    world.pull("me", "acme/app", 2, "feat: audit log", "2026-01-13T09:00:00Z", feat)
    world.pull("me", "acme/app", 3, "fix: await the audit write", "2026-01-14T09:00:00Z", fix)
    return feat, fix


def setup(tmp_path: Path, learn: str | None = LEARN) -> tuple[GhWorld, Context, list[str], FakeOmp]:
    (tmp_path / "world").mkdir()
    (tmp_path / "home").mkdir()
    world, home = GhWorld(tmp_path / "world"), tmp_path / "home"
    clones = json.dumps([str(world.root / "dev/*/*")])
    toml = f'version = 1\n[outcomes]\naccounts = ["me"]\nclones = {clones}\ntimezone = "Europe/Paris"\n' + (learn or "")
    files = {
        "forge.toml": toml,
        "bench/review.toml": SUITE,
        "bench/tasks/t/x.txt": "x",
        "bench/review/cases.json": "[]\n",
        "checklist.yml": "version: 1\nitems: []\n",
    }
    write_profile(home / ".config/forge/profile", files)
    lines: list[str] = []
    omp = FakeOmp()
    fake = FakeHarnesses()
    ctx = Context(
        world.env, home, fake.run, fake.has_cli, lines.append, FORGE,
        spawn=world.run_anything, sleep=world.sleeps.append, process=omp,
    )  # fmt: skip
    return world, ctx, lines, omp


def alerts(ctx: Context) -> list[inbox.Item]:
    return [e.item for e in inbox.entries(ctx.state_dir) if e.item is not None and e.item.kind == "alert"]


def test_forge_learn_needs_a_learn_table_and_says_what_is_missing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, ctx, _, _ = setup(tmp_path, learn=None)

    assert main(["learn", "--dry-run", "--since", "2026-01-12"], ctx) == 2
    assert "needs both an [outcomes] and a [learn] table" in capsys.readouterr().err
    assert not ctx.state_dir.exists()  # a dry run only says

    assert main(["learn", "--since", "2026-01-12"], ctx) == 2  # the nightly job: nobody reads its log
    (alert,) = alerts(ctx)
    assert (
        alert.title.startswith("forge learn did not run on 20") and "needs both an [outcomes] and a [learn] table" in alert.body
    )


def test_a_profile_that_does_not_load_is_an_alert_too(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, ctx, _, _ = setup(tmp_path)
    (ctx.home / ".config/forge/profile/forge.toml").write_text("version = 1\n[learn\n", encoding="utf-8")

    assert main(["learn", "--since", "2026-01-12"], ctx) == 2

    (alert,) = alerts(ctx)
    assert "forge.toml" in alert.body and "ProfileError" in alert.body and "forge: error" in capsys.readouterr().err


def test_the_first_run_cannot_guess_where_to_start(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world, ctx, _, omp = setup(tmp_path)
    history(world)

    assert main(["learn"], ctx) == 2

    assert "no bookmark yet" in capsys.readouterr().err and omp.asked == []
    (alert,) = alerts(ctx)  # the nightly job has no first run to take its starting day from: someone has to be told
    assert alert.title.startswith("forge learn did not run on 20") and "no bookmark yet" in alert.body


def test_a_dry_run_reads_the_real_outcomes_and_changes_nothing(tmp_path: Path) -> None:
    world, ctx, lines, omp = setup(tmp_path)
    history(world)

    assert main(["learn", "--dry-run", "--since", "2026-01-12"], ctx) == 0

    out = "\n".join(lines)
    assert "forge learn (dry run): window 2026-01-12 to " in out and "acme/app#3  fix: await the audit write" in out
    assert "introduced by #2 (100% of the lines): would label it" in out and "1 fix(es) to work on" in out
    assert omp.asked == [] and not (ctx.state_dir / "learn").exists() and not (ctx.state_dir / "inbox").exists()


def test_a_run_learns_from_a_fix_and_the_answers_change_the_profile(tmp_path: Path) -> None:
    world, ctx, lines, omp = setup(tmp_path)
    feat, _ = history(world)

    assert main(["learn", "--since", "2026-01-12"], ctx) == 0

    assert omp.asked == ["label", "rule"]  # the review that missed it was replayed between the two
    found = {e.item.kind: e.item for e in inbox.entries(ctx.state_dir) if e.item is not None}
    assert sorted(found) == ["eval-case", "report"]
    card = found["eval-case"]
    assert (
        card.title == "Eval case app-2-3: the review missed it" and "Description of PR" not in card.body
    )  # the label is the model's
    assert "Replay of `triggered-v2` on #2" in card.body
    assert "Spend $0.75 of $5.00" in found["report"].body  # label, review (its judge cost nothing here) and rule, $0.25 each
    replay = next((ctx.state_dir / "learn/replays/app-2-3").glob("001-*/check.log"))
    assert '"caught": false' in replay.read_text(encoding="utf-8")

    (inbox.directory(ctx.state_dir) / f"{card.id}.answer").write_text("approve\n", encoding="utf-8")
    lines.clear()
    assert main(["inbox", "apply", card.id], ctx) == 0

    assert lines == ["ok: case app-2-3 added as held-out to cases.json; suites rendered"]
    profile = ctx.home / ".config/forge/profile"
    (case,) = json.loads((profile / "bench/review/cases.json").read_text(encoding="utf-8"))
    assert (case["id"], case["split"], case["repo"]) == ("app-2-3", "held-out", "acme/app")
    assert case["intro"] == {"pr": 2, "sha": feat, "lines": 10} and case["fix"]["pr"] == 3
    assert case["clone"] == str(world.root / "dev/acme/app") and case["label"]["severity"] == "medium"
    assert (profile / "rendered.txt").read_text(encoding="utf-8") == "rendered\n"  # the render command ran in the profile


def test_the_next_nightly_run_needs_no_arguments_and_learns_nothing_twice(tmp_path: Path) -> None:
    world, ctx, _, omp = setup(tmp_path)
    history(world)
    assert main(["learn", "--since", "2026-01-12"], ctx) == 0
    asked = list(omp.asked)

    assert main(["learn"], ctx) == 0  # the bookmark is there now

    assert omp.asked == asked  # no model was asked again
    kinds = [e.item.kind for e in inbox.entries(ctx.state_dir) if e.item is not None]
    assert kinds.count("eval-case") == 1 and kinds.count("report") >= 1  # one proposal, however many nights


def test_a_missing_suite_or_arm_stops_before_any_money_is_spent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world, ctx, _, omp = setup(tmp_path, learn=LEARN.replace('arm = "triggered-v2"', 'arm = "triggered-v9"'))
    history(world)

    assert main(["learn", "--since", "2026-01-12"], ctx) == 2

    assert "has no arm 'triggered-v9'; it has bare, triggered-v2" in capsys.readouterr().err
    (alert,) = alerts(ctx)  # the suite is read before any call is made, and a bad config is told about, not only logged
    assert "has no arm 'triggered-v9'" in alert.body and omp.asked == []
    assert not (ctx.state_dir / "learn").exists()  # no run, no record


def test_the_unavailable_source_of_a_real_run_is_an_alert(tmp_path: Path) -> None:
    world, ctx, lines, omp = setup(tmp_path)
    history(world)
    world.failures = [Done(1, "", "gh: Bad credentials (HTTP 401)")] * 10  # every gh api call fails

    assert main(["learn", "--since", "2026-01-12"], ctx) == 1

    (alert,) = [e.item for e in inbox.entries(ctx.state_dir) if e.item is not None and e.item.kind == "alert"]
    assert "HTTP 401" in alert.body and omp.asked == [] and outcomes.OutcomesError.__name__  # the error reached the card
    assert any(line.startswith("alert: forge learn: a source was unavailable") for line in lines)
