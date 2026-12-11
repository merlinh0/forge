/**
 * forge: record how the agent verified its change before each commit, and in enforce mode refuse a commit with no
 * verification at all.
 *
 * Evidence, per session: the review or verify skill read, `forge checklist match` run, or a test, lint or type-check
 * command that succeeded, not one omp moved to the background and left running (forge-verification.json lists the skills
 * and the commands). Each `git commit` in a bash call, and
 * each call of the eval `commit` helper, appends a line to verification.jsonl in forge's state directory:
 *   {at, cwd, repo, session, evidence, mode, outcome, sha, via} (+ optOut, allowedBy, blocks).
 * `outcome` is committed, not-committed or unknown, from HEAD before and after the call; `sha` is HEAD after a commit.
 *
 * The mode comes from [guards] in forge.toml (through forge-guards.json):
 * - off: nothing runs. observe: log only, never block.
 * - enforce: a commit with no evidence is blocked, and the reason says what to run. It goes through when its message
 *   says `Verification: none (<reason>)`, and after `maxBlocksPerSession` blocks in a session, so an agent never gets stuck.
 *
 * Best effort: a commit written in a way forge-lib/shell.ts does not read is not seen, and evidence is per agent session
 * (a subagent's test run does not count for the agent that commits).
 * Installed by `forge sync`; edit forge's copy, not the one in ~/.omp/agent/extensions.
 */
import { spawnSync } from "node:child_process";

import attribution from "./forge-attribution.json" with { type: "json" };
import { messageTexts } from "./forge-attribution.ts";
import { failOpen, loadConfig, logTo, now, sessionOf, stateDir, track } from "./forge-lib/guards.ts";
import type { Ctx, GuardConfig, Logger } from "./forge-lib/guards.ts";
import { afterCd, commandsDeep, commandWords, gitCall, resolveWord } from "./forge-lib/shell.ts";
import data from "./forge-verification.json" with { type: "json" };

type ToolEvent = {
  toolName: string;
  toolCallId?: string;
  input?: Record<string, unknown>;
  isError?: boolean;
  details?: { async?: { state?: string } };
};
type Api = Logger & { on(event: "tool_call" | "tool_result", handler: (event: ToolEvent, ctx: Ctx) => unknown): void };
export type Deps = { config?: GuardConfig; logDir?: string };

type Commit = { dir: string; evidence: string[]; texts: string[]; via: "bash" | "eval" };
type Outcome = "committed" | "not-committed" | "unknown";
type Pending = { record: Record<string, unknown>; head: string | null; dir: string };

type Warn = (message: string) => void;
const GIT_TIMEOUT_MS = 5_000; // unmeasured: `rev-parse` and `remote get-url` only read the repository
const MAX_REASON = 200; // characters of an opt-out reason kept in the log: one line stays well under PIPE_BUF, so concurrent appends do not interleave
const REMOTE = /^(?:[\w+.-]+:\/\/[^/]+\/|[\w.-]+@[\w.-]+:)([\w.-]+)\/([\w.-]+?)(?:\.git)?\/?$/;

