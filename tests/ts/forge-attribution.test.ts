// Run with: node --test tests/ts/*.test.ts
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";

import forgeAttribution, { violation } from "../../src/agent_forge/core/omp/extensions/forge-attribution.ts";

type Case = { name: string; command: string; files?: Record<string, string>; blocked: boolean };

// Shared with tests/test_attribution.py: both implementations must agree on every case.
const cases: Case[] = JSON.parse(readFileSync(new URL("../attribution-cases.json", import.meta.url), "utf8"));

for (const c of cases) {
  test(`shared case: ${c.name}`, () => {
    const cwd = mkdtempSync(join(tmpdir(), "forge-attribution-"));
    for (const [name, text] of Object.entries(c.files ?? {})) writeFileSync(join(cwd, name), text);

    const reason = violation(c.command, cwd);

    assert.equal(reason !== null, c.blocked);
    if (reason) assert.match(reason, /^Blocked by forge: this commit or pull request carries AI attribution/);
  });
}

test("the extension blocks only bash calls that carry attribution", () => {
  let handler: ((event: { toolName: string; input?: Record<string, unknown> }, ctx: { cwd: string }) => unknown) | undefined;
  forgeAttribution({ on: (_name, h) => (handler = h) });
  assert.ok(handler);
  const commit = 'git commit -m "x\n\nCo-authored-by: Claude <noreply@anthropic.com>"';

  const blocked = handler({ toolName: "bash", input: { command: commit } }, { cwd: "/tmp" }) as { block: boolean; reason: string };

  assert.equal(blocked.block, true);
  assert.match(blocked.reason, /\("Co-authored-by: Claude <noreply@anthropic\.com>"\)/);
  assert.equal(handler({ toolName: "write", input: { command: commit } }, { cwd: "/tmp" }), undefined);
  assert.equal(handler({ toolName: "bash", input: { command: "git commit -m ok" } }, { cwd: "/tmp" }), undefined);
});

const TRAILER = "Co-authored-by: Claude <noreply@anthropic.com>";

type Decision = { block?: boolean; reason?: string } | undefined;
type Handler = (event: { toolName: string; input?: Record<string, unknown> }, ctx: { cwd: string }) => Decision;

function extension(): Handler {
  let handler: unknown;
  forgeAttribution({ on: (_name, h) => (handler = h) });
  assert.ok(typeof handler === "function");
  const typed: Handler = handler as Handler; // the extension returns {block, reason} or undefined, as every tool_call handler of forge
  return typed;
}

// An eval cell reaches tool_call as {language, code}: the shape of a real omp session transcript.
const evalCell = (code: string) => ({ toolName: "eval", input: { language: "py", code } });

test("an eval cell that commits with the commit helper is held to the same rule", () => {
  const handler = extension();
  const blocked: [string, string][] = [
    ["a body line (Python)", `d = await commit.draft()\nawait d.commit("fix: x", ["- y", "${TRAILER}"])`],
    ["the subject", `d = await commit.draft()\nawait d.commit("${TRAILER}")`],
    ["a triple-quoted body", `d = await commit.draft()\nawait d.commit("x", """a\n\n${TRAILER}""")`],
    ["an escaped newline in the body", `d = await commit.draft()\nawait d.commit("x", "a\\n\\n${TRAILER}")`],
    ["single quotes", `d = await commit.draft()\nawait d.commit('x', ['${TRAILER}'])`],
    ["JavaScript", `const d = await commit.draft();\nawait d.commit("fix: x", { body: ["🤖 Generated with Claude Code"] });`],
    ["a template literal", "const d = await commit.draft();\nawait d.commit(`x`, { body: [`" + TRAILER + "`] });"],
  ];

  for (const [name, code] of blocked) {
    const decision = handler(evalCell(code), { cwd: "/tmp" });
    assert.equal(decision?.block, true, name);
    assert.match(decision?.reason ?? "", /^Blocked by forge: this commit or pull request carries AI attribution \(/, name);
  }
  assert.match(handler(evalCell(blocked[0][1]), { cwd: "/tmp" })?.reason ?? "", /\("Co-authored-by: Claude <noreply@anthropic\.com>"\)/);
});

test("an eval cell with no attribution, or that does not commit, is left alone", () => {
  const handler = extension();
  const allowed = [
    'd = await commit.draft()\nawait d.commit("feat: x", ["- y"])',
    'd = await commit.draft()\nawait d.commit("x", ["Co-authored-by: Jane Doe <jane@example.com>"])',
    'd = await commit.draft()\nawait d.commit("docs: say Co-authored-by: Claude is refused")',
    `print("${TRAILER}")`, // the text without a commit
    `cur.execute("insert into notes values (?)", ("${TRAILER}",))\nconn.commit()`, // a database commit takes no message
  ];

  for (const code of allowed) assert.equal(handler(evalCell(code), { cwd: "/tmp" }), undefined, code);
  assert.equal(handler({ toolName: "eval", input: {} }, { cwd: "/tmp" }), undefined);
  assert.equal(handler({ toolName: "read", input: { code: `d.commit("${TRAILER}")` } }, { cwd: "/tmp" }), undefined);
});
