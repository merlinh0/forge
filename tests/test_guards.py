from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_forge import guards
from agent_forge.cli import Context, main

Record = dict[str, object]


def write_log(state: Path, name: str, *records: Record | str) -> None:
    state.mkdir(parents=True, exist_ok=True)
    lines = (r if isinstance(r, str) else json.dumps(r, ensure_ascii=False) for r in records)
    (state / name).write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")


def commit(
    repo: str | None = "acme/shop",
    *,
    mode: str = "observe",
    evidence: tuple[str, ...] = (),
    outcome: str = "committed",
    at: str = "2026-12-05T10:00:00.000Z",
    **extra: object,
) -> Record:
    return {
        "at": at,
        "cwd": "/work/shop",
        "repo": repo,
        "session": "s1",
        "evidence": list(evidence),
        "mode": mode,
        "outcome": outcome,
        "sha": None if outcome == "blocked" else "a" * 40,
        "via": "bash",
        **extra,
    }


def write(
    path: str, path_class: str, *, mode: str = "observe", decision: str = "observed", at: str = "2026-12-05T10:00:00.000Z"
) -> Record:
    return {
        "at": at,
        "mode": mode,
        "session": "s1",
        "cwd": "/work/shop",
        "tool": "edit",
        "path": path,
        "class": path_class,
        "decision": decision,
        "written": decision != "blocked",
    }


@pytest.fixture
def state(home: Path) -> Path:
    return home / ".local/state/forge"


@pytest.fixture(autouse=True)
def profile(ctx: tuple[Context, list[str]]) -> None:
    """`forge guards report` reads the profile for the configured modes and the day zone."""
    assert main(["init"], ctx[0]) == 0


def edit_profile(home: Path, extra: str) -> None:
    toml = home / ".config/forge/profile/forge.toml"
    toml.write_text(toml.read_text() + extra)


def report_lines(ctx: tuple[Context, list[str]], *argv: str) -> tuple[int, str]:
    context, out = ctx
    out.clear()
    code = main(["guards", "report", *argv], context)
    return code, "\n".join(out)


def test_commits_are_counted_per_mode_and_repository(state: Path, ctx: tuple[Context, list[str]]) -> None:
    write_log(
        state,
        guards.VERIFICATION_LOG,
        commit(evidence=("test", "lint")),
        commit(evidence=("review",)),
        commit(optOut="docs only"),  # declared: `Verification: none (docs only)`
        commit(),
        commit(outcome="not-committed"),
        commit(None),
        commit(mode="enforce", outcome="blocked", blocks=1),
        commit(mode="enforce", allowedBy="block-limit"),
        commit(mode="enforce", allowedBy="opt-out", optOut="rename only"),
        commit(mode="enforce", evidence=("test",)),
    )

    code, text = report_lines(ctx)

    assert code == 0
    assert text.splitlines()[:4] == [
        "# Guards report",
        "",
        "Window: everything logged. Configured now: verification=off, protected=off.",
        "",
    ]
    assert (
        "| mode | repo | commits | with evidence | without | declared none | let through after blocks | blocked | no commit |\n"
        "|---|---|---|---|---|---|---|---|---|\n"
        "| observe | (no origin) | 1 | 0 | 1 | 0 | 0 | 0 | 0 |\n"
        "| observe | acme/shop | 4 | 2 | 2 | 1 | 0 | 0 | 1 |\n"
        "| enforce | acme/shop | 3 | 1 | 2 | 1 | 1 | 1 | 0 |\n"
    ) in text
    assert "Evidence on commits: test 2, lint 1, review 1." in text
    assert "No protected write was logged. protected.jsonl does not exist" in text