const OPT_OUT = new RegExp(data.optOut, "i");
const EVAL_COMMIT = new RegExp(attribution.evalCommit); // shared with forge-attribution: one idea of "a commit made through the eval helper"
const COMMANDS = Object.entries(data.commands).map(([kind, patterns]) => ({
  kind,
  patterns: patterns.map(p => new RegExp(`^${data.runner}(?:${p})`)),
}));
const SKILLS = Object.entries(data.skills).map(([kind, names]) => {
  const name = names.map(n => n.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|");
  return { kind, read: new RegExp(`^skill://(?:${name})(?:[/:?#]|$)|(?:^|/)(?:${name})/SKILL\\.md(?::[^/]*)?$`, "i") };
});

export default function forgeVerification(pi: Api, deps: Deps = {}): void {
  const mode = (deps.config ?? loadConfig()).verification;
  if (mode === "off") return;
  const log = logTo(pi, deps.logDir ?? stateDir(), "verification.jsonl");
  const warn: Warn = message => pi.logger?.error?.(message);
  // Keyed by session id: `/new` starts a new id on the same manager, and its evidence starts over.
  const sessions = new Map<string, { evidence: Set<string>; blocks: number }>();
  const pending = new Map<string, Pending>(); // commits in flight, by toolCallId
  const session = (ctx: Ctx) => {
    const id = sessionOf(ctx) ?? "";
    let state = sessions.get(id);
    if (!state) sessions.set(id, (state = { evidence: new Set(), blocks: 0 }));
    return state;
  };

  pi.on(
    "tool_call",
    failOpen(log, mode, "tool_call", (event: ToolEvent, ctx: Ctx) => {
      const commit = findCommit(event, ctx.cwd);
      if (!commit) return undefined;
      const state = session(ctx);
      const evidence = [...new Set([...state.evidence, ...commit.evidence])];
      const optOut = OPT_OUT.exec(commit.texts.join("\n"))?.[1].trim().slice(0, MAX_REASON) ?? null;
      const record: Record<string, unknown> = {
        at: now(),
        cwd: commit.dir,
        repo: repoOf(commit.dir, warn),
        session: sessionOf(ctx),
        evidence,
        mode,
      };
      if (mode === "enforce" && !evidence.length) {
        if (!optOut && state.blocks < data.maxBlocksPerSession) {
          state.blocks++;
          log({ ...record, outcome: "blocked", sha: null, via: commit.via, blocks: state.blocks });
          return { block: true, reason: blockedReason(state.blocks) };
        }
        record.allowedBy = optOut ? "opt-out" : "block-limit";
      }
      if (optOut) record.optOut = optOut;
      if (!event.toolCallId) {
        log({ ...record, via: commit.via, outcome: "unknown", sha: null }); // nothing to pair the result with
        return undefined;
      }
      track(pending, event.toolCallId, { record: { ...record, via: commit.via }, head: head(commit.dir, warn), dir: commit.dir }, log, mode);
      return undefined;
    }),
  );

  pi.on(
    "tool_result",
    failOpen(log, mode, "tool_result", (event: ToolEvent, ctx: Ctx) => {
      const call = event.toolCallId ? pending.get(event.toolCallId) : undefined;
      if (call && event.toolCallId) {
        pending.delete(event.toolCallId);
        const after = head(call.dir, warn);
        const outcome = outcomeOf(call.head, after, event);
        log({ ...call.record, outcome, sha: outcome === "committed" ? after : null });
      }
      // The evidence of this call counts for the next commit, once it succeeded: a job still running has not.
      if (event.isError !== true && !inBackground(event)) learn(session(ctx).evidence, event);
      return undefined;
    }),
  );
}

/** The commit a tool call makes: a `git commit` in a bash command, or a call of the eval `commit` helper. */
export function findCommit(event: ToolEvent, cwd: string): Commit | null {
  const input = event.input ?? {};
  if (event.toolName === "eval" && typeof input.code === "string" && EVAL_COMMIT.test(input.code)) {
    return { dir: cwd, evidence: [], texts: [input.code], via: "eval" };
  }
  if (event.toolName !== "bash" || typeof input.command !== "string") return null;
  let here = cwd;
  let chain: string[] = []; // what ran before in this command line, chained by `&&`: it ran, or the commit does not
  for (const simple of commandsDeep(input.command)) {
    if (simple.join !== "&&") chain = [];
    const call = gitCall(simple.words);
    if (call?.sub === "commit" && !call.args.some(a => a === "--dry-run" || a === "-h" || a === "--help")) {
      const dir = call.dir === undefined ? here : resolveWord(call.dir, here);
      return { dir, evidence: [...new Set(chain)], texts: messageTexts(input.command, dir), via: "bash" };
    }
    here = afterCd(simple.words, here);
    chain.push(...evidenceOf(simple.words));
  }
  return null;
}

/** Which kinds of evidence a command is: test, lint, typecheck or checklist. */
export function evidenceOf(words: string[]): string[] {
  const text = commandWords(words).join(" ");
  return COMMANDS.filter(c => c.patterns.some(re => re.test(text))).map(c => c.kind);
}

/** What a call that succeeded shows the agent did: read the review or verify skill, or ran a check. */
function learn(evidence: Set<string>, event: ToolEvent): void {
  const input = event.input ?? {};
  if (event.toolName === "read" && typeof input.path === "string") {
    for (const path of input.path.split(";")) for (const skill of SKILLS) if (skill.read.test(path.trim())) evidence.add(skill.kind);
  } else if (event.toolName === "bash" && typeof input.command === "string") {
    for (const simple of commandsDeep(input.command)) for (const kind of evidenceOf(simple.words)) evidence.add(kind);
  }
}

/** omp moved the call to the background and it is still running: the result that came back is not its result. */
const inBackground = (event: ToolEvent): boolean => event.details?.async?.state === "running";

/** Whether the commit happened, from HEAD before and after the call, whatever else the command line did. */
function outcomeOf(before: string | null, after: string | null, event: ToolEvent): Outcome {
  if (inBackground(event)) return "unknown"; // HEAD may not have moved yet
  if (after) return after === before ? "not-committed" : "committed";
  return event.isError === true ? "not-committed" : "unknown";
}

function blockedReason(blocks: number): string {
  return (
    "Blocked by forge: no verification before this commit. Do at least one of: run the repo's tests, lint or type-check; " +
    "run `forge checklist match --base <base>` and read skill://review; follow the repo's verify skill (skill://verify). " +
    "Then run the commit again. Nothing to verify (docs only, no checks exist)? Put `Verification: none (<reason>)` in the commit message. " +
    `(Block ${blocks} of ${data.maxBlocksPerSession}: after ${data.maxBlocksPerSession} blocks in a session forge lets the commit through.)`
  );
}

/** A git command's output, or null when it exits non-zero (no HEAD yet, no remote). One that could not run at all is reported. */
function git(dir: string, warn: Warn, ...args: string[]): string | null {
  const run = spawnSync("git", ["-C", dir, ...args], { encoding: "utf8", timeout: GIT_TIMEOUT_MS });
  if (run.error) warn(`forge verification: git ${args.join(" ")} in ${dir}: ${run.error.message}`); // timed out, or no git
  return run.status === 0 ? run.stdout.trim() : null;
}

const head = (dir: string, warn: Warn): string | null => git(dir, warn, "rev-parse", "HEAD");

/** `owner/name` from the origin remote, or null when there is none to read. */
function repoOf(dir: string, warn: Warn): string | null {
  const found = REMOTE.exec(git(dir, warn, "remote", "get-url", "origin") ?? "");
  return found ? `${found[1]}/${found[2]}` : null;
}
