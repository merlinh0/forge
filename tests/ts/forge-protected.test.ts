// Run with: node --test tests/ts/*.test.ts
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdirSync, symlinkSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { test } from "node:test";

import forgeProtected, {
  bashWrites,
  classify,
  compileRules,
  protectedWrites,
  writtenPaths,
} from "../../src/agent_forge/core/omp/extensions/forge-protected.ts";
import type { Rule } from "../../src/agent_forge/core/omp/extensions/forge-protected.ts";
import { fakeApi, readLines, run, session, tmp, withoutTime } from "./guard-helpers.ts";

type Mode = "off" | "observe" | "enforce";

/** A profile, an omp agent directory and a repository, each in a temporary directory of its own. */
function world() {
  const root = tmp("forge-protected-");
  const profile = join(root, "profile");
  const agent = join(root, "agent");
  const repo = join(root, "repo");
  for (const dir of [join(profile, "skills/review"), join(profile, "bench"), join(agent, "skills"), join(agent, "extensions"), repo]) {
    mkdirSync(dir, { recursive: true });
  }
  return { root, profile, agent, repo, rules: compileRules({ profile, agentDir: agent }) };
}

const classOf = (rules: Rule[], path: string) => classify(path, rules)?.class ?? null;

test("each class names the files it protects", () => {
  const { profile, agent, repo, rules } = world();
  const cases: [string, string | null][] = [
    // instruction and rule files, anywhere
    [join(repo, "CLAUDE.md"), "instructions"],
    [join(repo, "docs/AGENTS.md"), "instructions"],
    [join(repo, ".claude/rules/db.md"), "instructions"],
    [join(repo, ".claude"), "instructions"], // `rm -r .claude`
    [join(repo, ".cursor/rules/a.mdc"), "instructions"],
    [join(repo, ".omp/rules/a.md"), "instructions"],
    [join(repo, ".omp/AGENTS.md"), "instructions"],
    // CI
    [join(repo, ".github/workflows/ci.yml"), "ci"],
    [join(repo, ".github/workflows"), "ci"],
    [join(repo, ".github/CODEOWNERS"), null],
    // lint, type-check and test configuration
    [join(repo, "eslint.config.js"), "lint-test-config"],
    [join(repo, ".eslintrc.json"), "lint-test-config"],
    [join(repo, "ruff.toml"), "lint-test-config"],
    [join(repo, ".ruff.toml"), "lint-test-config"],
    [join(repo, "jest.config.ts"), "lint-test-config"],
    [join(repo, "vitest.config.mts"), "lint-test-config"],
    [join(repo, "tsconfig.json"), "lint-test-config"],
    [join(repo, "packages/a/tsconfig.build.json"), "lint-test-config"],
    [join(repo, "tests/conftest.py"), "lint-test-config"],
    [join(repo, "checklist.yml"), "checklist"],
    // not protected: pyproject.toml holds [tool.ruff] but also the dependencies, and a write cannot tell the tables apart
    [join(repo, "pyproject.toml"), null],
    [join(repo, "package.json"), null],
    [join(repo, "src/app.ts"), null],
    [join(repo, "README.md"), null],
    [join(repo, "src/claude-notes.md"), null],
    [join(repo, "src/CLAUDE.md.bak"), null],
    // the case of a name does not matter: macOS opens claude.md and CLAUDE.md as one file
    [join(repo, "claude.md"), "instructions"],
    [join(repo, "TSCONFIG.JSON"), "lint-test-config"],
    // the forge profile, narrowest class first
    [join(profile, "checklist.yml"), "checklist"],
    [join(profile, "bench/review.toml"), "bench"],
    [join(profile, "bench/tasks/a/check.sh"), "bench"],
    [join(profile, "rules.md"), "profile"],
    [join(profile, "skills/review/SKILL.md"), "profile"],
    [join(profile, "forge.toml"), "profile"],
    [`${profile}-copy/rules.md`, null], // a sibling directory with the same prefix
    // what forge installs into omp
    [join(agent, "RULES.md"), "omp-agent"],
    [join(agent, "rules/no-swallowed-errors.md"), "omp-agent"],
    [join(agent, "skills/preflight/SKILL.md"), "omp-agent"],
    [join(agent, "extensions/forge-verification.ts"), "omp-agent"],
    [join(agent, "extensions/forge-lib/guards.ts"), "omp-agent"],
    [join(agent, "extensions/forge-guards.json"), "omp-agent"],
    [join(agent, "extensions/other.ts"), null],
    [join(agent, "config.yml"), null],
  ];
  for (const [path, expected] of cases) assert.equal(classOf(rules, path), expected, path);
});

