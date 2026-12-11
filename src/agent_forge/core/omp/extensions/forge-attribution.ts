/**
 * forge: refuse a commit or a pull request that carries AI attribution.
 *
 * Blocks a `bash` call running `git commit` or `gh pr create|edit` when its message, or the message
 * file it passes (-F, --file, --body-file), has a `Co-authored-by:` line for an AI or a
 * "Generated with <tool>" footer. The agent gets the reason and runs the command again without it.
 *
 * The patterns live in forge-attribution.json, shared with forge's Claude Code hook.
 * Installed by `forge sync`; edit forge's copy, not the one in ~/.omp/agent/extensions.
 */
import { readFileSync, statSync } from "node:fs";
import { resolve } from "node:path";

import patterns from "./forge-attribution.json" with { type: "json" };

type ToolEvent = { toolName: string; input?: Record<string, unknown> };
type Api = { on(event: "tool_call", handler: (event: ToolEvent, ctx: { cwd: string }) => unknown): void };

const COMMANDS = patterns.commands.map(p => new RegExp(p, "i"));
const MESSAGE_FILE = new RegExp(patterns.messageFileFlag, "gi");
const LINE_BREAK = new RegExp(patterns.lineBreak); // real newlines, and `\n` typed inside a quoted -m message
const ATTRIBUTION = patterns.attribution.map(p => new RegExp(p, "i"));

export default function forgeAttribution(pi: Api): void {
  pi.on("tool_call", (event, ctx) => {
    const command = event.input?.command;
    if (event.toolName !== "bash" || typeof command !== "string") return undefined;
    const reason = violation(command, ctx.cwd);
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
  for (const line of messageTexts(command, cwd).flatMap(text => text.split(LINE_BREAK))) {
    if (ATTRIBUTION.some(re => re.test(line))) {
      return (
        `Blocked by forge: this commit or pull request carries AI attribution ("${line.replace(/^["'\s]+|["'\s]+$/g, "").slice(0, 120)}"). ` +
        "Remove that line, and any 'Generated with' footer, then run the command again."
      );
    }
  }
  return null;
}
