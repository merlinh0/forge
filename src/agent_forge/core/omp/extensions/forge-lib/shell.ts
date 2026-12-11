/**
 * A small shell reader for the forge guards (forge-verification.ts, forge-protected.ts): the simple commands of a
 * command line, each with its words (quotes removed) and the files it redirects output to.
 *
 * Best effort, not a shell: it expands no variable, glob, alias or function, does not read inside a command
 * substitution, and skips here-document bodies. A guard built on it can miss a command written in a way it does
 * not read; it never invents one.
 * Not an extension: omp loads no module from a subdirectory of extensions/.
 * Installed by `forge sync`; edit forge's copy, not the one in ~/.omp/agent/extensions.
 */
import { homedir } from "node:os";
import { isAbsolute, join, resolve } from "node:path";

export type Simple = {
  words: string[]; // the command and its arguments
  writes: string[]; // targets of `>`, `>>`, `>|`, `&>` and `N>`
  join: string; // how it follows the previous command: "" (the first), "&&", "||", ";", "|" or "&"
};

const HEREDOC = /<<(-?)[ \t]*(?:'([^'\n]*)'|"([^"\n]*)"|\\?([A-Za-z_]\w*))/g;
const OUTPUT = /&?>>?\|?(&[\d-]+)?/y; // `>`, `>>`, `>|`, `&>`; the group is `>&2`, which only copies a descriptor
const INPUT = /<<?<?-?/y;

/** The command line without the bodies of its here-documents: they are data, not commands. */
function withoutHeredocs(line: string): string {
  let text = line;
  HEREDOC.lastIndex = 0;
  for (let found = HEREDOC.exec(text); found; found = HEREDOC.exec(text)) {
    const bodyStart = text.indexOf("\n", HEREDOC.lastIndex);
    if (bodyStart === -1) break; // `cat <<EOF` with nothing after it
    const end = (found[2] ?? found[3] ?? found[4]).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const closing = new RegExp(`^${found[1] ? "\\t*" : ""}${end}[ \\t\\r]*$`, "m").exec(text.slice(bodyStart + 1));
    const bodyEnd = closing ? bodyStart + 1 + closing.index + closing[0].length : text.length;
    text = text.slice(0, bodyStart) + text.slice(bodyEnd); // the next operator, if any, comes after this one: lastIndex stays
  }
  return text;
}

export function simpleCommands(line: string): Simple[] {
  const text = withoutHeredocs(line);
  const commands: Simple[] = [];
  let words: string[] = [];
  let writes: string[] = [];
  let join = "";
  let word = "";
  let open = false; // a word is being read, even an empty quoted one
  let next: "write" | "skip" | null = null; // what the next word is, after a redirection operator

  const endWord = () => {
    if (!open) return;
    if (next === "write") writes.push(word);
    else if (next === null) words.push(word);
    word = "";
    open = false;
    next = null;
  };
  const endCommand = (operator: string) => {
    endWord();
    next = null;
    const empty = !words.length && !writes.length;
    if (!empty) commands.push({ words, writes, join });
    words = [];
    writes = [];
    if (!empty || operator !== "\n") join = operator === "\n" ? ";" : operator; // a newline after `&&` continues it
  };
  const descriptor = () => {
    if (open && /^\d+$/.test(word)) {
      word = ""; // `2>file`: the 2 names a descriptor, it is not an argument
      open = false;
    } else endWord();
  };

  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (c === "\\") {
      if (text[i + 1] !== "\n") {
        word += text[i + 1] ?? "";
        open = true;
      }
      i++;
    } else if (c === "'") {
      const close = text.indexOf("'", i + 1);
      const stop = close === -1 ? text.length : close;
      word += text.slice(i + 1, stop);
      open = true;
      i = stop;
    } else if (c === '"') {
      open = true;
      for (i++; i < text.length && text[i] !== '"'; i++) {
        if (text[i] === "\\" && i + 1 < text.length && '"\\$`\n'.includes(text[i + 1])) {
          i++;
          if (text[i] === "\n") continue; // a line continuation inside quotes disappears
        }
        word += text[i];
      }
    } else if (c === "$" && text[i + 1] === "(") {
      let depth = 0;
      let stop = i + 1;
      for (; stop < text.length; stop++) {
        if (text[stop] === "(") depth++;
        else if (text[stop] === ")" && --depth === 0) break;
      }
      word += text.slice(i, stop + 1);
      open = true;
      i = stop;
    } else if (c === "`") {
      const close = text.indexOf("`", i + 1);
      const stop = close === -1 ? text.length : close;
      word += text.slice(i, stop + 1);
      open = true;
      i = stop;
    } else if (c === "#" && !open) {
      const lineEnd = text.indexOf("\n", i);
      i = lineEnd === -1 ? text.length : lineEnd - 1; // a comment runs to the end of its line
    } else if (c === " " || c === "\t" || c === "\r") endWord();
    else if (c === "\n") endCommand("\n");
    else if (c === ";" || c === "(" || c === ")") endCommand(";");
    else if (c === "|") {
      const operator = text[i + 1] === "|" ? "||" : "|";
      if (operator === "||" || text[i + 1] === "&") i++; // `||`, and `|&`
      endCommand(operator);
    } else if (c === "&" && text[i + 1] !== ">") {
      const operator = text[i + 1] === "&" ? "&&" : "&";
      if (operator === "&&") i++;
      endCommand(operator);
    } else if (c === ">" || c === "&") {
      descriptor();
      OUTPUT.lastIndex = i;
      const found = OUTPUT.exec(text)!; // this branch starts at `>`, or at `&` followed by `>`
      if (!found[1]) next = "write";
      i += found[0].length - 1;
    } else if (c === "<") {
      descriptor();
      INPUT.lastIndex = i;
      i += INPUT.exec(text)![0].length - 1; // this branch starts at `<`
      next = "skip"; // the input file, here-string or here-document delimiter: not an argument
    } else {
      word += c;
      open = true;
    }
  }
  endCommand("");
  return commands;
}

