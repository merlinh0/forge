// Run with: node --test tests/ts/*.test.ts
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";

import { simpleCommands } from "../../src/agent_forge/core/omp/extensions/forge-lib/shell.ts";
import forgeVerification, { evidenceOf, findCommit } from "../../src/agent_forge/core/omp/extensions/forge-verification.ts";
import { call, fakeApi, readLines, session, tmp, withoutTime } from "./guard-helpers.ts";
import type { Line } from "./guard-helpers.ts";

type Mode = "off" | "observe" | "enforce";

const HERMETIC = { ...process.env, GIT_CONFIG_GLOBAL: "/dev/null", GIT_CONFIG_SYSTEM: "/dev/null" };

function git(dir: string, ...args: string[]): string {
  const identity = ["-c", "user.name=Test", "-c", "user.email=test@example.com", "-c", "commit.gpgsign=false"];
  return execFileSync("git", ["-C", dir, ...identity, ...args], { encoding: "utf8", env: HERMETIC }).trim();
}

/** A repository with one commit; `origin` names its remote when given. */
function repo(origin?: string): string {
  const dir = tmp();
  git(dir, "init", "-q");
  if (origin) git(dir, "remote", "add", "origin", origin);
  git(dir, "commit", "-q", "--allow-empty", "-m", "first");
  return dir;
}

const config = (mode: Mode) => ({ verification: mode, protected: "off" as const, profile: "/profile", agentDir: "/agent" });

function setup(mode: Mode, logDir = tmp()) {
  const { pi, handlers, errors } = fakeApi();
  forgeVerification(pi, { config: config(mode), logDir });
  const lines = (): Line[] => readLines(logDir, "verification.jsonl");
  return { handlers, errors, logDir, lines };
}

const bash = (command: string) => ({ command });
const commit = (dir: string, message = "work") => () => void git(dir, "commit", "-q", "--allow-empty", "-m", message);

test("observe mode records each commit with its evidence and never blocks", () => {
  const dir = repo("git@github.com:acme/shop.git");
  const { handlers, lines } = setup("observe");
  const ctx = session("s1", dir);

  const decision = call(handlers, ctx, "bash", bash('git commit -m "feat: x"'), { effect: commit(dir) });

  assert.equal(decision, undefined);
  const [line] = lines();
  assert.match(String(line.at), /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/);
  assert.deepEqual(withoutTime(line), {
    cwd: dir,
    repo: "acme/shop",
    session: "s1",
    evidence: [],
    mode: "observe",
    outcome: "committed",
    sha: git(dir, "rev-parse", "HEAD"),
    via: "bash",
  });
});

test("what the agent ran or read before the commit is the evidence, and only successes count", () => {
  const dir = repo();
  const { handlers, lines } = setup("observe");
  const ctx = session("s1", dir);

  call(handlers, ctx, "read", { path: "skill://review" });
  call(handlers, ctx, "read", { path: "skill://nope" }); // some other skill
  call(handlers, ctx, "bash", bash("pytest -q"), { isError: true, details: { exitCode: 1 } }); // failing tests prove nothing
  call(handlers, ctx, "bash", bash("forge checklist match --base origin/main"));
  call(handlers, ctx, "bash", bash("uv run --no-sync pytest -q && uv run --no-sync ruff check src"));
  call(handlers, ctx, "bash", bash("tsc --noEmit"));
  call(handlers, ctx, "read", { path: "/home/me/.omp/agent/skills/verify/SKILL.md:1-40" });
  call(handlers, ctx, "bash", bash("git commit -m x"), { effect: commit(dir) });

  assert.deepEqual([...(lines()[0].evidence as string[])].sort(), ["checklist", "lint", "review", "test", "typecheck", "verify"]);
});

test("a failing test run alone leaves the commit without evidence", () => {
  const dir = repo();
  const { handlers, lines } = setup("observe");
  const ctx = session("s1", dir);

  call(handlers, ctx, "bash", bash("pytest"), { isError: true });
  call(handlers, ctx, "read", { path: "skill://review" }, { isError: true }); // a read that failed is not a read
  call(handlers, ctx, "bash", bash("git commit -m x"), { effect: commit(dir) });

  assert.deepEqual(lines()[0].evidence, []);
});

