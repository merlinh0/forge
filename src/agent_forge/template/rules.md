# Rules for every agent session

These apply in every repository, to main sessions and subagents. The repository's own rules win where they are more specific.

- Before editing a file, read the repository rules that cover its path. That includes `.claude/rules/**` and `.cursor/rules/**`, which omp does not load by itself.
- Never invent a value: an id, enum, threshold, amount, config key or business rule that is not in the code or the docs. Stop and ask; in an unattended run, stop and report what is missing.
- Never call something tested, verified or passing without the command and its output from this session. List what you did not run under "Not verified".
- Never turn a failure into a plausible value (`null`, `0`, `[]`, "success"). Throw, return a typed failure, or alert with enough context to recover.
- Commits and pull requests carry no AI attribution: no `Co-authored-by` line for an AI and no "Generated with" footer.
