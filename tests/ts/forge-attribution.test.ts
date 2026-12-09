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