test("evidence belongs to the session that gathered it, and /new starts over", () => {
  const dir = repo();
  const { handlers, lines } = setup("observe");
  const manager = { id: "a", getSessionId() { return this.id; } };
  const ctx = { cwd: dir, sessionManager: manager };

  call(handlers, ctx, "bash", bash("pytest"));
  call(handlers, ctx, "bash", bash("git commit -m one"), { effect: commit(dir, "one") });
  manager.id = "b"; // `/new` gives the same manager a new id
  call(handlers, ctx, "bash", bash("git commit -m two"), { effect: commit(dir, "two") });
  call(handlers, { cwd: dir }, "bash", bash("git commit -m three"), { effect: commit(dir, "three") }); // no session manager

  assert.deepEqual(lines().map(l => [l.session, l.evidence]), [["a", ["test"]], ["b", []], [null, []]]);
});

test("which commands are evidence", () => {
  const evidence = (command: string) => [...new Set(simpleCommands(command).flatMap(c => evidenceOf(c.words)))].sort();
  const cases: [string, string[]][] = [
    ["pytest -q", ["test"]],
    ["uv run --no-sync pytest tests/test_a.py", ["test"]],
    ["python3 -m pytest", ["test"]],
    ["/work/.venv/bin/pytest", ["test"]],
    ["FOO=1 pytest", ["test"]],
    ["node --test tests/ts/*.test.ts", ["test"]],
    ["npm test", ["test"]],
    ["pnpm --filter web test", ["test"]],
    ["bun run test:unit", ["test"]],
    ["npx vitest run", ["test"]],
    ["cargo test --all", ["test"]],
    ["go test ./...", ["test"]],
    ["make test", ["test"]],
    ["cd app && pnpm test", ["test"]],
    ["ruff check src tests", ["lint"]],
    ["uv run --no-sync ruff format --check src", ["lint"]],
    ["eslint .", ["lint"]],
    ["npm run lint", ["lint"]],
    ["pyright", ["typecheck"]],
    ["npx tsc --noEmit", ["typecheck"]],
    ["pnpm typecheck", ["typecheck"]],
    ["mypy src", ["typecheck"]],
    ["forge checklist match --base origin/main", ["checklist"]],
    ["/Users/me/.local/bin/forge --profile p checklist match --diff -", ["checklist"]],
    ["python -m agent_forge checklist match --base main", ["checklist"]],
    ["pytest && ruff check && pyright", ["lint", "test", "typecheck"]],
    // Not a check: the name of a check appears, but nothing runs it.
    ["echo pytest", []],
    ["cat pytest.ini", []],
    ["git log --grep=pytest", []],
    ["npm install test-utils", []],
    ["ls tests/", []],
    ["grep -r jest src", []],
    ['git commit -m "ran pytest"', []],
    ["forge checklist show", []],
    ["pip install pytest", []],
  ];
  for (const [command, expected] of cases) assert.deepEqual(evidence(command), expected, command);
});

test("which tool calls are commits, where they run, and what ran before them", () => {
  const cwd = "/work/repo";
  const bashCommit = (command: string) => findCommit({ toolName: "bash", input: { command } }, cwd);
  const cases: [string, { dir: string; evidence: string[] } | null][] = [
    ["git commit -m x", { dir: cwd, evidence: [] }],
    ["git add -A && git commit -m x && git push", { dir: cwd, evidence: [] }],
    ["cd sub && git commit -m x", { dir: "/work/repo/sub", evidence: [] }],
    ["cd /elsewhere; git commit -m x", { dir: "/elsewhere", evidence: [] }],
    ["git -C ../other commit -m x", { dir: "/work/other", evidence: [] }],
    ["git -C a -C b commit -m x", { dir: "/work/repo/a/b", evidence: [] }],
    ["GIT_AUTHOR_NAME=x git commit -m x", { dir: cwd, evidence: [] }],
    ["git -c core.hooksPath=/dev/null commit --amend --no-edit", { dir: cwd, evidence: [] }],
    ["bash -c 'git commit -m x'", { dir: cwd, evidence: [] }],
    [`git commit -m "$(cat <<'EOF'\nfix: a\n\nbody\nEOF\n)"`, { dir: cwd, evidence: [] }],
    ["pytest && git commit -m x", { dir: cwd, evidence: ["test"] }],
    ["pytest && ruff check && git commit -m x", { dir: cwd, evidence: ["test", "lint"] }],
    ["bash -c 'pytest && git commit -m x'", { dir: cwd, evidence: ["test"] }],
    // Evidence counts only when the commit runs because it passed.
    ["pytest; git commit -m x", { dir: cwd, evidence: [] }],
    ["pytest || git commit -m x", { dir: cwd, evidence: [] }],
    ["pytest | tee log && git commit -m x", { dir: cwd, evidence: [] }],
    ["git commit -m x && pytest", { dir: cwd, evidence: [] }],
    // Not commits.
    ["git log --grep=commit", null],
    ["git log -S commit", null],
    ["git config commit.gpgsign true", null],
    ['echo "git commit -m x"', null],
    ["git commit --dry-run", null],
    ["git commit -h", null],
    ["git commit --help", null],
    ["git commit-tree HEAD", null],
    ["git status", null],
    ["# git commit -m x", null],
    ["cat <<EOF > notes.md\ngit commit -m x\nEOF", null],
    ["", null],
  ];
  for (const [command, expected] of cases) {
    const found = bashCommit(command);
    assert.deepEqual(found && { dir: found.dir, evidence: found.evidence }, expected, command);
  }
  assert.equal(findCommit({ toolName: "write", input: { command: "git commit -m x" } }, cwd), null);
  assert.equal(findCommit({ toolName: "bash", input: {} }, cwd), null);
});

