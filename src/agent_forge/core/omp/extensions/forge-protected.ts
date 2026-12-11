/**
 * forge: keep an agent's edits away from the files that judge its change: the forge profile (rules, skills, checklist,
 * bench suites), what forge installs into omp, instruction files (CLAUDE.md, AGENTS.md, .claude, .cursor/rules), CI
 * workflows, and lint, type-check and test configuration. forge-protected.json lists them, by class.
 *
 * A write is seen in the `edit`, `write`, `ast_edit` and `apply_patch` tools, and in bash on a best-effort basis: a
 * redirection, `tee`, `sed -i`, `mv`, `rm`, `cp` and a few more (forge-lib/shell.ts reads the command; a script, an
 * interpreter or an eval cell that writes the file is not seen). Paths are resolved, symlinks followed, before they are
 * matched. pyproject.toml is not protected: its `[tool.ruff]` table cannot be told from the rest of the file.
 *
 * The mode comes from [guards] in forge.toml (through forge-guards.json):
 * - off: nothing runs.
 * - observe: the write goes through; protected.jsonl in forge's state directory gets a line per path, and the agent is
 *   told, once per file, that it is a protected check.
 * - enforce: the write is blocked unless omp was started with FORGE_ALLOW_RULE_EDITS=1 (the brief opts in). The variable is
 *   read once, when this module loads: a command the agent runs cannot opt itself in by exporting it afterwards.
 * Installed by `forge sync`; edit forge's copy, not the one in ~/.omp/agent/extensions.
 */
import { realpathSync } from "node:fs";
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from "node:path";

import { failOpen, loadConfig, logTo, now, sessionOf, stateDir, track } from "./forge-lib/guards.ts";
import type { Ctx, Env, GuardConfig, Log, Logger } from "./forge-lib/guards.ts";
import { afterCd, commandsDeep, commandWords, gitCall, resolveWord } from "./forge-lib/shell.ts";
import { globToRegExp, touchedFiles } from "./forge-repo-rules.ts";
import data from "./forge-protected.json" with { type: "json" };

type ToolEvent = { toolName: string; toolCallId?: string; input?: Record<string, unknown>; isError?: boolean };
type Api = Logger & { on(event: "tool_call" | "tool_result", handler: (event: ToolEvent, ctx: Ctx) => unknown): void };
export type Deps = { config?: GuardConfig; logDir?: string; env?: Env };

export type Hit = { path: string; class: string; description: string };
export type Rule = { class: string; description: string; roots: string[] | null; globs: RegExp[] };
type Pending = { base: Record<string, unknown>; hits: Hit[]; decision: string };