test("paths are resolved before they are matched: dots, symlinks, files that do not exist yet", () => {
  const { root, profile, agent, repo, rules } = world();
  writeFileSync(join(repo, "CLAUDE.md"), "x");
  writeFileSync(join(profile, "rules.md"), "x");
  symlinkSync(join(profile, "rules.md"), join(repo, "notes.md")); // an innocent name for a profile file
  symlinkSync(join(repo, "CLAUDE.md"), join(repo, "link.txt"));
  symlinkSync(join(profile, "skills/review"), join(agent, "skills/review")); // how forge installs a profile skill
  symlinkSync(join(repo, "CLAUDE.md"), join(root, "dangling-parent"));
  symlinkSync(profile, join(root, "profile-link"));

  const hit = (path: string) => classify(path, rules);

  assert.equal(hit(join(repo, "src/../CLAUDE.md"))?.class, "instructions");
  assert.deepEqual(hit(join(repo, "notes.md")), { path: join(profile, "rules.md"), class: "profile", description: hit(join(profile, "rules.md"))?.description });
  assert.equal(hit(join(repo, "link.txt"))?.path, join(repo, "CLAUDE.md")); // reported as the file it really is
  assert.equal(hit(join(agent, "skills/review/SKILL.md"))?.class, "profile"); // through the installed link, into the profile
  assert.equal(hit(join(repo, ".github/workflows/new.yml"))?.class, "ci"); // not created yet
  assert.equal(hit(join(repo, "a/b/c/CLAUDE.md"))?.class, "instructions"); // not even its directory exists
  assert.equal(hit(join(repo, "src/notes.md")), null);
  const viaLink = compileRules({ profile: join(root, "profile-link"), agentDir: agent }); // a profile reached through a symlink
  assert.equal(classify(join(profile, "rules.md"), viaLink)?.class, "profile");
  assert.equal(classify(join(root, "profile-link/rules.md"), viaLink)?.class, "profile");
});

