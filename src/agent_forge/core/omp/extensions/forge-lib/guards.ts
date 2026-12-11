/**
 * What the forge guard extensions (forge-verification.ts, forge-protected.ts) share: their mode, their logs in
 * forge's state directory, and the session they run in.
 *
 * The mode comes from forge-guards.json, which `forge sync` writes from the profile's `[guards]`.
 * Not an extension: omp loads no module from a subdirectory of extensions/.
 * Installed by `forge sync`; edit forge's copy, not the one in ~/.omp/agent/extensions.
 */
import { appendFileSync, mkdirSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

export type Mode = "off" | "observe" | "enforce";
export type GuardConfig = { verification: Mode; protected: Mode; profile: string; agentDir: string };
export type Env = Record<string, string | undefined>;
export type Ctx = { cwd: string; sessionManager?: { getSessionId?(): string } };
export type Logger = { logger?: { error?(message: string): void } };
export type Log = (record: Record<string, unknown>) => void;

const CONFIG_FILE = new URL("../forge-guards.json", import.meta.url);

export const reason = (error: unknown): string => (error instanceof Error ? error.message : String(error));
export const now = (): string => new Date().toISOString();

/** The session a handler runs in: `/new` gives the same manager a new id. */
export const sessionOf = (ctx: Ctx): string | null => ctx.sessionManager?.getSessionId?.() ?? null;

/** forge's state directory, where `forge` keeps its own state: $XDG_STATE_HOME/forge, else ~/.local/state/forge. */
export function stateDir(env: Env = process.env): string {
  return join(env.XDG_STATE_HOME || join(homedir(), ".local", "state"), "forge");
}

/**
 * forge-guards.json as `forge sync` wrote it. A missing or wrong file throws, so omp reports the extension as failed to
 * load: a guard must not fall back to a mode nobody chose.
 */
export function loadConfig(file: URL | string = CONFIG_FILE): GuardConfig {
  const path = file instanceof URL ? fileURLToPath(file) : file;
  // The reason comes first: omp cuts a long extension error short, and the path is the long part.
  const fail = (what: string): never => {
    throw new Error(`forge-guards.json: ${what}. Run \`forge sync\` (${path}).`);
  };
  let data: Record<string, unknown>;
  try {
    data = JSON.parse(readFileSync(path, "utf8"));
  } catch (error) {
    return fail(`cannot read it (${reason(error)})`);
  }
  const mode = (key: string): Mode => {
    const value = data[key];
    return value === "off" || value === "observe" || value === "enforce"
      ? value
      : fail(`${key} must be off, observe or enforce, got ${JSON.stringify(value)}`);
  };
  const text = (key: string): string => {
    const value = data[key];
    return typeof value === "string" && value ? value : fail(`${key} must be a path`);
  };
  if (data.version !== 1) fail(`version must be 1, got ${JSON.stringify(data.version)}`);
  return { verification: mode("verification"), protected: mode("protected"), profile: text("profile"), agentDir: text("agentDir") };
}

/**
 * Appends one JSON line to `<dir>/<name>`. The log is a measurement, not a gate: a failed write is reported to omp's log
 * and the tool call goes on.
 */
export function logTo(pi: Logger, dir: string, name: string): Log {
  const file = join(dir, name);
  return record => {
    try {
      mkdirSync(dir, { recursive: true });
      appendFileSync(file, `${JSON.stringify(record)}\n`);
    } catch (error) {
      pi.logger?.error?.(`forge guard: cannot write ${file}: ${reason(error)}`);
    }
  };
}

/**
 * A handler that cannot break the agent's call: omp blocks a tool call when a handler throws. A bug in the guard is
 * logged as {at, mode, phase, error} (and counted by `forge guards report`) and the call goes on.
 */
export function failOpen<E>(log: Log, mode: Mode, phase: string, step: (event: E, ctx: Ctx) => unknown) {
  return (event: E, ctx: Ctx): unknown => {
    try {
      return step(event, ctx);
    } catch (error) {
      log({ at: now(), mode, phase, error: reason(error) });
      return undefined;
    }
  };
}

const PENDING_LIMIT = 256; // calls in flight per session: unmeasured; a call blocked by another extension never reaches tool_result

/** Remembers a call until its result arrives. Past the limit the oldest is dropped, and said so: its result will not be recorded. */
export function track<V>(pending: Map<string, V>, id: string, value: V, log: Log, mode: Mode): void {
  pending.set(id, value);
  if (pending.size <= PENDING_LIMIT) return;
  pending.delete(pending.keys().next().value as string);
  log({ at: now(), mode, phase: "pending", error: `more than ${PENDING_LIMIT} calls in flight: the oldest was dropped` });
}
