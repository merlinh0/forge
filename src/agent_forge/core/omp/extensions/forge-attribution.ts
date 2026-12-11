/**
 * forge: refuse a commit or a pull request that carries AI attribution.
 *
 * Blocks a `bash` call running `git commit` or `gh pr create|edit` when its message, or the message
 * file it passes (-F, --file, --body-file), has a `Co-authored-by:` line for an AI or a
 * "Generated with <tool>" footer. Each word of the command is read as a paragraph of its own, so
 * `-m x -m "Co-authored-by: ..."`, `--message=...`, `--trailer "..."` and `--body "..."` are caught.
 * An `eval` cell that commits with the `commit` helper is read the same way, through the string
 * literals it holds. The agent gets the reason and runs the command again without it.
 *
 * The patterns live in forge-attribution.json, shared with forge's Claude Code hook.
 * Installed by `forge sync`; edit forge's copy, not the one in ~/.omp/agent/extensions.
 */
import { readFileSync, statSync } from "node:fs";
import { resolve } from "node:path";

import patterns from "./forge-attribution.json" with { type: "json" };
import { simpleCommands } from "./forge-lib/shell.ts";

type ToolEvent = { toolName: string; input?: Record<string, unknown> };
type Api = { on(event: "tool_call", handler: (event: ToolEvent, ctx: { cwd: string }) => unknown): void };

const COMMANDS = patterns.commands.map(p => new RegExp(p, "i"));
const MESSAGE_FILE = new RegExp(patterns.messageFileFlag, "gi");
const LINE_BREAK = new RegExp(patterns.lineBreak); // real newlines, and `\n` typed inside a quoted -m message
const ATTRIBUTION = patterns.attribution.map(p => new RegExp(p, "i"));
const OPTION_PREFIXES = patterns.optionPrefixes.map(p => new RegExp(p)); // the option in front of an attached value: --trailer=x, -m"x", -am"x"
const EVAL_COMMIT = new RegExp(patterns.evalCommit); // a call of the eval `commit` helper, not a database commit()
// The strings of an eval cell, Python and JavaScript: triple-quoted, double- and single-quoted, template literals.
const STRING_LITERAL = /"""[\s\S]*?"""|'''[\s\S]*?'''|"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`/g;

export default function forgeAttribution(pi: Api): void {
  pi.on("tool_call", (event, ctx) => {
    const input = event.input ?? {};
    let reason: string | null = null;
    if (event.toolName === "bash" && typeof input.command === "string") reason = violation(input.command, ctx.cwd);
    else if (event.toolName === "eval" && typeof input.code === "string") reason = evalViolation(input.code);
    return reason ? { block: true, reason } : undefined;
  });
}

/** The command itself, and the text of each message file it passes (-F, --file, --body-file). */
export function messageTexts(command: string, cwd: string): string[] {
  const texts = [command];
  for (const match of command.matchAll(MESSAGE_FILE)) {
    const file = resolve(cwd, match[1].replace(/^["']|["']$/g, ""));
    try {
      if (statSync(file).isFile()) texts.push(readFileSync(file, "utf8"));
    } catch {
      // Not a readable file (stdin "-", a missing path): the command itself was still checked.
    }
  }
  return texts;
}

/** Why the command must not run, or null when it carries no AI attribution. */
export function violation(command: string, cwd: string): string | null {
  if (!COMMANDS.some(re => re.test(command))) return null;
  // Each word is a paragraph of its own: `-m x -m "Co-authored-by: ..."` has its trailer in the middle of a line.
  const words = simpleCommands(command).flatMap(c => c.words);
  return attributionIn([...messageTexts(command, cwd), ...words.flatMap(word => [word, ...OPTION_PREFIXES.map(re => word.replace(re, ""))])]);
}

/** Why an eval cell must not run: it commits with the `commit` helper, and a string it holds carries AI attribution. */
export function evalViolation(code: string): string | null {
  if (!EVAL_COMMIT.test(code)) return null;
  const strings = [...code.matchAll(STRING_LITERAL)].map(match => match[0].replace(/^("""|'''|["'`])([\s\S]*)\1$/, "$2"));
  return attributionIn([code, ...strings]);
}

function attributionIn(texts: string[]): string | null {
  for (const line of texts.flatMap(text => text.split(LINE_BREAK))) {
    if (ATTRIBUTION.some(re => re.test(line))) {
      return (
        `Blocked by forge: this commit or pull request carries AI attribution ("${line.replace(/^["'\s]+|["'\s]+$/g, "").slice(0, 120)}"). ` +
        "Remove that line, and any 'Generated with' footer, then run the command again."
      );
    }
  }
  return null;
}
