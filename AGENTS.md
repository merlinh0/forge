# forge: notes for coding agents

What forge is and how it is used: [README.md](README.md). This file covers working on the code.

## Layout

| Path | What it holds |
|---|---|
| `src/agent_forge/profile.py` | Loads and validates a profile (`forge.toml`, `context.md`, `rules.md`, `skills/`, `rules/`). |
| `src/agent_forge/harness.py` | What a profile becomes in each harness (omp `~/.omp/agent`, Claude Code `~/.claude`), plus the core layer. |
| `src/agent_forge/sync.py` | Plan then apply, with an ownership manifest: forge only changes or deletes what it wrote; anything else is a conflict. |
| `src/agent_forge/plugins.py`, `omp_settings.py` | Plugins and omp settings, changed only through the harness's own CLI (`omp plugin`, `claude plugin`, `omp config`). |
| `src/agent_forge/bench.py`, `bench_template/` | `forge bench`: tasks × arms, costs read from omp transcripts, named quality checks. |
| `src/agent_forge/scout.py` | `forge scout`: new omp models since the last run, benched against a role's model, proposed through the inbox; the approval's held-out run. |
| `src/agent_forge/outcomes.py` | `forge outcomes`: merged PRs, fix share and reverts per week and repo, and the PR that introduced each fix (git blame, never in a shallow clone). |
| `src/agent_forge/checklist.py` | `checklist.yml` (review rules as data) and `forge checklist match`: the items whose trigger matches a diff, with no model. |
| `src/agent_forge/learn.py`, `learn_state.py`, `learn_model.py` | `forge learn`: the run (delivery contract in README, `Learn`), what it keeps between runs (ledger, bookmark, run record, lock), and the model, GitHub and bench adapters behind its seams. The inbox handler that applies an answer is in `learn.py`. |
| `src/agent_forge/schedule.py` | `forge schedule`: the launchd plists of `learn` and `scout`, owned through sync's plan and apply with a manifest of their own. |
| `src/agent_forge/inbox.py` | The inbox contract with agent-bridge: items forge proposes or reports, the bot's answers, `forge inbox apply` dispatching to a handler per producer. |
| `src/agent_forge/core/` | The layer every profile gets: skills `preflight` and `learn`, omp extensions (repository rules, AI-attribution guard), omp rules. |
| `src/agent_forge/template/` | What `forge init` writes. |
| `install.sh` | The one-line installer. |
| `tests/`, `tests/ts/` | Python tests (hermetic: every home, state and profile directory is injected), and Node tests for the omp extensions. |

## Gate

Run all of it after your last edit:

```sh
uv run --no-sync ruff format src tests && uv run --no-sync ruff check src tests
uv run --no-sync pyright
uv run --no-sync pytest -q
node --test tests/ts/*.test.ts
```

CI runs the same on Ubuntu and macOS, Python 3.11 and 3.13. A macOS job is sometimes cancelled by the runner, not by a failure: rerun the failed jobs before investigating.

## Conventions

- No runtime dependencies. Pyright is strict.
- Never touch the real home in tests or while developing: no `forge sync` against `~`, no edit of `~/.config/forge/profile`, unless the user asks.
- Comments say why, not what. Docstrings are one line unless a contract needs more.
- User-visible behaviour changes update README.md in the same commit.
- Commits carry no AI attribution (the core layer blocks it).