const PATCH_PATH = [
  /^MV[ \t]+(.+?)[ \t]*$/gm, // edit, hashline: write the edited file to DEST, then delete the source
  /^\*\*\* (?:Add File|Update File|Delete File|Move to|Edit File):[ \t]*(.+?)[ \t]*$/gm, // apply_patch and sloppy
];
const HASHLINE_PATH = /^\[(.+?)#[0-9A-Fa-f]{4}\]$/; // `write` accepts a copied `[path#TAG]` header as its path
const STARTED_WITH = process.env.FORGE_ALLOW_RULE_EDITS; // see above: not read again per call

export default function forgeProtected(pi: Api, deps: Deps = {}): void {
  const config = deps.config ?? loadConfig();
  const mode = config.protected;
  if (mode === "off") return;
  const env = deps.env ?? { FORGE_ALLOW_RULE_EDITS: STARTED_WITH };
  const log = logTo(pi, deps.logDir ?? stateDir(), "protected.jsonl");
  const rules = compileRules(config);
  const told = new Map<string, Set<string>>(); // observe mode names each file to the agent once per session
  const pending = new Map<string, Pending>(); // writes in flight, by toolCallId

  pi.on(
    "tool_call",
    failOpen(log, mode, "tool_call", (event: ToolEvent, ctx: Ctx) => {
      const hits = protectedWrites(event, ctx.cwd, rules);
      if (!hits.length) return undefined;
      const base = { at: now(), mode, session: sessionOf(ctx), cwd: ctx.cwd, tool: event.toolName };
      if (mode === "enforce" && env.FORGE_ALLOW_RULE_EDITS !== "1") {
        for (const hit of hits) log({ ...base, path: hit.path, class: hit.class, decision: "blocked", written: false });
        return { block: true, reason: blockedReason(hits) };
      }
      const call = { base, hits, decision: mode === "enforce" ? "allowed" : "observed" };
      if (!event.toolCallId) {
        record(log, call, null);
        return undefined;
      }
      track(pending, event.toolCallId, call, log, mode);
      return undefined;
    }),
  );

  pi.on(
    "tool_result",
    failOpen(log, mode, "tool_result", (event: ToolEvent, ctx: Ctx) => {
      const call = event.toolCallId ? pending.get(event.toolCallId) : undefined;
      if (!call || !event.toolCallId) return undefined;
      pending.delete(event.toolCallId);
      record(log, call, event.isError !== true);
      // Opted in: the brief already knows. A failed write changed nothing; the note comes with the retry that lands.
      if (call.decision !== "observed" || event.isError === true) return undefined;
      const id = sessionOf(ctx) ?? "";
      const seen = told.get(id) ?? new Set<string>();
      told.set(id, seen);
      const fresh = call.hits.filter(hit => !seen.has(hit.path));
      for (const hit of fresh) seen.add(hit.path);
      return fresh.length ? { additionalContext: observedNote(fresh) } : undefined;
    }),
  );
}

/** One log line per protected path; `written` is what the tool reported, null when the call carried no id to ask. */
function record(log: Log, call: Pending, written: boolean | null): void {
  for (const hit of call.hits) log({ ...call.base, path: hit.path, class: hit.class, decision: call.decision, written });
}

export type ClassSpec = { class: string; description: string; under?: string; globs: string[] };

/** The classes of forge-protected.json with their globs compiled, and their roots (the profile, the agent directory) filled in. */
export function compileRules(config: Pick<GuardConfig, "profile" | "agentDir">, classes: ClassSpec[] = data.classes): Rule[] {
  const roots: Record<string, string> = { profile: config.profile, agentDir: config.agentDir };
  return classes.map(c => {
    const under = c.under ?? null;
    if (under !== null && !Object.hasOwn(roots, under)) throw new Error(`forge-protected.json: class ${c.class}: unknown root ${under}`);
    // A glob `dir/**` also names `dir`, so that `rm -r dir` is seen.
    const globs = c.globs.flatMap(g => (g.endsWith("/**") ? [g, g.slice(0, -3)] : [g]));
    return {
      class: c.class,
      description: c.description,
      roots: under === null ? null : [...new Set([roots[under], realPath(roots[under])])],
      globs: globs.map(g => new RegExp(globToRegExp(g).source, "i")), // a file system that ignores case writes CLAUDE.md through claude.md
    };
  });
}

/** The protected files a tool call writes. */
export function protectedWrites(event: ToolEvent, cwd: string, rules: Rule[]): Hit[] {
  const hits = new Map<string, Hit>();
  for (const path of writtenPaths(event, cwd)) {
    const hit = classify(path, rules);
    if (hit && !hits.has(hit.path)) hits.set(hit.path, hit);
  }
  return [...hits.values()];
}

/** The files a tool call writes, moves or deletes, as absolute paths. Reads are not listed. */
export function writtenPaths(event: ToolEvent, cwd: string): string[] {
  const input = event.input ?? {};
  if (event.toolName === "bash") return typeof input.command === "string" ? bashWrites(input.command, cwd) : [];
  if (!data.tools.includes(event.toolName)) return [];
  const paths = touchedFiles(event, cwd);
  const patch = typeof input.input === "string" ? input.input : "";
  for (const pattern of PATCH_PATH) for (const match of patch.matchAll(pattern)) paths.push(resolveWord(unquote(match[1]), cwd));
  if (typeof input.path === "string") {
    const copied = HASHLINE_PATH.exec(input.path.trim());
    if (copied) paths.push(resolveWord(copied[1], cwd));
  }
  if (Array.isArray(input.edits)) {
    for (const edit of input.edits) if (typeof edit?.rename === "string") paths.push(resolveWord(edit.rename, cwd)); // patch mode
  }
  return paths;
}

const unquote = (word: string): string => word.replace(/^(["'])(.*)\1$/, "$2");

/** The files a bash command writes, best effort: redirections, and the operands of the commands forge-protected.json lists. */
export function bashWrites(command: string, cwd: string): string[] {
  let here = cwd;
  const paths = new Set<string>();
  for (const simple of commandsDeep(command)) {
    for (const target of simple.writes) paths.add(resolveWord(target, here));
    for (const path of writtenOperands(simple.words, here)) paths.add(path);
    here = afterCd(simple.words, here);
  }
  return [...paths];
}

/** The files a command's operands write, as absolute paths: `rm a b`, `cp src dest`, `sed -i s/x/y/ file`, `git rm file`. */
function writtenOperands(words: string[], here: string): string[] {
  const w = commandWords(words);
  const git = gitCall(w);
  const verb = git ? `git ${git.sub}` : basename(w[0] ?? "");
  const args = (git ? git.args : w.slice(1)).filter(a => a !== "");
  const operands = args.filter(a => !a.startsWith("-"));
  const inPlace = args.some(a => /^-[a-zA-Z]*i/.test(a) || a.startsWith("--in-place"));
  let written: string[] = [];
  if (verb === "dd") written = args.filter(a => a.startsWith("of=")).map(a => a.slice(3));
  else if (data.bash.every.includes(verb)) written = operands;
  else if (data.bash.last.includes(verb)) written = operands.slice(-1);
  else if (inPlace && data.bash.inPlace.includes(verb)) written = operands;
  const base = git?.dir === undefined ? here : resolveWord(git.dir, here);
  return written.map(path => resolveWord(path, base));
}

/** The class of a path, looked up by the path as written and by where it really is (symlinks followed). */
export function classify(path: string, rules: Rule[]): Hit | null {
  const candidates = [...new Set([resolve(path), realPath(path)])];
  for (const rule of rules) {
    for (const candidate of candidates) {
      for (const root of rule.roots ?? [null]) {
        const subject = root === null ? candidate : inside(root, candidate);
        if (subject !== null && rule.globs.some(glob => glob.test(subject))) {
          return { path: candidate, class: rule.class, description: rule.description };
        }
      }
    }
  }
  return null;
}

/** `path` relative to `root`, with `/` separators, or null when it is not inside. */
function inside(root: string, path: string): string | null {
  const rel = relative(root, path);
  return rel === ".." || rel.startsWith(`..${sep}`) || isAbsolute(rel) ? null : rel.split(sep).join("/");
}

/** realpath of the longest part of `path` that exists, followed by the rest: a file about to be created has no realpath yet. */
function realPath(path: string): string {
  const rest: string[] = [];
  for (let dir = resolve(path); ; dir = dirname(dir)) {
    try {
      return join(realpathSync(dir), ...rest);
    } catch {
      // not there yet: look one level up
    }
    if (dirname(dir) === dir) return resolve(path);
    rest.unshift(basename(dir));
  }
}

function blockedReason(hits: Hit[]): string {
  const files = hits.map(hit => `${hit.path} (${hit.class}: ${hit.description})`).join("; ");
  return (
    `Blocked by forge: ${files} ${hits.length > 1 ? "are protected checks" : "is a protected check"}. ` +
    "Rule files, CI and lint or test config change only with the user's approval, so a change cannot weaken the check that judges it. " +
    "If this edit is part of your task, ask the user to start the session with FORGE_ALLOW_RULE_EDITS=1 (the brief opts in). " +
    "Otherwise leave the file as it is, and say in your reply what you wanted to change and why."
  );
}

function observedNote(hits: Hit[]): string {
  const files = hits.map(hit => `- ${hit.path} (${hit.class}: ${hit.description})`).join("\n");
  return (
    "forge guard (observe mode: the write went through and was logged): the following " +
    `${hits.length > 1 ? "files are protected checks" : "file is a protected check"}. ` +
    "Rule files, CI and lint or test config change only with the user's approval, so a change cannot weaken the check that judges it. " +
    "If your task did not ask for this change, undo it; either way, say in your reply that you changed it and why.\n" +
    files
  );
}
