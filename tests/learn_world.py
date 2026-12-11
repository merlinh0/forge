"""A fake world for `forge learn`: scripted models, replay and `forge outcomes`, over a real profile and state."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

from conftest import write_profile

from agent_forge import inbox, learn, outcomes, profile
from agent_forge.learn_model import Ask, Material, OmpAsk, Replayed, Reply

ZONE = ZoneInfo("Europe/Paris")
NOW = datetime(2026, 12, 11, 1, 30, tzinfo=UTC)  # Friday, 02:30 in Paris
BOTH = ("approve", "reject")
DIFF = (
    "diff --git a/app/route.ts b/app/route.ts\n--- a/app/route.ts\n+++ b/app/route.ts\n"
    "@@ -1,2 +1,3 @@\n a\n+  saveAuditLog(req)\n b\n"
)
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
    "trigger": {"paths": ["**/route.ts"], "diff": [r"saveAuditLog\("]},
    "check": "Every promise a request handler starts is awaited, or handed to a waitUntil, before it returns.",
    "enforcement": "prose",
}
CHECKLIST = (
    "version: 1\nitems:\n  - id: existing-rule\n    title: An existing rule\n    trigger:\n      paths: ['**/x.ts']\n"
    "    check: Verify it.\n    evidence: [acme/app#1]\n    enforcement: prose\n"
)
CASES = [{"id": "old-1-2", "kind": "bug", "split": "held-out", "repo": "acme/app"}]


def reply(data: object) -> str:
    return json.dumps(data)


def label(**change: object) -> str:
    return reply({**LABEL, **change})


def rule(**change: object) -> str:
    return reply({**RULE, **change})


def pull(number: int, repo: str = "acme/app", merged: str = "2026-12-10T09:00:00Z") -> outcomes.Pull:
    when = datetime.fromisoformat(merged)
    return outcomes.Pull(repo, number, f"fix: bug {number}", when, f"{number:040x}", 4, 2, "me")


def attribution(status: outcomes.Status = "ok", intro: int = 7, detail: str | None = None) -> outcomes.Attribution:
    if status != "ok":
        return outcomes.Attribution(status, detail=detail)
    introduced = outcomes.Intro(intro, f"feat: {intro}", datetime(2026, 12, 1, 10, tzinfo=UTC), "me", f"{intro + 5000:040x}")
    return outcomes.Attribution("ok", commit="c" * 40, share=0.8, ranges=2, intro=introduced)


def report(
    *fixes: tuple[outcomes.Pull, outcomes.Attribution], since: date = date(2026, 12, 8), until: date = date(2026, 12, 11)
) -> outcomes.Report:
    pulls = tuple(p for p, _ in fixes)
    return outcomes.Report(since, until, ZONE, ("me",), pulls, {p.id: a for p, a in fixes})


Outcome = str | tuple[str, float] | Exception


class ScriptedOmp:
    """omp for `OmpAsk`: each call gets the next scripted (exit code, reply, USD spent) and leaves a transcript with its cost."""

    def __init__(self, *calls: tuple[int, str, float]) -> None:
        self.calls = list(calls)
        self.argvs: list[list[str]] = []

    def __call__(self, argv: Sequence[str], cwd: Path, env: Mapping[str, str], timeout: float) -> tuple[int, str]:
        self.argvs.append(list(argv))
        code, text, cost = self.calls.pop(0)
        sessions = Path(argv[argv.index("--session-dir") + 1])
        usage = {"input": 1, "output": 1, "cost": {"total": cost}}
        line = {"type": "message", "id": f"a{len(self.argvs)}", "message": {"role": "assistant", "usage": usage}}
        (sessions / "main.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")
        return code, text

    def kinds(self) -> list[str]:
        """What each call asked, from the start of its prompt."""
        starts = {"You label one defect": "label", "A code review of the pull request": "rule", "Two review rules": "compare"}
        return [next(kind for start, kind in starts.items() if argv[-1].startswith(start)) for argv in self.argvs]

    def caps(self) -> list[float]:
        """The --max-cost each call was given: what was left of the run's budget."""
        return [float(argv[argv.index("--max-cost") + 1]) for argv in self.argvs]


