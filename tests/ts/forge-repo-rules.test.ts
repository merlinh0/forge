// Run with: node --test tests/ts/
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, realpathSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";

import forgeRepoRules, {
  globToRegExp,
  loadRepoRules,
  parseRule,
  rulesToDeliver,
  touchedFiles,
} from "../../src/agent_forge/core/omp/extensions/forge-repo-rules.ts";

function repo(files: Record<string, string>): string {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "forge-rules-")));
  mkdirSync(join(root, ".git"));
  for (const [name, text] of Object.entries(files)) {
    mkdirSync(dirname(join(root, name)), { recursive: true });
    writeFileSync(join(root, name), text);
  }
  return root;
}

const TS_RULE = `---
description: TypeScript rules.
paths:
  - "packages/{api,web}/**/*.{ts,tsx}"
  - "scripts/**"
---
# TypeScript

No \`as\` casts.
`;

test("globs follow Claude Code's path patterns", () => {
  const glob = globToRegExp("packages/{api,web}/**/*.{ts,tsx}");
  assert.ok(glob.test("packages/api/src/a.ts"));
  assert.ok(glob.test("packages/web/b.tsx"));
  assert.ok(!glob.test("packages/data/a.ts"));
  assert.ok(!glob.test("packages/api/a.js"));
  assert.ok(globToRegExp("scripts/**").test("scripts/deep/x.sh"));
  assert.ok(globToRegExp("**/*.service.ts").test("a.service.ts"));
  assert.ok(globToRegExp("**/*.service.ts").test("x/y/a.service.ts"));
  assert.ok(!globToRegExp("src/*.ts").test("src/a/b.ts"));
  assert.ok(globToRegExp("a.[jt]s").test("a.ts"));
});

test("front matter: block list, inline list, single value, and heading fallback", () => {
  assert.equal(parseRule("r.md", TS_RULE).globs.length, 2);
  assert.equal(parseRule("r.md", TS_RULE).description, "TypeScript rules.");
  assert.equal(parseRule("r.md", '---\npaths: ["a/**", \'b/*.ts\']\n---\nx').globs.length, 2);
  assert.equal(parseRule("r.md", "---\npaths: src/**\n---\nx").globs[0].test("src/a/b"), true);
  const plain = parseRule("r.md", "# Database rules\n\nUse indexes.");
  assert.deepEqual([plain.description, plain.globs.length, plain.body], ["Database rules", 0, "# Database rules\n\nUse indexes."]);
});

test("touched files come from read paths, edit headers and multi-path searches", () => {
  const cwd = "/repo";
  assert.deepEqual(touchedFiles({ toolName: "read", input: { path: "src/a.ts:10-20" } }, cwd), ["/repo/src/a.ts"]);
  assert.deepEqual(touchedFiles({ toolName: "grep", input: { path: "src;!**/*.test.ts" } }, cwd), ["/repo/src", "/repo/**/*.test.ts"]);
  assert.deepEqual(
    touchedFiles({ toolName: "edit", input: { input: "[src/a.ts#1A2B]\nPUT 1.=1:\n+x\n[/abs/b.ts#FFFF]\nCUT 2" } }, cwd),
    ["/repo/src/a.ts", "/abs/b.ts"],
  );
  assert.deepEqual(touchedFiles({ toolName: "read", input: { path: "https://example.com/a" } }, cwd), []);
  assert.deepEqual(touchedFiles({ toolName: "bash", input: { command: "cat src/a.ts" } }, cwd), []);
});

test("a scoped rule arrives once, with the file that triggered it", () => {
  const root = repo({ ".claude/rules/typescript.md": TS_RULE, "packages/api/src/a.ts": "" });
  const seen = new Set<string>();

  const first = rulesToDeliver([join(root, "packages/api/src/a.ts")], seen, loadRepoRules);
  const again = rulesToDeliver([join(root, "packages/api/src/b.ts")], seen, loadRepoRules);
  const other = rulesToDeliver([join(root, "packages/data/c.ts")], new Set(), loadRepoRules);

  assert.match(first, /^Repository rule \.claude\/rules\/typescript\.md applies to packages\/api\/src\/a\.ts\. Follow it:/);
  assert.match(first, /No `as` casts\./);
  assert.equal(again, "");
  assert.equal(other, "");
});

test("unscoped rules are indexed once, not inlined", () => {
  const root = repo({
    ".claude/rules/database.md": "---\ndescription: MongoDB queries.\n---\n" + "Long rule. ".repeat(500),
    ".claude/rules/risk-zones/sends.md": "# Sends and idempotency\n\nPersist before send.",
  });
  const seen = new Set<string>();

  const first = rulesToDeliver([join(root, "app/page.tsx")], seen, loadRepoRules);
  const again = rulesToDeliver([join(root, "lib/x.ts")], seen, loadRepoRules);

  assert.equal(
    first,
    [
      "This repository keeps rules in .claude/rules that omp does not load by itself.",
      "Before editing, read the ones that apply to your task:",
      "- .claude/rules/database.md — MongoDB queries.",
      "- .claude/rules/risk-zones/sends.md — Sends and idempotency",
    ].join("\n"),
  );
  assert.equal(again, "");
});

test("files outside a repository, or in one without rules, add nothing", () => {
  const root = repo({ "src/a.ts": "" });
  assert.equal(rulesToDeliver([join(root, "src/a.ts")], new Set(), loadRepoRules), "");
  assert.equal(rulesToDeliver(["/definitely/not/a/repo/file.ts"], new Set(), loadRepoRules), "");
});

test("the extension returns additionalContext per session", () => {
  const root = repo({ ".claude/rules/typescript.md": TS_RULE });
  let handler: ((event: { toolName: string; input?: Record<string, unknown> }, ctx: { cwd: string; sessionManager?: object }) => unknown) | undefined;
  forgeRepoRules({ on: (_name, h) => (handler = h) });
  assert.ok(handler);
  const event = { toolName: "read", input: { path: "packages/web/x.tsx" } };
  const sessionA = {};
  const sessionB = {};

  const a1 = handler(event, { cwd: root, sessionManager: sessionA }) as { additionalContext: string } | undefined;
  const a2 = handler(event, { cwd: root, sessionManager: sessionA });
  const b1 = handler(event, { cwd: root, sessionManager: sessionB }) as { additionalContext: string } | undefined;

  assert.match(a1?.additionalContext ?? "", /typescript\.md applies to packages\/web\/x\.tsx/);
  assert.equal(a2, undefined);
  assert.equal(b1?.additionalContext, a1?.additionalContext);
});