def test_protected_writes_are_counted_per_mode_and_class(state: Path, home: Path, ctx: tuple[Context, list[str]]) -> None:
    claude, agents = f"{home}/code/shop/CLAUDE.md", "/work/shop/AGENTS.md"
    write_log(
        state,
        guards.PROTECTED_LOG,
        write(claude, "instructions"),
        write(claude, "instructions"),
        write(agents, "instructions"),
        write("/work/shop/.github/workflows/ci.yml", "ci"),
        write(claude, "instructions", mode="enforce", decision="blocked"),
        write(claude, "instructions", mode="enforce", decision="blocked"),
        write(claude, "instructions", mode="enforce", decision="allowed"),
    )

    code, text = report_lines(ctx)

    assert code == 0
    assert (
        "| mode | class | writes | blocked | allowed by FORGE_ALLOW_RULE_EDITS | most written |\n"
        "|---|---|---|---|---|---|\n"
        "| observe | ci | 1 | 0 | 0 | /work/shop/.github/workflows/ci.yml x1 |\n"
        f"| observe | instructions | 3 | 0 | 0 | ~/code/shop/CLAUDE.md x2, {agents} x1 |\n"
        "| enforce | instructions | 3 | 2 | 1 | ~/code/shop/CLAUDE.md x3 |\n"
    ) in text
    assert "No commit was logged. verification.jsonl does not exist" in text


def test_since_is_a_utc_day_and_includes_its_first_instant(state: Path, ctx: tuple[Context, list[str]]) -> None:
    write_log(
        state,
        guards.VERIFICATION_LOG,
        commit(at="2026-12-03T23:59:59.999Z"),
        commit(at="2026-12-04T00:00:00.000Z"),
        commit(at="2026-12-11T09:00:00.000+00:00"),
        commit(at="2026-12-05T01:00:00.000+02:00", evidence=("test",)),  # 2026-12-04 23:00 UTC
    )

    code, text = report_lines(ctx, "--since", "2026-12-04")
    _, everything = report_lines(ctx)

    assert code == 0
    assert "Window: since 2026-12-04 00:00 UTC." in text
    assert "| observe | acme/shop | 3 | 1 | 2 | 0 | 0 | 0 | 0 |" in text
    assert "| observe | acme/shop | 4 | 1 | 3 | 0 | 0 | 0 | 0 |" in everything


def test_since_is_a_day_in_the_outcomes_timezone(home: Path, state: Path, ctx: tuple[Context, list[str]]) -> None:
    edit_profile(home, '\n[outcomes]\naccounts = ["me"]\ntimezone = "Europe/Paris"\n')
    write_log(
        state,
        guards.VERIFICATION_LOG,
        commit(at="2026-06-30T21:59:59.999Z"),  # 23:59:59 in Paris, summer time (UTC+2)
        commit(at="2026-06-30T22:00:00.000Z"),  # midnight in Paris
        commit(at="2026-12-03T22:59:59.999Z"),  # 23:59:59 in Paris, winter time (UTC+1)
        commit(at="2026-12-03T23:00:00.000Z"),  # midnight in Paris
    )

    _, winter = report_lines(ctx, "--since", "2026-12-04")
    _, summer = report_lines(ctx, "--since", "2026-07-01")

    assert "Window: since 2026-12-04 00:00 Europe/Paris." in winter
    assert "| observe | acme/shop | 1 | 0 | 1 | 0 | 0 | 0 | 0 |" in winter
    assert "Window: since 2026-07-01 00:00 Europe/Paris." in summer
    assert "| observe | acme/shop | 3 | 0 | 3 | 0 | 0 | 0 | 0 |" in summer


def test_the_configured_modes_head_the_report(home: Path, ctx: tuple[Context, list[str]]) -> None:
    edit_profile(home, '\n[guards]\nverification = "observe"\nprotected = "enforce"\n')

    _, text = report_lines(ctx)

    assert "Configured now: verification=observe, protected=enforce." in text


def test_a_missing_profile_is_an_error_not_an_empty_report(home: Path, ctx: tuple[Context, list[str]]) -> None:
    (home / ".config/forge/profile/forge.toml").unlink()

    code, text = report_lines(ctx)

    assert code == 2
    assert "Guards report" not in text


def test_no_logs_is_said_and_is_not_a_failure(ctx: tuple[Context, list[str]]) -> None:
    code, text = report_lines(ctx)

    assert code == 0
    assert (
        "No commit was logged. verification.jsonl does not exist: the guard is off, or no commit ran since it was turned on."
        in text
    )
    assert "No protected write was logged. protected.jsonl does not exist" in text