@dataclass
class World:
    """The services a run reads, scripted. `asks` and `replays` map a fix's key to the outcomes of its successive calls."""

    root: Path
    report: outcomes.Report | None = None
    down: str | None = None  # an OutcomesError for `collect`
    asks: dict[tuple[str, str], list[Outcome]] = field(default_factory=dict[tuple[str, str], list[Outcome]])
    replays: dict[str, list[Replayed | Exception]] = field(default_factory=dict[str, list[Replayed | Exception]])
    gather_fails: dict[str, Exception] = field(default_factory=dict[str, Exception])
    render_code: int = 0
    cost: float = 0.3
    replay_cap: float = 2.0
    windows: list[tuple[date, date]] = field(default_factory=list[tuple[date, date]])
    prompts: list[tuple[str, str, float]] = field(default_factory=list[tuple[str, str, float]])  # kind, key, cap
    replayed: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])  # case id, sha
    spawned: list[list[str]] = field(default_factory=list[list[str]])
    logs: list[str] = field(default_factory=list[str])
    gathered: list[str] = field(default_factory=list[str])
    omp: ScriptedOmp | None = None  # when set, the models are asked through the real OmpAsk, with omp played by this
    omp_ask: OmpAsk | None = field(default=None, init=False)

    @property
    def state(self) -> Path:
        return self.root / "state"

    # --- the services ---

    def collect(self, first: date, last: date) -> outcomes.Report:
        self.windows.append((first, last))
        if self.down is not None:
            raise outcomes.OutcomesError(self.down)
        assert self.report is not None
        return self.report

    def gather(self, fix: outcomes.Pull, intro: outcomes.Intro, clone: Path) -> Material:
        key = f"{fix.repo}#{fix.number}"
        self.gathered.append(key)
        if key in self.gather_fails:
            raise self.gather_fails[key]
        return Material(fix.title, "", "fix diff", intro.title, "", DIFF, 6)

    def asker(self) -> Ask:
        if self.omp is None:
            return self.ask
        if self.omp_ask is None:  # one for the whole world: its calls are numbered across the runs, as the transcripts are kept
            self.omp_ask = OmpAsk("m-label", self.root / "calls", {}, self.omp)
        return self.omp_ask

    def ask(self, prompt: str, purpose: str, cap: float) -> Reply:
        kind, key = purpose.split(" ", 1)
        self.prompts.append((kind, key, cap))
        outcome = self.asks[(kind, key)].pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        text, cost = (outcome, self.cost) if isinstance(outcome, str) else outcome
        return Reply(text, cost)

    def replay(self, case: Mapping[str, object], clone: Path, sha: str) -> Replayed:
        key = f"{case['repo']}#{cast(dict[str, object], case['fix'])['pr']}"
        self.replayed.append((str(case["id"]), sha))
        outcome = self.replays[key].pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def spawn(self, argv: Sequence[str], env: Mapping[str, str], timeout: float) -> outcomes.Done:
        self.spawned.append(list(argv))
        return outcomes.Done(self.render_code, "", "render failed: boom" if self.render_code else "")

    def services(self) -> learn.Services:
        home = self.root / "home"
        return learn.Services(
            collect=self.collect,
            clone_of=lambda repo: home / "clones" / repo.replace("/", "__"),
            gather=self.gather,
            ask=self.asker(),
            replay=self.replay,
            replay_cap=self.replay_cap,
            spawn=self.spawn,
            env={},
            home=home,
            log=self.logs.append,
        )

    # --- the profile ---

    def profile(self, learn_extra: str = "", checklist: str | None = CHECKLIST, cases: bool = True) -> profile.Profile:
        toml = (
            'version = 1\n[outcomes]\naccounts = ["me"]\ntimezone = "Europe/Paris"\n[learn]\nmodel = "m-label"\nmax_cost = 5\n'
            'overlap_days = 2\nmin_occurrences = 2\nweekday = "mon"\nsuite = "review"\narm = "triggered-v2"\n'
            'cases = "bench/review/cases.json"\nrender = "render-suites"\nsetup = "true {clone} {sha}"\njudge = "judge {case}"\n'
        )
        files = {"forge.toml": toml.replace("[learn]\n", "[learn]\n" + learn_extra)}
        if checklist is not None:
            files["checklist.yml"] = checklist
        if cases:
            files["bench/review/cases.json"] = json.dumps(CASES, indent=1, ensure_ascii=False) + "\n"
        return profile.load(write_profile(self.root / "profile", files))

    def run(self, now: datetime = NOW, since: date | None = None, limit: int | None = None, dry_run: bool = False) -> int:
        prof = self.profile() if not (self.root / "profile").exists() else profile.load(self.root / "profile")
        return learn.run(prof, self.state, self.services(), now, learn.Options(dry_run, since, limit))

    # --- what a run left ---

    def items(self) -> dict[str, inbox.Item]:
        return {e.item.id: e.item for e in inbox.entries(self.state) if e.item is not None}

    def of(self, kind: str) -> list[inbox.Item]:
        return [i for i in self.items().values() if i.kind == kind]

    def ledger(self) -> learn.Ledger:
        return learn.Ledger.load(self.state / "learn" / "ledger.jsonl")

    def status(self, key: str, step: str) -> str | None:
        found = self.ledger().step(key, step)
        return None if found is None else found.status


def fix_ok(number: int = 7, intro: int = 3, repo: str = "acme/app") -> tuple[outcomes.Pull, outcomes.Attribution]:
    return pull(number, repo), attribution("ok", intro)


def missed(cost: float = 0.4) -> Replayed:
    return Replayed(False, cost, None, "/runs/1")


def caught(cost: float = 0.4) -> Replayed:
    return Replayed(True, cost, "the write is not awaited", "/runs/1")
