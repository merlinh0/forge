/**
 * forge: serve a repository's Claude Code rules (`.claude/rules/**`) to omp, which does not load them.
 *
 * - A rule with `paths:` globs: its full text, the first time a session reads or writes a matching file.
 * - Rules without `paths:`: one index (file + description), once per session per repository, so the
 *   agent reads the ones its task needs. Claude Code loads those at start-up; inlining them all would
 *   cost every omp session tens of thousands of tokens in some repositories.
 *
 * Subagents get the same treatment: the factory runs for every session.
 * Installed by `forge sync`; edit forge's copy, not the one in ~/.omp/agent/extensions.
 * Node built-ins only, so it runs under omp and under `node --test`.
 */
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { dirname, join, relative, resolve, sep } from "node:path";

export type Rule = { file: string; description: string; globs: RegExp[]; body: string };
export type RepoRules = { root: string; scoped: Rule[]; unscoped: Rule[] };

type ToolEvent = { toolName: string; input?: Record<string, unknown> };
type Context = { cwd: string; sessionManager?: object };
type Api = { on(event: "tool_call", handler: (event: ToolEvent, ctx: Context) => unknown): void };

const RULES_DIR = join(".claude", "rules");
const CACHE_MS = 30_000; // rules change rarely; re-read at most twice a minute
const PATH_TOOLS: Record<string, true> = { read: true, write: true, grep: true, glob: true, ast_grep: true, ast_edit: true, lsp: true };
const SCHEME = /^[A-Za-z][A-Za-z0-9+.-]+:\//; // https://, skill://, local:/ ... never a file of the repo
const EDIT_HEADER = /^\[(.+?)#[0-9A-Fa-f]{4}\]$/gm; // `[path#TAG]` lines of the edit tool's patch

export default function forgeRepoRules(pi: Api): void {
  const delivered = new WeakMap<object, Set<string>>();
  const fallback = new Set<string>(); // sessions without a sessionManager share one set
  pi.on("tool_call", (event, ctx) => {
    const key = ctx.sessionManager;
    let seen = key ? delivered.get(key) : fallback;
    if (!seen) {
      seen = new Set();
      if (key) delivered.set(key, seen);
    }
    const context = rulesToDeliver(touchedFiles(event, ctx.cwd), seen, loadRepoRules);
    return context ? { additionalContext: context } : undefined;
  });
}

/** Absolute paths of the files a tool call reads or writes. */
export function touchedFiles(event: ToolEvent, cwd: string): string[] {
  const input = event.input ?? {};
  const raw: string[] = [];
  if (event.toolName === "edit" && typeof input.input === "string") {
    for (const match of input.input.matchAll(EDIT_HEADER)) raw.push(match[1]);
  } else if (PATH_TOOLS[event.toolName] && typeof input.path === "string") {
    raw.push(...input.path.split(";"));
  }
  return raw
    .map(p => p.trim().replace(/^!/, ""))
    .filter(p => p && !SCHEME.test(p))
    .map(p => resolve(cwd, stripSelector(p)));
}

/** `src/a.ts:10-20` → `src/a.ts`; a path whose last segment has no colon is unchanged. */
function stripSelector(path: string): string {
  const slash = path.lastIndexOf("/");
  const colon = path.indexOf(":", slash + 1);
  return colon === -1 ? path : path.slice(0, colon);
}

export function rulesToDeliver(files: string[], seen: Set<string>, load: (root: string) => RepoRules | null): string {
  const parts: string[] = [];
  for (const file of files) {
    const root = repoRoot(file);
    const rules = root ? load(root) : null;
    if (!rules) continue;
    const indexKey = `${rules.root}#index`;
    if (rules.unscoped.length && !seen.has(indexKey)) {
      seen.add(indexKey);
      parts.push(indexText(rules));
    }
    const path = relative(rules.root, file).split(sep).join("/");
    for (const rule of rules.scoped) {
      if (seen.has(rule.file) || !rule.globs.some(glob => glob.test(path))) continue;
      seen.add(rule.file);
      parts.push(`Repository rule ${relative(rules.root, rule.file)} applies to ${path}. Follow it:\n\n${rule.body}`);
    }
  }
  return parts.join("\n\n---\n\n");
}

function indexText(rules: RepoRules): string {
  const lines = rules.unscoped.map(r => `- ${relative(rules.root, r.file)}${r.description ? ` — ${r.description}` : ""}`);
  return [
    "This repository keeps rules in .claude/rules that omp does not load by itself.",
    "Before editing, read the ones that apply to your task:",
    ...lines,
  ].join("\n");
}

/** The nearest ancestor holding `.git` (a directory, or a file in a worktree). */
export function repoRoot(file: string): string | null {
  let dir = dirname(file);
  for (;;) {
    if (existsSync(join(dir, ".git"))) return dir;
    const parent = dirname(dir);
    if (parent === dir) return null;
    dir = parent;
  }
}

const cache = new Map<string, { at: number; rules: RepoRules | null }>();

export function loadRepoRules(root: string): RepoRules | null {
  const hit = cache.get(root);
  if (hit && Date.now() - hit.at < CACHE_MS) return hit.rules;
  const dir = join(root, RULES_DIR);
  const rules = existsSync(dir) ? parseRules(root, markdownFiles(dir)) : null;
  cache.set(root, { at: Date.now(), rules });
  return rules;
}

function markdownFiles(dir: string): string[] {
  return readdirSync(dir).flatMap(name => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return markdownFiles(path);
    return name.endsWith(".md") ? [path] : [];
  });
}

