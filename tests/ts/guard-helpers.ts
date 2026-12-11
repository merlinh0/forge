// Helpers shared by the guard extension tests. Not a test file: `node --test tests/ts/*.test.ts` skips it.
import { mkdtempSync, readFileSync, realpathSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

export type Event = { toolName: string; toolCallId?: string; input?: Record<string, unknown>; isError?: boolean; details?: unknown };
export type Ctx = { cwd: string; sessionManager?: { getSessionId(): string } };
export type Handlers = Record<string, (event: Event, ctx: Ctx) => unknown>;
export type Line = Record<string, unknown>;
export type Decision = { block?: boolean; reason?: string; additionalContext?: string } | undefined;

export const tmp = (prefix = "forge-guard-"): string => realpathSync(mkdtempSync(join(tmpdir(), prefix)));
export const session = (id: string, cwd: string): Ctx => ({ cwd, sessionManager: { getSessionId: () => id } });
export const withoutTime = ({ at: _at, ...rest }: Line): Line => rest; // every line has its time; the tests that care read it apart

/** Stands in for omp's extension API: keeps the handlers, and the errors the extension reports to omp's log. */
export function fakeApi() {
  const handlers: Handlers = {};
  const errors: string[] = [];
  const pi = { on: (name: string, handler: Handlers[string]) => (handlers[name] = handler), logger: { error: (m: string) => errors.push(m) } };
  return { pi, handlers, errors };
}

export function readLines(dir: string, name: string): Line[] {
  try {
    return readFileSync(join(dir, name), "utf8").trim().split("\n").filter(Boolean).map(line => JSON.parse(line));
  } catch {
    return []; // nothing was logged
  }
}

let ids = 0;

/** One tool call the way omp makes it: tool_call, the tool runs (`effect`), tool_result. A blocked call never runs. */
export function run(
  handlers: Handlers,
  ctx: Ctx,
  toolName: string,
  input: Record<string, unknown>,
  { effect = () => {}, ...result }: { effect?: () => void; isError?: boolean; details?: unknown } = {},
): { decision: Decision; result: Decision } {
  const event = { toolName, toolCallId: `call-${++ids}`, input };
  const decision = handlers.tool_call(event, ctx) as Decision;
  if (decision?.block) return { decision, result: undefined };
  effect();
  return { decision, result: handlers.tool_result({ ...event, isError: false, ...result }, ctx) as Decision };
}

export const call = (...args: Parameters<typeof run>): Decision => run(...args).decision;
