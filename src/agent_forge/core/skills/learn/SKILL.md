---
name: learn
description: Turn a review finding, a bug or a correction into a guard that stops the whole class of mistake next time (a lint rule, a test, an omp TTSR rule or a checklist line), with proof that it fires. Use after fixing a Bugbot, AI-review or human review finding, after a fix PR, or when the user says "learn from this", "never again" or "remember this".
---

# Learn

A lesson written as prose changes nothing; a guard that fires does. Turn one finding into the cheapest guard that catches its whole class automatically.

## 1. Name the class

- Read the finding and its fix, then write one sentence naming the class of mistake, not the case.
  - Good: "a new write path skipped the soft-delete filter its sibling applies".
  - Bad: "listDeals missed deletedAt".
- If the finding was wrong, stop here. Answer it in the review thread with the evidence. A refuted finding gets no rule.
- Look for an existing home for the class before adding anything:
  - the forge profile (`forge doctor` prints its path): its `rules/`, its `rules.md`, and the findings notes in its `knowledge/`;
  - the repository's linter config, `.claude/rules/` and ADRs.

  If the class already has a home, strengthen that entry. A second copy needs a written reason.

## 2. Pick the guard

Take the first guard in this list that can catch the class:

| Guard | When it fits | Where it goes |
|---|---|---|
| Lint rule, type or schema | The mistake has a syntactic shape and the repository has a linter | The repository, in its own PR |
| Test | The behaviour can be pinned with a fixture from the real case | The repository, in the fix PR |
| omp TTSR rule (`condition` or `astCondition`) | A shape visible while the code is written, across repositories | `<profile>/rules/<name>.md` |
| Judged TTSR rule (`question`) | A semantic check on the code just written | `<profile>/rules/<name>.md` |
| Checklist or rules line | It needs design context (sibling paths, delivery contract, state machine) | The profile's `rules.md` (keep it short) or the preflight checklist |

Repository guards come first because they protect every contributor, not only your agents. Ask before editing files that define "green" (lint, test or CI config).

## 3. Write a TTSR rule

```markdown
---
description: One line, the rule itself.
astCondition:
  - "$P.catch(() => {})"
condition: "\\bas\\s+unknown\\s+as\\b"
scope: "tool:edit(*.{ts,tsx}), tool:write(*.{ts,tsx})"
---
What is wrong, why it breaks in production, and what to write instead. Keep it to a few lines.
```

- `astCondition` takes ast-grep patterns and sees the finished file. `condition` takes a regex and sees the text as it streams.
- Keep triggers narrow. A false positive interrupts the model every time it matches.
- No real customer, partner or person names in rules or fixtures.

Prove the rule before installing it. Both commands must give the expected result, and the output goes in your report:

```sh
omp ttsr test --rule <profile>/rules/<name>.md --source tool --tool write --path src/x.ts '<the bad code>'  # must trigger
omp ttsr test --rule <profile>/rules/<name>.md --source tool --tool write --path src/x.ts '<the fixed code>' # must not
```

## 4. Install and report

1. Record the lesson in the profile's findings notes: the class, the example (PR link), the guard (file), and the date.
2. Run `forge sync`, then `forge doctor`.
3. Report:
   - the class;
   - the guard and where it lives;
   - the proof commands with their output;
   - what remains unguarded and why.
