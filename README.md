# forge

Your agent setup, written once and applied everywhere. forge keeps one **profile**: instructions, hard rules, skills, rules and plugins. It installs that profile into [omp](https://github.com/can1357/oh-my-pi) and [Claude Code](https://code.claude.com) at the user level, so every session gets it, whatever directory it starts in and whichever model it runs.

```sh
curl -LsSf https://raw.githubusercontent.com/merlinh0/forge/main/install.sh | sh
```

The installer installs uv if needed and the `forge` command. It then creates a profile, starting from `~/.claude/CLAUDE.md` when you have one, and applies it. With an imported `CLAUDE.md`, the original goes to forge's backups. Add `sh -s -- --all` to also install the rest of the setup forge was built with:

- [agent-bridge](https://github.com/merlinh0/agent-bridge) (`--bridge`): parallel agents in Tern, driven from Claude or from Telegram.
- Local transcription of Telegram voice notes (`--voice`, Homebrew).

By hand:

```sh
uv tool install git+https://github.com/merlinh0/forge
forge init                  # or: forge init --import-claude
forge sync --dry-run        # preview
forge sync
forge doctor --repo .       # what each harness loads in this repository
```

## Why

- **Harnesses don't share configuration.** omp never reads `~/.claude/` and Claude Code never reads `~/.omp/`. A rule written for one harness is missing from the other.
- **Where omp puts an instruction file changes its cost.** omp caches `RULES.md` with the start of the system prompt but places `AGENTS.md` after the cached part, so every new session pays to cache `AGENTS.md` again. Task subagents also drop `AGENTS.md`. forge puts everything in `RULES.md`.
- **Repository rules are not loaded uniformly.** For example, omp does not load `.claude/rules/**`. `forge doctor --repo` shows these gaps.
- **Plugins arrive one by one.** forge records each plugin's status (`trial` → `adopted` → `retired`) and the evidence behind it, so the setup changes on measurements instead of impressions.

## The profile

```
~/.config/forge/profile/        (or $FORGE_PROFILE, or --profile)
  forge.toml                    plugins, owned Claude settings, owned omp settings and guard modes
  context.md                    long background
  rules.md                      short hard rules, placed before the background
  checklist.yml                 review rules with triggers, read by `forge checklist match` (not installed anywhere)
  skills/<name>/SKILL.md        skills
  rules/<name>.md               omp rules: rulebook entries or TTSR triggers
```

`{profile}` inside `context.md` or `rules.md` expands to the profile's absolute path, so the text can point at files stored next to it (for example a `knowledge/` directory).

The profile is a plain local directory: installing forge needs no repository of your own. Put it under git only if you want history or the same setup on several machines.

Where each part goes:

| Profile | omp (`~/.omp/agent`) | Claude Code (`~/.claude`) |
|---|---|---|
| `rules.md` + `context.md` | `RULES.md`, rules first (every session, subagents included) | `CLAUDE.md`, rules first |
| `skills/<name>` | `skills/<name>` (symlink) | `skills/<name>` (symlink) |
| `rules/<name>.md` | `rules/<name>.md` (symlink) | not used (omp rule format) |
| `[[plugin]]` | `omp plugin install` | `claude plugin install` |
| `[claude.settings]` | | top-level keys of `settings.json` |
| `[omp.settings]` | settings in `config.yml`, through `omp config` | |
| `[guards]` | `extensions/forge-guards.json` (generated: the modes, read by the guard extensions) | |

### omp settings

`[omp.settings]` sets omp's global settings. omp keeps them in YAML, so forge goes through `omp config` instead of editing the file. Each key is an omp setting key (`omp config list` shows them); quote dotted keys, because TOML reads `task.eager = …` as a table named `task`.

- A string, number, boolean or array: forge owns the whole setting.
- A table: forge owns only the entries it lists in that record setting, merged into the record you already have. Your other entries stay.

For example, to route subagents by kind:

```toml
[omp.settings]
modelRoles = { fast = "anthropic/claude-haiku-4-5", balanced = "anthropic/claude-sonnet-4-6", frontier = "anthropic/claude-opus-5-5" }
"task.agentModelOverrides" = { scout = "@fast", task = "@balanced", reviewer = "@frontier" }
"task.agentMcp" = { scout = "none" }
"task.enableEffort" = true
```

A setting removed from the profile goes back to omp's default (an entry leaves its record) if it still holds what forge wrote. When `omp` is not on PATH, `forge sync` skips the settings and keeps track of the ones it owns.

## Built in

Every profile also gets forge's own layer. A profile skill with the same name replaces a built-in skill.

- **`preflight` skill (omp and Claude Code).** Before a push or a pull request, it reviews your change the way Cursor Bugbot, CodeRabbit or an AI reviewer will, and fixes what they would flag. In order:
  1. Scope the diff and propose a split when it is too big.
  2. Run the gate CI runs.
  3. Run the repository's own local reviewer.
  4. Review in a fresh context, with the repository's rules and a checklist of the classes that produce most real findings.
  5. Fix each confirmed finding with a test, and loop until no High or Medium finding remains.
- **`learn` skill (omp and Claude Code).** It turns one review finding into a guard against its whole class: a lint rule or test in the repository, an omp TTSR rule in your profile, or a checklist line. It proves each rule with `omp ttsr test` before installing it.
- **Repository rules for omp.** omp does not load `.claude/rules/**`. The `forge-repo-rules` extension fills the gap. When a session reads or writes a file matching a rule's `paths`, the extension serves that rule's full text, once per session. Rules without `paths` are listed in a one-time index instead of being inlined, because some repositories carry 100 KB of them.
- **TTSR rules for omp.** These interrupt the model while it writes the mistake:
  - `no-swallowed-errors`: `.catch(() => {})` and empty `catch` blocks;
  - `no-double-cast`: `as unknown as`.

  A profile rule with the same name replaces a built-in rule.
- **No AI attribution.** A `git commit` or `gh pr create|edit` whose message carries `Co-authored-by: <an AI>` or a "Generated with …" footer is refused, and the agent retries without it. omp enforces this with the `forge-attribution` extension, Claude Code with a `PreToolUse` hook (`forge hook claude-pre-tool-use`). The two share one pattern file and one set of test cases. Each word of the command is read as a paragraph of its own, so a trailer in a second `-m`, in `--message=…`, in `--trailer "…"` or in a one-line `--body "…"` is caught; message files passed with `-F`, `--file` or `--body-file` are checked too. In omp, an `eval` cell that commits with the `commit` helper is checked through its string literals. A commit made by a script, or by omp's own commit tool, is not covered.
- **Verification stamp for omp (opt-in).** The `forge-verification` extension logs, for each commit, whether the agent verified its change first (ran tests, lint or type-check, ran `forge checklist match`, read the review or verify skill). In `enforce` mode it refuses a commit with no verification at all. See [Guards](#guards).
- **Protected checks for omp (opt-in).** The `forge-protected` extension watches writes to the files that judge a change: your profile, what forge installs, `CLAUDE.md`, `AGENTS.md`, `.claude/**`, CI workflows, lint and test config. It logs them in `observe` mode and blocks them in `enforce` mode unless the brief opts in. See [Guards](#guards).

## Safety

forge only changes what it owns.

- **Ownership manifest.** `~/.local/state/forge/manifest.json` records the digest of every file, link, JSON key and omp setting forge wrote.
- **Conflicts are left alone.** A path or omp setting that already exists and wasn't written by forge, or that changed since forge wrote it, is reported as a conflict and not touched. `forge sync --force` replaces it, after copying the previous version into `~/.local/state/forge/backups/<timestamp>/` (replaced omp settings go to `omp-settings.json` there).
- **Removals are scoped.** A file removed from the profile is deleted only if it still holds what forge wrote. A plugin is uninstalled only if forge installed it. An omp setting is reset only if it still holds what forge wrote.
- **Writes are atomic and fail closed.** Each write goes to a temporary file that then replaces the target. An invalid `settings.json` stops the run instead of being overwritten.
- **Plugins go through each harness's own plugin manager.** forge never copies plugin files itself.

## Commands

| Command | |
|---|---|
| `forge init [--import-claude]` | Creates a profile from the starter template. `--import-claude` starts from `~/.claude/CLAUDE.md` and `~/.claude/knowledge`. |
| `forge sync [--dry-run] [--force]` | Installs the profile into every harness. |
| `forge doctor [--repo PATH]` | Checks the profile (`checklist.yml` included), the harness CLIs and drift, and exits 1 when they are out of sync. `--repo` lists the repository's instruction files and which harness loads each one. |
| `forge checklist match (--diff FILE \| --base REF) [--repo OWNER/NAME] [--format md\|json]` | Prints the checklist items whose trigger matches a change (below). |
| `forge bench init \| run \| report` | Measures what a tool changes before you adopt it (below). |
| `forge scout [--dry-run]` | Weekly: benches the models omp gained since the last run against a role's model, and proposes a role change in the inbox (below). |
| `forge outcomes [--since DAY] [--until DAY] [--format md\|json]` | Reports how often merged PRs needed a fix, and which PR introduced each fixed bug (below). |
| `forge learn [--dry-run] [--since DAY] [--limit N]` | Turns each new merged fix into an eval case, and what reviews keep missing into checklist proposals; nightly, through the inbox (below). |
| `forge schedule install \| remove \| status` | Runs `forge learn` and `forge scout` as launchd jobs at the times of `[schedule]` (below). |
| `forge inbox list \| apply ID` | The items forge proposes or reports (`forge learn`, `forge scout`), and the effect of the answer to one (below). |
| `forge guards report [--since DAY]` | Counts what the guard extensions logged, per mode: commits with and without verification evidence per repository, and writes to protected files per class (below). |

## Bench

A plugin's own benchmark measures it on its author's tasks. `forge bench` measures it on yours, with your model and your setup, so you can decide `trial` → `adopted` from data.

```sh
forge bench init                  # bench/ in the profile: a starter suite and a fixture task
forge bench run --dry-run         # the runs, and the spending cap they add up to
forge bench run                   # run them; results go to bench/results/<time>.jsonl
forge bench report                # compare arms again later, or combine result files
forge bench run --suite review    # another suite: bench/review.toml, results in bench/results/review/
forge bench run --model provider/id[:thinking]   # every arm on this model instead of the suite's; the results record it
```

`bench/bench.toml` has three parts (a profile can hold more suites, `bench/<name>.toml`, chosen with `--suite <name>` on `run` and `report`; each keeps its own results, so `report` never mixes them):

- **The model**, with a spending cap and a time limit per run. Every arm uses the same model.
- **Arms.** Each arm is a set of omp flags and environment variables. The first arm is the baseline. A tool gets an arm made of the baseline's flags plus the tool: `--skill <dir>` for a skill, `-e <file>` for an extension, `env` for a CLI wrapper.
- **Tasks.** Each task has a fixture directory, or a `repo` and `ref` exported from git. It also has a prompt, an optional `setup` command run before the agent (dependencies), and a `check` command that exits 0 when the task is solved. The most telling tasks are your own past bugs: start at the fix commit's parent, and let the check run the test written with the fix, which the agent never sees. To measure an AI reviewer's catch, start at the commit it reviewed, hand the agent that diff, and check with the test written for the reviewer's finding.
- **Checks** (optional). Named commands, such as your repository's lint or rule scans, that measure the quality of a solution beside whether it works: `checks = { lint = "...", rules = "..." }`. They see the start commit in `$FORGE_BENCH_START`, and the agent's change staged in the index.

Each run starts from a fresh copy of the task: its own git repository, its own session directory, the same model. forge records:

- whether the check passed, and each named check;
- cost and tokens, read from the session transcripts, subagents and side calls included;
- wall time;
- lines changed.

Runs are interleaved across arms, so a slow provider hits every arm alike. Results are appended run by run, so an interrupted bench keeps what finished. Each run's work copy is deleted once its checks are done (its logs and transcripts stay); `--keep-work` keeps it. The report shows medians per arm and deltas against the baseline; a run omp could not start (a bad flag, a missing path) is left out and listed. With a few runs per arm the deltas are noisy: trust a difference only when it holds across repeats and tasks. When a tool earns its place, set its `status` to `adopted` and point `evidence` at the results file.

## Model scout

`forge scout` answers "is the model omp just added better for my role?" with the suites, not with the release notes. It runs weekly (a schedule is yours to set) and never changes omp.

1. **Catalog.** `omp models --json` lists the chat models omp can call (providers without credentials are absent). A model is a *candidate* when it is not in `~/.local/state/forge/scout/seen.json`. The first run only records the catalog there: nothing is new yet. A candidate is marked seen once its runs finished and were judged; one cut off by the budget, or whose runs omp could not start, stays a candidate and is tried again next run.
2. **Runs.** Up to `max_models` candidates, plus the role's current model when its latest results for that suite and arm are incomplete, run `forge bench run --suite <suite> --arm <arm> --model <m>` in this process. A candidate runs at the role's thinking level when omp offers that level for it, else at omp's default. A run starts only while the spend so far plus the suite's per-run cap fits `max_cost` (USD, for the whole run). The spend so far is omp's and the judge's: the calls the suite's check makes are kept in `<run dir>/judge` and counted once that run is done. A judge call cannot be capped ahead, so the last run's judge, and the requests omp finishes past its own cap, can take the total a little over `max_cost`; the report says what was spent.
3. **Compare.** `report_command` prints a markdown table with the columns `arm`, `bugs caught`, `clean controls`, `cost`, `$ per caught` (the review suite's `report.py` does); forge appends each model's results file and reads the arm's row. A candidate at least as good on recall and with a strictly lower cost per caught bug, or more clean controls, becomes a `model-role` inbox item with both rows and a caveat that the tune suite is small.
4. **Approval.** Approve runs `heldout_command` (`{model}` is the candidate) detached, since a held-out suite outlasts the bot's 600 s limit, and posts its output as a `report` with the edit that would adopt it: set `modelRoles.<role>` in `forge.toml`, then `forge sync`. Reject records the decision.

Every run posts one `report` item (also when nothing is new); a run that fails posts an `alert` and exits 2, and a run whose report says a candidate could not be judged exits 1. Nothing is marked seen for a model that has no verdict, so a model omp cannot start is tried again every run: it takes one of the `max_models` places and makes the run exit 1, until omp can start it or you add its selector to `models` in `seen.json` (`{"version": 1, "models": [...]}`). A run holds `scout/lock` in the state directory from start to end: a second one (a manual run beside the weekly job) stops at once with an `alert` and exit 2, instead of paying for the same baseline and candidates twice. `forge scout --dry-run` lists the candidates and what would run, writes and calls nothing, and takes no lock.

```toml
[scout]
role = "balanced"                  # modelRoles entry to compare against
suite = "review-tune"              # the tune suite only; the held-out suite stays for approval
arm = "bare"
max_models = 2                     # candidates per run
max_cost = 30.0                    # USD per run, all models together
report_command = ["python3", "~/.config/forge/profile/bench/review/report.py", "--suite", "review-tune"]
heldout_command = ["sh", "-c", "forge bench run --suite review --arm bare --model {model} && python3 ~/.config/forge/profile/bench/review/report.py --suite review"]
heldout_timeout = 7200             # seconds
```

Every value is required: forge has no default for what scout may spend or run.

## Outcomes

`forge outcomes` measures what happens after merge. For the GitHub accounts in `[outcomes]` it reads their merged pull requests and reports, per ISO week and per repository: PRs merged, fixes (title starts with `fix`) and their share, reverts (title starts with `revert`), and for each fix the earlier PR that introduced the bug.

```toml
[outcomes]
accounts = ["merlin-naboo", "merlinh0"]  # GitHub logins, each logged in to gh (`gh auth login`)
clones = ["~/code/*"]                    # optional: clones to reuse, paths or globs, matched to their repository by `origin`
timezone = "Europe/Paris"                # optional, default UTC: where days and ISO weeks begin
```

```sh
forge outcomes                                                        # the last eight ISO weeks, as markdown tables
forge outcomes --since 2026-01-01 --until 2026-12-10 --format json    # every fix, with its introducing PR
```

`--since` and `--until` are days in `timezone`, both included. `--until` defaults to today, `--since` to the Monday seven weeks before `--until`'s week.

In JSON each fix's `introduced_by` also carries `merge_commit`: where the introducing PR sits on the base branch, as GitHub names it (`null` when it does not).

A fix is attributed with the method of the review eval: `git blame` at the fix's first parent over the lines the fix changed or deleted (tests, docs, lock and data files left out; a renamed file counts only the lines that changed in it, read under its old name). Each blamed commit is placed in the PR that brought it into the repository: the earliest merged PR of the repository that contains it. forge reads that from the search when the commit is the merge commit of a PR of the window, and otherwise asks GitHub once per commit, whatever the number of fixes that blame it (about 700 calls for a year of three accounts; the REST limit is 5,000 an hour per account). Lines are counted per PR, not per commit, so a PR merged with a merge commit owns its lines as one whatever its number of commits; a commit no PR brought in is a direct push and counts for itself. The PR that owns most of the lines is the introducing PR. Plain blame, not `--first-parent`: that credits the merge that carried a line into the branch, which on a branch fed by release merges and back-merges is the release, not the PR that wrote it. Each fix gets a status:

| Status | Meaning |
|---|---|
| `ok` | The introducing PR is one of the accounts'. |
| `intro-other-author` | It is someone else's. |
| `intro-direct-push` | The suspect commit came from no merged PR of the repository. A fork also sees the PRs of the repository it was forked from, numbered there; they are not counted. |
| `no-old-lines` | The fix only adds lines, or only touches tests, docs, lock and data files. |
| `no-clone`, `commit-missing`, `blame-empty`, `lookup-failed` | Not attributed: no clone could be had, the clone lacks the fix's commit (even after a fetch, or the fetch failed: the reason carries git's error), git could not blame the lines, GitHub could not say which PR brought in one of the commits the fix changed (one is enough: it could belong to the PR that owns most of the lines). |
| `diff-mismatch` | Not attributed: the fix's merge commit is only part of its PR. A rebase merge leaves a PR's commits on the branch one by one and GitHub names the last, so reading that commit alone would read a fraction of the fix. forge compares the lines the commit changes with the PR's `additions` and `deletions` (renames followed, binary files uncounted); the reason carries both pairs. A merge commit holds its PR whole and is not compared. |

A fix that could not be attributed is a gap, never a zero: the report lists its repository with the reason and the exit code is 1; the report is still printed. Any other failure stops the run with GitHub's status and body, after a transient error (a 5xx, a timeout, a rate limit) was retried three times.

forge reuses a clone from `clones` when its `origin` is the repository, and otherwise keeps a bare clone in `~/.local/state/forge/outcomes/repos/`. A shallow clone is never blamed in: git blames every line older than its boundary on the boundary commit. forge passes over it, takes the next clone listed or its own full clone, and says which in the report's notes (`## Notes`, or `notes` in JSON). It fetches a clone only when a fix's commit is missing, as the account that merged there; if the fetch fails, only the fixes whose commit is still missing are `commit-missing`, and the others are blamed. The search is cut into half-month queries so that none reaches GitHub's 1000-result cap, and the run fails if one would.

## Guards

Two omp extensions watch the two places where an agent can weaken its own work: committing without checking, and editing the files that judge the change. Each has a mode in `forge.toml`:

```toml
[guards]
verification = "observe"   # off (the default), observe or enforce
protected = "observe"
```

| Mode | What the extension does |
|---|---|
| `off` | Nothing. |
| `observe` | Never blocks. Appends a line to a log in `~/.local/state/forge/` for each commit or protected write. `protected` also tells the agent, once per file and session, that the file is a protected check. |
| `enforce` | Blocks the call, with a reason that tells the agent what to do. |

`forge sync` writes the modes, the profile's path and omp's agent directory to `~/.omp/agent/extensions/forge-guards.json`; a session started after it uses them. An extension that cannot read that file fails to load, and omp says so: it never falls back to a mode nobody chose. `forge doctor` shows the configured modes, and drift when they differ from the installed file.

`forge guards report [--since DAY]` counts what the logs hold, so you can decide when to enforce: per mode, the commits with and without verification evidence per repository, and the writes to protected files per class with the most-written paths. `--since` is the first day of the window, read in the `[outcomes]` timezone (UTC without one); the window runs to now. A log that does not exist is reported as such ("no commit was logged"), never as a clean zero. A log line it cannot read, or a guard that crashed and logged why, is listed and makes the exit code 1; the report is still printed. The profile must load: the report shows the modes it configures.

A guard never lets its own bug block your work: an error inside it is logged (`{at, mode, phase, error}`, counted by the report), and the tool call goes on. A log that cannot be written is reported to omp's log and the call goes on too.

The guards stop a slip, not an agent set on avoiding them: it can still write a file through a script, or switch an extension off with `omp config`. They run only in omp, not in Claude Code.

### Verification stamp

`forge-verification` keeps, per agent session, the evidence that the agent verified its change, and writes one line to `verification.jsonl` for each commit: `{at, cwd, repo, session, evidence, mode, outcome, sha, via}`.

- **Evidence** is any of: `review` or `verify`, the skill of that name read (`skill://review`, or its `SKILL.md`); `checklist`, `forge checklist match` run; and `test`, `lint` or `typecheck`, a command that succeeded (pytest, jest, vitest, `node --test`, `npm|pnpm|yarn|bun test`, `cargo test`, `go test`, `make test`, ruff, eslint, biome, tsc, pyright, mypy and more). A run that failed counts for nothing, and so does one omp moved to the background and left running: its result came back before the tests finished. The skills and the commands are data in `forge-verification.json`. A check chained with `&&` before the commit counts too (`pytest && git commit -m x`): the commit only runs if it passed.
- **A commit** is a `git commit` in a bash command (also `git -C dir commit`, after `cd dir &&`, inside `bash -c`; not `--dry-run` or `--help`), or a call of the eval `commit` helper (`d.commit(...)`). omp's own instructions steer agents to that helper, and a guard that read only bash would miss those commits.
- `outcome` is `committed` when HEAD moved during the call, `not-committed` when it did not (a refused hook, nothing to commit), and `unknown` when forge cannot tell (not a repository, or the command went to the background). `sha` is HEAD after a commit. `repo` is the `owner/name` of `origin`, `null` when there is none. `via` is `bash` or `eval`.
- **`enforce`** blocks a commit with no evidence. A commit goes through when its message says `Verification: none (<reason>)` (in `-m`, a heredoc or a `-F` file; an empty reason does not count), and after 2 blocks in a session so that an agent never gets stuck. That 2 is `maxBlocksPerSession` in `forge-verification.json`: it is a design choice, not a measurement. The log line says why a commit went through (`allowedBy`: `opt-out` or `block-limit`).

Evidence is per agent session: a test run by a subagent does not count for the agent that commits, and an edit after the test run does not take the evidence back. A commit made by a script or by `omp commit` is not seen, and one made from a directory the command line changes in a way forge does not read (a variable, `pushd`, a subshell that ends before the commit) is missed or recorded under the wrong directory.

### Protected checks

`forge-protected` guards these files, by class (`forge-protected.json`, data, first match names the class):

| Class | Files |
|---|---|
| `checklist`, `bench`, `profile` | the profile's `checklist.yml`, its `bench/**`, and the rest of the profile (any other `checklist.yml` is `checklist` too) |
| `omp-agent` | what forge installs into omp: `RULES.md`, `rules/**`, `skills/**`, `extensions/forge-*` |
| `instructions` | `CLAUDE.md`, `AGENTS.md`, `.claude/**`, `.cursor/rules/**`, `.omp/AGENTS.md`, `.omp/RULES.md`, `.omp/rules/**` |
| `ci` | `.github/workflows/**` |
| `lint-test-config` | `eslint.config.*`, `.eslintrc*`, `ruff.toml`, `jest.config.*`, `vitest.config.*`, `tsconfig*.json`, `conftest.py` |

`pyproject.toml` is **not** protected. `[tool.ruff]` is a table inside it, and a write cannot be told apart per table; dependencies change in the same file all the time. Protecting the file would block those changes, so the whole file is excluded.

- A write is seen in the `edit` (every mode, `MV` and `REM` included), `write`, `ast_edit` and `apply_patch` tools. In bash it is **best effort**: a redirection (`>`, `>>`, `&>`), `tee`, `sed -i` and `perl -i`, `mv`, `rm`, `cp`, `ln`, `touch`, `truncate`, `dd of=`, `git rm` and `git mv`. A file written by a script, an interpreter or an eval cell is not seen.
- Paths are resolved before they are matched: `..`, symlinks (a link to a rule file is the rule file) and files that do not exist yet. Names are matched without regard to case.
- **`observe`** writes `{at, mode, session, cwd, tool, path, class, decision, written}` per path to `protected.jsonl` (`written` is what the tool reported), and tells the agent, once per file and session, that the file is a protected check and to say in its reply that it changed it and why.
- **`enforce`** blocks the write unless omp was started with `FORGE_ALLOW_RULE_EDITS=1` (exactly that value: the brief opts in); the reason tells the agent to ask for it. The variable is read once, when omp starts, so a command the agent runs cannot opt itself in by exporting it.

## Review checklist

`checklist.yml` in the profile keeps review rules as data. Each item says when it applies and what to verify, so a reviewer reads the few items that match a change instead of every rule you own. forge matches with plain code: no model decides which item applies.

```yaml
version: 1
items:
  - id: paginate-or-flag-truncation        # kebab-case, unique
    title: Every limit paginates or flags truncation
    trigger:                               # an item with no paths and no diff never matches
      paths: ["**/route.ts", "**/cron/**"] # globs on the changed files
      diff: ['\.limit\(', 'LIMIT \d+']     # Python regexes, each searched in every added line
      repos: ["acme/shop"]                 # optional: only in these repositories (owner/name)
    check: Every .limit() paginates to the end, or reads limit+1 and flags the truncation.
    evidence: ["acme/shop#465"]            # at least one pull request or incident behind it
    enforcement: prose                     # prose | lint | test | hook: where it is enforced today
    guard: no-unbounded-limit              # optional: the lint rule, test or hook
```

An item applies when any glob matches a changed file or any regex matches an added line, and the repository is listed when `repos` is. In a glob, `*` and `?` stay inside one path segment, a whole `**` segment spans directories, and `{a,b}`, `[abc]` and `[!abc]` work (a class never matches `/`; `[id]` is a character class, so a Next.js directory `[id]` is written `\[id\]`, in single quotes). A glob without `/` matches the file name at any depth (`*.sql`); one with `/` matches the whole path from the repository root (`packages/*/src/**`). A regex sees one added line at a time, never removed or unchanged lines.

```sh
forge checklist match --base origin/main                 # this repository's changes since it left origin/main
gh pr diff 123 | forge checklist match --diff - --repo acme/shop
forge checklist match --diff change.diff --format json   # for scripts
```

- `--base REF` reads the changes since the branch left `REF` (`git merge-base`): commits, uncommitted edits to tracked files, and untracked files (binary or over 1 MB: their path only).
- `--diff FILE` reads a git-style unified diff, `-` for stdin. It is read as bytes: a byte that is not UTF-8 is replaced instead of stopping the read, and only a line feed (or CR LF) ends a line, so a lone CR stays inside its line. A line counts only where the format has it (`rename to` and `copy to` in the header after `diff --git`, `@@` right after `+++` or another hunk), so a commit message before the diff, or between the patches of a `git format-patch` mailbox, is ignored whatever it says. A name that git quotes (non-ASCII, a quote, a tab) is unquoted, also in the `diff --git` line of a binary, empty or mode-only file; a quoted name that git cannot have written is an error.
- Without `--repo`, forge reads `owner/name` from the `origin` remote. When it is unknown, items restricted by `repos` are kept and marked as such.
- A diff with no changed file is an error, so a wrong base or an unreadable diff never looks like "nothing matches".

forge has no dependencies, so it reads a small subset of YAML itself: block mappings and sequences, plain, `'single'` and `"double"` quoted values, `[a, b]` lists (over several lines too), `|` and `>` blocks, and comments. Anything else, such as anchors, tags, `{a: b}` mappings, tabs or a quoted string spanning lines, is refused with its line number instead of guessed at. Write regexes in single quotes: in double quotes `\.` is not a valid YAML escape. A plain value may hold `: `, which strict YAML parsers reject; quote such values if another tool reads the file. `forge doctor` loads the file and reports an invalid one, and items that can never match.

## Learn

`forge learn` is the outer loop. Every merged fix is evidence about a review that did not catch a bug: it becomes an eval case, and when reviews keep missing the same kind of defect, a proposal for a checklist item. It never adopts anything: it writes [inbox](#inbox) items, and the owner's answer, by button, is what appends a case or a rule.

```toml
[learn]
model = "anthropic/claude-opus-5-5:medium"   # labels each fix and drafts rules: omp --model, thinking level after the colon
max_cost = 8.0                               # USD per run, every paid step together (required)
overlap_days = 3                             # days before the bookmark that a window reaches back, so late attributions are seen
min_occurrences = 2                          # fixes behind a candidate rule before it is proposed
weekday = "mon"                              # the report of that day also carries the outcomes of the last 8 ISO weeks
suite = "review"                             # bench/review.toml: the replay's model, spending cap, time limit and arms
arm = "triggered-v2"                         # the adopted review arm, replayed on each introducing PR
cases = "bench/review/cases.json"            # an approved eval case is appended here (relative to the profile)
render = "python3 ~/.config/forge/profile/bench/review/build.py suites"  # optional: run in the profile after the cases file changes
setup = "git -C {clone} log -1 --format=%B {sha} > ../change.diff && git -C {clone} diff {sha}^1 {sha} >> ../change.diff && git init -q && git remote add origin https://bench.invalid/{repo}.git"
judge = "python3 ~/.config/forge/profile/bench/review/judge.py {case}"
```

forge keeps no default for any number here: each is a decision, and `[outcomes]` must exist too (accounts, clones, time zone). `forge learn --dry-run` checks the whole configuration (the suite and the arm load) and prints what a run would do, with no model call and nothing written.

**What a run does**, in this order:

1. **Source.** `forge outcomes` over the days from the bookmark minus `overlap_days` to today (the time zone of `[outcomes]`). The first run has no bookmark: `forge learn --since YYYY-MM-DD` names the day it starts from, and every run reads from that day until a window settles. A source that fails is an `alert` item, never "no fixes": `forge outcomes` itself failing, a fix that could not be attributed (`no-clone`, `commit-missing`, `blame-empty`, `lookup-failed`, `diff-mismatch`), or a GitHub read of a pull request that failed. The bookmark stays put. A fix that stays unattributable therefore holds it, and the window grows each night until the cause is fixed (`forge outcomes` says why); to give up on it, remove `<state>/learn/bookmark.json` and run `forge learn --since DAY`.
2. **Key.** A fix is `<owner/repo>#<fix PR>`. The ledger, `<state>/learn/ledger.jsonl`, records each step's result (and its cost, a failed attempt's too) before the next step begins. A rerun resumes from it and repeats no step it holds as done, so a crash costs at most the step in flight. A torn last line, which is what a crash mid-write leaves, is cut off and reported; any other unreadable line stops the run.
3. **Steps** for a fix whose introducing PR is one of the accounts' (`ok` in `forge outcomes`; another author's, a direct push and a fix that only adds lines are skipped, with that reason):
   1. A model labels the defect (`model`): its category (`code-defect`, `spec-change`, `misattributed` or `external`), whether the introducing diff shows it, and the fields of an eval case: defect, location, trigger, severity and what a finding must say to count.
   2. The fix stops here unless it is a code defect visible in the introducing diff (the reason is recorded).
   3. The adopted review arm is replayed on the introducing PR as the review suite runs it (`forge bench` internals, a synthetic task, the suite's model, spending cap and time limit), and the judge grades the review. A review that stopped at its spending cap or time limit, or a judge that gave no verdict, is a failed step, not a miss.
   4. An `eval-case` item: approve appends the case to `cases` with `split` `held-out` and runs `render`.
   5. When the review missed it, a model drafts a checklist rule (trigger and check, as in [Review checklist](#review-checklist)). forge loads it as a checklist item and runs its trigger on the introducing diff: a rule that would not have fired is a failed step. A rule the checklist already has is skipped. The rule waits as a pending candidate. When one repeats, by the same id or because the model judges a new draft the same rule as a pending one, in at least `min_occurrences` fixes, one `checklist-item` item cites all those fixes. Approve appends it to `checklist.yml` after `checklist.load` validates the result, and marks the cited cases `tune`: they shaped the rule, so they stop being held-out evidence (a case approved later enters as `tune`). A rejected rule is not proposed again.
4. **Budget.** `max_cost` USD per run. A model call may spend what is left and nothing starts once it is gone; a replay starts only while the suite's per-review cap is left (its judge comes on top). A call omp stops at the cap it was given (exit 3: what was left of `max_cost`) is not a failure of the fix: its step *waits*, what it spent is kept and counted, and nothing paid starts again in that run, whatever the transcripts add up to. The fixes that wait for the next run are listed in the report. These steps' costs are unmeasured until the first runs: the report prints each run's spend.
5. **Settled.** The bookmark moves to the start of this run only when every fix in the window is done, skipped with its reason, or failed with its reason, and no source was unavailable. A step that waited for the budget is not settled: the bookmark stays, so the next run reaches the fix however old it is. A failed step is tried again by each later run while its fix is inside the window, and shows in each report.
6. **Report.** Every run ends with one `report` item, a heartbeat: fixes seen, labelled, skipped by reason, replayed (caught and missed), proposals, rules drafted, spend, and the fixes that failed, wait, or could not be attributed. On `weekday` it also carries the `forge outcomes` summary of the last 8 ISO weeks. A run that dies leaves its record (`run.json`) unfinished: the next run raises an `alert` for it, and for a crash it caught itself, the `alert` is written at once. A run that cannot start at all (a profile or `[learn]` table that does not load, no bookmark yet, an unreadable ledger or run record, another run holding the lock) has no record to leave unfinished, and a scheduled job's log is read by nobody: it raises an `alert` instead, one per day and per error, so a failure that repeats is told again each night. `--dry-run` only says.

`judge` and `setup` are shell commands. `setup` runs in the work copy before the review, with `{clone}` (the clone `forge outcomes` blames in), `{sha}` (the introducing PR's merge commit) and `{repo}`; its output sits beside the work copy, as the review suite's `setup` does. `judge` is the check: `{case}` is the path of a JSON file with the case as the cases file will hold it (it is not there before approval), and `{case_id}` its id. It exits 0 when the review caught the bug and 1 when it missed it, and prints its verdict as a last JSON line with a boolean `caught`; any other exit, or no verdict, is a failed replay. The replay reviews the introducing PR as its merge commit holds it: for a PR merged by rebase GitHub names only the last commit, so only that commit is reviewed. The replay's logs, transcripts and review stay in `<state>/learn/replays/<case>/`, the model calls' in `<state>/learn/calls/<run>/`; forge does not prune them.

Exit status: 0 when the run did its work (waiting for budget is not a failure), 1 when a source was unavailable or a step failed, 2 for a usage or configuration error, or a run that could not start (also an `alert`). `--limit N` works on at most N fixes; the rest wait. forge learn handles merged fixes only, not reverts.

## Schedule

`forge schedule` runs `forge learn` (every day) and `forge scout` (every week) as macOS launchd user agents, one plist per job in `~/Library/LaunchAgents`, named `<label>.<job>.plist`.

```toml
[schedule]
label = "com.example.forge"   # launchd label prefix: the jobs are com.example.forge.learn and com.example.forge.scout
timezone = "Europe/Paris"     # whose wall clock the times are
learn = "02:30"               # every day
scout = "mon 03:30"           # every Monday; either job may be left out
```

- `forge schedule install` writes the plists and loads them (`launchctl bootstrap gui/<uid>`); run again, it changes nothing, reloads a job whose plist changed, loads one that launchd lost, and removes the jobs `[schedule]` no longer lists. `forge schedule remove` unloads the jobs and deletes the plists forge wrote. `forge schedule status` shows, per job, its plist (up to date, missing, or changed), whether launchd has it, its run count and last exit code, and its log; it exits 1 when something is off.
- forge owns the plists as `forge sync` owns files: through the same plan and apply code, with a manifest of its own (`<state>/schedule/manifest.json`, so `forge sync` never takes a plist for a file to delete). A plist that is there but was not written by forge, or was edited since, is left alone and reported; `--force` replaces or deletes it after copying it to `<state>/schedule/backups/`.
- launchd runs a calendar job on the Mac's clock: `install` refuses when the Mac is set to another zone than `timezone`. A job that was due while the Mac slept or was off runs once, when it wakes: launchd folds the missed starts into one run, so a Mac off for three nights runs `forge learn` once, not three times, and the windows (bookmark and overlap) cover the gap.
- A job gets almost no environment from launchd: the plist carries the `PATH` and `HOME` of the shell that ran `install` (so `gh`, `git`, `omp` and `python3` must be on it) and, when set there and not empty, the variables that move forge's files: `XDG_STATE_HOME` (the state directory, which holds the log), `XDG_CONFIG_HOME`, `FORGE_PROFILE`, `PI_CODING_AGENT_DIR` and `CLAUDE_CONFIG_DIR`. Nothing else is copied: every account on the Mac can read a plist, so no token or API key goes into it, and a credential that lives only in an environment variable does not reach the job (`gh` uses the login `gh auth login` stored). `--profile` is the profile directory `install` read. Output goes to `<state>/schedule/<job>.log`. `status` builds the plist from the shell it runs in, so run it from the same environment as `install`.

## Inbox

An automation that needs a decision (`forge learn`, `forge scout`) never acts on its own: it puts an item in the inbox, a directory that [agent-bridge](https://github.com/merlinh0/agent-bridge) shows on Telegram, and the answer comes back by button. `<state>/inbox/` (`~/.local/state/forge/inbox/`; `$XDG_STATE_HOME/forge/inbox/` when set) holds up to three files per item, named by its id:

| File | Written by | Holds |
|---|---|---|
| `<id>.json` | forge | `{"version": 1, "id", "kind", "title", "body", "actions", "source", "created_at"}`. `kind` is `checklist-item`, `eval-case`, `model-role`, `report` or `alert`; `title` is one line of at most 120 characters, `body` markdown of at most 3,500; `actions` is `["approve", "reject"]`, or empty for a `report` or an `alert`, which the bot posts once and nobody answers. |
| `<id>.answer` | the bot | `approve` or `reject`. |
| `<id>.result` | `forge inbox apply` | `{"ok", "message", "at"}`: what the answer did, in one line. |

The id is 16 lowercase hex digits taken from a hash of the item's idempotency key, so the same work always has the same id: an unanswered item is rewritten in place, an answered one never. File names are checked against that pattern and a symlink is refused, so nothing else in the directory is read. A payload that does not fit the item (the case to append, the model change) stays in the producer's own state, keyed by the id.

`forge inbox apply ID` acts on the answer: the producer's effect on `approve`, a record on `reject`. It exits 0 when that worked, 1 when the effect failed (the message says why, and the next `apply` tries again), and 2 for an unknown id, an item without an answer or without actions, or a bad id. A success is final: a second `apply` returns the stored result and changes nothing. The bot applies items in parallel, so the effect of a `forge learn` item runs under a lock (`<state>/learn/apply.lock`, waited for): each approval reads the cases file or `checklist.yml`, changes it and writes it back, and two at once would drop one of the changes. `forge inbox list` shows every item and where it stands: `waiting`, `answered`, `applied`, `rejected`, `failed`, `posted` (a report or an alert) or `invalid` (a file that cannot be read, with the reason). Items older than 30 days are pruned once settled: the effect of their answer worked (a rejection counts), or they need no answer. An approval whose effect failed stays, `failed` in the list, until an `apply` succeeds: it is the only trace of what you asked for.

## Development

```sh
uv sync --group dev
uv run ruff check src tests && uv run ruff format --check src tests
uv run pyright
uv run pytest -q
node --test tests/ts/*.test.ts      # the omp extensions (Node 22+, built-ins only)
```

There are no runtime dependencies. The tests are hermetic: every home, state and profile directory is injected.
