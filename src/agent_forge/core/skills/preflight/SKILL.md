---
name: preflight
description: Review your own change before pushing or opening a pull request, the way Cursor Bugbot, CodeRabbit or an AI reviewer will, and fix what they would flag. Use before every push or `gh pr create`, and when asked to anticipate the review, pre-review a branch, or make a change clean before its PR.
---

# Preflight

Goal: the first automated review of the pull request finds nothing High or Medium. Run every step, in order. The repository's own rules and tools win over this skill.

## 1. Scope

- `git fetch`. The base is the repository's integration branch (its docs or `origin/HEAD`), or the parent branch of a stacked PR.
- Read `git diff --stat <base>...HEAD` and `git status --short`. If the change is far bigger than its intent, the base is wrong or the branch is polluted: fix that first.
- Over ~400 changed lines, or more than one concern: stop and propose a split. Review findings per PR climb steeply with size.

## 2. Repository gate

- Find what CI runs on a pull request: `.github/workflows/*`, `lefthook.yml` and the scripts those call (`package.json`, `Makefile`, `pyproject.toml`). Don't guess.
- Run the same lint, type, test and build commands locally. Scope them to the affected packages when the repository supports it (for example `turbo --filter`).
- Fix anything red before reviewing.
- If the base branch is already red, confirm it in a separate checkout of the base. Report it; don't hide it.

## 3. The repository's own reviewers

- If the repository ships a local review, run it on this diff before anything else. Examples: an `ai-review --diff <base>` command, or a `/ship`, `pr-review` or `bugbot` skill.
- Collect the rules the bots review against:
  - `.cursor/BUGBOT.md` (Cursor Bugbot's instructions);
  - `.coderabbit.yaml`;
  - `.github/copilot-instructions.md`;
  - `AGENTS.md` and `CLAUDE.md`;
  - every `.claude/rules/**` file whose `paths` match a changed file;
  - the ADRs those files cite.

## 4. Fresh-context review

Start a reviewer subagent that has not seen your reasoning: the `task` tool in omp, the Task tool in Claude Code. Give it:

- the base and the diff command;
- the rule files from step 3;
- the checklist below.

Ask it for findings, each with:

- a severity (High, Medium or Low);
- `file:line`;
- the failure scenario (input → wrong outcome);
- the fix.

Nothing it cannot point to in the diff.

Checklist, in the order these classes produce real findings:

1. **Sibling-path parity.** The most frequent finding is a new path that skips a guard its sibling applies. For each new entry point, writer or query, open the existing path that does the same operation. Compare:
   - validation and normalisation;
   - permission and tenant checks;
   - soft-delete filter;
   - side effects, audit and error mapping.
2. **Unhappy paths.** Failure, retry, timeout, partial success, rollback, empty input, a second concurrent run. What do the user and the data see in each case?
3. **Failure turned into a plausible value.**
   - A `catch` that returns `null`, `0`, `[]` or success.
   - `.catch(() => {})`.
   - A fallback to a default or to another tenant's config.
   - A cached, watermarked or "done" result that was partial or failed.
4. **Data-shape assumptions.**
   - `null` vs absent vs empty.
   - External ids assumed unique.
   - A `limit` or page loop that silently truncates.
   - Units, currency and time zone.
   - Enum values not read from their source.
5. **Concurrency and idempotency.**
   - Read-modify-write without an atomic update.
   - Sending before persisting the dedup key.
   - Retries that repeat side effects.
   - A lock that expires before the work does.
6. **Security.**
   - Authorization inside each handler.
   - Exact public routes.
   - Parameterised queries.
   - No secrets or personal data in logs.
7. **Consistency inside the diff.**
   - Copied logic that drifted.
   - Comments, docs or prompts that still describe the old behaviour.
   - Tests that would pass if the logic were deleted.
8. **The repository rules and ADRs** from step 3.

## 5. Triage and fix

- Classify each finding from the code, not from the reviewer's confidence:
  - **confirmed**;
  - **intended** (cite the decision);
  - **false positive** (cite the evidence: `file:line`, a query, the docs).
- **Confirmed findings:**
  - Fix the class, not the line. Search the diff and its sibling paths for every instance of the same pattern.
  - Add a test that fails without the fix.
- Repeat steps 2 and 4 on the new diff until no High or Medium finding remains.
- After 3 rounds, stop and report what is still open.

## 6. Report

End with:

- **Verdict:** ready, or not ready.
- **Gate:** each command run and its result.
- **Findings:** severity, `file:line`, and status: fixed in `<sha>`, refuted (with the evidence), or open.
- **Not verified:** what you did not run.

When asked for the PR body, write it last, from the final diff, in the repository's template. Never:

- push, open the pull request or merge unless the user asked;
- weaken a test, a lint rule or CI config to get green;
- add AI attribution.