// Words that start a command line without being the command: variable assignments, `env`, `time`, `if`, `do` ...
const PREFIXES: Record<string, true> = {
  env: true, command: true, time: true, nohup: true, builtin: true, "!": true, "{": true,
  if: true, then: true, elif: true, else: true, do: true, while: true, until: true,
};

/** A command's words without what precedes the command name: `FOO=1 env -i git ...` → `git ...`. */
export function commandWords(words: string[]): string[] {
  let i = 0;
  while (
    i < words.length &&
    (Object.hasOwn(PREFIXES, words[i]) || /^[A-Za-z_]\w*=/.test(words[i]) || (i > 0 && words[i].startsWith("-") && Object.hasOwn(PREFIXES, words[i - 1])))
  ) {
    i++;
  }
  return words.slice(i);
}

const SHELL = /(?:^|\/)(?:ba|z|da)?sh$/;
const MAX_SHELL_DEPTH = 3; // `sh -c 'sh -c "..."'`: unmeasured, deeper nesting is not worth reading

/** The simple commands of a line, with the script of each `sh -c '<script>'` read in the place of the `sh` command. */
export function commandsDeep(line: string, depth = 0): Simple[] {
  return simpleCommands(line).flatMap(simple => {
    const w = commandWords(simple.words);
    if (depth >= MAX_SHELL_DEPTH || !SHELL.test(w[0] ?? "") || w[1] !== "-c" || w[2] === undefined) return [simple];
    return commandsDeep(w[2], depth + 1).map((inner, i) => (i === 0 ? { ...inner, join: simple.join } : inner));
  });
}

const GIT_OPTIONS_WITH_VALUE: Record<string, true> = { "-c": true, "--git-dir": true, "--work-tree": true, "--namespace": true };

export type Git = { sub: string; args: string[]; dir: string | undefined };

/** `git [global options] <sub> <args>`; null when the command is not git. `dir` is what `-C` points at (relative to the cwd). */
export function gitCall(words: string[]): Git | null {
  const w = commandWords(words);
  if (!/(?:^|\/)git$/.test(w[0] ?? "")) return null;
  let dir: string | undefined;
  let i = 1;
  for (; i < w.length && w[i].startsWith("-"); i++) {
    if (w[i] === "-C") {
      const to = w[++i] ?? "";
      dir = dir === undefined || isAbsolute(to) ? to : join(dir, to); // `-C a -C b` is a/b
    } else if (Object.hasOwn(GIT_OPTIONS_WITH_VALUE, w[i])) i++;
  }
  return i < w.length ? { sub: w[i], args: w.slice(i + 1), dir } : null;
}

/** `~`, `$HOME` and relative paths of a command word, as an absolute path. */
export function resolveWord(word: string, base: string, home: string = homedir()): string {
  return resolve(base, word.replace(/^(?:~|\$HOME|\$\{HOME\})(?=\/|$)/, home));
}

/** The command's own `cd` target applied to `here`; `here` itself when the command is not `cd <dir>`. */
export function afterCd(words: string[], here: string): string {
  const w = commandWords(words);
  return w[0] === "cd" && w[1] && w[1] !== "-" && !w[1].startsWith("-") ? resolveWord(w[1], here) : here;
}