test("the eval commit helper is a commit; other .commit calls are not", () => {
  const evalCommit = (code: string) => findCommit({ toolName: "eval", input: { code } }, "/work");
  const python = 'd = await commit.draft()\nawait d.commit("fix: x", ["- y"])';
  const js = 'const d = await commit.draft();\nawait d.commit("fix: x", { body: ["y"] });';

  assert.equal(evalCommit(python)?.via, "eval");
  assert.equal(evalCommit(js)?.via, "eval");
  assert.equal(evalCommit(python)?.dir, "/work");
  assert.equal(evalCommit("conn.commit()"), null); // a database transaction
  assert.equal(evalCommit("d = await commit.draft()\nprint(d)"), null);
});

test("enforce mode blocks a commit with no evidence, says what to run, and lets the third attempt through", () => {
  const dir = repo();
  const { handlers, lines } = setup("enforce");
  const ctx = session("s1", dir);
  const attempt = () => call(handlers, ctx, "bash", bash('git commit -m "feat: x"'), { effect: commit(dir) });

  const first = attempt();
  const second = attempt();
  const third = attempt();

  assert.equal(first?.block, true);
  assert.match(first?.reason ?? "", /^Blocked by forge: no verification before this commit\./);
  assert.match(first?.reason ?? "", /tests, lint or type-check/);
  assert.match(first?.reason ?? "", /forge checklist match --base <base>/);
  assert.match(first?.reason ?? "", /skill:\/\/review/);
  assert.match(first?.reason ?? "", /skill:\/\/verify/);
  assert.match(first?.reason ?? "", /Verification: none \(<reason>\)/);
  assert.match(first?.reason ?? "", /Block 1 of 2/);
  assert.match(second?.reason ?? "", /Block 2 of 2/);
  assert.equal(third, undefined);
  assert.deepEqual(
    lines().map(l => [l.outcome, l.blocks, l.allowedBy, l.sha === null]),
    [["blocked", 1, undefined, true], ["blocked", 2, undefined, true], ["committed", undefined, "block-limit", false]],
  );
});

test("the block count is per session", () => {
  const dir = repo();
  const { handlers } = setup("enforce");

  for (const id of ["a", "b"]) {
    for (const n of [1, 2]) {
      const blocked = call(handlers, session(id, dir), "bash", bash("git commit -m x"));
      assert.match(blocked?.reason ?? "", new RegExp(`Block ${n} of 2`), id);
    }
  }
});

test("enforce mode lets a commit through after evidence, in the same command or an earlier one", () => {
  const dir = repo();
  const { handlers, lines } = setup("enforce");

  const earlier = session("s1", dir);
  call(handlers, earlier, "bash", bash("ruff check"));
  assert.equal(call(handlers, earlier, "bash", bash("git commit -m x"), { effect: commit(dir) }), undefined);
  const chained = call(handlers, session("s2", dir), "bash", bash("pytest && git commit -m x"), { effect: commit(dir) });
  assert.equal(chained, undefined);

  assert.deepEqual(lines().map(l => [l.session, l.evidence, l.allowedBy]), [["s1", ["lint"], undefined], ["s2", ["test"], undefined]]);
});