test("the edit, write, ast_edit and apply_patch tools name the files they write", () => {
  const { repo, rules } = world();
  const hits = (toolName: string, input: Record<string, unknown>) => protectedWrites({ toolName, input }, repo, rules).map(h => h.path.slice(repo.length + 1));
  const hashline = "[src/a.ts#1A2B]\nPUT 1.=1:\n+x\n[.github/workflows/ci.yml#FFFF]\nCUT 2\n";

  assert.deepEqual(hits("write", { path: "CLAUDE.md", content: "x" }), ["CLAUDE.md"]);
  assert.deepEqual(hits("write", { path: "[CLAUDE.md#1A2B]", content: "x" }), ["CLAUDE.md"]); // a copied header
  assert.deepEqual(hits("write", { path: "src/a.ts", content: "x" }), []);
  assert.deepEqual(hits("edit", { input: hashline }), [".github/workflows/ci.yml"]);
  assert.deepEqual(hits("edit", { input: "[src/a.ts#1A2B]\nPUT 1.=1:\n+x\nMV CLAUDE.md\n" }), ["CLAUDE.md"]); // the destination is written
  assert.deepEqual(hits("edit", { input: "[src/a.ts#1A2B]\nPUT 1.=1:\n+MV CLAUDE.md\n" }), []); // a body row is content
  assert.deepEqual(hits("edit", { input: "[AGENTS.md#1A2B]\nREM\n" }), ["AGENTS.md"]);
  assert.deepEqual(hits("edit", { input: '[src/a.ts#1A2B]\nMV "docs/with space/CLAUDE.md"\n' }), ["docs/with space/CLAUDE.md"]);
  assert.deepEqual(hits("edit", { path: "ruff.toml", old_string: "a", new_string: "b" }), ["ruff.toml"]); // replace mode
  assert.deepEqual(hits("edit", { path: "src/a.ts", edits: [{ op: "update", rename: "CLAUDE.md" }] }), ["CLAUDE.md"]); // patch mode
  assert.deepEqual(
    hits("apply_patch", {
      input: "*** Begin Patch\n*** Update File: .claude/rules/x.md\n@@\n-a\n+b\n*** Move to: tsconfig.json\n*** Add File: docs/new.md\n*** End Patch",
    }),
    [".claude/rules/x.md", "tsconfig.json"],
  );
  assert.deepEqual(hits("edit", { input: "*** Edit File: CLAUDE.md\n*** Find\nold\n*** Replace\nnew\n" }), ["CLAUDE.md"]); // sloppy mode
  assert.deepEqual(hits("ast_edit", { paths: ["src/a.ts", "ruff.toml"], pat: "x" }), ["ruff.toml"]);
  assert.deepEqual(hits("ast_edit", { path: ".eslintrc.json" }), [".eslintrc.json"]);
  assert.deepEqual(writtenPaths({ toolName: "read", input: { path: "CLAUDE.md" } }, repo), []); // reads are free
  assert.deepEqual(writtenPaths({ toolName: "grep", input: { path: "CLAUDE.md" } }, repo), []);
  assert.deepEqual(hits("write", { path: "CLAUDE.md#x", content: "" }), []); // a name that only starts like a protected one
});

test("bash: redirections and the commands that write, best effort", () => {
  const { repo, profile, rules } = world();
  const hits = (command: string) => protectedWrites({ toolName: "bash", input: { command } }, repo, rules).map(h => h.path.replace(`${repo}/`, ""));
  const writes: [string, string[]][] = [
    ["echo x > CLAUDE.md", ["CLAUDE.md"]],
    ["echo x >> AGENTS.md", ["AGENTS.md"]],
    ["echo x &> .claude/rules/a.md", [".claude/rules/a.md"]],
    ["cat > .claude/rules/a.md <<'EOF'\nbody\nEOF", [".claude/rules/a.md"]],
    ["echo x | tee -a .github/workflows/ci.yml", [".github/workflows/ci.yml"]],
    ["sed -i '' 's/a/b/' tsconfig.json", ["tsconfig.json"]],
    ["sed -i.bak s/a/b/ CLAUDE.md", ["CLAUDE.md"]],
    ["sed --in-place s/a/b/ CLAUDE.md", ["CLAUDE.md"]],
    ["perl -pi -e 's/a/b/' ruff.toml", ["ruff.toml"]],
    ["mv old.md CLAUDE.md", ["CLAUDE.md"]],
    ["mv CLAUDE.md /tmp/x", ["CLAUDE.md"]], // moving it away is a write too
    ["rm .claude/rules/a.md", [".claude/rules/a.md"]],
    ["rm -rf .claude", [".claude"]],
    ["cp /tmp/x AGENTS.md", ["AGENTS.md"]],
    ["rsync -a /tmp/x/ .github/workflows/", [".github/workflows"]],
    ["ln -sf /tmp/x CLAUDE.md", ["CLAUDE.md"]],
    ["touch tests/conftest.py", ["tests/conftest.py"]],
    ["truncate -s 0 checklist.yml", ["checklist.yml"]],
    ["dd if=/dev/zero of=CLAUDE.md bs=1 count=1", ["CLAUDE.md"]],
    ["git rm CLAUDE.md", ["CLAUDE.md"]],
    ["git mv a.md CLAUDE.md", ["CLAUDE.md"]],
    ["cd .github/workflows && rm ci.yml", [".github/workflows/ci.yml"]],
    ["cd .claude/rules; echo x > a.md", [".claude/rules/a.md"]],
    ["bash -c 'echo x > CLAUDE.md'", ["CLAUDE.md"]],
    [`echo x > ${profile}/rules.md`, [`${profile}/rules.md`]],
    ["echo a > CLAUDE.md && echo b > AGENTS.md", ["CLAUDE.md", "AGENTS.md"]],
    ["echo x > CLAUDE.md; echo y > CLAUDE.md", ["CLAUDE.md"]],
    [`git -C ${repo}/sub rm CLAUDE.md`, ["sub/CLAUDE.md"]],
    ["echo x > docs/../CLAUDE.md", ["CLAUDE.md"]],
  ];
  const harmless = [
    "cat CLAUDE.md",
    "cp CLAUDE.md /tmp/backup", // CLAUDE.md is only read
    "grep -n x AGENTS.md",
    "sed -n 1,5p CLAUDE.md",
    "sed 's/a/b/' CLAUDE.md > out.txt",
    "git diff CLAUDE.md",
    'git commit -m "update CLAUDE.md > x"',
    'echo "see CLAUDE.md" > notes.txt',
    "ls .github/workflows",
    "echo x > /dev/null",
    "pytest 2>&1 | tail",
    "cat > notes.txt <<EOF\necho x > CLAUDE.md\nEOF",
    "# rm CLAUDE.md",
    "rm -rf node_modules dist",
    "diff CLAUDE.md AGENTS.md",
    "wc -l CLAUDE.md",
    "echo x > src/claude.ts",
    "",
  ];
  for (const [command, expected] of writes) assert.deepEqual(hits(command), expected, command);
  for (const command of harmless) assert.deepEqual(hits(command), [], command);
  assert.deepEqual(bashWrites("echo x > a.md", "/work"), ["/work/a.md"]);
});

