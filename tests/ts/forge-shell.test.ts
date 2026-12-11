// Run with: node --test tests/ts/*.test.ts
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  afterCd,
  commandsDeep,
  commandWords,
  gitCall,
  resolveWord,
  simpleCommands,
} from "../../src/agent_forge/core/omp/extensions/forge-lib/shell.ts";

const words = (line: string) => simpleCommands(line).map(c => c.words);
const writes = (line: string) => simpleCommands(line).flatMap(c => c.writes);

test("operators split commands, and each command says how it follows the previous", () => {
  const commands = simpleCommands("a && b || c | d ; e & f\ng");

  assert.deepEqual(commands.map(c => c.words), [["a"], ["b"], ["c"], ["d"], ["e"], ["f"], ["g"]]);
  assert.deepEqual(commands.map(c => c.join), ["", "&&", "||", "|", ";", "&", ";"]);
  assert.deepEqual(simpleCommands("pytest &&\n git commit -m x").map(c => c.join), ["", "&&"]); // `&&` continues on the next line
  assert.deepEqual(simpleCommands("a |& b").map(c => c.join), ["", "|"]);
  assert.deepEqual(words("(cd x && rm y); z"), [["cd", "x"], ["rm", "y"], ["z"]]);
});

test("quotes and escapes keep operators and spaces inside one word", () => {
  assert.deepEqual(words(`git commit -m "fix: a && b > c; d"`), [["git", "commit", "-m", "fix: a && b > c; d"]]);
  assert.deepEqual(words(`echo 'a "b" > c' "d \\" e" f\\ g ""`), [["echo", `a "b" > c`, `d " e`, "f g", ""]]);
  assert.deepEqual(words("git commit -m 'it'\\''s'"), [["git", "commit", "-m", "it's"]]);
  assert.deepEqual(writes(`echo "a > b"`), []);
  assert.deepEqual(words("a \\\n b"), [["a", "b"]]); // a backslash before a line break joins the lines
});

test("a redirection is a write target, not an argument", () => {
  const cases: [string, string[][], string[]][] = [
    ["echo hi > a.md", [["echo", "hi"]], ["a.md"]],
    [`echo hi>>"a b.md"`, [["echo", "hi"]], ["a b.md"]],
    ["cmd 2>/dev/null", [["cmd"]], ["/dev/null"]],
    ["cmd 2>&1", [["cmd"]], []],
    ["cmd >&2", [["cmd"]], []],
    ["cmd &> out", [["cmd"]], ["out"]],
    ["cmd &>> out", [["cmd"]], ["out"]],
    ["cmd >| forced", [["cmd"]], ["forced"]],
    ["cmd < in.txt", [["cmd"]], []],
    [`cat <<< "text" > out`, [["cat"]], ["out"]],
    ["echo 2 > f", [["echo", "2"]], ["f"]], // a 2 that is separate from `>` is an argument
    ["a > x && b >> y", [["a"], ["b"]], ["x", "y"]],
  ];
  for (const [line, expected, targets] of cases) {
    assert.deepEqual(words(line), expected, line);
    assert.deepEqual(writes(line), targets, line);
  }
});

test("here-document bodies are data, not commands", () => {
  assert.deepEqual(words("cat <<'EOF' > AGENTS.md\nbody > not-a-redirect; rm -rf x\nEOF\nls"), [["cat"], ["ls"]]);
  assert.deepEqual(writes("cat <<'EOF' > AGENTS.md\nbody > not-a-redirect\nEOF\nls"), ["AGENTS.md"]);
  assert.deepEqual(words('cat <<"X"\na "unbalanced\nX\nls'), [["cat"], ["ls"]]);
  assert.deepEqual(words("cat <<-EOF\n\tbody\n\tEOF\nls"), [["cat"], ["ls"]]); // <<- allows a tab-indented terminator
  assert.deepEqual(words("cat <<A <<B\none\nA\ntwo\nB\nls"), [["cat"], ["ls"]]);
  assert.deepEqual(words("cat <<EOF\nnever closed; rm x"), [["cat"]]);
  assert.deepEqual(words("echo $((1 << 3)) > f"), [["echo", "$((1 << 3))"]]); // an arithmetic shift is not a here-document
});

test("a heredoc commit message inside a command substitution leaves the commit command intact", () => {
  const command = `git commit -m "$(cat <<'EOF'\nfix: x "quoted" (y)\n\nbody > nope; rm CLAUDE.md\nEOF\n)"`;

  const commands = simpleCommands(command);

  assert.equal(commands.length, 1);
  assert.deepEqual(commands[0].words.slice(0, 3), ["git", "commit", "-m"]);
  assert.deepEqual(commands[0].writes, []);
});