test("a commit message that says Verification: none with a reason goes through and is not counted as a block", () => {
  const dir = repo();
  const { handlers, lines } = setup("enforce");
  const ctx = session("s1", dir);
  writeFileSync(join(dir, "msg.txt"), "docs: explain\n\nVerification: none (no code changed)\n");
  const optOuts = [
    'git commit -m "docs: x" -m "Verification: none (docs only)"',
    `git commit -m "$(cat <<'EOF'\ndocs: x\n\nverification: NONE (rename only)\nEOF\n)"`,
    "git commit -F msg.txt",
  ];

  for (const command of optOuts) assert.equal(call(handlers, ctx, "bash", bash(command), { effect: commit(dir) }), undefined, command);
  const withoutReason = call(handlers, ctx, "bash", bash('git commit -m "x" -m "Verification: none ()"'));
  const missing = call(handlers, ctx, "bash", bash('git commit -m "x" -m "Verification: none"'));

  assert.deepEqual(lines().slice(0, 3).map(l => [l.allowedBy, l.optOut]), [
    ["opt-out", "docs only"],
    ["opt-out", "rename only"],
    ["opt-out", "no code changed"],
  ]);
  assert.match(withoutReason?.reason ?? "", /Block 1 of 2/); // an empty reason is no reason, and the opt-outs used no block
  assert.match(missing?.reason ?? "", /Block 2 of 2/);
});

test("observe mode records a declared opt-out and never blocks", () => {
  const dir = repo();
  const { handlers, lines } = setup("observe");
  const ctx = session("s1", dir);

  for (let i = 0; i < 4; i++) assert.equal(call(handlers, ctx, "bash", bash("git commit -m x"), { effect: commit(dir) }), undefined);
  call(handlers, ctx, "bash", bash('git commit -m "x" -m "Verification: none (docs)"'), { effect: commit(dir) });

  assert.equal(lines().length, 5);
  assert.deepEqual(lines().map(l => l.allowedBy), [undefined, undefined, undefined, undefined, undefined]);
  assert.equal(lines()[4].optOut, "docs");
});

test("a long opt-out reason is cut to 200 characters in the log, so a line stays small", () => {
  const dir = repo();
  const { handlers, lines } = setup("observe");

  call(handlers, session("s1", dir), "bash", bash(`git commit -m "x" -m "Verification: none (${"a".repeat(500)})"`), { effect: commit(dir) });

  assert.equal(String(lines()[0].optOut).length, 200);
});

test("the eval commit helper is held to the same rule", () => {
  const dir = repo();
  const { handlers, lines } = setup("enforce");
  const ctx = session("s1", dir);
  const code = 'd = await commit.draft()\nawait d.commit("fix: x")';

  const blocked = call(handlers, ctx, "eval", { code });
  call(handlers, ctx, "bash", bash("pytest"));
  const allowed = call(handlers, ctx, "eval", { code }, { effect: commit(dir) });

  assert.equal(blocked?.block, true);
  assert.equal(allowed, undefined);
  assert.deepEqual(lines().map(l => [l.via, l.outcome]), [["eval", "blocked"], ["eval", "committed"]]);
});

test("a check omp moved to the background has proved nothing yet, so it is not evidence", () => {
  const dir = repo();
  const { handlers, lines } = setup("enforce");
  const ctx = session("s1", dir);

  // A long test run that omp auto-backgrounded: its tool_result comes at once, not an error, with the job still running.
  call(handlers, ctx, "bash", bash("uv run pytest -q"), { details: { async: { state: "running", jobId: "j1" } } });
  const blocked = call(handlers, ctx, "bash", bash('git commit -m "x"'), { effect: commit(dir) });

  assert.equal(blocked?.block, true); // the tests may still fail: no evidence, so enforce refuses
  assert.deepEqual(lines().map(l => [l.outcome, l.evidence]), [["blocked", []]]);

  call(handlers, ctx, "bash", bash("uv run pytest -q"), { details: { async: { state: "completed" } } }); // one that finished does
  const allowed = call(handlers, ctx, "bash", bash('git commit -m "x"'), { effect: commit(dir) });

  assert.equal(allowed, undefined);
  assert.deepEqual(lines().map(l => [l.outcome, l.evidence]), [["blocked", []], ["committed", ["test"]]]);
});

test("the outcome comes from HEAD before and after, not from the exit code of the command line", () => {
  const dir = repo();
  const unborn = tmp();
  git(unborn, "init", "-q");
  const { handlers, lines } = setup("observe");
  const run = (cwd: string, id: string, options: Parameters<typeof call>[4]) => call(handlers, session(id, cwd), "bash", bash("git commit -m x"), options);

  run(dir, "failed", { isError: true }); // the hook refused: HEAD did not move
  run(dir, "pushed", { effect: commit(dir), isError: true }); // the commit landed, a later `git push` failed
  run(unborn, "first", { effect: commit(unborn) }); // the first commit of a repository: no HEAD before
  run(tmp(), "outside", { isError: true }); // not a repository: nothing to read, and the command failed
  run(tmp(), "unreadable", {}); // not a repository, and the command did not fail: we cannot tell
  run(dir, "background", { details: { async: { state: "running" } } }); // still running: HEAD has not moved yet

  assert.deepEqual(lines().map(l => [l.session, l.outcome, l.sha === null ? null : "sha"]), [
    ["failed", "not-committed", null],
    ["pushed", "committed", "sha"],
    ["first", "committed", "sha"],
    ["outside", "not-committed", null],
    ["unreadable", "unknown", null],
    ["background", "unknown", null],
  ]);
});

