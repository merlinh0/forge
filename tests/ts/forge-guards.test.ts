// Run with: node --test tests/ts/*.test.ts
import assert from "node:assert/strict";
import { copyFileSync, mkdirSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { pathToFileURL } from "node:url";

import { failOpen, loadConfig, logTo, stateDir, track } from "../../src/agent_forge/core/omp/extensions/forge-lib/guards.ts";
import { readLines, tmp, withoutTime } from "./guard-helpers.ts";

const GOOD = { version: 1, verification: "observe", protected: "enforce", profile: "/home/me/.config/forge/profile", agentDir: "/home/me/.omp/agent" };

function configFile(config: Record<string, unknown>): string {
  const file = join(tmp(), "forge-guards.json");
  writeFileSync(file, JSON.stringify(config));
  return file;
}

test("the config is what forge sync wrote", () => {
  assert.deepEqual(loadConfig(configFile(GOOD)), {
    verification: "observe",
    protected: "enforce",
    profile: "/home/me/.config/forge/profile",
    agentDir: "/home/me/.omp/agent",
  });
});

test("a missing or wrong config stops the extension from loading, and says how to fix it", () => {
  const missing = join(tmp(), "nope.json");
  const notJson = join(tmp(), "bad.json");
  writeFileSync(notJson, "{not json");
  const cases: [string, RegExp][] = [
    // assert.throws tests "Error: <message>", so no `^` anchor.
    [missing, /forge-guards\.json: cannot read it \(.*ENOENT.*\)\. Run `forge sync` \(.*nope\.json\)\./],
    [notJson, /forge-guards\.json: cannot read it \(.*JSON.*\)\. Run `forge sync` \(.*bad\.json\)\./],
    [configFile({ ...GOOD, verification: "strict" }), /verification must be off, observe or enforce, got "strict"\. Run `forge sync`/],
    [configFile({ ...GOOD, protected: undefined }), /protected must be off, observe or enforce, got undefined/],
    [configFile({ ...GOOD, profile: "" }), /profile must be a path/],
    [configFile({ ...GOOD, agentDir: 3 }), /agentDir must be a path/],
    [configFile({ ...GOOD, version: 2 }), /version must be 1, got 2/],
  ];
  for (const [file, message] of cases) assert.throws(() => loadConfig(file), message, file);
});

test("the config is read from next to the extensions, wherever they are installed", async () => {
  const source = new URL("../../src/agent_forge/core/omp/extensions/forge-lib/guards.ts", import.meta.url);
  const extensions = tmp("forge-extensions-");
  mkdirSync(join(extensions, "forge-lib"));
  copyFileSync(source, join(extensions, "forge-lib/guards.ts"));
  writeFileSync(join(extensions, "forge-guards.json"), JSON.stringify(GOOD));

  // Dynamic on purpose: the test loads a copy of the module from the layout `forge sync` installs, not from the source tree.
  const installed = await import(pathToFileURL(join(extensions, "forge-lib/guards.ts")).href);

  assert.equal(installed.loadConfig().protected, "enforce");
});

test("the state directory is where forge keeps its own", () => {
  assert.equal(stateDir({ XDG_STATE_HOME: "/xdg" }), "/xdg/forge");
  assert.equal(stateDir({}), join(homedir(), ".local/state/forge"));
  assert.equal(stateDir({ XDG_STATE_HOME: "" }), join(homedir(), ".local/state/forge"));
});

test("the log appends one JSON line per record and creates its directory", () => {
  const dir = join(tmp(), "state/forge");
  const log = logTo({}, dir, "x.jsonl");

  log({ a: 1 });
  log({ b: "two\nlines" });

  assert.deepEqual(readLines(dir, "x.jsonl"), [{ a: 1 }, { b: "two\nlines" }]);
});

test("a log that cannot be written is reported to omp, once per record, and never throws", () => {
  const blocker = join(tmp(), "file");
  writeFileSync(blocker, "");
  const errors: string[] = [];
  const log = logTo({ logger: { error: m => errors.push(m) } }, join(blocker, "state"), "x.jsonl"); // a directory under a file

  log({ a: 1 });
  log({ a: 2 });

  assert.equal(errors.length, 2);
  assert.match(errors[0], /^forge guard: cannot write .*x\.jsonl: /);
  assert.doesNotThrow(() => logTo({}, join(blocker, "state"), "x.jsonl")({ a: 3 })); // no logger either
});

test("failOpen returns the step's answer, and logs a step that throws instead of letting it block the call", () => {
  const dir = tmp();
  const log = logTo({}, dir, "x.jsonl");
  const step = failOpen<{ boom: boolean }>(log, "enforce", "tool_call", event => {
    if (event.boom) throw new Error("bad input");
    return { block: true };
  });

  assert.deepEqual(step({ boom: false }, { cwd: "/" }), { block: true });
  assert.equal(step({ boom: true }, { cwd: "/" }), undefined);
  assert.deepEqual(readLines(dir, "x.jsonl").map(withoutTime), [{ mode: "enforce", phase: "tool_call", error: "bad input" }]);
});

test("calls in flight are limited, and a call dropped for it is logged", () => {
  const dir = tmp();
  const log = logTo({}, dir, "x.jsonl");
  const pending = new Map<string, number>();

  for (let i = 0; i < 257; i++) track(pending, `call-${i}`, i, log, "observe");

  assert.equal(pending.size, 256);
  assert.deepEqual([pending.has("call-0"), pending.has("call-1"), pending.has("call-256")], [false, true, true]);
  assert.deepEqual(readLines(dir, "x.jsonl").map(withoutTime), [
    { mode: "observe", phase: "pending", error: "more than 256 calls in flight: the oldest was dropped" },
  ]);
});