function parseRules(root: string, files: string[]): RepoRules {
  const rules = files.sort().map(file => parseRule(file, readFileSync(file, "utf8")));
  return { root, scoped: rules.filter(r => r.globs.length), unscoped: rules.filter(r => !r.globs.length) };
}

/** Reads the `description` and `paths` front matter the way Claude Code rule files write them. */
export function parseRule(file: string, text: string): Rule {
  const match = /^---\r?\n([\s\S]*?)\r?\n---\r?\n?/.exec(text);
  const front = match ? match[1] : "";
  const body = (match ? text.slice(match[0].length) : text).trim();
  const description =
    /^description:\s*(.+)$/m.exec(front)?.[1].trim().replace(/^["']|["']$/g, "") ?? /^#+\s+(.+)$/m.exec(body)?.[1].trim() ?? "";
  return { file, description, globs: pathsOf(front).map(globToRegExp), body };
}

function pathsOf(front: string): string[] {
  // [ \t] rather than \s: \s would cross the line break and read a block list's first item as a single value.
  const inline = /^paths:[ \t]*\[(.*)\][ \t]*$/m.exec(front);
  if (inline) return inline[1].split(",").map(unquote).filter(Boolean);
  const single = /^paths:[ \t]*(\S.*)$/m.exec(front);
  if (single) return [unquote(single[1])];
  const block = /^paths:[ \t]*\r?\n((?:[ \t]+-.*\r?\n?)+)/m.exec(front);
  return block ? block[1].split(/\r?\n/).map(l => unquote(l.replace(/^\s*-\s*/, ""))).filter(Boolean) : [];
}

function unquote(value: string): string {
  return value.trim().replace(/^["']|["']$/g, "");
}

/** Glob → RegExp with `**`, `*`, `?`, `{a,b}` and `[...]`, matched against a repo-relative path. */
export function globToRegExp(glob: string): RegExp {
  let out = "";
  for (let i = 0; i < glob.length; i++) {
    const c = glob[i];
    if (c === "*") {
      if (glob[i + 1] === "*") {
        i++;
        if (glob[i + 1] === "/") {
          i++;
          out += "(?:.*/)?";
        } else out += ".*";
      } else out += "[^/]*";
    } else if (c === "?") out += "[^/]";
    else if (c === "{") {
      const end = glob.indexOf("}", i);
      if (end === -1) out += "\\{";
      else {
        out += `(?:${glob.slice(i + 1, end).split(",").map(part => globToRegExp(part).source.slice(1, -1)).join("|")})`;
        i = end;
      }
    } else if (c === "[") {
      const end = glob.indexOf("]", i + 1);
      if (end === -1) out += "\\[";
      else {
        out += `[${glob.slice(i + 1, end).replace(/^!/, "^")}]`;
        i = end;
      }
    } else out += /[.+^$()|\\/]/.test(c) ? `\\${c}` : c;
  }
  return new RegExp(`^${out}$`);
}