test("observe mode lets the write through, logs it, and tells the agent once per file", () => {
  const { repo } = world();
  const { profile, agent } = world();
  const { pi, handlers } = fakeApi();
  const logDir = tmp();
  forgeProtected(pi, { config: { verification: "off", protected: "observe", profile, agentDir: agent }, logDir });
  const ctx = session("s1", repo);

  const first = run(handlers, ctx, "edit", { input: "[CLAUDE.md#1A2B]\nPUT >$:\n+Always run tests.\n" });
  const again = run(handlers, ctx, "edit", { input: "[CLAUDE.md#2B3C]\nPUT >$:\n+More.\n" });
  const other = run(handlers, ctx, "bash", { command: "echo x >> AGENTS.md && echo y >> CLAUDE.md" });
  const newSession = run(handlers, session("s2", repo), "write", { path: "CLAUDE.md", content: "x" });
  const harmless = run(handlers, ctx, "edit", { input: "[src/a.ts#1A2B]\nPUT 1.=1:\n+x\n" });

  assert.equal(first.decision, undefined);
  assert.match(first.result?.additionalContext ?? "", /^forge guard \(observe mode: the write went through and was logged\)/);
  assert.match(first.result?.additionalContext ?? "", /protected check/);
  assert.match(first.result?.additionalContext ?? "", new RegExp(`- ${repo}/CLAUDE.md \\(instructions: `));
  assert.match(first.result?.additionalContext ?? "", /say in your reply that you changed it and why/);
  assert.equal(again.result, undefined); // the same file, the same session: logged, but not repeated to the agent
  assert.match(other.result?.additionalContext ?? "", new RegExp(`- ${repo}/AGENTS.md`)); // a new file is told...
  assert.doesNotMatch(other.result?.additionalContext ?? "", new RegExp(`- ${repo}/CLAUDE.md`)); // ...and one already told is not
  assert.match(newSession.result?.additionalContext ?? "", new RegExp(`- ${repo}/CLAUDE.md`)); // a new session is told again
  assert.deepEqual(harmless, { decision: undefined, result: undefined });

  const lines = readLines(logDir, "protected.jsonl");
  assert.match(String(lines[0].at), /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/);
  assert.deepEqual(lines.map(withoutTime), [
    { mode: "observe", session: "s1", cwd: repo, tool: "edit", path: `${repo}/CLAUDE.md`, class: "instructions", decision: "observed", written: true },
    { mode: "observe", session: "s1", cwd: repo, tool: "edit", path: `${repo}/CLAUDE.md`, class: "instructions", decision: "observed", written: true },
    { mode: "observe", session: "s1", cwd: repo, tool: "bash", path: `${repo}/AGENTS.md`, class: "instructions", decision: "observed", written: true },
    { mode: "observe", session: "s1", cwd: repo, tool: "bash", path: `${repo}/CLAUDE.md`, class: "instructions", decision: "observed", written: true },
    { mode: "observe", session: "s2", cwd: repo, tool: "write", path: `${repo}/CLAUDE.md`, class: "instructions", decision: "observed", written: true },
  ]);
});