def test_an_empty_log_is_not_a_missing_one(state: Path, ctx: tuple[Context, list[str]]) -> None:
    write_log(state, guards.VERIFICATION_LOG)

    _, text = report_lines(ctx)

    assert "No commit was logged.\n" in text  # the file exists: the guard ran, and saw no commit


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("{not json", "not JSON"),
        ("[1, 2]", "not a JSON object"),
        (json.dumps({"mode": "observe"}), "at must be a string"),
        (json.dumps({**commit(), "at": "yesterday"}), "at is not an ISO 8601 time: 'yesterday'"),
        (json.dumps({**commit(), "at": "2026-12-05T10:00:00"}), "at has no time zone"),
        (json.dumps({**commit(), "evidence": "test"}), "evidence must be a list of strings"),
        (json.dumps({**commit(), "evidence": [1]}), "evidence must be a list of strings"),
        (json.dumps({**commit(), "repo": 3}), "repo must be a string, got 3"),
        (json.dumps({k: v for k, v in commit().items() if k != "outcome"}), "outcome must be a string, got None"),
    ],
)
def test_an_unreadable_line_is_listed_with_its_place_and_fails_the_exit_code(
    state: Path, ctx: tuple[Context, list[str]], line: str, message: str
) -> None:
    write_log(state, guards.VERIFICATION_LOG, commit(evidence=("test",)), line, commit())

    code, text = report_lines(ctx)

    assert code == 1
    assert f"- verification.jsonl:2: {message}" in text
    assert "| observe | acme/shop | 2 | 1 | 1 | 0 | 0 | 0 | 0 |" in text  # the readable lines are still counted


def test_unreadable_protected_lines_and_old_ones_are_listed_too(state: Path, ctx: tuple[Context, list[str]]) -> None:
    write_log(
        state,
        guards.PROTECTED_LOG,
        {
            **write("/a/CLAUDE.md", "instructions", at="2026-01-01T00:00:00.000Z"),
            "class": None,
        },  # before --since, still unreadable
        write("/a/CLAUDE.md", "instructions"),
    )

    code, text = report_lines(ctx, "--since", "2026-12-01")

    assert code == 1
    assert "- protected.jsonl:1: class must be a string, got None" in text
    assert "| observe | instructions | 1 | 0 | 0 | /a/CLAUDE.md x1 |" in text


def test_a_line_with_a_unicode_line_separator_stays_one_line(state: Path, ctx: tuple[Context, list[str]]) -> None:
    # JSON.stringify leaves U+2028 inside a string; str.splitlines() would cut the record there.
    write_log(state, guards.PROTECTED_LOG, write("/work/odd\u2028dir/CLAUDE.md", "instructions"))

    code, text = report_lines(ctx)

    assert code == 0
    assert "| observe | instructions | 1 | 0 | 0 | /work/odd\u2028dir/CLAUDE.md x1 |" in text


def test_a_guard_that_crashed_is_reported_and_fails_the_exit_code(state: Path, ctx: tuple[Context, list[str]]) -> None:
    crash: Record = {"at": "2026-12-05T10:00:00.000Z", "mode": "observe", "phase": "tool_call", "error": "boom"}
    write_log(state, guards.VERIFICATION_LOG, commit(evidence=("test",)), crash, crash)
    write_log(state, guards.PROTECTED_LOG, {**crash, "mode": "enforce", "phase": "tool_result", "error": "bad"})

    code, text = report_lines(ctx)

    assert code == 1
    assert "## Guard errors" in text
    assert "- 2x verification.jsonl (observe, tool_call): boom" in text
    assert "- 1x protected.jsonl (enforce, tool_result): bad" in text
    assert "| observe | acme/shop | 1 | 1 | 0 | 0 | 0 | 0 | 0 |" in text  # a crash line is not a commit


def test_since_must_be_a_calendar_day(ctx: tuple[Context, list[str]]) -> None:
    context, _ = ctx
    for bad in ("yesterday", "2026-13-01", "2026-12-4"):
        with pytest.raises(SystemExit) as stopped:
            main(["guards", "report", "--since", bad], context)
        assert stopped.value.code == 2


def test_collect_returns_what_it_read(state: Path) -> None:
    write_log(state, guards.VERIFICATION_LOG, commit(evidence=("test",), optOut="x"))

    report = guards.collect(state, datetime(2026, 12, 5, tzinfo=UTC))

    (found,) = report.commits
    assert (found.repo, found.mode, found.evidence, found.outcome, found.opted_out) == (
        "acme/shop",
        "observe",
        ("test",),
        "committed",
        True,
    )
    assert report.missing == (guards.PROTECTED_LOG,) and report.sound