test("comments run to the end of the line, and a # inside a word is a character", () => {
  assert.deepEqual(words("echo a#b # it's ' unbalanced\nls"), [["echo", "a#b"], ["ls"]]);
  assert.deepEqual(words("# only a comment\nls"), [["ls"]]);
  assert.deepEqual(words("a;# c\nb"), [["a"], ["b"]]);
});

test("a command substitution stays inside its word", () => {
  assert.deepEqual(words("echo $(a; b | c) d"), [["echo", "$(a; b | c)", "d"]]);
  assert.deepEqual(words("echo `a; b` d"), [["echo", "`a; b`", "d"]]);
  assert.deepEqual(words("echo $(a $(b)) d"), [["echo", "$(a $(b))", "d"]]);
});

test("what precedes the command name is not part of the command", () => {
  const cases: [string[], string[]][] = [
    [["FOO=1", "env", "-i", "git", "status"], ["git", "status"]],
    [["time", "-p", "pytest", "-q"], ["pytest", "-q"]],
    [["if", "pytest"], ["pytest"]],
    [["do", "rm", "x"], ["rm", "x"]],
    [["git", "-c", "a=b"], ["git", "-c", "a=b"]],
    [["constructor", "x"], ["constructor", "x"]], // a word that is also an Object.prototype key is just a word
  ];
  for (const [input, expected] of cases) assert.deepEqual(commandWords(input), expected, input.join(" "));
});

test("git is read past its global options", () => {
  const cases: [string[], { sub: string; args: string[]; dir: string | undefined } | null][] = [
    [["git", "commit", "-m", "x"], { sub: "commit", args: ["-m", "x"], dir: undefined }],
    [["git", "-C", "sub", "commit"], { sub: "commit", args: [], dir: "sub" }],
    [["git", "-C", "a", "-C", "b", "commit"], { sub: "commit", args: [], dir: "a/b" }],
    [["git", "-C", "a", "-C", "/abs", "commit"], { sub: "commit", args: [], dir: "/abs" }],
    [["git", "-c", "user.name=x", "--no-pager", "--git-dir", "g", "log"], { sub: "log", args: [], dir: undefined }],
    [["GIT_AUTHOR_NAME=x", "/usr/bin/git", "commit"], { sub: "commit", args: [], dir: undefined }],
    [["gitk", "commit"], null],
    [["git"], null],
    [["echo", "git", "commit"], null],
  ];
  for (const [input, expected] of cases) assert.deepEqual(gitCall(input), expected, input.join(" "));
});

test("the script of sh -c is read in the place of the sh command", () => {
  const commands = commandsDeep("a && bash -c 'pytest && git commit -m x' ; zsh -c \"sh -c 'cd y'\"");

  assert.deepEqual(commands.map(c => c.words), [["a"], ["pytest"], ["git", "commit", "-m", "x"], ["cd", "y"]]);
  assert.deepEqual(commands.map(c => c.join), ["", "&&", "&&", ";"]);
  assert.deepEqual(commandsDeep("bash -c 'bash -c \"bash -c \\\"bash -c x\\\"\"'").map(c => c.words[0]), ["bash"]); // read three levels deep
});

test("words become absolute paths from the directory the command runs in", () => {
  assert.equal(resolveWord("a/b", "/work"), "/work/a/b");
  assert.equal(resolveWord("../c", "/work/x"), "/work/c");
  assert.equal(resolveWord("/abs", "/work"), "/abs");
  assert.equal(resolveWord("~/x", "/work", "/home/u"), "/home/u/x");
  assert.equal(resolveWord("$HOME/x", "/work", "/home/u"), "/home/u/x");
  assert.equal(resolveWord("${HOME}", "/work", "/home/u"), "/home/u");
  assert.equal(resolveWord("~other/x", "/work", "/home/u"), "/work/~other/x"); // only the current user's home is known
  assert.equal(afterCd(["cd", "sub"], "/work"), "/work/sub");
  assert.equal(afterCd(["cd", "/abs"], "/work"), "/abs");
  assert.deepEqual([afterCd(["cd"], "/work"), afterCd(["cd", "-"], "/work"), afterCd(["ls", "sub"], "/work")], ["/work", "/work", "/work"]);
});

test("no command line made of shell's special characters, however odd, makes the reader throw or loop", () => {
  // forge-attribution reads every bash command with it: a throw would block the agent's call.
  const pieces = ["a", " ", "\n", "'", '"', "\\", "$(", ")", "`", ">", "<", "&", "|", ";", "<<EOF"];
  let lines = 0;
  const walk = (prefix: string, depth: number): void => {
    if (depth === 0) {
      simpleCommands(prefix);
      commandsDeep(prefix);
      lines++;
      return;
    }
    for (const piece of pieces) walk(prefix + piece, depth - 1);
  };

  for (const depth of [1, 2, 3, 4]) walk("", depth);

  assert.equal(lines, 15 + 15 ** 2 + 15 ** 3 + 15 ** 4);
});