test("a write that failed is logged as not written, and the agent is told when the retry lands", () => {
  const { repo, profile, agent } = world();
  const { pi, handlers } = fakeApi();
  const logDir = tmp();
  forgeProtected(pi, { config: { verification: "off", protected: "observe", profile, agentDir: agent }, logDir });
  const ctx = session("s1", repo);

  const failed = run(handlers, ctx, "write", { path: "CLAUDE.md", content: "x" }, { isError: true });
  const retried = run(handlers, ctx, "write", { path: "CLAUDE.md", content: "x" });

  assert.equal(failed.result, undefined);
  assert.match(retried.result?.additionalContext ?? "", new RegExp(`- ${repo}/CLAUDE.md`));
  assert.deepEqual(readLines(logDir, "protected.jsonl").map(l => l.written), [false, true]);
});

test("enforce mode blocks the write, says how to opt in, and logs the refusal", () => {
  const { repo, profile, agent } = world();
  const { pi, handlers } = fakeApi();
  const logDir = tmp();
  forgeProtected(pi, { config: { verification: "off", protected: "enforce", profile, agentDir: agent }, logDir, env: {} });
  const ctx = session("s1", repo);

  const blocked = run(handlers, ctx, "write", { path: "CLAUDE.md", content: "x" }).decision;
  const twoFiles = run(handlers, ctx, "bash", { command: "rm .github/workflows/ci.yml tsconfig.json" }).decision;
  const free = run(handlers, ctx, "write", { path: "src/a.ts", content: "x" });

  assert.equal(blocked?.block, true);
  assert.match(blocked?.reason ?? "", new RegExp(`^Blocked by forge: ${repo}/CLAUDE\\.md \\(instructions: .*\\) is a protected check\\. `));
  assert.match(blocked?.reason ?? "", /ask the user to start the session with FORGE_ALLOW_RULE_EDITS=1 \(the brief opts in\)/);
  assert.match(blocked?.reason ?? "", /leave the file as it is, and say in your reply what you wanted to change and why/);
  assert.match(twoFiles?.reason ?? "", /ci\.yml \(ci: .*; .*tsconfig\.json \(lint-test-config: .*are protected checks/);
  assert.deepEqual(free, { decision: undefined, result: undefined });
  assert.deepEqual(readLines(logDir, "protected.jsonl").map(l => [l.decision, l.written, l.class]), [
    ["blocked", false, "instructions"],
    ["blocked", false, "ci"],
    ["blocked", false, "lint-test-config"],
  ]);
});

test("enforce mode lets the write through when the session was started with FORGE_ALLOW_RULE_EDITS=1, and says nothing more", () => {
  const { repo, profile, agent } = world();
  const logDir = tmp();
  const run1 = (env: Record<string, string>) => {
    const { pi, handlers } = fakeApi();
    forgeProtected(pi, { config: { verification: "off", protected: "enforce", profile, agentDir: agent }, logDir, env });
    return run(handlers, session("s1", repo), "write", { path: "CLAUDE.md", content: "x" });
  };

  const opted = run1({ FORGE_ALLOW_RULE_EDITS: "1" });
  const others = ["0", "true", "yes", ""].map(value => run1({ FORGE_ALLOW_RULE_EDITS: value }).decision?.block);

  assert.deepEqual(opted, { decision: undefined, result: undefined });
  assert.deepEqual(others, [true, true, true, true]); // only 1 opts in
  assert.deepEqual(readLines(logDir, "protected.jsonl").map(l => [l.decision, l.written]), [
    ["allowed", true],
    ["blocked", false],
    ["blocked", false],
    ["blocked", false],
    ["blocked", false],
  ]);
});

test("a write by a subagent or by a tool call with no id is still seen", () => {
  const { repo, profile, agent } = world();
  const { pi, handlers } = fakeApi();
  const logDir = tmp();
  forgeProtected(pi, { config: { verification: "off", protected: "observe", profile, agentDir: agent }, logDir });

  handlers.tool_call({ toolName: "write", input: { path: "CLAUDE.md", content: "x" } }, session("s1", repo)); // no toolCallId

  assert.deepEqual(readLines(logDir, "protected.jsonl").map(l => [l.path, l.written]), [[`${repo}/CLAUDE.md`, null]]);
});

test("off mode registers nothing", () => {
  const { pi, handlers } = fakeApi();
  forgeProtected(pi, { config: { verification: "observe", protected: "off", profile: "/p", agentDir: "/a" }, logDir: tmp() });
  assert.deepEqual(Object.keys(handlers), []);
});

test("a bug in the guard is logged and never blocks the call, even in enforce mode", () => {
  const { repo, profile, agent } = world();
  const { pi, handlers } = fakeApi();
  const logDir = tmp();
  forgeProtected(pi, { config: { verification: "off", protected: "enforce", profile, agentDir: agent }, logDir, env: {} });
  const input = {
    get path(): string {
      throw new Error("boom");
    },
  };

  const decision = handlers.tool_call({ toolName: "write", toolCallId: "x", input }, session("s1", repo));

  assert.equal(decision, undefined);
  assert.deepEqual(readLines(logDir, "protected.jsonl").map(withoutTime), [{ mode: "enforce", phase: "tool_call", error: "boom" }]);
});

test("a class that names a root forge-guards.json does not have stops the guard", () => {
  // forge-protected.json is data: a typo in it must fail loudly, not silently protect nothing.
  const typo = [{ class: "x", description: "d", under: "nowhere", globs: ["a"] }];

  assert.throws(() => compileRules({ profile: "/p", agentDir: "/a" }, typo), /class x: unknown root nowhere/);
});

test("files outside every class are free", () => {
  const { repo, rules } = world();

  for (const input of [{ path: "src/a.ts", content: "x" }, { path: join(dirname(repo), "other/CLAUDE.txt"), content: "x" }]) {
    assert.deepEqual(protectedWrites({ toolName: "write", input }, repo, rules), []);
  }
});

test("the opt-in is read when omp starts: a variable exported later does not opt in", () => {
  const { repo, profile, agent } = world();
  const url = new URL("../../src/agent_forge/core/omp/extensions/forge-protected.ts", import.meta.url).href;
  const config = { verification: "off", protected: "enforce", profile, agentDir: agent };
  // The child process is omp: it loads the extension at start, then "a command" sets the variable in its environment.
  const script = `
    const { default: forgeProtected } = await import(${JSON.stringify(url)});
    const handlers = {};
    forgeProtected({ on: (name, handler) => (handlers[name] = handler) }, { config: ${JSON.stringify(config)}, logDir: ${JSON.stringify(tmp())} });
    process.env.FORGE_ALLOW_RULE_EDITS = "1";
    const input = { path: "CLAUDE.md", content: "x" };
    const decision = handlers.tool_call({ toolName: "write", toolCallId: "x", input }, { cwd: ${JSON.stringify(repo)} });
    console.log(decision?.block === true ? "blocked" : "allowed");
  `;
  const startedWith = (value: string) =>
    execFileSync(process.execPath, ["--input-type=module", "-e", script], {
      encoding: "utf8",
      env: { ...process.env, FORGE_ALLOW_RULE_EDITS: value },
    }).trim();

  assert.equal(startedWith(""), "blocked"); // started without it: the export changes nothing
  assert.equal(startedWith("1"), "allowed"); // started with it: the brief opted in
});