test("the repository is the origin's owner/name, or null", () => {
  const cases: [string | undefined, string | null][] = [
    ["git@github.com:acme/shop.git", "acme/shop"],
    ["https://github.com/acme/shop", "acme/shop"],
    ["https://github.com/acme/shop.git/", "acme/shop"],
    ["ssh://git@github.com/acme/shop.git", "acme/shop"],
    ["https://github.com/acme/my.repo.git", "acme/my.repo"],
    ["/srv/git/shop.git", null],
    [undefined, null],
  ];
  for (const [origin, expected] of cases) {
    const dir = repo(origin);
    const { handlers, lines } = setup("observe");
    call(handlers, session("s", dir), "bash", bash("git commit -m x"));
    assert.equal(lines()[0].repo, expected, String(origin));
  }
});

test("a commit in another directory is read there", () => {
  const here = repo("git@github.com:acme/here.git");
  const there = repo("git@github.com:acme/there.git");
  const { handlers, lines } = setup("observe");

  call(handlers, session("s", here), "bash", bash(`cd ${there} && git commit -m x`), { effect: commit(there) });
  call(handlers, session("s", here), "bash", bash(`git -C ${there} commit -m y`), { effect: commit(there) });

  assert.deepEqual(lines().map(l => [l.cwd, l.repo, l.outcome]), [
    [there, "acme/there", "committed"],
    [there, "acme/there", "committed"],
  ]);
});

test("off mode registers nothing", () => {
  const handlers: Handlers = {};
  forgeVerification({ on: (name, handler) => (handlers[name] = handler) }, { config: config("off"), logDir: tmp() });
  assert.deepEqual(Object.keys(handlers), []);
});

test("a bug in the guard is logged and never blocks the call, even in enforce mode", () => {
  const { handlers, lines } = setup("enforce");
  const input = {
    get command(): string {
      throw new Error("boom");
    },
  };

  const decision = handlers.tool_call({ toolName: "bash", toolCallId: "x", input }, { cwd: "/work" });

  assert.equal(decision, undefined);
  assert.equal(lines().length, 1);
  assert.deepEqual(withoutTime(lines()[0]), { mode: "enforce", phase: "tool_call", error: "boom" });
});

test("a log that cannot be written is reported to omp and the commit goes on", () => {
  const dir = repo();
  const blocker = join(tmp(), "file");
  writeFileSync(blocker, "");
  const { handlers, errors } = setup("observe", join(blocker, "state")); // a directory under a file: it cannot be made

  const decision = call(handlers, session("s", dir), "bash", bash("git commit -m x"), { effect: commit(dir) });

  assert.equal(decision, undefined);
  assert.equal(errors.length, 1);
  assert.match(errors[0], /forge guard: cannot write .*verification\.jsonl/);
});

test("a git that cannot run is reported to omp, and the commit is recorded as unknown, not as a failure", () => {
  const dir = repo();
  const { handlers, errors, lines } = setup("observe");
  const path = process.env.PATH;

  process.env.PATH = tmp(); // an empty directory: there is no git to run
  try {
    call(handlers, session("s", dir), "bash", bash("git commit -m x"));
  } finally {
    process.env.PATH = path;
  }

  assert.equal(errors.length, 3); // the remote, HEAD before, HEAD after
  assert.match(errors[0], /^forge verification: git remote get-url origin in .*: .*ENOENT/);
  assert.deepEqual(lines().map(l => [l.repo, l.outcome, l.sha]), [[null, "unknown", null]]);
});

test("a result with no matching call, and a call with no id, are handled", () => {
  const dir = repo();
  const { handlers, lines } = setup("observe");

  handlers.tool_result({ toolName: "bash", toolCallId: "never-called", input: bash("git commit -m x") }, session("s", dir));
  handlers.tool_call({ toolName: "bash", input: bash("git commit -m x") }, session("s", dir));

  assert.deepEqual(lines().map(l => [l.outcome, l.sha]), [["unknown", null]]);
});
