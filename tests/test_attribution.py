from __future__ import annotations

import json
from pathlib import Path
from typing import NotRequired, TypedDict

import pytest

from agent_forge.attribution import BLOCK, claude_pre_tool_use, violation


class Case(TypedDict):
    name: str
    command: str
    files: NotRequired[dict[str, str]]
    blocked: bool


# Shared with tests/ts/forge-attribution.test.ts: both implementations must agree on every case.
CASES: list[Case] = json.loads((Path(__file__).parent / "attribution-cases.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_shared_cases(case: Case, tmp_path: Path) -> None:
    for name, text in case.get("files", {}).items():
        (tmp_path / name).write_text(text, encoding="utf-8")

    reason = violation(case["command"], tmp_path)

    assert (reason is not None) == case["blocked"]
    if reason:
        assert reason.startswith("Blocked by forge: this commit or pull request carries AI attribution")


def payload(command: str, tool: str = "Bash", cwd: str = "/tmp") -> str:
    return json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": {"command": command}, "cwd": cwd})


def test_claude_hook_blocks_with_exit_code_2_and_a_reason() -> None:
    code, message = claude_pre_tool_use(payload('git commit -m "x\n\nCo-authored-by: Claude <noreply@anthropic.com>"'))

    assert code == BLOCK == 2
    assert "Co-authored-by: Claude" in message
    assert '("Co-authored-by: Claude <noreply@anthropic.com>")' in message


def test_claude_hook_lets_everything_else_through() -> None:
    assert claude_pre_tool_use(payload("git commit -m 'fix: y'")) == (0, "")
    assert claude_pre_tool_use(payload("Co-authored-by: Claude", tool="Write")) == (0, "")


def test_claude_hook_reports_a_broken_payload_without_blocking() -> None:
    assert claude_pre_tool_use("{nope")[0] == 1
    assert claude_pre_tool_use("[]")[0] == 1
